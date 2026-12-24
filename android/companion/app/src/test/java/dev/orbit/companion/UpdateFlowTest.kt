package dev.orbit.companion

import android.content.pm.PackageInstaller
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class UpdateFlowTest {
    private val downloading = UpdateState.Downloading(5, 10)
    private val failed = UpdateState.Failed(UpdateFailure.NETWORK)
    private val states = listOf(
        UpdateState.Offered, UpdateState.Disallowed, downloading, UpdateState.Installing, UpdateState.Confirming, failed,
    )

    /** Checks [event] in every state: [expected] lists where it leads, and elsewhere it must change nothing. */
    private fun check(event: UpdateEvent, vararg expected: Pair<UpdateState, UpdateState>) {
        val map = expected.toMap()
        for (s in states) assertEquals("$event in $s", map[s] ?: s, s.after(event))
    }

    @Test
    fun startDownloadsOnceOrbitMayInstall() {
        val start = UpdateState.Downloading(0, 10)
        check(
            UpdateEvent.Start(allowed = true, size = 10),
            UpdateState.Offered to start, UpdateState.Disallowed to start, failed to start,
        )
        check(
            UpdateEvent.Start(allowed = false, size = 10),
            UpdateState.Offered to UpdateState.Disallowed, failed to UpdateState.Disallowed,
        )
    }

    @Test
    fun eachStepFollowsOnlyTheOneBefore() {
        check(UpdateEvent.Received(6, 12), downloading to UpdateState.Downloading(6, 12))
        check(UpdateEvent.Downloaded, downloading to UpdateState.Installing)
        check(UpdateEvent.Asked, UpdateState.Installing to UpdateState.Confirming)
    }

    @Test
    fun cancelWorksUntilAndroidInstalls() {
        check(
            UpdateEvent.Cancel,
            UpdateState.Disallowed to UpdateState.Offered, downloading to UpdateState.Offered,
            UpdateState.Confirming to UpdateState.Offered, failed to UpdateState.Offered,
        )
    }

    @Test
    fun decliningIsNoFailure() {
        check(
            UpdateEvent.Declined,
            downloading to UpdateState.Offered, UpdateState.Installing to UpdateState.Offered, UpdateState.Confirming to UpdateState.Offered,
        )
    }

    @Test
    fun onlyARunningUpdateFails() {
        val space = UpdateState.Failed(UpdateFailure.SPACE)
        check(
            UpdateEvent.Failed(UpdateFailure.SPACE),
            downloading to space, UpdateState.Installing to space, UpdateState.Confirming to space,
        )
    }

    @Test
    fun theBrowserIsForFailedUpdates() {
        check(UpdateEvent.Browser(true), failed to UpdateState.Failed(UpdateFailure.NETWORK, browser = true))
        check(UpdateEvent.Browser(false), failed to UpdateState.Failed(UpdateFailure.NETWORK, browser = false))
        assertEquals(UpdateState.Downloading(0, 1), failed.copy(browser = true).after(UpdateEvent.Start(allowed = true, size = 1)))
    }

    @Test
    fun aDownloadMustMatchTheAsset() {
        val asset = Apk("https://example.test/a.apk", 10, "aa")
        assertNull(UpdateChecks.download(asset, 10, "aa"))
        assertEquals(UpdateFailure.DAMAGED, UpdateChecks.download(asset, 10, "bb"))
        assertEquals(UpdateFailure.DAMAGED, UpdateChecks.download(asset, 9, "aa"))
        val withoutDigest = asset.copy(sha256 = null)
        assertNull(UpdateChecks.download(withoutDigest, 10, "bb"))
        assertEquals(UpdateFailure.DAMAGED, UpdateChecks.download(withoutDigest, 11, "bb"))
    }

    private val installed = AppIdentity("dev.orbit.companion", 200, setOf("key"))

    private fun replacement(apk: AppIdentity?, installed: AppIdentity = this.installed, intact: Boolean = true) =
        UpdateChecks.replacement(installed, apk, intact)

    @Test
    fun onlyANewerOrbitFromTheSameSignerReplacesIt() {
        val newer = installed.copy(versionCode = 201)
        assertNull(replacement(newer))
        assertEquals(UpdateFailure.NOT_NEWER, replacement(installed))
        assertEquals(UpdateFailure.NOT_NEWER, replacement(installed.copy(versionCode = 199)))
        assertEquals(UpdateFailure.NOT_ORBIT, replacement(newer.copy(packageName = "dev.orbit.sample")))
        assertEquals(UpdateFailure.OTHER_KEY, replacement(newer.copy(signers = setOf("other"))))
        assertEquals(UpdateFailure.OTHER_KEY, replacement(newer.copy(signers = emptySet())))
        assertEquals(UpdateFailure.OTHER_KEY, replacement(newer, installed = installed.copy(signers = emptySet())))
        // A debug build is told about its key, not its version.
        assertEquals(UpdateFailure.OTHER_KEY, replacement(installed.copy(signers = setOf("other"))))
    }

    @Test
    fun aRotatedKeyVouchesForTheOldOne() {
        assertNull(replacement(installed.copy(versionCode = 201, signers = setOf("key", "new key"))))
    }

    @Test
    fun anUnreadableApkIsDamagedUnlessItsDigestMatched() {
        assertEquals(UpdateFailure.DAMAGED, replacement(null, intact = false))
        assertEquals(UpdateFailure.INCOMPATIBLE, replacement(null, intact = true))
    }

    @Test
    fun installerStatusesBecomeReasons() {
        val expected = mapOf(
            PackageInstaller.STATUS_FAILURE to UpdateFailure.INSTALL,
            PackageInstaller.STATUS_FAILURE_BLOCKED to UpdateFailure.BLOCKED,
            PackageInstaller.STATUS_FAILURE_INVALID to UpdateFailure.DAMAGED,
            PackageInstaller.STATUS_FAILURE_CONFLICT to UpdateFailure.OTHER_KEY,
            PackageInstaller.STATUS_FAILURE_STORAGE to UpdateFailure.SPACE,
            PackageInstaller.STATUS_FAILURE_INCOMPATIBLE to UpdateFailure.INCOMPATIBLE,
            PackageInstaller.STATUS_FAILURE_TIMEOUT to UpdateFailure.INSTALL,
            99 to UpdateFailure.INSTALL,
        )
        for ((status, failure) in expected) assertEquals("$status", UpdateEvent.Failed(failure), UpdateChecks.result(status, null))
    }

    @Test
    fun abortedIsTheUsersNoUnlessVerificationRefused() {
        val aborted = PackageInstaller.STATUS_FAILURE_ABORTED
        assertEquals(UpdateEvent.Declined, UpdateChecks.result(aborted, "INSTALL_FAILED_ABORTED: User rejected permissions"))
        assertEquals(UpdateEvent.Declined, UpdateChecks.result(aborted, null))
        assertEquals(
            UpdateEvent.Failed(UpdateFailure.BLOCKED),
            UpdateChecks.result(aborted, "INSTALL_FAILED_VERIFICATION_FAILURE: Install not allowed"),
        )
    }
}
