import shutil
import tempfile
from pathlib import Path

import pytest

from orbit.client import LocalClient
from orbit.daemon.core import Daemon
from orbit.fakephone import FakePhone
from orbit.setup import proc

try:
    import pytestqt  # noqa: F401
except ImportError:  # synced with --no-group qt
    collect_ignore = ["applet"]


@pytest.fixture(autouse=True)
def isolated_setup(monkeypatch):
    """No test may touch the user's own Orbit: its files, login jobs and socket all live in a temp dir here,
    in subprocesses too, and launchctl and systemctl are refused. tests/install overrides this."""
    root = Path(tempfile.mkdtemp(prefix="orbit-s", dir="/tmp"))
    for name in ("CONFIG", "APP", "JOBS", "LOG", "BIN"):
        monkeypatch.setenv(f"ORBIT_{name}_DIR", str(root / name.lower()))
    monkeypatch.setenv("ORBIT_SOCKET", str(root / "config" / "orbitd.sock"))
    monkeypatch.setenv("ORBIT_JOB_PREFIX", "dev.orbit.unittest")
    monkeypatch.setenv("ORBIT_UPDATE_URL", "http://127.0.0.1:9/none")
    monkeypatch.delenv("ORBIT_JOB", raising=False)
    real = proc.run

    def run(cmd, **kwargs):
        assert Path(cmd[0]).name not in ("launchctl", "systemctl", "systemd-run"), f"a test ran the real {cmd}"
        return real(cmd, **kwargs)

    monkeypatch.setattr(proc, "run", run)
    yield root
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def short_tmp():
    # Unix socket paths are limited to ~104 bytes on macOS; pytest's tmp_path is too long.
    path = Path(tempfile.mkdtemp(prefix="orbit-", dir="/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
async def make_daemon(short_tmp):
    """Factory for started daemons (mDNS/BLE off, fast timeouts overridable); all are stopped at teardown."""
    started = []

    async def make(name="Test Laptop", config="daemon", **kwargs):
        kwargs.setdefault("mdns", False)
        kwargs.setdefault("ble", False)
        kwargs.setdefault("connect_timeout", 3.0)
        d = Daemon(short_tmp / config, name, short_tmp / f"{config}.sock", **kwargs)
        await d.start()
        started.append(d)
        return d

    yield make
    for d in started:
        await d.stop()


@pytest.fixture
async def make_phone(short_tmp):
    """Factory for started fake phones on 127.0.0.1 (random port, no mDNS)."""
    phones = []

    async def make(config="phone", **kw):
        kw.setdefault("mdns", False)
        kw.setdefault("host", "127.0.0.1")
        kw.setdefault("port", 0)
        phone = FakePhone(short_tmp / config, **kw)
        await phone.start()
        phones.append(phone)
        return phone

    yield make
    for p in phones:
        await p.stop()


@pytest.fixture
async def api_for():
    clients = []

    async def connect(daemon):
        c = await LocalClient.connect(daemon.api.path)
        clients.append(c)
        return c

    yield connect
    for c in clients:
        await c.close()
