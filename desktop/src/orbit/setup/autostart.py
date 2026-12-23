"""Starting Orbit at login: on, off, and whether it is on."""

from __future__ import annotations

from typing import Any

from .. import paths
from ..client import ApiError, call_once
from . import Say, SetupError, install, jobs
from .jobs import Job, State


def state() -> State:
    try:
        return jobs.backend().state()
    except SetupError:
        return "unsupported"


def _orbitd_args(options: dict[str, Any]) -> tuple[str, ...]:
    """What is not given stays as it is: with the orbitd that runs now, else with the job set up before."""
    from ..daemon.main import default_name

    try:
        status = call_once(paths.socket_path(), "status", timeout=5)
        kept = [] if status["name"] == default_name() else ["--name", status["name"]]
        kept += [flag for flag, key in (("--no-mdns", "lan"), ("--no-ble", "ble")) if status.get(key) == "off"]
    except (OSError, ValueError, KeyError, TypeError, ApiError):
        kept = list(jobs.backend().args("orbitd") or ())
    if name := options.get("name"):
        if not name.isprintable():
            raise SetupError("the name has characters that cannot be shown")
        if "--name" in kept:
            at = kept.index("--name")
            del kept[at : at + 2]
        kept = ["--name", name, *kept]
    for flag, key in (("--no-mdns", "no_mdns"), ("--no-ble", "no_ble")):
        if options.get(key) and flag not in kept:
            kept.append(flag)
    return tuple(kept)


def turn_on(say: Say, **options: Any) -> None:
    """Install a copy unless this is it, set up the login jobs and start them. A job that already runs as
    it should is left alone, so the applet can call this from inside its own job."""
    backend = jobs.backend()
    if backend.state() == "unsupported":
        raise SetupError("starting at login needs systemd")
    args = _orbitd_args(options)
    version = install.install(say)
    say("Starting")
    todo = [Job("orbitd", args)]
    if isinstance(backend, jobs.Systemd):
        todo.append(Job("mpris"))
    if install.has_applet(version):
        todo.append(Job("applet"))
    backend.write(todo)
    for job in todo:
        now = install.runs(job.name, version)
        if now and now.job == backend.label(job.name) and now.argv == job.argv:
            continue
        backend.start(job.name)
        if job.name == "orbitd":
            install.wait_until_up("orbitd", version)
    if backend.state() == "blocked":
        raise SetupError(f"Orbit is switched off in {backend.where}; switch it on there")


def turn_off() -> None:
    """Nothing starts at the next login; what runs now goes on."""
    backend = jobs.backend()
    if backend.state() != "unsupported":
        backend.disable()
