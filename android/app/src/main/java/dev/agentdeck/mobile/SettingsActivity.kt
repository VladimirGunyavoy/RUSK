package dev.agentdeck.mobile

import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings
import android.widget.CheckBox
import android.widget.TextView
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity

class SettingsActivity : AppCompatActivity() {
    private lateinit var info: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(page {
            text("Настройки", 22f)
            info = text("", 14f)
            addView(CheckBox(context).apply {
                text = "Держать туннель в фоне"
                isChecked = Store.keepBackground(context)
                setOnCheckedChangeListener { _, v -> Store.setKeepBackground(context, v) }
            })
            button("Переимпортировать") { startActivity(Intent(context, ImportActivity::class.java)) }
            button("Исключить из оптимизации батареи") { batteryExemption() }
            button("Переподключить туннель") { TunnelService.reconnect(context) }
            button("Показать лог (скопировать/отправить)") {
                val t = Diag.logFile(context).takeIf { it.exists() }?.readText()?.takeLast(6000) ?: "(лог пуст)"
                val st = "state=${TunnelState.state} err=${TunnelState.error}\n$t"
                startActivity(Intent.createChooser(Intent(Intent.ACTION_SEND).setType("text/plain").putExtra(Intent.EXTRA_TEXT, st), "Лог"))
            }
            button("Сбросить всё") {
                AlertDialog.Builder(context).setTitle("Сбросить всё?").setMessage("Будут удалены ключ и токен из приложения. Туннель остановится.")
                    .setPositiveButton("Сбросить") { _, _ ->
                        TunnelService.stop(context); Store.reset(context)
                        startActivity(Intent(context, ImportActivity::class.java)); finish()
                    }.setNegativeButton("Отмена", null).show()
            }
        })
    }

    override fun onResume() {
        super.onResume()
        info.text = Store.deck(this)?.summary() ?: "Настройки не импортированы"
    }

    private fun batteryExemption() {
        val pm = getSystemService(PowerManager::class.java)
        if (pm.isIgnoringBatteryOptimizations(packageName)) {
            android.widget.Toast.makeText(this, "Уже исключено", android.widget.Toast.LENGTH_SHORT).show(); return
        }
        startActivity(Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:$packageName")))
    }
}
