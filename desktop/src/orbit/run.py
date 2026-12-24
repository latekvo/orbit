"""What a login job starts: ``python -m orbit.run orbitd [args]``.

Becomes the program from the version directory itself rather than through ``current``, so that switching
``current`` never mixes two versions in one process. A new version on trial (setup/install.py) is started
once from here: if it ends, the next start is the version ``current`` points to.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from .paths import log_dir

PROGRAMS = {"orbitd": "orbit.daemon.main", "applet": "orbit.applet.app", "mpris": "orbit.mpris"}
CRASH_LOG_MAX = 256_000


def trial_link(app: Path, name: str) -> Path:
    return app / f"trial-{name}"


def pick_version(prefix: Path, name: str) -> Path:
    trial = trial_link(prefix.parent, name)
    try:
        target = trial.resolve(strict=True)
        trial.unlink()
        return target
    except OSError:
        return prefix.resolve()


def _log_to_files(name: str, env: dict[str, str]) -> None:
    logs = log_dir()
    logs.mkdir(parents=True, exist_ok=True)
    env["ORBIT_LOG_FILE"] = str(logs / f"{name}.log")
    crash = logs / f"{name}-crash.log"
    big = crash.exists() and crash.stat().st_size > CRASH_LOG_MAX
    fd = os.open(crash, os.O_WRONLY | os.O_CREAT | os.O_APPEND | (os.O_TRUNC if big else 0), 0o600)
    os.dup2(fd, 1)
    os.dup2(fd, 2)
    os.close(fd)


def main() -> None:
    name, *args = sys.argv[1:]
    version = pick_version(Path(sys.prefix), name)
    env = dict(os.environ)
    python = str(version / "bin" / "python")
    if sys.platform == "darwin":
        _log_to_files(name, env)
        env["__PYVENV_LAUNCHER__"] = python
        python = sys.orig_argv[0]  # Orbit.app's executable, which macOS grants the permissions to
    os.execve(python, [python, "-P", "-m", PROGRAMS[name], *args], env)


if __name__ == "__main__":
    main()
