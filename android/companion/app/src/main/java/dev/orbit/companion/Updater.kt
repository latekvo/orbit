package dev.orbit.companion

import android.app.Activity
import android.app.Notification
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.ActivityNotFoundException
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInstaller
import android.net.Uri
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.io.InputStream
import java.net.HttpURLConnection
import java.net.SocketTimeoutException
import java.net.URL
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/**
 * Checks GitHub's latest release and offers it in the app and as a notification. On the user's
 * [update] it downloads the APK, verifies it and has Android install it over the running app.
 */
class Updater private constructor(private val context: Context) {
    private val prefs = context.getSharedPreferences("updates", Context.MODE_PRIVATE)
    private val nm = context.getSystemService(NotificationManager::class.java)
    private val installer = ApkInstaller(context)
    // One thread, so that checks, downloads and cleanups never overlap.
    private val worker = Executors.newSingleThreadExecutor(daemonThreads("orbit-update") { EventLog.log("update thread died: $it") })

    private val _offer = MutableStateFlow(Releases.offer(BuildConfig.VERSION_NAME, stored(), dismissed()))

    /** The update the main screen offers, or null. */
    val offer: StateFlow<Release?> = _offer

    /** From the user's tap on Update until it is installed, failed or cancelled. */
    private class Attempt {
        @Volatile var download: Download? = null
        @Volatile var session = -1

        /** Android's own confirmation screen, and whether it was opened. */
        @Volatile var confirmation: Intent? = null
        @Volatile var confirmationShown = false
        @Volatile var versionCode = 0L
    }

    private val lock = Any()
    private var attempt: Attempt? = null
    private val _state = MutableStateFlow<UpdateState>(UpdateState.Offered)

    /** How far the update in [offer] is. */
    val state: StateFlow<UpdateState> = _state

    private val _updated = MutableStateFlow(prefs.getBoolean(KEY_UPDATED, false))

    /** Whether the installed version came from [update] and the user has not acknowledged it. */
    val updated: StateFlow<Boolean> = _updated

    init {
        // What is there was left by a process that died, maybe while Android asked the user to confirm.
        worker.execute { installer.clean(keepCommitted = true) }
    }

    /** Checks unless a check finished less than [intervalMs] ago or an update is under way. */
    fun checkIfDue(intervalMs: Long, source: String) {
        worker.execute {
            if (!_state.value.busy && Releases.due(System.currentTimeMillis(), prefs.getLong(KEY_LAST_CHECK, 0), intervalMs)) {
                installer.clean()
                check(source)
            }
        }
    }

    private fun check(source: String) {
        val outcome = try {
            fetch()
        } catch (e: SocketTimeoutException) {
            Outcome.Failed("timed out")
        } catch (e: IOException) {
            Outcome.Failed("offline or unreachable ($e)")
        }
        prefs.edit().putLong(KEY_LAST_CHECK, System.currentTimeMillis()).apply()
        val installed = BuildConfig.VERSION_NAME
        if (outcome is Outcome.Failed) {
            EventLog.log("update check ($source, installed $installed): ${outcome.reason}")
            return
        }
        val r = (outcome as Outcome.Found).release
        prefs.edit().putString(KEY_VERSION, r?.version?.toString()).putString(KEY_PAGE, r?.pageUrl)
            .putString(KEY_APK, r?.apk?.url).putLong(KEY_SIZE, r?.apk?.size ?: 0).putString(KEY_SHA256, r?.apk?.sha256).apply()
        val offer = Releases.offer(installed, r, dismissed())
        val line = when {
            r == null -> "no release"
            r.apk == null -> "v${r.version} has no .apk asset"
            Releases.offer(installed, r, null) == null -> "up to date (latest v${r.version})"
            offer == null -> "v${r.version} available, hidden by Not now"
            else -> "v${r.version} available"
        }
        EventLog.log("update check ($source, installed $installed): $line")
        publish(offer)
    }

    private fun fetch(): Outcome {
        val conn = URL(BuildConfig.UPDATE_API_URL).openConnection() as HttpURLConnection
        try {
            conn.connectTimeout = TIMEOUT_MS
            conn.readTimeout = TIMEOUT_MS
            conn.setRequestProperty("Accept", "application/vnd.github+json")
            conn.setRequestProperty("User-Agent", "orbit-companion/${BuildConfig.VERSION_NAME}")
            return when (val code = conn.responseCode) {
                200 -> Releases.parse(conn.inputStream.use(::readCapped))?.let { Outcome.Found(it) }
                    ?: Outcome.Failed("latest release unusable (bad JSON or tag not vX.Y.Z)")
                404 -> Outcome.Found(null)
                403, 429 -> Outcome.Failed("rate limited (HTTP $code)")
                else -> Outcome.Failed("HTTP $code")
            }
        } finally {
            conn.disconnect()
        }
    }

    private fun readCapped(input: InputStream): String {
        val out = ByteArrayOutputStream()
        val buf = ByteArray(8192)
        while (out.size() < MAX_BODY) {
            val n = input.read(buf)
            if (n < 0) break
            out.write(buf, 0, n)
        }
        return out.toString(Charsets.UTF_8.name())
    }

    private fun publish(offer: Release?) {
        if (offer?.version != _offer.value?.version) {
            // What went wrong with the last version says nothing about this one.
            synchronized(lock) { if (!_state.value.busy) _state.value = UpdateState.Offered }
        }
        _offer.value = offer
        if (offer == null) {
            nm.cancel(NOTIFICATION_ID)
            return
        }
        val version = offer.version.toString()
        if (prefs.getString(KEY_NOTIFIED, null) == version || !nm.areNotificationsEnabled()) return
        prefs.edit().putString(KEY_NOTIFIED, version).apply()
        notify("Orbit update available: v$version", "Installed ${BuildConfig.VERSION_NAME}. Open Orbit to update.")
    }

    private fun notify(title: String, text: String? = null) {
        val tap = PendingIntent.getActivity(
            context, 0, Intent(context, MainActivity::class.java).setAction(ACTION_UPDATE).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        ensureChannels(context)
        nm.notify(
            NOTIFICATION_ID,
            Notification.Builder(context, CHANNEL_UPDATES)
                .setSmallIcon(R.drawable.ic_orbit)
                .setContentTitle(title)
                .setContentText(text)
                .setContentIntent(tap)
                .setAutoCancel(true)
                .build(),
        )
    }

    /** Starts the offered update, or says that Orbit must be allowed to install apps first. */
    fun update() {
        val apk = _offer.value?.apk ?: return
        val a = Attempt()
        val retry: Boolean
        synchronized(lock) {
            val before = _state.value
            _state.value = before.after(UpdateEvent.Start(installer.allowed(), apk.size))
            if (before.busy || !_state.value.busy) return
            retry = before is UpdateState.Failed
            attempt = a
        }
        nm.cancel(NOTIFICATION_ID)
        worker.execute { run(a, retry) }
    }

    /** Applies [event] unless [a] is over; false if it is. */
    private fun post(a: Attempt, event: UpdateEvent): Boolean = synchronized(lock) {
        if (attempt !== a) return false
        _state.value = _state.value.after(event)
        if (!_state.value.busy) attempt = null
        true
    }

    private fun run(a: Attempt, retry: Boolean) {
        // The release may have been replaced since it was read.
        if (retry) check("retry")
        val apk = _offer.value?.apk
        if (apk == null) {
            post(a, UpdateEvent.Cancel)
            return
        }
        val failure = try {
            download(a, apk) ?: install(a, apk)
        } catch (e: RuntimeException) {
            EventLog.log("update: $e")
            UpdateFailure.INSTALL
        }
        if (failure != null) {
            installer.clean()
            fail(a, failure)
        }
    }

    /** Fetches and verifies the APK. */
    private fun download(a: Attempt, apk: Apk): UpdateFailure? {
        installer.clean()
        if (!installer.fits(apk.size)) return UpdateFailure.SPACE
        // Only a build made for a plain-HTTP test server downloads over one.
        val download = Download(apk.url, allowHttp = BuildConfig.UPDATE_API_URL.startsWith("http://"))
        synchronized(lock) {
            if (attempt !== a) return null
            a.download = download
        }
        val got = try {
            download.to(installer.file, apk.size) { post(a, UpdateEvent.Received(it, apk.size)) }
        } catch (e: IOException) {
            EventLog.log("update: download ended: $e")
            return UpdateFailure.NETWORK
        }
        EventLog.log("update: downloaded ${got.bytes} of ${apk.size} bytes, sha256 ${got.sha256}, expected ${apk.sha256}")
        UpdateChecks.download(apk, got.bytes, got.sha256)?.let { return it }
        val installed = installer.installed()
        val new = installer.downloaded()
        EventLog.log("update: installed $installed, downloaded $new")
        a.versionCode = new?.versionCode ?: 0
        return UpdateChecks.replacement(installed, new, intact = apk.sha256 != null)
    }

    private fun install(a: Attempt, apk: Apk): UpdateFailure? {
        if (!post(a, UpdateEvent.Downloaded)) return null
        return try {
            val session = installer.open(apk.size)
            a.session = session
            // Read by onReplaced in the next process.
            prefs.edit().putLong(KEY_INSTALLING, a.versionCode).commit()
            EventLog.log("update: installing version code ${a.versionCode} in session $session")
            installer.commit(session)
            installer.file.delete()
            null
        } catch (e: IOException) {
            EventLog.log("update: $e")
            UpdateFailure.INSTALL
        }
    }

    private fun fail(a: Attempt, failure: UpdateFailure) {
        if (!post(a, UpdateEvent.Failed(failure))) return
        EventLog.log("update failed: $failure")
        if (!Orbit.get(context).uiVisible) notify("Orbit could not update", failure.text)
    }

    /** Android's report on an install session. */
    fun onInstallStatus(intent: Intent) {
        val session = intent.getIntExtra(PackageInstaller.EXTRA_SESSION_ID, -1)
        val status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE)
        val message = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE)
        EventLog.log("update: session $session status $status" + message?.let { ", \"$it\"" }.orEmpty())
        val a = synchronized(lock) { attempt?.takeIf { it.session == session } } ?: return
        when (status) {
            PackageInstaller.STATUS_PENDING_USER_ACTION -> {
                @Suppress("DEPRECATION")
                a.confirmation = intent.getParcelableExtra(Intent.EXTRA_INTENT)
                post(a, UpdateEvent.Asked)
                if (!Orbit.get(context).uiVisible) notify("Orbit v${_offer.value?.version} is ready to install", "Open Orbit to confirm.")
            }
            PackageInstaller.STATUS_SUCCESS -> Unit // onReplaced follows
            else -> when (val outcome = UpdateChecks.result(status, message)) {
                is UpdateEvent.Failed -> fail(a, outcome.failure)
                else -> post(a, outcome)
            }
        }
    }

    /** Continues an update that waited for the user. [screen] must be in front. */
    fun resume(screen: Activity) {
        when (_state.value) {
            UpdateState.Disallowed -> if (installer.allowed()) update()
            UpdateState.Confirming -> if (synchronized(lock) { attempt?.confirmationShown } == false) confirm(screen)
            else -> Unit
        }
    }

    /** Opens Android's question whether to install. */
    fun confirm(screen: Activity) {
        val a = synchronized(lock) { attempt } ?: return
        a.confirmationShown = true
        nm.cancel(NOTIFICATION_ID)
        screen.startActivity(a.confirmation ?: return)
    }

    /** Opens the "install unknown apps" switch. Android may end this process when it is turned on. */
    fun openSwitch(screen: Activity) = screen.startActivity(installer.switchIntent())

    /** Waits for the switch again, for a screen that did so in a process that ended. */
    fun awaitSwitch() = synchronized(lock) {
        if (_offer.value != null) _state.value = _state.value.after(UpdateEvent.Start(allowed = false, size = 0))
    }

    fun cancel() {
        val a = synchronized(lock) {
            _state.value = _state.value.after(UpdateEvent.Cancel)
            if (_state.value != UpdateState.Offered) return
            attempt.also { attempt = null }
        }
        EventLog.log("update: cancelled")
        nm.cancel(NOTIFICATION_ID)
        a?.download?.cancel()
        worker.execute { installer.clean() }
    }

    /** Runs in the first process after the app was replaced, by whatever installed it. */
    fun onReplaced() {
        if (_offer.value == null) nm.cancel(NOTIFICATION_ID)
        val expected = prefs.getLong(KEY_INSTALLING, 0)
        prefs.edit().remove(KEY_INSTALLING).apply()
        if (expected != BuildConfig.VERSION_CODE.toLong()) return
        EventLog.log("updated to v${BuildConfig.VERSION_NAME}")
        prefs.edit().putBoolean(KEY_UPDATED, true).apply()
        _updated.value = true
        if (nm.areNotificationsEnabled()) notify("Orbit updated to v${BuildConfig.VERSION_NAME}")
    }

    fun acknowledgeUpdated() {
        prefs.edit().remove(KEY_UPDATED).apply()
        _updated.value = false
        nm.cancel(NOTIFICATION_ID)
    }

    /** Opens the offered APK in the browser, or the release page if nothing handles the APK link. */
    fun openInBrowser(from: Context) {
        val r = _offer.value ?: return
        val urls = listOfNotNull(r.apk?.url, r.pageUrl.takeIf { it.isNotEmpty() })
        val opened = urls.firstOrNull { url ->
            try {
                from.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                true
            } catch (e: ActivityNotFoundException) {
                false
            }
        }
        EventLog.log(if (opened != null) "update v${r.version}: opened $opened" else "update v${r.version}: no app can open the download")
        synchronized(lock) { _state.value = _state.value.after(UpdateEvent.Browser(opened != null)) }
    }

    /** Hides the offered version until a newer one is released. */
    fun dismiss() {
        val r = _offer.value ?: return
        prefs.edit().putString(KEY_DISMISSED, r.version.toString()).apply()
        EventLog.log("update v${r.version} dismissed")
        nm.cancel(NOTIFICATION_ID)
        _offer.value = null
        synchronized(lock) { _state.value = _state.value.after(UpdateEvent.Cancel) }
    }

    private fun dismissed() = prefs.getString(KEY_DISMISSED, null)

    private fun stored(): Release? {
        val version = prefs.getString(KEY_VERSION, null)?.let(Version::parse) ?: return null
        val url = prefs.getString(KEY_APK, null)
        val size = prefs.getLong(KEY_SIZE, 0)
        val apk = if (url != null && size > 0) Apk(url, size, prefs.getString(KEY_SHA256, null)) else null
        return Release(version, apk, prefs.getString(KEY_PAGE, null).orEmpty())
    }

    private sealed interface Outcome {
        /** A readable answer; null when the repository has no releases. */
        data class Found(val release: Release?) : Outcome
        data class Failed(val reason: String) : Outcome
    }

    companion object {
        const val ACTION_UPDATE = "dev.orbit.companion.UPDATE"
        val HOUR_MS = TimeUnit.HOURS.toMillis(1)
        val DAY_MS = TimeUnit.DAYS.toMillis(1)
        private const val NOTIFICATION_ID = 2
        private const val TIMEOUT_MS = 15_000
        private const val MAX_BODY = 1 shl 20
        private const val KEY_LAST_CHECK = "last_check"
        private const val KEY_VERSION = "latest_version"
        private const val KEY_APK = "latest_apk"
        private const val KEY_SIZE = "latest_size"
        private const val KEY_SHA256 = "latest_sha256"
        private const val KEY_PAGE = "latest_page"
        private const val KEY_DISMISSED = "dismissed_version"
        private const val KEY_NOTIFIED = "notified_version"
        private const val KEY_INSTALLING = "installing_version_code"
        private const val KEY_UPDATED = "updated"
        @Volatile private var instance: Updater? = null

        fun get(context: Context): Updater = instance ?: synchronized(this) {
            instance ?: Updater(context.applicationContext).also { instance = it }
        }
    }
}
