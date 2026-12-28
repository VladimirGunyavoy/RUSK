package dev.agentdeck.mobile

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.content.ClipData
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.text.InputType
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.webkit.PermissionRequest
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import org.json.JSONObject
import java.io.File

class MainActivity : AppCompatActivity() {
    private lateinit var web: WebView
    private lateinit var cover: TextView

    private var crashMode = false
    private var pageLoaded = false
    private var wasDown = false
    private var fileCb: ValueCallback<Array<Uri>>? = null
    private var cameraUri: Uri? = null
    private val pendingShare = mutableListOf<Uri>()
    private var pendingText: String? = null
    private var pendingPerm: PermissionRequest? = null

    private val stateL: (TState, String?) -> Unit = { s, e -> render(s, e) }

    private val chooser = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { r ->
        val cb = fileCb ?: return@registerForActivityResult
        fileCb = null
        var out: Array<Uri>? = null
        if (r.resultCode == Activity.RESULT_OK) {
            val d = r.data
            val list = mutableListOf<Uri>()
            d?.clipData?.let { c -> for (i in 0 until c.itemCount) list += c.getItemAt(i).uri }
            d?.data?.let { if (it !in list) list += it }
            if (list.isEmpty()) cameraUri?.let { u ->
                val f = File(cacheDir, "shared/" + u.lastPathSegment?.substringAfterLast('/'))
                if (f.length() > 0) list += u
            }
            out = list.toTypedArray().takeIf { it.isNotEmpty() }
        }
        cb.onReceiveValue(out)
    }
    private val micPerm = registerForActivityResult(ActivityResultContracts.RequestPermission()) { ok ->
        val p = pendingPerm; pendingPerm = null
        if (ok) p?.grant(arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE))
        else { p?.deny(); toast("Нужно разрешение на микрофон") }
    }
    private val notifPerm = registerForActivityResult(ActivityResultContracts.RequestPermission()) { }
    private val camPerm = registerForActivityResult(ActivityResultContracts.RequestPermission()) { ok ->
        fileCb?.let { launchChooser(it, ok) }
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val cf = Diag.file(this)
        if (cf.exists()) {
            crashMode = true
            val trace = cf.readText()
            setContentView(page {
                text("Прошлый запуск завершился аварией", 20f)
                text(trace.take(3500), 11f)
                button("Поделиться / скопировать") {
                    startActivity(Intent.createChooser(Intent(Intent.ACTION_SEND).setType("text/plain").putExtra(Intent.EXTRA_TEXT, trace), "Отчёт"))
                }
                button("Продолжить (сбросить отчёт)") { cf.delete(); recreate() }
            })
            return
        }
        if (!Store.hasConfig(this)) {
            startActivity(Intent(this, ImportActivity::class.java)); finish(); return
        }
        File(cacheDir, "shared").deleteRecursively()

        web = WebView(this).apply {
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            settings.allowFileAccess = false
            settings.allowContentAccess = false
            settings.mediaPlaybackRequiresUserGesture = false
            addJavascriptInterface(Bridge(applicationContext) { showAppMenu() }, "AndroidBridge")
            webViewClient = object : WebViewClient() {
                override fun shouldOverrideUrlLoading(v: WebView, r: WebResourceRequest): Boolean {
                    val u = r.url
                    val local = (u.scheme == "http") && (u.host == "127.0.0.1" || u.host == "localhost")
                    if (local || u.scheme == "blob" || u.scheme == "about") return false
                    if (u.scheme == "http" || u.scheme == "https") {
                        runCatching { startActivity(Intent(Intent.ACTION_VIEW, u)) }
                    }
                    return true
                }
                override fun onPageFinished(v: WebView, url: String?) {
                    val js = assets.open("inject.js").bufferedReader().use { it.readText() }
                    v.evaluateJavascript(js, null)
                    pendingText?.let { t -> pendingText = null; insert(t) }
                }
                override fun onReceivedHttpError(v: WebView, r: WebResourceRequest, e: android.webkit.WebResourceResponse) {
                    Diag.log(applicationContext, "http ${e.statusCode} ${r.method} ${r.url.path} main=${r.isForMainFrame}")
                }
                override fun onReceivedError(v: WebView, r: WebResourceRequest, e: WebResourceError) {
                    Diag.log(applicationContext, "neterr ${e.errorCode} ${e.description} ${r.url.path} main=${r.isForMainFrame}")
                    if (r.isForMainFrame) {
                        showCover("Страница не загрузилась. Повтор после переподключения…")
                        wasDown = true
                    }
                }
            }
            webChromeClient = object : WebChromeClient() {
                override fun onConsoleMessage(m: android.webkit.ConsoleMessage): Boolean {
                    if (m.messageLevel() == android.webkit.ConsoleMessage.MessageLevel.ERROR || m.messageLevel() == android.webkit.ConsoleMessage.MessageLevel.WARNING)
                        Diag.log(applicationContext, "console ${m.messageLevel()} ${m.message().take(200)} (${m.sourceId().substringAfterLast('/')}:${m.lineNumber()})")
                    return true
                }
                override fun onShowFileChooser(w: WebView, cb: ValueCallback<Array<Uri>>, p: FileChooserParams): Boolean =
                    showFileChooser(cb)
                // микрофон страницы (Whisper-диктовка панели): только для локальной панели
                override fun onPermissionRequest(r: PermissionRequest) {
                    runOnUiThread {
                        val local = r.origin.host == "127.0.0.1" || r.origin.host == "localhost"
                        if (!local || !r.resources.contains(PermissionRequest.RESOURCE_AUDIO_CAPTURE)) { r.deny(); return@runOnUiThread }
                        if (ContextCompat.checkSelfPermission(this@MainActivity, Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED)
                            r.grant(arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE))
                        else { pendingPerm?.deny(); pendingPerm = r; micPerm.launch(Manifest.permission.RECORD_AUDIO) }
                    }
                }
            }
        }
        cover = TextView(this).apply {
            setBackgroundColor(Color.argb(235, 20, 24, 31)); setTextColor(Color.WHITE); textSize = 18f
            gravity = Gravity.CENTER; setPadding(dp(24), dp(24), dp(24), dp(24)); visibility = View.GONE
            setOnClickListener { }   // перехватывать касания под оверлеем
        }
        val root = FrameLayout(this).apply {
            addView(web, FrameLayout.LayoutParams(-1, -1))
            addView(cover, FrameLayout.LayoutParams(-1, -1))
        }
        // края экрана и клавиатура: отступы вместо fitsSystemWindows (targetSdk 35 = edge-to-edge)
        ViewCompat.setOnApplyWindowInsetsListener(root) { v, insets ->
            val b = insets.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.ime())
            v.setPadding(b.left, b.top, b.right, b.bottom)
            WindowInsetsCompat.CONSUMED
        }
        setContentView(root)

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() { if (web.canGoBack()) web.goBack() else moveTaskToBack(true) }
        })
        if (Build.VERSION.SDK_INT >= 33 &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED)
            notifPerm.launch(Manifest.permission.POST_NOTIFICATIONS)
        handleShare(intent)
    }

    override fun onNewIntent(intent: Intent) { super.onNewIntent(intent); setIntent(intent); handleShare(intent) }

    override fun onStart() {
        super.onStart()
        if (crashMode || !Store.hasConfig(this)) return
        TunnelService.start(this)
        TunnelState.listen(stateL)
    }

    override fun onStop() {
        if (!crashMode && Store.hasConfig(this)) {
            TunnelState.unlisten(stateL)
            if (!Store.keepBackground(this)) TunnelService.stop(this)
        }
        super.onStop()
    }

    // ---------- меню приложения (кнопка «📱 Приложение» в шторке панели) ----------
    private fun showAppMenu() {
        val items = arrayOf("Обновить страницу", "Переподключить туннель", "Настройки приложения")
        AlertDialog.Builder(this).setTitle("RUSK").setItems(items) { _, i ->
            when (i) {
                0 -> web.reload()
                1 -> TunnelService.reconnect(this)
                else -> startActivity(Intent(this, SettingsActivity::class.java))
            }
        }.show()
    }

    // ---------- состояние туннеля ----------
    private fun render(s: TState, err: String?) {
        if (!::web.isInitialized) return
        when (s) {
            TState.CONNECTED -> {
                cover.visibility = View.GONE
                if (!pageLoaded) loadPanel() else if (wasDown) web.reload()
                wasDown = false
            }
            TState.NEED_PASSPHRASE -> { showCover("Нужен пароль ключа"); askPassphrase() }
            TState.ERROR -> {
                wasDown = pageLoaded
                showCover("Ошибка: ${err ?: "?"}\n\nНажмите здесь, чтобы открыть настройки")
                cover.setOnClickListener { startActivity(Intent(this, SettingsActivity::class.java)) }
            }
            TState.STOPPED -> { wasDown = pageLoaded; showCover("Туннель остановлен") }
            else -> {
                wasDown = pageLoaded
                cover.setOnClickListener { }
                showCover((if (pageLoaded) "Переподключение…" else "Подключение…") + (err?.let { "\n\n$it" } ?: ""))
            }
        }
    }

    private fun showCover(t: String) { cover.text = "RUSK\n\n$t"; cover.visibility = View.VISIBLE }

    private fun loadPanel() {
        val d = Store.deck(this) ?: return
        pageLoaded = true
        web.loadUrl("http://127.0.0.1:${d.localPort}/#t=${d.token}")
    }

    private fun askPassphrase() {
        val et = EditText(this).apply { inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD; hint = "Пароль ключа" }
        AlertDialog.Builder(this).setTitle("Пароль ключа SSH").setView(et)
            .setPositiveButton("OK") { _, _ -> Store.passphrase = et.text.toString().toCharArray(); TunnelService.reconnect(this) }
            .setNegativeButton("Отмена", null).show()
    }

    // ---------- 📎 файлы ----------
    private fun showFileChooser(cb: ValueCallback<Array<Uri>>): Boolean {
        fileCb?.onReceiveValue(null); fileCb = null
        if (pendingShare.isNotEmpty()) {          // файл, которым «поделились в AgentDeck»
            cb.onReceiveValue(pendingShare.toTypedArray()); pendingShare.clear(); return true
        }
        fileCb = cb
        // CAMERA объявлена в манифесте (сканер QR), поэтому системная камера тоже требует этого разрешения
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) return launchChooser(cb, true)
        camPerm.launch(Manifest.permission.CAMERA)
        return true
    }

    private fun launchChooser(cb: ValueCallback<Array<Uri>>, camera: Boolean): Boolean {
        val get = Intent(Intent.ACTION_GET_CONTENT).addCategory(Intent.CATEGORY_OPENABLE).setType("*/*")
            .putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true)
        cameraUri = null
        val ch = Intent.createChooser(get, "Файл или фото")
        if (camera) {
            val dir = File(cacheDir, "shared").apply { mkdirs() }
            val photo = File.createTempFile("photo_", ".jpg", dir)
            cameraUri = FileProvider.getUriForFile(this, "$packageName.files", photo)
            val cam = Intent(android.provider.MediaStore.ACTION_IMAGE_CAPTURE)
                .putExtra(android.provider.MediaStore.EXTRA_OUTPUT, cameraUri)
                .addFlags(Intent.FLAG_GRANT_WRITE_URI_PERMISSION or Intent.FLAG_GRANT_READ_URI_PERMISSION)
            cam.clipData = ClipData.newRawUri("", cameraUri)
            ch.putExtra(Intent.EXTRA_INITIAL_INTENTS, arrayOf(cam))
        }
        return try { chooser.launch(ch); true } catch (e: Exception) { fileCb = null; cb.onReceiveValue(null); false }
    }

    // ---------- «Поделиться в AgentDeck» ----------
    @Suppress("DEPRECATION")
    private fun handleShare(i: Intent?) {
        if (i?.action != Intent.ACTION_SEND) return
        i.getStringExtra(Intent.EXTRA_TEXT)?.let { t -> if (pageLoaded) insert(t) else pendingText = t }
        val u: Uri? = if (Build.VERSION.SDK_INT >= 33) i.getParcelableExtra(Intent.EXTRA_STREAM, Uri::class.java)
        else i.getParcelableExtra(Intent.EXTRA_STREAM)
        if (u != null) {
            pendingShare += u
            toast("Нажмите 📎 в панели — файл будет приложен")
        }
        i.action = null
    }

    private fun insert(text: String) {
        val lit = JSONObject.quote(text).replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
        web.evaluateJavascript("window.__adInsert&&window.__adInsert($lit)") { r ->
            if (r != "true") toast("Нет активного поля ввода — нажмите на поле и повторите")
        }
    }

    private fun toast(t: String) = Toast.makeText(this, t, Toast.LENGTH_SHORT).show()
}
