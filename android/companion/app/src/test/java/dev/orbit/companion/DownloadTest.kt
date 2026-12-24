package dev.orbit.companion

import org.junit.After
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.IOException
import java.net.InetAddress
import java.net.ServerSocket
import java.net.Socket
import kotlin.concurrent.thread

class DownloadTest {
    @get:Rule val folder = TemporaryFolder()
    private val server = ServerSocket(0, 50, InetAddress.getLoopbackAddress())
    private val url = "http://127.0.0.1:${server.localPort}/orbit.apk"
    private val body = ByteArray(200_000) { (it * 31).toByte() }
    private lateinit var respond: (path: String, Socket) -> Unit

    @Before
    fun serve() {
        thread(isDaemon = true) {
            while (!server.isClosed) {
                val s = runCatching { server.accept() }.getOrNull() ?: break
                s.use {
                    val request = it.getInputStream().bufferedReader()
                    val path = request.readLine().split(' ')[1]
                    while (request.readLine().isNotEmpty()) Unit
                    respond(path, it)
                }
            }
        }
    }

    @After fun stop() = server.close()

    private fun Socket.send(head: String, content: ByteArray = ByteArray(0)) =
        getOutputStream().run { write("HTTP/1.1 $head\r\nConnection: close\r\n\r\n".toByteArray()); write(content); flush() }

    private val file by lazy { folder.newFile() }

    private fun fetch(url: String = this.url, allowHttp: Boolean = true, progress: (Long) -> Unit = {}) =
        Download(url, allowHttp).to(file, body.size.toLong(), progress)

    @Test
    fun followsARedirectAndHashesWhatItSaved() {
        respond = { path, s ->
            if (path == "/orbit.apk") s.send("302 Found\r\nLocation: /real\r\nContent-Length: 0") else s.send("200 OK\r\nContent-Length: ${body.size}", body)
        }
        val seen = mutableListOf<Long>()
        val result = fetch { seen += it }
        assertEquals(Download.Result(200_000, "e549418eeef3da47ab5767c03c69bbc1766704860f400b13f9f90bc22942fe80"), result)
        assertArrayEquals(body, file.readBytes())
        assertEquals(200_000L, seen.last())
        assertEquals(seen.sorted(), seen)
    }

    @Test
    fun plainHttpIsRefusedUnlessAllowed() {
        var asked = false
        respond = { _, s -> asked = true; s.send("200 OK\r\nContent-Length: 0") }
        assertThrows(IOException::class.java) { fetch(allowHttp = false) }
        assertEquals(false, asked)
    }

    @Test
    fun anErrorPageIsNotTheFile() {
        respond = { _, s -> s.send("404 Not Found\r\nContent-Length: 9", "Not Found".toByteArray()) }
        val e = assertThrows(IOException::class.java) { fetch() }
        assertEquals("HTTP 404 from 127.0.0.1", e.message)
    }

    @Test
    fun aConnectionCutMidwayThrows() {
        respond = { _, s -> s.send("200 OK\r\nContent-Length: ${body.size}", body.copyOf(150_000)) }
        val e = assertThrows(IOException::class.java) { fetch() }
        assertEquals("ended after 150000 of 200000 bytes", e.message)
    }

    @Test
    fun stopsSoonAfterTheExpectedSize() {
        respond = { _, s -> runCatching { s.send("200 OK"); repeat(100) { s.getOutputStream().write(body) } } }
        val result = fetch()
        assertTrue("${result.bytes}", result.bytes in 200_001..300_000)
    }

    @Test
    fun cancelEndsARunningDownload() {
        respond = { _, s ->
            s.send("200 OK\r\nContent-Length: ${body.size}")
            runCatching { for (b in body) { s.getOutputStream().write(b.toInt()); Thread.sleep(1) } }
        }
        val download = Download(url, allowHttp = true)
        val e = assertThrows(IOException::class.java) { download.to(file, body.size.toLong()) { download.cancel() } }
        assertEquals("cancelled", e.message)
        assertTrue("${file.length()}", file.length() < body.size)
    }

    @Test
    fun aDownloadCancelledBeforeItStartsAsksForNothing() {
        var asked = false
        respond = { _, s -> asked = true; s.send("200 OK\r\nContent-Length: ${body.size}", body) }
        val download = Download(url, allowHttp = true).apply { cancel() }
        assertThrows(IOException::class.java) { download.to(file, body.size.toLong()) {} }
        assertEquals(false, asked)
    }
}
