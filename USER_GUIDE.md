# Invoice Payment Check — User Guide

**For anyone who checks invoices before paying them. No programming knowledge needed.**

This tool reads your consultants' invoices and tells you which ones to pay, which ones **not** to
pay, and which ones a person needs to look at. You do one thing: **put the files in a folder.**
Everything else happens on its own.

---

## 1. What actually happens

```
   YOU DROP FILES IN          THE TOOL DOES THE REST              YOU OPEN ONE FILE
   ─────────────────          ──────────────────────              ─────────────────
   invoice PDF        ──┐
   work order PDF     ──┤   ┌──────────────────────────┐
   timesheet Excel    ──┼──►│  waits for the files to   │
                       │   │  stop changing, then:     │
                       │   │   1. reads the timesheet  │
                       │   │   2. reads the work order │
                       │   │   3. checks every invoice │
                       │   │   4. writes a report      │
                       │   └──────────────────────────┘
                       │              │
                       └──────────────┴──►  reports/…xlsx  ──►  "pay" / "don't pay" / "check"
```

There are **three folders you put things in**, and **one folder you open**:

| You put files in | What the file is |
| --- | --- |
| `inbox/timesheets/` | The month's ATT Time Report (Excel). Drop it once per month, and again whenever it is corrected. |
| `inbox/work_orders/` | Work order / contract PDFs. Drop them whenever a new or renewed one arrives. |
| `inbox/invoices/` | The invoices to be paid (PDF). This is the folder you use most. |

| You open this | What you get |
| --- | --- |
| `reports/` | One Excel file per batch, with a row per invoice saying **Pay / Don't pay / Needs review**. |
| `LEDGER.xlsx` | One file listing **every invoice ever checked** and its current verdict, with a History tab recording every change. This is the "where do we stand?" file. |

Everything else (`runs/`, `processed/`, `watcher.log`) is the tool's own working space. You never
need to open it, but `watcher.log` is where you look if something seems to have gone wrong.

---

## 2. The one thing that has to be running

The automation is a small program called **the watcher**. It sits on your computer, looks at the
three inbox folders every few seconds, and does the work when something appears.

**You start it once.** After that, you can leave it running for days.

| Situation | What you do |
| --- | --- |
| You want to try it now | Open a terminal in the project folder and run the start command (section 4). Leave the window open. |
| You want it to run every day, even after you reboot | Install it as a service (section 8). You do this once too. |

If the watcher is **not running**, files you drop into the inbox simply wait there. Nothing is lost
— they are picked up as soon as the watcher starts again. But no report is produced until then.

---

## 3. What you need first

1. **Python 3.10 or newer** — check by opening a terminal and typing `python3 --version`
   (on Windows type `python --version`).
2. **Claude Code**, signed in, because the tool asks Claude to read invoices that its own
   arithmetic cannot settle. Check it is working by typing `claude --version` in a terminal.
   - Ask your IT team or the person who set this up if you are not sure about this step.
3. **This project folder**, with the code in it.

> **A note on the agent.** The tool decides every payment itself — it never asks Claude whether an
> invoice is correct. Claude is only used to *read values off* invoices (the hours, the rate, the
> totals) when the automated arithmetic cannot be trusted. If Claude is not available, those
> invoices are still listed in the report, marked "needs review". Nothing is ever guessed.

---

## 4. Setting it up (once)

> **Use Claude Code? You can skip this whole section.** Ask the person who set this up for the
> `invoice-check-skill.zip`, unzip it into your Claude skills folder (`~/.claude/skills/`, on
> Windows `C:\Users\you\.claude\skills\`), and tell Claude: *"set up invoice checking"*. It does
> every step below for you, asks where you want the folders, and can also tell you about new
> reports whenever you open Claude. The rest of this guide works the same either way.

### Step 1 — Open a terminal in the project folder

- **Windows**: right-click the project folder → *Open in Terminal* (or *Open with → Windows Terminal*).
- **macOS**: right-click the folder → *Services → New Terminal at Folder*.
- **Linux**: right-click → *Open in Terminal*.

### Step 2 — Create the environment and install the tool

Type this and press Enter:

```bash
python3 -m venv .venv
```

Now activate it — **this part is different on each computer**:

| Computer | Type this |
| --- | --- |
| Windows (PowerShell) | `.\.venv\Scripts\Activate.ps1` |
| Windows (Command Prompt) | `.venv\Scripts\activate.bat` |
| macOS / Linux | `source .venv/bin/activate` |

You should see `(.venv)` appear at the start of the line. That means it worked.

Then install the tool:

```bash
python -m pip install -r requirements.txt
```

### Step 3 — Check it works

```bash
python -m invoice_check config
```

You should see a short list showing where everything lives. **This is your proof the setup
succeeded.** Nothing else to configure — the paths are worked out for your operating system
automatically.

### Step 4 — Choose where the folders live

By default the folders are created inside your user profile (for example
`C:\Users\you\AppData\Local\invoice-check\watch` on Windows). If you would rather have them
somewhere obvious, like a folder on your Desktop, run:

```bash
python -m invoice_check config --write
```

Then open the file it tells you about, change the `"root"` line to the folder you want, and save it.
Example:

```json
{
  "root": "C:/Users/you/Desktop/Invoice Check"
}
```

Everything else in that file can be left alone.

### Step 5 — Start the watcher

```bash
python -m invoice_check watch
```

It prints something like:

```
watching C:\Users\you\AppData\Local\invoice-check\watch\inbox (every 5.0s, files must be
unchanged for 10.0s); database ...\recon.db; agent: claude -p --model haiku ...
```

**Leave this window open.** That is the whole daily routine: drop files in, open the report.

---

## 5. Your daily routine

1. **Drop the invoices** into `inbox/invoices/`.
   Copy them in. Do not rename them. Half-copied files are ignored automatically, so a slow
   network copy is safe.
2. **Wait.** Usually about 15 seconds. A batch is only checked once no new file has arrived for
   10 seconds, so ten invoices dropped together become **one** batch and **one** report — not ten.
3. **Open the newest file in `reports/`.** It is named like `20261130-010237_2026-10.xlsx`
   (date and time it ran, then the month it checked).
4. **Read the verdicts** (see the next section). Pay the "Yes" ones.

**Files can arrive in any order.** Each invoice is checked against the month it bills for, read
from its file name (`..._1101-113026.pdf` is November 2026) or from the billing period printed on
it. If that month's timesheet has not been dropped in yet, the invoice waits in the inbox and the
log says `... waits for the 2026-11 timesheet`. Drop the timesheet into `inbox/timesheets/` and the
waiting invoices are picked up automatically — you do not have to move them. A November invoice is
never checked against October's hours.

**If a work order arrives later**, drop it into `inbox/work_orders/`. The invoices that were
waiting on that work order are checked again automatically, and **their existing report is
updated** (see section 7).

---

## 6. Reading the report

The Excel file has three tabs. You only need the first one.

**Results** — one row per invoice:

| Column | Meaning |
| --- | --- |
| **Verdict** | `MATCH`, `MISMATCH` or `REVIEW_REQUIRED` |
| **Pay?** | `Yes` or `No` |
| **Message** | A sentence in plain English saying why |
| Invoice #, Vendor, Consultant | Who and which invoice |
| Timesheet hours, Rate, Expected, Invoiced, Difference | The numbers behind the verdict |

**Summary** — totals: how many invoices to pay, how much, how many need review.

**Details** — the audit trail, if anyone asks "why did you say that?".

### The three verdicts

| Verdict | What it means | What you do |
| --- | --- | --- |
| **MATCH** — "Yes, pay $13,680.00: 152 hrs × $90.00 = $13,680.00, matches the timesheet and work order." | The hours, the rate and the amount all agree with the timesheet and the work order. | **Pay it.** |
| **MISMATCH** — "No: invoice bills 168 hrs, timesheet shows 160 hrs (difference 8)" | The invoice disagrees with the record. Every reason is listed. | **Do not pay.** Send it back to the consultant or investigate. |
| **REVIEW_REQUIRED** — "No, needs review: work order for Maya Rao expired on 2026-03-31" | Something is missing or uncertain — an expired work order, a scanned invoice, overtime, a name that matches two people. | **A person must look.** The message says exactly what is needed. |

### The ledger — every invoice, one file

Each batch report covers the invoices of that batch. **`LEDGER.xlsx`**, sitting beside the
`reports/` folder, covers everything: one row per invoice per month with its **current** verdict,
the amount, the plain-English message, which report it came from, and when it was first checked
and last updated. Newest month on top.

When a corrected timesheet or a new work order changes a verdict, the ledger row is updated —
and the change is written to the **History** tab (when, which invoice, what it was, what it is
now, which report caused it). Nothing is ever silently overwritten: the ledger is the payment
evidence for the whole folder, month after month. If it is open in Excel when an update comes,
the update is written beside it as `LEDGER_updated.xlsx` and folded in next time, exactly like
the batch reports.

**If you see REVIEW_REQUIRED, the tool is not saying "no".** It is saying "I could not prove this
one either way, here is what I am missing". The most common reasons and what fixes them:

| The message says | What to do |
| --- | --- |
| "no work order on record for …" | Drop the work order PDF into `inbox/work_orders/`. It is re-checked automatically. |
| "work order for … expired on …" | The contract ended before the billing period. Ask for a renewal. |
| "could not be read automatically" | The invoice is a scan (a picture of a page). Ask for a text PDF. |
| "overtime …" | Overtime needs a human decision; it is never auto-approved. |
| "matches two people" | Two consultants have the same name. Someone must say which one it is. |

---

## 7. What happens when you drop a corrected Excel

You do not need to do anything else. The tool remembers which data each invoice was decided
against. When the timesheet changes, it **checks those invoices again** and **updates the same
report** — there is still one report per batch, never a second copy.

- Invoices whose verdict changed get `[updated <date time>]` at the start of their message.
- A **Changes** sheet in the report lists every change: when, why, which invoice, what it was and
  what it is now. Nothing is lost: the original decision is on that sheet.
- If the report is **open in Excel** when the update comes, Windows won't let it be replaced, so
  the update is written beside it as `<name>_updated.xlsx` and the log says so. Close the report;
  the next update replaces the original and removes the `_updated` copy.

> **One thing to know:** re-checking sends the affected invoices to Claude again, because a
> corrected timesheet can change what an invoice *should* say. If you correct a timesheet often,
> this adds up. Re-checking can be switched off — see section 10.

**Re-saving is not correcting.** Dropping the same file in again, or opening it in Excel and saving
it without changing an hour, is *not* a correction and does not re-check anything: the tool compares
the hours themselves, not the file they travelled in or the moment you copied it across. Nothing new
appears in `reports/`, and `watcher.log` says `timesheet reloaded, data unchanged ... nothing was
re-checked` so you can see that it looked and found nothing to do.

### One month can arrive as several files

You do not have to put a month into a single Excel. Drop in one file per person, one per vendor, one
per week, or one for the whole month — and in any order. Each file replaces **only the rows it
contains**, and every other row for that month is left alone. Two people's files add up; the second
one does not delete the first.

That works because a row is identified by *who* and *which day*, not by which file it came in. So:

| You drop in | What happens |
| --- | --- |
| a whole month, then a corrected whole month | the correction **is** the month — including days it leaves out, which are removed |
| a whole month, then a corrected file for **one person** | that person's month comes from the correction (days it leaves out are removed); everyone else keeps the month-wide file |
| a whole month, then a file for **one week** | that week is replaced; the rest of the month stays |
| one file per person | everyone is there together |
| the same file again | nothing changes at all |

`ts-months` shows how many files a month came from, and `watcher.log` says it for each file, e.g.
`tomas.xlsx: wrote 20 row(s) of its own, replacing 0 already stored; left 19 row(s) from 1 other
file(s) of 2026-10 alone`.

**How it decides:** a file speaks for **the people in it, over the dates in its `HOURS:` banner**.
So a corrected file for October (`HOURS: 10/1/2026 - 10/31/2026`) replaces those people's whole
October, and a day that shouldn't be there disappears. A weekly file (`HOURS: 10/1/2026 -
10/7/2026`) only touches that week. A person who isn't in the file at all is left alone.

---

## 8. Making it run automatically every day (set up once)

Right now the watcher stops when you close the terminal or reboot. One command sets it up so it
starts by itself and keeps running:

```bash
python -m invoice_check install
```

Run it **with your environment active** (the same way you ran `watch` in section 4), from the
project folder. It works out which kind of computer you are on and uses that computer's own
built-in scheduler — it does not install any extra program, and it does **not** ask for
administrator rights.

It prints exactly what it did and which file it wrote, so you can always see what changed:

| Computer | What it sets up | Where it writes |
| --- | --- | --- |
| **Windows** | A scheduled task named *Invoice Check*, started when you sign in (and right away) | Task Scheduler, from `%LOCALAPPDATA%\invoice-check\invoice-check-task.xml` |
| **macOS** | A launchd agent, started when you log in | `~/Library/LaunchAgents/com.invoice-check.watcher.plist` |
| **Linux** | A *user* systemd service, started when you log in | `~/.config/systemd/user/invoice-check.service` |

Whichever it is, the watcher is started with the Python from **your** environment (the one that has
the programs it needs), from the project folder, pointed at **your** folders and **your** database
(and config file, if you used `--config`), and it restarts itself if it ever stops. On Windows the
task has no time limit and keeps running on battery; on macOS and Linux it gets the `PATH` you
installed from, so it finds `claude` the same way your terminal does.

Two more commands:

```bash
python -m invoice_check status      # is it set up, and is it running?
python -m invoice_check uninstall   # take it back out; your files and reports stay put
```

`uninstall` only removes the "start automatically" part. The invoices you dropped in, the reports
and the records are never touched.

### Two things worth knowing

**On Linux**, the service starts when you *log in*. If this is a server that nobody logs in to, tell
it to run your services all the time:

```bash
loginctl enable-linger your-username
```

**On Windows**, if you want it running from the moment the machine boots — before anyone signs in —
use `python -m invoice_check install --at-startup`. That one *does* need administrator rights, so
open the terminal with "Run as administrator" first. The normal way (at sign-in) does not. Running
before anyone signs in, it can't see mapped drive letters such as `S:\`: point it at a local folder
or a `\\server\share\...` path instead.

### Checking first, or doing it by hand

To see exactly what would happen, without the tool touching anything:

```bash
python -m invoice_check install --print
```

That prints the service file and the commands, which you can copy and do yourself. Use it if the
installer reports that your computer has no scheduler it can talk to (some older or locked-down
machines, or a company laptop where IT has switched it off) — it prints what failed and what to run
instead of stopping with an error.

If the installer cannot run at all, here are the manual instructions.

<details>
<summary><b>Windows — Task Scheduler, by hand</b></summary>

1. Find your Python:

   ```bash
   python -c "import sys; print(sys.executable)"
   ```

2. Open **Task Scheduler** → *Create Task*.
3. **General** tab: give it a name, and tick *Run whether user is logged on or not* if you want it
   to work before you sign in.
4. **Triggers** tab → *New* → *At startup* (or *At log on*).
5. **Actions** tab → *New* → *Start a program*:
   - Program: the path from step 1, but ending in `pythonw.exe` instead of `python.exe`
     (`pythonw` opens no black window). For example
     `C:\Users\you\path\to\project\.venv\Scripts\pythonw.exe`.
   - Arguments: `-m invoice_check watch`
   - **Start in**: your project folder — this one matters, the tool is found from there.
6. **Conditions** tab: untick *Start the task only if the computer is on AC power* (otherwise a
   laptop on battery never starts it, or stops it when unplugged).
7. **Settings** tab: untick *Stop the task if it runs longer than 3 days*, and tick *If the task
   fails, restart every 1 minute*. The watcher is meant to run for weeks.
8. OK, then *Run* it once to test it.

</details>

<details>
<summary><b>macOS — launchd, by hand</b></summary>

Save this as `~/Library/LaunchAgents/com.invoice-check.watcher.plist`, with your own paths:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.invoice-check.watcher</string>
  <key>ProgramArguments</key>
  <array>
    <string>/path/to/project/.venv/bin/python</string>
    <string>-m</string><string>invoice_check</string><string>watch</string>
    <string>/path/to/watched/folder</string>
  </array>
  <key>WorkingDirectory</key><string>/path/to/project</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/path/to/watched/folder/watcher.log</string>
  <key>StandardErrorPath</key><string>/path/to/watched/folder/watcher.log</string>
</dict>
</plist>
```

Then `launchctl load -w ~/Library/LaunchAgents/com.invoice-check.watcher.plist`.
`KeepAlive` must be written as `<true/>` — if you put `true` in quotes it is read as a name, not as
"keep it running". To undo: `launchctl bootout gui/$(id -u)/com.invoice-check.watcher`.

</details>

<details>
<summary><b>Linux — systemd, by hand</b></summary>

Save this as `~/.config/systemd/user/invoice-check.service`, with your own paths:

```ini
[Unit]
Description=Invoice payment check watcher
After=network-online.target

[Service]
Type=simple
WorkingDirectory="/path/to/project"
ExecStart="/path/to/project/.venv/bin/python" -m invoice_check watch "/path/to/watched/folder"
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
```

Then:

```bash
systemctl --user daemon-reload
systemctl --user enable --now invoice-check
```

</details>

**On any computer**, if you would rather it run every few minutes than all the time, schedule
`python -m invoice_check watch --once` instead — cron on Linux/macOS, Task Scheduler on Windows.

**If you use Claude Code**, there is a second trigger you can add once:
`python -m invoice_check hook-install`. From then on, whenever you open Claude, it checks the
inbox in the background and tells you if a new report is waiting — so even without the service,
opening Claude is enough to get your files checked. `hook-install --remove` takes it back out.

---

## 9. If something goes wrong

**Nothing appears in `reports/`.**
Open `watcher.log` in the watched folder — the last lines say what happened. The most common
causes:

| What the log says | What it means | What to do |
| --- | --- | --- |
| "invoice(s) waiting: no timesheet loaded yet" | The month's timesheet has not been dropped in. | Put it in `inbox/timesheets/`. The invoices wait safely. |
| "agent command not found on PATH: claude" | Claude Code is not installed or not signed in on this machine. | Install and sign in to Claude Code, then restart the watcher. Until then the invoices are listed as needing review. |
| "agent timed out after 600 s" | Claude took too long. | Check your internet connection. The affected invoices are listed as needing review; drop them in again after the problem is fixed. |
| "the rules pass failed" | Something in the file could not be read. | The report still lists every invoice in that batch as needing review, with the reason. |
| Nothing at all in the log | The watcher is not running. | Start it again (section 4, step 5). |

**A file is still sitting in the inbox.**
It is probably still being copied. The tool waits 10 seconds after the last change before it
reads anything, and ignores temporary files (`~$…`, `.crdownload`, `.part`). If it is still there
after a minute, the file may be locked by another program — close it and copy it again.

**You want to start over.**
Stop the watcher (Ctrl+C), delete the watched folder, and start again. Nothing else is affected.

---

## 10. Settings you might want to change

Run `python -m invoice_check config` to see the current settings, and
`python -m invoice_check config --write` to create a file you can edit.

| Setting | What it does | Default |
| --- | --- | --- |
| `root` | Where the folders are. | A folder in your user profile. |
| `db` | Where the tool keeps its records. | Next to the folders. |
| `agent_cmd` | The program that reads invoices Claude cannot. | Claude Code. |
| `interval` | Seconds between folder checks. | 5 |
| `settle` | Seconds a file must stay unchanged before it is read. | 10 |
| `record` | Save decisions so the same invoice cannot be approved twice. | off |
| `month` | Always check this month, instead of the newest one loaded. | newest loaded |

Two command-line switches are useful now and then (add them to the end of the start command):

- `--once` — handle what is waiting, then exit. Useful if you would rather run the watcher from a
  scheduled task every few minutes instead of leaving it running.
- `--no-recheck` — do not re-check earlier invoices when the timesheet changes. Use this if
  correcting a timesheet is rare and you want to avoid the extra Claude usage.

---

## 11. Questions people ask

**Does it pay anything automatically?**
No. It produces a report. A person still decides what gets paid. It also never tells Claude whether
an invoice is correct — the payment decision is made by the tool's own rules.

**What if I make a mistake and drop a wrong file in?**
Move it out of the inbox while the watcher is stopped, then delete it from `processed/`. If it was
already checked, its row stays in the report that was already written — reports are never changed
after the fact.

**Can two people use it at once?**
Yes, but not on the same folder at the same time — one watcher per folder. Different machines can
each have their own folder.

**What if the computer is off when I drop files in?**
The files wait for the next time the watcher starts. Nothing is lost.

**Can I see what it did?**
Yes — `watcher.log` records every action, and `runs/<batch>/` keeps the Markdown conversion of
every invoice, the extractions, the Claude logs and the report in every format (Excel, PDF-ready
Markdown, CSV and JSON).

**Who needs to read this guide?**
Whoever drops the files in. They do not need to know anything about Python, and they never need to
open a terminal once the watcher is running as a service.
