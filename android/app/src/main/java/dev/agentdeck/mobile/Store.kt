package dev.agentdeck.mobile

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import org.json.JSONObject
import java.io.File
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/** deck.json (содержит токен) и ключ SSH лежат в filesDir только в зашифрованном виде (AES-GCM, ключ в Android Keystore). */
data class Deck(
    val sshHost: String, val sshPort: Int, val sshUser: String, val hostKeySha256: String,
    val remoteHost: String, val remotePort: Int, val localPort: Int, val token: String,
) {
    /** Для экрана настроек: токен не показываем. */
    fun summary(): String = buildString {
        appendLine("ssh_host: $sshHost")
        appendLine("ssh_port: $sshPort")
        appendLine("ssh_user: $sshUser")
        appendLine("host_key_sha256: ${hostKeySha256.take(14)}…")
        appendLine("remote: $remoteHost:$remotePort")
        appendLine("local_port: $localPort")
        append("token: задан (${token.length} симв., скрыт)")
    }

    companion object {
        fun parse(text: String): Deck {
            val j = try { JSONObject(text) } catch (e: Exception) { throw IllegalArgumentException("deck.json: не JSON") }
            fun port(k: String, def: Int?): Int {
                val v = if (j.has(k)) j.optInt(k, -1) else def ?: throw IllegalArgumentException("deck.json: нет поля $k")
                require(v in 1..65535) { "deck.json: $k вне диапазона" }
                return v
            }
            fun str(k: String, def: String? = null): String {
                val v = j.optString(k, "").ifEmpty { def ?: throw IllegalArgumentException("deck.json: нет поля $k") }
                return v
            }
            val fp = str("host_key_sha256")
            require(fp.startsWith("SHA256:")) { "deck.json: host_key_sha256 должен быть вида SHA256:…" }
            val token = str("token")
            require(Regex("[A-Za-z0-9_-]+").matches(token)) { "deck.json: токен содержит недопустимые символы" }
            return Deck(
                str("ssh_host"), port("ssh_port", 22), str("ssh_user"), fp,
                str("remote_host", "127.0.0.1"), port("remote_port", 8765), port("local_port", 8765), token,
            )
        }
    }
}

object Store {
    private const val ALIAS = "agentdeck_master"
    private const val F_DECK = "deck.enc"
    private const val F_KEY = "key.enc"

    @Volatile var passphrase: CharArray? = null   // только в памяти процесса, на диск не пишется

    private fun dir(ctx: Context) = File(ctx.filesDir, "secure").apply { mkdirs() }

    private fun masterKey(): SecretKey {
        val ks = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        (ks.getKey(ALIAS, null) as? SecretKey)?.let { return it }
        val g = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
        g.init(
            KeyGenParameterSpec.Builder(ALIAS, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256).build()
        )
        return g.generateKey()
    }

    private fun put(ctx: Context, name: String, data: ByteArray) {
        val c = Cipher.getInstance("AES/GCM/NoPadding")
        c.init(Cipher.ENCRYPT_MODE, masterKey())
        val out = byteArrayOf(c.iv.size.toByte()) + c.iv + c.doFinal(data)
        val tmp = File(dir(ctx), "$name.tmp")
        tmp.writeBytes(out)
        check(tmp.renameTo(File(dir(ctx), name))) { "не удалось сохранить файл" }
    }

    private fun get(ctx: Context, name: String): ByteArray? {
        val f = File(dir(ctx), name)
        if (!f.exists()) return null
        return try {
            val b = f.readBytes()
            val n = b[0].toInt()
            val c = Cipher.getInstance("AES/GCM/NoPadding")
            c.init(Cipher.DECRYPT_MODE, masterKey(), GCMParameterSpec(128, b, 1, n))
            c.doFinal(b, 1 + n, b.size - 1 - n)
        } catch (e: Exception) { null }
    }

    fun save(ctx: Context, deck: String, key: String) {
        Deck.parse(deck)
        put(ctx, F_DECK, deck.toByteArray()); put(ctx, F_KEY, key.toByteArray())
    }

    fun deck(ctx: Context): Deck? = get(ctx, F_DECK)?.let { runCatching { Deck.parse(String(it)) }.getOrNull() }
    fun key(ctx: Context): String? = get(ctx, F_KEY)?.let { String(it) }
    fun hasConfig(ctx: Context) = deck(ctx) != null && key(ctx) != null

    fun reset(ctx: Context) {
        dir(ctx).deleteRecursively(); passphrase = null
        runCatching { KeyStore.getInstance("AndroidKeyStore").apply { load(null) }.deleteEntry(ALIAS) }
    }

    private fun prefs(ctx: Context) = ctx.getSharedPreferences("prefs", Context.MODE_PRIVATE)
    fun keepBackground(ctx: Context) = prefs(ctx).getBoolean("keep_bg", true)
    fun setKeepBackground(ctx: Context, v: Boolean) = prefs(ctx).edit().putBoolean("keep_bg", v).apply()

    /** OpenSSH-ключ зашифрован, если cipher != none. PEM — по заголовку. */
    fun isEncryptedKey(text: String): Boolean {
        if (text.contains("ENCRYPTED")) return true
        if (!text.contains("BEGIN OPENSSH PRIVATE KEY")) return false
        return try {
            val body = text.lines().filter { !it.startsWith("-----") }.joinToString("")
            val b = android.util.Base64.decode(body, android.util.Base64.DEFAULT)
            val off = "openssh-key-v1".length + 1
            val len = ((b[off].toInt() and 255) shl 24) or ((b[off + 1].toInt() and 255) shl 16) or
                ((b[off + 2].toInt() and 255) shl 8) or (b[off + 3].toInt() and 255)
            String(b, off + 4, len) != "none"
        } catch (e: Exception) { false }
    }
}
