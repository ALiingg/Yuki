package com.mygrok.app.data

import android.content.Context

class SettingsStore(context: Context) {
    private val prefs = context.getSharedPreferences("mygrok_settings", Context.MODE_PRIVATE)

    fun load(): AppSettings = AppSettings(
        serverUrl = prefs.getString("server_url", "http://192.168.1.50:8000") ?: "http://192.168.1.50:8000",
        authToken = prefs.getString("auth_token", "") ?: "",
        modelOverride = prefs.getString("model_override", "") ?: "",
        personaId = prefs.getString("persona_id", "grok") ?: "grok",
        enableSearch = prefs.getBoolean("enable_search", true),
        autoSpeak = prefs.getBoolean("auto_speak", false),
        targetFps = prefs.getInt("target_fps", 120),
        backgroundPushEnabled = prefs.getBoolean("background_push_enabled", true)
    )

    fun save(settings: AppSettings) {
        prefs.edit()
            .putString("server_url", settings.serverUrl.trim().trimEnd('/'))
            .putString("auth_token", settings.authToken.trim())
            .putString("model_override", settings.modelOverride.trim())
            .putString("persona_id", settings.personaId)
            .putBoolean("enable_search", settings.enableSearch)
            .putBoolean("auto_speak", settings.autoSpeak)
            .putInt("target_fps", settings.targetFps)
            .putBoolean("background_push_enabled", settings.backgroundPushEnabled)
            .apply()
    }

    fun getLastNotifCursor(): String =
        prefs.getString(KEY_LAST_NOTIF_AT, "") ?: ""

    fun setLastNotifCursor(createdAt: String) {
        if (createdAt.isBlank()) return
        val cur = getLastNotifCursor()
        if (cur.isBlank() || createdAt > cur) {
            prefs.edit().putString(KEY_LAST_NOTIF_AT, createdAt).apply()
        }
    }

    /**
     * Per-device notification dedup shared between YukiPushService, YukiPollWorker, and ChatViewModel.
     * Returns true if this ID has NOT been shown on this phone before (and records it atomically).
     */
    fun markNotifShownIfNew(id: String, createdAt: String = ""): Boolean {
        if (id.isBlank()) return false
        synchronized(dedupLock) {
            val raw = prefs.getString(KEY_SHOWN_NOTIF_IDS, "") ?: ""
            val list = if (raw.isBlank()) mutableListOf() else raw.split(",").filter { it.isNotBlank() }.toMutableList()
            if (list.contains(id)) {
                if (createdAt.isNotBlank()) setLastNotifCursor(createdAt)
                return false
            }
            list.add(id)
            val trimmed = if (list.size > 120) list.takeLast(120) else list
            val editor = prefs.edit().putString(KEY_SHOWN_NOTIF_IDS, trimmed.joinToString(","))
            if (createdAt.isNotBlank()) {
                val cur = getLastNotifCursor()
                if (cur.isBlank() || createdAt > cur) {
                    editor.putString(KEY_LAST_NOTIF_AT, createdAt)
                }
            }
            editor.apply()
            return true
        }
    }

    companion object {
        private val dedupLock = Any()
        private const val KEY_LAST_NOTIF_AT = "device_last_notif_created_at"
        private const val KEY_SHOWN_NOTIF_IDS = "device_shown_notif_ids"
    }
}
