"""Installing, starting at login and updating, for real: launchd on macOS, `systemd --user` on Linux."""

import os
import signal
import time

import pytest

from .rig import MAC, NEW, OLD, until


def test_login_job_takes_over_from_a_hand_started_orbit(rig):
    hand, applet = rig.orbitd_by_hand("My Laptop"), rig.by_hand("orbit.applet.app")
    until("the applet by hand", lambda: rig.holder("applet"))
    device = rig.status()["deviceId"]

    rig.orbit("autostart", "on", version=OLD)

    assert hand.wait(20) == 0 and applet.wait(20) == 0  # asked to end, not killed
    status = rig.status()
    assert (status["version"], status["name"], status["deviceId"]) == (OLD, "My Laptop", device)
    assert (status["lan"], status["ble"]) == ("off", "off")
    job = until("the applet as a job", lambda: rig.holder("applet"))
    assert job.job == rig.label("applet") and rig.holder("orbitd").job == rig.label("orbitd")
    assert rig.orbit("autostart", "status").stdout.strip() == "on"


def test_jobs_come_back_after_a_crash_but_not_after_quitting(rig):
    rig.turn_on()
    orbitd, applet = rig.holder("orbitd"), rig.holder("applet")
    os.kill(orbitd.pid, signal.SIGKILL)
    os.kill(applet.pid, signal.SIGKILL)
    for name, was in (("orbitd", orbitd), ("applet", applet)):
        until(f"{name} is back", lambda n=name, w=was: (h := rig.holder(n)) and h.pid != w.pid)

    # Like "Quit Orbit", a clean exit: right after the start, and once the applet is up.
    os.kill(rig.holder("applet").pid, signal.SIGTERM)
    until("the applet is gone", lambda: not rig.holder("applet"))
    time.sleep(13)  # launchd starts a job again after 10 s at most
    assert not rig.holder("applet")
    icons = rig.job_log("applet").count("tray icon created")
    rig.orbit("autostart", "on", installed=True)
    assert rig.version_of("applet") == OLD
    until("the tray icon", lambda: rig.job_log("applet").count("tray icon created") > icons)
    os.kill(rig.holder("applet").pid, signal.SIGTERM)
    time.sleep(13)
    assert not rig.holder("applet") and rig.holder("orbitd")


def test_off_keeps_it_running_and_on_again_restarts_nothing(rig):
    rig.turn_on()
    orbitd, applet = rig.holder("orbitd"), rig.holder("applet")
    rig.orbit("autostart", "off", installed=True)
    assert rig.orbit("autostart", "status").stdout.strip() == "off"
    assert (rig.holder("orbitd"), rig.holder("applet")) == (orbitd, applet)

    rig.orbit("autostart", "on", installed=True)
    assert rig.orbit("autostart", "status").stdout.strip() == "on"
    assert (rig.holder("orbitd"), rig.holder("applet")) == (orbitd, applet)

    rig.orbit("autostart", "off", installed=True)
    for name in ("applet", "orbitd"):
        rig.stop_job(name)
    until("both are gone", lambda: not rig.holder("orbitd") and not rig.holder("applet"))
    until("no job is left", lambda: not rig.loaded("orbitd") and not rig.loaded("applet"))
    if MAC:
        assert not list((rig.root / "agents").iterdir())  # nothing for the next login to find


def start_old(rig, server):
    rig.env["ORBIT_UPDATE_URL"] = server.url
    rig.turn_on()
    return {p.name: p.read_bytes() for p in rig.config.iterdir() if p.suffix in (".pem", ".json")}


def test_update_and_back_again_when_the_next_one_is_broken(rig, server, releases):
    kept = start_old(rig, server)
    bundle = rig.bundle_bytes()
    device = rig.status()["deviceId"]
    server.offer(NEW, releases(NEW))

    assert f"Orbit {NEW} is available (this is {OLD})" in rig.orbit("update", "--check", installed=True).stdout
    assert rig.status()["update"] == {"version": NEW, "state": "available", "error": None}
    assert f"updated to Orbit {NEW}" in rig.orbit("update", installed=True).stdout

    assert (rig.version_of("orbitd"), rig.version_of("applet"), rig.current()) == (NEW, NEW, NEW)
    assert rig.holder("orbitd").job and rig.holder("applet").job
    assert rig.status()["deviceId"] == device and rig.status()["update"] is None
    assert {n: (rig.config / n).read_bytes() for n in kept} == kept
    assert rig.bundle_bytes() == bundle and (bundle or not MAC)
    assert sorted(p.name for p in (rig.app / "versions").iterdir()) == [OLD, NEW]

    for version, flaw in (("9.1.0", "orbitd"), ("9.2.0", "applet"), ("9.3.0", "import")):
        server.offer(version, releases(version, flaw))
        failed = rig.orbit("update", installed=True, ok=False)
        assert failed.returncode == 1 and f"Orbit {NEW} still runs" in failed.stderr
        until("the old applet", lambda: rig.version_of("applet") == NEW)
        assert (rig.version_of("orbitd"), rig.current()) == (NEW, NEW)
        update = rig.status()["update"]
        assert (update["version"], update["state"]) == (version, "failed") and update["error"]
        assert rig.bundle_bytes() == bundle
        assert version not in [p.name for p in (rig.app / "versions").iterdir()] or flaw != "import"


def test_a_tampered_wheel_is_not_installed(rig, server, releases):
    start_old(rig, server)
    before = rig.holder("orbitd"), rig.holder("applet")
    server.offer(NEW, releases(NEW), tamper=True)
    failed = rig.orbit("update", installed=True, ok=False)
    assert failed.returncode == 1 and "not the released file" in failed.stderr
    assert (rig.holder("orbitd"), rig.holder("applet")) == before  # not even restarted
    assert [p.name for p in (rig.app / "versions").iterdir()] == [OLD]


def test_a_killed_helper_leaves_the_old_version(rig, server, releases):
    start_old(rig, server)
    server.offer(NEW, releases(NEW, "orbitd"))
    rig.orbit("update", "--check", installed=True)
    rig.call("update.install")
    lock = rig.app / "install.lock"
    helper = until("the helper", lambda: rig.instance(lock))
    progress = rig.app / "update.json"
    until("the restart", lambda: '"restarting"' in progress.read_text(), timeout=120)
    os.kill(helper.pid, signal.SIGKILL)
    until("the old orbitd answers", lambda: (rig.status() or {}).get("version") == OLD, timeout=60)
    assert rig.current() == OLD
    until("it says so", lambda: (rig.status()["update"] or {}).get("state") == "failed", timeout=30)


def test_only_a_newer_desktop_release_is_offered(rig, server, releases):
    start_old(rig, server)
    apk = {f"orbit-companion-{NEW}.apk": b"apk"}
    for version, files in ((NEW, apk), ("7.0.0", releases("7.0.0"))):
        server.offer(version, files)
        assert "is up to date" in rig.orbit("update", installed=True).stdout
        assert rig.status()["update"] is None
    path, headers = server.requests[-1]
    assert headers["User-Agent"] == f"orbit-desktop/{OLD}"


def test_an_orbit_started_by_hand_from_the_installed_copy_updates_too(rig, server, releases):
    rig.env["ORBIT_UPDATE_URL"] = server.url
    rig.orbit("install", version=OLD)
    python = str(rig.app / "current/bin/python")
    rig.by_hand("orbit.daemon.main", "--name", "My Laptop", "--no-ble", "--no-mdns", python=python)
    until("orbitd by hand", rig.status)
    server.offer(NEW, releases(NEW))
    rig.orbit("update", installed=True)
    assert (rig.status()["version"], rig.status()["name"], rig.status()["ble"]) == (NEW, "My Laptop", "off")
    assert not rig.holder("orbitd").job and rig.current() == NEW


@pytest.mark.skipif(MAC, reason="launchd only loads the jobs at a real login")
def test_a_login_starts_it_only_while_it_is_on(rig):
    """What a login does: default.target, and a desktop session that brings graphical-session.target."""
    rig.turn_on()

    def log_in_again():
        rig.end_session()
        for name in ("applet", "mpris", "orbitd"):
            rig.stop_job(name)
        until("nothing runs", lambda: not rig.holder("orbitd") and not rig.holder("applet"))
        rig.start_session()

    log_in_again()
    for name in ("orbitd", "applet", "mpris"):
        until(f"{name} runs", lambda n=name: rig.holder(n))

    rig.orbit("autostart", "off", installed=True)
    log_in_again()
    time.sleep(3)
    assert not any(rig.loaded(name) for name in ("orbitd", "applet", "mpris"))
