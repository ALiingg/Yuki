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
        targetFps = prefs.getInt("target_fps", 120)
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
            .apply()
    }
}
