# invoice-check

> **Not a developer?** Read [USER_GUIDE.md](USER_GUIDE.md) — a plain-English manual for setting
> this up and for the daily routine of dropping invoices in a folder.

Checks vendor invoices before payment against the ATT Time Report and the work orders, and gives
each invoice one of three verdicts (the same verdicts and rules as Pulkit's invoice-reconciliation skill):

- **MATCH**: go ahead with payment
- **MISMATCH**: do not pay; hours, rate or amount disagree, with every reason listed
- **REVIEW_REQUIRED**: a person must check it, because something is missing or uncertain:
  - no work order in force (expired or missing)
  - a consultant who isn't in the timesheet or matches two people
  - a scanned invoice, or values that could not be verified
  - overtime

AI only reads invoices it has to; code makes every decision. On real data, a monthly batch takes
about 13 s, and a batch of 200 clean invoices takes 3.3 s with no AI at all. See [TIMINGS.md](TIMINGS.md).

## How it works

```
                          ┌───────────────── database (SQLite, data/recon.db) ─────────────────┐
ATT Time Report .xlsx ──► │ ts-load:   timesheet_days + monthly_hours, per ATT ID per month   │
work order PDFs ────────► │ wo-ingest: work_orders (rate, dates, status, linked to an ATT ID)  │
                          └────────────────────────────────▲───────────────────────────────────┘
                                                           │ every check queries the database
invoice PDFs ─► 1 convert ─► 2 rules read ─► 3 verify ─────┴─► settled ───────────────► 5 decide ─► report
               (Markdown)   (Pulkit's      (numbers on the
                             extractor)     invoice? sums?    misread risk / scan
                                            known person?) ─► 4 agent reads Markdown ─► (same checks)
                                                                                                MATCH / MISMATCH / REVIEW_REQUIRED
```

1. **Convert**: each PDF becomes Markdown. PDFs with no text layer are marked as scanned.
2. **Rules read**: Pulkit's rule-based extractor (bundled in `vendor/pulkit/`) reads every text
   invoice from the PDF layout, in milliseconds.
3. **Verify**: every value it read must appear on the invoice, hours x rate must equal each line,
   the lines must add up to the total, and the consultant must match one work order. An invoice
   is settled here only if none of its results could come from a misread. An expired work order
   or a duplicate approval is a fact, not a misread, so those settle too.
4. **Agent** (only for the rest): the agent reads the invoice Markdown and writes the printed values
   ([`prompts/EXTRACTION.md`](prompts/EXTRACTION.md)). Run one small, fast model per invoice, in parallel.
   Scanned invoices are read from page images and always end as REVIEW_REQUIRED.
5. **Decide**: code only, against the database. Every invoice gets a verdict and a short message:
   - "Yes, pay $13,680.00: 152 hrs x $90.00 = $13,680.00, matches the timesheet and work order."
   - "No: Jordan Lee: invoice bills 168 hrs, timesheet shows 160 hrs (difference 8) (+1 more)"
   - "No, needs review: work order for Maya Rao expired on 2026-03-31"

   The results go to a new Excel file on every run (`report.xlsx`, or the path given with `--xlsx`):
   - **Results:** one row per invoice, with Verdict, Pay? (Yes/No), Message, Vendor, Invoice #,
     Consultant, Timesheet hours, Rate, Expected, Invoiced and Difference. Expected and Difference
     are Excel formulas.
   - **Summary:** counts and amounts per verdict, and where the numbers come from.
   - **Details:** the audit trail: file name, ATT ID, period, invoice hours and rate,
     subtotal/total, work order dates, full reasons and notes.

   The same results are also written as Markdown, CSV and JSON.

   Every report is also folded into **`ROOT/LEDGER.xlsx`**, the cumulative ledger: one row per
   invoice per month with its current verdict, amount, message, which report it came from and
   when it was first checked and last updated. A verdict change never overwrites silently - it is
   appended to the ledger's **History** sheet, so the file is a complete record of what was
   decided and what moved. A manual `decide` writes its ledger beside the `--xlsx` report.

| Check | When it fails |
| --- | --- |
| hours x rate = line amount on every line | MISMATCH |
| invoice **subtotal** = sum of the hours lines (extra charges or a missing line). Tax and adjustments on the payable total are a warning only | MISMATCH |
| billed rate = rate of the work order in force | MISMATCH |
| billed hours = timesheet hours for the consultant's ATT ID (several lines for one person are added together) | MISMATCH |
| invoice amount = timesheet hours x work order rate | MISMATCH |
| same vendor + invoice number already approved (`--record`) | MISMATCH |
| a work order is in force for the whole billing period (expired or missing = can't confirm the rate) | REVIEW_REQUIRED |
| the consultant is in the master timesheet, and matches exactly one person | REVIEW_REQUIRED |
| the invoice period is the timesheet month being checked | REVIEW_REQUIRED |
| overtime in the timesheet, rate not hourly, no rate on file, scanned or unverifiable values | REVIEW_REQUIRED |

When both kinds of problem apply, MISMATCH wins: a wrong amount is reported even if the work
order has also expired.

Warnings, which don't change the verdict:
- duplicate or missing timesheet days
- tax or adjustments on the total
- work order status not "Verified"
- work order record not yet confirmed by a person

## Setup

The same on Windows, macOS and Linux - only the way the virtual environment is activated differs.

```bash
python -m venv .venv
```

- **Windows (PowerShell):** `.\.venv\Scripts\Activate.ps1`
- **Windows (cmd):** `.venv\Scripts\activate.bat`
- **macOS / Linux:** `source .venv/bin/activate`

Then:

```bash
python -m pip install -r requirements.txt
```

Every command below is `python -m invoice_check …`, run with that environment active. The paths are
yours to choose: nothing is hardcoded, see "Where things live (every OS)" below.

## Commands

```bash
DB="--db data/recon.db"

# reference data: when a new month's timesheet or a new / renewed work order arrives
#   a month may be one file or several (per consultant, per vendor, per week) in any order:
#   each load replaces only the (attuid, day) rows that file contains, never the rest of the month
python -m invoice_check $DB ts-load "data/CMPM Report_1001-103126_Final.xlsx"
python -m invoice_check $DB wo-ingest data/work_orders
python -m invoice_check $DB wo-list
python -m invoice_check $DB wo-set 3 --confirm          # after a person checks the record
python -m invoice_check $DB wo-set 4 --attuid ab1234    # link by hand (e.g. two people with one name)

# monthly run
python -m invoice_check $DB fast data/invoices --work work/2026-10 --month 2026-10
#   agent: for each entry in work/2026-10/agent_queue.json, write work/2026-10/extracted/<name>.json
python -m invoice_check $DB decide --work work/2026-10 --month 2026-10 [--record] [--xlsx results/2026-10.xlsx]
#   decide also updates the cumulative ledger: LEDGER.xlsx beside the Excel report (--ledger picks another)

# lookups (add --json for machine-readable output)
python -m invoice_check $DB who "Name On Invoice" --vendor "Vendor"
python -m invoice_check $DB hours ab1234 --month 2026-10
python -m invoice_check $DB expected ab1234 --month 2026-10

# leave it running: registers the watcher with this OS's own scheduler (see "Running it as a service")
python -m invoice_check install                      # --root DIR picks the folder, --print only shows
python -m invoice_check status                       # registered? running? one line
python -m invoice_check uninstall                    # removes the service, keeps the data

# as a Claude Code skill (see "As a Claude Code skill")
python -m invoice_check session-hook                 # what Claude is told at session start (silent when nothing is new)
python -m invoice_check hook-install                 # register the SessionStart hook in Claude's settings
                                                     # --print only shows, --remove takes it out
```

`decide` exits 0 only when every invoice is MATCH, 1 when any is MISMATCH or REVIEW_REQUIRED, and 2 on a data
error such as a timesheet month that hasn't been loaded. `--record` saves the decisions, so an
approved invoice can't be approved again.

## Watch a folder (hands-off)

```bash
python -m invoice_check watch shared/invoice-check            # keeps running; Ctrl+C to stop
```

### How the automatic triggers actually work

There is no magic and no event system: **a long-running process (the watcher) looks at the inbox
folders every few seconds.** Start it once (or install it as a service, see below) and from then on
the only thing a person does is copy files into the inbox.

Three rules turn that into "drop a file and it just happens":

1. **Nothing is read while it is still being written.** A file counts as arrived once its size and
   time stamp have not changed for `--settle` seconds (default 10). A half-copied PDF or a download
   in progress (`~$…`, `.crdownload`, `.part`) is never read.
2. **Reference data is loaded before invoices.** On every scan the watcher loads any new timesheet,
   then any new work order, and only then checks invoices — so a batch is always checked against
   the newest data.
3. **Files dropped together are one batch.** The batch starts only when *no* invoice has arrived for
   `--settle` seconds, so ten invoices copied in together give one report, not ten.
4. **Changed reference data re-checks the month.** The watcher keeps a fingerprint of the data each
   batch was decided against, and re-checks those invoices when it moves. The fingerprint is built
   from the parsed daily rows and the work-order fields - not from the file's bytes or its time
   stamps - so re-saving the Excel from Excel without editing a number re-loads the month and
   changes nothing. `--no-recheck` switches the trigger off.

The timeline with the defaults (scan every 5 s, settle 10 s):

```
  00:00  you copy 3 invoices into inbox/invoices/
  00:05  scan - files still changing, wait
  00:10  scan - files still changing, wait
  00:15  scan - nothing has changed for 10 s -> the batch starts
  00:15    the rules read every invoice (no AI)
  00:16    the agent reads only the invoices the rules could not settle
  00:20    decide -> reports/<run>_<month>.xlsx
```

If the watcher is not running, files simply wait in the inbox and are picked up when it starts
again — nothing is lost, but no report appears until then.

### The layout

It creates this layout and checks it every 5 seconds:

```
shared/invoice-check/
  inbox/timesheets/     drop the month's ATT Time Report (.xlsx/.xlsm/.xls), one file or several
                        -> loaded into the database; each file replaces only its own rows
  inbox/work_orders/    drop new or renewed work orders (.pdf)    -> added to the database
  inbox/invoices/       drop invoices (.pdf)                      -> checked as one batch
  reports/              <run>_<month>.xlsx for every batch        <- open this
  LEDGER.xlsx           every invoice ever checked: current verdict + History of every change
  runs/<run>/           Markdown, extractions, agent logs, report.md/.csv/.json
  processed/            originals, moved here once handled
  watcher_state.json    what was checked and against which data
  watcher.log           what happened and when
```

- A file is only read once it has stopped changing for 10 seconds (`--settle`), so half-copied files and
  temporary files (`~$…`, `.crdownload`, `.part`) are never touched.
- Timesheets load first, then work orders, then invoices. Each invoice is checked against the month it bills
  for (from its file name, `_1101-113026`, or its printed billing period); if that month's timesheet isn't
  loaded yet, it waits in the inbox (with a note in the log) and is checked when it arrives.
- Invoices dropped together become one batch and one report. Each batch: the rules pass, then the agent
  for the invoices the rules can't settle (in parallel), then the decision and the Excel report.
- **An updated timesheet or a new work order re-checks the earlier invoices.** The watcher remembers which
  data each invoice was decided with (`watcher_state.json`); when that data changes, those invoices are
  checked again and **their report is updated in place**, with a Changes sheet saying what moved and why
  (written beside it as `_updated.xlsx` if the report is open in Excel). Turn it off with `--no-recheck`.
- A timesheet file replaces the rows of the people in it over the dates of its `HOURS:` banner, so a
  corrected month removes days it no longer lists, and a weekly file only touches its week.
- Work orders that link to exactly one ATT ID are confirmed automatically. Anything ambiguous (two people
  with the same name, no match) is left unconfirmed for a person to look at, with a warning in the report.
- The agent is Claude Code, headless, on the Haiku model, allowed only to read and write files:
  `claude -p --model haiku --add-dir {work} --allowedTools Read,Write -- {prompt}`. Change it with
  `--agent-cmd` (`{prompt}` and `{work}` are filled in), or use `--no-agent`. Claude Code must be signed in on
  that machine.
- If the agent fails, times out or isn't set up, that invoice is still listed in Results as
  REVIEW_REQUIRED, "could not be read automatically". Nothing is guessed, and the log and
  `runs/<run>/agent_logs/` say why.
- Options: `--month 2026-10` (default: newest loaded timesheet), `--interval`, `--settle`, `--agent-workers`
  (default 4), `--agent-timeout` (default 600 s), `--record`, `--no-recheck`, `--once`
  (one scan, then exit — for scheduled runs), and `--drain` (keep scanning until the inbox is
  empty, waiting for files to settle, then exit; gives up after 10 minutes on files that can't
  progress, e.g. invoices waiting for a timesheet that hasn't arrived).
- **One watcher per folder.** A pid lock (`watcher.lock`) keeps two watchers from working the
  same inbox: a `--once`/`--drain` run yields to a running watcher, and a resident watcher waits
  for a short run to finish instead of exiting. A lock left by a crash is taken over automatically.

### The agent is any program, on any OS

The agent is a command line program that reads a prompt and writes a JSON file. The default is Claude Code,
but `--agent-cmd` (or `agent_cmd` in the config file) takes any command:

| Placeholder | Filled with |
| --- | --- |
| `{prompt}` | the prompt for that invoice |
| `{work}` | the run folder for that batch |
| `{project}` | the folder the code is in |

The command is found with `shutil.which`, so it works the same on Windows (`claude.cmd` is looked up as
`claude.cmd`), macOS and Linux. The prompt is also written to the agent's stdin, so a program that doesn't
take a prompt as an argument works too.

### Where things live (every OS)

Nothing is hardcoded. `python -m invoice_check config` prints the resolved settings:

```bash
python -m invoice_check config                # show where everything is
python -m invoice_check config --write        # write an editable config file
```

| Setting | Meaning | Default |
| --- | --- | --- |
| `db` | the SQLite database | Windows `%LOCALAPPDATA%\invoice-check\recon.db`, macOS `~/Library/Application Support/invoice-check/recon.db`, Linux `~/.local/share/invoice-check/recon.db` |
| `root` | the folder to watch | the same folder, plus `watch` |
| `agent_cmd` | the agent command | Claude Code headless |
| `interval`, `settle` | seconds between scans / before a file is read | 5 / 10 |
| `month` | the timesheet month to check | newest loaded |
| `agent_workers`, `agent_timeout` | parallel agents / seconds each | 4 / 600 |
| `record` | save decisions (duplicate-approval check) | off |

Settings come from, in order: the config file, then `INVOICE_CHECK_*` environment variables
(`INVOICE_CHECK_DB`, `INVOICE_CHECK_ROOT`, `INVOICE_CHECK_AGENT_CMD`, …), then the command-line flags.
The config file is JSON; a relative `db` or `root` in it is relative to the config file's own folder.
The file lives in the OS config dir: `%APPDATA%\invoice-check\config.json` on Windows,
`~/Library/Application Support/invoice-check/config.json` on macOS,
`~/.config/invoice-check/config.json` on Linux. Use `--config` to point at another one.

### Running it as a service

```bash
python -m invoice_check install      # then: status, uninstall, and install --print to review first
```

`install` registers the watcher with whatever scheduler this OS already has, so it starts by itself
and is restarted if it stops. `invoice_check/service.py` is the only module that knows which OS it
is on; it writes the definition, runs the OS's own commands, and reports what each one said. Nothing
needs administrator rights, and no dependency is added.

| OS | Registered as | Definition | Starts |
| --- | --- | --- | --- |
| Linux | a **user** systemd service | `~/.config/systemd/user/invoice-check.service` (`Restart=always`, `RestartSec=10`) | at login; add `loginctl enable-linger` for boot |
| macOS | a launchd agent | `~/Library/LaunchAgents/com.invoice-check.watcher.plist` (`RunAtLoad`, `KeepAlive`) | at login |
| Windows | a scheduled task | *Invoice Check*, held by Task Scheduler | at logon (`--at-startup` → at boot, needs admin) |

Every definition runs `sys.executable -m invoice_check watch <root>` with the project folder as the
working directory: the interpreter running the installer is the virtualenv one that has the
dependencies, and `-m invoice_check` only finds the package from the project folder. Windows uses
`pythonw.exe` when it is there, so no console window is left open. `install --root DIR` overrides the
watched folder; `--print` shows the definition and commands without touching anything, which is also
the fallback when a machine has no scheduler the installer can reach.

Or by hand, which is what `--print` shows you:

- **Linux:** a systemd unit with `ExecStart=/path/to/venv/bin/python -m invoice_check watch /path/to/root`
  and `Restart=always`, or `nohup … &`.
- **macOS:** a launchd agent (`.plist`) with the same `ProgramArguments`, or `nohup … &`.
- **Windows:** Task Scheduler, "At startup", running `pythonw.exe -m invoice_check watch <root>`
  (`pythonw.exe` from the venv's `Scripts` folder, so no console window appears).
- **Scheduled instead of always on:** run with `--once` from cron, launchd or Task Scheduler every few minutes.

The command itself is the same on every OS; only the path to the Python in your virtual environment
differs (`python -m invoice_check watch` after activating it). Get the exact path with
`python -c "import sys; print(sys.executable)"`.

It polls the folders rather than relying on OS file events, so it works the same on Windows, macOS, Linux and
network shares, and needs no extra package. Timing on the October batch: report 2 seconds after the files
settled (plus the agent time for scanned invoices).

## As a Claude Code skill

For an end user who works through Claude Code rather than a terminal, the whole thing ships as
one self-contained skill zip:

```bash
python scripts/build_skill.py            # -> dist/invoice-check-skill.zip (code only, never data)
```

The zip holds one folder, `invoice-check/`, that unzips into `~/.claude/skills/` (or a project's
`.claude/skills/`). It carries the engine, the rules extractor, the extraction prompt,
[`SKILL.md`](SKILL.md) and the user guide. The user then tells Claude *"set up invoice checking"*
and the skill walks the agent through everything: venv + dependencies inside the skill folder,
a watched folder the user chooses (e.g. `Desktop\Invoice Check`), `install` for the background
watcher, and `hook-install` for the session hook. From then on the daily routine is unchanged:
drop files in, open the report — or ask Claude.

Two triggers, one inbox, no always-on machine needed:

- **The watcher service** runs whenever the machine is on and logged in. Files dropped while
  it is off wait safely and are processed at the next logon.
- **The session hook** (`session_hook.py`, registered by `hook-install` into Claude Code's
  `~/.claude/settings.json`) runs whenever the user opens Claude: if files are waiting and no
  watcher holds the lock, it starts a detached `watch --drain` in the background; if a report
  appeared since the last session, it tells Claude the verdict counts so they can be relayed
  without being asked. Nothing pending and nothing new → silent, no tokens spent.

`hook-install --print` shows the exact settings entry without writing; `--remove` takes it out;
`--settings FILE` targets another settings file. The hook command is the venv's Python plus
`session_hook.py`, so it works from any working directory. The hook always exits 0 — a problem
with the invoice check never blocks a Claude session.

## Database

| Table / view | Holds |
| --- | --- |
| `work_orders` | consultant, other names, vendor, rate, start / end date, status, source file, ATT ID link, confirmed flag |
| `timesheet_loads` | one row per loaded **file**: file, period, row counts, when. Keyed `(month, source_sha256)`, so a month can be recorded as several files |
| `timesheet_days` | every daily row, identified by `(month, attuid, day)`, tagged with the file it came from (rows dated outside the month kept, flagged, not counted) |
| `monthly_hours` (view) | regular, overtime and total hours and days recorded per ATT ID per month |
| `processed_invoices` | decisions saved with `--record` (the duplicate check) |

`db.migrate()` runs on every `connect()` and inspects the schema that is actually on disk rather
than trusting a stored version number, because a database written before any version existed has no
version to read. A database from the previous version is upgraded in place, in one transaction:
`timesheet_loads` is rebuilt with the new key, `timesheet_days` is rebuilt without its now-invalid
external key and gains `source_sha256`, and its existing rows get `''` - which file they came from
is no longer known, and an empty value can never match a real file's hash, so those rows are only
replaced by a load that names their exact `(month, attuid, day)`. Nothing is removed and no data is
rewritten.

## Data

Real invoices, work orders, timesheets and the database stay in `data/` and `work/`, which are
git-ignored. Tests use invented data only:

```bash
pip install -r requirements-dev.txt
python -m pytest            # 241 tests, about 25 s
```

`vendor/pulkit/` is the extractor from Pulkit's invoice-reconciliation skill, copied unchanged
apart from example values in its docstrings.
