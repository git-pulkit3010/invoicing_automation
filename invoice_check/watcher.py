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
import re
import os
import logging
import shutil
import sqlite3
import sys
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


def inbox_pending(root: Path) -> int:
    """How many wanted files sit in the inboxes, settled or not (a copy in progress counts)."""
    n = 0
    for kind in KINDS:
        d = root / "inbox" / kind
        if d.is_dir():
            n += sum(1 for p in d.iterdir() if _wanted(p, kind))
    return n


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
                run_id: str, report: Optional[Path] = None, why: str = "") -> Path:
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
    if not (work / "report.xlsx").exists():
        _fallback_report(invoices, work, reason or "the batch produced no report")
    if report is None:
        report = cfg.root / "reports" / f"{run_id}_{month}.xlsx"
        shutil.copy2(work / "report.xlsx", report)
        log.info("batch %s done in %.1fs: report %s", run_id, time.time() - t0, report)
    else:
        report = update_report(report, work / "report.xlsx", why)
        log.info("batch %s re-checked in %.1fs: report updated %s", run_id, time.time() - t0, report)
    # the ledger is folded from the report at the path the user will actually open, so its
    # Report column always names a file that exists; a ledger problem never fails the batch
    from .ledger import LEDGER_NAME
    from .ledger import update as update_ledger
    try:
        update_ledger(cfg.root / LEDGER_NAME, report, month)
    except Exception as e:
        log.error("batch %s: ledger NOT updated (%s); the batch report itself is complete", run_id, e)
    return work


def _rows(xlsx: Path) -> dict:
    """{invoice file name: (verdict, message)} from a report.

    Keyed by file, the one thing an invoice keeps whether or not its number could be read: the
    Details sheet maps vendor + invoice number to the file, and an unread invoice names its file
    in its message.
    """
    from openpyxl import load_workbook
    try:
        wb = load_workbook(xlsx, read_only=True)
        res = list(wb["Results"].iter_rows(values_only=True))
        det = list(wb["Details"].iter_rows(values_only=True)) if "Details" in wb.sheetnames else []
    except Exception:
        return {}
    if not res:
        return {}
    files = {}
    if det:
        dh = list(det[0])
        for r in det[1:]:
            files[(r[dh.index("Vendor")], r[dh.index("Invoice #")])] = r[dh.index("Invoice file")]
    hdr = list(res[0])
    i_inv, i_ven, i_ver, i_msg = (hdr.index(h) for h in ("Invoice #", "Vendor", "Verdict", "Message"))
    out = {}
    for r in res[1:]:
        key = _row_key(r[i_ven], r[i_inv], r[i_msg], files)
        out[key] = (r[i_ver], r[i_msg])
    return out


def _row_key(vendor, number, message, files: dict) -> str:
    import re
    if number:
        return files.get((vendor, number)) or next(
            (f for (v, n), f in files.items() if n == number), f"{vendor} {number}")
    m = re.search(r"Check (.+?\.pdf)", message or "", re.I)
    return m.group(1) if m else (message or "")


def update_report(report: Path, fresh: Path, why: str) -> Path:
    """Replace a batch's report with its re-checked version, keeping one file per batch.

    The rows that changed are listed on a "Changes" sheet with the time and the reason, under
    the changes already recorded there, so the report says what it said before and why it moved.
    If the report can't be replaced (on Windows, because it's open in Excel), the update is written
    beside it as <name>_updated.xlsx and logged; the next update replaces that file.
    """
    from openpyxl import load_workbook
    from openpyxl.styles import Font, PatternFill
    old = _rows(report) if report.exists() else {}
    new = _rows(fresh)
    history = []
    if report.exists():
        try:
            wb_old = load_workbook(report, read_only=True)
            if "Changes" in wb_old.sheetnames:
                history = [r for r in wb_old["Changes"].iter_rows(min_row=2, values_only=True)]
        except Exception:
            history = []
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    changed = [(stamp, why, k, old.get(k, (None, None))[0] or "(not in report)", v, m)
               for k, (v, m) in new.items() if old.get(k, (None, None))[0] != v]
    changed += [(stamp, why, k, v, "(no longer in batch)", m) for k, (v, m) in old.items() if k not in new]

    wb = load_workbook(fresh)
    ch = wb.create_sheet("Changes")
    head = ["When", "Why re-checked", "Invoice", "Was", "Now", "Message now"]
    for j, h in enumerate(head, start=1):
        c = ch.cell(row=1, column=j, value=h)
        c.font = Font(name="Arial", size=10, bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", start_color="1F3864")
    for i, row in enumerate(history + changed, start=2):
        for j, v in enumerate(row, start=1):
            ch.cell(row=i, column=j, value=v).font = Font(name="Arial", size=10)
    if not history and not changed:
        ch.cell(row=2, column=1, value=stamp).font = Font(name="Arial", size=10)
        ch.cell(row=2, column=2, value=why).font = Font(name="Arial", size=10)
        ch.cell(row=2, column=6, value="re-checked; no verdict changed").font = Font(name="Arial", size=10)
    for col, w in zip("ABCDEF", (17, 34, 34, 18, 18, 90)):
        ch.column_dimensions[col].width = w

    # mark the changed invoices on the Results sheet itself
    res = wb["Results"]
    hdr = [c.value for c in res[1]]
    keys = {r[2] for r in changed}
    files = {}
    if "Details" in wb.sheetnames:
        det = list(wb["Details"].iter_rows(values_only=True))
        dh = list(det[0])
        files = {(r[dh.index("Vendor")], r[dh.index("Invoice #")]): r[dh.index("Invoice file")] for r in det[1:]}
    for row in res.iter_rows(min_row=2):
        vals = {h: c.value for h, c in zip(hdr, row)}
        key = _row_key(vals["Vendor"], vals["Invoice #"], vals["Message"], files)
        if key in keys:
            msg = row[hdr.index("Message")]
            msg.value = f"[updated {stamp}] {msg.value}"

    tmp = report.with_name(report.stem + ".tmp.xlsx")
    wb.save(tmp)
    try:
        os.replace(tmp, report)
        side = report.with_name(report.stem + "_updated.xlsx")
        if side.exists():
            try:
                side.unlink()
            except OSError:
                pass
        if changed:
            log.info("  report %s: %d invoice(s) changed: %s", report.name, len(changed),
                     "; ".join(f"{c[2]} {c[3]} -> {c[4]}" for c in changed))
        return report
    except OSError as e:
        side = report.with_name(report.stem + "_updated.xlsx")
        try:
            os.replace(tmp, side)
        except OSError:
            log.error("could not update %s or write %s: %s", report.name, side.name, e)
            return tmp
        log.warning("%s is open or locked (%s); the update was written to %s instead. Close the "
                    "report and the next update will replace it.", report.name, e, side.name)
        return side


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

    args = ["--db", cfg.db, "decide", "--work", work, "--month", month, "--no-ledger"]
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


_NAME_PERIOD = re.compile(r"_(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})(?:\D|$)")
_TEXT_PERIOD = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})\s*(?:-|\u2013|to)\s*(\d{1,2})/(\d{1,2})/(\d{4})")


def invoice_month(pdf: Path) -> Optional[str]:
    """The month an invoice bills for, as YYYY-MM, or None when it can't be told.

    First from the file name's period (`..._1001-103126.pdf` = 1 Oct to 31 Oct 2026), then from a
    billing period printed on the first page (`10/01/2026 - 10/31/2026`). Only a period inside one
    month counts. A scanned invoice has no text, so only its file name can tell.
    """
    m = _NAME_PERIOD.search(pdf.name)
    if m:
        sm, _sd, em, _ed, yy = (int(g) for g in m.groups())
        if 1 <= em <= 12 and sm == em:
            return f"{2000 + yy:04d}-{em:02d}"
    try:
        import fitz
        with fitz.open(pdf) as doc:
            text = doc[0].get_text() if doc.page_count else ""
    except Exception:
        return None
    for g in _TEXT_PERIOD.finditer(text):
        sm, _sd, sy, em, _ed, ey = (int(x) for x in g.groups())
        if (sm, sy) == (em, ey) and 1 <= em <= 12:
            return f"{ey:04d}-{em:02d}"
    return None


def loaded_months(db: Path) -> set[str]:
    if not db.exists():
        return set()
    con = sqlite3.connect(db)
    try:
        return {r[0] for r in con.execute("SELECT DISTINCT month FROM timesheet_loads")}
    except sqlite3.OperationalError:
        return set()
    finally:
        con.close()


def process_invoices(cfg: WatchConfig, now: float) -> Optional[Path]:
    """Check the invoices that have landed, each batch against the month it bills for.

    Invoices for a month whose timesheet hasn't been loaded wait in the inbox (logged once) and are
    checked as soon as it arrives, so the order files are dropped in doesn't change any verdict.
    An invoice whose month can't be told is checked against the newest loaded month, as before.
    """
    ready, busy = ready_files(cfg, "invoices", now)
    if not ready or busy:
        return None                                   # wait until the whole batch has landed
    newest = newest_month(cfg.db)
    if not (cfg.month or newest):
        key = ("no-month", tuple(ready))
        if key not in cfg._warned:
            cfg._warned.add(key)
            log.error("%d invoice(s) waiting: no timesheet loaded yet. Drop the ATT Time Report in "
                      "inbox/timesheets.", len(ready))
        return None
    have = loaded_months(cfg.db)
    groups: dict[str, list[Path]] = {}
    for pdf in ready:
        billed = cfg.month or invoice_month(pdf)
        if billed is None:
            key = ("unknown-month", pdf)
            if key not in cfg._warned:
                cfg._warned.add(key)
                log.warning("%s: couldn't tell which month it bills for; checking it against %s",
                            pdf.name, newest)
            billed = newest
        if billed not in have:
            key = ("waiting", billed, pdf)
            if key not in cfg._warned:
                cfg._warned.add(key)
                log.info("%s waits for the %s timesheet (loaded: %s). It will be checked as soon as "
                         "that arrives in inbox/timesheets.", pdf.name, billed, ", ".join(sorted(have)))
            continue
        groups.setdefault(billed, []).append(pdf)

    last = None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for n, (month, files) in enumerate(sorted(groups.items())):
        last = _check_new_batch(cfg, files, month, stamp if n == 0 else f"{stamp}-{n + 1}")
    return last


def _check_new_batch(cfg: WatchConfig, ready: list[Path], month: str, run_id: str) -> Path:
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
            report = cfg.root / "reports" / f"{batch['run_id']}_{month}.xlsx"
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
            check_batch(cfg, invoices, work, month, run_id, report=report,
                        why=f"{month} timesheet or work orders changed")
            last = work
            batch["fingerprint"] = reference_fingerprint(cfg.db, month)
    for month in stale:
        state["fingerprints"][month] = reference_fingerprint(cfg.db, month)
    save_state(cfg.root, state)
    return last


# ---------------------------------------------------------------------- lock --
#: One watcher per root. The service, a terminal `watch`, and a session-hook once-pass can all
#: exist on one machine; two of them working the same inbox would split a batch in half or move
#: a file out from under the other. The lock is a pid file: a live pid means "someone is on it",
#: a dead one (crash, power cut) is stale and taken over.
LOCK_FILE = "watcher.lock"


def pid_alive(pid: int) -> bool:
    """Whether a process exists. os.kill(pid, 0) is POSIX-only: on Windows signal 0 would
    *terminate* the process, so there the check is OpenProcess with query-only rights."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:                               # exists, owned by someone else
        return True
    return True


def lock_holder(root: Path) -> Optional[int]:
    """The pid of the watcher currently working this root, or None (no lock, or a stale one)."""
    try:
        pid = int(json.loads((root / LOCK_FILE).read_text(encoding="utf-8"))["pid"])
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None
    return pid if pid_alive(pid) else None


def acquire_lock(root: Path) -> bool:
    """Take the lock for this process. False when a live watcher already holds it."""
    path = root / LOCK_FILE
    for attempt in (1, 2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if lock_holder(root) is not None or attempt == 2:
                return False
            try:                                          # stale: its owner is gone
                path.unlink()
            except OSError:
                return False
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "started": datetime.now().isoformat(timespec="seconds")}, f)
        return True
    return False


def release_lock(root: Path) -> None:
    """Give the lock back, but only if this process still owns it."""
    path = root / LOCK_FILE
    try:
        if int(json.loads(path.read_text(encoding="utf-8"))["pid"]) == os.getpid():
            path.unlink()
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        pass


# ---------------------------------------------------------------------- loop --
def scan_once(cfg: WatchConfig, now: Optional[float] = None) -> Optional[Path]:
    now = time.time() if now is None else now
    process_reference(cfg, now)
    result = recheck_stale(cfg)
    return process_invoices(cfg, now) or result


def watch(cfg: WatchConfig, stop: Optional[threading.Event] = None, once: bool = False,
          on_batch: Optional[Callable[[Path], None]] = None,
          drain: bool = False, drain_seconds: float = 600.0) -> None:
    """Watch the inbox. once: one scan, then exit. drain: keep scanning until the inbox is
    empty (waiting for files to settle), then exit; drain_seconds caps the wait so invoices
    blocked on a missing timesheet don't keep a hook-started run alive forever."""
    ensure_layout(cfg.root)
    stop = stop or threading.Event()
    if not acquire_lock(cfg.root):
        if once or drain:                             # a short run yields to whoever is on it
            log.info("another watcher (pid %s) is already handling %s; nothing to do here",
                     lock_holder(cfg.root), cfg.root)
            return
        # a resident watcher waits instead of exiting: the holder is usually a short once-pass
        # (from the session hook), and exiting would leave the service dead until the next logon
        log.info("another watcher (pid %s) is handling %s; waiting for it to finish",
                 lock_holder(cfg.root), cfg.root)
        while not stop.is_set() and not acquire_lock(cfg.root):
            stop.wait(cfg.interval)
        if stop.is_set():
            return
    log.info("watching %s (every %ss, files must be unchanged for %ss); database %s; agent: %s",
             cfg.root / "inbox", cfg.interval, cfg.settle, cfg.db, cfg.agent_cmd or "off")
    t0 = time.time()
    try:
        while not stop.is_set():
            try:
                batch = scan_once(cfg)
                if batch and on_batch:
                    on_batch(batch)
            except Exception:                           # keep watching whatever happens to one batch
                log.exception("unexpected error; the watcher keeps running")
            if once:
                return
            if drain:
                left = inbox_pending(cfg.root)
                if left == 0:
                    return
                if time.time() - t0 > drain_seconds:
                    log.info("drain: %d file(s) still waiting after %.0fs (a missing timesheet?); "
                             "leaving them for the next run", left, drain_seconds)
                    return
            stop.wait(cfg.interval)
    finally:
        release_lock(cfg.root)
