package com.mygrok.app.ui

import android.Manifest
import android.content.pm.PackageManager
import android.widget.Toast
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.PickVisualMediaRequest
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.animateColorAsState
import androidx.compose.animation.fadeIn
import androidx.compose.animation.fadeOut
import androidx.compose.animation.slideInVertically
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.consumeWindowInsets
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.ime
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.text.selection.SelectionContainer
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.Send
import androidx.compose.material.icons.automirrored.filled.VolumeUp
import androidx.compose.material.icons.filled.Add
import androidx.compose.material.icons.filled.AutoAwesome
import androidx.compose.material.icons.filled.Bolt
import androidx.compose.material.icons.filled.Close
import androidx.compose.material.icons.filled.ContentCopy
import androidx.compose.material.icons.filled.Delete
import androidx.compose.material.icons.filled.Description
import androidx.compose.material.icons.filled.GraphicEq
import androidx.compose.material.icons.filled.Group
import androidx.compose.material.icons.filled.Image
import androidx.compose.material.icons.filled.Menu
import androidx.compose.material.icons.filled.Notifications
import androidx.compose.material.icons.filled.Psychology
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material.icons.filled.Stop
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.DrawerValue
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.FilterChipDefaults
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.ModalDrawerSheet
import androidx.compose.material3.ModalNavigationDrawer
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Surface
import androidx.compose.material3.Switch
import androidx.compose.material3.Tab
import androidx.compose.material3.TabRow
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.material3.rememberDrawerState
import androidx.compose.material3.rememberModalBottomSheetState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.derivedStateOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalClipboardManager
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.content.ContextCompat
import coil.compose.AsyncImage
import coil.request.ImageRequest
import com.mygrok.app.data.AppSettings
import com.mygrok.app.data.ConversationItem
import com.mygrok.app.data.MemoryItem
import com.mygrok.app.data.MessageItem
import com.mygrok.app.data.ReminderItem
import com.mygrok.app.data.SubagentTaskItem
import com.mygrok.app.data.UploadedFileItem
import com.mygrok.app.ui.components.BOT_ICON_KEYS
import com.mygrok.app.ui.components.BotVectorBadge
import com.mygrok.app.ui.components.GrokVoiceLivePanel
import com.mygrok.app.ui.components.MarkdownText
import com.mygrok.app.ui.components.ShimmerStatusPill
import com.mygrok.app.ui.components.SubagentLiveIsland
import com.mygrok.app.ui.components.YukiBreathingOrb
import com.mygrok.app.ui.components.resolveBotIconKey
import com.mygrok.app.ui.theme.GrokAccent
import com.mygrok.app.ui.theme.GrokBlack
import com.mygrok.app.ui.theme.GrokBorder
import com.mygrok.app.ui.theme.GrokDanger
import com.mygrok.app.ui.theme.GrokSuccess
import com.mygrok.app.ui.theme.GrokSurface
import com.mygrok.app.ui.theme.GrokSurfaceElevated
import com.mygrok.app.ui.theme.GrokTextPrimary
import com.mygrok.app.ui.theme.GrokTextSecondary
import com.mygrok.app.ui.theme.GrokUserBubble
import com.mygrok.app.notify.YukiNotifier
import com.mygrok.app.update.AppUpdater
import com.mygrok.app.update.UpdateState
import com.mygrok.app.voice.ContinuousVoiceController
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.distinctUntilChanged
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.launch

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ChatScreen(
    viewModel: ChatViewModel,
    voiceController: ContinuousVoiceController,
    onSpeakText: (String) -> Unit,
    onStopSpeaking: () -> Unit
) {
    val state by viewModel.uiState.collectAsState()
    // Isolate voice RMS updates from ChatScreen root so 60Hz audio waves never recompose the message list
    val isVoiceActiveFlow = remember(voiceController) {
        voiceController.state.map { it.isActive }.distinctUntilChanged()
    }
    val isVoiceActive by isVoiceActiveFlow.collectAsState(initial = false)
    val drawerState = rememberDrawerState(DrawerValue.Closed)
    val scope = rememberCoroutineScope()
    val listState = rememberLazyListState()
    val clipboard = LocalClipboardManager.current
    val context = LocalContext.current
    val density = LocalDensity.current
    val focusManager = LocalFocusManager.current

    var showSettings by remember { mutableStateOf(false) }
    var showCreateBotDialog by remember { mutableStateOf(false) }
    var editingGroupDialog by remember { mutableStateOf<ConversationItem?>(null) }
    var showCreateGroupDialog by remember { mutableStateOf(false) }
    var pendingDeleteBot by remember { mutableStateOf<ConversationItem?>(null) }
    var showHubSheet by remember { mutableStateOf(false) }
    var hubInitialTab by remember { mutableIntStateOf(0) }

    val runningTasks = remember(state.subagentTasks) {
        state.subagentTasks.filter { it.status == "running" }
    }

    val nearBottomPx = remember(density) { with(density) { 80.dp.roundToPx() } }
    val isNearBottom by remember(nearBottomPx) {
        derivedStateOf {
            val layout = listState.layoutInfo
            val total = layout.totalItemsCount
            if (total == 0) {
                true
            } else if (!listState.canScrollForward) {
                true
            } else {
                val last = layout.visibleItemsInfo.lastOrNull()
                last != null &&
                    last.index >= total - 1 &&
                    (last.offset + last.size) <= (layout.viewportEndOffset + nearBottomPx)
            }
        }
    }

    LaunchedEffect(isVoiceActive) {
        viewModel.voiceModeActive = isVoiceActive
    }

    val photoPicker = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.PickVisualMedia()
    ) { uri ->
        if (uri != null) viewModel.attachImage(uri)
    }

    val filePicker = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.OpenDocument()
    ) { uri ->
        if (uri != null) viewModel.attachFile(uri)
    }

    val audioPermissionLauncher = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.RequestPermission()
    ) { granted ->
        if (granted) {
            voiceController.startVoiceMode()
        }
    }

    fun toggleVoiceMode() {
        if (isVoiceActive) {
            voiceController.stopVoiceMode()
        } else {
            val granted = ContextCompat.checkSelfPermission(
                context,
                Manifest.permission.RECORD_AUDIO
            ) == PackageManager.PERMISSION_GRANTED
            if (granted) {
                voiceController.startVoiceMode()
            } else {
                audioPermissionLauncher.launch(Manifest.permission.RECORD_AUDIO)
            }
        }
    }

    // Snap cleanly to the bottom_anchor item when switching bots or new messages arrive
    LaunchedEffect(state.currentConversationId, state.messages.size) {
        if (state.messages.isNotEmpty()) {
            val lastIdx = (listState.layoutInfo.totalItemsCount - 1).coerceAtLeast(state.messages.size)
            listState.scrollToItem(lastIdx, 0)
        }
    }

    // Observe IME height via snapshotFlow inside LaunchedEffect so keyboard animation frames
    // do NOT recompose the entire ChatScreen; only scroll if user was near bottom when IME opened.
    val imeInsets = WindowInsets.ime
    LaunchedEffect(imeInsets, density) {
        var prevIme = 0
        var wasNearBottomOnOpen = true
        snapshotFlow { imeInsets.getBottom(density) }.collect { curIme ->
            if (prevIme == 0 && curIme > 0) {
                wasNearBottomOnOpen = isNearBottom
            }
            if (curIme > prevIme && wasNearBottomOnOpen && state.messages.isNotEmpty()) {
                val lastIdx = listState.layoutInfo.totalItemsCount - 1
                if (lastIdx >= 0) {
                    listState.scrollToItem(lastIdx, 0)
                }
            }
            prevIme = curIme
        }
    }

    // Follow streaming growth cleanly without fighting manual scroll-up
    LaunchedEffect(state.isStreaming) {
        if (state.isStreaming) {
            viewModel.streamingText.collect { text ->
                if (text.isNotEmpty() && isNearBottom && !listState.isScrollInProgress) {
                    val lastIdx = listState.layoutInfo.totalItemsCount - 1
                    if (lastIdx >= 0) {
                        listState.scrollToItem(lastIdx, 0)
                    }
                }
            }
        }
    }

    LaunchedEffect(state.pendingSpokenText) {
        val text = state.pendingSpokenText
        if (!text.isNullOrBlank()) {
            onSpeakText(text)
            viewModel.consumePendingSpokenText()
        }
    }

    ModalNavigationDrawer(
        drawerState = drawerState,
        drawerContent = {
            ModalDrawerSheet(
                drawerContainerColor = GrokSurface,
                drawerContentColor = GrokTextPrimary,
                modifier = Modifier.width(300.dp)
            ) {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(horizontal = 16.dp, vertical = 14.dp),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.SpaceBetween
                ) {
                    Text(
                        text = "机器人小队",
                        style = MaterialTheme.typography.titleMedium,
                        fontWeight = FontWeight.Bold,
                        color = GrokTextPrimary
                    )
                    Row(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                        OutlinedButton(
                            onClick = {
                                focusManager.clearFocus()
                                editingGroupDialog = null
                                showCreateGroupDialog = true
                            },
                            shape = RoundedCornerShape(20.dp),
                            contentPadding = PaddingValues(horizontal = 10.dp, vertical = 5.dp)
                        ) {
                            Icon(Icons.Default.Group, contentDescription = null, modifier = Modifier.size(14.dp), tint = GrokAccent)
                            Spacer(Modifier.width(3.dp))
                            Text("建群", fontSize = 11.sp, color = GrokAccent)
                        }
                        Button(
                            onClick = {
                                focusManager.clearFocus()
                                showCreateBotDialog = true
                            },
                            colors = ButtonDefaults.buttonColors(
                                containerColor = GrokAccent,
                                contentColor = GrokBlack
                            ),
                            shape = RoundedCornerShape(20.dp),
                            contentPadding = PaddingValues(horizontal = 10.dp, vertical = 5.dp)
                        ) {
                            Icon(Icons.Default.Add, contentDescription = null, modifier = Modifier.size(15.dp))
                            Spacer(Modifier.width(3.dp))
                            Text("成员", fontSize = 11.sp, fontWeight = FontWeight.SemiBold)
                        }
                    }
                }
                HorizontalDivider(color = GrokBorder)
                if (state.conversations.isEmpty()) {
                    Box(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(24.dp),
                        contentAlignment = Alignment.Center
                    ) {
                        Text("正在加载机器人小队…", color = GrokTextSecondary, fontSize = 13.sp)
                    }
                } else {
                    LazyColumn(modifier = Modifier.weight(1f)) {
                        items(state.conversations, key = { it.id }) { conv ->
                            val selected = conv.id == state.currentConversationId
                            val isMaster = conv.kind == "master"
                            val isGroup = conv.kind == "group"
                            val isRunning = conv.botStatus == "running" || (conv.id in state.streamingConvIds)
                            val roleLine = conv.roleDesc.ifBlank {
                                when {
                                    isMaster -> "主脑 · 总控与陪伴"
                                    isGroup -> "${conv.memberIds.size.coerceAtLeast(1)} 位成员 · ${if (conv.groupMode == "roundtable") "圆桌讨论" else "智能调度"}"
                                    else -> "专属执行助手"
                                }
                            }
                            Row(
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .background(if (selected) GrokSurfaceElevated else Color.Transparent)
                                    .clickable {
                                        focusManager.clearFocus()
                                        viewModel.selectConversation(conv)
                                        scope.launch { drawerState.close() }
                                    }
                                    .padding(horizontal = 14.dp, vertical = 11.dp),
                                verticalAlignment = Alignment.CenterVertically
                            ) {
                                if (isGroup) {
                                    Box(
                                        modifier = Modifier
                                            .size(34.dp)
                                            .clip(RoundedCornerShape(10.dp))
                                            .background(GrokAccent.copy(alpha = 0.16f))
                                            .border(1.dp, GrokAccent.copy(alpha = 0.65f), RoundedCornerShape(10.dp)),
                                        contentAlignment = Alignment.Center
                                    ) {
                                        Text("群", color = GrokAccent, fontSize = 14.sp, fontWeight = FontWeight.Bold)
                                    }
                                } else {
                                    val iconKey = if (isMaster) "snowflake" else resolveBotIconKey(conv.avatar, conv.roleDesc, conv.title)
                                    val drawerVisible = drawerState.isOpen || drawerState.isAnimationRunning
                                    BotVectorBadge(
                                        iconKey = iconKey,
                                        badgeSize = 34.dp,
                                        highlighted = isMaster || isRunning,
                                        running = isRunning && drawerVisible
                                    )
                                }
                                Spacer(Modifier.width(10.dp))
                                Column(modifier = Modifier.weight(1f)) {
                                    Row(verticalAlignment = Alignment.CenterVertically) {
                                        Text(
                                            text = conv.title,
                                            color = GrokTextPrimary,
                                            fontWeight = FontWeight.SemiBold,
                                            maxLines = 1,
                                            overflow = TextOverflow.Ellipsis,
                                            fontSize = 14.sp
                                        )
                                        if (isMaster) {
                                            Spacer(Modifier.width(6.dp))
                                            Text("主脑", color = GrokAccent, fontSize = 10.sp, fontWeight = FontWeight.Medium)
                                        } else if (isGroup) {
                                            Spacer(Modifier.width(6.dp))
                                            Text(
                                                if (isRunning) "讨论中" else "群聊",
                                                color = if (isRunning) GrokAccent else GrokTextSecondary,
                                                fontSize = 10.sp
                                            )
                                        } else if (isRunning) {
                                            Spacer(Modifier.width(6.dp))
                                            Text("干活中", color = GrokAccent, fontSize = 10.sp)
                                        }
                                    }
                                    Text(
                                        text = roleLine,
                                        color = GrokTextSecondary,
                                        maxLines = 1,
                                        overflow = TextOverflow.Ellipsis,
                                        fontSize = 11.sp
                                    )
                                }
                                if (!isMaster) {
                                    IconButton(
                                        onClick = { pendingDeleteBot = conv },
                                        modifier = Modifier.size(32.dp)
                                    ) {
                                        Icon(
                                            Icons.Default.Delete,
                                            contentDescription = "删除",
                                            tint = GrokTextSecondary,
                                            modifier = Modifier.size(17.dp)
                                        )
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    ) {
        Scaffold(
            containerColor = GrokBlack,
            topBar = {
                TopAppBar(
                    colors = TopAppBarDefaults.topAppBarColors(
                        containerColor = GrokBlack,
                        titleContentColor = GrokTextPrimary
                    ),
                    navigationIcon = {
                        IconButton(onClick = {
                            focusManager.clearFocus()
                            scope.launch { drawerState.open() }
                        }) {
                            Icon(Icons.Default.Menu, contentDescription = "菜单", tint = GrokTextPrimary)
                        }
                    },
                    title = {
                        val activeBot = state.conversations.firstOrNull { it.id == state.currentConversationId }
                        val titleName = activeBot?.title?.ifBlank { "Yuki" } ?: "Yuki"
                        val roleSub = when {
                            activeBot?.kind == "group" -> {
                                val names = activeBot.memberIds.mapNotNull { mid ->
                                    state.conversations.firstOrNull { it.id == mid }?.title
                                }
                                val modeTag = if (activeBot.groupMode == "roundtable") "圆桌" else "智能"
                                if (names.isNotEmpty()) "$modeTag · ${names.joinToString(" / ")}"
                                else activeBot.roleDesc.ifBlank { "机器人群聊" }
                            }
                            activeBot?.roleDesc?.isNotBlank() == true -> activeBot.roleDesc
                            activeBot?.kind == "master" -> "主脑 · 总控与陪伴"
                            activeBot != null -> "专属执行助手"
                            else -> "主脑 · 总控与陪伴"
                        }
                        Column {
                            Text(
                                text = titleName,
                                fontSize = 16.sp,
                                fontWeight = FontWeight.SemiBold,
                                color = GrokTextPrimary,
                                maxLines = 1,
                                overflow = TextOverflow.Ellipsis
                            )
                            Text(
                                text = roleSub,
                                fontSize = 11.sp,
                                color = GrokTextSecondary,
                                maxLines = 1,
                                overflow = TextOverflow.Ellipsis
                            )
                        }
                    },
                    actions = {
                        val curGroup = state.conversations.firstOrNull { it.id == state.currentConversationId && it.kind == "group" }
                        if (curGroup != null) {
                            IconButton(onClick = {
                                editingGroupDialog = curGroup
                                showCreateGroupDialog = true
                            }) {
                                Icon(Icons.Default.Group, contentDescription = "管理群成员", tint = GrokAccent)
                            }
                        }
                        IconButton(onClick = {
                            hubInitialTab = 0
                            viewModel.loadMemoriesAndReminders()
                            showHubSheet = true
                        }) {
                            Icon(
                                Icons.Default.Bolt,
                                contentDescription = "后台子智能体",
                                tint = if (runningTasks.isNotEmpty()) GrokAccent else GrokTextPrimary
                            )
                        }
                        IconButton(onClick = {
                            hubInitialTab = 1
                            viewModel.loadMemoriesAndReminders()
                            showHubSheet = true
                        }) {
                            Icon(Icons.Default.Psychology, contentDescription = "记忆与提醒", tint = GrokTextPrimary)
                        }
                        IconButton(onClick = { showSettings = true }) {
                            Icon(Icons.Default.Settings, contentDescription = "设置", tint = GrokTextPrimary)
                        }
                    }
                )
            }
        ) { padding ->
            Column(
                modifier = Modifier
                    .fillMaxSize()
                    .background(GrokBlack)
                    .padding(padding)
                    .consumeWindowInsets(padding)
                    .imePadding()
            ) {
                SubagentLiveIsland(
                    runningTasks = runningTasks,
                    completionToast = state.subagentToast,
                    onOpenTasks = {
                        hubInitialTab = 0
                        viewModel.loadMemoriesAndReminders()
                        showHubSheet = true
                    },
                    onDismissToast = { viewModel.dismissSubagentToast() }
                )

                val upState = state.updateState
                val showUpdateBanner = !state.updateDismissed && (
                    upState is UpdateState.Available ||
                    upState is UpdateState.Downloading ||
                    upState is UpdateState.ReadyToInstall
                )
                AnimatedVisibility(
                    visible = showUpdateBanner,
                    enter = fadeIn() + slideInVertically { -it },
                    exit = fadeOut()
                ) {
                    val label = when (upState) {
                        is UpdateState.Available -> "发现新版本 v${upState.info.versionName}，点击自动更新"
                        is UpdateState.Downloading -> "正在下载 v${upState.info.versionName}（${upState.progress}%）…"
                        is UpdateState.ReadyToInstall -> "v${upState.info.versionName} 已就绪，点击立即安装"
                        else -> ""
                    }
                    Surface(
                        color = GrokAccent.copy(alpha = 0.14f),
                        shape = RoundedCornerShape(14.dp),
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(horizontal = 14.dp, vertical = 4.dp)
                            .border(1.dp, GrokAccent.copy(alpha = 0.45f), RoundedCornerShape(14.dp))
                    ) {
                        Row(
                            modifier = Modifier.padding(horizontal = 12.dp, vertical = 8.dp),
                            verticalAlignment = Alignment.CenterVertically
                        ) {
                            Text(
                                text = "❄ $label",
                                color = GrokTextPrimary,
                                fontSize = 12.sp,
                                modifier = Modifier.weight(1f)
                            )
                            if (upState !is UpdateState.Downloading) {
                                TextButton(
                                    onClick = { viewModel.downloadAndInstallUpdate() },
                                    contentPadding = PaddingValues(horizontal = 10.dp, vertical = 2.dp)
                                ) {
                                    Text(
                                        text = if (upState is UpdateState.ReadyToInstall) "立即安装" else "立即更新",
                                        color = GrokAccent,
                                        fontSize = 12.sp,
                                        fontWeight = FontWeight.SemiBold
                                    )
                                }
                                IconButton(
                                    onClick = { viewModel.dismissUpdateBanner() },
                                    modifier = Modifier.size(24.dp)
                                ) {
                                    Icon(Icons.Default.Close, contentDescription = "关闭", tint = GrokTextSecondary, modifier = Modifier.size(14.dp))
                                }
                            }
                        }
                    }
                }

                AnimatedVisibility(
                    visible = state.errorBanner != null,
                    enter = fadeIn() + slideInVertically { -it },
                    exit = fadeOut()
                ) {
                    Surface(
                        color = GrokDanger.copy(alpha = 0.16f),
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(horizontal = 14.dp, vertical = 4.dp),
                        shape = RoundedCornerShape(14.dp)
                    ) {
                        Row(
                            modifier = Modifier.padding(horizontal = 12.dp, vertical = 8.dp),
                            verticalAlignment = Alignment.CenterVertically
                        ) {
                            Text(
                                text = state.errorBanner.orEmpty(),
                                color = Color(0xFFFCA5A5),
                                fontSize = 12.sp,
                                modifier = Modifier.weight(1f)
                            )
                            IconButton(onClick = { viewModel.clearError() }, modifier = Modifier.size(24.dp)) {
                                Icon(Icons.Default.Close, contentDescription = "关闭", tint = Color(0xFFFCA5A5), modifier = Modifier.size(16.dp))
                            }
                        }
                    }
                }

                if (state.messages.isEmpty()) {
                    EmptyWelcomeView(
                        modifier = Modifier.weight(1f),
                        isVoiceActive = isVoiceActive,
                        onQuickPrompt = { viewModel.sendMessage(it) },
                        onStartVoice = { toggleVoiceMode() }
                    )
                } else {
                    val activeBot = state.conversations.firstOrNull { it.id == state.currentConversationId }
                    val activeBotIconKey = if (activeBot == null || activeBot.kind == "master") {
                        "snowflake"
                    } else {
                        resolveBotIconKey(activeBot.avatar, activeBot.roleDesc, activeBot.title)
                    }
                    val activeBotName = activeBot?.title?.ifBlank { "Yuki" } ?: "Yuki"
                    val workerLiveTask: SubagentTaskItem? = if (!state.isStreaming && activeBot?.kind == "worker") {
                        state.subagentTasks.firstOrNull { t ->
                            (t.status == "running" || t.status == "queued") &&
                                activeBot.sessionId.isNotBlank() &&
                                t.sessionId == activeBot.sessionId
                        }
                    } else {
                        null
                    }
                    val workerLiveStatus: String? = if (!state.isStreaming && activeBot?.kind == "worker") {
                        when {
                            workerLiveTask != null -> workerLiveTask.progressText.ifBlank { "$activeBotName 正在思考与执行…" }
                            activeBot.botStatus == "running" -> "$activeBotName 正在思考与执行…"
                            else -> null
                        }
                    } else {
                        null
                    }
                    Box(
                        modifier = Modifier
                            .weight(1f)
                            .fillMaxWidth()
                    ) {
                        LazyColumn(
                            state = listState,
                            modifier = Modifier.fillMaxSize(),
                            contentPadding = PaddingValues(horizontal = 14.dp, vertical = 10.dp),
                            verticalArrangement = Arrangement.spacedBy(14.dp)
                        ) {
                            items(state.messages, key = { it.id }) { msg ->
                                val isSingleActive = state.isStreaming && msg.id == state.streamingMessageId
                                val isGroupSpeakerActive = state.isStreaming && state.activeSpeakerStatuses.containsKey(msg.id)
                                val isActiveStream = isSingleActive || isGroupSpeakerActive
                                val rowStatus = if (isGroupSpeakerActive) {
                                    state.activeSpeakerStatuses[msg.id]
                                } else if (isSingleActive) {
                                    state.liveStatus
                                } else {
                                    null
                                }
                                val rowIconKey = if (msg.senderName.isNotBlank()) {
                                    if (msg.senderAvatar == "snowflake" || msg.senderId == "yuki-master") "snowflake"
                                    else resolveBotIconKey(msg.senderAvatar, msg.senderRole, msg.senderName)
                                } else {
                                    activeBotIconKey
                                }
                                val rowBotName = msg.senderName.ifBlank { activeBotName }
                                MessageBubble(
                                    message = msg,
                                    isActiveStream = isActiveStream,
                                    streamingTextFlow = if (isSingleActive) viewModel.streamingText else null,
                                    liveStatus = rowStatus,
                                    serverBaseUrl = state.settings.serverUrl,
                                    authToken = state.settings.authToken,
                                    botIconKey = rowIconKey,
                                    botName = rowBotName,
                                    onCopy = { text ->
                                        clipboard.setText(AnnotatedString(text))
                                        Toast.makeText(context, "已复制", Toast.LENGTH_SHORT).show()
                                    },
                                    onSpeak = { text -> onSpeakText(text) }
                                )
                            }
                            if (workerLiveStatus != null) {
                                item(key = "worker_live_thinking") {
                                    ExecutionTraceBlock(
                                        steps = workerLiveTask?.steps.orEmpty(),
                                        liveStatus = workerLiveStatus,
                                        isLive = true,
                                        botIconKey = activeBotIconKey,
                                        botName = activeBotName
                                    )
                                }
                            }
                            item(key = "bottom_anchor") {
                                Spacer(Modifier.height(14.dp))
                            }
                        }

                        androidx.compose.animation.AnimatedVisibility(
                            visible = !isNearBottom && state.messages.isNotEmpty(),
                            enter = fadeIn(),
                            exit = fadeOut(),
                            modifier = Modifier
                                .align(Alignment.BottomEnd)
                                .padding(end = 14.dp, bottom = 10.dp)
                        ) {
                            Surface(
                                shape = RoundedCornerShape(20.dp),
                                color = GrokSurfaceElevated,
                                shadowElevation = 4.dp,
                                modifier = Modifier
                                    .border(1.dp, GrokBorder, RoundedCornerShape(20.dp))
                                    .clickable {
                                        scope.launch {
                                            val lastIdx = (listState.layoutInfo.totalItemsCount - 1).coerceAtLeast(0)
                                            listState.animateScrollToItem(lastIdx)
                                        }
                                    }
                            ) {
                                Row(
                                    modifier = Modifier.padding(horizontal = 12.dp, vertical = 7.dp),
                                    verticalAlignment = Alignment.CenterVertically
                                ) {
                                    Text("↓", color = GrokAccent, fontSize = 13.sp, fontWeight = FontWeight.Bold)
                                    Spacer(Modifier.width(5.dp))
                                    Text("回到最新", color = GrokTextPrimary, fontSize = 12.sp, fontWeight = FontWeight.Medium)
                                }
                            }
                        }
                    }
                }

                if (isVoiceActive) {
                    val liveVoiceState by voiceController.state.collectAsState()
                    GrokVoiceLivePanel(
                        voiceState = liveVoiceState,
                        onInterrupt = onStopSpeaking,
                        onClose = { voiceController.stopVoiceMode() }
                    )
                }

                val composerBot = state.conversations.firstOrNull { it.id == state.currentConversationId }
                val composerPlaceholder = when {
                    composerBot?.kind == "group" -> "在「${composerBot.title}」发消息或点上方 @ 点名…"
                    composerBot != null && composerBot.kind != "master" -> "给 ${composerBot.title} 发消息…"
                    else -> "问 Yuki 任何事…"
                }
                val groupMentionMembers = remember(composerBot, state.conversations) {
                    if (composerBot?.kind == "group") {
                        composerBot.memberIds.mapNotNull { mid ->
                            state.conversations.firstOrNull { it.id == mid }
                        }
                    } else {
                        emptyList()
                    }
                }

                FloatingPillComposer(
                    inputText = state.inputText,
                    placeholder = composerPlaceholder,
                    attachedImageUri = state.attachedImageUri,
                    attachedFiles = state.attachedFiles,
                    uploadingFile = state.uploadingFile,
                    isStreaming = state.isStreaming,
                    isVoiceActive = isVoiceActive,
                    mentionMembers = groupMentionMembers,
                    onInsertMention = { viewModel.insertMention(it) },
                    onInputChange = { viewModel.updateInput(it) },
                    onPickFile = { filePicker.launch(arrayOf("*/*")) },
                    onRemoveFile = { viewModel.removeAttachedFile(it) },
                    onPickImage = {
                        photoPicker.launch(PickVisualMediaRequest(ActivityResultContracts.PickVisualMedia.ImageOnly))
                    },
                    onClearImage = { viewModel.clearAttachedImage() },
                    onToggleVoice = { toggleVoiceMode() },
                    onSend = { viewModel.sendMessage() },
                    onStop = { viewModel.stopStreaming() }
                )
            }
        }
    }

    if (showSettings) {
        SettingsDialog(
            current = state.settings,
            connectionMessage = state.connectionMessage,
            updateState = state.updateState,
            onTest = { viewModel.testConnection(it) },
            onTestNotification = { viewModel.sendTestNotification() },
            onCheckUpdate = { viewModel.checkForUpdates(silent = false) },
            onInstallUpdate = { viewModel.downloadAndInstallUpdate() },
            onDismiss = {
                viewModel.clearConnectionMessage()
                showSettings = false
            },
            onSave = {
                viewModel.saveSettings(it)
                showSettings = false
            }
        )
    }

    if (showCreateBotDialog) {
        var bName by remember { mutableStateOf("") }
        var bRole by remember { mutableStateOf("") }
        var bAvatar by remember { mutableStateOf("ops") }
        AlertDialog(
            onDismissRequest = { showCreateBotDialog = false },
            containerColor = GrokSurface,
            title = { Text("创建新机器人", color = GrokTextPrimary, fontWeight = FontWeight.Bold) },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    Row(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                        BOT_ICON_KEYS.forEach { key ->
                            Box(modifier = Modifier.clickable { bAvatar = key }) {
                                BotVectorBadge(
                                    iconKey = key,
                                    badgeSize = 32.dp,
                                    highlighted = bAvatar == key
                                )
                            }
                        }
                    }
                    OutlinedTextField(
                        value = bName,
                        onValueChange = { bName = it },
                        label = { Text("名字（留空随机，如 Ren / Sora）") },
                        singleLine = true,
                        modifier = Modifier.fillMaxWidth()
                    )
                    OutlinedTextField(
                        value = bRole,
                        onValueChange = { bRole = it },
                        label = { Text("职位（如：SenMaaS 生产运维）") },
                        singleLine = true,
                        modifier = Modifier.fillMaxWidth()
                    )
                }
            },
            confirmButton = {
                Button(
                    onClick = {
                        viewModel.createBot(bName, bRole, bAvatar)
                        showCreateBotDialog = false
                        scope.launch { drawerState.close() }
                    },
                    colors = ButtonDefaults.buttonColors(containerColor = GrokAccent, contentColor = GrokBlack)
                ) { Text("创建") }
            },
            dismissButton = {
                TextButton(onClick = { showCreateBotDialog = false }) {
                    Text("取消", color = GrokTextSecondary)
                }
            }
        )
    }

    if (showCreateGroupDialog) {
        val editing = editingGroupDialog
        val allBots = remember(state.conversations) {
            state.conversations.filter { it.kind == "master" || it.kind == "worker" }
        }
        var gTitle by remember(editing) { mutableStateOf(editing?.title ?: "") }
        var gMode by remember(editing) { mutableStateOf(editing?.groupMode ?: "smart") }
        var selectedIds by remember(editing, allBots) {
            mutableStateOf(
                if (editing != null) editing.memberIds.toSet()
                else allBots.map { it.id }.toSet()
            )
        }
        AlertDialog(
            onDismissRequest = {
                showCreateGroupDialog = false
                editingGroupDialog = null
            },
            containerColor = GrokSurface,
            title = {
                Text(
                    if (editing != null) "管理机器人群聊" else "新建机器人群聊",
                    color = GrokTextPrimary,
                    fontWeight = FontWeight.Bold
                )
            },
            text = {
                Column(
                    modifier = Modifier.verticalScroll(rememberScrollState()),
                    verticalArrangement = Arrangement.spacedBy(10.dp)
                ) {
                    OutlinedTextField(
                        value = gTitle,
                        onValueChange = { gTitle = it },
                        label = { Text("群聊名称（如：SenMaaS 作战群）") },
                        singleLine = true,
                        modifier = Modifier.fillMaxWidth()
                    )
                    Text("选择群成员", color = GrokTextSecondary, fontSize = 12.sp)
                    allBots.forEach { bot ->
                        val checked = bot.id in selectedIds
                        val isM = bot.kind == "master"
                        val icKey = if (isM) "snowflake" else resolveBotIconKey(bot.avatar, bot.roleDesc, bot.title)
                        Surface(
                            shape = RoundedCornerShape(10.dp),
                            color = if (checked) GrokAccent.copy(alpha = 0.15f) else GrokSurfaceElevated,
                            modifier = Modifier
                                .fillMaxWidth()
                                .border(
                                    1.dp,
                                    if (checked) GrokAccent else GrokBorder,
                                    RoundedCornerShape(10.dp)
                                )
                                .clickable {
                                    selectedIds = if (checked) selectedIds - bot.id else selectedIds + bot.id
                                }
                        ) {
                            Row(
                                modifier = Modifier.padding(horizontal = 10.dp, vertical = 8.dp),
                                verticalAlignment = Alignment.CenterVertically
                            ) {
                                BotVectorBadge(iconKey = icKey, badgeSize = 26.dp, highlighted = checked)
                                Spacer(Modifier.width(8.dp))
                                Column(modifier = Modifier.weight(1f)) {
                                    Text(bot.title, color = GrokTextPrimary, fontSize = 13.sp, fontWeight = FontWeight.SemiBold)
                                    Text(
                                        bot.roleDesc.ifBlank { if (isM) "主脑" else "小队成员" },
                                        color = GrokTextSecondary,
                                        fontSize = 11.sp,
                                        maxLines = 1,
                                        overflow = TextOverflow.Ellipsis
                                    )
                                }
                                Text(
                                    if (checked) "✓" else "○",
                                    color = if (checked) GrokAccent else GrokTextSecondary,
                                    fontWeight = FontWeight.Bold
                                )
                            }
                        }
                    }
                    Text("发言调度模式", color = GrokTextSecondary, fontSize = 12.sp)
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        listOf("smart" to "智能调度", "roundtable" to "圆桌讨论").forEach { (key, lbl) ->
                            val sel = gMode == key
                            Surface(
                                shape = RoundedCornerShape(10.dp),
                                color = if (sel) GrokAccent.copy(alpha = 0.18f) else GrokSurfaceElevated,
                                modifier = Modifier
                                    .weight(1f)
                                    .border(1.dp, if (sel) GrokAccent else GrokBorder, RoundedCornerShape(10.dp))
                                    .clickable { gMode = key }
                            ) {
                                Box(modifier = Modifier.padding(vertical = 8.dp), contentAlignment = Alignment.Center) {
                                    Text(
                                        lbl,
                                        color = if (sel) GrokAccent else GrokTextSecondary,
                                        fontSize = 12.sp,
                                        fontWeight = if (sel) FontWeight.SemiBold else FontWeight.Normal
                                    )
                                }
                            }
                        }
                    }
                }
            },
            confirmButton = {
                Button(
                    onClick = {
                        val orderedMembers = allBots.filter { it.id in selectedIds }.map { it.id }
                        if (editing != null) {
                            viewModel.updateGroup(
                                groupId = editing.id,
                                title = gTitle.trim().ifEmpty { editing.title },
                                memberIds = orderedMembers,
                                groupMode = gMode
                            )
                        } else {
                            viewModel.createGroup(gTitle, orderedMembers, gMode)
                            scope.launch { drawerState.close() }
                        }
                        showCreateGroupDialog = false
                        editingGroupDialog = null
                    },
                    colors = ButtonDefaults.buttonColors(containerColor = GrokAccent, contentColor = GrokBlack)
                ) { Text(if (editing != null) "保存" else "创建群聊") }
            },
            dismissButton = {
                TextButton(onClick = {
                    showCreateGroupDialog = false
                    editingGroupDialog = null
                }) { Text("取消", color = GrokTextSecondary) }
            }
        )
    }

    pendingDeleteBot?.let { botToDelete ->
        AlertDialog(
            onDismissRequest = { pendingDeleteBot = null },
            containerColor = GrokSurface,
            title = {
                Text(
                    "确认删除机器人「${botToDelete.title}」？",
                    color = GrokTextPrimary,
                    fontWeight = FontWeight.Bold
                )
            },
            text = {
                Text(
                    "删除后会移除该机器人的聊天记录与成员入口，操作无法撤销。",
                    color = GrokTextSecondary,
                    fontSize = 13.sp
                )
            },
            confirmButton = {
                Button(
                    onClick = {
                        viewModel.deleteConversation(botToDelete.id)
                        pendingDeleteBot = null
                    },
                    colors = ButtonDefaults.buttonColors(
                        containerColor = GrokDanger,
                        contentColor = Color.White
                    )
                ) { Text("确认删除") }
            },
            dismissButton = {
                TextButton(onClick = { pendingDeleteBot = null }) {
                    Text("取消", color = GrokTextSecondary)
                }
            }
        )
    }

    if (showHubSheet) {
        YukiHubSheet(
            initialTab = hubInitialTab,
            tasks = state.subagentTasks,
            memories = state.memories,
            reminders = state.reminders,
            serverBaseUrl = state.settings.serverUrl,
            onDismiss = { showHubSheet = false },
            onDeleteTask = { viewModel.deleteTask(it) },
            onAddMemory = { viewModel.addMemory(it) },
            onDeleteMemory = { viewModel.deleteMemory(it) },
            onDeleteReminder = { viewModel.deleteReminder(it) }
        )
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun EmptyWelcomeView(
    modifier: Modifier = Modifier,
    isVoiceActive: Boolean,
    onQuickPrompt: (String) -> Unit,
    onStartVoice: () -> Unit
) {
    val suggestions = listOf(
        "帮我后台调研一下今天最火的 AI 开源项目，咱先聊别的",
        "让子智能体画一张赛博朋克雪夜黑猫，画好了喊我",
        "记住：我平时主要用中文沟通，喜欢直给结论",
        "帮我设一个明天早上 9 点检查服务器的提醒"
    )
    Column(
        modifier = modifier
            .fillMaxWidth()
            .padding(horizontal = 24.dp),
        verticalArrangement = Arrangement.Center,
        horizontalAlignment = Alignment.CenterHorizontally
    ) {
        YukiBreathingOrb()
        Spacer(Modifier.height(14.dp))
        Text(
            text = "Yuki",
            style = MaterialTheme.typography.headlineMedium,
            fontWeight = FontWeight.Bold,
            color = GrokTextPrimary,
            letterSpacing = 1.sp
        )
        Spacer(Modifier.height(6.dp))
        Text(
            text = "持续倾听 · 后台子智能体并发执行 · 绝不打断对话",
            color = GrokTextSecondary,
            fontSize = 13.sp
        )
        Spacer(Modifier.height(18.dp))
        Button(
            onClick = onStartVoice,
            colors = ButtonDefaults.buttonColors(
                containerColor = if (isVoiceActive) GrokSurfaceElevated else GrokAccent,
                contentColor = if (isVoiceActive) GrokTextPrimary else GrokBlack
            ),
            shape = RoundedCornerShape(24.dp),
            contentPadding = PaddingValues(horizontal = 20.dp, vertical = 10.dp)
        ) {
            Icon(Icons.Default.GraphicEq, contentDescription = null, modifier = Modifier.size(18.dp))
            Spacer(Modifier.width(8.dp))
            Text(
                if (isVoiceActive) "退出持续语音" else "开启持续语音对话",
                fontWeight = FontWeight.SemiBold,
                fontSize = 14.sp
            )
        }
        Spacer(Modifier.height(22.dp))
        FlowRow(
            horizontalArrangement = Arrangement.spacedBy(8.dp, Alignment.CenterHorizontally),
            verticalArrangement = Arrangement.spacedBy(8.dp)
        ) {
            suggestions.forEach { prompt ->
                Surface(
                    shape = RoundedCornerShape(16.dp),
                    color = GrokSurface,
                    modifier = Modifier
                        .border(1.dp, GrokBorder, RoundedCornerShape(16.dp))
                        .clickable { onQuickPrompt(prompt) }
                ) {
                    Text(
                        text = prompt,
                        color = GrokTextPrimary,
                        fontSize = 13.sp,
                        modifier = Modifier.padding(horizontal = 13.dp, vertical = 9.dp)
                    )
                }
            }
        }
    }
}

@Composable
private fun ExecutionTraceBlock(
    steps: List<String>,
    liveStatus: String?,
    isLive: Boolean,
    botIconKey: String = "snowflake",
    botName: String = "Yuki"
) {
    var userToggled by remember { mutableStateOf<Boolean?>(null) }
    val expanded = userToggled ?: isLive
    val lines = remember(steps, liveStatus, isLive) {
        val out = steps.toMutableList()
        if (isLive && !liveStatus.isNullOrBlank() && out.lastOrNull() != liveStatus.trim()) {
            out.add(liveStatus.trim())
        }
        out
    }
    val headerLabel = when {
        isLive && steps.isNotEmpty() -> "$botName Thinking · ${steps.size} 步"
        isLive -> "$botName Thinking"
        steps.size > 1 -> "已完成执行 · ${steps.size} 个步骤"
        steps.size == 1 -> steps.first()
        else -> liveStatus ?: "已思考"
    }
    Column(
        modifier = Modifier
            .fillMaxWidth()
            .padding(bottom = 6.dp)
    ) {
        Row(
            modifier = Modifier
                .clip(RoundedCornerShape(8.dp))
                .clickable { userToggled = !expanded }
                .padding(horizontal = 6.dp, vertical = 4.dp),
            verticalAlignment = Alignment.CenterVertically
        ) {
            BotVectorBadge(
                iconKey = botIconKey,
                badgeSize = 18.dp,
                highlighted = isLive,
                running = isLive
            )
            Spacer(Modifier.width(7.dp))
            Text(
                text = headerLabel,
                color = if (isLive) GrokTextPrimary else GrokTextSecondary,
                fontSize = 12.sp,
                fontWeight = if (isLive) FontWeight.Medium else FontWeight.Normal,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis,
                modifier = Modifier.weight(1f, fill = false)
            )
            Spacer(Modifier.width(6.dp))
            Text(
                text = if (expanded) "⌄" else "›",
                color = GrokTextSecondary,
                fontSize = 12.sp
            )
        }
        if (expanded && (lines.isNotEmpty() || isLive)) {
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(start = 12.dp, top = 4.dp)
            ) {
                Box(
                    modifier = Modifier
                        .width(2.dp)
                        .height((lines.size * 22 + if (isLive) 22 else 8).coerceAtLeast(24).dp)
                        .background(if (isLive) GrokAccent.copy(alpha = 0.45f) else GrokBorder)
                )
                Spacer(Modifier.width(10.dp))
                Column(verticalArrangement = Arrangement.spacedBy(5.dp)) {
                    lines.forEachIndexed { idx, line ->
                        val isLastLive = isLive && idx == lines.lastIndex
                        val lineColor = when {
                            line.contains("✗") -> GrokDanger
                            line.startsWith("Verified ✓") -> GrokSuccess
                            isLastLive -> GrokTextPrimary
                            else -> GrokTextSecondary
                        }
                        Text(
                            text = line,
                            color = lineColor,
                            fontSize = 12.sp,
                            lineHeight = 17.sp
                        )
                    }
                    if (isLive) {
                        Text(
                            text = "Thinking…",
                            color = GrokTextSecondary.copy(alpha = 0.75f),
                            fontSize = 12.sp
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun rememberResolvedImageModel(
    rawUrl: String?,
    serverBaseUrl: String,
    authToken: String
): Any? {
    val ctx = LocalContext.current
    return remember(rawUrl, serverBaseUrl, authToken) {
        val url = rawUrl?.trim().orEmpty()
        if (url.isEmpty()) return@remember null
        if (url.startsWith("data:") || url.startsWith("content:") || url.startsWith("file:")) {
            return@remember url
        }
        val resolved = if (url.startsWith("/") && serverBaseUrl.isNotBlank()) {
            serverBaseUrl.trimEnd('/') + url
        } else {
            url
        }
        val builder = ImageRequest.Builder(ctx).data(resolved).crossfade(true)
        if (authToken.isNotBlank() && resolved.startsWith(serverBaseUrl.trimEnd('/'))) {
            builder.addHeader("Authorization", "Bearer ${authToken.trim()}")
        }
        builder.build()
    }
}

@Composable
private fun MessageBubble(
    message: MessageItem,
    isActiveStream: Boolean,
    streamingTextFlow: StateFlow<String>?,
    liveStatus: String?,
    serverBaseUrl: String = "",
    authToken: String = "",
    botIconKey: String = "snowflake",
    botName: String = "Yuki",
    onCopy: (String) -> Unit,
    onSpeak: (String) -> Unit
) {
    val isUser = message.role == "user"
    val streamed = if (streamingTextFlow != null) {
        streamingTextFlow.collectAsState().value
    } else {
        ""
    }
    val displayContent = if (isActiveStream && streamed.isNotEmpty()) streamed else message.content
    val imageModel = rememberResolvedImageModel(message.imageUrl, serverBaseUrl, authToken)

    Column(
        modifier = Modifier.fillMaxWidth(),
        horizontalAlignment = if (isUser) Alignment.End else Alignment.Start
    ) {
        if (!isUser && message.senderName.isNotBlank()) {
            Row(
                modifier = Modifier.padding(start = 2.dp, bottom = 4.dp),
                verticalAlignment = Alignment.CenterVertically
            ) {
                BotVectorBadge(
                    iconKey = botIconKey,
                    badgeSize = 20.dp,
                    highlighted = isActiveStream,
                    running = isActiveStream
                )
                Spacer(Modifier.width(6.dp))
                Text(
                    text = message.senderName,
                    color = GrokTextPrimary,
                    fontSize = 12.5.sp,
                    fontWeight = FontWeight.SemiBold
                )
                if (message.senderRole.isNotBlank()) {
                    Spacer(Modifier.width(6.dp))
                    Text(
                        text = message.senderRole,
                        color = GrokTextSecondary,
                        fontSize = 11.sp,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis
                    )
                }
            }
        }
        if (!isUser && (isActiveStream || message.toolEvents.isNotEmpty() || liveStatus != null)) {
            val traceLive = isActiveStream && (liveStatus != null || displayContent.isBlank())
            ExecutionTraceBlock(
                steps = message.toolEvents,
                liveStatus = liveStatus,
                isLive = traceLive,
                botIconKey = botIconKey,
                botName = botName
            )
        }

        if (displayContent.isBlank() && imageModel == null) {
            return
        }

        if (isUser) {
            val bubbleShape = RoundedCornerShape(
                topStart = 20.dp,
                topEnd = 20.dp,
                bottomStart = 20.dp,
                bottomEnd = 6.dp
            )
            Surface(
                shape = bubbleShape,
                color = GrokUserBubble,
                modifier = Modifier
                    .widthIn(max = 310.dp)
                    .border(1.dp, GrokBorder, bubbleShape)
            ) {
                Column(modifier = Modifier.padding(horizontal = 15.dp, vertical = 11.dp)) {
                    if (imageModel != null) {
                        AsyncImage(
                            model = imageModel,
                            contentDescription = "图片",
                            contentScale = ContentScale.Crop,
                            modifier = Modifier
                                .fillMaxWidth()
                                .height(200.dp)
                                .clip(RoundedCornerShape(12.dp))
                        )
                        if (displayContent.isNotBlank()) Spacer(Modifier.height(10.dp))
                    }
                    if (displayContent.isNotBlank()) {
                        SelectionContainer {
                            Text(
                                text = displayContent,
                                color = GrokTextPrimary,
                                fontSize = 15.sp,
                                lineHeight = 23.sp
                            )
                        }
                    }
                }
            }
            if (displayContent.isNotBlank()) {
                Spacer(Modifier.height(4.dp))
                IconButton(onClick = { onCopy(displayContent) }, modifier = Modifier.size(26.dp)) {
                    Icon(Icons.Default.ContentCopy, contentDescription = "复制", tint = GrokTextSecondary, modifier = Modifier.size(14.dp))
                }
            }
        } else {
            // Grok / ChatGPT borderless reading stream directly on midnight canvas
            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 4.dp, vertical = 2.dp)
            ) {
                if (imageModel != null) {
                    AsyncImage(
                        model = imageModel,
                        contentDescription = "图片",
                        contentScale = ContentScale.Crop,
                        modifier = Modifier
                            .fillMaxWidth()
                            .height(220.dp)
                            .clip(RoundedCornerShape(16.dp))
                            .border(1.dp, GrokBorder, RoundedCornerShape(16.dp))
                    )
                    if (displayContent.isNotBlank()) Spacer(Modifier.height(12.dp))
                }

                if (displayContent.isNotBlank()) {
                    SelectionContainer {
                        MarkdownText(markdown = displayContent, serverBaseUrl = serverBaseUrl)
                    }
                }

                if (displayContent.isNotBlank() && !isActiveStream) {
                    Spacer(Modifier.height(8.dp))
                    Row(horizontalArrangement = Arrangement.spacedBy(4.dp)) {
                        IconButton(onClick = { onCopy(displayContent) }, modifier = Modifier.size(28.dp)) {
                            Icon(Icons.Default.ContentCopy, contentDescription = "复制", tint = GrokTextSecondary, modifier = Modifier.size(15.dp))
                        }
                        IconButton(onClick = { onSpeak(displayContent) }, modifier = Modifier.size(28.dp)) {
                            Icon(Icons.AutoMirrored.Filled.VolumeUp, contentDescription = "朗读", tint = GrokTextSecondary, modifier = Modifier.size(16.dp))
                        }
                    }
                }
            }
        }
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun FloatingPillComposer(
    inputText: String,
    placeholder: String = "问 Yuki 任何事…",
    attachedImageUri: android.net.Uri?,
    attachedFiles: List<UploadedFileItem>,
    uploadingFile: Boolean,
    isStreaming: Boolean,
    isVoiceActive: Boolean,
    mentionMembers: List<ConversationItem> = emptyList(),
    onInsertMention: (String) -> Unit = {},
    onInputChange: (String) -> Unit,
    onPickFile: () -> Unit,
    onRemoveFile: (Int) -> Unit,
    onPickImage: () -> Unit,
    onClearImage: () -> Unit,
    onToggleVoice: () -> Unit,
    onSend: () -> Unit,
    onStop: () -> Unit
) {
    val voiceBg by animateColorAsState(
        targetValue = if (isVoiceActive) GrokAccent else GrokSurfaceElevated,
        label = "voice_bg"
    )
    val voiceTint by animateColorAsState(
        targetValue = if (isVoiceActive) GrokBlack else GrokTextPrimary,
        label = "voice_tint"
    )

    Box(
        modifier = Modifier
            .fillMaxWidth()
            .padding(horizontal = 12.dp, vertical = 10.dp)
    ) {
        Surface(
            color = GrokSurface,
            shape = RoundedCornerShape(26.dp),
            modifier = Modifier
                .fillMaxWidth()
                .border(1.dp, GrokBorder, RoundedCornerShape(26.dp))
        ) {
            Column(modifier = Modifier.padding(horizontal = 12.dp, vertical = 8.dp)) {
                if (mentionMembers.isNotEmpty()) {
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .horizontalScroll(rememberScrollState())
                            .padding(bottom = 6.dp),
                        horizontalArrangement = Arrangement.spacedBy(6.dp),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Surface(
                            shape = RoundedCornerShape(14.dp),
                            color = GrokSurfaceElevated,
                            modifier = Modifier
                                .border(1.dp, GrokBorder, RoundedCornerShape(14.dp))
                                .clickable { onInsertMention("所有人") }
                        ) {
                            Text(
                                text = "@所有人",
                                color = GrokTextSecondary,
                                fontSize = 11.sp,
                                modifier = Modifier.padding(horizontal = 8.dp, vertical = 4.dp)
                            )
                        }
                        mentionMembers.forEach { mb ->
                            Surface(
                                shape = RoundedCornerShape(14.dp),
                                color = GrokAccent.copy(alpha = 0.14f),
                                modifier = Modifier
                                    .border(1.dp, GrokAccent.copy(alpha = 0.4f), RoundedCornerShape(14.dp))
                                    .clickable { onInsertMention(mb.title) }
                            ) {
                                Text(
                                    text = "@${mb.title}",
                                    color = GrokAccent,
                                    fontSize = 11.sp,
                                    fontWeight = FontWeight.Medium,
                                    modifier = Modifier.padding(horizontal = 8.dp, vertical = 4.dp)
                                )
                            }
                        }
                    }
                }
                if (attachedImageUri != null) {
                    Box(modifier = Modifier.padding(bottom = 8.dp)) {
                        AsyncImage(
                            model = attachedImageUri,
                            contentDescription = "已选图片",
                            contentScale = ContentScale.Crop,
                            modifier = Modifier
                                .size(64.dp)
                                .clip(RoundedCornerShape(12.dp))
                                .border(1.dp, GrokBorder, RoundedCornerShape(12.dp))
                        )
                        IconButton(
                            onClick = onClearImage,
                            modifier = Modifier
                                .align(Alignment.TopEnd)
                                .size(22.dp)
                                .clip(CircleShape)
                                .background(GrokBlack.copy(alpha = 0.8f))
                        ) {
                            Icon(Icons.Default.Close, contentDescription = "移除", tint = GrokTextPrimary, modifier = Modifier.size(14.dp))
                        }
                    }
                }

                if (attachedFiles.isNotEmpty() || uploadingFile) {
                    FlowRow(
                        modifier = Modifier.padding(bottom = 6.dp),
                        horizontalArrangement = Arrangement.spacedBy(6.dp),
                        verticalArrangement = Arrangement.spacedBy(6.dp)
                    ) {
                        attachedFiles.forEachIndexed { idx, f ->
                            val sizeStr = when {
                                f.size >= 1024L * 1024L -> String.format("%.1f MB", f.size.toDouble() / (1024.0 * 1024.0))
                                f.size >= 1024L -> String.format("%.1f KB", f.size.toDouble() / 1024.0)
                                else -> "${f.size} B"
                            }
                            Surface(
                                shape = RoundedCornerShape(10.dp),
                                color = GrokSurfaceElevated,
                                modifier = Modifier.border(1.dp, GrokBorder, RoundedCornerShape(10.dp))
                            ) {
                                Row(
                                    modifier = Modifier.padding(start = 8.dp, end = 4.dp, top = 4.dp, bottom = 4.dp),
                                    verticalAlignment = Alignment.CenterVertically
                                ) {
                                    Icon(
                                        Icons.Default.Description,
                                        contentDescription = null,
                                        tint = GrokAccent,
                                        modifier = Modifier.size(14.dp)
                                    )
                                    Spacer(Modifier.width(5.dp))
                                    Text(
                                        text = "${f.filename} · $sizeStr",
                                        color = GrokTextPrimary,
                                        fontSize = 11.sp,
                                        maxLines = 1,
                                        overflow = TextOverflow.Ellipsis,
                                        modifier = Modifier.widthIn(max = 180.dp)
                                    )
                                    IconButton(
                                        onClick = { onRemoveFile(idx) },
                                        modifier = Modifier.size(20.dp)
                                    ) {
                                        Icon(
                                            Icons.Default.Close,
                                            contentDescription = "移除文件",
                                            tint = GrokTextSecondary,
                                            modifier = Modifier.size(13.dp)
                                        )
                                    }
                                }
                            }
                        }
                        if (uploadingFile) {
                            Surface(
                                shape = RoundedCornerShape(10.dp),
                                color = GrokAccent.copy(alpha = 0.14f)
                            ) {
                                Text(
                                    text = "正在上传文件…",
                                    color = GrokAccent,
                                    fontSize = 11.sp,
                                    modifier = Modifier.padding(horizontal = 8.dp, vertical = 4.dp)
                                )
                            }
                        }
                    }
                }

                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(8.dp)
                ) {
                    OutlinedTextField(
                        value = inputText,
                        onValueChange = onInputChange,
                        placeholder = { Text(placeholder, color = GrokTextSecondary, fontSize = 14.sp) },
                        maxLines = 4,
                        shape = RoundedCornerShape(20.dp),
                        colors = OutlinedTextFieldDefaults.colors(
                            focusedBorderColor = Color.Transparent,
                            unfocusedBorderColor = Color.Transparent,
                            focusedContainerColor = Color.Transparent,
                            unfocusedContainerColor = Color.Transparent,
                            focusedTextColor = GrokTextPrimary,
                            unfocusedTextColor = GrokTextPrimary
                        ),
                        modifier = Modifier.weight(1f)
                    )

                    IconButton(
                        onClick = onToggleVoice,
                        modifier = Modifier
                            .size(42.dp)
                            .clip(CircleShape)
                            .background(voiceBg)
                    ) {
                        Icon(
                            imageVector = Icons.Default.GraphicEq,
                            contentDescription = "持续语音",
                            tint = voiceTint,
                            modifier = Modifier.size(21.dp)
                        )
                    }

                    val hasDraft = inputText.isNotBlank() || attachedImageUri != null || attachedFiles.isNotEmpty()
                    val showStopOnly = isStreaming && !hasDraft
                    IconButton(
                        onClick = if (showStopOnly) onStop else onSend,
                        modifier = Modifier
                            .size(42.dp)
                            .clip(CircleShape)
                            .background(if (showStopOnly) GrokDanger else Color.White)
                    ) {
                        Icon(
                            imageVector = if (showStopOnly) Icons.Default.Stop else Icons.AutoMirrored.Filled.Send,
                            contentDescription = if (showStopOnly) "停止" else "发送",
                            tint = GrokBlack,
                            modifier = Modifier.size(19.dp)
                        )
                    }
                }

                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                    modifier = Modifier.padding(top = 2.dp)
                ) {
                    IconButton(onClick = onPickFile, modifier = Modifier.size(34.dp)) {
                        Icon(Icons.Default.Description, contentDescription = "上传文件", tint = GrokTextSecondary, modifier = Modifier.size(19.dp))
                    }
                    IconButton(onClick = onPickImage, modifier = Modifier.size(34.dp)) {
                        Icon(Icons.Default.Image, contentDescription = "发图", tint = GrokTextSecondary, modifier = Modifier.size(19.dp))
                    }
                    Spacer(Modifier.weight(1f))
                    Text(
                        text = if (isVoiceActive) "持续倾听中" else "支持上传文件与后台子智能体",
                        color = if (isVoiceActive) GrokAccent else GrokTextSecondary.copy(alpha = 0.7f),
                        fontSize = 11.sp
                    )
                }
            }
        }
    }
}

@Composable
private fun SettingsDialog(
    current: AppSettings,
    connectionMessage: String?,
    updateState: UpdateState,
    onTest: (AppSettings) -> Unit,
    onTestNotification: () -> Unit,
    onCheckUpdate: () -> Unit,
    onInstallUpdate: () -> Unit,
    onDismiss: () -> Unit,
    onSave: (AppSettings) -> Unit
) {
    val ctx = LocalContext.current
    var serverUrl by remember { mutableStateOf(current.serverUrl) }
    var authToken by remember { mutableStateOf(current.authToken) }
    var modelOverride by remember { mutableStateOf(current.modelOverride) }
    var autoSpeak by remember { mutableStateOf(current.autoSpeak) }
    var targetFps by remember { mutableStateOf(current.targetFps) }
    var backgroundPush by remember { mutableStateOf(current.backgroundPushEnabled) }
    val notifEnabled = YukiNotifier.hasNotificationPermission(ctx)

    AlertDialog(
        onDismissRequest = onDismiss,
        containerColor = GrokSurface,
        title = { Text("后端与模型设置", color = GrokTextPrimary, fontWeight = FontWeight.Bold) },
        text = {
            Column(
                modifier = Modifier.verticalScroll(rememberScrollState()),
                verticalArrangement = Arrangement.spacedBy(10.dp)
            ) {
                OutlinedTextField(
                    value = serverUrl,
                    onValueChange = { serverUrl = it },
                    label = { Text("后端地址 (如 http://192.168.1.50:8000)") },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth()
                )
                OutlinedTextField(
                    value = authToken,
                    onValueChange = { authToken = it },
                    label = { Text("APP_AUTH_TOKEN（可选）") },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth()
                )
                OutlinedTextField(
                    value = modelOverride,
                    onValueChange = { modelOverride = it },
                    label = { Text("指定模型名（留空用后端默认）") },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth()
                )
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.SpaceBetween
                ) {
                    Text("文字聊天时也自动语音播报", color = GrokTextPrimary, fontSize = 14.sp)
                    Switch(checked = autoSpeak, onCheckedChange = { autoSpeak = it })
                }
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.SpaceBetween
                ) {
                    Column(modifier = Modifier.weight(1f)) {
                        Text("后台实时推送保活（锁屏秒收）", color = GrokTextPrimary, fontSize = 14.sp)
                        Text(
                            if (notifEnabled) "通知权限已开启 · 小米/澎湃建议同时开启自启动与悬浮通知"
                            else "⚠️ 系统通知权限未开启，请点下方按钮去授权",
                            color = if (notifEnabled) GrokTextSecondary else GrokDanger,
                            fontSize = 11.sp
                        )
                    }
                    Switch(checked = backgroundPush, onCheckedChange = { backgroundPush = it })
                }
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.spacedBy(8.dp)
                ) {
                    OutlinedButton(
                        onClick = onTestNotification,
                        modifier = Modifier.weight(1f),
                        contentPadding = PaddingValues(horizontal = 8.dp, vertical = 6.dp)
                    ) {
                        Text("发送测试通知", fontSize = 12.sp)
                    }
                    OutlinedButton(
                        onClick = { YukiNotifier.openSystemNotificationSettings(ctx) },
                        modifier = Modifier.weight(1f),
                        contentPadding = PaddingValues(horizontal = 8.dp, vertical = 6.dp)
                    ) {
                        Text("系统通知设置", fontSize = 12.sp)
                    }
                }
                Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
                    Text("刷新率适配 (FPS)", color = GrokTextSecondary, fontSize = 12.sp)
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        listOf(240, 120, 60).forEach { fps ->
                            val selected = targetFps == fps
                            Surface(
                                shape = RoundedCornerShape(10.dp),
                                color = if (selected) GrokAccent.copy(alpha = 0.18f) else GrokSurfaceElevated,
                                modifier = Modifier
                                    .weight(1f)
                                    .border(
                                        1.dp,
                                        if (selected) GrokAccent else GrokBorder,
                                        RoundedCornerShape(10.dp)
                                    )
                                    .clickable { targetFps = fps }
                            ) {
                                Box(
                                    modifier = Modifier.padding(vertical = 8.dp),
                                    contentAlignment = Alignment.Center
                                ) {
                                    Text(
                                        text = "$fps FPS",
                                        color = if (selected) GrokAccent else GrokTextSecondary,
                                        fontSize = 12.sp,
                                        fontWeight = if (selected) FontWeight.SemiBold else FontWeight.Normal
                                    )
                                }
                            }
                        }
                    }
                }
                OutlinedButton(
                    onClick = {
                        onTest(
                            current.copy(
                                serverUrl = serverUrl,
                                authToken = authToken,
                                modelOverride = modelOverride,
                                autoSpeak = autoSpeak
                            )
                        )
                    },
                    modifier = Modifier.fillMaxWidth()
                ) {
                    Text("测试后端连接")
                }
                if (!connectionMessage.isNullOrBlank()) {
                    Text(connectionMessage, color = GrokAccent, fontSize = 12.sp)
                }
                HorizontalDivider(color = GrokBorder)
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.SpaceBetween
                ) {
                    Column(modifier = Modifier.weight(1f)) {
                        Text("Yuki v${AppUpdater.currentVersion()}", color = GrokTextPrimary, fontSize = 13.sp, fontWeight = FontWeight.SemiBold)
                        val hint = when (updateState) {
                            is UpdateState.Idle -> "GitHub 自动更新已启用"
                            is UpdateState.Checking -> "正在检查 GitHub 最新版本…"
                            is UpdateState.UpToDate -> "已是最新版本 (v${updateState.currentVersion})"
                            is UpdateState.Available -> "发现新版本 v${updateState.info.versionName}"
                            is UpdateState.Downloading -> "正在下载 (${updateState.progress}%)…"
                            is UpdateState.ReadyToInstall -> "安装包已下载，点击安装"
                            is UpdateState.Error -> updateState.message
                        }
                        Text(hint, color = GrokTextSecondary, fontSize = 11.sp)
                    }
                    when (updateState) {
                        is UpdateState.Available, is UpdateState.ReadyToInstall -> {
                            Button(
                                onClick = onInstallUpdate,
                                colors = ButtonDefaults.buttonColors(containerColor = GrokAccent, contentColor = GrokBlack),
                                contentPadding = PaddingValues(horizontal = 12.dp, vertical = 4.dp)
                            ) {
                                Text(if (updateState is UpdateState.ReadyToInstall) "立即安装" else "立即更新", fontSize = 12.sp)
                            }
                        }
                        is UpdateState.Checking, is UpdateState.Downloading -> {
                            OutlinedButton(onClick = {}, enabled = false) {
                                Text("处理中…", fontSize = 12.sp)
                            }
                        }
                        else -> {
                            OutlinedButton(onClick = onCheckUpdate) {
                                Text("检查更新", fontSize = 12.sp)
                            }
                        }
                    }
                }
            }
        },
        confirmButton = {
            Button(
                onClick = {
                    onSave(
                        current.copy(
                            serverUrl = serverUrl,
                            authToken = authToken,
                            modelOverride = modelOverride,
                            autoSpeak = autoSpeak,
                            targetFps = targetFps,
                            backgroundPushEnabled = backgroundPush
                        )
                    )
                },
                colors = ButtonDefaults.buttonColors(containerColor = GrokAccent, contentColor = GrokBlack)
            ) {
                Text("保存")
            }
        },
        dismissButton = {
            TextButton(onClick = onDismiss) { Text("取消", color = GrokTextSecondary) }
        }
    )
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun YukiHubSheet(
    initialTab: Int,
    tasks: List<SubagentTaskItem>,
    memories: List<MemoryItem>,
    reminders: List<ReminderItem>,
    serverBaseUrl: String = "",
    onDismiss: () -> Unit,
    onDeleteTask: (String) -> Unit,
    onAddMemory: (String) -> Unit,
    onDeleteMemory: (String) -> Unit,
    onDeleteReminder: (String) -> Unit
) {
    val sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true)
    var tabIndex by remember { mutableIntStateOf(initialTab) }
    var newMemText by remember { mutableStateOf("") }
    var inspectedTask by remember { mutableStateOf<SubagentTaskItem?>(null) }

    ModalBottomSheet(
        onDismissRequest = onDismiss,
        sheetState = sheetState,
        containerColor = GrokSurface
    ) {
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .padding(horizontal = 16.dp, vertical = 8.dp)
        ) {
            TabRow(
                selectedTabIndex = tabIndex,
                containerColor = GrokSurface,
                contentColor = GrokAccent
            ) {
                Tab(selected = tabIndex == 0, onClick = { tabIndex = 0 }, text = { Text("子智能体 (${tasks.size})", fontSize = 12.sp) })
                Tab(selected = tabIndex == 1, onClick = { tabIndex = 1 }, text = { Text("长期记忆 (${memories.size})", fontSize = 12.sp) })
                Tab(selected = tabIndex == 2, onClick = { tabIndex = 2 }, text = { Text("定时提醒 (${reminders.size})", fontSize = 12.sp) })
            }
            Spacer(Modifier.height(12.dp))

            when (tabIndex) {
                0 -> {
                    if (tasks.isEmpty()) {
                        Text(
                            "暂无后台子智能体任务。聊天时让 Yuki 去“深度调研 / 查资料 / 画图”，它会自动派给后台跑，完全不打断你聊天。",
                            color = GrokTextSecondary,
                            fontSize = 13.sp,
                            modifier = Modifier.padding(vertical = 18.dp)
                        )
                    } else {
                        LazyColumn(
                            modifier = Modifier.height(340.dp),
                            verticalArrangement = Arrangement.spacedBy(8.dp)
                        ) {
                            items(tasks, key = { it.id }) { task ->
                                val statusColor = when (task.status) {
                                    "running" -> GrokAccent
                                    "done" -> GrokSuccess
                                    else -> GrokDanger
                                }
                                Surface(
                                    color = GrokSurfaceElevated,
                                    shape = RoundedCornerShape(14.dp),
                                    modifier = Modifier
                                        .fillMaxWidth()
                                        .border(1.dp, statusColor.copy(alpha = 0.35f), RoundedCornerShape(14.dp))
                                        .clickable { inspectedTask = task }
                                ) {
                                    Row(
                                        modifier = Modifier.padding(horizontal = 12.dp, vertical = 11.dp),
                                        verticalAlignment = Alignment.CenterVertically
                                    ) {
                                        Box(
                                            modifier = Modifier
                                                .size(8.dp)
                                                .clip(CircleShape)
                                                .background(statusColor)
                                        )
                                        Spacer(Modifier.width(10.dp))
                                        Column(modifier = Modifier.weight(1f)) {
                                            Text(task.title, color = GrokTextPrimary, fontWeight = FontWeight.SemiBold, fontSize = 14.sp, maxLines = 1, overflow = TextOverflow.Ellipsis)
                                            Text(task.progressText, color = statusColor, fontSize = 12.sp, maxLines = 1, overflow = TextOverflow.Ellipsis)
                                        }
                                        Text("详情 ›", color = GrokTextSecondary, fontSize = 11.sp)
                                        Spacer(Modifier.width(4.dp))
                                        IconButton(onClick = { onDeleteTask(task.id) }, modifier = Modifier.size(30.dp)) {
                                            Icon(Icons.Default.Delete, contentDescription = "删除", tint = GrokTextSecondary, modifier = Modifier.size(16.dp))
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
                1 -> {
                    Row(
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(8.dp)
                    ) {
                        OutlinedTextField(
                            value = newMemText,
                            onValueChange = { newMemText = it },
                            placeholder = { Text("手动添加一条记忆…", fontSize = 13.sp) },
                            singleLine = true,
                            modifier = Modifier.weight(1f)
                        )
                        Button(
                            onClick = {
                                if (newMemText.isNotBlank()) {
                                    onAddMemory(newMemText)
                                    newMemText = ""
                                }
                            },
                            colors = ButtonDefaults.buttonColors(containerColor = GrokAccent, contentColor = GrokBlack)
                        ) {
                            Text("添加")
                        }
                    }
                    Spacer(Modifier.height(10.dp))
                    if (memories.isEmpty()) {
                        Text("还没有保存长期记忆，聊天时说“记住…”也会自动写入。", color = GrokTextSecondary, fontSize = 13.sp, modifier = Modifier.padding(vertical = 16.dp))
                    } else {
                        LazyColumn(
                            modifier = Modifier.height(300.dp),
                            verticalArrangement = Arrangement.spacedBy(8.dp)
                        ) {
                            items(memories, key = { it.id }) { mem ->
                                Surface(
                                    color = GrokSurfaceElevated,
                                    shape = RoundedCornerShape(12.dp),
                                    modifier = Modifier.fillMaxWidth()
                                ) {
                                    Row(
                                        modifier = Modifier.padding(12.dp),
                                        verticalAlignment = Alignment.CenterVertically
                                    ) {
                                        Column(modifier = Modifier.weight(1f)) {
                                            Text("[${mem.category}]", color = GrokAccent, fontSize = 11.sp)
                                            Text(mem.content, color = GrokTextPrimary, fontSize = 14.sp)
                                        }
                                        IconButton(onClick = { onDeleteMemory(mem.id) }) {
                                            Icon(Icons.Default.Delete, contentDescription = "删除", tint = GrokTextSecondary)
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
                else -> {
                    if (reminders.isEmpty()) {
                        Text("暂无定时提醒，聊天时直接说“明天9点提醒我…”即可创建。", color = GrokTextSecondary, fontSize = 13.sp, modifier = Modifier.padding(vertical = 16.dp))
                    } else {
                        LazyColumn(
                            modifier = Modifier.height(300.dp),
                            verticalArrangement = Arrangement.spacedBy(8.dp)
                        ) {
                            items(reminders, key = { it.id }) { rem ->
                                Surface(
                                    color = GrokSurfaceElevated,
                                    shape = RoundedCornerShape(12.dp),
                                    modifier = Modifier.fillMaxWidth()
                                ) {
                                    Row(
                                        modifier = Modifier.padding(12.dp),
                                        verticalAlignment = Alignment.CenterVertically
                                    ) {
                                        Icon(Icons.Default.Notifications, contentDescription = null, tint = GrokAccent, modifier = Modifier.size(18.dp))
                                        Spacer(Modifier.width(10.dp))
                                        Column(modifier = Modifier.weight(1f)) {
                                            Text(rem.title, color = GrokTextPrimary, fontWeight = FontWeight.SemiBold, fontSize = 14.sp)
                                            Text("${rem.triggerAt} · ${rem.status}", color = GrokTextSecondary, fontSize = 12.sp)
                                        }
                                        IconButton(onClick = { onDeleteReminder(rem.id) }) {
                                            Icon(Icons.Default.Delete, contentDescription = "删除", tint = GrokTextSecondary)
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
            Spacer(Modifier.height(16.dp))
        }
    }

    inspectedTask?.let { t ->
        AlertDialog(
            onDismissRequest = { inspectedTask = null },
            containerColor = GrokSurface,
            title = {
                Column {
                    Text(t.title, color = GrokTextPrimary, fontWeight = FontWeight.Bold, fontSize = 16.sp)
                    Text(t.progressText, color = GrokAccent, fontSize = 12.sp)
                }
            },
            text = {
                Column(
                    modifier = Modifier
                        .fillMaxWidth()
                        .height(380.dp)
                        .verticalScroll(rememberScrollState()),
                    verticalArrangement = Arrangement.spacedBy(10.dp)
                ) {
                    if (t.goal.isNotBlank()) {
                        Surface(color = GrokSurfaceElevated, shape = RoundedCornerShape(10.dp), modifier = Modifier.fillMaxWidth()) {
                            Column(modifier = Modifier.padding(10.dp)) {
                                Text("任务目标", color = GrokTextSecondary, fontSize = 11.sp, fontWeight = FontWeight.SemiBold)
                                Spacer(Modifier.height(2.dp))
                                Text(t.goal, color = GrokTextPrimary, fontSize = 13.sp)
                            }
                        }
                    }
                    if (t.result.isNotBlank()) {
                        MarkdownText(markdown = t.result, serverBaseUrl = serverBaseUrl)
                    } else {
                        Text("暂无输出结果", color = GrokTextSecondary, fontSize = 13.sp)
                    }
                }
            },
            confirmButton = {
                TextButton(onClick = { inspectedTask = null }) {
                    Text("关闭", color = GrokAccent)
                }
            }
        )
    }
}
