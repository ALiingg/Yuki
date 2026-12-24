package com.mygrok.app.ui

import android.app.Application
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.net.Uri
import android.util.Base64
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.mygrok.app.data.AppSettings
import com.mygrok.app.data.BackgroundEvent
import com.mygrok.app.data.ConversationItem
import com.mygrok.app.data.MemoryItem
import com.mygrok.app.data.MessageItem
import com.mygrok.app.data.MyGrokApi
import com.mygrok.app.data.PersonaItem
import com.mygrok.app.data.ReminderItem
import com.mygrok.app.data.SettingsStore
import com.mygrok.app.data.StreamEvent
import com.mygrok.app.data.SubagentTaskItem
import com.mygrok.app.notify.YukiNotifier
import com.mygrok.app.update.AppUpdater
import com.mygrok.app.update.UpdateState
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.ByteArrayOutputStream
import java.util.UUID

data class ChatUiState(
    val settings: AppSettings = AppSettings(),
    val personas: List<PersonaItem> = listOf(
        PersonaItem("grok", "Yuki 雪女", "温柔治愈、细腻暖心、带点小俏皮"),
        PersonaItem("geek", "极客技术", "硬核架构、代码优先"),
        PersonaItem("concise", "极简助手", "要点提炼、惜字如金")
    ),
    val conversations: List<ConversationItem> = emptyList(),
    val currentConversationId: String? = null,
    val messages: List<MessageItem> = emptyList(),
    val inputText: String = "",
    val attachedImageUri: Uri? = null,
    val attachedImageBase64: String? = null,
    val isStreaming: Boolean = false,
    val streamingMessageId: String? = null,
    val liveStatus: String? = null,
    val errorBanner: String? = null,
    val connectionMessage: String? = null,
    val memories: List<MemoryItem> = emptyList(),
    val reminders: List<ReminderItem> = emptyList(),
    val subagentTasks: List<SubagentTaskItem> = emptyList(),
    val subagentToast: String? = null,
    val pendingSpokenText: String? = null,
    val updateState: UpdateState = UpdateState.Idle,
    val updateDismissed: Boolean = false
)

class ChatViewModel(application: Application) : AndroidViewModel(application) {
    private val store = SettingsStore(application)
    private val api = MyGrokApi()

    private val _uiState = MutableStateFlow(ChatUiState(settings = store.load()))
    val uiState: StateFlow<ChatUiState> = _uiState.asStateFlow()

    // Isolated hot state for the actively streaming bubble so the rest of the screen never recomposes
    private val _streamingText = MutableStateFlow("")
    val streamingText: StateFlow<String> = _streamingText.asStateFlow()

    private var streamJob: Job? = null
    private var eventStreamJob: Job? = null
    private val pendingBgMessages = mutableListOf<MessageItem>()
    var voiceModeActive: Boolean = false

    init {
        refreshAll()
        startBackgroundEventListener()
        checkForUpdates(silent = true)
    }

    fun checkForUpdates(silent: Boolean = false) {
        viewModelScope.launch {
            if (!silent) {
                _uiState.update { it.copy(updateState = UpdateState.Checking, updateDismissed = false) }
            }
            runCatching { AppUpdater.checkLatestRelease() }
                .onSuccess { info ->
                    if (info != null) {
                        _uiState.update { it.copy(updateState = UpdateState.Available(info), updateDismissed = false) }
                    } else if (!silent) {
                        _uiState.update { it.copy(updateState = UpdateState.UpToDate(AppUpdater.currentVersion())) }
                    }
                }
                .onFailure { err ->
                    if (!silent) {
                        _uiState.update { it.copy(updateState = UpdateState.Error("检查更新失败：${err.message}")) }
                    }
                }
        }
    }

    fun downloadAndInstallUpdate() {
        val current = _uiState.value.updateState
        val info = when (current) {
            is UpdateState.Available -> current.info
            is UpdateState.ReadyToInstall -> {
                val started = AppUpdater.launchInstall(getApplication(), current.apkFile)
                if (!started) {
                    _uiState.update {
                        it.copy(errorBanner = "请先在系统设置中允许 Yuki 安装未知应用，授权后再点一次「立即安装」")
                    }
                }
                return
            }
            else -> return
        }
        viewModelScope.launch {
            _uiState.update { it.copy(updateState = UpdateState.Downloading(info, 0)) }
            runCatching {
                AppUpdater.downloadApk(getApplication(), info) { pct ->
                    _uiState.update { it.copy(updateState = UpdateState.Downloading(info, pct)) }
                }
            }.onSuccess { apkFile ->
                _uiState.update { it.copy(updateState = UpdateState.ReadyToInstall(info, apkFile)) }
                val started = AppUpdater.launchInstall(getApplication(), apkFile)
                if (!started) {
                    _uiState.update {
                        it.copy(errorBanner = "请先授权「允许安装未知应用」，授权后点击「立即安装」即可自动升级")
                    }
                }
            }.onFailure { err ->
                _uiState.update { it.copy(updateState = UpdateState.Error("更新失败：${err.message}")) }
            }
        }
    }

    fun dismissUpdateBanner() {
        _uiState.update { it.copy(updateDismissed = true) }
    }

    private fun startBackgroundEventListener() {
        eventStreamJob?.cancel()
        eventStreamJob = viewModelScope.launch {
            while (isActive) {
                val settings = _uiState.value.settings
                runCatching {
                    api.subscribeEvents(settings).collect { ev ->
                        when (ev) {
                            is BackgroundEvent.TaskCreated -> upsertTask(ev.task)
                            is BackgroundEvent.TaskUpdate -> upsertTask(ev.task)
                            is BackgroundEvent.TaskDone -> {
                                upsertTask(ev.task)
                                _uiState.update { s ->
                                    val reportMsg = ev.message
                                    val shouldAppend = reportMsg != null &&
                                        (s.currentConversationId == null || s.currentConversationId == ev.task.conversationId) &&
                                        s.messages.none { it.id == reportMsg.id }
                                    val nextMsgs = if (shouldAppend && reportMsg != null) {
                                        if (s.isStreaming) {
                                            if (pendingBgMessages.none { it.id == reportMsg.id }) {
                                                pendingBgMessages.add(reportMsg)
                                            }
                                            s.messages
                                        } else {
                                            s.messages + reportMsg
                                        }
                                    } else {
                                        s.messages
                                    }
                                    val speak = if (voiceModeActive || s.settings.autoSpeak) {
                                        ev.spokenSummary.ifBlank { "后台任务「${ev.task.title}」已完成。" }
                                    } else {
                                        s.pendingSpokenText
                                    }
                                    s.copy(
                                        messages = nextMsgs,
                                        subagentToast = "已完成：${ev.task.title}（点此查看）",
                                        pendingSpokenText = speak
                                    )
                                }
                                refreshConversationsOnly()
                            }
                            is BackgroundEvent.TaskFailed -> {
                                upsertTask(ev.task)
                                _uiState.update {
                                    it.copy(subagentToast = "子智能体失败：${ev.task.title}")
                                }
                            }
                            is BackgroundEvent.ProactiveMessage -> {
                                val notif = ev.notification
                                val ctx = getApplication<Application>()
                                YukiNotifier.show(
                                    context = ctx,
                                    id = notif.id,
                                    title = "Yuki · ${notif.title}",
                                    body = notif.body
                                )
                                launch {
                                    runCatching { api.markNotificationsRead(settings, listOf(notif.id)) }
                                }
                                _uiState.update { s ->
                                    val incoming = ev.message
                                    val shouldAppend = incoming != null &&
                                        (s.currentConversationId == null || s.currentConversationId == notif.conversationId) &&
                                        s.messages.none { it.id == incoming.id }
                                    val speak = if (voiceModeActive || s.settings.autoSpeak) {
                                        ev.spokenSummary.ifBlank { notif.body }
                                    } else {
                                        s.pendingSpokenText
                                    }
                                    s.copy(
                                        currentConversationId = s.currentConversationId ?: notif.conversationId.ifBlank { null },
                                        messages = if (shouldAppend) s.messages + incoming!! else s.messages,
                                        subagentToast = "❄ ${notif.title}：${notif.body.take(26)}",
                                        pendingSpokenText = speak
                                    )
                                }
                                refreshConversationsOnly()
                            }
                            is BackgroundEvent.BotUpdated -> {
                                val bot = ev.bot
                                _uiState.update { s ->
                                    val rest = s.conversations.filterNot { it.id == bot.id }
                                    val next = if (bot.kind == "master") {
                                        listOf(bot) + rest
                                    } else {
                                        val masters = rest.filter { it.kind == "master" }
                                        val workers = rest.filterNot { it.kind == "master" }
                                        masters + listOf(bot) + workers
                                    }
                                    s.copy(conversations = next)
                                }
                                if (bot.botStatus != "running" && !_uiState.value.isStreaming && _uiState.value.currentConversationId == bot.id) {
                                    selectConversation(bot)
                                }
                            }
                        }
                    }
                }
                delay(3000)
            }
        }
    }

    private fun upsertTask(task: SubagentTaskItem) {
        _uiState.update { state ->
            val rest = state.subagentTasks.filterNot { it.id == task.id }
            state.copy(subagentTasks = listOf(task) + rest)
        }
    }

    fun refreshAll() {
        viewModelScope.launch {
            val s = _uiState.value.settings
            runCatching { api.listPersonas(s) }.onSuccess { list ->
                if (list.isNotEmpty()) _uiState.update { it.copy(personas = list) }
            }
            runCatching { api.listConversations(s) }.onSuccess { list ->
                val needSelect = _uiState.value.currentConversationId == null && list.isNotEmpty()
                _uiState.update { it.copy(conversations = list) }
                if (needSelect) {
                    val master = list.firstOrNull { it.kind == "master" } ?: list.first()
                    selectConversation(master)
                }
            }
            runCatching { api.listTasks(s) }.onSuccess { list ->
                _uiState.update { it.copy(subagentTasks = list) }
            }
        }
    }

    private fun refreshConversationsOnly() {
        viewModelScope.launch {
            runCatching { api.listConversations(_uiState.value.settings) }.onSuccess { list ->
                _uiState.update { it.copy(conversations = list) }
            }
        }
    }

    fun updateInput(text: String) {
        _uiState.update { it.copy(inputText = text) }
    }

    fun clearError() {
        _uiState.update { it.copy(errorBanner = null) }
    }

    fun dismissSubagentToast() {
        _uiState.update { it.copy(subagentToast = null) }
    }

    fun clearConnectionMessage() {
        _uiState.update { it.copy(connectionMessage = null) }
    }

    fun consumePendingSpokenText() {
        _uiState.update { it.copy(pendingSpokenText = null) }
    }

    fun selectPersona(personaId: String) {
        val updated = _uiState.value.settings.copy(personaId = personaId)
        store.save(updated)
        _uiState.update { it.copy(settings = updated) }
    }

    fun toggleSearch() {
        val updated = _uiState.value.settings.copy(enableSearch = !_uiState.value.settings.enableSearch)
        store.save(updated)
        _uiState.update { it.copy(settings = updated) }
    }

    fun saveSettings(newSettings: AppSettings) {
        store.save(newSettings)
        _uiState.update { it.copy(settings = newSettings, connectionMessage = null) }
        refreshAll()
        startBackgroundEventListener()
    }

    fun testConnection(candidate: AppSettings) {
        viewModelScope.launch {
            _uiState.update { it.copy(connectionMessage = "正在测试连接…") }
            runCatching { api.health(candidate) }
                .onSuccess { h ->
                    _uiState.update {
                        it.copy(
                            connectionMessage = "连接成功 · 模型: ${h.defaultModel} · 搜索: ${h.searchBackend}"
                        )
                    }
                }
                .onFailure { err ->
                    _uiState.update {
                        it.copy(connectionMessage = "连接失败: ${err.message}")
                    }
                }
        }
    }

    fun createBot(name: String, roleDesc: String, avatar: String) {
        val cleanName = name.trim()
        if (cleanName.isEmpty()) return
        val cleanRole = roleDesc.trim().ifEmpty { "专属执行助手" }
        val cleanAvatar = avatar.trim().ifEmpty { "🤖" }
        viewModelScope.launch {
            runCatching { api.createBot(_uiState.value.settings, cleanName, cleanRole, cleanAvatar) }
                .onSuccess { bot ->
                    _uiState.update { s ->
                        val rest = s.conversations.filterNot { it.id == bot.id }
                        val masters = rest.filter { it.kind == "master" }
                        val workers = rest.filterNot { it.kind == "master" }
                        s.copy(conversations = masters + listOf(bot) + workers)
                    }
                    selectConversation(bot)
                }
                .onFailure { err ->
                    _uiState.update { it.copy(errorBanner = "创建机器人失败: ${err.message}") }
                }
        }
    }

    fun startNewConversation() {
        streamJob?.cancel()
        _streamingText.value = ""
        _uiState.update {
            it.copy(
                currentConversationId = null,
                messages = emptyList(),
                isStreaming = false,
                streamingMessageId = null,
                liveStatus = null,
                errorBanner = null
            )
        }
    }

    fun selectConversation(conv: ConversationItem) {
        streamJob?.cancel()
        _streamingText.value = ""
        _uiState.update {
            it.copy(
                currentConversationId = conv.id,
                isStreaming = false,
                streamingMessageId = null,
                liveStatus = null,
                errorBanner = null
            )
        }
        viewModelScope.launch {
            runCatching { api.listMessages(_uiState.value.settings, conv.id) }
                .onSuccess { msgs ->
                    _uiState.update { it.copy(messages = msgs) }
                }
                .onFailure { err ->
                    _uiState.update { it.copy(errorBanner = "加载消息失败: ${err.message}") }
                }
        }
    }

    fun deleteConversation(convId: String) {
        viewModelScope.launch {
            runCatching { api.deleteConversation(_uiState.value.settings, convId) }
                .onSuccess {
                    val wasCurrent = _uiState.value.currentConversationId == convId
                    _uiState.update { state ->
                        state.copy(
                            conversations = state.conversations.filterNot { it.id == convId },
                            currentConversationId = if (wasCurrent) null else state.currentConversationId,
                            messages = if (wasCurrent) emptyList() else state.messages
                        )
                    }
                }
                .onFailure { err ->
                    _uiState.update { it.copy(errorBanner = "删除对话失败: ${err.message}") }
                }
        }
    }

    fun attachImage(uri: Uri) {
        viewModelScope.launch {
            val encoded = withContext(Dispatchers.IO) { encodeUriToBase64(uri) }
            if (encoded != null) {
                _uiState.update { it.copy(attachedImageUri = uri, attachedImageBase64 = encoded) }
            } else {
                _uiState.update { it.copy(errorBanner = "图片读取失败") }
            }
        }
    }

    fun clearAttachedImage() {
        _uiState.update { it.copy(attachedImageUri = null, attachedImageBase64 = null) }
    }

    private fun encodeUriToBase64(uri: Uri): String? {
        return runCatching {
            val resolver = getApplication<Application>().contentResolver
            resolver.openInputStream(uri)?.use { stream ->
                val raw = BitmapFactory.decodeStream(stream) ?: return null
                val maxDim = 1280
                val scale = minOf(1f, maxDim.toFloat() / maxOf(raw.width, raw.height))
                val bmp = if (scale < 1f) {
                    Bitmap.createScaledBitmap(
                        raw,
                        (raw.width * scale).toInt(),
                        (raw.height * scale).toInt(),
                        true
                    )
                } else {
                    raw
                }
                val out = ByteArrayOutputStream()
                bmp.compress(Bitmap.CompressFormat.JPEG, 82, out)
                "data:image/jpeg;base64," + Base64.encodeToString(out.toByteArray(), Base64.NO_WRAP)
            }
        }.getOrNull()
    }

    fun stopStreaming() {
        val partial = _streamingText.value
        val activeId = _uiState.value.streamingMessageId
        streamJob?.cancel()
        _uiState.update { s ->
            val updatedMessages = if (activeId != null) {
                if (partial.isNotEmpty()) {
                    s.messages.map { m -> if (m.id == activeId) m.copy(content = partial) else m }
                } else {
                    s.messages.filterNot { m ->
                        m.id == activeId && m.content.isBlank() && m.imageUrl == null && m.toolEvents.isEmpty()
                    }
                }
            } else {
                s.messages
            }
            val flushed = flushPendingBgMessagesLocked(s.currentConversationId, updatedMessages)
            s.copy(
                isStreaming = false,
                streamingMessageId = null,
                liveStatus = null,
                messages = flushed
            )
        }
        _streamingText.value = ""
    }

    private fun flushPendingBgMessagesLocked(
        convId: String?,
        base: List<MessageItem>
    ): List<MessageItem> {
        if (pendingBgMessages.isEmpty()) return base
        val toAdd = pendingBgMessages.filter { m ->
            (convId == null || m.conversationId.isBlank() || m.conversationId == convId) &&
                base.none { it.id == m.id }
        }
        pendingBgMessages.clear()
        return if (toAdd.isEmpty()) base else base + toAdd
    }

    fun sendMessage(overridePrompt: String? = null) {
        val state = _uiState.value
        if (state.isStreaming) {
            stopStreaming()
        }
        val text = (overridePrompt ?: state.inputText).trim()
        val imgB64 = state.attachedImageBase64
        if (text.isEmpty() && imgB64 == null) return

        val effectivePrompt = text.ifEmpty { "请帮我分析这张图片" }
        val userMsg = MessageItem(
            id = "local-user-${UUID.randomUUID()}",
            conversationId = state.currentConversationId.orEmpty(),
            role = "user",
            content = effectivePrompt,
            imageUrl = imgB64
        )
        val assistantLocalId = "local-ai-${UUID.randomUUID()}"
        val assistantPlaceholder = MessageItem(
            id = assistantLocalId,
            conversationId = state.currentConversationId.orEmpty(),
            role = "assistant",
            content = ""
        )

        _streamingText.value = ""
        _uiState.update {
            it.copy(
                inputText = if (overridePrompt == null) "" else it.inputText,
                attachedImageUri = null,
                attachedImageBase64 = null,
                messages = it.messages + userMsg + assistantPlaceholder,
                isStreaming = true,
                streamingMessageId = assistantLocalId,
                liveStatus = "Yuki 正在思考…",
                errorBanner = null
            )
        }

        streamJob = viewModelScope.launch {
            val contentBuilder = StringBuilder()
            var generatedImage: String? = null
            val toolEvents = mutableListOf<String>()
            var lastFlushMs = 0L
            var clearedStatus = false

            runCatching {
                api.streamChat(
                    settings = state.settings,
                    conversationId = state.currentConversationId,
                    message = effectivePrompt,
                    imageBase64 = imgB64
                ).collect { ev ->
                    when (ev) {
                        is StreamEvent.Meta -> {
                            _uiState.update { it.copy(currentConversationId = ev.conversationId) }
                        }
                        is StreamEvent.Status -> {
                            toolEvents.add(ev.text)
                            clearedStatus = false
                            _uiState.update { s ->
                                s.copy(
                                    liveStatus = ev.text,
                                    messages = s.messages.map { m ->
                                        if (m.id == assistantLocalId) m.copy(toolEvents = toolEvents.toList()) else m
                                    }
                                )
                            }
                        }
                        is StreamEvent.TaskStarted -> {
                            upsertTask(ev.task)
                        }
                        is StreamEvent.Delta -> {
                            contentBuilder.append(ev.text)
                            if (!clearedStatus) {
                                clearedStatus = true
                                _uiState.update { it.copy(liveStatus = null) }
                            }
                            val now = android.os.SystemClock.uptimeMillis()
                            if (now - lastFlushMs >= 36L) {
                                lastFlushMs = now
                                _streamingText.value = contentBuilder.toString()
                            }
                        }
                        is StreamEvent.Image -> {
                            generatedImage = ev.url
                            _uiState.update { s ->
                                s.copy(
                                    messages = s.messages.map { m ->
                                        if (m.id == assistantLocalId) m.copy(imageUrl = generatedImage) else m
                                    }
                                )
                            }
                        }
                        is StreamEvent.Done -> {
                            val finalText = ev.message?.content?.ifBlank { contentBuilder.toString() }
                                ?: contentBuilder.toString()
                            val finalImage = ev.message?.imageUrl ?: generatedImage
                            val finalTools = if (!ev.message?.toolEvents.isNullOrEmpty()) {
                                ev.message!!.toolEvents
                            } else {
                                toolEvents.toList()
                            }
                            _streamingText.value = finalText
                            _uiState.update { s ->
                                val updated = s.messages.map { m ->
                                    if (m.id == assistantLocalId) {
                                        m.copy(
                                            conversationId = ev.message?.conversationId ?: m.conversationId,
                                            content = finalText,
                                            imageUrl = finalImage,
                                            toolEvents = finalTools,
                                            createdAt = ev.message?.createdAt ?: m.createdAt
                                        )
                                    } else {
                                        m
                                    }
                                }
                                s.copy(
                                    isStreaming = false,
                                    streamingMessageId = null,
                                    liveStatus = null,
                                    pendingSpokenText = if (voiceModeActive || s.settings.autoSpeak) finalText else s.pendingSpokenText,
                                    // Keep the exact same local id so LazyColumn never destroys/flashes the bubble
                                    messages = flushPendingBgMessagesLocked(s.currentConversationId, updated)
                                )
                            }
                            _streamingText.value = ""
                            refreshConversationsOnly()
                        }
                        is StreamEvent.Error -> {
                            val partial = contentBuilder.toString()
                            _uiState.update { s ->
                                val base = if (partial.isNotEmpty()) {
                                    s.messages.map { m -> if (m.id == assistantLocalId) m.copy(content = partial) else m }
                                } else {
                                    s.messages
                                }
                                s.copy(
                                    isStreaming = false,
                                    streamingMessageId = null,
                                    liveStatus = null,
                                    errorBanner = ev.message,
                                    messages = flushPendingBgMessagesLocked(s.currentConversationId, base)
                                )
                            }
                            _streamingText.value = ""
                        }
                    }
                }
            }.onFailure { err ->
                val partial = contentBuilder.toString()
                _uiState.update { s ->
                    val base = if (partial.isNotEmpty()) {
                        s.messages.map { m -> if (m.id == assistantLocalId) m.copy(content = partial) else m }
                    } else {
                        s.messages
                    }
                    s.copy(
                        isStreaming = false,
                        streamingMessageId = null,
                        liveStatus = null,
                        errorBanner = "请求中断: ${err.message}",
                        messages = flushPendingBgMessagesLocked(s.currentConversationId, base)
                    )
                }
                _streamingText.value = ""
            }

            if (_uiState.value.isStreaming) {
                val finalSoFar = contentBuilder.toString()
                _uiState.update { s ->
                    s.copy(
                        isStreaming = false,
                        streamingMessageId = null,
                        liveStatus = null,
                        messages = if (finalSoFar.isNotEmpty()) {
                            s.messages.map { m -> if (m.id == assistantLocalId) m.copy(content = finalSoFar) else m }
                        } else {
                            s.messages
                        }
                    )
                }
                _streamingText.value = ""
            }
        }
    }

    // --- Memories, Reminders & Tasks ---

    fun loadMemoriesAndReminders() {
        viewModelScope.launch {
            val s = _uiState.value.settings
            runCatching { api.listMemories(s) }.onSuccess { list ->
                _uiState.update { it.copy(memories = list) }
            }
            runCatching { api.listReminders(s) }.onSuccess { list ->
                _uiState.update { it.copy(reminders = list) }
            }
            runCatching { api.listTasks(s) }.onSuccess { list ->
                _uiState.update { it.copy(subagentTasks = list) }
            }
        }
    }

    fun addMemory(content: String, category: String = "fact") {
        if (content.isBlank()) return
        viewModelScope.launch {
            runCatching { api.addMemory(_uiState.value.settings, content.trim(), category) }
                .onSuccess { mem ->
                    _uiState.update { it.copy(memories = listOf(mem) + it.memories.filterNot { x -> x.id == mem.id }) }
                }
                .onFailure { err ->
                    _uiState.update { it.copy(errorBanner = "保存记忆失败: ${err.message}") }
                }
        }
    }

    fun deleteMemory(id: String) {
        viewModelScope.launch {
            runCatching { api.deleteMemory(_uiState.value.settings, id) }
                .onSuccess {
                    _uiState.update { it.copy(memories = it.memories.filterNot { m -> m.id == id }) }
                }
        }
    }

    fun deleteReminder(id: String) {
        viewModelScope.launch {
            runCatching { api.deleteReminder(_uiState.value.settings, id) }
                .onSuccess {
                    _uiState.update { it.copy(reminders = it.reminders.filterNot { r -> r.id == id }) }
                }
        }
    }

    fun deleteTask(id: String) {
        viewModelScope.launch {
            runCatching { api.deleteTask(_uiState.value.settings, id) }
                .onSuccess {
                    _uiState.update { it.copy(subagentTasks = it.subagentTasks.filterNot { t -> t.id == id }) }
                }
        }
    }
}
