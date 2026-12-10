"""One watcher per root: a live holder is respected, a dead one is taken over."""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from invoice_check.watcher import (LOCK_FILE, WatchConfig, acquire_lock, ensure_layout,
                                   lock_holder, pid_alive, release_lock, watch)


def dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def write_lock(root: Path, pid: int) -> None:
    (root / LOCK_FILE).write_text(json.dumps({"pid": pid}), encoding="utf-8")


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "watched"
    ensure_layout(r)
    return r


def cfg_for(root: Path, **kw) -> WatchConfig:
    defaults = dict(root=root, db=root / "recon.db", interval=0.05, settle=0, agent_cmd=None)
    defaults.update(kw)
    return WatchConfig(**defaults)


def test_pid_alive():
    assert pid_alive(os.getpid())
    assert not pid_alive(dead_pid())
    assert not pid_alive(0)


def test_acquire_and_release(root):
    assert acquire_lock(root)
    assert lock_holder(root) == os.getpid()
    release_lock(root)
    assert lock_holder(root) is None
    assert not (root / LOCK_FILE).exists()


def test_stale_lock_is_taken_over(root):
    write_lock(root, dead_pid())
    assert acquire_lock(root)
    assert lock_holder(root) == os.getpid()


def test_live_holder_blocks(root):
    write_lock(root, os.getpid())
    assert not acquire_lock(root)


def test_corrupt_lock_is_stale(root):
    (root / LOCK_FILE).write_text("not json", encoding="utf-8")
    assert acquire_lock(root)


def test_release_keeps_someone_elses_lock(root):
    write_lock(root, dead_pid())
    release_lock(root)
    assert (root / LOCK_FILE).exists()


def test_once_yields_to_holder(root):
    (root / "inbox" / "invoices" / "x_1001-103126.pdf").write_bytes(b"%PDF-1.4 fake")
    write_lock(root, os.getpid())
    watch(cfg_for(root), once=True)
    assert (root / "inbox" / "invoices" / "x_1001-103126.pdf").exists()


def test_drain_yields_to_holder(root):
    (root / "inbox" / "invoices" / "x_1001-103126.pdf").write_bytes(b"%PDF-1.4 fake")
    write_lock(root, os.getpid())
    watch(cfg_for(root), drain=True, drain_seconds=1)
    assert (root / "inbox" / "invoices" / "x_1001-103126.pdf").exists()


def test_lock_released_after_once(root):
    watch(cfg_for(root), once=True)
    assert lock_holder(root) is None


def test_resident_waits_for_holder_then_takes_over(root):
    write_lock(root, os.getpid())
    stop = threading.Event()
    t = threading.Thread(target=watch, args=(cfg_for(root),), kwargs={"stop": stop}, daemon=True)
    t.start()
    time.sleep(0.2)
    assert t.is_alive()                       # waiting, not exited
    release_lock(root)                        # the short run "finishes"
    for _ in range(100):
        if lock_holder(root) == os.getpid():
            break
        time.sleep(0.02)
    assert lock_holder(root) == os.getpid()   # the resident took over
    stop.set()
    t.join(timeout=5)
    assert not t.is_alive()
    assert lock_holder(root) is None
