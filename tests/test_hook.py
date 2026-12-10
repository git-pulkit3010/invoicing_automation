"""The session hook: silent when nothing is new, a detached drain when files wait,
verdict counts when a report appeared; and the Claude settings registration."""

import json
import os
import time
from pathlib import Path

import pytest
from openpyxl import Workbook

from invoice_check import hook
from invoice_check.__main__ import main
from invoice_check.config import Settings
from invoice_check.watcher import LOCK_FILE, ensure_layout


@pytest.fixture
def settings(tmp_path):
    root = tmp_path / "watch"
    ensure_layout(root)
    return Settings(db=tmp_path / "recon.db", root=root)


def drop_invoice(root: Path, name="Vendor_Person_1001-103126.pdf"):
    (root / "inbox" / "invoices" / name).write_bytes(b"%PDF-1.4 fake")


def make_report(root: Path, name="20261210-120000_2026-10.xlsx") -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "Results"
    ws.append(["Verdict", "Pay?", "Message", "Vendor", "Invoice #", "Consultant"])
    ws.append(["MATCH", "Yes", "pay", "V1", "1", "A"])
    ws.append(["MISMATCH", "No", "no", "V2", "2", "B"])
    ws.append(["REVIEW_REQUIRED", "No", "review", "V3", "3", "C"])
    p = root / "reports" / name
    wb.save(p)
    return p


def test_silent_when_nothing_new(settings):
    calls = []
    assert hook.session_hook(settings, spawn=calls.append) == ""
    assert calls == []


def test_silent_when_not_set_up(tmp_path):
    s = Settings(db=tmp_path / "r.db", root=tmp_path / "never-created")
    assert hook.session_hook(s, spawn=lambda _: pytest.fail("spawned")) == ""


def test_pending_starts_background_check(settings):
    drop_invoice(settings.root)
    calls = []
    text = hook.session_hook(settings, spawn=calls.append)
    assert len(calls) == 1
    assert "1 file(s)" in text and "background" in text


def test_pending_yields_to_running_watcher(settings):
    drop_invoice(settings.root)
    (settings.root / LOCK_FILE).write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    calls = []
    text = hook.session_hook(settings, spawn=calls.append)
    assert calls == []
    assert "watcher" in text


def test_temp_files_are_not_pending(settings):
    inbox = settings.root / "inbox" / "invoices"
    for n in ("~$half.pdf", ".hidden.pdf", "copy.crdownload", "notes.txt"):
        (inbox / n).write_bytes(b"x")
    assert hook.session_hook(settings, spawn=lambda _: pytest.fail("spawned")) == ""


def test_new_report_announced_once(settings):
    report = make_report(settings.root)
    text = hook.session_hook(settings, spawn=lambda s: None)
    assert "1 MATCH, 1 MISMATCH, 1 REVIEW_REQUIRED" in text
    assert report.name in text
    assert hook.session_hook(settings, spawn=lambda s: None) == ""   # already told
    later = time.time() + 10
    os.utime(report, (later, later))                                  # updated in place
    assert "1 MATCH" in hook.session_hook(settings, spawn=lambda s: None)


def test_ledger_is_not_a_batch_report(settings):
    report = make_report(settings.root)
    led = settings.root / "reports" / "LEDGER.xlsx"
    led.write_bytes(b"x")
    later = time.time() + 100
    os.utime(led, (later, later))                      # newer than any batch report
    text = hook.session_hook(settings, spawn=lambda s: None)
    assert report.name in text and "LEDGER" not in text


def test_hook_command_quotes_paths(tmp_path):
    cmd = hook.hook_command(tmp_path / "py", tmp_path / "skill")
    assert f'"{tmp_path / "py"}"' in cmd
    assert "session_hook.py" in cmd
    assert "--config" not in cmd
    assert '--config "c.json"' in hook.hook_command(tmp_path / "py", tmp_path / "skill", Path("c.json"))


def test_register_adds_replaces_and_preserves(tmp_path):
    f = tmp_path / "settings.json"
    f.write_text(json.dumps({"other": 1, "hooks": {"SessionStart": [
        {"hooks": [{"type": "command", "command": "someone-else"}]}]}}), encoding="utf-8")
    hook.register_hook(f, '"py" "session_hook.py"')
    hook.register_hook(f, '"py2" "session_hook.py"')                  # replace, not stack
    data = json.loads(f.read_text())
    assert data["other"] == 1
    cmds = [h["command"] for g in data["hooks"]["SessionStart"] for h in g["hooks"]]
    assert cmds.count("someone-else") == 1
    assert sum("session_hook.py" in c for c in cmds) == 1
    assert '"py2"' in " ".join(cmds)


def test_remove_takes_only_ours(tmp_path):
    f = tmp_path / "settings.json"
    f.write_text(json.dumps({"hooks": {"SessionStart": [
        {"hooks": [{"type": "command", "command": "someone-else"}]}]}}), encoding="utf-8")
    hook.register_hook(f, '"py" "session_hook.py"')
    hook.remove_hook(f)
    data = json.loads(f.read_text())
    cmds = [h["command"] for g in data["hooks"]["SessionStart"] for h in g["hooks"]]
    assert cmds == ["someone-else"]
    hook.remove_hook(f)                                               # idempotent
    assert "nothing to remove" in hook.remove_hook(f)


def test_remove_last_entry_cleans_up(tmp_path):
    f = tmp_path / "settings.json"
    hook.register_hook(f, '"py" "session_hook.py"')
    hook.remove_hook(f)
    assert json.loads(f.read_text()) == {}


def test_register_rejects_broken_json(tmp_path):
    f = tmp_path / "settings.json"
    f.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        hook.register_hook(f, "x")


def test_cli_session_hook(settings, monkeypatch, capsys):
    monkeypatch.setenv("INVOICE_CHECK_ROOT", str(settings.root))
    monkeypatch.setenv("INVOICE_CHECK_DB", str(settings.db))
    make_report(settings.root)
    assert main(["session-hook"]) == 0
    assert "1 MATCH" in capsys.readouterr().out
    assert main(["session-hook"]) == 0                                # second run: silent
    assert capsys.readouterr().out == ""


def test_cli_session_hook_survives_broken_config(tmp_path, monkeypatch, capsys):
    bad = tmp_path / "config.json"
    bad.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("INVOICE_CHECK_CONFIG", str(bad))
    assert main(["session-hook"]) == 0
    assert capsys.readouterr().out == ""


def test_cli_hook_install_print_and_remove(tmp_path, capsys):
    f = tmp_path / "settings.json"
    assert main(["hook-install", "--settings", str(f), "--print"]) == 0
    assert not f.exists()
    assert "session_hook.py" in capsys.readouterr().out
    assert main(["hook-install", "--settings", str(f)]) == 0
    assert f.exists()
    assert main(["hook-install", "--settings", str(f), "--remove"]) == 0
    assert json.loads(f.read_text()) == {}
