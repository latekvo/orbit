"""Filesystem locations and private-file helpers shared by orbitd, its clients and the fake phone."""

from __future__ import annotations

import contextlib
import os
import sys
import tempfile
from pathlib import Path

DEFAULT_JOB_PREFIX = "dev.orbit"
# Environment variables that move Orbit's files; login jobs pass on the ones they were set up with.
_PATH_OVERRIDES = (
    "ORBIT_CONFIG_DIR",
    "ORBIT_SOCKET",
    "ORBIT_APP_DIR",
    "ORBIT_JOBS_DIR",
    "ORBIT_LOG_DIR",
    "ORBIT_BIN_DIR",
)
# QT_QPA_PLATFORM: where the applet shows itself, e.g. offscreen in tests.
_OVERRIDES = ("ORBIT_JOB_PREFIX", "ORBIT_UPDATE_URL", "QT_QPA_PLATFORM")


def config_dir() -> Path:
    if env := os.environ.get("ORBIT_CONFIG_DIR"):
        return Path(env)
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "orbit"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "orbit"


def socket_path() -> Path:
    """The local API socket, per spec/LOCAL_API.md."""
    if env := os.environ.get("ORBIT_SOCKET"):
        return Path(env)
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "orbit" / "orbitd.sock"
    if runtime := os.environ.get("XDG_RUNTIME_DIR"):
        return Path(runtime) / "orbit" / "orbitd.sock"
    return Path.home() / ".local" / "state" / "orbit" / "orbitd.sock"


def app_dir() -> Path:
    """The installed copy: ``versions/<version>`` (venvs), ``current`` (a symlink to one) and, on macOS, Orbit.app."""
    if env := os.environ.get("ORBIT_APP_DIR"):
        return Path(env)
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "orbit" / "app"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "orbit"


def jobs_dir() -> Path:
    """Where the login jobs are defined: launchd agents or systemd user units."""
    if env := os.environ.get("ORBIT_JOBS_DIR"):
        return Path(env)
    if sys.platform == "darwin":
        return Path.home() / "Library" / "LaunchAgents"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"


def job_prefix() -> str:
    return os.environ.get("ORBIT_JOB_PREFIX") or DEFAULT_JOB_PREFIX


def log_dir() -> Path:
    """Logs of the macOS login jobs; on Linux they go to the journal."""
    return Path(os.environ.get("ORBIT_LOG_DIR") or Path.home() / "Library" / "Logs" / "Orbit")


def bin_dir() -> Path:
    return Path(os.environ.get("ORBIT_BIN_DIR") or Path.home() / ".local" / "bin")


def overrides() -> dict[str, str]:
    out = {k: os.path.abspath(v) for k in _PATH_OVERRIDES if (v := os.environ.get(k))}
    return out | {k: v for k in _OVERRIDES if (v := os.environ.get(k))}


def orbitd_lock(config: Path | None = None) -> Path:
    return (config or config_dir()) / "orbitd.lock"


def frontend_lock(name: str, socket: Path | None = None) -> Path:
    """One applet and one MPRIS bridge per orbitd."""
    return (socket or socket_path()).with_suffix(f".{name}.lock")


def ensure_private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def write_private(path: Path, data: bytes) -> None:
    """Atomically replace ``path`` with ``data``, readable only by the owner."""
    ensure_private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
