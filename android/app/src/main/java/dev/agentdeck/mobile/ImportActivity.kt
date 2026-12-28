package dev.agentdeck.mobile

import android.app.Activity
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.text.InputType
import android.widget.EditText
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import com.journeyapps.barcodescanner.ScanContract
import com.journeyapps.barcodescanner.ScanOptions

/** Экран «Импорт настроек»: QR-код с хаба или два файла (deck.json и приватный ключ) через SAF. */
class ImportActivity : AppCompatActivity() {
    private lateinit var status: TextView

    private val picker = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { r ->
        if (r.resultCode != Activity.RESULT_OK) return@registerForActivityResult
        val uris = mutableListOf<Uri>()
        r.data?.clipData?.let { c -> for (i in 0 until c.itemCount) uris += c.getItemAt(i).uri }
        r.data?.data?.let { uris += it }
        handle(uris)
    }

    private val scanner = registerForActivityResult(ScanContract()) { r ->
        val t = r.contents
        if (t != null) handleQr(t)
        else if (r.originalIntent?.hasExtra("MISSING_CAMERA_PERMISSION") == true)
            status.text = "Нет доступа к камере: разрешите его в настройках приложения или импортируйте файлы."
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(page {
            text("Импорт настроек", 22f)
            text("Проще всего: запустите на хабе android/phone_qr.py и наведите камеру на QR-код в терминале.")
            button("Сканировать QR") {
                scanner.launch(ScanOptions().setDesiredBarcodeFormats(ScanOptions.QR_CODE).setPrompt("QR-код из терминала хаба")
                    .setBeepEnabled(false).setBarcodeImageEnabled(false).setOrientationLocked(false))
            }
            text("Запасной способ: выберите ДВА файла одним выбором: deck.json и приватный ключ id_ed25519 (OpenSSH, лучше без пароля). " +
                "Содержимое копируется в защищённое хранилище приложения.")
            button("Выбрать файлы") {
                picker.launch(Intent(Intent.ACTION_OPEN_DOCUMENT).apply {
                    addCategory(Intent.CATEGORY_OPENABLE); type = "*/*"; putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true)
                })
            }
            status = text("")
        })
    }

    /** Содержимое QR секретно: не логируется и не показывается. */
    private fun handleQr(t: String) {
        val (deck, key) = try { QrPayload.parse(t) } catch (e: Exception) {
            status.text = (e as? IllegalArgumentException)?.message ?: "QR: неверные настройки"; return
        }
        val d = Deck.parse(deck)
        AlertDialog.Builder(this).setTitle("Подключить этот хаб?")
            .setMessage("${d.sshUser}@${d.sshHost}:${d.sshPort}")
            .setPositiveButton("Подключить") { _, _ -> Store.passphrase = null; finish(deck, key, fromQr = true) }
            .setNegativeButton("Отмена", null).show()
    }

    private fun read(u: Uri): String? = runCatching {
        contentResolver.openInputStream(u)!!.use { it.readBytes().also { b -> require(b.size < 200_000) }.toString(Charsets.UTF_8) }
    }.getOrNull()

    private fun handle(uris: List<Uri>) {
        var deck: String? = null; var key: String? = null
        for (u in uris) {
            val t = read(u) ?: continue
            when {
                t.contains("PRIVATE KEY") -> key = t
                t.trimStart().startsWith("{") -> deck = t
            }
        }
        if (deck == null || key == null) { status.text = "Нужны оба файла: deck.json и приватный ключ."; return }
        try { Deck.parse(deck) } catch (e: IllegalArgumentException) { status.text = e.message; return }
        if (Store.isEncryptedKey(key)) {
            val d = deck; val k = key
            val et = EditText(this).apply { inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD; hint = "Пароль ключа" }
            AlertDialog.Builder(this).setTitle("Ключ зашифрован").setMessage("Пароль не сохраняется на диск и нужен после каждого запуска приложения.")
                .setView(et).setCancelable(false)
                .setPositiveButton("OK") { _, _ -> Store.passphrase = et.text.toString().toCharArray(); finish(d, k) }
                .setNegativeButton("Отмена", null).show()
        } else finish(deck, key)
    }

    private fun finish(deck: String, key: String, fromQr: Boolean = false) {
        try { Store.save(this, deck, key) } catch (e: Exception) { status.text = "Не удалось сохранить: ${e.javaClass.simpleName}"; return }
        TunnelService.reconnect(this)
        AlertDialog.Builder(this).setTitle("Готово")
            .setMessage(if (fromQr) "Настройки получены. Нажмите Enter в терминале хаба, чтобы убрать QR-код с экрана."
                else "Настройки импортированы. Удалите исходные файлы deck.json и ключ из Загрузок (и из облака/мессенджера, если пересылали).")
            .setCancelable(false)
            .setPositiveButton("OK") { _, _ ->
                startActivity(Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP)); finish()
            }.show()
        Toast.makeText(this, "Импортировано", Toast.LENGTH_SHORT).show()
    }
}
