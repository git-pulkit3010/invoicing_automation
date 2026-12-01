"""Running the agent that reads the invoices the rules can't settle.

The agent is any command line program that reads a prompt and writes a JSON
file. Claude Code is the default, but nothing here is Claude-specific: the
command is a template string with `{prompt}`, `{work}` and `{project}` in it,
and the program is found on PATH the same way on every OS.

OS notes (this is where the old POSIX-only code broke on Windows):
  * `shlex.split` is POSIX-only - it eats backslashes, so a Windows path like
    `C:\\Program Files\\...` came out mangled. We use `shlex.split(..., posix=False)`
    on Windows and strip the quotes ourselves.
  * On Windows a command is often `claude.cmd` / `claude.exe`; `subprocess` needs
    the extension and the full path, which `shutil.which` gives us.
  * The prompt goes where the command asks for it ({prompt}); a command without
    {prompt} gets it on stdin. Never both: Claude Code would read it twice.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

#: Claude Code, headless, small fast model, may only read and write files.
DEFAULT_AGENT_CMD = "claude -p --model haiku --add-dir {work} --allowedTools Read,Write -- {prompt}"

#: Extensions Windows treats as runnable scripts.
WINDOWS_EXECUTABLE_SUFFIXES = (".cmd", ".bat", ".exe", ".com", ".ps1")

def split_command(cmd: str) -> list[str]:
    """Split a command template into arguments, on any OS.

    On Windows `shlex.split` with posix=False keeps the quotes inside the
    arguments, so we strip a matching pair ourselves.
    """
    if sys.platform == "win32":
        parts = shlex.split(cmd, posix=False)
        out = []
        for p in parts:
            if len(p) >= 2 and p[0] == p[-1] and p[0] in ("\"", "'"):
                p = p[1:-1]
            out.append(p)
        return out
    return shlex.split(cmd)

def resolve_executable(name: str) -> Optional[str]:
    """Find a program on PATH. On Windows the extension matters, so try each."""
    found = shutil.which(name)
    if found:
        return found
    if sys.platform == "win32":
        base = shutil.which(name)
        if base:
            return base
        for suffix in WINDOWS_EXECUTABLE_SUFFIXES:
            found = shutil.which(name + suffix)
            if found:
                return found
    return None

@dataclass
class AgentResult:
    ok: bool
    message: str
    output: str = ""
    returncode: Optional[int] = None

def build_argv(template: list[str], prompt: str, work: Path, project: Path) -> list[str]:
    """Fill the placeholders in the command template."""
    subs = {"{prompt}": prompt, "{work}": str(work), "{project}": str(project)}
    argv = []
    for arg in template:
        for key, value in subs.items():
            arg = arg.replace(key, value)
        argv.append(arg)
    return argv

def prompt_channel(template: list[str], argv: list[str], prompt: str, shell: bool) -> tuple[list[str], str]:
    """Send the prompt exactly once: as the argument the template asks for, or else on stdin.

    Sending it both ways made Claude Code read it twice (stdin is added to the prompt). And through
    cmd.exe (an npm-installed `claude.cmd` on Windows) an argument is cut at its first line break
    and its quotes are re-read, so there the prompt argument is dropped and stdin carries it;
    `claude -p` reads its prompt from stdin when none is given.
    """
    takes_arg = any("{prompt}" in t for t in template)
    if takes_arg and not shell:
        return argv, ""
    if takes_arg:
        keep = [a for t, a in zip(template, argv) if "{prompt}" not in t]
        if keep and keep[-1] == "--":
            keep.pop()
        return keep, prompt
    return argv, prompt


def run_agent(template: list[str], prompt: str, work: Path, project: Path,
              timeout: float = 600.0, cwd: Optional[Path] = None) -> AgentResult:
    """Run the agent once and report what happened.

    The prompt is passed both as an argument (for commands that take one) and on
    stdin (for commands that don't), so any agent program can be plugged in.
    """
    argv = build_argv(template, prompt, work, project)
    if not argv:
        return AgentResult(False, "the agent command is empty")
    exe = resolve_executable(argv[0])
    if exe is None:
        return AgentResult(False, f"agent command not found on PATH: {argv[0]}")
    argv = [exe] + argv[1:]
    # A .cmd/.bat on Windows has to go through the command interpreter.
    shell = sys.platform == "win32" and exe.lower().endswith((".cmd", ".bat"))
    argv, stdin = prompt_channel(template, argv, prompt, shell)
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                              cwd=str(cwd or work), shell=shell, input=stdin,
                              env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    except subprocess.TimeoutExpired:
        return AgentResult(False, f"agent timed out after {timeout:.0f}s")
    except OSError as e:
        return AgentResult(False, f"agent could not be started: {e}")
    output = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        return AgentResult(False, f"agent exited with code {proc.returncode}", output, proc.returncode)
    return AgentResult(True, "ok", output, proc.returncode)
