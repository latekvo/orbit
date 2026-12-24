"""The phone's sound on this computer (spec/PROTOCOL.md 5.4): the playout buffer, and orbitd with the fake phone."""

import asyncio
import math
import random
import threading
import time
from array import array

import pytest
from daemon_helpers import RawPhone, pin_in, until

from orbit.client import ApiError
from orbit.daemon import audio
from orbit.daemon.audio import EXCESS_MAX, RATE, TARGET_MIN, TARGET_UP, PlayoutBuffer
from orbit.fakephone.sound import tone
from orbit.proto import KeyPair

CHUNK, PERIOD = 960, 480  # frames: 20 ms from the phone, 10 ms to the device
HZ, PEAK = 440, 0.1 * 32767
TONE = tone(HZ, 0.1)
# The steepest step between two samples of the tone; a click is far steeper.
SLOPE = PEAK * 2 * math.pi * HZ / RATE


def ms(frames):
    return frames * 1000 / RATE


class Link:
    """A phone that sends the tone and a device that plays it, in simulated time. ``delay(i)`` holds back chunk i."""

    def __init__(self, delay=lambda i: 0.0, ppm=0.0):
        self.buf = PlayoutBuffer()
        self.delay, self.ppm = delay, ppm
        self.out = array("h")
        self.depths = []
        self.sent = self.pulls = 0
        self.now = self.arrival = 0.0

    def run(self, seconds, sending=True):
        end = self.now + seconds
        first = self.sent
        start = self.now
        while self.now < end - 1e-9:
            while sending:
                due = start + (self.sent - first) * CHUNK / RATE / (1 + self.ppm * 1e-6)
                arrives = max(self.arrival, due + self.delay(self.sent))  # TCP keeps the order
                if arrives > self.now:
                    break
                self.arrival = arrives
                at = self.sent * CHUNK % RATE * 4
                self.buf.push(TONE[at : at + CHUNK * 4])
                self.sent += 1
            self.out.frombytes(self.buf.pull(PERIOD))
            self.depths.append(self.buf.depth)
            self.pulls += 1
            self.now = self.pulls * PERIOD / RATE
        return self

    def steepest(self):
        left = self.out[::2]
        return max(abs(b - a) for a, b in zip(left, left[1:], strict=False))

    def latency(self, seconds=2):
        """Mean ms waiting in the buffer over the last seconds."""
        last = self.depths[-int(seconds * RATE / PERIOD) :]
        return ms(sum(last) / len(last))


def sounding(pcm):
    left = pcm[::2]
    return sum(1 for i in range(0, len(left), PERIOD) if any(left[i : i + PERIOD]))


def test_uneven_arrival_plays_evenly():
    rng = random.Random(1)
    link = Link(delay=lambda i: rng.uniform(0, 0.05)).run(20)
    assert link.buf.dry == link.buf.skipped == 0
    assert link.steepest() < 1.2 * SLOPE
    assert max(link.out) == pytest.approx(PEAK, rel=0.02)
    assert sounding(link.out) >= 20 * 100 - ms(TARGET_MIN) / 10 - 6


@pytest.mark.parametrize("ppm", [-500, 500])
def test_clock_drift_neither_runs_dry_nor_adds_delay(ppm):
    # Left alone, this drift moves the buffer by 90 ms in three minutes.
    link = Link(ppm=ppm).run(180)
    assert link.buf.dry == link.buf.skipped == 0
    assert abs(link.latency() - ms(TARGET_MIN)) < 25
    assert link.steepest() < 1.2 * SLOPE


def test_a_stall_runs_dry_once_and_makes_room_for_the_next():
    link = Link(delay=lambda i: 0.2 if i in (100, 300) else 0.0).run(4)
    assert link.buf.dry == 1 and 200 <= ms(link.buf.target) <= 220
    link.run(6)
    assert link.buf.dry == 1
    assert link.steepest() < 1.2 * SLOPE


def test_a_long_outage_does_not_leave_the_sound_late():
    link = Link(delay=lambda i: 2.0 if i == 100 else 0.0).run(3)
    link.run(5)
    assert link.buf.skipped > RATE  # most of the two seconds
    assert link.buf.target == TARGET_MIN + TARGET_UP  # no delay worth having bridges two seconds
    assert max(link.depths[-300:]) <= link.buf.target + EXCESS_MAX
    assert link.steepest() < 1.5 * SLOPE  # skipping blends, it does not click


def test_delay_shrinks_again_once_the_link_is_calm():
    link = Link(delay=lambda i: 0.3 if i in (100, 200, 300, 400) else 0.0).run(10)
    raised = link.buf.target
    assert raised >= TARGET_MIN + 3 * TARGET_UP
    link.run(125)
    assert link.buf.target <= raised - 3 * audio.TARGET_DOWN
    assert link.buf.target >= TARGET_MIN


def test_announced_silence_is_not_a_slow_link():
    link = Link().run(1)
    for _ in range(5):
        link.buf.push(b"")
        link.run(0.5, sending=False)
        assert link.buf.depth == 0
        link.run(1)
    assert link.buf.dry == 0 and link.buf.target == TARGET_MIN
    assert link.steepest() < 1.5 * SLOPE


def test_a_sound_shorter_than_the_buffer_is_still_played():
    link = Link()
    link.buf.push(TONE[: CHUNK * 4])
    link.run(0.2, sending=False)
    assert sounding(link.out) == 0
    link.buf.push(b"")
    link.run(0.2, sending=False)
    assert sounding(link.out) >= 2


def test_ending_fades_out():
    link = Link().run(1)
    link.buf.end()
    link.run(0.1, sending=False)
    assert link.steepest() < 1.5 * SLOPE
    assert not any(link.out[-RATE // 10 :])
    never_started = PlayoutBuffer()
    never_started.push(TONE[: CHUNK * 4])
    never_started.end()
    assert not any(never_started.pull(PERIOD))


def test_resampling_keeps_the_waveform():
    exact = [PEAK * math.sin(2 * math.pi * 5000 * i / RATE) for i in range(CHUNK)]
    pcm = array("h", (round(v) for v in exact for _ in (0, 1))).tobytes()
    for frames in (CHUNK - 3, CHUNK + 3):
        got = array("h", audio._resample(pcm, frames))[::2]
        want = [PEAK * math.sin(2 * math.pi * 5000 * i * CHUNK / frames / RATE) for i in range(frames)]
        assert len(got) == frames
        # Past the second to last sample the next chunk would be needed.
        assert max(abs(g - w) for g, w in zip(got[2:-2], want[2:-2], strict=True)) < 0.03 * PEAK


class Speaker:
    """Stands in for the output device: pulls in real time on the event loop and keeps what it played."""

    def __init__(self):
        self.played = array("h")
        self.opened = self.closed = 0
        self.fail = None
        self.deaf = False  # a device that went away: asks for nothing
        self.loop = asyncio.get_running_loop()

    def __call__(self, pull):
        if self.fail:
            raise self.fail
        self.opened += 1
        running = True

        async def play():
            t0, n = self.loop.time(), 0
            while running:
                if not self.deaf:
                    self.played.frombytes(pull(PERIOD))
                n += 1
                await asyncio.sleep(t0 + n * PERIOD / RATE - self.loop.time())

        asyncio.run_coroutine_threadsafe(play(), self.loop)
        speaker = self

        class Opened:
            def close(self):
                nonlocal running
                running = False
                speaker.closed += 1

        return Opened()

    def hz(self, since):
        """The pitch of what was played from sample ``since`` on (0 for silence)."""
        left = self.played[since * 2 :: 2]
        ups = [i for i in range(1, len(left)) if left[i - 1] < 0 <= left[i]]
        return (len(ups) - 1) * RATE / (ups[-1] - ups[0]) if len(ups) > 2 else 0

    async def hears(self, hz, seconds=0.5):
        """Whether the next ``seconds`` are a tone of ``hz``."""
        since = len(self.played) // 2
        await asyncio.sleep(seconds)
        return abs(self.hz(since) - hz) <= hz * 0.01


@pytest.fixture
async def rig(make_daemon, make_phone, api_for):
    async def make(audio="allow", **kw):
        phone = await make_phone(auto_accept=True, audio=audio)
        speaker = Speaker()
        daemon = await make_daemon(open_audio=speaker, **kw)
        api = await api_for(daemon)
        await api.call("devices.connect", {"host": "127.0.0.1", "port": phone.port})
        (pairing,) = await until(lambda: api.call("pairing.list"))
        await api.call("pairing.respond", {"session": pairing["session"], "accept": True})
        await until(lambda: daemon.devices[phone.device_id].activities)
        return phone, daemon, api, speaker

    return make


async def sound(api):
    (device,) = await api.call("devices.list")
    return device["audio"]


def off(problem=None):
    return {"state": "off", "problem": problem, "silentApp": None}


ON = {"state": "on", "problem": None, "silentApp": None}


async def test_start_plays_the_phone_and_stop_closes_the_output(rig):
    phone, _, api, speaker = await rig()
    assert await sound(api) == off()
    assert await api.call("audio.start", {"id": phone.device_id}) is True
    await until(lambda: _eventually(api, ON))
    await asyncio.sleep(0.3)
    assert await speaker.hears(HZ)

    assert await api.call("audio.stop", {"id": phone.device_id}) is True
    assert await sound(api) == off()
    await until(lambda: speaker.closed == 1)
    assert phone.sound.session is None
    assert await api.call("audio.stop", {"id": phone.device_id}) is True  # nothing to stop


async def test_the_sound_follows_the_music(rig):
    phone, _, api, speaker = await rig()
    await api.call("audio.start", {"id": phone.device_id})
    await until(lambda: speaker.opened)
    phone.media.act("media.pause", None)
    await asyncio.sleep(0.4)
    assert await speaker.hears(0)
    phone.media.act("media.play", None)
    await asyncio.sleep(0.3)
    assert await speaker.hears(HZ)


async def test_the_phone_can_start_and_stop_it_too(rig):
    phone, _, api, speaker = await rig()
    phone.sound.start(phone.sessions[0])
    await until(lambda: _eventually(api, ON))
    phone.sound.stop()
    await until(lambda: speaker.closed)
    assert await sound(api) == off()


async def test_stopping_while_the_output_opens_closes_it(rig):
    phone, daemon, api, speaker = await rig()
    opening = threading.Event()

    def slow(pull):
        opening.wait(5)
        return speaker(pull)

    daemon.open_audio = slow
    phone.sound.start(phone.sessions[0])
    await phone.wait_event("audio", predicate=lambda e: e["state"] == "on")
    await asyncio.sleep(0.1)
    assert await sound(api) == off()
    await api.call("audio.stop", {"id": phone.device_id})
    opening.set()
    await until(lambda: speaker.closed == 1)
    assert await sound(api) == off() and phone.sound.session is None


async def test_asking_can_be_cancelled(rig):
    phone, _, api, speaker = await rig(audio="ignore")
    await api.call("audio.start", {"id": phone.device_id})
    await phone.wait_event("audio", predicate=lambda e: e["state"] == "asking")
    assert (await sound(api))["state"] == "asking"
    await api.call("audio.stop", {"id": phone.device_id})
    await phone.wait_event("audio", predicate=lambda e: e["state"] == "off")
    await asyncio.sleep(0.1)
    assert await sound(api) == off() and not speaker.opened


async def test_a_refusal_is_explained_until_the_next_start(rig):
    phone, _, api, speaker = await rig(audio="decline")
    await api.call("audio.start", {"id": phone.device_id})
    await until(lambda: phone.history[-1][0] == "audio")
    await asyncio.sleep(0.1)
    assert await sound(api) == off("Declined on the phone")
    phone.sound.answer = "ignore"
    await api.call("audio.start", {"id": phone.device_id})
    assert await sound(api) == {"state": "asking", "problem": None, "silentApp": None}
    assert not speaker.opened


async def test_restarting_ignores_what_the_phone_sent_before_the_stop(rig, monkeypatch):
    phone, daemon, _, _ = await rig()
    session = daemon.devices[phone.device_id].session
    stream = session.audio
    monkeypatch.setattr(session, "send", lambda msg: asyncio.sleep(0))  # the answers below are the phone's
    await stream.start()
    await stream.stop()
    await stream.start()
    stream.on_state({"t": "audio_state", "state": "on"})  # crossed our stop
    assert stream.state == "asking"
    stream.on_state({"t": "audio_state", "state": "off"})  # answers our stop
    assert stream.state == "asking"
    stream.on_state({"t": "audio_state", "state": "on"})
    await until(lambda: stream.state == "on")


async def test_without_an_output_the_phone_is_told(rig):
    phone, _, api, speaker = await rig()
    speaker.fail = OSError("no device")
    await api.call("audio.start", {"id": phone.device_id})
    states = []
    async with asyncio.timeout(5):
        while not states or states[-1]["state"] == "asking":
            states.append(await sound(api))
    assert states[-1] == off(audio.NO_OUTPUT)  # never "on"
    await phone.wait_event("audio", predicate=lambda e: e["state"] == "off")
    assert phone.sound.session is None


async def test_an_output_that_went_away_is_opened_again(rig, monkeypatch):
    monkeypatch.setattr(audio, "OUTPUT_STALLED", 0.3)
    phone, _, api, speaker = await rig()
    await api.call("audio.start", {"id": phone.device_id})
    await until(lambda: speaker.opened)
    speaker.deaf = True
    await until(lambda: speaker.opened == 2)
    speaker.deaf = False
    assert speaker.closed == 1
    await asyncio.sleep(0.3)
    assert await speaker.hears(HZ)


async def test_a_dropped_link_resumes_without_asking(rig):
    phone, daemon, api, speaker = await rig()
    await api.call("audio.start", {"id": phone.device_id})
    await until(lambda: speaker.opened)
    phone.sound.answer = "decline"  # a second question would end it
    first = daemon.devices[phone.device_id].session
    first._dead("test: link dropped")
    await until(lambda: speaker.closed == 1)
    await until(lambda: speaker.opened == 2)
    assert daemon.devices[phone.device_id].session is not first
    await until(lambda: _eventually(api, ON))
    await asyncio.sleep(0.3)
    assert await speaker.hears(HZ)


async def test_stopping_orbitd_closes_the_output(rig):
    phone, daemon, api, speaker = await rig()
    await api.call("audio.start", {"id": phone.device_id})
    await until(lambda: speaker.opened)
    await daemon.stop()
    assert speaker.closed == 1


async def test_phones_without_the_feature_say_so(rig):
    phone, _, api, _ = await rig(audio=None)
    assert await sound(api) is None
    with pytest.raises(ApiError, match="update it") as e:
        await api.call("audio.start", {"id": phone.device_id})
    assert e.value.code == "failed"
    assert await api.call("audio.stop", {"id": phone.device_id}) is True


async def test_offline_phone(rig):
    phone, daemon, api, _ = await rig()
    await phone.stop()
    await until(lambda: daemon.devices[phone.device_id].session is None)
    with pytest.raises(ApiError) as e:
        await api.call("audio.start", {"id": phone.device_id})
    assert e.value.code == "not_connected"


async def test_odd_messages_from_a_phone_are_harmless(make_daemon, api_for, short_tmp):
    identity = KeyPair.generate()
    states = asyncio.Queue()

    async def script(ch):
        await ch.recv()
        await ch.send({"t": "ready", "paired": True, "now": int(time.time() * 1000), "audio": True})
        await ch.send({"t": "snapshot", "now": int(time.time() * 1000), "activities": []})
        while True:
            await ch.send(await states.get())

    async with RawPhone(script, identity) as phone:
        pin_in(short_tmp / "daemon", identity, address=f"127.0.0.1:{phone.port}")
        speaker = Speaker()
        api = await api_for(await make_daemon(open_audio=speaker))
        await until(lambda: sound(api))
        for msg in (
            {"t": "audio", "data": "AAAA"},  # not on
            {"t": "audio_state"},
            {"t": "audio_state", "state": "paused"},
            {"t": "audio_state", "state": "off", "reason": "quota"},
        ):
            states.put_nowait(msg)
        await until(lambda: _eventually(api, off(audio.PROBLEMS["failed"])))
        states.put_nowait({"t": "audio_state", "state": "on", "silentApp": "Spotify"})
        for data in (None, 5, "%", "AAA=", "A" * 40_000):  # not base64, half a frame, over 100 ms
            states.put_nowait({"t": "audio", "data": data})
        await until(lambda: _eventually(api, {**ON, "silentApp": "Spotify"}))
        states.put_nowait({"t": "audio_state", "state": "on"})
        await until(lambda: _eventually(api, ON))
        await asyncio.sleep(0.2)
        assert not any(speaker.played)


async def _eventually(api, expected):
    return await sound(api) == expected
