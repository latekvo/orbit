"""The login jobs' definitions, and turning them on and off, against fake launchctl and systemctl."""

import plistlib
import shlex
import sys
from pathlib import Path

import pytest

from orbit import instance, paths
from orbit.setup import SetupError, autostart, bundle, install, jobs, proc
from orbit.setup.jobs import Job, Launchd, Systemd

NAME = 'Ann\'s "50% $HOME" \\ Laptop'


class Calls(list):
    """Records what would have been run, and answers it."""

    def __init__(self, monkeypatch):
        self.answers = {}
        monkeypatch.setattr(proc, "run", self.run)

    def run(self, cmd, **_):
        self.append([str(c) for c in cmd])
        for start, answer in self.answers.items():
            if " ".join(self[-1]).startswith(start):
                return answer(self) if callable(answer) else answer
        return ""


@pytest.fixture
def calls(monkeypatch):
    return Calls(monkeypatch)


def test_launchd_job(isolated_setup, calls):
    backend = Launchd()
    backend.write([Job("orbitd", ("--name", NAME)), Job("applet")])
    files = sorted(p.name for p in (isolated_setup / "jobs").iterdir())
    assert files == ["dev.orbit.unittest.applet.plist", "dev.orbit.unittest.orbitd.plist"]
    orbitd, applet = (plistlib.loads(backend.path(n).read_bytes()) for n in ("orbitd", "applet"))
    app = isolated_setup / "app"
    assert orbitd["ProgramArguments"][0] == str(app / "Orbit.app/Contents/MacOS/Orbit")
    assert orbitd["ProgramArguments"][3:] == ["orbit.run", "orbitd", "--replace", "--name", NAME]
    env = orbitd["EnvironmentVariables"]
    assert env["__PYVENV_LAUNCHER__"] == str(app / "current/bin/python")
    # The job must find the same files as the command that set it up.
    assert env["ORBIT_CONFIG_DIR"] == str(isolated_setup / "config") and env["ORBIT_JOB"] == orbitd["Label"]
    assert (orbitd["KeepAlive"], applet["KeepAlive"]) == (True, {"SuccessfulExit": False})
    assert orbitd["RunAtLoad"] and applet["RunAtLoad"] and orbitd["ProcessType"] == "Interactive"
    assert orbitd["AssociatedBundleIdentifiers"] == plistlib.loads(bundle.info())["CFBundleIdentifier"]
    assert backend.args("orbitd") == ("--name", NAME) and backend.args("mpris") is None


def test_launchd_replaces_a_loaded_job_and_leaves_it_running_when_off(calls):
    backend = Launchd()
    backend.write([Job("orbitd")])
    label = "dev.orbit.unittest.orbitd"
    booted_out = f"launchctl bootout {backend.domain}/{label}".split()
    calls.answers["launchctl list"] = lambda c: "" if booted_out in c else '{ "PID" = 1; }'
    backend.start("orbitd")
    assert [c[1] for c in calls if c[1] != "list"] == ["bootout", "enable", "bootstrap"]
    assert calls[-1] == ["launchctl", "bootstrap", backend.domain, str(backend.path("orbitd"))]
    calls.clear()
    backend.disable()
    assert not backend.path("orbitd").exists() and not calls


@pytest.mark.parametrize("approval, state", [(False, "on"), (True, "blocked")])
def test_launchd_state(calls, monkeypatch, approval, state):
    monkeypatch.setattr(jobs, "_needs_approval", lambda plist: approval)
    backend = Launchd()
    assert backend.state() == "off"
    backend.write([Job("orbitd")])
    assert backend.state() == state


@pytest.mark.skipif(sys.platform != "darwin", reason="asks macOS")
def test_login_items_can_be_asked_about(tmp_path):
    assert jobs._needs_approval(tmp_path / "none.plist") is False


def test_systemd_units(isolated_setup, calls):
    backend = Systemd()
    backend.write([Job("orbitd", ("--name", NAME)), Job("mpris"), Job("applet")])
    assert calls == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", *(f"dev.orbit.unittest.{u}.service" for u in UNITS)],
    ]
    orbitd, applet = backend.path("orbitd").read_text(), backend.path("applet").read_text()
    command = next(x for x in orbitd.splitlines() if x.startswith("ExecStart="))
    assert shlex.split(command)[-1] == NAME.replace("%", "%%").replace("$", "$$")
    assert backend.args("orbitd") == ("--name", NAME)
    assert "Restart=always" in orbitd and "WantedBy=default.target" in orbitd
    assert "Restart=on-failure" in applet and "WantedBy=graphical-session.target" in applet
    assert f'Environment="ORBIT_CONFIG_DIR={isolated_setup / "config"}"' in orbitd


UNITS = ("orbitd", "orbit-mpris", "orbit-applet")


def test_systemd_unit_names_without_a_test_prefix(monkeypatch):
    monkeypatch.delenv("ORBIT_JOB_PREFIX")
    assert [Systemd().label(n) for n in jobs.NAMES] == [f"{u}.service" for u in UNITS]


def test_systemd_starts_the_frontends_only_on_a_desktop(calls, monkeypatch):
    for k in jobs.DISPLAY:
        monkeypatch.delenv(k, raising=False)
    backend = Systemd()
    assert backend.start("applet") is False
    assert not [c for c in calls if "restart" in c]
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    backend.start("applet")
    assert calls[-2][2:] == ["import-environment", "WAYLAND_DISPLAY"] and "restart" in calls[-1]


@pytest.fixture
def installed(monkeypatch):
    """turn_on() up to where it touches the system: the version it installs, what runs, and what it starts."""

    class Fake(Launchd):
        started = []

        def start(self, name):
            self.started.append(name)

    fake = Fake()
    fake.started.clear()
    fake.running = {}
    version = paths.app_dir() / "versions" / "1.0.0"
    monkeypatch.setattr(jobs, "backend", lambda: fake)
    monkeypatch.setattr(jobs, "_needs_approval", lambda plist: False)
    monkeypatch.setattr(install, "install", lambda say: version)
    monkeypatch.setattr(install, "has_applet", lambda v: True)
    monkeypatch.setattr(install, "wait_until_up", lambda *a: None)
    monkeypatch.setattr(install, "runs", lambda name, v: fake.running.get(name))
    return fake


def test_on_keeps_how_orbitd_runs_now(installed, monkeypatch):
    status = {"name": "My Laptop", "lan": "browsing", "ble": "off"}
    monkeypatch.setattr(autostart, "call_once", lambda *a, **k: status)
    autostart.turn_on(print)
    assert installed.args("orbitd") == ("--name", "My Laptop", "--no-ble")
    assert installed.started == ["orbitd", "applet"]
    autostart.turn_on(print, name="Other", no_mdns=True)
    assert installed.args("orbitd") == ("--name", "Other", "--no-ble", "--no-mdns")


def test_on_without_a_running_orbitd_keeps_the_job_as_it_was(installed):
    installed.write([Job("orbitd", ("--name", "My Laptop"))])
    autostart.turn_on(print)
    assert installed.args("orbitd") == ("--name", "My Laptop")


def test_on_leaves_a_job_alone_that_runs_as_it_should(installed):
    def running(name, argv, job=True):
        return instance.Instance(1, "1.0.0", "", installed.label(name) if job else None, argv)

    installed.running = {"orbitd": running("orbitd", ("--replace",)), "applet": running("applet", ("--replace",))}
    autostart.turn_on(print)
    assert installed.started == []
    installed.running["applet"] = running("applet", ("--replace",), job=False)  # started by hand
    autostart.turn_on(print, name="New")
    assert installed.started == ["orbitd", "applet"]


def test_a_name_that_would_break_the_job_file_is_refused(installed):
    with pytest.raises(SetupError, match="characters"):
        autostart.turn_on(print, name="a\nExecStart=/bin/sh")
    assert not Path(installed.path("orbitd")).exists()


def test_uv_is_found_without_a_path(monkeypatch, tmp_path):
    monkeypatch.delenv("UV", raising=False)
    monkeypatch.setenv("PATH", "/nonexistent")
    monkeypatch.setattr(proc, "UV_DIRS", (str(tmp_path),))
    with pytest.raises(SetupError, match="uv is missing"):
        proc.find_uv()
    (tmp_path / "uv").touch(mode=0o755)
    assert proc.find_uv() == str(tmp_path / "uv")
