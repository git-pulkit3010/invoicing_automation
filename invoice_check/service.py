"""Registering the watcher with the operating system's own scheduler.

One command - `python -m invoice_check install` - and the watcher starts by itself and stays up.
Which scheduler that means depends on the OS, and this module is the only place that knows:

  Linux    a *user* systemd unit    ~/.config/systemd/user/invoice-check.service
  macOS    a launchd agent          ~/Library/LaunchAgents/com.invoice-check.watcher.plist
  Windows  a scheduled task         "Invoice Check", created with schtasks

Nothing here needs administrator rights: the unit is a user unit, the launchd item is a per-login
LaunchAgent rather than a machine-wide daemon, and the scheduled task triggers at logon rather than
at startup. Each is a plain file plus commands the OS already ships, so no package is added and
anyone can undo it by hand - which is what `--print` is for.

Two things every definition must get right:

  * the interpreter is the one running the installer (`sys.executable`). That is the virtualenv
    Python, the only one with pymupdf, openpyxl and pydantic; `python` from the PATH is whatever
    the machine ships, and resolving a symlink would walk out of the virtualenv.
  * the project folder is the working directory, because `python -m invoice_check` only finds the
    package there: this project is used from its folder, not pip-installed.

Every external command is run with `check=False` and its output reported, so a machine without
systemd gets a sentence saying so plus the commands to run by hand, never a traceback.
"""

from __future__ import annotations

import getpass
import os
import plistlib
import shlex
import shutil
import subprocess
import sys
from xml.sax.saxutils import escape as xml_escape
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .config import launch_agents_dir, systemd_user_unit_dir, user_data_dir
from .watcher import PROJECT

#: The watcher is started the same way on every OS: this interpreter, this package, that folder.
WATCH_ARGS = ["-m", "invoice_check", "watch"]
MODULE_ARGS = ["-m", "invoice_check"]

SYSTEMD_UNIT = "invoice-check.service"
#: systemctl names a unit without its .service suffix.
SYSTEMD_NAME = "invoice-check"
LAUNCHD_LABEL = "com.invoice-check.watcher"
TASK_NAME = "Invoice Check"

#: Which command registers a service on which OS; a name that is missing here has no installer.
SCHEDULER_TOOL = {"linux": "systemctl", "macos": "launchctl", "windows": "schtasks"}
LABELS = {"linux": SYSTEMD_UNIT, "macos": LAUNCHD_LABEL, "windows": TASK_NAME}


@dataclass
class Outcome:
    """What the installer did, and everything the user needs to see about it."""

    ok: bool
    lines: list[str] = field(default_factory=list)

    def text(self) -> str:
        return "\n".join(self.lines)


@dataclass
class CommandResult:
    """One external command and what it came back with."""

    argv: list[str]
    code: Optional[int]
    output: str

    @property
    def ok(self) -> bool:
        return self.code == 0


def current_os() -> str:
    """`linux`, `macos`, `windows` or `other` - from sys.platform, never from the filesystem.

    A Linux box that happens to have no systemd is still Linux (that is handled where systemctl is
    actually run), and a drive letter or a /proc entry says nothing about the interpreter's
    platform.
    """
    if sys.platform in ("win32", "cygwin"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("linux"):
        return "linux"
    return "other"


def interpreter() -> Path:
    """The interpreter running this installer, kept exactly as it was started."""
    return Path(sys.executable or "python").absolute()


def headless_interpreter(python: Path) -> Path:
    """pythonw.exe beside python.exe when it is there: the same interpreter, no console window."""
    candidate = python.with_name("pythonw.exe")
    return candidate if candidate.exists() else python


def quote(path: Path) -> str:
    """A path as one double-quoted word, for inside a service file or a command line.

    Spaces live in `C:\\Program Files` and in `My Documents`, and systemd, launchd and schtasks are
    all handed a single string here rather than an argument list.
    """
    return '"' + str(path).replace('"', '\\"') + '"'


# ------------------------------------------------------------ definitions --
def watch_command(python: Path, root: Path, options: tuple[str, ...] = ()) -> list[str]:
    """The program and arguments the service runs, as a plain argument list.

    `options` are the global options (--db, --config) the person installed with: a service starts
    with an almost empty environment, so anything not written into its command line is lost, and
    the watcher would quietly use a different database from the one the person loaded data into.
    """
    return [str(python)] + MODULE_ARGS + list(options) + ["watch", str(root)]


def _systemd_escape(value: str) -> str:
    """systemd expands %-specifiers everywhere in a unit, so a literal % must be doubled."""
    return value.replace("%", "%%")


def systemd_unit(python: Path, project: Path, root: Path, options: tuple[str, ...] = (),
                 path_env: str = "") -> str:
    """A systemd *user* unit: starts with the user's session, restarts the watcher if it dies.

    WorkingDirectory= takes the path as written, spaces included, and must NOT be quoted: systemd
    reads a quoted value as a relative path and refuses to start the unit. ExecStart= is the
    opposite: it is split into words, so each word with a space in it is quoted.
    """
    exec_start = " ".join(quote(Path(w)) if any(c in w for c in ' \t"\'\\') else w
                          for w in watch_command(python, root, options))
    lines = ["[Unit]",
             "Description=Invoice payment check watcher",
             "",
             "[Service]",
             "Type=simple",
             f"WorkingDirectory={_systemd_escape(str(project))}",
             f"ExecStart={_systemd_escape(exec_start)}"]
    if path_env:
        lines.append(f'Environment="PATH={_systemd_escape(path_env)}"')
    lines += ["Restart=always",
              "RestartSec=10",
              "",
              "[Install]",
              "WantedBy=default.target",
              ""]
    return "\n".join(lines)


def launchd_plist(python: Path, project: Path, root: Path, options: tuple[str, ...] = (),
                  path_env: str = "") -> str:
    """A launchd agent plist.

    `ProgramArguments` is a real argv array, so launchd passes each entry through untouched;
    quoting these paths would put literal quote marks in the program name. `KeepAlive` is a plist
    boolean, which is how launchd tells "keep it running" from "run the string true".
    """
    log = str(root / "watcher.log")
    payload = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": watch_command(python, root, options),
        "WorkingDirectory": str(project),
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }
    if path_env:
        payload["EnvironmentVariables"] = {"PATH": path_env}
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML).decode("utf-8")


def task_command_line(python: Path, root: Path, options: tuple[str, ...] = ()) -> str:
    """The task's action as one command line, every path quoted (for display and by-hand setup)."""
    return subprocess.list2cmdline(watch_command(python, root, options))


def windows_user() -> str:
    domain, user = os.environ.get("USERDOMAIN", ""), os.environ.get("USERNAME") or username()
    return f"{domain}\\{user}" if domain else user


def task_xml(python: Path, project: Path, root: Path, options: tuple[str, ...] = (),
             at_startup: bool = False, user: str = "") -> str:
    """A Task Scheduler definition, for `schtasks /Create /XML`.

    `schtasks /Create /TR` can't set what a watcher needs, and its defaults are wrong for one:
      * no "Start in" folder, so the task runs in C:\\Windows\\System32 and Python reports
        "No module named invoice_check" (this project runs from its folder, it isn't pip-installed);
      * "stop the task if it runs longer than 3 days", so the watcher silently dies on day 3;
      * "start only on AC power" and "stop if the computer switches to battery", so on a laptop it
        never starts, or stops, when unplugged;
      * no restart if it exits.
    The XML sets all four. At startup it runs as S4U: whether or not anyone is signed in, with no
    stored password (which needs an administrator prompt, and gives no access to network drives).
    """
    args = subprocess.list2cmdline(watch_command(python, root, options)[1:])
    user = user or windows_user()
    if at_startup:
        trigger = "<BootTrigger><Enabled>true</Enabled></BootTrigger>"
        logon = "S4U"
    else:
        trigger = (f"<LogonTrigger><Enabled>true</Enabled><UserId>{xml_escape(user)}</UserId>"
                   f"</LogonTrigger>")
        logon = "InteractiveToken"
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Invoice payment check watcher</Description>
  </RegistrationInfo>
  <Triggers>
    {trigger}
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{xml_escape(user)}</UserId>
      <LogonType>{logon}</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>999</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{xml_escape(str(python))}</Command>
      <Arguments>{xml_escape(args)}</Arguments>
      <WorkingDirectory>{xml_escape(str(project))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def task_xml_path() -> Path:
    """Where the task's XML is kept, so it can be read and re-imported by hand."""
    return user_data_dir() / "invoice-check-task.xml"


@dataclass(frozen=True)
class Service:
    """One OS's answer to "keep the watcher running".

    It holds the inputs - which interpreter, which project folder, which watched folder - and
    derives the rest, so a definition and the command it runs can never disagree.
    """

    os_name: str
    python: Path
    project: Path
    root: Path
    trigger: str = ""                      # scheduled task trigger: ONLOGON or ONSTART
    notes: tuple[str, ...] = ()
    options: tuple[str, ...] = ()          # global options carried into the service: --db, --config
    path_env: str = ""                     # PATH for the service, so it finds `claude` as the user does

    @property
    def label(self) -> str:
        """What the OS calls it: a unit name, a launchd label, a task name."""
        return LABELS.get(self.os_name, SYSTEMD_UNIT)

    @property
    def path(self) -> Optional[Path]:
        """Where its definition goes, or None for a scheduled task kept inside Task Scheduler."""
        if self.os_name == "linux":
            return systemd_user_unit_dir() / SYSTEMD_UNIT
        if self.os_name == "macos":
            return launch_agents_dir() / f"{LAUNCHD_LABEL}.plist"
        return None

    @property
    def command(self) -> list[str]:
        """The watcher this service is there to keep running."""
        return watch_command(self.python, self.root, self.options)

    @property
    def xml_path(self) -> Optional[Path]:
        """The scheduled task's XML file (Windows only)."""
        return task_xml_path() if self.os_name == "windows" else None

    @property
    def definition(self) -> str:
        if self.os_name == "linux":
            return systemd_unit(self.python, self.project, self.root, self.options, self.path_env)
        if self.os_name == "macos":
            return launchd_plist(self.python, self.project, self.root, self.options, self.path_env)
        if self.os_name == "windows":
            return task_xml(self.python, self.project, self.root, self.options,
                            at_startup=self.trigger == "ONSTART")
        return ""

    def install_commands(self) -> list[list[str]]:
        if self.os_name == "linux":
            return [["systemctl", "--user", "daemon-reload"],
                    ["systemctl", "--user", "enable", "--now", SYSTEMD_NAME]]
        if self.os_name == "macos":
            return [["launchctl", "load", "-w", str(self.path)]]
        if self.os_name == "windows":
            return [["schtasks", "/Create", "/TN", self.label, "/XML", str(self.xml_path), "/F"],
                    ["schtasks", "/Run", "/TN", self.label]]
        return []

    def stop_commands(self) -> list[list[str]]:
        """Take it out of the scheduler's hands; the definition file is still on disk after this."""
        if self.os_name == "linux":
            return [["systemctl", "--user", "stop", SYSTEMD_NAME],
                    ["systemctl", "--user", "disable", SYSTEMD_NAME]]
        if self.os_name == "macos":
            return [["launchctl", "bootout", f"gui/{uid()}/{LAUNCHD_LABEL}"]]
        if self.os_name == "windows":
            return [["schtasks", "/End", "/TN", self.label],
                    ["schtasks", "/Delete", "/TN", self.label, "/F"]]
        return []

    def tidy_commands(self) -> list[list[str]]:
        """What the scheduler needs to hear once its definition file is gone."""
        if self.os_name == "linux":
            return [["systemctl", "--user", "daemon-reload"]]
        return []

    def active_command(self) -> list[str]:
        """Exits 0 while the watcher is running."""
        if self.os_name == "linux":
            return ["systemctl", "--user", "is-active", "--quiet", SYSTEMD_NAME]
        if self.os_name == "macos":
            return ["launchctl", "list", LAUNCHD_LABEL]
        if self.os_name == "windows":
            return ["schtasks", "/Query", "/TN", self.label, "/FO", "LIST", "/V"]
        return []

    def runs_as(self) -> str:
        """Who starts it, and whether that needs administrator rights."""
        if self.os_name == "windows":
            return ("at logon, as whoever signs in" if self.trigger == "ONLOGON"
                    else "at boot, whether anyone is signed in or not")
        if self.os_name in ("macos", "linux"):
            return "at login, as the logged-in user, without administrator rights"
        return "unknown"

    def by_hand(self) -> list[str]:
        """The same install as the exact thing to do when the installer cannot do it."""
        lines = [f"  run the watcher yourself, from {self.project}: {display(self.command)}"]
        if self.xml_path is not None:
            lines.append(f"  save the task definition (shown by --print) as {self.xml_path}, then:")
        if self.path is not None:
            lines.append(f"  put this in {self.path}:")
            lines += [f"      {line}" for line in self.definition.splitlines()]
            lines.append("  then:")
        for argv in self.install_commands():
            lines.append(f"  {display(argv)}")
        return lines


def display(argv: list[str]) -> str:
    """One command as a line a person could paste into their own shell."""
    if current_os() == "windows":
        return subprocess.list2cmdline(argv)
    return " ".join(shlex.quote(a) for a in argv)


def username() -> str:
    """The name `loginctl enable-linger` wants, however the environment was set up."""
    try:
        return getpass.getuser()
    except OSError:
        return os.environ.get("USER") or os.environ.get("LOGNAME") or "your-user"


def uid() -> int:
    """The numeric id launchd's per-user domain is named after. Windows has no getuid."""
    return getattr(os, "getuid", lambda: 501)()


def build_service(root: Path, python: Optional[Path] = None, project: Optional[Path] = None,
                  os_name: Optional[str] = None, at_startup: bool = False,
                  options: tuple[str, ...] = (), path_env: Optional[str] = None) -> Service:
    """The service definition for one machine.

    `os_name`, `python` and `project` can be passed so the definitions can be examined for an OS
    this is not - which is how the tests read a plist on a machine without a Mac.
    """
    os_name = os_name or current_os()
    python = python or interpreter()
    project = project or PROJECT
    notes: list[str] = []

    if os_name == "windows":
        gui = headless_interpreter(python)
        if gui.name.lower() == "pythonw.exe":
            python = gui
        else:
            notes.append(f"no pythonw.exe beside {python}: a console window stays open while it runs")
        if at_startup:
            notes.append("at startup it runs whether anyone is signed in or not; registering it "
                         "needs a command prompt started as an administrator, and it can't reach "
                         "mapped network drives (use a local folder or a \\\\server\\share path)")
    elif os_name == "linux":
        notes.append(f"so it also runs when nobody is signed in, run this once: "
                     f"loginctl enable-linger {username()}")
    elif os_name not in ("macos",):
        notes.append(f"this module does not know how to install a service on {os_name} "
                     f"(sys.platform is {sys.platform})")
    if path_env is None:
        path_env = os.environ.get("PATH", "") if os_name in ("linux", "macos") else ""
    return Service(os_name, python, project, root, "ONSTART" if at_startup else "ONLOGON",
                   notes=tuple(notes), options=tuple(options), path_env=path_env)


# ---------------------------------------------------------------- running --
def run(argv: list[str], cwd: Optional[Path] = None) -> CommandResult:
    """One external command. Never raises: a scheduler this machine does not have is an answer.

    `errors="replace"` because schtasks writes its table in the console's old code page, which is
    not UTF-8, and a status line is not worth losing the whole message over.
    """
    try:
        proc = subprocess.run(list(argv), check=False, capture_output=True, text=True,
                              errors="replace", cwd=str(cwd) if cwd else None)
    except OSError as e:
        return CommandResult(list(argv), None, f"could not run {argv[0]}: {e}")
    return CommandResult(list(argv), proc.returncode, ((proc.stdout or "") + (proc.stderr or "")).strip())


def report(results: list[CommandResult]) -> tuple[bool, list[str]]:
    """One line per command, and whether all of them took."""
    lines, ok = [], True
    for r in results:
        if r.ok:
            lines.append(f"  ok      {display(r.argv)}")
            if r.output:
                lines.append(f"          {r.output.splitlines()[-1]}")
        else:
            ok = False
            lines += [f"  FAILED  {display(r.argv)}", f"          {r.output or 'no output'}"]
    return ok, lines


def missing_tool(service: Service) -> Optional[str]:
    """Why this machine cannot be handed a service at all, or None if it can."""
    tool = SCHEDULER_TOOL.get(service.os_name)
    if tool is None:
        return (f"this module does not know how to install a service on {service.os_name} "
                f"(sys.platform is {sys.platform}); run it yourself instead")
    if shutil.which(tool) is None:
        return (f"{tool} is not on the PATH, so this machine has no {service.os_name} scheduler "
                f"for me to install into")
    return None


# ------------------------------------------------------------- commands --
def describe(service: Service) -> str:
    """The exact definition and the exact commands, for --print. Writes and runs nothing."""
    lines = [f"os          : {service.os_name}",
             f"service     : {service.label}",
             f"runs as     : {service.runs_as()}",
             f"working dir : {service.project}",
             f"interpreter : {service.python}"]
    if service.path is not None:
        lines.append(f"definition  : {service.path}")
    if service.xml_path is not None:
        lines.append(f"definition  : {service.xml_path}")
        lines.append(f"command     : {task_command_line(service.python, service.root, service.options)}")
    lines += ["", "-" * 64, service.definition.rstrip("\n"), "-" * 64, "",
              "to install, in this order:"]
    if service.path is not None or service.xml_path is not None:
        lines.append(f"  write {service.path or service.xml_path}")
    lines += [f"  {display(argv)}" for argv in service.install_commands()]
    lines += ["", "to undo:"]
    lines += [f"  {display(argv)}" for argv in service.stop_commands()]
    if service.path is not None:
        lines.append(f"  rm {shlex.quote(str(service.path))}")
        lines += [f"  {display(argv)}" for argv in service.tidy_commands()]
    for note in service.notes:
        lines.append(f"\nnote: {note}")
    return "\n".join(lines)


def install(service: Service) -> Outcome:
    """Write this OS's service definition and switch it on."""
    problem = missing_tool(service)
    if problem:
        return Outcome(False, [f"the service was NOT installed: {problem}",
                               "", "instead, do this by hand:", *service.by_hand(), "",
                               "or see the whole definition: python -m invoice_check install --print"])
    lines = [f"installing the watcher as a {service.os_name} service",
             f"runs as     : {service.runs_as()}"]
    if service.path is not None:
        try:
            service.path.parent.mkdir(parents=True, exist_ok=True)
            service.path.write_text(service.definition, encoding="utf-8")
        except OSError as e:
            return Outcome(False, [f"could not write {service.path}: {e}",
                                   "", "instead, do this by hand:", *service.by_hand()])
        lines.append(f"wrote {service.path}")
    elif service.xml_path is not None:
        try:
            service.xml_path.parent.mkdir(parents=True, exist_ok=True)
            service.xml_path.write_text(service.definition, encoding="utf-16")   # schtasks wants UTF-16
        except OSError as e:
            return Outcome(False, [f"could not write {service.xml_path}: {e}",
                                   "", "instead, do this by hand:", *service.by_hand()])
        lines.append(f"task action : {task_command_line(service.python, service.root, service.options)}")
        lines.append(f"start in    : {service.project}")
    ok, command_lines = report([run(argv) for argv in service.install_commands()])
    lines += ["commands:", *command_lines]
    if not ok:
        lines += ["", "the service is not running. Read the failure above, then do it by hand:",
                  *service.by_hand()]
    lines += ["", "undo it with: python -m invoice_check uninstall"]
    lines += [f"note: {note}" for note in service.notes]
    return Outcome(ok, lines)


def _is_registered(service: Service) -> Optional[bool]:
    """Whether install() left anything behind. None when this OS cannot be asked."""
    if service.path is not None:
        return service.path.exists()
    if service.os_name == "windows":
        return run(service.active_command()).ok
    return None


def uninstall(service: Service) -> Outcome:
    """Stop the service and delete what install() created.

    The watched folder, the reports and the database are deliberately untouched: removing the thing
    that runs the checks must not also remove what was already checked.
    """
    lines = [f"removing the {service.os_name} service"]
    registered = _is_registered(service)
    problem = missing_tool(service)
    stopped = True
    if problem:
        lines.append(f"  could not stop it: {problem}")
        stopped = False
    elif registered is False:
        lines.append(f"  it was not registered with {service.os_name}, so there was nothing to stop")
    else:
        stopped, stop_lines = report([run(argv) for argv in service.stop_commands()])
        lines += ["stopped:", *stop_lines]

    removed, deleted = True, False
    if service.path is not None:
        try:
            if service.path.exists():
                service.path.unlink()
                deleted = True
                lines.append(f"removed {service.path}")
            else:
                lines.append(f"nothing to remove at {service.path}")
        except OSError as e:
            removed = False
            lines.append(f"FAILED to remove {service.path}: {e}")
    elif service.os_name == "windows":
        deleted = bool(registered)
        if service.xml_path is not None and service.xml_path.exists():
            try:
                service.xml_path.unlink()
            except OSError:
                pass
        if registered:
            lines.append(f'deleted the scheduled task "{service.label}"')
        else:
            lines.append(f'nothing to delete: there is no task named "{service.label}"')
    if removed and deleted and service.tidy_commands():
        ok, tidy = report([run(argv) for argv in service.tidy_commands()])
        lines += tidy
        removed = ok
    lines += ["", "the watched folder, its reports and the database were left exactly as they were"]
    return Outcome(stopped and removed, lines)


def status(service: Service) -> Outcome:
    """Is it registered with the OS, and is it running? One line, whatever the answer."""
    if service.os_name not in SCHEDULER_TOOL:
        return Outcome(False, [f"{service.os_name}: this module cannot install or check a service "
                               f"there (sys.platform is {sys.platform})"])
    if service.os_name == "windows":
        return _windows_status(service)
    registered = service.path is not None and service.path.exists()
    if not registered:
        return Outcome(False, [f"{service.label} on {service.os_name}: not registered "
                               f"(no file at {service.path})"])
    probe = run(service.active_command())
    lines = [f"{service.label} on {service.os_name}: registered at {service.path}, "
             f"{'running' if probe.ok else 'not running'}"]
    if probe.output:
        lines.append(f"  {probe.output.splitlines()[-1]}")
    if not probe.ok:
        lines += [f"  {display(probe.argv)} exited {probe.code}: {probe.output or 'no output'}",
                  f"  start it with: python -m invoice_check install"]
    return Outcome(probe.ok, lines)


def _windows_status(service: Service) -> Outcome:
    """schtasks /Query does both checks at once: it fails when there is no such task, and its
    detailed listing has a Status line saying Running, Ready or Disabled."""
    probe = run(service.active_command())
    if not probe.ok:
        return Outcome(False, [f'{service.label} on windows: not registered '
                               f'(no task named "{service.label}")',
                               f"  {display(probe.argv)}: {probe.output or 'no output'}"])
    task_status = _task_status_line(probe.output) or "unknown"
    running = task_status.lower() == "running"
    return Outcome(running, [f'{service.label} on windows: registered, '
                             f'{"running" if running else "not running"} '
                             f'(scheduler status: {task_status})'])


def _task_status_line(output: str) -> str:
    """The task's Status value out of schtasks' `label: value` listing."""
    for line in output.splitlines():
        key, _, value = line.partition(":")
        if key.strip().lower() == "status":
            return value.strip()
    return ""
