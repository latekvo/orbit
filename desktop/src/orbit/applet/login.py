"""The "Start at login" setting: its state, changing it, and its row on the devices page."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from .cards import ElidedLabel
from .model import login_status

log = logging.getLogger("orbit.applet.login")


def command(on: bool) -> list[str]:
    return [sys.executable, "-P", "-m", "orbit.cli", "autostart", "on" if on else "off", "--json"]


def read_state() -> str:
    from ..setup import autostart

    return autostart.state()


class LoginStart(QObject):
    """Everything slow runs beside the UI: reading the state in a thread, a change in a process of its own,
    which goes on when its last step replaces this applet with the login job's."""

    changed = Signal()
    failed = Signal(str)
    _read = Signal(str)
    _said = Signal(dict)

    def __init__(
        self,
        socket_path: Path | None = None,
        *,
        command: Callable[[bool], list[str]] = command,
        read_state: Callable[[], str] = read_state,
        parent: QObject | None = None,
    ):
        super().__init__(parent)
        self.state = ""  # as orbit.setup.jobs.State, "" until it is known
        self.step: str | None = None  # what a change is doing right now
        self.error: str | None = None  # why the last change failed
        self._socket = socket_path
        self._command = command
        self._read_state = read_state
        self._read.connect(self._on_read)
        self._said.connect(self._on_said)

    @property
    def busy(self) -> bool:
        return self.step is not None

    @property
    def on(self) -> bool:
        return self.state == "on"

    def refresh(self) -> None:
        def read() -> None:
            try:
                state = self._read_state()
            except Exception:
                log.exception("cannot tell whether Orbit starts at login")
                return
            _emit(self._read, state)

        threading.Thread(target=read, daemon=True).start()

    def set(self, on: bool) -> None:
        if self.busy:
            return
        self.step, self.error = "Turning on" if on else "Turning off", None
        self.changed.emit()
        threading.Thread(target=self._change, args=(on,), daemon=True).start()

    def _change(self, on: bool) -> None:
        env = dict(os.environ)
        if self._socket:
            env["ORBIT_SOCKET"] = str(self._socket)
        end: dict = {"error": "it ended without saying why"}
        try:
            with subprocess.Popen(
                self._command(on),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            ) as p:
                for line in p.stdout:
                    said = json.loads(line)
                    if "step" in said:
                        _emit(self._said, said)
                    else:
                        end = said
                if noise := p.stderr.read():
                    log.warning("%s", noise.strip())
        except (OSError, ValueError) as e:
            end = {"error": str(e)}
        _emit(self._said, end)

    def _on_read(self, state: str) -> None:
        if not self.busy and state != self.state:
            self.state = state
            self.changed.emit()

    def _on_said(self, said: dict) -> None:
        self.step = said.get("step")
        if "state" in said:
            self.state = said["state"]
        if error := said.get("error"):
            log.warning("start at login: %s", error)
            self.error = error
            self.failed.emit(error)
            self.refresh()
        self.changed.emit()


def _emit(signal, value) -> None:
    try:
        signal.emit(value)
    except RuntimeError:  # the applet has quit meanwhile
        pass


class LoginRow(QFrame):
    def __init__(self, login: LoginStart):
        super().__init__()
        self.setObjectName("loginRow")
        self.login = login
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(8)
        texts = QVBoxLayout()
        texts.setSpacing(0)
        name = QLabel("Start at login")
        name.setProperty("role", "title")
        self.status = ElidedLabel()
        self.status.setObjectName("loginStatus")
        texts.addWidget(name)
        texts.addWidget(self.status)
        lay.addLayout(texts, 1)
        self.button = QPushButton()
        self.button.setObjectName("loginButton")
        self.button.setProperty("compact", True)
        self.button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.button.clicked.connect(lambda: self.login.set(not self.login.on))
        lay.addWidget(self.button)
        login.changed.connect(self.update_state)
        self.update_state()

    def update_state(self) -> None:
        text, role = login_status(self.login.state, self.login.step, self.login.error)
        self.status.setFullText(text)
        if self.status.property("role") != role:
            self.status.setProperty("role", role)
            self.status.style().unpolish(self.status)
            self.status.style().polish(self.status)
        self.button.setText("Turn off" if self.login.on else "Turn on")
        self.button.setEnabled(bool(self.login.state) and not self.login.busy)
        self.button.setVisible(self.login.state != "unsupported")
