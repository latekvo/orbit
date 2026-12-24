"""A whole Orbit in a temp dir: checkout, installed copy, login jobs under a test prefix, fake releases."""

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from orbit import instance
from orbit.client import call_once

DESKTOP = Path(__file__).resolve().parents[2]
MAC = sys.platform == "darwin"
OLD, NEW = "8.0.0", "9.0.0"  # versions no real release or checkout has

FLAWS = {
    # Passes the smoke test, and ends when it is really started.
    "orbitd": (
        "daemon/main.py",
        "    try:\n        if args.replace:",
        "    sys.exit(3)\n    try:\n        if args.replace:",
    ),
    "applet": ("applet/app.py", "def _run(", "def _run(*_):\n    sys.exit(3)\n\n\ndef _unused_run("),
    "import": ("cli.py", "import argparse\n", "import argparse\nimport no_such_module\n"),
}


def until(what, check, timeout=30.0):
    deadline = time.monotonic() + timeout
    while not (value := check()):
        assert time.monotonic() < deadline, f"not in {timeout:g} s: {what}"
        time.sleep(0.1)
    return value


class Rig:
    def __init__(self):
        self.root = Path(tempfile.mkdtemp(prefix="orbit-i", dir="/tmp"))
        # Always the same: macOS never forgets the name of an app or a job.
        self.prefix = "dev.orbit.test"
        self.config = self.root / "config"
        self.config.mkdir()
        self.app = self.root / "app dir"
        self.socket = self.config / "orbitd.sock"
        self.env = {
            **os.environ,
            "ORBIT_CONFIG_DIR": str(self.config),
            "ORBIT_SOCKET": str(self.socket),
            "ORBIT_APP_DIR": str(self.app),
            "ORBIT_JOB_PREFIX": self.prefix,
            "ORBIT_LOG_DIR": str(self.root / "logs"),
            "ORBIT_BIN_DIR": str(self.root / "bin"),
            "ORBIT_UPDATE_URL": "http://127.0.0.1:9/none",
            # Goes into the jobs too: without it the applet's icon shows up in the real menu bar.
            "QT_QPA_PLATFORM": "offscreen",
        }
        if MAC:  # systemd reads units only from its own directories
            self.env["ORBIT_JOBS_DIR"] = str(self.root / "agents")
        else:
            self.env.pop("ORBIT_JOBS_DIR", None)
        self.hand: list[subprocess.Popen] = []

    # ---- commands --------------------------------------------------------------------------

    def orbit(self, *args, ok=True, installed=False, version=None, timeout=400):
        """``orbit`` from the checkout, or the installed one."""
        command = [str(self.app / "current/bin/orbit")] if installed else [sys.executable, "-m", "orbit.cli"]
        env = dict(self.env)
        if version:
            env["SETUPTOOLS_SCM_PRETEND_VERSION"] = version
        done = subprocess.run([*command, *args], env=env, capture_output=True, text=True, timeout=timeout)
        print(f"$ orbit {' '.join(args)} -> {done.returncode}\n{done.stdout}{done.stderr}")
        assert not ok or done.returncode == 0, done.stderr
        return done

    def by_hand(self, module, *args, python=sys.executable):
        with (self.root / f"hand-{module}.log").open("w") as log:
            p = subprocess.Popen([python, "-m", module, *args], env=self.env, stdout=log, stderr=log)
        self.hand.append(p)
        return p

    def orbitd_by_hand(self, name="My Laptop"):
        # --no-ble and --no-mdns: no permission prompts. The login job takes them over.
        p = self.by_hand("orbit.daemon.main", "--name", name, "--no-ble", "--no-mdns")
        until("orbitd by hand", self.status)
        return p

    def turn_on(self, version=OLD):
        """At login from the checkout, installed as ``version``."""
        self.orbit("autostart", "on", "--no-ble", "--no-mdns", version=version)
        # Any other platform would show an icon in the real menu bar.
        until("the applet runs offscreen", lambda: "platform=offscreen" in self.job_log("applet"))

    # ---- what runs -------------------------------------------------------------------------

    def status(self):
        try:
            return call_once(self.socket, "status", timeout=5)
        except (OSError, ValueError):
            return None

    def call(self, method):
        return call_once(self.socket, method, timeout=40)

    @staticmethod
    def instance(lock):
        h = instance.holder(lock)
        # 0 while a program is just starting or ending; os.kill(0) would end pytest and all its children.
        return h if h and h.pid else None

    def holder(self, name):
        return self.instance(self.config / ("orbitd.lock" if name == "orbitd" else f"orbitd.{name}.lock"))

    def version_of(self, name):
        h = self.holder(name)
        return h and h.version

    def current(self):
        return (self.app / "current").resolve().name

    def label(self, name):
        if MAC:
            return f"{self.prefix}.{name}"
        return f"{self.prefix}.{'orbitd' if name == 'orbitd' else f'orbit-{name}'}.service"

    def loaded(self, name):
        if MAC:
            return subprocess.run(["launchctl", "list", self.label(name)], capture_output=True).returncode == 0
        return self._systemctl("is-active", self.label(name)).stdout.strip() in ("active", "activating")

    def _systemctl(self, *args):
        return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True)

    def stop_job(self, name):
        if MAC:
            subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{self.label(name)}"], capture_output=True)
        else:
            self._systemctl("stop", self.label(name))

    def bundle_bytes(self):
        """Every byte macOS ties the permissions to."""
        files = sorted(p for p in (self.app / "Orbit.app").rglob("*") if p.is_file())
        return {str(p.relative_to(self.app)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}

    def job_log(self, name):
        if MAC:
            return (self.root / "logs" / f"{name}.log").read_text()
        return subprocess.run(
            ["journalctl", "--user", "-u", self.label(name), "-o", "cat"], capture_output=True, text=True
        ).stdout

    # ---- a desktop session (Linux) ---------------------------------------------------------

    def start_session(self):
        unit = Path.home() / ".config/systemd/user" / f"{self.prefix}.session.target"
        unit.write_text("[Unit]\nBindsTo=graphical-session.target\n")
        self._systemctl("daemon-reload")
        done = self._systemctl("start", "default.target", unit.name)
        assert done.returncode == 0, done.stderr

    def end_session(self):
        self._systemctl("stop", f"{self.prefix}.session.target", "graphical-session.target")

    def logs(self):
        for p in sorted((self.root / "logs").glob("*")) + sorted(self.root.glob("hand-*.log")):
            print(f"==== {p.name}\n{p.read_text()[-3000:]}")

    def close(self):
        self.logs()
        for name in ("applet", "mpris", "orbitd"):
            self.stop_job(name)
            if not MAC:
                self._systemctl("disable", self.label(name))
                (Path.home() / ".config/systemd/user" / self.label(name)).unlink(missing_ok=True)
        if not MAC:
            self.end_session()
            (Path.home() / ".config/systemd/user" / f"{self.prefix}.session.target").unlink(missing_ok=True)
            self._systemctl("daemon-reload")
        for p in self.hand:
            if p.poll() is None:
                p.terminate()
                p.wait(20)
        # A program restarted by an update helper is nobody's child here.
        for name in ("applet", "mpris", "orbitd"):
            if h := self.holder(name):
                os.kill(h.pid, signal.SIGKILL)
        until("the test jobs are gone", lambda: not any(self.loaded(n) for n in ("orbitd", "mpris", "applet")))
        shutil.rmtree(self.root, ignore_errors=True)


# ---- releases ------------------------------------------------------------------------------


def build_release(out, version, flaw=None):
    """The wheel and requirements of this source tree as release ``version``, broken by ``flaw``."""
    src = out / "src"
    skip = shutil.ignore_patterns(".venv", "__pycache__", "tests", "tools", ".*_cache")
    shutil.copytree(DESKTOP, src, ignore=skip)
    if flaw:
        path, old, new = FLAWS[flaw]
        text = (src / "src/orbit" / path).read_text()
        assert old in text, f"{path} changed: adapt the flaw"
        (src / "src/orbit" / path).write_text(text.replace(old, new, 1))
    script = re.search(r"^          (uv export .*?)$", WORKFLOW.read_text(), re.M)
    assert script, "the release workflow exports no requirements"
    env = {**os.environ, "SETUPTOOLS_SCM_PRETEND_VERSION": version, "VERSION": version}
    env.pop("VIRTUAL_ENV", None)
    subprocess.run(["bash", "-ec", f"uv build --quiet --wheel -o dist\n{script[1]}"], cwd=src, env=env, check=True)
    return {p.name: p.read_bytes() for p in (src / "dist").iterdir() if p.suffix in (".whl", ".txt")}


WORKFLOW = DESKTOP.parent / ".github/workflows/release.yml"


class ReleaseServer:
    """Serves ``releases/latest`` like GitHub, and the assets."""

    def __init__(self):
        self.release = None
        self.files = {}
        self.requests = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                server.requests.append((self.path, dict(self.headers)))
                body = (
                    json.dumps(server.release).encode() if self.path == "/latest" else server.files.get(self.path[1:])
                )
                self.send_response(200 if body is not None else 404)
                self.send_header("Content-Length", str(len(body or b"")))
                self.end_headers()
                self.wfile.write(body or b"")

            def log_message(self, *_):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.http.server_address[1]}"
        self.url = f"{self.base}/latest"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def offer(self, version, files, tamper=False):
        self.files = dict(files)
        assets = [
            {
                "name": name,
                "browser_download_url": f"{self.base}/{name}",
                "size": len(data),
                "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
            }
            for name, data in files.items()
        ]
        self.release = {"tag_name": f"v{version}", "draft": False, "prerelease": False, "assets": assets}
        if tamper:
            wheel = next(n for n in files if n.endswith(".whl"))
            self.files[wheel] = files[wheel][:-1] + bytes([files[wheel][-1] ^ 1])

    def close(self):
        self.http.shutdown()
        self.http.server_close()
