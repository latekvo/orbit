"""Updating the installed copy. ``python -m orbit.setup.update`` is the helper that does it: it runs from the
old version, apart from orbitd and the applet, because it restarts both.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .. import instance, paths
from . import SetupError, install, proc
from .release import Release, download, requirements_name, wheel_name

log = logging.getLogger("orbit.update")

PROGRESS = "update.json"
BUSY = ("downloading", "installing", "restarting")
HELPER_START = 15.0  # the helper has taken the lock by then


def progress_path() -> Path:
    return paths.app_dir() / PROGRESS


def write_progress(release: Release, state: str, error: str | None = None) -> None:
    data = {"release": release.json(), "state": state, "error": error, "at": time.time()}
    paths.write_private(progress_path(), json.dumps(data).encode())


def read_progress() -> tuple[Release, str, str | None] | None:
    """The update that runs or failed: the release, "downloading", "installing", "restarting" or "failed", and why."""
    try:
        data = json.loads(progress_path().read_bytes())
        release, state, error, at = Release.from_json(data["release"]), data["state"], data["error"], data["at"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if release is None:
        return None
    if state in BUSY and time.time() - at > HELPER_START and not instance.holder(install.App.here().lock):
        return release, "failed", "it was interrupted"
    return release, state, error


def spawn_helper(release: Release) -> None:
    """Start the helper so that it outlives the job this process belongs to."""
    write_progress(release, "downloading")
    command = [str(Path(sys.prefix) / "bin" / "python"), "-P", "-m", "orbit.setup.update"]
    if sys.platform.startswith("linux") and os.environ.get("ORBIT_JOB") and shutil.which("systemd-run"):
        # systemd ends everything in a unit's control group with it; launchd only its process group.
        keep = [f"--setenv={k}={v}" for k, v in paths.overrides().items()]
        try:
            proc.run(["systemd-run", "--user", "--collect", "--quiet", *keep, "--", *command])
        except SetupError:
            progress_path().unlink(missing_ok=True)
            raise
        return
    subprocess.Popen(
        command,
        env=proc.clean_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def python_for(app: install.App) -> Path:
    """The interpreter of Orbit.app, so that it (and its permissions) can stay; elsewhere the current one."""
    noted = Path(app.notes().get("python", ""))
    return noted if noted.is_file() else install.base_python()


def without_applet(requirements: str) -> str:
    """The requirements for a computer that has no applet, e.g. because Qt has no build for it."""
    kept, skip = [], False
    for line in requirements.splitlines(keepends=True):
        if not line[:1].isspace():
            skip = re.match(r"(pyside6|shiboken6)", line, re.I) is not None
        if not skip:
            kept.append(line)
    return "".join(kept)


def update(release: Release) -> None:
    app = install.App.here()
    with proc.exclusive(app.lock), tempfile.TemporaryDirectory(prefix="orbit-") as tmp:
        write_progress(release, "downloading")
        uv = proc.find_uv(app.notes().get("uv"))
        wheel = Path(tmp) / wheel_name(release.version)
        requirements = Path(tmp) / requirements_name(release.version)
        download(release.requirements, requirements)
        download(release.wheel, wheel)
        if not install.has_applet(Path(sys.prefix)):
            requirements.write_text(without_applet(requirements.read_text()))
        python = python_for(app)
        needed = install.min_python(wheel)
        if install.python_version(python) < needed:
            raise SetupError(f"it needs Python {needed[0]}.{needed[1]}; install it from a git checkout")
        write_progress(release, "installing")
        new = install.make_version(app, wheel, requirements, python, uv)
        write_progress(release, "restarting")
        install.activate(app, new)
        progress_path().unlink(missing_ok=True)


def main() -> None:
    logs = paths.log_dir() if sys.platform == "darwin" else None
    if logs:
        logs.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        filename=logs / "update.log" if logs else None,
        filemode="w" if logs else None,
    )
    wanted = read_progress()
    if wanted is None:
        sys.exit("nothing to update to")
    release = wanted[0]
    log.info("updating from %s to %s", instance.myself().version, release.version)
    try:
        update(release)
    except Exception as e:
        log.exception("the update to %s failed", release.version)
        write_progress(release, "failed", str(e) if isinstance(e, SetupError) else f"{type(e).__name__}: {e}")
        sys.exit(1)
    log.info("updated to %s", release.version)


if __name__ == "__main__":
    main()
