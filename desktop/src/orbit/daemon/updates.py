"""orbitd's part in updating: looks for releases, tells the frontends, and starts the helper."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import threading
import time
from collections.abc import Callable
from typing import Any

from .. import __version__, paths
from ..client import ApiError
from ..setup import SetupError, install, release, update
from ..setup.release import Release, newer

log = logging.getLogger(__name__)

CHECK_EVERY = 24 * 3600.0
CHECK_AT_MOST_EVERY = 3600.0  # also across restarts, and after a failed check
FIRST_CHECK = (5.0, 30.0)
LOOK_AT_CLOCK = 600.0  # the wall clock counts: asyncio's stops while the computer sleeps
FOUND = "release.json"


async def in_thread(fn: Callable[[], Any]) -> Any:
    """Unlike asyncio.to_thread, does not hold up orbitd's exit while a download hangs."""
    loop = asyncio.get_running_loop()
    done: asyncio.Future[Any] = loop.create_future()

    def deliver(result: Any, error: Exception | None) -> None:
        if not done.done():
            done.set_exception(error) if error else done.set_result(result)

    def work() -> None:
        try:
            outcome = (fn(), None)
        except Exception as e:
            outcome = (None, e)
        try:
            loop.call_soon_threadsafe(deliver, *outcome)
        except RuntimeError:  # the loop is closed: orbitd has ended
            pass

    threading.Thread(target=work, daemon=True).start()
    return await done


class Updates:
    def __init__(self) -> None:
        self.installed = install.running_installed()
        self._path = paths.app_dir() / FOUND
        self._found: Release | None = None
        self._checked = 0.0
        self._dismissed: str | None = None
        if self.installed:
            self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self._path.read_bytes())
            self._found = Release.from_json(data["release"]) if data["release"] else None
            self._checked, self._dismissed = float(data["checked"]), data["dismissed"]
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def _save(self) -> None:
        found = self._found.json() if self._found else None
        data = {"release": found, "checked": self._checked, "dismissed": self._dismissed}
        try:
            paths.write_private(self._path, json.dumps(data).encode())
        except OSError as e:
            log.warning("cannot write %s: %s", self._path, e)

    def json(self) -> dict[str, Any] | None:
        """status.update (spec/LOCAL_API.md)."""
        if not self.installed:
            return None
        progress = update.read_progress()
        # The new version's orbitd still says "restarting" while the applet follows.
        if progress and (newer(progress[0].version) or progress[1] in update.BUSY):
            to, state, error = progress
            replaced = self._found and newer(self._found.version, to.version)
            if state != "failed" or not (replaced or to.version == self._dismissed):
                return {"version": to.version, "state": state, "error": error}
        found = self._found
        if found and newer(found.version) and found.version != self._dismissed:
            return {"version": found.version, "state": "available", "error": None}
        return None

    # ---- looking for releases --------------------------------------------------------------

    async def run(self) -> None:
        if not self.installed:
            return
        await asyncio.sleep(random.uniform(*FIRST_CHECK))
        due = self._checked + CHECK_AT_MOST_EVERY
        while True:
            if abs(time.time() - self._checked) > CHECK_EVERY * 2:  # never checked, or the clock was wrong
                due = 0.0
            if time.time() >= due:
                try:
                    await self._look()
                    due = time.time() + CHECK_EVERY * random.uniform(0.9, 1.1)
                except SetupError as e:
                    log.debug("no update check: %s", e)
                    due = time.time() + CHECK_AT_MOST_EVERY
            await asyncio.sleep(LOOK_AT_CLOCK)

    async def _look(self) -> None:
        self._found = await in_thread(release.latest)
        self._checked = time.time()
        self._save()
        if self._found and newer(self._found.version):
            log.info("Orbit %s is available (this is %s)", self._found.version, __version__)

    # ---- local API -------------------------------------------------------------------------

    def _only_installed(self) -> None:
        if self.installed:
            return
        if source := install.checkout():
            raise ApiError("failed", f"Orbit runs from a git checkout ({source.parent}); update it with git pull")
        raise ApiError("failed", "Orbit is not installed as a copy of its own, so it cannot update itself")

    async def check(self) -> str | None:
        self._only_installed()
        try:
            await self._look()
        except SetupError as e:
            raise ApiError("failed", str(e)) from None
        return self._found.version if self._found and newer(self._found.version) else None

    async def install(self) -> bool:
        self._only_installed()
        if not self._found:
            await self.check()
        if not self._found or not newer(self._found.version):
            raise ApiError("not_found", "there is no newer version")
        progress = update.read_progress()
        if progress and progress[1] in update.BUSY:
            raise ApiError("failed", "an update is already under way")
        try:
            update.spawn_helper(self._found)
        except (SetupError, OSError) as e:
            raise ApiError("failed", f"the update did not start: {e}") from None
        self._dismissed = None
        self._save()
        return True

    def dismiss(self) -> bool:
        if (shown := self.json()) and shown["state"] in ("available", "failed"):
            self._dismissed = shown["version"]
            self._save()
        return True
