package com.mygrok.app.data

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.flow
import kotlinx.coroutines.flow.flowOn
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.add
import kotlinx.serialization.json.addJsonObject
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put
import kotlinx.serialization.json.putJsonArray
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import java.io.IOException
import java.util.concurrent.TimeUnit

class MyGrokApi {
    companion object {
        val shared: MyGrokApi by lazy { MyGrokApi() }
    }

    private val json = Json {
        ignoreUnknownKeys = true
        isLenient = true
    }

    private val client = OkHttpClient.Builder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(60, TimeUnit.SECONDS)
        .writeTimeout(60, TimeUnit.SECONDS)
        .retryOnConnectionFailure(true)
        .build()

    // Dedicated SSE chat stream client: backend emits `: keepalive` every 12s,
    // so 40s silence means a dead Wi-Fi/5G socket and triggers automatic recovery.
    private val streamClient = OkHttpClient.Builder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(40, TimeUnit.SECONDS)
        .writeTimeout(60, TimeUnit.SECONDS)
        .pingInterval(15, TimeUnit.SECONDS)
        .retryOnConnectionFailure(true)
        .build()

    // Background /api/events SSE client: backend emits `: keepalive` every 12s,
    // so 35s readTimeout detects dead mobile sockets instead of hanging forever.
    private val eventClient = OkHttpClient.Builder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(35, TimeUnit.SECONDS)
        .pingInterval(15, TimeUnit.SECONDS)
        .retryOnConnectionFailure(true)
        .build()

    private val jsonMediaType = "application/json; charset=utf-8".toMediaType()

    private fun baseUrl(settings: AppSettings): String =
        settings.serverUrl.trim().trimEnd('/').ifEmpty { "http://192.168.1.50:8000" }

    private fun Request.Builder.withAuth(settings: AppSettings): Request.Builder {
        if (settings.authToken.isNotBlank()) {
            header("Authorization", "Bearer ${settings.authToken.trim()}")
        }
        return this
    }

    suspend fun health(settings: AppSettings): HealthResponse = withContext(Dispatchers.IO) {
        val req = Request.Builder()
            .url("${baseUrl(settings)}/health")
            .get()
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}: $body")
            json.decodeFromString<HealthResponse>(body)
        }
    }

    suspend fun listPersonas(settings: AppSettings): List<PersonaItem> = withContext(Dispatchers.IO) {
        val req = Request.Builder()
            .url("${baseUrl(settings)}/api/personas")
            .withAuth(settings)
            .get()
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}: $body")
            json.decodeFromString(body)
        }
    }

    suspend fun listConversations(settings: AppSettings): List<ConversationItem> =
        withContext(Dispatchers.IO) {
            val req = Request.Builder()
                .url("${baseUrl(settings)}/api/conversations")
                .withAuth(settings)
                .get()
                .build()
            client.newCall(req).execute().use { resp ->
                val body = resp.body?.string().orEmpty()
                if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}: $body")
                json.decodeFromString(body)
            }
        }

    suspend fun createBot(
        settings: AppSettings,
        name: String,
        roleDesc: String,
        avatar: String
    ): ConversationItem = withContext(Dispatchers.IO) {
        val payload = buildJsonObject {
            put("title", name)
            put("kind", "worker")
            put("avatar", avatar)
            put("role_desc", roleDesc)
            put("persona", "geek")
        }.toString()
        val req = Request.Builder()
            .url("${baseUrl(settings)}/api/conversations")
            .withAuth(settings)
            .post(payload.toRequestBody(jsonMediaType))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}: $body")
            json.decodeFromString(body)
        }
    }

    suspend fun createGroup(
        settings: AppSettings,
        title: String,
        memberIds: List<String>,
        groupMode: String = "smart"
    ): ConversationItem = withContext(Dispatchers.IO) {
        val payload = buildJsonObject {
            put("title", title)
            putJsonArray("member_ids") {
                memberIds.forEach { add(it) }
            }
            put("group_mode", groupMode)
        }.toString()
        val req = Request.Builder()
            .url("${baseUrl(settings)}/api/groups")
            .withAuth(settings)
            .post(payload.toRequestBody(jsonMediaType))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}: $body")
            json.decodeFromString(body)
        }
    }

    suspend fun updateGroup(
        settings: AppSettings,
        groupId: String,
        title: String? = null,
        memberIds: List<String>? = null,
        groupMode: String? = null
    ): ConversationItem = withContext(Dispatchers.IO) {
        val payload = buildJsonObject {
            if (title != null) put("title", title)
            if (memberIds != null) {
                putJsonArray("member_ids") {
                    memberIds.forEach { add(it) }
                }
            }
            if (groupMode != null) put("group_mode", groupMode)
        }.toString()
        val req = Request.Builder()
            .url("${baseUrl(settings)}/api/groups/$groupId")
            .withAuth(settings)
            .patch(payload.toRequestBody(jsonMediaType))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}: $body")
            json.decodeFromString(body)
        }
    }

    suspend fun deleteConversation(settings: AppSettings, convId: String) =
        withContext(Dispatchers.IO) {
            val req = Request.Builder()
                .url("${baseUrl(settings)}/api/conversations/$convId")
                .withAuth(settings)
                .delete()
                .build()
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}")
            }
        }

    suspend fun listMessages(settings: AppSettings, convId: String): List<MessageItem> =
        withContext(Dispatchers.IO) {
            val req = Request.Builder()
                .url("${baseUrl(settings)}/api/conversations/$convId/messages")
                .withAuth(settings)
                .get()
                .build()
            client.newCall(req).execute().use { resp ->
                val body = resp.body?.string().orEmpty()
                if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}: $body")
                json.decodeFromString(body)
            }
        }

    suspend fun listMemories(settings: AppSettings): List<MemoryItem> = withContext(Dispatchers.IO) {
        val req = Request.Builder()
            .url("${baseUrl(settings)}/api/memories")
            .withAuth(settings)
            .get()
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}: $body")
            json.decodeFromString(body)
        }
    }

    suspend fun addMemory(
        settings: AppSettings,
        content: String,
        category: String = "fact"
    ): MemoryItem = withContext(Dispatchers.IO) {
        val payload = buildJsonObject {
            put("content", content)
            put("category", category)
        }.toString()
        val req = Request.Builder()
            .url("${baseUrl(settings)}/api/memories")
            .withAuth(settings)
            .post(payload.toRequestBody(jsonMediaType))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}: $body")
            json.decodeFromString(body)
        }
    }

    suspend fun deleteMemory(settings: AppSettings, memoryId: String) =
        withContext(Dispatchers.IO) {
            val req = Request.Builder()
                .url("${baseUrl(settings)}/api/memories/$memoryId")
                .withAuth(settings)
                .delete()
                .build()
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}")
            }
        }

    suspend fun listReminders(settings: AppSettings): List<ReminderItem> =
        withContext(Dispatchers.IO) {
            val req = Request.Builder()
                .url("${baseUrl(settings)}/api/reminders")
                .withAuth(settings)
                .get()
                .build()
            client.newCall(req).execute().use { resp ->
                val body = resp.body?.string().orEmpty()
                if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}: $body")
                json.decodeFromString(body)
            }
        }

    suspend fun deleteReminder(settings: AppSettings, reminderId: String) =
        withContext(Dispatchers.IO) {
            val req = Request.Builder()
                .url("${baseUrl(settings)}/api/reminders/$reminderId")
                .withAuth(settings)
                .delete()
                .build()
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}")
            }
        }

    suspend fun listTasks(settings: AppSettings): List<SubagentTaskItem> =
        withContext(Dispatchers.IO) {
            val req = Request.Builder()
                .url("${baseUrl(settings)}/api/tasks")
                .withAuth(settings)
                .get()
                .build()
            client.newCall(req).execute().use { resp ->
                val body = resp.body?.string().orEmpty()
                if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}: $body")
                json.decodeFromString(body)
            }
        }

    suspend fun deleteTask(settings: AppSettings, taskId: String) =
        withContext(Dispatchers.IO) {
            val req = Request.Builder()
                .url("${baseUrl(settings)}/api/tasks/$taskId")
                .withAuth(settings)
                .delete()
                .build()
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}")
            }
        }

    suspend fun listUnreadNotifications(settings: AppSettings): List<NotificationItem> =
        withContext(Dispatchers.IO) {
            val req = Request.Builder()
                .url("${baseUrl(settings)}/api/notifications?unread_only=true")
                .withAuth(settings)
                .get()
                .build()
            client.newCall(req).execute().use { resp ->
                val body = resp.body?.string().orEmpty()
                if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}: $body")
                json.decodeFromString(body)
            }
        }

    suspend fun listRecentNotifications(settings: AppSettings, limit: Int = 10): List<NotificationItem> =
        withContext(Dispatchers.IO) {
            val req = Request.Builder()
                .url("${baseUrl(settings)}/api/notifications?limit=$limit")
                .withAuth(settings)
                .get()
                .build()
            client.newCall(req).execute().use { resp ->
                val body = resp.body?.string().orEmpty()
                if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}: $body")
                json.decodeFromString(body)
            }
        }

    suspend fun listNotificationsSince(
        settings: AppSettings,
        since: String,
        limit: Int = 20
    ): List<NotificationItem> = withContext(Dispatchers.IO) {
        val enc = java.net.URLEncoder.encode(since, "UTF-8")
        val req = Request.Builder()
            .url("${baseUrl(settings)}/api/notifications?since=$enc&limit=$limit")
            .withAuth(settings)
            .get()
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}: $body")
            json.decodeFromString(body)
        }
    }

    suspend fun listActiveTurns(settings: AppSettings): List<ActiveTurnItem> =
        withContext(Dispatchers.IO) {
            val req = Request.Builder()
                .url("${baseUrl(settings)}/api/turns/active")
                .withAuth(settings)
                .get()
                .build()
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}")
                json.decodeFromString(resp.body?.string().orEmpty())
            }
        }

    suspend fun cancelTurn(settings: AppSettings, convId: String) =
        withContext(Dispatchers.IO) {
            val req = Request.Builder()
                .url("${baseUrl(settings)}/api/turns/$convId/cancel")
                .withAuth(settings)
                .post("{}".toRequestBody(jsonMediaType))
                .build()
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}")
            }
        }

    suspend fun steerTurn(
        settings: AppSettings,
        convId: String,
        message: String,
        imageBase64: String? = null,
        attachments: List<UploadedFileItem> = emptyList()
    ): Boolean = withContext(Dispatchers.IO) {
        val payload = buildJsonObject {
            put("message", message)
            if (!imageBase64.isNullOrBlank()) put("image_base64", imageBase64)
            if (attachments.isNotEmpty()) {
                putJsonArray("attachments") {
                    attachments.forEach { att ->
                        addJsonObject {
                            put("path", att.path)
                            put("abs_path", att.absPath)
                            put("filename", att.filename)
                            put("size", att.size)
                            put("sha256", att.sha256)
                            put("url", att.url)
                            put("is_text", att.isText)
                            put("text_preview", att.textPreview)
                        }
                    }
                }
            }
        }.toString()
        val req = Request.Builder()
            .url("${baseUrl(settings)}/api/turns/$convId/steer")
            .withAuth(settings)
            .post(payload.toRequestBody(jsonMediaType))
            .build()
        client.newCall(req).execute().use { resp ->
            if (!resp.isSuccessful) return@withContext false
            val body = resp.body?.string().orEmpty()
            runCatching {
                json.parseToJsonElement(body).jsonObject["steered"]?.jsonPrimitive?.content == "true"
            }.getOrDefault(false)
        }
    }

    suspend fun markNotificationsRead(settings: AppSettings, ids: List<String>) =
        withContext(Dispatchers.IO) {
            val payload = buildJsonObject {
                putJsonArray("ids") {
                    ids.forEach { add(it) }
                }
            }.toString()
            val req = Request.Builder()
                .url("${baseUrl(settings)}/api/notifications/read")
                .withAuth(settings)
                .post(payload.toRequestBody(jsonMediaType))
                .build()
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}")
            }
        }

    fun subscribeEvents(settings: AppSettings): Flow<BackgroundEvent> = flow {
        val req = Request.Builder()
            .url("${baseUrl(settings)}/api/events")
            .withAuth(settings)
            .header("Accept", "text/event-stream")
            .get()
            .build()

        val call = eventClient.newCall(req)
        val reg = currentCoroutineContext()[Job]?.invokeOnCompletion { cause ->
            if (cause != null) call.cancel()
        }
        try {
            call.execute().use { resp ->
                if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}")
                val source = resp.body?.source() ?: return@use
                var currentEvent = ""
                while (!source.exhausted()) {
                    val line = source.readUtf8Line() ?: break
                    if (line.isEmpty()) {
                        currentEvent = ""
                        continue
                    }
                    when {
                    line.startsWith("event:") -> currentEvent = line.removePrefix("event:").trim()
                    line.startsWith("data:") -> {
                        val raw = line.removePrefix("data:").trim()
                        if (raw.isEmpty()) continue
                        runCatching {
                            val obj = json.parseToJsonElement(raw).jsonObject
                            when (currentEvent) {
                                "task_created" -> {
                                    val task = obj["task"]?.let {
                                        json.decodeFromJsonElement(SubagentTaskItem.serializer(), it)
                                    }
                                    if (task != null) emit(BackgroundEvent.TaskCreated(task))
                                }
                                "task_update" -> {
                                    val task = obj["task"]?.let {
                                        json.decodeFromJsonElement(SubagentTaskItem.serializer(), it)
                                    }
                                    if (task != null) emit(BackgroundEvent.TaskUpdate(task))
                                }
                                "task_done" -> {
                                    val task = obj["task"]?.let {
                                        json.decodeFromJsonElement(SubagentTaskItem.serializer(), it)
                                    }
                                    val msg = obj["message"]?.let {
                                        runCatching {
                                            json.decodeFromJsonElement(MessageItem.serializer(), it)
                                        }.getOrNull()
                                    }
                                    val notif = obj["notification"]?.let {
                                        runCatching {
                                            json.decodeFromJsonElement(NotificationItem.serializer(), it)
                                        }.getOrNull()
                                    }
                                    val summary = obj["spoken_summary"]?.jsonPrimitive?.content.orEmpty()
                                    if (task != null) emit(BackgroundEvent.TaskDone(task, msg, summary, notif))
                                }
                                "task_failed" -> {
                                    val task = obj["task"]?.let {
                                        json.decodeFromJsonElement(SubagentTaskItem.serializer(), it)
                                    }
                                    val err = obj["error"]?.jsonPrimitive?.content.orEmpty()
                                    if (task != null) emit(BackgroundEvent.TaskFailed(task, err))
                                }
                                "proactive_message" -> {
                                    val notif = obj["notification"]?.let {
                                        runCatching {
                                            json.decodeFromJsonElement(NotificationItem.serializer(), it)
                                        }.getOrNull()
                                    }
                                    val msg = obj["message"]?.let {
                                        runCatching {
                                            json.decodeFromJsonElement(MessageItem.serializer(), it)
                                        }.getOrNull()
                                    }
                                    val summary = obj["spoken_summary"]?.jsonPrimitive?.content.orEmpty()
                                    if (notif != null) {
                                        emit(BackgroundEvent.ProactiveMessage(notif, msg, summary))
                                    }
                                }
                                "bot_updated" -> {
                                    val bot = obj["bot"]?.let {
                                        runCatching {
                                            json.decodeFromJsonElement(ConversationItem.serializer(), it)
                                        }.getOrNull()
                                    }
                                    if (bot != null) emit(BackgroundEvent.BotUpdated(bot))
                                }
                                "takeover_start" -> {
                                    val cid = obj["conversation_id"]?.jsonPrimitive?.content.orEmpty()
                                    val mid = obj["message_id"]?.jsonPrimitive?.content.orEmpty()
                                    val st = obj["status"]?.jsonPrimitive?.content ?: "Yuki 正在整理汇报…"
                                    val sid = obj["sender_id"]?.jsonPrimitive?.content.orEmpty()
                                    val sname = obj["sender_name"]?.jsonPrimitive?.content.orEmpty()
                                    val sav = obj["sender_avatar"]?.jsonPrimitive?.content.orEmpty()
                                    val srole = obj["sender_role"]?.jsonPrimitive?.content.orEmpty()
                                    if (cid.isNotBlank() && mid.isNotBlank()) {
                                        emit(BackgroundEvent.TakeoverStart(cid, mid, st, sid, sname, sav, srole))
                                    }
                                }
                                "takeover_delta" -> {
                                    val cid = obj["conversation_id"]?.jsonPrimitive?.content.orEmpty()
                                    val mid = obj["message_id"]?.jsonPrimitive?.content.orEmpty()
                                    val delta = obj["delta"]?.jsonPrimitive?.content.orEmpty()
                                    if (cid.isNotBlank() && mid.isNotBlank() && delta.isNotEmpty()) {
                                        emit(BackgroundEvent.TakeoverDelta(cid, mid, delta))
                                    }
                                }
                                "turn_done" -> {
                                    val cid = obj["conversation_id"]?.jsonPrimitive?.content.orEmpty()
                                    val mid = obj["message_id"]?.jsonPrimitive?.content.orEmpty()
                                    val msg = obj["message"]?.let {
                                        runCatching {
                                            json.decodeFromJsonElement(MessageItem.serializer(), it)
                                        }.getOrNull()
                                    }
                                    val notif = obj["notification"]?.let {
                                        runCatching {
                                            json.decodeFromJsonElement(NotificationItem.serializer(), it)
                                        }.getOrNull()
                                    }
                                    if (cid.isNotBlank()) {
                                        emit(BackgroundEvent.TurnDone(cid, mid, msg, notif))
                                    }
                                }
                            }
                        }
                    }
                }
            }
            }
        } finally {
            reg?.dispose()
        }
    }.flowOn(Dispatchers.IO)

    suspend fun uploadFile(
        settings: AppSettings,
        filename: String,
        bytes: ByteArray
    ): UploadedFileItem = withContext(Dispatchers.IO) {
        val body = MultipartBody.Builder()
            .setType(MultipartBody.FORM)
            .addFormDataPart(
                "file",
                filename.ifBlank { "file.bin" },
                bytes.toRequestBody("application/octet-stream".toMediaType())
            )
            .build()
        val req = Request.Builder()
            .url("${baseUrl(settings)}/api/uploads")
            .withAuth(settings)
            .post(body)
            .build()
        client.newCall(req).execute().use { resp ->
            val respBody = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}: $respBody")
            json.decodeFromString<UploadedFileItem>(respBody)
        }
    }

    fun streamChat(
        settings: AppSettings,
        conversationId: String?,
        message: String,
        imageBase64: String?,
        attachments: List<UploadedFileItem> = emptyList()
    ): Flow<StreamEvent> = flow {
        val payload = buildJsonObject {
            if (!conversationId.isNullOrBlank()) put("conversation_id", conversationId)
            put("message", message)
            put("persona", settings.personaId)
            if (!imageBase64.isNullOrBlank()) put("image_base64", imageBase64)
            if (attachments.isNotEmpty()) {
                putJsonArray("attachments") {
                    attachments.forEach { att ->
                        addJsonObject {
                            put("path", att.path)
                            put("abs_path", att.absPath)
                            put("filename", att.filename)
                            put("size", att.size)
                            put("sha256", att.sha256)
                            put("url", att.url)
                            put("is_text", att.isText)
                            put("text_preview", att.textPreview)
                        }
                    }
                }
            }
            if (settings.modelOverride.isNotBlank()) put("model", settings.modelOverride)
            put("enable_search", settings.enableSearch)
        }.toString()

        val req = Request.Builder()
            .url("${baseUrl(settings)}/api/chat/stream")
            .withAuth(settings)
            .header("Accept", "text/event-stream")
            .post(payload.toRequestBody(jsonMediaType))
            .build()

        val call = streamClient.newCall(req)
        val reg = currentCoroutineContext()[Job]?.invokeOnCompletion { cause ->
            if (cause != null) call.cancel()
        }
        try {
            call.execute().use { resp ->
                if (!resp.isSuccessful) {
                    val errBody = resp.body?.string().orEmpty()
                    emit(StreamEvent.Error("服务器返回 HTTP ${resp.code}: $errBody"))
                    return@use
                }
                val source = resp.body?.source() ?: run {
                    emit(StreamEvent.Error("空响应体"))
                    return@use
                }

                var currentEvent = ""
                while (!source.exhausted()) {
                    val line = source.readUtf8Line() ?: break
                    if (line.isEmpty()) {
                        currentEvent = ""
                        continue
                    }
                    when {
                        line.startsWith("event:") -> {
                            currentEvent = line.removePrefix("event:").trim()
                        }
                        line.startsWith("data:") -> {
                            val raw = line.removePrefix("data:").trim()
                            if (raw.isEmpty()) continue
                            runCatching {
                                val obj = json.parseToJsonElement(raw).jsonObject
                                when (currentEvent) {
                                    "meta" -> emit(
                                        StreamEvent.Meta(
                                            conversationId = obj["conversation_id"]?.jsonPrimitive?.content.orEmpty(),
                                            persona = obj["persona"]?.jsonPrimitive?.content.orEmpty(),
                                            messageId = obj["message_id"]?.jsonPrimitive?.content.orEmpty()
                                        )
                                    )
                                    "speaker_start" -> {
                                        val mid = obj["message_id"]?.jsonPrimitive?.content.orEmpty()
                                        val sid = obj["sender_id"]?.jsonPrimitive?.content.orEmpty()
                                        val sname = obj["sender_name"]?.jsonPrimitive?.content.orEmpty()
                                        val sav = obj["sender_avatar"]?.jsonPrimitive?.content.orEmpty()
                                        val srole = obj["sender_role"]?.jsonPrimitive?.content.orEmpty()
                                        val st = obj["status"]?.jsonPrimitive?.content ?: "正在思考…"
                                        if (mid.isNotBlank()) {
                                            emit(StreamEvent.SpeakerStart(mid, sid, sname, sav, srole, st))
                                        }
                                    }
                                    "speaker_done" -> {
                                        val msgElem = obj["message"]
                                        val parsed = msgElem?.let {
                                            json.decodeFromJsonElement(MessageItem.serializer(), it)
                                        }
                                        if (parsed != null) emit(StreamEvent.SpeakerDone(parsed))
                                    }
                                "status" -> emit(
                                    StreamEvent.Status(
                                        text = obj["text"]?.jsonPrimitive?.content.orEmpty(),
                                        messageId = obj["message_id"]?.jsonPrimitive?.content.orEmpty()
                                    )
                                )
                                "delta" -> emit(
                                    StreamEvent.Delta(
                                        text = obj["text"]?.jsonPrimitive?.content.orEmpty(),
                                        messageId = obj["message_id"]?.jsonPrimitive?.content.orEmpty()
                                    )
                                )
                                "image" -> emit(
                                    StreamEvent.Image(
                                        url = obj["url"]?.jsonPrimitive?.content.orEmpty(),
                                        prompt = obj["prompt"]?.jsonPrimitive?.content.orEmpty()
                                    )
                                )
                                "task_started" -> {
                                    val task = obj["task"]?.let {
                                        json.decodeFromJsonElement(SubagentTaskItem.serializer(), it)
                                    }
                                    if (task != null) emit(StreamEvent.TaskStarted(task))
                                }
                                "done" -> {
                                    val msgElem = obj["message"]
                                    val parsed = msgElem?.let {
                                        json.decodeFromJsonElement(MessageItem.serializer(), it)
                                    }
                                    emit(StreamEvent.Done(parsed))
                                }
                                "error" -> emit(
                                    StreamEvent.Error(
                                        obj["message"]?.jsonPrimitive?.content ?: "未知流式错误"
                                    )
                                )
                            }
                        }
                    }
                }
            }
            }
        } finally {
            reg?.dispose()
        }
    }.flowOn(Dispatchers.IO)
}
