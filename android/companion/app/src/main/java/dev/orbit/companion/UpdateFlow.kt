package dev.orbit.companion

import android.content.pm.PackageInstaller

/** How far the offered update is. */
sealed interface UpdateState {
    data object Offered : UpdateState

    /** Android's "install unknown apps" switch is off for Orbit. */
    data object Disallowed : UpdateState
    data class Downloading(val bytes: Long, val total: Long) : UpdateState
    data object Installing : UpdateState

    /** Android waits for the user to confirm. */
    data object Confirming : UpdateState

    /** [browser] tells whether an app opened the download in its place; null if not tried. */
    data class Failed(val failure: UpdateFailure, val browser: Boolean? = null) : UpdateState

    val busy: Boolean get() = this is Downloading || this is Installing || this is Confirming
}

sealed interface UpdateEvent {
    /** The user wants the update; [allowed] is the "install unknown apps" switch. */
    data class Start(val allowed: Boolean, val size: Long) : UpdateEvent
    data class Received(val bytes: Long, val total: Long) : UpdateEvent
    data object Downloaded : UpdateEvent

    /** Android wants the user's confirmation. */
    data object Asked : UpdateEvent

    /** The user answered Android with no. */
    data object Declined : UpdateEvent
    data class Failed(val failure: UpdateFailure) : UpdateEvent

    /** Orbit's own Cancel. */
    data object Cancel : UpdateEvent
    data class Browser(val opened: Boolean) : UpdateEvent
}

/** The state after [event]; events that do not fit the state leave it as it is. */
fun UpdateState.after(event: UpdateEvent): UpdateState = when (event) {
    is UpdateEvent.Start -> when {
        busy -> this
        event.allowed -> UpdateState.Downloading(0, event.size)
        else -> UpdateState.Disallowed
    }
    is UpdateEvent.Received -> if (this is UpdateState.Downloading) UpdateState.Downloading(event.bytes, event.total) else this
    UpdateEvent.Downloaded -> if (this is UpdateState.Downloading) UpdateState.Installing else this
    UpdateEvent.Asked -> if (this is UpdateState.Installing) UpdateState.Confirming else this
    UpdateEvent.Declined -> if (busy) UpdateState.Offered else this
    is UpdateEvent.Failed -> if (busy) UpdateState.Failed(event.failure) else this
    UpdateEvent.Cancel -> if (this is UpdateState.Installing) this else UpdateState.Offered
    is UpdateEvent.Browser -> if (this is UpdateState.Failed) copy(browser = event.opened) else this
}

enum class UpdateFailure(val text: String) {
    NETWORK("The download failed. Check the connection and try again."),
    SPACE("There is not enough free space on the phone."),
    DAMAGED("The downloaded file is damaged."),
    NOT_ORBIT("The downloaded file is not Orbit."),
    OTHER_KEY(
        "This build of Orbit cannot update itself: it is signed with a different key than the release. " +
            "Uninstall it, then install the release.",
    ),
    NOT_NEWER("The downloaded version is not newer than the installed one."),
    INCOMPATIBLE("The new version does not work on this phone."),
    BLOCKED("The phone blocked the installation."),
    INSTALL("Android could not install the update."),
}

/** An installed app or an APK; [signers] are the SHA-256 of the certificates that vouch for it. */
data class AppIdentity(val packageName: String, val versionCode: Long, val signers: Set<String>)

object UpdateChecks {
    /** What is wrong with a download of [size] bytes with [sha256] for [asset], if anything. */
    fun download(asset: Apk, size: Long, sha256: String): UpdateFailure? =
        UpdateFailure.DAMAGED.takeIf { size != asset.size || (asset.sha256 != null && sha256 != asset.sha256) }

    /**
     * Why [apk] must not replace [installed], if so. [apk] is null when Android cannot read the
     * file, which for an [intact] one means that it needs another Android version.
     */
    fun replacement(installed: AppIdentity, apk: AppIdentity?, intact: Boolean): UpdateFailure? = when {
        apk == null -> if (intact) UpdateFailure.INCOMPATIBLE else UpdateFailure.DAMAGED
        apk.packageName != installed.packageName -> UpdateFailure.NOT_ORBIT
        installed.signers.isEmpty() || !apk.signers.containsAll(installed.signers) -> UpdateFailure.OTHER_KEY
        apk.versionCode <= installed.versionCode -> UpdateFailure.NOT_NEWER
        else -> null
    }

    /** What a final, unsuccessful [PackageInstaller] status means. */
    fun result(status: Int, message: String?): UpdateEvent = when (status) {
        // Also what Android reports when its app verification (e.g. Play Protect) refuses.
        PackageInstaller.STATUS_FAILURE_ABORTED ->
            if (message.orEmpty().contains("VERIFICATION")) UpdateEvent.Failed(UpdateFailure.BLOCKED) else UpdateEvent.Declined
        PackageInstaller.STATUS_FAILURE_BLOCKED -> UpdateEvent.Failed(UpdateFailure.BLOCKED)
        PackageInstaller.STATUS_FAILURE_CONFLICT -> UpdateEvent.Failed(UpdateFailure.OTHER_KEY)
        PackageInstaller.STATUS_FAILURE_INCOMPATIBLE -> UpdateEvent.Failed(UpdateFailure.INCOMPATIBLE)
        PackageInstaller.STATUS_FAILURE_INVALID -> UpdateEvent.Failed(UpdateFailure.DAMAGED)
        PackageInstaller.STATUS_FAILURE_STORAGE -> UpdateEvent.Failed(UpdateFailure.SPACE)
        else -> UpdateEvent.Failed(UpdateFailure.INSTALL)
    }
}
