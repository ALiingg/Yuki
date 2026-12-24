package com.mygrok.app.ui.components

import android.content.Intent
import android.net.Uri
import android.widget.Toast
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.IntrinsicSize
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.CheckCircle
import androidx.compose.material.icons.filled.ContentCopy
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalClipboardManager
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.LinkAnnotation
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.TextLinkStyles
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextDecoration
import androidx.compose.ui.text.withLink
import androidx.compose.ui.text.withStyle
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.mygrok.app.ui.theme.GrokAccent
import com.mygrok.app.ui.theme.GrokBlack
import com.mygrok.app.ui.theme.GrokBorder
import com.mygrok.app.ui.theme.GrokSuccess
import com.mygrok.app.ui.theme.GrokSurfaceElevated
import com.mygrok.app.ui.theme.GrokTextPrimary
import com.mygrok.app.ui.theme.GrokTextSecondary

private sealed interface MdBlock {
    data class SubagentHeader(val title: String) : MdBlock
    data class Heading(val level: Int, val text: String) : MdBlock
    data class Bullet(val text: String) : MdBlock
    data class Numbered(val number: String, val text: String) : MdBlock
    data class Quote(val text: String) : MdBlock
    data class Code(val lang: String, val code: String) : MdBlock
    data class Table(val headers: List<String>, val rows: List<List<String>>) : MdBlock
    data object Divider : MdBlock
    data class Paragraph(val text: String) : MdBlock
}

@Composable
fun MarkdownText(
    markdown: String,
    modifier: Modifier = Modifier,
    serverBaseUrl: String = ""
) {
    val blocks = remember(markdown) { parseMarkdownBlocks(markdown) }
    val clipboard = LocalClipboardManager.current
    val context = LocalContext.current
    val openLink: (String) -> Unit = remember(context, serverBaseUrl) {
        { url -> openUrlSafe(context, url, serverBaseUrl) }
    }

    Column(
        modifier = modifier,
        verticalArrangement = Arrangement.spacedBy(8.dp)
    ) {
        blocks.forEach { block ->
            when (block) {
                is MdBlock.SubagentHeader -> {
                    Surface(
                        color = GrokSuccess.copy(alpha = 0.14f),
                        shape = RoundedCornerShape(10.dp),
                        modifier = Modifier.border(
                            1.dp,
                            GrokSuccess.copy(alpha = 0.35f),
                            RoundedCornerShape(10.dp)
                        )
                    ) {
                        Row(
                            modifier = Modifier.padding(horizontal = 10.dp, vertical = 5.dp),
                            verticalAlignment = Alignment.CenterVertically
                        ) {
                            Icon(
                                Icons.Default.CheckCircle,
                                contentDescription = null,
                                tint = GrokSuccess,
                                modifier = Modifier.size(14.dp)
                            )
                            Spacer(Modifier.width(6.dp))
                            Text(
                                text = "后台子智能体已完成 · ${block.title}",
                                color = GrokSuccess,
                                fontSize = 12.sp,
                                fontWeight = FontWeight.SemiBold
                            )
                        }
                    }
                }

                is MdBlock.Heading -> {
                    val fontSize = when (block.level) {
                        1 -> 19.sp
                        2 -> 17.sp
                        else -> 15.5.sp
                    }
                    InlineMarkdownText(
                        text = block.text,
                        style = TextStyle(
                            color = GrokTextPrimary,
                            fontSize = fontSize,
                            fontWeight = FontWeight.Bold,
                            lineHeight = (fontSize.value + 7f).sp
                        ),
                        onOpenUrl = openLink
                    )
                }

                is MdBlock.Bullet -> {
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        verticalAlignment = Alignment.Top
                    ) {
                        Box(
                            modifier = Modifier
                                .padding(top = 9.dp, end = 9.dp, start = 2.dp)
                                .size(5.dp)
                                .clip(CircleShape)
                                .background(GrokAccent)
                        )
                        InlineMarkdownText(
                            text = block.text,
                            style = TextStyle(
                                color = GrokTextPrimary,
                                fontSize = 15.sp,
                                lineHeight = 23.sp
                            ),
                            modifier = Modifier.weight(1f),
                            onOpenUrl = openLink
                        )
                    }
                }

                is MdBlock.Numbered -> {
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        verticalAlignment = Alignment.Top
                    ) {
                        Text(
                            text = "${block.number}.",
                            color = GrokAccent,
                            fontSize = 14.sp,
                            fontWeight = FontWeight.SemiBold,
                            modifier = Modifier.padding(top = 1.dp, end = 8.dp)
                        )
                        InlineMarkdownText(
                            text = block.text,
                            style = TextStyle(
                                color = GrokTextPrimary,
                                fontSize = 15.sp,
                                lineHeight = 23.sp
                            ),
                            modifier = Modifier.weight(1f),
                            onOpenUrl = openLink
                        )
                    }
                }

                is MdBlock.Quote -> {
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .height(IntrinsicSize.Min)
                            .clip(RoundedCornerShape(8.dp))
                            .background(GrokSurfaceElevated.copy(alpha = 0.7f))
                            .padding(horizontal = 10.dp, vertical = 8.dp)
                    ) {
                        Box(
                            modifier = Modifier
                                .width(3.dp)
                                .fillMaxHeight()
                                .clip(RoundedCornerShape(2.dp))
                                .background(GrokAccent)
                        )
                        Spacer(Modifier.width(10.dp))
                        InlineMarkdownText(
                            text = block.text,
                            style = TextStyle(
                                color = GrokTextSecondary,
                                fontSize = 14.sp,
                                lineHeight = 21.sp
                            ),
                            modifier = Modifier.weight(1f),
                            onOpenUrl = openLink
                        )
                    }
                }

                is MdBlock.Code -> {
                    Surface(
                        color = GrokBlack,
                        shape = RoundedCornerShape(10.dp),
                        modifier = Modifier
                            .fillMaxWidth()
                            .border(1.dp, GrokBorder, RoundedCornerShape(10.dp))
                    ) {
                        Column {
                            Row(
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .background(GrokSurfaceElevated)
                                    .padding(horizontal = 10.dp, vertical = 4.dp),
                                verticalAlignment = Alignment.CenterVertically,
                                horizontalArrangement = Arrangement.SpaceBetween
                            ) {
                                Text(
                                    text = block.lang.ifBlank { "code" },
                                    color = GrokTextSecondary,
                                    fontSize = 11.sp,
                                    fontFamily = FontFamily.Monospace
                                )
                                IconButton(
                                    onClick = {
                                        clipboard.setText(AnnotatedString(block.code))
                                        Toast.makeText(context, "已复制代码", Toast.LENGTH_SHORT).show()
                                    },
                                    modifier = Modifier.size(24.dp)
                                ) {
                                    Icon(
                                        Icons.Default.ContentCopy,
                                        contentDescription = "复制代码",
                                        tint = GrokTextSecondary,
                                        modifier = Modifier.size(13.dp)
                                    )
                                }
                            }
                            Text(
                                text = block.code,
                                color = Color(0xFFE5E7EB),
                                fontFamily = FontFamily.Monospace,
                                fontSize = 12.5.sp,
                                lineHeight = 19.sp,
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .horizontalScroll(rememberScrollState())
                                    .padding(10.dp)
                            )
                        }
                    }
                }

                is MdBlock.Table -> {
                    Surface(
                        color = GrokBlack,
                        shape = RoundedCornerShape(12.dp),
                        modifier = Modifier
                            .fillMaxWidth()
                            .border(1.dp, GrokBorder, RoundedCornerShape(12.dp))
                    ) {
                        Column(
                            modifier = Modifier
                                .fillMaxWidth()
                                .horizontalScroll(rememberScrollState())
                        ) {
                            Row(
                                modifier = Modifier
                                    .background(GrokSurfaceElevated)
                                    .padding(vertical = 8.dp, horizontal = 6.dp)
                            ) {
                                block.headers.forEach { header ->
                                    Box(modifier = Modifier.widthIn(min = 96.dp, max = 220.dp).padding(horizontal = 6.dp)) {
                                        InlineMarkdownText(
                                            text = header,
                                            style = TextStyle(
                                                color = GrokTextPrimary,
                                                fontSize = 13.sp,
                                                fontWeight = FontWeight.Bold,
                                                lineHeight = 18.sp
                                            ),
                                            onOpenUrl = openLink
                                        )
                                    }
                                }
                            }
                            block.rows.forEachIndexed { rIdx, row ->
                                HorizontalDivider(color = GrokBorder)
                                Row(
                                    modifier = Modifier
                                        .background(
                                            if (rIdx % 2 == 1) GrokSurfaceElevated.copy(alpha = 0.35f)
                                            else Color.Transparent
                                        )
                                        .padding(vertical = 7.dp, horizontal = 6.dp)
                                ) {
                                    block.headers.indices.forEach { cIdx ->
                                        val cell = row.getOrElse(cIdx) { "" }
                                        Box(modifier = Modifier.widthIn(min = 96.dp, max = 220.dp).padding(horizontal = 6.dp)) {
                                            InlineMarkdownText(
                                                text = cell,
                                                style = TextStyle(
                                                    color = GrokTextPrimary,
                                                    fontSize = 13.sp,
                                                    lineHeight = 19.sp
                                                ),
                                                onOpenUrl = openLink
                                            )
                                        }
                                    }
                                }
                            }
                        }
                    }
                }

                MdBlock.Divider -> {
                    HorizontalDivider(
                        color = GrokBorder,
                        modifier = Modifier.padding(vertical = 2.dp)
                    )
                }

                is MdBlock.Paragraph -> {
                    InlineMarkdownText(
                        text = block.text,
                        style = TextStyle(
                            color = GrokTextPrimary,
                            fontSize = 15.sp,
                            lineHeight = 23.sp
                        ),
                        onOpenUrl = openLink
                    )
                }
            }
        }
    }
}

@Composable
private fun InlineMarkdownText(
    text: String,
    style: TextStyle,
    modifier: Modifier = Modifier,
    onOpenUrl: (String) -> Unit
) {
    val annotated = remember(text, onOpenUrl) { parseInlineMarkdown(text, onOpenUrl) }
    Text(
        text = annotated,
        style = style,
        modifier = modifier
    )
}

private fun openUrlSafe(context: android.content.Context, rawUrl: String, serverBaseUrl: String) {
    val trimmed = rawUrl.trim()
    if (trimmed.isEmpty()) return
    val resolved = if (trimmed.startsWith("/") && serverBaseUrl.isNotBlank()) {
        serverBaseUrl.trimEnd('/') + trimmed
    } else {
        trimmed
    }
    val opened = runCatching {
        val intent = Intent(Intent.ACTION_VIEW, Uri.parse(resolved))
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        context.startActivity(intent)
        true
    }.getOrDefault(false)
    if (!opened) {
        Toast.makeText(context, "无法打开链接：$resolved", Toast.LENGTH_SHORT).show()
    }
}

private val numberedRegex = Regex("""^(\d+)[.)]\s+(.*)$""")
private val headingRegex = Regex("""^(#{1,6})\s+(.*)$""")
private val subagentHeaderRegex = Regex("""^【后台子智能体已完成\s*[·:：]\s*(.+)】$""")

private fun isMdTableRow(line: String): Boolean {
    val t = line.trim()
    return t.startsWith("|") && t.count { it == '|' } >= 2
}

private fun isMdTableSep(line: String): Boolean {
    val t = line.trim()
    return t.contains("|") && t.contains("-") && t.all { it in "|:- \t" }
}

private fun splitMdTableCells(line: String): List<String> =
    line.trim().removePrefix("|").removeSuffix("|").split("|").map { it.trim() }

private fun parseMarkdownBlocks(raw: String): List<MdBlock> {
    val result = mutableListOf<MdBlock>()
    val lines = raw.replace("\r\n", "\n").split("\n")
    val paragraphBuf = mutableListOf<String>()
    var inCode = false
    var codeLang = ""
    val codeBuf = mutableListOf<String>()

    fun flushParagraph() {
        if (paragraphBuf.isNotEmpty()) {
            result.add(MdBlock.Paragraph(paragraphBuf.joinToString("\n")))
            paragraphBuf.clear()
        }
    }

    var idx = 0
    while (idx < lines.size) {
        val line = lines[idx]
        val trimmed = line.trim()
        if (trimmed.startsWith("```")) {
            flushParagraph()
            if (!inCode) {
                inCode = true
                codeLang = trimmed.removePrefix("```").trim()
                codeBuf.clear()
            } else {
                result.add(MdBlock.Code(codeLang, codeBuf.joinToString("\n")))
                inCode = false
                codeLang = ""
                codeBuf.clear()
            }
            idx++
            continue
        }
        if (inCode) {
            codeBuf.add(line)
            idx++
            continue
        }
        if (trimmed.isEmpty()) {
            flushParagraph()
            idx++
            continue
        }
        if (isMdTableRow(trimmed)) {
            val sepIdx = when {
                idx + 1 < lines.size && isMdTableSep(lines[idx + 1]) -> idx + 1
                idx + 2 < lines.size && lines[idx + 1].trim().isEmpty() && isMdTableSep(lines[idx + 2]) -> idx + 2
                else -> -1
            }
            if (sepIdx != -1) {
                flushParagraph()
                val headers = splitMdTableCells(trimmed)
                val rows = mutableListOf<List<String>>()
                idx = sepIdx + 1
                while (idx < lines.size) {
                    val cur = lines[idx].trim()
                    if (cur.isEmpty()) {
                        if (idx + 1 < lines.size && isMdTableRow(lines[idx + 1])) {
                            idx++
                            continue
                        }
                        break
                    }
                    if (isMdTableRow(cur)) {
                        rows.add(splitMdTableCells(cur))
                        idx++
                    } else {
                        break
                    }
                }
                result.add(MdBlock.Table(headers, rows))
                continue
            }
        }
        val subMatch = subagentHeaderRegex.matchEntire(trimmed)
        if (subMatch != null) {
            flushParagraph()
            result.add(MdBlock.SubagentHeader(subMatch.groupValues[1].trim()))
            idx++
            continue
        }
        if (trimmed == "---" || trimmed == "***" || trimmed == "___") {
            flushParagraph()
            result.add(MdBlock.Divider)
            idx++
            continue
        }
        val hMatch = headingRegex.matchEntire(trimmed)
        if (hMatch != null) {
            flushParagraph()
            result.add(MdBlock.Heading(hMatch.groupValues[1].length, hMatch.groupValues[2].trim()))
            idx++
            continue
        }
        if (trimmed.startsWith("- ") || trimmed.startsWith("* ") || trimmed.startsWith("• ")) {
            flushParagraph()
            result.add(MdBlock.Bullet(trimmed.drop(2).trim()))
            idx++
            continue
        }
        val nMatch = numberedRegex.matchEntire(trimmed)
        if (nMatch != null) {
            flushParagraph()
            result.add(MdBlock.Numbered(nMatch.groupValues[1], nMatch.groupValues[2].trim()))
            idx++
            continue
        }
        if (trimmed.startsWith("> ")) {
            flushParagraph()
            result.add(MdBlock.Quote(trimmed.removePrefix("> ").trim()))
            idx++
            continue
        }
        paragraphBuf.add(trimmed)
        idx++
    }

    if (inCode && codeBuf.isNotEmpty()) {
        result.add(MdBlock.Code(codeLang, codeBuf.joinToString("\n")))
    }
    flushParagraph()
    return result
}

private val inlineTokenRegex = Regex(
    """(\[([^\]]+)\]\(((?:https?://|/)[^\s()]*(?:\([^()\s]*\)[^\s()]*)*)\)|\*\*(.+?)\*\*|`([^`]+?)`|~~([^~]+?)~~|\*([^*\n]+?)\*|(https?://[^\s<>"'，。；：、）】》]+))"""
)

private val mdLinkStyles = TextLinkStyles(
    style = SpanStyle(
        color = GrokAccent,
        textDecoration = TextDecoration.Underline,
        fontWeight = FontWeight.Medium
    )
)

private fun parseInlineMarkdown(text: String, onOpenUrl: (String) -> Unit): AnnotatedString = buildAnnotatedString {
    appendInlineMarkdown(text, 0, onOpenUrl)
}

private fun AnnotatedString.Builder.appendInlineMarkdown(
    text: String,
    depth: Int,
    onOpenUrl: (String) -> Unit
) {
    if (depth >= 4) {
        append(text)
        return
    }
    var cursor = 0
    for (match in inlineTokenRegex.findAll(text)) {
        if (match.range.first > cursor) {
            append(text.substring(cursor, match.range.first))
        }
        val linkLabel = match.groups[2]?.value
        val linkUrl = match.groups[3]?.value
        val bold = match.groups[4]?.value
        val code = match.groups[5]?.value
        val strike = match.groups[6]?.value
        val italic = match.groups[7]?.value
        val bareUrl = match.groups[8]?.value

        when {
            linkLabel != null && linkUrl != null -> {
                withLink(
                    LinkAnnotation.Clickable(
                        tag = "URL",
                        styles = mdLinkStyles,
                        linkInteractionListener = { onOpenUrl(linkUrl) }
                    )
                ) {
                    appendInlineMarkdown(linkLabel, depth + 1, onOpenUrl)
                }
            }
            bold != null -> {
                withStyle(SpanStyle(fontWeight = FontWeight.Bold, color = Color.White)) {
                    appendInlineMarkdown(bold, depth + 1, onOpenUrl)
                }
            }
            code != null -> {
                withStyle(
                    SpanStyle(
                        fontFamily = FontFamily.Monospace,
                        color = Color(0xFFBAE6FD),
                        background = Color(0xFF132036),
                        fontSize = 13.5.sp
                    )
                ) {
                    append(" $code ")
                }
            }
            strike != null -> {
                withStyle(SpanStyle(textDecoration = TextDecoration.LineThrough, color = GrokTextSecondary)) {
                    append(strike)
                }
            }
            italic != null -> {
                withStyle(SpanStyle(fontStyle = FontStyle.Italic, color = Color(0xFFE5E7EB))) {
                    appendInlineMarkdown(italic, depth + 1, onOpenUrl)
                }
            }
            bareUrl != null -> {
                val cleanUrl = bareUrl.trimEnd('.', ',', ';', ':', '!', '?')
                val trailing = bareUrl.substring(cleanUrl.length)
                withLink(
                    LinkAnnotation.Clickable(
                        tag = "URL",
                        styles = mdLinkStyles,
                        linkInteractionListener = { onOpenUrl(cleanUrl) }
                    )
                ) {
                    append(cleanUrl)
                }
                if (trailing.isNotEmpty()) append(trailing)
            }
            else -> append(match.value)
        }
        cursor = match.range.last + 1
    }
    if (cursor < text.length) {
        append(text.substring(cursor))
    }
}
