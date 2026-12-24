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
        val settings = SettingsStore(applicationContext).load()
        val api = MyGrokApi()
        return runCatching {
            val unread = api.listUnreadNotifications(settings)
            if (unread.isNotEmpty()) {
                unread.reversed().forEach { n ->
                    YukiNotifier.show(
                        context = applicationContext,
                        id = n.id,
                        title = "Yuki · ${n.title}",
                        body = n.body
                    )
                }
                api.markNotificationsRead(settings, unread.map { it.id })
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
