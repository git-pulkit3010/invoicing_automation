"""The watcher re-checks earlier invoices when the reference data changes.

An updated ATT Time Report (or a new work order) changes what an invoice
*should* be, so the invoices decided with the old data are checked again.
"""

import json
import shutil
import sys
import time
from pathlib import Path

import pytest
from openpyxl import load_workbook

from fixtures import make_invoice, make_scan, make_timesheet, make_work_order, weekdays
from invoice_check.watcher import (WatchConfig, ensure_layout, load_state, reference_fingerprint,
                                   scan_once)

OCT = weekdays(2026, 10)
PEOPLE = [{"attuid": "jl001", "first": "JORDAN", "last": "LEE", "days": OCT[:19]}]   # 152 h
CORRECTED = [{"attuid": "jl001", "first": "JORDAN", "last": "LEE", "days": OCT[:19], "hours": 7}]  # 133 h


@pytest.fixture
def root(tmp_path):
    """A watched folder, with the layout the watcher expects."""
    r = tmp_path / "watched"
    ensure_layout(r)
    return r


def cfg_for(root: Path, **kw) -> WatchConfig:
    defaults = dict(root=root, db=root / "recon.db", interval=0.2, settle=0,
                    agent_cmd=None, agent_workers=4, agent_timeout=60)
    defaults.update(kw)
    return WatchConfig(**defaults)


def drop_timesheet(root: Path, staging: Path, name: str = "ATT Time Report Oct.xlsx",
                   people: list[dict] = PEOPLE):
    staging.mkdir(exist_ok=True, parents=True)
    make_timesheet(staging / name, 2026, 10, people)
    shutil.move(str(staging / name), root / "inbox" / "timesheets")


def drop_work_order(root: Path, staging: Path, end: str = "12/31/26", name: str = "wo_jl.pdf"):
    staging.mkdir(exist_ok=True, parents=True)
    make_work_order(staging / name, "Northwind Systems LLC", "Jordan Lee", "90", "01/01/26", end)
    shutil.move(str(staging / name), root / "inbox" / "work_orders")


def drop_invoice(root: Path, staging: Path, name: str = "Northwind Systems_Jordan Lee_1001-103126.pdf"):
    staging.mkdir(exist_ok=True, parents=True)
    make_invoice(staging / name, "Northwind Systems LLC", "NW-4417",
                 [("Jordan Lee", "152", "90.00", "$13,680.00")], "$13,680.00")
    shutil.move(str(staging / name), root / "inbox" / "invoices")


def verdicts(root: Path) -> dict:
    out = {}
    for xlsx in sorted((root / "reports").glob("*.xlsx")):
        ws = load_workbook(xlsx)["Results"]
        hdr = [c.value for c in ws[1]]
        for row in ws.iter_rows(min_row=2, values_only=True):
            d = dict(zip(hdr, row))
            out.setdefault(xlsx.name, {})[d["Invoice #"]] = d["Verdict"]
    return out


def test_state_is_written_after_a_batch(root, tmp_path):
    drop_timesheet(root, tmp_path / "s1")
    drop_work_order(root, tmp_path / "s1")
    drop_invoice(root, tmp_path / "s1")
    run = scan_once(cfg_for(root))
    assert run is not None
    state = load_state(root)
    assert state["batches"], "the batch was not remembered"
    assert state["batches"][0]["month"] == "2026-10"
    assert state["fingerprints"]["2026-10"]


def newest_report(root: Path) -> dict:
    """The verdicts of the most recently written report."""
    files = sorted((root / "reports").glob("*.xlsx"), key=lambda p: p.stat().st_mtime)
    ws = load_workbook(files[-1])["Results"]
    hdr = [c.value for c in ws[1]]
    return {d["Invoice #"]: d["Verdict"] for d in (dict(zip(hdr, r)) for r in
                                                   ws.iter_rows(min_row=2, values_only=True))}


def test_a_new_work_order_rechecks_the_earlier_invoice(root, tmp_path):
    """The invoice is MATCH once the work order is there; before that it is REVIEW_REQUIRED."""
    drop_timesheet(root, tmp_path / "s1")
    drop_invoice(root, tmp_path / "s1")
    first = scan_once(cfg_for(root))
    assert first is not None
    assert "REVIEW_REQUIRED" in newest_report(root).values()

    # the work order arrives afterwards: the same invoice must be checked again
    drop_work_order(root, tmp_path / "s2")
    time.sleep(1.1)
    second = scan_once(cfg_for(root))
    assert second is not None, "the invoice was not re-checked after the work order arrived"
    assert "MATCH" in newest_report(root).values(), f"the re-check did not produce a MATCH: {verdicts(root)}"


def test_fingerprint_changes_when_the_timesheet_is_replaced(root, tmp_path):
    """The month loaded again with different hours is a different reference.

    Both sides are measured against a loaded database: comparing a loaded month with one that has
    not been loaded yet only ever proves that "no-db" differs from a hash.
    """
    drop_timesheet(root, tmp_path / "s1")
    scan_once(cfg_for(root))
    before = reference_fingerprint(root / "recon.db", "2026-10")

    drop_timesheet(root, tmp_path / "s2", "ATT Time Report Oct v2.xlsx", CORRECTED)
    time.sleep(1.1)
    scan_once(cfg_for(root))
    after = reference_fingerprint(root / "recon.db", "2026-10")
    assert before != after


def test_no_recheck_when_the_flag_is_off(root, tmp_path):
    drop_timesheet(root, tmp_path / "s1")
    drop_work_order(root, tmp_path / "s1")
    drop_invoice(root, tmp_path / "s1")
    scan_once(cfg_for(root))
    drop_work_order(root, tmp_path / "s2")
    time.sleep(1.1)
    scan_once(cfg_for(root, recheck=False))
    assert len(list((root / "reports").glob("*.xlsx"))) == 1
