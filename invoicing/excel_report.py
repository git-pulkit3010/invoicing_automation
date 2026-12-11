"""The final Excel: one row per reconciled invoice.

Two columns - cycle_start_date and cycle_end_date - exist for the contractors
who are billed on a 28-day cycle. For everyone else they stay empty, because
billing_cycle.cycle_dates only returns dates for a contractor the registry
confirms as 28-day.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Dict, List, Optional

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter

from .billing_cycle import CYCLE_28, cycle_dates, cycle_for, load_registry
from .config import EXCEL_REPORT_PATH

COLUMNS = [
    ("invoice_file", 34),
    ("invoice_number", 18),
    ("vendor_name", 26),
    ("contractor_id", 14),
    ("contractor_name", 22),
    ("period", 16),
    ("status", 18),
    ("timesheet_hours", 16),
    ("invoice_hours", 14),
    ("work_order_rate", 15),
    ("invoice_rate", 13),
    ("expected_amount", 16),
    ("invoice_amount", 15),
    ("difference", 13),
    ("currency", 9),
    ("cycle_days", 11),
    ("cycle_source", 13),
    ("cycle_start_date", 16),
    ("cycle_end_date", 16),
    ("work_order_end_date", 19),
    ("reasons", 60),
    ("warnings", 60),
]


def _latest_results(conn):
    return list(conn.execute(
        "SELECT r.* FROM reconciliation_results r "
        "JOIN (SELECT invoice_file, MAX(id) AS newest FROM reconciliation_results "
        "      GROUP BY invoice_file) latest "
        "  ON latest.invoice_file = r.invoice_file AND latest.newest = r.id "
        "ORDER BY r.invoice_file"
    ))


def collect_rows(conn) -> List[Dict]:
    """Build the Excel rows from the stored reconciliation results."""
    registry = load_registry()
    rows: List[Dict] = []
    for record in _latest_results(conn):
        result = json.loads(record["result_json"])
        contractor_id = result.get("contractor_id")
        invoice = conn.execute(
            "SELECT billing_period FROM invoices WHERE source_file = ?",
            (record["invoice_file"],),
        ).fetchone()
        billing_period = invoice["billing_period"] if invoice else None
        cycle = cycle_for(conn, contractor_id, registry)
        start, end = cycle_dates(
            conn,
            contractor_id or "",
            result.get("period_year"),
            result.get("period_month"),
            billing_period,
            registry,
        )
        work_order = (result.get("audit") or {}).get("work_order") or {}
        rows.append({
            "invoice_file": result.get("invoice_file"),
            "invoice_number": result.get("invoice_number"),
            "vendor_name": result.get("vendor_name"),
            "contractor_id": contractor_id,
            "contractor_name": result.get("contractor_name"),
            "period": result.get("period_label"),
            "status": result.get("status"),
            "timesheet_hours": result.get("expected_hours"),
            "invoice_hours": result.get("invoice_hours"),
            "work_order_rate": result.get("expected_rate"),
            "invoice_rate": result.get("invoice_rate"),
            "expected_amount": result.get("expected_amount"),
            "invoice_amount": result.get("invoice_amount"),
            "difference": result.get("difference"),
            "currency": result.get("currency"),
            "cycle_days": cycle["cycle_days"],
            "cycle_source": cycle["source"],
            "cycle_start_date": start if cycle["cycle_days"] == CYCLE_28 else None,
            "cycle_end_date": end if cycle["cycle_days"] == CYCLE_28 else None,
            "work_order_end_date": work_order.get("end_date"),
            "reasons": " | ".join(result.get("reasons") or []),
            "warnings": " | ".join(result.get("warnings") or []),
        })
    return rows


def write_excel(conn, path: Optional[Path] = None) -> Dict:
    """Write the reconciliation summary workbook and return what went in it."""
    target = Path(path or EXCEL_REPORT_PATH)
    rows = collect_rows(conn)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Reconciliation"
    sheet.append([name for name, _ in COLUMNS])
    for cell in sheet[1]:
        cell.font = Font(bold=True)
        cell.alignment = Alignment(vertical="center")
    for row in rows:
        sheet.append([row.get(name) for name, _ in COLUMNS])
    for index, (_, width) in enumerate(COLUMNS, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.freeze_panes = "A2"

    cycles = workbook.create_sheet("Billing cycles")
    cycles.append(["contractor_id", "name", "cycle_days", "source",
                   "cycle_start_date", "cycle_end_date"])
    for cell in cycles[1]:
        cell.font = Font(bold=True)
    seen = set()
    for row in rows:
        key = row["contractor_id"]
        if not key or key in seen:
            continue
        seen.add(key)
        cycles.append([
            key, row["contractor_name"], row["cycle_days"], row["cycle_source"],
            row["cycle_start_date"], row["cycle_end_date"],
        ])
    for index, width in enumerate([14, 24, 11, 13, 16, 16], start=1):
        cycles.column_dimensions[get_column_letter(index)].width = width

    target.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(target)
    return {
        "excel": str(target),
        "rows": len(rows),
        "contractors_on_28_day_cycle": sorted(
            r["contractor_id"] for r in rows
            if r["cycle_days"] == CYCLE_28 and r["contractor_id"]
        ),
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
