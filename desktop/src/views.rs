use std::time::Duration;

use gpui_kit::component::button::{Button, ButtonVariants};
use gpui_kit::component::input::{Input, Textarea};
use gpui_kit::component::{Icon, IconName, Sizable};
use gpui_kit::prelude::FluentBuilder;
use gpui_kit::*;

use crate::api::{AwaitingTaskItem, ConversationItem, SubagentTaskItem};
use crate::app::{NavPage, SidePanelTarget, YukiDesktopApp};
use crate::icons::{
    BOT_ICON_SPECS, bot_vector_badge, bot_vector_badge_animated, bot_vector_icon, icon_color,
    resolve_icon_key,
};
use crate::markdown::{render_markdown, render_selectable_plain};
use crate::motion::{
    IconMotionKind, animate_f32, breathing_dot, ease_enter, ease_move, ease_out,
    progress_sweep_bar, snowflake_emblem,
};
use crate::platform::hide_to_tray;
use crate::theme::ArgusPalette;
use crate::updater::{CURRENT_VERSION, REPO_URL, UpdateStatus};

const CAPTION_BTN_W: f32 = 46.0;
const CAPTION_BTN_H: f32 = 32.0;

impl Render for YukiDesktopApp {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        // Track live rendered frame rate for display in Settings
        self.fps_frame_count = self.fps_frame_count.saturating_add(1);
        let fps_elapsed = self.fps_window_start.elapsed();
        if fps_elapsed >= Duration::from_millis(500) {
            let secs = fps_elapsed.as_secs_f32().max(0.001);
            self.measured_fps = ((self.fps_frame_count as f32 / secs).round() as u32).min(999);
            self.fps_frame_count = 0;
            self.fps_window_start = std::time::Instant::now();
        }
        if self.pending_scroll_bottom_frames > 0 {
            self.pending_scroll_bottom_frames -= 1;
            self.smooth_scroll_rem = 0.0;
            self.chat_scroll.scroll_to_bottom();
            let scroll = self.chat_scroll.clone();
            let entity = cx.entity().downgrade();
            window.on_next_frame(move |_, cx| {
                let _ = entity.update(cx, |app, cx| {
                    // Only snap if user didn't start scrolling up on the same frame!
                    if app.pending_scroll_bottom_frames > 0 {
                        scroll.scroll_to_bottom();
                        cx.notify();
                    }
                });
            });
        } else if self.smooth_scroll_rem.abs() >= 0.4 && self.active_page == NavPage::Chat {
            let dt = self
                .smooth_scroll_last
                .elapsed()
                .as_secs_f32()
                .clamp(0.001, 0.05);
            self.smooth_scroll_last = std::time::Instant::now();
            let alpha = 1.0 - (-dt * 15.0_f32).exp();
            let step = if self.smooth_scroll_rem.abs() < 1.0 {
                self.smooth_scroll_rem
            } else {
                self.smooth_scroll_rem * alpha
            };
            self.smooth_scroll_rem -= step;

            let cur_y: f32 = self.chat_scroll.offset().y.into();
            let max_y: f32 = self.chat_scroll.max_offset().y.into();
            let clamp_min = -max_y.max(0.0);
            let next_y = (cur_y + step).clamp(clamp_min, 0.0);
            if (next_y >= -0.1 && self.smooth_scroll_rem > 0.0)
                || (next_y <= clamp_min + 0.1 && self.smooth_scroll_rem < 0.0)
            {
                self.smooth_scroll_rem = 0.0;
            }
            self.chat_scroll.set_offset(point(px(0.), px(next_y)));
            if self.smooth_scroll_rem.abs() >= 0.4 {
                let entity = cx.entity().downgrade();
                window.on_next_frame(move |_, cx| {
                    let _ = entity.update(cx, |_, cx| cx.notify());
                });
            }
        }
        let p = self.palette();
        let running_tasks = self
            .tasks
            .iter()
            .filter(|t| t.status == "running")
            .count();

        let page_body = match self.active_page {
            NavPage::Chat => self.render_chat_page(&p, window, cx).into_any_element(),
            NavPage::Workspace => self.render_workspace_page(&p, window, cx).into_any_element(),
            NavPage::Memories => self.render_memories_page(&p, cx).into_any_element(),
            NavPage::Subagents => self.render_subagents_page(&p, cx).into_any_element(),
            NavPage::Settings => self.render_settings_page(&p, window, cx).into_any_element(),
        };

        let animated_page = div()
            .size_full()
            .child(page_body)
            .with_animation(
                ElementId::NamedInteger("yuki-page-enter".into(), self.page_seq),
                Animation::new(Duration::from_millis(190)).with_easing(ease_enter),
                |el, delta| {
                    let lift = 9.0 * (1.0 - delta);
                    el.mt(px(lift)).opacity(0.32 + 0.68 * delta)
                },
            );

        div()
            .id("yuki-desktop-root")
            .size_full()
            .relative()
            .flex()
            .flex_col()
            .bg(p.window_bg)
            .text_color(p.ink)
            .font_family("Segoe UI Variable Text")
            .text_size(px(13.))
            .track_focus(&self.root_focus)
            .on_drop(cx.listener(|this, paths: &ExternalPaths, _, cx| {
                if this.active_page == NavPage::Chat {
                    for pb in paths.paths() {
                        if pb.is_file() {
                            if let Some(s) = pb.to_str() {
                                this.attach_local_file_path(s.to_string(), cx);
                            }
                        }
                    }
                }
            }))
            .child(self.render_title_bar(&p, running_tasks, window, cx))
            .when_some(self.render_update_banner(&p, cx), |el, b| el.child(b))
            .child(
                div()
                    .flex_1()
                    .min_h_0()
                    .w_full()
                    .flex()
                    .flex_row()
                    .child(self.render_sidebar(&p, running_tasks, window, cx))
                    .child(
                        div()
                            .flex_1()
                            .min_w_0()
                            .min_h_0()
                            .overflow_hidden()
                            .flex()
                            .flex_col()
                            .bg(p.window_bg)
                            .child(animated_page),
                    ),
            )
            .when(self.banner.is_some() || self.task_toast.is_some(), |el| {
                el.child(
                    div()
                        .id("yuki-floating-toasts")
                        .absolute()
                        .top(px(48.))
                        .left_0()
                        .right_0()
                        .flex()
                        .flex_col()
                        .items_center()
                        .gap_2()
                        .when_some(self.banner.clone(), |stack, (msg, is_err)| {
                            let accent = if is_err { p.danger } else { p.accent };
                            let bseq = self.banner_seq;
                            stack.child(
                                div()
                                    .id("yuki-banner-pill")
                                    .max_w(px(540.))
                                    .px_3p5()
                                    .py_1p5()
                                    .rounded(px(99.))
                                    .bg(p.card_bg)
                                    .border_1()
                                    .border_color(Hsla::from(accent).opacity(0.65))
                                    .shadow_lg()
                                    .flex()
                                    .items_center()
                                    .gap_2()
                                    .child(
                                        div()
                                            .size(px(7.))
                                            .rounded(px(99.))
                                            .bg(accent)
                                            .flex_shrink_0(),
                                    )
                                    .child(
                                        div()
                                            .text_size(px(12.))
                                            .font_weight(FontWeight::MEDIUM)
                                            .text_color(if is_err { p.danger } else { p.ink })
                                            .child(msg),
                                    )
                                    .child(
                                        div()
                                            .id("banner-dismiss")
                                            .px_1()
                                            .cursor_pointer()
                                            .text_size(px(12.))
                                            .text_color(p.ink_3)
                                            .hover(|s| s.text_color(p.ink))
                                            .on_click(cx.listener(|this, _, _, cx| {
                                                this.banner = None;
                                                cx.notify();
                                            }))
                                            .child("×"),
                                    )
                                    .with_animation(
                                        ElementId::NamedInteger("banner-pop".into(), bseq),
                                        Animation::new(Duration::from_millis(180))
                                            .with_easing(ease_enter),
                                        |pill, delta| {
                                            pill.mt(px(-10.0 * (1.0 - delta)))
                                                .opacity(0.2 + 0.8 * delta)
                                        },
                                    ),
                            )
                        })
                        .when_some(self.task_toast.clone(), |stack, msg| {
                            let tseq = self.toast_seq;
                            stack.child(
                                div()
                                    .id("yuki-task-pill")
                                    .max_w(px(560.))
                                    .px_3p5()
                                    .py_1p5()
                                    .rounded(px(99.))
                                    .bg(p.card_bg)
                                    .border_1()
                                    .border_color(Hsla::from(p.success).opacity(0.65))
                                    .shadow_lg()
                                    .flex()
                                    .items_center()
                                    .gap_2()
                                    .child(breathing_dot("toast-done-dot", p.success, true))
                                    .child(
                                        div()
                                            .text_size(px(12.))
                                            .font_weight(FontWeight::MEDIUM)
                                            .text_color(p.ink)
                                            .child(msg),
                                    )
                                    .child(
                                        div()
                                            .id("toast-close")
                                            .px_1()
                                            .cursor_pointer()
                                            .text_size(px(12.))
                                            .text_color(p.ink_3)
                                            .hover(|s| s.text_color(p.ink))
                                            .on_click(cx.listener(|this, _, _, cx| {
                                                this.task_toast = None;
                                                cx.notify();
                                            }))
                                            .child("×"),
                                    )
                                    .with_animation(
                                        ElementId::NamedInteger("toast-pop".into(), tseq),
                                        Animation::new(Duration::from_millis(180))
                                            .with_easing(ease_enter),
                                        |pill, delta| {
                                            pill.mt(px(-10.0 * (1.0 - delta)))
                                                .opacity(0.2 + 0.8 * delta)
                                        },
                                    ),
                            )
                        }),
                )
            })
            .when(self.show_group_modal, |el| {
                let is_edit = self.editing_group_id.is_some();
                let is_rt = self.group_mode_draft == "roundtable";
                let candidates: Vec<ConversationItem> = self
                    .conversations
                    .iter()
                    .filter(|c| c.kind == "master" || c.kind == "worker")
                    .cloned()
                    .collect();
                el.child(
                    div()
                        .id("group-modal-scrim")
                        .absolute()
                        .inset_0()
                        .bg(hsla(0.0, 0.0, 0.0, 0.45))
                        .flex()
                        .items_center()
                        .justify_center()
                        .on_click(cx.listener(|this, _, _, cx| {
                            this.show_group_modal = false;
                            cx.notify();
                        }))
                        .child(
                            div()
                                .id("group-modal-box")
                                .w(px(430.))
                                .p_5()
                                .rounded(px(14.))
                                .bg(p.card_bg)
                                .border_1()
                                .border_color(p.border_strong)
                                .shadow_lg()
                                .flex()
                                .flex_col()
                                .gap_3()
                                .on_click(|_, _, cx| {
                                    cx.stop_propagation();
                                })
                                .child(
                                    div()
                                        .text_size(px(15.))
                                        .font_weight(FontWeight::SEMIBOLD)
                                        .text_color(p.ink)
                                        .child(if is_edit {
                                            "管理机器人群聊"
                                        } else {
                                            "新建机器人群聊"
                                        }),
                                )
                                .child(Input::new(&self.group_title_input))
                                .child(
                                    div()
                                        .flex()
                                        .flex_col()
                                        .gap_1p5()
                                        .child(
                                            div()
                                                .text_size(px(11.5))
                                                .font_weight(FontWeight::MEDIUM)
                                                .text_color(p.ink_2)
                                                .child("选择群成员（可随时增删）"),
                                        )
                                        .child(
                                            div()
                                                .max_h(px(210.))
                                                .id("group-member-pick-list")
                                                .overflow_y_scroll()
                                                .flex()
                                                .flex_col()
                                                .gap_1()
                                                .children(candidates.into_iter().enumerate().map(
                                                    |(idx, bot)| {
                                                        let checked = self
                                                            .group_selected_members
                                                            .contains(&bot.id);
                                                        let bid = bot.id.clone();
                                                        let is_m = bot.kind == "master";
                                                        let key = resolve_icon_key(
                                                            &bot.avatar,
                                                            &bot.role_desc,
                                                            &bot.title,
                                                        );
                                                        div()
                                                            .id(("grp-mem-row", idx))
                                                            .px_2p5()
                                                            .py_1p5()
                                                            .rounded(px(8.))
                                                            .cursor_pointer()
                                                            .bg(if checked {
                                                                p.accent_soft
                                                            } else {
                                                                p.layer
                                                            })
                                                            .border_1()
                                                            .border_color(if checked {
                                                                Hsla::from(p.accent)
                                                            } else {
                                                                p.border
                                                            })
                                                            .flex()
                                                            .items_center()
                                                            .gap_2()
                                                            .on_click(cx.listener(
                                                                move |this, _, _, cx| {
                                                                    if !this
                                                                        .group_selected_members
                                                                        .remove(&bid)
                                                                    {
                                                                        this.group_selected_members
                                                                            .insert(bid.clone());
                                                                    }
                                                                    cx.notify();
                                                                },
                                                            ))
                                                            .child(if is_m {
                                                                div()
                                                                    .size(px(24.))
                                                                    .rounded(px(99.))
                                                                    .bg(p.card_bg)
                                                                    .border_1()
                                                                    .border_color(Hsla::from(
                                                                        p.accent,
                                                                    ))
                                                                    .flex()
                                                                    .items_center()
                                                                    .justify_center()
                                                                    .child(snowflake_emblem(
                                                                        ("grp-pick-snow", idx),
                                                                        14.0,
                                                                        p.ink,
                                                                        p.accent,
                                                                        p.card_bg,
                                                                        false,
                                                                    ))
                                                                    .into_any_element()
                                                            } else {
                                                                bot_vector_badge(
                                                                    key,
                                                                    24.0,
                                                                    p.is_dark,
                                                                )
                                                                .into_any_element()
                                                            })
                                                            .child(
                                                                div()
                                                                    .flex_1()
                                                                    .min_w_0()
                                                                    .flex()
                                                                    .flex_col()
                                                                    .child(
                                                                        div()
                                                                            .text_size(px(12.5))
                                                                            .font_weight(
                                                                                FontWeight::MEDIUM,
                                                                            )
                                                                            .text_color(p.ink)
                                                                            .child(bot.title),
                                                                    )
                                                                    .child(
                                                                        div()
                                                                            .text_size(px(10.5))
                                                                            .text_color(p.ink_3)
                                                                            .child(if bot.role_desc.is_empty() {
                                                                                "小队成员".to_string()
                                                                            } else {
                                                                                bot.role_desc
                                                                            }),
                                                                    ),
                                                            )
                                                            .child(
                                                                div()
                                                                    .text_size(px(12.))
                                                                    .font_weight(FontWeight::BOLD)
                                                                    .text_color(if checked {
                                                                        p.accent
                                                                    } else {
                                                                        p.ink_3
                                                                    })
                                                                    .child(if checked {
                                                                        "✓"
                                                                    } else {
                                                                        "○"
                                                                    }),
                                                            )
                                                    },
                                                )),
                                        ),
                                )
                                .child(
                                    div()
                                        .flex()
                                        .flex_col()
                                        .gap_1p5()
                                        .child(
                                            div()
                                                .text_size(px(11.5))
                                                .font_weight(FontWeight::MEDIUM)
                                                .text_color(p.ink_2)
                                                .child("默认发言调度模式"),
                                        )
                                        .child(
                                            div()
                                                .flex()
                                                .gap_2()
                                                .child(
                                                    div()
                                                        .id("grp-mode-smart")
                                                        .flex_1()
                                                        .px_2p5()
                                                        .py_2()
                                                        .rounded(px(8.))
                                                        .cursor_pointer()
                                                        .bg(if !is_rt {
                                                            p.accent_soft
                                                        } else {
                                                            p.layer
                                                        })
                                                        .border_1()
                                                        .border_color(if !is_rt {
                                                            Hsla::from(p.accent)
                                                        } else {
                                                            p.border
                                                        })
                                                        .on_click(cx.listener(|this, _, _, cx| {
                                                            this.group_mode_draft = "smart".into();
                                                            cx.notify();
                                                        }))
                                                        .child(
                                                            div()
                                                                .text_size(px(12.))
                                                                .font_weight(FontWeight::SEMIBOLD)
                                                                .text_color(p.ink)
                                                                .child("智能调度（推荐）"),
                                                        )
                                                        .child(
                                                            div()
                                                                .text_size(px(10.5))
                                                                .text_color(p.ink_3)
                                                                .child("@点名并发干活，不刷屏"),
                                                        ),
                                                )
                                                .child(
                                                    div()
                                                        .id("grp-mode-rt")
                                                        .flex_1()
                                                        .px_2p5()
                                                        .py_2()
                                                        .rounded(px(8.))
                                                        .cursor_pointer()
                                                        .bg(if is_rt {
                                                            p.accent_soft
                                                        } else {
                                                            p.layer
                                                        })
                                                        .border_1()
                                                        .border_color(if is_rt {
                                                            Hsla::from(p.accent)
                                                        } else {
                                                            p.border
                                                        })
                                                        .on_click(cx.listener(|this, _, _, cx| {
                                                            this.group_mode_draft =
                                                                "roundtable".into();
                                                            cx.notify();
                                                        }))
                                                        .child(
                                                            div()
                                                                .text_size(px(12.))
                                                                .font_weight(FontWeight::SEMIBOLD)
                                                                .text_color(p.ink)
                                                                .child("圆桌讨论"),
                                                        )
                                                        .child(
                                                            div()
                                                                .text_size(px(10.5))
                                                                .text_color(p.ink_3)
                                                                .child("全员轮流表态 + Yuki 总结"),
                                                        ),
                                                ),
                                        ),
                                )
                                .child(
                                    div()
                                        .flex()
                                        .items_center()
                                        .justify_end()
                                        .gap_2()
                                        .child(
                                            Button::new("grp-modal-cancel")
                                                .ghost()
                                                .small()
                                                .label("取消")
                                                .on_click(cx.listener(|this, _, _, cx| {
                                                    this.show_group_modal = false;
                                                    cx.notify();
                                                })),
                                        )
                                        .child(
                                            Button::new("grp-modal-save")
                                                .primary()
                                                .small()
                                                .label(if is_edit {
                                                    "保存修改"
                                                } else {
                                                    "创建群聊"
                                                })
                                                .on_click(cx.listener(|this, _, window, cx| {
                                                    this.save_group_modal(window, cx);
                                                })),
                                        ),
                                ),
                        ),
                )
            })
            .when_some(self.pending_delete_bot.clone(), |el, (bid, btitle)| {
                el.child(
                    div()
                        .id("del-bot-scrim")
                        .absolute()
                        .inset_0()
                        .bg(hsla(0.0, 0.0, 0.0, 0.42))
                        .flex()
                        .items_center()
                        .justify_center()
                        .on_click(cx.listener(|this, _, _, cx| {
                            this.pending_delete_bot = None;
                            cx.notify();
                        }))
                        .child(
                            div()
                                .id("del-bot-modal")
                                .w(px(360.))
                                .p_5()
                                .rounded(px(14.))
                                .bg(p.card_bg)
                                .border_1()
                                .border_color(p.border_strong)
                                .shadow_lg()
                                .flex()
                                .flex_col()
                                .gap_3()
                                .on_click(|_, _, cx| {
                                    cx.stop_propagation();
                                })
                                .child(
                                    div()
                                        .text_size(px(14.5))
                                        .font_weight(FontWeight::SEMIBOLD)
                                        .text_color(p.ink)
                                        .child(format!("确认删除机器人「{btitle}」？")),
                                )
                                .child(
                                    div()
                                        .text_size(px(12.5))
                                        .text_color(p.ink_2)
                                        .child("删除后会移除该机器人的聊天记录与成员入口，操作无法撤销。"),
                                )
                                .child(
                                    div()
                                        .pt_1()
                                        .flex()
                                        .justify_end()
                                        .gap_2()
                                        .child(
                                            Button::new("del-bot-cancel")
                                                .ghost()
                                                .small()
                                                .label("取消")
                                                .on_click(cx.listener(|this, _, _, cx| {
                                                    this.pending_delete_bot = None;
                                                    cx.notify();
                                                })),
                                        )
                                        .child(
                                            div()
                                                .id("del-bot-confirm")
                                                .px_3p5()
                                                .py_1p5()
                                                .rounded(px(7.))
                                                .bg(p.danger)
                                                .cursor_pointer()
                                                .text_size(px(12.5))
                                                .font_weight(FontWeight::MEDIUM)
                                                .text_color(rgb(0xffffff))
                                                .on_click(cx.listener(move |this, _, _, cx| {
                                                    this.pending_delete_bot = None;
                                                    this.delete_conversation(bid.clone(), cx);
                                                }))
                                                .child("确认删除"),
                                        ),
                                ),
                        ),
                )
            })
    }
}

impl YukiDesktopApp {
    // ── 1. Argus 40px Custom Windows 11 Title Bar ───────────────────────────

    fn render_title_bar(
        &self,
        p: &ArgusPalette,
        running_tasks: usize,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let bar_bg = p.chrome_bg;
        let bar_border = p.border;
        let ink = p.ink;
        let ink_2 = p.ink_2;
        let tab_idle_bg = p.layer;
        let tab_hover_bg = p.hover_strong;

        let nav_icon = self.icon_motions.render_icon(
            "tb-nav",
            "nav-toggle",
            IconName::GalleryVerticalEnd,
            IconMotionKind::Pop,
            ink_2,
            px(14.),
        );
        let theme_icon = self.icon_motions.render_icon(
            "tb-theme",
            if p.is_dark { "sun" } else { "moon" },
            if p.is_dark {
                IconName::Sun
            } else {
                IconName::Moon
            },
            IconMotionKind::Swing(180.0),
            ink_2,
            px(14.),
        );

        let native_cap = |id: &'static str, area: WindowControlArea, icon: IconName, danger: bool| {
            let hover_bg = if danger {
                Hsla::from(rgb(0xc42b1c))
            } else {
                tab_hover_bg
            };
            div()
                .id(id)
                .w(px(CAPTION_BTN_W))
                .h(px(CAPTION_BTN_H))
                .window_control_area(area)
                .flex()
                .items_center()
                .justify_center()
                .text_color(ink_2)
                .hover(move |s| {
                    s.bg(hover_bg)
                        .text_color(if danger { rgb(0xffffff) } else { ink })
                })
                .child(Icon::new(icon).size(px(12.)))
        };

        div()
            .w_full()
            .h(px(40.))
            .bg(bar_bg)
            .border_b_1()
            .border_color(bar_border)
            .flex()
            .items_center()
            .child(
                div()
                    .h_full()
                    .pl_2()
                    .flex_shrink_0()
                    .flex()
                    .items_center()
                    .gap_2()
                    .child(
                        div()
                            .id("tb-nav-btn")
                            .relative()
                            .size(px(28.))
                            .rounded(px(6.))
                            .cursor_pointer()
                            .hover(move |s| s.bg(tab_hover_bg))
                            .flex()
                            .items_center()
                            .justify_center()
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.nav_expanded = !this.nav_expanded;
                                cx.notify();
                            }))
                            .child(nav_icon)
                            .child(self.icon_motions.hover_probe("tb-nav")),
                    )
                    .child(snowflake_emblem(
                        "tb-yuki-snow",
                        22.0,
                        ink,
                        p.accent,
                        bar_bg,
                        self.has_any_stream() || running_tasks > 0,
                    ))
                    .child(
                        div()
                            .text_size(px(13.5))
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(ink)
                            .child("Yuki"),
                    )
                    .child(
                        div()
                            .px_2()
                            .py_0p5()
                            .rounded(px(99.))
                            .bg(tab_idle_bg)
                            .border_1()
                            .border_color(bar_border)
                            .text_size(px(11.))
                            .text_color(ink_2)
                            .child(format!(
                                "{} · {}",
                                self.runtime_cfg.default_model,
                                if self.runtime_cfg.reasoning_effort.is_empty() {
                                    "low"
                                } else {
                                    &self.runtime_cfg.reasoning_effort
                                }
                            )),
                    ),
            )
            // Drag region
            .child(
                div()
                    .flex_1()
                    .min_w(px(32.))
                    .h_full()
                    .window_control_area(WindowControlArea::Drag),
            )
            // Right quick pills
            .child(
                div()
                    .h_full()
                    .pr_2()
                    .flex_shrink_0()
                    .flex()
                    .items_center()
                    .gap_1p5()
                    .when(running_tasks > 0, |el| {
                        let latest_title = self
                            .tasks
                            .iter()
                            .find(|t| t.status == "running")
                            .map(|t| t.title.clone())
                            .unwrap_or_else(|| "后台执行中".into());
                        el.child(
                            div()
                                .id("tb-subagent-pill")
                                .h(px(24.))
                                .px_2p5()
                                .rounded(px(10.))
                                .cursor_pointer()
                                .bg(p.accent_soft)
                                .border_1()
                                .border_color(Hsla::from(p.accent))
                                .flex()
                                .items_center()
                                .gap_1p5()
                                .on_click(cx.listener(|this, _, window, cx| {
                                    this.switch_page(NavPage::Subagents, window, cx);
                                }))
                                .child(snowflake_emblem(
                                    "tb-subagent-snow",
                                    14.0,
                                    p.ink,
                                    p.accent,
                                    bar_bg,
                                    true,
                                ))
                                .child(
                                    div()
                                        .text_size(px(11.))
                                        .font_weight(FontWeight::MEDIUM)
                                        .text_color(p.accent)
                                        .child(format!("子智能体 ({running_tasks}) · {latest_title}")),
                                ),
                        )
                    })
                    .child(
                        div()
                            .id("tb-health-pill")
                            .h(px(24.))
                            .px_2()
                            .rounded(px(10.))
                            .cursor_pointer()
                            .bg(if self.online { p.success_soft } else { p.danger_soft })
                            .border_1()
                            .border_color(bar_border)
                            .flex()
                            .items_center()
                            .gap_1p5()
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.check_health(cx);
                            }))
                            .child(breathing_dot(
                                "tb-online-dot",
                                if self.online { p.success } else { p.danger },
                                false,
                            ))
                            .child(
                                div()
                                    .text_size(px(11.))
                                    .text_color(if self.online { p.success } else { p.danger })
                                    .child(if self.online { "10400 在线" } else { "离线" }),
                            ),
                    )
                    .child(
                        div()
                            .id("tb-tray-btn")
                            .h(px(24.))
                            .px_2()
                            .rounded(px(8.))
                            .cursor_pointer()
                            .bg(tab_idle_bg)
                            .border_1()
                            .border_color(bar_border)
                            .hover(move |s| s.bg(tab_hover_bg))
                            .flex()
                            .items_center()
                            .text_size(px(11.))
                            .text_color(ink_2)
                            .on_click(|_, _, _| {
                                hide_to_tray();
                            })
                            .child("收起托盘 · Alt+Space"),
                    )
                    .child(
                        div()
                            .id("tb-theme-btn")
                            .relative()
                            .size(px(28.))
                            .rounded(px(6.))
                            .hover(move |s| s.bg(tab_hover_bg))
                            .cursor_pointer()
                            .flex()
                            .items_center()
                            .justify_center()
                            .on_click(cx.listener(|this, _, window, cx| {
                                this.toggle_theme(window, cx);
                            }))
                            .child(theme_icon)
                            .child(self.icon_motions.hover_probe("tb-theme")),
                    ),
            )
            // Native Win11 caption controls
            .child(
                div()
                    .h_full()
                    .flex_shrink_0()
                    .flex()
                    .flex_col()
                    .child(
                        div()
                            .flex()
                            .h(px(CAPTION_BTN_H))
                            .child(native_cap(
                                "win-cap-min",
                                WindowControlArea::Min,
                                IconName::WindowMinimize,
                                false,
                            ))
                            .child(if window.is_maximized() {
                                native_cap(
                                    "win-cap-restore",
                                    WindowControlArea::Max,
                                    IconName::WindowRestore,
                                    false,
                                )
                            } else {
                                native_cap(
                                    "win-cap-max",
                                    WindowControlArea::Max,
                                    IconName::WindowMaximize,
                                    false,
                                )
                            })
                            .child(native_cap(
                                "win-cap-close",
                                WindowControlArea::Close,
                                IconName::WindowClose,
                                true,
                            )),
                    )
                    .child(
                        div()
                            .w_full()
                            .flex_1()
                            .window_control_area(WindowControlArea::Drag),
                    ),
            )
    }

    // ── 2. Argus Collapsible Left Sidebar with Sliding Indicator ────────────

    fn render_sidebar(
        &self,
        p: &ArgusPalette,
        running_tasks: usize,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let target_w = if self.nav_expanded { 176.0 } else { 52.0 };
        let width_f = animate_f32("yuki-nav-w", target_w, 220, ease_move, false, window, cx);
        let label_op = animate_f32(
            "yuki-nav-op",
            if self.nav_expanded { 1.0 } else { 0.0 },
            167,
            ease_out,
            false,
            window,
            cx,
        );
        let show_labels = width_f > 76.0;

        let items: &[(NavPage, &str, &'static str, IconName, IconMotionKind, Option<usize>)] = &[
            (
                NavPage::Chat,
                "对话",
                "chat",
                IconName::Bot,
                IconMotionKind::Pop,
                None,
            ),
            (
                NavPage::Workspace,
                "工作区",
                "ws",
                IconName::Folder,
                IconMotionKind::Nudge(1.5, 0.0),
                Some(self.ws_files.len()),
            ),
            (
                NavPage::Memories,
                "记忆库",
                "mem",
                IconName::BookOpen,
                IconMotionKind::Pop,
                Some(self.memories.len()),
            ),
            (
                NavPage::Subagents,
                "子智能体",
                "sub",
                IconName::Cpu,
                IconMotionKind::Swing(14.0),
                if running_tasks > 0 {
                    Some(running_tasks)
                } else {
                    None
                },
            ),
            (
                NavPage::Settings,
                "设置",
                "set",
                IconName::Settings,
                IconMotionKind::Spin(90.0),
                None,
            ),
        ];

        let sel_idx = items
            .iter()
            .position(|(pg, ..)| *pg == self.active_page)
            .unwrap_or(0);
        let pill_y = animate_f32(
            "yuki-nav-pill-y",
            (sel_idx as f32) * 38.0 + 9.0,
            240,
            ease_move,
            false,
            window,
            cx,
        );

        let nav_rows: Vec<AnyElement> = items
            .iter()
            .enumerate()
            .map(|(idx, (page, label, tag, icon, motion, badge))| {
                let page = *page;
                let label = *label;
                let tag = *tag;
                let motion = *motion;
                let badge = *badge;
                let active = self.active_page == page;
                let key = SharedString::from(format!("nav-{tag}"));
                let icon_el = self.icon_motions.render_icon(
                    key.clone(),
                    tag,
                    icon.clone(),
                    motion,
                    if active { p.accent } else { p.ink_2 },
                    px(15.),
                );
                let hover_bg = p.hover;
                let act_bg = p.layer_strong;
                div()
                    .id(("nav-item", idx))
                    .relative()
                    .w_full()
                    .h(px(34.))
                    .px_2p5()
                    .rounded(px(6.))
                    .cursor_pointer()
                    .bg(if active { act_bg } else { Hsla::transparent_black() })
                    .hover(move |s| s.bg(if active { act_bg } else { hover_bg }))
                    .flex()
                    .items_center()
                    .gap_2p5()
                    .on_click(cx.listener(move |this, _, window, cx| {
                        this.switch_page(page, window, cx);
                    }))
                    .child(icon_el)
                    .when(show_labels, |el| {
                        el.child(
                            div()
                                .flex_1()
                                .text_size(px(13.))
                                .font_weight(if active {
                                    FontWeight::SEMIBOLD
                                } else {
                                    FontWeight::NORMAL
                                })
                                .text_color(Hsla::from(if active { p.ink } else { p.ink_2 }).opacity(label_op))
                                .child(label),
                        )
                        .when_some(badge, |el, n| {
                            el.child(
                                div()
                                    .px_1p5()
                                    .py_0p5()
                                    .rounded(px(99.))
                                    .bg(if page == NavPage::Subagents && running_tasks > 0 {
                                        p.accent_soft
                                    } else {
                                        p.layer
                                    })
                                    .text_size(px(10.5))
                                    .text_color(if page == NavPage::Subagents && running_tasks > 0 {
                                        p.accent
                                    } else {
                                        p.ink_3
                                    })
                                    .child(n.to_string()),
                            )
                        })
                    })
                    .child(self.icon_motions.hover_probe(key))
                    .into_any_element()
            })
            .collect();

        div()
            .w(px(width_f))
            .h_full()
            .bg(p.chrome_bg)
            .border_r_1()
            .border_color(p.border)
            .px_2()
            .py_2()
            .flex_shrink_0()
            .flex()
            .flex_col()
            .child(
                div()
                    .relative()
                    .w_full()
                    .flex()
                    .flex_col()
                    .gap_1()
                    // Argus signature sliding Fluent vertical accent pill
                    .child(
                        div()
                            .absolute()
                            .left(px(0.))
                            .top(px(pill_y))
                            .w(px(3.))
                            .h(px(16.))
                            .rounded_full()
                            .bg(p.accent),
                    )
                    .children(nav_rows),
            )
    }

    // ── 3. Chat Page (Grok Snowflake Thinking + Borderless Markdown) ────────

    fn render_chat_page(
        &self,
        p: &ArgusPalette,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let active_root_id = self.root_conv_id();
        let active_bot = self.active_bot_item().cloned();

        let sel_conv_idx = active_root_id
            .as_deref()
            .and_then(|cid| self.conversations.iter().position(|c| c.id == cid));
        let conv_stride = 58.0_f32; // 52px row + 6px gap
        let conv_card_y = animate_f32(
            "yuki-conv-card-y",
            sel_conv_idx.unwrap_or(0) as f32 * conv_stride,
            240,
            ease_move,
            false,
            window,
            cx,
        );
        let conv_pill_y = animate_f32(
            "yuki-conv-pill-y",
            sel_conv_idx.unwrap_or(0) as f32 * conv_stride + 15.0,
            240,
            ease_move,
            false,
            window,
            cx,
        );
        let has_sel_conv = sel_conv_idx.is_some();

        let conv_rail = div()
            .w(px(248.))
            .h_full()
            .bg(p.surface_subtle)
            .border_r_1()
            .border_color(p.border)
            .flex_shrink_0()
            .flex()
            .flex_col()
            .child(
                div()
                    .px_3()
                    .py_2p5()
                    .border_b_1()
                    .border_color(p.border)
                    .flex()
                    .items_center()
                    .justify_between()
                    .child(
                        div()
                            .text_size(px(12.5))
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(p.ink_2)
                            .child("机器人小队"),
                    )
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap_1()
                            .child(
                                Button::new("chat-new-group-btn")
                                    .ghost()
                                    .xsmall()
                                    .label("+ 建群")
                                    .on_click(cx.listener(|this, _, window, cx| {
                                        this.open_create_group_modal(window, cx);
                                    })),
                            )
                            .child(
                                Button::new("chat-new-btn")
                                    .primary()
                                    .xsmall()
                                    .label(if self.show_new_bot_form { "收起" } else { "+ 成员" })
                                    .on_click(cx.listener(|this, _, _, cx| {
                                        this.show_new_bot_form = !this.show_new_bot_form;
                                        cx.notify();
                                    })),
                            ),
                    ),
            )
            .when(self.show_new_bot_form, |el| {
                el.child(
                    div()
                        .p_2p5()
                        .border_b_1()
                        .border_color(p.border)
                        .bg(p.card_bg)
                        .flex()
                        .flex_col()
                        .gap_2()
                        .child(
                            div()
                                .flex()
                                .items_center()
                                .gap_1()
                                .children(BOT_ICON_SPECS.iter().enumerate().map(|(i, &(key, _, _, _))| {
                                    let sel = self.new_bot_avatar.eq_ignore_ascii_case(key);
                                    let key_s = key.to_string();
                                    let col = icon_color(key, p.is_dark);
                                    div()
                                        .id(("bot-av", i))
                                        .size(px(28.))
                                        .rounded(px(99.))
                                        .cursor_pointer()
                                        .flex()
                                        .items_center()
                                        .justify_center()
                                        .bg(if sel {
                                            Hsla::from(col).opacity(if p.is_dark { 0.22 } else { 0.16 })
                                        } else {
                                            p.layer
                                        })
                                        .border_1()
                                        .border_color(if sel {
                                            Hsla::from(col)
                                        } else {
                                            p.border
                                        })
                                        .on_click(cx.listener(move |this, _, _, cx| {
                                            this.new_bot_avatar = key_s.clone();
                                            cx.notify();
                                        }))
                                        .child(bot_vector_icon(key, 17.0, p.is_dark))
                                })),
                        )
                        .child(Input::new(&self.new_bot_name_input))
                        .child(Input::new(&self.new_bot_role_input))
                        .child(
                            div()
                                .flex()
                                .items_center()
                                .justify_end()
                                .gap_1p5()
                                .child(
                                    Button::new("bot-create-cancel")
                                        .ghost()
                                        .xsmall()
                                        .label("取消")
                                        .on_click(cx.listener(|this, _, _, cx| {
                                            this.show_new_bot_form = false;
                                            cx.notify();
                                        })),
                                )
                                .child(
                                    Button::new("bot-create-ok")
                                        .primary()
                                        .xsmall()
                                        .label("创建")
                                        .on_click(cx.listener(|this, _, window, cx| {
                                            this.create_new_bot(window, cx);
                                        })),
                                ),
                        ),
                )
            })
            .child(
                div()
                    .id("conv-scroll")
                    .flex_1()
                    .min_h_0()
                    .overflow_y_scroll()
                    .p_2()
                    .child(
                        div()
                            .relative()
                            .w_full()
                            .flex()
                            .flex_col()
                            .gap(px(6.))
                            .flex_shrink_0()
                            // Argus signature sliding selection card & vertical Fluent accent pill
                            .when(has_sel_conv, |el| {
                                el.child(
                                    div()
                                        .absolute()
                                        .left_0()
                                        .right_0()
                                        .top(px(conv_card_y))
                                        .h(px(52.))
                                        .rounded(px(8.))
                                        .bg(p.layer_strong)
                                        .border_1()
                                        .border_color(p.border_strong),
                                )
                                .child(
                                    div()
                                        .absolute()
                                        .left(px(0.))
                                        .top(px(conv_pill_y))
                                        .w(px(3.))
                                        .h(px(22.))
                                        .rounded_full()
                                        .bg(p.accent),
                                )
                            })
                            .children(self.conversations.iter().enumerate().map(|(i, conv)| {
                                let selected = active_root_id.as_deref() == Some(conv.id.as_str());
                                let is_master = conv.kind == "master";
                                let is_group = conv.kind == "group";
                                let is_running = conv.bot_status == "running"
                                    || self.is_root_bot_busy(&conv.id);
                                let cid = conv.id.clone();
                                let cid_del = conv.id.clone();
                                let hbg = p.hover;
                                let cseq = self.conv_seq;
                                let role_line = if !conv.role_desc.is_empty() {
                                    conv.role_desc.clone()
                                } else if is_master {
                                    "主脑 · 总控与陪伴".to_string()
                                } else if is_group {
                                    format!(
                                        "{} 位成员 · {}",
                                        conv.member_ids.len().max(1),
                                        if conv.group_mode == "roundtable" {
                                            "圆桌讨论"
                                        } else {
                                            "智能调度"
                                        }
                                    )
                                } else {
                                    "专属执行助手".to_string()
                                };
                                let avatar_el: AnyElement = if is_master {
                                    div()
                                        .size(px(30.))
                                        .rounded(px(99.))
                                        .bg(p.accent_soft)
                                        .border_1()
                                        .border_color(Hsla::from(p.accent))
                                        .flex_shrink_0()
                                        .flex()
                                        .items_center()
                                        .justify_center()
                                        .child(snowflake_emblem(
                                            ("bot-snow", i),
                                            18.0,
                                            p.ink,
                                            p.accent,
                                            p.card_bg,
                                            is_running,
                                        ))
                                        .into_any_element()
                                } else if is_group {
                                    div()
                                        .size(px(30.))
                                        .rounded(px(9.))
                                        .bg(p.accent_soft)
                                        .border_1()
                                        .border_color(Hsla::from(p.accent).opacity(0.75))
                                        .flex_shrink_0()
                                        .flex()
                                        .items_center()
                                        .justify_center()
                                        .text_size(px(12.5))
                                        .font_weight(FontWeight::BOLD)
                                        .text_color(p.accent)
                                        .child("群")
                                        .into_any_element()
                                } else {
                                    let key = resolve_icon_key(&conv.avatar, &conv.role_desc, &conv.title);
                                    bot_vector_badge_animated(
                                        ("bot-orbit-run", i),
                                        key,
                                        30.0,
                                        p.is_dark,
                                        is_running,
                                    )
                                };
                                let avatar_slot: AnyElement = if selected {
                                    div()
                                        .flex_shrink_0()
                                        .child(avatar_el)
                                        .with_animation(
                                            ElementId::NamedInteger("conv-av-pop".into(), cseq),
                                            Animation::new(Duration::from_millis(220))
                                                .with_easing(ease_out),
                                            |el, d| {
                                                // Crisp subtle lift on selection switch
                                                let lift = (std::f32::consts::PI * d).sin() * 2.5;
                                                el.mt(px(-lift))
                                            },
                                        )
                                        .into_any_element()
                                } else {
                                    avatar_el
                                };
                                div()
                                    .id(("conv-row", i))
                                    .w_full()
                                    .h(px(52.))
                                    .flex_shrink_0()
                                    .pl_3()
                                    .pr_2p5()
                                    .rounded(px(8.))
                                    .cursor_pointer()
                                    .bg(Hsla::transparent_black())
                                    .border_1()
                                    .border_color(if is_running {
                                        Hsla::from(p.accent)
                                    } else {
                                        Hsla::transparent_black()
                                    })
                                    .hover(move |s| {
                                        if selected {
                                            s
                                        } else {
                                            s.bg(hbg)
                                        }
                                    })
                                    .flex()
                                    .items_center()
                                    .justify_between()
                                    .gap_2()
                                    .on_click(cx.listener(move |this, _, _, cx| {
                                        this.select_conversation(cid.clone(), cx);
                                    }))
                                    .child(avatar_slot)
                                    .child(
                                        div()
                                            .flex_1()
                                            .min_w_0()
                                            .flex()
                                            .flex_col()
                                            .gap_0p5()
                                            .child(
                                                div()
                                                    .flex()
                                                    .items_center()
                                                    .gap_1p5()
                                                    .child(
                                                        div()
                                                            .flex_1()
                                                            .min_w_0()
                                                            .overflow_hidden()
                                                            .text_ellipsis()
                                                            .whitespace_nowrap()
                                                            .text_size(px(13.))
                                                            .font_weight(FontWeight::SEMIBOLD)
                                                            .text_color(p.ink)
                                                            .child(conv.title.clone()),
                                                    )
                                                    .when(is_master, |el| {
                                                        el.child(
                                                            div()
                                                                .px_1p5()
                                                                .rounded(px(99.))
                                                                .bg(p.accent_soft)
                                                                .text_size(px(9.5))
                                                                .font_weight(FontWeight::MEDIUM)
                                                                .text_color(p.accent)
                                                                .child("主脑"),
                                                        )
                                                    })
                                                    .when(is_group && !is_running, |el| {
                                                        el.child(
                                                            div()
                                                                .px_1p5()
                                                                .rounded(px(99.))
                                                                .bg(p.layer)
                                                                .border_1()
                                                                .border_color(p.border)
                                                                .text_size(px(9.5))
                                                                .font_weight(FontWeight::MEDIUM)
                                                                .text_color(p.ink_2)
                                                                .child("群聊"),
                                                        )
                                                    })
                                                    .when(!is_master && is_running, |el| {
                                                        el.child(
                                                            div()
                                                                .px_1p5()
                                                                .rounded(px(99.))
                                                                .bg(p.accent_soft)
                                                                .text_size(px(9.5))
                                                                .text_color(p.accent)
                                                                .child(if is_group { "讨论中" } else { "干活中" }),
                                                        )
                                                    }),
                                            )
                                            .child(
                                                div()
                                                    .w_full()
                                                    .overflow_hidden()
                                                    .text_ellipsis()
                                                    .whitespace_nowrap()
                                                    .text_size(px(10.5))
                                                    .text_color(p.ink_3)
                                                    .child(role_line),
                                            ),
                                    )
                                    .when(!is_master, |el| {
                                        let title_del = conv.title.clone();
                                        el.child(
                                            div()
                                                .id(("conv-del", i))
                                                .px_1()
                                                .rounded(px(4.))
                                                .flex_shrink_0()
                                                .text_size(px(12.))
                                                .text_color(p.ink_3)
                                                .hover(|s| s.text_color(rgb(0xff6a5c)))
                                                .on_click(cx.listener(move |this, _, _, cx| {
                                                    cx.stop_propagation();
                                                    this.pending_delete_bot =
                                                        Some((cid_del.clone(), title_del.clone()));
                                                    cx.notify();
                                                }))
                                                .child("×"),
                                        )
                                    })
                            })),
                    ),
            );

        // Message stream or welcome view
        let in_side_thread = self.active_thread_id.is_some();
        let main_stream = if self.messages.is_empty() && in_side_thread {
            let th_title = self
                .active_thread_id
                .as_deref()
                .and_then(|tid| self.active_side_threads().iter().find(|t| t.id == tid))
                .map(|t| t.title.clone())
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| "独立子线程".to_string());
            let bot_label = active_bot
                .as_ref()
                .map(|b| b.title.clone())
                .unwrap_or_else(|| "Yuki".to_string());
            div()
                .flex_1()
                .min_h_0()
                .w_full()
                .flex()
                .flex_col()
                .items_center()
                .justify_center()
                .gap_2p5()
                .px_8()
                .child(
                    div()
                        .px_3()
                        .py_1()
                        .rounded(px(99.))
                        .bg(p.accent_soft)
                        .border_1()
                        .border_color(Hsla::from(p.accent).opacity(0.45))
                        .text_size(px(11.5))
                        .font_weight(FontWeight::MEDIUM)
                        .text_color(p.accent)
                        .child(format!("Side Thread · {bot_label}")),
                )
                .child(
                    div()
                        .text_size(px(17.))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(p.ink)
                        .child(th_title),
                )
                .child(
                    div()
                        .text_size(px(12.5))
                        .text_color(p.ink_2)
                        .child("独立上下文线程：在此发消息不会阻塞或污染主对话，可随时切回主对话或归档。"),
                )
                .into_any_element()
        } else if self.messages.is_empty() {
            let prompts = [
                "帮我后台调研一下今天最火的 AI 开源项目，咱先聊别的",
                "帮我查一下多伦多今天的天气和穿衣建议",
                "查看一下我的工作区里有哪些文件",
                "记住：我在多伦多，平时偏好中文直给结论",
            ];
            div()
                .flex_1()
                .min_h_0()
                .w_full()
                .flex()
                .flex_col()
                .items_center()
                .justify_center()
                .gap_4()
                .px_8()
                .child(
                    div()
                        .size(px(84.))
                        .rounded(px(22.))
                        .bg(p.card_bg)
                        .border_1()
                        .border_color(p.border_strong)
                        .flex()
                        .items_center()
                        .justify_center()
                        .child(snowflake_emblem(
                            "welcome-yuki-snow",
                            54.0,
                            p.ink,
                            p.accent,
                            p.card_bg,
                            self.has_any_stream(),
                        )),
                )
                .child(
                    div()
                        .flex()
                        .flex_col()
                        .items_center()
                        .gap_1()
                        .child(
                            div()
                                .text_size(px(22.))
                                .font_weight(FontWeight::BOLD)
                                .text_color(p.ink)
                                .child("Yuki 私人智能体"),
                        )
                        .child(
                            div()
                                .text_size(px(13.))
                                .text_color(p.ink_2)
                                .child("Argus 原生流畅体验 · 后台子智能体免打断执行 · 专属工作区与长期记忆"),
                        ),
                )
                .child(
                    div()
                        .max_w(px(680.))
                        .flex()
                        .flex_wrap()
                        .justify_center()
                        .gap_2()
                        .children(prompts.iter().enumerate().map(|(i, &txt)| {
                            let prompt_s = txt.to_string();
                            let hbg = p.hover_strong;
                            div()
                                .id(("quick-p", i))
                                .px_3()
                                .py_2()
                                .rounded(px(10.))
                                .bg(p.card_bg)
                                .border_1()
                                .border_color(p.border)
                                .cursor_pointer()
                                .hover(move |s| s.bg(hbg))
                                .text_size(px(12.5))
                                .text_color(p.ink)
                                .on_click(cx.listener(move |this, _, _, cx| {
                                    this.send_prompt(prompt_s.clone(), cx);
                                }))
                                .child(txt)
                        })),
                )
                .into_any_element()
        } else {
            let cur_streaming = self.is_current_busy();
            let active_id = self.current_streaming_msg_id();
            let live_status = self.current_live_status();
            let active_worker_icon: Option<&'static str> = active_bot.as_ref().and_then(|b| {
                if b.kind == "master" {
                    None
                } else {
                    Some(resolve_icon_key(&b.avatar, &b.role_desc, &b.title))
                }
            });
            let active_bot_name = active_bot
                .as_ref()
                .map(|b| b.title.clone())
                .unwrap_or_else(|| "Yuki".to_string());
            let worker_live_status = if !cur_streaming {
                active_bot.as_ref().and_then(|b| {
                    if b.kind != "worker" {
                        return None;
                    }
                    let icon_key = resolve_icon_key(&b.avatar, &b.role_desc, &b.title);
                    let running_task = self.tasks.iter().find(|t| {
                        (t.status == "running" || t.status == "queued")
                            && !b.session_id.is_empty()
                            && t.session_id == b.session_id
                    });
                    if let Some(t) = running_task {
                        let elapsed = self
                            .task_started_at
                            .get(&t.id)
                            .map(|s| s.elapsed().as_secs())
                            .unwrap_or(0);
                        let step_txt = if t.progress_text.is_empty() {
                            format!("{} 正在思考与执行…", b.title)
                        } else {
                            t.progress_text.clone()
                        };
                        Some((
                            icon_key,
                            t.id.clone(),
                            step_txt,
                            t.steps.clone(),
                            elapsed,
                            b.title.clone(),
                        ))
                    } else if b.bot_status == "running" {
                        Some((
                            icon_key,
                            format!("worker-{}", b.id),
                            format!("{} 正在思考与执行…", b.title),
                            Vec::new(),
                            0,
                            b.title.clone(),
                        ))
                    } else {
                        None
                    }
                })
            } else {
                None
            };
            let stream_elapsed = self.current_stream_elapsed_secs();
            let total_msgs = self.messages.len();
            let start_idx = total_msgs.saturating_sub(self.visible_msg_limit);
            let hidden_count = start_idx;
            div()
                .id("chat-msg-scroll")
                .size_full()
                .overflow_y_scroll()
                .track_scroll(&self.chat_scroll)
                .child(
                    div()
                        .id("chat-msg-scroll-inner")
                        .w_full()
                        .min_h_full()
                        .px_8()
                        .py_5()
                        .flex()
                        .flex_col()
                        .gap_5()
                        .flex_shrink_0()
                        .on_scroll(cx.listener(|this, ev: &ScrollEvent, _, cx| {
                            this.handle_chat_wheel(ev, cx);
                        }))
                        .when(hidden_count > 0, |el| {
                            el.child(
                                div()
                                    .w_full()
                                    .max_w(px(860.))
                                    .mx_auto()
                                    .flex_shrink_0()
                                    .flex()
                                    .justify_center()
                                    .child(
                                        Button::new("chat-load-older")
                                            .ghost()
                                            .xsmall()
                                            .label(format!(
                                                "展开更早的历史消息（还有 {hidden_count} 条）"
                                            ))
                                            .on_click(cx.listener(|this, _, _, cx| {
                                                this.visible_msg_limit =
                                                    this.visible_msg_limit.saturating_add(24);
                                                cx.notify();
                                            })),
                                    ),
                            )
                        })
                        .children(
                            self.messages[start_idx..]
                                .iter()
                                .enumerate()
                                .map(|(offset, m)| {
                                    let idx = start_idx + offset;
                                    let (msg_streaming, msg_status) = self.streaming_state_for_msg(&m.id);
                                    let is_active = msg_streaming
                                        || (cur_streaming && active_id.as_deref() == Some(m.id.as_str()));
                                    let eff_status = if msg_status.is_some() {
                                        msg_status
                                    } else if is_active {
                                        live_status.clone()
                                    } else {
                                        None
                                    };
                                    let (row_icon, row_name) = if !m.sender_name.is_empty() {
                                        let is_yuki_sender = m.sender_avatar == "snowflake"
                                            || m.sender_id == "yuki-master";
                                        let ic = if is_yuki_sender {
                                            None
                                        } else {
                                            Some(resolve_icon_key(
                                                &m.sender_avatar,
                                                &m.sender_role,
                                                &m.sender_name,
                                            ))
                                        };
                                        (ic, m.sender_name.clone())
                                    } else {
                                        (active_worker_icon, active_bot_name.clone())
                                    };
                                    self.render_message_row(
                                        p,
                                        idx,
                                        m,
                                        is_active,
                                        eff_status.as_deref(),
                                        if is_active { stream_elapsed } else { None },
                                        row_icon,
                                        &row_name,
                                        cx,
                                    )
                                }),
                        )
                        .when_some(
                            worker_live_status,
                            |el, (icon_key, tid, step_txt, steps, elapsed, bname)| {
                                let trace_key = format!("live-task-{tid}");
                                el.child(
                                    div()
                                        .id("worker-live-thinking-row")
                                        .w_full()
                                        .max_w(px(860.))
                                        .mx_auto()
                                        .flex_shrink_0()
                                        .flex()
                                        .flex_col()
                                        .items_start()
                                        .child(self.render_execution_trace(
                                            p,
                                            999_000,
                                            trace_key,
                                            &steps,
                                            Some(step_txt.as_str()),
                                            true,
                                            Some(elapsed),
                                            Some(icon_key),
                                            &bname,
                                            cx,
                                        )),
                                )
                            },
                        )
                        .when_some(self.render_chat_recent_tasks_block(p, cx), |el, block| {
                            el.child(block)
                        }),
                )
                .into_any_element()
        };

        // Persona chips + Composer
        let composer = div()
            .w_full()
            .px_8()
            .pb_4()
            .pt_2()
            .flex_shrink_0()
            .child(
                div()
                    .w_full()
                    .max_w(px(860.))
                    .mx_auto()
                    .rounded(px(12.))
                    .bg(p.card_bg)
                    .border_1()
                    .border_color(p.border_strong)
                    .overflow_hidden()
                    .flex()
                    .flex_col()
                    .when(
                        self.is_current_busy()
                            || active_bot
                                .as_ref()
                                .map(|b| b.kind == "worker" && b.bot_status == "running")
                                .unwrap_or(false),
                        |el| el.child(progress_sweep_bar("chat-stream-sweep", p.accent)),
                    )
                    .when_some(self.attached_preview.clone(), |el, prev| {
                        let lbl = self
                            .attached_image
                            .as_ref()
                            .map(|e| e.label.clone())
                            .unwrap_or_else(|| "已附加图片".into());
                        el.child(
                            div()
                                .px_3()
                                .pt_2p5()
                                .flex()
                                .items_center()
                                .gap_2()
                                .child(
                                    img(prev)
                                        .size(px(52.))
                                        .rounded(px(8.))
                                        .border_1()
                                        .border_color(p.border_strong),
                                )
                                .child(
                                    div()
                                        .flex_1()
                                        .text_size(px(12.))
                                        .text_color(p.ink_2)
                                        .child(lbl),
                                )
                                .child(
                                    Button::new("clear-img-btn")
                                        .ghost()
                                        .xsmall()
                                        .label("移除图片")
                                        .on_click(cx.listener(|this, _, _, cx| {
                                            this.clear_attached_image(cx);
                                        })),
                                ),
                        )
                    })
                    .when(!self.attached_files.is_empty() || self.uploading_count > 0, |el| {
                        el.child(
                            div()
                                .px_3()
                                .pt_2()
                                .flex()
                                .flex_wrap()
                                .items_center()
                                .gap_1p5()
                                .children(self.attached_files.iter().enumerate().map(|(fi, f)| {
                                    let sz = if f.size >= 1024 {
                                        format!("{:.1} KB", f.size as f64 / 1024.0)
                                    } else {
                                        format!("{} B", f.size)
                                    };
                                    div()
                                        .id(("att-file-chip", fi))
                                        .px_2p5()
                                        .py_1()
                                        .rounded(px(8.))
                                        .bg(p.layer)
                                        .border_1()
                                        .border_color(p.border_strong)
                                        .flex()
                                        .items_center()
                                        .gap_1p5()
                                        .child(
                                            Icon::new(IconName::File)
                                                .size(px(13.))
                                                .text_color(p.accent),
                                        )
                                        .child(
                                            div()
                                                .text_size(px(11.5))
                                                .font_weight(FontWeight::MEDIUM)
                                                .text_color(p.ink)
                                                .child(f.filename.clone()),
                                        )
                                        .child(
                                            div()
                                                .text_size(px(10.5))
                                                .text_color(p.ink_3)
                                                .child(sz),
                                        )
                                        .child(
                                            div()
                                                .id(("att-file-rm", fi))
                                                .px_1()
                                                .cursor_pointer()
                                                .text_size(px(12.))
                                                .text_color(p.ink_3)
                                                .on_click(cx.listener(move |this, _, _, cx| {
                                                    this.remove_attached_file(fi, cx);
                                                }))
                                                .child("×"),
                                        )
                                }))
                                .when(self.uploading_count > 0, |el| {
                                    el.child(
                                        div()
                                            .px_2()
                                            .py_1()
                                            .rounded(px(8.))
                                            .bg(p.accent_soft)
                                            .text_size(px(11.5))
                                            .text_color(p.accent)
                                            .child("正在上传文件…"),
                                    )
                                }),
                        )
                    })
                    .when_some(
                        active_bot.as_ref().filter(|b| b.kind == "group").cloned(),
                        |el, grp| {
                            let member_bots: Vec<ConversationItem> = grp
                                .member_ids
                                .iter()
                                .filter_map(|mid| {
                                    self.conversations.iter().find(|c| c.id == *mid).cloned()
                                })
                                .collect();
                            el.child(
                                div()
                                    .px_3()
                                    .pt_2()
                                    .flex()
                                    .flex_wrap()
                                    .items_center()
                                    .gap_1p5()
                                    .child(
                                        div()
                                            .text_size(px(11.))
                                            .text_color(p.ink_3)
                                            .child("点名:"),
                                    )
                                    .child(
                                        div()
                                            .id("mention-chip-all")
                                            .px_2()
                                            .py_0p5()
                                            .rounded(px(99.))
                                            .bg(p.layer)
                                            .border_1()
                                            .border_color(p.border)
                                            .cursor_pointer()
                                            .hover(|s| s.border_color(Hsla::from(p.accent)))
                                            .text_size(px(11.))
                                            .text_color(p.ink_2)
                                            .on_click(cx.listener(|this, _, window, cx| {
                                                this.insert_mention_into_input("所有人", window, cx);
                                            }))
                                            .child("@所有人"),
                                    )
                                    .children(member_bots.into_iter().enumerate().map(|(mi, mb)| {
                                        let mname = mb.title.clone();
                                        div()
                                            .id(("mention-chip", mi))
                                            .px_2()
                                            .py_0p5()
                                            .rounded(px(99.))
                                            .bg(p.accent_soft)
                                            .border_1()
                                            .border_color(Hsla::from(p.accent).opacity(0.45))
                                            .cursor_pointer()
                                            .hover(|s| s.border_color(Hsla::from(p.accent)))
                                            .text_size(px(11.))
                                            .font_weight(FontWeight::MEDIUM)
                                            .text_color(p.accent)
                                            .on_click(cx.listener(move |this, _, window, cx| {
                                                this.insert_mention_into_input(&mname, window, cx);
                                            }))
                                            .child(format!("@{}", mb.title))
                                    })),
                            )
                        },
                    )
                    .child(
                        div()
                            .px_3()
                            .pt_2p5()
                            .pb_2()
                            .flex()
                            .items_end()
                            .gap_2()
                            .child(div().flex_1().min_w_0().child(Textarea::new(&self.chat_input)))
                            .when(self.is_current_busy(), |el| {
                                el.child(
                                    Button::new("chat-stop-btn")
                                        .ghost()
                                        .small()
                                        .label("停止")
                                        .on_click(cx.listener(|this, _, _, cx| {
                                            this.interrupt_stream(cx);
                                        })),
                                )
                            })
                            .when(
                                self.is_current_busy()
                                    || active_bot
                                        .as_ref()
                                        .map(|b| b.kind == "worker" && b.bot_status == "running")
                                        .unwrap_or(false),
                                |el| {
                                    el.child(
                                        Button::new("chat-queue-btn")
                                            .ghost()
                                            .small()
                                            .label("排队")
                                            .on_click(cx.listener(|this, _, window, cx| {
                                                this.enqueue_chat_from_input(window, cx);
                                            })),
                                    )
                                },
                            )
                            .child(
                                Button::new("chat-send-btn")
                                    .primary()
                                    .small()
                                    .label(if self.is_current_busy() { "引导" } else { "发送" })
                                    .on_click(cx.listener(|this, _, window, cx| {
                                        this.send_chat_from_input_with_window(window, cx);
                                    })),
                            ),
                    )
                    .child(
                        div()
                            .px_3()
                            .pb_2()
                            .flex()
                            .items_center()
                            .justify_between()
                            .child({
                                let hbg = p.hover_strong;
                                div()
                                    .id("composer-attach-file-btn")
                                    .size(px(28.))
                                    .rounded(px(7.))
                                    .bg(p.layer)
                                    .border_1()
                                    .border_color(p.border)
                                    .cursor_pointer()
                                    .hover(move |s| s.bg(hbg))
                                    .flex()
                                    .items_center()
                                    .justify_center()
                                    .on_click(cx.listener(|this, _, _, cx| {
                                        this.pick_and_attach_any_file(cx);
                                    }))
                                    .child(
                                        Icon::new(IconName::File)
                                            .size(px(15.))
                                            .text_color(p.ink_2),
                                    )
                            })
                            .child(
                                div()
                                    .text_size(px(11.))
                                    .text_color(p.ink_3)
                                    .child("Ctrl+V 贴文件/截图 · Alt+Space 呼出 · Enter 发送 · Shift+Enter 换行"),
                            ),
                    ),
            );

        div()
            .size_full()
            .flex()
            .flex_row()
            .child(conv_rail)
            .child({
        let worker_header = active_bot
            .as_ref()
            .filter(|b| b.kind == "worker" || b.kind == "group")
            .map(|b| {
                let is_group = b.kind == "group";
                let role_txt = if is_group {
                    let names: Vec<String> = b
                        .member_ids
                        .iter()
                        .filter_map(|mid| {
                            self.conversations
                                .iter()
                                .find(|c| c.id == *mid)
                                .map(|c| c.title.clone())
                        })
                        .collect();
                    if names.is_empty() {
                        b.role_desc.clone()
                    } else {
                        format!("成员：{}", names.join(" · "))
                    }
                } else if b.role_desc.is_empty() {
                    "专属执行助手".to_string()
                } else {
                    b.role_desc.clone()
                };
                let master_id = self
                    .conversations
                    .iter()
                    .find(|c| c.kind == "master")
                    .map(|c| c.id.clone());
                let grp_for_edit = if is_group { Some(b.clone()) } else { None };
                let mode_label = if b.group_mode == "roundtable" {
                    "模式：圆桌讨论"
                } else {
                    "模式：智能调度"
                };
                div()
                    .w_full()
                    .px_6()
                    .py_2()
                    .bg(p.surface_subtle)
                    .border_b_1()
                    .border_color(p.border)
                    .flex_shrink_0()
                    .flex()
                    .items_center()
                    .justify_between()
                    .child({
                        let key = resolve_icon_key(&b.avatar, &b.role_desc, &b.title);
                        div()
                            .flex()
                            .items_center()
                            .gap_2p5()
                            .child(if is_group {
                                div()
                                    .size(px(28.))
                                    .rounded(px(8.))
                                    .bg(p.accent_soft)
                                    .border_1()
                                    .border_color(Hsla::from(p.accent))
                                    .flex()
                                    .items_center()
                                    .justify_center()
                                    .text_size(px(12.5))
                                    .font_weight(FontWeight::BOLD)
                                    .text_color(p.accent)
                                    .child("群")
                                    .into_any_element()
                            } else {
                                bot_vector_badge(key, 28.0, p.is_dark).into_any_element()
                            })
                            .child(
                                div()
                                    .flex()
                                    .flex_col()
                                    .child(
                                        div()
                                            .text_size(px(13.5))
                                            .font_weight(FontWeight::SEMIBOLD)
                                            .text_color(p.ink)
                                            .child(b.title.clone()),
                                    )
                                    .child(
                                        div()
                                            .text_size(px(11.))
                                            .text_color(p.ink_3)
                                            .child(role_txt),
                                    ),
                            )
                    })
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap_1p5()
                            .when(is_group, |el| {
                                el.child(
                                    Button::new("group-mode-toggle")
                                        .ghost()
                                        .xsmall()
                                        .label(mode_label)
                                        .on_click(cx.listener(|this, _, _, cx| {
                                            this.toggle_active_group_mode(cx);
                                        })),
                                )
                            })
                            .when_some(grp_for_edit, |el, g| {
                                el.child(
                                    Button::new("group-edit-members")
                                        .ghost()
                                        .xsmall()
                                        .label("管理成员")
                                        .on_click(cx.listener(move |this, _, window, cx| {
                                            this.open_edit_group_modal(g.clone(), window, cx);
                                        })),
                                )
                            })
                            .when_some(master_id.filter(|_| !is_group), |el, mid| {
                                el.child(
                                    Button::new("back-to-yuki-master")
                                        .ghost()
                                        .xsmall()
                                        .label("回到 ❄ Yuki 主脑")
                                        .on_click(cx.listener(move |this, _, _, cx| {
                                            this.select_conversation(mid.clone(), cx);
                                        })),
                                )
                            }),
                    )
                    .into_any_element()
            });

                let side_thread_bar = active_bot
                    .as_ref()
                    .filter(|b| b.kind != "group")
                    .map(|b| self.render_side_thread_tabs(p, b, cx));
                let awaiting_queue_strip = self.render_awaiting_and_queue_strip(p, cx);
                let show_scroll_bottom_btn =
                    !self.messages.is_empty() && !self.is_chat_near_bottom();
                div()
                    .flex_1()
                    .min_w_0()
                    .h_full()
                    .flex()
                    .flex_col()
                    .when_some(worker_header, |el, h| el.child(h))
                    .when_some(side_thread_bar, |el, bar| el.child(bar))
                    .child(
                        div()
                            .flex_1()
                            .min_h_0()
                            .w_full()
                            .relative()
                            .child(
                                div()
                                    .size_full()
                                    .child(main_stream)
                                    .with_animation(
                                        ElementId::NamedInteger(
                                            "conv-stream-in".into(),
                                            self.conv_seq,
                                        ),
                                        Animation::new(Duration::from_millis(160))
                                            .with_easing(ease_enter),
                                        |el, d| el.pt(px(8.0 * (1.0 - d))).opacity(0.25 + 0.75 * d),
                                    ),
                            )
                            .when(show_scroll_bottom_btn, |el| {
                                el.child(
                                    div()
                                        .id("chat-jump-bottom-btn")
                                        .absolute()
                                        .bottom_3()
                                        .right_8()
                                        .px_3()
                                        .py_1p5()
                                        .rounded(px(99.))
                                        .bg(p.card_bg)
                                        .border_1()
                                        .border_color(p.border_strong)
                                        .shadow_md()
                                        .cursor_pointer()
                                        .hover(|s| {
                                            s.bg(p.layer).border_color(Hsla::from(p.accent))
                                        })
                                        .flex()
                                        .items_center()
                                        .gap_1p5()
                                        .on_click(cx.listener(|this, _, _, cx| {
                                            this.smooth_jump_to_bottom(cx);
                                        }))
                                        .child(
                                            div()
                                                .text_size(px(12.))
                                                .font_weight(FontWeight::BOLD)
                                                .text_color(p.accent)
                                                .child("↓"),
                                        )
                                        .child(
                                            div()
                                                .text_size(px(12.))
                                                .font_weight(FontWeight::MEDIUM)
                                                .text_color(p.ink)
                                                .child("回到最新"),
                                        ),
                                )
                            }),
                    )
                    .when_some(awaiting_queue_strip, |el, strip| el.child(strip))
                    .child(composer)
            })
            .when_some(
                {
                    let target_w = if self.side_panel.is_some() { 368.0 } else { 0.0 };
                    let panel_w = animate_f32(
                        "yuki-side-panel-w",
                        target_w,
                        220,
                        ease_move,
                        false,
                        window,
                        cx,
                    );
                    if panel_w > 6.0 {
                        self.side_panel
                            .as_ref()
                            .map(|sp| self.render_teammate_side_panel(p, sp, panel_w, cx))
                    } else {
                        None
                    }
                },
                |el, panel| el.child(panel),
            )
    }

    // ── 4. Workspace IDE Page ───────────────────────────────────────────────

    fn render_workspace_page(
        &self,
        p: &ArgusPalette,
        _window: &mut Window,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        div()
            .size_full()
            .p_5()
            .flex()
            .flex_col()
            .gap_3()
            .child(
                div()
                    .flex()
                    .items_center()
                    .justify_between()
                    .child(
                        div()
                            .flex()
                            .flex_col()
                            .child(
                                div()
                                    .text_size(px(18.))
                                    .font_weight(FontWeight::SEMIBOLD)
                                    .child("Yuki 专属工作区"),
                            )
                            .child(
                                div()
                                    .text_size(px(12.))
                                    .text_color(p.ink_2)
                                    .child("与 Yuki 和后台子智能体实时共享（SOUL.md / USER.md / notes / reports）"),
                            ),
                    )
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap_2()
                            .child(div().w(px(230.)).child(Input::new(&self.ws_new_path_input)))
                            .child(
                                Button::new("ws-create-btn")
                                    .primary()
                                    .small()
                                    .label("新建文件")
                                    .on_click(cx.listener(|this, _, window, cx| {
                                        this.create_workspace_file(window, cx);
                                    })),
                            )
                            .child(
                                Button::new("ws-refresh-btn")
                                    .ghost()
                                    .small()
                                    .label("刷新")
                                    .on_click(cx.listener(|this, _, window, cx| {
                                        this.refresh_workspace(Some(window), cx);
                                    })),
                            ),
                    ),
            )
            .child(
                div()
                    .flex_1()
                    .min_h_0()
                    .flex()
                    .gap_3()
                    .child(
                        div()
                            .id("ws-files-scroll")
                            .w(px(260.))
                            .h_full()
                            .overflow_y_scroll()
                            .rounded(px(8.))
                            .bg(p.card_bg)
                            .border_1()
                            .border_color(p.border)
                            .p_2()
                            .child(
                                div()
                                    .w_full()
                                    .flex()
                                    .flex_col()
                                    .gap_1()
                                    .flex_shrink_0()
                                    .children(self.ws_files.iter().enumerate().map(|(i, f)| {
                                        let active =
                                            self.ws_active_path.as_deref() == Some(f.path.as_str());
                                        let fp = f.path.clone();
                                        let hbg = p.hover;
                                        let abg = p.accent_soft;
                                        div()
                                            .id(("ws-file", i))
                                            .w_full()
                                            .flex_shrink_0()
                                            .px_2p5()
                                            .py_2()
                                            .rounded(px(6.))
                                            .cursor_pointer()
                                            .bg(if active { abg } else { Hsla::transparent_black() })
                                            .hover(move |s| s.bg(if active { abg } else { hbg }))
                                            .flex()
                                            .items_center()
                                            .justify_between()
                                            .on_click(cx.listener(move |this, _, window, cx| {
                                                this.open_workspace_file(fp.clone(), window, cx);
                                            }))
                                            .child(
                                                div()
                                                    .text_size(px(12.5))
                                                    .text_color(if active { p.accent } else { p.ink })
                                                    .child(f.path.clone()),
                                            )
                                            .child(
                                                div()
                                                    .text_size(px(11.))
                                                    .text_color(p.ink_3)
                                                    .child(format!("{}B", f.size)),
                                            )
                                    })),
                            ),
                    )
                    .child(
                        div()
                            .flex_1()
                            .min_w_0()
                            .h_full()
                            .rounded(px(8.))
                            .bg(p.card_bg)
                            .border_1()
                            .border_color(p.border)
                            .p_3()
                            .flex()
                            .flex_col()
                            .gap_2p5()
                            .child(
                                div()
                                    .flex()
                                    .items_center()
                                    .justify_between()
                                    .child(
                                        div()
                                            .text_size(px(13.))
                                            .font_weight(FontWeight::SEMIBOLD)
                                            .text_color(p.accent)
                                            .child(
                                                self.ws_active_path
                                                    .clone()
                                                    .unwrap_or_else(|| "请选择左侧文件".into()),
                                            ),
                                    )
                                    .child(
                                        div()
                                            .flex()
                                            .gap_2()
                                            .child(
                                                Button::new("ws-save-btn")
                                                    .primary()
                                                    .xsmall()
                                                    .label("保存文件")
                                                    .on_click(cx.listener(|this, _, _, cx| {
                                                        this.save_workspace_file(cx);
                                                    })),
                                            )
                                            .child(
                                                Button::new("ws-del-btn")
                                                    .danger()
                                                    .xsmall()
                                                    .label("删除")
                                                    .on_click(cx.listener(|this, _, window, cx| {
                                                        this.delete_workspace_file(window, cx);
                                                    })),
                                            ),
                                    ),
                            )
                            .child(div().flex_1().min_h_0().child(Textarea::new(&self.ws_editor))),
                    ),
            )
    }

    // ── 5. Memory Vault Page ────────────────────────────────────────────────

    fn render_memories_page(
        &self,
        p: &ArgusPalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        div()
            .size_full()
            .p_5()
            .flex()
            .flex_col()
            .gap_3()
            .child(
                div()
                    .flex()
                    .items_center()
                    .justify_between()
                    .child(
                        div()
                            .flex()
                            .flex_col()
                            .child(
                                div()
                                    .text_size(px(18.))
                                    .font_weight(FontWeight::SEMIBOLD)
                                    .child("记忆系统"),
                            )
                            .child(
                                div()
                                    .text_size(px(12.))
                                    .text_color(p.ink_2)
                                    .child("置顶（📌）的核心记忆会在每次对话与子智能体执行时自动注入"),
                            ),
                    )
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap_2()
                            .child(
                                Button::new("mem-consolidate-btn")
                                    .ghost()
                                    .small()
                                    .label("整理合并")
                                    .on_click(cx.listener(|this, _, _, cx| {
                                        this.consolidate_memories_now(cx);
                                    })),
                            )
                            .child(div().w(px(240.)).child(Input::new(&self.mem_search_input))),
                    ),
            )
            .child(
                div()
                    .rounded(px(8.))
                    .bg(p.card_bg)
                    .border_1()
                    .border_color(p.border)
                    .p_3()
                    .flex()
                    .items_center()
                    .gap_2()
                    .child(div().w(px(180.)).child(Input::new(&self.mem_title_input)))
                    .child(div().flex_1().child(Input::new(&self.mem_content_input)))
                    .child(
                        Button::new("mem-pin-toggle")
                            .ghost()
                            .small()
                            .label(if self.mem_pinned_new { "📌 置顶" } else { "普通" })
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.mem_pinned_new = !this.mem_pinned_new;
                                cx.notify();
                            })),
                    )
                    .child(
                        Button::new("mem-add-btn")
                            .primary()
                            .small()
                            .label("写入记忆")
                            .on_click(cx.listener(|this, _, window, cx| {
                                this.add_memory(window, cx);
                            })),
                    ),
            )
            .child(
                div()
                    .id("mem-list-scroll")
                    .flex_1()
                    .min_h_0()
                    .overflow_y_scroll()
                    .child(
                        div()
                            .w_full()
                            .flex()
                            .flex_col()
                            .gap_2()
                            .flex_shrink_0()
                            .children(self.memories.iter().enumerate().map(|(i, m)| {
                                let mid = m.id.clone();
                                let mid_del = m.id.clone();
                                let next_pin = !m.pinned;
                                div()
                                    .id(("mem-card", i))
                                    .w_full()
                                    .flex_shrink_0()
                                    .rounded(px(8.))
                                    .bg(p.card_bg)
                                    .border_1()
                                    .border_color(if m.pinned {
                                        Hsla::from(p.accent)
                                    } else {
                                        p.border
                                    })
                                    .p_3()
                                    .flex()
                                    .items_start()
                                    .justify_between()
                                    .gap_3()
                                    .child(
                                        div()
                                            .flex_1()
                                            .min_w_0()
                                            .flex()
                                            .flex_col()
                                            .gap_1()
                                            .child(
                                                div()
                                                    .flex()
                                                    .items_center()
                                                    .gap_2()
                                                    .child(
                                                        div()
                                                            .text_size(px(13.5))
                                                            .font_weight(FontWeight::SEMIBOLD)
                                                            .text_color(p.ink)
                                                            .child(if m.pinned {
                                                                format!("📌 {}", m.title)
                                                            } else {
                                                                m.title.clone()
                                                            }),
                                                    )
                                                    .child(
                                                        div()
                                                            .px_1p5()
                                                            .py_0p5()
                                                            .rounded(px(99.))
                                                            .bg(p.accent_soft)
                                                            .text_size(px(10.5))
                                                            .text_color(p.accent)
                                                            .child(m.category.clone()),
                                                    ),
                                            )
                                            .child(
                                                div()
                                                    .text_size(px(13.))
                                                    .text_color(p.ink_2)
                                                    .child(m.content.clone()),
                                            ),
                                    )
                                    .child(
                                        div()
                                            .flex_shrink_0()
                                            .flex()
                                            .gap_1p5()
                                            .child(
                                                Button::new(("mem-pin", i))
                                                    .ghost()
                                                    .xsmall()
                                                    .label(if m.pinned { "取消置顶" } else { "置顶" })
                                                    .on_click(cx.listener(move |this, _, _, cx| {
                                                        this.toggle_pin_memory(mid.clone(), next_pin, cx);
                                                    })),
                                            )
                                            .child(
                                                Button::new(("mem-del", i))
                                                    .danger()
                                                    .xsmall()
                                                    .label("删除")
                                                    .on_click(cx.listener(move |this, _, _, cx| {
                                                        this.delete_memory(mid_del.clone(), cx);
                                                    })),
                                            ),
                                    )
                            })),
                    ),
            )
    }

    // ── 6. Background Subagents Page (OpenBot UiBlockCard 4-Axis Collapsible Cards) ──

    fn render_subagents_page(
        &self,
        p: &ArgusPalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        if let Some(sel_id) = self.selected_task_id.as_deref() {
            if let Some(t) = self.tasks.iter().find(|x| x.id == sel_id).cloned() {
                let tid = t.id.clone();
                let tid_retry = t.id.clone();
                let tid_instr = t.id.clone();
                let running = matches!(t.status.as_str(), "running" | "queued" | "pending");
                let bot_name = self.resolve_task_bot_name(&t);
                let bot_conv_id = self.resolve_task_bot_conv_id(&t);
                let has_side_conv = !t.thread_conv_id.is_empty() || !bot_conv_id.is_empty();
                let t_for_side = t.clone();
                let delivery_failed = t.delivery_status == "failed";
                let report_path = t.report_path.clone();
                let copy_text = if t.result.is_empty() {
                    t.goal.clone()
                } else {
                    t.result.clone()
                };

                return div()
                    .size_full()
                    .p_5()
                    .flex()
                    .flex_col()
                    .gap_3()
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .justify_between()
                            .gap_3()
                            .child(
                                div()
                                    .flex_1()
                                    .min_w_0()
                                    .flex()
                                    .flex_wrap()
                                    .items_center()
                                    .gap_2()
                                    .child(
                                        Button::new("task-back-btn")
                                            .ghost()
                                            .small()
                                            .label("← 返回列表")
                                            .on_click(cx.listener(|this, _, _, cx| {
                                                this.selected_task_id = None;
                                                this.page_seq = this.page_seq.wrapping_add(1);
                                                cx.notify();
                                            })),
                                    )
                                    .when(running, |el| {
                                        el.child(snowflake_emblem(
                                            "task-detail-snow",
                                            18.0,
                                            p.ink,
                                            p.accent,
                                            p.window_bg,
                                            true,
                                        ))
                                    })
                                    .child(
                                        div()
                                            .px_2()
                                            .py_0p5()
                                            .rounded(px(99.))
                                            .bg(p.layer_strong)
                                            .text_size(px(11.))
                                            .font_weight(FontWeight::MEDIUM)
                                            .text_color(p.ink_2)
                                            .child(bot_name),
                                    )
                                    .child(
                                        div()
                                            .text_size(px(17.))
                                            .font_weight(FontWeight::SEMIBOLD)
                                            .text_color(p.ink)
                                            .child(t.title.clone()),
                                    )
                                    .child(self.render_four_axis_badges(
                                        p,
                                        &t.status,
                                        &t.outcome,
                                        &t.verification_status,
                                        &t.delivery_status,
                                    )),
                            )
                            .child(
                                div()
                                    .flex_shrink_0()
                                    .flex()
                                    .items_center()
                                    .gap_1p5()
                                    .when(has_side_conv, |el| {
                                        el.child(
                                            Button::new("task-detail-side")
                                                .ghost()
                                                .small()
                                                .label("并排查看")
                                                .on_click(cx.listener(move |this, _, _, cx| {
                                                    this.open_side_panel_for_task(
                                                        t_for_side.clone(),
                                                        true,
                                                        cx,
                                                    );
                                                })),
                                        )
                                    })
                                    .when(delivery_failed, |el| {
                                        el.child(
                                            Button::new("task-detail-retry-report")
                                                .primary()
                                                .small()
                                                .label("仅补发汇报")
                                                .on_click(cx.listener(move |this, _, _, cx| {
                                                    this.retry_task_report(tid_retry.clone(), cx);
                                                })),
                                        )
                                    })
                                    .child(
                                        Button::new("task-detail-copy")
                                            .ghost()
                                            .small()
                                            .label("复制全文")
                                            .on_click(move |_, _, cx| {
                                                cx.write_to_clipboard(ClipboardItem::new_string(
                                                    copy_text.clone(),
                                                ));
                                            }),
                                    )
                                    .child(
                                        Button::new("task-detail-del")
                                            .danger()
                                            .small()
                                            .label("删除")
                                            .on_click(cx.listener(move |this, _, _, cx| {
                                                this.delete_task(tid.clone(), cx);
                                            })),
                                    ),
                            ),
                    )
                    .when(running, |el| {
                        el.child(progress_sweep_bar("task-detail-sweep", p.accent))
                    })
                    .child(
                        div()
                            .id("task-detail-scroll")
                            .flex_1()
                            .min_h_0()
                            .overflow_y_scroll()
                            .child(
                                div()
                                    .w_full()
                                    .max_w(px(920.))
                                    .flex()
                                    .flex_col()
                                    .gap_3()
                                    .flex_shrink_0()
                                    .when(
                                        !t.verification_reason.is_empty()
                                            || !t.failure_reason.is_empty()
                                            || !t.delivery_error.is_empty()
                                            || !report_path.is_empty()
                                            || t.task_version > 0
                                            || t.instruction_version > 0,
                                        |el| {
                                            let rp_open = report_path.clone();
                                            el.child(
                                                div()
                                                    .w_full()
                                                    .flex_shrink_0()
                                                    .rounded(px(8.))
                                                    .bg(p.card_bg)
                                                    .border_1()
                                                    .border_color(p.border)
                                                    .p_3()
                                                    .flex()
                                                    .flex_col()
                                                    .gap_1p5()
                                                    .when(
                                                        t.task_version > 0
                                                            || t.instruction_version > 0,
                                                        |bx| {
                                                            bx.child(
                                                                div()
                                                                    .text_size(px(11.))
                                                                    .text_color(p.ink_3)
                                                                    .child(format!(
                                                                        "任务版本 v{} · 指令版本 v{}",
                                                                        t.task_version.max(1),
                                                                        t.instruction_version
                                                                    )),
                                                            )
                                                        },
                                                    )
                                                    .when(!t.verification_reason.is_empty(), |bx| {
                                                        bx.child(
                                                            div()
                                                                .text_size(px(12.))
                                                                .text_color(p.ink_2)
                                                                .child(format!(
                                                                    "核验说明：{}",
                                                                    t.verification_reason
                                                                )),
                                                        )
                                                    })
                                                    .when(!t.failure_reason.is_empty(), |bx| {
                                                        bx.child(
                                                            div()
                                                                .text_size(px(12.))
                                                                .text_color(p.danger)
                                                                .child(format!(
                                                                    "失败原因：{}",
                                                                    t.failure_reason
                                                                )),
                                                        )
                                                    })
                                                    .when(!t.delivery_error.is_empty(), |bx| {
                                                        bx.child(
                                                            div()
                                                                .text_size(px(12.))
                                                                .text_color(p.danger)
                                                                .child(format!(
                                                                    "汇报投递错误：{}",
                                                                    t.delivery_error
                                                                )),
                                                        )
                                                    })
                                                    .when(!rp_open.is_empty(), |bx| {
                                                        let rp_label = rp_open.clone();
                                                        bx.child(
                                                            div()
                                                                .flex()
                                                                .items_center()
                                                                .gap_2()
                                                                .child(
                                                                    div()
                                                                        .text_size(px(12.))
                                                                        .text_color(p.ink_2)
                                                                        .child(format!(
                                                                            "报告归档：{rp_label}"
                                                                        )),
                                                                )
                                                                .child(
                                                                    Button::new("task-det-open-rp")
                                                                        .ghost()
                                                                        .xsmall()
                                                                        .label("在工作区打开")
                                                                        .on_click(cx.listener(
                                                                            move |this, _, window, cx| {
                                                                                this.open_report_in_workspace(
                                                                                    rp_open.clone(),
                                                                                    window,
                                                                                    cx,
                                                                                );
                                                                            },
                                                                        )),
                                                                ),
                                                        )
                                                    }),
                                            )
                                        },
                                    )
                                    .when(running, |el| {
                                        el.child(
                                            div()
                                                .w_full()
                                                .flex_shrink_0()
                                                .rounded(px(8.))
                                                .bg(p.card_bg)
                                                .border_1()
                                                .border_color(p.border)
                                                .p_2p5()
                                                .flex()
                                                .items_center()
                                                .gap_2()
                                                .child(
                                                    div()
                                                        .flex_1()
                                                        .child(Input::new(&self.task_detail_instr_input)),
                                                )
                                                .child(
                                                    Button::new("task-det-send-instr")
                                                        .primary()
                                                        .small()
                                                        .label("追加指令")
                                                        .on_click(cx.listener(
                                                            move |this, _, window, cx| {
                                                                this.send_task_detail_instruction(
                                                                    tid_instr.clone(),
                                                                    window,
                                                                    cx,
                                                                );
                                                            },
                                                        )),
                                                ),
                                        )
                                    })
                                    .child(
                                        div()
                                            .w_full()
                                            .flex_shrink_0()
                                            .rounded(px(8.))
                                            .bg(p.layer)
                                            .border_1()
                                            .border_color(p.border)
                                            .p_3()
                                            .flex()
                                            .flex_col()
                                            .gap_1()
                                            .child(
                                                div()
                                                    .text_size(px(11.5))
                                                    .font_weight(FontWeight::SEMIBOLD)
                                                    .text_color(p.ink_2)
                                                    .child("任务目标"),
                                            )
                                            .child(
                                                div()
                                                    .text_size(px(13.))
                                                    .line_height(px(20.))
                                                    .text_color(p.ink)
                                                    .child(t.goal.clone()),
                                            ),
                                    )
                                    .child(
                                        div()
                                            .w_full()
                                            .flex_shrink_0()
                                            .rounded(px(8.))
                                            .bg(p.card_bg)
                                            .border_1()
                                            .border_color(p.border)
                                            .p_4()
                                            .flex()
                                            .flex_col()
                                            .gap_2()
                                            .child(
                                                div()
                                                    .text_size(px(12.))
                                                    .font_weight(FontWeight::SEMIBOLD)
                                                    .text_color(p.ink_2)
                                                    .child("执行结果"),
                                            )
                                            .child(if t.result.is_empty() {
                                                div()
                                                    .text_size(px(13.))
                                                    .text_color(p.ink_3)
                                                    .child(if running {
                                                        "后台子智能体正在执行中，完成后结果会自动显示在这里并由 Yuki 接管汇报…"
                                                    } else {
                                                        "暂无输出结果"
                                                    })
                                                    .into_any_element()
                                            } else {
                                                let (sub_t, body_ss) = self.cached_markdown_parts(
                                                    &format!("task-{}", t.id),
                                                    &t.result,
                                                );
                                                render_markdown(
                                                    p,
                                                    &format!("task-{}", t.id),
                                                    sub_t,
                                                    body_ss,
                                                    &self.config.server_url,
                                                )
                                                .into_any_element()
                                            }),
                                    ),
                            ),
                    )
                    .into_any_element();
            }
        }

        div()
            .size_full()
            .p_5()
            .flex()
            .flex_col()
            .gap_3()
            .child(
                div()
                    .flex()
                    .items_center()
                    .justify_between()
                    .child(
                        div()
                            .flex()
                            .flex_col()
                            .child(
                                div()
                                    .text_size(px(18.))
                                    .font_weight(FontWeight::SEMIBOLD)
                                    .child("后台子智能体监控"),
                            )
                            .child(
                                div()
                                    .text_size(px(12.))
                                    .text_color(p.ink_2)
                                    .child("四轴状态（执行 / 结果 / 核验 / 汇报）· 已结束任务默认折叠为一行，点击展开详情"),
                            ),
                    )
                    .child(
                        Button::new("tasks-refresh-btn")
                            .ghost()
                            .small()
                            .label("刷新")
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.refresh_tasks(cx);
                            })),
                    ),
            )
            .child(
                div()
                    .rounded(px(8.))
                    .bg(p.card_bg)
                    .border_1()
                    .border_color(p.border)
                    .p_3()
                    .flex()
                    .items_center()
                    .gap_2()
                    .child(div().w(px(220.)).child(Input::new(&self.task_title_input)))
                    .child(div().flex_1().child(Input::new(&self.task_goal_input)))
                    .child(
                        Button::new("task-dispatch-btn")
                            .primary()
                            .small()
                            .label("立即派发")
                            .on_click(cx.listener(|this, _, window, cx| {
                                this.dispatch_subagent(window, cx);
                            })),
                    ),
            )
            .child(
                div()
                    .id("tasks-list-scroll")
                    .flex_1()
                    .min_h_0()
                    .overflow_y_scroll()
                    .child(
                        div()
                            .w_full()
                            .flex()
                            .flex_col()
                            .gap_1p5()
                            .flex_shrink_0()
                            .children(self.tasks.iter().enumerate().map(|(i, t)| {
                                self.render_subagent_block_card(p, i, t, cx)
                            })),
                    ),
            )
            .into_any_element()
    }

    // ── 7. Settings Page ────────────────────────────────────────────────────

    fn render_settings_page(
        &self,
        p: &ArgusPalette,
        _window: &mut Window,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let efforts = [
            ("auto", "auto（自适应 · 推荐）"),
            ("low", "low（低思考）"),
            ("medium", "medium（中等）"),
            ("high", "high（深度）"),
            ("none", "关闭"),
        ];

        div()
            .id("settings-scroll")
            .size_full()
            .overflow_y_scroll()
            .child(
                div()
                    .w_full()
                    .p_5()
                    .flex()
                    .flex_col()
                    .gap_4()
                    .child(
                        div()
                            .text_size(px(18.))
                            .font_weight(FontWeight::SEMIBOLD)
                            .child("连接、模型与思考等级设置"),
                    )
            .child(
                div()
                    .max_w(px(640.))
                    .rounded(px(8.))
                    .bg(p.card_bg)
                    .border_1()
                    .border_color(p.border)
                    .p_4()
                    .flex()
                    .flex_col()
                    .gap_3()
                    .child(
                        div()
                            .flex()
                            .flex_col()
                            .gap_1()
                            .child(div().text_size(px(12.)).text_color(p.ink_2).child("后端地址"))
                            .child(Input::new(&self.set_url_input)),
                    )
                    .child(
                        div()
                            .flex()
                            .flex_col()
                            .gap_1()
                            .child(
                                div()
                                    .text_size(px(12.))
                                    .text_color(p.ink_2)
                                    .child("APP_AUTH_TOKEN（可选）"),
                            )
                            .child(Input::new(&self.set_token_input)),
                    )
                    .child(
                        div()
                            .flex()
                            .flex_col()
                            .gap_1()
                            .child(
                                div()
                                    .text_size(px(12.))
                                    .text_color(p.ink_2)
                                    .child("默认模型（实时同步至 10400）"),
                            )
                            .child(Input::new(&self.set_model_input)),
                    )
                    .child(
                        div()
                            .flex()
                            .flex_col()
                            .gap_1p5()
                            .child(
                                div()
                                    .text_size(px(12.))
                                    .text_color(p.ink_2)
                                    .child("思考等级 (reasoning_effort)"),
                            )
                            .child(
                                div()
                                    .flex()
                                    .gap_2()
                                    .children(efforts.iter().enumerate().map(|(i, &(val, lbl))| {
                                        let active = self.set_effort == val;
                                        let val_s = val.to_string();
                                        div()
                                            .id(("eff-pill", i))
                                            .px_3()
                                            .py_1p5()
                                            .rounded(px(7.))
                                            .cursor_pointer()
                                            .bg(if active { p.accent_soft } else { p.layer })
                                            .border_1()
                                            .border_color(if active {
                                                Hsla::from(p.accent)
                                            } else {
                                                p.border
                                            })
                                            .text_size(px(12.))
                                            .text_color(if active { p.accent } else { p.ink_2 })
                                            .on_click(cx.listener(move |this, _, _, cx| {
                                                this.set_effort = val_s.clone();
                                                cx.notify();
                                            }))
                                            .child(lbl)
                                    })),
                            ),
                    )
                    .child(
                        div()
                            .flex()
                            .flex_col()
                            .gap_1p5()
                            .child(
                                div()
                                    .flex()
                                    .items_center()
                                    .justify_between()
                                    .child(
                                        div()
                                            .text_size(px(12.))
                                            .text_color(p.ink_2)
                                            .child("客户端帧率适配 (FPS)"),
                                    )
                                    .child(
                                        div()
                                            .text_size(px(11.5))
                                            .text_color(p.accent)
                                            .child(format!(
                                                "显示器 {}Hz · 实时 {} FPS",
                                                self.display_hz,
                                                self.measured_fps.max(1)
                                            )),
                                    ),
                            )
                            .child({
                                let fps_opts: [(u32, &str); 4] = [
                                    (0, "自动（跟随屏幕）"),
                                    (240, "240 FPS"),
                                    (120, "120 FPS"),
                                    (60, "60 FPS"),
                                ];
                                div()
                                    .flex()
                                    .gap_2()
                                    .children(fps_opts.iter().enumerate().map(|(i, &(val, lbl))| {
                                        let active = self.config.target_fps == val;
                                        div()
                                            .id(("fps-pill", i))
                                            .px_3()
                                            .py_1p5()
                                            .rounded(px(7.))
                                            .cursor_pointer()
                                            .bg(if active { p.accent_soft } else { p.layer })
                                            .border_1()
                                            .border_color(if active {
                                                Hsla::from(p.accent)
                                            } else {
                                                p.border
                                            })
                                            .text_size(px(12.))
                                            .text_color(if active { p.accent } else { p.ink_2 })
                                            .on_click(cx.listener(move |this, _, _, cx| {
                                                this.set_target_fps(val, cx);
                                            }))
                                            .child(lbl)
                                    }))
                            }),
                    )
                    .child(
                        div()
                            .pt_2()
                            .flex()
                            .gap_2()
                            .child(
                                Button::new("set-save-btn")
                                    .primary()
                                    .small()
                                    .label("保存并同步后端")
                                    .on_click(cx.listener(|this, _, _, cx| {
                                        this.save_all_settings(cx);
                                    })),
                            )
                            .child(
                                Button::new("set-test-btn")
                                    .ghost()
                                    .small()
                                    .label("测试连接")
                                    .on_click(cx.listener(|this, _, _, cx| {
                                        this.check_health(cx);
                                    })),
                            ),
                    ),
            )
            .child(self.render_codex_settings_card(p, cx))
            .child(self.render_pc_bridge_settings_card(p, cx))
            .child(self.render_update_settings_card(p, cx)),
        )
    }

    fn render_pc_bridge_settings_card(
        &self,
        p: &ArgusPalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let enabled = self.config.pc_bridge_enabled;
        let connected = self.is_pc_bridge_connected();
        let host = crate::pc_bridge::local_hostname();
        let status_txt = if !enabled {
            "已暂停".to_string()
        } else if connected {
            format!("已连接 · {host}")
        } else {
            "正在连接 10400…".to_string()
        };
        let status_col = if enabled && connected { p.success } else { p.ink_3 };

        div()
            .w_full()
            .max_w(px(640.))
            .p_5()
            .rounded(px(12.))
            .bg(p.card_bg)
            .border_1()
            .border_color(p.border_strong)
            .flex()
            .flex_col()
            .gap_3()
            .child(
                div()
                    .flex()
                    .items_center()
                    .justify_between()
                    .child(
                        div()
                            .text_size(px(14.))
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(p.ink)
                            .child("本机电脑访问桥接（免 SSH）"),
                    )
                    .child(
                        div()
                            .text_size(px(11.5))
                            .font_weight(FontWeight::MEDIUM)
                            .text_color(status_col)
                            .child(status_txt),
                    ),
            )
            .child(
                div()
                    .text_size(px(12.))
                    .text_color(p.ink_2)
                    .child("由桌面端直接与 10400 保持反向通道：授权 Yuki 与子机器人读写本机文件、静默执行 PowerShell、截取当前屏幕与打开软件/网页。"),
            )
            .child(
                div()
                    .flex()
                    .gap_2()
                    .child(
                        Button::new("pc-bridge-toggle")
                            .primary()
                            .small()
                            .label(if enabled {
                                "暂停本机访问"
                            } else {
                                "开启本机访问"
                            })
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.toggle_pc_bridge(cx);
                            })),
                    ),
            )
    }

    fn render_codex_settings_card(
        &self,
        p: &ArgusPalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let cs = &self.codex_status;
        let is_codex = self.set_engine_mode != "api";
        let status_label = if cs.logged_in {
            format!("已登录 · {}", if cs.version.is_empty() { "Codex CLI" } else { &cs.version })
        } else if cs.login_in_progress {
            "等待浏览器设备码授权中…".to_string()
        } else if cs.installed {
            format!("未登录 · {}", if cs.version.is_empty() { "Codex CLI" } else { &cs.version })
        } else {
            "未检测到 Codex CLI".to_string()
        };
        let status_col = if cs.logged_in { p.success } else { p.ink_3 };
        let url_open = cs.verification_url.clone();
        let code_copy = cs.user_code.clone();

        div()
            .w_full()
            .max_w(px(640.))
            .p_5()
            .rounded(px(12.))
            .bg(p.card_bg)
            .border_1()
            .border_color(p.border_strong)
            .flex()
            .flex_col()
            .gap_3()
            .child(
                div()
                    .flex()
                    .items_center()
                    .justify_between()
                    .child(
                        div()
                            .text_size(px(14.))
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(p.ink)
                            .child("推理引擎 · 10400 原生 Codex（OpenClaw 模式）"),
                    )
                    .child(
                        div()
                            .text_size(px(11.5))
                            .font_weight(FontWeight::MEDIUM)
                            .text_color(status_col)
                            .child(status_label),
                    ),
            )
            .child({
                let modes: [(&str, &str); 2] = [
                    ("codex", "Codex 原生引擎（推荐）"),
                    ("api", "SenMaaS API"),
                ];
                div()
                    .flex()
                    .gap_2()
                    .children(modes.iter().enumerate().map(|(i, &(val, lbl))| {
                        let active = (val == "codex" && is_codex) || (val == "api" && !is_codex);
                        let mode_s = val.to_string();
                        div()
                            .id(("eng-pill", i))
                            .px_3()
                            .py_1p5()
                            .rounded(px(7.))
                            .cursor_pointer()
                            .bg(if active { p.accent_soft } else { p.layer })
                            .border_1()
                            .border_color(if active {
                                Hsla::from(p.accent)
                            } else {
                                p.border
                            })
                            .text_size(px(12.))
                            .text_color(if active { p.accent } else { p.ink_2 })
                            .on_click(cx.listener(move |this, _, _, cx| {
                                this.switch_engine_mode(mode_s.clone(), cx);
                            }))
                            .child(lbl)
                    }))
            })
            .when(!cs.user_code.is_empty() && !cs.logged_in, |el| {
                let u_clone = url_open.clone();
                let c_clone = code_copy.clone();
                el.child(
                    div()
                        .p_3()
                        .rounded(px(8.))
                        .bg(p.layer)
                        .border_1()
                        .border_color(Hsla::from(p.accent))
                        .flex()
                        .flex_col()
                        .gap_2()
                        .child(
                            div()
                                .text_size(px(12.))
                                .text_color(p.ink_2)
                                .child("请在浏览器打开验证页面并输入设备码："),
                        )
                        .child(
                            div()
                                .flex()
                                .items_center()
                                .gap_3()
                                .child(
                                    div()
                                        .px_3()
                                        .py_1()
                                        .rounded(px(6.))
                                        .bg(p.card_bg)
                                        .text_size(px(16.))
                                        .font_weight(FontWeight::BOLD)
                                        .text_color(p.accent)
                                        .child(cs.user_code.clone()),
                                )
                                .child(
                                    Button::new("codex-copy-code")
                                        .ghost()
                                        .xsmall()
                                        .label("复制设备码")
                                        .on_click(move |_, _, cx| {
                                            cx.write_to_clipboard(ClipboardItem::new_string(
                                                c_clone.clone(),
                                            ));
                                        }),
                                )
                                .when(!u_clone.is_empty(), |row| {
                                    row.child(
                                        Button::new("codex-open-url")
                                            .primary()
                                            .xsmall()
                                            .label("打开授权页面")
                                            .on_click(move |_, _, _| {
                                                crate::platform::open_url_native(&u_clone);
                                            }),
                                    )
                                }),
                        ),
                )
            })
            .child(
                div()
                    .flex()
                    .gap_2()
                    .when(!cs.logged_in, |el| {
                        el.child(
                            Button::new("codex-login-btn")
                                .primary()
                                .small()
                                .label(if cs.login_in_progress {
                                    "重新获取设备码"
                                } else {
                                    "设备码登录 Codex"
                                })
                                .on_click(cx.listener(|this, _, _, cx| {
                                    this.start_codex_device_login(cx);
                                })),
                        )
                    })
                    .child(
                        Button::new("codex-refresh-btn")
                            .ghost()
                            .small()
                            .label("刷新登录状态")
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.refresh_codex_status(cx);
                            })),
                    )
                    .when(cs.logged_in, |el| {
                        el.child(
                            Button::new("codex-logout-btn")
                                .ghost()
                                .small()
                                .label("退出 Codex 登录")
                                .on_click(cx.listener(|this, _, _, cx| {
                                    this.logout_codex_account(cx);
                                })),
                        )
                    }),
            )
    }

    fn render_update_banner(
        &self,
        p: &ArgusPalette,
        cx: &mut Context<Self>,
    ) -> Option<AnyElement> {
        if self.update_dismissed {
            return None;
        }
        let (msg, can_install, is_busy) = match &self.update_status {
            UpdateStatus::Available(info) => (
                format!("发现 Yuki 新版本 v{}（GitHub Releases）", info.version),
                true,
                false,
            ),
            UpdateStatus::Downloading { info, progress } => (
                format!("正在下载 Yuki v{} 安装包（{}%）…", info.version, progress),
                false,
                true,
            ),
            UpdateStatus::Installing(s) => (s.clone(), false, true),
            _ => return None,
        };

        Some(
            div()
                .w_full()
                .px_4()
                .py_1p5()
                .bg(p.accent_soft)
                .border_b_1()
                .border_color(Hsla::from(p.accent))
                .flex()
                .items_center()
                .justify_between()
                .child(
                    div()
                        .flex()
                        .items_center()
                        .gap_2()
                        .child(snowflake_emblem(
                            "upd-banner-snow",
                            15.0,
                            p.ink,
                            p.accent,
                            p.card_bg,
                            is_busy,
                        ))
                        .child(
                            div()
                                .text_size(px(12.5))
                                .font_weight(FontWeight::MEDIUM)
                                .text_color(p.ink)
                                .child(msg),
                        ),
                )
                .child(
                    div()
                        .flex()
                        .items_center()
                        .gap_1p5()
                        .when(can_install, |el| {
                            el.child(
                                Button::new("upd-banner-install")
                                    .primary()
                                    .xsmall()
                                    .label("立即更新并重启")
                                    .on_click(cx.listener(|this, _, _, cx| {
                                        this.install_available_update(cx);
                                    })),
                            )
                        })
                        .when(!is_busy, |el| {
                            el.child(
                                Button::new("upd-banner-dismiss")
                                    .ghost()
                                    .xsmall()
                                    .label("稍后")
                                    .on_click(cx.listener(|this, _, _, cx| {
                                        this.update_dismissed = true;
                                        cx.notify();
                                    })),
                            )
                        }),
                )
                .into_any_element(),
        )
    }

    fn render_update_settings_card(
        &self,
        p: &ArgusPalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let status_text = match &self.update_status {
            UpdateStatus::Idle => format!("当前版本 v{CURRENT_VERSION} · 自动检查 GitHub Releases (ALiingg/Yuki)"),
            UpdateStatus::Checking => "正在检查 GitHub 最新版本…".to_string(),
            UpdateStatus::UpToDate => format!("当前 v{CURRENT_VERSION} 已是最新版本"),
            UpdateStatus::Available(info) => format!("发现新版本 v{}（{}）", info.version, info.asset_name),
            UpdateStatus::Downloading { info, progress } => {
                format!("正在下载 v{}（{}%）…", info.version, progress)
            }
            UpdateStatus::Installing(s) => s.clone(),
            UpdateStatus::Error(e) => e.clone(),
        };
        let can_install = matches!(self.update_status, UpdateStatus::Available(_));
        let is_busy = matches!(
            self.update_status,
            UpdateStatus::Checking | UpdateStatus::Downloading { .. } | UpdateStatus::Installing(_)
        );

        div()
            .w_full()
            .max_w(px(680.))
            .p_4()
            .rounded(px(8.))
            .bg(p.card_bg)
            .border_1()
            .border_color(p.border)
            .flex()
            .flex_col()
            .gap_3()
            .child(
                div()
                    .flex()
                    .items_center()
                    .justify_between()
                    .child(
                        div()
                            .flex()
                            .flex_col()
                            .gap_0p5()
                            .child(
                                div()
                                    .text_size(px(14.))
                                    .font_weight(FontWeight::SEMIBOLD)
                                    .text_color(p.ink)
                                    .child(format!("版本与自动更新 · v{CURRENT_VERSION}")),
                            )
                            .child(
                                div()
                                    .text_size(px(12.))
                                    .text_color(p.ink_2)
                                    .child(status_text),
                            ),
                    )
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap_2()
                            .when(can_install, |el| {
                                el.child(
                                    Button::new("set-upd-install")
                                        .primary()
                                        .small()
                                        .label("立即下载并更新")
                                        .on_click(cx.listener(|this, _, _, cx| {
                                            this.install_available_update(cx);
                                        })),
                                )
                            })
                            .when(!can_install && !is_busy, |el| {
                                el.child(
                                    Button::new("set-upd-check")
                                        .ghost()
                                        .small()
                                        .label("检查更新")
                                        .on_click(cx.listener(|this, _, _, cx| {
                                            this.check_for_updates(false, cx);
                                        })),
                                )
                            })
                            .child(
                                Button::new("set-upd-gh")
                                    .ghost()
                                    .small()
                                    .label("GitHub Releases")
                                    .on_click(|_, _, _| {
                                        crate::platform::open_url_native(REPO_URL);
                                    }),
                            ),
                    ),
            )
    }
}

// ── Antigravity-Style Collapsible Execution Trace + Message Row Renderer ──

impl YukiDesktopApp {
    fn render_execution_trace(
        &self,
        p: &ArgusPalette,
        idx: usize,
        trace_key: String,
        steps: &[String],
        live_status: Option<&str>,
        is_live: bool,
        elapsed_secs: Option<u64>,
        worker_icon_key: Option<&'static str>,
        bot_name: &str,
        cx: &mut Context<Self>,
    ) -> AnyElement {
        let expanded = self.is_trace_expanded(&trace_key, is_live);
        let accent_col = worker_icon_key
            .map(|k| icon_color(k, p.is_dark))
            .unwrap_or(p.accent);

        let header_icon = if is_live {
            match worker_icon_key {
                Some(k) => bot_vector_badge_animated(("trace-live-b", idx), k, 18.0, p.is_dark, true),
                None => snowflake_emblem(("trace-live-s", idx), 18.0, p.ink, p.accent, p.window_bg, true),
            }
        } else {
            match worker_icon_key {
                Some(k) => bot_vector_icon(k, 14.0, p.is_dark),
                None => snowflake_emblem(("trace-done-s", idx), 14.0, p.ink_2, p.success, p.window_bg, false),
            }
        };

        let step_count = steps.len();
        let time_suffix = elapsed_secs
            .filter(|&s| s > 0)
            .map(|s| format!("  {s}s"))
            .unwrap_or_default();
        let chevron = if expanded { "⌄" } else { "›" };

        let header_label = if is_live {
            if step_count > 0 {
                format!("{bot_name} Thinking · {step_count} 步{time_suffix}")
            } else {
                format!("{bot_name} Thinking{time_suffix}")
            }
        } else if step_count > 1 {
            format!("已完成执行 · {step_count} 个步骤")
        } else if let Some(only) = steps.first() {
            only.clone()
        } else {
            "已思考".to_string()
        };

        let mut display_lines: Vec<String> = steps.to_vec();
        if is_live {
            if let Some(ls) = live_status {
                let ls_t = ls.trim();
                if !ls_t.is_empty() && display_lines.last().map(|s| s.as_str()) != Some(ls_t) {
                    display_lines.push(ls_t.to_string());
                }
            }
        }

        let toggle_key = trace_key.clone();
        let mut block = div()
            .id(("trace-blk", idx))
            .w_full()
            .mb_2()
            .flex()
            .flex_col()
            .gap_1()
            .child(
                div()
                    .id(("trace-hdr", idx))
                    .px_2()
                    .py_1()
                    .rounded(px(8.))
                    .cursor_pointer()
                    .hover(|s| s.bg(p.layer))
                    .flex()
                    .items_center()
                    .gap_2()
                    .on_click(cx.listener(move |this, _, _, cx| {
                        this.toggle_trace(toggle_key.clone(), is_live, cx);
                    }))
                    .child(header_icon)
                    .child(
                        div()
                            .text_size(px(12.5))
                            .font_weight(if is_live {
                                FontWeight::MEDIUM
                            } else {
                                FontWeight::NORMAL
                            })
                            .text_color(if is_live { p.ink_2 } else { p.ink_3 })
                            .child(header_label),
                    )
                    .child(
                        div()
                            .text_size(px(12.))
                            .text_color(p.ink_3)
                            .child(chevron),
                    ),
            );

        if expanded && (!display_lines.is_empty() || is_live) {
            let mut list_col = div()
                .w_full()
                .ml_2()
                .pl_3()
                .py_0p5()
                .border_l_2()
                .border_color(if is_live {
                    Hsla::from(accent_col).opacity(0.45)
                } else {
                    p.border
                })
                .flex()
                .flex_col()
                .gap_1p5();

            let total_lines = display_lines.len();
            for (li, line) in display_lines.into_iter().enumerate() {
                let is_last_live = is_live && li + 1 == total_lines;
                let line_color = if line.contains("✗") {
                    Hsla::from(p.danger)
                } else if line.starts_with("Verified ✓") {
                    Hsla::from(p.success)
                } else if is_last_live {
                    Hsla::from(p.ink)
                } else {
                    Hsla::from(p.ink_2)
                };
                list_col = list_col.child(
                    div()
                        .w_full()
                        .text_size(px(12.))
                        .line_height(px(17.))
                        .text_color(line_color)
                        .child(line),
                );
            }

            if is_live {
                list_col = list_col.child(
                    div()
                        .text_size(px(12.))
                        .text_color(p.ink_3)
                        .child("Thinking…"),
                );
            }
            block = block.child(list_col);
        }

        block.into_any_element()
    }

    fn render_message_row(
        &self,
        p: &ArgusPalette,
        idx: usize,
        m: &crate::api::MessageItem,
        is_active_stream: bool,
        live_status: Option<&str>,
        elapsed_secs: Option<u64>,
        worker_icon_key: Option<&'static str>,
        bot_name: &str,
        cx: &mut Context<Self>,
    ) -> AnyElement {
        let is_user = m.role == "user";
        let cached_img = m
            .image_url
            .as_deref()
            .and_then(|u| self.image_cache.get(u))
            .cloned();

        if is_user {
            let user_copy = m.content.clone();
            return div()
                .id(("msg-u", idx))
                .w_full()
                .max_w(px(860.))
                .mx_auto()
                .flex_shrink_0()
                .flex()
                .flex_col()
                .items_end()
                .gap_1()
                .child(
                    div()
                        .max_w(px(620.))
                        .px_4()
                        .py_2p5()
                        .rounded(px(14.))
                        .bg(p.user_bubble)
                        .border_1()
                        .border_color(p.border_strong)
                        .flex()
                        .flex_col()
                        .gap_2()
                        .when_some(cached_img, |el, im| {
                            el.child(
                                img(im)
                                    .max_w(px(320.))
                                    .max_h(px(220.))
                                    .rounded(px(10.)),
                            )
                        })
                        .when(!m.content.is_empty(), |el| {
                            let plain_ss = self.cached_plain_html(&m.id, &m.content);
                            el.child(render_selectable_plain(
                                p,
                                SharedString::from(format!("u-{}", m.id)),
                                plain_ss,
                            ))
                        }),
                )
                .when(!m.content.is_empty(), |el| {
                    el.child(
                        Button::new(("msg-u-copy", idx))
                            .ghost()
                            .xsmall()
                            .label("复制")
                            .on_click(move |_, _, cx| {
                                cx.write_to_clipboard(ClipboardItem::new_string(user_copy.clone()));
                            }),
                    )
                })
                .into_any_element();
        }

        let show_trace = is_active_stream || live_status.is_some() || !m.tool_events.is_empty();
        let mut col = div()
            .id(("msg-a", idx))
            .w_full()
            .max_w(px(860.))
            .mx_auto()
            .flex_shrink_0()
            .flex()
            .flex_col()
            .items_start();

        if !m.sender_name.is_empty() {
            let is_yuki_sender = m.sender_avatar == "snowflake" || m.sender_id == "yuki-master";
            col = col.child(
                div()
                    .mb_1()
                    .flex()
                    .items_center()
                    .gap_2()
                    .child(if is_yuki_sender {
                        div()
                            .size(px(22.))
                            .rounded(px(99.))
                            .bg(p.accent_soft)
                            .border_1()
                            .border_color(Hsla::from(p.accent))
                            .flex()
                            .items_center()
                            .justify_center()
                            .child(snowflake_emblem(
                                ("msg-sender-snow", idx),
                                13.0,
                                p.ink,
                                p.accent,
                                p.card_bg,
                                is_active_stream,
                            ))
                            .into_any_element()
                    } else {
                        let key = resolve_icon_key(&m.sender_avatar, &m.sender_role, &m.sender_name);
                        bot_vector_badge(key, 22.0, p.is_dark).into_any_element()
                    })
                    .child(
                        div()
                            .text_size(px(12.5))
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(p.ink)
                            .child(m.sender_name.clone()),
                    )
                    .when(!m.sender_role.is_empty(), |el| {
                        el.child(
                            div()
                                .text_size(px(11.))
                                .text_color(p.ink_3)
                                .child(m.sender_role.clone()),
                        )
                    }),
            );
        }

        if show_trace {
            let trace_is_live = is_active_stream && (live_status.is_some() || m.content.is_empty());
            col = col.child(self.render_execution_trace(
                p,
                idx,
                m.id.clone(),
                &m.tool_events,
                live_status,
                trace_is_live,
                elapsed_secs,
                worker_icon_key,
                bot_name,
                cx,
            ));
        }

        if let Some(im) = cached_img {
            let open_target = m.image_url.clone().unwrap_or_default();
            col = col.child(
                div()
                    .mb_2()
                    .flex()
                    .flex_col()
                    .gap_1()
                    .child(
                        img(im)
                            .max_w(px(420.))
                            .max_h(px(320.))
                            .rounded(px(12.))
                            .border_1()
                            .border_color(p.border_strong),
                    )
                    .when(
                        open_target.starts_with("http://")
                            || open_target.starts_with("https://")
                            || open_target.starts_with('/'),
                        |el| {
                            let server_base = self.config.server_url.clone();
                            el.child(
                                Button::new(("img-open-ext", idx))
                                    .ghost()
                                    .xsmall()
                                    .label("在浏览器打开原图")
                                    .on_click(move |_, _, _| {
                                        crate::markdown::open_url(&open_target, &server_base);
                                    }),
                            )
                        },
                    ),
            );
        }

        if !m.content.is_empty() {
            let (sub_t, body_ss) = self.cached_markdown_parts(&m.id, &m.content);
            col = col.child(render_markdown(
                p,
                &m.id,
                sub_t,
                body_ss,
                &self.config.server_url,
            ));
            if !is_active_stream {
                let full_copy = m.content.clone();
                col = col.child(
                    div()
                        .pt_1()
                        .flex()
                        .items_center()
                        .gap_1()
                        .child(
                            Button::new(("msg-copy", idx))
                                .ghost()
                                .xsmall()
                                .label("复制全文")
                                .on_click(move |_, _, cx| {
                                    cx.write_to_clipboard(ClipboardItem::new_string(
                                        full_copy.clone(),
                                    ));
                                }),
                        ),
                );
            }
        }

        col.into_any_element()
    }

    // ── OpenBot Multi-Agent Collaboration UI Helpers ────────────────────────

    fn render_side_thread_tabs(
        &self,
        p: &ArgusPalette,
        active_bot: &ConversationItem,
        cx: &mut Context<Self>,
    ) -> AnyElement {
        let threads = self.active_side_threads();
        let on_main = self.active_thread_id.is_none();
        let root_running =
            active_bot.bot_status == "running" || self.is_conv_streaming(&active_bot.id);
        let hbg = p.hover_strong;

        div()
            .id("side-thread-tab-bar")
            .w_full()
            .px_6()
            .py_1p5()
            .bg(p.surface_subtle)
            .border_b_1()
            .border_color(p.border)
            .flex_shrink_0()
            .flex()
            .flex_wrap()
            .items_center()
            .gap_1p5()
            .child(
                div()
                    .id("thread-tab-main")
                    .px_2p5()
                    .py_1()
                    .rounded(px(7.))
                    .cursor_pointer()
                    .bg(if on_main { p.accent_soft } else { p.layer })
                    .border_1()
                    .border_color(if on_main {
                        Hsla::from(p.accent).opacity(0.65)
                    } else {
                        p.border
                    })
                    .hover(move |s| if on_main { s } else { s.bg(hbg) })
                    .flex()
                    .items_center()
                    .gap_1p5()
                    .on_click(cx.listener(|this, _, _, cx| {
                        this.select_side_thread(None, cx);
                    }))
                    .child(if root_running {
                        breathing_dot("thread-main-dot", p.accent, true).into_any_element()
                    } else {
                        div()
                            .size(px(6.))
                            .rounded_full()
                            .bg(if on_main { p.accent } else { p.ink_3 })
                            .flex_shrink_0()
                            .into_any_element()
                    })
                    .child(
                        div()
                            .text_size(px(11.5))
                            .font_weight(if on_main {
                                FontWeight::SEMIBOLD
                            } else {
                                FontWeight::MEDIUM
                            })
                            .text_color(if on_main { p.accent } else { p.ink_2 })
                            .child("主对话"),
                    ),
            )
            .children(threads.iter().enumerate().map(|(i, th)| {
                let is_active = self.active_thread_id.as_deref() == Some(th.id.as_str());
                let is_running = th.bot_status == "running" || self.is_conv_streaming(&th.id);
                let tid_sel = th.id.clone();
                let tid_arch = th.id.clone();
                let label = if th.title.trim().is_empty() {
                    format!("线程 {}", i + 1)
                } else {
                    th.title.clone()
                };
                div()
                    .id(("thread-tab", i))
                    .pl_2p5()
                    .pr_1p5()
                    .py_1()
                    .rounded(px(7.))
                    .cursor_pointer()
                    .bg(if is_active { p.accent_soft } else { p.layer })
                    .border_1()
                    .border_color(if is_active {
                        Hsla::from(p.accent).opacity(0.65)
                    } else {
                        p.border
                    })
                    .hover(move |s| if is_active { s } else { s.bg(hbg) })
                    .flex()
                    .items_center()
                    .gap_1p5()
                    .on_click(cx.listener(move |this, _, _, cx| {
                        this.select_side_thread(Some(tid_sel.clone()), cx);
                    }))
                    .child(if is_running {
                        breathing_dot(("th-run-dot", i), p.accent, true).into_any_element()
                    } else {
                        div()
                            .size(px(6.))
                            .rounded_full()
                            .bg(if is_active { p.accent } else { p.ink_3 })
                            .flex_shrink_0()
                            .into_any_element()
                    })
                    .child(
                        div()
                            .max_w(px(150.))
                            .overflow_hidden()
                            .text_ellipsis()
                            .whitespace_nowrap()
                            .text_size(px(11.5))
                            .font_weight(if is_active {
                                FontWeight::SEMIBOLD
                            } else {
                                FontWeight::NORMAL
                            })
                            .text_color(if is_active { p.accent } else { p.ink })
                            .child(label),
                    )
                    .child(
                        div()
                            .id(("thread-archive", i))
                            .px_1()
                            .rounded(px(4.))
                            .cursor_pointer()
                            .text_size(px(11.))
                            .text_color(p.ink_3)
                            .hover(|s| s.text_color(p.ink))
                            .on_click(cx.listener(move |this, _, _, cx| {
                                cx.stop_propagation();
                                this.archive_side_thread(tid_arch.clone(), cx);
                            }))
                            .child("×"),
                    )
            }))
            .child(
                div()
                    .id("thread-tab-new")
                    .px_2()
                    .py_1()
                    .rounded(px(7.))
                    .cursor_pointer()
                    .bg(Hsla::transparent_black())
                    .border_1()
                    .border_color(p.border)
                    .hover(move |s| s.bg(hbg))
                    .text_size(px(11.5))
                    .font_weight(FontWeight::MEDIUM)
                    .text_color(p.ink_2)
                    .on_click(cx.listener(|this, _, _, cx| {
                        this.create_side_thread(cx);
                    }))
                    .child("+ 新线程"),
            )
            .into_any_element()
    }

    fn render_awaiting_and_queue_strip(
        &self,
        p: &ArgusPalette,
        cx: &mut Context<Self>,
    ) -> Option<AnyElement> {
        if self.awaiting_tasks.is_empty() && self.queued_messages.is_empty() {
            return None;
        }

        let mut stack = div()
            .w_full()
            .px_8()
            .pt_1p5()
            .flex_shrink_0()
            .child(
                div()
                    .w_full()
                    .max_w(px(860.))
                    .mx_auto()
                    .flex()
                    .flex_col()
                    .gap_1p5()
                    .when(!self.awaiting_tasks.is_empty(), |el| {
                        let count = self.awaiting_tasks.len();
                        el.child(
                            div()
                                .w_full()
                                .rounded(px(10.))
                                .bg(p.card_bg)
                                .border_1()
                                .border_color(Hsla::from(p.accent).opacity(0.38))
                                .px_3()
                                .py_1p5()
                                .flex()
                                .flex_col()
                                .gap_1()
                                .child(
                                    div()
                                        .flex()
                                        .items_center()
                                        .gap_1p5()
                                        .child(breathing_dot("await-hdr-dot", p.accent, true))
                                        .child(
                                            div()
                                                .text_size(px(11.))
                                                .font_weight(FontWeight::SEMIBOLD)
                                                .text_color(p.accent)
                                                .child(format!("在途队友（{count}）")),
                                        ),
                                )
                                .children(self.awaiting_tasks.iter().enumerate().map(|(i, item)| {
                                    let bname = if item.bot_name.trim().is_empty() {
                                        "子智能体".to_string()
                                    } else {
                                        item.bot_name.clone()
                                    };
                                    let progress = if item.progress_text.trim().is_empty() {
                                        "正在处理中…".to_string()
                                    } else {
                                        item.progress_text.clone()
                                    };
                                    let item_view = item.clone();
                                    let item_stop = item.clone();
                                    let is_queued = matches!(item.status.as_str(), "queued" | "pending");
                                    div()
                                        .id(("await-row", i))
                                        .w_full()
                                        .py_0p5()
                                        .flex()
                                        .items_center()
                                        .justify_between()
                                        .gap_2()
                                        .child(
                                            div()
                                                .flex_1()
                                                .min_w_0()
                                                .flex()
                                                .items_center()
                                                .gap_1p5()
                                                .child(
                                                    div()
                                                        .size(px(6.))
                                                        .rounded_full()
                                                        .bg(if is_queued { p.warn } else { p.accent })
                                                        .flex_shrink_0(),
                                                )
                                                .child(
                                                    div()
                                                        .flex_shrink_0()
                                                        .text_size(px(12.))
                                                        .font_weight(FontWeight::SEMIBOLD)
                                                        .text_color(p.ink)
                                                        .child(bname),
                                                )
                                                .child(
                                                    div()
                                                        .text_size(px(11.5))
                                                        .text_color(p.ink_3)
                                                        .child("·"),
                                                )
                                                .child(
                                                    div()
                                                        .max_w(px(220.))
                                                        .overflow_hidden()
                                                        .text_ellipsis()
                                                        .whitespace_nowrap()
                                                        .text_size(px(12.))
                                                        .font_weight(FontWeight::MEDIUM)
                                                        .text_color(p.ink)
                                                        .child(item.title.clone()),
                                                )
                                                .child(
                                                    div()
                                                        .text_size(px(11.5))
                                                        .text_color(p.ink_3)
                                                        .child("·"),
                                                )
                                                .child(
                                                    div()
                                                        .flex_1()
                                                        .min_w_0()
                                                        .overflow_hidden()
                                                        .text_ellipsis()
                                                        .whitespace_nowrap()
                                                        .text_size(px(11.5))
                                                        .text_color(p.ink_2)
                                                        .child(progress),
                                                ),
                                        )
                                        .child(
                                            div()
                                                .flex_shrink_0()
                                                .flex()
                                                .items_center()
                                                .gap_1()
                                                .child(
                                                    Button::new(("await-side-btn", i))
                                                        .ghost()
                                                        .xsmall()
                                                        .label("侧栏查看")
                                                        .on_click(cx.listener(
                                                            move |this, _, _, cx| {
                                                                this.open_side_panel_for_awaiting(
                                                                    item_view.clone(),
                                                                    cx,
                                                                );
                                                            },
                                                        )),
                                                )
                                                .child(
                                                    Button::new(("await-stop-btn", i))
                                                        .ghost()
                                                        .xsmall()
                                                        .label("停止")
                                                        .on_click(cx.listener(
                                                            move |this, _, _, cx| {
                                                                this.stop_awaiting_task(
                                                                    item_stop.clone(),
                                                                    cx,
                                                                );
                                                            },
                                                        )),
                                                ),
                                        )
                                })),
                        )
                    })
                    .when(!self.queued_messages.is_empty(), |el| {
                        let qcount = self.queued_messages.len();
                        el.child(
                            div()
                                .w_full()
                                .rounded(px(10.))
                                .bg(p.card_bg)
                                .border_1()
                                .border_color(Hsla::from(p.warn).opacity(0.45))
                                .px_3()
                                .py_1p5()
                                .flex()
                                .flex_col()
                                .gap_1()
                                .child(
                                    div()
                                        .flex()
                                        .items_center()
                                        .gap_1p5()
                                        .child(
                                            div()
                                                .size(px(6.))
                                                .rounded_full()
                                                .bg(p.warn)
                                                .flex_shrink_0(),
                                        )
                                        .child(
                                            div()
                                                .text_size(px(11.))
                                                .font_weight(FontWeight::SEMIBOLD)
                                                .text_color(p.warn)
                                                .child(format!(
                                                    "FIFO 排队中（{qcount}）· 不打断当前思考"
                                                )),
                                        ),
                                )
                                .children(self.queued_messages.iter().enumerate().map(|(i, q)| {
                                    let pos = if q.position > 0 {
                                        q.position as usize
                                    } else {
                                        i + 1
                                    };
                                    let preview: String = q
                                        .content
                                        .replace('\n', " ")
                                        .chars()
                                        .take(120)
                                        .collect();
                                    let q_run = q.clone();
                                    let qid_del = q.id.clone();
                                    div()
                                        .id(("queue-row", i))
                                        .w_full()
                                        .py_0p5()
                                        .flex()
                                        .items_center()
                                        .justify_between()
                                        .gap_2()
                                        .child(
                                            div()
                                                .flex_1()
                                                .min_w_0()
                                                .flex()
                                                .items_center()
                                                .gap_1p5()
                                                .child(
                                                    div()
                                                        .px_1p5()
                                                        .rounded(px(4.))
                                                        .bg(p.warn_soft)
                                                        .text_size(px(10.5))
                                                        .font_weight(FontWeight::SEMIBOLD)
                                                        .text_color(p.warn)
                                                        .flex_shrink_0()
                                                        .child(format!("#{pos}")),
                                                )
                                                .child(
                                                    div()
                                                        .flex_1()
                                                        .min_w_0()
                                                        .overflow_hidden()
                                                        .text_ellipsis()
                                                        .whitespace_nowrap()
                                                        .text_size(px(12.))
                                                        .text_color(p.ink)
                                                        .child(preview),
                                                ),
                                        )
                                        .child(
                                            div()
                                                .flex_shrink_0()
                                                .flex()
                                                .items_center()
                                                .gap_1()
                                                .child(
                                                    Button::new(("queue-run-th", i))
                                                        .ghost()
                                                        .xsmall()
                                                        .label("新线程跑")
                                                        .on_click(cx.listener(
                                                            move |this, _, _, cx| {
                                                                this.run_queued_in_new_thread(
                                                                    q_run.clone(),
                                                                    cx,
                                                                );
                                                            },
                                                        )),
                                                )
                                                .child(
                                                    Button::new(("queue-rm", i))
                                                        .ghost()
                                                        .xsmall()
                                                        .label("撤回")
                                                        .on_click(cx.listener(
                                                            move |this, _, _, cx| {
                                                                this.withdraw_queued_message(
                                                                    qid_del.clone(),
                                                                    cx,
                                                                );
                                                            },
                                                        )),
                                                ),
                                        )
                                })),
                        )
                    }),
            );
        let _ = &mut stack;
        Some(stack.into_any_element())
    }

    fn render_teammate_side_panel(
        &self,
        p: &ArgusPalette,
        sp: &SidePanelTarget,
        panel_w: f32,
        cx: &mut Context<Self>,
    ) -> AnyElement {
        let is_running = matches!(sp.status.as_str(), "running" | "queued" | "pending");
        let delivery_failed = sp.delivery_status == "failed";
        let icon_key = resolve_icon_key("", "", &sp.bot_name);
        let tid_retry = sp.task_id.clone();
        let report_path = sp.report_path.clone();
        let can_open_main = !sp.effective_conv_id().is_empty();
        let stop_item = AwaitingTaskItem {
            task_id: sp.task_id.clone(),
            title: sp.title.clone(),
            bot_name: sp.bot_name.clone(),
            bot_conv_id: sp.bot_conv_id.clone(),
            thread_conv_id: sp.thread_conv_id.clone(),
            status: sp.status.clone(),
            ..Default::default()
        };

        // Fallback task steps/result if conversation messages are not yet available
        let matching_task = self.tasks.iter().find(|t| t.id == sp.task_id).cloned();
        let total = self.side_panel_messages.len();
        let start = total.saturating_sub(24);
        let visible_msgs: Vec<crate::api::MessageItem> =
            self.side_panel_messages[start..].to_vec();

        div()
            .id("teammate-side-panel")
            .w(px(panel_w))
            .h_full()
            .flex_shrink_0()
            .bg(p.surface_subtle)
            .border_l_1()
            .border_color(p.border_strong)
            .overflow_hidden()
            .flex()
            .flex_col()
            // Top bar
            .child(
                div()
                    .w_full()
                    .px_3()
                    .py_2p5()
                    .bg(p.card_bg)
                    .border_b_1()
                    .border_color(p.border)
                    .flex_shrink_0()
                    .flex()
                    .flex_col()
                    .gap_2()
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .justify_between()
                            .gap_2()
                            .child(
                                div()
                                    .flex_1()
                                    .min_w_0()
                                    .flex()
                                    .items_center()
                                    .gap_2()
                                    .child(bot_vector_badge_animated(
                                        "sp-bot-badge",
                                        icon_key,
                                        24.0,
                                        p.is_dark,
                                        is_running,
                                    ))
                                    .child(
                                        div()
                                            .flex_1()
                                            .min_w_0()
                                            .overflow_hidden()
                                            .text_ellipsis()
                                            .whitespace_nowrap()
                                            .text_size(px(13.))
                                            .font_weight(FontWeight::SEMIBOLD)
                                            .text_color(p.ink)
                                            .child(sp.bot_name.clone()),
                                    ),
                            )
                            .child(
                                div()
                                    .flex_shrink_0()
                                    .flex()
                                    .items_center()
                                    .gap_1()
                                    .child(
                                        Button::new("sp-refresh-btn")
                                            .ghost()
                                            .xsmall()
                                            .label(if self.side_panel_loading {
                                                "同步中"
                                            } else {
                                                "刷新"
                                            })
                                            .on_click(cx.listener(|this, _, _, cx| {
                                                this.refresh_side_panel_messages(cx);
                                            })),
                                    )
                                    .when(can_open_main, |el| {
                                        el.child(
                                            Button::new("sp-open-main-btn")
                                                .ghost()
                                                .xsmall()
                                                .label("主窗口打开")
                                                .on_click(cx.listener(|this, _, _, cx| {
                                                    this.open_side_panel_in_main_window(cx);
                                                })),
                                        )
                                    })
                                    .child(
                                        div()
                                            .id("sp-close-btn")
                                            .size(px(24.))
                                            .rounded(px(6.))
                                            .cursor_pointer()
                                            .hover(|s| s.bg(p.hover_strong))
                                            .flex()
                                            .items_center()
                                            .justify_center()
                                            .text_size(px(14.))
                                            .text_color(p.ink_2)
                                            .on_click(cx.listener(|this, _, _, cx| {
                                                this.close_side_panel(cx);
                                            }))
                                            .child("×"),
                                    ),
                            ),
                    )
                    .child(
                        div()
                            .w_full()
                            .text_size(px(12.))
                            .font_weight(FontWeight::MEDIUM)
                            .text_color(p.ink)
                            .child(sp.title.clone()),
                    )
                    .child(self.render_four_axis_badges(
                        p,
                        &sp.status,
                        &sp.outcome,
                        &sp.verification_status,
                        &sp.delivery_status,
                    ))
                    .when(!sp.progress_text.is_empty(), |el| {
                        el.child(
                            div()
                                .text_size(px(11.))
                                .text_color(if is_running { p.accent } else { p.ink_2 })
                                .child(sp.progress_text.clone()),
                        )
                    }),
            )
            .when(is_running, |el| {
                el.child(progress_sweep_bar("sp-live-sweep", p.accent))
            })
            // Message body
            .child(
                div()
                    .id("side-panel-scroll")
                    .flex_1()
                    .min_h_0()
                    .overflow_y_scroll()
                    .track_scroll(&self.side_panel_scroll)
                    .p_3()
                    .child(
                        div()
                            .w_full()
                            .flex()
                            .flex_col()
                            .gap_2p5()
                            .flex_shrink_0()
                            .when(
                                !sp.verification_reason.is_empty()
                                    || !sp.failure_reason.is_empty()
                                    || !sp.delivery_error.is_empty()
                                    || !report_path.is_empty(),
                                |el| {
                                    let rp_c = report_path.clone();
                                    el.child(
                                        div()
                                            .w_full()
                                            .rounded(px(8.))
                                            .bg(p.card_bg)
                                            .border_1()
                                            .border_color(p.border)
                                            .p_2p5()
                                            .flex()
                                            .flex_col()
                                            .gap_1()
                                            .when(!sp.verification_reason.is_empty(), |bx| {
                                                bx.child(
                                                    div()
                                                        .text_size(px(11.))
                                                        .text_color(p.ink_2)
                                                        .child(format!(
                                                            "核验：{}",
                                                            sp.verification_reason
                                                        )),
                                                )
                                            })
                                            .when(!sp.failure_reason.is_empty(), |bx| {
                                                bx.child(
                                                    div()
                                                        .text_size(px(11.))
                                                        .text_color(p.danger)
                                                        .child(format!(
                                                            "原因：{}",
                                                            sp.failure_reason
                                                        )),
                                                )
                                            })
                                            .when(!sp.delivery_error.is_empty(), |bx| {
                                                bx.child(
                                                    div()
                                                        .text_size(px(11.))
                                                        .text_color(p.danger)
                                                        .child(format!(
                                                            "汇报失败：{}",
                                                            sp.delivery_error
                                                        )),
                                                )
                                            })
                                            .when(!rp_c.is_empty(), |bx| {
                                                let rp_lbl = rp_c.clone();
                                                bx.child(
                                                    div()
                                                        .flex()
                                                        .items_center()
                                                        .justify_between()
                                                        .gap_1()
                                                        .child(
                                                            div()
                                                                .flex_1()
                                                                .min_w_0()
                                                                .overflow_hidden()
                                                                .text_ellipsis()
                                                                .whitespace_nowrap()
                                                                .text_size(px(11.))
                                                                .text_color(p.ink_2)
                                                                .child(format!("报告：{rp_lbl}")),
                                                        )
                                                        .child(
                                                            Button::new("sp-open-report")
                                                                .ghost()
                                                                .xsmall()
                                                                .label("打开")
                                                                .on_click(cx.listener(
                                                                    move |this, _, window, cx| {
                                                                        this.open_report_in_workspace(
                                                                            rp_c.clone(),
                                                                            window,
                                                                            cx,
                                                                        );
                                                                    },
                                                                )),
                                                        ),
                                                )
                                            }),
                                    )
                                },
                            )
                            .when(visible_msgs.is_empty(), |el| {
                                let fallback_steps = matching_task
                                    .as_ref()
                                    .map(|t| t.steps.clone())
                                    .unwrap_or_default();
                                let fallback_res = matching_task
                                    .as_ref()
                                    .map(|t| t.result.clone())
                                    .unwrap_or_default();
                                el.child(
                                    div()
                                        .w_full()
                                        .rounded(px(8.))
                                        .bg(p.card_bg)
                                        .border_1()
                                        .border_color(p.border)
                                        .p_3()
                                        .flex()
                                        .flex_col()
                                        .gap_1p5()
                                        .child(
                                            div()
                                                .text_size(px(11.5))
                                                .text_color(p.ink_2)
                                                .child(if self.side_panel_loading {
                                                    "正在同步队友现场消息…"
                                                } else if is_running {
                                                    "队友正在后台执行中，实时消息与进度将自动同步…"
                                                } else {
                                                    "暂无对话流消息"
                                                }),
                                        )
                                        .when(!fallback_steps.is_empty(), |bx| {
                                            bx.children(fallback_steps.into_iter().map(|st| {
                                                div()
                                                    .text_size(px(11.))
                                                    .text_color(p.ink_3)
                                                    .child(format!("· {st}"))
                                            }))
                                        })
                                        .when(!fallback_res.is_empty(), |bx| {
                                            let preview: String =
                                                fallback_res.chars().take(600).collect();
                                            bx.child(
                                                div()
                                                    .pt_1()
                                                    .text_size(px(12.))
                                                    .line_height(px(18.))
                                                    .text_color(p.ink)
                                                    .child(preview),
                                            )
                                        }),
                                )
                            })
                            .children(visible_msgs.into_iter().enumerate().map(|(mi, m)| {
                                let is_user = m.role == "user";
                                if is_user {
                                    div()
                                        .id(("sp-msg-u", mi))
                                        .w_full()
                                        .flex()
                                        .justify_end()
                                        .child(
                                            div()
                                                .max_w(px(290.))
                                                .px_3()
                                                .py_2()
                                                .rounded(px(10.))
                                                .bg(p.user_bubble)
                                                .border_1()
                                                .border_color(p.border)
                                                .text_size(px(12.))
                                                .line_height(px(18.))
                                                .text_color(p.ink)
                                                .child(m.content),
                                        )
                                } else {
                                    let trace_count = m.tool_events.len();
                                    let last_trace = m.tool_events.last().cloned();
                                    let md_key = format!("sp-{}", m.id);
                                    let (sub_t, body_ss) =
                                        self.cached_markdown_parts(&md_key, &m.content);
                                    div()
                                        .id(("sp-msg-a", mi))
                                        .w_full()
                                        .rounded(px(10.))
                                        .bg(p.card_bg)
                                        .border_1()
                                        .border_color(p.border)
                                        .p_2p5()
                                        .flex()
                                        .flex_col()
                                        .gap_1p5()
                                        .when(trace_count > 0, |bx| {
                                            let trace_lbl = if let Some(lt) = last_trace {
                                                format!("⚙ {trace_count} 步 · {lt}")
                                            } else {
                                                format!("⚙ 已执行 {trace_count} 步")
                                            };
                                            bx.child(
                                                div()
                                                    .w_full()
                                                    .overflow_hidden()
                                                    .text_ellipsis()
                                                    .whitespace_nowrap()
                                                    .text_size(px(10.5))
                                                    .text_color(p.ink_3)
                                                    .child(trace_lbl),
                                            )
                                        })
                                        .when(!m.content.is_empty(), |bx| {
                                            bx.child(render_markdown(
                                                p,
                                                &md_key,
                                                sub_t,
                                                body_ss,
                                                &self.config.server_url,
                                            ))
                                        })
                                }
                            })),
                    ),
            )
            // Conditional footer (retry report or append instruction / stop)
            .when(delivery_failed || (is_running && !sp.task_id.is_empty()), |el| {
                el.child(
                    div()
                        .w_full()
                        .px_3()
                        .py_2()
                        .bg(p.card_bg)
                        .border_t_1()
                        .border_color(p.border)
                        .flex_shrink_0()
                        .flex()
                        .flex_col()
                        .gap_1p5()
                        .when(delivery_failed && !tid_retry.is_empty(), |ft| {
                            ft.child(
                                Button::new("sp-retry-report")
                                    .primary()
                                    .xsmall()
                                    .label("仅补发汇报（不重跑工具）")
                                    .on_click(cx.listener(move |this, _, _, cx| {
                                        this.retry_task_report(tid_retry.clone(), cx);
                                    })),
                            )
                        })
                        .when(is_running && !sp.task_id.is_empty(), |ft| {
                            ft.child(
                                div()
                                    .flex()
                                    .items_center()
                                    .gap_1p5()
                                    .child(
                                        div()
                                            .flex_1()
                                            .min_w_0()
                                            .child(Input::new(&self.side_panel_instr_input)),
                                    )
                                    .child(
                                        Button::new("sp-send-instr")
                                            .primary()
                                            .xsmall()
                                            .label("指令")
                                            .on_click(cx.listener(|this, _, window, cx| {
                                                this.send_side_panel_instruction(window, cx);
                                            })),
                                    )
                                    .child(
                                        Button::new("sp-stop-task")
                                            .ghost()
                                            .xsmall()
                                            .label("停止")
                                            .on_click(cx.listener(move |this, _, _, cx| {
                                                this.stop_awaiting_task(stop_item.clone(), cx);
                                            })),
                                    ),
                            )
                        }),
                )
            })
            .into_any_element()
    }

    fn render_chat_recent_tasks_block(
        &self,
        p: &ArgusPalette,
        cx: &mut Context<Self>,
    ) -> Option<AnyElement> {
        if self.recent_awaiting_tasks.is_empty() {
            return None;
        }
        Some(
            div()
                .id("chat-recent-tasks-block")
                .w_full()
                .max_w(px(860.))
                .mx_auto()
                .flex_shrink_0()
                .flex()
                .flex_col()
                .gap_1()
                .child(
                    div()
                        .text_size(px(11.))
                        .font_weight(FontWeight::MEDIUM)
                        .text_color(p.ink_3)
                        .child("近期协作任务摘要"),
                )
                .children(self.recent_awaiting_tasks.iter().enumerate().map(|(i, item)| {
                    let expanded = self.expanded_task_cards.contains(&item.task_id);
                    let tid_toggle = item.task_id.clone();
                    let tid_retry = item.task_id.clone();
                    let item_side = item.clone();
                    let has_side =
                        !item.thread_conv_id.is_empty() || !item.bot_conv_id.is_empty();
                    let delivery_failed = item.delivery_status == "failed";
                    let (icon_sym, icon_col) = Self::task_leading_icon(
                        p,
                        &item.status,
                        &item.outcome,
                        &item.verification_status,
                        &item.delivery_status,
                    );
                    let bname = if item.bot_name.trim().is_empty() {
                        "子智能体".to_string()
                    } else {
                        item.bot_name.clone()
                    };
                    let summary = Self::task_one_line_conclusion(
                        &item.failure_reason,
                        &item.verification_reason,
                        &item.delivery_error,
                        &item.progress_text,
                        "",
                    );
                    let rp_open = item.report_path.clone();
                    let hbg = p.hover;
                    div()
                        .id(("chat-recent-task", i))
                        .w_full()
                        .rounded(px(8.))
                        .bg(p.card_bg)
                        .border_1()
                        .border_color(p.border)
                        .overflow_hidden()
                        .flex()
                        .flex_col()
                        .child(
                            div()
                                .id(("chat-recent-task-row", i))
                                .w_full()
                                .px_3()
                                .py_1p5()
                                .cursor_pointer()
                                .hover(move |s| s.bg(hbg))
                                .flex()
                                .items_center()
                                .justify_between()
                                .gap_2()
                                .on_click(cx.listener(move |this, _, _, cx| {
                                    this.toggle_task_card_expanded(tid_toggle.clone(), cx);
                                }))
                                .child(
                                    div()
                                        .flex_1()
                                        .min_w_0()
                                        .flex()
                                        .items_center()
                                        .gap_1p5()
                                        .child(
                                            div()
                                                .text_size(px(12.))
                                                .font_weight(FontWeight::BOLD)
                                                .text_color(icon_col)
                                                .flex_shrink_0()
                                                .child(icon_sym),
                                        )
                                        .child(
                                            div()
                                                .flex_shrink_0()
                                                .text_size(px(11.5))
                                                .font_weight(FontWeight::MEDIUM)
                                                .text_color(p.ink_2)
                                                .child(bname),
                                        )
                                        .child(
                                            div()
                                                .max_w(px(210.))
                                                .overflow_hidden()
                                                .text_ellipsis()
                                                .whitespace_nowrap()
                                                .text_size(px(12.))
                                                .font_weight(FontWeight::SEMIBOLD)
                                                .text_color(p.ink)
                                                .child(item.title.clone()),
                                        )
                                        .when(!summary.is_empty(), |el| {
                                            el.child(
                                                div()
                                                    .flex_1()
                                                    .min_w_0()
                                                    .overflow_hidden()
                                                    .text_ellipsis()
                                                    .whitespace_nowrap()
                                                    .text_size(px(11.5))
                                                    .text_color(p.ink_3)
                                                    .child(format!("· {summary}")),
                                            )
                                        }),
                                )
                                .child(
                                    div()
                                        .flex_shrink_0()
                                        .flex()
                                        .items_center()
                                        .gap_1p5()
                                        .child(self.render_four_axis_badges(
                                            p,
                                            &item.status,
                                            &item.outcome,
                                            &item.verification_status,
                                            &item.delivery_status,
                                        ))
                                        .when(delivery_failed, |el| {
                                            let tid_r = tid_retry.clone();
                                            el.child(
                                                Button::new(("chat-rt-retry", i))
                                                    .primary()
                                                    .xsmall()
                                                    .label("仅补发汇报")
                                                    .on_click(cx.listener(
                                                        move |this, _, _, cx| {
                                                            cx.stop_propagation();
                                                            this.retry_task_report(
                                                                tid_r.clone(),
                                                                cx,
                                                            );
                                                        },
                                                    )),
                                            )
                                        })
                                        .child(
                                            div()
                                                .text_size(px(12.))
                                                .text_color(p.ink_3)
                                                .child(if expanded { "⌄" } else { "›" }),
                                        ),
                                ),
                        )
                        .when(expanded, |el| {
                            el.child(
                                div()
                                    .w_full()
                                    .px_3()
                                    .py_2()
                                    .bg(p.layer)
                                    .border_t_1()
                                    .border_color(p.border)
                                    .flex()
                                    .flex_col()
                                    .gap_1p5()
                                    .when(!item.verification_reason.is_empty(), |bx| {
                                        bx.child(
                                            div()
                                                .text_size(px(11.5))
                                                .text_color(p.ink_2)
                                                .child(format!(
                                                    "核验说明：{}",
                                                    item.verification_reason
                                                )),
                                        )
                                    })
                                    .when(!item.failure_reason.is_empty(), |bx| {
                                        bx.child(
                                            div()
                                                .text_size(px(11.5))
                                                .text_color(p.danger)
                                                .child(format!("失败原因：{}", item.failure_reason)),
                                        )
                                    })
                                    .when(!item.delivery_error.is_empty(), |bx| {
                                        bx.child(
                                            div()
                                                .text_size(px(11.5))
                                                .text_color(p.danger)
                                                .child(format!("汇报错误：{}", item.delivery_error)),
                                        )
                                    })
                                    .when(!rp_open.is_empty(), |bx| {
                                        let rp_l = rp_open.clone();
                                        bx.child(
                                            div()
                                                .flex()
                                                .items_center()
                                                .gap_2()
                                                .child(
                                                    div()
                                                        .text_size(px(11.5))
                                                        .text_color(p.ink_2)
                                                        .child(format!("报告：{rp_l}")),
                                                )
                                                .child(
                                                    Button::new(("chat-rt-rp", i))
                                                        .ghost()
                                                        .xsmall()
                                                        .label("在工作区打开")
                                                        .on_click(cx.listener(
                                                            move |this, _, window, cx| {
                                                                this.open_report_in_workspace(
                                                                    rp_open.clone(),
                                                                    window,
                                                                    cx,
                                                                );
                                                            },
                                                        )),
                                                ),
                                        )
                                    })
                                    .child(
                                        div()
                                            .flex()
                                            .items_center()
                                            .gap_1p5()
                                            .when(has_side, |row| {
                                                row.child(
                                                    Button::new(("chat-rt-side", i))
                                                        .ghost()
                                                        .xsmall()
                                                        .label("侧栏查看")
                                                        .on_click(cx.listener(
                                                            move |this, _, _, cx| {
                                                                this.open_side_panel_for_awaiting(
                                                                    item_side.clone(),
                                                                    cx,
                                                                );
                                                            },
                                                        )),
                                                )
                                            }),
                                    ),
                            )
                        })
                }))
                .into_any_element(),
        )
    }

    fn render_subagent_block_card(
        &self,
        p: &ArgusPalette,
        i: usize,
        t: &SubagentTaskItem,
        cx: &mut Context<Self>,
    ) -> AnyElement {
        let tid_toggle = t.id.clone();
        let tid_open = t.id.clone();
        let tid_del = t.id.clone();
        let tid_retry = t.id.clone();
        let running = matches!(t.status.as_str(), "running" | "queued" | "pending");
        let expanded = self.expanded_task_cards.contains(&t.id);
        let delivery_failed = t.delivery_status == "failed";
        let bot_name = self.resolve_task_bot_name(t);
        let bot_conv_id = self.resolve_task_bot_conv_id(t);
        let has_side = !t.thread_conv_id.is_empty() || !bot_conv_id.is_empty();
        let t_for_side = t.clone();
        let rp_open = t.report_path.clone();
        let (icon_sym, icon_col) = Self::task_leading_icon(
            p,
            &t.status,
            &t.outcome,
            &t.verification_status,
            &t.delivery_status,
        );
        let conclusion = Self::task_one_line_conclusion(
            &t.failure_reason,
            &t.verification_reason,
            &t.delivery_error,
            &t.progress_text,
            &t.result,
        );
        let hover_bg = p.hover;

        div()
            .id(("task-card", i))
            .w_full()
            .flex_shrink_0()
            .rounded(px(8.))
            .bg(p.card_bg)
            .border_1()
            .border_color(if running {
                Hsla::from(p.accent)
            } else if delivery_failed {
                Hsla::from(p.danger).opacity(0.55)
            } else {
                p.border
            })
            .overflow_hidden()
            .flex()
            .flex_col()
            .when(running, |el| {
                el.child(progress_sweep_bar(("task-sweep", i), p.accent))
            })
            // Minimalist 1-line collapsed header row (click to expand inline details)
            .child(
                div()
                    .id(("task-row-hdr", i))
                    .w_full()
                    .px_3p5()
                    .py_2()
                    .cursor_pointer()
                    .hover(move |s| s.bg(hover_bg))
                    .flex()
                    .items_center()
                    .justify_between()
                    .gap_2p5()
                    .on_click(cx.listener(move |this, _, _, cx| {
                        this.toggle_task_card_expanded(tid_toggle.clone(), cx);
                    }))
                    .child(
                        div()
                            .flex_1()
                            .min_w_0()
                            .flex()
                            .items_center()
                            .gap_2()
                            .child(if running {
                                snowflake_emblem(
                                    ("task-snow", i),
                                    15.0,
                                    p.ink,
                                    p.accent,
                                    p.card_bg,
                                    true,
                                )
                                .into_any_element()
                            } else {
                                div()
                                    .text_size(px(12.5))
                                    .font_weight(FontWeight::BOLD)
                                    .text_color(icon_col)
                                    .flex_shrink_0()
                                    .child(icon_sym)
                                    .into_any_element()
                            })
                            .child(
                                div()
                                    .px_1p5()
                                    .py_0p5()
                                    .rounded(px(5.))
                                    .bg(p.layer)
                                    .text_size(px(11.))
                                    .font_weight(FontWeight::MEDIUM)
                                    .text_color(p.ink_2)
                                    .flex_shrink_0()
                                    .child(bot_name),
                            )
                            .child(
                                div()
                                    .max_w(px(260.))
                                    .overflow_hidden()
                                    .text_ellipsis()
                                    .whitespace_nowrap()
                                    .text_size(px(13.))
                                    .font_weight(FontWeight::SEMIBOLD)
                                    .text_color(p.ink)
                                    .child(t.title.clone()),
                            )
                            .when(!conclusion.is_empty(), |el| {
                                el.child(
                                    div()
                                        .flex_1()
                                        .min_w_0()
                                        .overflow_hidden()
                                        .text_ellipsis()
                                        .whitespace_nowrap()
                                        .text_size(px(11.5))
                                        .text_color(p.ink_3)
                                        .child(conclusion),
                                )
                            }),
                    )
                    .child(
                        div()
                            .flex_shrink_0()
                            .flex()
                            .items_center()
                            .gap_1p5()
                            .child(self.render_four_axis_badges(
                                p,
                                &t.status,
                                &t.outcome,
                                &t.verification_status,
                                &t.delivery_status,
                            ))
                            .when(delivery_failed, |el| {
                                let tid_r = tid_retry.clone();
                                el.child(
                                    Button::new(("task-retry-top", i))
                                        .primary()
                                        .xsmall()
                                        .label("仅补发汇报")
                                        .on_click(cx.listener(move |this, _, _, cx| {
                                            cx.stop_propagation();
                                            this.retry_task_report(tid_r.clone(), cx);
                                        })),
                                )
                            })
                            .when(has_side && running, |el| {
                                let t_side = t_for_side.clone();
                                el.child(
                                    Button::new(("task-side-top", i))
                                        .ghost()
                                        .xsmall()
                                        .label("并排查看")
                                        .on_click(cx.listener(move |this, _, _, cx| {
                                            cx.stop_propagation();
                                            this.open_side_panel_for_task(
                                                t_side.clone(),
                                                true,
                                                cx,
                                            );
                                        })),
                                )
                            })
                            .child(
                                div()
                                    .px_1()
                                    .text_size(px(12.5))
                                    .text_color(p.ink_3)
                                    .child(if expanded { "⌄" } else { "›" }),
                            ),
                    ),
            )
            // Expanded inline detail drawer
            .when(expanded, |el| {
                let goal_preview: String = t.goal.chars().take(240).collect();
                el.child(
                    div()
                        .w_full()
                        .px_3p5()
                        .py_2p5()
                        .bg(p.layer)
                        .border_t_1()
                        .border_color(p.border)
                        .flex()
                        .flex_col()
                        .gap_1p5()
                        .when(t.task_version > 0 || t.instruction_version > 0, |bx| {
                            bx.child(
                                div()
                                    .text_size(px(11.))
                                    .text_color(p.ink_3)
                                    .child(format!(
                                        "版本 v{} · 指令 v{}",
                                        t.task_version.max(1),
                                        t.instruction_version
                                    )),
                            )
                        })
                        .when(!goal_preview.is_empty(), |bx| {
                            bx.child(
                                div()
                                    .text_size(px(12.))
                                    .text_color(p.ink_2)
                                    .child(format!("目标：{goal_preview}")),
                            )
                        })
                        .when(!t.verification_reason.is_empty(), |bx| {
                            bx.child(
                                div()
                                    .text_size(px(12.))
                                    .text_color(p.ink_2)
                                    .child(format!("核验说明：{}", t.verification_reason)),
                            )
                        })
                        .when(!t.failure_reason.is_empty(), |bx| {
                            bx.child(
                                div()
                                    .text_size(px(12.))
                                    .text_color(p.danger)
                                    .child(format!("失败原因：{}", t.failure_reason)),
                            )
                        })
                        .when(!t.delivery_error.is_empty(), |bx| {
                            bx.child(
                                div()
                                    .text_size(px(12.))
                                    .text_color(p.danger)
                                    .child(format!("汇报投递错误：{}", t.delivery_error)),
                            )
                        })
                        .when(!rp_open.is_empty(), |bx| {
                            let rp_lbl = rp_open.clone();
                            bx.child(
                                div()
                                    .flex()
                                    .items_center()
                                    .gap_2()
                                    .child(
                                        div()
                                            .text_size(px(11.5))
                                            .text_color(p.ink_2)
                                            .child(format!("归档报告：{rp_lbl}")),
                                    )
                                    .child(
                                        Button::new(("task-open-rp", i))
                                            .ghost()
                                            .xsmall()
                                            .label("在工作区打开")
                                            .on_click(cx.listener(move |this, _, window, cx| {
                                                cx.stop_propagation();
                                                this.open_report_in_workspace(
                                                    rp_open.clone(),
                                                    window,
                                                    cx,
                                                );
                                            })),
                                    ),
                            )
                        })
                        .child(
                            div()
                                .pt_1()
                                .flex()
                                .items_center()
                                .justify_between()
                                .gap_2()
                                .child(
                                    div()
                                        .flex()
                                        .items_center()
                                        .gap_1p5()
                                        .child(
                                            Button::new(("task-open-full", i))
                                                .ghost()
                                                .xsmall()
                                                .label("完整报告")
                                                .on_click(cx.listener(move |this, _, _, cx| {
                                                    cx.stop_propagation();
                                                    this.selected_task_id = Some(tid_open.clone());
                                                    this.page_seq = this.page_seq.wrapping_add(1);
                                                    cx.notify();
                                                })),
                                        )
                                        .when(has_side, |row| {
                                            row.child(
                                                Button::new(("task-side-exp", i))
                                                    .ghost()
                                                    .xsmall()
                                                    .label("并排查看")
                                                    .on_click(cx.listener(
                                                        move |this, _, _, cx| {
                                                            cx.stop_propagation();
                                                            this.open_side_panel_for_task(
                                                                t_for_side.clone(),
                                                                true,
                                                                cx,
                                                            );
                                                        },
                                                    )),
                                            )
                                        })
                                        .when(delivery_failed, |row| {
                                            row.child(
                                                Button::new(("task-retry-exp", i))
                                                    .primary()
                                                    .xsmall()
                                                    .label("仅补发汇报")
                                                    .on_click(cx.listener(
                                                        move |this, _, _, cx| {
                                                            cx.stop_propagation();
                                                            this.retry_task_report(
                                                                tid_retry.clone(),
                                                                cx,
                                                            );
                                                        },
                                                    )),
                                            )
                                        }),
                                )
                                .child(
                                    Button::new(("task-del", i))
                                        .danger()
                                        .xsmall()
                                        .label("删除")
                                        .on_click(cx.listener(move |this, _, _, cx| {
                                            cx.stop_propagation();
                                            this.delete_task(tid_del.clone(), cx);
                                        })),
                                ),
                        ),
                )
            })
            .into_any_element()
    }

    fn task_leading_icon(
        p: &ArgusPalette,
        status: &str,
        outcome: &str,
        verification_status: &str,
        delivery_status: &str,
    ) -> (&'static str, Rgba) {
        if matches!(status, "failed" | "error")
            || matches!(outcome, "failed" | "error")
            || matches!(verification_status, "failed" | "rejected")
            || matches!(delivery_status, "failed" | "error")
        {
            ("✕", p.danger)
        } else if matches!(outcome, "partial" | "blocked" | "needs_input" | "inconclusive")
            || matches!(verification_status, "pending" | "unverified" | "needs_review")
        {
            ("⚠", p.warn)
        } else if matches!(delivery_status, "pending" | "queued" | "retrying") {
            ("⏱", p.warn)
        } else if matches!(status, "done" | "completed" | "succeeded") {
            ("✓", p.success)
        } else if matches!(status, "cancelled" | "stopped") {
            ("–", p.ink_3)
        } else {
            ("●", p.accent)
        }
    }

    fn task_one_line_conclusion(
        failure_reason: &str,
        verification_reason: &str,
        delivery_error: &str,
        progress_text: &str,
        result: &str,
    ) -> String {
        let pick = [
            failure_reason,
            delivery_error,
            verification_reason,
            progress_text,
            result,
        ]
        .into_iter()
        .find_map(|s| {
            let line = s
                .lines()
                .map(|l| l.trim().trim_start_matches('#').trim_start_matches('-').trim())
                .find(|l| !l.is_empty())?;
            Some(line)
        });
        match pick {
            Some(s) => s.chars().take(72).collect(),
            None => String::new(),
        }
    }

    fn render_axis_pill(label: String, fg: Rgba, bg: Hsla) -> AnyElement {
        div()
            .px_1p5()
            .py_0p5()
            .rounded(px(99.))
            .bg(bg)
            .text_size(px(10.))
            .font_weight(FontWeight::MEDIUM)
            .text_color(fg)
            .flex_shrink_0()
            .child(label)
            .into_any_element()
    }

    fn render_four_axis_badges(
        &self,
        p: &ArgusPalette,
        status: &str,
        outcome: &str,
        verification_status: &str,
        delivery_status: &str,
    ) -> AnyElement {
        let mut pills: Vec<AnyElement> = Vec::with_capacity(4);

        // Axis 1: Execution status
        if !status.is_empty() {
            let (lbl, fg, bg) = match status {
                "running" => ("运行中".to_string(), p.accent, p.accent_soft),
                "queued" | "pending" => ("排队中".to_string(), p.warn, p.warn_soft),
                "done" | "completed" | "succeeded" => {
                    ("✓ 已完成".to_string(), p.success, p.success_soft)
                }
                "failed" | "error" => ("✕ 执行失败".to_string(), p.danger, p.danger_soft),
                "cancelled" | "stopped" => ("已中止".to_string(), p.ink_3, p.layer),
                other => (other.to_string(), p.ink_2, p.layer),
            };
            pills.push(Self::render_axis_pill(lbl, fg, bg));
        }

        // Axis 2: Business outcome
        if !outcome.is_empty() {
            let (lbl, fg, bg) = match outcome {
                "success" | "succeeded" | "ok" | "completed" => {
                    ("✓ 达标".to_string(), p.success, p.success_soft)
                }
                "partial" | "blocked" | "needs_input" | "inconclusive" => {
                    ("⚠ 受阻".to_string(), p.warn, p.warn_soft)
                }
                "failed" | "error" => ("✕ 未达标".to_string(), p.danger, p.danger_soft),
                other => (format!("结果:{other}"), p.ink_2, p.layer),
            };
            pills.push(Self::render_axis_pill(lbl, fg, bg));
        }

        // Axis 3: Evidence verification
        if !verification_status.is_empty() {
            let (lbl, fg, bg) = match verification_status {
                "verified" | "passed" | "ok" => {
                    ("✓ 已核验".to_string(), p.success, p.success_soft)
                }
                "pending" | "unverified" | "needs_review" | "skipped" => {
                    ("⚠ 待核验".to_string(), p.warn, p.warn_soft)
                }
                "failed" | "rejected" => ("✕ 核验失败".to_string(), p.danger, p.danger_soft),
                other => (format!("核验:{other}"), p.ink_2, p.layer),
            };
            pills.push(Self::render_axis_pill(lbl, fg, bg));
        }

        // Axis 4: Report delivery
        if !delivery_status.is_empty() {
            let (lbl, fg, bg) = match delivery_status {
                "delivered" | "sent" | "done" => {
                    ("✓ 已汇报".to_string(), p.success, p.success_soft)
                }
                "pending" | "queued" | "retrying" => {
                    ("⏱ 待汇报".to_string(), p.warn, p.warn_soft)
                }
                "failed" | "error" => ("✕ 汇报失败".to_string(), p.danger, p.danger_soft),
                other => (format!("汇报:{other}"), p.ink_2, p.layer),
            };
            pills.push(Self::render_axis_pill(lbl, fg, bg));
        }

        div()
            .flex()
            .flex_wrap()
            .items_center()
            .gap_1()
            .children(pills)
            .into_any_element()
    }
}

