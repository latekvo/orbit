package dev.orbit.protocol

/** The PCM the phone's sound travels as (spec 5.4): s16le, stereo, 48 kHz. */
object Pcm {
    const val RATE = 48_000
    const val BYTES_PER_MS = RATE * 2 * 2 / 1000
    const val CHUNK_MS = 20
    const val CHUNK_BYTES = CHUNK_MS * BYTES_PER_MS
}

/** `audio_state` values (spec 5.4). */
enum class AudioState { OFF, ASKING, ON }

/** Why the sound is `off` (spec 5.4), and `audio_stop`'s [NO_OUTPUT]. */
object AudioReason {
    const val DECLINED = "declined"
    const val NO_ANSWER = "no_answer"
    const val CANNOT_ASK = "cannot_ask"
    const val MOVED = "moved"
    const val FAILED = "failed"
    const val NO_OUTPUT = "no_output"
}

/** A paired session whose peer can play the phone's sound (spec 5.4). */
interface AudioLink {
    val peer: Peer?

    /** [reason] goes with [AudioState.OFF], [silentApp] with [AudioState.ON]. */
    fun sendAudioState(state: AudioState, reason: String? = null, silentApp: String? = null)

    /** Sends at most 100 ms of [pcm], or with none, that silence follows. Only sent while the state is `on`. */
    fun sendAudio(pcm: ByteArray)
}

fun ByteArray.isSilence(): Boolean = all { it == 0.toByte() }

/** Stops a stream of PCM chunks while it is silent: after [afterChunks] silent ones, an empty chunk and then nothing. */
class SilenceGate(private val afterChunks: Int = 500 / Pcm.CHUNK_MS) {
    private var silent = 0

    /** What to send for [pcm], null for nothing. */
    fun pass(pcm: ByteArray): ByteArray? {
        silent = if (pcm.isSilence()) minOf(silent + 1, afterChunks + 2) else 0
        return when {
            silent <= afterChunks -> pcm
            silent == afterChunks + 1 -> ByteArray(0)
            else -> null
        }
    }
}

/** Names the app that has been playing for [afterMs] while only silence was captured: it forbids the capture. */
class SilentAppDetector(private val afterMs: Long = 5_000) {
    private var app: String? = null
    private var since = 0L

    /** [playing] is the app that plays at [now], [silent] whether the capture is. */
    fun update(now: Long, silent: Boolean, playing: String?): String? {
        val candidate = playing.takeIf { silent }
        if (candidate != app) {
            app = candidate
            since = now
        }
        return app?.takeIf { now - since >= afterMs }
    }
}