package dev.agentdeck.mobile

import android.app.Application
import java.io.File

/** Пишет причину аварии в файл (без токенов/ключей: длинные base64-подобные строки вырезаются). */
object Diag {
    private val secret = Regex("[A-Za-z0-9_+/=-]{32,}")
    fun redact(s: String) = secret.replace(s, "<скрыто>")
    fun file(ctx: android.content.Context) = File(ctx.filesDir, "crash.txt")
    fun logFile(ctx: android.content.Context) = File(ctx.filesDir, "app.log")
    fun log(ctx: android.content.Context, line: String) = runCatching {
        val f = logFile(ctx)
        if (f.length() > 100_000) f.delete()
        f.appendText(java.text.SimpleDateFormat("MM-dd HH:mm:ss", java.util.Locale.US).format(java.util.Date()) + " " + redact(line) + "\n")
    }
}

class AdApp : Application() {
    override fun onCreate() {
        super.onCreate()
        val prev = Thread.getDefaultUncaughtExceptionHandler()
        Thread.setDefaultUncaughtExceptionHandler { t, e ->
            runCatching {
                val sw = java.io.StringWriter(); e.printStackTrace(java.io.PrintWriter(sw))
                Diag.file(this).writeText("thread=${t.name} sdk=${android.os.Build.VERSION.SDK_INT} ${android.os.Build.MODEL}\n" + Diag.redact(sw.toString()))
            }
            prev?.uncaughtException(t, e)
        }
    }
}
