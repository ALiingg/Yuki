package com.mygrok.app.notify

import android.app.Service
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import com.mygrok.app.data.BackgroundEvent
import com.mygrok.app.data.MyGrokApi
import com.mygrok.app.data.SettingsStore
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch

/**
 * Persistent lightweight Foreground Service that keeps a real-time SSE + catch-up
 * connection to 10400 alive even when the screen is off or the app is backgrounded
 * (essential on Xiaomi HyperOS / MIUI / Android 13+ where WorkManager is throttled).
 */
class YukiPushService : Service() {
    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val api = MyGrokApi.shared
    private lateinit var store: SettingsStore
    private var sseJob: Job? = null
    private var catchupJob: Job? = null

    override fun onCreate() {
        super.onCreate()
        store = SettingsStore(applicationContext)
        YukiNotifier.ensureChannels(applicationContext)
        val fgNotif = YukiNotifier.buildKeepAliveNotification(applicationContext, connected = false)
        val started = runCatching {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
                startForeground(
                    KEEPALIVE_NOTIF_ID,
                    fgNotif,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_REMOTE_MESSAGING
                )
            } else {
                startForeground(KEEPALIVE_NOTIF_ID, fgNotif)
            }
            true
        }.getOrDefault(false)
        if (!started) {
            stopSelf()
            return
        }
        startLoops()
    }

    override fun onTimeout(startId: Int, fgsType: Int) {
        sseJob?.cancel()
        catchupJob?.cancel()
        stopSelf(startId)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (!store.load().backgroundPushEnabled) {
            stopSelf()
            return START_NOT_STICKY
        }
        if (sseJob == null || sseJob?.isActive != true) {
            startLoops()
        }
        return START_STICKY
    }

    private fun updateKeepAliveStatus(connected: Boolean) {
        if (!YukiNotifier.hasNotificationPermission(applicationContext)) return
        runCatching {
            NotificationManagerCompat.from(applicationContext).notify(
                KEEPALIVE_NOTIF_ID,
                YukiNotifier.buildKeepAliveNotification(applicationContext, connected)
            )
        }
    }

    private fun startLoops() {
        sseJob?.cancel()
        catchupJob?.cancel()

        // 1. Real-time SSE listener
        sseJob = serviceScope.launch {
            var backoffMs = 2000L
            while (isActive) {
                val settings = store.load()
                if (!settings.backgroundPushEnabled) {
                    stopSelf()
                    return@launch
                }
                // Catch up any notifications missed during disconnect before opening SSE
                runCatching { catchUpMissedNotifications() }
                var receivedAny = false
                runCatching {
                    api.subscribeEvents(settings).collect { ev ->
                        if (!receivedAny) {
                            receivedAny = true
                            backoffMs = 2000L
                            updateKeepAliveStatus(true)
                        }
                        handleBackgroundEvent(ev)
                    }
                }
                updateKeepAliveStatus(false)
                delay(backoffMs)
                backoffMs = (backoffMs * 2).coerceAtMost(20000L)
            }
        }

        // 2. Safety-net catch-up poll every 60 seconds (uses per-device cursor, never stolen by PC)
        catchupJob = serviceScope.launch {
            while (isActive) {
                delay(60_000L)
                if (!store.load().backgroundPushEnabled) return@launch
                runCatching { catchUpMissedNotifications() }
            }
        }
    }

    private suspend fun catchUpMissedNotifications() {
        val settings = store.load()
        val cursor = store.getLastNotifCursor()
        if (cursor.isBlank()) {
            // First boot on this device: seed cursor from latest existing notification so we don't spam history
            val latest = api.listRecentNotifications(settings, limit = 5)
            latest.firstOrNull()?.createdAt?.let { store.setLastNotifCursor(it) }
            return
        }
        val newer = api.listNotificationsSince(settings, since = cursor, limit = 15)
        for (n in newer) {
            val shouldPop = when (n.kind) {
                "reply" -> !YukiNotifier.isAppInForeground
                else -> true
            }
            if (store.markNotifShownIfNew(n.id, n.createdAt) && shouldPop) {
                val title = if (n.title.startsWith("Yuki")) n.title else "Yuki · ${n.title}"
                YukiNotifier.show(
                    context = applicationContext,
                    id = n.id,
                    title = title,
                    body = n.body,
                    conversationId = n.conversationId
                )
            }
        }
    }

    private fun handleBackgroundEvent(ev: BackgroundEvent) {
        when (ev) {
            is BackgroundEvent.ProactiveMessage -> {
                val n = ev.notification
                if (store.markNotifShownIfNew(n.id, n.createdAt)) {
                    YukiNotifier.show(
                        context = applicationContext,
                        id = n.id,
                        title = "Yuki · ${n.title}",
                        body = n.body,
                        conversationId = n.conversationId
                    )
                }
            }
            is BackgroundEvent.TaskDone -> {
                val nid = ev.notification?.id ?: "task-done-${ev.task.id}"
                val created = ev.notification?.createdAt.orEmpty()
                if (store.markNotifShownIfNew(nid, created)) {
                    val body = ev.notification?.body?.ifBlank { null }
                        ?: ev.spokenSummary.ifBlank { ev.task.result.take(200) }
                    YukiNotifier.show(
                        context = applicationContext,
                        id = nid,
                        title = ev.notification?.title?.ifBlank { null } ?: "Yuki · 已完成：${ev.task.title}",
                        body = body,
                        conversationId = ev.task.conversationId
                    )
                }
            }
            is BackgroundEvent.TaskFailed -> {
                val nid = "task-failed-${ev.task.id}"
                if (store.markNotifShownIfNew(nid)) {
                    YukiNotifier.show(
                        context = applicationContext,
                        id = nid,
                        title = "Yuki · 任务失败：${ev.task.title}",
                        body = ev.error.ifBlank { "后台任务执行失败" },
                        conversationId = ev.task.conversationId
                    )
                }
            }
            is BackgroundEvent.TurnDone -> {
                val msg = ev.message ?: return
                val content = msg.content.trim()
                if (content.isEmpty()) return
                val nid = ev.notification?.id ?: "reply-${msg.id}"
                val created = ev.notification?.createdAt.orEmpty()
                // Only pop heads-up for regular replies when user is NOT currently staring at the app
                if (!YukiNotifier.isAppInForeground && store.markNotifShownIfNew(nid, created)) {
                    YukiNotifier.show(
                        context = applicationContext,
                        id = nid,
                        title = ev.notification?.title?.ifBlank { null } ?: "Yuki 回复了你",
                        body = content.take(240),
                        conversationId = ev.conversationId
                    )
                } else {
                    // Still advance cursor & dedup so catch-up poll won't re-pop a foreground reply later
                    store.markNotifShownIfNew(nid, created)
                }
            }
            else -> Unit
        }
    }

    override fun onDestroy() {
        serviceScope.cancel()
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    companion object {
        private const val KEEPALIVE_NOTIF_ID = 10001

        fun syncState(context: Context) {
            val enabled = SettingsStore(context).load().backgroundPushEnabled
            val intent = Intent(context, YukiPushService::class.java)
            if (enabled) {
                runCatching { ContextCompat.startForegroundService(context, intent) }
            } else {
                runCatching { context.stopService(intent) }
            }
        }
    }
}

class YukiBootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        val action = intent?.action ?: return
        if (action == Intent.ACTION_BOOT_COMPLETED || action == Intent.ACTION_MY_PACKAGE_REPLACED) {
            YukiPollWorker.schedule(context)
            // On Android 15+, background FGS start from BOOT_COMPLETED may be restricted;
            // attempt safely and rely on YukiPollWorker until user opens the app.
            runCatching { YukiPushService.syncState(context) }
        }
    }
}
