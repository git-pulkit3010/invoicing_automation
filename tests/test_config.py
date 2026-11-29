"""Config resolution and the agent command: the parts that must work on every OS."""

import json
import os
import sys
from pathlib import Path

import pytest

from invoice_check.agent import DEFAULT_AGENT_CMD, build_argv, resolve_executable, split_command
from invoice_check.config import (Settings, default_config_file, describe_environment, expand_path,
                                  load_settings, read_config_file, user_config_dir, write_config_file)

# ------------------------------------------------------------------ config --
def test_defaults_need_no_config_file():
    s = load_settings(Path("/nonexistent/does-not-exist.json"))
    assert s.db.is_absolute() and s.root.is_absolute()
    assert s.interval == 5.0 and s.settle == 10.0
    assert s.agent_workers == 4 and s.agent_timeout == 600.0

def test_config_file_is_read(tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"db": "check.db", "root": "watched", "interval": 2, "agent_workers": 9}))
    s = load_settings(cfg)
    assert s.db == tmp_path / "check.db"            # relative to the config file's folder
    assert s.root == tmp_path / "watched"
    assert s.interval == 2.0 and s.agent_workers == 9

def test_environment_overrides_the_config_file(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"interval": 2}))
    monkeypatch.setenv("INVOICE_CHECK_INTERVAL", "11")
    monkeypatch.setenv("INVOICE_CHECK_DB", str(tmp_path / "from-env.db"))
    s = load_settings(cfg)
    assert s.interval == 11.0
    assert s.db == tmp_path / "from-env.db"

def test_command_line_overrides_everything(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"interval": 2}))
    monkeypatch.setenv("INVOICE_CHECK_INTERVAL", "11")
    s = load_settings(cfg, {"interval": 30})
    assert s.interval == 30.0

def test_unknown_setting_is_an_error(tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"nonsense": 1}))
    with pytest.raises(ValueError, match="unknown setting"):
        read_config_file(cfg)

def test_broken_json_is_an_error(tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text("{not json")
    with pytest.raises(ValueError, match="not valid JSON"):
        read_config_file(cfg)

def test_missing_config_file_is_not_an_error(tmp_path):
    assert read_config_file(tmp_path / "missing.json") == {}

def test_paths_expand_user_and_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_DATA", "somewhere")
    assert expand_path("$MY_DATA/x") == Path("somewhere/x").resolve()
    assert expand_path("~") == Path.home()
    assert expand_path("") is None
    assert expand_path(None) is None

def test_written_config_file_can_be_read_back(tmp_path):
    s = Settings(db=tmp_path / "a.db", root=tmp_path / "b", interval=7.0)
    path = write_config_file(tmp_path / "config.json", s)
    again = load_settings(path)
    assert again.db == tmp_path / "a.db" and again.root == tmp_path / "b"
    assert again.interval == 7.0

def test_config_dir_is_per_os():
    d = user_config_dir()
    assert d.is_absolute()
    if sys.platform == "win32":
        assert "AppData" in str(d)
    elif sys.platform == "darwin":
        assert "Application Support" in str(d)
    else:
        assert ".config" in str(d)

def test_describe_environment_mentions_the_separator():
    text = describe_environment()
    assert os.sep in text
    assert "config file" in text

# ------------------------------------------------------------------- agent --
def test_command_splits_into_arguments():
    assert split_command("claude -p --model haiku") == ["claude", "-p", "--model", "haiku"]

def test_quoted_argument_keeps_its_spaces():
    assert split_command('"C:/Program Files/agent.exe" --flag') == ["C:/Program Files/agent.exe", "--flag"]

def test_placeholders_are_filled_in(tmp_path):
    argv = build_argv(["prog", "--dir", "{work}", "{prompt}"], "THE PROMPT", tmp_path, tmp_path)
    assert argv[2] == str(tmp_path)
    assert argv[3] == "THE PROMPT"

def test_default_agent_command_is_claude_code():
    assert "claude" in DEFAULT_AGENT_CMD
    assert "{prompt}" in DEFAULT_AGENT_CMD and "{work}" in DEFAULT_AGENT_CMD

def test_executable_is_found_on_path():
    found = resolve_executable("python3" if sys.platform != "win32" else "python")
    assert found and Path(found).exists()
