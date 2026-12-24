"""The panel's notice about a new version of Orbit."""

from __future__ import annotations

import logging
from typing import Any

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QPushButton, QVBoxLayout, QWidget
from shiboken6 import isValid

from .cards import ElidedLabel
from .client import DaemonClient
from .model import UpdateView, update_view

log = logging.getLogger("orbit.applet.notice")

POLL_MS = 1000  # while an update runs; else the client's heartbeat is enough


class UpdateNotice(QWidget):
    """Hidden without an update, margins and all."""

    resized = Signal()  # shown, hidden, or one line more or less

    def __init__(self, client: DaemonClient, parent: QWidget | None = None):
        super().__init__(parent)
        self.client = client
        self.view: UpdateView | None = None
        self._asked = False  # a click that orbitd has not answered
        self._error: str | None = None
        margins = QVBoxLayout(self)
        margins.setContentsMargins(10, 0, 10, 4)
        frame = QFrame()
        frame.setObjectName("updateNotice")
        margins.addWidget(frame)
        lay = QHBoxLayout(frame)
        lay.setContentsMargins(10, 6, 10, 6)
        lay.setSpacing(8)
        texts = QVBoxLayout()
        texts.setSpacing(0)
        self.title = ElidedLabel()
        self.title.setProperty("role", "title")
        self.detail = ElidedLabel()
        self.detail.setProperty("role", "muted")
        texts.addWidget(self.title)
        texts.addWidget(self.detail)
        lay.addLayout(texts, 1)
        self.later = self._button("Not now", lambda: self._ask("update.dismiss"))
        self.install = self._button("Update", lambda: self._ask("update.install"))
        self.install.setProperty("role", "primary")
        lay.addWidget(self.later)
        lay.addWidget(self.install)
        self._poll = QTimer(self)
        self._poll.setInterval(POLL_MS)
        self._poll.timeout.connect(self.client.refresh_status)
        client.statusChanged.connect(self.refresh)
        client.connectedChanged.connect(self.refresh)
        self.refresh()

    def _button(self, text: str, slot) -> QPushButton:
        button = QPushButton(text)
        button.setObjectName(f"update:{text.lower()}")
        button.setProperty("compact", True)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.clicked.connect(slot)
        return button

    def refresh(self, *_: Any) -> None:
        view = update_view(self.client.status, self.client.connected)
        if view != self.view:
            self._error = None
        self.view = view
        busy = view is not None and view.busy
        if busy != self._poll.isActive():
            self._poll.start() if busy else self._poll.stop()
        self.setVisible(view is not None)
        if view:
            self.title.setFullText(view.title)
            self.detail.setFullText(self._error or view.detail)
            self.detail.setVisible(bool(self._error or view.detail))
            self.detail.setToolTip(view.reason or self._error or "")
            self.install.setText(view.action)
            for button in (self.later, self.install):
                button.setVisible(not busy)
                button.setEnabled(not self._asked)
        self.resized.emit()

    def _ask(self, method: str) -> None:
        def done(result: Any, error: dict | None) -> None:
            if not isValid(self):
                return
            self._asked = False
            if error:
                log.warning("%s failed: %s", method, error)
                self._error = str(error.get("message") or error.get("code"))
            self.client.refresh_status()
            self.refresh()

        self._asked = True
        self._error = None
        self.client.request(method, callback=done)
        self.refresh()
