"""The fake phone's sound: a tone while its media activity plays, streamed to one laptop (spec/PROTOCOL.md 5.4)."""

from __future__ import annotations

import asyncio
import math
from array import array
from typing import TYPE_CHECKING, Any

from ..proto.crypto import b64e

if TYPE_CHECKING:
    from .phone import FakePhone, Session

RATE = 48_000
CHUNK = RATE // 50 * 4  # bytes in 20 ms of 16-bit stereo
KEEP_FOR = 30.0  # seconds a stream outlives its session


def tone(hz: int = 440, level: float = 0.1) -> bytes:
    """One second of a stereo sine; repeats seamlessly."""
    peak = level * 32767
    return array("h", (round(peak * math.sin(2 * math.pi * hz * (i // 2) / RATE)) for i in range(2 * RATE))).tobytes()


class Sound:
    """``answer`` is what the phone's user does when a laptop asks: "allow", "decline" or "ignore"."""

    def __init__(self, phone: FakePhone, answer: str) -> None:
        self.phone = phone
        self.answer = answer
        self.pcm = tone()
        self.peer: str | None = None  # the laptop that has the stream
        self.session: Session | None = None  # its session, while there is one
        self._lost_at = 0.0
        self._task: asyncio.Task[None] | None = None

    def _state(self, session: Session, state: str, **fields: Any) -> None:
        session.send({"t": "audio_state", "state": state, **fields})
        self.phone.log.info("sound for %r: %s", session.peer.name, " ".join([state, *fields.values()]))
        self.phone._emit("audio", {"session": session.id, "peer": session.peer.id, "state": state, **fields})

    def requested(self, session: Session) -> None:
        if session is self.session:
            self._state(session, "on")
        elif self.answer == "allow":
            self.start(session)
        elif self.answer == "decline":
            self._state(session, "off", reason="declined")
        else:
            self._state(session, "asking")

    def start(self, session: Session) -> None:
        if self.session is not None and self.session is not session:
            self.stop("moved")
        self.peer = session.peer.id
        self._stream_to(session)

    def stop(self, reason: str | None = None) -> None:
        """Ends the stream from the phone's side."""
        session = self.session
        self.peer = self.session = None
        if self._task:
            self._task.cancel()
        if session is not None:
            self._state(session, "off", **({"reason": reason} if reason else {}))

    def stopped_by(self, session: Session) -> None:
        if session is self.session:
            self.stop()
        else:
            self._state(session, "off")

    def session_paired(self, session: Session) -> None:
        if session.audio and session.peer.id == self.peer:
            if self.session is not None or asyncio.get_running_loop().time() - self._lost_at < KEEP_FOR:
                self._stream_to(session)
            else:
                self.peer = None

    def session_closed(self, session: Session) -> None:
        if session is self.session:
            self.session = None
            self._lost_at = asyncio.get_running_loop().time()
            if self._task:
                self._task.cancel()

    def _stream_to(self, session: Session) -> None:
        self.session = session
        if self._task:
            self._task.cancel()
        self._state(session, "on")
        self._task = asyncio.create_task(self._stream(session))

    async def _stream(self, session: Session) -> None:
        loop = asyncio.get_running_loop()
        start, n, quiet = loop.time(), 0, False
        while True:
            if self.phone.media.state == "playing":
                at = n * CHUNK % len(self.pcm)
                session.send({"t": "audio", "data": b64e(self.pcm[at : at + CHUNK])})
                quiet = False
            elif not quiet:
                session.send({"t": "audio", "data": ""})
                quiet = True
            n += 1
            await asyncio.sleep(start + n * CHUNK / 4 / RATE - loop.time())
