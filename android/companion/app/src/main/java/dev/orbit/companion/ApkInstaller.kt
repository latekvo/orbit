package dev.orbit.companion

import android.annotation.SuppressLint
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInfo
import android.content.pm.PackageInstaller
import android.content.pm.PackageManager
import android.content.pm.Signature
import android.net.Uri
import android.os.Build
import android.os.storage.StorageManager
import android.provider.Settings
import dev.orbit.protocol.sha256
import dev.orbit.protocol.toHex
import java.io.File

/** Orbit's side of Android's package installer, for replacing Orbit with a newer APK. */
class ApkInstaller(private val context: Context) {
    private val pm = context.packageManager
    private val installer = pm.packageInstaller
    private val dir = File(context.cacheDir, "update")

    /** Where the APK is downloaded to. */
    val file = File(dir, "orbit.apk")

    /** Android's "install unknown apps" switch for Orbit. */
    fun allowed(): Boolean = pm.canRequestPackageInstalls()

    fun switchIntent() = Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:${context.packageName}"))

    /** Removes the download and the install sessions, except those the user may be confirming if [keepCommitted]. */
    fun clean(keepCommitted: Boolean = false) {
        dir.deleteRecursively()
        installer.mySessions.filterNot { keepCommitted && it.isCommitted }.forEach { s ->
            runCatching { installer.abandonSession(s.sessionId) }.onSuccess { EventLog.log("update: dropped install session ${s.sessionId}") }
        }
    }

    /** Whether the download, the installer's copy of it and the code compiled from it fit on the phone. */
    fun fits(size: Long): Boolean {
        dir.mkdirs()
        val storage = context.getSystemService(StorageManager::class.java)
        return storage.getAllocatableBytes(storage.getUuidForPath(dir)) >= 3 * size
    }

    fun installed(): AppIdentity {
        val info = pm.getPackageInfo(context.packageName, PackageManager.GET_SIGNING_CERTIFICATES)
        return identity(info, info.signingInfo?.apkContentsSigners)
    }

    /** The APK in [file]; null if Android cannot read it or its signature does not match its content. */
    @Suppress("DEPRECATION")
    @SuppressLint("PackageManagerGetSignatures") // API 29 reads an APK's certificates only with the old flag
    fun downloaded(): AppIdentity? {
        val info = pm.getPackageArchiveInfo(file.path, PackageManager.GET_SIGNING_CERTIFICATES or PackageManager.GET_SIGNATURES) ?: return null
        // The history holds the current key and those it was rotated from; it is null with several signers.
        return identity(info, info.signingInfo?.let { it.signingCertificateHistory ?: it.apkContentsSigners })
    }

    private fun identity(info: PackageInfo, certificates: Array<Signature>?) =
        AppIdentity(info.packageName, info.longVersionCode, certificates.orEmpty().map { sha256(it.toByteArray()).toHex() }.toSet())

    /** Opens an install session for an APK of [size] bytes. */
    fun open(size: Long): Int {
        val params = PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL)
        params.setAppPackageName(context.packageName)
        params.setSize(size)
        params.setInstallReason(PackageManager.INSTALL_REASON_USER)
        if (Build.VERSION.SDK_INT >= 31) params.setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED)
        return installer.createSession(params)
    }

    /** Hands [file] to Android, which reports to [InstallReceiver] and ends this process to replace the app. */
    fun commit(session: Int) {
        // Android fills in the outcome, so the intent must be mutable.
        val mutable = if (Build.VERSION.SDK_INT >= 31) PendingIntent.FLAG_MUTABLE else 0
        val report = PendingIntent.getBroadcast(
            context, session, Intent(context, InstallReceiver::class.java), PendingIntent.FLAG_UPDATE_CURRENT or mutable,
        )
        installer.openSession(session).use { s ->
            s.openWrite("orbit.apk", 0, file.length()).use { out ->
                file.inputStream().use { it.copyTo(out) }
                s.fsync(out)
            }
            s.commit(report.intentSender)
        }
    }
}

/** Android's reports on an install session. */
class InstallReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) = Updater.get(context).onInstallStatus(intent)
}
