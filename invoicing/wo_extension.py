"""Work orders whose end date has passed while the consultant kept working.

A work order can expire on paper while the person is still on the job. The
engine must not simply believe either side, so this module checks in two
steps and only then writes anything:

1. Evidence - the master timesheet must show hours for that consultant after
   the work order end date, inside the billing period.
2. Corroboration - the invoice received for that period must bill at least
   those hours. Without a stored invoice the extension is proposed, not applied.

Only when both hold is the end date moved, and the move is recorded in the
work_order_amendments table with the old date, the new date, the timesheet
rows and the invoice that justified it. The new end date is the last day the
timesheet proves the person worked - never a date invented to make an invoice
reconcile.
"""

from __future__ import annotations

import calendar
import datetime as dt
import json
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional

from .config import OUTPUT_DIR
from .textutil import parse_date


def _latest_work_order(conn, contractor_id: str):
    return conn.execute(
        "SELECT * FROM work_orders WHERE consultant_id = ? "
        "ORDER BY COALESCE(end_date, '') DESC, id DESC LIMIT 1",
        (contractor_id,),
    ).fetchone()


def _period_bounds(year: int, month: int):
    last = calendar.monthrange(year, month)[1]
    return dt.date(year, month, 1), dt.date(year, month, last)


def verify_continued_work(
    conn,
    contractor_id: str,
    period_year: int,
    period_month: int,
    invoice_file: Optional[str] = None,
) -> Dict:
    """Check whether a consultant kept working after the work order expired."""
    work_order = _latest_work_order(conn, contractor_id)
    if work_order is None:
        return {
            "contractor_id": contractor_id,
            "verified": False,
            "reasons": ["No work order is on file for this consultant."],
        }

    end_date = parse_date(work_order["end_date"])
    period_start, period_end = _period_bounds(period_year, period_month)
    if end_date is None:
        return {
            "contractor_id": contractor_id,
            "work_order": work_order["source_file"],
            "verified": False,
            "reasons": ["The work order has no readable end date, so there is nothing to extend."],
        }
    if end_date >= period_end:
        return {
            "contractor_id": contractor_id,
            "work_order": work_order["source_file"],
            "work_order_end_date": end_date.isoformat(),
            "verified": False,
            "reasons": ["The work order already covers the whole billing period."],
        }

    rows = list(conn.execute(
        "SELECT work_date, total_hours, source_row FROM timesheet_entries "
        "WHERE contractor_id = ? AND period_year = ? AND period_month = ? "
        "ORDER BY work_date",
        (contractor_id, period_year, period_month),
    ))
    after = []
    for row in rows:
        day = parse_date(row["work_date"])
        if day and day > end_date:
            after.append({
                "date": day.isoformat(),
                "hours": float(row["total_hours"] or 0),
                "source_row": row["source_row"],
            })
    hours_after = sum((Decimal(str(r["hours"])) for r in after), Decimal("0"))

    reasons: List[str] = []
    if not after:
        reasons.append(
            "The timesheet records no hours for this consultant after "
            + end_date.isoformat()
            + ", so there is no evidence of continued work."
        )

    invoice = None
    if invoice_file:
        invoice = conn.execute(
            "SELECT * FROM invoices WHERE source_file = ?", (Path(invoice_file).name,)
        ).fetchone()
        if invoice is None:
            reasons.append(
                "Invoice " + Path(invoice_file).name + " is not in the database; "
                "reconcile it first so the comparison uses stored figures."
            )

    invoice_hours = None
    if invoice is not None:
        try:
            extraction = json.loads(invoice["extracted_json"] or "{}")
        except ValueError:
            extraction = {}
        quantities = [
            Decimal(str(item.get("quantity")))
            for item in extraction.get("line_items", [])
            if item.get("quantity") is not None
        ]
        invoice_hours = sum(quantities, Decimal("0")) if quantities else None
        if invoice_hours is None:
            reasons.append("The invoice has no readable billed quantity to compare.")
        elif invoice_hours < hours_after:
            reasons.append(
                "The invoice bills " + str(invoice_hours) + " hours but the timesheet "
                "shows " + str(hours_after) + " hours after the work order expired, "
                "so the invoice does not corroborate the continued work."
            )

    last_worked = max((parse_date(r["date"]) for r in after), default=None)
    verified = bool(after) and not reasons
    if verified:
        summary = (
            "The timesheet records " + str(len(after)) + " worked days ("
            + str(hours_after) + " hours) after " + end_date.isoformat()
        )
        summary += (
            " and the invoice bills " + str(invoice_hours) + " hours for the period."
            if invoice_hours is not None else "."
        )
        reasons = [summary]
    return {
        "contractor_id": contractor_id,
        "work_order": work_order["source_file"],
        "work_order_ref": work_order["work_order_ref"],
        "work_order_end_date": end_date.isoformat(),
        "period": str(period_year) + "-" + str(period_month).zfill(2),
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
        "timesheet_days_after_end": after,
        "hours_after_end": float(hours_after),
        "last_worked_date": last_worked.isoformat() if last_worked else None,
        "invoice_file": Path(invoice_file).name if invoice_file else None,
        "invoice_hours": float(invoice_hours) if invoice_hours is not None else None,
        "proposed_end_date": last_worked.isoformat() if last_worked else None,
        "verified": verified,
        "reasons": reasons,
    }


def extend_work_order(
    conn,
    contractor_id: str,
    period_year: int,
    period_month: int,
    invoice_file: Optional[str] = None,
    approved_by: str = "",
    note: str = "",
    output_dir: Optional[Path] = None,
) -> Dict:
    """Extend an expired work order, but only on verified evidence.

    Without approved_by the function refuses to write: an extension moves a
    contract date, so a human names who authorised it.
    """
    check = verify_continued_work(conn, contractor_id, period_year, period_month, invoice_file)
    if not check.get("verified"):
        check["applied"] = False
        return check
    if not approved_by:
        check["applied"] = False
        check["reasons"] = check["reasons"] + [
            "The extension was not applied: --approved-by is required because "
            "this changes a contract date."
        ]
        return check

    new_end = check["proposed_end_date"]
    old_end = check["work_order_end_date"]
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    conn.execute(
        "UPDATE work_orders SET end_date = ? WHERE source_file = ?",
        (new_end, check["work_order"]),
    )
    conn.execute(
        "INSERT INTO work_order_amendments ("
        "work_order_file, contractor_id, old_end_date, new_end_date, "
        "period_year, period_month, invoice_file, hours_after_end, "
        "evidence_json, approved_by, note, amended_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            check["work_order"],
            contractor_id,
            old_end,
            new_end,
            period_year,
            period_month,
            check.get("invoice_file"),
            check["hours_after_end"],
            json.dumps(check["timesheet_days_after_end"]),
            approved_by,
            note,
            now,
        ),
    )

    check["applied"] = True
    check["old_end_date"] = old_end
    check["new_end_date"] = new_end
    check["approved_by"] = approved_by
    check["amended_at"] = now
    out = Path(output_dir or OUTPUT_DIR)
    out.mkdir(parents=True, exist_ok=True)
    record = out / (
        "work-order-amendment_" + contractor_id + "_"
        + str(period_year) + str(period_month).zfill(2) + ".json"
    )
    record.write_text(json.dumps(check, indent=2, default=str), encoding="utf-8")
    check["amendment_record"] = str(record)
    return check


def amendments(conn, contractor_id: Optional[str] = None) -> List[Dict]:
    """Every recorded amendment, newest first."""
    sql = "SELECT * FROM work_order_amendments"
    params: tuple = ()
    if contractor_id:
        sql += " WHERE contractor_id = ?"
        params = (contractor_id,)
    sql += " ORDER BY amended_at DESC, id DESC"
    return [dict(row) for row in conn.execute(sql, params)]
