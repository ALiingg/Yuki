package com.mygrok.app.ui

import android.app.Application
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.net.Uri
import android.provider.OpenableColumns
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
import com.mygrok.app.data.UploadedFileItem
import com.mygrok.app.notify.YukiNotifier
import com.mygrok.app.notify.YukiPushService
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
    val attachedFiles: List<UploadedFileItem> = emptyList(),
    val uploadingFile: Boolean = false,
    val isStreaming: Boolean = false,
    val streamingMessageId: String? = null,
    val streamingConvIds: Set<String> = emptySet(),
    val activeSpeakerStatuses: Map<String, String?> = emptyMap(),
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
    private val api = MyGrokApi.shared

    private val _uiState = MutableStateFlow(ChatUiState(settings = store.load()))
    val uiState: StateFlow<ChatUiState> = _uiState.asStateFlow()

    // Isolated hot state for the actively streaming bubble so the rest of the screen never recomposes
    private val _streamingText = MutableStateFlow("")
    val streamingText: StateFlow<String> = _streamingText.asStateFlow()

    private data class ActiveStream(
        val gen: Long,
        val isGroup: Boolean = false,
        val userMsg: MessageItem,
        var assistantMsg: MessageItem,
        var liveStatus: String?,
        val contentBuilder: StringBuilder,
        val toolEvents: MutableList<String>,
        val speakerMsgs: MutableMap<String, MessageItem> = mutableMapOf(),
        val speakerBuilders: MutableMap<String, StringBuilder> = mutableMapOf(),
        val speakerStatuses: MutableMap<String, String?> = mutableMapOf(),
        var lastEventAtMs: Long = android.os.SystemClock.uptimeMillis(),
        var job: Job? = null
    )

    private data class ActiveTakeover(
        var assistantMsg: MessageItem,
        var liveStatus: String?,
        val contentBuilder: StringBuilder,
        var lastFlushMs: Long = 0L,
        var lastEventAtMs: Long = android.os.SystemClock.uptimeMillis()
    )

    private val activeStreams = mutableMapOf<String, ActiveStream>()
    private val activeTakeovers = mutableMapOf<String, ActiveTakeover>()
    private val messageCache = mutableMapOf<String, List<MessageItem>>()
    private var streamGenSeq = 0L
    private var eventStreamJob: Job? = null
    private var activeTurnWatchdogJob: Job? = null
    private var loadMessagesJob: Job? = null
    private var lastBackgroundedAtMs: Long = 0L
    private var pendingSelectConvId: String? = null
    private val pendingBgMessages = mutableListOf<MessageItem>()
    var voiceModeActive: Boolean = false

    companion object {
        // Decouple Markdown re-parse cadence (~18Hz) from 120/240Hz display refresh rate
        private const val STREAM_FLUSH_MS = 55L
    }

    private fun currentConvKey(): String = _uiState.value.currentConversationId ?: "__pending__"

    private fun allBusyConvIds(): Set<String> = activeStreams.keys + activeTakeovers.keys

    private fun findStreamKeyByGen(gen: Long): String? =
        activeStreams.entries.firstOrNull { it.value.gen == gen }?.key

    /**
     * Upsert a server assistant message into the message list without creating duplicates:
     * matches by exact server ID, optional preferredLocalId, trailing local-ai placeholder, or identical trailing assistant bubble.
     */
    private fun upsertAssistantBubble(
        messages: List<MessageItem>,
        serverMsg: MessageItem,
        preferredLocalId: String? = null
    ): List<MessageItem> {
        if (messages.any { it.id == serverMsg.id }) {
            return messages.map { m -> if (m.id == serverMsg.id) serverMsg else m }
        }
        if (preferredLocalId != null && messages.any { it.id == preferredLocalId }) {
            return messages.map { m -> if (m.id == preferredLocalId) serverMsg else m }
        }
        val last = messages.lastOrNull()
        if (last != null && last.role == "assistant") {
            if (last.id.startsWith("local-ai-") ||
                (serverMsg.content.isNotBlank() && last.content == serverMsg.content)
            ) {
                return messages.dropLast(1) + serverMsg
            }
        }
        return messages + serverMsg
    }

    private fun mergeActiveStream(convId: String, msgs: List<MessageItem>): List<MessageItem> {
        var out = msgs.toMutableList()
        val st = activeStreams[convId]
        if (st != null) {
            val hasUser = out.takeLast(3).any {
                it.id == st.userMsg.id || (it.role == "user" && it.content == st.userMsg.content)
            }
            if (!hasUser) {
                out.add(st.userMsg)
            }
            if (st.isGroup) {
                for ((sid, spMsg) in st.speakerMsgs) {
                    val liveTxt = st.speakerBuilders[sid]?.toString() ?: spMsg.content
                    out = upsertAssistantBubble(out, spMsg.copy(content = liveTxt)).toMutableList()
                }
            } else {
                out = upsertAssistantBubble(
                    out,
                    st.assistantMsg.copy(content = st.contentBuilder.toString()),
                    preferredLocalId = st.assistantMsg.id
                ).toMutableList()
            }
        }
        val tk = activeTakeovers[convId]
        if (tk != null) {
            out = upsertAssistantBubble(
                out,
                tk.assistantMsg.copy(content = tk.contentBuilder.toString())
            ).toMutableList()
        }
        return out
    }

    init {
        refreshAll()
        startBackgroundEventListener()
        startActiveTurnWatchdog()
        checkForUpdates(silent = true)
    }

    /**
     * Called from MainActivity.onStop(): pause the duplicate foreground /api/events SSE
     * when YukiPushService is active in the background so we don't keep two sockets open.
     */
    fun onAppBackgrounded() {
        lastBackgroundedAtMs = android.os.SystemClock.uptimeMillis()
        if (_uiState.value.settings.backgroundPushEnabled) {
            eventStreamJob?.cancel()
            eventStreamJob = null
        }
    }

    /**
     * Called from MainActivity.onResume(): immediately heals any mobile socket sleep
     * and reconciles active turns + completed messages so the UI never stays frozen.
     */
    fun onAppForegrounded() {
        val now = android.os.SystemClock.uptimeMillis()
        val bgDuration = if (lastBackgroundedAtMs > 0L) now - lastBackgroundedAtMs else Long.MAX_VALUE
        _uiState.update { s ->
            val err = s.errorBanner.orEmpty()
            if (err.startsWith("连接波动") || err.startsWith("请求中断")) {
                s.copy(errorBanner = null)
            } else {
                s
            }
        }
        if (eventStreamJob?.isActive != true) {
            startBackgroundEventListener()
        }
        val shouldReload = bgDuration >= 3000L || activeStreams.isNotEmpty() || activeTakeovers.isNotEmpty() ||
            _uiState.value.subagentTasks.any { it.status == "running" || it.status == "queued" }
        viewModelScope.launch {
            reconcileActiveTurnsAndCurrentChat(forceReloadMessages = shouldReload)
            if (shouldReload) {
                refreshConversationsOnly()
                runCatching { api.listTasks(_uiState.value.settings) }.onSuccess { list ->
                    _uiState.update { it.copy(subagentTasks = list) }
                }
            }
        }
    }

    fun selectConversationById(convId: String) {
        if (convId.isBlank()) return
        pendingSelectConvId = convId
        val existing = _uiState.value.conversations.firstOrNull { it.id == convId }
        if (existing != null) {
            pendingSelectConvId = null
            selectConversation(existing)
            return
        }
        viewModelScope.launch {
            runCatching { api.listConversations(_uiState.value.settings) }.onSuccess { list ->
                _uiState.update { it.copy(conversations = list) }
                list.firstOrNull { it.id == convId }?.let {
                    pendingSelectConvId = null
                    selectConversation(it)
                }
            }
        }
    }

    fun sendTestNotification() {
        val ctx = getApplication<Application>()
        if (!YukiNotifier.hasNotificationPermission(ctx)) {
            _uiState.update {
                it.copy(connectionMessage = "⚠️ 系统通知权限未开启，请点下方「系统通知设置」允许 Yuki 通知。")
            }
            return
        }
        _uiState.update {
            it.copy(connectionMessage = "3 秒后发送微信同款测试横幅，请立刻返回手机桌面查看顶部弹出效果…")
        }
        viewModelScope.launch {
            delay(3000L)
            val ok = YukiNotifier.show(
                context = ctx,
                id = "yuki-test-${System.currentTimeMillis()}",
                title = "Yuki ❄️",
                body = "测试成功！现在我发消息就像微信一样直接从顶部弹出来啦～",
                conversationId = _uiState.value.currentConversationId.orEmpty()
            )
            _uiState.update {
                it.copy(
                    connectionMessage = if (ok) {
                        "已发出测试通知！若仍只在下拉栏，请点「系统通知设置」（直达渠道页）确认里面的「悬浮通知」开关已开。"
                    } else {
                        "⚠️ 通知发送被系统拦截，请点「系统通知设置」检查权限。"
                    }
                )
            }
        }
    }

    private fun startActiveTurnWatchdog() {
        activeTurnWatchdogJob?.cancel()
        activeTurnWatchdogJob = viewModelScope.launch {
            while (isActive) {
                delay(4000L)
                // Only poll /api/turns/active when an in-flight stream/takeover has gone silent >= 8s
                val now = android.os.SystemClock.uptimeMillis()
                val staleStream = activeStreams.values.any { now - it.lastEventAtMs >= 8000L }
                val staleTakeover = activeTakeovers.values.any { now - it.lastEventAtMs >= 8000L }
                if (staleStream || staleTakeover) {
                    reconcileActiveTurnsAndCurrentChat(forceReloadMessages = false)
                }
            }
        }
    }

    private suspend fun reconcileActiveTurnsAndCurrentChat(
        targetConvId: String? = null,
        forceReloadMessages: Boolean = false
    ) {
        val s = _uiState.value.settings
        val turns = runCatching { api.listActiveTurns(s) }.getOrNull() ?: return
        val activeTurnMap = turns.filter { it.conversationId.isNotBlank() && it.messageId.isNotBlank() }
            .associateBy { it.conversationId }

        var needReloadCurrent = forceReloadMessages

        // 1. Update / attach any live server-side turns (backfills steps & content if SSE dropped!)
        for ((cid, t) in activeTurnMap) {
            if (activeStreams.containsKey(cid)) {
                val st = activeStreams[cid]
                if (st != null && t.toolEvents.size > st.toolEvents.size) {
                    st.toolEvents.clear()
                    st.toolEvents.addAll(t.toolEvents)
                    st.liveStatus = t.status
                    if (t.content.length > st.contentBuilder.length) {
                        st.contentBuilder.clear()
                        st.contentBuilder.append(t.content)
                    }
                    st.assistantMsg = st.assistantMsg.copy(
                        content = st.contentBuilder.toString(),
                        toolEvents = st.toolEvents.toList()
                    )
                    if (_uiState.value.currentConversationId == cid) {
                        _streamingText.value = st.contentBuilder.toString()
                        _uiState.update { ui ->
                            ui.copy(
                                liveStatus = t.status,
                                messages = ui.messages.map { m ->
                                    if (m.id == st.assistantMsg.id) st.assistantMsg else m
                                }
                            )
                        }
                    }
                }
                continue
            }
            val msg = MessageItem(
                id = t.messageId,
                conversationId = cid,
                role = "assistant",
                content = t.content,
                imageUrl = t.imageUrl,
                toolEvents = t.toolEvents,
                senderId = t.senderId,
                senderName = t.senderName,
                senderAvatar = t.senderAvatar,
                senderRole = t.senderRole
            )
            activeTakeovers[cid] = ActiveTakeover(
                assistantMsg = msg,
                liveStatus = t.status,
                contentBuilder = StringBuilder(t.content)
            )
            if (_uiState.value.currentConversationId == cid) {
                _streamingText.value = t.content
                _uiState.update { ui ->
                    val nextMsgs = upsertAssistantBubble(ui.messages, msg)
                    ui.copy(
                        messages = nextMsgs,
                        isStreaming = true,
                        streamingMessageId = msg.id,
                        liveStatus = t.status,
                        streamingConvIds = allBusyConvIds()
                    )
                }
            }
        }

        // 2. Clear any takeover that has ALREADY finished on 10400 (missed turn_done while backgrounded)
        val finishedTakeovers = activeTakeovers.keys.filter { it !in activeTurnMap }
        for (cid in finishedTakeovers) {
            val removed = activeTakeovers.remove(cid)
            if (_uiState.value.currentConversationId == cid) {
                needReloadCurrent = true
                _streamingText.value = ""
                _uiState.update { ui ->
                    val sameMsg = removed != null && ui.streamingMessageId == removed.assistantMsg.id
                    ui.copy(
                        isStreaming = if (sameMsg) false else ui.isStreaming,
                        streamingMessageId = if (sameMsg) null else ui.streamingMessageId,
                        liveStatus = if (sameMsg) null else ui.liveStatus,
                        streamingConvIds = allBusyConvIds()
                    )
                }
            }
        }
        _uiState.update { it.copy(streamingConvIds = allBusyConvIds()) }

        // 3. Reload current conversation messages when returning from background or when a turn finished
        val convToReload = targetConvId ?: _uiState.value.currentConversationId
        if (needReloadCurrent && !convToReload.isNullOrBlank()) {
            runCatching { api.listMessages(s, convToReload) }.onSuccess { msgs ->
                messageCache[convToReload] = msgs
                if (_uiState.value.currentConversationId == convToReload) {
                    val liveNow = activeStreams[convToReload]
                    val tkNow = if (liveNow == null) activeTakeovers[convToReload] else null
                    val merged = mergeActiveStream(convToReload, msgs)
                    val cur = _uiState.value
                    val nextStreaming = liveNow != null || tkNow != null
                    val nextStreamId = liveNow?.assistantMsg?.id ?: tkNow?.assistantMsg?.id
                    val nextStatus = liveNow?.liveStatus ?: tkNow?.liveStatus
                    _streamingText.value = liveNow?.contentBuilder?.toString()
                        ?: tkNow?.contentBuilder?.toString().orEmpty()
                    if (cur.messages != merged || cur.isStreaming != nextStreaming ||
                        cur.streamingMessageId != nextStreamId || cur.liveStatus != nextStatus
                    ) {
                        _uiState.update { ui ->
                            ui.copy(
                                messages = merged,
                                isStreaming = nextStreaming,
                                streamingMessageId = nextStreamId,
                                liveStatus = nextStatus,
                                streamingConvIds = allBusyConvIds()
                            )
                        }
                    }
                }
            }
        }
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
                    var firstEvent = true
                    api.subscribeEvents(settings).collect { ev ->
                        if (firstEvent) {
                            firstEvent = false
                            // On reconnect, backfill any active turn steps/messages/tasks missed during drop or backend restart
                            launch {
                                reconcileActiveTurnsAndCurrentChat(forceReloadMessages = false)
                                runCatching { api.listTasks(_uiState.value.settings) }.onSuccess { list ->
                                    _uiState.update { it.copy(subagentTasks = list) }
                                }
                            }
                        }
                        when (ev) {
                            is BackgroundEvent.TaskCreated -> upsertTask(ev.task)
                            is BackgroundEvent.TaskUpdate -> upsertTask(ev.task)
                            is BackgroundEvent.TakeoverStart -> {
                                // Skip if this client is already streaming this conversation directly via /api/chat/stream
                                if (activeStreams.containsKey(ev.conversationId)) return@collect
                                val nowMs = android.os.SystemClock.uptimeMillis()
                                val existingTk = activeTakeovers[ev.conversationId]
                                val msg = if (existingTk != null && existingTk.assistantMsg.id == ev.messageId) {
                                    existingTk.liveStatus = ev.status
                                    existingTk.lastEventAtMs = nowMs
                                    if (ev.status !in existingTk.assistantMsg.toolEvents) {
                                        existingTk.assistantMsg = existingTk.assistantMsg.copy(
                                            toolEvents = existingTk.assistantMsg.toolEvents + ev.status
                                        )
                                    }
                                    existingTk.assistantMsg
                                } else {
                                    val fresh = MessageItem(
                                        id = ev.messageId,
                                        conversationId = ev.conversationId,
                                        role = "assistant",
                                        content = "",
                                        toolEvents = listOf(ev.status),
                                        senderId = ev.senderId,
                                        senderName = ev.senderName,
                                        senderAvatar = ev.senderAvatar,
                                        senderRole = ev.senderRole
                                    )
                                    activeTakeovers[ev.conversationId] = ActiveTakeover(
                                        assistantMsg = fresh,
                                        liveStatus = ev.status,
                                        contentBuilder = StringBuilder(),
                                        lastEventAtMs = nowMs
                                    )
                                    // Backfill any earlier steps/content already accumulated on 10400
                                    launch { reconcileActiveTurnsAndCurrentChat(forceReloadMessages = false) }
                                    fresh
                                }
                                val viewing = _uiState.value.currentConversationId == null ||
                                    _uiState.value.currentConversationId == ev.conversationId
                                if (viewing && !activeStreams.containsKey(ev.conversationId)) {
                                    if (_uiState.value.streamingMessageId != msg.id) {
                                        _streamingText.value = activeTakeovers[ev.conversationId]?.contentBuilder?.toString().orEmpty()
                                    }
                                    _uiState.update { s ->
                                        val nextMsgs = upsertAssistantBubble(s.messages, msg)
                                        s.copy(
                                            messages = nextMsgs,
                                            isStreaming = true,
                                            streamingMessageId = msg.id,
                                            liveStatus = ev.status,
                                            streamingConvIds = allBusyConvIds()
                                        )
                                    }
                                } else {
                                    _uiState.update { it.copy(streamingConvIds = allBusyConvIds()) }
                                }
                            }
                            is BackgroundEvent.TakeoverDelta -> {
                                if (activeStreams.containsKey(ev.conversationId)) return@collect
                                val tk = activeTakeovers[ev.conversationId]
                                if (tk != null) {
                                    val now = android.os.SystemClock.uptimeMillis()
                                    tk.lastEventAtMs = now
                                    tk.contentBuilder.append(ev.delta)
                                    val clearedStatus = tk.liveStatus != null
                                    tk.liveStatus = null
                                    val viewing = _uiState.value.currentConversationId == null ||
                                        _uiState.value.currentConversationId == ev.conversationId
                                    if (viewing && _uiState.value.streamingMessageId == ev.messageId) {
                                        if (clearedStatus) {
                                            _uiState.update { it.copy(liveStatus = null) }
                                        }
                                        if (now - tk.lastFlushMs >= STREAM_FLUSH_MS) {
                                            tk.lastFlushMs = now
                                            _streamingText.value = tk.contentBuilder.toString()
                                        }
                                    }
                                }
                            }
                            is BackgroundEvent.TurnDone -> {
                                if (activeStreams.containsKey(ev.conversationId)) return@collect
                                val hadTakeover = activeTakeovers.remove(ev.conversationId) != null
                                val finalMsg = ev.message
                                val viewingTakeover = hadTakeover &&
                                    (_uiState.value.streamingMessageId == ev.messageId ||
                                        (finalMsg != null && _uiState.value.streamingMessageId == finalMsg.id))
                                if (viewingTakeover && finalMsg != null) {
                                    _streamingText.value = finalMsg.content
                                }
                                _uiState.update { s ->
                                    val sameConv = s.currentConversationId == null ||
                                        s.currentConversationId == ev.conversationId
                                    val nextMsgs = if (finalMsg != null && sameConv) {
                                        upsertAssistantBubble(s.messages, finalMsg, preferredLocalId = ev.messageId)
                                    } else {
                                        s.messages
                                    }
                                    if (sameConv && !s.currentConversationId.isNullOrBlank()) {
                                        messageCache[s.currentConversationId] = nextMsgs
                                    }
                                    s.copy(
                                        messages = nextMsgs,
                                        isStreaming = if (viewingTakeover) false else s.isStreaming,
                                        streamingMessageId = if (viewingTakeover) null else s.streamingMessageId,
                                        liveStatus = if (viewingTakeover) null else s.liveStatus,
                                        streamingConvIds = allBusyConvIds()
                                    )
                                }
                                if (viewingTakeover) {
                                    _streamingText.value = ""
                                }
                                if (finalMsg != null && finalMsg.content.isNotBlank()) {
                                    val nid = ev.notification?.id ?: "reply-${finalMsg.id}"
                                    val created = ev.notification?.createdAt.orEmpty()
                                    val bgPushOn = _uiState.value.settings.backgroundPushEnabled
                                    if (YukiNotifier.isAppInForeground) {
                                        // Already reading in foreground — mark seen so background service won't buzz
                                        store.markNotifShownIfNew(nid, created)
                                    } else if (!bgPushOn && store.markNotifShownIfNew(nid, created)) {
                                        YukiNotifier.show(
                                            context = getApplication(),
                                            id = nid,
                                            title = ev.notification?.title?.ifBlank { null } ?: "Yuki 回复了你",
                                            body = finalMsg.content.take(240),
                                            conversationId = ev.conversationId
                                        )
                                    }
                                }
                                refreshConversationsOnly()
                            }
                            is BackgroundEvent.TaskDone -> {
                                upsertTask(ev.task)
                                val hadTakeover = activeTakeovers.remove(ev.task.conversationId) != null
                                val reportMsg = ev.message
                                val viewingTakeover = hadTakeover &&
                                    reportMsg != null &&
                                    _uiState.value.streamingMessageId == reportMsg.id
                                if (viewingTakeover && reportMsg != null) {
                                    _streamingText.value = reportMsg.content
                                }
                                _uiState.update { s ->
                                    val sameConv = s.currentConversationId == null ||
                                        s.currentConversationId == ev.task.conversationId
                                    val nextMsgs = if (reportMsg != null && sameConv) {
                                        if (s.isStreaming && !viewingTakeover) {
                                            if (pendingBgMessages.none { it.id == reportMsg.id }) {
                                                pendingBgMessages.add(reportMsg)
                                            }
                                            s.messages
                                        } else {
                                            upsertAssistantBubble(s.messages, reportMsg)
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
                                        isStreaming = if (viewingTakeover) false else s.isStreaming,
                                        streamingMessageId = if (viewingTakeover) null else s.streamingMessageId,
                                        liveStatus = if (viewingTakeover) null else s.liveStatus,
                                        streamingConvIds = allBusyConvIds(),
                                        subagentToast = "已完成：${ev.task.title}（点此查看）",
                                        pendingSpokenText = speak
                                    )
                                }
                                if (viewingTakeover) {
                                    _streamingText.value = ""
                                }
                                val taskNid = ev.notification?.id ?: "task-done-${ev.task.id}"
                                val taskCreated = ev.notification?.createdAt.orEmpty()
                                val bgPushOn = _uiState.value.settings.backgroundPushEnabled
                                if (YukiNotifier.isAppInForeground) {
                                    store.markNotifShownIfNew(taskNid, taskCreated)
                                } else if (!bgPushOn && store.markNotifShownIfNew(taskNid, taskCreated)) {
                                    YukiNotifier.show(
                                        context = getApplication(),
                                        id = taskNid,
                                        title = ev.notification?.title?.ifBlank { null } ?: "Yuki · 已完成：${ev.task.title}",
                                        body = ev.notification?.body?.ifBlank { null }
                                            ?: ev.spokenSummary.ifBlank { ev.task.result.take(200) },
                                        conversationId = ev.task.conversationId
                                    )
                                }
                                refreshConversationsOnly()
                            }
                            is BackgroundEvent.TaskFailed -> {
                                activeTakeovers.remove(ev.task.conversationId)
                                upsertTask(ev.task)
                                val failNid = "task-failed-${ev.task.id}"
                                val bgPushOn = _uiState.value.settings.backgroundPushEnabled
                                if (YukiNotifier.isAppInForeground) {
                                    store.markNotifShownIfNew(failNid)
                                } else if (!bgPushOn && store.markNotifShownIfNew(failNid)) {
                                    YukiNotifier.show(
                                        context = getApplication(),
                                        id = failNid,
                                        title = "Yuki · 任务失败：${ev.task.title}",
                                        body = ev.error.ifBlank { "后台任务执行失败" },
                                        conversationId = ev.task.conversationId
                                    )
                                }
                                _uiState.update {
                                    it.copy(
                                        streamingConvIds = allBusyConvIds(),
                                        subagentToast = "子智能体失败：${ev.task.title}"
                                    )
                                }
                            }
                            is BackgroundEvent.ProactiveMessage -> {
                                val notif = ev.notification
                                val ctx = getApplication<Application>()
                                val bgPushOn = _uiState.value.settings.backgroundPushEnabled
                                if (YukiNotifier.isAppInForeground) {
                                    store.markNotifShownIfNew(notif.id, notif.createdAt)
                                } else if (!bgPushOn && store.markNotifShownIfNew(notif.id, notif.createdAt)) {
                                    YukiNotifier.show(
                                        context = ctx,
                                        id = notif.id,
                                        title = "Yuki · ${notif.title}",
                                        body = notif.body,
                                        conversationId = notif.conversationId
                                    )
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
                                // Reload current worker bot messages both when a new order starts AND when it finishes
                                if (!activeStreams.containsKey(bot.id) && _uiState.value.currentConversationId == bot.id) {
                                    reloadCurrentMessages(bot.id)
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
                val targetId = pendingSelectConvId
                val needSelect = (targetId != null || _uiState.value.currentConversationId == null) && list.isNotEmpty()
                _uiState.update { it.copy(conversations = list) }
                if (needSelect) {
                    val chosen = targetId?.let { tid -> list.firstOrNull { it.id == tid } }
                        ?: list.firstOrNull { it.kind == "master" }
                        ?: list.first()
                    if (targetId != null && chosen.id == targetId) {
                        pendingSelectConvId = null
                    }
                    selectConversation(chosen)
                }
            }
            runCatching { api.listActiveTurns(s) }.onSuccess { turns ->
                for (t in turns) {
                    if (t.conversationId.isBlank() || t.messageId.isBlank()) continue
                    if (activeStreams.containsKey(t.conversationId)) continue
                    val msg = MessageItem(
                        id = t.messageId,
                        conversationId = t.conversationId,
                        role = "assistant",
                        content = t.content,
                        imageUrl = t.imageUrl,
                        toolEvents = t.toolEvents
                    )
                    activeTakeovers[t.conversationId] = ActiveTakeover(
                        assistantMsg = msg,
                        liveStatus = t.status,
                        contentBuilder = StringBuilder(t.content)
                    )
                    if (_uiState.value.currentConversationId == t.conversationId) {
                        _streamingText.value = t.content
                        _uiState.update { st ->
                            val nextMsgs = if (st.messages.any { it.id == msg.id }) {
                                st.messages.map { m -> if (m.id == msg.id) msg else m }
                            } else {
                                st.messages + msg
                            }
                            st.copy(
                                messages = nextMsgs,
                                isStreaming = true,
                                streamingMessageId = msg.id,
                                liveStatus = t.status,
                                streamingConvIds = allBusyConvIds()
                            )
                        }
                    }
                }
                _uiState.update { it.copy(streamingConvIds = allBusyConvIds()) }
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
        YukiPushService.syncState(getApplication())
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
        val cleanRole = roleDesc.trim().ifEmpty { "专属执行助手" }
        val cleanAvatar = avatar.trim().ifEmpty { "orbit" }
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

    fun createGroup(title: String, memberIds: List<String>, groupMode: String = "smart") {
        val cleanTitle = title.trim().ifEmpty { "机器人作战群" }
        val cleanMembers = memberIds.distinct().ifEmpty {
            listOfNotNull(_uiState.value.conversations.firstOrNull { it.kind == "master" }?.id)
        }
        viewModelScope.launch {
            runCatching { api.createGroup(_uiState.value.settings, cleanTitle, cleanMembers, groupMode) }
                .onSuccess { group ->
                    _uiState.update { s ->
                        val rest = s.conversations.filterNot { it.id == group.id }
                        val masters = rest.filter { it.kind == "master" }
                        val others = rest.filterNot { it.kind == "master" }
                        s.copy(conversations = masters + listOf(group) + others)
                    }
                    selectConversation(group)
                }
                .onFailure { err ->
                    _uiState.update { it.copy(errorBanner = "创建群聊失败: ${err.message}") }
                }
        }
    }

    fun updateGroup(groupId: String, title: String? = null, memberIds: List<String>? = null, groupMode: String? = null) {
        viewModelScope.launch {
            runCatching { api.updateGroup(_uiState.value.settings, groupId, title, memberIds, groupMode) }
                .onSuccess { updated ->
                    _uiState.update { s ->
                        s.copy(
                            conversations = s.conversations.map { if (it.id == updated.id) updated else it },
                            subagentToast = "已更新群聊「${updated.title}」"
                        )
                    }
                }
                .onFailure { err ->
                    _uiState.update { it.copy(errorBanner = "更新群聊失败: ${err.message}") }
                }
        }
    }

    fun insertMention(name: String) {
        _uiState.update { s ->
            val cur = s.inputText
            val sep = if (cur.isEmpty() || cur.endsWith(" ") || cur.endsWith("\n")) "" else " "
            s.copy(inputText = "$cur$sep@$name ")
        }
    }

    fun startNewConversation() {
        // Keep any existing bot streams running in the background when switching away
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

    private fun reloadCurrentMessages(convId: String) {
        viewModelScope.launch {
            runCatching { api.listMessages(_uiState.value.settings, convId) }
                .onSuccess { msgs ->
                    if (_uiState.value.currentConversationId == convId) {
                        val merged = mergeActiveStream(convId, msgs)
                        _uiState.update { it.copy(messages = merged) }
                    }
                }
        }
    }

    fun selectConversation(conv: ConversationItem) {
        // Never cancel active streams in other conversations when switching bots!
        val active = activeStreams[conv.id]
        val takeover = if (active == null) activeTakeovers[conv.id] else null
        val cached = messageCache[conv.id]?.let { mergeActiveStream(conv.id, it) }
        _streamingText.value = active?.contentBuilder?.toString()
            ?: takeover?.contentBuilder?.toString().orEmpty()
        _uiState.update {
            it.copy(
                currentConversationId = conv.id,
                messages = cached ?: if (it.currentConversationId == conv.id) it.messages else emptyList(),
                isStreaming = active != null || takeover != null,
                streamingMessageId = active?.assistantMsg?.id ?: takeover?.assistantMsg?.id,
                liveStatus = active?.liveStatus ?: takeover?.liveStatus,
                errorBanner = null
            )
        }
        loadMessagesJob?.cancel()
        loadMessagesJob = viewModelScope.launch {
            runCatching { api.listMessages(_uiState.value.settings, conv.id) }
                .onSuccess { msgs ->
                    messageCache[conv.id] = msgs
                    if (_uiState.value.currentConversationId == conv.id) {
                        val liveNow = activeStreams[conv.id]
                        val tkNow = if (liveNow == null) activeTakeovers[conv.id] else null
                        val merged = mergeActiveStream(conv.id, msgs)
                        _streamingText.value = liveNow?.contentBuilder?.toString()
                            ?: tkNow?.contentBuilder?.toString().orEmpty()
                        _uiState.update {
                            it.copy(
                                messages = merged,
                                isStreaming = liveNow != null || tkNow != null,
                                streamingMessageId = liveNow?.assistantMsg?.id ?: tkNow?.assistantMsg?.id,
                                liveStatus = liveNow?.liveStatus ?: tkNow?.liveStatus
                            )
                        }
                    }
                }
                .onFailure { err ->
                    if (err is kotlinx.coroutines.CancellationException) return@onFailure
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

    fun attachFile(uri: Uri) {
        val resolver = getApplication<Application>().contentResolver
        val mime = resolver.getType(uri).orEmpty()
        if (mime.startsWith("image/")) {
            attachImage(uri)
            return
        }
        viewModelScope.launch {
            _uiState.update { it.copy(uploadingFile = true, errorBanner = null) }
            val result = withContext(Dispatchers.IO) {
                runCatching {
                    var filename = "file"
                    resolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { c ->
                        if (c.moveToFirst()) {
                            val idx = c.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                            if (idx >= 0) {
                                val name = c.getString(idx)
                                if (!name.isNullOrBlank()) filename = name
                            }
                        }
                    }
                    val bytes = resolver.openInputStream(uri)?.use { it.readBytes() }
                        ?: throw IllegalStateException("无法读取所选文件")
                    if (bytes.size > 50 * 1024 * 1024) {
                        throw IllegalStateException("文件过大（上限 50MB）")
                    }
                    api.uploadFile(_uiState.value.settings, filename, bytes)
                }
            }
            result.onSuccess { uploaded ->
                _uiState.update {
                    it.copy(
                        uploadingFile = false,
                        attachedFiles = it.attachedFiles + uploaded
                    )
                }
            }.onFailure { err ->
                _uiState.update {
                    it.copy(
                        uploadingFile = false,
                        errorBanner = "上传文件失败: ${err.message}"
                    )
                }
            }
        }
    }

    fun removeAttachedFile(index: Int) {
        _uiState.update { s ->
            if (index in s.attachedFiles.indices) {
                s.copy(attachedFiles = s.attachedFiles.filterIndexed { i, _ -> i != index })
            } else {
                s
            }
        }
    }

    private fun formatFileSize(size: Long): String = when {
        size >= 1024L * 1024L -> String.format("%.1f MB", size.toDouble() / (1024.0 * 1024.0))
        size >= 1024L -> String.format("%.1f KB", size.toDouble() / 1024.0)
        else -> "$size B"
    }

    private fun encodeUriToBase64(uri: Uri): String? {
        return runCatching {
            val resolver = getApplication<Application>().contentResolver
            val maxDim = 1280
            // Pass 1: probe dimensions without allocating a full 50MP bitmap in RAM
            val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
            resolver.openInputStream(uri)?.use { BitmapFactory.decodeStream(it, null, bounds) }
            val origW = bounds.outWidth
            val origH = bounds.outHeight
            if (origW <= 0 || origH <= 0) return null

            var sampleSize = 1
            while ((origW / (sampleSize * 2)) >= maxDim || (origH / (sampleSize * 2)) >= maxDim) {
                sampleSize *= 2
            }

            // Pass 2: decode downsampled bitmap
            val decodeOpts = BitmapFactory.Options().apply { inSampleSize = sampleSize }
            val raw = resolver.openInputStream(uri)?.use {
                BitmapFactory.decodeStream(it, null, decodeOpts)
            } ?: return null

            var scaled: Bitmap? = null
            try {
                val scale = minOf(1f, maxDim.toFloat() / maxOf(raw.width, raw.height))
                val bmp = if (scale < 1f) {
                    Bitmap.createScaledBitmap(
                        raw,
                        (raw.width * scale).toInt().coerceAtLeast(1),
                        (raw.height * scale).toInt().coerceAtLeast(1),
                        true
                    ).also { scaled = it }
                } else {
                    raw
                }
                val out = ByteArrayOutputStream()
                bmp.compress(Bitmap.CompressFormat.JPEG, 82, out)
                "data:image/jpeg;base64," + Base64.encodeToString(out.toByteArray(), Base64.NO_WRAP)
            } finally {
                if (scaled != null && scaled !== raw) scaled?.recycle()
                raw.recycle()
            }
        }.getOrNull()
    }

    fun stopStreaming() {
        stopStreamingFor(currentConvKey(), notifyServer = true)
    }

    private fun stopStreamingFor(convKey: String, notifyServer: Boolean = true) {
        val st = activeStreams.remove(convKey)
        val tk = activeTakeovers.remove(convKey)
        if (st == null && tk == null) return
        st?.job?.cancel()
        if (notifyServer && convKey != "__pending__") {
            val settings = _uiState.value.settings
            viewModelScope.launch {
                runCatching { api.cancelTurn(settings, convKey) }
            }
        }
        val partial = st?.contentBuilder?.toString() ?: tk?.contentBuilder?.toString().orEmpty()
        val activeId = st?.assistantMsg?.id ?: tk?.assistantMsg?.id
        val isViewing = currentConvKey() == convKey
        _uiState.update { s ->
            if (!isViewing) {
                s.copy(streamingConvIds = allBusyConvIds())
            } else {
                val updatedMessages = if (activeId != null) {
                    if (partial.isNotEmpty()) {
                        s.messages.map { m -> if (m.id == activeId) m.copy(content = partial) else m }
                    } else {
                        s.messages.mapNotNull { m ->
                            if (m.id == activeId) {
                                if (m.content.isBlank() && m.imageUrl == null && m.toolEvents.isEmpty()) {
                                    null
                                } else if (m.content.isBlank() && m.toolEvents.isNotEmpty()) {
                                    // Preserve thinking & tool-call records when explicitly stopped
                                    m.copy(content = "（已中止，以上为已执行的思考与工具调用记录）")
                                } else {
                                    m
                                }
                            } else {
                                m
                            }
                        }
                    }
                } else {
                    s.messages
                }
                val flushed = flushPendingBgMessagesLocked(s.currentConversationId, updatedMessages)
                s.copy(
                    isStreaming = false,
                    streamingMessageId = null,
                    streamingConvIds = allBusyConvIds(),
                    liveStatus = null,
                    messages = flushed
                )
            }
        }
        if (isViewing) {
            _streamingText.value = ""
        }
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
        val initialKey = currentConvKey()
        val text = (overridePrompt ?: state.inputText).trim()
        val imgB64 = state.attachedImageBase64
        val files = state.attachedFiles
        if (text.isEmpty() && imgB64 == null && files.isEmpty()) return

        val effectivePrompt = text.ifEmpty {
            if (files.isNotEmpty()) "请查看并处理我上传的文件" else "请帮我分析这张图片"
        }

        // Native live steer: if a turn is already running in this conversation, inject
        // the steer message into Codex `turn/steer` WITHOUT interrupting or wiping traces!
        val isLiveBusy = initialKey != "__pending__" &&
            (activeStreams.containsKey(initialKey) || activeTakeovers.containsKey(initialKey))
        if (isLiveBusy) {
            _uiState.update {
                it.copy(
                    inputText = if (overridePrompt == null) "" else it.inputText,
                    attachedImageUri = null,
                    attachedImageBase64 = null,
                    attachedFiles = emptyList(),
                    subagentToast = "已发送引导（未打断当前思考与执行）",
                    errorBanner = null
                )
            }
            viewModelScope.launch {
                val steered = runCatching {
                    api.steerTurn(
                        settings = state.settings,
                        convId = initialKey,
                        message = effectivePrompt,
                        imageBase64 = imgB64,
                        attachments = files
                    )
                }.getOrDefault(false)
                if (!steered) {
                    // Turn finished right before steer arrived -> fall back to normal new turn
                    sendMessageAsNewTurn(effectivePrompt, imgB64, files, clearInput = false)
                }
            }
            return
        }

        sendMessageAsNewTurn(
            effectivePrompt = effectivePrompt,
            imgB64 = imgB64,
            files = files,
            clearInput = overridePrompt == null
        )
    }

    private fun sendMessageAsNewTurn(
        effectivePrompt: String,
        imgB64: String?,
        files: List<UploadedFileItem>,
        clearInput: Boolean
    ) {
        val state = _uiState.value
        val initialKey = currentConvKey()
        if (activeStreams.containsKey(initialKey) || activeTakeovers.containsKey(initialKey)) {
            stopStreamingFor(initialKey, notifyServer = false)
        }
        val botObj = state.conversations.firstOrNull { it.id == state.currentConversationId }
        val isGroup = botObj?.kind == "group"
        val botName = botObj?.title ?: "Yuki"
        val displayContent = if (files.isNotEmpty()) {
            val attLines = files.joinToString("\n") { f ->
                "📎 ${f.filename} (${formatFileSize(f.size)}) -> ${f.path}"
            }
            "$effectivePrompt\n$attLines"
        } else {
            effectivePrompt
        }
        val userMsg = MessageItem(
            id = "local-user-${UUID.randomUUID()}",
            conversationId = state.currentConversationId.orEmpty(),
            role = "user",
            content = displayContent,
            imageUrl = imgB64,
            senderId = "user",
            senderName = "你"
        )
        val assistantLocalId = "local-ai-${UUID.randomUUID()}"
        val assistantPlaceholder = MessageItem(
            id = assistantLocalId,
            conversationId = state.currentConversationId.orEmpty(),
            role = "assistant",
            content = ""
        )

        val myGen = ++streamGenSeq
        val contentBuilder = StringBuilder()
        val toolEvents = mutableListOf<String>()
        val initialStatus = "$botName 正在思考…"
        val streamState = ActiveStream(
            gen = myGen,
            isGroup = isGroup,
            userMsg = userMsg,
            assistantMsg = assistantPlaceholder,
            liveStatus = initialStatus,
            contentBuilder = contentBuilder,
            toolEvents = toolEvents
        )
        activeStreams[initialKey] = streamState

        _streamingText.value = ""
        _uiState.update {
            it.copy(
                inputText = if (clearInput) "" else it.inputText,
                attachedImageUri = null,
                attachedImageBase64 = null,
                attachedFiles = emptyList(),
                messages = if (isGroup) it.messages + userMsg else it.messages + userMsg + assistantPlaceholder,
                isStreaming = true,
                streamingMessageId = if (isGroup) null else assistantLocalId,
                streamingConvIds = allBusyConvIds(),
                activeSpeakerStatuses = emptyMap(),
                liveStatus = initialStatus,
                errorBanner = null
            )
        }

        val job = viewModelScope.launch {
            var activeAssistantId = assistantLocalId
            var generatedImage: String? = null
            var lastFlushMs = 0L

            runCatching {
                api.streamChat(
                    settings = state.settings,
                    conversationId = state.currentConversationId,
                    message = effectivePrompt,
                    imageBase64 = imgB64,
                    attachments = files
                ).collect { ev ->
                    val streamKey = findStreamKeyByGen(myGen) ?: return@collect
                    val st = activeStreams[streamKey] ?: return@collect
                    st.lastEventAtMs = android.os.SystemClock.uptimeMillis()
                    val isViewing = currentConvKey() == streamKey

                    when (ev) {
                        is StreamEvent.Meta -> {
                            val prevId = activeAssistantId
                            val newId = if (isGroup) prevId else ev.messageId.ifBlank { prevId }
                            if (!isGroup && newId != prevId) {
                                activeAssistantId = newId
                                st.assistantMsg = st.assistantMsg.copy(id = newId)
                            }
                            val movedConv = streamKey != ev.conversationId
                            if (movedConv) {
                                activeStreams.remove(streamKey)
                                st.assistantMsg = st.assistantMsg.copy(conversationId = ev.conversationId)
                                activeStreams[ev.conversationId] = st
                            }
                            if (movedConv || newId != prevId) {
                                _uiState.update { s ->
                                    val nextMsgs = if (isViewing && !isGroup && newId != prevId) {
                                        s.messages.map { m ->
                                            if (m.id == prevId) m.copy(id = newId, conversationId = ev.conversationId) else m
                                        }
                                    } else {
                                        s.messages
                                    }
                                    s.copy(
                                        currentConversationId = if (isViewing) ev.conversationId else s.currentConversationId,
                                        messages = nextMsgs,
                                        streamingMessageId = if (isViewing && !isGroup && s.streamingMessageId == prevId) newId else s.streamingMessageId,
                                        streamingConvIds = allBusyConvIds()
                                    )
                                }
                            }
                        }
                        is StreamEvent.SpeakerStart -> {
                            val spMsg = MessageItem(
                                id = ev.messageId,
                                conversationId = streamKey,
                                role = "assistant",
                                content = "",
                                senderId = ev.senderId,
                                senderName = ev.senderName,
                                senderAvatar = ev.senderAvatar,
                                senderRole = ev.senderRole
                            )
                            st.speakerMsgs[ev.messageId] = spMsg
                            st.speakerBuilders.getOrPut(ev.messageId) { StringBuilder() }
                            st.speakerStatuses[ev.messageId] = ev.status
                            st.liveStatus = ev.status
                            if (isViewing) {
                                _uiState.update { s ->
                                    val nextMsgs = if (s.messages.any { it.id == spMsg.id }) s.messages else s.messages + spMsg
                                    s.copy(
                                        messages = nextMsgs,
                                        liveStatus = ev.status,
                                        activeSpeakerStatuses = st.speakerStatuses.toMap()
                                    )
                                }
                            }
                        }
                        is StreamEvent.SpeakerDone -> {
                            val sv = ev.message
                            st.speakerMsgs.remove(sv.id)
                            st.speakerBuilders.remove(sv.id)
                            st.speakerStatuses.remove(sv.id)
                            if (isViewing) {
                                _uiState.update { s ->
                                    val nextMsgs = upsertAssistantBubble(s.messages, sv)
                                    s.copy(
                                        messages = nextMsgs,
                                        activeSpeakerStatuses = st.speakerStatuses.toMap()
                                    )
                                }
                            }
                        }
                        is StreamEvent.Status -> {
                            val tid = ev.messageId.ifBlank { activeAssistantId }
                            if (st.isGroup) {
                                st.speakerStatuses[tid] = ev.text
                                st.speakerMsgs[tid]?.let { prev ->
                                    val curTxt = st.speakerBuilders[tid]?.toString() ?: prev.content
                                    st.speakerMsgs[tid] = prev.copy(
                                        content = curTxt,
                                        toolEvents = prev.toolEvents + ev.text
                                    )
                                }
                                st.liveStatus = ev.text
                                if (isViewing) {
                                    _uiState.update { s ->
                                        s.copy(
                                            liveStatus = ev.text,
                                            activeSpeakerStatuses = st.speakerStatuses.toMap(),
                                            messages = s.messages.map { m ->
                                                if (m.id == tid) {
                                                    val curTxt = st.speakerBuilders[tid]?.toString() ?: m.content
                                                    m.copy(content = curTxt, toolEvents = m.toolEvents + ev.text)
                                                } else m
                                            }
                                        )
                                    }
                                }
                            } else {
                                toolEvents.add(ev.text)
                                st.liveStatus = ev.text
                                st.assistantMsg = st.assistantMsg.copy(
                                    content = contentBuilder.toString(),
                                    toolEvents = toolEvents.toList()
                                )
                                if (isViewing) {
                                    if (contentBuilder.isNotEmpty()) {
                                        _streamingText.value = contentBuilder.toString()
                                    }
                                    _uiState.update { s ->
                                        s.copy(
                                            liveStatus = ev.text,
                                            messages = s.messages.map { m ->
                                                if (m.id == activeAssistantId) m.copy(
                                                    content = contentBuilder.toString(),
                                                    toolEvents = toolEvents.toList()
                                                ) else m
                                            }
                                        )
                                    }
                                }
                            }
                        }
                        is StreamEvent.TaskStarted -> {
                            upsertTask(ev.task)
                        }
                        is StreamEvent.Delta -> {
                            if (st.isGroup) {
                                val tid = ev.messageId.ifBlank { activeAssistantId }
                                val sb = st.speakerBuilders.getOrPut(tid) { StringBuilder() }
                                sb.append(ev.text)
                                val cleared = st.speakerStatuses[tid] != null
                                st.speakerStatuses[tid] = null
                                st.speakerMsgs[tid]?.let { prev ->
                                    st.speakerMsgs[tid] = prev.copy(content = sb.toString())
                                }
                                if (isViewing) {
                                    val now = android.os.SystemClock.uptimeMillis()
                                    if (cleared || now - lastFlushMs >= STREAM_FLUSH_MS) {
                                        lastFlushMs = now
                                        val snap = sb.toString()
                                        _uiState.update { s ->
                                            s.copy(
                                                activeSpeakerStatuses = st.speakerStatuses.toMap(),
                                                messages = s.messages.map { m ->
                                                    if (m.id == tid) m.copy(content = snap) else m
                                                }
                                            )
                                        }
                                    }
                                }
                            } else {
                                contentBuilder.append(ev.text)
                                val wasStatus = st.liveStatus != null
                                st.liveStatus = null
                                st.assistantMsg = st.assistantMsg.copy(content = contentBuilder.toString())
                                if (isViewing) {
                                    if (wasStatus) {
                                        _uiState.update { it.copy(liveStatus = null) }
                                    }
                                    val now = android.os.SystemClock.uptimeMillis()
                                    if (now - lastFlushMs >= STREAM_FLUSH_MS) {
                                        lastFlushMs = now
                                        _streamingText.value = contentBuilder.toString()
                                    }
                                }
                            }
                        }
                        is StreamEvent.Image -> {
                            generatedImage = ev.url
                            st.assistantMsg = st.assistantMsg.copy(imageUrl = generatedImage)
                            if (isViewing) {
                                _uiState.update { s ->
                                    s.copy(
                                        messages = s.messages.map { m ->
                                            if (m.id == activeAssistantId) m.copy(imageUrl = generatedImage) else m
                                        }
                                    )
                                }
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
                            activeStreams.remove(streamKey)
                            if (isViewing) {
                                _streamingText.value = finalText
                                _uiState.update { s ->
                                    val updated = if (st.isGroup) {
                                        if (ev.message != null) upsertAssistantBubble(s.messages, ev.message) else s.messages
                                    } else {
                                        val finalMsg = MessageItem(
                                            id = ev.message?.id?.ifBlank { activeAssistantId } ?: activeAssistantId,
                                            conversationId = ev.message?.conversationId ?: s.currentConversationId.orEmpty(),
                                            role = "assistant",
                                            content = finalText,
                                            imageUrl = finalImage,
                                            toolEvents = finalTools,
                                            createdAt = ev.message?.createdAt ?: ""
                                        )
                                        upsertAssistantBubble(s.messages, finalMsg, preferredLocalId = activeAssistantId)
                                    }
                                    val flushed = flushPendingBgMessagesLocked(s.currentConversationId, updated)
                                    if (!s.currentConversationId.isNullOrBlank()) {
                                        messageCache[s.currentConversationId] = flushed
                                    }
                                    s.copy(
                                        isStreaming = false,
                                        streamingMessageId = null,
                                        streamingConvIds = allBusyConvIds(),
                                        activeSpeakerStatuses = emptyMap(),
                                        liveStatus = null,
                                        pendingSpokenText = if (voiceModeActive || s.settings.autoSpeak) finalText else s.pendingSpokenText,
                                        messages = flushed
                                    )
                                }
                                _streamingText.value = ""
                            } else {
                                _uiState.update { s ->
                                    s.copy(
                                        streamingConvIds = allBusyConvIds(),
                                        activeSpeakerStatuses = emptyMap(),
                                        pendingSpokenText = if (voiceModeActive || s.settings.autoSpeak) finalText else s.pendingSpokenText
                                    )
                                }
                            }
                            if (finalText.isNotBlank()) {
                                val nid = "reply-${ev.message?.id ?: activeAssistantId}"
                                val bgPushOn = _uiState.value.settings.backgroundPushEnabled
                                if (YukiNotifier.isAppInForeground) {
                                    store.markNotifShownIfNew(nid)
                                } else if (!bgPushOn && store.markNotifShownIfNew(nid)) {
                                    YukiNotifier.show(
                                        context = getApplication(),
                                        id = nid,
                                        title = "$botName 回复了你",
                                        body = finalText.take(240),
                                        conversationId = streamKey
                                    )
                                }
                            }
                            refreshConversationsOnly()
                        }
                        is StreamEvent.Error -> {
                            val partial = contentBuilder.toString()
                            activeStreams.remove(streamKey)
                            if (isViewing) {
                                _uiState.update { s ->
                                    val base = if (partial.isNotEmpty()) {
                                        s.messages.map { m -> if (m.id == activeAssistantId) m.copy(content = partial) else m }
                                    } else {
                                        s.messages
                                    }
                                    s.copy(
                                        isStreaming = false,
                                        streamingMessageId = null,
                                        streamingConvIds = allBusyConvIds(),
                                        liveStatus = null,
                                        errorBanner = ev.message,
                                        messages = flushPendingBgMessagesLocked(s.currentConversationId, base)
                                    )
                                }
                                _streamingText.value = ""
                            } else {
                                _uiState.update {
                                    it.copy(
                                        streamingConvIds = allBusyConvIds(),
                                        errorBanner = ev.message
                                    )
                                }
                            }
                        }
                    }
                }
            }.onFailure { err ->
                if (err is kotlinx.coroutines.CancellationException) return@onFailure
                val streamKey = findStreamKeyByGen(myGen)
                if (streamKey != null) {
                    val isViewing = currentConvKey() == streamKey
                    activeStreams.remove(streamKey)
                    val partial = contentBuilder.toString()
                    // Network hiccup / mobile sleep: 10400 keeps running the detached turn!
                    // Seamlessly hand off to server-side turn reconciliation instead of freezing or failing.
                    val recovered = runCatching {
                        val activeTurns = api.listActiveTurns(_uiState.value.settings)
                        val match = activeTurns.firstOrNull { it.conversationId == streamKey }
                        if (match != null) {
                            reconcileActiveTurnsAndCurrentChat(targetConvId = streamKey, forceReloadMessages = false)
                            true
                        } else if (streamKey != "__pending__") {
                            reconcileActiveTurnsAndCurrentChat(targetConvId = streamKey, forceReloadMessages = true)
                            true
                        } else {
                            false
                        }
                    }.getOrDefault(false)
                    val errMsg = err.message.orEmpty()
                    val isBgOrTransientAbort = !YukiNotifier.isAppInForeground ||
                        errMsg.contains("Software caused connection abort", ignoreCase = true) ||
                        errMsg.contains("Connection reset", ignoreCase = true) ||
                        errMsg.contains("Broken pipe", ignoreCase = true)
                    if (!recovered && isBgOrTransientAbort) {
                        // Mobile OS briefly suspended the socket on screen-off / Wi-Fi switch:
                        // retry quietly instead of showing a scary red error banner!
                        delay(1500L)
                        runCatching {
                            reconcileActiveTurnsAndCurrentChat(
                                targetConvId = streamKey.takeIf { it != "__pending__" },
                                forceReloadMessages = true
                            )
                        }
                    } else if (!recovered) {
                        if (isViewing) {
                            _uiState.update { s ->
                                val base = if (partial.isNotEmpty()) {
                                    s.messages.map { m -> if (m.id == activeAssistantId) m.copy(content = partial) else m }
                                } else {
                                    s.messages
                                }
                                s.copy(
                                    isStreaming = false,
                                    streamingMessageId = null,
                                    streamingConvIds = allBusyConvIds(),
                                    liveStatus = null,
                                    errorBanner = "连接波动已尝试重连：${err.message}",
                                    messages = flushPendingBgMessagesLocked(s.currentConversationId, base)
                                )
                            }
                            _streamingText.value = ""
                        } else {
                            _uiState.update { it.copy(streamingConvIds = allBusyConvIds()) }
                        }
                    }
                }
            }

            val leftoverKey = findStreamKeyByGen(myGen)
            if (leftoverKey != null) {
                activeStreams.remove(leftoverKey)
                reconcileActiveTurnsAndCurrentChat(
                    targetConvId = leftoverKey.takeIf { it != "__pending__" },
                    forceReloadMessages = true
                )
            }
        }
        streamState.job = job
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
            runCatching { api.listActiveTurns(s) }.onSuccess { turns ->
                for (t in turns) {
                    if (t.conversationId.isBlank() || t.messageId.isBlank()) continue
                    if (activeStreams.containsKey(t.conversationId)) continue
                    val msg = MessageItem(
                        id = t.messageId,
                        conversationId = t.conversationId,
                        role = "assistant",
                        content = t.content,
                        imageUrl = t.imageUrl,
                        toolEvents = t.toolEvents
                    )
                    activeTakeovers[t.conversationId] = ActiveTakeover(
                        assistantMsg = msg,
                        liveStatus = t.status,
                        contentBuilder = StringBuilder(t.content)
                    )
                    if (_uiState.value.currentConversationId == t.conversationId) {
                        _streamingText.value = t.content
                        _uiState.update { st ->
                            val nextMsgs = if (st.messages.any { it.id == msg.id }) {
                                st.messages.map { m -> if (m.id == msg.id) msg else m }
                            } else {
                                st.messages + msg
                            }
                            st.copy(
                                messages = nextMsgs,
                                isStreaming = true,
                                streamingMessageId = msg.id,
                                liveStatus = t.status,
                                streamingConvIds = allBusyConvIds()
                            )
                        }
                    }
                }
                _uiState.update { it.copy(streamingConvIds = allBusyConvIds()) }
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
