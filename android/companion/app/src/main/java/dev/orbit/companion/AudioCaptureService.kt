package dev.orbit.companion

import android.annotation.SuppressLint
import android.app.Activity
import android.app.Notification
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioPlaybackCaptureConfiguration
import android.media.AudioRecord
import android.media.projection.MediaProjection
import android.media.projection.MediaProjectionManager
import android.net.wifi.WifiManager
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.Process
import dev.orbit.protocol.Pcm

/**
 * Captures what the phone plays while [AudioStream] has a stream. It must be running before the
 * projection starts (API 34+), and is started from the screen that asked: Android refuses to
 * start it from the background. All but the capture itself runs on the main thread.
 */
class AudioCaptureService : Service() {
    private lateinit var audio: PhoneAudio
    private lateinit var wifi: WifiManager.WifiLock
    private var capture: Capture? = null
    private var lastStart = 0
    private var shown: String? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        audio = Orbit.get(this).audio
        val mode = if (Build.VERSION.SDK_INT >= 34) {
            WifiManager.WIFI_MODE_FULL_LOW_LATENCY
        } else {
            @Suppress("DEPRECATION")
            WifiManager.WIFI_MODE_FULL_HIGH_PERF
        }
        wifi = getSystemService(WifiManager::class.java).createWifiLock(mode, "orbit:audio").apply { setReferenceCounted(false) }
        instance = this
    }

    override fun onStartCommand(intent: Intent, flags: Int, startId: Int): Int {
        lastStart = startId
        val id = intent.getIntExtra(EXTRA_ID, 0)
        try {
            startForeground(NOTIFICATION_ID, buildNotification(), ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION)
            if (audio.stream.isCurrent(id)) {
                @Suppress("DEPRECATION")
                val consent = intent.getParcelableExtra<Intent>(EXTRA_CONSENT)!!
                capture?.close()
                capture = Capture(id, getSystemService(MediaProjectionManager::class.java).getMediaProjection(Activity.RESULT_OK, consent)!!)
                wifi.acquire()
            }
        } catch (e: RuntimeException) {
            // Refused: SecurityException (the consent is spent or withdrawn), IllegalStateException (background start).
            audio.stream.failed(id, e.toString())
        }
        stopIfOver()
        return START_NOT_STICKY
    }

    /** Stops unless the running capture is the one [AudioStream] wants. */
    fun stopIfOver() {
        if (capture?.let { audio.stream.isCurrent(it.id) } == true) return
        capture?.close()
        capture = null
        wifi.release()
        stopForeground(STOP_FOREGROUND_REMOVE)
        // By id: a start already on its way must still reach onStartCommand.
        stopSelf(lastStart)
    }

    /** Updates the notification after the stream moved to another computer. */
    fun showComputer() {
        if (capture != null && shown != audio.view.value.computer) {
            getSystemService(NotificationManager::class.java).notify(NOTIFICATION_ID, buildNotification())
        }
    }

    override fun onDestroy() {
        instance = null
        super.onDestroy()
    }

    private fun buildNotification(): Notification {
        val computer = audio.view.value.computer
        shown = computer
        return Notification.Builder(this, CHANNEL_AUDIO)
            .setSmallIcon(R.drawable.ic_orbit)
            .setContentTitle("Playing this phone's sound on ${computer ?: "a computer"}")
            .setContentIntent(
                PendingIntent.getActivity(this, 0, Intent(this, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE),
            )
            .setOngoing(true)
            // Android 15+ blanks the text of private notifications, this one too, while there is a projection.
            .setVisibility(Notification.VISIBILITY_PUBLIC)
            .addAction(Notification.Action.Builder(null, "Stop", AudioReceiver.intent(this, AudioReceiver.ACTION_STOP)).build())
            .build()
    }

    /**
     * No virtual display is created on [projection]: Android 15+ ends a projection that has one
     * when the phone locks.
     */
    private inner class Capture(val id: Int, private val projection: MediaProjection) : MediaProjection.Callback() {
        @Volatile private var open = true
        @Volatile private var record: AudioRecord? = null

        init {
            projection.registerCallback(this, Handler(Looper.getMainLooper()))
            Thread(::run, "orbit-audio").start()
        }

        /** Android took the projection away: its own stop button, or another app's projection. */
        override fun onStop() {
            if (capture === this) audio.stream.stop("by Android")
        }

        @SuppressLint("MissingPermission") // the consent screen got it
        private fun run() {
            Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO)
            try {
                val config = AudioPlaybackCaptureConfiguration.Builder(projection)
                    .addMatchingUsage(AudioAttributes.USAGE_MEDIA)
                    .addMatchingUsage(AudioAttributes.USAGE_GAME)
                    .addMatchingUsage(AudioAttributes.USAGE_UNKNOWN)
                    .build()
                val format = AudioFormat.Builder().setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                    .setSampleRate(Pcm.RATE).setChannelMask(AudioFormat.CHANNEL_IN_STEREO).build()
                val r = AudioRecord.Builder().setAudioPlaybackCaptureConfig(config).setAudioFormat(format)
                    .setBufferSizeInBytes(BUFFER_CHUNKS * Pcm.CHUNK_BYTES).build()
                record = r
                try {
                    r.startRecording()
                    check(r.recordingState == AudioRecord.RECORDSTATE_RECORDING) { "recording did not start" }
                    audio.stream.started(id)
                    read(r)
                } finally {
                    r.release()
                }
            } catch (e: RuntimeException) {
                if (open) audio.stream.failed(id, e.toString())
            }
        }

        private fun read(r: AudioRecord) {
            var chunks = 0
            while (open) {
                val pcm = ByteArray(Pcm.CHUNK_BYTES)
                val n = r.read(pcm, 0, pcm.size)
                if (!open) return
                check(n == pcm.size) { "read returned $n" }
                audio.stream.captured(id, pcm)
                if (++chunks % CHUNKS_PER_MUTE_CHECK == 0) audio.yieldMuteToUser()
            }
        }

        fun close() {
            open = false
            projection.unregisterCallback(this)
            projection.stop()
            runCatching { record?.stop() } // unblocks the read; throws when released already
        }
    }

    companion object {
        private const val NOTIFICATION_ID = 4
        private const val EXTRA_ID = "id"
        private const val EXTRA_CONSENT = "consent"
        private const val BUFFER_CHUNKS = 10
        private const val CHUNKS_PER_MUTE_CHECK = 1_000 / Pcm.CHUNK_MS

        /** Main thread only. */
        var instance: AudioCaptureService? = null
            private set

        fun intent(context: Context, id: Int, consent: Intent): Intent =
            Intent(context, AudioCaptureService::class.java).putExtra(EXTRA_ID, id).putExtra(EXTRA_CONSENT, consent)
    }
}