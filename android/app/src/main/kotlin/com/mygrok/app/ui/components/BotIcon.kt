package com.mygrok.app.ui.components

import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.drawscope.rotate
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.sin

val BOT_ICON_KEYS = listOf("ops", "node", "radar", "code", "spark", "vault", "orbit")

fun resolveBotIconKey(avatar: String, roleDesc: String, title: String): String {
    val av = avatar.trim().lowercase()
    if (av in BOT_ICON_KEYS) return av
    val hay = "$roleDesc $title $avatar".lowercase()
    return when {
        listOf("senmaas", "ops", "运维", "生产", "归档", "k8s", "mysql").any { it in hay } -> "ops"
        listOf("10400", "node", "docker", "服务器", "节点", "管家").any { it in hay } -> "node"
        listOf("radar", "调研", "情报", "搜索", "research", "news").any { it in hay } -> "radar"
        listOf("code", "开发", "架构", "源码", "dev", "工程").any { it in hay } -> "code"
        listOf("spark", "创意", "设计", "画", "视觉", "design").any { it in hay } -> "spark"
        listOf("vault", "安全", "审计", "凭证", "密钥", "security").any { it in hay } -> "vault"
        else -> "orbit"
    }
}

fun botIconColor(key: String): Color = when (key) {
    "snowflake" -> Color(0xFF38BDF8)
    "ops" -> Color(0xFF38BDF8)
    "node" -> Color(0xFF10B981)
    "radar" -> Color(0xFF8B5CF6)
    "code" -> Color(0xFF22D3EE)
    "spark" -> Color(0xFFF59E0B)
    "vault" -> Color(0xFFFB7185)
    else -> Color(0xFF94A3B8)
}

@Composable
fun BotVectorBadge(
    iconKey: String,
    badgeSize: Dp = 34.dp,
    highlighted: Boolean = false,
    running: Boolean = false
) {
    val col = botIconColor(iconKey)
    Box(
        modifier = Modifier
            .size(badgeSize)
            .clip(CircleShape)
            .background(col.copy(alpha = if (highlighted || running) 0.20f else 0.14f))
            .then(
                if (running) Modifier
                else Modifier.border(
                    width = if (highlighted) 1.5.dp else 1.dp,
                    color = col.copy(alpha = if (highlighted) 0.85f else 0.45f),
                    shape = CircleShape
                )
            ),
        contentAlignment = Alignment.Center
    ) {
        BotVectorGlyph(iconKey = iconKey, size = badgeSize * 0.60f, color = col)
        if (running) {
            val infinite = rememberInfiniteTransition(label = "bot_orbit_$iconKey")
            val angle by infinite.animateFloat(
                initialValue = 0f,
                targetValue = 360f,
                animationSpec = infiniteRepeatable(
                    animation = tween(1600, easing = LinearEasing),
                    repeatMode = RepeatMode.Restart
                ),
                label = "bot_orbit_angle"
            )
            Canvas(modifier = Modifier.fillMaxSize()) {
                val sw = (size.minDimension * 0.082f).coerceIn(2f, 3.6f)
                val cx = size.width / 2f
                val cy = size.height / 2f
                val ringR = size.minDimension / 2f - sw / 2f - 0.5f
                rotate(degrees = angle, pivot = Offset(cx, cy)) {
                    drawCircle(
                        brush = Brush.sweepGradient(
                            colors = listOf(
                                col.copy(alpha = 0.25f),
                                col.copy(alpha = 0.45f),
                                col,
                                col.copy(alpha = 0.45f),
                                col.copy(alpha = 0.25f)
                            ),
                            center = Offset(cx, cy)
                        ),
                        radius = ringR,
                        center = Offset(cx, cy),
                        style = Stroke(width = sw)
                    )
                }
            }
        }
    }
}

@Composable
fun BotVectorGlyph(
    iconKey: String,
    size: Dp = 20.dp,
    color: Color = botIconColor(iconKey)
) {
    val bright = Color(
        red = (color.red + 0.28f).coerceAtMost(1f),
        green = (color.green + 0.28f).coerceAtMost(1f),
        blue = (color.blue + 0.28f).coerceAtMost(1f),
        alpha = 1f
    )
    Canvas(modifier = Modifier.size(size)) {
        val w = this.size.width
        val h = this.size.height
        val sw = (w * 0.088f).coerceAtLeast(1.8f)
        val stroke = Stroke(width = sw, cap = StrokeCap.Round, join = StrokeJoin.Round)
        fun p(x: Float, y: Float) = Offset(w * (x / 36f), h * (y / 36f))

        when (iconKey) {
            "snowflake" -> {
                val cx = w / 2f
                val cy = h / 2f
                val r = w * 0.40f
                for (k in 0 until 6) {
                    val a = (-90.0 + k * 60.0) * PI / 180.0
                    val cosA = cos(a).toFloat()
                    val sinA = sin(a).toFloat()
                    drawLine(color, Offset(cx, cy), Offset(cx + r * cosA, cy + r * sinA), strokeWidth = sw, cap = StrokeCap.Round)
                    val bx = cx + r * 0.58f * cosA
                    val by = cy + r * 0.58f * sinA
                    for (side in listOf(-1f, 1f)) {
                        val wa = a + side * (45.0 * PI / 180.0)
                        drawLine(
                            color,
                            Offset(bx, by),
                            Offset(bx + r * 0.28f * cos(wa).toFloat(), by + r * 0.28f * sin(wa).toFloat()),
                            strokeWidth = sw * 0.85f,
                            cap = StrokeCap.Round
                        )
                    }
                }
                drawCircle(bright, radius = w * 0.08f, center = Offset(cx, cy))
            }
            "ops" -> {
                val hex = Path().apply {
                    moveTo(p(18f, 3.5f).x, p(18f, 3.5f).y)
                    lineTo(p(30.5f, 10.7f).x, p(30.5f, 10.7f).y)
                    lineTo(p(30.5f, 25.3f).x, p(30.5f, 25.3f).y)
                    lineTo(p(18f, 32.5f).x, p(18f, 32.5f).y)
                    lineTo(p(5.5f, 25.3f).x, p(5.5f, 25.3f).y)
                    lineTo(p(5.5f, 10.7f).x, p(5.5f, 10.7f).y)
                    close()
                }
                drawPath(hex, color.copy(alpha = 0.14f))
                drawPath(hex, color, style = stroke)
                val chev = Path().apply {
                    moveTo(p(12.2f, 13.8f).x, p(12.2f, 13.8f).y)
                    lineTo(p(16.8f, 18f).x, p(16.8f, 18f).y)
                    lineTo(p(12.2f, 22.2f).x, p(12.2f, 22.2f).y)
                }
                drawPath(chev, bright, style = stroke)
                drawLine(color, p(18.8f, 22.2f), p(24.2f, 22.2f), strokeWidth = sw, cap = StrokeCap.Round)
            }
            "node" -> {
                val r = CornerRadius(w * 0.07f, h * 0.07f)
                drawRoundRect(color.copy(alpha = 0.14f), p(6f, 7f), Size(w * 24f / 36f, h * 8.5f / 36f), r)
                drawRoundRect(color, p(6f, 7f), Size(w * 24f / 36f, h * 8.5f / 36f), r, style = stroke)
                drawRoundRect(color.copy(alpha = 0.14f), p(6f, 20.5f), Size(w * 24f / 36f, h * 8.5f / 36f), r)
                drawRoundRect(color, p(6f, 20.5f), Size(w * 24f / 36f, h * 8.5f / 36f), r, style = stroke)
                drawCircle(bright, radius = w * 0.05f, center = p(11f, 11.25f))
                drawCircle(color, radius = w * 0.05f, center = p(11f, 24.75f))
                drawLine(bright, p(16f, 11.25f), p(25f, 11.25f), strokeWidth = sw, cap = StrokeCap.Round)
                drawLine(color, p(16f, 24.75f), p(25f, 24.75f), strokeWidth = sw, cap = StrokeCap.Round)
            }
            "radar" -> {
                drawCircle(color.copy(alpha = 0.65f), radius = w * 12f / 36f, center = p(18f, 18f), style = stroke)
                drawCircle(color.copy(alpha = 0.16f), radius = w * 6.8f / 36f, center = p(18f, 18f))
                drawCircle(color, radius = w * 6.8f / 36f, center = p(18f, 18f), style = stroke)
                drawLine(bright, p(18f, 18f), p(26.2f, 9.8f), strokeWidth = sw, cap = StrokeCap.Round)
                drawCircle(color, radius = w * 2.4f / 36f, center = p(26.2f, 9.8f))
                drawCircle(bright, radius = w * 2.1f / 36f, center = p(18f, 18f))
            }
            "code" -> {
                val left = Path().apply {
                    moveTo(p(13f, 11.5f).x, p(13f, 11.5f).y)
                    lineTo(p(6.5f, 18f).x, p(6.5f, 18f).y)
                    lineTo(p(13f, 24.5f).x, p(13f, 24.5f).y)
                }
                val right = Path().apply {
                    moveTo(p(23f, 11.5f).x, p(23f, 11.5f).y)
                    lineTo(p(29.5f, 18f).x, p(29.5f, 18f).y)
                    lineTo(p(23f, 24.5f).x, p(23f, 24.5f).y)
                }
                drawPath(left, color, style = stroke)
                drawPath(right, color, style = stroke)
                drawLine(bright, p(20.5f, 8.8f), p(15.5f, 27.2f), strokeWidth = sw, cap = StrokeCap.Round)
            }
            "spark" -> {
                val star = Path().apply {
                    moveTo(p(18f, 4.5f).x, p(18f, 4.5f).y)
                    lineTo(p(21.5f, 14.5f).x, p(21.5f, 14.5f).y)
                    lineTo(p(31.5f, 18f).x, p(31.5f, 18f).y)
                    lineTo(p(21.5f, 21.5f).x, p(21.5f, 21.5f).y)
                    lineTo(p(18f, 31.5f).x, p(18f, 31.5f).y)
                    lineTo(p(14.5f, 21.5f).x, p(14.5f, 21.5f).y)
                    lineTo(p(4.5f, 18f).x, p(4.5f, 18f).y)
                    lineTo(p(14.5f, 14.5f).x, p(14.5f, 14.5f).y)
                    close()
                }
                drawPath(star, color.copy(alpha = 0.16f))
                drawPath(star, color, style = stroke)
                drawCircle(bright, radius = w * 2.4f / 36f, center = p(18f, 18f))
            }
            "vault" -> {
                val sh = Path().apply {
                    moveTo(p(18f, 4.5f).x, p(18f, 4.5f).y)
                    lineTo(p(29f, 9.2f).x, p(29f, 9.2f).y)
                    lineTo(p(29f, 18f).x, p(29f, 18f).y)
                    lineTo(p(24.8f, 26.8f).x, p(24.8f, 26.8f).y)
                    lineTo(p(18f, 31.8f).x, p(18f, 31.8f).y)
                    lineTo(p(11.2f, 26.8f).x, p(11.2f, 26.8f).y)
                    lineTo(p(7f, 18f).x, p(7f, 18f).y)
                    lineTo(p(7f, 9.2f).x, p(7f, 9.2f).y)
                    close()
                }
                drawPath(sh, color.copy(alpha = 0.14f))
                drawPath(sh, color, style = stroke)
                drawCircle(bright, radius = w * 3f / 36f, center = p(18f, 16.4f), style = stroke)
                drawLine(bright, p(18f, 19.4f), p(18f, 23.6f), strokeWidth = sw, cap = StrokeCap.Round)
            }
            else -> {
                rotate(-30f, pivot = p(18f, 18f)) {
                    drawOval(color, topLeft = p(5.2f, 12f), size = Size(w * 25.6f / 36f, h * 12f / 36f), style = stroke)
                }
                rotate(30f, pivot = p(18f, 18f)) {
                    drawOval(bright, topLeft = p(5.2f, 12f), size = Size(w * 25.6f / 36f, h * 12f / 36f), style = stroke)
                }
                drawCircle(bright, radius = w * 3.1f / 36f, center = p(18f, 18f))
            }
        }
    }
}
