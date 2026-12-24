"""Versions, releases and switching between installed versions, without real installs (tests/install has those)."""

import asyncio
import json
import os
import time
import zipfile

import pytest
from install.rig import ReleaseServer

from orbit import instance, paths, run
from orbit.client import ApiError
from orbit.daemon import updates
from orbit.setup import SetupError, install, proc, release, update
from orbit.setup.release import Asset, Release, newer, parse

NEXT = "99.0.0"


def asset(name, url="https://x/y", digest="sha256:" + "a" * 64, size=3):
    return {"name": name, "browser_download_url": url, "digest": digest, "size": size}


def published(version=NEXT, **changes):
    files = [release.wheel_name(version), release.requirements_name(version), f"orbit-companion-{version}.apk"]
    return {"tag_name": f"v{version}", "assets": [asset(n) for n in files], **changes}


def test_version_order():
    ordered = ["0.0.0", "0.1.0", "0.2.0", "0.2.1.dev11+gb300de8.d20261224", "0.2.1", "0.3.0", "0.10.0", "1.0.0"]
    for i, a in enumerate(ordered):
        assert [newer(b, a) for b in ordered] == [j > i for j in range(len(ordered))]


def test_only_a_complete_desktop_release_counts():
    assert parse(published()) == Release(NEXT, *[Asset("https://x/y", "a" * 64, 3)] * 2)
    apk_only = {"tag_name": "v0.2.0", "assets": [asset("orbit-companion-0.2.0.apk")]}
    no_digest = published(assets=[a | {"digest": None} for a in published()["assets"]])
    other_version = published() | {"tag_name": "v98.0.0"}
    for data in (apk_only, no_digest, other_version, published(draft=True), published(prerelease=True), None, [], {}):
        assert parse(data) is None


@pytest.fixture
def server(monkeypatch):
    s = ReleaseServer()
    monkeypatch.setenv("ORBIT_UPDATE_URL", s.url)
    yield s
    s.close()


def offer(server, version=NEXT, **kwargs):
    server.offer(version, {release.wheel_name(version): b"wheel", release.requirements_name(version): b"r"}, **kwargs)


def test_download_accepts_only_the_released_file(server, tmp_path):
    offer(server)
    found = release.latest()
    release.download(found.wheel, tmp_path / "w")
    assert (tmp_path / "w").read_bytes() == b"wheel"
    for served in (b"wheeL", b"whee", b"wheel and more"):
        server.files[release.wheel_name(NEXT)] = served
        with pytest.raises(SetupError, match="not the released file"):
            release.download(found.wheel, tmp_path / "w")


# ---- switching versions --------------------------------------------------------------------


class Machine:
    """The login jobs and what they start, without processes. A version in ``broken`` ends right away."""

    def __init__(self, monkeypatch, versions):
        self.app = install.App.here()
        self.broken = set()  # (name, version)
        self.starts = []
        self.running = {}
        self.pid = 100
        for v in versions:
            (self.app.versions / v).mkdir(parents=True)
            (self.app.versions / v / install.DONE).touch()
        self.app.switch(self.app.versions / versions[0])
        monkeypatch.setattr(install.jobs, "backend", lambda: self)
        monkeypatch.setattr(install.instance, "holder", lambda lock: self.running.get(self._name(lock)))
        monkeypatch.setattr(install, "_status", lambda: {"version": self.running["orbitd"].version})
        monkeypatch.setattr(install, "SETTLE", 0)

    @staticmethod
    def _name(lock):
        return next(n for n in install.jobs.NAMES if install.lock_of(n) == lock)

    def restart(self, name):
        while True:
            version = run.pick_version(self.app.root / "current", name)
            self.pid += 1
            self.starts.append((name, version.name, self.app.current().name))
            if (name, version.name) not in self.broken:
                break
        self.running[name] = instance.Instance(self.pid, version.name, str(version), f"job.{name}", ("--replace",))


@pytest.fixture
def machine(monkeypatch):
    m = Machine(monkeypatch, ["1.0.0", "0.9.0", "2.0.0"])
    m.restart("orbitd")
    m.restart("applet")
    m.starts.clear()
    return m


def test_a_working_version_becomes_current_after_everything_runs_on_it(machine):
    app = machine.app
    install.activate(app, app.versions / "2.0.0")
    # The third column: a restart by anyone else meanwhile would still start the old version.
    assert machine.starts == [("orbitd", "2.0.0", "1.0.0"), ("applet", "2.0.0", "1.0.0")]
    assert app.current().name == "2.0.0"
    assert sorted(p.name for p in app.versions.iterdir()) == ["1.0.0", "2.0.0"]  # the previous one stays


@pytest.mark.parametrize("broken", ["orbitd", "applet"])
def test_a_broken_version_is_left_again(machine, broken):
    machine.broken.add((broken, "2.0.0"))
    with pytest.raises(SetupError, match="ended right away"):
        install.activate(machine.app, machine.app.versions / "2.0.0")
    assert machine.app.current().name == "1.0.0"
    assert {n: i.version for n, i in machine.running.items()} == {"orbitd": "1.0.0", "applet": "1.0.0"}


def test_programs_of_a_checkout_are_not_touched(machine):
    machine.running["applet"] = instance.Instance(7, "1.0.0", "/home/me/orbit/desktop/.venv")
    install.activate(machine.app, machine.app.versions / "2.0.0")
    assert [s[0] for s in machine.starts] == ["orbitd"]


def test_a_failed_install_leaves_nothing(monkeypatch, tmp_path):
    app = install.App.here()
    app.root.mkdir(parents=True)

    def uv(cmd, **_):
        if "venv" in cmd:
            (app.versions / "2.0.0" / "bin").mkdir(parents=True)
        else:
            raise SetupError("No space left on device")

    monkeypatch.setattr(proc, "run", uv)
    wheel = tmp_path / "orbit_desktop-2.0.0-py3-none-any.whl"
    with pytest.raises(SetupError, match="No space"):
        install.make_version(app, wheel, tmp_path / "r", tmp_path / "python3.13", "uv")
    assert not list(app.versions.iterdir())


def test_an_installed_version_is_never_overwritten():
    app = install.App.here()
    first = app.free_dir("1.0.0")
    first.mkdir(parents=True)
    assert app.free_dir("1.0.0") == first  # an interrupted install: used again
    (first / install.DONE).touch()
    assert app.free_dir("1.0.0").name == "1.0.0-2"


def test_the_wheel_says_which_python_it_needs(tmp_path):
    wheel = tmp_path / "x.whl"
    with zipfile.ZipFile(wheel, "w") as z:
        z.writestr("orbit_desktop-1.dist-info/METADATA", "Name: orbit-desktop\nRequires-Python: >=3.14\n")
    assert install.min_python(wheel) == (3, 14)


def test_a_computer_without_the_applet_gets_no_qt():
    bleak, qt, shiboken = (f"{n}==1 \\\n    --hash=sha256:a\n" for n in ("bleak", "pyside6-essentials", "shiboken6"))
    assert update.without_applet(bleak + qt + shiboken + "zeroconf==1\n") == bleak + "zeroconf==1\n"


# ---- orbitd's part -------------------------------------------------------------------------


@pytest.fixture
def installed(monkeypatch, server):
    offer(server)
    monkeypatch.setattr(install, "running_installed", lambda: True)
    spawned = []
    monkeypatch.setattr(update, "spawn_helper", spawned.append)
    updates.Updates.spawned = spawned
    yield updates.Updates
    del updates.Updates.spawned


async def test_a_checkout_does_not_look_and_says_how_to_update(make_daemon, api_for, server):
    offer(server)
    api = await api_for(await make_daemon())
    assert (await api.call("status"))["update"] is None
    for method in ("update.check", "update.install"):
        with pytest.raises(ApiError, match="git pull"):
            await api.call(method)
    assert server.requests == []


async def test_offer_dismiss_and_a_newer_one(installed, server):
    u = installed()
    assert u.json() is None
    assert await u.check() == NEXT
    assert u.json() == {"version": NEXT, "state": "available", "error": None}
    u.dismiss()
    assert u.json() is None and installed().json() is None  # also after a restart
    assert await u.check() == NEXT and u.json() is None  # asking does not bring it back
    offer(server, "99.1.0")
    await u.check()
    assert u.json()["version"] == "99.1.0"


async def test_a_failed_update_is_told_until_dismissed_or_overtaken(installed, server):
    u = installed()
    await u.check()
    found = release.latest()
    update.write_progress(found, "failed", "no space")
    assert u.json() == {"version": NEXT, "state": "failed", "error": "no space"}
    u.dismiss()
    assert u.json() is None
    offer(server, "99.1.0")
    await u.check()
    assert u.json() == {"version": "99.1.0", "state": "available", "error": None}


async def test_a_helper_that_died_counts_as_failed(installed, monkeypatch):
    u = installed()
    await u.check()
    update.write_progress(release.latest(), "installing")
    assert u.json()["state"] == "installing"
    monkeypatch.setattr(update, "HELPER_START", -1)
    lock = install.App.here().lock
    with proc.exclusive(lock):
        assert u.json()["state"] == "installing"
        with pytest.raises(SetupError, match="already"), proc.exclusive(lock):
            pass
    assert u.json() == {"version": NEXT, "state": "failed", "error": "it was interrupted"}


async def test_one_update_at_a_time(installed):
    u = installed()
    await u.install()  # looks for the release by itself
    assert [r.version for r in installed.spawned] == [NEXT]
    update.write_progress(installed.spawned[0], "downloading")
    with pytest.raises(ApiError, match="under way"):
        await u.install()


async def test_looks_at_start_at_most_hourly_and_then_daily(installed, server, monkeypatch):
    monkeypatch.setattr(updates, "FIRST_CHECK", (0, 0))
    monkeypatch.setattr(updates, "LOOK_AT_CLOCK", 0.01)
    now = [time.time()]
    monkeypatch.setattr(updates.time, "time", lambda: now[0])

    async def looks_after(seconds):
        before = len(server.requests)
        now[0] += seconds
        await asyncio.sleep(0.3)
        return len(server.requests) - before

    task = asyncio.create_task(installed().run())
    assert await looks_after(0) == 1
    assert await looks_after(20 * 3600) == 0
    assert await looks_after(7 * 3600) == 1
    task.cancel()
    task = asyncio.create_task(installed().run())  # restarted right after
    assert await looks_after(60) == 0
    assert await looks_after(3600) == 1
    task.cancel()


async def test_offline_is_quiet_and_tried_again_within_the_hour(installed, server, monkeypatch, caplog):
    monkeypatch.setattr(updates, "FIRST_CHECK", (0, 0))
    monkeypatch.setattr(updates, "LOOK_AT_CLOCK", 0.01)
    monkeypatch.setenv("ORBIT_UPDATE_URL", "http://127.0.0.1:9/none")
    now = [time.time()]
    monkeypatch.setattr(updates.time, "time", lambda: now[0])
    latest, tries = release.latest, []
    monkeypatch.setattr(release, "latest", lambda: tries.append(now[0]) or latest())
    u = installed()
    with caplog.at_level("INFO"):
        task = asyncio.create_task(u.run())
        await asyncio.sleep(0.3)
        assert u.json() is None and not caplog.records
        assert len(tries) == 1
        monkeypatch.setenv("ORBIT_UPDATE_URL", server.url)
        now[0] += 3601
        await asyncio.sleep(0.3)
    assert u.json()["version"] == NEXT
    task.cancel()


async def test_a_hanging_check_does_not_hold_up_the_exit(installed, monkeypatch):
    monkeypatch.setattr(release, "latest", lambda: time.sleep(30))
    task = asyncio.create_task(installed().check())
    await asyncio.sleep(0.05)
    task.cancel()
    started = time.monotonic()
    await asyncio.get_running_loop().shutdown_default_executor()
    assert time.monotonic() - started < 1


def test_the_request_says_nothing_about_the_user(server, monkeypatch):
    offer(server)
    monkeypatch.setattr(release, "__version__", "0.2.1.dev3+gabcdef0.d20261224")
    release.latest()
    [(path, headers)] = server.requests
    assert headers["User-Agent"] == "orbit-desktop/0.2.1"
    assert os.uname().nodename not in json.dumps(headers)


def test_a_trial_is_started_once():
    app = install.App.here()
    for v in ("1.0.0", "2.0.0"):
        (app.versions / v).mkdir(parents=True)
    app.switch(app.versions / "1.0.0")
    app.point(run.trial_link(app.root, "orbitd"), app.versions / "2.0.0")
    current = paths.app_dir() / "current"
    assert run.pick_version(current, "applet").name == "1.0.0"
    assert [run.pick_version(current, "orbitd").name for _ in range(2)] == ["2.0.0", "1.0.0"]
