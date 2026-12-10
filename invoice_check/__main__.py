"""Command line: python -m invoice_check <command> --db recon.db ...

Load data (deterministic, into the database)
  ts-load   XLSX                      load a month's ATT Time Report (replaces that month)
  ts-months                           list loaded months
  wo-ingest PDF_OR_DIR...             add work orders, linked to ATT IDs from loaded timesheets
  wo-list / wo-set ID [...]           view / confirm / correct work orders

Look up (deterministic, what the agent calls instead of reading files; add --json)
  who      NAME [--vendor V]          name on an invoice -> ATT ID + work orders
  hours    ATTUID --month YYYY-MM     timesheet hours, days recorded, missing weekdays
  expected ATTUID --month YYYY-MM     timesheet hours x work order rate

Monthly run
  convert  INVOICES_DIR --work W      PDFs -> Markdown + manifest (step 1)
  render   PDF --out DIR              page images for a scanned invoice
  decide   --work W --month YYYY-MM [--record]   verify extractions, GO / NO / REVIEW (step 3)

Leave it running
  install  [--root DIR] [--at-startup] [--print]   register the watcher with systemd / launchd /
                                                   Task Scheduler, for this OS and this interpreter
  uninstall [--print]                              stop it and delete what install wrote
  status                                           is it registered, and is it running?

As a Claude Code skill
  session-hook                      what Claude is told at session start: flush the inbox in the
                                    background, surface new reports; silent when nothing is new
  hook-install [--print] [--remove] [--settings F]  register (or take out) the SessionStart hook
                                    in Claude Code's settings.json

Exit codes: decide returns 0 only if every invoice is GO; 1 otherwise; 2 = usage or data error.
install / uninstall / status return 0 when the service ended up as asked, 1 when it did not.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

from . import queries, report, timesheet, workorders
from .agent import DEFAULT_AGENT_CMD
from .ledger import LEDGER_NAME, update as update_ledger
from .common import fmt_money, fmt_num
from .config import (Settings, default_config_file, describe_environment, load_settings,
                     write_config_file)
from .convert import convert_folder, render_pages
from .db import connect
from .timesheet import TimesheetError
from .verify import GO, Decision, decide, load_extraction, record


def _json(obj) -> str:
    def conv(o):
        if isinstance(o, Decimal):
            return str(o)
        if isinstance(o, date):
            return o.isoformat()
        raise TypeError(type(o))
    return json.dumps(obj, default=conv, indent=2)


# ------------------------------------------------------------------ loading --
def cmd_ts_load(a, con) -> int:
    r = timesheet.store(con, a.xlsx)
    print(f"loaded {r['month']}: {r['rows_loaded']} daily rows for {r['contractors']} contractors "
          f"({r['period_start']} to {r['period_end']}); {r['rows_excluded']} row(s) dated outside the month "
          f"kept but not counted")
    others = r["files"] - 1
    print(f"  {r['source_file']}: wrote {r['rows_loaded']} row(s) of its own, replacing "
          f"{r['rows_replaced']} already stored; "
          + (f"left {r['rows_kept_from_other_files']} row(s) from {others} other file(s) of "
             f"{r['month']} alone" if others else f"the only file loaded for {r['month']} so far"))
    return 0


def cmd_ts_months(a, con) -> int:
    rows = queries.months(con)
    if a.json:
        print(_json(rows)); return 0
    for r in rows:
        print(f"{r['month']}  {r['period_start']} to {r['period_end']}  {r['rows']:>5} rows  "
              f"{r['files']} file(s): {r['source_files']}  (loaded {r['loaded_at']})")
    return 0


def cmd_wo_ingest(a, con) -> int:
    people = timesheet.all_contractors(con)
    if not people:
        print("note: no timesheet loaded yet, so work orders can't be linked to ATT IDs; run ts-load first",
              file=sys.stderr)
    paths = []
    for p in a.paths:
        paths += sorted(x for x in p.iterdir() if x.suffix.lower() == ".pdf") if p.is_dir() else [p]
    for p in paths:
        action, wo = workorders.ingest(con, p, people)
        detail = ""
        if wo:
            detail = (f"{wo.get('consultant_name')} | {wo.get('vendor')} | {wo.get('currency')} {wo.get('rate')} "
                      f"{wo.get('rate_basis')} | {wo.get('start')} to {wo.get('end')} | {wo.get('status')} | "
                      f"ATT ID {wo.get('attuid') or 'NOT LINKED'} ({wo.get('link_method') or '-'})")
        print(f"{action:10} {p.name}  {detail}")
    print("\nCheck these values against the PDFs, then confirm each record: wo-set ID --confirm")
    return 0


def cmd_wo_list(a, con) -> int:
    orders = workorders.load_all(con)
    if getattr(a, "json", False):
        print(_json([queries._wo_dict(w) for w in orders])); return 0
    print(f"{'ID':>3} {'ATT ID':8} {'CONSULTANT':24} {'VENDOR':30} {'RATE':>6} {'START':10} {'END':10} "
          f"{'STATUS':10} OK  ALIASES")
    for w in orders:
        print(f"{w.id:>3} {w.attuid or '-':8} {w.consultant_name[:24]:24} {(w.vendor or '-')[:30]:30} "
              f"{str(w.rate or '-'):>6} {str(w.start or '-'):10} {str(w.end or '-'):10} {w.status or '-':10} "
              f"{'yes' if w.confirmed else 'no ':3} {', '.join(w.aliases)}")
    return 0


def cmd_wo_set(a, con) -> int:
    workorders.update(con, a.id, attuid=a.attuid, vendor=a.vendor, rate=a.rate, start_date=a.start,
                      end_date=a.end, status=a.status, confirmed=1 if a.confirm else None, add_alias=a.alias)
    return cmd_wo_list(a, con)


# ------------------------------------------------------------------ lookups --
def cmd_who(a, con) -> int:
    r = queries.who(con, a.name, a.vendor)
    if a.json:
        print(_json(r)); return 0
    if r["result"] == "none":
        print(f"no work order for '{a.name}'")
        for t in r["timesheet_matches"]:
            print(f"  but the timesheet has {t['name']} ({t['attuid']})")
        return 0
    print(f"{r['result']}: {a.name} -> {r['attuid'] or ' / '.join(r['candidates'])}  (matched by {r['matched_by']})")
    for w in r["work_orders"]:
        print(f"  work order {w['work_order_id']}: {w['vendor']} | {w['currency']} {w['rate']} {w['rate_basis']} | "
              f"{w['start']} to {w['end']} | {w['status']} | {'confirmed' if w['confirmed'] else 'not confirmed'}")
    return 0


def cmd_hours(a, con) -> int:
    r = queries.hours(con, a.attuid, a.month)
    if a.json:
        print(_json(r)); return 0
    if not r["found"]:
        print(f"{r['attuid']}: no timesheet rows in {a.month}"); return 0
    print(f"{r['attuid']} {r['name']} {a.month}: {fmt_num(r['total_hours'])} hrs "
          f"(regular {fmt_num(r['regular_hours'])}, overtime {fmt_num(r['ot_hours'])}), "
          f"{r['days_recorded']} of {r['weekdays_in_month']} weekdays recorded")
    if r["missing_weekdays"]:
        print("  no time on: " + ", ".join(r["missing_weekdays"]))
    return 0


def cmd_expected(a, con) -> int:
    r = queries.expected(con, a.attuid, a.month)
    if a.json:
        print(_json(r)); return 0
    if r["expected_amount"] is None:
        print(f"{r['attuid']} {a.month}: {r['result']}"); return 0
    print(f"{r['attuid']} {a.month}: {fmt_num(r['total_hours'])} hrs x {fmt_money(r['rate'])} = "
          f"{fmt_money(r['expected_amount'])}  ({r['result']})")
    return 0


# -------------------------------------------------------------- monthly run --
def cmd_convert(a, con=None) -> int:
    manifest = convert_folder(a.invoices, a.work)
    for name, m in manifest.items():
        print(f"{'text ' if m['has_text'] else 'SCAN '} {name}")
    (a.work / "extracted").mkdir(exist_ok=True)
    print(f"\n{len(manifest)} invoice(s). Next: one JSON per invoice in {a.work / 'extracted'}")
    return 0


def cmd_render(a, con=None) -> int:
    for p in render_pages(a.pdf, a.out):
        print(p)
    return 0


MISSING_ORDER = "no work order on record for"      # verify.py's reason, word for word


def agent_reasons(d: Decision, orders: list[workorders.WorkOrder]) -> list[str]:
    """What is worth asking an agent about: the reasons a careful re-read of the invoice could clear.

    An agent only reads values off the invoice, so it cannot add a work order to the database.
    With no work order stored at all, 'no work order on record' follows for every consultant
    whoever they turn out to be, and queueing the invoice for that reason alone would drop it
    out of the report whenever no agent runs. Any other reason stays queued: a misread amount
    or name can still turn a MISMATCH into something else.
    """
    reasons = d.untrusted + d.misread_risk
    if orders:
        return reasons
    return [r for r in reasons if not r.startswith(MISSING_ORDER)]


def cmd_fast(a, con) -> int:
    """Tier 1: convert + rule-based extraction + gate. Writes extractions that verify and a queue
    of invoices that need the agent (tier 2)."""
    from .prefill import prefill
    ts = timesheet.from_db(con, a.month)
    orders = workorders.load_all(con)
    manifest = convert_folder(a.invoices, a.work)
    ext_dir = a.work / "extracted"
    ext_dir.mkdir(exist_ok=True)
    results = prefill(manifest, a.work, a.pulkit, con)
    queue = {}
    for name, m in manifest.items():
        ext = results.get(name)
        if ext is None:
            queue[name] = ["scanned PDF: read the page images"]
            continue
        if "error" in ext:
            queue[name] = [ext["error"]]
            continue
        md_text = Path(m["markdown"]).read_text(encoding="utf-8")
        d = decide(ext, md_text, m["has_text"], m["sha256"], ts, orders, None)
        reasons = agent_reasons(d, orders)
        if reasons:
            queue[name] = reasons
        else:
            (ext_dir / (Path(name).stem + ".json")).write_text(json.dumps(ext, indent=2), encoding="utf-8")
            print(f"tier1  {d.decision:15} {name}")
    for name, why in queue.items():
        print(f"AGENT  {name}  ({why[0]}{' +' + str(len(why) - 1) + ' more' if len(why) > 1 else ''})")
    (a.work / "agent_queue.json").write_text(json.dumps(
        {n: {"markdown": manifest[n]["markdown"], "pdf": manifest[n]["pdf"], "has_text": manifest[n]["has_text"],
             "why": why} for n, why in queue.items()}, indent=2), encoding="utf-8")
    print(f"\n{len(manifest) - len(queue)} settled by rules, {len(queue)} queued for the agent "
          f"({a.work / 'agent_queue.json'})")
    return 0


def cmd_decide(a, con) -> int:
    ts = timesheet.from_db(con, a.month)
    manifest_path = a.work / "manifest.json"
    if not manifest_path.exists():
        raise TimesheetError(f"{manifest_path} not found; run 'convert' first")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    # No work order is a business fact, not a run error: verify.py reports every invoice it
    # cannot price as REVIEW_REQUIRED, so an empty table still produces a full report.
    orders = workorders.load_all(con)

    decisions, shas, errors = [], [], []
    for name, m in manifest.items():
        ext_path = a.work / "extracted" / (Path(name).stem + ".json")
        if not ext_path.exists():
            errors.append(f"{name}: no extraction file ({ext_path.name}); not checked")
            continue
        try:
            ext = load_extraction(ext_path)
        except (ValueError, json.JSONDecodeError) as e:
            errors.append(f"{name}: extraction file is not valid JSON ({e})")
            continue
        ext.setdefault("file", name)
        md_text = Path(m["markdown"]).read_text(encoding="utf-8")
        decisions.append(decide(ext, md_text, m["has_text"], m["sha256"], ts, orders, con))
        shas.append(m["sha256"])

    if a.record:
        for d, sha in zip(decisions, shas):
            record(con, d, sha)

    (a.work / "report.md").write_text(report.markdown(decisions, ts, errors), encoding="utf-8")
    (a.work / "report.csv").write_text(report.to_csv(decisions), encoding="utf-8")
    (a.work / "report.json").write_text(report.to_json(decisions), encoding="utf-8")
    xlsx = a.xlsx or (a.work / "report.xlsx")
    report.to_xlsx(decisions, ts, errors, xlsx)

    # the ledger is updated from the report that was just written, so the two can't disagree;
    # a ledger problem never changes the decision outcome. The watcher passes --no-ledger and
    # folds the ledger itself, once the report is at the path the user will actually open.
    written = None
    if not a.no_ledger:
        ledger_path = a.ledger or Path(xlsx).parent / LEDGER_NAME
        try:
            written = update_ledger(ledger_path, xlsx, a.month)
        except Exception as e:
            print(f"warning: ledger not updated ({e}); the report itself is complete", file=sys.stderr)

    for d in decisions:
        print(f"{d.decision:15} {d.vendor[:28]:28} {d.invoice_number:16} {fmt_money(d.total):>12}  {d.summary}")
    for e in errors:
        print(f"ERROR  {e}")
    print(f"\nReport: {a.work / 'report.md'} (+ .csv, .json)\nExcel:  {xlsx}")
    if written is not None:
        print(f"Ledger: {written}")
    return 0 if decisions and not errors and all(d.decision == GO for d in decisions) else 1


# ------------------------------------------------------------------- parser --
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="invoice_check", description="Check vendor invoices before payment.")
    p.add_argument("--config", type=Path, default=None,
                   help="config file (default: the one in the user config dir, if it exists)")
    p.add_argument("--db", type=Path, help="database file (default: from the config file or the user data dir)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, needs_db=True):
        s = sub.add_parser(name); s.set_defaults(fn=fn, needs_db=needs_db); return s

    s = add("ts-load", cmd_ts_load); s.add_argument("xlsx", type=Path)
    s = add("ts-months", cmd_ts_months); s.add_argument("--json", action="store_true")
    s = add("wo-ingest", cmd_wo_ingest); s.add_argument("paths", type=Path, nargs="+")
    s = add("wo-list", cmd_wo_list); s.add_argument("--json", action="store_true")
    s = add("wo-set", cmd_wo_set); s.add_argument("id", type=int)
    for opt in ("attuid", "alias", "vendor", "rate", "start", "end", "status"):
        s.add_argument(f"--{opt}")
    s.add_argument("--confirm", action="store_true")

    s = add("who", cmd_who); s.add_argument("name"); s.add_argument("--vendor"); s.add_argument("--json", action="store_true")
    for name, fn in (("hours", cmd_hours), ("expected", cmd_expected)):
        s = add(name, fn); s.add_argument("attuid"); s.add_argument("--month", required=True)
        s.add_argument("--json", action="store_true")

    s = add("convert", cmd_convert, needs_db=False); s.add_argument("invoices", type=Path)
    s.add_argument("--work", type=Path, required=True)
    s = add("render", cmd_render, needs_db=False); s.add_argument("pdf", type=Path)
    s.add_argument("--out", type=Path, required=True)
    s = add("fast", cmd_fast); s.add_argument("invoices", type=Path)
    s.add_argument("--work", type=Path, required=True); s.add_argument("--month", required=True)
    s.add_argument("--pulkit", type=Path, help="use another copy of Pulkit's extractor (folder containing invoicing/)")
    s = add("watch", cmd_watch, needs_db=False); s.add_argument("root", type=Path, nargs="?", default=None,
        help="folder to watch; drop files into ROOT/inbox/invoices, timesheets or work_orders "
             "(default: from the config file or the user data dir)")
    s.add_argument("--month", help="timesheet month to check against (default: newest loaded)")
    s.add_argument("--interval", type=float, default=None, help="seconds between folder scans (default 5)")
    s.add_argument("--settle", type=float, default=None,
                   help="seconds a file must stay unchanged before it is read (default 10)")
    s.add_argument("--agent-cmd", default=None,
                   help="command run for each invoice the rules can't settle; {prompt} and {work} are "
                        "filled in (default: Claude Code headless on the Haiku model)")
    s.add_argument("--no-agent", action="store_true", help="don't run an agent; report those invoices unchecked")
    s.add_argument("--agent-workers", type=int, default=None, help="agents run in parallel (default 4)")
    s.add_argument("--agent-timeout", type=float, default=None, help="seconds per agent (default 600)")
    s.add_argument("--record", action="store_true", help="save decisions (duplicate-approval check)")
    s.add_argument("--no-recheck", action="store_true",
                   help="don't re-check earlier invoices when the timesheet or a work order changes")
    s.add_argument("--once", action="store_true", help="one scan, then exit (for scheduled runs)")
    s.add_argument("--drain", action="store_true",
                   help="keep scanning until the inbox is empty (files must still settle), then exit; "
                        "gives up after 10 minutes on files that can't progress, e.g. a missing timesheet")
    s = add("decide", cmd_decide); s.add_argument("--work", type=Path, required=True)
    s.add_argument("--month", required=True, help="timesheet month to check against, YYYY-MM")
    s.add_argument("--record", action="store_true", help="save decisions (enables the duplicate-approval check)")
    s.add_argument("--xlsx", type=Path, help="where to write the Excel results (default WORK/report.xlsx)")
    s.add_argument("--ledger", type=Path,
                   help="cumulative ledger to update (default: LEDGER.xlsx beside the Excel results)")
    s.add_argument("--no-ledger", action="store_true",
                   help="don't update a ledger (the watcher does it itself, from the final report)")
    s = add("config", cmd_config, needs_db=False)
    s.add_argument("--write", action="store_true", help="write a config file with the current settings")

    s = add("install", cmd_install, needs_db=False)
    s.add_argument("--root", type=Path, default=None,
                   help="folder to watch (default: the one in your settings)")
    s.add_argument("--at-startup", action="store_true",
                   help="windows only: start at boot instead of at logon, which needs a command "
                        "prompt run as administrator")
    s.add_argument("--print", action="store_true", dest="show",
                   help="print the service definition and the commands, without writing or "
                        "running anything")
    s = add("uninstall", cmd_uninstall, needs_db=False)
    s = add("status", cmd_status, needs_db=False)

    s = add("session-hook", cmd_session_hook, needs_db=False)
    s = add("hook-install", cmd_hook_install, needs_db=False)
    s.add_argument("--settings", type=Path, default=None,
                   help="Claude Code settings file (default: ~/.claude/settings.json)")
    s.add_argument("--print", action="store_true", dest="show",
                   help="show the entry without writing anything")
    s.add_argument("--remove", action="store_true", help="take the hook back out")
    return p


def cmd_config(a, con=None) -> int:
    """Show where everything lives, and optionally write a config file the user can edit."""
    print(describe_environment())
    print()
    settings = _settings(a)
    print("resolved settings:")
    for key, value in settings.to_dict().items():
        if key == "config_file":
            continue
        print(f"  {key:15} : {value}")
    if a.write:
        path = write_config_file(settings.config_file or default_config_file(), settings)
        print(f"\nconfig file written: {path}")
    else:
        print("\nno config file is in use; write one with:\n"
              "  python -m invoice_check config --write")
    return 0


def cmd_watch(a, con=None) -> int:
    import logging
    from .watcher import WatchConfig, ensure_layout, watch
    settings = _settings(a)
    root = Path(a.root if a.root is not None else settings.root).expanduser()
    ensure_layout(root)
    handlers = [logging.StreamHandler(), logging.FileHandler(root / "watcher.log", encoding="utf-8")]
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers,
                        force=True)
    agent_cmd = None if a.no_agent else (a.agent_cmd or settings.agent_cmd or DEFAULT_AGENT_CMD)
    cfg = WatchConfig(root=root, db=settings.db,
                      interval=a.interval if a.interval is not None else settings.interval,
                      settle=a.settle if a.settle is not None else settings.settle,
                      month=a.month or settings.month, agent_cmd=agent_cmd,
                      agent_workers=a.agent_workers if a.agent_workers is not None else settings.agent_workers,
                      agent_timeout=a.agent_timeout if a.agent_timeout is not None else settings.agent_timeout,
                      record=a.record or settings.record, recheck=not a.no_recheck)
    try:
        watch(cfg, once=a.once or settings.once, drain=a.drain)
    except KeyboardInterrupt:
        logging.getLogger("invoice_check.watch").info("stopped")
    return 0


def _service(a):
    """The service definition for this machine, watching the folder these settings point at.

    The root comes from the settings, so `--root` and INVOICE_CHECK_ROOT and the config file all
    decide it the same way `watch` decides it - one answer for "which folder am I watching".
    """
    from .service import build_service
    settings = _settings(a)
    # the service starts with almost no environment, so the database and config file this
    # command was run with are written into its command line, as absolute paths
    options = ["--db", str(Path(settings.db).absolute())]
    if getattr(a, "config", None):
        options += ["--config", str(Path(a.config).absolute())]
    return build_service(Path(settings.root).absolute(), at_startup=getattr(a, "at_startup", False),
                         options=tuple(options))


def cmd_install(a, con=None) -> int:
    from .service import describe, install
    service = _service(a)
    if a.show:
        print(describe(service))
        return 0
    outcome = install(service)
    print(outcome.text())
    return 0 if outcome.ok else 1


def cmd_uninstall(a, con=None) -> int:
    from .service import uninstall
    outcome = uninstall(_service(a))
    print(outcome.text())
    return 0 if outcome.ok else 1


def cmd_status(a, con=None) -> int:
    from .service import status
    outcome = status(_service(a))
    print(outcome.text())
    return 0 if outcome.ok else 1


def cmd_session_hook(a, con=None) -> int:
    """Print what Claude should know at session start; never fail into the session."""
    from .hook import session_hook
    try:
        text = session_hook(_settings(a))
    except Exception:
        return 0
    if text:
        print(text)
    return 0


def cmd_hook_install(a, con=None) -> int:
    from .hook import claude_settings_file, hook_command, register_hook, remove_hook
    from .watcher import PROJECT
    path = a.settings or claude_settings_file()
    if a.remove:
        print(remove_hook(path))
        return 0
    settings = _settings(a)
    command = hook_command(Path(sys.executable), PROJECT, settings.config_file)
    if a.show:
        print(f"would add to {path}:")
        print(json.dumps({"hooks": {"SessionStart": [
            {"hooks": [{"type": "command", "command": command, "timeout": 60}]}]}}, indent=2))
        return 0
    print(register_hook(path, command))
    return 0


def _settings(a) -> Settings:
    """The settings for this run: config file + environment + command-line flags."""
    overrides = {"db": a.db}
    for name in ("root", "month", "agent_cmd", "interval", "settle", "agent_workers", "agent_timeout"):
        value = getattr(a, name, None)
        if value is not None:
            overrides[name] = value
    for name in ("record", "no_agent", "once"):
        if getattr(a, name, False):
            overrides[name] = True
    return load_settings(getattr(a, "config", None), overrides)


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    try:
        settings = _settings(a)
    except ValueError as e:
        if getattr(a, "cmd", None) == "session-hook":
            return 0                          # a broken config must never fail into a Claude session
        print(f"error: {e}", file=sys.stderr)
        return 2
    if a.db is None:
        a.db = settings.db
    if getattr(a, "cmd", None) == "watch" and a.root is None:
        a.root = settings.root
    con = None
    try:
        if a.needs_db:
            a.db.parent.mkdir(parents=True, exist_ok=True)
            con = connect(a.db)
        return a.fn(a, con)
    except TimesheetError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except ValueError as e:                        # e.g. a broken config file
        print(f"error: {e}", file=sys.stderr)
        return 2
    finally:
        if con is not None:
            con.close()


if __name__ == "__main__":
    sys.exit(main())
