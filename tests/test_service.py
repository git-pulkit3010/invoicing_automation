"""The service installer: the definitions it generates, never an actual install.

Nothing in this file registers anything on the machine it runs on. The unit file is read as text,
the plist is handed to plistlib, the scheduled task is checked as an argument list, and every
external command is replaced by a recorder, so `systemctl`, `launchctl` and `schtasks` are only
ever named - on a machine that may not even have them.
"""

import plistlib
import shutil
import sys
from pathlib import Path

import pytest

from invoice_check import service as sv
from invoice_check.__main__ import main

PY = Path("/opt/Program Files/venv/bin/python")
PROJ = Path("/srv/invoice-check project")
ROOT = Path("/home/me/My Invoices")          # used only for generated text, never written to


@pytest.fixture
def calls(monkeypatch):
    """Every external command the installer runs, captured instead of executed."""
    recorded: list[list[str]] = []

    def fake_run(argv, cwd=None):
        argv = list(argv)
        recorded.append(argv)
        return sv.CommandResult(argv, 0, "ok")

    monkeypatch.setattr(sv, "run", fake_run)
    return recorded


@pytest.fixture
def scheduler(calls, monkeypatch):
    """The above, on a machine that does have its scheduler command."""
    monkeypatch.setattr(sv, "missing_tool", lambda service: None)
    return calls


@pytest.fixture
def unit_dir(tmp_path, monkeypatch):
    """Where the systemd unit goes, so the test writes into tmp and not into ~/.config."""
    target = tmp_path / "systemd-user"
    monkeypatch.setattr(sv, "systemd_user_unit_dir", lambda: target)
    return target


@pytest.fixture(autouse=True)
def task_xml_file(tmp_path, monkeypatch):
    """Where a Windows task's XML goes, so no test writes into the real user data folder."""
    target = tmp_path / "data" / "invoice-check-task.xml"
    monkeypatch.setattr(sv, "task_xml_path", lambda: target)
    return target


def task(service) -> dict:
    """The parts of a task's XML a watcher depends on, read with a real XML parser."""
    import xml.etree.ElementTree as ET
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    root = ET.fromstring(service.definition.split("?>", 1)[1])
    get = lambda path: root.findtext(path, namespaces=ns)
    return {"command": get("t:Actions/t:Exec/t:Command"), "arguments": get("t:Actions/t:Exec/t:Arguments"),
            "start_in": get("t:Actions/t:Exec/t:WorkingDirectory"),
            "time_limit": get("t:Settings/t:ExecutionTimeLimit"),
            "no_battery_block": get("t:Settings/t:DisallowStartIfOnBatteries"),
            "no_battery_stop": get("t:Settings/t:StopIfGoingOnBatteries"),
            "restarts": get("t:Settings/t:RestartOnFailure/t:Count"),
            "logon": root.find("t:Triggers/t:LogonTrigger", ns) is not None,
            "boot": root.find("t:Triggers/t:BootTrigger", ns) is not None,
            "logon_type": get("t:Principals/t:Principal/t:LogonType")}


@pytest.fixture
def agents_dir(tmp_path, monkeypatch):
    target = tmp_path / "LaunchAgents"
    monkeypatch.setattr(sv, "launch_agents_dir", lambda: target)
    return target


# ----------------------------------------------------------- detection --
@pytest.mark.parametrize("platform,expected", [
    ("linux", "linux"), ("darwin", "macos"), ("win32", "windows"), ("cygwin", "windows"),
    ("freebsd13", "other"), ("sunos", "other"),
])
def test_os_comes_from_sys_platform_only(monkeypatch, platform, expected):
    monkeypatch.setattr(sys, "platform", platform)
    assert sv.current_os() == expected


def test_headless_interpreter_prefers_pythonw(tmp_path):
    python = tmp_path / "python.exe"
    python.write_bytes(b"")
    assert sv.headless_interpreter(python) == python, "no pythonw yet: keep python"
    gui = python.with_name("pythonw.exe")
    gui.write_bytes(b"")
    assert sv.headless_interpreter(python) == gui


@pytest.mark.parametrize("os_name,tool", [("linux", "systemctl"), ("macos", "launchctl"),
                                          ("windows", "schtasks")])
def test_a_missing_scheduler_command_is_named_not_crashed(monkeypatch, os_name, tool):
    service = sv.Service(os_name, PY, PROJ, ROOT)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert tool in sv.missing_tool(service)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    assert sv.missing_tool(service) is None


def test_an_unknown_platform_names_no_command(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert sv.missing_tool(sv.Service("sunos", PY, PROJ, ROOT)) is not None


# ------------------------------------------------------------- systemd --
def test_systemd_unit_names_the_interpreter_project_and_root():
    unit = sv.systemd_unit(PY, PROJ, ROOT)
    pairs = [l.split("=", 1) for l in unit.splitlines() if "=" in l and not l.startswith("[")]
    lines = dict(pairs)
    assert lines["ExecStart"] == f'"{PY}" -m invoice_check watch "{ROOT}"'
    # unquoted: systemd reads a quoted WorkingDirectory as a relative path and won't start the unit
    assert lines["WorkingDirectory"] == str(PROJ)
    assert lines["Restart"] == "always"
    assert lines["RestartSec"] == "10"
    assert lines["Type"] == "simple"
    assert lines["Description"] == "Invoice payment check watcher"
    assert lines["WantedBy"] == "default.target"


def test_systemd_unit_is_a_user_unit_in_the_user_config_dir(unit_dir):
    service = sv.build_service(ROOT, python=PY, project=PROJ, os_name="linux")
    assert service.path == unit_dir / "invoice-check.service"
    assert "[Service]" in service.definition


def test_systemd_install_writes_the_unit_and_switches_it_on(unit_dir, scheduler):
    service = sv.build_service(ROOT, python=PY, project=PROJ, os_name="linux")
    outcome = sv.install(service)

    assert outcome.ok, outcome.text()
    assert service.path.read_text(encoding="utf-8") == service.definition
    assert scheduler == [["systemctl", "--user", "daemon-reload"],
                         ["systemctl", "--user", "enable", "--now", "invoice-check"]]
    assert str(service.path) in outcome.text(), "the user is not told where the file went"


def test_systemd_uninstall_stops_and_deletes_but_keeps_the_data(unit_dir, tmp_path, scheduler):
    service = sv.build_service(ROOT, python=PY, project=PROJ, os_name="linux")
    sv.install(service)
    mine = tmp_path / "watched folder"
    mine.mkdir()
    (mine / "recon.db").write_bytes(b"keep me")
    scheduler.clear()

    outcome = sv.uninstall(service)
    assert outcome.ok, outcome.text()
    assert not service.path.exists()
    assert scheduler == [["systemctl", "--user", "stop", "invoice-check"],
                         ["systemctl", "--user", "disable", "invoice-check"],
                         ["systemctl", "--user", "daemon-reload"]]
    assert (mine / "recon.db").read_bytes() == b"keep me"
    assert "left exactly as they were" in outcome.text()


def test_install_tells_the_user_about_lingering(unit_dir, scheduler):
    outcome = sv.install(sv.build_service(ROOT, python=PY, project=PROJ, os_name="linux"))
    assert "loginctl enable-linger" in outcome.text()


# --------------------------------------------------------------- launchd --
def test_launchd_plist_is_a_valid_agent():
    payload = plistlib.loads(sv.launchd_plist(PY, PROJ, ROOT).encode("utf-8"))
    assert payload["ProgramArguments"] == [str(PY), "-m", "invoice_check", "watch", str(ROOT)]
    assert payload["WorkingDirectory"] == str(PROJ)
    assert payload["RunAtLoad"] is True
    assert payload["Label"] == "com.invoice-check.watcher"
    for key in ("StandardOutPath", "StandardErrorPath"):
        assert payload[key] == str(ROOT / "watcher.log"), f"{key} is not the watcher's own log"


def test_launchd_keepalive_is_a_boolean_not_a_string():
    """launchd reads <string>true</string> as a job name, not as 'keep it running'."""
    text = sv.launchd_plist(PY, PROJ, ROOT)
    payload = plistlib.loads(text.encode("utf-8"))
    assert payload["KeepAlive"] is True and isinstance(payload["KeepAlive"], bool)
    assert "<true/>" in text and "<string>true</string>" not in text


def test_launchd_agent_lives_in_the_user_launch_agents_dir(agents_dir):
    service = sv.build_service(ROOT, python=PY, project=PROJ, os_name="macos")
    assert service.path == agents_dir / "com.invoice-check.watcher.plist"


def test_launchd_install_writes_the_plist_and_loads_it(agents_dir, scheduler):
    service = sv.build_service(ROOT, python=PY, project=PROJ, os_name="macos")
    outcome = sv.install(service)
    assert outcome.ok, outcome.text()
    assert plistlib.loads(service.path.read_bytes())["KeepAlive"] is True
    assert scheduler == [["launchctl", "load", "-w", str(service.path)]]


def test_launchd_uninstall_boots_it_out_and_deletes_the_plist(agents_dir, scheduler):
    service = sv.build_service(ROOT, python=PY, project=PROJ, os_name="macos")
    sv.install(service)
    scheduler.clear()
    assert sv.uninstall(service).ok
    assert scheduler[0][:2] == ["launchctl", "bootout"]
    assert not service.path.exists()


# ------------------------------------------------------------- schtasks --
def test_schtasks_command_line_quotes_every_path():
    assert sv.task_command_line(PY, ROOT) == f'"{PY}" -m invoice_check watch "{ROOT}"'


def test_schtasks_creates_the_task_from_xml_at_logon_by_default(task_xml_file):
    service = sv.build_service(ROOT, python=PY, project=PROJ, os_name="windows")
    create, start = service.install_commands()
    assert create[:2] == ["schtasks", "/Create"]
    assert create[create.index("/TN") + 1] == "Invoice Check"
    assert create[create.index("/XML") + 1] == str(task_xml_file)
    assert "/F" in create
    assert start == ["schtasks", "/Run", "/TN", "Invoice Check"]      # running now, not at next logon
    t = task(service)
    assert t["logon"] and not t["boot"] and t["logon_type"] == "InteractiveToken"
    assert service.path is None, "a scheduled task has no unit file of its own"


def test_schtasks_task_starts_in_the_project_folder_and_never_times_out():
    """The four Task Scheduler defaults that would break a watcher, each overridden."""
    t = task(sv.build_service(ROOT, python=PY, project=PROJ, os_name="windows"))
    assert t["start_in"] == str(PROJ)                 # else: "No module named invoice_check"
    assert t["time_limit"] == "PT0S"                  # else: stopped after 3 days
    assert t["no_battery_block"] == "false" and t["no_battery_stop"] == "false"   # laptops
    assert int(t["restarts"]) > 0                     # restarted if it ever exits
    assert t["command"] == str(PY)
    assert t["arguments"] == f'-m invoice_check watch "{ROOT}"'


def test_schtasks_install_writes_the_xml_as_utf16(calls, monkeypatch, task_xml_file):
    monkeypatch.setattr(sv, "missing_tool", lambda service: None)
    service = sv.build_service(ROOT, python=PY, project=PROJ, os_name="windows")
    outcome = sv.install(service)
    assert outcome.ok, outcome.text()
    assert task_xml_file.read_bytes()[:2] in (b"\xff\xfe", b"\xfe\xff")   # BOM: schtasks reads UTF-16
    assert "<WorkingDirectory>" in task_xml_file.read_text(encoding="utf-16")
    assert f"start in    : {PROJ}" in outcome.text()


def test_schtasks_at_startup_switches_the_trigger_and_says_it_needs_admin():
    service = sv.build_service(ROOT, python=PY, project=PROJ, os_name="windows", at_startup=True)
    t = task(service)
    assert t["boot"] and not t["logon"]
    assert t["logon_type"] == "S4U"                   # runs with nobody signed in, no stored password
    assert "administrator" in " ".join(service.notes)


def test_schtasks_uses_pythonw_when_it_is_there(tmp_path):
    python = tmp_path / "python.exe"
    python.write_bytes(b"")
    (tmp_path / "pythonw.exe").write_bytes(b"")
    service = sv.build_service(ROOT, python=python, project=PROJ, os_name="windows")
    assert task(service)["command"] == str(tmp_path / "pythonw.exe")
    assert service.notes == ()


def test_schtasks_falls_back_to_python_and_says_why(tmp_path):
    python = tmp_path / "python.exe"
    python.write_bytes(b"")
    service = sv.build_service(ROOT, python=python, project=PROJ, os_name="windows")
    assert task(service)["command"] == str(python)
    assert "console window" in " ".join(service.notes)


def test_schtasks_install_and_uninstall_only_name_schtasks(calls, monkeypatch):
    monkeypatch.setattr(sv, "missing_tool", lambda service: None)
    service = sv.build_service(ROOT, python=PY, project=PROJ, os_name="windows")
    assert sv.install(service).ok
    assert sv.uninstall(service).ok
    assert {argv[0] for argv in calls} == {"schtasks"}
    assert [a[1] for a in calls] == ["/Create", "/Run", "/Query", "/End", "/Delete"]


def test_uninstalling_twice_is_not_an_error(calls, monkeypatch, tmp_path):
    """Being asked to remove something that is already gone is a report, not a failure."""
    monkeypatch.setattr(sv, "missing_tool", lambda service: None)
    monkeypatch.setattr(sv, "systemd_user_unit_dir", lambda: tmp_path / "units")
    monkeypatch.setattr(sv, "launch_agents_dir", lambda: tmp_path / "LaunchAgents")
    for name in ("linux", "macos"):
        calls.clear()
        outcome = sv.uninstall(sv.build_service(ROOT, python=PY, project=PROJ, os_name=name))
        assert outcome.ok, outcome.text()
        assert calls == [], f"{name} ran a stop command for a service that was never installed"
        assert "nothing to" in outcome.text()


@pytest.mark.parametrize("listing,running", [
    ("Status:                 Running", True),
    ("Status:                 Ready", False),
    ("Status:                 Disabled", False),
])
def test_windows_status_reads_the_tasks_status_line(monkeypatch, listing, running):
    service = sv.build_service(ROOT, python=PY, project=PROJ, os_name="windows")
    monkeypatch.setattr(sv, "run",
                        lambda argv, cwd=None: sv.CommandResult(list(argv), 0, listing))
    outcome = sv.status(service)
    assert outcome.ok is running
    assert ("running" if running else "not running") in outcome.text()


def test_windows_status_says_not_registered_when_the_task_is_absent(monkeypatch):
    service = sv.build_service(ROOT, python=PY, project=PROJ, os_name="windows")
    monkeypatch.setattr(sv, "run", lambda argv, cwd=None:
                        sv.CommandResult(list(argv), 1, "ERROR: The system cannot find the file."))
    outcome = sv.status(service)
    assert not outcome.ok and "not registered" in outcome.text()


# ---------------------------------------------------------------- status --
def test_status_says_one_plain_line_when_nothing_is_installed(unit_dir):
    outcome = sv.status(sv.build_service(ROOT, python=PY, project=PROJ, os_name="linux"))
    assert not outcome.ok
    assert len(outcome.text().splitlines()) == 1
    assert "not registered" in outcome.text()


def test_status_reports_registered_and_running(unit_dir, monkeypatch):
    unit_dir.mkdir()
    (unit_dir / "invoice-check.service").write_text("[Unit]", encoding="utf-8")
    monkeypatch.setattr(sv, "run", lambda argv, cwd=None: sv.CommandResult(list(argv), 0, "active"))
    outcome = sv.status(sv.build_service(ROOT, python=PY, project=PROJ, os_name="linux"))
    assert outcome.ok and "registered" in outcome.text() and "running" in outcome.text()


def test_status_reports_registered_but_stopped(unit_dir, monkeypatch):
    unit_dir.mkdir()
    (unit_dir / "invoice-check.service").write_text("[Unit]", encoding="utf-8")
    monkeypatch.setattr(sv, "run", lambda argv, cwd=None: sv.CommandResult(list(argv), 3, "inactive"))
    outcome = sv.status(sv.build_service(ROOT, python=PY, project=PROJ, os_name="linux"))
    assert not outcome.ok and "not running" in outcome.text()
    assert "invoice_check install" in outcome.text()


# ------------------------------------------------- what it refuses to do --
def test_install_without_a_scheduler_reports_rather_than_crashing(unit_dir, calls, monkeypatch):
    monkeypatch.setattr(sv, "missing_tool", lambda service: "systemctl is not on the PATH")
    outcome = sv.install(sv.build_service(ROOT, python=PY, project=PROJ, os_name="linux"))
    text = outcome.text()
    assert not outcome.ok
    assert "systemctl is not on the PATH" in text
    assert "--print" in text, "the user is not offered the way to do it by hand"
    assert "-m invoice_check watch" in text, "the command to run by hand is missing"
    assert calls == [] and not unit_dir.exists(), "it touched the machine it just said it could not"


def test_a_failing_command_is_reported_with_its_output(unit_dir, calls, monkeypatch):
    monkeypatch.setattr(sv, "missing_tool", lambda service: None)

    def failing(argv, cwd=None):
        argv = list(argv)
        calls.append(argv)
        return sv.CommandResult(argv, 1, "Failed to connect to bus: No such file or directory")

    monkeypatch.setattr(sv, "run", failing)
    outcome = sv.install(sv.build_service(ROOT, python=PY, project=PROJ, os_name="linux"))
    assert not outcome.ok
    assert "Failed to connect to bus" in outcome.text()
    assert "FAILED" in outcome.text()


def test_an_unwritable_unit_dir_is_a_message_not_a_traceback(monkeypatch, calls, tmp_path):
    blocked = tmp_path / "blocked"
    blocked.write_text("not a folder", encoding="utf-8")
    monkeypatch.setattr(sv, "systemd_user_unit_dir", lambda: blocked / "user")
    monkeypatch.setattr(sv, "missing_tool", lambda service: None)
    outcome = sv.install(sv.build_service(ROOT, python=PY, project=PROJ, os_name="linux"))
    assert not outcome.ok and "could not write" in outcome.text()
    assert calls == []


def test_an_unknown_platform_is_said_plainly(calls):
    service = sv.build_service(ROOT, python=PY, project=PROJ, os_name="sunos")
    outcome = sv.install(service)
    assert not outcome.ok and calls == []
    assert "does not know how to install a service on sunos" in outcome.text()
    assert "-m invoice_check watch" in outcome.text()


# ---------------------------------------------------------------- --print --
def test_print_shows_the_definition_and_touches_nothing(unit_dir, calls):
    service = sv.build_service(ROOT, python=PY, project=PROJ, os_name="linux")
    text = sv.describe(service)
    assert f'"{PY}" -m invoice_check watch "{ROOT}"' in text
    assert f'WorkingDirectory={PROJ}\n' in text
    assert "systemctl --user enable --now invoice-check" in text
    assert calls == [] and not unit_dir.exists()


def test_print_includes_the_undo_commands(unit_dir, calls):
    text = sv.describe(sv.build_service(ROOT, python=PY, project=PROJ, os_name="macos"))
    assert "launchctl bootout" in text and "launchctl load -w" in text
    assert calls == []


def test_cli_install_print_changes_nothing_and_exits_zero(unit_dir, calls, monkeypatch):
    monkeypatch.setenv("INVOICE_CHECK_ROOT", str(ROOT))
    monkeypatch.setenv("INVOICE_CHECK_CONFIG", str(unit_dir / "absent.json"))
    assert main(["install", "--print"]) == 0
    assert calls == [] and not unit_dir.exists()


def test_cli_install_takes_its_root_from_the_settings(unit_dir, calls, monkeypatch, tmp_path, capsys):
    watched = tmp_path / "a folder with spaces"
    monkeypatch.setenv("INVOICE_CHECK_ROOT", str(watched))
    monkeypatch.setenv("INVOICE_CHECK_CONFIG", str(tmp_path / "absent.json"))
    assert main(["install", "--print"]) == 0
    assert f'watch "{watched}"' in capsys.readouterr().out


def test_cli_install_root_flag_overrides_the_settings(unit_dir, calls, monkeypatch, tmp_path, capsys):
    override = tmp_path / "chosen"
    monkeypatch.setenv("INVOICE_CHECK_ROOT", str(tmp_path / "from-settings"))
    monkeypatch.setenv("INVOICE_CHECK_CONFIG", str(tmp_path / "absent.json"))
    assert main(["install", "--print", "--root", str(override)]) == 0
    out = capsys.readouterr().out
    assert f'watch {override}' in out and "from-settings" not in out


def test_cli_status_exits_nonzero_when_absent(unit_dir, calls, monkeypatch, capsys):
    monkeypatch.setenv("INVOICE_CHECK_CONFIG", str(unit_dir / "absent.json"))
    assert main(["status"]) == 1
    assert "not registered" in capsys.readouterr().out


# ------------------------------------------------------------ interpreter --
def test_the_service_runs_the_interpreter_that_installed_it(unit_dir):
    """sys.executable, unresolved: the virtualenv python is the only one with the dependencies."""
    service = sv.build_service(ROOT, project=PROJ, os_name="linux")
    running = Path(sys.executable).absolute()
    assert str(running) in service.definition
    resolved = str(running.resolve())
    if resolved != str(running):
        assert resolved not in service.definition, "it followed the virtualenv symlink out of it"


# --------------------------------------------- what the service inherits --
def test_the_service_keeps_the_database_and_config_it_was_installed_with(unit_dir, calls, monkeypatch,
                                                                          tmp_path, capsys):
    """A service starts with an empty environment: --db and --config must be in its command line."""
    monkeypatch.setattr(sv, "current_os", lambda: "linux")
    monkeypatch.setenv("INVOICE_CHECK_CONFIG", str(tmp_path / "absent.json"))
    cfg = tmp_path / "team settings.json"
    cfg.write_text("{}")
    assert main(["--db", str(tmp_path / "shared" / "recon.db"), "--config", str(cfg),
                 "install", "--print", "--root", str(tmp_path / "in")]) == 0
    out = capsys.readouterr().out
    exec_start = next(l for l in out.splitlines() if l.startswith("ExecStart="))
    assert f"--db {tmp_path / 'shared' / 'recon.db'}" in exec_start
    assert f'--config "{cfg}"' in exec_start
    assert exec_start.index("--db") < exec_start.index(" watch ")      # global options come first


def test_linux_and_macos_services_get_the_installers_path(monkeypatch):
    """So `claude` is found by the service the same way it is found in the person's terminal:
    systemd and launchd otherwise give a bare PATH without ~/.local/bin or Homebrew."""
    monkeypatch.setenv("PATH", "/home/me/.local/bin:/opt/homebrew/bin:/usr/bin")
    unit = sv.build_service(ROOT, python=PY, project=PROJ, os_name="linux").definition
    assert 'Environment="PATH=/home/me/.local/bin:/opt/homebrew/bin:/usr/bin"' in unit
    plist = plistlib.loads(sv.build_service(ROOT, python=PY, project=PROJ, os_name="macos").definition.encode())
    assert plist["EnvironmentVariables"]["PATH"] == "/home/me/.local/bin:/opt/homebrew/bin:/usr/bin"


def test_percent_signs_are_escaped_for_systemd():
    unit = sv.systemd_unit(PY, Path("/srv/100% done"), ROOT, path_env="/a%b")
    assert "WorkingDirectory=/srv/100%% done" in unit and "PATH=/a%%b" in unit


@pytest.mark.skipif(shutil.which("systemd-analyze") is None, reason="systemd-analyze not installed")
def test_systemd_accepts_the_generated_unit(tmp_path):
    """The real check: systemd's own parser, on a unit with spaces in every path."""
    import subprocess
    project = tmp_path / "invoice check project"
    project.mkdir()
    unit = tmp_path / "invoice-check.service"
    unit.write_text(sv.systemd_unit(Path(sys.executable), project, tmp_path / "My Invoices",
                                    ("--db", str(tmp_path / "my db" / "recon.db"))))
    out = subprocess.run(["systemd-analyze", "verify", str(unit)], capture_output=True, text=True)
    problems = [l for l in (out.stdout + out.stderr).splitlines()
                if "WorkingDirectory" in l or "fatal" in l.lower() or "bad unit" in l.lower()]
    assert problems == [], problems
