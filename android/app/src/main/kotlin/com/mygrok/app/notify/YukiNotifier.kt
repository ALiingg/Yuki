package com.mygrok.app.notify

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.graphics.Canvas
import android.media.AudioAttributes
import android.media.RingtoneManager
import android.net.Uri
import android.os.Build
import android.provider.Settings
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.app.Person
import androidx.core.content.ContextCompat
import com.mygrok.app.MainActivity
import com.mygrok.app.R

object YukiNotifier {
    // Fresh v3 channel with USAGE_NOTIFICATION_COMMUNICATION_INSTANT + IMPORTANCE_HIGH
    const val CHANNEL_MESSAGES_ID = "yuki_chat_heads_up_v3"
    private const val CHANNEL_MESSAGES_NAME = "Yuki 新消息与主动提醒"
    private const val LEGACY_CHANNEL_V1 = "yuki_proactive_channel"
    private const val LEGACY_CHANNEL_V2 = "yuki_messages_high_v2"

    const val CHANNEL_KEEPALIVE_ID = "yuki_push_keepalive"
    private const val CHANNEL_KEEPALIVE_NAME = "Yuki 后台在线保活"

    const val EXTRA_CONVERSATION_ID = "extra_conversation_id"

    @Volatile
    var isAppInForeground: Boolean = false

    @Volatile
    private var cachedAvatar: Bitmap? = null

    private fun loadAvatarBitmap(context: Context): Bitmap? {
        cachedAvatar?.let { return it }
        return runCatching {
            val drawable = ContextCompat.getDrawable(context, R.mipmap.ic_launcher_round)
                ?: ContextCompat.getDrawable(context, R.mipmap.ic_launcher)
                ?: return null
            val size = 128
            val bmp = Bitmap.createBitmap(size, size, Bitmap.Config.ARGB_8888)
            val canvas = Canvas(bmp)
            drawable.setBounds(0, 0, size, size)
            drawable.draw(canvas)
            cachedAvatar = bmp
            bmp
        }.getOrNull()
    }

    fun ensureChannels(context: Context) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
            // Remove legacy v1/v2 channels so HyperOS initializes v3 cleanly with fresh communication attrs
            runCatching { nm.deleteNotificationChannel(LEGACY_CHANNEL_V1) }
            runCatching { nm.deleteNotificationChannel(LEGACY_CHANNEL_V2) }

            val soundUri = RingtoneManager.getDefaultUri(RingtoneManager.TYPE_NOTIFICATION)
            val audioAttrs = AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_NOTIFICATION_COMMUNICATION_INSTANT)
                .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
                .build()

            val msgChannel = NotificationChannel(
                CHANNEL_MESSAGES_ID,
                CHANNEL_MESSAGES_NAME,
                NotificationManager.IMPORTANCE_HIGH
            ).apply {
                description = "Yuki 的回复、主动关心、定时提醒与后台子智能体完成通知"
                enableVibration(true)
                vibrationPattern = longArrayOf(0L, 180L, 90L, 180L)
                enableLights(true)
                setShowBadge(true)
                lockscreenVisibility = Notification.VISIBILITY_PUBLIC
                setBypassDnd(false)
                setSound(soundUri, audioAttrs)
            }
            nm.createNotificationChannel(msgChannel)

            val keepAliveChannel = NotificationChannel(
                CHANNEL_KEEPALIVE_ID,
                CHANNEL_KEEPALIVE_NAME,
                NotificationManager.IMPORTANCE_MIN
            ).apply {
                description = "保持与 10400 后端的实时连接，锁屏也能秒收 Yuki 消息"
                enableVibration(false)
                enableLights(false)
                setShowBadge(false)
                setSound(null, null)
            }
            nm.createNotificationChannel(keepAliveChannel)
        }
    }

    fun ensureChannel(context: Context) = ensureChannels(context)

    fun hasNotificationPermission(context: Context): Boolean {
        val permOk = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            ContextCompat.checkSelfPermission(
                context,
                Manifest.permission.POST_NOTIFICATIONS
            ) == PackageManager.PERMISSION_GRANTED
        } else {
            true
        }
        return permOk && NotificationManagerCompat.from(context).areNotificationsEnabled()
    }

    fun buildKeepAliveNotification(context: Context, connected: Boolean): Notification {
        ensureChannels(context)
        val intent = Intent(context, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP
        }
        val pi = PendingIntent.getActivity(
            context,
            1001,
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        return NotificationCompat.Builder(context, CHANNEL_KEEPALIVE_ID)
            .setSmallIcon(R.drawable.ic_stat_yuki)
            .setContentTitle("Yuki 后台推送已开启")
            .setContentText(if (connected) "已连接 10400 · 锁屏可实时接收消息" else "正在重连 10400 推送通道…")
            .setPriority(NotificationCompat.PRIORITY_MIN)
            .setOngoing(true)
            .setSilent(true)
            .setShowWhen(false)
            .setContentIntent(pi)
            .build()
    }

    fun show(
        context: Context,
        id: String,
        title: String,
        body: String,
        conversationId: String = ""
    ): Boolean {
        ensureChannels(context)
        if (!hasNotificationPermission(context)) return false

        val intent = Intent(context, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            if (conversationId.isNotBlank()) {
                putExtra(EXTRA_CONVERSATION_ID, conversationId)
            }
        }
        val reqCode = id.hashCode()
        val pi = PendingIntent.getActivity(
            context,
            reqCode,
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        val cleanTitle = title.ifBlank { "Yuki" }
        val cleanBody = body.trim().ifBlank { "收到一条新消息" }
        val now = System.currentTimeMillis()
        val soundUri = RingtoneManager.getDefaultUri(RingtoneManager.TYPE_NOTIFICATION)

        val sender = Person.Builder()
            .setName(cleanTitle)
            .setKey(conversationId.ifBlank { "yuki-master" })
            .setImportant(true)
            .build()

        val msgStyle = NotificationCompat.MessagingStyle(sender)
            .addMessage(cleanBody, now, sender)

        val builder = NotificationCompat.Builder(context, CHANNEL_MESSAGES_ID)
            .setSmallIcon(R.drawable.ic_stat_yuki)
            .setContentTitle(cleanTitle)
            .setContentText(cleanBody)
            .setTicker("$cleanTitle: $cleanBody")
            .setStyle(msgStyle)
            .setCategory(NotificationCompat.CATEGORY_MESSAGE)
            .setPriority(NotificationCompat.PRIORITY_MAX)
            .setDefaults(NotificationCompat.DEFAULT_ALL)
            .setSound(soundUri)
            .setVibrate(longArrayOf(0L, 180L, 90L, 180L))
            .setWhen(now)
            .setShowWhen(true)
            .setOnlyAlertOnce(false)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .setAutoCancel(true)
            .setContentIntent(pi)

        loadAvatarBitmap(context)?.let { builder.setLargeIcon(it) }

        return runCatching {
            NotificationManagerCompat.from(context).notify(reqCode, builder.build())
            true
        }.getOrDefault(false)
    }

    /**
     * Opens the specific `Yuki 新消息与主动提醒` channel settings page directly on Android 8+,
     * so on Xiaomi HyperOS / MIUI the user lands right on the per-channel「悬浮通知」switch!
     */
    fun openSystemNotificationSettings(context: Context) {
        ensureChannels(context)
        val intent = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            Intent(Settings.ACTION_CHANNEL_NOTIFICATION_SETTINGS).apply {
                putExtra(Settings.EXTRA_APP_PACKAGE, context.packageName)
                putExtra(Settings.EXTRA_CHANNEL_ID, CHANNEL_MESSAGES_ID)
            }
        } else {
            Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS).apply {
                data = Uri.fromParts("package", context.packageName, null)
            }
        }.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        runCatching { context.startActivity(intent) }.onFailure {
            val fallback = Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS).apply {
                putExtra(Settings.EXTRA_APP_PACKAGE, context.packageName)
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            }
            runCatching { context.startActivity(fallback) }
        }
    }
}
