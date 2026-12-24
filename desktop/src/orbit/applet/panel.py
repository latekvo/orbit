"""The popover panel: live activity cards and the devices page."""

from __future__ import annotations

import logging
import time
from typing import Any

from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from . import icons
from .cards import ActivityCard, ArtView, ElidedLabel
from .client import DaemonClient
from .login import LoginRow, LoginStart
from .model import (
    ORBITD_CODES,
    AudioProblems,
    activity_key,
    bluetooth_problem,
    connect_failure,
    device_state,
    device_status_text,
    now_ms,
    parse_host_port,
    summary,
)
from .notice import UpdateNotice
from .sound import SoundButton
from .theme import Theme

log = logging.getLogger("orbit.applet.panel")

PANEL_WIDTH = 384
PANEL_MAX_HEIGHT = 600
TICK_MS = 250
FORGET_CONFIRM_MS = 4000
MESSAGE_VISIBLE_MS = 6000
# A card's message (e.g. "may have gone through") outlives the card while orbitd restarts.
LOST_NOTICE_S = 60.0


def compute_panel_position(anchor: QRect, size: QSize, available: QRect, margin: int = 8) -> QPoint:
    """Place the panel next to `anchor` (tray icon or cursor), inside `available`.

    Below the anchor when it sits in the upper half of the screen (macOS menu bar, top
    panels), above it otherwise (bottom taskbars); horizontally centered on it, clamped."""
    cx = anchor.center().x()
    x = cx - size.width() // 2
    x = max(available.left() + margin, min(x, available.right() + 1 - margin - size.width()))
    if anchor.center().y() < available.center().y():
        y = max(anchor.bottom() + 1 + margin // 2, available.top() + margin // 2)
    else:
        y = min(anchor.top() - margin // 2 - size.height(), available.bottom() + 1 - margin - size.height())
    y = max(available.top(), min(y, available.bottom() + 1 - size.height()))
    return QPoint(x, y)


class EmptyState(QWidget):
    actionClicked = Signal()

    def __init__(self, theme: Theme, parent: QWidget | None = None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(28, 16, 28, 24)
        lay.setSpacing(4)
        self.glyph = QLabel()
        self.glyph.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.glyph.setPixmap(icons.icon("orbit", theme.muted).pixmap(QSize(48, 48)))
        self.headline = QLabel()
        self.headline.setObjectName("emptyHeadline")
        self.headline.setProperty("role", "heading")
        self.headline.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hint = QLabel()
        self.hint.setObjectName("emptyHint")
        self.hint.setProperty("role", "muted")
        self.hint.setWordWrap(True)
        self.hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.button = QPushButton()
        self.button.setProperty("role", "primary")
        self.button.clicked.connect(self.actionClicked)
        lay.addStretch(1)
        lay.addWidget(self.glyph)
        lay.addSpacing(6)
        lay.addWidget(self.headline)
        lay.addWidget(self.hint)
        lay.addSpacing(8)
        lay.addWidget(self.button, 0, Qt.AlignmentFlag.AlignCenter)
        lay.addStretch(1)

    def set_state(self, headline: str, hint: str, button: str | None = None) -> None:
        self.headline.setText(headline)
        self.hint.setText(hint)
        self.button.setVisible(bool(button))
        self.button.setText(button or "")


class ActivitiesPage(QWidget):
    openDevices = Signal()

    def __init__(self, client: DaemonClient, theme: Theme, parent: QWidget | None = None):
        super().__init__(parent)
        self.client = client
        self.theme = theme
        self.cards: dict[tuple[str, str], ActivityCard] = {}
        self._headers: list[QWidget] = []
        self._notices: dict[tuple[str, str], tuple[str, bool, float]] = {}  # key -> text, gentle, until

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.stack = QStackedWidget()
        self.empty = EmptyState(theme)
        self.empty.actionClicked.connect(self.openDevices)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.body = QWidget()
        self.body.setObjectName("scrollBody")
        self.list = QVBoxLayout(self.body)
        self.list.setContentsMargins(10, 4, 10, 10)
        self.list.setSpacing(8)
        self.list.addStretch(1)
        self.scroll.setWidget(self.body)
        self.stack.addWidget(self.empty)
        self.stack.addWidget(self.scroll)
        lay.addWidget(self.stack)

        client.activitiesChanged.connect(self.refresh)
        client.devicesChanged.connect(self.refresh)
        client.connectedChanged.connect(self.refresh)
        client.statusChanged.connect(self._on_status)
        self.refresh()

    def _on_status(self, *_: Any) -> None:
        if self.stack.currentWidget() is self.empty:
            self._update_empty()

    def tick(self, now: float) -> None:
        for card in self.cards.values():
            card.tick(now)

    def refresh(self, *_: Any) -> None:
        names = {d.get("id"): d.get("name") or "Phone" for d in self.client.devices}
        reconnecting = {d.get("id") for d in self.client.devices if device_state(d) == "reconnecting"}

        # One activity the UI cannot render is logged and left out; it never hides the others.
        activities, seen = [], set()
        t = time.monotonic()
        self._notices = {k: v for k, v in self._notices.items() if v[2] > t}
        for a in self.client.activities:
            if not isinstance(a, dict) or not isinstance(a.get("id"), str) or not a["id"]:
                continue
            key = activity_key(a)
            card = self.cards.get(key)
            try:
                if card is None:
                    card = self.cards[key] = ActivityCard(self.client, self.theme, a)
                    if notice := self._notices.pop(key, None):
                        card.show_error(notice[0], gentle=notice[1])
                else:
                    card.update_activity(a)
            except Exception:
                log.exception("cannot show activity %s", key)
                if card is not None:
                    self.cards.pop(key).deleteLater()
                continue
            seen.add(key)
            activities.append(a)
        for key in list(self.cards):
            if key not in seen:
                card = self.cards.pop(key)
                if not self.client.connected and not card.error.isHidden():
                    gentle = card.error.property("role") == "notice"
                    self._notices[key] = (card.error.text(), gentle, t + LOST_NOTICE_S)
                card.deleteLater()

        # Re-lay out: group by device (in daemon order) when more than one device is involved.
        for h in self._headers:
            h.deleteLater()
        self._headers = []
        while self.list.count() > 1:
            self.list.takeAt(0)
        order: list[str] = []
        for a in activities:
            if a.get("device", "") not in order:
                order.append(a.get("device", ""))
        grouped = len(order) > 1
        pos = 0
        for dev in order:
            if grouped:
                name = names.get(dev, dev or "Unknown device")
                header = QLabel(f"{name} - reconnecting..." if dev in reconnecting else name)
                header.setProperty("role", "section")
                header.setObjectName("groupHeader")
                self._headers.append(header)
                self.list.insertWidget(pos, header)
                pos += 1
            for a in activities:
                if a.get("device", "") == dev:
                    self.list.insertWidget(pos, self.cards[activity_key(a)])
                    pos += 1

        if activities:
            self.stack.setCurrentWidget(self.scroll)
        else:
            self.stack.setCurrentWidget(self.empty)
            self._update_empty()

    def _update_empty(self) -> None:
        ble = bluetooth_problem(self.client.status) if self.client.connected else None
        wifi_only = f" {ble[0]}, so Orbit can only use Wi-Fi." if ble else ""
        if not self.client.connected:
            lost = " Your last action may have gone through before it stopped." if self._notices else ""
            self.empty.set_state(
                "orbitd is not running", f"Start the Orbit daemon (orbitd). This panel reconnects automatically.{lost}"
            )
        elif not any(d.get("paired") for d in self.client.devices):
            self.empty.set_state(
                "No phone paired yet",
                "Open Orbit on your phone on the same Wi-Fi, then pair it here." + wifi_only
                if ble
                else "Open Orbit on your phone on the same Wi-Fi or nearby with Bluetooth, then pair it here.",
                "Pair a device",
            )
        elif back := [d for d in self.client.devices if d.get("paired") and device_state(d) == "reconnecting"]:
            self.empty.set_state(
                f"Reconnecting to {back[0].get('name') or 'your phone'}...",
                "The connection dropped. Orbit is getting it back.",
            )
        elif not any(d.get("paired") and d.get("connected") for d in self.client.devices):
            self.empty.set_state(
                "No phone connected",
                "Your paired devices are out of reach. Open Orbit on your phone or connect it from the devices page."
                + wifi_only,
                "Devices",
            )
        else:
            self.empty.set_state(
                "Nothing live right now", "Music, timers, downloads, calls and navigation from your phone show up here."
            )


class DeviceRow(QFrame):
    """One device. Updated in place, so it survives a provisional id turning into the real one."""

    def __init__(self, page: DevicesPage, device: dict):
        super().__init__()
        self.setObjectName("deviceRow")
        self.page = page
        self.device: dict = {}
        self.busy = False
        self._kind: tuple | None = None
        self.buttons: dict[str, QPushButton] = {}
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(8)
        self.glyph = QLabel()
        lay.addWidget(self.glyph)
        texts = QVBoxLayout()
        texts.setSpacing(0)
        self.name = ElidedLabel()
        self.name.setProperty("role", "title")
        self.status = ElidedLabel()
        self.status.setObjectName("deviceStatus")
        self.status.setProperty("role", "muted")
        texts.addWidget(self.name)
        texts.addWidget(self.status)
        lay.addLayout(texts, 1)
        self._buttons_box = QHBoxLayout()
        self._buttons_box.setSpacing(8)
        lay.addLayout(self._buttons_box)
        self._confirm = QTimer(self, singleShot=True)
        self._confirm.timeout.connect(lambda: self.buttons["Forget"].setText("Forget"))
        self.error: str | None = None
        self._error_detail = ""
        self._pairing = False
        self._error_timer = QTimer(self, singleShot=True)
        self._error_timer.timeout.connect(lambda: self.show_error(None))
        self.update_device(device, pairing=False)

    @property
    def device_id(self) -> str:
        return self.device.get("id", "")

    def update_device(self, device: dict, pairing: bool) -> None:
        self.device = device
        self._pairing = pairing
        theme = self.page.theme
        state = device_state(device)
        color = {"connected": theme.accent, "reconnecting": theme.mix(theme.accent, 0.5)}.get(state, theme.muted)
        self.glyph.setPixmap(icons.icon("phone", color).pixmap(QSize(22, 22)))
        self.name.setFullText(device.get("name") or device.get("id", ""))
        self._show_status()
        self.setToolTip(device.get("address") or "")
        # A reconnecting device keeps "Disconnect": that also stops orbitd from reconnecting.
        kind = (True, state != "offline") if device.get("paired") else (False,)
        if kind != self._kind:
            self._kind = kind
            self._rebuild_buttons()
        pair = self.buttons.get("Pair")
        if pair is not None and not self.busy:
            pair.setEnabled(not pairing)
            pair.setText("Pairing..." if pairing else "Pair")

    def show_error(self, text: str | None, detail: str = "") -> None:
        """Shows `text` in place of the status line for a while; `detail` goes to its tooltip."""
        self.error, self._error_detail = text, detail
        if text:
            self._error_timer.start(MESSAGE_VISIBLE_MS)
        self._show_status()

    def _show_status(self) -> None:
        if self.error:
            text, role = self.error, "error"
        else:
            text = "Confirm the pairing code" if self._pairing else device_status_text(self.device)
            role = "muted"
        self.status.setFullText(text)
        if self.error:
            self.status.setToolTip(self._error_detail)
        if self.status.property("role") != role:
            self.status.setProperty("role", role)
            self.status.style().unpolish(self.status)
            self.status.style().polish(self.status)

    def _rebuild_buttons(self) -> None:
        while self._buttons_box.count():
            self._buttons_box.takeAt(0).widget().deleteLater()
        self.buttons = {}
        self._confirm.stop()
        if self.device.get("paired"):
            if self._kind[1]:
                self._button("Disconnect", lambda: self._run("devices.disconnect", "Disconnect"))
            else:
                self._button("Connect", lambda: self._run("devices.connect", "Connect", "Connecting..."))
            self._button("Forget", self._forget).setProperty("role", "danger")
        else:
            self._button("Pair", lambda: self._run("devices.connect", "Pair", "Pairing...")).setProperty(
                "role", "primary"
            )

    def _button(self, text: str, slot) -> QPushButton:
        btn = QPushButton(text)
        btn.setObjectName(f"device:{text.lower()}")
        btn.setProperty("compact", True)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.clicked.connect(slot)
        self._buttons_box.addWidget(btn)
        self.buttons[text] = btn
        return btn

    def _run(self, method: str, name: str, busy: str | None = None) -> None:
        button = self.buttons[name]
        self.busy = True
        button.setEnabled(False)
        if busy:
            button.setText(busy)

        def done(result: Any, error: dict | None) -> None:
            if not isValid(self):
                return
            self.busy = False
            if isValid(button):
                button.setEnabled(True)
                button.setText(name)
            self.update_device(self.device, self.page.pairing_pending(self.device_id))
            if error:
                self.show_error(self._failure(method, error), str(error.get("message") or error.get("code")))
            elif self.error:
                self.show_error(None)

        self.show_error(None)
        # The id is read at click time: a provisional row may have been re-keyed meanwhile.
        self.page.client.request(method, {"id": self.device_id}, done)

    def _failure(self, method: str, error: dict) -> str:
        target = self.device.get("name") or "the phone"
        if method == "devices.connect":
            return connect_failure(error, target)
        verb = "disconnect" if method == "devices.disconnect" else "forget"
        if error.get("code") in ORBITD_CODES:
            return f"Couldn't {verb} {target}: {error.get('message')}"
        return f"Couldn't {verb} {target}"

    def _forget(self) -> None:
        forget = self.buttons["Forget"]
        if forget.text() == "Forget":
            forget.setText("Confirm?")
            self._confirm.start(FORGET_CONFIRM_MS)
            return
        self._confirm.stop()
        self._run("devices.forget", "Forget")


class DevicesPage(QWidget):
    def __init__(
        self, client: DaemonClient, theme: Theme, parent: QWidget | None = None, *, login: LoginStart | None = None
    ):
        super().__init__(parent)
        self.client = client
        self.theme = theme
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget()
        body.setObjectName("scrollBody")
        self.list = QVBoxLayout(body)
        self.list.setContentsMargins(10, 4, 10, 10)
        self.list.setSpacing(6)
        scroll.setWidget(body)
        lay.addWidget(scroll)

        self.bluetooth = QLabel()
        self.bluetooth.setObjectName("bluetoothNotice")
        self.bluetooth.setProperty("role", "notice")
        self.bluetooth.setWordWrap(True)
        self.bluetooth.setContentsMargins(8, 2, 8, 2)
        self.bluetooth.hide()
        self.list.addWidget(self.bluetooth)
        self.rows_box = QVBoxLayout()
        self.rows_box.setSpacing(6)
        self.list.addLayout(self.rows_box)

        add_header = QLabel("Add by address")
        add_header.setProperty("role", "section")
        self.list.addWidget(add_header)
        add_row = QHBoxLayout()
        self.address = QLineEdit()
        self.address.setObjectName("addressField")
        self.address.setPlaceholderText("192.168.1.20:47820")
        self.address.returnPressed.connect(self.connect_address)
        self.add_button = QPushButton("Connect")
        self.add_button.setObjectName("addressConnect")
        self.add_button.clicked.connect(self.connect_address)
        add_row.addWidget(self.address, 1)
        add_row.addWidget(self.add_button)
        self.list.addLayout(add_row)
        self.message = QLabel()
        self.message.setObjectName("devicesMessage")
        self.message.setWordWrap(True)
        self.message.hide()
        self.list.addWidget(self.message)
        self.list.addStretch(1)
        self.login_row = LoginRow(login) if login else None
        if self.login_row:  # below the list, so that it is in sight however many devices there are
            box = QHBoxLayout()
            box.setContentsMargins(10, 0, 10, 10)
            box.addWidget(self.login_row)
            lay.addLayout(box)
        self._msg_timer = QTimer(self, singleShot=True)
        self._msg_timer.timeout.connect(self.message.hide)

        self._rows: dict[str, DeviceRow] = {}
        self._extras: list[QWidget] = []
        client.devicesChanged.connect(self.refresh)
        client.pairingsChanged.connect(self.refresh)
        client.connectedChanged.connect(self.refresh)
        client.statusChanged.connect(self.refresh)
        self.refresh()

    def pairing_pending(self, device_id: str) -> bool:
        return any(p.get("deviceId") == device_id for p in self.client.pairings)

    def refresh(self, *_: Any) -> None:
        devices = [d for d in self.client.devices if d.get("paired") or d.get("discovered") or d.get("connected")]
        ids = {d.get("id") for d in devices}
        rows: dict[str, DeviceRow] = {}
        for d in devices:
            did = d.get("id", "")
            row = self._rows.get(did)
            if row is None:
                # A provisional (BLE prefix) entry is replaced by the real id: keep its row.
                row = next(
                    (
                        r
                        for old, r in self._rows.items()
                        if r.device.get("provisional")
                        and old not in ids
                        and did.startswith(old)
                        and r not in rows.values()
                    ),
                    None,
                )
            if row is None:
                row = DeviceRow(self, d)
            row.update_device(d, self.pairing_pending(did))
            rows[did] = row
        for row in self._rows.values():
            if row not in rows.values():
                row.deleteLater()
        self._rows = rows

        while self.rows_box.count():
            self.rows_box.takeAt(0)
        for w in self._extras:
            w.deleteLater()
        self._extras = []
        paired = [rows[d["id"]] for d in devices if d.get("paired")]
        nearby = [rows[d["id"]] for d in devices if not d.get("paired")]
        if not self.client.connected:
            self._section("orbitd is not running")
        if paired:
            self._section("Paired devices")
            for r in paired:
                self.rows_box.addWidget(r)
        if nearby:
            self._section("Nearby")
            for r in nearby:
                self.rows_box.addWidget(r)
        ble = bluetooth_problem(self.client.status) if self.client.connected else None
        self.bluetooth.setVisible(ble is not None)
        if ble:
            self.bluetooth.setText(f"<b>{ble[0]}</b> - phones are found over Wi-Fi only. {ble[1]}")
            self.bluetooth.setToolTip(str(self.client.status.get("bleError") or ""))
        if self.client.connected and not devices:
            self._section("No devices found")
            hint = QLabel(
                "Open Orbit on your phone on the same Wi-Fi network"
                + ("" if ble else ", or with Bluetooth on,")
                + " and it will appear here. You can also add it by address."
            )
            hint.setProperty("role", "muted")
            hint.setWordWrap(True)
            self._extras.append(hint)
            self.rows_box.addWidget(hint)
        self.add_button.setEnabled(self.client.connected)

    def _section(self, text: str) -> None:
        lbl = QLabel(text)
        lbl.setProperty("role", "section")
        self._extras.append(lbl)
        self.rows_box.addWidget(lbl)

    def show_message(self, text: str, error: bool = False, detail: str = "") -> None:
        self.message.setProperty("role", "error" if error else "muted")
        self.message.style().unpolish(self.message)
        self.message.style().polish(self.message)
        self.message.setText(text)
        self.message.setToolTip(detail)
        self.message.show()
        self._msg_timer.start(MESSAGE_VISIBLE_MS)

    def connect_address(self) -> None:
        try:
            host, port = parse_host_port(self.address.text())
        except ValueError as exc:
            self.show_message(str(exc), error=True)
            return

        def done(result: Any, error: dict | None) -> None:
            self.add_button.setEnabled(self.client.connected)
            self.add_button.setText("Connect")
            if error:
                target = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
                self.show_message(
                    connect_failure(error, target), error=True, detail=str(error.get("message") or error.get("code"))
                )
            else:
                self.address.clear()
                self.show_message(f"Connected to {host}:{port}. Confirm the pairing code if asked.")

        self.add_button.setEnabled(False)
        self.add_button.setText("Connecting...")
        self.client.request("devices.connect", {"host": host, "port": port}, done)


class Panel(QWidget):
    """Frameless popover. Hides when it loses focus, like a menu-bar popover."""

    def __init__(self, client: DaemonClient, theme: Theme, popup: bool = True, login: LoginStart | None = None):
        flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
        flags |= Qt.WindowType.Tool if popup else Qt.WindowType.Window
        self.popup = popup
        self.last_auto_hide = 0.0
        super().__init__(None, flags)
        self.setObjectName("panel")
        self.setWindowTitle("Orbit")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, popup)
        self.client = client
        self.theme = theme
        self.login = login

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        frame = QFrame()
        frame.setObjectName("panelFrame")
        outer.addWidget(frame)
        lay = QVBoxLayout(frame)
        lay.setContentsMargins(0, 10, 0, 0)
        lay.setSpacing(4)

        header = QHBoxLayout()
        header.setContentsMargins(14, 0, 8, 4)
        self.back = QToolButton()
        self.back.setObjectName("backButton")
        self.back.setIcon(icons.icon("back", theme.text))
        self.back.setToolTip("Back")
        self.back.setAccessibleName("Back")
        self.back.clicked.connect(self.show_activities)
        self.logo = ArtView(22, 6)
        self.logo.set_pixmap(icons.icon("orbit", theme.accent).pixmap(QSize(44, 44)))
        titles = QVBoxLayout()
        titles.setSpacing(0)
        self.title = QLabel("Orbit")
        self.title.setProperty("role", "heading")
        self.status = ElidedLabel()
        self.status.setObjectName("panelStatus")
        self.status.setProperty("role", "time")
        titles.addWidget(self.title)
        titles.addWidget(self.status)
        self.sound = SoundButton(client, theme)
        self.sound.requested.connect(self._clear_message)
        self.sound.failed.connect(self._on_sound_failed)
        self.devices_button = QToolButton()
        self.devices_button.setObjectName("devicesButton")
        self.devices_button.setIcon(icons.icon("phone", theme.text))
        self.devices_button.setIconSize(QSize(18, 18))
        self.devices_button.setToolTip("Devices")
        self.devices_button.setAccessibleName("Devices")
        self.devices_button.clicked.connect(self.show_devices)
        header.addWidget(self.back)
        header.addWidget(self.logo)
        header.addSpacing(4)
        header.addLayout(titles, 1)
        header.addWidget(self.sound)
        header.addWidget(self.devices_button)
        lay.addLayout(header)
        self.update_notice = UpdateNotice(client)
        self._notice_box = QHBoxLayout()
        self._notice_box.setContentsMargins(10, 0, 10, 4)
        self._notice_box.addWidget(self.update_notice)
        lay.addLayout(self._notice_box)

        self.pages = QStackedWidget()
        self.activities_page = ActivitiesPage(client, theme)
        self.activities_page.openDevices.connect(self.show_devices)
        self.devices_page = DevicesPage(client, theme, login=login)
        self.pages.addWidget(self.activities_page)
        self.pages.addWidget(self.devices_page)
        lay.addWidget(self.pages, 1)

        self.setFixedWidth(PANEL_WIDTH)
        self.resize(PANEL_WIDTH, 480)
        self._ticker = QTimer(self)
        self._ticker.setInterval(TICK_MS)
        self._ticker.timeout.connect(lambda: self.activities_page.tick(now_ms()))

        self._failure: str | None = None
        self._problems = AudioProblems()
        self._message_timer = QTimer(self, singleShot=True)
        self._message_timer.timeout.connect(self._clear_message)
        if client.devices:
            self._problems.update(client.devices)
        client.devicesChanged.connect(self._on_devices)
        client.connectedChanged.connect(self._on_connection)

        for sig in (
            client.connectedChanged,
            client.responsiveChanged,
            client.devicesChanged,
            client.activitiesChanged,
            client.statusChanged,
        ):
            sig.connect(self._update_header)
        client.activitiesChanged.connect(self._fit_height)
        self.update_notice.resized.connect(self._fit_height)
        self.show_activities()
        self._update_header()

    # -- pages -----------------------------------------------------------------------------

    def show_activities(self) -> None:
        self.pages.setCurrentWidget(self.activities_page)
        self.back.hide()
        self.logo.show()
        self.devices_button.show()
        self.title.setText("Orbit")
        self._update_header()
        self._fit_height()

    def show_devices(self, focus_address: bool = False) -> None:
        self.pages.setCurrentWidget(self.devices_page)
        self.back.show()
        self.logo.hide()
        self.devices_button.hide()
        self.title.setText("Devices")
        if self.login:
            self.login.refresh()
        self._update_header()
        self._fit_height()
        if focus_address:
            self.devices_page.address.setFocus()

    def _on_sound_failed(self, text: str) -> None:
        self._message_timer.stop()
        self._failure = text
        self._update_header()

    def _on_connection(self, connected: bool) -> None:
        self._problems.reset()

    def _on_devices(self, devices: list) -> None:
        before = self._problems.news
        self._problems.update(devices)
        if self._problems.news != before:
            self._message_timer.stop()

    def _clear_message(self) -> None:
        self._message_timer.stop()
        self._failure = None
        self._problems.told()
        self._update_header()

    def _update_header(self, *_: Any) -> None:
        c = self.client
        activities = self.pages.currentWidget() is self.activities_page
        self.sound.refresh()
        self.sound.setVisible(activities and self.sound.view is not None)
        message = (self._problems.news or self._failure) if activities else None
        if message:
            text = message
            # The time counts from when it can be read: a problem often comes up while the panel is closed.
            if self.isVisible() and not self._message_timer.isActive():
                self._message_timer.start(MESSAGE_VISIBLE_MS)
        elif not c.connected:
            text = "orbitd not running - reconnecting"
        elif not c.responsive:
            text = "orbitd isn't responding"
        elif not activities:
            text = f"Connected to orbitd on {c.status.get('name')}" if c.status.get("name") else "Connected to orbitd"
        else:
            text = summary(c.devices)
        role = "error" if message else "time"
        if self.status.property("role") != role:
            self.status.setProperty("role", role)
            self.status.style().unpolish(self.status)
            self.status.style().polish(self.status)
        self.status.setFullText(text)

    def _fit_height(self, *_: Any) -> None:
        notice = 0 if self.update_notice.isHidden() else self._notice_box.sizeHint().height() + 4
        if self.pages.currentWidget() is self.activities_page and self.activities_page.cards:
            body = self.activities_page.body
            body.adjustSize()
            want = body.sizeHint().height() + 70 + notice
            self.resize(PANEL_WIDTH, max(160, min(want, PANEL_MAX_HEIGHT)))
            return
        elif self.pages.currentWidget() is self.devices_page:
            row = self.devices_page.login_row
            want = 460 + (row.sizeHint().height() + 10 if row else 0)
        else:
            want = 340
        self.resize(PANEL_WIDTH, max(300, min(want + notice, PANEL_MAX_HEIGHT)))

    # -- showing ---------------------------------------------------------------------------

    def show_at(self, pos: QPoint) -> None:
        self.move(pos)
        self.show()
        self.raise_()
        self.activateWindow()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._update_header()
        self.activities_page.tick(now_ms())
        self._ticker.start()

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        self._ticker.stop()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if (
            self.popup
            and event.type() == QEvent.Type.ActivationChange
            and self.isVisible()
            and not self.isActiveWindow()
        ):
            self.last_auto_hide = time.monotonic()
            self.hide()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Escape:
            self.hide()
        else:
            super().keyPressEvent(event)
