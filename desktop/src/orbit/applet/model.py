"""Qt-free helpers: socket location, time extrapolation and formatting."""

from __future__ import annotations

import copy
import math
import os
import sys
import time
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal


def now_ms() -> float:
    return time.time() * 1000


def default_socket_path(env: Mapping[str, str] | None = None, platform: str | None = None) -> Path:
    """Socket location per LOCAL_API.md."""
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    if env.get("ORBIT_SOCKET"):
        return Path(env["ORBIT_SOCKET"])
    home = Path(env.get("HOME") or Path.home())
    if platform == "darwin":
        return home / "Library" / "Application Support" / "orbit" / "orbitd.sock"
    if env.get("XDG_RUNTIME_DIR"):
        return Path(env["XDG_RUNTIME_DIR"]) / "orbit" / "orbitd.sock"
    return home / ".local" / "state" / "orbit" / "orbitd.sock"


def media_position_ms(media: Mapping[str, Any], now: float) -> float:
    """Current playback position, extrapolated while playing and clamped to the duration."""
    pos = float(media.get("positionMs") or 0)
    if media.get("state") == "playing":
        at = media.get("positionAtMs")
        if at is not None:
            pos += (now - float(at)) * float(media.get("rate", 1.0) or 0)
    duration = media.get("durationMs")
    if duration:
        pos = min(pos, float(duration))
    return max(pos, 0.0)


def chrono_value_ms(chrono: Mapping[str, Any], now: float) -> float:
    """Signed clock value: elapsed for count-up, remaining for count-down."""
    if not chrono.get("running", True):
        return float(chrono.get("valueMs") or 0)
    base = float(chrono.get("baseMs") or 0)
    return base - now if chrono.get("countDown") else now - base


def format_clock(ms: float) -> str:
    """M:SS or H:MM:SS, with a leading '-' for negative values (an overrun count-down)."""
    if not abs(ms) < CLOCK_MAX_MS:
        return "--:--"
    sign = "-" if ms < 0 else ""
    total = int(abs(ms) // 1000)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{sign}{h}:{m:02d}:{s:02d}" if h else f"{sign}{m}:{s:02d}"


CLOCK_MAX_MS = 10_000 * 3600 * 1000  # past this a clock value is garbage, not time


def format_sas(sas: str) -> str:
    return f"{sas[:3]} {sas[3:]}" if len(sas) == 6 else sas


def parse_host_port(text: str) -> tuple[str, int]:
    """Parse 'host:port' or '[v6]:port'. Raises ValueError with a user-facing message."""
    text = text.strip()
    if text.startswith("["):
        host, sep, port = text[1:].partition("]:")
    else:
        host, sep, port = text.rpartition(":")
    if not sep or not host or not port:
        raise ValueError("Enter an address like 192.168.1.20:47820")
    if not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError(f"Invalid port: {port}")
    return host, int(port)


def device_state(device: Mapping[str, Any]) -> str:
    """ "connected", "reconnecting" or "offline"; daemons without `state` only know connected."""
    state = device.get("state")
    if state in ("connected", "reconnecting", "offline"):
        return state
    return "connected" if device.get("connected") else "offline"


def device_status_text(device: Mapping[str, Any]) -> str:
    transport = {"lan": "Wi-Fi", "ble": "Bluetooth"}
    state = device_state(device)
    if state == "connected":
        via = transport.get(device.get("transport") or "", device.get("transport") or "")
        return f"Connected via {via}" if via else "Connected"
    if state == "reconnecting":
        return "Reconnecting..."
    seen = [transport.get(t, t) for t in device.get("discovered") or []]
    if seen:
        return "Nearby (" + ", ".join(seen) + ")"
    return "Offline"


def devices_summary(devices: list[Mapping[str, Any]]) -> str:
    """One line for the panel header and tray tooltip, e.g. "Pixel 8 connected · Tab reconnecting..."."""
    paired = [d for d in devices if d.get("paired")]
    parts = []
    for state, suffix in (("connected", "connected"), ("reconnecting", "reconnecting...")):
        names = [d.get("name") or "Phone" for d in paired if device_state(d) == state]
        if names:
            parts.append(f"{', '.join(names)} {suffix}")
    if parts:
        return " · ".join(parts)
    if len(paired) == 1:
        return f"{paired[0].get('name') or 'Phone'} offline"
    return "No phone connected"


AudioState = Literal["off", "asking", "on"]


def device_audio(device: Mapping[str, Any]) -> dict | None:
    """The device's `audio`, or None while its sound cannot be streamed here (or orbitd predates it)."""
    audio = _fields(device.get("audio"), texts=("state", "problem", "silentApp"))
    return audio if audio.get("state") in ("off", "asking", "on") else None


@dataclass(frozen=True)
class AudioPhone:
    """A phone whose sound can be streamed here."""

    id: str
    name: str
    state: AudioState


@dataclass(frozen=True)
class AudioButton:
    """The panel's sound button. With one phone a click toggles it, with more it opens their menu."""

    state: AudioState | None  # None: disabled, `tip` says why
    tip: str
    phones: tuple[AudioPhone, ...] = ()


def audio_button(devices: list[Mapping[str, Any]], starting: Collection[str] = ()) -> AudioButton | None:
    """None hides the button. `starting` are the ids whose audio.start is still unanswered."""
    connected = [d for d in devices if d.get("paired") and device_state(d) == "connected"]
    if not connected:
        return None
    phones = []
    for d in connected:
        if audio := device_audio(d):
            state = "asking" if audio["state"] == "off" and d.get("id") in starting else audio["state"]
            phones.append(AudioPhone(d.get("id", ""), d.get("name") or "Phone", state))
    if not phones:
        outdated = [d for d in connected if d.get("transport") != "ble"]
        if outdated:
            return AudioButton(None, f"Update Orbit on {outdated[0].get('name') or 'Phone'} to play its sound here")
        return AudioButton(None, "Phone sound needs Wi-Fi")
    if len(phones) > 1:
        states = {p.state for p in phones}
        state = next(s for s in ("asking", "on", "off") if s in states)
        return AudioButton(state, "Choose which phone's sound to play here", tuple(phones))
    [phone] = phones
    tip = {
        "off": f"Play {phone.name}'s sound here",
        "asking": "Cancel",
        "on": f"Stop playing {phone.name}'s sound",
    }[phone.state]
    return AudioButton(phone.state, tip, (phone,))


def summary(devices: list[Mapping[str, Any]]) -> str:
    """One line for the panel header and tray tooltip: the phone sound played here, else who is connected."""
    streams = [(d.get("name") or "Phone", a) for d in devices if (a := device_audio(d))]
    if asking := [name for name, a in streams if a["state"] == "asking"]:
        return f"Allow it on {', '.join(asking)}..."
    playing = [(name, a) for name, a in streams if a["state"] == "on"]
    if silent := next((a["silentApp"] for _, a in playing if a.get("silentApp")), None):
        return f"{silent} blocks capturing its sound"
    if playing:
        whose = " and ".join(f"{name}'s" for name, _ in playing)
        return f"Playing {whose} sound"
    return devices_summary(devices)


class AudioProblems:
    """Picks the `audio.problem` to tell the user: one that came up while this client was connected,
    once, for as long as it is still true."""

    def __init__(self) -> None:
        self._known: dict[str, str | None] | None = None
        self._news: tuple[str, str] | None = None

    @property
    def news(self) -> str | None:
        return self._news[1] if self._news else None

    def told(self) -> None:
        self._news = None

    def reset(self) -> None:
        """The next update starts over: what it lists is old."""
        self._known = self._news = None

    def update(self, devices: list[Mapping[str, Any]]) -> None:
        known, self._known = self._known, {}
        for d in devices:
            did, audio = d.get("id", ""), device_audio(d)
            before = (known or {}).get(did)
            # Without `audio` nothing is known, and the next session may still report the same problem.
            self._known[did] = problem = audio.get("problem") if audio else before
            if known is not None and problem and problem != before:
                self._news = (did, problem)
        if self._news and self._known.get(self._news[0]) != self._news[1]:
            self._news = None


# Error codes the client reports itself, next to orbitd's own (LOCAL_API.md).
ORBITD_DOWN = "orbitd_down"  # not connected: the request was never sent
ORBITD_LOST = "orbitd_lost"  # the connection dropped while the request was in flight
ORBITD_UNRESPONSIVE = "orbitd_unresponsive"
ORBITD_CODES = (ORBITD_DOWN, ORBITD_LOST, ORBITD_UNRESPONSIVE)


def action_failure(error: Mapping[str, Any] | None, result: Any, phone: str, label: str) -> tuple[str, bool]:
    """What to tell the user about a failed activities.action, and whether it is a gentle notice
    (the phone may still get it) rather than an error."""
    if not error:
        reason = result.get("error") if isinstance(result, Mapping) else None
        return f"{label}: {reason or 'failed'}", False
    code, message = error.get("code"), str(error.get("message") or "")
    if "may have been applied" in message:
        return "Connection dropped - the action may have gone through", True
    if code == "not_connected":
        if message == "reconnecting":
            return f"Reconnecting to {phone}...", True
        return f"{phone} is offline", False
    if code == "timeout":
        return f"{phone} didn't respond - the action may have gone through", True
    if code == "not_paired":
        return f"{phone} isn't paired", False
    if code == ORBITD_LOST:
        return "orbitd stopped - the action may have gone through", True
    if code in ORBITD_CODES:
        return message, False
    return f"{label}: {message or code or 'failed'}", False


def connect_failure(error: Mapping[str, Any], target: str) -> str:
    """A devices.connect error as a sentence about `target` (a device name or host:port)."""
    code, message = error.get("code"), str(error.get("message") or "")
    if code in ORBITD_CODES:
        return message
    if code == "timeout":
        return f"{target} didn't answer in time"
    if code == "not_connected":
        return f"{target} isn't nearby"
    if code == "not_found":
        return f"{target} is no longer listed"
    if " is device " in message:
        return f"A different device answered for {target}"
    if "newer address" in message:
        return f"{target} moved to a new address - try again"
    if "pair_request" in message:
        return f"The connection to {target} dropped before pairing started"
    if message.startswith("handshake"):
        return f"{target} answered, but the secure connection failed"
    return f"{target} isn't reachable"


def audio_failure(error: Mapping[str, Any], phone: str, start: bool) -> str:
    """A failed audio.start or audio.stop as a sentence."""
    code = error.get("code")
    if code in ORBITD_CODES:
        return str(error.get("message") or "")
    if code in ("not_connected", "not_found"):
        return f"{phone} is offline"
    if code == "not_paired":
        return f"{phone} isn't paired"
    if code == "timeout":
        return f"{phone} didn't respond"
    return f"Couldn't {'play' if start else 'stop'} {phone}'s sound"


def bluetooth_problem(status: Mapping[str, Any], platform: str | None = None) -> tuple[str, str] | None:
    """(headline, advice) when orbitd reports Bluetooth "unavailable", from its raw `bleError`."""
    if status.get("ble") != "unavailable":
        return None
    platform = sys.platform if platform is None else platform
    error = str(status.get("bleError") or "").lower()
    if any(k in error for k in ("denied", "authoriz", "restricted", "permission", "authenticat")):
        where = (
            "System Settings > Privacy & Security > Bluetooth"
            if platform == "darwin"
            else "the system's Bluetooth (BlueZ / D-Bus) policy"
        )
        return "Orbit isn't allowed to use Bluetooth", f"Allow the app that runs orbitd in {where}."
    if any(k in error for k in ("turned off", "powered", "notready", "not ready")):
        return "Bluetooth is turned off", "Turn it on to reach your phone when it isn't on the same Wi-Fi."
    if any(k in error for k in ("adapter", "unsupported", "central")):
        return "No Bluetooth adapter found", "This computer reaches phones over Wi-Fi only."
    if any(k in error for k in ("errno 2", "no such file", "serviceunknown", "org.bluez", "dbus")):
        return "The Bluetooth service isn't running", "Start BlueZ (bluetooth.service) to use Bluetooth."
    if "reset" in error or "trying to reconnect" in error:
        return "Bluetooth is restarting", "Orbit uses it again as soon as it is back."
    return "Bluetooth isn't available", "Orbit keeps retrying and reaches phones over Wi-Fi meanwhile."


@dataclass(frozen=True)
class UpdateView:
    """The panel's notice about a new version of Orbit."""

    title: str
    detail: str = ""
    action: str = "Update"
    busy: bool = False
    reason: str = ""


def update_view(status: Mapping[str, Any], connected: bool) -> UpdateView | None:
    update = _fields(status.get("update"), texts=("version", "state", "error"))
    version, state = update.get("version"), update.get("state")
    if not version or not state:
        return None
    if state in ("downloading", "installing", "restarting"):
        # Shown while orbitd restarts, too.
        return UpdateView(f"Updating to Orbit {version}", f"{state.capitalize()}...", busy=True)
    if not connected:
        return None
    if state == "failed":
        still = f"Orbit {status.get('version')} still runs"
        return UpdateView(f"Update to {version} failed", still, "Try again", reason=update.get("error", ""))
    return UpdateView(f"Orbit {version} is available") if state == "available" else None


def login_status(state: str, step: str | None, error: str | None) -> tuple[str, str]:
    """The "Start at login" row's status line and its role."""
    if step:
        return f"{step}...", "muted"
    if error:
        return error, "error"
    texts = {
        "on": "On",
        "off": "Off",
        "blocked": "Off in System Settings > Login Items",
        "unsupported": "Needs systemd",
    }
    return texts.get(state, "Checking..."), "muted"


INT32_MAX = 2**31 - 1  # Qt's int range: slider and progress bar values


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return float(v)


def _text(v: Any) -> str:
    if isinstance(v, str):
        return v
    return str(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else ""


def _fields(raw: Any, nums: tuple[str, ...] = (), bools: tuple[str, ...] = (), texts: tuple[str, ...] = ()) -> dict:
    """The listed keys of `raw` that have the right type; the rest are dropped so .get() defaults apply."""
    raw = raw if isinstance(raw, Mapping) else {}
    out: dict[str, Any] = {}
    for k in nums:
        if (v := _num(raw.get(k))) is not None:
            out[k] = v
    for k in bools:
        if isinstance(raw.get(k), bool):
            out[k] = raw[k]
    for k in texts:
        if isinstance(raw.get(k), str):
            out[k] = raw[k]
    return out


def sanitize_activity(raw: Mapping[str, Any]) -> dict:
    """A copy of a DeviceActivity with every field the UI reads in the type it expects. A phone app
    controls most of these values, and one odd field must not take the panel down."""
    a = copy.deepcopy(dict(raw))
    for k in ("device", "id", "kind", "title", "subtitle", "text", "iconKey", "artKey", "color"):
        a[k] = _text(raw.get(k))
    a["app"] = {k: _text(v) for k, v in _fields(raw.get("app"), texts=("id", "name")).items()}
    a["stale"] = raw.get("stale") is True
    specs = {
        "media": (("positionMs", "positionAtMs", "durationMs", "rate"), ("seekable",), ("state",)),
        "chrono": (("baseMs", "valueMs"), ("running", "countDown"), ()),
        "progress": (("value", "max"), ("indeterminate",), ()),
    }
    for k, (nums, bools, texts) in specs.items():
        if isinstance(raw.get(k), Mapping):
            a[k] = _fields(raw[k], nums, bools, texts)
        else:
            a.pop(k, None)
    if a.get("chrono", {}).get("running", True) and "baseMs" not in a.get("chrono", {"baseMs": 0}):
        del a["chrono"]  # a running clock without a base has nothing to count from
    actions = []
    for x in raw.get("actions") if isinstance(raw.get("actions"), list) else []:
        if not isinstance(x, Mapping) or not isinstance(x.get("id"), str) or not x["id"]:
            continue
        action = {"id": x["id"], **_fields(x, bools=("active", "overflow"), texts=("label", "icon"))}
        if isinstance(x.get("input"), Mapping):
            action["input"] = _fields(x["input"], texts=("kind", "label"))
        actions.append(action)
    a["actions"] = actions
    return a


def activity_key(activity: Mapping[str, Any]) -> tuple[str, str]:
    return (str(activity.get("device", "")), str(activity.get("id", "")))
