"""orbitd local-API client on the Qt event loop (QLocalSocket, no threads)."""

from __future__ import annotations

import base64
import json
import logging
import math
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QByteArray, QObject, QTimer, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtNetwork import QLocalSocket

from .model import ORBITD_CODES, ORBITD_DOWN, ORBITD_LOST, ORBITD_UNRESPONSIVE

log = logging.getLogger("orbit.applet.client")

Callback = Callable[[Any, dict | None], None]
"""Called with (result, None) on success or (None, {"code", "message"}) on failure."""

RECONNECT_MIN_MS = 500
RECONNECT_MAX_MS = 5000
# Requests that reach the phone wait longer than orbitd's own bound for them (activities.action
# answers within ~12 s); the rest are answered locally and fast.
REQUEST_TIMEOUTS_MS = {
    "activities.action": 20_000,
    "art.get": 20_000,
    "audio.start": 20_000,
    "audio.stop": 20_000,
    "devices.connect": 45_000,  # BLE connect + handshake
    "devices.disconnect": 20_000,
    "devices.forget": 20_000,
    "pairing.respond": 20_000,
    "update.install": 40_000,  # may look for the release first
}
QUICK_TIMEOUT_MS = 5_000
# After a timeout, a `status` ping tells a slow phone from an unresponsive orbitd.
PROBE_TIMEOUT_MS = 3_000
# `status` is polled this often: orbitd sends no event for Bluetooth changes, and a frozen orbitd
# keeps its socket open.
HEARTBEAT_MS = 5_000
ART_CACHE_SIZE = 64


class DaemonClient(QObject):
    connectedChanged = Signal(bool)
    responsiveChanged = Signal(bool)
    statusChanged = Signal(dict)
    devicesChanged = Signal(list)
    pairingsChanged = Signal(list)
    activitiesChanged = Signal(list)
    artLoaded = Signal(str)  # art key

    def __init__(self, socket_path: str, parent: QObject | None = None):
        super().__init__(parent)
        self.socket_path = str(socket_path)
        self.connected = False
        # False while connected to an orbitd that stopped answering (see HEARTBEAT_MS).
        self.responsive = True
        self.status: dict = {}
        self.devices: list[dict] = []
        self.pairings: list[dict] = []
        self.activities: list[dict] = []
        self._next_id = 1
        self._pending: dict[int, tuple[Callback | None, float, bool]] = {}  # callback, deadline, probe
        self.timeouts_ms = dict(REQUEST_TIMEOUTS_MS)
        self.quick_timeout_ms = QUICK_TIMEOUT_MS
        self.probe_timeout_ms = PROBE_TIMEOUT_MS
        self._buf = b""
        self._art: OrderedDict[str, QPixmap] = OrderedDict()
        self._art_requested: set[str] = set()
        self._backoff = RECONNECT_MIN_MS
        self._stopped = False
        self._last_rx = 0.0

        self._sock = QLocalSocket(self)
        self._sock.connected.connect(self._on_connected)
        self._sock.disconnected.connect(self._on_disconnected)
        self._sock.errorOccurred.connect(self._on_error)
        self._sock.readyRead.connect(self._on_ready_read)
        self._retry = QTimer(self, singleShot=True)
        self._retry.timeout.connect(self._connect)
        # One for all requests: a timer of its own for each would stay until the applet quits.
        self._deadline = QTimer(self, singleShot=True)
        self._deadline.timeout.connect(self._on_deadline)
        self._heartbeat = QTimer(self)
        self._heartbeat.setInterval(HEARTBEAT_MS)
        self._heartbeat.timeout.connect(self._ping)

    # -- lifecycle -------------------------------------------------------------------------

    def start(self) -> None:
        self._stopped = False
        self._connect()

    def stop(self) -> None:
        self._stopped = True
        self._retry.stop()
        self._sock.abort()
        self._set_disconnected()

    def _connect(self) -> None:
        if self._stopped or self._sock.state() != QLocalSocket.LocalSocketState.UnconnectedState:
            return
        log.debug("connecting to %s", self.socket_path)
        self._sock.connectToServer(self.socket_path)

    def _on_connected(self) -> None:
        log.info("connected to orbitd at %s", self.socket_path)
        self._backoff = RECONNECT_MIN_MS
        self._buf = b""
        self.connected = True
        self.responsive = True
        self._art_requested.clear()
        self.connectedChanged.emit(True)
        self.request("status", callback=self._on_status)
        self.request("subscribe")
        self._heartbeat.start()

    def _on_status(self, result: Any, error: dict | None) -> None:
        if isinstance(result, dict) and result != self.status:
            self.status = result
            self.statusChanged.emit(result)

    def refresh_status(self) -> None:
        """Without waiting for the next heartbeat."""
        if self.connected:
            self._ping()

    def _ping(self) -> None:
        sent = time.monotonic()

        def done(result: Any, error: dict | None) -> None:
            if error is None:
                self._on_status(result, None)
            elif error.get("code") == ORBITD_UNRESPONSIVE and self._last_rx < sent:
                self._set_responsive(False)

        self.request("status", callback=done, _probe=True)

    def _set_responsive(self, responsive: bool) -> None:
        if responsive != self.responsive:
            if not responsive:
                log.warning("orbitd isn't responding")
            self.responsive = responsive
            self.responsiveChanged.emit(responsive)

    def _on_error(self, err: QLocalSocket.LocalSocketError) -> None:
        if err != QLocalSocket.LocalSocketError.PeerClosedError:
            log.debug("socket error: %s (%s)", err, self._sock.errorString())
        # Emitted before the socket leaves ConnectingState, so look again once it has settled.
        QTimer.singleShot(0, self._check_unconnected)

    def _check_unconnected(self) -> None:
        if self._sock.state() == QLocalSocket.LocalSocketState.UnconnectedState:
            self._on_disconnected()

    def _on_disconnected(self) -> None:
        if self.connected and not self._stopped:
            log.warning("lost connection to orbitd")
        self._set_disconnected()
        if not self._stopped and not self._retry.isActive():
            self._retry.start(self._backoff)
            self._backoff = min(self._backoff * 2, RECONNECT_MAX_MS)

    def _set_disconnected(self) -> None:
        self._heartbeat.stop()
        pending, self._pending = self._pending, {}
        self._deadline.stop()
        for cb, _, _ in pending.values():
            if cb:
                cb(None, {"code": ORBITD_LOST, "message": "lost the connection to orbitd"})
        was = self.connected
        self.connected = False
        self.responsive = True
        if self.devices or self.pairings or self.activities:
            self.devices, self.pairings, self.activities = [], [], []
            self.devicesChanged.emit([])
            self.pairingsChanged.emit([])
            self.activitiesChanged.emit([])
        if was:
            self.connectedChanged.emit(False)

    # -- requests --------------------------------------------------------------------------

    def request(
        self, method: str, params: dict | None = None, callback: Callback | None = None, *, _probe: bool = False
    ) -> int | None:
        if not self.connected or not (self.responsive or _probe):
            # Not sent: a request queued behind a frozen orbitd would run whenever it wakes up.
            error = (
                {"code": ORBITD_DOWN, "message": "orbitd is not running"}
                if not self.connected
                else {"code": ORBITD_UNRESPONSIVE, "message": "orbitd isn't responding"}
            )
            if callback:
                QTimer.singleShot(0, lambda: callback(None, error))
            return None
        rid = self._next_id
        self._next_id += 1
        msg = {"id": rid, "method": method, "params": params or {}}
        timeout_ms = self.probe_timeout_ms if _probe else self.timeouts_ms.get(method, self.quick_timeout_ms)
        self._pending[rid] = (callback, time.monotonic() + timeout_ms / 1000, _probe)
        self._await_deadline()
        log.debug("-> %s", msg)
        self._sock.write(QByteArray(json.dumps(msg).encode() + b"\n"))
        self._sock.flush()
        return rid

    def _await_deadline(self) -> None:
        if self._pending:
            left = min(deadline for _, deadline, _ in self._pending.values()) - time.monotonic()
            self._deadline.start(max(0, math.ceil(left * 1000)))
        else:
            self._deadline.stop()

    def _on_deadline(self) -> None:
        now = time.monotonic()
        for rid in [rid for rid, (_, deadline, _) in self._pending.items() if deadline <= now]:
            self._on_timeout(rid)
        self._await_deadline()

    def _on_timeout(self, rid: int) -> None:
        entry = self._pending.pop(rid, None)
        if entry is None or entry[0] is None:
            return
        cb, _, probe = entry
        unresponsive = {"code": ORBITD_UNRESPONSIVE, "message": "orbitd isn't responding"}
        if probe:
            cb(None, unresponsive)
            return
        log.warning("request %s timed out; pinging orbitd", rid)
        self.request(
            "status",
            None,
            lambda r, e: cb(
                None, unresponsive if e else {"code": "timeout", "message": "no answer from the phone in time"}
            ),
            _probe=True,
        )

    def _on_ready_read(self) -> None:
        data = bytes(self._sock.readAll().data())
        if data:
            self._last_rx = time.monotonic()
            self._set_responsive(True)
        self._buf += data
        *lines, self._buf = self._buf.split(b"\n")
        for line in lines:
            if not line.strip():
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                log.warning("ignoring malformed line from orbitd: %r", line[:200])
                continue
            if isinstance(msg, dict):
                self._dispatch(msg)

    def _dispatch(self, msg: dict) -> None:
        if "event" in msg:
            self._on_event(msg["event"], msg.get("data") or {})
            return
        entry = self._pending.pop(msg.get("id"), None) if isinstance(msg.get("id"), int) else None
        if entry is None:
            return
        cb, _, _ = entry
        self._await_deadline()
        if cb is None:
            if "error" in msg:
                log.warning("request %s failed: %s", msg.get("id"), msg["error"])
            return
        if "error" in msg:
            err = msg["error"] if isinstance(msg["error"], dict) else {"code": "failed", "message": str(msg["error"])}
            cb(None, err)
        else:
            cb(msg.get("result"), None)

    def _on_event(self, event: str, data: dict) -> None:
        log.debug("<- event %s", event)
        if event == "devices.changed":
            self.devices = list(data.get("devices") or [])
            self.devicesChanged.emit(self.devices)
        elif event == "pairing.changed":
            self.pairings = list(data.get("pairings") or [])
            self.pairingsChanged.emit(self.pairings)
        elif event == "activities.changed":
            self.activities = list(data.get("activities") or [])
            self.activitiesChanged.emit(self.activities)

    # -- API helpers -----------------------------------------------------------------------

    def action(
        self, device: str, activity: str, action: str, value: Any = None, callback: Callback | None = None
    ) -> int | None:
        params: dict[str, Any] = {"device": device, "activity": activity, "action": action}
        if value is not None:
            params["value"] = value
        return self.request("activities.action", params, callback)

    def art(self, device: str, key: str | None) -> QPixmap | None:
        """Cached art pixmap, or None while it is being fetched (artLoaded fires when ready)."""
        if not key:
            return None
        pix = self._art.get(key)
        if pix is not None:
            self._art.move_to_end(key)
            return pix
        if key not in self._art_requested and self.connected:
            self._art_requested.add(key)
            self.request("art.get", {"device": device, "key": key}, lambda r, e, k=key: self._on_art(k, r, e))
        return None

    def _on_art(self, key: str, result: Any, error: dict | None) -> None:
        if error or not isinstance(result, dict):
            log.debug("art %s unavailable: %s", key, error)
            if error and error.get("code") in ("not_connected", "timeout", *ORBITD_CODES):
                self._art_requested.discard(key)
            return
        pix = QPixmap()
        try:
            ok = pix.loadFromData(base64.b64decode(result.get("data", "")))
        except ValueError:
            ok = False
        if not ok:
            log.warning("art %s is not a valid image", key)
            return
        self._art[key] = pix
        while len(self._art) > ART_CACHE_SIZE:
            evicted, _ = self._art.popitem(last=False)
            self._art_requested.discard(evicted)
        self.artLoaded.emit(key)
