package dev.orbit.protocol

import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import org.junit.After
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import java.io.OutputStream
import java.net.ServerSocket
import java.net.Socket
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledThreadPoolExecutor

/** Phone audio (spec 5.4): who may send it, its order among the other messages, and how much may wait. */
class AudioTest {
    private val scheduler = ScheduledThreadPoolExecutor(2).apply { removeOnCancelPolicy = true }
    private val threads = Executors.newCachedThreadPool()
    private val server = ServerSocket(0)
    private val phone = KeyPair.generate()
    private val laptop = KeyPair.generate()
    private val hub = ActivityHub()
    private val opened = mutableListOf<AutoCloseable>()
    private val calls = CopyOnWriteArrayList<String>()

    private val host = object : SessionHost by FakeHost().apply({ pin(Peer(deviceId(laptop.public), "Laptop", "linux", laptop.public)) }) {
        override fun audioReady(session: ResponderSession) {
            calls += "ready"
            session.sendAudioState(AudioState.ON, silentApp = "Player")
        }
        override fun audioStart(session: ResponderSession) { calls += "start" }
        override fun audioStop(session: ResponderSession, reason: String?) { calls += "stop $reason" }
    }

    @After
    fun tearDown() {
        opened.forEach { runCatching { it.close() } }
        server.close()
        threads.shutdownNow()
        scheduler.shutdownNow()
    }

    /** Output that blocks writers while [shut], standing in for a stalled link. */
    private class GatedStream(private val inner: ByteStream) : ByteStream {
        private val lock = Object()
        var shut = false
            set(value) = synchronized(lock) { field = value; lock.notifyAll() }
        @Volatile var blocked = false
        override val input = inner.input
        override val output = object : OutputStream() {
            override fun write(b: Int) = write(byteArrayOf(b.toByte()), 0, 1)
            override fun write(b: ByteArray, off: Int, len: Int) {
                synchronized(lock) {
                    while (shut) { blocked = true; lock.wait() }
                    blocked = false
                }
                inner.output.write(b, off, len)
            }
            override fun flush() = inner.output.flush()
        }
        override fun close() = inner.close()
    }

    private class Link(val session: ResponderSession, val gate: GatedStream, val ch: SecureChannel, val ready: JsonObject) {
        fun send(text: String) = ch.send(json(text))

        /** The next message; pings are answered (art waits for their pongs) and skipped. */
        fun recv(): JsonObject {
            while (true) {
                val m = ch.recv()
                if (m.type != "ping") return m
                ch.send(json("""{"t":"pong","req":${m["req"]}}"""))
            }
        }

        /** Everything up to the pong of a ping sent now. */
        fun untilPong(): List<JsonObject> {
            ch.send(json("""{"t":"ping","req":77}"""))
            return generateSequence { recv() }.takeWhile { it.type != "pong" }.toList()
        }
    }

    private fun connect(
        offer: Boolean = true, peerOffers: Boolean = true, paired: Boolean = true, timeouts: SessionTimeouts = SessionTimeouts(),
    ): Link {
        val created = ArrayBlockingQueue<Pair<ResponderSession, GatedStream>>(1)
        threads.execute {
            val gate = GatedStream(SocketByteStream(server.accept()))
            val s = ResponderSession(gate, "lan", phone, "Phone", "android", hub, host, scheduler, timeouts = timeouts, offerAudio = offer)
            created.put(s to gate)
            s.run()
        }
        val sock = Socket("127.0.0.1", server.localPort).apply { soTimeout = 5000 }
        opened += sock
        val ch = Handshake.initiate(FrameStream(SocketByteStream(sock)), laptop, "Laptop", "linux")
        val (session, gate) = created.take()
        val ready = ch.recv()
        assertEquals("ready", ready.type)
        ch.send(json("""{"t":"ready","paired":$paired${if (peerOffers) ""","audio":true""" else ""},"now":1}"""))
        return Link(session, gate, ch, ready)
    }

    private fun waitFor(what: String, cond: () -> Boolean) {
        val deadline = System.currentTimeMillis() + 5000
        while (!cond()) {
            if (System.currentTimeMillis() > deadline) fail("timed out waiting for $what")
            Thread.sleep(5)
        }
    }

    private fun chunk(value: Int, ms: Int = Pcm.CHUNK_MS) = ByteArray(ms * Pcm.BYTES_PER_MS) { value.toByte() }

    private fun media(artKey: String? = null) = json(
        """{"id":"m","kind":"media","app":{"id":"p","name":"P"},"title":"T"${artKey?.let { ""","artKey":"$it"""" } ?: ""},"actions":[]}""",
    )

    @Test
    fun audioNeedsBothSidesAndAPairedSession() {
        val both = connect()
        assertEquals(true, both.ready.bool("audio"))
        both.send("""{"t":"audio_start"}""")
        both.send("""{"t":"audio_stop"}""")
        both.send("""{"t":"audio_stop","reason":"no_output"}""")
        both.untilPong()
        assertEquals(listOf("ready", "start", "stop null", "stop no_output"), calls.toList())
        assertTrue(both.session.audio)
        calls.clear()

        for (link in listOf(connect(offer = false), connect(peerOffers = false))) {
            link.send("""{"t":"audio_start"}""")
            link.send("""{"t":"audio_stop"}""")
            assertEquals(listOf("snapshot"), link.untilPong().map { it.type })
            assertFalse(link.session.audio)
        }
        assertNull(connect(offer = false).ready["audio"])

        val unpaired = connect(paired = false)
        unpaired.send("""{"t":"audio_start"}""")
        assertEquals("not_paired", unpaired.recv().str("code"))
        assertEquals(emptyList<String>(), calls.toList())
    }

    @Test
    fun aStateSentWhenAudioIsReadyFollowsTheSnapshot() {
        hub.upsert(media())
        val link = connect()
        val snapshot = link.recv()
        assertEquals("snapshot", snapshot.type)
        assertEquals(1, (snapshot["activities"] as JsonArray).size)
        assertEquals(json("""{"t":"audio_state","state":"on","silentApp":"Player"}"""), link.recv())
    }

    @Test
    fun chunksGoOutOnlyBetweenOnAndOffInOrder() {
        val link = connect()
        link.untilPong()
        link.session.sendAudio(chunk(1))
        link.session.sendAudioState(AudioState.OFF, AudioReason.MOVED)
        link.session.sendAudio(chunk(2))
        link.session.sendAudioState(AudioState.ASKING)
        link.session.sendAudio(chunk(3))
        link.session.sendAudioState(AudioState.ON)
        link.session.sendAudio(chunk(4))
        link.session.sendAudio(ByteArray(0))
        val got = List(6) { link.recv() }
        assertEquals(listOf("audio", "audio_state", "audio_state", "audio_state", "audio", "audio"), got.map { it.type })
        assertArrayEquals(chunk(1), b64d(got[0].str("data")!!))
        assertEquals(json("""{"t":"audio_state","state":"off","reason":"moved"}"""), got[1])
        assertEquals(json("""{"t":"audio_state","state":"asking"}"""), got[2])
        assertEquals(json("""{"t":"audio_state","state":"on"}"""), got[3])
        assertArrayEquals(chunk(4), b64d(got[4].str("data")!!))
        assertEquals("", got[5].str("data"))
    }

    @Test
    fun audioOvertakesArtQueuedBeforeIt() {
        hub.upsert(media())
        val link = connect()
        link.untilPong()
        val cover = Art("image/jpeg", byteArrayOf(1, 2, 3))
        link.gate.shut = true
        hub.upsert(media(cover.key), listOf(cover))
        waitFor("sender blocked on the link") { link.gate.blocked }
        link.session.sendAudio(chunk(1))
        link.gate.shut = false
        assertEquals(listOf("upsert", "audio", "art"), List(3) { link.recv() }.map { it.type })
    }

    @Test
    fun whatExceedsTheLimitIsDroppedAndTheSessionLives() {
        val link = connect(timeouts = SessionTimeouts(maxQueuedSends = 30))
        link.untilPong()
        link.gate.shut = true
        repeat(100) { link.session.sendAudio(chunk(it + 1)) }
        link.session.sendAudio(ByteArray(0))
        waitFor("sender blocked on the link") { link.gate.blocked }
        link.gate.shut = false
        // 500 ms of the oldest, and the marker that silence follows.
        val got = link.untilPong()
        assertEquals((1..25).map { it.toByte() }, got.dropLast(1).map { b64d(it.str("data")!!)[0] })
        assertEquals("", got.last().str("data"))
        assertEquals(ResponderSession.State.PAIRED, link.session.state)
        // Written audio makes room again.
        link.session.sendAudio(chunk(9))
        assertArrayEquals(chunk(9), b64d(link.recv().str("data")!!))
    }

    @Test
    fun theGateSendsOneEmptyChunkAndThenNothingUntilSoundReturns() {
        val gate = SilenceGate()
        val sound = chunk(1)
        val zeros = chunk(0)
        assertArrayEquals(sound, gate.pass(sound))
        repeat(25) { assertEquals("silent chunk $it", zeros.size, gate.pass(zeros)?.size) }
        assertEquals(0, gate.pass(zeros)?.size)
        repeat(1000) { assertNull(gate.pass(zeros)) }
        assertArrayEquals(sound, gate.pass(sound))
        // One non-zero sample is sound, and starts the count again.
        val quiet = chunk(0).also { it[1234] = 1 }
        repeat(24) { gate.pass(zeros) }
        assertArrayEquals(quiet, gate.pass(quiet))
        repeat(25) { assertEquals(zeros.size, gate.pass(zeros)?.size) }
        assertEquals(0, gate.pass(zeros)?.size)
    }

    @Test
    fun anAppPlayingThroughFiveSecondsOfSilenceIsNamed() {
        val d = SilentAppDetector()
        assertNull(d.update(0, silent = true, playing = null))
        assertNull(d.update(60_000, silent = true, playing = "Player"))
        assertNull(d.update(64_999, silent = true, playing = "Player"))
        assertEquals("Player", d.update(65_000, silent = true, playing = "Player"))
        assertNull("sound", d.update(65_020, silent = false, playing = "Player"))
        assertNull(d.update(65_040, silent = true, playing = "Player"))
        assertEquals("Player", d.update(70_040, silent = true, playing = "Player"))
        assertNull("another app", d.update(70_060, silent = true, playing = "Radio"))
        assertEquals("Radio", d.update(75_060, silent = true, playing = "Radio"))
        assertNull("stopped", d.update(75_080, silent = true, playing = null))
    }
}