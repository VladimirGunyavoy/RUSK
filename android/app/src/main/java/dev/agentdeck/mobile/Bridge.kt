package dev.agentdeck.mobile

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.os.Handler
import android.os.Looper
import android.provider.MediaStore
import android.util.Base64
import android.webkit.JavascriptInterface
import android.widget.Toast
import androidx.core.app.NotificationCompat
import java.io.File
import java.io.OutputStream

/** AndroidBridge: приём файлов из страницы кусками (beginFile/appendChunk/endFile) -> Загрузки/AgentDeck. */
class Bridge(private val ctx: Context, private val onMenu: () -> Unit = {}) {
    private class Job(val name: String, val mime: String, val uri: Uri?, val file: File?, val out: OutputStream)
    private val jobs = HashMap<Int, Job>()
    private var seq = 0
    private val ui = Handler(Looper.getMainLooper())

    @JavascriptInterface
    fun appMenu() { ui.post { onMenu() } }

    @Synchronized @JavascriptInterface
    fun beginFile(name: String, mime: String): Int {
        val safe = name.substringAfterLast('/').substringAfterLast('\\').ifBlank { "file" }
        val id = ++seq
        val job = if (Build.VERSION.SDK_INT >= 29) {
            val v = ContentValues().apply {
                put(MediaStore.MediaColumns.DISPLAY_NAME, safe)
                put(MediaStore.MediaColumns.MIME_TYPE, mime)
                put(MediaStore.MediaColumns.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS + "/AgentDeck")
                put(MediaStore.MediaColumns.IS_PENDING, 1)
            }
            val uri = ctx.contentResolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, v) ?: error("MediaStore")
            Job(safe, mime, uri, null, ctx.contentResolver.openOutputStream(uri) ?: error("stream"))
        } else {
            @Suppress("DEPRECATION")
            val dir = File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS), "AgentDeck").apply { mkdirs() }
            val f = File(dir, safe)
            Job(safe, mime, null, f, f.outputStream())
        }
        jobs[id] = job
        return id
    }

    @Synchronized @JavascriptInterface
    fun appendChunk(id: Int, b64: String) { jobs[id]?.out?.write(Base64.decode(b64, Base64.DEFAULT)) }

    @Synchronized @JavascriptInterface
    fun endFile(id: Int, ok: Boolean) {
        val j = jobs.remove(id) ?: return
        runCatching { j.out.close() }
        if (!ok) {
            j.uri?.let { ctx.contentResolver.delete(it, null, null) }; j.file?.delete()
            ui.post { Toast.makeText(ctx, "Не удалось сохранить файл", Toast.LENGTH_LONG).show() }
            return
        }
        var uri = j.uri
        if (uri != null) {
            ctx.contentResolver.update(uri, ContentValues().apply { put(MediaStore.MediaColumns.IS_PENDING, 0) }, null, null)
        } else if (j.file != null) {
            uri = androidx.core.content.FileProvider.getUriForFile(ctx, "${ctx.packageName}.files", j.file)
        }
        notifySaved(j.name, j.mime, uri)
    }

    private fun notifySaved(name: String, mime: String, uri: Uri?) {
        ui.post { Toast.makeText(ctx, "Файл сохранён: Загрузки/AgentDeck/$name", Toast.LENGTH_LONG).show() }
        val nm = ctx.getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(NotificationChannel("files", "Файлы", NotificationManager.IMPORTANCE_DEFAULT))
        val view = Intent(Intent.ACTION_VIEW).setDataAndType(uri, mime).addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
        val pi = PendingIntent.getActivity(ctx, (System.nanoTime() and 0xffff).toInt(), view, PendingIntent.FLAG_IMMUTABLE)
        nm.notify((System.nanoTime() and 0x7fffffff).toInt(), NotificationCompat.Builder(ctx, "files")
            .setSmallIcon(android.R.drawable.stat_sys_download_done)
            .setContentTitle("Файл сохранён").setContentText(name)
            .setContentIntent(pi).setAutoCancel(true).build())
    }
}
