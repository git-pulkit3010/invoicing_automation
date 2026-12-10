"""The Claude Code session hook: opening Claude flushes the inbox and surfaces new reports.

Two jobs, both cheap and both silent when there is nothing to say:

  session_hook(settings)
    Called by `python -m invoice_check session-hook` (via session_hook.py, which Claude Code
    runs at SessionStart). If files are waiting in the inbox and no watcher holds the lock,
    it starts a detached `watch --drain` and says so. If a report appeared since the last
    session, it says what is in it (verdict counts), so the agent can relay it without being
    asked. Nothing pending and nothing new -> empty string, no context, no tokens.

  register_hook / remove_hook
    Write (or take) the SessionStart entry in Claude Code's user settings.json. The command
    is two quoted paths - the venv's Python and session_hook.py beside the package - so it
    works from any working directory, on any OS, with no nested-quote escaping.

The hook never raises into the session: a broken config or a locked file must not stop
someone from opening Claude. Errors go to ROOT/hook.log when there is a ROOT, and the
command exits 0 either way.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional

from .config import Settings
from .watcher import PROJECT, inbox_pending, lock_holder

#: What identifies our entry inside settings.json, so re-installing replaces instead of stacking.
HOOK_MARKER = "session_hook.py"

#: Claude Code's user-level settings file (hooks registered here apply to every session).
def claude_settings_file() -> Path:
    return Path.home() / ".claude" / "settings.json"


def hook_command(python: Path, project: Path, config: Optional[Path] = None) -> str:
    """The exact command line Claude Code should run at SessionStart."""
    cmd = f'"{python}" "{project / "session_hook.py"}"'
    if config:
        cmd += f' --config "{config}"'
    return cmd


def latest_report(root: Path) -> Optional[Path]:
    from .ledger import LEDGER_NAME
    reports = ([p for p in (root / "reports").glob("*.xlsx") if p.name != LEDGER_NAME]
               if (root / "reports").is_dir() else [])
    return max(reports, key=lambda p: p.stat().st_mtime) if reports else None


def verdict_counts(xlsx: Path) -> dict[str, int]:
    """{MATCH: n, MISMATCH: n, REVIEW_REQUIRED: n} from a report's Results sheet."""
    from openpyxl import load_workbook
    counts = {"MATCH": 0, "MISMATCH": 0, "REVIEW_REQUIRED": 0}
    try:
        wb = load_workbook(xlsx, read_only=True)
        rows = list(wb["Results"].iter_rows(values_only=True))
        wb.close()
    except Exception:
        return counts
    if not rows:
        return counts
    hdr = list(rows[0])
    if "Verdict" not in hdr:
        return counts
    i = hdr.index("Verdict")
    for r in rows[1:]:
        if r[i] in counts:
            counts[r[i]] += 1
    return counts


def _spawn_once(settings: Settings) -> None:
    """Start `watch --once` detached, so the session never waits for invoices to be read."""
    argv = [sys.executable, "-m", "invoice_check"]
    if settings.config_file:
        argv += ["--config", str(settings.config_file)]
    argv += ["--db", str(settings.db), "watch", str(settings.root), "--drain"]
    kwargs: dict = dict(cwd=str(PROJECT), stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if sys.platform == "win32":
        kwargs["creationflags"] = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                                   | subprocess.CREATE_NO_WINDOW)
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(argv, **kwargs)


def _hook_state(root: Path) -> dict:
    try:
        return json.loads((root / "hook_state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def session_hook(settings: Settings, spawn: Callable[[Settings], None] = _spawn_once) -> str:
    """What Claude should be told at session start. '' when there is nothing to say."""
    root = settings.root
    if not (root / "inbox").is_dir():
        return ""                                       # not set up on this machine yet
    lines = []
    total = inbox_pending(root)
    if total:
        holder = lock_holder(root)
        if holder is None:
            spawn(settings)
            lines.append(f"Invoice check: {total} file(s) waiting in {root / 'inbox'}; a background "
                         f"check was started. Reports appear in {root / 'reports'}.")
        else:
            lines.append(f"Invoice check: {total} file(s) waiting in {root / 'inbox'}; the watcher "
                         f"(pid {holder}) is handling them. Reports appear in {root / 'reports'}.")
    report = latest_report(root)
    if report is not None:
        state = _hook_state(root)
        mtime = report.stat().st_mtime
        if state.get("report") != report.name or state.get("mtime") != mtime:
            c = verdict_counts(report)
            lines.append(f"Invoice check: new report {report.name} - {c['MATCH']} MATCH, "
                         f"{c['MISMATCH']} MISMATCH, {c['REVIEW_REQUIRED']} REVIEW_REQUIRED. "
                         f"If the user asks, read it and relay the verdicts; never decide payment yourself.")
            try:
                (root / "hook_state.json").write_text(
                    json.dumps({"report": report.name, "mtime": mtime}), encoding="utf-8")
            except OSError:
                pass                                    # saying it twice is better than crashing
    return "\n".join(lines)


# ------------------------------------------------- registration in settings --
def _read_settings(path: Path) -> dict:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object at the top level")
    return data


def _strip_ours(session_start: list) -> list:
    """The SessionStart groups without our entry (and without groups it leaves empty)."""
    out = []
    for group in session_start:
        hooks = [h for h in group.get("hooks", []) if HOOK_MARKER not in str(h.get("command", ""))]
        if hooks:
            out.append({**group, "hooks": hooks})
    return out


def register_hook(settings_path: Path, command: str, timeout: int = 60) -> str:
    """Add (or replace) our SessionStart entry. Returns what was done, for the command to print."""
    data = _read_settings(settings_path)
    hooks = data.setdefault("hooks", {})
    session = hooks.setdefault("SessionStart", [])
    existed = any(HOOK_MARKER in str(h.get("command", ""))
                  for g in session for h in g.get("hooks", []))
    hooks["SessionStart"] = _strip_ours(session) + [
        {"hooks": [{"type": "command", "command": command, "timeout": timeout}]}]
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return ("replaced" if existed else "added") + f" the SessionStart hook in {settings_path}"


def remove_hook(settings_path: Path) -> str:
    if not settings_path.exists():
        return f"no {settings_path}; nothing to remove"
    data = _read_settings(settings_path)
    session = data.get("hooks", {}).get("SessionStart", [])
    kept = _strip_ours(session)
    if len(kept) == len(session):
        return f"no invoice-check hook in {settings_path}; nothing to remove"
    if kept:
        data["hooks"]["SessionStart"] = kept
    else:
        data["hooks"].pop("SessionStart", None)
        if not data["hooks"]:
            data.pop("hooks")
    settings_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return f"removed the SessionStart hook from {settings_path}"
