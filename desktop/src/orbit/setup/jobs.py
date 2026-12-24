"""The login jobs: launchd agents on macOS, systemd user units on Linux."""

from __future__ import annotations

import os
import plistlib
import shlex
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .. import paths
from . import SetupError, bundle, proc

NAMES = ("orbitd", "mpris", "applet")  # in starting order
State = Literal["on", "off", "blocked", "unsupported"]
# "blocked": set up here, but switched off in the system's own settings.


@dataclass(frozen=True)
class Job:
    name: str
    args: tuple[str, ...] = ()

    @property
    def argv(self) -> tuple[str, ...]:
        """What the program itself gets, as its lock file records it."""
        return ("--replace", *self.args)


class Launchd:
    where = "System Settings > General > Login Items"

    def __init__(self) -> None:
        self.domain = f"gui/{os.getuid()}"

    def label(self, name: str) -> str:
        return f"{paths.job_prefix()}.{name}"

    def path(self, name: str) -> Path:
        return paths.jobs_dir() / f"{self.label(name)}.plist"

    def definition(self, job: Job) -> dict:
        app = paths.app_dir().absolute()
        log = str(paths.log_dir().absolute() / f"{job.name}-crash.log")
        return {
            "Label": self.label(job.name),
            "ProgramArguments": [str(bundle.executable(app)), "-P", "-m", "orbit.run", job.name, *job.argv],
            "EnvironmentVariables": {
                "__PYVENV_LAUNCHER__": str(app / "current" / "bin" / "python"),
                "ORBIT_JOB": self.label(job.name),
                **paths.overrides(),
            },
            "RunAtLoad": True,
            # Quitting the applet lasts until the next login; orbitd is always there.
            "KeepAlive": True if job.name == "orbitd" else {"SuccessfulExit": False},
            # Not throttled like background work: orbitd plays sound.
            "ProcessType": "Interactive",
            "ExitTimeOut": 15,
            "AssociatedBundleIdentifiers": bundle.identifier(),
            "StandardOutPath": log,
            "StandardErrorPath": log,
        }

    def write(self, jobs: list[Job]) -> None:
        paths.log_dir().mkdir(parents=True, exist_ok=True)
        for job in jobs:
            paths.write_private(self.path(job.name), plistlib.dumps(self.definition(job)))

    def args(self, name: str) -> tuple[str, ...] | None:
        """The arguments of the job as it is set up now."""
        try:
            argv = plistlib.loads(self.path(name).read_bytes())["ProgramArguments"]
            return tuple(argv[argv.index("--replace") + 1 :])
        except (OSError, ValueError, KeyError, plistlib.InvalidFileException):
            return None

    def _loaded(self, name: str) -> bool:
        return bool(proc.run(["launchctl", "list", self.label(name)], check=False).strip())

    def start(self, name: str) -> bool:
        """Whether it is started now rather than at the next login."""
        service = f"{self.domain}/{self.label(name)}"
        if self._loaded(name):
            proc.run(["launchctl", "bootout", service], check=False)
            deadline = time.monotonic() + 20
            while self._loaded(name) and time.monotonic() < deadline:
                time.sleep(0.1)
        proc.run(["launchctl", "enable", service])
        proc.run(["launchctl", "bootstrap", self.domain, self.path(name)])
        return True

    def restart(self, name: str) -> None:
        proc.run(["launchctl", "kickstart", "-k", f"{self.domain}/{self.label(name)}"])

    def disable(self) -> None:
        """A loaded job keeps running without its file; it is only not loaded at the next login."""
        for name in NAMES:
            self.path(name).unlink(missing_ok=True)

    def state(self) -> State:
        path = self.path("orbitd")
        if not path.exists():
            return "off"
        return "blocked" if _needs_approval(path) else "on"


def _needs_approval(plist: Path) -> bool:
    """Whether the job is switched off in Login Items. Asks the system without a prompt."""
    try:
        import objc
    except ImportError:
        return False
    try:
        with objc.autorelease_pool():
            objc.loadBundle("ServiceManagement", {}, "/System/Library/Frameworks/ServiceManagement.framework")
            url = objc.lookUpClass("NSURL").fileURLWithPath_(str(plist))
            # SMAppServiceStatusRequiresApproval
            return objc.lookUpClass("SMAppService").statusForLegacyURL_(url) == 2
    except (AttributeError, ValueError, objc.error):  # macOS before 13
        return False


UNIT = """\
[Unit]
Description={description}
{unit}
[Service]
ExecStart={command}
{environment}Restart={restart}
RestartSec=2

[Install]
WantedBy={target}
"""
GRAPHICAL = "PartOf=graphical-session.target\nAfter=graphical-session.target\n"
DISPLAY = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY")


class Systemd:
    where = "systemd"
    descriptions = {
        "orbitd": "Orbit: connects to your phone",
        "mpris": "Orbit: phone media in the desktop's media controls",
        "applet": "Orbit: tray applet",
    }

    def label(self, name: str) -> str:
        prefix = paths.job_prefix()
        own = "" if prefix == paths.DEFAULT_JOB_PREFIX else f"{prefix}."
        return f"{own}{'orbitd' if name == 'orbitd' else f'orbit-{name}'}.service"

    def path(self, name: str) -> Path:
        return paths.jobs_dir() / self.label(name)

    def definition(self, job: Job) -> str:
        python = paths.app_dir().absolute() / "current" / "bin" / "python"
        env = {"ORBIT_JOB": self.label(job.name), **paths.overrides()}
        daemon = job.name == "orbitd"
        return UNIT.format(
            description=self.descriptions[job.name],
            unit="StartLimitIntervalSec=0\n" if daemon else GRAPHICAL,
            command=" ".join(
                _quote(a).replace("$", "$$") for a in (str(python), "-P", "-m", "orbit.run", job.name, *job.argv)
            ),
            environment="".join(f"Environment={_quote(f'{k}={v}')}\n" for k, v in env.items()),
            restart="always" if daemon else "on-failure",
            target="default.target" if daemon else "graphical-session.target",
        )

    def write(self, jobs: list[Job]) -> None:
        for job in jobs:
            paths.write_private(self.path(job.name), self.definition(job).encode())
        self._ctl("daemon-reload")
        self._ctl("enable", *(self.label(j.name) for j in jobs))

    def args(self, name: str) -> tuple[str, ...] | None:
        try:
            line = next(x for x in self.path(name).read_text().splitlines() if x.startswith("ExecStart="))
            argv = [a.replace("%%", "%").replace("$$", "$") for a in shlex.split(line.removeprefix("ExecStart="))]
            return tuple(argv[argv.index("--replace") + 1 :])
        except (OSError, ValueError, StopIteration):
            return None

    def start(self, name: str) -> bool:
        if name != "orbitd" and not self._session():
            return False  # the next graphical login starts it
        self._ctl("restart", self.label(name))
        return True

    def _session(self) -> bool:
        """Whether there is a desktop to show something on, with systemd knowing its display."""
        if self._ctl("is-active", "graphical-session.target", check=False).strip() == "active":
            return True
        display = [k for k in DISPLAY if os.environ.get(k)]
        if display:
            self._ctl("import-environment", *display)
        return bool(display)

    def restart(self, name: str) -> None:
        self._ctl("restart", self.label(name))

    def disable(self) -> None:
        """Disabled units keep running."""
        known = [self.label(n) for n in NAMES if self.path(n).exists()]
        if known:
            self._ctl("disable", *known)

    def state(self) -> State:
        if not shutil.which("systemctl"):
            return "unsupported"
        if not self.path("orbitd").exists():
            return "off"
        enabled = self._ctl("is-enabled", self.label("orbitd"), check=False).strip()
        return "on" if enabled == "enabled" else "blocked" if enabled.startswith("masked") else "off"

    def _ctl(self, *args: str, check: bool = True) -> str:
        return proc.run(["systemctl", "--user", *args], check=check)


def _quote(arg: str) -> str:
    """One word of a unit file, where % starts a specifier. (In a command, $ also starts a variable.)"""
    arg = arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{arg}"'


Backend = Launchd | Systemd


def backend() -> Backend:
    if sys.platform == "darwin":
        return Launchd()
    if sys.platform.startswith("linux"):
        return Systemd()
    raise SetupError(f"starting at login is not supported on {sys.platform}")
