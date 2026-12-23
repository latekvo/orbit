package dev.orbit.companion

import android.app.Notification
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.provider.Settings
import dev.orbit.protocol.str
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.serialization.json.JsonObject
import java.util.concurrent.TimeUnit

/** The phone's sound on a computer (spec 5.4): [AudioStream] with Android behind it. */
class PhoneAudio(private val context: Context, private val orbit: Orbit) : AudioPlatform {
    private val nm = context.getSystemService(NotificationManager::class.java)
    private val prefs = context.getSharedPreferences("settings", Context.MODE_PRIVATE)
    private val main = Handler(Looper.getMainLooper())
    private val phoneMute = PhoneMute(context, orbit.scheduler)
    private val _view = MutableStateFlow(AudioView())
    val view: StateFlow<AudioView> = _view
    private val _muteWhilePlaying = MutableStateFlow(prefs.getBoolean(KEY_MUTE, true))
    val muteWhilePlaying: StateFlow<Boolean> = _muteWhilePlaying

    /** The screen that asks, while it is up. */
    @Volatile var prompt: AudioConsentActivity? = null
    @Volatile private var consent: Intent? = null

    val stream = AudioStream(
        this,
        after = { ms, block -> orbit.scheduler.schedule(block, ms, TimeUnit.MILLISECONDS) },
        elapsed = SystemClock::elapsedRealtime,
        playingApp = {
            orbit.activities.value.firstOrNull { (it["media"] as? JsonObject)?.str("state") == "playing" }
                ?.let { (it["app"] as? JsonObject)?.str("name") }
        },
    )

    fun setMuteWhilePlaying(on: Boolean) {
        prefs.edit().putBoolean(KEY_MUTE, on).apply()
        _muteWhilePlaying.value = on
        if (on) stream.mute() else phoneMute.unmute()
    }

    /** To be called when the process starts. */
    fun recover() = phoneMute.recover()

    /** The user agreed; [consent] is what Android gave for it. */
    fun granted(consent: Intent) {
        this.consent = consent
        stream.granted()
    }

    fun yieldMuteToUser() = phoneMute.yieldToUser()

    // --- AudioPlatform ---

    override fun ask(computer: String): Boolean {
        val open = Intent(context, AudioConsentActivity::class.java)
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_NO_ANIMATION)
        if (orbit.uiVisible || Settings.canDrawOverlays(context)) {
            context.startActivity(open)
            return true
        }
        val channel = nm.getNotificationChannel(CHANNEL_AUDIO_REQUEST)
        if (!nm.areNotificationsEnabled() || channel?.importance == NotificationManager.IMPORTANCE_NONE) return false
        nm.notify(
            PROMPT_ID,
            Notification.Builder(context, CHANNEL_AUDIO_REQUEST)
                .setSmallIcon(R.drawable.ic_orbit)
                .setContentTitle("Play this phone's sound on $computer?")
                .setContentText("Tap to allow it. Android will ask to share your screen, but only the sound is shared.")
                .setStyle(Notification.BigTextStyle())
                .setContentIntent(PendingIntent.getActivity(context, 0, open, PendingIntent.FLAG_IMMUTABLE))
                .setAutoCancel(true)
                .setDeleteIntent(AudioReceiver.intent(context, AudioReceiver.ACTION_DECLINE))
                .build(),
        )
        return true
    }

    override fun stopAsking() {
        nm.cancel(PROMPT_ID)
        prompt?.let { it.runOnUiThread { it.finishAndRemoveTask() } }
    }

    override fun startCapture(id: Int) {
        try {
            context.startForegroundService(AudioCaptureService.intent(context, id, consent!!))
        } catch (e: IllegalStateException) {
            stream.failed(id, e.toString())
        } finally {
            consent = null
        }
    }

    override fun stopCapture() {
        main.post { AudioCaptureService.instance?.stopIfOver() }
    }

    override fun mute() {
        if (muteWhilePlaying.value) phoneMute.mute()
    }

    override fun unmute(byUser: Boolean) = if (byUser) phoneMute.unmute() else phoneMute.pauseAndUnmute()

    override fun changed(view: AudioView) {
        _view.value = view
        main.post { AudioCaptureService.instance?.showComputer() }
    }

    override fun log(event: String) = EventLog.log("audio: $event")

    companion object {
        private const val KEY_MUTE = "mute_while_playing"
        private const val PROMPT_ID = 3
    }
}

/** The stream's Stop button, and the question swiped away. */
class AudioReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val stream = Orbit.get(context).audio.stream
        when (intent.action) {
            ACTION_STOP -> stream.stop("from its notification")
            ACTION_DECLINE -> stream.refused()
        }
    }

    companion object {
        const val ACTION_STOP = "dev.orbit.companion.STOP_AUDIO"
        const val ACTION_DECLINE = "dev.orbit.companion.DECLINE_AUDIO"

        fun intent(context: Context, action: String): PendingIntent = PendingIntent.getBroadcast(
            context, 0, Intent(context, AudioReceiver::class.java).setAction(action), PendingIntent.FLAG_IMMUTABLE,
        )
    }
}