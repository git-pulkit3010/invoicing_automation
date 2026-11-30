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

**If the month's timesheet has not been dropped in yet**, the invoices wait in the inbox and the log
says so. Drop the timesheet into `inbox/timesheets/` and the waiting invoices are picked up
automatically — you do not have to move them.

**If a work order arrives later**, drop it into `inbox/work_orders/`. The invoices that were
waiting on that work order are checked again automatically, and a new report appears.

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
against. When the timesheet changes, it **checks those invoices again** and writes a **new** report.

The old report stays where it is, so you still have the original decision. The newest report in
`reports/` is always the current one.

> **One thing to know:** re-checking sends the affected invoices to Claude again, because a
> corrected timesheet can change what an invoice *should* say. If you correct a timesheet often,
> this adds up. Re-checking can be switched off — see section 10.

---

## 8. Making it run automatically every day (set up once)

Right now the watcher stops when you close the terminal or reboot. To have it start by itself:

| Computer | What to do |
| --- | --- |
| **Windows** | Open **Task Scheduler** → *Create Task* → **Triggers** tab → *At startup* → **Actions** tab → *Start a program* → Program: `C:\Users\you\path\to\project\.venv\Scripts\pythonw.exe` (use `pythonw.exe` so no black window appears), Arguments: `-m invoice_check watch`, *Start in*: your project folder. Then **General** tab → tick *Run whether user is logged on or not*. |
| **macOS** | Ask IT, or use a `launchd` agent. |
| **Linux** | A `systemd` service: `ExecStart=/full/path/to/project/.venv/bin/python -m invoice_check watch`, with `Restart=always`. |

To find the exact path to your Python, run:

```bash
python -c "import sys; print(sys.executable)"
```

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
