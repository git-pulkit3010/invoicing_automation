"""Folder watcher: drop files in, get a payment report out.

Layout under the watched ROOT (created on start):

    ROOT/inbox/invoices/      drop invoice PDFs here
    ROOT/inbox/timesheets/    drop the monthly ATT Time Report(s) (.xlsx) here - one file for a
                              month or several, in any order; each replaces only its own rows
    ROOT/inbox/work_orders/   drop new or renewed work order PDFs here
    ROOT/runs/<run id>/       one folder per invoice batch (Markdown, extractions, report.*)
    ROOT/reports/             a copy of every batch's Excel report: <run id>_<month>.xlsx
    ROOT/processed/<kind>/<run id>/   originals are moved here once handled
    ROOT/watcher.log

What happens when files arrive:
  1. A file counts as arrived once its size and time stamp haven't changed for SETTLE seconds
     (so a file still being copied is never read half-written). Temporary files are ignored.
  2. Timesheets are loaded into the database first, then work orders, then invoices, so a batch
     is always checked against the newest reference data.
  3. Invoices are handled as one batch once no invoice has arrived for SETTLE seconds:
     rules pass -> the agent command for each queued invoice (in parallel) -> decide -> report.
  4. If the agent command fails or isn't set up, that invoice is reported as not checked.
     Nothing is ever guessed.
  5. A batch that was taken out of the inbox always leaves a report in ROOT/reports/, even when
     the run broke before decide could write one.
  6. When a timesheet or a work order changes the numbers a check used, the invoices decided with
     the old data are checked again (see watcher_state.json). Re-dropping a file whose hours are
     already loaded is not a change - not even a re-saved one, since an .xlsx's bytes depend on
     when it was saved - so nothing is re-checked and the log says so.

The watcher polls the folders (default every 5 s) instead of using OS file events, so it behaves
the same on Windows, macOS, Linux and network drives, and needs no extra package.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import shutil
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from .agent import DEFAULT_AGENT_CMD, run_agent, split_command

PROJECT = Path(__file__).resolve().parent.parent
EXTRACTION_RULES = PROJECT / "prompts" / "EXTRACTION.md"

KINDS = {"timesheets": (".xlsx", ".xlsm", ".xls"), "work_orders": (".pdf",), "invoices": (".pdf",)}
IGNORE_PREFIX = ("~$", ".", "._")
IGNORE_SUFFIX = (".tmp", ".part", ".crdownload", ".download", ".partial")

log = logging.getLogger("invoice_check.watch")


@dataclass
class Seen:
    size: int
    mtime: float
    stable_since: float


@dataclass
class WatchConfig:
    root: Path
    db: Path
    interval: float = 5.0
    settle: float = 10.0
    month: Optional[str] = None                 # default: newest timesheet month in the database
    agent_cmd: Optional[str] = DEFAULT_AGENT_CMD  # None = no agent; queued invoices are reported unchecked
    agent_workers: int = 4
    agent_timeout: float = 600.0
    record: bool = False
    recheck: bool = True                        # re-check earlier invoices when reference data changes
    _seen: dict = field(default_factory=dict)
    _warned: set = field(default_factory=set)


# ------------------------------------------------------------------ folders --
def ensure_layout(root: Path) -> None:
    for kind in KINDS:
        (root / "inbox" / kind).mkdir(parents=True, exist_ok=True)
        (root / "processed" / kind).mkdir(parents=True, exist_ok=True)
    (root / "runs").mkdir(exist_ok=True)
    (root / "reports").mkdir(exist_ok=True)


def _wanted(p: Path, kind: str) -> bool:
    n = p.name.lower()
    return (p.is_file() and not n.startswith(IGNORE_PREFIX) and not n.endswith(IGNORE_SUFFIX)
            and p.suffix.lower() in KINDS[kind])


def ready_files(cfg: WatchConfig, kind: str, now: float) -> tuple[list[Path], bool]:
    """(files that have stopped changing, whether any file of this kind is still arriving).

    A file is ready when it was last written or added to the folder at least SETTLE seconds ago
    and hasn't changed size or time stamp since the previous scan. Using the time it was added
    (not just its modification time) matters because copying often keeps the original date.
    """
    ready, busy = [], False
    for p in sorted((cfg.root / "inbox" / kind).iterdir()):
        if not _wanted(p, kind):
            continue
        try:
            st = p.stat()
        except FileNotFoundError:
            continue
        prev = cfg._seen.get(p)
        changed = prev is not None and (prev.size, prev.mtime) != (st.st_size, st.st_mtime)
        if prev is None or changed:
            cfg._seen[p] = Seen(st.st_size, st.st_mtime, now)
        age = now - max(st.st_mtime, st.st_ctime)
        if not changed and age >= cfg.settle and st.st_size > 0 and _readable(p):
            ready.append(p)
        else:
            busy = True
    return ready, busy


def _readable(p: Path) -> bool:
    try:
        with open(p, "rb") as f:          # fails on Windows while another program still has it locked
            f.read(1)
        return True
    except OSError:
        return False


def _move(files: list[Path], dest: Path, cfg: WatchConfig) -> list[Path]:
    dest.mkdir(parents=True, exist_ok=True)
    out = []
    for f in files:
        target = dest / f.name
        if target.exists():
            target = dest / f"{f.stem}_{int(time.time())}{f.suffix}"
        shutil.move(str(f), target)
        cfg._seen.pop(f, None)
        out.append(target)
    return out


# --------------------------------------------------------------------- state --
#: Remembers what was checked, so an updated timesheet or a new work order can
#: trigger a re-check of the invoices that were decided with the old data.
STATE_FILE = "watcher_state.json"

def state_path(root: Path) -> Path:
    return root / STATE_FILE

def load_state(root: Path) -> dict:
    p = state_path(root)
    if not p.exists():
        return {"version": 1, "batches": [], "fingerprints": {}}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"version": 1, "batches": [], "fingerprints": {}}
    data.setdefault("version", 1)
    data.setdefault("batches", [])
    data.setdefault("fingerprints", {})
    return data

def save_state(root: Path, state: dict) -> None:
    try:
        state_path(root).write_text(json.dumps(state, indent=2), encoding="utf-8")
    except OSError as e:                                   # never lose the watcher over a state file
        log.warning("could not write %s: %s", state_path(root), e)

def reference_fingerprint(db: Path, month: Optional[str]) -> str:
    """A hash of the reference data (timesheet + work orders) a check depends on.

    When it changes, the invoices decided with the old data are stale and are
    checked again. Everything here is a read of the SQLite file.

    It hashes the *numbers the checks read*, which for a timesheet means the daily rows that were
    parsed out of it plus the period they cover - not the file they came from. The three fields
    that look like shortcuts but are not, and are deliberately left out:

      `source_sha256`  the hash of the .xlsx bytes. An .xlsx is a zip whose entries carry save
                       timestamps, so opening the report in Excel and saving it again without
                       changing a single hour produces a different hash every time. Hashing it
                       would re-check - and re-pay for - a whole month over a no-op save.
      `loaded_at`      when the file was loaded, which says nothing about its contents.
      `source_file`    the file's name, likewise; `source_row` only orders the rows, because a
                       row can move down the sheet without its numbers changing. The same goes for
                       `timesheet_days.source_sha256`, which records which file a row came from -
                       that says where the number arrived from, not what it is, so it is not hashed
                       either. Which files a month came from is not reference data; the rows are.

    The work-order side leaves out `updated_at` for the same reason as `loaded_at`: `wo-set`
    stamps it on every write, so touching a record would otherwise re-check the month.

    Rows are sorted before hashing so the same data always gives the same fingerprint.
    """
    import hashlib
    h = hashlib.sha256()
    if not db.exists():
        return "no-db"
    try:
        con = sqlite3.connect(db)
    except sqlite3.Error:
        return "no-db"
    try:
        con.row_factory = sqlite3.Row
        where, args = (" WHERE month=?", (month,)) if month else ("", ())
        # one line per month, not per file: which files a month arrived as is the audit trail, and
        # a month loaded from three files has the same numbers as the same three files loaded again
        for r in con.execute("SELECT month, MIN(period_start) AS period_start, "
                             "MAX(period_end) AS period_end FROM timesheet_loads"
                             + where + " GROUP BY month ORDER BY month", args):
            h.update(f"ts|{r['month']}|{r['period_start']}|{r['period_end']}".encode())
        for r in con.execute("SELECT month, attuid, day, in_period, regular_hours, ot_hours, "
                             "correcting FROM timesheet_days" + where +
                             " ORDER BY month, attuid, day, source_row", args):
            h.update(f"day|{r['month']}|{r['attuid']}|{r['day']}|{r['in_period']}|{r['regular_hours']}"
                     f"|{r['ot_hours']}|{r['correcting']}".encode())
        for r in con.execute("SELECT id, attuid, rate, start_date, end_date, status, confirmed "
                             "FROM work_orders ORDER BY id"):
            h.update(f"wo|{r['id']}|{r['attuid']}|{r['rate']}|{r['start_date']}|{r['end_date']}|"
                     f"{r['status']}|{r['confirmed']}".encode())
    except sqlite3.Error:
        return "no-db"
    finally:
        con.close()
    return h.hexdigest()

# --------------------------------------------------------------------- steps --
def _cli(*args) -> tuple[int, str]:
    """Run one invoice_check command in-process; returns (exit code, printed output)."""
    from .__main__ import main
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        code = main([str(a) for a in args])
    return code, buf.getvalue()


def newest_month(db: Path) -> Optional[str]:
    if not db.exists():
        return None
    con = sqlite3.connect(db)
    try:
        con.execute("SELECT 1 FROM timesheet_loads LIMIT 1")
        row = con.execute("SELECT MAX(month) FROM timesheet_loads").fetchone()
        return row[0] if row else None
    except sqlite3.OperationalError:
        return None
    finally:
        con.close()


def agent_prompt(name: str, entry: dict, work: Path, images: list[Path]) -> str:
    out = work / "extracted" / (Path(name).stem + ".json")
    if images:
        source = "The PDF is scanned. View these page images with your Read tool: " + ", ".join(str(i) for i in images)
    else:
        source = f"Read the invoice (Markdown only, not the PDF): {entry['markdown']}"
    return (f"Copy values from one invoice into a JSON file. Do not judge or check anything. "
            f"Use only the Read and Write tools.\n"
            f"1. Read the rules: {EXTRACTION_RULES}\n"
            f"2. {source}\n"
            f"3. Write the JSON exactly as the rules say to: {out}\n"
            f"   with \"file\": \"{name}\".\n"
            f"Copy what is printed; never compute.")


def run_agents(queue: dict, work: Path, cfg: WatchConfig) -> dict[str, str]:
    """Run the agent command for every queued invoice, in parallel. Returns {name: outcome}."""
    from .convert import render_pages
    if not queue:
        return {}
    if not cfg.agent_cmd:
        return {n: "no agent configured" for n in queue}
    logs = work / "agent_logs"
    logs.mkdir(exist_ok=True)
    template = split_command(cfg.agent_cmd)

    def one(name: str) -> tuple[str, str]:
        entry = queue[name]
        images = [] if entry["has_text"] else render_pages(Path(entry["pdf"]), work / "images")
        prompt = agent_prompt(name, entry, work, images)
        out_json = work / "extracted" / (Path(name).stem + ".json")
        started = time.time()
        result = run_agent(template, prompt, work, PROJECT, timeout=cfg.agent_timeout, cwd=work)
        (logs / (Path(name).stem + ".log")).write_text(
            f"$ {cfg.agent_cmd}\nexit {result.returncode}\n\n{result.output}", encoding="utf-8")
        if not result.ok:
            return name, result.message
        ok = out_json.exists()
        return name, (f"extracted in {time.time() - started:.1f}s" if ok
                      else "agent wrote no extraction")

    with ThreadPoolExecutor(max_workers=max(1, cfg.agent_workers)) as pool:
        return dict(pool.map(one, list(queue)))


def auto_confirm_work_orders(cfg: WatchConfig) -> int:
    """Confirm the work orders that linked to exactly one person.

    A record a person hasn't looked at only produces a warning, but the workflow is
    meant to run hands-off, so a work order that linked unambiguously to one ATT ID
    is confirmed automatically. Anything ambiguous is left for a person.
    """
    code, out = _cli("--db", cfg.db, "wo-list", "--json")
    if code != 0:
        return 0
    try:
        rows = json.loads(out)
    except json.JSONDecodeError:
        return 0
    count = 0
    for row in rows:
        if row.get("confirmed") or not row.get("attuid"):
            continue
        if row.get("link_method") not in ("exact", "subset"):
            continue
        _cli("--db", cfg.db, "wo-set", row["work_order_id"], "--confirm")
        count += 1
    if count:
        log.info("work orders: %d record(s) confirmed automatically (linked to exactly one ATT ID)", count)
    return count


def process_reference(cfg: WatchConfig, now: float) -> None:
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    ts, _ = ready_files(cfg, "timesheets", now)
    for f in ts:
        # compared across the whole database because which month this file is is only known
        # once it has been loaded, and ts-load touches one month and nothing else
        before = reference_fingerprint(cfg.db, None)
        code, out = _cli("--db", cfg.db, "ts-load", f)
        if code == 0:
            # the whole two-line message, collapsed: how many rows this file brought, and how many
            # rows of the month it left to the other files that loaded them
            detail = " ".join(out.split())
            if reference_fingerprint(cfg.db, None) == before:
                log.info("timesheet reloaded, data unchanged: %s | %s | nothing was re-checked",
                         f.name, detail)
            else:
                log.info("timesheet loaded: %s | %s", f.name, detail)
            _move([f], cfg.root / "processed" / "timesheets" / run_id, cfg)
        elif f not in cfg._warned:
            cfg._warned.add(f)
            log.error("timesheet NOT loaded, left in the inbox: %s | %s", f.name, out.strip())
    wos, _ = ready_files(cfg, "work_orders", now)
    if wos:
        staging = cfg.root / "processed" / "work_orders" / run_id
        moved = _move(wos, staging, cfg)
        code, out = _cli("--db", cfg.db, "wo-ingest", *moved)
        if code != 0:                                 # already out of the inbox: say so loudly
            log.error("work orders NOT ingested, originals kept in %s: %s", staging, _tail(out))
            return
        added = sum(1 for line in out.splitlines() if line.startswith("added"))
        log.info("work orders: %d received, %d new | details in %s", len(moved), added, staging)
        for line in out.splitlines():
            if line.startswith(("added", "unreadable")):
                log.info("  %s", line)
        auto_confirm_work_orders(cfg)


def _fallback_report(invoices: list[Path], work: Path, reason: str) -> None:
    """A report for a batch that never got checked.

    Taking invoices out of the inbox and producing nothing looks exactly like there having
    been nothing to do, so a batch that broke part way through is reported instead: every
    invoice in it is REVIEW_REQUIRED with the reason this run stopped.
    """
    from .report import to_xlsx
    from .verify import Decision, REVIEW
    to_xlsx([Decision(file=p.name, decision=REVIEW, untrusted=[reason]) for p in invoices],
            None, [], work / "report.xlsx")


def check_batch(cfg: WatchConfig, invoices: list[Path], work: Path, month: str,
                run_id: str) -> Path:
    """Check one batch of invoice PDFs and write its report into ROOT/reports/.

    rules pass -> the agent for whatever the rules can't settle -> decide -> report.
    Whatever happens in between, ROOT/reports/ gets a file for this batch: an invoice that
    left the inbox without a report is indistinguishable from one that was never dropped.
    """
    t0 = time.time()
    try:
        code, out = _cli("--db", cfg.db, "fast", work / "invoices", "--work", work, "--month", month)
        if code != 0:
            log.error("batch %s: rules pass failed: %s", run_id, out.strip())
            reason = f"the rules pass failed: {_tail(out)}"
        else:
            reason = _agents_and_decide(cfg, invoices, work, month, run_id, t0)
    except Exception as e:                            # a half-checked batch is reported, not lost
        log.exception("batch %s: stopped part way through", run_id)
        reason = f"checking stopped with an error: {e}"
    report = cfg.root / "reports" / f"{run_id}_{month}.xlsx"
    if not (work / "report.xlsx").exists():
        _fallback_report(invoices, work, reason or "the batch produced no report")
    shutil.copy2(work / "report.xlsx", report)
    log.info("batch %s done in %.1fs: report %s", run_id, time.time() - t0, report)
    return work


def _agents_and_decide(cfg: WatchConfig, invoices: list[Path], work: Path, month: str,
                       run_id: str, t0: float) -> str:
    """Run the agent over whatever the rules left, then decide. '' when a report was written."""
    queue = json.loads((work / "agent_queue.json").read_text(encoding="utf-8"))
    t1 = time.time()
    log.info("batch %s: %d invoice(s), %d settled by rules, %d sent to the agent (%.1fs)",
             run_id, len(invoices), len(invoices) - len(queue), len(queue), t1 - t0)
    for name, outcome in run_agents(queue, work, cfg).items():
        log.info("  agent | %s | %s", name, outcome)
    t2 = time.time()

    args = ["--db", cfg.db, "decide", "--work", work, "--month", month]
    if cfg.record:
        args.append("--record")
    code, out = _cli(*args)
    for line in out.splitlines():
        if line.split(" ", 1)[0] in ("MATCH", "MISMATCH", "REVIEW_REQUIRED", "ERROR"):
            log.info("  %s", " ".join(line.split()))
    log.info("batch %s: checked in %.1fs (agent %.1fs)", run_id, t2 - t0, t2 - t1)
    if code == 2:                                   # 1 is the ordinary "nothing to pay" outcome
        log.error("batch %s: decide failed: %s", run_id, out.strip())
        return f"deciding the batch failed: {_tail(out)}"
    return ""


def _tail(out: str, limit: int = 300) -> str:
    """The end of a command's output, which is where its error line is."""
    return " ".join(out.split())[-limit:] if out.strip() else "no output"


def process_invoices(cfg: WatchConfig, now: float) -> Optional[Path]:
    ready, busy = ready_files(cfg, "invoices", now)
    if not ready or busy:
        return None                                   # wait until the whole batch has landed
    month = cfg.month or newest_month(cfg.db)
    if not month:
        key = ("no-month", tuple(ready))
        if key not in cfg._warned:
            cfg._warned.add(key)
            log.error("%d invoice(s) waiting: no timesheet loaded yet. Drop the ATT Time Report in "
                      "inbox/timesheets.", len(ready))
        return None

    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    work = cfg.root / "runs" / run_id
    batch = _move(ready, work / "invoices", cfg)
    log.info("batch %s: %d invoice(s), checking against timesheet month %s", run_id, len(batch), month)

    check_batch(cfg, batch, work, month, run_id)
    shutil.copytree(work / "invoices", cfg.root / "processed" / "invoices" / run_id, dirs_exist_ok=True)

    # remember the batch, so an updated timesheet or a new work order can trigger a re-check
    state = load_state(cfg.root)
    state["batches"].append({"run_id": run_id, "month": month, "at": datetime.now().isoformat(timespec="seconds"),
                              "invoices": [p.name for p in batch],
                              "fingerprint": reference_fingerprint(cfg.db, month)})
    state["fingerprints"][month] = reference_fingerprint(cfg.db, month)
    save_state(cfg.root, state)
    return work


def recheck_stale(cfg: WatchConfig) -> Optional[Path]:
    """Re-check earlier invoices when the reference data they were decided with has changed.

    A new or corrected ATT Time Report, or a new work order, changes what an invoice
    *should* be. The invoices already checked are re-checked against the new data and
    a fresh report is written. This is what makes "drop in an updated Excel" work.
    """
    if not cfg.recheck:
        return None
    state = load_state(cfg.root)
    batches = state.get("batches") or []
    if not batches:
        return None
    months = {b["month"] for b in batches if b.get("month")}
    stale = []
    for month in sorted(months):
        current = reference_fingerprint(cfg.db, month)
        old = state.get("fingerprints", {}).get(month)
        if old is not None and old != current:
            stale.append(month)
    if not stale:
        return None

    log.info("reference data changed for %s; re-checking earlier invoices",
             ", ".join(stale))
    last = None
    for month in stale:
        for batch in [b for b in batches if b.get("month") == month]:
            run_id = f"{batch['run_id']}-recheck-{datetime.now().strftime('%H%M%S')}"
            work = cfg.root / "runs" / run_id
            src = cfg.root / "processed" / "invoices" / batch["run_id"]
            if not src.exists():
                continue
            (work / "invoices").mkdir(parents=True, exist_ok=True)
            for pdf in sorted(src.glob("*.pdf")):
                shutil.copy2(pdf, work / "invoices" / pdf.name)
            invoices = sorted((work / "invoices").glob("*.pdf"))
            if not invoices:
                continue
            check_batch(cfg, invoices, work, month, run_id)
            last = work
            batch["fingerprint"] = reference_fingerprint(cfg.db, month)
    for month in stale:
        state["fingerprints"][month] = reference_fingerprint(cfg.db, month)
    save_state(cfg.root, state)
    return last


# ---------------------------------------------------------------------- loop --
def scan_once(cfg: WatchConfig, now: Optional[float] = None) -> Optional[Path]:
    now = time.time() if now is None else now
    process_reference(cfg, now)
    result = recheck_stale(cfg)
    return process_invoices(cfg, now) or result


def watch(cfg: WatchConfig, stop: Optional[threading.Event] = None, once: bool = False,
          on_batch: Optional[Callable[[Path], None]] = None) -> None:
    ensure_layout(cfg.root)
    log.info("watching %s (every %ss, files must be unchanged for %ss); database %s; agent: %s",
             cfg.root / "inbox", cfg.interval, cfg.settle, cfg.db, cfg.agent_cmd or "off")
    stop = stop or threading.Event()
    while not stop.is_set():
        try:
            batch = scan_once(cfg)
            if batch and on_batch:
                on_batch(batch)
        except Exception:                               # keep watching whatever happens to one batch
            log.exception("unexpected error; the watcher keeps running")
        if once:
            return
        stop.wait(cfg.interval)
