"""Log output: stderr, or a rotating file for the macOS login jobs."""

from __future__ import annotations

import logging
import logging.handlers
import os
import sys

MAX_BYTES = 1_000_000
BACKUPS = 2


def setup(level: int, fmt: str) -> None:
    handler: logging.Handler
    if path := os.environ.pop("ORBIT_LOG_FILE", None):
        handler = logging.handlers.RotatingFileHandler(path, maxBytes=MAX_BYTES, backupCount=BACKUPS, encoding="utf-8")
    else:
        handler = logging.StreamHandler(sys.stderr)
    logging.basicConfig(level=level, format=fmt, handlers=[handler])
