"""The installed copy of Orbit: a venv per version, switched to once the new version has proved to run."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .. import instance, paths, run
from ..client import call_once
from . import Say, SetupError, bundle, jobs, proc

DONE = ".complete"  # marks a version directory whose installation finished
LOCK = "install.lock"
NOTES = "install.json"
START_TIMEOUT = 60.0
SETTLE = 3.0  # a frontend that still runs after this long is taken to work
KEEP = 2  # the current version and the one before it

SMOKE_TEST = """
import importlib, sys
for name in sys.argv[1:]:
    importlib.import_module(name)
"""
MODULES = (
    "orbit.run",
    "orbit.cli",
    "orbit.daemon.main",
    "orbit.daemon.discovery",
    "orbit.daemon.ble",
    "orbit.setup.update",
)
APPLET_MODULES = ("orbit.applet.app", "orbit.applet.tray")


@dataclass(frozen=True)
class App:
    """The files under ``paths.app_dir()``."""

    root: Path

    @classmethod
    def here(cls) -> App:
        return cls(paths.app_dir().absolute())

    @property
    def lock(self) -> Path:
        return self.root / LOCK

    @property
    def versions(self) -> Path:
        return self.root / "versions"

    def current(self) -> Path | None:
        """The version directory in use."""
        try:
            return (self.root / "current").resolve(strict=True)
        except OSError:
            return None

    def owns(self, prefix: str | Path) -> bool:
        """Whether a program with this sys.prefix runs from the installed copy."""
        return bool(str(prefix)) and Path(prefix).resolve().parent == self.versions.resolve()

    def point(self, link: Path, version: Path) -> None:
        tmp = link.with_name(link.name + ".tmp")
        tmp.unlink(missing_ok=True)
        tmp.symlink_to(Path("versions") / version.name)
        os.replace(tmp, link)

    def switch(self, version: Path) -> None:
        self.point(self.root / "current", version)

    def free_dir(self, version: str) -> Path:
        """``versions/<version>``, or with ``-2`` and so on while that is taken (a rebuilt checkout)."""
        n, path = 1, self.versions / version
        while (path / DONE).exists():
            n += 1
            path = self.versions / f"{version}-{n}"
        return path

    def notes(self) -> dict[str, str]:
        try:
            notes = json.loads((self.root / NOTES).read_bytes())
            return notes if isinstance(notes, dict) else {}
        except (OSError, ValueError):
            return {}

    def tidy(self, keep: list[Path]) -> None:
        """Delete all but the versions to keep, and what an interrupted install left."""
        for path in self.versions.iterdir():
            if path.resolve() not in [k.resolve() for k in keep]:
                shutil.rmtree(path, ignore_errors=True)
        for name in ("Orbit.app.new", "Orbit.app.old"):
            shutil.rmtree(self.root / name, ignore_errors=True)


def running_installed() -> bool:
    return App.here().owns(sys.prefix)


def checkout() -> Path | None:
    """The ``desktop`` directory of the git checkout (or source copy) this Orbit runs from."""
    src = Path(__file__).resolve().parents[3]
    return src if (src / "pyproject.toml").exists() and (src / "uv.lock").exists() else None


def base_python() -> Path:
    """The interpreter this Orbit's venv was made with."""
    try:
        cfg = (Path(sys.prefix) / "pyvenv.cfg").read_text()
        home = dict(line.split(" = ", 1) for line in cfg.splitlines() if " = " in line)["home"]
        return Path(home) / f"python{sys.version_info.major}.{sys.version_info.minor}"
    except (OSError, KeyError):
        return Path(sys.executable)


# ---- making a version ----------------------------------------------------------------------


def build(source: Path, out: Path, uv: str, applet: bool) -> tuple[Path, Path]:
    """The wheel of a checkout and its locked requirements."""
    requirements = out / "requirements.txt"
    extra = ["--extra", "applet"] if applet else []
    proc.run(
        [uv, "export", "--frozen", "--no-default-groups", *extra, "--no-emit-project", "-o", requirements], cwd=source
    )
    proc.run([uv, "build", "--wheel", "-o", out, source], timeout=300)
    return next(out.glob("*.whl")), requirements


def wheel_version(wheel: Path) -> str:
    return wheel.name.split("-")[1]


def min_python(wheel: Path) -> tuple[int, int]:
    with zipfile.ZipFile(wheel) as z:
        metadata = z.read(next(n for n in z.namelist() if n.endswith(".dist-info/METADATA"))).decode()
    m = re.search(r"^Requires-Python: >=\s*(\d+)\.(\d+)", metadata, re.M)
    return (int(m[1]), int(m[2])) if m else (0, 0)


def python_version(python: Path) -> tuple[int, int]:
    m = re.search(r"(\d+)\.(\d+)$", python.name)
    return (int(m[1]), int(m[2])) if m else (0, 0)


def make_version(app: App, wheel: Path, requirements: Path, python: Path, uv: str) -> Path:
    """A complete, tested venv; nothing refers to it yet."""
    version = wheel_version(wheel)
    path = app.free_dir(version)
    shutil.rmtree(path, ignore_errors=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        proc.run([uv, "venv", "--quiet", "--python", python, path], cwd=app.root, timeout=300)
        install = [uv, "pip", "install", "--quiet", "--compile-bytecode", "--python", path / "bin" / "python"]
        proc.run([*install, "--require-hashes", "-r", requirements], cwd=app.root, timeout=1200)
        proc.run([*install, "--no-deps", wheel], cwd=app.root, timeout=300)
        smoke_test(path, version)
        (path / DONE).touch()
    except BaseException:
        shutil.rmtree(path, ignore_errors=True)
        raise
    return path


def has_applet(version: Path) -> bool:
    return any(version.glob("lib/python*/site-packages/PySide6"))


def smoke_test(version_dir: Path, version: str) -> None:
    said = proc.run([version_dir / "bin" / "orbit", "--version"], timeout=120).strip()
    if said != f"orbit {version}":
        raise SetupError(f"the new version does not work: it calls itself {said!r} instead of {version}")
    modules = MODULES + (APPLET_MODULES if has_applet(version_dir) else ())
    proc.run([version_dir / "bin" / "python", "-P", "-c", SMOKE_TEST, *modules], timeout=120)


# ---- putting it to use ---------------------------------------------------------------------


def lock_of(name: str) -> Path:
    return paths.orbitd_lock() if name == "orbitd" else paths.frontend_lock(name)


def instances(app: App) -> dict[str, instance.Instance]:
    """The running programs of the installed copy, by name."""
    held = {name: instance.holder(lock_of(name)) for name in jobs.NAMES}
    return {name: h for name, h in held.items() if h and app.owns(h.prefix)}


def _start(app: App, name: str, was: instance.Instance, version: Path, trial: bool) -> None:
    link = run.trial_link(app.root, name)
    if trial and was.job:
        app.point(link, version)
    else:
        link.unlink(missing_ok=True)
    if was.job:
        jobs.backend().restart(name)
    else:  # started by hand: again as it was, but from the other version
        subprocess.Popen(
            [version / "bin" / "python", "-P", "-m", run.PROGRAMS[name], "--replace", *_without_replace(was.argv)],
            env=proc.clean_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )


def _without_replace(argv: tuple[str, ...]) -> list[str]:
    return [a for a in argv if a != "--replace"]


def runs(name: str, version: Path) -> instance.Instance | None:
    now = instance.holder(lock_of(name))
    return now if now and now.prefix and Path(now.prefix).resolve() == version.resolve() else None


def wait_until_up(name: str, version: Path, before: int = 0, settle: float | None = None) -> None:
    """Until ``name`` runs from ``version`` and works: orbitd answers, a frontend stays.
    ``before``: the process it replaces."""
    what = "orbitd" if name == "orbitd" else f"the {name}"
    settle = SETTLE if settle is None else settle
    deadline = time.monotonic() + START_TIMEOUT
    seen: tuple[int, float] | None = None
    while time.monotonic() < deadline:
        if now := runs(name, version):
            if name == "orbitd":
                if (_status() or {}).get("version") == now.version:
                    return
            elif not seen or seen[0] != now.pid:
                seen = (now.pid, time.monotonic())
            elif time.monotonic() - seen[1] > settle:
                return
        elif before and (other := instance.holder(lock_of(name))) and other.pid not in (0, before):
            raise SetupError(f"{what} of the new version ended right away")  # and the job started the old one
        time.sleep(0.2)
    raise SetupError(f"{what} did not start")


def _status() -> dict | None:
    try:
        return call_once(paths.socket_path(), "status", timeout=5)
    except (OSError, ValueError):
        return None


def activate(app: App, new: Path, new_bundle: Path | None = None) -> None:
    """Restart what runs from the installed copy on ``new``, and make it ``current`` once all of it works.

    Until then ``current`` stays, so an interrupted switch leaves the old version for the next start.
    A new Orbit.app does not run the old version's venv if the Python differs: both change up front then.
    """
    old = app.current()
    before = instances(app)
    if new_bundle:
        bundle.swap(app.root, new_bundle)
        app.switch(new)
    moved: list[str] = []
    try:
        for name in jobs.NAMES:
            if name in before:
                moved.append(name)
                _start(app, name, before[name], new, trial=not new_bundle)
                wait_until_up(name, new, before[name].pid)
        app.switch(new)
    except BaseException as e:
        if new_bundle:
            bundle.swap_back(app.root)
        if old:
            app.switch(old)
            _go_back(app, old, {name: before[name] for name in moved}, e)
        raise
    app.tidy([new] + ([old] if old else []))


def _go_back(app: App, old: Path, moved: dict[str, instance.Instance], why: BaseException) -> None:
    for name, was in moved.items():
        try:
            if not runs(name, old):
                _start(app, name, was, old, trial=False)
            wait_until_up(name, old)
        except SetupError as e:
            raise SetupError(f"{why}. Going back failed too: {e}") from e


def link_command(app: App) -> Path | None:
    """``orbit`` in ~/.local/bin; None if something else has that name."""
    link = paths.bin_dir() / "orbit"
    target = app.root / "current" / "bin" / "orbit"
    if link.is_symlink() and Path(os.readlink(link)) == target:
        return link
    if link.exists() or link.is_symlink():
        return None
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)
    return link


def install(say: Say) -> Path:
    """Install the Orbit of this checkout, restarting what runs from the installed copy. Returns its directory."""
    app = App.here()
    source = checkout()
    if source is None:
        current = app.current()
        if current and running_installed():
            return current
        raise SetupError("Orbit installs from a git checkout: run `uv run orbit install` in its desktop directory")
    uv = proc.find_uv(app.notes().get("uv"))
    app.root.mkdir(parents=True, exist_ok=True)
    with proc.exclusive(app.lock), tempfile.TemporaryDirectory(prefix="orbit-") as tmp:
        say("Building")
        applet = _runs_applet()
        wheel, requirements = build(source, Path(tmp), uv, applet)
        current = app.current()
        if current and _same_build(current, wheel_version(wheel), applet):
            if sys.platform != "darwin" or bundle.usable(app.root):
                return current
        python = base_python()
        new_bundle = None
        if sys.platform == "darwin":
            kept = Path(app.notes().get("python", ""))
            if kept.exists() and python_version(kept) >= min_python(wheel) and bundle.usable(app.root):
                python = kept
            else:
                new_bundle = bundle.build(app.root, python)
        say("Installing")
        new = make_version(app, wheel, requirements, python, uv)
        if instances(app):
            say("Restarting")
        activate(app, new, new_bundle)
        paths.write_private(app.root / NOTES, json.dumps({"uv": uv, "python": str(python)}).encode())
        link_command(app)
    return new


def _same_build(installed: Path, version: str, applet: bool) -> bool:
    """Whether ``installed`` was built from the same commit, with nothing changed on top of it."""
    clean = re.fullmatch(r"\d+\.\d+\.\d+(\.dev\d+\+g[0-9a-f]+)?", version) and version != "0.0.0"
    return bool(clean) and installed.name == version and has_applet(installed) == applet


def _runs_applet() -> bool:
    try:
        import PySide6  # noqa: F401
    except ImportError:
        return False
    return True
