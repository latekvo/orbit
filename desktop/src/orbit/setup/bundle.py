"""Orbit.app: the executable of the macOS login jobs, for an identity macOS can grant permissions to.

It is a copy of the Python interpreter with an Info.plist. Its ad hoc signature ties the Bluetooth and
local network permissions to these exact bytes, so it stays as it is for as long as it can.
"""

from __future__ import annotations

import plistlib
import shutil
import subprocess
from pathlib import Path

from .. import paths
from . import proc

INFO = {
    "CFBundleName": "Orbit",
    "CFBundleDisplayName": "Orbit",
    "CFBundleExecutable": "Orbit",
    "CFBundlePackageType": "APPL",
    "CFBundleShortVersionString": "1",
    "CFBundleVersion": "1",
    "LSUIElement": True,
    "NSBluetoothAlwaysUsageDescription": "Orbit connects to your phone over Bluetooth when it is not on your Wi-Fi.",
    "NSLocalNetworkUsageDescription": "Orbit finds your phone on your network and connects to it.",
    "NSBonjourServices": ["_orbit._tcp"],
}


def identifier() -> str:
    return f"{paths.job_prefix()}.desktop"


def info() -> bytes:
    return plistlib.dumps({"CFBundleIdentifier": identifier(), **INFO})


def executable(app: Path) -> Path:
    return app / "Orbit.app" / "Contents" / "MacOS" / "Orbit"


def interpreter(python: Path) -> Path:
    """The real executable behind ``python``. A framework build's bin/python only starts another one."""
    real = python.resolve()
    inner = real.parent.parent / "Resources" / "Python.app" / "Contents" / "MacOS" / "Python"
    return inner if inner.exists() else real


def usable(app: Path) -> bool:
    """Whether the bundle is as this version wants it and still runs (a Homebrew upgrade can remove its library)."""
    try:
        if (app / "Orbit.app" / "Contents" / "Info.plist").read_bytes() != info():
            return False
        # Outside its installation the interpreter finds its library only through a venv.
        env = proc.clean_env() | {"__PYVENV_LAUNCHER__": str(app / "current" / "bin" / "python")}
        return subprocess.run([executable(app), "-c", ""], env=env, capture_output=True).returncode == 0
    except OSError:
        return False


def build(app: Path, python: Path) -> Path:
    """A new bundle next to the one in use."""
    new = app / "Orbit.app.new"
    shutil.rmtree(new, ignore_errors=True)
    exe = new / "Contents" / "MacOS" / "Orbit"
    exe.parent.mkdir(parents=True)
    shutil.copyfile(interpreter(python), exe)
    exe.chmod(0o755)
    (new / "Contents" / "Info.plist").write_bytes(info())
    proc.run(["codesign", "--force", "-s", "-", new])
    return new


def swap(app: Path, new: Path) -> None:
    """Put ``new`` in place; what was there becomes Orbit.app.old."""
    old, bundle = app / "Orbit.app.old", app / "Orbit.app"
    shutil.rmtree(old, ignore_errors=True)
    if bundle.exists():
        bundle.rename(old)
    new.rename(bundle)


def swap_back(app: Path) -> None:
    old, bundle = app / "Orbit.app.old", app / "Orbit.app"
    if old.exists():
        shutil.rmtree(bundle, ignore_errors=True)
        old.rename(bundle)
