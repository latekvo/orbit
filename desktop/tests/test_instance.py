"""One instance per lock, and --replace."""

import json
import os
import signal
import subprocess
import sys
import time

import pytest

from orbit import __version__, instance
from orbit.instance import Instance, InstanceLock, Unreplaceable, holder, listener, only_one, take_over
from orbit.paths import orbitd_lock

HOLD = """
import signal, sys, time
from pathlib import Path
from orbit.instance import InstanceLock
lock = InstanceLock(Path(sys.argv[1]))
assert lock.acquire()
if "deaf" in sys.argv:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
print("held", flush=True)
time.sleep(60)
"""


@pytest.fixture
def hold(tmp_path):
    started = []

    def start(*args):
        p = subprocess.Popen([sys.executable, "-c", HOLD, str(tmp_path / "x.lock"), *args], stdout=subprocess.PIPE)
        started.append(p)
        assert p.stdout.readline() == b"held\n"
        return p

    yield start
    for p in started:
        p.kill()
        p.wait()
        p.stdout.close()


def test_the_lock_says_who_holds_it_only_while_it_is_held(tmp_path, hold):
    path = tmp_path / "x.lock"
    assert holder(path) is None
    p = hold("--name", "My Laptop")
    assert holder(path) == Instance(p.pid, __version__, sys.prefix, None, (str(path), "--name", "My Laptop"))
    assert not InstanceLock(path).acquire()
    p.kill()
    p.wait()
    assert json.loads(path.read_bytes())["pid"] == p.pid  # still written there after a crash, but not believed
    assert holder(path) is None


def test_looking_does_not_make_a_start_fail(tmp_path, monkeypatch):
    path = tmp_path / "x.lock"
    path.touch()
    looks = os.open(path, os.O_RDONLY)
    assert instance._flock(looks, instance.fcntl.LOCK_SH)
    monkeypatch.setattr(time, "sleep", lambda _: os.close(looks))
    assert InstanceLock(path).acquire()


def test_take_over_asks_first_and_kills_what_does_not_listen(tmp_path, hold):
    p = hold()
    take_over(tmp_path / "x.lock")
    assert p.wait(5) == -signal.SIGTERM
    deaf = hold("deaf")
    take_over(tmp_path / "x.lock", grace=0.3)
    assert deaf.wait(5) == -signal.SIGKILL


def test_take_over_never_ends_a_process_that_only_used_to_hold_the_lock(tmp_path):
    bystander = subprocess.Popen(["sleep", "30"])
    path = tmp_path / "x.lock"
    path.write_text(json.dumps({"pid": bystander.pid, "version": "1", "prefix": "", "job": None, "argv": []}))
    take_over(path)
    assert bystander.poll() is None
    bystander.kill()
    bystander.wait()


def test_only_one_refuses_or_replaces(tmp_path, hold):
    p = hold()
    with pytest.raises(Unreplaceable, match="already running"), only_one(tmp_path / "x.lock", replace=False):
        pass
    with only_one(tmp_path / "x.lock", replace=True):
        assert p.wait(5) == -signal.SIGTERM
        assert holder(tmp_path / "x.lock").pid == os.getpid()
    assert holder(tmp_path / "x.lock") is None


def orbitd(*args):
    p = subprocess.Popen(
        [sys.executable, "-m", "orbit.daemon.main", "--no-ble", "--no-mdns", *args], stderr=subprocess.PIPE, text=True
    )
    for line in p.stderr:
        if "local API at" in line:
            return p
    raise AssertionError(f"orbitd ended ({p.wait()})")


def test_orbitd_replaces_one_that_does_not_say_who_it_is(isolated_setup):
    """orbitd 0.1 and 0.2.0 leave their lock file empty: the socket tells whose it is."""
    first = orbitd("--name", "One")
    orbitd_lock().write_bytes(b"")
    assert holder(orbitd_lock()) == Instance(0)
    assert listener(isolated_setup / "config" / "orbitd.sock") == first.pid
    second = orbitd("--name", "Two", "--replace")
    assert first.wait(5) == 0
    refused = subprocess.run(
        [sys.executable, "-m", "orbit.daemon.main", "--no-ble", "--no-mdns"], capture_output=True, text=True
    )
    assert refused.returncode == 1 and "another orbitd is already using" in refused.stderr
    second.terminate()
    assert second.wait(10) == 0
    for p in (first, second):
        p.stderr.close()
