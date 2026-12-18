package dev.agentdeck.mobile

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.ConnectivityManager
import android.net.Network
import android.os.IBinder
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat

class TunnelService : Service() {
    private var tunnel: SshTunnel? = null
    private var cm: ConnectivityManager? = null
    private var lastNet: Network? = null

    private val netCb = object : ConnectivityManager.NetworkCallback() {
        override fun onAvailable(network: Network) {
            val changed = lastNet != null && lastNet != network
            lastNet = network
            // Сеть появилась/сменилась: старый сокет мёртв, не ждём таймаута keepalive.
            if (changed || TunnelState.state != TState.CONNECTED) tunnel?.reconnectNow()
        }
        override fun onLost(network: Network) { if (lastNet == network) lastNet = null }
    }

    override fun onCreate() {
        super.onCreate()
        val nm = getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(NotificationChannel(CH, "Туннель", NotificationManager.IMPORTANCE_LOW))
        TunnelState.listen(stateListener)
    }

    private val stateListener: (TState, String?) -> Unit = { s, e ->
        Diag.log(this, "state=$s ${e ?: ""}")
        getSystemService(NotificationManager::class.java).notify(ID, notification(s, e))
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> { shutdown(); return START_NOT_STICKY }
            ACTION_RECONNECT -> tunnel?.reconnectNow()
        }
        androidx.core.app.ServiceCompat.startForeground(this, ID, notification(TunnelState.state, TunnelState.error), ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
        if (tunnel == null) {
            tunnel = SshTunnel(applicationContext) { s, e -> TunnelState.set(s, e) }.also { it.start() }
            cm = getSystemService(ConnectivityManager::class.java)
            cm?.registerDefaultNetworkCallback(netCb)
        }
        return START_STICKY
    }

    // Android 15: у dataSync-сервиса лимит ~6 ч/сутки. Аккуратно останавливаемся; при открытии приложения запустится снова.
    override fun onTimeout(startId: Int, fgsType: Int) {
        TunnelState.set(TState.ERROR, "Лимит фонового режима Android — откройте приложение")
        shutdown()
    }

    private fun shutdown() {
        runCatching { cm?.unregisterNetworkCallback(netCb) }
        cm = null
        tunnel?.stop(); tunnel = null
        TunnelState.set(TState.STOPPED, null)
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    override fun onDestroy() {
        TunnelState.unlisten(stateListener)
        runCatching { cm?.unregisterNetworkCallback(netCb) }
        tunnel?.stop()
        super.onDestroy()
    }

    override fun onBind(i: Intent?): IBinder? = null

    private fun notification(s: TState, e: String?): Notification {
        val text = when (s) {
            TState.CONNECTED -> "Туннель: подключён"
            TState.CONNECTING -> "Туннель: подключение…"
            TState.RECONNECTING -> "Туннель: переподключение…" + (e?.let { " ($it)" } ?: "")
            TState.NEED_PASSPHRASE -> "Туннель: нужен пароль ключа"
            TState.ERROR -> "Туннель: ошибка" + (e?.let { " — $it" } ?: "")
            TState.STOPPED -> "Туннель: остановлен"
        }
        fun pi(action: String, code: Int) = PendingIntent.getService(
            this, code, Intent(this, TunnelService::class.java).setAction(action),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        val open = PendingIntent.getActivity(this, 0, Intent(this, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE)
        return NotificationCompat.Builder(this, CH)
            .setSmallIcon(android.R.drawable.stat_notify_sync)
            .setContentTitle("RUSK").setContentText(text)
            .setContentIntent(open).setOngoing(true).setOnlyAlertOnce(true)
            .addAction(0, "Переподключить", pi(ACTION_RECONNECT, 1))
            .addAction(0, "Стоп", pi(ACTION_STOP, 2))
            .build()
    }

    companion object {
        private const val CH = "tunnel"
        private const val ID = 1
        const val ACTION_STOP = "dev.agentdeck.mobile.STOP"
        const val ACTION_RECONNECT = "dev.agentdeck.mobile.RECONNECT"
        fun start(ctx: Context) = ContextCompat.startForegroundService(ctx, Intent(ctx, TunnelService::class.java))
        fun stop(ctx: Context) { ctx.startService(Intent(ctx, TunnelService::class.java).setAction(ACTION_STOP)) }
        fun reconnect(ctx: Context) = ContextCompat.startForegroundService(
            ctx, Intent(ctx, TunnelService::class.java).setAction(ACTION_RECONNECT))
    }
}
