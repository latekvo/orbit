package dev.orbit.companion

import dev.orbit.protocol.AudioLink
import dev.orbit.protocol.AudioReason
import dev.orbit.protocol.AudioState
import dev.orbit.protocol.Peer
import dev.orbit.protocol.SilenceGate
import dev.orbit.protocol.SilentAppDetector
import dev.orbit.protocol.isSilence
import java.util.concurrent.Future

/** What [AudioStream] needs from Android. Called under its lock: none of these may block. */
interface AudioPlatform {
    /** Asks the user to let [computer] play the phone's sound, which ends in [AudioStream.granted] or [AudioStream.refused]. False if there is no way to ask. */
    fun ask(computer: String): Boolean

    /** Takes the question down; the user has not answered it. */
    fun stopAsking()

    /** Starts capture [id] with the consent just given; it reports to [AudioStream.started], [AudioStream.captured] and [AudioStream.failed]. */
    fun startCapture(id: Int)

    /** [AudioStream.isCurrent] tells which capture is over. */
    fun stopCapture()

    /** Mutes the phone if its user wants that. */
    fun mute()

    /** Undoes [mute]. Unless [byUser], nobody expects the sound to come back: what plays is paused first. */
    fun unmute(byUser: Boolean)

    fun changed(view: AudioView)

    fun log(event: String)
}

/** The stream as the app shows it. */
data class AudioView(
    /** The computer the user is being asked about. */
    val asking: String? = null,
    /** The computer the sound goes to. */
    val streaming: String? = null,
    val computer: String? = null,
    /** False while the computer is gone and may come back. */
    val connected: Boolean = false,
    val silentApp: String? = null,
    /** The computer whose stream ended by itself, and why: an [AudioReason], [GONE] or [NO_PERMISSION]. */
    val ended: Pair<String, String>? = null,
) {
    companion object {
        const val GONE = "gone"
        const val NO_PERMISSION = "no_permission"
    }
}

/**
 * Which computer plays the phone's sound (spec 5.4). A stream belongs to a computer, not to a
 * session: it outlives a dropped one by [resumeMs]. Thread-safe.
 */
class AudioStream(
    private val platform: AudioPlatform,
    /** Runs a block after some ms. */
    private val after: (Long, () -> Unit) -> Future<*>,
    private val elapsed: () -> Long,
    /** The app that plays media now, if any. */
    private val playingApp: () -> String?,
    private val askMs: Long = 60_000,
    private val resumeMs: Long = 30_000,
) {
    private class Ask(val peer: Peer, var byComputer: Boolean) {
        var timeout: Future<*>? = null
    }

    private class Stream(val id: Int, var peer: Peer) {
        var link: AudioLink? = null
        var capturing = false
        var silentApp: String? = null
        val silence = SilentAppDetector()
        var gate = SilenceGate()
        var timeout: Future<*>? = null
    }

    /** Open sessions that can carry sound, newest last. */
    private val links = ArrayList<AudioLink>()
    private var ask: Ask? = null
    private var stream: Stream? = null
    private var ended: Pair<String, String>? = null
    private var nextId = 0

    private fun linkOf(peer: Peer) = links.lastOrNull { it.peer?.id == peer.id }

    /** A session that can carry sound is open and has sent its snapshot. */
    @Synchronized
    fun opened(link: AudioLink) {
        links += link
        val peerId = link.peer?.id
        ask?.takeIf { it.peer.id == peerId && it.byComputer }?.let { link.sendAudioState(AudioState.ASKING) }
        stream?.takeIf { it.peer.id == peerId && it.capturing }?.let { s ->
            if (s.link == null) platform.log("${s.peer.name} is back")
            connect(s)
        }
    }

    @Synchronized
    fun closed(link: AudioLink) {
        links -= link
        stream?.takeIf { it.link === link }?.let(::connect)
    }

    /** `audio_start` from the computer behind [link]. */
    @Synchronized
    fun requested(link: AudioLink) {
        val peer = link.peer ?: return
        val s = stream?.takeIf { it.peer.id == peer.id }
        val a = ask?.takeIf { it.peer.id == peer.id }
        when {
            s != null -> link.sendAudioState(if (s.capturing) AudioState.ON else AudioState.ASKING, silentApp = s.silentApp)
            a != null -> {
                a.byComputer = true
                link.sendAudioState(AudioState.ASKING)
            }
            else -> ask(peer, byComputer = true)
        }
    }

    /** `audio_stop` from the computer behind [link]. */
    @Synchronized
    fun stopRequested(link: AudioLink, reason: String?) {
        val peer = link.peer ?: return
        val outputMissing = reason == AudioReason.NO_OUTPUT
        if (ask?.peer?.id == peer.id) {
            platform.log("${peer.name} takes its question back")
            dropAsk()
        }
        stream?.takeIf { it.peer.id == peer.id }?.let {
            platform.log("stopped by ${peer.name}" + (reason?.let { r -> " ($r)" } ?: ""))
            if (outputMissing) ended = peer.id to AudioReason.NO_OUTPUT
            end(it, byUser = !outputMissing)
        }
        link.sendAudioState(AudioState.OFF)
        publish()
    }

    /** The user wants the sound on the computer [peerId]; if it plays on another one, it moves without a question. */
    @Synchronized
    fun startOn(peerId: String) {
        val peer = links.lastOrNull { it.peer?.id == peerId }?.peer ?: return
        val asked = ask?.takeIf { it.peer.id == peerId }
        if (asked != null) dropAsk()
        if (stream != null) move(peer) else ask(peer, byComputer = asked?.byComputer == true)
    }

    /** The user stops the stream on the phone. */
    @Synchronized
    fun stop(how: String) {
        val s = stream ?: return
        platform.log("stopped $how")
        s.link?.sendAudioState(AudioState.OFF)
        end(s, byUser = true)
        publish()
    }

    /** The computer the user is being asked about. */
    @Synchronized
    fun asking(): String? = ask?.peer?.name

    @Synchronized
    fun granted() {
        val a = ask ?: return
        if (stream != null) {
            move(a.peer)
        } else {
            // Before the question goes: the screen that asked lets the capture start from the foreground.
            val s = Stream(++nextId, a.peer)
            stream = s
            platform.startCapture(s.id)
        }
        dropAsk()
        publish()
    }

    /** The user said no, or ([noPermission]) Android does not let them say yes. */
    @Synchronized
    fun refused(noPermission: Boolean = false) {
        val a = ask ?: return
        platform.log("refused for ${a.peer.name}" + if (noPermission) " (no permission to record audio)" else "")
        if (noPermission) ended = a.peer.id to AudioView.NO_PERMISSION
        answer(a, AudioReason.DECLINED)
    }

    @Synchronized
    fun isCurrent(id: Int) = stream?.id == id

    @Synchronized
    fun started(id: Int) {
        val s = stream?.takeIf { it.id == id } ?: return
        s.capturing = true
        platform.log("playing on ${s.peer.name}")
        platform.mute()
        connect(s)
    }

    /** Mutes the phone if it streams: its user just asked for that. */
    @Synchronized
    fun mute() {
        if (stream?.capturing == true) platform.mute()
    }

    @Synchronized
    fun captured(id: Int, pcm: ByteArray) {
        val s = stream?.takeIf { it.id == id } ?: return
        val silent = pcm.isSilence()
        val app = s.silence.update(elapsed(), silent, if (silent) playingApp() else null)
        if (app != s.silentApp) {
            s.silentApp = app
            app?.let { platform.log("$it plays, but only silence can be captured") }
            s.link?.sendAudioState(AudioState.ON, silentApp = app)
            publish()
        }
        val link = s.link ?: return
        s.gate.pass(pcm)?.let(link::sendAudio)
    }

    /** Capture [id] could not start or broke. */
    @Synchronized
    fun failed(id: Int, error: String) {
        val s = stream?.takeIf { it.id == id } ?: return
        platform.log("capture failed: $error")
        ended = s.peer.id to AudioReason.FAILED
        linkOf(s.peer)?.sendAudioState(AudioState.OFF, AudioReason.FAILED)
        end(s, byUser = false)
        publish()
    }

    /** The computer [peerId] may not have the sound any more. */
    @Synchronized
    fun forget(peerId: String) {
        if (ask?.peer?.id == peerId) dropAsk()
        stream?.takeIf { it.peer.id == peerId }?.let {
            platform.log("stopped, ${it.peer.name} was forgotten")
            end(it, byUser = false)
        }
        publish()
    }

    /** Orbit stops serving. */
    @Synchronized
    fun shutdown() {
        dropAsk()
        stream?.let {
            platform.log("stopped with the service")
            it.link?.sendAudioState(AudioState.OFF)
            end(it, byUser = false)
        }
        publish()
    }

    private fun ask(peer: Peer, byComputer: Boolean) {
        // One question at a time: the newest is the one its user is looking at.
        ask?.let { answer(it, AudioReason.MOVED) }
        ended = null
        if (!platform.ask(peer.name)) {
            platform.log("no way to ask about ${peer.name}: Orbit is in the background and its notifications are off")
            if (byComputer) linkOf(peer)?.sendAudioState(AudioState.OFF, AudioReason.CANNOT_ASK)
            return publish()
        }
        platform.log("asking about ${peer.name}")
        val a = Ask(peer, byComputer)
        ask = a
        if (byComputer) linkOf(peer)?.sendAudioState(AudioState.ASKING)
        a.timeout = after(askMs) { noAnswer(a) }
        publish()
    }

    @Synchronized
    private fun noAnswer(a: Ask) {
        if (ask !== a) return
        platform.log("no answer about ${a.peer.name}")
        answer(a, AudioReason.NO_ANSWER)
    }

    private fun answer(a: Ask, reason: String) {
        dropAsk()
        if (a.byComputer) linkOf(a.peer)?.sendAudioState(AudioState.OFF, reason)
        publish()
    }

    private fun dropAsk() {
        val a = ask ?: return
        a.timeout?.cancel(false)
        ask = null
        platform.stopAsking()
    }

    /** Hands the running stream to [peer]. */
    private fun move(peer: Peer) {
        val s = stream ?: return
        if (s.peer.id == peer.id) return
        platform.log("moves from ${s.peer.name} to ${peer.name}")
        s.link?.sendAudioState(AudioState.OFF, AudioReason.MOVED)
        s.peer = peer
        ended = null
        if (s.capturing) connect(s) else publish()
    }

    /** Points [s] at its computer's newest session, or starts waiting for one. */
    private fun connect(s: Stream) {
        s.timeout?.cancel(false)
        val link = linkOf(s.peer)
        s.link = link
        if (link != null) {
            s.gate = SilenceGate() // the new session has not been told about a silence
            link.sendAudioState(AudioState.ON, silentApp = s.silentApp)
        } else {
            platform.log("${s.peer.name} is gone, waiting ${resumeMs / 1000} s for it")
            s.timeout = after(resumeMs) { goneForGood(s) }
        }
        publish()
    }

    @Synchronized
    private fun goneForGood(s: Stream) {
        if (stream !== s || s.link != null) return
        platform.log("${s.peer.name} did not come back")
        ended = s.peer.id to AudioView.GONE
        end(s, byUser = false)
        publish()
    }

    private fun end(s: Stream, byUser: Boolean) {
        s.timeout?.cancel(false)
        stream = null
        platform.stopCapture()
        if (s.capturing) platform.unmute(byUser)
    }

    private fun publish() {
        val s = stream
        platform.changed(
            AudioView(
                asking = ask?.peer?.id, streaming = s?.peer?.id, computer = s?.peer?.name,
                connected = s != null && (s.link != null || !s.capturing), silentApp = s?.silentApp, ended = ended,
            ),
        )
    }
}