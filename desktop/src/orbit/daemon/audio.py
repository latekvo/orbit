"""Plays the phone's sound on this computer (spec/PROTOCOL.md 5.4)."""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import logging
import sys
import threading
import time
from array import array
from collections.abc import Callable, Coroutine, Generator
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from .session import Session

log = logging.getLogger(__name__)

RATE = 48_000
FRAME = 4  # bytes: two 16-bit channels
MAX_CHUNK = RATE // 10 * FRAME


def _ms(ms: float) -> int:
    """``ms`` in frames."""
    return int(RATE * ms / 1000)


TARGET_MIN, TARGET_MAX = _ms(80), _ms(400)
TARGET_UP, TARGET_DOWN = _ms(40), _ms(10)
# The target goes down after this long with at least TARGET_UP to spare.
CALM = _ms(30_000)
EXCESS_MAX = _ms(200)
PACE_TOLERANCE = _ms(10)
PACE_LIMIT = 300  # a chunk of n frames changes by at most n / 300
AVERAGE_CHUNKS = 50
FADE = _ms(5)
DEVICE_PERIOD_MS = 10
# How long an output still plays what it pulled.
OUTPUT_TAIL = 0.05
# An output that asked for nothing for this long is opened again (its device or sound server went away).
OUTPUT_STALLED = 3.0

PROBLEMS = {
    "declined": "Declined on the phone",
    "no_answer": "Nobody answered on the phone",
    "cannot_ask": "Open Orbit on the phone and start it there",
    "moved": "It plays on another computer now",
    "failed": "The phone could not capture its sound",
}
NO_OUTPUT = "This computer has no sound output"

Pull = Callable[[int], bytes]


class Output(Protocol):
    def close(self) -> None: ...


def open_speaker(pull: Pull) -> Output:
    """Start the default output device, which calls ``pull(frames)`` on a thread of its own. Raises if there is none."""
    import miniaudio

    b = miniaudio.Backend
    # Without a list miniaudio falls back to a null device, and nobody learns that nothing is heard.
    backends = [b.COREAUDIO] if sys.platform == "darwin" else [b.PULSEAUDIO, b.ALSA, b.JACK]
    device = miniaudio.PlaybackDevice(
        miniaudio.SampleFormat.SIGNED16, 2, RATE, DEVICE_PERIOD_MS, backends=backends, app_name="Orbit"
    )

    def frames() -> Generator[bytes, int, None]:
        wanted = yield b""
        while True:
            wanted = yield pull(wanted)

    source = frames()
    next(source)
    try:
        device.start(source)
    except BaseException:
        device.close()
        raise
    return device


def _clip(v: float) -> int:
    return max(-32768, min(32767, round(v)))


def _resample(pcm: bytes, frames: int) -> bytes:
    """``pcm`` stretched or squeezed to ``frames`` (Catmull-Rom), in step with the chunks around it."""
    src = array("h", pcm)
    n = len(src) // 2
    out = array("h", bytes(frames * FRAME))
    for i in range(frames):
        at, frac = divmod(i * n, frames)
        t = frac / frames
        p0, p1, p2, p3 = (2 * min(max(k, 0), n - 1) for k in (at - 1, at, at + 1, at + 2))
        w0, w3 = t * (t * (2 - t) - 1), t * t * (t - 1)
        w1, w2 = t * t * (3 * t - 5) + 2, t * (t * (4 - 3 * t) + 1)
        for c in (0, 1):
            v = (w0 * src[p0 + c] + w1 * src[p1 + c] + w2 * src[p2 + c] + w3 * src[p3 + c]) / 2
            out[2 * i + c] = _clip(v)
    return out.tobytes()


def _crossfade(old: bytes, new: bytes) -> bytes:
    """From ``old`` to ``new`` (as long or shorter: the missing rest is silence) over the length of ``old``."""
    a, b = array("h", old), array("h", new.ljust(len(old), b"\0"))
    n = len(a) // 2
    return array("h", (_clip(x + (y - x) * (i // 2) / n) for i, (x, y) in enumerate(zip(a, b, strict=True)))).tobytes()


class PlayoutBuffer:
    """Turns chunks that arrive unevenly into an even stream, as late as the link needs and no later.

    Playing starts once ``target`` frames wait. Running dry raises the target, a calm stretch lowers
    it slowly. The phone's and this computer's clocks never run at quite the same speed, so chunks are
    stretched or squeezed by up to 0.3 % to keep the average on the target; what a burst leaves above
    EXCESS_MAX is skipped. ``push`` and ``pull`` run on different threads.
    """

    def __init__(self) -> None:
        self.target = TARGET_MIN
        self.dry = 0  # times it ran dry while sound was due
        self.skipped = 0  # frames
        self.pulled_at = time.monotonic()
        self._lock = threading.Lock()
        self._buf = bytearray()
        self._playing = False
        self._ending = False  # silence follows: running dry is expected
        self._average = 0.0
        self._last = bytes(FRAME)
        self._gap: int | None = None  # frames missed since it ran dry
        self._calm = 0
        self._spare = TARGET_MAX

    @property
    def depth(self) -> int:
        return len(self._buf) // FRAME

    def push(self, pcm: bytes) -> None:
        """Add a chunk; an empty one says that silence follows."""
        with self._lock:
            if not pcm:
                self._ending = True
                return
            if self._ending:
                self._ending = self._playing = False
            if self._gap is not None:
                # Enough for the same gap again, unless no target could have bridged it.
                room = TARGET_MAX - self.target
                self.target += self._gap if self._gap <= room else min(TARGET_UP, room)
                self._gap = None
            self._buf += self._paced(pcm)
            self._average += (self.depth - self._average) / AVERAGE_CHUNKS
            if self.depth > self.target + EXCESS_MAX:
                self._skip(self.depth - self.target)

    def _paced(self, pcm: bytes) -> bytes:
        error = self._average - self.target
        if not self._playing or abs(error) <= PACE_TOLERANCE:
            return pcm
        frames = len(pcm) // FRAME
        limit = frames // PACE_LIMIT
        change = max(-limit, min(limit, round(error / PACE_TOLERANCE)))
        return _resample(pcm, frames - change) if change else pcm

    def _skip(self, frames: int) -> None:
        rest = self._buf[frames * FRAME :]
        fade = FADE * FRAME
        self._buf = bytearray(_crossfade(bytes(self._buf[:fade]), bytes(rest[:fade]))) + rest[fade:]
        self._average = self.depth
        self.skipped += frames

    def end(self) -> None:
        """Fade out now; only silence follows."""
        with self._lock:
            self._buf = bytearray(_crossfade(bytes(self._buf[: FADE * FRAME]), b"")) if self._playing else bytearray()
            self._ending = True

    def pull(self, frames: int) -> bytes:
        """The next ``frames`` to play, silence where there is no sound."""
        with self._lock:
            self.pulled_at = time.monotonic()
            starting = not self._playing
            if starting:
                if not self._buf or (self.depth < self.target and not self._ending):
                    if self._gap is not None:
                        self._gap += frames
                    return bytes(frames * FRAME)
                self._playing = True
                self._average = self.depth
                self._calm, self._spare = 0, TARGET_MAX
            out = bytes(self._buf[: frames * FRAME])
            del self._buf[: frames * FRAME]
            if starting:
                head = out[: FADE * FRAME]
                out = _crossfade(bytes(len(head)), head) + out[len(head) :]
            missing = frames - len(out) // FRAME
            if missing:
                self._playing = False
                if not self._ending:
                    self.dry += 1
                    self._gap = missing
                last = out[-FRAME:] or self._last
                out += _crossfade(last * min(missing, FADE), b"")
                out = out.ljust(frames * FRAME, b"\0")
            else:
                self._calm += frames
                self._spare = min(self._spare, self.depth)
                if self._calm >= CALM:
                    if self._spare > TARGET_UP:
                        self.target = max(self.target - TARGET_DOWN, TARGET_MIN)
                    self._calm, self._spare = 0, TARGET_MAX
            self._last = out[-FRAME:]
            return out


class PhoneAudio:
    """The sound stream of one session. ``json`` is the device's ``audio`` in spec/LOCAL_API.md."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.state = "off"
        self.problem: str | None = None
        self.silent_app: str | None = None
        self.buffer = PlayoutBuffer()
        self._sending = False  # the phone says `on`; ``state`` follows once the output is open
        self._silent_app: str | None = None
        self._output: Output | None = None
        self._switching = asyncio.Lock()
        # Our audio_stops whose `off` is still to come: what the phone sent before it is out of date.
        self._stops = 0

    def json(self) -> dict[str, Any]:
        return {"state": self.state, "problem": self.problem, "silentApp": self.silent_app}

    async def start(self) -> None:
        if self.state == "off" and not self._sending:
            self._set("asking")
            await self.session.send({"t": "audio_start"})

    async def stop(self) -> None:
        if self.state != "off" or self._sending:
            await self._stop()

    async def _stop(self, problem: str | None = None, **fields: str) -> None:
        self._stops += 1
        self._end(problem)
        await self.session.send({"t": "audio_stop", **fields})

    def close(self) -> None:
        """The session ended."""
        self._end()

    def _end(self, problem: str | None = None) -> None:
        if self._sending:
            self._sending = False
            self._spawn(self._switch())
        self._set("off", problem)

    def on_state(self, msg: dict[str, Any]) -> None:
        state = msg.get("state")
        if self._stops:
            self._stops -= state == "off"
        elif state == "off":
            reason = msg.get("reason")
            self._end(PROBLEMS.get(str(reason), PROBLEMS["failed"]) if reason is not None else None)
        elif state == "asking":
            self._end()
            self._set("asking")
        elif state == "on":
            app = msg.get("silentApp")
            self._silent_app = app if app and isinstance(app, str) else None
            if not self._sending:
                self._sending = True
                self.buffer = PlayoutBuffer()
                self._spawn(self._switch())
            elif self.state == "on":
                self._set("on", silent_app=self._silent_app)

    def on_chunk(self, msg: dict[str, Any]) -> None:
        if not self._sending:
            return
        try:
            pcm = base64.b64decode(msg.get("data", ""), validate=True)
        except (binascii.Error, TypeError, ValueError):
            return
        if len(pcm) > MAX_CHUNK or len(pcm) % FRAME:
            return
        self.buffer.push(pcm)
        if self._output is not None and time.monotonic() - self.buffer.pulled_at > OUTPUT_STALLED:
            log.warning("the sound output stopped asking for sound; opening it again")
            self.buffer.pulled_at = time.monotonic()
            self._spawn(self._switch(reopen=True))

    def _set(self, state: str, problem: str | None = None, silent_app: str | None = None) -> None:
        if (state, problem, silent_app) == (self.state, self.problem, self.silent_app):
            return
        was, self.state = self.state, state
        self.problem, self.silent_app = problem, silent_app
        name = self.session.peer.name
        if state == "on" and was != "on":
            log.info("playing the sound of %s", name)
        elif was == "on" and state != "on":
            b = self.buffer
            delay = b.target * 1000 // RATE
            log.info("stopped playing the sound of %s: buffer %d ms, ran dry %dx", name, delay, b.dry)
        if problem:
            log.info("no sound from %s: %s", name, problem)
        self.session.daemon.changed("devices")

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        tasks = self.session.daemon.audio_tasks
        task = asyncio.ensure_future(coro)
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def _switch(self, reopen: bool = False) -> None:
        """Open or close the output as the phone sends or not. Both can block for long, so they run on a thread."""
        async with self._switching:
            if self._output is not None and (reopen or not self._sending):
                output, self._output = self._output, None
                if not self._sending:
                    self.buffer.end()  # closing in the middle of a sound clicks
                    await asyncio.sleep(OUTPUT_TAIL)
                await asyncio.to_thread(output.close)
            if self._output is None and self._sending:
                try:
                    self._output = await asyncio.to_thread(
                        self.session.daemon.open_audio, lambda n: self.buffer.pull(n)
                    )
                except Exception as e:  # miniaudio's own errors, or its library does not load
                    log.warning("cannot open a sound output: %s", e)
                    if self._sending:
                        with contextlib.suppress(ConnectionError, OSError):
                            await self._stop(NO_OUTPUT, reason="no_output")
            if self._sending:
                self._set("on", silent_app=self._silent_app)
