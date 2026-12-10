---
name: invoice-check
description: Check vendor invoices against the ATT timesheet Excel and work orders before payment, and relay each verdict (MATCH = pay, MISMATCH = do not pay, REVIEW_REQUIRED = a person must check). Use when asked to set up invoice checking, when invoices, work orders or a timesheet are dropped in the watch folders, or when asked about payment verdicts, a consultant's hours, rate or work order.
---

# Invoice payment check

The engine in this folder checks invoices; **code makes every decision**. You set it up,
start checks, and relay reports. Never compute totals, compare against the timesheet, or
decide payment yourself, and never edit an extraction to make an invoice pass.

Conventions used below:
- `SKILL_DIR` = the folder containing this SKILL.md (the engine is `SKILL_DIR/invoice_check/`).
- `PY` = the venv Python: `SKILL_DIR/.venv/Scripts/python.exe` on Windows,
  `SKILL_DIR/.venv/bin/python` on macOS/Linux. Run every command with `SKILL_DIR` as the
  working directory.
- `ROOT` = the watched folder the user chose at setup (from `PY -m invoice_check config`).
  Files go in `ROOT/inbox/{timesheets,work_orders,invoices}`; reports appear in `ROOT/reports/`.

## Setup (once, when the user asks to set up invoice checking)

Do these in order, showing the user what each step did. Ask before changing anything
outside this folder (config file, scheduler, Claude settings).

1. **Python 3.10+**: `python --version` (Windows) or `python3 --version`. If missing, tell the
   user to install it (python.org or `winget install Python.Python.3.12`) and stop.
2. **Environment**: from SKILL_DIR, `python -m venv .venv` (or `python3`), then
   `PY -m pip install -r requirements.txt`.
3. **Claude Code signed in?** `claude --version`. The engine asks headless Claude to *read*
   invoices its rules can't settle; it never asks Claude to judge them. If Claude is not
   signed in, say so: those invoices will be listed as REVIEW_REQUIRED until it is
   (`claude` then `/login`). Setup can continue.
4. **Choose ROOT with the user.** Suggest somewhere visible, e.g. `Desktop/Invoice Check`.
   Then `PY -m invoice_check config --write`, and in the file it names set `"root"` to the
   chosen folder (absolute path; leave the other keys alone).
5. **Background watcher**: `PY -m invoice_check install` — registers with the OS scheduler
   (Windows: Task Scheduler at logon, no admin). It runs only while the machine is on; files
   dropped while it is off wait safely in the inbox. Verify with `PY -m invoice_check status`.
   If install reports no reachable scheduler, use `install --print` and follow its manual
   instructions, or fall back to on-demand checks (below).
6. **Session hook (ask first)**: `PY -m invoice_check hook-install` — whenever the user opens
   Claude, waiting files are checked in the background and new reports are announced in the
   session. `hook-install --print` shows the entry first; `--remove` takes it out.
7. **Prove it**: `PY -m invoice_check config` shows the resolved paths. Tell the user the
   three inbox folders and the reports folder, and the daily routine: drop files in, open
   the newest Excel in ROOT/reports (or ask you).

## Daily operation

- **"Check now" / "anything waiting?"**: `PY -m invoice_check watch --drain` (foreground;
  waits for dropped files to settle, checks them, exits when the inbox is empty). If the
  watcher service is running it already does this on its own — a drain run simply yields to it.
- **"Status"**: `PY -m invoice_check status`, plus the newest `ROOT/reports/*.xlsx`. For
  "where do we stand overall?", read `ROOT/LEDGER.xlsx` instead: one row per invoice ever
  checked (current verdict, amount, message, report), newest month on top, with a History
  sheet of every verdict change. Never edit the ledger; it is updated from reports only.
- **Relay results**: read the newest report's **Results** sheet with the venv's openpyxl
  (write a small script file and run it with PY; columns: Verdict, Pay?, Message, Vendor,
  Invoice #, Consultant). Reply in a few lines: counts and amounts per verdict, then each
  invoice's message as the report writes it. For REVIEW_REQUIRED say what a person must
  supply (a renewed work order, a readable copy of a scan, which of two same-named people).
  Don't guess outcomes. `ROOT/runs/<run>/report.md` has the same results in Markdown.
- **New reference data**: the watcher loads timesheets and work orders by itself. Outside a
  watched folder: `PY -m invoice_check ts-load REPORT.xlsx`, `PY -m invoice_check wo-ingest
  DIR_OR_PDFS`, then show `wo-list` and confirm records with `wo-set ID --confirm`.
- A corrected timesheet or new work order re-checks earlier invoices and updates their
  report in place (a Changes sheet says what moved). Re-saving an unchanged Excel changes
  nothing.

## Manual run (no watcher, e.g. a one-off folder of invoices)

1. `PY -m invoice_check --db DB fast INVOICES_DIR --work W --month YYYY-MM`
   — prints `tier1` for settled invoices, `AGENT` for the rest; queue in `W/agent_queue.json`.
2. For each queued invoice: read `prompts/EXTRACTION.md`, read its `markdown` path (for
   `has_text: false` run `PY -m invoice_check render PDF --out W/images` and read the images),
   and write the printed values to `W/extracted/<pdf name without .pdf>.json`. Copy what is
   printed; never compute. Use a small fast model per invoice, in parallel, read/write only.
3. `PY -m invoice_check --db DB decide --work W --month YYYY-MM` — add `--record` only when
   the user confirms this is the real payment run. If a value "does not appear on the
   invoice", re-read that one invoice once; if still unclear, leave it REVIEW_REQUIRED.
4. Relay `W/report.xlsx` and `W/report.md` as above.

## Questions about people, hours and rates

Use the lookups; don't open the timesheet or work-order files.

```bash
PY -m invoice_check --db DB who "Name" --vendor "Vendor" --json
PY -m invoice_check --db DB hours ATTUID --month YYYY-MM --json
PY -m invoice_check --db DB expected ATTUID --month YYYY-MM --json
```

## When something looks wrong

Read `ROOT/watcher.log` (last lines) before guessing:

| Symptom | Meaning / fix |
| --- | --- |
| invoice waits in inbox, log says "waits for the YYYY-MM timesheet" | that month's Excel hasn't arrived; drop it in `inbox/timesheets/` |
| "agent command not found" / "Not logged in" | Claude Code missing or signed out; until fixed, those invoices are REVIEW_REQUIRED |
| "could not be read automatically" in a report | scanned or unclear invoice; ask for a text PDF, or read it yourself via the manual run |
| report says work order expired | a fact, not a bug: a renewal covering the period is needed before payment |
| nothing in the log at all | watcher not running: `PY -m invoice_check status`, then `install` or `watch` |
| file sits in inbox > 1 min | still copying, or locked by another program; close it and copy again |
