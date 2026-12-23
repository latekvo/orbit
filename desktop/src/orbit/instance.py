"""One running instance per lock file, and taking over from the one that runs."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import signal
import socket
import struct
import sys
import time
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

from . import __version__

STOP_GRACE = 10.0  # orbitd says goodbye to its phones first
POLL = 0.05


class Unreplaceable(RuntimeError):
    """Another instance runs and stays."""


@dataclass(frozen=True)
class Instance:
    pid: int  # 0: unknown (orbitd before 0.2.1 leaves its lock file empty)
    version: str = ""
    prefix: str = ""  # its sys.prefix
    job: str | None = None  # the login job it is, None if started by hand
    argv: tuple[str, ...] = ()


def myself() -> Instance:
    return Instance(os.getpid(), __version__, sys.prefix, os.environ.get("ORBIT_JOB"), tuple(sys.argv[1:]))


class InstanceLock:
    """Held until released or the process ends; says who holds it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    def acquire(self) -> bool:
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        # Twice, because holder() takes the lock for a moment to look.
        if not _flock(fd, fcntl.LOCK_EX):
            time.sleep(POLL)
            if not _flock(fd, fcntl.LOCK_EX):
                os.close(fd)
                return False
        self._fd = fd
        os.ftruncate(fd, 0)
        os.pwrite(fd, json.dumps(asdict(myself())).encode(), 0)
        return True

    def release(self) -> None:
        if self._fd is not None:
            os.ftruncate(self._fd, 0)
            os.close(self._fd)
            self._fd = None


def _flock(fd: int, kind: int) -> bool:
    try:
        fcntl.flock(fd, kind | fcntl.LOCK_NB)
    except OSError as e:
        if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
            return False
        raise
    return True


def holder(path: Path) -> Instance | None:
    """Who holds the lock; None if nobody does."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return None
    try:
        if _flock(fd, fcntl.LOCK_SH):
            return None
        raw = os.pread(fd, 1 << 16, 0)
    finally:
        os.close(fd)
    try:
        d = json.loads(raw)
        return Instance(int(d["pid"]), str(d["version"]), str(d["prefix"]), d["job"], tuple(map(str, d["argv"])))
    except (ValueError, KeyError, TypeError):
        return Instance(0)


def listener(path: Path) -> int | None:
    """The process that listens on a Unix socket; None if nobody does."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        try:
            s.connect(str(path))
            if sys.platform == "darwin":
                return s.getsockopt(0, 2)  # SOL_LOCAL, LOCAL_PEERPID
            return struct.unpack("iII", s.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]
        except OSError:
            return None


def take_over(lock: Path, socket_path: Path | None = None, grace: float = STOP_GRACE) -> None:
    """End the instance that holds ``lock`` or listens on ``socket_path``, and wait until it is gone."""
    started = time.monotonic()
    asked: set[int] = set()
    before: set[int] = set()
    while True:
        held = holder(lock)
        pids = {held.pid} if held and held.pid else set()
        if socket_path and (pid := listener(socket_path)):
            pids.add(pid)
        pids.discard(os.getpid())
        if not held and not pids:
            return
        late = time.monotonic() - started > grace
        # Seen twice: a lock taken just now still names its previous holder.
        for pid in pids & before:
            if late or pid not in asked:
                asked.add(pid)
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL if late else signal.SIGTERM)
        if time.monotonic() - started > grace + 5:
            raise Unreplaceable(f"the running instance ({lock}) does not end")
        before = pids
        time.sleep(POLL)


@contextlib.contextmanager
def only_one(path: Path, replace: bool) -> Iterator[None]:
    """Hold the lock at ``path`` meanwhile. Raises Unreplaceable if another instance has it."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if replace:
        take_over(path)
    lock = InstanceLock(path)
    if not lock.acquire():
        raise Unreplaceable("it is already running (--replace takes its place)")
    try:
        yield
    finally:
        lock.release()
