package com.mygrok.app.data

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

@Serializable
data class PersonaItem(
    val id: String,
    val name: String,
    val tagline: String
)

@Serializable
data class ConversationItem(
    val id: String,
    val title: String,
    val persona: String = "grok",
    val kind: String = "worker",
    val avatar: String = "🤖",
    @SerialName("role_desc") val roleDesc: String = "",
    @SerialName("bot_status") val botStatus: String = "idle",
    @SerialName("session_id") val sessionId: String = "",
    @SerialName("project_id") val projectId: String = "general",
    @SerialName("member_ids") val memberIds: List<String> = emptyList(),
    @SerialName("group_mode") val groupMode: String = "smart",
    @SerialName("created_at") val createdAt: String = "",
    @SerialName("updated_at") val updatedAt: String = "",
    @SerialName("last_message") val lastMessage: String? = null
)

@Serializable
data class MessageItem(
    val id: String,
    @SerialName("conversation_id") val conversationId: String = "",
    val role: String,
    val content: String,
    @SerialName("image_url") val imageUrl: String? = null,
    @SerialName("tool_events") val toolEvents: List<String> = emptyList(),
    @SerialName("sender_id") val senderId: String = "",
    @SerialName("sender_name") val senderName: String = "",
    @SerialName("sender_avatar") val senderAvatar: String = "",
    @SerialName("sender_role") val senderRole: String = "",
    @SerialName("created_at") val createdAt: String = ""
)

@Serializable
data class MemoryItem(
    val id: String,
    val category: String = "fact",
    val content: String,
    @SerialName("created_at") val createdAt: String = "",
    @SerialName("updated_at") val updatedAt: String = ""
)

@Serializable
data class ReminderItem(
    val id: String,
    val title: String,
    val note: String = "",
    @SerialName("trigger_at") val triggerAt: String = "",
    val status: String = "pending",
    @SerialName("created_at") val createdAt: String = ""
)

@Serializable
data class SubagentTaskItem(
    val id: String,
    @SerialName("conversation_id") val conversationId: String = "",
    @SerialName("session_id") val sessionId: String = "",
    @SerialName("project_id") val projectId: String = "general",
    val title: String,
    val goal: String = "",
    val status: String = "running",
    @SerialName("progress_text") val progressText: String = "",
    val result: String = "",
    @SerialName("image_url") val imageUrl: String? = null,
    val steps: List<String> = emptyList(),
    @SerialName("depends_on") val dependsOn: List<String> = emptyList(),
    @SerialName("rework_count") val reworkCount: Int = 0,
    @SerialName("created_at") val createdAt: String = "",
    @SerialName("updated_at") val updatedAt: String = ""
)

@Serializable
data class NotificationItem(
    val id: String,
    @SerialName("conversation_id") val conversationId: String = "",
    val title: String,
    val body: String,
    val kind: String = "heartbeat",
    @SerialName("is_read") val isRead: Boolean = false,
    @SerialName("created_at") val createdAt: String = ""
)

@Serializable
data class HealthResponse(
    val status: String = "ok",
    @SerialName("default_model") val defaultModel: String = "",
    @SerialName("auth_enabled") val authEnabled: Boolean = false,
    @SerialName("search_backend") val searchBackend: String = ""
)

data class AppSettings(
    val serverUrl: String = "http://192.168.1.50:8000",
    val authToken: String = "",
    val modelOverride: String = "",
    val personaId: String = "grok",
    val enableSearch: Boolean = true,
    val autoSpeak: Boolean = false,
    val targetFps: Int = 120,
    val backgroundPushEnabled: Boolean = true
)

sealed interface StreamEvent {
    data class Meta(
        val conversationId: String,
        val persona: String,
        val messageId: String = ""
    ) : StreamEvent
    data class SpeakerStart(
        val messageId: String,
        val senderId: String,
        val senderName: String,
        val senderAvatar: String,
        val senderRole: String,
        val status: String
    ) : StreamEvent
    data class SpeakerDone(val message: MessageItem) : StreamEvent
    data class Status(val text: String, val messageId: String = "") : StreamEvent
    data class Delta(val text: String, val messageId: String = "") : StreamEvent
    data class Image(val url: String, val prompt: String) : StreamEvent
    data class TaskStarted(val task: SubagentTaskItem) : StreamEvent
    data class Done(val message: MessageItem?) : StreamEvent
    data class Error(val message: String) : StreamEvent
}

sealed interface BackgroundEvent {
    data class TaskCreated(val task: SubagentTaskItem) : BackgroundEvent
    data class TaskUpdate(val task: SubagentTaskItem) : BackgroundEvent
    data class TaskDone(
        val task: SubagentTaskItem,
        val message: MessageItem?,
        val spokenSummary: String,
        val notification: NotificationItem? = null
    ) : BackgroundEvent
    data class TaskFailed(val task: SubagentTaskItem, val error: String) : BackgroundEvent
    data class ProactiveMessage(
        val notification: NotificationItem,
        val message: MessageItem?,
        val spokenSummary: String
    ) : BackgroundEvent
    data class BotUpdated(val bot: ConversationItem) : BackgroundEvent
    data class TakeoverStart(
        val conversationId: String,
        val messageId: String,
        val status: String,
        val senderId: String = "",
        val senderName: String = "",
        val senderAvatar: String = "",
        val senderRole: String = ""
    ) : BackgroundEvent
    data class TakeoverDelta(
        val conversationId: String,
        val messageId: String,
        val delta: String
    ) : BackgroundEvent
    data class TurnDone(
        val conversationId: String,
        val messageId: String,
        val message: MessageItem?,
        val notification: NotificationItem? = null
    ) : BackgroundEvent
}

@Serializable
data class ActiveTurnItem(
    @SerialName("conversation_id") val conversationId: String = "",
    @SerialName("message_id") val messageId: String = "",
    val status: String? = null,
    val content: String = "",
    @SerialName("tool_events") val toolEvents: List<String> = emptyList(),
    @SerialName("image_url") val imageUrl: String? = null,
    @SerialName("sender_id") val senderId: String = "",
    @SerialName("sender_name") val senderName: String = "",
    @SerialName("sender_avatar") val senderAvatar: String = "",
    @SerialName("sender_role") val senderRole: String = ""
)

@Serializable
data class UploadedFileItem(
    val path: String = "",
    @SerialName("abs_path") val absPath: String = "",
    val filename: String = "",
    val size: Long = 0L,
    val sha256: String = "",
    val url: String = "",
    @SerialName("is_text") val isText: Boolean = false,
    @SerialName("text_preview") val textPreview: String = ""
)
