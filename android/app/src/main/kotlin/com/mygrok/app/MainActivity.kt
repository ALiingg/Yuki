package com.mygrok.app

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import androidx.activity.ComponentActivity
import androidx.activity.SystemBarStyle
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.activity.viewModels
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.core.content.ContextCompat
import com.mygrok.app.notify.YukiNotifier
import com.mygrok.app.notify.YukiPollWorker
import com.mygrok.app.notify.YukiPushService
import com.mygrok.app.ui.ChatScreen
import com.mygrok.app.ui.ChatViewModel
import com.mygrok.app.ui.theme.MyGrokTheme
import com.mygrok.app.voice.ContinuousVoiceController
import kotlinx.coroutines.flow.distinctUntilChanged
import kotlinx.coroutines.flow.map
import java.util.Locale

class MainActivity : ComponentActivity(), TextToSpeech.OnInitListener {
    private val viewModel: ChatViewModel by viewModels()
    private var tts: TextToSpeech? = null
    private var ttsReady: Boolean = false
    private lateinit var voiceController: ContinuousVoiceController

    private val notifPermLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { _ ->
        YukiPushService.syncState(this)
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge(
            statusBarStyle = SystemBarStyle.dark(android.graphics.Color.TRANSPARENT),
            navigationBarStyle = SystemBarStyle.dark(android.graphics.Color.TRANSPARENT)
        )
        YukiNotifier.ensureChannels(this)
        YukiPollWorker.schedule(this)
        YukiPushService.syncState(this)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
                != PackageManager.PERMISSION_GRANTED
            ) {
                notifPermLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
            }
        }
        handleNotificationIntent(intent)

        voiceController = ContinuousVoiceController(
            context = this,
            onUtteranceReady = { spoken ->
                viewModel.sendMessage(spoken)
            }
        )

        tts = TextToSpeech(this, this).apply {
            setOnUtteranceProgressListener(object : UtteranceProgressListener() {
                override fun onStart(utteranceId: String?) {
                    voiceController.onTtsStarted()
                }

                override fun onDone(utteranceId: String?) {
                    voiceController.onTtsFinished()
                }

                @Deprecated("Deprecated in Java")
                override fun onError(utteranceId: String?) {
                    voiceController.onTtsFinished()
                }
            })
        }

        setContent {
            // Only observe targetFps at root so chat/input updates never recompose MainActivity root
            val targetFpsFlow = remember {
                viewModel.uiState.map { it.settings.targetFps }.distinctUntilChanged()
            }
            val targetFps by targetFpsFlow.collectAsState(initial = 120)
            LaunchedEffect(targetFps) {
                applyPreferredRefreshRate(targetFps)
            }
            MyGrokTheme {
                ChatScreen(
                    viewModel = viewModel,
                    voiceController = voiceController,
                    onSpeakText = { text -> speak(text) },
                    onStopSpeaking = {
                        tts?.stop()
                        voiceController.interruptAndListen()
                    }
                )
            }
        }
    }

    override fun onResume() {
        super.onResume()
        YukiNotifier.isAppInForeground = true
        viewModel.onAppForegrounded()
    }

    override fun onPause() {
        YukiNotifier.isAppInForeground = false
        super.onPause()
    }

    override fun onStop() {
        super.onStop()
        viewModel.onAppBackgrounded()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        handleNotificationIntent(intent)
    }

    private fun handleNotificationIntent(intent: Intent?) {
        val convId = intent?.getStringExtra(YukiNotifier.EXTRA_CONVERSATION_ID).orEmpty()
        if (convId.isNotBlank()) {
            viewModel.selectConversationById(convId)
        }
    }

    private fun applyPreferredRefreshRate(targetFps: Int) {
        runCatching {
            val disp = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                display
            } else {
                @Suppress("DEPRECATION")
                windowManager.defaultDisplay
            } ?: return
            val modes = disp.supportedModes
            if (modes.isEmpty()) return
            val desired = targetFps.toFloat()
            val chosen = modes
                .filter { it.refreshRate <= desired + 1f }
                .maxByOrNull { it.refreshRate }
                ?: modes.minByOrNull { kotlin.math.abs(it.refreshRate - desired) }
                ?: return
            val attrs = window.attributes
            attrs.preferredDisplayModeId = chosen.modeId
            attrs.preferredRefreshRate = chosen.refreshRate
            window.attributes = attrs
        }
    }

    override fun onInit(status: Int) {
        if (status == TextToSpeech.SUCCESS) {
            tts?.language = Locale.CHINA
            ttsReady = true
        }
    }

    private fun speak(text: String) {
        if (!ttsReady) return
        val clean = text
            .replace(Regex("""```[\s\S]*?```"""), " 代码段 ")
            .replace(Regex("""\[([^\]]+)\]\([^)]+\)"""), "$1")
            .replace(Regex("""https?://\S+"""), " ")
            .replace("`", "")
            .replace("#", "")
            .replace("*", "")
            .replace(Regex("""\s+"""), " ")
            .trim()
            .take(1500)
        if (clean.isEmpty()) return
        tts?.speak(clean, TextToSpeech.QUEUE_FLUSH, null, "yuki-reply-${System.currentTimeMillis()}")
    }

    override fun onDestroy() {
        voiceController.release()
        tts?.stop()
        tts?.shutdown()
        super.onDestroy()
    }
}
