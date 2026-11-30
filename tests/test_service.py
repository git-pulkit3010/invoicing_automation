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
    assert lines["WorkingDirectory"] == f'"{PROJ}"'
    assert lines["Restart"] == "always"
    assert lines["RestartSec"] == "10"
    assert lines["Type"] == "simple"
    assert lines["Description"] == "Invoice payment check watcher"
    assert lines["After"] == "network-online.target"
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


def test_schtasks_creates_the_task_at_logon_by_default():
    service = sv.build_service(ROOT, python=PY, project=PROJ, os_name="windows")
    argv = service.install_commands()[0]
    assert argv[:2] == ["schtasks", "/Create"]
    assert argv[argv.index("/TN") + 1] == "Invoice Check"
    assert argv[argv.index("/SC") + 1] == "ONLOGON"
    assert argv[argv.index("/TR") + 1] == f'"{PY}" -m invoice_check watch "{ROOT}"'
    assert "/F" in argv
    assert service.path is None, "a scheduled task has no definition file of its own"


def test_schtasks_at_startup_switches_the_trigger_and_says_it_needs_admin():
    service = sv.build_service(ROOT, python=PY, project=PROJ, os_name="windows", at_startup=True)
    assert service.install_commands()[0][-3] == "/SC"
    assert service.install_commands()[0][-2] == "ONSTART"
    assert "administrator" in " ".join(service.notes)


def test_schtasks_uses_pythonw_when_it_is_there(tmp_path):
    python = tmp_path / "python.exe"
    python.write_bytes(b"")
    (tmp_path / "pythonw.exe").write_bytes(b"")
    service = sv.build_service(ROOT, python=python, project=PROJ, os_name="windows")
    assert service.definition.startswith(f'"{tmp_path / "pythonw.exe"}"')
    assert service.notes == ()


def test_schtasks_falls_back_to_python_and_says_why(tmp_path):
    python = tmp_path / "python.exe"
    python.write_bytes(b"")
    service = sv.build_service(ROOT, python=python, project=PROJ, os_name="windows")
    assert f'"{python}"' in service.definition
    assert "console window" in " ".join(service.notes)


def test_schtasks_install_and_uninstall_only_name_schtasks(calls, monkeypatch):
    monkeypatch.setattr(sv, "missing_tool", lambda service: None)
    service = sv.build_service(ROOT, python=PY, project=PROJ, os_name="windows")
    assert sv.install(service).ok
    assert sv.uninstall(service).ok
    assert {argv[0] for argv in calls} == {"schtasks"}
    assert [a[1] for a in calls] == ["/Create", "/Query", "/End", "/Delete"]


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
    assert f'WorkingDirectory="{PROJ}"' in text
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
    assert f'watch "{override}"' in out and "from-settings" not in out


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
