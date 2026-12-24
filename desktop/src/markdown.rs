use std::collections::hash_map::DefaultHasher;
use std::hash::{Hash, Hasher};
use std::sync::atomic::{AtomicUsize, Ordering};

use gpui_kit::component::button::{Button, ButtonVariants};
use gpui_kit::component::text::{TextView, TextViewStyle};
use gpui_kit::component::Sizable;
use gpui_kit::*;

use crate::theme::ArgusPalette;

pub fn extract_subagent_header(raw: &str) -> (Option<String>, &str) {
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

fn hash_str(s: &str) -> u64 {
    let mut h = DefaultHasher::new();
    s.hash(&mut h);
    h.finish()
}

pub fn escape_plain_to_html(text: &str) -> SharedString {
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
    SharedString::from(escaped)
}

/// Renders Markdown using gpui-kit's native `TextView::markdown` with stable message-ID keys,
/// pointer-cached `SharedString` bodies (O(1) GPUI fast-path), safe ShellExecuteW links
/// (including relative `/api/...` URLs), and collision-free per-code-block copy buttons.
pub fn render_markdown(
    p: &ArgusPalette,
    stable_id: &str,
    subagent_title: Option<String>,
    body: SharedString,
    server_base: &str,
) -> impl IntoElement {
    let tv_style = build_markdown_style(p);
    let base_owned = server_base.trim_end_matches('/').to_string();
    let msg_hash = hash_str(stable_id);
    let cb_counter = AtomicUsize::new(0);

    let tv = TextView::markdown(SharedString::from(format!("md-{stable_id}")), body.clone())
        .selectable(true)
        .style(tv_style)
        .text_size(px(13.5))
        .line_height(px(22.))
        .text_color(p.ink)
        .on_link_click(move |url, _, _, _| {
            open_url(url.as_ref(), &base_owned);
        })
        .code_block_actions(move |block, _, _| {
            let idx = cb_counter.fetch_add(1, Ordering::Relaxed);
            let code_copy = block.code().to_string();
            let btn_id = (msg_hash.wrapping_mul(31).wrapping_add(idx as u64)) as usize;
            Button::new(("md-cb-copy", btn_id))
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
/// accepting a cached escaped HTML `SharedString` so unchanged bubbles hit GPUI's O(1) fast-path.
pub fn render_selectable_plain(
    p: &ArgusPalette,
    id: impl Into<ElementId>,
    escaped_html: SharedString,
) -> impl IntoElement {
    let mut style = TextViewStyle::default().paragraph_gap(rems(0.25));
    style.is_dark = p.is_dark;
    TextView::html(id, escaped_html)
        .selectable(true)
        .style(style)
        .text_size(px(13.5))
        .line_height(px(21.))
        .text_color(p.ink)
}

pub fn open_url(url: &str, server_base: &str) {
    let trimmed = url.trim();
    if trimmed.is_empty() {
        return;
    }
    let resolved = if trimmed.starts_with("http://") || trimmed.starts_with("https://") {
        trimmed.to_string()
    } else if trimmed.starts_with('/') && !server_base.is_empty() {
        format!("{}{}", server_base.trim_end_matches('/'), trimmed)
    } else if trimmed.starts_with("uploads/") && !server_base.is_empty() {
        format!("{}/api/{}", server_base.trim_end_matches('/'), trimmed)
    } else {
        return;
    };
    crate::platform::open_url_native(&resolved);
}
