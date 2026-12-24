"""The panel's button that plays a phone's sound on this computer."""

from __future__ import annotations

import logging
from typing import Any

from PySide6.QtCore import QSize, QTimer, Signal
from PySide6.QtWidgets import QMenu, QToolButton, QWidget
from shiboken6 import isValid

from . import icons
from .cards import SPIN_FRAME_MS
from .client import DaemonClient
from .model import AudioButton, AudioPhone, audio_button, audio_failure
from .theme import Theme

log = logging.getLogger("orbit.applet.sound")


class SoundButton(QToolButton):
    requested = Signal()  # the user started or stopped a stream
    failed = Signal(str)

    def __init__(self, client: DaemonClient, theme: Theme, parent: QWidget | None = None):
        super().__init__(parent)
        self.client = client
        self.theme = theme
        self.view: AudioButton | None = None
        self._starting: set[str] = set()
        self.setObjectName("soundButton")
        self.setIconSize(QSize(18, 18))
        self.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.setStyleSheet("QToolButton::menu-indicator { image: none; width: 0; }")
        self.clicked.connect(self._on_clicked)
        self.phones_menu = QMenu(self)
        self.phones_menu.aboutToShow.connect(self._populate_menu)
        self._spin_angle = 0
        self._spin = QTimer(self)
        self._spin.setInterval(SPIN_FRAME_MS)
        self._spin.timeout.connect(self._spin_step)

    def refresh(self) -> None:
        view = audio_button(self.client.devices, self._starting)
        if view == self.view:
            return
        self.view = view
        if view is None:
            self._sync_spin()
            return
        self.setEnabled(view.state is not None)
        self.setToolTip(view.tip)
        self.setAccessibleName(view.tip)
        self.setMenu(self.phones_menu if len(view.phones) > 1 else None)
        self._sync_spin()
        if view.state == "asking":
            self._spin_frame()
        else:
            # Disabled icons are dimmed when painted: from the text color, or it would hardly be visible.
            color = {"on": self.theme.accent, "off": self.theme.muted}.get(view.state, self.theme.text)
            self.setIcon(icons.icon("unmute", color))

    def _on_clicked(self) -> None:
        if self.view and len(self.view.phones) == 1:
            self._toggle(self.view.phones[0])

    def _populate_menu(self) -> None:
        self.phones_menu.clear()
        for phone in self.view.phones if self.view else ():
            name = phone.name.replace("&", "&&")
            act = self.phones_menu.addAction(f"{name} - asking..." if phone.state == "asking" else name)
            act.setCheckable(True)
            act.setChecked(phone.state != "off")
            act.triggered.connect(lambda _=False, p=phone: self._toggle(p))

    def _toggle(self, phone: AudioPhone) -> None:
        start = phone.state == "off"
        method = "audio.start" if start else "audio.stop"

        def done(result: Any, error: dict | None) -> None:
            if not isValid(self):
                return
            if start:
                self._starting.discard(phone.id)
            if error:
                log.warning("%s failed: %s", method, error)
                self.failed.emit(audio_failure(error, phone.name, start))
            self.refresh()

        if start:
            self._starting.add(phone.id)
        self.client.request(method, {"id": phone.id}, done)
        self.requested.emit()
        self.refresh()

    # -- spinner ---------------------------------------------------------------------------

    def _sync_spin(self) -> None:
        if self.isVisible() and self.view and self.view.state == "asking":
            self._spin.start()
        else:
            self._spin.stop()

    def _spin_step(self) -> None:
        self._spin_angle = (self._spin_angle + 30) % 360
        self._spin_frame()

    def _spin_frame(self) -> None:
        self.setIcon(icons.spinner(self.theme.accent, self._spin_angle))

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._sync_spin()

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        self._sync_spin()
