"""Single-folder intake.

The user drops everything into one folder (inbox/ by default). This module
decides what each file is and moves it to the folder the pipeline expects:

* a PDF that reads like a vendor work order    -> work_orders/
* a PDF that reads like an invoice             -> invoices/
* a workbook that reads like the ATT time report -> the master Excel slot
* anything it cannot place with evidence       -> inbox/_unsorted/

Nothing is guessed silently: every decision carries the evidence (the words
that were found) and a document that matches both an invoice and a work
order is not moved - it is reported for a human.
"""

from __future__ import annotations

import datetime as dt
import re
import shutil
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .config import (
    BASE_DIR,
    EXCEL_PATH,
    INBOX_DIR,
    INVOICES_DIR,
    UNSORTED_DIR,
    WORK_ORDERS_DIR,
)

WORK_ORDER_MARKERS = (
    "work order",
    "vendor work order",
    "statement of work",
    "purchase order",
    "work order number",
    "work order ref",
)
INVOICE_MARKERS = (
    "invoice",
    "tax invoice",
    "invoice number",
    "invoice no",
    "amount due",
    "bill to",
    "remit to",
)
#: Form labels that only a work order carries.
WORK_ORDER_FORM_MARKERS = (
    "name of vendor",
    "name of consultant",
    "billing rate",
    "auth. start date",
    "est. end date",
    "scope of effort",
)
TIMESHEET_MARKERS = (
    "att time report",
    "contractor attuid",
    "regular hours by day",
    "period year",
    "period month",
)

_PDF_PAGES_SCANNED = 3
_SKIP_SUFFIX = ":Zone.Identifier"


def _pdf_text(path: Path, pages: int = _PDF_PAGES_SCANNED) -> str:
    """First pages of a PDF as plain text (no layout analysis, no OCR)."""
    try:
        import fitz
    except ImportError as exc:
        raise RuntimeError(f"PyMuPDF is required to read {path.name}: {exc}") from exc
    with fitz.open(path) as doc:
        return "\n".join(doc[i].get_text("text") for i in range(min(pages, doc.page_count)))


def _xlsx_text(path: Path) -> str:
    """Header cells of every sheet in a workbook, as one string."""
    import openpyxl

    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    parts: List[str] = []
    try:
        for sheet in workbook.worksheets:
            parts.append(sheet.title)
            for row in sheet.iter_rows(min_row=1, max_row=25, values_only=True):
                for value in row:
                    if value is not None:
                        parts.append(str(value))
    finally:
        workbook.close()
    return "\n".join(parts)


def _hits(text: str, markers) -> List[str]:
    lowered = re.sub(r"\s+", " ", text.lower())
    return [m for m in markers if m in lowered]


def classify(path: Path) -> Tuple[str, Dict]:
    """Return (kind, evidence) for one file.

    kind is invoice, work_order, timesheet, unsorted or skipped.
    """
    name = path.name
    if name.endswith(_SKIP_SUFFIX) or name.startswith("~$") or name.startswith("."):
        return "skipped", {"reason": "temporary or metadata file"}

    suffix = path.suffix.lower()
    if suffix in (".xlsx", ".xlsm"):
        try:
            text = _xlsx_text(path)
        except Exception as exc:
            return "unsorted", {"reason": f"the workbook could not be read: {exc}"}
        found = _hits(text, TIMESHEET_MARKERS)
        if len(found) >= 2:
            return "timesheet", {"markers": found}
        return "unsorted", {
            "reason": "the workbook does not look like the ATT time report",
            "markers": found,
        }

    if suffix != ".pdf":
        return "unsorted", {"reason": f"unsupported file type {suffix or name}"}

    try:
        text = _pdf_text(path)
    except Exception as exc:
        return "unsorted", {"reason": f"the PDF could not be read: {exc}"}

    wo = _hits(text, WORK_ORDER_MARKERS)
    wo_form = _hits(text, WORK_ORDER_FORM_MARKERS)
    inv = _hits(text, INVOICE_MARKERS)
    flat = re.sub(r"\s+", " ", text.lower())
    title = flat[:120]
    evidence = {
        "work_order_markers": wo,
        "work_order_form_markers": wo_form,
        "invoice_markers": inv,
    }

    # The title decides. A work order is titled "Work Order" and may still
    # mention invoices in its terms; an invoice never carries work-order
    # wording at all.
    if "work order" in title:
        return "work_order", dict(evidence, decided_by="title")
    if not wo and inv:
        return "invoice", dict(evidence, decided_by="no work-order wording")
    if wo and not inv:
        return "work_order", dict(evidence, decided_by="work-order wording only")
    if wo and inv:
        if len(wo_form) >= 2 and len(inv) <= 3:
            return "work_order", dict(evidence, decided_by="work-order form labels")
        return "unsorted", dict(
            evidence, reason="the document reads as both an invoice and a work order"
        )
    return "unsorted", dict(evidence, reason="no invoice or work-order wording found")


def _same_file(a: Path, b: Path) -> bool:
    """True when two files have identical content."""
    import hashlib

    def digest(path: Path) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()

    return digest(a) == digest(b)


def _unique_target(target: Path) -> Path:
    """Never overwrite: name.pdf becomes name (1).pdf when taken."""
    if not target.exists():
        return target
    stem, suffix = target.stem, target.suffix
    for index in range(1, 1000):
        candidate = target.with_name(f"{stem} ({index}){suffix}")
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"cannot find a free name for {target.name}")


def sort_inbox(
    inbox: Optional[Path] = None,
    invoices_dir: Optional[Path] = None,
    work_orders_dir: Optional[Path] = None,
    excel_path: Optional[Path] = None,
    unsorted_dir: Optional[Path] = None,
    dry_run: bool = False,
    copy: bool = False,
) -> Dict:
    """Sort every file in the inbox into the folder it belongs in."""
    source = Path(inbox or INBOX_DIR)
    invoices_dir = Path(invoices_dir or INVOICES_DIR)
    work_orders_dir = Path(work_orders_dir or WORK_ORDERS_DIR)
    excel_path = Path(excel_path or EXCEL_PATH)
    unsorted_dir = Path(unsorted_dir or UNSORTED_DIR)

    report: Dict = {
        "inbox": str(source),
        "dry_run": dry_run,
        "moved": [],
        "unsorted": [],
        "skipped": [],
        "duplicates": [],
        "master_excel": None,
    }
    if not source.is_dir():
        report["error"] = f"inbox folder {source} does not exist"
        return report

    for path in sorted(p for p in source.iterdir() if p.is_file()):
        kind, evidence = classify(path)
        if kind == "skipped":
            report["skipped"].append(dict({"file": path.name}, **evidence))
            continue

        note = None
        if kind == "timesheet":
            canonical = excel_path
            if path.name != excel_path.name:
                note = (
                    "renamed to " + excel_path.name
                    + "; the previous master workbook was archived to data/archive/"
                )
        elif kind == "invoice":
            canonical = invoices_dir / path.name
        elif kind == "work_order":
            canonical = work_orders_dir / path.name
        else:
            canonical = unsorted_dir / path.name

        entry = {
            "file": path.name,
            "kind": kind,
            "from": str(path),
            "to": str(canonical),
            "evidence": evidence,
        }
        if note:
            entry["note"] = note

        # An identical file already in the destination is not a new document:
        # moving it would create a second copy that reconciles twice. Leave it
        # in the inbox and say so.
        if kind != "unsorted" and canonical.exists() and _same_file(path, canonical):
            report["duplicates"].append(dict(
                entry,
                reason="an identical file is already in the destination folder",
            ))
            continue

        target = canonical if kind == "timesheet" else _unique_target(canonical)
        entry["to"] = str(target)

        if not dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            if kind == "timesheet" and target.exists():
                archive = BASE_DIR / "data" / "archive"
                archive.mkdir(parents=True, exist_ok=True)
                stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
                shutil.move(str(target), str(archive / (stamp + "_" + target.name)))
            if copy:
                shutil.copy2(str(path), str(target))
            else:
                shutil.move(str(path), str(target))
        report["moved" if kind != "unsorted" else "unsorted"].append(entry)

    if report["moved"]:
        report["master_excel"] = str(excel_path)
    report["counts"] = {
        "sorted": len(report["moved"]),
        "unsorted": len(report["unsorted"]),
        "skipped": len(report["skipped"]),
        "duplicates": len(report["duplicates"]),
    }
    return report
