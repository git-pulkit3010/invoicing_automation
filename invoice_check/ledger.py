"""The cumulative payment ledger: one file, every invoice ever checked, current verdict.

Batch reports answer "what happened to this batch"; the ledger answers "what is the status of
every invoice". The watcher's ledger is ROOT/LEDGER.xlsx, beside the reports/ folder (which
stays one-file-per-batch, so nothing that scans it ever picks the ledger up); a manual
`decide` writes its ledger next to the Excel it produced. The ledger is updated from the
report itself, so the two can never disagree: whatever the report says is what the ledger says.

Rows are keyed (month, invoice file). A re-check updates its row in place but a verdict change
is never silent: it is appended to the History sheet, which only ever grows. A ledger that is
open in Excel can't be replaced (Windows), so the update is written beside it as
LEDGER_updated.xlsx, exactly like a batch report; the next update replaces the original again.

A corrupt ledger raises instead of being rebuilt from nothing: it is payment evidence, and
silently starting over would destroy the audit trail. Delete the file deliberately to reset.
"""

from __future__ import annotations

import os
import re
from datetime import datetime
from pathlib import Path

from .report import FILLS, MONEY

#: Name of the ledger file, in whatever folder the reports live.
LEDGER_NAME = "LEDGER.xlsx"

COLUMNS = [  # (header, width, kind)
    ("Month", 9, "text"), ("Invoice file", 46, "text"), ("Vendor", 30, "text"),
    ("Invoice #", 15, "text"), ("Consultant", 26, "text"), ("Verdict", 19, "text"),
    ("Pay?", 7, "text"), ("Invoiced ($)", 13, "money"), ("Message", 78, "wrap"),
    ("Report", 34, "text"), ("First checked", 18, "text"), ("Last updated", 18, "text"),
]
HISTORY_COLUMNS = [("When", 18), ("Month", 9), ("Invoice file", 46), ("Was", 19), ("Now", 19), ("Report", 34)]

_FILE_IN_MESSAGE = re.compile(r"Check (.+?\.pdf)", re.I)


def rows_from_report(xlsx: Path) -> list[dict]:
    """The ledger rows a batch report holds: one per invoice, keyed by its file name.

    The file name is the one thing an invoice keeps whether or not its number could be read:
    the Details sheet maps vendor + invoice number to the file, and an unread invoice names
    its file in its message (the same resolution the watcher's report diffing uses).
    """
    from openpyxl import load_workbook
    wb = load_workbook(xlsx, read_only=True)
    res = list(wb["Results"].iter_rows(values_only=True))
    det = list(wb["Details"].iter_rows(values_only=True)) if "Details" in wb.sheetnames else []
    wb.close()
    if not res:
        return []
    files = {}
    if det:
        dh = list(det[0])
        for r in det[1:]:
            files[(r[dh.index("Vendor")], r[dh.index("Invoice #")])] = r[dh.index("Invoice file")]
    hdr = list(res[0])
    idx = {h: hdr.index(h) for h in ("Verdict", "Pay?", "Message", "Vendor", "Invoice #",
                                     "Consultant", "Invoiced ($)")}
    out = []
    for r in res[1:]:
        vendor, number, message = r[idx["Vendor"]], r[idx["Invoice #"]], r[idx["Message"]] or ""
        if number:
            file = files.get((vendor, number)) or next(
                (f for (v, n), f in files.items() if n == number), None)
        else:
            m = _FILE_IN_MESSAGE.search(message)
            file = m.group(1) if m else None
        if file is None:
            file = f"{vendor or '?'} {number or message[:40]}"
        out.append({"file": file, "vendor": vendor, "number": number,
                    "consultant": r[idx["Consultant"]], "verdict": r[idx["Verdict"]],
                    "pay": r[idx["Pay?"]], "invoiced": r[idx["Invoiced ($)"]], "message": message})
    return out


def _load(ledger: Path) -> tuple[dict, list[dict]]:
    """Existing rows keyed (month, file), plus the History sheet as dicts."""
    if not ledger.exists():
        return {}, []
    from openpyxl import load_workbook
    wb = load_workbook(ledger)                       # a corrupt ledger raises; see module docstring
    rows, history = {}, []
    ws = wb["Ledger"]
    hdr = [c.value for c in ws[1]]
    for r in ws.iter_rows(min_row=2, values_only=True):
        d = dict(zip(hdr, r))
        if d.get("Month") and d.get("Invoice file"):
            rows[(str(d["Month"]), str(d["Invoice file"]))] = d
    if "History" in wb.sheetnames:
        hs = wb["History"]
        h2 = [c.value for c in hs[1]]
        history = [dict(zip(h2, r)) for r in hs.iter_rows(min_row=2, values_only=True) if any(r)]
    wb.close()
    return rows, history


def update(ledger: Path, report_xlsx: Path, month: str) -> Path:
    """Fold one batch report into the ledger; returns the file actually written."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    fresh = rows_from_report(Path(report_xlsx))
    rows, history = _load(Path(ledger))
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for f in fresh:
        key = (month, f["file"])
        old = rows.get(key)
        if old and old.get("Verdict") != f["verdict"]:
            history.append({"When": now, "Month": month, "Invoice file": f["file"],
                            "Was": old.get("Verdict"), "Now": f["verdict"],
                            "Report": Path(report_xlsx).name})
        rows[key] = {"Month": month, "Invoice file": f["file"], "Vendor": f["vendor"],
                     "Invoice #": f["number"], "Consultant": f["consultant"], "Verdict": f["verdict"],
                     "Pay?": f["pay"], "Invoiced ($)": f["invoiced"], "Message": f["message"],
                     "Report": Path(report_xlsx).name,
                     "First checked": (old or {}).get("First checked") or now, "Last updated": now}

    font, bold = Font(name="Arial", size=10), Font(name="Arial", size=10, bold=True)
    head_fill = PatternFill("solid", start_color="1F3864")
    head_font = Font(name="Arial", size=10, bold=True, color="FFFFFF")
    line = Border(bottom=Side(style="thin", color="D9D9D9"))

    wb = Workbook()
    ws = wb.active
    ws.title = "Ledger"
    for i, (h, w, _kind) in enumerate(COLUMNS, start=1):
        c = ws.cell(row=1, column=i, value=h)
        c.font, c.fill = head_font, head_fill
        c.alignment = Alignment(vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.row_dimensions[1].height = 30
    ws.freeze_panes = "A2"
    ordered = sorted(rows.values(), key=lambda d: str(d["Invoice file"]))
    ordered.sort(key=lambda d: str(d["Month"]), reverse=True)             # newest month on top
    for r, d in enumerate(ordered, start=2):
        for i, (h, _w, kind) in enumerate(COLUMNS, start=1):
            cell = ws.cell(row=r, column=i, value=d.get(h))
            cell.font, cell.border = font, line
            cell.alignment = Alignment(vertical="top", wrap_text=kind == "wrap")
            if kind == "money":
                cell.number_format = MONEY
        fill = PatternFill("solid", start_color=FILLS.get(d["Verdict"], "FFFFFF"))
        verdict_col = next(i for i, (h, *_) in enumerate(COLUMNS, start=1) if h == "Verdict")
        pay_col = verdict_col + 1
        for col in (verdict_col, pay_col):
            c = ws.cell(row=r, column=col)
            c.fill, c.font = fill, bold
    ws.auto_filter.ref = f"A1:{get_column_letter(len(COLUMNS))}{max(len(ordered) + 1, 2)}"

    hs = wb.create_sheet("History")
    for i, (h, w) in enumerate(HISTORY_COLUMNS, start=1):
        c = hs.cell(row=1, column=i, value=h)
        c.font, c.fill = head_font, head_fill
        hs.column_dimensions[get_column_letter(i)].width = w
    hs.freeze_panes = "A2"
    for r, d in enumerate(history, start=2):
        for i, h in enumerate(h for h, _ in HISTORY_COLUMNS):
            cell = hs.cell(row=r, column=i + 1, value=d.get(h))
            cell.font, cell.border = font, line
            cell.alignment = Alignment(vertical="top")

    ledger = Path(ledger)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    tmp = ledger.with_name(ledger.stem + ".tmp.xlsx")
    wb.save(tmp)
    try:
        os.replace(tmp, ledger)
        side = ledger.with_name(ledger.stem + "_updated.xlsx")
        if side.exists():
            side.unlink()
        return ledger
    except OSError:                                   # open in Excel: write beside it, as reports do
        side = ledger.with_name(ledger.stem + "_updated.xlsx")
        os.replace(tmp, side)
        return side
