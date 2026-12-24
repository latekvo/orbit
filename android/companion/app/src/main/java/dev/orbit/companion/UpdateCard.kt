package dev.orbit.companion

import android.app.Activity
import android.content.Intent
import android.text.format.Formatter
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp

@Composable
fun UpdateCard(screen: Activity, updater: Updater, version: Version, state: UpdateState, openSettings: (Intent) -> Unit) {
    when (state) {
        UpdateState.Offered -> UpdateCard("Update available: v$version (installed ${BuildConfig.VERSION_NAME})") {
            Buttons("Update" to updater::update, "Not now" to updater::dismiss)
        }
        UpdateState.Disallowed -> UpdateCard("Update available: v$version (installed ${BuildConfig.VERSION_NAME})") {
            Small("Android first needs you to allow Orbit to install apps. Turn that on in Settings, then come back here.")
            Buttons("Open settings" to { openSettings(updater.switchIntent) }, "Cancel" to updater::cancel)
        }
        is UpdateState.Downloading -> UpdateCard("Downloading v$version") {
            LinearProgressIndicator(
                progress = { state.bytes.toFloat() / state.total }, modifier = Modifier.fillMaxWidth().padding(vertical = 4.dp),
            )
            Small("${Formatter.formatShortFileSize(screen, state.bytes)} of ${Formatter.formatShortFileSize(screen, state.total)}")
            Buttons("Cancel" to updater::cancel, quiet = true)
        }
        UpdateState.Installing -> UpdateCard("Installing v$version") {
            LinearProgressIndicator(Modifier.fillMaxWidth().padding(vertical = 4.dp))
            Small("Orbit closes to finish the update.")
        }
        UpdateState.Confirming -> UpdateCard("Installing v$version") {
            Small("Android asks you to confirm. Orbit then closes to finish the update.")
            Buttons("Continue" to { updater.confirm(screen) }, "Cancel" to updater::cancel)
        }
        is UpdateState.Failed -> UpdateCard("Update to v$version failed") {
            Small(state.failure.text)
            val browser = "Use browser" to { updater.openInBrowser(screen) }
            val dismiss = "Not now" to updater::dismiss
            if (state.failure == UpdateFailure.OTHER_KEY) Buttons(browser, dismiss) else Buttons("Try again" to updater::update, browser, dismiss)
            when (state.browser) {
                true -> Small(
                    "Downloading in your browser - open the file when it finishes to install. " +
                        "If Android asks, allow your browser to install apps.",
                )
                false -> Small("No browser could open the download. Get it from github.com/latekvo/orbit/releases.")
                null -> Unit
            }
        }
    }
}

@Composable
fun UpdatedCard(updater: Updater) = UpdateCard("Orbit was updated to v${BuildConfig.VERSION_NAME}") {
    Buttons("OK" to updater::acknowledgeUpdated, quiet = true)
}

@Composable
private fun UpdateCard(title: String, content: @Composable ColumnScope.() -> Unit) {
    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
            Text(title, fontWeight = FontWeight.Bold)
            content()
        }
    }
}

@Composable
private fun Small(text: String) = Text(text, style = MaterialTheme.typography.bodySmall)

/** The first button stands out, unless [quiet]; they wrap when the texts are too wide. */
@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun Buttons(vararg buttons: Pair<String, () -> Unit>, quiet: Boolean = false) {
    FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        buttons.forEachIndexed { i, (label, onClick) ->
            when {
                i > 0 -> TextButton(onClick) { Text(label) }
                quiet -> OutlinedButton(onClick) { Text(label) }
                else -> Button(onClick) { Text(label) }
            }
        }
    }
}
