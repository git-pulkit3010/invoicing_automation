"""Configuration and paths that work the same on Windows, macOS and Linux.

Everything the tool needs to know about *where* things live and *how* to behave
comes from one `Settings` object. Settings are resolved in this order, each
step overriding the previous one:

  1. built-in defaults (see `Settings()` below)
  2. a config file (JSON) - `~/.invoice_check/config.json` by default
  3. environment variables (`INVOICE_CHECK_*`)
  4. command-line flags

Paths are stored as `pathlib.Path` and expanded with `expanduser()` / `expandvars()`
so `~`, `%USERPROFILE%` and `$HOME` all work. Nothing in this project ever builds
a path by concatenating strings with "/" - `Path` handles the separators, so the
same code produces `C:\\Users\\me\\invoices` on Windows and `/home/me/invoices`
on Linux.

The config file is optional. With no config file and no flags the tool still
runs, using sensible per-OS defaults.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Optional

APP_NAME = "invoice-check"

#: Where the config file lives when the user doesn't say otherwise.
#:   Windows : %APPDATA%\invoice-check\config.json
#:   macOS   : ~/Library/Application Support/invoice-check/config.json
#:   Linux   : $XDG_CONFIG_HOME/invoice-check/config.json  (~/.config/...)
def user_config_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / APP_NAME

def default_config_file() -> Path:
    return user_config_dir() / "config.json"

#: Where the tool keeps its database and working files when nobody says otherwise.
def user_data_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(base) / APP_NAME

def default_db_path() -> Path:
    return user_data_dir() / "recon.db"

def default_root() -> Path:
    return user_data_dir() / "watch"

#: Where a *user* systemd unit belongs, so the watcher needs no administrator rights.
#: Derived from the same config directory rule as above: XDG's config dir, plus systemd/user.
def systemd_user_unit_dir() -> Path:
    return user_config_dir().parent / "systemd" / "user"

#: Where a per-login launchd agent belongs on macOS (as opposed to /Library/LaunchDaemons,
#: which runs at boot and does need administrator rights).
def launch_agents_dir() -> Path:
    return Path.home() / "Library" / "LaunchAgents"

def expand_path(value: Any) -> Optional[Path]:
    """Turn a config value into an absolute, expanded Path. None stays None."""
    if value is None:
        return None
    if isinstance(value, Path):
        p = value
    else:
        text = str(value).strip()
        if not text:
            return None
        p = Path(os.path.expandvars(text)).expanduser()
    # relative paths in a config file are relative to the config file itself
    return p if p.is_absolute() else (Path.cwd() / p)

@dataclass
class Settings:
    """Everything configurable, resolved and ready to use."""

    db: Path = field(default_factory=default_db_path)
    root: Path = field(default_factory=default_root)
    agent_cmd: Optional[str] = None
    interval: float = 5.0
    settle: float = 10.0
    month: Optional[str] = None
    agent_workers: int = 4
    agent_timeout: float = 600.0
    record: bool = False
    no_agent: bool = False
    once: bool = False
    config_file: Optional[Path] = None

    def __post_init__(self) -> None:
        self.db = expand_path(self.db) or default_db_path()
        self.root = expand_path(self.root) or default_root()
        if self.config_file:
            self.config_file = expand_path(self.config_file)

    def to_dict(self) -> dict:
        out = {}
        for f in fields(self):
            v = getattr(self, f.name)
            out[f.name] = str(v) if isinstance(v, Path) else v
        return out

#: Settings that may be set through an INVOICE_CHECK_* environment variable.
ENV_PREFIX = "INVOICE_CHECK_"

def _env_overrides() -> dict:
    """Read INVOICE_CHECK_* from the environment (upper-case names)."""
    out = {}
    for f in fields(Settings):
        key = ENV_PREFIX + f.name.upper()
        if key not in os.environ:
            continue
        raw = os.environ[key]
        if f.type in (bool, "bool"):
            out[f.name] = raw.strip().lower() in ("1", "true", "yes", "on")
        elif f.type in (int, "int"):
            try:
                out[f.name] = int(raw)
            except ValueError:
                continue
        elif f.type in (float, "float"):
            try:
                out[f.name] = float(raw)
            except ValueError:
                continue
        else:
            out[f.name] = raw
    return out

def read_config_file(path: Optional[Path]) -> dict:
    """Load a JSON config file. A missing file is not an error; a broken one is."""
    if path is None:
        return {}
    path = expand_path(path)
    if path is None or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ValueError(f"{path}: not valid JSON ({e})") from e
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object at the top level")
    known = {f.name for f in fields(Settings)}
    unknown = set(data) - known
    if unknown:
        raise ValueError(f"{path}: unknown setting(s): {', '.join(sorted(unknown))}")
    return data

def _relative_to_base(data: dict, base: Optional[Path]) -> dict:
    """A relative path in a config file is relative to that config file's folder."""
    if base is None:
        return data
    for key in ("db", "root"):
        value = data.get(key)
        if value is None:
            continue
        p = Path(os.path.expandvars(str(value))).expanduser()
        if not p.is_absolute():
            data[key] = base / p
    return data

def load_settings(config_file: Optional[Path] = None,
                  overrides: Optional[dict] = None) -> Settings:
    """Defaults -> config file -> environment -> explicit overrides.

    `overrides` holds the command-line flags; a None value means "not given",
    so it does not override anything.
    """
    if config_file is None and os.environ.get(ENV_PREFIX + "CONFIG"):
        config_file = Path(os.environ[ENV_PREFIX + "CONFIG"])
    if config_file is None:
        candidate = default_config_file()
        config_file = candidate if candidate.exists() else None
    data = read_config_file(config_file)
    base = expand_path(config_file).parent if config_file else None
    data = _relative_to_base(data, base)
    data.update(_env_overrides())
    for key, value in (overrides or {}).items():
        if value is not None:
            data[key] = value
    data.pop("config_file", None)
    known = {f.name for f in fields(Settings)}
    data = {k: v for k, v in data.items() if k in known}
    return Settings(config_file=expand_path(config_file), **data)

def write_config_file(path: Path, settings: Settings) -> Path:
    """Write a config file the user can edit."""
    path = expand_path(path) or default_config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = settings.to_dict()
    data.pop("config_file", None)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path

def describe_environment() -> str:
    """A short, human-readable summary of the OS-specific bits (for `config --show`)."""
    return "\n".join([
        f"platform        : {sys.platform}",
        f"python          : {sys.executable}",
        f"config dir      : {user_config_dir()}",
        f"config file     : {default_config_file()}",
        f"data dir        : {user_data_dir()}",
        f"default db      : {default_db_path()}",
        f"default root    : {default_root()}",
        f"path separator  : {os.sep}",
    ])
