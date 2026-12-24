package dev.orbit.companion

import android.content.Context
import android.media.AudioManager
import android.view.KeyEvent
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.ScheduledFuture
import java.util.concurrent.TimeUnit

/**
 * Mutes the phone's media while a computer plays it. That it was Orbit who muted is kept on disk:
 * a killed process gives the sound back when it starts again. Thread-safe.
 */
class PhoneMute(context: Context, private val scheduler: ScheduledExecutorService) {
    private val audio = context.getSystemService(AudioManager::class.java)
    private val prefs = context.getSharedPreferences("audio", Context.MODE_PRIVATE)
    private var unmuting: ScheduledFuture<*>? = null

    private var ours: Boolean
        get() = prefs.getBoolean(KEY_MUTED, false)
        set(value) { prefs.edit().putBoolean(KEY_MUTED, value).commit() }

    private val muted get() = audio.isStreamMute(AudioManager.STREAM_MUSIC)

    @Synchronized
    fun mute() {
        unmuting?.cancel(false)
        yieldToUser()
        if (muted) return
        ours = true
        audio.adjustStreamVolume(AudioManager.STREAM_MUSIC, AudioManager.ADJUST_MUTE, 0)
    }

    /** Someone who turned the volume up has the last word: it stays as they set it, even if they mute it again. */
    @Synchronized
    fun yieldToUser() {
        if (ours && !muted) ours = false
    }

    @Synchronized
    fun unmute() {
        yieldToUser()
        if (!ours) return
        audio.adjustStreamVolume(AudioManager.STREAM_MUSIC, AudioManager.ADJUST_UNMUTE, 0)
        ours = false
    }

    /** Gives back what a process that ended without doing so has muted. */
    @Synchronized
    fun recover() {
        if (ours) pauseAndUnmute()
    }

    /** Unmutes after pausing what plays unheard, as Android does when a Bluetooth speaker disconnects. */
    @Synchronized
    fun pauseAndUnmute() {
        if (!muted || !audio.isMusicActive) return unmute()
        EventLog.log("audio: pausing the media that plays muted")
        for (action in listOf(KeyEvent.ACTION_DOWN, KeyEvent.ACTION_UP)) {
            audio.dispatchMediaKeyEvent(KeyEvent(action, KeyEvent.KEYCODE_MEDIA_PAUSE))
        }
        unmuting = scheduler.schedule({ unmute() }, PAUSE_MS, TimeUnit.MILLISECONDS)
    }

    companion object {
        private const val KEY_MUTED = "muted_by_orbit"
        /** What a player gets to act on the key before its sound is audible again. */
        private const val PAUSE_MS = 1_000L
    }
}