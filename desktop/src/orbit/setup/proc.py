"""Running the tools the setup needs (uv, launchctl, systemctl, codesign)."""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
from collections.abc import Iterator, Sequence
from pathlib import Path

from ..instance import InstanceLock
from . import SetupError

# launchd and systemd start jobs with a minimal PATH.
UV_DIRS = ("~/.local/bin", "~/.cargo/bin", "/opt/homebrew/bin", "/usr/local/bin", "/home/linuxbrew/.linuxbrew/bin")
# Set by `uv run`, by the login job or by Orbit.app's launcher for this process only.
_OWN = ("VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH", "__PYVENV_LAUNCHER__", "ORBIT_JOB", "ORBIT_LOG_FILE")
_UV_RUN = ("UV_PROJECT", "UV_PROJECT_ENVIRONMENT", "UV_PYTHON", "UV_FROZEN", "UV_LOCKED", "UV_NO_SYNC", "UV_NO_PROJECT")


def clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _OWN and k not in _UV_RUN}


def run(cmd: Sequence[str | Path], *, cwd: Path | None = None, timeout: float = 60, check: bool = True) -> str:
    """The command's output. Raises SetupError with its last error lines when it fails."""
    name = Path(cmd[0]).name
    try:
        done = subprocess.run(
            [str(c) for c in cmd],
            cwd=cwd,
            env=clean_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise SetupError(f"{name} took longer than {timeout:g} s") from None
    except OSError as e:
        raise SetupError(f"cannot run {name}: {e.strerror or e}") from None
    if check and done.returncode:
        lines = (done.stderr.strip() or done.stdout.strip()).splitlines()
        raise SetupError(f"{name} failed: " + ("\n".join(lines[-6:]) or f"exit status {done.returncode}"))
    return done.stdout


def find_uv(hint: str | None = None) -> str:
    """``hint``: where it was at the last install."""
    found = os.environ.get("UV") or shutil.which("uv")
    for path in (found, hint, *(os.path.expanduser(f"{d}/uv") for d in UV_DIRS)):
        if path and os.access(path, os.X_OK):
            return path
    raise SetupError("uv is missing. Install it from https://docs.astral.sh/uv/ and try again")


@contextlib.contextmanager
def exclusive(lock: Path) -> Iterator[None]:
    """One install or update at a time."""
    lock.parent.mkdir(parents=True, exist_ok=True)
    held = InstanceLock(lock)
    if not held.acquire():
        raise SetupError("Orbit is already being installed or updated")
    try:
        yield
    finally:
        held.release()
