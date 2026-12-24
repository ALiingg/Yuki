package com.mygrok.app.voice

import android.content.Context
import android.content.Intent
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.speech.RecognitionListener
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import java.util.Locale

data class VoiceLiveState(
    val isActive: Boolean = false,
    val isListening: Boolean = false,
    val isSpeaking: Boolean = false,
    val rmsLevel: Float = 0f,
    val partialText: String = "",
    val statusHint: String = "点击开启持续倾听"
)

class ContinuousVoiceController(
    private val context: Context,
    private val onUtteranceReady: (String) -> Unit
) {
    private val mainHandler = Handler(Looper.getMainLooper())
    private var recognizer: SpeechRecognizer? = null
    private var pausedForTts: Boolean = false

    private val _state = MutableStateFlow(VoiceLiveState())
    val state: StateFlow<VoiceLiveState> = _state.asStateFlow()

    private val restartRunnable = Runnable {
        if (_state.value.isActive && !pausedForTts) {
            startListeningInternal()
        }
    }

    fun startVoiceMode() {
        mainHandler.post {
            if (!SpeechRecognizer.isRecognitionAvailable(context)) {
                _state.update {
                    it.copy(
                        isActive = false,
                        statusHint = "当前设备未安装语音识别服务"
                    )
                }
                return@post
            }
            pausedForTts = false
            _state.update {
                it.copy(
                    isActive = true,
                    isSpeaking = false,
                    partialText = "",
                    statusHint = "正在倾听…"
                )
            }
            ensureRecognizer()
            startListeningInternal()
        }
    }

    fun stopVoiceMode() {
        mainHandler.post {
            mainHandler.removeCallbacks(restartRunnable)
            pausedForTts = false
            runCatching { recognizer?.cancel() }
            runCatching { recognizer?.destroy() }
            recognizer = null
            _state.value = VoiceLiveState()
        }
    }

    fun onTtsStarted() {
        mainHandler.post {
            if (!_state.value.isActive) return@post
            pausedForTts = true
            mainHandler.removeCallbacks(restartRunnable)
            runCatching { recognizer?.cancel() }
            _state.update {
                it.copy(
                    isListening = false,
                    isSpeaking = true,
                    rmsLevel = 0.25f,
                    partialText = "",
                    statusHint = "Yuki 正在回复…（轻点打断）"
                )
            }
        }
    }

    fun onTtsFinished() {
        mainHandler.post {
            if (!_state.value.isActive) return@post
            pausedForTts = false
            _state.update {
                it.copy(
                    isSpeaking = false,
                    rmsLevel = 0f,
                    statusHint = "继续说，我在听…"
                )
            }
            scheduleRestart(250L)
        }
    }

    fun interruptAndListen() {
        mainHandler.post {
            if (!_state.value.isActive) return@post
            pausedForTts = false
            _state.update {
                it.copy(
                    isSpeaking = false,
                    partialText = "",
                    statusHint = "正在倾听…"
                )
            }
            scheduleRestart(120L)
        }
    }

    private fun ensureRecognizer() {
        if (recognizer != null) return
        recognizer = SpeechRecognizer.createSpeechRecognizer(context).apply {
            setRecognitionListener(object : RecognitionListener {
                override fun onReadyForSpeech(params: Bundle?) {
                    _state.update {
                        it.copy(isListening = true, statusHint = "正在倾听…")
                    }
                }

                override fun onBeginningOfSpeech() {
                    _state.update { it.copy(statusHint = "听到了，继续说…") }
                }

                override fun onRmsChanged(rmsdB: Float) {
                    val normalized = ((rmsdB + 2f) / 12f).coerceIn(0f, 1f)
                    _state.update { it.copy(rmsLevel = normalized) }
                }

                override fun onBufferReceived(buffer: ByteArray?) = Unit

                override fun onEndOfSpeech() {
                    _state.update {
                        it.copy(isListening = false, rmsLevel = 0.08f, statusHint = "识别中…")
                    }
                }

                override fun onError(error: Int) {
                    _state.update { it.copy(isListening = false, rmsLevel = 0f) }
                    if (!_state.value.isActive || pausedForTts) return
                    val delayMs = when (error) {
                        SpeechRecognizer.ERROR_RECOGNIZER_BUSY -> 600L
                        SpeechRecognizer.ERROR_NO_MATCH,
                        SpeechRecognizer.ERROR_SPEECH_TIMEOUT -> 220L
                        else -> 800L
                    }
                    scheduleRestart(delayMs)
                }

                override fun onResults(results: Bundle?) {
                    val text = results
                        ?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)
                        ?.firstOrNull()
                        ?.trim()
                        .orEmpty()
                    _state.update {
                        it.copy(isListening = false, rmsLevel = 0f, partialText = "")
                    }
                    if (text.isNotEmpty()) {
                        onUtteranceReady(text)
                    }
                    if (_state.value.isActive && !pausedForTts) {
                        scheduleRestart(350L)
                    }
                }

                override fun onPartialResults(partialResults: Bundle?) {
                    val partial = partialResults
                        ?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)
                        ?.firstOrNull()
                        ?.trim()
                        .orEmpty()
                    if (partial.isNotEmpty()) {
                        _state.update { it.copy(partialText = partial) }
                    }
                }

                override fun onEvent(eventType: Int, params: Bundle?) = Unit
            })
        }
    }

    private fun startListeningInternal() {
        ensureRecognizer()
        val intent = Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH).apply {
            putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
            putExtra(RecognizerIntent.EXTRA_LANGUAGE, Locale.CHINA.toLanguageTag())
            putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, true)
            putExtra(RecognizerIntent.EXTRA_SPEECH_INPUT_COMPLETE_SILENCE_LENGTH_MILLIS, 1200L)
            putExtra(RecognizerIntent.EXTRA_SPEECH_INPUT_POSSIBLY_COMPLETE_SILENCE_LENGTH_MILLIS, 900L)
        }
        runCatching { recognizer?.startListening(intent) }
            .onFailure { scheduleRestart(700L) }
    }

    private fun scheduleRestart(delayMs: Long) {
        mainHandler.removeCallbacks(restartRunnable)
        mainHandler.postDelayed(restartRunnable, delayMs)
    }

    fun release() {
        val cleanup = {
            mainHandler.removeCallbacks(restartRunnable)
            pausedForTts = false
            runCatching { recognizer?.cancel() }
            runCatching { recognizer?.destroy() }
            recognizer = null
            _state.value = VoiceLiveState()
        }
        if (Looper.myLooper() == Looper.getMainLooper()) {
            cleanup()
        } else {
            mainHandler.post(cleanup)
        }
    }
}
