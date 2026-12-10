"""The cumulative ledger: folded from each report, verdict changes go to History, never lost."""

from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import load_workbook

from invoice_check import ledger
from invoice_check.report import to_xlsx
from invoice_check.verify import NO, GO, REVIEW, Decision


def make_report(path: Path, verdicts: dict, errors: list[str] = None) -> Path:
    """verdicts: {file name: (vendor, invoice number, verdict)}"""
    ds = [Decision(file=f, vendor=v, invoice_number=n, total=Decimal("100.00"), decision=dec)
          for f, (v, n, dec) in verdicts.items()]
    to_xlsx(ds, None, errors or [], path)
    return path


def ledger_rows(path: Path) -> dict:
    ws = load_workbook(path)["Ledger"]
    hdr = [c.value for c in ws[1]]
    return {r[hdr.index("Invoice file")]: dict(zip(hdr, r))
            for r in ws.iter_rows(min_row=2, values_only=True)}


def history_rows(path: Path) -> list[dict]:
    ws = load_workbook(path)["History"]
    hdr = [c.value for c in ws[1]]
    return [dict(zip(hdr, r)) for r in ws.iter_rows(min_row=2, values_only=True) if any(r)]


def test_ledger_created_from_report(tmp_path):
    rep = make_report(tmp_path / "r1.xlsx", {
        "V_A_1001-103126.pdf": ("Vendor A", "A-1", GO),
        "V_B_1001-103126.pdf": ("Vendor B", "B-2", NO)})
    led = ledger.update(tmp_path / "LEDGER.xlsx", rep, "2026-10")
    rows = ledger_rows(led)
    assert set(rows) == {"V_A_1001-103126.pdf", "V_B_1001-103126.pdf"}
    a = rows["V_A_1001-103126.pdf"]
    assert (a["Month"], a["Verdict"], a["Pay?"], a["Report"]) == ("2026-10", "MATCH", "Yes", "r1.xlsx")
    assert a["First checked"] == a["Last updated"]
    assert history_rows(led) == []


def test_unreadable_invoice_keyed_by_file_from_message(tmp_path):
    rep = make_report(tmp_path / "r1.xlsx", {}, errors=["V_C_1001-103126.pdf: agent died"])
    led = ledger.update(tmp_path / "LEDGER.xlsx", rep, "2026-10")
    rows = ledger_rows(led)
    assert set(rows) == {"V_C_1001-103126.pdf"}
    assert rows["V_C_1001-103126.pdf"]["Verdict"] == REVIEW


def test_same_verdict_updates_in_place_without_history(tmp_path):
    led = tmp_path / "LEDGER.xlsx"
    make_report(tmp_path / "r1.xlsx", {"V_A_1001-103126.pdf": ("Vendor A", "A-1", GO)})
    ledger.update(led, tmp_path / "r1.xlsx", "2026-10")
    make_report(tmp_path / "r2.xlsx", {"V_A_1001-103126.pdf": ("Vendor A", "A-1", GO)})
    ledger.update(led, tmp_path / "r2.xlsx", "2026-10")
    rows = ledger_rows(led)
    assert len(rows) == 1
    assert rows["V_A_1001-103126.pdf"]["Report"] == "r2.xlsx"
    assert history_rows(led) == []


def test_verdict_change_appends_history(tmp_path):
    led = tmp_path / "LEDGER.xlsx"
    make_report(tmp_path / "r1.xlsx", {"V_A_1001-103126.pdf": ("Vendor A", "A-1", GO)})
    ledger.update(led, tmp_path / "r1.xlsx", "2026-10")
    make_report(tmp_path / "r2.xlsx", {"V_A_1001-103126.pdf": ("Vendor A", "A-1", NO)})
    ledger.update(led, tmp_path / "r2.xlsx", "2026-10")
    rows = ledger_rows(led)
    assert rows["V_A_1001-103126.pdf"]["Verdict"] == "MISMATCH"
    h = history_rows(led)
    assert len(h) == 1
    assert (h[0]["Invoice file"], h[0]["Was"], h[0]["Now"], h[0]["Report"]) == \
        ("V_A_1001-103126.pdf", "MATCH", "MISMATCH", "r2.xlsx")


def test_months_are_separate_rows_newest_first(tmp_path):
    led = tmp_path / "LEDGER.xlsx"
    make_report(tmp_path / "r1.xlsx", {"V_A_1001-103126.pdf": ("Vendor A", "A-1", GO)})
    ledger.update(led, tmp_path / "r1.xlsx", "2026-10")
    make_report(tmp_path / "r2.xlsx", {"V_A_1101-113026.pdf": ("Vendor A", "A-9", NO)})
    ledger.update(led, tmp_path / "r2.xlsx", "2026-11")
    ws = load_workbook(led)["Ledger"]
    months = [r[0] for r in ws.iter_rows(min_row=2, values_only=True)]
    assert months == ["2026-11", "2026-10"]


def test_locked_ledger_writes_side_file(tmp_path, monkeypatch):
    rep = make_report(tmp_path / "r1.xlsx", {"V_A_1001-103126.pdf": ("Vendor A", "A-1", GO)})
    led = tmp_path / "LEDGER.xlsx"
    real_replace = ledger.os.replace

    def blocked(src, dst, *a, **k):
        if Path(dst).name == "LEDGER.xlsx":
            raise PermissionError("open in Excel")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(ledger.os, "replace", blocked)
    written = ledger.update(led, rep, "2026-10")
    assert written.name == "LEDGER_updated.xlsx"
    assert ledger_rows(written)["V_A_1001-103126.pdf"]["Verdict"] == "MATCH"


def test_corrupt_ledger_raises_instead_of_rebuilding(tmp_path):
    rep = make_report(tmp_path / "r1.xlsx", {"V_A_1001-103126.pdf": ("Vendor A", "A-1", GO)})
    led = tmp_path / "LEDGER.xlsx"
    led.write_bytes(b"not a zip")
    with pytest.raises(Exception):
        ledger.update(led, rep, "2026-10")
