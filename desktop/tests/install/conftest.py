import os
import subprocess

import pytest

from .rig import DESKTOP, ReleaseServer, Rig, build_release

# Real installs, login jobs and updates (launchd here, systemd in Docker): minutes, and the network for
# the first run. Opt in with ORBIT_INSTALL=1.
if not os.environ.get("ORBIT_INSTALL"):
    collect_ignore_glob = ["test_*.py"]


@pytest.fixture(autouse=True)
def isolated_setup():
    """These tests run the real launchctl or systemctl; Rig isolates them."""


@pytest.fixture
def rig():
    r = Rig()
    try:
        yield r
    finally:
        r.close()


@pytest.fixture(scope="session")
def releases(tmp_path_factory):
    """Factory: a really built release, by version and flaw; each is built once."""
    built = {}
    out = tmp_path_factory.mktemp("releases")

    def get(version, flaw=None):
        if (version, flaw) not in built:
            built[version, flaw] = build_release(out / f"{version}-{flaw}", version, flaw)
        return built[version, flaw]

    return get


@pytest.fixture
def server():
    s = ReleaseServer()
    yield s
    s.close()


@pytest.fixture(scope="session", autouse=True)
def synced():
    subprocess.run(["uv", "sync", "--frozen", "--quiet", "--inexact"], cwd=DESKTOP, check=True)
