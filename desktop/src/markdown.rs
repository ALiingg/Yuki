use std::cell::RefCell;
use std::collections::HashMap;
use std::hash::{DefaultHasher, Hash, Hasher};
use std::ops::Range;
use std::rc::Rc;

use gpui_kit::component::button::{Button, ButtonVariants};
use gpui_kit::component::Sizable;
use gpui_kit::*;

use crate::theme::ArgusPalette;

#[derive(Debug)]
enum MdBlock {
    SubagentHeader(String),
    Heading(usize, String),
    Bullet(String),
    Numbered(String, String),
    Quote(String),
    Divider,
    Code { lang: String, code: String },
    Table { headers: Vec<String>, rows: Vec<Vec<String>> },
    Paragraph(String),
}

thread_local! {
    static MD_BLOCK_CACHE: RefCell<HashMap<(usize, u64), Rc<Vec<MdBlock>>>> =
        RefCell::new(HashMap::new());
}

fn parse_blocks_cached(raw: &str) -> Rc<Vec<MdBlock>> {
    let mut h = DefaultHasher::new();
    raw.hash(&mut h);
    let key = (raw.len(), h.finish());
    MD_BLOCK_CACHE.with(|cell| {
        let mut map = cell.borrow_mut();
        if let Some(hit) = map.get(&key) {
            return hit.clone();
        }
        if map.len() > 256 {
            map.clear();
        }
        let parsed = Rc::new(parse_blocks(raw));
        map.insert(key, parsed.clone());
        parsed
    })
}

pub fn render_markdown(p: &ArgusPalette, msg_idx: usize, raw: &str) -> impl IntoElement {
    let blocks = parse_blocks_cached(raw);
    let mut els: Vec<AnyElement> = Vec::with_capacity(blocks.len());

    for (bi, block) in blocks.iter().enumerate() {
        let uid = msg_idx * 1000 + bi;
        match block {
            MdBlock::SubagentHeader(title) => {
                els.push(
                    div()
                        .flex()
                        .items_center()
                        .child(
                            div()
                                .px_2p5()
                                .py_1()
                                .rounded(px(99.))
                                .bg(p.success_soft)
                                .border_1()
                                .border_color(Hsla::from(p.success))
                                .text_size(px(12.))
                                .font_weight(FontWeight::SEMIBOLD)
                                .text_color(p.success)
                                .child(format!("✓ 后台子智能体已完成 · {title}")),
                        )
                        .into_any_element(),
                );
            }
            MdBlock::Heading(level, text) => {
                let sz = match level {
                    1 => 18.5,
                    2 => 16.5,
                    _ => 15.0,
                };
                els.push(
                    div()
                        .pt_1()
                        .text_size(px(sz))
                        .font_weight(FontWeight::BOLD)
                        .text_color(p.ink)
                        .child(render_inline(p, uid, text))
                        .into_any_element(),
                );
            }
            MdBlock::Bullet(text) => {
                els.push(
                    div()
                        .w_full()
                        .flex()
                        .items_start()
                        .gap_2()
                        .child(
                            div()
                                .mt(px(8.))
                                .size(px(5.))
                                .rounded_full()
                                .bg(p.accent)
                                .flex_shrink_0(),
                        )
                        .child(
                            div()
                                .flex_1()
                                .min_w_0()
                                .text_size(px(13.5))
                                .line_height(px(22.))
                                .text_color(p.ink)
                                .child(render_inline(p, uid, text)),
                        )
                        .into_any_element(),
                );
            }
            MdBlock::Numbered(num, text) => {
                els.push(
                    div()
                        .w_full()
                        .flex()
                        .items_start()
                        .gap_2()
                        .child(
                            div()
                                .text_size(px(13.5))
                                .font_weight(FontWeight::SEMIBOLD)
                                .text_color(p.accent)
                                .flex_shrink_0()
                                .child(format!("{num}.")),
                        )
                        .child(
                            div()
                                .flex_1()
                                .min_w_0()
                                .text_size(px(13.5))
                                .line_height(px(22.))
                                .text_color(p.ink)
                                .child(render_inline(p, uid, text)),
                        )
                        .into_any_element(),
                );
            }
            MdBlock::Quote(text) => {
                els.push(
                    div()
                        .w_full()
                        .rounded(px(6.))
                        .bg(p.layer)
                        .border_l_3()
                        .border_color(Hsla::from(p.accent))
                        .px_3()
                        .py_2()
                        .text_size(px(13.))
                        .line_height(px(20.))
                        .text_color(p.ink_2)
                        .child(render_inline(p, uid, text))
                        .into_any_element(),
                );
            }
            MdBlock::Divider => {
                els.push(
                    div()
                        .w_full()
                        .h(px(1.))
                        .my_1()
                        .bg(p.border)
                        .into_any_element(),
                );
            }
            MdBlock::Code { lang, code } => {
                let code_copy = code.clone();
                let lang_lbl = if lang.is_empty() {
                    "code".to_string()
                } else {
                    lang.clone()
                };
                els.push(
                    div()
                        .w_full()
                        .rounded(px(8.))
                        .bg(p.code_bg)
                        .border_1()
                        .border_color(p.border_strong)
                        .overflow_hidden()
                        .flex()
                        .flex_col()
                        .child(
                            div()
                                .px_3()
                                .py_1()
                                .bg(hsla(0., 0., 1., 0.05))
                                .border_b_1()
                                .border_color(hsla(0., 0., 1., 0.08))
                                .flex()
                                .items_center()
                                .justify_between()
                                .child(
                                    div()
                                        .font_family("Cascadia Mono")
                                        .text_size(px(11.))
                                        .text_color(rgb(0x9ca3af))
                                        .child(lang_lbl),
                                )
                                .child(
                                    Button::new(("md-copy-code", uid))
                                        .ghost()
                                        .xsmall()
                                        .label("复制")
                                        .on_click(move |_, _, cx| {
                                            cx.write_to_clipboard(ClipboardItem::new_string(
                                                code_copy.clone(),
                                            ));
                                        }),
                                ),
                        )
                        .child(
                            div()
                                .p_3()
                                .font_family("Cascadia Mono")
                                .text_size(px(12.5))
                                .line_height(px(19.))
                                .text_color(rgb(0xe5e7ef))
                                .child(code.clone()),
                        )
                        .into_any_element(),
                );
            }
            MdBlock::Table { headers, rows } => {
                els.push(render_table(p, uid, headers, rows).into_any_element());
            }
            MdBlock::Paragraph(text) => {
                els.push(
                    div()
                        .w_full()
                        .text_size(px(13.5))
                        .line_height(px(22.))
                        .text_color(p.ink)
                        .child(render_inline(p, uid, text))
                        .into_any_element(),
                );
            }
        }
    }

    div().w_full().flex_shrink_0().flex().flex_col().gap_2p5().children(els)
}

fn render_table(
    p: &ArgusPalette,
    uid: usize,
    headers: &[String],
    rows: &[Vec<String>],
) -> impl IntoElement {
    let col_count = headers.len().max(1);
    let col_weight = |ci: usize| -> f32 {
        let h = headers.get(ci).map(|s| s.as_str()).unwrap_or("");
        if h.contains("排名") || h == "#" || h == "序号" {
            0.55
        } else if h.contains("项目") || h.contains("名称") || h.contains("说明") || h.contains("描述")
        {
            2.1
        } else {
            1.15
        }
    };

    let header_row = div()
        .w_full()
        .bg(p.layer_strong)
        .border_b_1()
        .border_color(p.border_strong)
        .flex()
        .items_center()
        .children((0..col_count).map(|ci| {
            let h = headers.get(ci).cloned().unwrap_or_default();
            div()
                .flex_grow(col_weight(ci))
                .flex_basis(px(0.))
                .min_w_0()
                .px_3()
                .py_2()
                .text_size(px(12.5))
                .font_weight(FontWeight::SEMIBOLD)
                .text_color(p.ink)
                .child(render_inline(p, uid * 100 + ci, &h))
        }));

    let body_rows = rows.iter().enumerate().map(|(ri, row)| {
        let zebra = if ri % 2 == 1 {
            p.layer
        } else {
            Hsla::transparent_black()
        };
        div()
            .w_full()
            .bg(zebra)
            .border_t_1()
            .border_color(p.border)
            .flex()
            .items_center()
            .children((0..col_count).map(|ci| {
                let cell = row.get(ci).cloned().unwrap_or_default();
                div()
                    .flex_grow(col_weight(ci))
                    .flex_basis(px(0.))
                    .min_w_0()
                    .px_3()
                    .py_2()
                    .text_size(px(12.5))
                    .line_height(px(19.))
                    .text_color(p.ink)
                    .child(render_inline(p, uid * 1000 + (ri + 1) * 32 + ci, &cell))
            }))
    });

    div()
        .w_full()
        .my_1()
        .rounded(px(8.))
        .bg(p.card_bg)
        .border_1()
        .border_color(p.border_strong)
        .overflow_hidden()
        .flex()
        .flex_col()
        .child(header_row)
        .children(body_rows)
}

fn find_balanced_paren_end(s: &str) -> Option<usize> {
    let mut depth = 0usize;
    for (idx, ch) in s.char_indices() {
        match ch {
            '(' => depth += 1,
            ')' => {
                if depth == 0 {
                    return Some(idx);
                }
                depth -= 1;
            }
            '\n' | ' ' | '\t' => return None,
            _ => {}
        }
    }
    None
}

fn parse_inline_into(
    p: &ArgusPalette,
    input: &str,
    bold: bool,
    italic: bool,
    depth: u8,
    plain: &mut String,
    highlights: &mut Vec<(Range<usize>, HighlightStyle)>,
    link_ranges: &mut Vec<Range<usize>>,
    link_urls: &mut Vec<String>,
) {
    let bytes = input.as_bytes();
    let mut i = 0;
    let mut run_start = plain.len();

    let flush_plain_run = |run_start: &mut usize,
                           plain: &String,
                           highlights: &mut Vec<(Range<usize>, HighlightStyle)>| {
        let end = plain.len();
        if end > *run_start && (bold || italic) {
            highlights.push((
                *run_start..end,
                HighlightStyle {
                    font_weight: if bold { Some(FontWeight::BOLD) } else { None },
                    font_style: if italic { Some(FontStyle::Italic) } else { None },
                    ..Default::default()
                },
            ));
        }
        *run_start = end;
    };

    while i < bytes.len() {
        // 1. Markdown Link: [label](url) (also supports nested **[label](url)** and [**label**](url))
        if bytes[i] == b'[' {
            if let Some(close_br) = input[i + 1..].find(']') {
                let br_end = i + 1 + close_br;
                if bytes.get(br_end + 1) == Some(&b'(') {
                    if let Some(close_pa) = find_balanced_paren_end(&input[br_end + 2..]) {
                        let pa_end = br_end + 2 + close_pa;
                        let raw_label = &input[i + 1..br_end];
                        let url = input[br_end + 2..pa_end].trim();
                        if !raw_label.is_empty()
                            && !raw_label.contains('\n')
                            && (url.starts_with("http://") || url.starts_with("https://"))
                        {
                            flush_plain_run(&mut run_start, plain, highlights);
                            let mut label_bold = bold;
                            let mut label_italic = italic;
                            let mut clean_label = raw_label;
                            if clean_label.len() > 4
                                && clean_label.starts_with("**")
                                && clean_label.ends_with("**")
                            {
                                label_bold = true;
                                clean_label = &clean_label[2..clean_label.len() - 2];
                            } else if clean_label.len() > 2
                                && clean_label.starts_with('*')
                                && clean_label.ends_with('*')
                            {
                                label_italic = true;
                                clean_label = &clean_label[1..clean_label.len() - 1];
                            }
                            let start = plain.len();
                            plain.push_str(clean_label);
                            let end = plain.len();
                            highlights.push((
                                start..end,
                                HighlightStyle {
                                    color: Some(Hsla::from(p.accent)),
                                    font_weight: Some(if label_bold {
                                        FontWeight::BOLD
                                    } else {
                                        FontWeight::MEDIUM
                                    }),
                                    font_style: if label_italic {
                                        Some(FontStyle::Italic)
                                    } else {
                                        None
                                    },
                                    underline: Some(UnderlineStyle {
                                        thickness: px(1.),
                                        color: Some(Hsla::from(p.accent)),
                                        wavy: false,
                                    }),
                                    ..Default::default()
                                },
                            ));
                            link_ranges.push(start..end);
                            link_urls.push(url.to_string());
                            i = pa_end + 1;
                            run_start = plain.len();
                            continue;
                        }
                    }
                }
            }
        }

        // 2. Bold: **text** (recursively parses links & inline code inside!)
        if depth < 4 && input[i..].starts_with("**") {
            if let Some(rel_end) = input[i + 2..].find("**") {
                let content = &input[i + 2..i + 2 + rel_end];
                if !content.is_empty() && !content.contains('\n') {
                    flush_plain_run(&mut run_start, plain, highlights);
                    parse_inline_into(
                        p,
                        content,
                        true,
                        italic,
                        depth + 1,
                        plain,
                        highlights,
                        link_ranges,
                        link_urls,
                    );
                    i = i + 2 + rel_end + 2;
                    run_start = plain.len();
                    continue;
                }
            }
        }

        // 3. Inline code: `code`
        if bytes[i] == b'`' {
            if let Some(rel_end) = input[i + 1..].find('`') {
                let code = &input[i + 1..i + 1 + rel_end];
                if !code.is_empty() && !code.contains('\n') {
                    flush_plain_run(&mut run_start, plain, highlights);
                    let start = plain.len();
                    plain.push(' ');
                    plain.push_str(code);
                    plain.push(' ');
                    let end = plain.len();
                    highlights.push((
                        start..end,
                        HighlightStyle {
                            color: Some(Hsla::from(p.accent)),
                            background_color: Some(p.accent_soft),
                            font_weight: if bold { Some(FontWeight::BOLD) } else { None },
                            ..Default::default()
                        },
                    ));
                    i = i + 1 + rel_end + 1;
                    run_start = plain.len();
                    continue;
                }
            }
        }

        // 4. Strikethrough: ~~text~~
        if input[i..].starts_with("~~") {
            if let Some(rel_end) = input[i + 2..].find("~~") {
                let content = &input[i + 2..i + 2 + rel_end];
                if !content.is_empty() && !content.contains('\n') {
                    flush_plain_run(&mut run_start, plain, highlights);
                    let start = plain.len();
                    plain.push_str(content);
                    let end = plain.len();
                    highlights.push((
                        start..end,
                        HighlightStyle {
                            color: Some(Hsla::from(p.ink_3)),
                            strikethrough: Some(StrikethroughStyle {
                                thickness: px(1.),
                                color: Some(Hsla::from(p.ink_3)),
                            }),
                            ..Default::default()
                        },
                    ));
                    i = i + 2 + rel_end + 2;
                    run_start = plain.len();
                    continue;
                }
            }
        }

        // 5. Italic: *text* (single asterisk, not **)
        if depth < 4
            && bytes[i] == b'*'
            && !input[i..].starts_with("**")
            && bytes.get(i + 1).map(|&b| b != b' ' && b != b'\t').unwrap_or(false)
        {
            if let Some(rel_end) = input[i + 1..].find('*') {
                let content = &input[i + 1..i + 1 + rel_end];
                if !content.is_empty() && !content.contains('\n') && !content.ends_with(' ') {
                    flush_plain_run(&mut run_start, plain, highlights);
                    parse_inline_into(
                        p,
                        content,
                        bold,
                        true,
                        depth + 1,
                        plain,
                        highlights,
                        link_ranges,
                        link_urls,
                    );
                    i = i + 1 + rel_end + 1;
                    run_start = plain.len();
                    continue;
                }
            }
        }

        // 6. Bare http(s):// URL
        if input[i..].starts_with("https://") || input[i..].starts_with("http://") {
            let rest = &input[i..];
            let end_rel = rest
                .char_indices()
                .find(|(_, c)| {
                    c.is_whitespace()
                        || matches!(
                            c,
                            '<' | '>' | '"' | '\'' | '，' | '。' | '；' | '：' | '、' | '）' | '】' | '》'
                        )
                })
                .map(|(idx, _)| idx)
                .unwrap_or(rest.len());
            let mut url = &rest[..end_rel];
            while let Some(last) = url.chars().last() {
                if matches!(last, '.' | ',' | ';' | ':' | '!' | '?') {
                    url = &url[..url.len() - last.len_utf8()];
                } else {
                    break;
                }
            }
            if url.len() > 10 {
                flush_plain_run(&mut run_start, plain, highlights);
                let start = plain.len();
                plain.push_str(url);
                let end = plain.len();
                highlights.push((
                    start..end,
                    HighlightStyle {
                        color: Some(Hsla::from(p.accent)),
                        font_weight: Some(if bold {
                            FontWeight::BOLD
                        } else {
                            FontWeight::MEDIUM
                        }),
                        underline: Some(UnderlineStyle {
                            thickness: px(1.),
                            color: Some(Hsla::from(p.accent)),
                            wavy: false,
                        }),
                        ..Default::default()
                    },
                ));
                link_ranges.push(start..end);
                link_urls.push(url.to_string());
                i += url.len();
                run_start = plain.len();
                continue;
            }
        }

        // Default: advance one UTF-8 char
        let ch = input[i..].chars().next().unwrap();
        plain.push(ch);
        i += ch.len_utf8();
    }

    flush_plain_run(&mut run_start, plain, highlights);
}

fn render_inline(p: &ArgusPalette, uid: usize, input: &str) -> AnyElement {
    let mut plain = String::with_capacity(input.len());
    let mut highlights: Vec<(Range<usize>, HighlightStyle)> = Vec::new();
    let mut link_ranges: Vec<Range<usize>> = Vec::new();
    let mut link_urls: Vec<String> = Vec::new();

    parse_inline_into(
        p,
        input,
        false,
        false,
        0,
        &mut plain,
        &mut highlights,
        &mut link_ranges,
        &mut link_urls,
    );

    let styled = StyledText::new(plain).with_highlights(highlights);
    if link_ranges.is_empty() {
        styled.into_any_element()
    } else {
        InteractiveText::new(("md-link", uid), styled)
            .on_click(link_ranges, move |range_idx, _, _| {
                if let Some(url) = link_urls.get(range_idx) {
                    open_url(url);
                }
            })
            .into_any_element()
    }
}

fn open_url(url: &str) {
    #[cfg(windows)]
    {
        let _ = std::process::Command::new("cmd")
            .args(["/C", "start", "", url])
            .spawn();
    }
    #[cfg(not(windows))]
    {
        let _ = std::process::Command::new("xdg-open").arg(url).spawn();
    }
}

fn split_table_cells(line: &str) -> Vec<String> {
    let trimmed = line.trim().trim_start_matches('|').trim_end_matches('|');
    trimmed
        .split('|')
        .map(|s| s.trim().to_string())
        .collect()
}

fn is_table_separator(line: &str) -> bool {
    let t = line.trim();
    if !t.contains('|') || !t.contains('-') {
        return false;
    }
    t.chars()
        .all(|c| matches!(c, '|' | '-' | ':' | ' ' | '\t'))
}

fn is_table_row(line: &str) -> bool {
    let t = line.trim();
    t.starts_with('|') && t.matches('|').count() >= 2
}

fn parse_blocks(raw: &str) -> Vec<MdBlock> {
    let mut blocks = Vec::new();
    let normalized = raw.replace("\r\n", "\n");
    let lines: Vec<&str> = normalized.lines().collect();
    let mut i = 0;

    while i < lines.len() {
        let trimmed = lines[i].trim();

        // Fenced code block
        if let Some(rest) = trimmed.strip_prefix("```") {
            let lang = rest.trim().to_string();
            let mut code_lines = Vec::new();
            i += 1;
            while i < lines.len() && !lines[i].trim().starts_with("```") {
                code_lines.push(lines[i].to_string());
                i += 1;
            }
            if i < lines.len() {
                i += 1;
            }
            blocks.push(MdBlock::Code {
                lang,
                code: code_lines.join("\n"),
            });
            continue;
        }

        if trimmed.is_empty() {
            i += 1;
            continue;
        }

        // GFM Table: header row + separator row (allow optional blank line before separator if model emitted one)
        if is_table_row(trimmed) {
            let sep_idx = if i + 1 < lines.len() && is_table_separator(lines[i + 1]) {
                Some(i + 1)
            } else if i + 2 < lines.len()
                && lines[i + 1].trim().is_empty()
                && is_table_separator(lines[i + 2])
            {
                Some(i + 2)
            } else {
                None
            };

            if let Some(sidx) = sep_idx {
                let headers = split_table_cells(trimmed);
                let mut rows = Vec::new();
                i = sidx + 1;
                while i < lines.len() {
                    let cur = lines[i].trim();
                    if cur.is_empty() {
                        // Look ahead one line in case model double-spaced table rows
                        if i + 1 < lines.len() && is_table_row(lines[i + 1]) {
                            i += 1;
                            continue;
                        }
                        break;
                    }
                    if is_table_row(cur) {
                        rows.push(split_table_cells(cur));
                        i += 1;
                    } else {
                        break;
                    }
                }
                blocks.push(MdBlock::Table { headers, rows });
                continue;
            }
        }

        // Subagent header
        if trimmed.starts_with("【后台子智能体已完成") && trimmed.ends_with('】') {
            let inner = trimmed
                .trim_start_matches("【后台子智能体已完成")
                .trim_end_matches('】')
                .trim_start_matches(&[' ', '·', ':', '：'][..])
                .trim()
                .to_string();
            blocks.push(MdBlock::SubagentHeader(inner));
            i += 1;
            continue;
        }

        if trimmed == "---" || trimmed == "***" || trimmed == "___" {
            blocks.push(MdBlock::Divider);
            i += 1;
            continue;
        }

        if let Some(h) = trimmed.strip_prefix("### ") {
            blocks.push(MdBlock::Heading(3, h.trim().to_string()));
            i += 1;
            continue;
        }
        if let Some(h) = trimmed.strip_prefix("## ") {
            blocks.push(MdBlock::Heading(2, h.trim().to_string()));
            i += 1;
            continue;
        }
        if let Some(h) = trimmed.strip_prefix("# ") {
            blocks.push(MdBlock::Heading(1, h.trim().to_string()));
            i += 1;
            continue;
        }

        if let Some(item) = trimmed
            .strip_prefix("- ")
            .or_else(|| trimmed.strip_prefix("* "))
            .or_else(|| trimmed.strip_prefix("• "))
        {
            blocks.push(MdBlock::Bullet(item.trim().to_string()));
            i += 1;
            continue;
        }

        // Numbered list: "1. text"
        if let Some(dot) = trimmed.find(". ") {
            let prefix = &trimmed[..dot];
            if !prefix.is_empty() && prefix.chars().all(|c| c.is_ascii_digit()) {
                blocks.push(MdBlock::Numbered(
                    prefix.to_string(),
                    trimmed[dot + 2..].trim().to_string(),
                ));
                i += 1;
                continue;
            }
        }

        if let Some(q) = trimmed.strip_prefix("> ") {
            blocks.push(MdBlock::Quote(q.trim().to_string()));
            i += 1;
            continue;
        }

        blocks.push(MdBlock::Paragraph(trimmed.to_string()));
        i += 1;
    }

    blocks
}
