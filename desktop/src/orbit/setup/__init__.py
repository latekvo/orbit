"""Installing Orbit as a copy of its own, starting it at login, and updating it."""

from __future__ import annotations

from collections.abc import Callable


class SetupError(RuntimeError):
    """Why it did not work, in words for the user."""


Say = Callable[[str], None]  # told each step, e.g. "Installing"
