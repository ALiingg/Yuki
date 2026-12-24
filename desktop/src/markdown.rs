use gpui_kit::component::button::{Button, ButtonVariants};
use gpui_kit::component::text::{TextView, TextViewStyle};
use gpui_kit::component::Sizable;
use gpui_kit::*;

use crate::theme::ArgusPalette;

fn extract_subagent_header(raw: &str) -> (Option<String>, &str) {
    let trimmed = raw.trim_start();
    if let Some(rest_after_open) = trimmed.strip_prefix("[后台子智能体已完成") {
        if let Some(close_idx) = rest_after_open.find(']') {
            let title_part = rest_after_open[..close_idx]
                .trim_start_matches(|c| c == '·' || c == ' ' || c == '：' || c == ':')
                .trim();
            let body = rest_after_open[close_idx + 1..].trim_start();
            if !title_part.is_empty() {
                return (Some(title_part.to_string()), body);
            }
        }
    }
    (None, raw)
}

fn build_markdown_style(p: &ArgusPalette) -> TextViewStyle {
    let mut style = TextViewStyle::default()
        .paragraph_gap(rems(0.55))
        .inline_code(HighlightStyle {
            color: Some(Hsla::from(p.accent)),
            background_color: Some(p.accent_soft),
            ..Default::default()
        });
    style.heading_base_font_size = px(13.5);
    style.is_dark = p.is_dark;
    style
}

/// Renders Markdown using gpui-kit's native `TextView::markdown` with full mouse-drag text
/// selection, Ctrl+C copy, clickable links, GFM tables, and per-code-block copy buttons.
pub fn render_markdown(p: &ArgusPalette, msg_idx: usize, raw: &str) -> impl IntoElement {
    let (subagent_title, body) = extract_subagent_header(raw);
    let body_owned = body.to_string();
    let tv_style = build_markdown_style(p);

    let tv = TextView::markdown(("md-tv", msg_idx), body_owned)
        .selectable(true)
        .style(tv_style)
        .text_size(px(13.5))
        .line_height(px(22.))
        .text_color(p.ink)
        .on_link_click(|url, _, _, _| {
            open_url(url.as_ref());
        })
        .code_block_actions(move |block, _, _| {
            let code_copy = block.code().to_string();
            Button::new(("md-cb-copy", block.code().len()))
                .ghost()
                .xsmall()
                .label("复制")
                .on_click(move |_, _, cx| {
                    cx.write_to_clipboard(ClipboardItem::new_string(code_copy.clone()));
                })
        });

    let mut container = div().w_full().flex_shrink_0().flex().flex_col().gap_2();
    if let Some(title) = subagent_title {
        container = container.child(
            div().flex().items_center().child(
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
            ),
        );
    }
    if !body.is_empty() {
        container = container.child(tv);
    }
    container
}

/// Renders verbatim plain text (e.g. user sent bubbles) with full mouse-drag selection + Ctrl+C,
/// without interpreting user punctuation as Markdown syntax.
pub fn render_selectable_plain(
    p: &ArgusPalette,
    id: impl Into<ElementId>,
    text: &str,
) -> impl IntoElement {
    let mut escaped = String::with_capacity(text.len() + 16);
    for ch in text.chars() {
        match ch {
            '&' => escaped.push_str("&amp;"),
            '<' => escaped.push_str("&lt;"),
            '>' => escaped.push_str("&gt;"),
            '\n' => escaped.push_str("<br/>"),
            _ => escaped.push(ch),
        }
    }
    let mut style = TextViewStyle::default().paragraph_gap(rems(0.25));
    style.is_dark = p.is_dark;
    TextView::html(id, escaped)
        .selectable(true)
        .style(style)
        .text_size(px(13.5))
        .line_height(px(21.))
        .text_color(p.ink)
}

fn open_url(url: &str) {
    let trimmed = url.trim();
    if !(trimmed.starts_with("http://") || trimmed.starts_with("https://")) {
        return;
    }
    #[cfg(windows)]
    {
        let _ = std::process::Command::new("cmd")
            .args(["/C", "start", "", trimmed])
            .spawn();
    }
    #[cfg(not(windows))]
    {
        let _ = std::process::Command::new("xdg-open").arg(trimmed).spawn();
    }
}
