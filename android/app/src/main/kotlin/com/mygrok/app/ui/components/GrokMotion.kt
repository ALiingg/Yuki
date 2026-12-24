package com.mygrok.app.ui.components

import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.animateContentSize
import androidx.compose.animation.core.FastOutSlowInEasing
import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.Spring
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.spring
import androidx.compose.animation.core.tween
import androidx.compose.animation.expandVertically
import androidx.compose.animation.fadeIn
import androidx.compose.animation.fadeOut
import androidx.compose.animation.shrinkVertically
import androidx.compose.animation.slideInVertically
import androidx.compose.animation.slideOutVertically
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Bolt
import androidx.compose.material.icons.filled.CheckCircle
import androidx.compose.material.icons.filled.Close
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.State
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.drawscope.rotate
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.mygrok.app.R
import com.mygrok.app.data.SubagentTaskItem
import com.mygrok.app.ui.theme.GrokAccent
import com.mygrok.app.ui.theme.GrokBlack
import com.mygrok.app.ui.theme.GrokBorder
import com.mygrok.app.ui.theme.GrokSuccess
import com.mygrok.app.ui.theme.GrokSurface
import com.mygrok.app.ui.theme.GrokSurfaceElevated
import com.mygrok.app.ui.theme.GrokTextPrimary
import com.mygrok.app.ui.theme.GrokTextSecondary
import com.mygrok.app.voice.VoiceLiveState
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.sin

@Composable
fun YukiBreathingOrb(modifier: Modifier = Modifier) {
    val infinite = rememberInfiniteTransition(label = "yuki_orb")
    val pulseState = infinite.animateFloat(
        initialValue = 0.88f,
        targetValue = 1.12f,
        animationSpec = infiniteRepeatable(
            animation = tween(2400, easing = FastOutSlowInEasing),
            repeatMode = RepeatMode.Reverse
        ),
        label = "pulse"
    )
    val rotationState = infinite.animateFloat(
        initialValue = 0f,
        targetValue = 360f,
        animationSpec = infiniteRepeatable(
            animation = tween(18000, easing = LinearEasing),
            repeatMode = RepeatMode.Restart
        ),
        label = "rotation"
    )

    Box(modifier = modifier.size(116.dp), contentAlignment = Alignment.Center) {
        Canvas(modifier = Modifier.fillMaxSize()) {
            val pulse = pulseState.value
            val rotation = rotationState.value
            val center = Offset(size.width / 2f, size.height / 2f)
            drawCircle(
                brush = Brush.radialGradient(
                    colors = listOf(GrokAccent.copy(alpha = 0.34f), Color.Transparent),
                    center = center,
                    radius = (size.minDimension / 2f) * pulse
                ),
                radius = (size.minDimension / 2f) * pulse,
                center = center
            )
            rotate(rotation, pivot = center) {
                drawArc(
                    brush = Brush.sweepGradient(
                        listOf(Color.Transparent, GrokAccent.copy(alpha = 0.75f), Color.White.copy(alpha = 0.55f), Color.Transparent)
                    ),
                    startAngle = 0f,
                    sweepAngle = 210f,
                    useCenter = false,
                    topLeft = Offset(10.dp.toPx(), 10.dp.toPx()),
                    size = Size(size.width - 20.dp.toPx(), size.height - 20.dp.toPx()),
                    style = Stroke(width = 1.8.dp.toPx(), cap = StrokeCap.Round)
                )
            }
        }

        Box(
            modifier = Modifier
                .size(72.dp)
                .clip(RoundedCornerShape(20.dp))
                .border(1.dp, Color.White.copy(alpha = 0.14f), RoundedCornerShape(20.dp))
        ) {
            Image(
                painter = painterResource(id = R.drawable.ic_launcher_background),
                contentDescription = null,
                modifier = Modifier.fillMaxSize()
            )
            Image(
                painter = painterResource(id = R.drawable.ic_launcher_foreground),
                contentDescription = "Yuki",
                modifier = Modifier.fillMaxSize()
            )
        }
    }
}

@Composable
fun SnowflakeThinkingIcon(
    size: Dp = 18.dp,
    thinking: Boolean = true,
    tint: Color = GrokAccent
) {
    // Merge all 3 animations into ONE InfiniteTransition and read State.value ONLY inside Canvas (draw-phase, 0 recompositions)
    val progressState: State<Float>?
    val pulseState: State<Float>?
    if (thinking) {
        val infinite = rememberInfiniteTransition(label = "snow_think")
        progressState = infinite.animateFloat(
            initialValue = 0f,
            targetValue = 1f,
            animationSpec = infiniteRepeatable(
                animation = tween(1800, easing = LinearEasing),
                repeatMode = RepeatMode.Restart
            ),
            label = "snow_progress"
        )
        pulseState = infinite.animateFloat(
            initialValue = 0f,
            targetValue = 1f,
            animationSpec = infiniteRepeatable(
                animation = tween(900, easing = FastOutSlowInEasing),
                repeatMode = RepeatMode.Reverse
            ),
            label = "snow_pulse"
        )
    } else {
        progressState = null
        pulseState = null
    }

    Canvas(modifier = Modifier.size(size)) {
        val progress = progressState?.value ?: 0f
        val angle = progress * 60f
        val orbitAngle = progress * 360f
        val pulse = pulseState?.value ?: 0f
        val cx = this.size.width / 2f
        val cy = this.size.height / 2f
        val rFull = this.size.minDimension / 2f
        val r = rFull * (0.72f + 0.04f * pulse)
        val strokeW = (rFull * 0.16f).coerceAtLeast(1.3.dp.toPx())

        if (thinking) {
            val ringSw = (rFull * 0.12f).coerceIn(1.3.dp.toPx(), 2.4.dp.toPx())
            val ringR = rFull - ringSw * 0.6f
            rotate(degrees = orbitAngle, pivot = Offset(cx, cy)) {
                drawCircle(
                    brush = Brush.sweepGradient(
                        colors = listOf(
                            tint.copy(alpha = 0.22f),
                            tint.copy(alpha = 0.45f),
                            tint,
                            tint.copy(alpha = 0.45f),
                            tint.copy(alpha = 0.22f)
                        ),
                        center = Offset(cx, cy)
                    ),
                    radius = ringR,
                    center = Offset(cx, cy),
                    style = Stroke(width = ringSw)
                )
            }
        }

        rotate(degrees = angle, pivot = Offset(cx, cy)) {
            for (k in 0 until 6) {
                val a = (k * 60.0 - 90.0) * PI / 180.0
                val ca = cos(a).toFloat()
                val sa = sin(a).toFloat()
                val start = Offset(cx + r * 0.24f * ca, cy + r * 0.24f * sa)
                val end = Offset(cx + r * ca, cy + r * sa)
                drawLine(
                    color = GrokTextPrimary,
                    start = start,
                    end = end,
                    strokeWidth = strokeW,
                    cap = StrokeCap.Round
                )
                val bx = cx + r * 0.58f * ca
                val by = cy + r * 0.58f * sa
                val wing = r * 0.28f
                for (sign in listOf(-1.0, 1.0)) {
                    val wa = a + sign * (PI / 4.2)
                    drawLine(
                        color = GrokTextPrimary.copy(alpha = 0.92f),
                        start = Offset(bx, by),
                        end = Offset(bx + wing * cos(wa).toFloat(), by + wing * sin(wa).toFloat()),
                        strokeWidth = strokeW * 0.88f,
                        cap = StrokeCap.Round
                    )
                }
            }
        }
        drawCircle(color = GrokBlack, radius = r * 0.23f, center = Offset(cx, cy))
        drawCircle(color = tint, radius = r * (0.14f + 0.04f * pulse), center = Offset(cx, cy))
    }
}

@Composable
fun ShimmerStatusPill(text: String, isLive: Boolean, iconKey: String = "snowflake") {
    val accentCol = if (iconKey == "snowflake") GrokAccent else botIconColor(iconKey)
    val bgBrush = if (isLive) {
        val infinite = rememberInfiniteTransition(label = "shimmer")
        val phase by infinite.animateFloat(
            initialValue = -0.5f,
            targetValue = 1.5f,
            animationSpec = infiniteRepeatable(
                animation = tween(1500, easing = LinearEasing),
                repeatMode = RepeatMode.Restart
            ),
            label = "phase"
        )
        Brush.horizontalGradient(
            colors = listOf(
                GrokSurfaceElevated,
                accentCol.copy(alpha = 0.16f),
                GrokSurfaceElevated
            ),
            startX = phase * 300f - 120f,
            endX = phase * 300f + 120f
        )
    } else {
        Brush.horizontalGradient(listOf(GrokSurfaceElevated, GrokSurfaceElevated))
    }

    Row(
        modifier = Modifier
            .padding(bottom = 6.dp)
            .clip(RoundedCornerShape(20.dp))
            .background(bgBrush)
            .border(1.dp, if (isLive) accentCol.copy(alpha = 0.48f) else GrokBorder, RoundedCornerShape(20.dp))
            .padding(horizontal = 11.dp, vertical = 6.dp),
        verticalAlignment = Alignment.CenterVertically
    ) {
        if (iconKey == "snowflake") {
            SnowflakeThinkingIcon(
                size = 18.dp,
                thinking = isLive,
                tint = if (isLive) GrokAccent else GrokSuccess
            )
        } else {
            BotVectorBadge(
                iconKey = iconKey,
                badgeSize = 22.dp,
                highlighted = isLive,
                running = isLive
            )
        }
        Spacer(Modifier.width(8.dp))
        Text(
            text = text,
            color = if (isLive) GrokTextPrimary else GrokTextSecondary,
            fontSize = 12.sp,
            maxLines = 1,
            overflow = TextOverflow.Ellipsis
        )
    }
}

@Composable
fun SubagentLiveIsland(
    runningTasks: List<SubagentTaskItem>,
    completionToast: String?,
    onOpenTasks: () -> Unit,
    onDismissToast: () -> Unit
) {
    if (runningTasks.isEmpty() && completionToast.isNullOrBlank()) return

    Column(
        modifier = Modifier
            .fillMaxWidth()
            .padding(horizontal = 14.dp, vertical = 4.dp),
        verticalArrangement = Arrangement.spacedBy(6.dp)
    ) {
        AnimatedVisibility(
            visible = runningTasks.isNotEmpty(),
            enter = slideInVertically { -it } + fadeIn(),
            exit = slideOutVertically { -it } + fadeOut()
        ) {
            val latest = runningTasks.firstOrNull()
            if (latest != null) {
                val infinite = rememberInfiniteTransition(label = "island")
                val pulseState = infinite.animateFloat(
                    initialValue = 0.4f,
                    targetValue = 1f,
                    animationSpec = infiniteRepeatable(
                        animation = tween(800, easing = FastOutSlowInEasing),
                        repeatMode = RepeatMode.Reverse
                    ),
                    label = "pulse"
                )
                Surface(
                    shape = RoundedCornerShape(24.dp),
                    color = GrokSurfaceElevated,
                    modifier = Modifier
                        .fillMaxWidth()
                        .border(
                            1.dp,
                            Brush.horizontalGradient(
                                listOf(GrokAccent.copy(alpha = 0.65f), GrokBorder, GrokAccent.copy(alpha = 0.35f))
                            ),
                            RoundedCornerShape(24.dp)
                        )
                        .clickable { onOpenTasks() }
                ) {
                    Row(
                        modifier = Modifier.padding(horizontal = 14.dp, vertical = 9.dp),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Box(
                            modifier = Modifier
                                .size(9.dp)
                                .graphicsLayer { alpha = pulseState.value }
                                .clip(CircleShape)
                                .background(GrokAccent)
                        )
                        Spacer(Modifier.width(10.dp))
                        Column(modifier = Modifier.weight(1f)) {
                            Text(
                                text = "后台子智能体运行中 (${runningTasks.size}) · ${latest.title}",
                                color = GrokTextPrimary,
                                fontSize = 12.sp,
                                fontWeight = FontWeight.SemiBold,
                                maxLines = 1,
                                overflow = TextOverflow.Ellipsis
                            )
                            Text(
                                text = latest.progressText.ifBlank { "后台执行中，继续聊即可…" },
                                color = GrokTextSecondary,
                                fontSize = 11.sp,
                                maxLines = 1,
                                overflow = TextOverflow.Ellipsis
                            )
                        }
                        Icon(
                            Icons.Default.Bolt,
                            contentDescription = null,
                            tint = GrokAccent,
                            modifier = Modifier.size(16.dp)
                        )
                    }
                }
            }
        }

        AnimatedVisibility(
            visible = !completionToast.isNullOrBlank(),
            enter = slideInVertically { -it } + fadeIn(),
            exit = slideOutVertically { -it } + fadeOut()
        ) {
            Surface(
                shape = RoundedCornerShape(20.dp),
                color = GrokSuccess.copy(alpha = 0.16f),
                modifier = Modifier
                    .fillMaxWidth()
                    .border(1.dp, GrokSuccess.copy(alpha = 0.5f), RoundedCornerShape(20.dp))
                    .clickable {
                        onDismissToast()
                        onOpenTasks()
                    }
            ) {
                Row(
                    modifier = Modifier.padding(horizontal = 14.dp, vertical = 8.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Icon(
                        Icons.Default.CheckCircle,
                        contentDescription = null,
                        tint = GrokSuccess,
                        modifier = Modifier.size(16.dp)
                    )
                    Spacer(Modifier.width(8.dp))
                    Text(
                        text = completionToast.orEmpty(),
                        color = GrokTextPrimary,
                        fontSize = 12.sp,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis,
                        modifier = Modifier.weight(1f)
                    )
                    IconButton(onClick = onDismissToast, modifier = Modifier.size(22.dp)) {
                        Icon(Icons.Default.Close, contentDescription = "关闭", tint = GrokTextSecondary, modifier = Modifier.size(14.dp))
                    }
                }
            }
        }
    }
}

@Composable
fun GrokVoiceLivePanel(
    voiceState: VoiceLiveState,
    onInterrupt: () -> Unit,
    onClose: () -> Unit
) {
    AnimatedVisibility(
        visible = voiceState.isActive,
        enter = expandVertically(spring(dampingRatio = Spring.DampingRatioMediumBouncy)) + fadeIn(),
        exit = shrinkVertically() + fadeOut()
    ) {
        val smoothRmsState = animateFloatAsState(
            targetValue = if (voiceState.isSpeaking) 0.45f else voiceState.rmsLevel,
            animationSpec = spring(
                dampingRatio = Spring.DampingRatioLowBouncy,
                stiffness = Spring.StiffnessMedium
            ),
            label = "rms"
        )
        val infinite = rememberInfiniteTransition(label = "wave")
        val wavePhaseState = infinite.animateFloat(
            initialValue = 0f,
            targetValue = (2 * PI).toFloat(),
            animationSpec = infiniteRepeatable(
                animation = tween(1400, easing = LinearEasing),
                repeatMode = RepeatMode.Restart
            ),
            label = "wave_phase"
        )

        Surface(
            color = GrokSurface,
            shape = RoundedCornerShape(topStart = 24.dp, topEnd = 24.dp),
            modifier = Modifier
                .fillMaxWidth()
                .border(
                    1.dp,
                    Brush.horizontalGradient(
                        listOf(GrokBorder, GrokAccent.copy(alpha = 0.6f), GrokBorder)
                    ),
                    RoundedCornerShape(topStart = 24.dp, topEnd = 24.dp)
                )
        ) {
            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 18.dp, vertical = 14.dp),
                horizontalAlignment = Alignment.CenterHorizontally
            ) {
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.SpaceBetween
                ) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Box(
                            modifier = Modifier
                                .size(8.dp)
                                .clip(CircleShape)
                                .background(if (voiceState.isSpeaking) GrokSuccess else GrokAccent)
                        )
                        Spacer(Modifier.width(8.dp))
                        Text(
                            text = voiceState.statusHint,
                            color = GrokTextSecondary,
                            fontSize = 12.sp
                        )
                    }
                    IconButton(onClick = onClose, modifier = Modifier.size(28.dp)) {
                        Icon(Icons.Default.Close, contentDescription = "退出语音", tint = GrokTextSecondary, modifier = Modifier.size(18.dp))
                    }
                }

                Spacer(Modifier.height(6.dp))

                // 60fps Grok-style reactive symmetric audio waveform
                Canvas(
                    modifier = Modifier
                        .fillMaxWidth()
                        .height(54.dp)
                        .clickable { onInterrupt() }
                ) {
                    val smoothRms = smoothRmsState.value
                    val wavePhase = wavePhaseState.value
                    val barCount = 27
                    val centerIdx = barCount / 2f
                    val gap = size.width / (barCount + 2)
                    val barWidth = (gap * 0.48f).coerceAtLeast(3.dp.toPx())
                    val midY = size.height / 2f
                    val baseAmp = 0.16f + smoothRms * 0.84f

                    for (i in 0 until barCount) {
                        val distFromCenter = kotlin.math.abs(i - centerIdx) / centerIdx
                        val envelope = (1f - distFromCenter * 0.72f).coerceAtLeast(0.18f)
                        val wave = (sin(wavePhase + i * 0.55f) + 1f) / 2f
                        val h = (size.height * 0.86f * envelope * (0.28f + 0.72f * wave) * baseAmp)
                            .coerceAtLeast(5.dp.toPx())
                        val x = gap * (i + 1)
                        val barColor = if (voiceState.isSpeaking) {
                            Color(0xFF5EEAD4)
                        } else {
                            if (distFromCenter < 0.35f) GrokAccent else Color(0xFFE0F2FE).copy(alpha = 0.85f - distFromCenter * 0.45f)
                        }
                        drawRoundRect(
                            color = barColor,
                            topLeft = Offset(x - barWidth / 2f, midY - h / 2f),
                            size = Size(barWidth, h),
                            cornerRadius = CornerRadius(barWidth / 2f, barWidth / 2f)
                        )
                    }
                }

                if (voiceState.partialText.isNotBlank()) {
                    Spacer(Modifier.height(6.dp))
                    Text(
                        text = voiceState.partialText,
                        color = GrokTextPrimary,
                        fontSize = 14.sp,
                        fontWeight = FontWeight.Medium,
                        maxLines = 2,
                        overflow = TextOverflow.Ellipsis
                    )
                }
            }
        }
    }
}
