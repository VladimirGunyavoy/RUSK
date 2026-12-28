package dev.agentdeck.mobile

import org.json.JSONObject

/**
 * QR от android/phone_qr.py: поля deck.json плюс "rusk":1 и "key" — base64-тело OpenSSH-ключа ed25519 без пароля.
 * Содержимое секретно: не логировать и не включать в тексты ошибок.
 */
object QrPayload {
    private val FIELDS = listOf("ssh_host", "ssh_port", "ssh_user", "host_key_sha256", "remote_host", "remote_port", "local_port", "token")

    /** Возвращает (deck.json, приватный ключ в формате OpenSSH) или бросает IllegalArgumentException. */
    fun parse(text: String): Pair<String, String> {
        require(text.length < 4000) { BAD }
        val j = try { JSONObject(text) } catch (e: Exception) { throw IllegalArgumentException(BAD) }
        require(j.optInt("rusk") == 1) { BAD }
        val body = j.optString("key")
        require(body.length in 100..1000 && Regex("[A-Za-z0-9+/]+={0,2}").matches(body) && isPlainEd25519(body)) {
            "QR: ключ не похож на ed25519 без пароля"
        }
        val deck = JSONObject()
        for (f in FIELDS) if (j.has(f)) deck.put(f, j.get(f))
        Deck.parse(deck.toString())
        val pem = "-----BEGIN OPENSSH PRIVATE KEY-----\n" + body.chunked(70).joinToString("\n") +
            "\n-----END OPENSSH PRIVATE KEY-----\n"
        return deck.toString() to pem
    }

    private const val BAD = "Это не QR-код настройки RUSK"

    /** openssh-key-v1: cipher "none", kdf "none", "", один ключ типа ssh-ed25519. */
    private fun isPlainEd25519(body: String): Boolean = try {
        val b = java.nio.ByteBuffer.wrap(java.util.Base64.getDecoder().decode(body))
        fun bytes(n: Int) = ByteArray(n).also { b.get(it) }
        fun str(): ByteArray { val n = b.int; require(n in 0..b.remaining()); return bytes(n) }
        fun text() = String(str(), Charsets.US_ASCII)
        String(bytes(15), Charsets.US_ASCII) == "openssh-key-v1\u0000" &&
            text() == "none" && text() == "none" && str().isEmpty() && b.int == 1 &&
            java.nio.ByteBuffer.wrap(str()).let { pub ->
                val n = pub.int
                n == 11 && String(ByteArray(n).also { pub.get(it) }, Charsets.US_ASCII) == "ssh-ed25519"
            } &&
            str().size >= 100 && !b.hasRemaining()   // приватная часть на месте и не обрезана
    } catch (e: Exception) { false }
}
