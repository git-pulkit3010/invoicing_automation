"""Who is billed on a 28-day cycle instead of the usual calendar month.

There are two sources, and the registry always wins:

1. The registry - data/billing_cycles.json. A human-confirmed list of
   contractors on a 28-day cycle, with the date range of a cycle when known.
   This is the only source that may fill the Excel columns.
2. Evidence - the invoices already in the database. When an invoice states a
   billing period with two dates, the span between them is measured. A
   contractor whose invoices consistently span 28 days is proposed for the
   registry; the proposal is never written without an explicit confirm.

That split is deliberate: a detection is a suggestion with evidence attached,
a registry entry is a decision.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .config import BILLING_CYCLES_PATH
from .textutil import parse_date

CYCLE_28 = 28
DEFAULT_CYCLE_DAYS = 30

_DATE = r"(\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{4}-\d{2}-\d{2}|[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})"
_RANGE_RE = re.compile(
    _DATE + r"\s*(?:-|to|through|thru)\s*" + _DATE, re.I
)


def load_registry(path: Optional[Path] = None) -> Dict:
    """Read the confirmed 28-day registry. A missing file means an empty registry."""
    target = Path(path or BILLING_CYCLES_PATH)
    if not target.is_file():
        return {"cycle_days": CYCLE_28, "contractors": {}}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"cycle_days": CYCLE_28, "contractors": {}}
    data.setdefault("contractors", {})
    return data


def _parse_range(text: str):
    if not text:
        return None
    match = _RANGE_RE.search(text)
    if not match:
        return None
    start = parse_date(match.group(1))
    end = parse_date(match.group(2))
    if not start or not end or end < start:
        return None
    return start, end


def detect_from_invoices(conn) -> List[Dict]:
    """Measure the billing-period span of every stored invoice."""
    findings: Dict[str, Dict] = {}
    for row in conn.execute(
        "SELECT source_file, contractor_id, contractor_name, billing_period "
        "FROM invoices WHERE contractor_id IS NOT NULL AND contractor_id <> ''"
    ):
        span = _parse_range(row["billing_period"] or "")
        if not span:
            continue
        start, end = span
        days = (end - start).days + 1
        entry = findings.setdefault(row["contractor_id"], {
            "contractor_id": row["contractor_id"],
            "contractor_name": row["contractor_name"],
            "invoices": [],
        })
        entry["invoices"].append({
            "invoice_file": row["source_file"],
            "billing_period": row["billing_period"],
            "start": start.isoformat(),
            "end": end.isoformat(),
            "span_days": days,
        })

    results: List[Dict] = []
    for entry in findings.values():
        spans = [i["span_days"] for i in entry["invoices"]]
        is_28 = bool(spans) and all(s == CYCLE_28 for s in spans)
        results.append(dict(
            entry,
            spans_days=sorted(set(spans)),
            consistent=len(set(spans)) == 1,
            proposed_cycle_days=CYCLE_28 if is_28 else None,
            evidence_strength=(
                "strong" if is_28 and len(spans) >= 2
                else "single-invoice" if is_28 else "none"
            ),
        ))
    return sorted(results, key=lambda r: r["contractor_id"])


def confirm(
    conn,
    contractor_id: str,
    path: Optional[Path] = None,
    cycle_start: Optional[str] = None,
    cycle_end: Optional[str] = None,
    note: str = "",
) -> Dict:
    """Write one contractor into the registry after a human confirms it."""
    target = Path(path or BILLING_CYCLES_PATH)
    registry = load_registry(target)
    row = conn.execute(
        "SELECT full_name FROM contractors WHERE contractor_id = ?", (contractor_id,)
    ).fetchone()
    entry = {
        "name": row["full_name"] if row else "",
        "cycle_days": CYCLE_28,
        "confirmed_on": dt.date.today().isoformat(),
        "note": note,
    }
    if cycle_start and cycle_end:
        entry["cycle_start"] = cycle_start
        entry["cycle_end"] = cycle_end
    registry["contractors"][contractor_id] = entry
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(registry, indent=2), encoding="utf-8")
    return {"registry": str(target), "contractor_id": contractor_id, "entry": entry}


def cycle_for(conn, contractor_id: Optional[str], registry: Optional[Dict] = None) -> Dict:
    """The cycle decision for one contractor: days, source and date range."""
    registry = registry if registry is not None else load_registry()
    entry = (registry.get("contractors") or {}).get(contractor_id or "")
    if entry:
        return {
            "cycle_days": int(entry.get("cycle_days", CYCLE_28)),
            "source": "registry",
            "cycle_start": entry.get("cycle_start"),
            "cycle_end": entry.get("cycle_end"),
            "name": entry.get("name", ""),
        }
    return {
        "cycle_days": DEFAULT_CYCLE_DAYS,
        "source": "default",
        "cycle_start": None,
        "cycle_end": None,
        "name": "",
    }


def cycle_dates(
    conn,
    contractor_id: str,
    period_year: Optional[int],
    period_month: Optional[int],
    invoice_billing_period: Optional[str] = None,
    registry: Optional[Dict] = None,
):
    """Start/end dates for a 28-day cycle, or (None, None) for everyone else.

    The registry dates win; otherwise the invoice's stated period is used;
    otherwise the first and last day the timesheet records for the period.
    A contractor who is not on a 28-day cycle never gets dates here, which is
    what keeps the Excel columns empty for everyone else.
    """
    cycle = cycle_for(conn, contractor_id, registry)
    if cycle["cycle_days"] != CYCLE_28:
        return None, None
    if cycle["cycle_start"] and cycle["cycle_end"]:
        return cycle["cycle_start"], cycle["cycle_end"]
    span = _parse_range(invoice_billing_period or "")
    if span:
        return span[0].isoformat(), span[1].isoformat()
    if period_year and period_month:
        row = conn.execute(
            "SELECT MIN(work_date) AS first_day, MAX(work_date) AS last_day "
            "FROM timesheet_entries WHERE contractor_id = ? "
            "AND period_year = ? AND period_month = ?",
            (contractor_id, period_year, period_month),
        ).fetchone()
        if row and row["first_day"]:
            return row["first_day"], row["last_day"]
    return None, None
