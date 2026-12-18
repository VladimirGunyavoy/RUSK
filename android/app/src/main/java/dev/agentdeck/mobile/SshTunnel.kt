package dev.agentdeck.mobile

import android.content.Context
import net.schmizz.keepalive.KeepAliveProvider
import net.schmizz.sshj.DefaultConfig
import net.schmizz.sshj.SSHClient
import net.schmizz.sshj.common.Buffer
import net.schmizz.sshj.connection.channel.direct.Parameters
import net.schmizz.sshj.transport.verification.HostKeyVerifier
import net.schmizz.sshj.userauth.password.PasswordUtils
import org.bouncycastle.jce.provider.BouncyCastleProvider
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.security.MessageDigest
import java.security.PublicKey
import java.security.Security
import android.util.Base64

enum class TState { STOPPED, CONNECTING, CONNECTED, RECONNECTING, ERROR, NEED_PASSPHRASE }

object TunnelState {
    @Volatile var state = TState.STOPPED; private set
    @Volatile var error: String? = null; private set
    private val handler = android.os.Handler(android.os.Looper.getMainLooper())
    private val listeners = java.util.concurrent.CopyOnWriteArrayList<(TState, String?) -> Unit>()
    fun set(s: TState, e: String?) {
        state = s; error = e
        handler.post { listeners.forEach { it(s, e) } }
    }
    fun listen(l: (TState, String?) -> Unit) { listeners.add(l); l(state, error) }
    fun unlisten(l: (TState, String?) -> Unit) { listeners.remove(l) }
}

private class HostKeyMismatch : Exception()
private class NeedPass : Exception()

/** Движок туннеля: ssh + локальный проброс 127.0.0.1:local_port -> remote. Переподключается сам. */
class SshTunnel(private val ctx: Context, private val onState: (TState, String?) -> Unit) {
    private val lock = Object()
    @Volatile private var running = false
    @Volatile private var client: SSHClient? = null
    @Volatile private var poke = false
    private var thread: Thread? = null

    fun start() {
        if (running) return
        running = true
        thread = Thread({ loop() }, "ssh-tunnel").also { it.isDaemon = true; it.start() }
    }

    fun stop() {
        running = false
        synchronized(lock) { lock.notifyAll() }
        closeClient()
        thread?.join(3000)
        thread = null
    }

    /** Разорвать текущее соединение и подключиться немедленно (кнопка, появление сети). */
    fun reconnectNow() {
        synchronized(lock) { poke = true; lock.notifyAll() }
        closeClient()
    }

    private fun closeClient() { runCatching { client?.disconnect() } }

    private fun waitFor(ms: Long) {
        val end = System.currentTimeMillis() + ms
        synchronized(lock) {
            while (running && !poke && System.currentTimeMillis() < end) lock.wait(500)
            poke = false
        }
    }

    private fun loop() {
        var attempt = 0
        val backoff = longArrayOf(1, 2, 5, 10, 30)
        while (running) {
            val deck = Store.deck(ctx); val key = Store.key(ctx)
            if (deck == null || key == null) {
                onState(TState.ERROR, "Нет настроек: импортируйте deck.json и ключ"); waitFor(60_000); continue
            }
            onState(if (attempt == 0) TState.CONNECTING else TState.RECONNECTING, null)
            var err: String
            try {
                serve(deck, key) { attempt = 0 }
                err = "Соединение потеряно"
            } catch (e: HostKeyMismatch) {
                onState(TState.ERROR, "Ключ сервера не совпадает"); waitFor(Long.MAX_VALUE / 4); attempt = 0; continue
            } catch (e: NeedPass) {
                onState(TState.NEED_PASSPHRASE, "Нужен пароль ключа"); waitFor(Long.MAX_VALUE / 4); continue
            } catch (e: Throwable) {
                err = if (e is Exception) describe(e) else Diag.redact("${e.javaClass.name}: ${e.message}")
                Diag.log(ctx, "tunnel: " + Diag.redact(e.javaClass.name + ": " + e.message + " | " + (e.cause?.javaClass?.name ?: "")))
            }
            if (!running) break
            onState(TState.RECONNECTING, err)
            waitFor(backoff[minOf(attempt, backoff.size - 1)] * 1000)
            attempt++
        }
        onState(TState.STOPPED, null)
    }

    // Не включаем в сообщение ничего, кроме класса ошибки и безобидного текста (никаких ключей/токенов).
    private fun describe(e: Exception): String {
        var t: Throwable = e
        while (t.cause != null && t.cause !== t) t = t.cause!!
        return when {
            t is java.net.UnknownHostException -> "Хост не найден (нет сети?)"
            t is java.net.ConnectException || t is java.net.SocketTimeoutException -> "Нет соединения с сервером"
            e is net.schmizz.sshj.userauth.UserAuthException -> "Ключ не принят сервером"
            else -> t.javaClass.simpleName + (t.message?.let { ": " + Diag.redact(it).take(80) } ?: "")
        }
    }

    private fun serve(deck: Deck, keyText: String, onUp: () -> Unit) {
        val cfg = DefaultConfig().apply { keepAliveProvider = KeepAliveProvider.KEEP_ALIVE }
        val c = SSHClient(cfg)
        client = c
        var mismatch = false
        var ss: ServerSocket? = null
        try {
            c.addHostKeyVerifier(object : HostKeyVerifier {
                override fun verify(hostname: String, port: Int, key: PublicKey): Boolean {
                    val blob = Buffer.PlainBuffer().putPublicKey(key).compactData
                    val fp = "SHA256:" + Base64.encodeToString(
                        MessageDigest.getInstance("SHA-256").digest(blob), Base64.NO_WRAP or Base64.NO_PADDING)
                    val ok = fp == deck.hostKeySha256.trimEnd('=')
                    if (!ok) mismatch = true
                    return ok
                }
                override fun findExistingAlgorithms(hostname: String, port: Int): List<String> = emptyList()
            })
            c.connectTimeout = 15_000
            c.timeout = 30_000
            try { c.connect(deck.sshHost, deck.sshPort) } catch (e: Exception) { if (mismatch) throw HostKeyMismatch(); throw e }
            c.connection.keepAlive.keepAliveInterval = 15

            val pass = Store.passphrase
            if (Store.isEncryptedKey(keyText) && pass == null) throw NeedPass()
            val finder = if (pass != null) PasswordUtils.createOneOff(pass.copyOf()) else null
            val kp = c.loadKeys(keyText, null, finder)
            c.authPublickey(deck.sshUser, kp)

            ss = ServerSocket().apply {
                reuseAddress = true
                bind(InetSocketAddress(InetAddress.getByName("127.0.0.1"), deck.localPort))   // только loopback
            }
            val fwd = c.newLocalPortForwarder(Parameters("127.0.0.1", deck.localPort, deck.remoteHost, deck.remotePort), ss)
            val ft = Thread({ runCatching { fwd.listen() } }, "ssh-forward").also { it.isDaemon = true; it.start() }
            onUp()
            onState(TState.CONNECTED, null)
            while (running && !poke && ft.isAlive && c.isConnected && c.isAuthenticated && c.transport.isRunning) {
                Thread.sleep(500)
            }
        } finally {
            runCatching { ss?.close() }
            runCatching { c.disconnect() }
            client = null
        }
    }

    companion object {
        init {
            // На Android есть урезанный системный "BC": подменяем полноценным (нужен ed25519).
            Security.removeProvider("BC")
            Security.insertProviderAt(BouncyCastleProvider(), 1)
        }
    }
}
