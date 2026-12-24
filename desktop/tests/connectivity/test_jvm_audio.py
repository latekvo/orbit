"""The phone's sound (spec 5.4): Kotlin ResponderSession -> FaultProxy -> real orbitd, whose outputs are files."""

import array
import asyncio
import math
import random
import time

import pytest

from orbit.client import ApiError
from orbit.daemon.audio import RATE

from .harness import log, pair

HZ = 440
PEAK = 0.25 * 32767
SLOPE = PEAK * 2 * math.pi * HZ / RATE  # the steepest step between two samples of the tone


class Heard:
    """What the ``n``th output that was opened played, in 10 ms windows."""

    def __init__(self, path, n=0):
        self.pcm = array.array("h", (path / f"{n}.pcm").read_bytes())[::2]
        n = RATE // 100
        self.loud = [any(self.pcm[i : i + n]) for i in range(0, len(self.pcm) - n, n)]

    @property
    def seconds(self):
        return sum(self.loud) / 100

    @property
    def gaps(self):
        """Silences between the first and the last sound."""
        inner = "".join("x" if w else " " for w in self.loud).strip()
        return len(inner.split()) - 1

    @property
    def steepest(self):
        return max(abs(b - a) for a, b in zip(self.pcm, self.pcm[1:], strict=False))

    @property
    def hz(self):
        ups = [i for i in range(1, len(self.pcm)) if self.pcm[i - 1] < 0 <= self.pcm[i]][:-1]  # the last may be a fade
        return (len(ups) - 1) * RATE / (ups[-1] - ups[0])

    def __str__(self):
        steep = self.steepest / SLOPE
        return f"{self.seconds:.2f} s of sound, {self.gaps} gaps, {self.hz:.1f} Hz, steepest step {steep:.2f}x"


@pytest.fixture
async def streaming(rig, workdir):
    path = workdir / "heard"
    path.mkdir()

    async def make():
        phone, proxy, laptop = await rig(phone_opts={"audio": True}, laptop_kwargs={"speaker": str(path)})
        dev = await pair(laptop, phone, proxy.port)
        await laptop.call("audio.start", {"id": dev})
        await phone.wait_event("audio_start")
        return phone, proxy, laptop, dev, path

    return make


async def audio_is(laptop, state, since=0.0, **fields):
    want = {"state": state, "problem": None, "silentApp": None, **fields}

    def seen(data):
        return any(d["audio"] == want for d in data["devices"])

    return await laptop.wait_event("devices.changed", seen, 10, since)


async def tone(phone, ms, **fields):
    since = time.monotonic()
    await phone.cmd("audio_tone", ms=ms, hz=HZ, **fields)
    await phone.wait_event("audio_tone_done", ms / 1000 + 10, since)


async def test_start_play_stop(streaming):
    phone, _, laptop, dev, path = await streaming()
    await phone.cmd("audio_state", state="asking")
    await audio_is(laptop, "asking")
    await phone.cmd("audio_state", state="on")
    await audio_is(laptop, "on")
    await tone(phone, 3000)
    await phone.cmd("audio_silence")
    await asyncio.sleep(0.3)
    heard = Heard(path)
    log("clean link:", heard)
    assert heard.seconds == pytest.approx(3, abs=0.03) and heard.gaps == 0
    assert heard.hz == pytest.approx(HZ, rel=0.001) and heard.steepest < 1.3 * SLOPE

    await phone.cmd("audio_state", state="on", silentApp="Spotify")
    await audio_is(laptop, "on", silentApp="Spotify")
    await laptop.call("audio.stop", {"id": dev})
    assert (await phone.wait_event("audio_stop"))["reason"] is None
    await phone.cmd("audio_state", state="off")
    await laptop.call("audio.start", {"id": dev})
    t0 = time.monotonic()
    await phone.cmd("audio_state", state="off", reason="declined")
    await audio_is(laptop, "off", t0, problem="Declined on the phone")


async def test_bad_wifi_costs_delay_not_sound(streaming):
    phone, proxy, laptop, _, path = await streaming()
    await phone.cmd("audio_state", state="on")
    await audio_is(laptop, "on")
    rng = random.Random(5)

    async def jam():
        while True:
            await asyncio.sleep(rng.uniform(0.2, 0.6))
            proxy.down.set(mode="pause")
            await asyncio.sleep(rng.uniform(0.05, 0.25))
            proxy.down.set(mode="pass")

    jamming = asyncio.ensure_future(jam())
    await tone(phone, 15_000)
    jamming.cancel()
    proxy.down.set(mode="pass")
    await phone.cmd("audio_silence")
    await asyncio.sleep(0.6)
    heard = Heard(path)
    log("stalls of 50-250 ms, 2 a second:", heard)
    assert heard.gaps <= 5, "the delay grows until it covers the stalls"
    assert heard.seconds > 14.5 and heard.steepest < 1.5 * SLOPE


async def test_the_stream_survives_a_dropped_connection(streaming):
    phone, proxy, laptop, _, path = await streaming()
    await phone.cmd("audio_state", state="on")
    await audio_is(laptop, "on")
    await tone(phone, 1000)
    t0 = time.monotonic()
    proxy.rst_all()
    await phone.wait_event("audio_ready", 10, t0)
    await phone.cmd("audio_state", state="on")
    await audio_is(laptop, "on", t0)
    await tone(phone, 1000)
    await phone.cmd("audio_silence")
    await asyncio.sleep(0.3)
    for heard in Heard(path, 0), Heard(path, 1):
        log("before and after the drop:", heard)
        assert heard.seconds == pytest.approx(1, abs=0.15) and heard.gaps == 0
        assert heard.steepest < 1.5 * SLOPE  # cut off, but faded


async def test_sound_does_not_hold_up_actions(streaming):
    phone, _, laptop, dev, _ = await streaming()
    await phone.cmd("art_burst", count=1, bytes=2000)
    await laptop.wait_activities(lambda a: bool(a), 10)
    await phone.cmd("audio_state", state="on")
    await audio_is(laptop, "on")
    playing = asyncio.ensure_future(tone(phone, 3000))
    await asyncio.sleep(1)
    times = []
    for _ in range(10):
        dt, res = await laptop.timed_call(
            "activities.action", {"device": dev, "activity": "media:burst", "action": "media.pause"}
        )
        assert res == {"ok": True}
        times.append(dt)
    await playing
    log(f"actions while playing: {max(times) * 1000:.0f} ms at most")
    assert max(times) < 0.3


async def test_a_phone_that_does_not_offer_it(rig):
    phone, proxy, laptop = await rig()
    dev = await pair(laptop, phone, proxy.port)
    assert laptop.device(dev)["audio"] is None
    with pytest.raises(ApiError, match="update it"):
        await laptop.call("audio.start", {"id": dev})
