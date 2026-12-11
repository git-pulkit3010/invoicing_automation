---
name: invoice-reconciliation
description: Reconcile vendor invoices against the CompNova master timesheet and signed work orders. Use when an invoice PDF appears in the invoices folder, when asked to verify what a consultant billed, when asked to check an invoice against hours or a contracted rate, or to explain why an invoice does not match the hours recorded in the master Excel.
---

# Invoice reconciliation

You are the **orchestrator**. The business logic lives in Python, in
`invoicing/`. You decide *what* to reconcile and *how* to explain the result;
the scripts decide *what the numbers are*.

**Never do the arithmetic yourself.** Do not add up hours, do not multiply an
hourly rate, do not decide on your own that an invoice "looks right". Every
figure in your answer must come from a script you ran. If you need a figure
that no script produces, add it to the Python core and re-run it.

**Never open a PDF.** The pipeline renders every document to Markdown for
you. The Markdown is smaller than a page and it is plain text.

## Step one: the user drops everything in one folder

The user does **not** sort documents by hand. Everything -- invoices, work
orders, the master timesheet -- goes into `inbox/`, and the sorter decides
what each file is:

```bash
python scripts/run_pipeline.py sort-inbox --dry-run   # show the plan first
python scripts/run_pipeline.py sort-inbox             # then move the files
```

The sorter reads each document's wording, not its file name, and moves it to
`invoices/`, `work_orders/` or the master-Excel slot. Every decision comes
back with its evidence. Read the JSON it prints and report anything it left
behind:

* `duplicates` -- an identical file is already in the destination. The file
  stays in the inbox; tell the user, do not move it.
* `unsorted` -- the document could not be placed with evidence (wrong file
  type, or it reads as both an invoice and a work order). It is in
  `inbox/_unsorted/`. **Do not guess** -- say what blocked it.

Run `ingest` after a work order or the master workbook has been sorted in,
because those change the reference data.

## The fast path (one command, one answer)

```bash
python scripts/run_pipeline.py reconcile "invoices/Edge Centric_Chaitanya Motupalli_1001-103126.pdf"
```

`run_pipeline.py` is the entry point that knows where the data lives and
which interpreter holds the dependencies, so the command above works from any
working directory and on any machine the skill is installed on. If you are
inside the project folder and the virtual environment is active, the plain
commands work too:

```bash
.venv/bin/python scripts/reconcile_invoice.py "invoices/Edge Centric_Chaitanya Motupalli_1001-103126.pdf"
```

That prints one JSON object -- the **brief** -- with the verdict, the three
numbers that produced it (timesheet hours, contracted rate, amount), the
reasons and any warnings. It also writes, next to the brief:

| File | What it is | When to read it |
| --- | --- | --- |
| `output/<invoice>.brief.json` | the same brief | when you need it again |
| `output/<invoice>.md` | the report a human reads | when you are asked for a report |
| `output/<invoice>.json` | full result + extraction + audit trail | when a number is in doubt |
| `output/<invoice>.source.md` | the invoice itself, as Markdown | when you need to see the document |

Read the brief. Only open `source.md` when the brief does not explain a
finding. Do not read `output/<invoice>.json` unless you are asked for the
audit trail -- it is ten times longer than the brief.

## Batches

```bash
python scripts/run_pipeline.py reconcile-all          # every invoice in invoices/
```

One process, one JSON document on stdout, one brief per invoice. Use this
when several invoices land at once; it is much cheaper than one command per
invoice.

## Two workflows

| Workflow | When it runs | Command |
| --- | --- | --- |
| Intake | Whenever the user drops files in `inbox/` | `python scripts/run_pipeline.py sort-inbox` |
| Reference-data ingestion | Only when the master Excel or a work order changes | `python scripts/run_pipeline.py ingest` |
| Invoice reconciliation | Every time a new invoice appears | `python scripts/run_pipeline.py reconcile <file>` |
| Expired work order | When a verdict says no work order is in force | `python scripts/run_pipeline.py verify-work-order <id> --year Y --month M --invoice <file>` |
| Work order extension | Only after `verify-work-order` says `verified` | `python scripts/run_pipeline.py extend-work-order <id> --year Y --month M --invoice <file> --approved-by <name>` |
| 28-day cycle detection | When asked who is on a 28-day cycle | `python scripts/run_pipeline.py detect-cycles` |
| 28-day confirmation | After a human confirms a detection | `python scripts/run_pipeline.py confirm-cycle <id>` |
| Final Excel | When asked for the reconciliation workbook | `python scripts/run_pipeline.py export-excel` |

Ingestion re-reads only the files that actually changed, so it is cheap
enough to run whenever you are unsure whether the reference data is current.
Use `--force` to re-read everything.

## Reading the status

* `MATCH` -- the hours and the rate agree with the timesheet and the work
  order. Say so, quote the hours, the rate and the amount, and stop.
* `MISMATCH` -- one of the three does not agree. The `reasons` list says
  which. Explain it in plain language and quote the discrepancy.
* `REVIEW_REQUIRED` -- something is missing or uncertain. **Do not guess.**
  Say what is missing and what a human needs to supply.

Then write one short paragraph a reviewer can act on, using the numbers from
the brief verbatim.

## When the extraction looks wrong

The extractor prints `warnings` when it is not confident. If a finding looks
like an extraction problem rather than a real difference, read the document
as Markdown:

```bash
python scripts/run_pipeline.py extract "invoices/....pdf"   # every field, with evidence
cat "output/....source.md"                                  # the document itself
```

If the extractor really did read something wrong, correct it and re-run the
reconciliation with the corrected extraction:

```bash
python scripts/run_pipeline.py reconcile reviewed_extraction.json
```

Correct only what you can point at in the document. Never change a *rate* or
an *amount* to make the numbers agree -- if the invoice says something
different from the work order, that difference is the finding.

## The document is read twice

Every document is read twice, by two independent layout analyses:

1. the **PDF geometry** -- word boxes, rows and cells (this is what produces
   the numbers);
2. the **Markdown rendering** -- blocks and tables (this is what the agent
   reads).

The engine compares them. When they disagree, the disagreement is reported
as a warning: one of the two readings is wrong and a human has to look.
When they agree, the number is backed by two independent readings. If a
warning says a figure was read one way in the PDF and another way in the
Markdown, say so in your answer -- do not pick one and hide the other.

## The rules the engine applies

Understand these, because they explain every verdict:

* **Hours come from the master timesheet.** Never from the invoice.
* **The rate comes from the work order in force during the billing period.**
  If the work order had expired, the verdict is `REVIEW_REQUIRED`, even when
  the amount happens to agree.
* **`hours x rate` is compared with the invoice *subtotal*.** Taxes and
  adjustments change the payable total, not the subtotal, so comparing with
  the total would produce false mismatches.
* **A missing rate, an ambiguous contractor or an unreadable PDF is
  `REVIEW_REQUIRED`.** Never a confident match or a confident mismatch.
* **Duplicate or missing timesheet days are warnings**, not verdicts. The
  engine reports them and still reconciles.

## Grounding the contractor

The consultant's id comes from the validated registry built from the master
Excel -- it is never inferred from the invoice or from a name you recognise.
If the invoice names someone who is not in the registry, the verdict is
`REVIEW_REQUIRED` and you report the name the document gives.

## When the work order has expired but the person kept working

A verdict of `REVIEW_REQUIRED` with "no work order is in force" is not always
the end of the story: the end date on the work order may simply be out of
date while the consultant is still working.

```bash
python scripts/run_pipeline.py verify-work-order hg5064 --year 2026 --month 10 \
  --invoice "invoices/Indotronix International Corporation_Harish Giriraju_1001-103126.pdf"
```

This checks two things and reports both:

1. the master timesheet shows hours for that consultant **after** the work
   order's end date, inside the billing period;
2. the invoice received for that period bills at least those hours.

Only when both hold does it print `"verified": true` and a
`proposed_end_date` -- the last day the timesheet proves the person worked.
If it is not verified, say why and stop; do not extend anything.

To apply it, a human must authorise it:

```bash
python scripts/run_pipeline.py extend-work-order hg5064 --year 2026 --month 10 \
  --invoice "invoices/....pdf" --approved-by "<name>" --note "<why>"
```

Without `--approved-by` the command refuses to write. The change is recorded
in `work_order_amendments` with the old date, the new date, the timesheet
rows and the invoice that justified it, and a JSON record is written to
`output/`. Re-running `reconcile` afterwards: the invoice that was
`REVIEW_REQUIRED` will now be checked against the extended work order.

Never extend a work order on the strength of the invoice alone. The
timesheet is the evidence that the person worked; the invoice only
corroborates it.

## Who is on a 28-day cycle, and the final Excel

Most contractors bill a calendar month, but some bill a 28-day cycle. Those
are the only rows that carry cycle dates in the final Excel.

```bash
python scripts/run_pipeline.py detect-cycles     # proposals, with evidence
python scripts/run_pipeline.py confirm-cycle sx4462 --note "confirmed by AP"
python scripts/run_pipeline.py export-excel      # output/reconciliation.xlsx
```

`detect-cycles` measures the span between the two dates in each invoice's
billing period and proposes a contractor only when **every** invoice for that
contractor spans 28 days. It never writes anything. A proposal becomes real
only when a human confirms it, which writes `data/billing_cycles.json`.

That registry is the only source that fills `cycle_start_date` and
`cycle_end_date` in the Excel; every other contractor keeps those two cells
empty. Report a detection as a question for the user, not as a fact.

## Files

* `invoicing/` -- the deterministic core (extraction, reconciliation, report).
* `scripts/run_pipeline.py` -- the entry point that pins the paths and the
  interpreter; every command below goes through it.
* `output/` -- the brief, the report, the full JSON and the Markdown rendering
  of each invoice.
* `data/invoicing.db` -- the normalised reference records.
* `inbox/` -- the single folder the user drops every document into.
* `invoices/`, `work_orders/` -- where the sorter files them; the watched input folders.
* `data/billing_cycles.json` -- the confirmed 28-day cycle registry.

## Installing this skill on another agent

The installer puts the skill into any agent that reads `SKILL.md` skills --
Codex, Claude Code, Cursor, Gemini CLI, OpenCode, Windsurf, Amp, Kiro -- and
it creates the virtual environment and installs the libraries at the same
time:

```bash
python scripts/install_skill.py --agent claude-code
python scripts/install_skill.py --agent codex --scope project
python scripts/install_skill.py --agent all
```

Each agent has its own skills directory; `--agent agents` covers the
`~/.agents/skills` tree that Codex, Gemini CLI, OpenCode, Windsurf and Amp
share. `--dir PATH` installs into an exact directory when the agent is not
in the table. `python scripts/install_skill.py verify` checks an
installation, and `python scripts/install_skill.py agents` prints the table.

The hours the dashboard computes live in a companion module. When it is
installed the pipeline uses it, so its numbers are the dashboard's numbers;
when it is not, the built-in reader produces the same records and the same
duplicate-day and missing-day checks. The verdict is the same either way.
