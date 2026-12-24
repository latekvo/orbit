package dev.orbit.protocol

import java.io.BufferedOutputStream
import java.io.InputStream
import java.io.OutputStream
import java.net.Socket

class SocketByteStream(val socket: Socket) : ByteStream {
    init {
        // By default the kernel takes seconds of sound (spec 5.4), and what it holds can be neither dropped nor overtaken.
        socket.sendBufferSize = SEND_BUFFER_BYTES
    }

    override val input: InputStream = socket.getInputStream()
    override val output: OutputStream = BufferedOutputStream(socket.getOutputStream())

    override fun close() = socket.close()

    private companion object {
        /** Linux doubles it for its own overhead: it takes about 200 ms of sound. */
        const val SEND_BUFFER_BYTES = 32 * 1024
    }
}
