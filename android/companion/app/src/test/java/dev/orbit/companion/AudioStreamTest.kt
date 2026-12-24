package dev.orbit.companion

import dev.orbit.protocol.AudioLink
import dev.orbit.protocol.AudioReason
import dev.orbit.protocol.AudioState
import dev.orbit.protocol.Pcm
import dev.orbit.protocol.Peer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.FutureTask

class AudioStreamTest {
    /** One session; [got] is what its computer was sent, chunks as their first byte or "silence". */
    private class Link(id: String) : AudioLink {
        override val peer = Peer(id, "$id's name", "linux", ByteArray(65))
        val got = mutableListOf<String>()
        override fun sendAudioState(state: AudioState, reason: String?, silentApp: String?) {
            got += listOfNotNull(state.name.lowercase(), reason, silentApp).joinToString(" ")
        }
        override fun sendAudio(pcm: ByteArray) { got += if (pcm.isEmpty()) "silence" else "${pcm[0]}" }
        fun take() = got.toList().also { got.clear() }
    }

    private class Timer(val at: Long, val task: FutureTask<Unit>)

    private var now = 0L
    private val timers = mutableListOf<Timer>()
    private var canAsk = true
    private var playing: String? = null
    private var view = AudioView()
    private val did = mutableListOf<String>()

    private val platform = object : AudioPlatform {
        override fun ask(computer: String): Boolean = canAsk.also { did += "ask $computer" }
        override fun stopAsking() { did += "stopAsking" }
        override fun startCapture(id: Int) { did += "capture $id" }
        override fun stopCapture() { did += "stopCapture" }
        override fun mute() { did += "mute" }
        override fun unmute(byUser: Boolean) { did += if (byUser) "unmute" else "pause and unmute" }
        override fun changed(view: AudioView) { this@AudioStreamTest.view = view }
        override fun log(event: String) {}
    }

    private val stream = AudioStream(
        platform,
        after = { ms, block -> FutureTask<Unit>(block, null).also { timers += Timer(now + ms, it) } },
        elapsed = { now },
        playingApp = { playing },
    )

    private fun did() = did.toList().also { did.clear() }

    private fun pass(ms: Long) {
        now += ms
        timers.filter { it.at <= now }.forEach { it.task.run() }
        timers.removeAll { it.at <= now }
    }

    private fun chunk(value: Int) = ByteArray(Pcm.CHUNK_BYTES) { value.toByte() }

    /** A session of [id] that streams, with its messages and the platform calls so far forgotten. */
    private fun streaming(id: String = "a"): Link {
        val link = Link(id)
        stream.opened(link)
        stream.requested(link)
        stream.granted()
        stream.started(1)
        assertEquals(listOf("asking", "on"), link.take())
        assertEquals(listOf("ask $id's name", "capture 1", "stopAsking", "mute"), did())
        return link
    }

    @Test
    fun aComputerAsksStreamsAndStops() {
        val a = streaming()
        assertEquals(AudioView(streaming = "a", computer = "a's name", connected = true), view)
        stream.captured(1, chunk(7))
        stream.captured(2, chunk(8)) // another capture
        stream.stopRequested(a, null)
        stream.captured(1, chunk(9))
        assertEquals(listOf("7", "off"), a.take())
        assertEquals(listOf("stopCapture", "unmute"), did())
        assertFalse(stream.isCurrent(1))
        assertEquals(AudioView(), view)
    }

    @Test
    fun everyRequestIsAnswered() {
        val a = Link("a")
        stream.opened(a)
        stream.stopRequested(a, null)
        assertEquals(listOf("off"), a.take())
        stream.requested(a)
        stream.requested(a)
        assertEquals(listOf("asking", "asking"), a.take())
        assertEquals(listOf("ask a's name"), did())
        stream.granted()
        stream.requested(a) // the capture has not started yet
        assertEquals(listOf("asking"), a.take())
        stream.started(1)
        stream.requested(a)
        assertEquals(listOf("on", "on"), a.take())
        stream.stopRequested(a, null)
        stream.stopRequested(a, AudioReason.NO_OUTPUT)
        assertEquals(listOf("off", "off"), a.take())
    }

    @Test
    fun refusedUnansweredOrUnaskable() {
        val a = Link("a")
        stream.opened(a)
        stream.requested(a)
        stream.refused()
        assertEquals(listOf("asking", "off declined"), a.take())
        stream.requested(a)
        pass(59_999)
        assertEquals("a's name", stream.asking())
        pass(1)
        assertEquals(listOf("asking", "off no_answer"), a.take())
        assertEquals(listOf("ask a's name", "stopAsking", "ask a's name", "stopAsking"), did())
        stream.granted() // too late
        assertEquals(emptyList<String>(), did())
        canAsk = false
        stream.requested(a)
        assertEquals(listOf("off cannot_ask"), a.take())
        assertNull(stream.asking())
    }

    @Test
    fun stoppingWhileAskingTakesTheQuestionDown() {
        val a = Link("a")
        stream.opened(a)
        stream.requested(a)
        stream.stopRequested(a, null)
        assertEquals(listOf("asking", "off"), a.take())
        assertEquals(listOf("ask a's name", "stopAsking"), did())
        pass(60_000)
        assertEquals(emptyList<String>(), a.take())
    }

    @Test
    fun stoppingBeforeTheCaptureStartsLeavesThePhonesSoundAlone() {
        val a = Link("a")
        stream.opened(a)
        stream.requested(a)
        stream.granted()
        stream.stopRequested(a, null)
        stream.started(1)
        assertEquals(listOf("asking", "off"), a.take())
        assertEquals(listOf("ask a's name", "capture 1", "stopAsking", "stopCapture"), did())
    }

    @Test
    fun aStartOnThePhoneIsAnnouncedOnlyOnceItPlays() {
        val a = Link("a")
        stream.startOn("a") // not connected
        stream.opened(a)
        stream.startOn("a")
        stream.refused()
        assertEquals(emptyList<String>(), a.take())
        stream.startOn("a")
        stream.granted()
        stream.started(1)
        assertEquals(listOf("on"), a.take())
        stream.stop("here")
        assertEquals(listOf("off"), a.take())
    }

    @Test
    fun aStartOnThePhoneReplacesTheComputersQuestion() {
        val a = Link("a")
        stream.opened(a)
        stream.requested(a)
        stream.startOn("a")
        assertEquals(listOf("ask a's name", "stopAsking", "ask a's name"), did())
        stream.refused()
        assertEquals(listOf("asking", "asking", "off declined"), a.take())
    }

    @Test
    fun aDroppedSessionResumesWithoutAQuestion() {
        val a = streaming()
        stream.closed(a)
        assertEquals(AudioView(streaming = "a", computer = "a's name", connected = false), view)
        stream.captured(1, chunk(1))
        pass(29_999)
        val b = Link("b")
        stream.opened(b) // someone else
        val again = Link("a")
        stream.opened(again)
        stream.captured(1, chunk(2))
        pass(60_000)
        stream.captured(1, chunk(3))
        assertEquals(listOf("on", "2", "3"), again.take())
        assertEquals(emptyList<String>(), a.take() + b.take() + did())
        assertTrue(view.connected)
    }

    @Test
    fun aComputerThatStaysAwayPausesThePhone() {
        val a = streaming()
        stream.closed(a)
        pass(30_000)
        assertEquals(listOf("stopCapture", "pause and unmute"), did())
        assertEquals(AudioView(ended = "a" to AudioView.GONE), view)
        val again = Link("a")
        stream.opened(again)
        assertEquals(emptyList<String>(), again.take())
    }

    @Test
    fun theStreamFollowsTheNewestOfTwoSessionsAndFallsBackToTheOther() {
        val old = streaming()
        val new = Link("a")
        stream.opened(new)
        stream.captured(1, chunk(1))
        stream.closed(old) // noticed late
        stream.captured(1, chunk(2))
        assertEquals(listOf("on", "1", "2"), new.take())
        val newest = Link("a")
        stream.opened(newest)
        stream.closed(newest)
        stream.captured(1, chunk(3))
        assertEquals(listOf("on", "3"), new.take())
        pass(30_000)
        assertTrue(stream.isCurrent(1))
    }

    @Test
    fun aDropWhileAskingKeepsTheQuestionAndASessionlessGrantWaits() {
        val a = Link("a")
        stream.opened(a)
        stream.requested(a)
        stream.closed(a)
        val again = Link("a")
        stream.opened(again)
        assertEquals(listOf("asking"), again.take())
        stream.closed(again)
        stream.granted()
        stream.started(1)
        pass(29_999)
        val back = Link("a")
        stream.opened(back)
        assertEquals(listOf("on"), back.take())
    }

    @Test
    fun aSecondComputersRequestMovesTheStreamOnceGranted() {
        val a = streaming()
        val b = Link("b")
        stream.opened(b)
        stream.requested(b)
        stream.captured(1, chunk(1))
        assertEquals(listOf("1"), a.take())
        stream.granted()
        stream.captured(1, chunk(2))
        assertEquals(listOf("off moved"), a.take())
        assertEquals(listOf("asking", "on", "2"), b.take())
        assertEquals("the capture goes on, muted", listOf("ask b's name", "stopAsking"), did())
        assertEquals(AudioView(streaming = "b", computer = "b's name", connected = true), view)
        // On the phone no question is needed.
        stream.startOn("a")
        assertEquals(listOf("off moved"), b.take())
        assertEquals(listOf("on"), a.take())
        assertEquals(emptyList<String>(), did())
    }

    @Test
    fun aRefusedMoveLeavesTheStream() {
        val a = streaming()
        val b = Link("b")
        stream.opened(b)
        stream.requested(b)
        stream.refused()
        stream.captured(1, chunk(1))
        assertEquals(listOf("asking", "off declined"), b.take())
        assertEquals(listOf("1"), a.take())
    }

    @Test
    fun theNewestQuestionReplacesAnotherComputers() {
        val a = Link("a")
        val b = Link("b")
        stream.opened(a)
        stream.opened(b)
        stream.requested(a)
        stream.requested(b)
        assertEquals(listOf("asking", "off moved"), a.take())
        stream.granted()
        stream.started(1)
        assertEquals(listOf("asking", "on"), b.take())
        assertEquals(emptyList<String>(), a.take())
    }

    @Test
    fun anAppThatForbidsCaptureIsNamedUntilSoundArrives() {
        val a = streaming()
        playing = "Player"
        repeat(251) { stream.captured(1, chunk(0)); now += Pcm.CHUNK_MS }
        assertEquals(List(25) { "0" } + "silence" + "on Player", a.take())
        assertEquals("Player", view.silentApp)
        // A session that resumes is told, and told about the silence.
        stream.closed(a)
        val again = Link("a")
        stream.opened(again)
        repeat(30) { stream.captured(1, chunk(0)) }
        assertEquals(listOf("on Player") + List(25) { "0" } + "silence", again.take())
        stream.captured(1, chunk(5))
        assertEquals(listOf("on", "5"), again.take())
        assertNull(view.silentApp)
    }

    @Test
    fun aStreamNobodyStoppedPausesThePhone() {
        val a = streaming()
        stream.failed(1, "broke")
        assertEquals(listOf("off failed"), a.take())
        assertEquals(listOf("stopCapture", "pause and unmute"), did())
        assertEquals("a" to AudioReason.FAILED, view.ended)

        stream.requested(a)
        assertNull(view.ended)
        stream.granted()
        stream.failed(1, "the old capture")
        stream.started(2)
        did()
        stream.stopRequested(a, AudioReason.NO_OUTPUT)
        assertEquals(listOf("asking", "on", "off"), a.take())
        assertEquals(listOf("stopCapture", "pause and unmute"), did())
        assertEquals("a" to AudioReason.NO_OUTPUT, view.ended)
    }

    @Test
    fun forgettingTheComputerOrStoppingTheServiceEndsItAtOnce() {
        val a = streaming()
        stream.forget("b")
        assertTrue(stream.isCurrent(1))
        stream.forget("a")
        assertEquals(listOf("stopCapture", "pause and unmute"), did())
        stream.requested(a)
        stream.forget("a")
        assertNull(stream.asking())

        stream.requested(a)
        stream.granted()
        stream.started(2)
        did()
        a.take()
        stream.shutdown()
        assertEquals(listOf("off"), a.take())
        assertEquals(listOf("stopCapture", "pause and unmute"), did())
    }
}