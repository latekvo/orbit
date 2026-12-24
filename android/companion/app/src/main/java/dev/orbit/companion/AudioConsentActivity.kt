package dev.orbit.companion

import android.Manifest
import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.media.projection.MediaProjectionConfig
import android.media.projection.MediaProjectionManager
import android.os.Build
import android.os.Bundle
import android.widget.Toast

/**
 * Invisible activity that asks for the phone's sound: the permission to record audio, then Android's
 * capture dialog. That one speaks only of the screen, so a toast says what each is for.
 */
class AudioConsentActivity : Activity() {
    private lateinit var audio: PhoneAudio

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        audio = Orbit.get(this).audio
        if (audio.stream.asking() == null) return finish()
        audio.prompt = this
        if (savedInstanceState != null) return // the dialog is up already
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) {
            askToCapture()
        } else {
            explain()
            requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), REQUEST_PERMISSION)
        }
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        when {
            grantResults.firstOrNull() == PackageManager.PERMISSION_GRANTED -> askToCapture()
            // After repeated denials Android stops showing the dialog.
            else -> audio.stream.refused(noPermission = !shouldShowRequestPermissionRationale(Manifest.permission.RECORD_AUDIO))
        }
    }

    private fun explain() {
        val computer = audio.stream.asking() ?: return
        Toast.makeText(this, "This shares only sound with $computer, not your screen.", Toast.LENGTH_LONG).show()
    }

    private fun askToCapture() {
        explain()
        val manager = getSystemService(MediaProjectionManager::class.java)
        // The whole display: sharing a single app would leave out the sound of the others.
        val intent = if (Build.VERSION.SDK_INT >= 34) {
            manager.createScreenCaptureIntent(MediaProjectionConfig.createConfigForDefaultDisplay())
        } else {
            manager.createScreenCaptureIntent()
        }
        @Suppress("DEPRECATION")
        startActivityForResult(intent, REQUEST_CAPTURE)
    }

    @Deprecated("Deprecated in Java")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        if (requestCode != REQUEST_CAPTURE) return
        if (resultCode == RESULT_OK && data != null) audio.granted(data) else audio.stream.refused()
    }

    override fun onDestroy() {
        if (audio.prompt === this) audio.prompt = null
        super.onDestroy()
    }

    companion object {
        private const val REQUEST_PERMISSION = 1
        private const val REQUEST_CAPTURE = 2
    }
}