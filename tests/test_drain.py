"""--drain: keep scanning until the inbox is empty, but never forever."""

import shutil
import time
from pathlib import Path

import pytest

from fixtures import make_timesheet, weekdays
from invoice_check.watcher import WatchConfig, ensure_layout, inbox_pending, lock_holder, watch

OCT = weekdays(2026, 10)
PEOPLE = [{"attuid": "jl001", "first": "JORDAN", "last": "LEE", "days": OCT[:19]}]


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "watched"
    ensure_layout(r)
    return r


def cfg_for(root: Path, **kw) -> WatchConfig:
    defaults = dict(root=root, db=root / "recon.db", interval=0.05, settle=0, agent_cmd=None)
    defaults.update(kw)
    return WatchConfig(**defaults)


def test_drain_loads_and_exits(root, tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    make_timesheet(staging / "ATT Oct.xlsx", 2026, 10, PEOPLE)
    shutil.move(str(staging / "ATT Oct.xlsx"), root / "inbox" / "timesheets")
    watch(cfg_for(root), drain=True, drain_seconds=5)
    assert inbox_pending(root) == 0
    assert lock_holder(root) is None
    assert list((root / "processed" / "timesheets").rglob("*.xlsx"))


def test_drain_waits_for_settle(root, tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    make_timesheet(staging / "ATT Oct.xlsx", 2026, 10, PEOPLE)
    shutil.move(str(staging / "ATT Oct.xlsx"), root / "inbox" / "timesheets")
    t0 = time.time()
    watch(cfg_for(root, settle=0.4), drain=True, drain_seconds=5)
    assert time.time() - t0 >= 0.3                    # it waited, not read half-arrived files
    assert inbox_pending(root) == 0


def test_drain_gives_up_on_blocked_invoices(root):
    (root / "inbox" / "invoices" / "V_P_1001-103126.pdf").write_bytes(b"%PDF-1.4 fake")
    t0 = time.time()
    watch(cfg_for(root), drain=True, drain_seconds=0.3)   # no timesheet: it can never progress
    assert time.time() - t0 < 5
    assert (root / "inbox" / "invoices" / "V_P_1001-103126.pdf").exists()
    assert lock_holder(root) is None
