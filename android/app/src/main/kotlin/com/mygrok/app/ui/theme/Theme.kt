package com.mygrok.app.ui.theme

import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.darkColorScheme
import androidx.compose.runtime.Composable

private val GrokDarkColors = darkColorScheme(
    primary = GrokAccent,
    onPrimary = GrokBlack,
    secondary = GrokTextPrimary,
    onSecondary = GrokBlack,
    background = GrokBlack,
    onBackground = GrokTextPrimary,
    surface = GrokSurface,
    onSurface = GrokTextPrimary,
    surfaceVariant = GrokSurfaceElevated,
    onSurfaceVariant = GrokTextSecondary,
    outline = GrokBorder,
    error = GrokDanger
)

@Composable
fun MyGrokTheme(content: @Composable () -> Unit) {
    MaterialTheme(
        colorScheme = GrokDarkColors,
        typography = Typography,
        content = content
    )
}
