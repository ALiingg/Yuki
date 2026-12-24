package com.mygrok.app.notify

import android.content.Context
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.NetworkType
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import com.mygrok.app.data.MyGrokApi
import com.mygrok.app.data.SettingsStore
import java.util.concurrent.TimeUnit

class YukiPollWorker(
    appContext: Context,
    params: WorkerParameters
) : CoroutineWorker(appContext, params) {

    override suspend fun doWork(): Result {
        val store = SettingsStore(applicationContext)
        val settings = store.load()
        val api = MyGrokApi.shared
        return runCatching {
            val cursor = store.getLastNotifCursor()
            if (cursor.isBlank()) {
                val latest = api.listRecentNotifications(settings, limit = 5)
                latest.firstOrNull()?.createdAt?.let { store.setLastNotifCursor(it) }
                return@runCatching Result.success()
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
            Result.success()
        }.getOrElse { Result.retry() }
    }

    companion object {
        private const val WORK_NAME = "yuki_proactive_poll_worker"

        fun schedule(context: Context) {
            val constraints = Constraints.Builder()
                .setRequiredNetworkType(NetworkType.CONNECTED)
                .build()
            val req = PeriodicWorkRequestBuilder<YukiPollWorker>(15, TimeUnit.MINUTES)
                .setConstraints(constraints)
                .build()
            WorkManager.getInstance(context).enqueueUniquePeriodicWork(
                WORK_NAME,
                ExistingPeriodicWorkPolicy.KEEP,
                req
            )
        }
    }
}
