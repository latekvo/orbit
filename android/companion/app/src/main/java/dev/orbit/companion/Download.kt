package dev.orbit.companion

import dev.orbit.protocol.toHex
import java.io.File
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest
import kotlin.concurrent.thread

/** One download of [url], which must be HTTPS unless [allowHttp]. */
class Download(private val url: String, private val allowHttp: Boolean) {
    @Volatile private var connection: HttpURLConnection? = null
    @Volatile private var cancelled = false

    data class Result(val bytes: Long, val sha256: String)

    /** Writes at least [size] bytes to [file], and little more. A lost, stalled or cancelled download throws. */
    fun to(file: File, size: Long, onProgress: (Long) -> Unit): Result {
        if (!allowHttp && !url.startsWith("https://", ignoreCase = true)) throw IOException("not HTTPS: $url")
        // Follows redirects between hosts, but never from HTTPS to HTTP.
        val conn = URL(url).openConnection() as HttpURLConnection
        connection = conn
        try {
            if (cancelled) throw IOException("cancelled")
            conn.connectTimeout = CONNECT_TIMEOUT_MS
            conn.readTimeout = READ_TIMEOUT_MS
            conn.setRequestProperty("User-Agent", "orbit-companion/${BuildConfig.VERSION_NAME}")
            conn.setRequestProperty("Accept-Encoding", "identity")
            if (conn.responseCode != 200) throw IOException("HTTP ${conn.responseCode} from ${conn.url.host}")
            val digest = MessageDigest.getInstance("SHA-256")
            var bytes = 0L
            conn.inputStream.use { input ->
                file.outputStream().use { output ->
                    val buf = ByteArray(BUFFER)
                    while (bytes <= size) {
                        val n = input.read(buf)
                        if (cancelled) throw IOException("cancelled")
                        if (n < 0) break
                        output.write(buf, 0, n)
                        digest.update(buf, 0, n)
                        bytes += n
                        onProgress(bytes)
                    }
                }
            }
            if (bytes < size) throw IOException("ended after $bytes of $size bytes")
            return Result(bytes, digest.digest().toHex())
        } finally {
            conn.disconnect()
        }
    }

    /** Makes [to] throw soon, also when it waits for the network. */
    fun cancel() {
        cancelled = true
        // Closing a connection is network access, which the main thread must not do.
        thread(name = "orbit-update-cancel") { runCatching { connection?.disconnect() } }
    }

    private companion object {
        const val CONNECT_TIMEOUT_MS = 15_000
        const val READ_TIMEOUT_MS = 30_000
        const val BUFFER = 64 * 1024
    }
}
