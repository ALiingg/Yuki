package com.mygrok.app.update

import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.provider.Settings
import androidx.core.content.FileProvider
import com.mygrok.app.BuildConfig
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.longOrNull
import okhttp3.OkHttpClient
import okhttp3.Request
import java.io.File
import java.io.FileOutputStream
import java.security.MessageDigest
import java.util.concurrent.TimeUnit

data class AppUpdateInfo(
    val versionName: String,
    val tagName: String,
    val downloadUrl: String,
    val assetName: String,
    val releaseNotes: String,
    val sizeBytes: Long,
    val expectedSha256: String? = null
)

sealed class UpdateState {
    data object Idle : UpdateState()
    data object Checking : UpdateState()
    data class UpToDate(val currentVersion: String) : UpdateState()
    data class Available(val info: AppUpdateInfo) : UpdateState()
    data class Downloading(val info: AppUpdateInfo, val progress: Int) : UpdateState()
    data class ReadyToInstall(val info: AppUpdateInfo, val apkFile: File) : UpdateState()
    data class Error(val message: String) : UpdateState()
}

object AppUpdater {
    const val REPO_SLUG = "ALiingg/Yuki"
    private const val LATEST_RELEASE_API = "https://api.github.com/repos/$REPO_SLUG/releases/latest"

    private val json = Json { ignoreUnknownKeys = true }
    private val client = OkHttpClient.Builder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(60, TimeUnit.SECONDS)
        .followRedirects(true)
        .build()

    fun currentVersion(): String = BuildConfig.VERSION_NAME

    fun isNewerVersion(remoteRaw: String, currentRaw: String): Boolean {
        val r = parseSemVer(remoteRaw)
        val c = parseSemVer(currentRaw)
        for (i in 0 until maxOf(r.size, c.size)) {
            val rv = r.getOrElse(i) { 0 }
            val cv = c.getOrElse(i) { 0 }
            if (rv != cv) return rv > cv
        }
        return false
    }

    private fun parseSemVer(raw: String): List<Int> {
        val cleaned = raw.trim().removePrefix("v").removePrefix("V").substringBefore("-")
        return cleaned.split(".").mapNotNull { it.toIntOrNull() }
    }

    suspend fun checkLatestRelease(): AppUpdateInfo? = withContext(Dispatchers.IO) {
        val req = Request.Builder()
            .url(LATEST_RELEASE_API)
            .header("Accept", "application/vnd.github+json")
            .header("User-Agent", "Yuki-Android/${currentVersion()}")
            .get()
            .build()

        client.newCall(req).execute().use { resp ->
            if (resp.code == 404) return@withContext null
            if (!resp.isSuccessful) {
                throw IllegalStateException("GitHub API HTTP ${resp.code}")
            }
            val bodyStr = resp.body?.string().orEmpty()
            val root = json.parseToJsonElement(bodyStr).jsonObject
            val tagName = root["tag_name"]?.jsonPrimitive?.content?.trim().orEmpty()
            val versionName = tagName.removePrefix("v").removePrefix("V")
            val notes = root["body"]?.jsonPrimitive?.content?.trim().orEmpty()
            val assets = root["assets"]?.jsonArray ?: return@withContext null

            val apkAsset = assets
                .map { it.jsonObject }
                .firstOrNull { obj ->
                    val name = obj["name"]?.jsonPrimitive?.content.orEmpty()
                    name.endsWith(".apk", ignoreCase = true)
                } ?: return@withContext null

            val assetName = apkAsset["name"]?.jsonPrimitive?.content.orEmpty()
            val downloadUrl = apkAsset["browser_download_url"]?.jsonPrimitive?.content.orEmpty()
            val sizeBytes = apkAsset["size"]?.jsonPrimitive?.longOrNull ?: 0L
            val digestRaw = apkAsset["digest"]?.jsonPrimitive?.content.orEmpty()
            val expectedSha = digestRaw.removePrefix("sha256:").takeIf { it.length == 64 }

            if (versionName.isBlank() || downloadUrl.isBlank()) return@withContext null
            if (!isNewerVersion(versionName, currentVersion())) return@withContext null

            AppUpdateInfo(
                versionName = versionName,
                tagName = tagName,
                downloadUrl = downloadUrl,
                assetName = assetName,
                releaseNotes = notes,
                sizeBytes = sizeBytes,
                expectedSha256 = expectedSha
            )
        }
    }

    suspend fun downloadApk(
        context: Context,
        info: AppUpdateInfo,
        onProgress: (Int) -> Unit
    ): File = withContext(Dispatchers.IO) {
        val dir = File(context.cacheDir, "updates").apply { mkdirs() }
        dir.listFiles()?.forEach { old -> if (old.name.endsWith(".apk")) old.delete() }
        val targetFile = File(dir, info.assetName.ifBlank { "yuki-update.apk" })

        val req = Request.Builder()
            .url(info.downloadUrl)
            .header("User-Agent", "Yuki-Android/${currentVersion()}")
            .get()
            .build()

        client.newCall(req).execute().use { resp ->
            if (!resp.isSuccessful) {
                throw IllegalStateException("下载安装包失败: HTTP ${resp.code}")
            }
            val body = resp.body ?: throw IllegalStateException("安装包响应为空")
            val total = body.contentLength().takeIf { it > 0 } ?: info.sizeBytes
            val digest = MessageDigest.getInstance("SHA-256")
            var downloaded = 0L
            var lastPct = -1

            body.byteStream().use { input ->
                FileOutputStream(targetFile).use { output ->
                    val buf = ByteArray(16 * 1024)
                    while (true) {
                        val read = input.read(buf)
                        if (read < 0) break
                        output.write(buf, 0, read)
                        digest.update(buf, 0, read)
                        downloaded += read
                        if (total > 0) {
                            val pct = ((downloaded * 100L) / total).toInt().coerceIn(0, 100)
                            if (pct != lastPct) {
                                lastPct = pct
                                onProgress(pct)
                            }
                        }
                    }
                    output.flush()
                }
            }

            val actualSha = digest.digest().joinToString("") { "%02x".format(it) }
            if (!info.expectedSha256.isNullOrBlank() && !actualSha.equals(info.expectedSha256, ignoreCase = true)) {
                targetFile.delete()
                throw IllegalStateException("APK SHA-256 校验失败，已中止安装")
            }
            onProgress(100)
            targetFile
        }
    }

    fun launchInstall(context: Context, apkFile: File): Boolean {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && !context.packageManager.canRequestPackageInstalls()) {
            val permIntent = Intent(
                Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                Uri.parse("package:${context.packageName}")
            ).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            context.startActivity(permIntent)
            return false
        }

        val uri = FileProvider.getUriForFile(
            context,
            "${context.packageName}.fileprovider",
            apkFile
        )
        val installIntent = Intent(Intent.ACTION_VIEW).apply {
            setDataAndType(uri, "application/vnd.android.package-archive")
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        context.startActivity(installIntent)
        return true
    }
}
