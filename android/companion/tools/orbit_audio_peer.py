"""The computer's end of phone audio (spec 5.4) for testing the Android companion: records what the phone sends.

Run from the repo's desktop/ directory so `orbit.proto` is importable:

    cd desktop && uv run --with numpy python ../android/companion/tools/orbit_audio_peer.py \
        --tcp 127.0.0.1:47820 --seconds 20 --at 0 '{"t":"audio_start"}' --at 15 '{"t":"audio_stop"}' --wav out.wav

Prints one JSON line per message and, for every second of sound, its loudest frequency and level.
`glitches` counts samples that break the sine of the sample producer: dropped or repeated sound.
Pairing, identity and pins work as in orbit_initiator.py. Leaves without `bye`, like a computer that lost its network.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import sys
import time
import wave
from pathlib import Path

import numpy as np
from orbit_initiator import State, log

from orbit.proto import FrameStream, ProtocolError, initiate

RATE = 48_000


def db(x: float) -> float | None:
    return round(20 * float(np.log10(x / 32768)), 1) if x > 0 else None


def measure(pcm: bytes) -> dict:
    left = np.frombuffer(pcm, "<i2").reshape(-1, 2)[:, 0].astype(float)
    peak = float(np.abs(left).max(initial=0))
    if peak == 0:
        return {"seconds": round(len(left) / RATE, 2), "hz": None, "peak_db": None}
    n = 8 * len(left)
    spectrum = np.abs(np.fft.rfft(left * np.hanning(len(left)), n))
    hz = float(spectrum.argmax() * RATE / n)
    # A sine satisfies x[i-1] + x[i+1] = 2 cos(w) x[i]; what is left over is rounding, or a break.
    left_over = np.abs(left[:-2] + left[2:] - 2 * np.cos(2 * np.pi * round(hz) / RATE) * left[1:-1])
    return {
        "seconds": round(len(left) / RATE, 2),
        "hz": round(hz, 1),
        "peak_db": db(peak),
        "rms_db": db(float(np.sqrt((left**2).mean()))),
        "glitches": int((left_over > 8).sum()),
    }


async def main(args) -> int:
    state = State(Path(args.state).expanduser())
    host, port = args.tcp.rsplit(":", 1)
    reader, writer = await asyncio.open_connection(host, int(port), limit=2**16)
    ch = await initiate(FrameStream(reader, writer), state.identity, args.name, "macos")
    log("handshake", peer=ch.peer.id, name=ch.peer.name, sas=ch.sas)
    paired = state.pinned(ch.peer)
    ready = {"t": "ready", "paired": paired, "now": int(time.time() * 1000)}
    await ch.send(ready if args.no_audio else ready | {"audio": True})

    pcm = bytearray()
    second = bytearray()
    stats = {"chunks": 0, "empty": 0, "biggest": 0, "longest_gap_ms": 0}
    last_chunk: float | None = None
    start: float | None = None

    async def script() -> None:
        for at, raw in sorted(((float(at), raw) for at, raw in args.at), key=lambda x: x[0]):
            await asyncio.sleep(max(0, start + at - time.time()))
            log("send", at=at, msg=json.loads(raw))
            await ch.send(json.loads(raw))

    async def keep_alive() -> None:
        req = 0
        while True:
            await asyncio.sleep(10)
            req += 1
            await ch.send({"t": "ping", "req": req})

    tasks = [asyncio.ensure_future(keep_alive())]
    deadline = time.time() + 120
    try:
        while True:
            if start is not None and args.stall and time.time() - start >= args.stall[0]:
                log("stall", seconds=args.stall[1])
                await asyncio.sleep(args.stall[1])
                args.stall = None
                log("stall_over", unread=len(reader._buffer))
            msg = await asyncio.wait_for(ch.recv(), max(0.0, deadline - time.time()))
            t = msg["t"]
            if t == "audio":
                data = base64.b64decode(msg["data"])
                now = time.time()
                if data:
                    stats["chunks"] += 1
                    stats["biggest"] = max(stats["biggest"], len(data))
                    if last_chunk is not None:
                        stats["longest_gap_ms"] = max(stats["longest_gap_ms"], round((now - last_chunk) * 1000))
                    last_chunk = now
                    pcm += data
                    second += data
                    if len(second) >= RATE * 4:
                        log("sound", at=round(now - start, 1), **measure(bytes(second)))
                        second.clear()
                else:
                    stats["empty"] += 1
                    last_chunk = None
                    log("silence_follows", at=round(now - start, 2), after_chunks=stats["chunks"])
                continue
            if t == "ping":
                await ch.send({"t": "pong", "req": msg.get("req")})
                continue
            if t == "pong":
                continue
            if t == "art":
                msg["data"] = f"{len(msg['data'])} chars"
            if start is not None:
                msg["at"] = round(time.time() - start, 2)
            log("recv", **msg)
            if t == "ready" and not (msg["paired"] and paired):
                await ch.send({"t": "pair_request"})
                await ch.send({"t": "pair_decision", "accepted": True})
                log("pairing", sas=ch.sas)
            elif t == "snapshot":
                state.pin(ch.peer)
                start = time.time()
                deadline = start + args.seconds
                tasks.append(asyncio.ensure_future(script()))
            elif t == "unpair":
                state.unpin(ch.peer.id)
                break
    except asyncio.TimeoutError:
        pass
    except (ProtocolError, asyncio.IncompleteReadError, ConnectionError) as e:
        log("closed", error=str(e) or type(e).__name__, at=round(time.time() - (start or time.time()), 2))
    for task in tasks:
        task.cancel()
    if args.wav:
        with wave.open(args.wav, "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(pcm)
    log("summary", **stats, **measure(bytes(pcm)))
    writer.transport.abort()
    return 0


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--tcp", required=True, help="HOST:PORT")
    p.add_argument("--state", default="~/.orbit-test-initiator")
    p.add_argument("--name", default="Test Mac")
    p.add_argument("--seconds", type=float, default=30, help="how long to stay, from the snapshot on")
    p.add_argument("--at", nargs=2, action="append", default=[], metavar=("SECONDS", "JSON"), help="send a message; repeatable")
    p.add_argument("--stall", nargs=2, type=float, metavar=("AT", "SECONDS"), help="stop reading for a while")
    p.add_argument("--no-audio", action="store_true", help="do not offer audio")
    p.add_argument("--wav", help="write the received sound here")
    sys.exit(asyncio.run(main(p.parse_args())))