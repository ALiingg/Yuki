use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use base64::Engine;
use gpui_kit::component::input::{InputEvent, InputState, TextareaState};
use gpui_kit::*;

use crate::api::{
    AwaitingTaskItem, BgEvent, ChatStreamEvent, CodexStatusResp, ConversationItem, DesktopConfig,
    MemoryItem, MessageItem, PersonaItem, QueuedMessageItem, RuntimeConfigResp, SideThreadItem,
    SubagentTaskItem, UploadedFileItem, WorkspaceFileItem, YukiClient,
};
use crate::motion::IconMotions;
use crate::platform::{
    EncodedImage, PlatformEvent, is_image_path, load_image_file, pick_any_file_dialog,
    read_clipboard_files, read_clipboard_image, show_tray_notification,
};
use crate::theme::{ArgusPalette, sync_gpui_theme};
use crate::updater::{
    UpdateStatus, check_latest_release, download_installer, launch_silent_installer,
};

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum NavPage {
    Chat,
    Workspace,
    Memories,
    Subagents,
    Settings,
}

pub struct ActiveStream {
    pub seq: u64,
    pub is_group: bool,
    pub user_msg: MessageItem,
    pub assistant_msg: MessageItem,
    pub live_status: Option<String>,
    pub speaker_msgs: HashMap<String, (MessageItem, Option<String>)>,
    pub started_at: std::time::Instant,
    pub handle: tokio::task::JoinHandle<()>,
}

pub struct ActiveTakeover {
    pub assistant_msg: MessageItem,
    pub live_status: Option<String>,
    pub started_at: std::time::Instant,
}

#[derive(Clone, Debug)]
pub struct SidePanelTarget {
    pub task_id: String,
    pub title: String,
    pub bot_name: String,
    pub bot_conv_id: String,
    pub thread_conv_id: String,
    pub status: String,
    pub outcome: String,
    pub verification_status: String,
    pub verification_reason: String,
    pub delivery_status: String,
    pub delivery_error: String,
    pub failure_reason: String,
    pub progress_text: String,
    pub report_path: String,
    pub task_version: u32,
    pub instruction_version: u32,
}

impl SidePanelTarget {
    pub fn effective_conv_id(&self) -> &str {
        if !self.thread_conv_id.is_empty() {
            &self.thread_conv_id
        } else {
            &self.bot_conv_id
        }
    }
}

pub struct YukiDesktopApp {
    pub rt: Arc<tokio::runtime::Runtime>,
    pub client: YukiClient,
    pub config: DesktopConfig,
    pub dark: bool,

    pub active_page: NavPage,
    pub nav_expanded: bool,
    pub page_seq: u64,
    pub conv_seq: u64,
    pub icon_motions: IconMotions,
    pub root_focus: FocusHandle,

    // Server status
    pub online: bool,
    pub runtime_cfg: RuntimeConfigResp,
    pub banner: Option<(String, bool)>,
    pub banner_seq: u64,
    pub toast_seq: u64,

    // Chat state
    pub main_window: AnyWindowHandle,
    pub chat_scroll: ScrollHandle,
    pub pending_scroll_bottom_frames: u8,
    pub smooth_scroll_rem: f32,
    pub smooth_scroll_last: std::time::Instant,
    pub visible_msg_limit: usize,
    pub display_hz: u32,
    pub fps_window_start: std::time::Instant,
    pub fps_frame_count: u32,
    pub measured_fps: u32,
    pub personas: Vec<PersonaItem>,
    pub conversations: Vec<ConversationItem>,
    pub active_root_conv_id: Option<String>,
    pub active_thread_id: Option<String>,
    pub current_conv_id: Option<String>,
    pub side_threads: HashMap<String, Vec<SideThreadItem>>,
    pub thread_fetch_seq: u64,
    pub queued_messages: Vec<QueuedMessageItem>,
    pub queue_fetch_seq: u64,
    pub awaiting_tasks: Vec<AwaitingTaskItem>,
    pub recent_awaiting_tasks: Vec<AwaitingTaskItem>,
    pub awaiting_fetch_seq: u64,
    pub side_panel: Option<SidePanelTarget>,
    pub side_panel_messages: Vec<MessageItem>,
    pub side_panel_loading: bool,
    pub side_panel_scroll: ScrollHandle,
    pub side_panel_fetch_seq: u64,
    pub side_panel_seq: u64,
    pub side_panel_instr_input: Entity<InputState>,
    pub messages: Vec<MessageItem>,
    pub per_conv_messages: HashMap<String, Vec<MessageItem>>,
    pub msg_fetch_seq: u64,
    pub mem_search_seq: u64,
    pub conv_refresh_inflight: bool,
    pub md_cache: std::cell::RefCell<HashMap<String, (usize, Option<String>, SharedString)>>,
    pub plain_cache: std::cell::RefCell<HashMap<String, (usize, SharedString)>>,
    pub active_streams: HashMap<String, ActiveStream>,
    pub active_takeovers: HashMap<String, ActiveTakeover>,
    pub stream_gen_seq: u64,
    pub pending_bg_messages: Vec<MessageItem>,
    pub chat_input: Entity<TextareaState>,
    pub _chat_input_sub: Subscription,
    pub attached_image: Option<EncodedImage>,
    pub attached_preview: Option<Arc<gpui_kit::Image>>,
    pub attached_files: Vec<UploadedFileItem>,
    pub uploading_count: usize,
    pub expanded_traces: HashSet<String>,
    pub collapsed_live_traces: HashSet<String>,
    pub task_started_at: HashMap<String, std::time::Instant>,
    pub image_cache: HashMap<String, Arc<gpui_kit::Image>>,
    pub image_loading: HashSet<String>,
    pub shared_config: Arc<std::sync::RwLock<DesktopConfig>>,

    // Bot roster create form, group chat modal & delete confirmation
    pub show_new_bot_form: bool,
    pub show_group_modal: bool,
    pub editing_group_id: Option<String>,
    pub group_title_input: Entity<InputState>,
    pub group_selected_members: HashSet<String>,
    pub group_mode_draft: String,
    pub pending_delete_bot: Option<(String, String)>,
    pub new_bot_name_input: Entity<InputState>,
    pub new_bot_role_input: Entity<InputState>,
    pub new_bot_avatar: String,

    // Workspace state
    pub ws_files: Vec<WorkspaceFileItem>,
    pub ws_active_path: Option<String>,
    pub ws_new_path_input: Entity<InputState>,
    pub ws_editor: Entity<TextareaState>,

    // Memory state
    pub memories: Vec<MemoryItem>,
    pub mem_search_input: Entity<InputState>,
    pub mem_title_input: Entity<InputState>,
    pub mem_content_input: Entity<InputState>,
    pub mem_pinned_new: bool,
    pub _mem_search_sub: Subscription,

    // Subagents state
    pub tasks: Vec<SubagentTaskItem>,
    pub selected_task_id: Option<String>,
    pub expanded_task_cards: HashSet<String>,
    pub task_title_input: Entity<InputState>,
    pub task_goal_input: Entity<InputState>,
    pub task_detail_instr_input: Entity<InputState>,
    pub task_toast: Option<String>,

    // Settings inputs
    pub set_url_input: Entity<InputState>,
    pub set_token_input: Entity<InputState>,
    pub set_model_input: Entity<InputState>,
    pub set_effort: String,
    pub set_engine_mode: String,
    pub codex_status: CodexStatusResp,

    // Auto-updater (GitHub Releases)
    pub update_status: UpdateStatus,
    pub update_dismissed: bool,
    pub pc_bridge_enabled_flag: Arc<AtomicBool>,
    pub pc_bridge_connected_flag: Arc<AtomicBool>,
    pub _keystroke_sub: Subscription,
}

impl YukiDesktopApp {
    pub fn new(
        config: DesktopConfig,
        dark: bool,
        rt: Arc<tokio::runtime::Runtime>,
        plat_rx: async_channel::Receiver<PlatformEvent>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> Self {
        let chat_input = cx.new(|cx| {
            TextareaState::new(window, cx)
                .auto_grow(1, 6)
                .submit_on_enter(true)
                .placeholder("问 Yuki 任何事…（Enter 发送 · Shift+Enter 换行）")
        });
        let chat_input_sub = cx.subscribe_in(&chat_input, window, |this, _, ev: &InputEvent, window, cx| {
            if matches!(ev, InputEvent::PressEnter { shift: false, .. }) {
                this.send_chat_from_input_with_window(window, cx);
            }
        });

        // Intercept Ctrl+V ONLY when chat_input itself is focused (never hijack new-bot dialog or other inputs!)
        let weak_self = cx.entity().downgrade();
        let keystroke_sub = cx.intercept_keystrokes(move |ev, window, cx| {
            let ks = &ev.keystroke;
            if ks.modifiers.control
                && !ks.modifiers.shift
                && !ks.modifiers.alt
                && ks.key.eq_ignore_ascii_case("v")
            {
                let handled = weak_self
                    .update(cx, |this, cx| {
                        this.active_page == NavPage::Chat
                            && !this.show_new_bot_form
                            && this.chat_input.focus_handle(cx).is_focused(window)
                            && this.paste_clipboard_smart(cx)
                    })
                    .unwrap_or(false);
                if handled {
                    cx.stop_propagation();
                    window.prevent_default();
                }
            }
        });

        let new_bot_name_input =
            cx.new(|cx| InputState::new(window, cx).placeholder("名字（留空随机，如 Ren / Sora）"));
        let new_bot_role_input =
            cx.new(|cx| InputState::new(window, cx).placeholder("职位，如：SenMaaS 生产运维"));
        let group_title_input =
            cx.new(|cx| InputState::new(window, cx).placeholder("群聊名称，如：SenMaaS 运维作战群"));

        let ws_new_path_input =
            cx.new(|cx| InputState::new(window, cx).placeholder("新建文件路径，如 notes/todo.md"));
        let ws_editor = cx.new(|cx| {
            TextareaState::new(window, cx)
                .rows(20)
                .placeholder("点击左侧工作区文件开始查看或编辑…")
        });

        let mem_search_input =
            cx.new(|cx| InputState::new(window, cx).placeholder("搜索记忆标题、内容或标签…"));
        let mem_search_sub = cx.subscribe(&mem_search_input, |this, _, ev: &InputEvent, cx| {
            if matches!(ev, InputEvent::Change | InputEvent::PressEnter { .. }) {
                this.refresh_memories(cx);
            }
        });
        let mem_title_input = cx.new(|cx| InputState::new(window, cx).placeholder("标题（可选）"));
        let mem_content_input =
            cx.new(|cx| InputState::new(window, cx).placeholder("输入需要 Yuki 长期记住的内容…"));

        let task_title_input =
            cx.new(|cx| InputState::new(window, cx).placeholder("任务标题，如：多伦多明日天气"));
        let task_goal_input = cx.new(|cx| {
            InputState::new(window, cx)
                .placeholder("详细任务目标（后台子智能体完成后自动推送并归档至工作区）")
        });
        let task_detail_instr_input = cx.new(|cx| {
            InputState::new(window, cx).placeholder("追加版本化指令给当前子智能体…")
        });
        let side_panel_instr_input = cx.new(|cx| {
            InputState::new(window, cx).placeholder("给这位队友追加指令…")
        });

        let set_url_input = cx.new(|cx| {
            InputState::new(window, cx)
                .default_value(config.server_url.clone())
                .placeholder("http://192.168.1.50:8000")
        });
        let set_token_input = cx.new(|cx| {
            InputState::new(window, cx)
                .default_value(config.auth_token.clone())
                .placeholder("APP_AUTH_TOKEN（可选）")
        });
        let set_model_input = cx.new(|cx| {
            InputState::new(window, cx)
                .default_value("gpt-6.3-astra")
                .placeholder("默认模型名")
        });

        let shared_config = Arc::new(std::sync::RwLock::new(config.clone()));
        let pc_bridge_enabled_flag = Arc::new(AtomicBool::new(config.pc_bridge_enabled));
        let pc_bridge_connected_flag = Arc::new(AtomicBool::new(false));
        crate::pc_bridge::spawn_pc_bridge(
            rt.clone(),
            shared_config.clone(),
            pc_bridge_enabled_flag.clone(),
            pc_bridge_connected_flag.clone(),
        );

        let mut app = Self {
            rt,
            client: YukiClient::new(),
            config,
            dark,
            active_page: NavPage::Chat,
            nav_expanded: true,
            page_seq: 1,
            conv_seq: 1,
            icon_motions: IconMotions::default(),
            root_focus: cx.focus_handle(),
            online: false,
            runtime_cfg: RuntimeConfigResp {
                default_model: "gpt-6.3-astra".into(),
                engine_mode: "codex".into(),
                vision_model: String::new(),
                image_model: String::new(),
                reasoning_effort: "auto".into(),
                searxng_url: String::new(),
            },
            banner: None,
            banner_seq: 0,
            toast_seq: 0,
            main_window: window.window_handle(),
            chat_scroll: ScrollHandle::new(),
            pending_scroll_bottom_frames: 0,
            smooth_scroll_rem: 0.0,
            smooth_scroll_last: std::time::Instant::now(),
            visible_msg_limit: 14,
            display_hz: crate::platform::detect_display_refresh_hz(),
            fps_window_start: std::time::Instant::now(),
            fps_frame_count: 0,
            measured_fps: 0,
            personas: vec![
                PersonaItem {
                    id: "grok".into(),
                    name: "Yuki 雪女".into(),
                    tagline: "温柔治愈、细腻暖心、带点小俏皮".into(),
                },
                PersonaItem {
                    id: "geek".into(),
                    name: "极客技术".into(),
                    tagline: "硬核架构、代码优先".into(),
                },
                PersonaItem {
                    id: "concise".into(),
                    name: "极简助手".into(),
                    tagline: "要点提炼、惜字如金".into(),
                },
            ],
            conversations: Vec::new(),
            active_root_conv_id: None,
            active_thread_id: None,
            current_conv_id: None,
            side_threads: HashMap::new(),
            thread_fetch_seq: 0,
            queued_messages: Vec::new(),
            queue_fetch_seq: 0,
            awaiting_tasks: Vec::new(),
            recent_awaiting_tasks: Vec::new(),
            awaiting_fetch_seq: 0,
            side_panel: None,
            side_panel_messages: Vec::new(),
            side_panel_loading: false,
            side_panel_scroll: ScrollHandle::new(),
            side_panel_fetch_seq: 0,
            side_panel_seq: 0,
            side_panel_instr_input,
            messages: Vec::new(),
            per_conv_messages: HashMap::new(),
            msg_fetch_seq: 0,
            mem_search_seq: 0,
            conv_refresh_inflight: false,
            md_cache: std::cell::RefCell::new(HashMap::new()),
            plain_cache: std::cell::RefCell::new(HashMap::new()),
            active_streams: HashMap::new(),
            active_takeovers: HashMap::new(),
            stream_gen_seq: 0,
            pending_bg_messages: Vec::new(),
            chat_input,
            _chat_input_sub: chat_input_sub,
            attached_image: None,
            attached_preview: None,
            attached_files: Vec::new(),
            uploading_count: 0,
            expanded_traces: HashSet::new(),
            collapsed_live_traces: HashSet::new(),
            task_started_at: HashMap::new(),
            image_cache: HashMap::new(),
            image_loading: HashSet::new(),
            shared_config,
            show_new_bot_form: false,
            show_group_modal: false,
            editing_group_id: None,
            group_title_input,
            group_selected_members: HashSet::new(),
            group_mode_draft: "smart".into(),
            pending_delete_bot: None,
            new_bot_name_input,
            new_bot_role_input,
            new_bot_avatar: "ops".into(),
            ws_files: Vec::new(),
            ws_active_path: None,
            ws_new_path_input,
            ws_editor,
            memories: Vec::new(),
            mem_search_input,
            mem_title_input,
            mem_content_input,
            mem_pinned_new: false,
            _mem_search_sub: mem_search_sub,
            tasks: Vec::new(),
            selected_task_id: None,
            expanded_task_cards: HashSet::new(),
            task_title_input,
            task_goal_input,
            task_detail_instr_input,
            task_toast: None,
            set_url_input,
            set_token_input,
            set_model_input,
            set_effort: "auto".into(),
            set_engine_mode: "codex".into(),
            codex_status: CodexStatusResp::default(),
            update_status: UpdateStatus::Idle,
            update_dismissed: false,
            pc_bridge_enabled_flag,
            pc_bridge_connected_flag,
            _keystroke_sub: keystroke_sub,
        };

        app.refresh_all(Some(window), cx);
        app.start_bg_event_loop(cx);
        app.start_platform_event_loop(plat_rx, window, cx);
        app.check_for_updates(true, cx);
        app
    }

    fn start_platform_event_loop(
        &mut self,
        rx: async_channel::Receiver<PlatformEvent>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let win_h = window.window_handle();
        cx.spawn(async move |this, cx| {
            while let Ok(ev) = rx.recv().await {
                let keep = this
                    .update(cx, |app, cx| {
                        match ev {
                            PlatformEvent::ToggleSummon | PlatformEvent::ShowWindow => {
                                app.active_page = NavPage::Chat;
                                let input = app.chat_input.clone();
                                let _ = win_h.update(cx, |_, win, cx| {
                                    input.update(cx, |s, cx| s.focus(win, cx));
                                });
                                cx.notify();
                            }
                            PlatformEvent::TriggerProactive => {
                                app.trigger_proactive_now(cx);
                            }
                            PlatformEvent::QuitApp => {
                                crate::platform::cleanup_tray();
                                cx.quit();
                                return false;
                            }
                        }
                        true
                    })
                    .unwrap_or(false);
                if !keep {
                    break;
                }
            }
        })
        .detach();
    }

    pub fn trigger_proactive_now(&mut self, cx: &mut Context<Self>) {
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.trigger_proactive(&cfg).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Err(e)) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    app.set_banner(format!("触发主动冒泡失败：{e}"), true, cx);
                });
            }
        })
        .detach();
    }

    pub fn paste_clipboard_image(&mut self, cx: &mut Context<Self>) -> bool {
        // Quick check: if clipboard has text, let Textarea handle normal text paste synchronously
        if cx
            .read_from_clipboard()
            .and_then(|item| item.text())
            .map(|t| !t.is_empty())
            .unwrap_or(false)
        {
            return false;
        }
        // Offload potentially slow 4K screenshot decode/resize/encode off the UI thread
        let (tx, rx) = async_channel::bounded(1);
        std::thread::spawn(move || {
            let _ = tx.send_blocking(read_clipboard_image());
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Some(enc)) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    let preview = Arc::new(gpui_kit::Image::from_bytes(
                        ImageFormat::Png,
                        enc.png_preview.clone(),
                    ));
                    let label = enc.label.clone();
                    app.attached_image = Some(enc);
                    app.attached_preview = Some(preview);
                    app.set_banner(format!("已粘贴图片：{label}"), false, cx);
                });
            }
        })
        .detach();
        true
    }

    pub fn paste_clipboard_smart(&mut self, cx: &mut Context<Self>) -> bool {
        let files = read_clipboard_files();
        if !files.is_empty() {
            for p in files {
                self.attach_local_file_path(p, cx);
            }
            return true;
        }
        if let Some(txt) = cx.read_from_clipboard().and_then(|item| item.text()) {
            let candidates: Vec<String> = txt
                .lines()
                .map(|line| {
                    line.trim()
                        .trim_matches('"')
                        .trim_matches('\'')
                        .to_string()
                })
                .filter(|s| !s.is_empty())
                .collect();
            if !candidates.is_empty()
                && candidates.len() <= 10
                && candidates.iter().all(|p| {
                    let pb = PathBuf::from(p);
                    pb.is_absolute() && pb.is_file()
                })
            {
                for p in candidates {
                    self.attach_local_file_path(p, cx);
                }
                return true;
            }
        }
        self.paste_clipboard_image(cx)
    }

    pub fn pick_and_attach_any_file(&mut self, cx: &mut Context<Self>) {
        let (tx, rx) = async_channel::bounded(1);
        std::thread::spawn(move || {
            let _ = tx.send_blocking(pick_any_file_dialog());
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Some(path)) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    app.attach_local_file_path(path, cx);
                });
            }
        })
        .detach();
    }

    pub fn attach_local_file_path(&mut self, path: String, cx: &mut Context<Self>) {
        if is_image_path(&path) {
            let p_clone = path.clone();
            let (tx, rx) = async_channel::bounded(1);
            std::thread::spawn(move || {
                let _ = tx.send_blocking(load_image_file(&PathBuf::from(&p_clone)));
            });
            cx.spawn(async move |this, cx| {
                if let Ok(res) = rx.recv().await {
                    let _ = this.update(cx, |app, cx| match res {
                        Ok(enc) => {
                            let preview = Arc::new(gpui_kit::Image::from_bytes(
                                ImageFormat::Png,
                                enc.png_preview.clone(),
                            ));
                            let label = enc.label.clone();
                            app.attached_image = Some(enc);
                            app.attached_preview = Some(preview);
                            app.set_banner(format!("已附加图片：{label}"), false, cx);
                        }
                        Err(e) => {
                            app.set_banner(format!("读取图片失败：{e}"), true, cx);
                        }
                    });
                }
            })
            .detach();
            return;
        }

        self.uploading_count = self.uploading_count.saturating_add(1);
        cx.notify();
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let pb = PathBuf::from(&path);
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.upload_file(&cfg, &pb).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(res) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    app.uploading_count = app.uploading_count.saturating_sub(1);
                    match res {
                        Ok(item) => {
                            let name = item.filename.clone();
                            app.attached_files.push(item);
                            app.set_banner(format!("已上传附件：{name}"), false, cx);
                        }
                        Err(e) => {
                            app.set_banner(format!("上传文件失败：{e}"), true, cx);
                        }
                    }
                    cx.notify();
                });
            }
        })
        .detach();
    }

    pub fn remove_attached_file(&mut self, idx: usize, cx: &mut Context<Self>) {
        if idx < self.attached_files.len() {
            self.attached_files.remove(idx);
            cx.notify();
        }
    }

    pub fn clear_attached_image(&mut self, cx: &mut Context<Self>) {
        self.attached_image = None;
        self.attached_preview = None;
        cx.notify();
    }

    pub fn ensure_message_images_loaded(&mut self, cx: &mut Context<Self>) {
        // Only load images for visible messages & bound image_cache to 50 entries
        if self.image_cache.len() > 50 {
            let keep_keys: HashSet<String> = self
                .messages
                .iter()
                .rev()
                .take(self.visible_msg_limit.max(24))
                .filter_map(|m| m.image_url.clone())
                .collect();
            self.image_cache.retain(|k, _| keep_keys.contains(k));
        }

        let start_idx = self.messages.len().saturating_sub(self.visible_msg_limit.max(20));
        let urls: Vec<String> = self.messages[start_idx..]
            .iter()
            .filter_map(|m| m.image_url.clone())
            .filter(|u| !u.is_empty() && !self.image_cache.contains_key(u) && !self.image_loading.contains(u))
            .collect();

        let base_url = self.config.server_url.trim_end_matches('/').to_string();
        for url in urls {
            self.image_loading.insert(url.clone());
            if url.starts_with("data:") {
                let url_c = url.clone();
                let rt = self.rt.clone();
                let (tx, rx) = async_channel::bounded(1);
                rt.spawn_blocking(move || {
                    let parsed = url_c
                        .strip_prefix("data:")
                        .and_then(|rest| rest.split_once(";base64,"))
                        .and_then(|(meta, b64)| {
                            let bytes = base64::engine::general_purpose::STANDARD
                                .decode(b64.trim())
                                .ok()?;
                            let fmt = if meta.contains("png") {
                                ImageFormat::Png
                            } else if meta.contains("webp") {
                                ImageFormat::Webp
                            } else {
                                ImageFormat::Jpeg
                            };
                            Some((fmt, bytes))
                        });
                    let _ = tx.send_blocking(parsed);
                });
                cx.spawn(async move |this, cx| {
                    if let Ok(Some((fmt, bytes))) = rx.recv().await {
                        let arc = Arc::new(gpui_kit::Image::from_bytes(fmt, bytes));
                        let _ = this.update(cx, |app, cx| {
                            app.image_loading.remove(&url);
                            app.image_cache.insert(url, arc);
                            cx.notify();
                        });
                    } else {
                        let _ = this.update(cx, |app, _| {
                            app.image_loading.remove(&url);
                        });
                    }
                })
                .detach();
                continue;
            }

            let resolved = if url.starts_with("http://") || url.starts_with("https://") {
                url.clone()
            } else if url.starts_with('/') && !base_url.is_empty() {
                format!("{base_url}{url}")
            } else {
                self.image_loading.remove(&url);
                continue;
            };

            let client = self.client.clone();
            let rt = self.rt.clone();
            let (tx, rx) = async_channel::bounded(1);
            rt.spawn(async move {
                let _ = tx.send(client.fetch_image_bytes(&resolved).await).await;
            });
            cx.spawn(async move |this, cx| {
                if let Ok(Ok(bytes)) = rx.recv().await {
                    let fmt = if bytes.starts_with(&[0x89, b'P', b'N', b'G']) {
                        ImageFormat::Png
                    } else if bytes.starts_with(b"RIFF") {
                        ImageFormat::Webp
                    } else {
                        ImageFormat::Jpeg
                    };
                    let arc = Arc::new(gpui_kit::Image::from_bytes(fmt, bytes));
                    let _ = this.update(cx, |app, cx| {
                        app.image_loading.remove(&url);
                        app.image_cache.insert(url, arc);
                        cx.notify();
                    });
                } else {
                    let _ = this.update(cx, |app, _| {
                        app.image_loading.remove(&url);
                    });
                }
            })
            .detach();
        }
    }

    /// Cached Markdown `(subagent_title, SharedString)` lookup so GPUI's `TextView` hits its
    /// O(1) pointer fast-path on unchanged historical messages instead of re-allocating every frame!
    pub fn cached_markdown_parts(&self, key: &str, raw: &str) -> (Option<String>, SharedString) {
        let mut cache = self.md_cache.borrow_mut();
        if let Some((len, title, ss)) = cache.get(key) {
            if *len == raw.len() {
                return (title.clone(), ss.clone());
            }
        }
        if cache.len() > 256 {
            cache.clear();
        }
        let (title, body) = crate::markdown::extract_subagent_header(raw);
        let ss = SharedString::from(body.to_string());
        cache.insert(key.to_string(), (raw.len(), title.clone(), ss.clone()));
        (title, ss)
    }

    pub fn cached_plain_html(&self, key: &str, raw: &str) -> SharedString {
        let mut cache = self.plain_cache.borrow_mut();
        if let Some((len, ss)) = cache.get(key) {
            if *len == raw.len() {
                return ss.clone();
            }
        }
        if cache.len() > 256 {
            cache.clear();
        }
        let ss = crate::markdown::escape_plain_to_html(raw);
        cache.insert(key.to_string(), (raw.len(), ss.clone()));
        ss
    }

    pub fn palette(&self) -> ArgusPalette {
        ArgusPalette::of(self.dark)
    }

    pub fn toggle_theme(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        self.dark = !self.dark;
        self.config.dark_mode = Some(self.dark);
        let _ = self.config.save();
        sync_gpui_theme(self.dark, Some(window), cx);
        cx.notify();
    }

    pub fn switch_page(&mut self, page: NavPage, window: &mut Window, cx: &mut Context<Self>) {
        if self.active_page != page {
            self.active_page = page;
            self.page_seq = self.page_seq.wrapping_add(1);
        }
        match page {
            NavPage::Workspace => self.refresh_workspace(Some(window), cx),
            NavPage::Memories => self.refresh_memories(cx),
            NavPage::Subagents => self.refresh_tasks(cx),
            NavPage::Settings => self.refresh_runtime_settings(Some(window), cx),
            NavPage::Chat => {
                self.smooth_scroll_rem = 0.0;
                self.scroll_chat_to_bottom(true);
                self.refresh_conversations(cx);
                self.reload_current_messages_force(true, cx);
                if let Some(root_id) = self.root_conv_id() {
                    self.refresh_side_threads(root_id.clone(), cx);
                    self.refresh_queue(root_id.clone(), cx);
                    self.refresh_awaiting(root_id, cx);
                }
            }
        }
        cx.notify();
    }

    pub fn set_banner(&mut self, msg: impl Into<String>, is_error: bool, cx: &mut Context<Self>) {
        self.banner_seq = self.banner_seq.wrapping_add(1);
        let my_seq = self.banner_seq;
        self.banner = Some((msg.into(), is_error));
        cx.notify();
        let delay = if is_error {
            Duration::from_millis(4500)
        } else {
            Duration::from_millis(2600)
        };
        cx.spawn(async move |this, cx| {
            cx.background_executor().timer(delay).await;
            let _ = this.update(cx, |app, cx| {
                if app.banner_seq == my_seq {
                    app.banner = None;
                    cx.notify();
                }
            });
        })
        .detach();
    }

    pub fn set_task_toast(&mut self, msg: String, cx: &mut Context<Self>) {
        self.toast_seq = self.toast_seq.wrapping_add(1);
        let my_seq = self.toast_seq;
        self.task_toast = Some(msg);
        cx.notify();
        cx.spawn(async move |this, cx| {
            cx.background_executor()
                .timer(Duration::from_millis(4500))
                .await;
            let _ = this.update(cx, |app, cx| {
                if app.toast_seq == my_seq {
                    app.task_toast = None;
                    cx.notify();
                }
            });
        })
        .detach();
    }

    pub fn refresh_all(&mut self, window: Option<&mut Window>, cx: &mut Context<Self>) {
        self.check_health(cx);
        self.refresh_conversations(cx);
        self.sync_active_turns(cx);
        self.refresh_tasks(cx);
        self.refresh_memories(cx);
        self.refresh_workspace(window, cx);
    }

    pub fn sync_active_turns(&mut self, cx: &mut Context<Self>) {
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.list_active_turns(&cfg).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(turns)) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    let server_cids: HashSet<String> = turns
                        .iter()
                        .filter(|t| !t.conversation_id.is_empty() && !t.message_id.is_empty())
                        .map(|t| t.conversation_id.clone())
                        .collect();

                    // Prune finished takeovers that completed while disconnected!
                    let finished: Vec<String> = app
                        .active_takeovers
                        .keys()
                        .filter(|cid| !server_cids.contains(*cid))
                        .cloned()
                        .collect();
                    let mut need_reload_current = false;
                    for cid in finished {
                        app.active_takeovers.remove(&cid);
                        if app.current_conv_id.as_deref() == Some(cid.as_str()) {
                            need_reload_current = true;
                        }
                    }

                    for t in turns {
                        if t.conversation_id.is_empty() || t.message_id.is_empty() {
                            continue;
                        }
                        if app.active_streams.contains_key(&t.conversation_id) {
                            continue;
                        }
                        let msg = MessageItem {
                            id: t.message_id.clone(),
                            conversation_id: t.conversation_id.clone(),
                            role: "assistant".into(),
                            content: t.content.clone(),
                            image_url: t.image_url.clone(),
                            tool_events: t.tool_events.clone(),
                            sender_id: t.sender_id.clone(),
                            sender_name: t.sender_name.clone(),
                            sender_avatar: t.sender_avatar.clone(),
                            sender_role: t.sender_role.clone(),
                        };
                        app.active_takeovers.insert(
                            t.conversation_id.clone(),
                            ActiveTakeover {
                                assistant_msg: msg.clone(),
                                live_status: t.status.clone(),
                                started_at: std::time::Instant::now(),
                            },
                        );
                        if app.current_conv_id.as_deref() == Some(t.conversation_id.as_str()) {
                            if let Some(existing) = app
                                .messages
                                .iter_mut()
                                .find(|m| m.id == msg.id || (m.role == "assistant" && m.id.starts_with("a-")))
                            {
                                *existing = msg;
                            } else {
                                app.messages.push(msg);
                            }
                            app.scroll_chat_to_bottom(false);
                        }
                    }
                    if need_reload_current {
                        app.reload_current_messages(cx);
                    }
                    cx.notify();
                });
            }
        })
        .detach();
    }

    pub fn check_health(&mut self, cx: &mut Context<Self>) {
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let h = client.health(&cfg).await;
            let p = client.list_personas(&cfg).await.ok();
            let _ = tx.send((h, p)).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok((h_res, p_opt)) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    match h_res {
                        Ok(h) => {
                            app.online = true;
                            app.runtime_cfg.default_model = h.default_model;
                            if !h.reasoning_effort.is_empty() {
                                app.runtime_cfg.reasoning_effort = h.reasoning_effort.clone();
                                app.set_effort = h.reasoning_effort;
                            }
                        }
                        Err(_) => {
                            app.online = false;
                        }
                    }
                    if let Some(ps) = p_opt {
                        if !ps.is_empty() {
                            app.personas = ps;
                        }
                    }
                    cx.notify();
                });
            }
        })
        .detach();
    }

    fn start_bg_event_loop(&mut self, cx: &mut Context<Self>) {
        let client = self.client.clone();
        let shared_cfg = self.shared_config.clone();
        let rt = self.rt.clone();
        let (tx, rx) = async_channel::unbounded::<BgEvent>();
        rt.spawn(async move {
            let mut backoff_secs: u64 = 1;
            loop {
                let cfg = shared_cfg.read().map(|g| g.clone()).unwrap_or_default();
                let connected_once = client.subscribe_events(&cfg, tx.clone()).await;
                if connected_once {
                    backoff_secs = 1;
                }
                tokio::time::sleep(Duration::from_secs(backoff_secs)).await;
                backoff_secs = (backoff_secs * 2).min(15);
            }
        });
        let mut had_connected_before = false;
        cx.spawn(async move |this, cx| {
            let mut batch: Vec<BgEvent> = Vec::with_capacity(32);
            while let Ok(first_ev) = rx.recv().await {
                batch.clear();
                batch.push(first_ev);
                while let Ok(more) = rx.try_recv() {
                    batch.push(more);
                }
                let only_takeover_deltas = batch
                    .iter()
                    .all(|e| matches!(e, BgEvent::TakeoverDelta { .. }));
                let keep = this
                    .update(cx, |app, cx| {
                        let mut need_scroll = false;
                        for ev in batch.drain(..) {
                            match ev {
                                BgEvent::Connected => {
                                    app.online = true;
                                    if had_connected_before {
                                        // Reconcile any missed messages/turns/subagent tasks after restart, sleep, or Wi-Fi drop
                                        app.sync_active_turns(cx);
                                        app.refresh_tasks(cx);
                                        app.refresh_conversations(cx);
                                        app.reload_current_messages(cx);
                                        if let Some(root_id) = app.root_conv_id() {
                                            app.refresh_side_threads(root_id.clone(), cx);
                                            app.refresh_queue(root_id.clone(), cx);
                                            app.refresh_awaiting(root_id, cx);
                                        }
                                        if app.side_panel.is_some() {
                                            app.refresh_side_panel_messages(cx);
                                        }
                                    }
                                    had_connected_before = true;
                                }
                                BgEvent::Disconnected => {
                                    app.online = false;
                                }
                                BgEvent::TaskCreated(t) | BgEvent::TaskUpdate(t) => {
                                    let t_sid = t.session_id.clone();
                                    let refresh_sp = app.sync_side_panel_from_task(&t);
                                    app.upsert_task(t);
                                    if refresh_sp {
                                        app.refresh_side_panel_messages(cx);
                                    }
                                    if let Some(root_id) = app.root_conv_id() {
                                        app.refresh_awaiting(root_id, cx);
                                    }
                                    if !t_sid.is_empty() {
                                        let viewing_this_bot = app
                                            .active_bot_item()
                                            .map(|b| b.session_id == t_sid)
                                            .unwrap_or(false);
                                        if viewing_this_bot {
                                            need_scroll = true;
                                        }
                                    }
                                }
                                BgEvent::TakeoverStart {
                                    conversation_id,
                                    message_id,
                                    status,
                                    sender_id,
                                    sender_name,
                                    sender_avatar,
                                    sender_role,
                                } => {
                                    // Originating client already streams directly via /api/chat/stream
                                    if app.active_streams.contains_key(&conversation_id) {
                                        continue;
                                    }
                                    let msg = if let Some(tk) = app.active_takeovers.get_mut(&conversation_id) {
                                        if tk.assistant_msg.id == message_id {
                                            tk.live_status = Some(status.clone());
                                            if !tk.assistant_msg.tool_events.iter().any(|e| e == &status) {
                                                tk.assistant_msg.tool_events.push(status.clone());
                                            }
                                            tk.assistant_msg.clone()
                                        } else {
                                            let fresh = MessageItem {
                                                id: message_id.clone(),
                                                conversation_id: conversation_id.clone(),
                                                role: "assistant".into(),
                                                content: String::new(),
                                                image_url: None,
                                                tool_events: vec![status.clone()],
                                                sender_id: sender_id.clone(),
                                                sender_name: sender_name.clone(),
                                                sender_avatar: sender_avatar.clone(),
                                                sender_role: sender_role.clone(),
                                            };
                                            *tk = ActiveTakeover {
                                                assistant_msg: fresh.clone(),
                                                live_status: Some(status),
                                                started_at: std::time::Instant::now(),
                                            };
                                            fresh
                                        }
                                    } else {
                                        let fresh = MessageItem {
                                            id: message_id.clone(),
                                            conversation_id: conversation_id.clone(),
                                            role: "assistant".into(),
                                            content: String::new(),
                                            image_url: None,
                                            tool_events: vec![status.clone()],
                                            sender_id: sender_id.clone(),
                                            sender_name: sender_name.clone(),
                                            sender_avatar: sender_avatar.clone(),
                                            sender_role: sender_role.clone(),
                                        };
                                        app.active_takeovers.insert(
                                            conversation_id.clone(),
                                            ActiveTakeover {
                                                assistant_msg: fresh.clone(),
                                                live_status: Some(status),
                                                started_at: std::time::Instant::now(),
                                            },
                                        );
                                        fresh
                                    };
                                    let same = app.current_conv_id.is_none()
                                        || app.current_conv_id.as_deref()
                                            == Some(conversation_id.as_str());
                                    if same && !app.is_current_streaming() {
                                        if let Some(existing) = app.messages.iter_mut().find(|m| m.id == message_id) {
                                            existing.tool_events = msg.tool_events.clone();
                                        } else {
                                            app.messages.push(msg.clone());
                                        }
                                        need_scroll = true;
                                    }
                                    if app.is_side_panel_watching(&conversation_id) {
                                        if let Some(existing) = app
                                            .side_panel_messages
                                            .iter_mut()
                                            .find(|m| m.id == message_id)
                                        {
                                            existing.tool_events = msg.tool_events;
                                        } else {
                                            app.side_panel_messages.push(msg);
                                        }
                                        app.side_panel_scroll.scroll_to_bottom();
                                    }
                                }
                                BgEvent::TakeoverDelta {
                                    conversation_id,
                                    message_id,
                                    delta,
                                } => {
                                    if app.active_streams.contains_key(&conversation_id) {
                                        continue;
                                    }
                                    let entry = app
                                        .active_takeovers
                                        .entry(conversation_id.clone())
                                        .or_insert_with(|| ActiveTakeover {
                                            assistant_msg: MessageItem {
                                                id: message_id.clone(),
                                                conversation_id: conversation_id.clone(),
                                                role: "assistant".into(),
                                                content: String::new(),
                                                image_url: None,
                                                tool_events: Vec::new(),
                                                sender_id: String::new(),
                                                sender_name: String::new(),
                                                sender_avatar: String::new(),
                                                sender_role: String::new(),
                                            },
                                            live_status: None,
                                            started_at: std::time::Instant::now(),
                                        });
                                    entry.live_status = None;
                                    entry.assistant_msg.content.push_str(&delta);
                                    let same = app.current_conv_id.is_none()
                                        || app.current_conv_id.as_deref()
                                            == Some(conversation_id.as_str());
                                    if same {
                                        if let Some(m) =
                                            app.messages.iter_mut().find(|m| m.id == message_id)
                                        {
                                            m.content.push_str(&delta);
                                        } else if !app.is_current_streaming() {
                                            if let Some(tk) =
                                                app.active_takeovers.get(&conversation_id)
                                            {
                                                app.messages.push(tk.assistant_msg.clone());
                                            }
                                        }
                                        need_scroll = true;
                                    }
                                    if app.is_side_panel_watching(&conversation_id) {
                                        if let Some(m) = app
                                            .side_panel_messages
                                            .iter_mut()
                                            .find(|m| m.id == message_id)
                                        {
                                            m.content.push_str(&delta);
                                        } else if let Some(tk) =
                                            app.active_takeovers.get(&conversation_id)
                                        {
                                            app.side_panel_messages.push(tk.assistant_msg.clone());
                                        }
                                        app.side_panel_scroll.scroll_to_bottom();
                                    }
                                }
                                BgEvent::TurnDone {
                                    conversation_id,
                                    message_id,
                                    message,
                                } => {
                                    if app.active_streams.contains_key(&conversation_id) {
                                        continue;
                                    }
                                    let had_takeover =
                                        app.active_takeovers.remove(&conversation_id).is_some();
                                    let same = app.current_conv_id.is_none()
                                        || app.current_conv_id.as_deref()
                                            == Some(conversation_id.as_str());
                                    let sp_watching = app.is_side_panel_watching(&conversation_id);
                                    if sp_watching {
                                        if let Some(msg) = message.clone() {
                                            if let Some(existing) = app
                                                .side_panel_messages
                                                .iter_mut()
                                                .find(|m| m.id == msg.id || m.id == message_id)
                                            {
                                                *existing = msg;
                                            } else {
                                                app.side_panel_messages.push(msg);
                                            }
                                            app.side_panel_scroll.scroll_to_bottom();
                                        } else {
                                            app.refresh_side_panel_messages(cx);
                                        }
                                    }
                                    if same {
                                        if let Some(msg) = message {
                                            if let Some(existing) = app.messages.iter_mut().find(
                                                |m| m.id == msg.id || m.id == message_id,
                                            ) {
                                                *existing = msg;
                                                app.ensure_message_images_loaded(cx);
                                                need_scroll = true;
                                            } else if had_takeover {
                                                let dup_tail = app
                                                    .messages
                                                    .last()
                                                    .map(|m| {
                                                        m.role == "assistant"
                                                            && m.content == msg.content
                                                    })
                                                    .unwrap_or(false);
                                                if !dup_tail {
                                                    app.messages.push(msg);
                                                    app.ensure_message_images_loaded(cx);
                                                    need_scroll = true;
                                                }
                                            }
                                        }
                                    }
                                    if let Some(root_id) = app.root_conv_id() {
                                        if root_id == conversation_id
                                            || app.current_conv_id.as_deref()
                                                == Some(conversation_id.as_str())
                                        {
                                            app.refresh_queue(root_id.clone(), cx);
                                            app.refresh_awaiting(root_id, cx);
                                        }
                                    }
                                    app.refresh_conversations(cx);
                                }
                                BgEvent::TaskDone { task, message } => {
                                    let title = task.title.clone();
                                    let cid = task.conversation_id.clone();
                                    let summary_preview: String =
                                        task.result.chars().take(90).collect();
                                    app.active_takeovers.remove(&cid);
                                    let refresh_sp = app.sync_side_panel_from_task(&task);
                                    app.upsert_task(task);
                                    if refresh_sp {
                                        app.refresh_side_panel_messages(cx);
                                    }
                                    if let Some(root_id) = app.root_conv_id() {
                                        app.refresh_awaiting(root_id, cx);
                                    }
                                    app.set_task_toast(
                                        format!("后台子智能体已完成：{title}（已归档工作区）"),
                                        cx,
                                    );
                                    show_tray_notification(
                                        &format!("Yuki 子智能体已完成 · {title}"),
                                        &summary_preview,
                                    );
                                    if let Some(msg) = message {
                                        let same = app.current_conv_id.is_none()
                                            || app.current_conv_id.as_deref() == Some(cid.as_str());
                                        if same {
                                            if let Some(existing) =
                                                app.messages.iter_mut().find(|m| m.id == msg.id)
                                            {
                                                *existing = msg;
                                                app.ensure_message_images_loaded(cx);
                                                need_scroll = true;
                                            } else {
                                                app.push_or_defer_bg_message(msg, cx);
                                            }
                                        }
                                    }
                                    app.refresh_conversations(cx);
                                }
                                BgEvent::TaskFailed(t) => {
                                    app.active_takeovers.remove(&t.conversation_id);
                                    let refresh_sp = app.sync_side_panel_from_task(&t);
                                    app.set_task_toast(format!("子智能体失败：{}", t.title), cx);
                                    app.upsert_task(t);
                                    if refresh_sp {
                                        app.refresh_side_panel_messages(cx);
                                    }
                                    if let Some(root_id) = app.root_conv_id() {
                                        app.refresh_awaiting(root_id, cx);
                                    }
                                }
                                BgEvent::ProactiveMessage {
                                    title,
                                    body,
                                    conversation_id,
                                    message,
                                } => {
                                    if !body.trim().is_empty() {
                                        let preview: String = body.chars().take(42).collect();
                                        app.set_task_toast(format!("❄ {title}：{preview}"), cx);
                                        show_tray_notification(&format!("Yuki · {title}"), &body);
                                    }
                                    if let Some(msg) = message {
                                        let same = app.current_conv_id.is_none()
                                            || app.current_conv_id.as_deref()
                                                == Some(conversation_id.as_str());
                                        if same {
                                            if app.current_conv_id.is_none()
                                                && !conversation_id.is_empty()
                                            {
                                                app.current_conv_id = Some(conversation_id);
                                            }
                                            app.push_or_defer_bg_message(msg, cx);
                                        }
                                    }
                                    app.refresh_conversations(cx);
                                }
                                BgEvent::BotUpdated(bot) => {
                                    let bid = bot.id.clone();
                                    let is_side_thread = bot.thread_kind == "side_thread"
                                        || !bot.parent_conv_id.is_empty();
                                    if is_side_thread {
                                        if !bot.parent_conv_id.is_empty() {
                                            if let Some(list) =
                                                app.side_threads.get_mut(&bot.parent_conv_id)
                                            {
                                                if let Some(th) =
                                                    list.iter_mut().find(|t| t.id == bid)
                                                {
                                                    th.bot_status = bot.bot_status.clone();
                                                    if !bot.title.is_empty() {
                                                        th.title = bot.title.clone();
                                                    }
                                                }
                                            }
                                        }
                                    } else {
                                        app.conversations.retain(|c| c.id != bid);
                                        if bot.kind == "master" {
                                            app.conversations.insert(0, bot);
                                        } else {
                                            let insert_at = app
                                                .conversations
                                                .iter()
                                                .position(|c| c.kind != "master")
                                                .unwrap_or(app.conversations.len());
                                            app.conversations.insert(insert_at, bot);
                                        }
                                    }
                                    // Refresh current worker bot messages live both when a new order starts AND when it finishes
                                    if !app.is_conv_streaming(&bid)
                                        && app.current_conv_id.as_deref() == Some(bid.as_str())
                                    {
                                        app.reload_current_messages(cx);
                                    }
                                    if app.is_side_panel_watching(&bid) {
                                        app.refresh_side_panel_messages(cx);
                                    }
                                }
                                BgEvent::CollabSync { conversation_id } => {
                                    if let Some(root_id) = app.root_conv_id() {
                                        if conversation_id.is_empty()
                                            || conversation_id == root_id
                                            || app.current_conv_id.as_deref()
                                                == Some(conversation_id.as_str())
                                        {
                                            app.refresh_side_threads(root_id.clone(), cx);
                                            app.refresh_queue(root_id.clone(), cx);
                                            app.refresh_awaiting(root_id, cx);
                                        }
                                    }
                                }
                            }
                        }
                        if need_scroll {
                            app.scroll_chat_to_bottom(false);
                        }
                        cx.notify();
                        true
                    })
                    .unwrap_or(false);
                if !keep {
                    break;
                }
                if only_takeover_deltas {
                    cx.background_executor()
                        .timer(Duration::from_millis(crate::platform::frame_interval_ms()))
                        .await;
                }
            }
        })
        .detach();
    }

    fn upsert_task(&mut self, task: SubagentTaskItem) {
        if task.status == "running" {
            self.task_started_at
                .entry(task.id.clone())
                .or_insert_with(std::time::Instant::now);
        } else {
            self.task_started_at.remove(&task.id);
        }
        self.tasks.retain(|t| t.id != task.id);
        self.tasks.insert(0, task);
    }

    pub fn toggle_trace(&mut self, key: String, is_live: bool, cx: &mut Context<Self>) {
        if is_live {
            if !self.collapsed_live_traces.remove(&key) {
                self.collapsed_live_traces.insert(key);
            }
        } else if !self.expanded_traces.remove(&key) {
            self.expanded_traces.insert(key);
        }
        cx.notify();
    }

    pub fn is_trace_expanded(&self, key: &str, is_live: bool) -> bool {
        if is_live {
            !self.collapsed_live_traces.contains(key)
        } else {
            self.expanded_traces.contains(key)
        }
    }

    pub fn current_stream_elapsed_secs(&self) -> Option<u64> {
        let key = self.current_conv_key();
        self.active_streams
            .get(&key)
            .map(|s| s.started_at.elapsed().as_secs())
            .or_else(|| {
                self.active_takeovers
                    .get(&key)
                    .map(|t| t.started_at.elapsed().as_secs())
            })
    }

    pub fn is_chat_near_bottom(&self) -> bool {
        let max_y: f32 = self.chat_scroll.max_offset().y.into();
        let cur_y: f32 = (-self.chat_scroll.offset().y).into();
        max_y <= 1.0 || (max_y - cur_y) <= 110.0
    }

    pub fn scroll_chat_to_bottom(&mut self, force: bool) {
        if force || self.is_chat_near_bottom() {
            self.smooth_scroll_rem = 0.0;
            self.chat_scroll.scroll_to_bottom();
            if force {
                self.pending_scroll_bottom_frames = 14;
            } else {
                self.pending_scroll_bottom_frames = self.pending_scroll_bottom_frames.max(2);
            }
        }
    }

    pub fn smooth_jump_to_bottom(&mut self, cx: &mut Context<Self>) {
        let max_y: f32 = self.chat_scroll.max_offset().y.into();
        let cur_y: f32 = (-self.chat_scroll.offset().y).into();
        let dist = (max_y - cur_y).max(0.0);
        if dist > 1800.0 || dist <= 2.0 {
            self.scroll_chat_to_bottom(true);
        } else {
            self.pending_scroll_bottom_frames = 0;
            self.smooth_scroll_rem = -dist;
            self.smooth_scroll_last = std::time::Instant::now();
        }
        cx.notify();
    }

    pub fn handle_chat_wheel(&mut self, ev: &ScrollEvent, cx: &mut Context<Self>) {
        if ev.delta.precise() {
            self.pending_scroll_bottom_frames = 0;
            self.smooth_scroll_rem = 0.0;
            return;
        }
        let dy: f32 = ev.delta.pixel_delta(px(38.)).y.into();
        if dy.abs() <= 0.01 {
            return;
        }
        self.pending_scroll_bottom_frames = 0;
        let starting_gesture = self.smooth_scroll_rem.abs() < 0.4;
        if self.smooth_scroll_rem * dy < 0.0 {
            self.smooth_scroll_rem = 0.0;
        }
        self.smooth_scroll_rem = (self.smooth_scroll_rem + dy).clamp(-2600.0, 2600.0);
        if starting_gesture {
            self.smooth_scroll_last = std::time::Instant::now();
        }
        cx.stop_propagation();
        cx.notify();
    }

    pub fn set_target_fps(&mut self, fps: u32, cx: &mut Context<Self>) {
        self.config.target_fps = fps;
        let _ = self.config.save();
        let eff = self.config.effective_target_fps(self.display_hz);
        crate::platform::set_target_fps(eff);
        self.set_banner(
            format!("已切换刷新率上限为 {eff} FPS（显示器原生 {}Hz）", self.display_hz),
            false,
            cx,
        );
    }

    pub fn current_conv_key(&self) -> String {
        self.current_conv_id
            .clone()
            .unwrap_or_else(|| "__pending__".to_string())
    }

    pub fn is_conv_streaming(&self, conv_id: &str) -> bool {
        self.active_streams.contains_key(conv_id) || self.active_takeovers.contains_key(conv_id)
    }

    pub fn is_current_streaming(&self) -> bool {
        self.active_streams.contains_key(&self.current_conv_key())
    }

    pub fn is_current_busy(&self) -> bool {
        let key = self.current_conv_key();
        self.active_streams.contains_key(&key) || self.active_takeovers.contains_key(&key)
    }

    pub fn has_any_stream(&self) -> bool {
        !self.active_streams.is_empty() || !self.active_takeovers.is_empty()
    }

    pub fn current_live_status(&self) -> Option<String> {
        let key = self.current_conv_key();
        self.active_streams
            .get(&key)
            .and_then(|s| s.live_status.clone())
            .or_else(|| {
                self.active_takeovers
                    .get(&key)
                    .and_then(|t| t.live_status.clone())
            })
    }

    pub fn current_streaming_msg_id(&self) -> Option<String> {
        let key = self.current_conv_key();
        self.active_streams
            .get(&key)
            .map(|s| s.assistant_msg.id.clone())
            .or_else(|| {
                self.active_takeovers
                    .get(&key)
                    .map(|t| t.assistant_msg.id.clone())
            })
    }

    pub fn streaming_state_for_msg(&self, msg_id: &str) -> (bool, Option<String>) {
        let key = self.current_conv_key();
        if let Some(st) = self.active_streams.get(&key) {
            if st.is_group {
                if let Some((_, status)) = st.speaker_msgs.get(msg_id) {
                    return (true, status.clone());
                }
            } else if st.assistant_msg.id == msg_id {
                return (true, st.live_status.clone());
            }
        }
        if let Some(tk) = self.active_takeovers.get(&key) {
            if tk.assistant_msg.id == msg_id {
                return (true, tk.live_status.clone());
            }
        }
        (false, None)
    }

    fn find_stream_key_by_gen(&self, seq: u64) -> Option<String> {
        self.active_streams
            .iter()
            .find(|(_, s)| s.seq == seq)
            .map(|(k, _)| k.clone())
    }

    fn merge_active_stream_into_messages(&self, conv_id: &str, mut msgs: Vec<MessageItem>) -> Vec<MessageItem> {
        if let Some(st) = self.active_streams.get(conv_id) {
            let has_user = msgs
                .last()
                .map(|m| m.role == "user" && m.content == st.user_msg.content)
                .unwrap_or(false)
                || msgs.iter().rev().take(3).any(|m| {
                    m.id == st.user_msg.id || (m.role == "user" && m.content == st.user_msg.content)
                });
            if !has_user {
                msgs.push(st.user_msg.clone());
            }
            if st.is_group {
                for (sp_msg, _) in st.speaker_msgs.values() {
                    if !msgs.iter().any(|m| m.id == sp_msg.id) {
                        msgs.push(sp_msg.clone());
                    }
                }
            } else if !msgs.iter().any(|m| m.id == st.assistant_msg.id) {
                msgs.push(st.assistant_msg.clone());
            }
        }
        if let Some(tk) = self.active_takeovers.get(conv_id) {
            if !msgs.iter().any(|m| m.id == tk.assistant_msg.id) {
                msgs.push(tk.assistant_msg.clone());
            }
        }
        msgs
    }

    pub fn root_conv_id(&self) -> Option<String> {
        self.active_root_conv_id
            .clone()
            .or_else(|| self.current_conv_id.clone())
    }

    pub fn active_bot_item(&self) -> Option<&ConversationItem> {
        self.root_conv_id()
            .and_then(|cid| self.conversations.iter().find(|c| c.id == cid))
    }

    pub fn active_side_threads(&self) -> &[SideThreadItem] {
        self.active_root_conv_id
            .as_deref()
            .and_then(|rid| self.side_threads.get(rid))
            .map(|v| v.as_slice())
            .unwrap_or(&[])
    }

    pub fn is_root_bot_busy(&self, root_id: &str) -> bool {
        if self.is_conv_streaming(root_id) {
            return true;
        }
        if let Some(threads) = self.side_threads.get(root_id) {
            for t in threads {
                if !t.archived && (t.bot_status == "running" || self.is_conv_streaming(&t.id)) {
                    return true;
                }
            }
        }
        false
    }

    pub fn resolve_task_bot_name(&self, t: &SubagentTaskItem) -> String {
        if !t.bot_name.trim().is_empty() {
            return t.bot_name.clone();
        }
        if !t.bot_conv_id.is_empty() {
            if let Some(c) = self.conversations.iter().find(|c| c.id == t.bot_conv_id) {
                return c.title.clone();
            }
        }
        if !t.session_id.is_empty() {
            if let Some(c) = self
                .conversations
                .iter()
                .find(|c| !c.session_id.is_empty() && c.session_id == t.session_id)
            {
                return c.title.clone();
            }
        }
        "子智能体".to_string()
    }

    pub fn resolve_task_bot_conv_id(&self, t: &SubagentTaskItem) -> String {
        if !t.bot_conv_id.is_empty() {
            return t.bot_conv_id.clone();
        }
        if !t.session_id.is_empty() {
            if let Some(c) = self
                .conversations
                .iter()
                .find(|c| !c.session_id.is_empty() && c.session_id == t.session_id)
            {
                return c.id.clone();
            }
        }
        String::new()
    }

    pub fn is_side_panel_watching(&self, conv_id: &str) -> bool {
        if conv_id.is_empty() {
            return false;
        }
        self.side_panel
            .as_ref()
            .map(|sp| sp.effective_conv_id() == conv_id || sp.bot_conv_id == conv_id)
            .unwrap_or(false)
    }

    fn sync_side_panel_from_task(&mut self, t: &SubagentTaskItem) -> bool {
        let bot_name = self.resolve_task_bot_name(t);
        let bot_conv_id = self.resolve_task_bot_conv_id(t);
        if let Some(sp) = self.side_panel.as_mut() {
            if sp.task_id == t.id {
                sp.status = t.status.clone();
                if !t.outcome.is_empty() {
                    sp.outcome = t.outcome.clone();
                }
                if !t.verification_status.is_empty() {
                    sp.verification_status = t.verification_status.clone();
                }
                if !t.verification_reason.is_empty() {
                    sp.verification_reason = t.verification_reason.clone();
                }
                if !t.delivery_status.is_empty() {
                    sp.delivery_status = t.delivery_status.clone();
                }
                if !t.delivery_error.is_empty() {
                    sp.delivery_error = t.delivery_error.clone();
                }
                if !t.failure_reason.is_empty() {
                    sp.failure_reason = t.failure_reason.clone();
                }
                if !t.progress_text.is_empty() {
                    sp.progress_text = t.progress_text.clone();
                }
                if !t.report_path.is_empty() {
                    sp.report_path = t.report_path.clone();
                }
                if !t.thread_conv_id.is_empty() {
                    sp.thread_conv_id = t.thread_conv_id.clone();
                }
                if !bot_conv_id.is_empty() && sp.bot_conv_id.is_empty() {
                    sp.bot_conv_id = bot_conv_id;
                }
                if !bot_name.is_empty() && sp.bot_name.is_empty() {
                    sp.bot_name = bot_name;
                }
                if t.task_version > 0 {
                    sp.task_version = t.task_version;
                }
                if t.instruction_version > 0 {
                    sp.instruction_version = t.instruction_version;
                }
                return true;
            }
        }
        false
    }

    fn sync_chat_placeholder(&self, cx: &mut Context<Self>) {
        let placeholder = if let Some(tid) = self.active_thread_id.as_deref() {
            let th_title = self
                .active_side_threads()
                .iter()
                .find(|t| t.id == tid)
                .map(|t| t.title.clone())
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| "独立子线程".to_string());
            format!("在子线程「{th_title}」发消息…（不阻塞主对话 · Enter 发送）")
        } else {
            match self.active_bot_item() {
                Some(b) if b.kind == "group" => {
                    format!("在「{}」发消息，点下方 @ 芯片或输入 @名字 点名…", b.title)
                }
                Some(b) if b.kind != "master" => {
                    format!("给 {} 发消息…（Enter 发送 · Shift+Enter 换行）", b.title)
                }
                _ => "问 Yuki 任何事…（Enter 发送 · Shift+Enter 换行）".to_string(),
            }
        };
        let input = self.chat_input.clone();
        let _ = self.main_window.update(cx, |_, win, cx| {
            input.update(cx, |s, cx| s.set_placeholder(placeholder, win, cx));
        });
    }

    // ── Chat Actions ────────────────────────────────────────────────────────

    pub fn start_new_chat(&mut self, cx: &mut Context<Self>) {
        // Keep any existing bot streams running in the background when switching away
        self.pending_bg_messages.clear();
        self.active_root_conv_id = None;
        self.active_thread_id = None;
        self.current_conv_id = None;
        self.queued_messages.clear();
        self.awaiting_tasks.clear();
        self.recent_awaiting_tasks.clear();
        self.messages.clear();
        self.sync_chat_placeholder(cx);
        cx.notify();
    }

    pub fn select_conversation(&mut self, conv_id: String, cx: &mut Context<Self>) {
        if self.active_root_conv_id.as_deref() == Some(conv_id.as_str())
            && self.active_thread_id.is_none()
            && self.current_conv_id.as_deref() == Some(conv_id.as_str())
            && !self.messages.is_empty()
        {
            return;
        }
        // Save current messages to cache before switching so switching bots never flashes stale Bot A content
        if let Some(old_id) = self.current_conv_id.clone() {
            if !self.messages.is_empty() {
                self.per_conv_messages.insert(old_id, self.messages.clone());
            }
        }
        let switched_root = self.active_root_conv_id.as_deref() != Some(conv_id.as_str());
        self.pending_bg_messages.clear();
        self.visible_msg_limit = 14;
        self.conv_seq = self.conv_seq.wrapping_add(1);
        self.active_root_conv_id = Some(conv_id.clone());
        self.active_thread_id = None;
        self.current_conv_id = Some(conv_id.clone());
        if switched_root {
            self.queued_messages.clear();
            self.awaiting_tasks.clear();
            self.recent_awaiting_tasks.clear();
        }
        let cached = self.per_conv_messages.get(&conv_id).cloned().unwrap_or_default();
        self.messages = self.merge_active_stream_into_messages(&conv_id, cached);
        self.sync_chat_placeholder(cx);
        self.scroll_chat_to_bottom(true);
        cx.notify();

        self.refresh_side_threads(conv_id.clone(), cx);
        self.refresh_queue(conv_id.clone(), cx);
        self.refresh_awaiting(conv_id.clone(), cx);

        self.msg_fetch_seq = self.msg_fetch_seq.wrapping_add(1);
        let my_seq = self.msg_fetch_seq;
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let cid_fetch = conv_id.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.list_messages(&cfg, &cid_fetch).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(msgs)) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    app.per_conv_messages.insert(conv_id.clone(), msgs.clone());
                    if app.msg_fetch_seq == my_seq
                        && app.current_conv_id.as_deref() == Some(conv_id.as_str())
                    {
                        app.messages = app.merge_active_stream_into_messages(&conv_id, msgs);
                        app.ensure_message_images_loaded(cx);
                        app.scroll_chat_to_bottom(true);
                        cx.notify();
                    }
                });
            }
        })
        .detach();
    }

    pub fn select_side_thread(&mut self, thread_id: Option<String>, cx: &mut Context<Self>) {
        let Some(root_id) = self.root_conv_id() else {
            return;
        };
        let target_cid = thread_id.clone().unwrap_or_else(|| root_id.clone());
        if self.current_conv_id.as_deref() == Some(target_cid.as_str())
            && self.active_thread_id == thread_id
        {
            return;
        }
        if let Some(old_id) = self.current_conv_id.clone() {
            if !self.messages.is_empty() {
                self.per_conv_messages.insert(old_id, self.messages.clone());
            }
        }
        self.pending_bg_messages.clear();
        self.visible_msg_limit = 14;
        self.conv_seq = self.conv_seq.wrapping_add(1);
        self.active_root_conv_id = Some(root_id.clone());
        self.active_thread_id = thread_id;
        self.current_conv_id = Some(target_cid.clone());
        let cached = self
            .per_conv_messages
            .get(&target_cid)
            .cloned()
            .unwrap_or_default();
        self.messages = self.merge_active_stream_into_messages(&target_cid, cached);
        self.sync_chat_placeholder(cx);
        self.scroll_chat_to_bottom(true);
        cx.notify();

        self.refresh_queue(root_id, cx);

        self.msg_fetch_seq = self.msg_fetch_seq.wrapping_add(1);
        let my_seq = self.msg_fetch_seq;
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let cid_fetch = target_cid.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.list_messages(&cfg, &cid_fetch).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(msgs)) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    app.per_conv_messages.insert(target_cid.clone(), msgs.clone());
                    if app.msg_fetch_seq == my_seq
                        && app.current_conv_id.as_deref() == Some(target_cid.as_str())
                    {
                        app.messages = app.merge_active_stream_into_messages(&target_cid, msgs);
                        app.ensure_message_images_loaded(cx);
                        app.scroll_chat_to_bottom(true);
                        cx.notify();
                    }
                });
            }
        })
        .detach();
    }

    pub fn refresh_side_threads(&mut self, root_id: String, cx: &mut Context<Self>) {
        let is_group = self
            .conversations
            .iter()
            .find(|c| c.id == root_id)
            .map(|c| c.kind == "group")
            .unwrap_or(false);
        if is_group || root_id.is_empty() {
            return;
        }
        self.thread_fetch_seq = self.thread_fetch_seq.wrapping_add(1);
        let my_seq = self.thread_fetch_seq;
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let rid_c = root_id.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.list_side_threads(&cfg, &rid_c, false).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(threads)) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    let visible: Vec<SideThreadItem> =
                        threads.into_iter().filter(|t| !t.archived).collect();
                    app.side_threads.insert(root_id.clone(), visible);
                    if app.thread_fetch_seq == my_seq
                        && app.active_root_conv_id.as_deref() == Some(root_id.as_str())
                    {
                        app.sync_chat_placeholder(cx);
                        cx.notify();
                    }
                });
            }
        })
        .detach();
    }

    pub fn create_side_thread(&mut self, cx: &mut Context<Self>) {
        let Some(root_id) = self.root_conv_id() else {
            return;
        };
        let next_idx = self
            .side_threads
            .get(&root_id)
            .map(|v| v.len() + 1)
            .unwrap_or(1);
        let title = format!("线程 {next_idx}");
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let rid_c = root_id.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.create_side_thread(&cfg, &rid_c, &title).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(res) = rx.recv().await {
                let _ = this.update(cx, |app, cx| match res {
                    Ok(th) => {
                        let tid = th.id.clone();
                        let tname = if th.title.is_empty() {
                            "新线程".to_string()
                        } else {
                            th.title.clone()
                        };
                        let entry = app.side_threads.entry(root_id.clone()).or_default();
                        entry.retain(|x| x.id != tid);
                        entry.push(th);
                        app.select_side_thread(Some(tid), cx);
                        app.set_banner(format!("已创建并切入子线程：{tname}"), false, cx);
                    }
                    Err(e) => {
                        app.set_banner(format!("新建子线程失败（请确认后端已升级）：{e}"), true, cx);
                    }
                });
            }
        })
        .detach();
    }

    pub fn archive_side_thread(&mut self, thread_id: String, cx: &mut Context<Self>) {
        let Some(root_id) = self.root_conv_id() else {
            return;
        };
        if let Some(list) = self.side_threads.get_mut(&root_id) {
            list.retain(|t| t.id != thread_id);
        }
        if self.active_thread_id.as_deref() == Some(thread_id.as_str()) {
            self.select_side_thread(None, cx);
        } else {
            cx.notify();
        }
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let rid_c = root_id.clone();
        let tid_c = thread_id.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx
                .send(client.archive_side_thread(&cfg, &rid_c, &tid_c, true).await)
                .await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(res) = rx.recv().await {
                let _ = this.update(cx, |app, cx| match res {
                    Ok(_) => {
                        app.set_banner("已归档该子线程", false, cx);
                    }
                    Err(e) => {
                        app.set_banner(format!("归档子线程失败：{e}"), true, cx);
                        app.refresh_side_threads(root_id, cx);
                    }
                });
            }
        })
        .detach();
    }

    pub fn refresh_queue(&mut self, root_id: String, cx: &mut Context<Self>) {
        if root_id.is_empty() {
            return;
        }
        self.queue_fetch_seq = self.queue_fetch_seq.wrapping_add(1);
        let my_seq = self.queue_fetch_seq;
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let rid_c = root_id.clone();
        let tid_filter = self.active_thread_id.clone().unwrap_or_default();
        let tid_check = self.active_thread_id.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.list_queue(&cfg, &rid_c, &tid_filter).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(items)) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    if app.queue_fetch_seq == my_seq
                        && app.root_conv_id().as_deref() == Some(root_id.as_str())
                        && app.active_thread_id == tid_check
                    {
                        app.queued_messages = items
                            .into_iter()
                            .filter(|q| {
                                !matches!(
                                    q.status.as_str(),
                                    "done" | "completed" | "cancelled" | "deleted"
                                )
                            })
                            .collect();
                        cx.notify();
                    }
                });
            }
        })
        .detach();
    }

    pub fn enqueue_chat_from_input(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let text = self.chat_input.read(cx).value().trim().to_string();
        if text.is_empty() {
            self.set_banner("请先输入要排队的补充消息", false, cx);
            return;
        }
        let Some(root_id) = self.root_conv_id() else {
            self.send_chat_from_input_with_window(window, cx);
            return;
        };
        let thread_id = self.active_thread_id.clone().unwrap_or_default();
        self.chat_input
            .update(cx, |s, cx| s.set_value("", window, cx));
        self.chat_input.update(cx, |s, cx| s.focus(window, cx));

        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let rid_c = root_id.clone();
        let text_c = text.clone();
        let tid_c = thread_id.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx
                .send(client.enqueue_message(&cfg, &rid_c, &text_c, &tid_c).await)
                .await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(res) = rx.recv().await {
                let _ = this.update(cx, |app, cx| match res {
                    Ok(item) => {
                        if app.root_conv_id().as_deref() == Some(root_id.as_str()) {
                            app.queued_messages.retain(|x| x.id != item.id);
                            app.queued_messages.push(item);
                        }
                        app.set_banner("已放入 FIFO 队列，当前回复结束后自动依次处理", false, cx);
                        cx.notify();
                    }
                    Err(e) => {
                        app.set_banner(format!("加入排队失败（请确认后端已升级）：{e}"), true, cx);
                    }
                });
            }
        })
        .detach();
    }

    pub fn withdraw_queued_message(&mut self, msg_id: String, cx: &mut Context<Self>) {
        let Some(root_id) = self.root_conv_id() else {
            return;
        };
        self.queued_messages.retain(|q| q.id != msg_id);
        cx.notify();

        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let rid_c = root_id.clone();
        let mid_c = msg_id.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx
                .send(client.delete_queued_message(&cfg, &rid_c, &mid_c).await)
                .await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(res) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    if let Err(e) = res {
                        app.set_banner(format!("撤回排队消息失败：{e}"), true, cx);
                        app.refresh_queue(root_id, cx);
                    }
                });
            }
        })
        .detach();
    }

    pub fn run_queued_in_new_thread(&mut self, item: QueuedMessageItem, cx: &mut Context<Self>) {
        let Some(root_id) = self.root_conv_id() else {
            return;
        };
        let msg_id = item.id.clone();
        let fallback_content = item.content.clone();
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let rid_c = root_id.clone();
        let mid_c = msg_id.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx
                .send(client.run_queued_in_new_thread(&cfg, &rid_c, &mid_c, "").await)
                .await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(res) = rx.recv().await {
                let _ = this.update(cx, |app, cx| match res {
                    Ok(resp) => {
                        app.queued_messages.retain(|q| q.id != msg_id);
                        let tid = resp.thread.id.clone();
                        let send_content = if resp.content.trim().is_empty() {
                            fallback_content
                        } else {
                            resp.content
                        };
                        if !tid.is_empty() {
                            let entry = app.side_threads.entry(root_id.clone()).or_default();
                            entry.retain(|t| t.id != tid);
                            entry.push(resp.thread);
                            app.select_side_thread(Some(tid), cx);
                            if !send_content.trim().is_empty() {
                                app.send_prompt(send_content, cx);
                            }
                            app.set_banner("已转入新线程并发出", false, cx);
                        } else {
                            app.refresh_side_threads(root_id, cx);
                        }
                    }
                    Err(e) => {
                        app.set_banner(format!("新线程运行失败：{e}"), true, cx);
                    }
                });
            }
        })
        .detach();
    }

    pub fn refresh_awaiting(&mut self, root_id: String, cx: &mut Context<Self>) {
        if root_id.is_empty() {
            return;
        }
        self.awaiting_fetch_seq = self.awaiting_fetch_seq.wrapping_add(1);
        let my_seq = self.awaiting_fetch_seq;
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let rid_c = root_id.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.get_awaiting(&cfg, &rid_c).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(opt)) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    if app.awaiting_fetch_seq != my_seq
                        || app.root_conv_id().as_deref() != Some(root_id.as_str())
                    {
                        return;
                    }
                    if let Some(resp) = opt {
                        // Sync side panel metadata if currently viewing any of these tasks
                        if let Some(sp) = app.side_panel.as_mut() {
                            if let Some(found) = resp
                                .awaiting
                                .iter()
                                .chain(resp.recent.iter())
                                .find(|a| a.task_id == sp.task_id)
                            {
                                sp.status = found.status.clone();
                                sp.outcome = found.outcome.clone();
                                sp.verification_status = found.verification_status.clone();
                                sp.verification_reason = found.verification_reason.clone();
                                sp.delivery_status = found.delivery_status.clone();
                                sp.delivery_error = found.delivery_error.clone();
                                sp.failure_reason = found.failure_reason.clone();
                                sp.progress_text = found.progress_text.clone();
                                sp.report_path = found.report_path.clone();
                                if !found.thread_conv_id.is_empty() {
                                    sp.thread_conv_id = found.thread_conv_id.clone();
                                }
                                if !found.bot_conv_id.is_empty() {
                                    sp.bot_conv_id = found.bot_conv_id.clone();
                                }
                            }
                        }
                        app.awaiting_tasks = resp.awaiting;
                        app.recent_awaiting_tasks = resp.recent;
                    } else {
                        // Graceful degradation on older server without /awaiting endpoint
                        let is_master = app
                            .conversations
                            .iter()
                            .find(|c| c.id == root_id)
                            .map(|c| c.kind == "master")
                            .unwrap_or(false);
                        let fallback: Vec<AwaitingTaskItem> = app
                            .tasks
                            .iter()
                            .filter(|t| {
                                (t.status == "running" || t.status == "queued")
                                    && (t.conversation_id == root_id || is_master)
                            })
                            .map(|t| AwaitingTaskItem {
                                task_id: t.id.clone(),
                                title: t.title.clone(),
                                bot_name: app.resolve_task_bot_name(t),
                                bot_conv_id: app.resolve_task_bot_conv_id(t),
                                thread_conv_id: t.thread_conv_id.clone(),
                                status: t.status.clone(),
                                outcome: t.outcome.clone(),
                                verification_status: t.verification_status.clone(),
                                verification_reason: t.verification_reason.clone(),
                                delivery_status: t.delivery_status.clone(),
                                delivery_error: t.delivery_error.clone(),
                                failure_reason: t.failure_reason.clone(),
                                progress_text: t.progress_text.clone(),
                                report_path: t.report_path.clone(),
                                task_version: t.task_version,
                                instruction_version: t.instruction_version,
                                updated_at: t.updated_at.clone(),
                            })
                            .collect();
                        app.awaiting_tasks = fallback;
                        app.recent_awaiting_tasks.clear();
                    }
                    cx.notify();
                });
            }
        })
        .detach();
    }

    pub fn stop_awaiting_task(&mut self, item: AwaitingTaskItem, cx: &mut Context<Self>) {
        let target_cid = if !item.thread_conv_id.is_empty() {
            item.thread_conv_id.clone()
        } else {
            item.bot_conv_id.clone()
        };
        let task_id = item.task_id.clone();
        let label = if item.bot_name.is_empty() {
            item.title.clone()
        } else {
            item.bot_name.clone()
        };
        if !target_cid.is_empty() || !task_id.is_empty() {
            let client = self.client.clone();
            let cfg = self.config.clone();
            let rt = self.rt.clone();
            let (tx, rx) = async_channel::bounded(1);
            rt.spawn(async move {
                if !task_id.is_empty() {
                    let _ = client.cancel_subagent_task(&cfg, &task_id).await;
                }
                if !target_cid.is_empty() {
                    let _ = client.cancel_turn(&cfg, &target_cid).await;
                }
                let _ = tx.send(()).await;
            });
            self.set_banner(format!("已发送停止指令给 {label}"), false, cx);
            cx.spawn(async move |this, cx| {
                let _ = rx.recv().await;
                let _ = this.update(cx, |app, cx| {
                    app.refresh_tasks(cx);
                    if let Some(rid) = app.root_conv_id() {
                        app.refresh_awaiting(rid, cx);
                    }
                    if app.side_panel.is_some() {
                        app.refresh_side_panel_messages(cx);
                    }
                });
            })
            .detach();
        } else {
            self.set_banner(format!("任务「{label}」未绑定可中止的会话"), false, cx);
        }
    }

    pub fn open_side_panel_target(
        &mut self,
        target: SidePanelTarget,
        switch_to_chat: bool,
        cx: &mut Context<Self>,
    ) {
        let eff_cid = target.effective_conv_id().to_string();
        self.side_panel_seq = self.side_panel_seq.wrapping_add(1);
        let my_panel_seq = self.side_panel_seq;
        self.side_panel = Some(target);
        self.side_panel_messages = if !eff_cid.is_empty() {
            let cached = self
                .per_conv_messages
                .get(&eff_cid)
                .cloned()
                .unwrap_or_default();
            self.merge_active_stream_into_messages(&eff_cid, cached)
        } else {
            Vec::new()
        };
        if switch_to_chat && self.active_page != NavPage::Chat {
            self.active_page = NavPage::Chat;
            self.page_seq = self.page_seq.wrapping_add(1);
        }
        self.side_panel_scroll.scroll_to_bottom();
        self.refresh_side_panel_messages(cx);
        cx.notify();

        // Lightweight auto-sync poll while the panel stays open on a running task
        cx.spawn(async move |this, cx| {
            loop {
                cx.background_executor()
                    .timer(Duration::from_secs(4))
                    .await;
                let keep_polling = this
                    .update(cx, |app, cx| {
                        if app.side_panel_seq != my_panel_seq {
                            return false;
                        }
                        let Some(sp) = app.side_panel.as_ref() else {
                            return false;
                        };
                        let still_active =
                            matches!(sp.status.as_str(), "running" | "queued" | "pending" | "");
                        if !still_active {
                            return false;
                        }
                        app.refresh_side_panel_messages(cx);
                        if let Some(rid) = app.root_conv_id() {
                            app.refresh_awaiting(rid, cx);
                        }
                        true
                    })
                    .unwrap_or(false);
                if !keep_polling {
                    break;
                }
            }
        })
        .detach();
    }

    pub fn open_side_panel_for_awaiting(&mut self, item: AwaitingTaskItem, cx: &mut Context<Self>) {
        let target = SidePanelTarget {
            task_id: item.task_id,
            title: item.title,
            bot_name: if item.bot_name.is_empty() {
                "队友".to_string()
            } else {
                item.bot_name
            },
            bot_conv_id: item.bot_conv_id,
            thread_conv_id: item.thread_conv_id,
            status: item.status,
            outcome: item.outcome,
            verification_status: item.verification_status,
            verification_reason: item.verification_reason,
            delivery_status: item.delivery_status,
            delivery_error: item.delivery_error,
            failure_reason: item.failure_reason,
            progress_text: item.progress_text,
            report_path: item.report_path,
            task_version: item.task_version,
            instruction_version: item.instruction_version,
        };
        self.open_side_panel_target(target, false, cx);
    }

    pub fn open_side_panel_for_task(
        &mut self,
        t: SubagentTaskItem,
        switch_to_chat: bool,
        cx: &mut Context<Self>,
    ) {
        let bot_name = self.resolve_task_bot_name(&t);
        let bot_conv_id = self.resolve_task_bot_conv_id(&t);
        let target = SidePanelTarget {
            task_id: t.id,
            title: t.title,
            bot_name,
            bot_conv_id,
            thread_conv_id: t.thread_conv_id,
            status: t.status,
            outcome: t.outcome,
            verification_status: t.verification_status,
            verification_reason: t.verification_reason,
            delivery_status: t.delivery_status,
            delivery_error: t.delivery_error,
            failure_reason: t.failure_reason,
            progress_text: t.progress_text,
            report_path: t.report_path,
            task_version: t.task_version,
            instruction_version: t.instruction_version,
        };
        self.open_side_panel_target(target, switch_to_chat, cx);
    }

    pub fn close_side_panel(&mut self, cx: &mut Context<Self>) {
        self.side_panel = None;
        self.side_panel_seq = self.side_panel_seq.wrapping_add(1);
        self.side_panel_loading = false;
        cx.notify();
    }

    pub fn refresh_side_panel_messages(&mut self, cx: &mut Context<Self>) {
        let Some(sp) = self.side_panel.as_ref() else {
            return;
        };
        let target_cid = sp.effective_conv_id().to_string();
        if target_cid.is_empty() {
            self.side_panel_loading = false;
            return;
        }
        self.side_panel_fetch_seq = self.side_panel_fetch_seq.wrapping_add(1);
        let my_seq = self.side_panel_fetch_seq;
        self.side_panel_loading = true;
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let cid_c = target_cid.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.list_messages(&cfg, &cid_c).await).await;
        });
        cx.spawn(async move |this, cx| {
            let res = rx.recv().await;
            let _ = this.update(cx, |app, cx| {
                if app.side_panel_fetch_seq != my_seq {
                    return;
                }
                app.side_panel_loading = false;
                if let Ok(Ok(msgs)) = res {
                    app.per_conv_messages.insert(target_cid.clone(), msgs.clone());
                    if app
                        .side_panel
                        .as_ref()
                        .map(|s| s.effective_conv_id() == target_cid)
                        .unwrap_or(false)
                    {
                        app.side_panel_messages =
                            app.merge_active_stream_into_messages(&target_cid, msgs);
                        app.side_panel_scroll.scroll_to_bottom();
                    }
                }
                cx.notify();
            });
        })
        .detach();
    }

    pub fn open_side_panel_in_main_window(&mut self, cx: &mut Context<Self>) {
        let Some(sp) = self.side_panel.clone() else {
            return;
        };
        self.close_side_panel(cx);
        if self.active_page != NavPage::Chat {
            self.active_page = NavPage::Chat;
            self.page_seq = self.page_seq.wrapping_add(1);
        }
        let has_bot_in_roster = !sp.bot_conv_id.is_empty()
            && self.conversations.iter().any(|c| c.id == sp.bot_conv_id);
        if has_bot_in_roster {
            if !sp.thread_conv_id.is_empty() && sp.thread_conv_id != sp.bot_conv_id {
                self.active_root_conv_id = Some(sp.bot_conv_id.clone());
                self.refresh_side_threads(sp.bot_conv_id.clone(), cx);
                self.refresh_queue(sp.bot_conv_id.clone(), cx);
                self.refresh_awaiting(sp.bot_conv_id, cx);
                self.select_side_thread(Some(sp.thread_conv_id), cx);
            } else {
                self.select_conversation(sp.bot_conv_id, cx);
            }
        } else if !sp.thread_conv_id.is_empty() {
            self.select_conversation(sp.thread_conv_id, cx);
        } else if !sp.bot_conv_id.is_empty() {
            self.select_conversation(sp.bot_conv_id, cx);
        }
    }

    pub fn send_side_panel_instruction(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let Some(task_id) = self.side_panel.as_ref().map(|s| s.task_id.clone()) else {
            return;
        };
        if task_id.is_empty() {
            return;
        }
        let content = self
            .side_panel_instr_input
            .read(cx)
            .value()
            .trim()
            .to_string();
        if content.is_empty() {
            return;
        }
        self.side_panel_instr_input
            .update(cx, |s, cx| s.set_value("", window, cx));
        self.send_task_instruction(task_id, content, cx);
    }

    pub fn send_task_detail_instruction(
        &mut self,
        task_id: String,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let content = self
            .task_detail_instr_input
            .read(cx)
            .value()
            .trim()
            .to_string();
        if content.is_empty() {
            return;
        }
        self.task_detail_instr_input
            .update(cx, |s, cx| s.set_value("", window, cx));
        self.send_task_instruction(task_id, content, cx);
    }

    pub fn send_task_instruction(
        &mut self,
        task_id: String,
        content: String,
        cx: &mut Context<Self>,
    ) {
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let tid_c = task_id.clone();
        let content_c = content.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx
                .send(client.append_task_instruction(&cfg, &tid_c, &content_c).await)
                .await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(res) = rx.recv().await {
                let _ = this.update(cx, |app, cx| match res {
                    Ok(_) => {
                        app.set_banner("已追加版本化指令给队友", false, cx);
                        app.refresh_tasks(cx);
                        if let Some(rid) = app.root_conv_id() {
                            app.refresh_awaiting(rid, cx);
                        }
                        if app.side_panel.is_some() {
                            app.refresh_side_panel_messages(cx);
                        }
                    }
                    Err(e) => {
                        app.set_banner(format!("追加指令失败：{e}"), true, cx);
                    }
                });
            }
        })
        .detach();
    }

    pub fn toggle_task_card_expanded(&mut self, task_id: String, cx: &mut Context<Self>) {
        if !self.expanded_task_cards.remove(&task_id) {
            self.expanded_task_cards.insert(task_id);
        }
        cx.notify();
    }

    pub fn retry_task_report(&mut self, task_id: String, cx: &mut Context<Self>) {
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let tid_c = task_id.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.retry_task_report(&cfg, &tid_c).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(res) = rx.recv().await {
                let _ = this.update(cx, |app, cx| match res {
                    Ok(_) => {
                        app.set_banner("已触发仅补发汇报（不重跑工具）", false, cx);
                        app.refresh_tasks(cx);
                        if let Some(rid) = app.root_conv_id() {
                            app.refresh_awaiting(rid, cx);
                        }
                    }
                    Err(e) => {
                        app.set_banner(format!("补发汇报失败：{e}"), true, cx);
                    }
                });
            }
        })
        .detach();
    }

    pub fn open_report_in_workspace(
        &mut self,
        report_path: String,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if report_path.trim().is_empty() {
            return;
        }
        self.active_page = NavPage::Workspace;
        self.page_seq = self.page_seq.wrapping_add(1);
        self.refresh_workspace(Some(window), cx);
        self.open_workspace_file(report_path, window, cx);
        cx.notify();
    }

    pub fn delete_conversation(&mut self, conv_id: String, cx: &mut Context<Self>) {
        self.interrupt_stream_for(&conv_id, true, cx);
        self.per_conv_messages.remove(&conv_id);
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let cid_c = conv_id.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.delete_conversation(&cfg, &cid_c).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(())) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    app.conversations.retain(|c| c.id != conv_id);
                    app.side_threads.remove(&conv_id);
                    if app.active_root_conv_id.as_deref() == Some(conv_id.as_str())
                        || app.current_conv_id.as_deref() == Some(conv_id.as_str())
                    {
                        app.active_root_conv_id = None;
                        app.active_thread_id = None;
                        app.current_conv_id = None;
                        app.queued_messages.clear();
                        app.awaiting_tasks.clear();
                        app.recent_awaiting_tasks.clear();
                        app.messages.clear();
                    }
                    cx.notify();
                });
            }
        })
        .detach();
    }

    pub fn create_new_bot(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let name = self.new_bot_name_input.read(cx).value().trim().to_string();
        let role_desc = self.new_bot_role_input.read(cx).value().trim().to_string();
        let role_desc = if role_desc.is_empty() {
            "专属执行助手".to_string()
        } else {
            role_desc
        };
        let avatar = self.new_bot_avatar.clone();
        self.new_bot_name_input
            .update(cx, |s, cx| s.set_value("", window, cx));
        self.new_bot_role_input
            .update(cx, |s, cx| s.set_value("", window, cx));
        self.show_new_bot_form = false;

        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.create_bot(&cfg, &name, &role_desc, &avatar).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(res) = rx.recv().await {
                let _ = this.update(cx, |app, cx| match res {
                    Ok(bot) => {
                        let bid = bot.id.clone();
                        let bname = bot.title.clone();
                        app.conversations.retain(|c| c.id != bid);
                        let pos = app
                            .conversations
                            .iter()
                            .position(|c| c.kind != "master")
                            .unwrap_or(app.conversations.len());
                        app.conversations.insert(pos, bot);
                        app.select_conversation(bid, cx);
                        app.set_banner(format!("已创建新成员：{bname}"), false, cx);
                    }
                    Err(e) => {
                        app.set_banner(format!("创建机器人失败：{e}"), true, cx);
                    }
                });
            }
        })
        .detach();
    }

    pub fn open_create_group_modal(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        self.editing_group_id = None;
        self.group_mode_draft = "smart".into();
        self.group_selected_members.clear();
        for c in &self.conversations {
            if c.kind == "master" || c.kind == "worker" {
                self.group_selected_members.insert(c.id.clone());
            }
        }
        self.group_title_input
            .update(cx, |s, cx| s.set_value("", window, cx));
        self.show_group_modal = true;
        cx.notify();
    }

    pub fn open_edit_group_modal(
        &mut self,
        group: ConversationItem,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        self.editing_group_id = Some(group.id.clone());
        self.group_mode_draft = if group.group_mode == "roundtable" {
            "roundtable".into()
        } else {
            "smart".into()
        };
        self.group_selected_members = group.member_ids.into_iter().collect();
        self.group_title_input
            .update(cx, |s, cx| s.set_value(group.title, window, cx));
        self.show_group_modal = true;
        cx.notify();
    }

    pub fn save_group_modal(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let title = self.group_title_input.read(cx).value().trim().to_string();
        let final_title = if title.is_empty() {
            "机器人作战群".to_string()
        } else {
            title
        };
        let mut member_ids: Vec<String> = self
            .conversations
            .iter()
            .filter(|c| (c.kind == "master" || c.kind == "worker") && self.group_selected_members.contains(&c.id))
            .map(|c| c.id.clone())
            .collect();
        if member_ids.is_empty() {
            if let Some(m) = self.conversations.iter().find(|c| c.kind == "master") {
                member_ids.push(m.id.clone());
            }
        }
        let mode = self.group_mode_draft.clone();
        let editing_id = self.editing_group_id.clone();
        self.show_group_modal = false;
        self.editing_group_id = None;
        self.group_title_input
            .update(cx, |s, cx| s.set_value("", window, cx));
        cx.notify();

        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let res = if let Some(gid) = editing_id {
                client
                    .update_group(&cfg, &gid, Some(&final_title), Some(&member_ids), Some(&mode))
                    .await
            } else {
                client
                    .create_group(&cfg, &final_title, &member_ids, &mode)
                    .await
            };
            let _ = tx.send(res).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(res) = rx.recv().await {
                let _ = this.update(cx, |app, cx| match res {
                    Ok(group) => {
                        let gid = group.id.clone();
                        let gname = group.title.clone();
                        app.conversations.retain(|c| c.id != gid);
                        let pos = app
                            .conversations
                            .iter()
                            .position(|c| c.kind != "master")
                            .unwrap_or(app.conversations.len());
                        app.conversations.insert(pos, group);
                        app.select_conversation(gid, cx);
                        app.set_banner(format!("群聊已就绪：{gname}"), false, cx);
                    }
                    Err(e) => {
                        app.set_banner(format!("保存群聊失败：{e}"), true, cx);
                    }
                });
            }
        })
        .detach();
    }

    pub fn toggle_active_group_mode(&mut self, cx: &mut Context<Self>) {
        let Some(group) = self
            .current_conv_id
            .as_deref()
            .and_then(|cid| self.conversations.iter().find(|c| c.id == cid))
            .filter(|c| c.kind == "group")
            .cloned()
        else {
            return;
        };
        let next_mode = if group.group_mode == "roundtable" {
            "smart"
        } else {
            "roundtable"
        };
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let gid = group.id.clone();
        let mode_s = next_mode.to_string();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx
                .send(client.update_group(&cfg, &gid, None, None, Some(&mode_s)).await)
                .await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(updated)) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    let lbl = if updated.group_mode == "roundtable" {
                        "已切换为「圆桌讨论」模式（全员轮流发言 + Yuki 总结）"
                    } else {
                        "已切换为「智能调度」模式（按 @点名 或 Yuki 精准分配）"
                    };
                    if let Some(c) = app.conversations.iter_mut().find(|c| c.id == updated.id) {
                        *c = updated;
                    }
                    app.set_banner(lbl, false, cx);
                });
            }
        })
        .detach();
    }

    pub fn insert_mention_into_input(&mut self, name: &str, window: &mut Window, cx: &mut Context<Self>) {
        let cur = self.chat_input.read(cx).value().to_string();
        let sep = if cur.is_empty() || cur.ends_with(' ') || cur.ends_with('\n') {
            ""
        } else {
            " "
        };
        let next = format!("{cur}{sep}@{name} ");
        self.chat_input.update(cx, |s, cx| {
            s.set_value(next, window, cx);
            s.focus(window, cx);
        });
    }

    pub fn reload_current_messages(&mut self, cx: &mut Context<Self>) {
        self.reload_current_messages_force(false, cx);
    }

    pub fn reload_current_messages_force(&mut self, force_scroll: bool, cx: &mut Context<Self>) {
        let Some(conv_id) = self.current_conv_id.clone() else {
            return;
        };
        self.msg_fetch_seq = self.msg_fetch_seq.wrapping_add(1);
        let my_seq = self.msg_fetch_seq;
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let cid_c = conv_id.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.list_messages(&cfg, &cid_c).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(msgs)) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    app.per_conv_messages.insert(conv_id.clone(), msgs.clone());
                    if app.msg_fetch_seq == my_seq
                        && app.current_conv_id.as_deref() == Some(conv_id.as_str())
                    {
                        app.messages = app.merge_active_stream_into_messages(&conv_id, msgs);
                        app.ensure_message_images_loaded(cx);
                        app.scroll_chat_to_bottom(force_scroll);
                        cx.notify();
                    }
                });
            }
        })
        .detach();
    }

    pub fn refresh_conversations(&mut self, cx: &mut Context<Self>) {
        if self.conv_refresh_inflight {
            return;
        }
        self.conv_refresh_inflight = true;
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.list_conversations(&cfg).await).await;
        });
        cx.spawn(async move |this, cx| {
            let res = rx.recv().await;
            let _ = this.update(cx, |app, cx| {
                app.conv_refresh_inflight = false;
                if let Ok(Ok(raw_list)) = res {
                    let list: Vec<ConversationItem> = raw_list
                        .into_iter()
                        .filter(|c| c.thread_kind != "side_thread" && c.parent_conv_id.is_empty())
                        .collect();
                    let need_select = app.active_root_conv_id.is_none()
                        && app.current_conv_id.is_none()
                        && !list.is_empty();
                    let master_id = list
                        .iter()
                        .find(|c| c.kind == "master")
                        .or_else(|| list.first())
                        .map(|c| c.id.clone());
                    app.conversations = list;
                    if need_select {
                        if let Some(mid) = master_id {
                            app.select_conversation(mid, cx);
                            return;
                        }
                    }
                    cx.notify();
                }
            });
        })
        .detach();
    }

    fn push_or_defer_bg_message(&mut self, msg: MessageItem, cx: &mut Context<Self>) {
        if self.messages.iter().any(|m| m.id == msg.id)
            || self.pending_bg_messages.iter().any(|m| m.id == msg.id)
        {
            return;
        }
        if self.is_current_streaming() {
            self.pending_bg_messages.push(msg);
        } else {
            self.messages.push(msg);
            self.ensure_message_images_loaded(cx);
            self.scroll_chat_to_bottom(false);
        }
    }

    fn flush_pending_bg_messages(&mut self, cx: &mut Context<Self>) {
        if self.pending_bg_messages.is_empty() {
            return;
        }
        let queued = std::mem::take(&mut self.pending_bg_messages);
        let mut added = false;
        for msg in queued {
            let same = self.current_conv_id.is_none()
                || msg.conversation_id.is_empty()
                || self.current_conv_id.as_deref() == Some(msg.conversation_id.as_str());
            if same && !self.messages.iter().any(|m| m.id == msg.id) {
                self.messages.push(msg);
                added = true;
            }
        }
        if added {
            self.ensure_message_images_loaded(cx);
            self.scroll_chat_to_bottom(false);
        }
    }

    pub fn interrupt_stream(&mut self, cx: &mut Context<Self>) {
        let key = self.current_conv_key();
        self.interrupt_stream_for(&key, true, cx);
    }

    pub fn interrupt_stream_for(
        &mut self,
        conv_key: &str,
        notify_server: bool,
        cx: &mut Context<Self>,
    ) {
        let had_stream = if let Some(st) = self.active_streams.remove(conv_key) {
            st.handle.abort();
            if self.current_conv_key() == conv_key {
                if let Some(pos) = self.messages.iter().position(|m| m.id == st.assistant_msg.id) {
                    let m = &mut self.messages[pos];
                    if m.content.trim().is_empty()
                        && m.image_url.is_none()
                        && m.tool_events.is_empty()
                    {
                        self.messages.remove(pos);
                    } else if m.content.trim().is_empty() && !m.tool_events.is_empty() {
                        // Preserve all thinking & tool-call records when explicitly stopped
                        m.content = "（已中止，以上为已执行的思考与工具调用记录）".to_string();
                    }
                }
                self.flush_pending_bg_messages(cx);
            }
            true
        } else {
            false
        };
        let had_takeover = self.active_takeovers.remove(conv_key).is_some();
        if notify_server && (had_stream || had_takeover) && conv_key != "__pending__" {
            let client = self.client.clone();
            let cfg = self.config.clone();
            let cid = conv_key.to_string();
            self.rt.spawn(async move {
                let _ = client.cancel_turn(&cfg, &cid).await;
            });
        }
        cx.notify();
    }

    pub fn send_chat_from_input(&mut self, cx: &mut Context<Self>) {
        let text = self.chat_input.read(cx).value().trim().to_string();
        if text.is_empty() && self.attached_image.is_none() && self.attached_files.is_empty() {
            return;
        }
        let input = self.chat_input.clone();
        let _ = self.main_window.update(cx, |_, win, cx| {
            input.update(cx, |s, cx| s.set_value("", win, cx));
        });
        let effective = if text.is_empty() {
            if !self.attached_files.is_empty() {
                "我上传了以下文件，请帮我查看或处理".to_string()
            } else {
                "请帮我看看这张图".to_string()
            }
        } else {
            text
        };
        self.send_prompt(effective, cx);
    }

    pub fn send_chat_from_input_with_window(
        &mut self,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if self.uploading_count > 0 {
            self.set_banner("附件正在上传，请稍等 1 秒再发送…", false, cx);
            return;
        }
        let text = self.chat_input.read(cx).value().trim().to_string();
        if text.is_empty() && self.attached_image.is_none() && self.attached_files.is_empty() {
            return;
        }
        self.chat_input
            .update(cx, |s, cx| s.set_value("", window, cx));
        let effective = if text.is_empty() {
            if !self.attached_files.is_empty() {
                "我上传了以下文件，请帮我查看或处理".to_string()
            } else {
                "请帮我看看这张图".to_string()
            }
        } else {
            text
        };
        self.send_prompt(effective, cx);
        self.chat_input.update(cx, |s, cx| s.focus(window, cx));
    }

    pub fn send_prompt(&mut self, prompt: String, cx: &mut Context<Self>) {
        let conv_id = self.current_conv_id.clone();
        let initial_key = conv_id.clone().unwrap_or_else(|| "__pending__".to_string());
        let is_live_busy = self.active_streams.contains_key(&initial_key)
            || self.active_takeovers.contains_key(&initial_key);

        // Native live steer: when a turn is already running in this conversation, inject
        // the user's steer message directly into Codex `turn/steer` WITHOUT interrupting
        // or wiping out the ongoing thinking / tool-call trace!
        if is_live_busy {
            if let Some(cid) = conv_id.clone() {
                let attached = self.attached_image.take();
                let _attached_preview = self.attached_preview.take();
                let img_data_url = attached.as_ref().map(|e| e.data_url.clone());
                let attachments = std::mem::take(&mut self.attached_files);
                let client = self.client.clone();
                let cfg = self.config.clone();
                let rt = self.rt.clone();
                let prompt_c = prompt.clone();
                let img_c = img_data_url.clone();
                let att_c = attachments.clone();
                let cid_c = cid.clone();
                let (tx, rx) = async_channel::bounded(1);
                rt.spawn(async move {
                    let res = client
                        .steer_turn(&cfg, &cid_c, &prompt_c, img_c, &att_c)
                        .await;
                    let _ = tx.send(res).await;
                });
                self.set_banner("已发送引导（未打断当前思考与工具执行）", false, cx);
                cx.spawn(async move |this, cx| {
                    let steered = matches!(rx.recv().await, Ok(Ok(true)));
                    if !steered {
                        // Turn already finished right before steer arrived -> fall back to normal send
                        let _ = this.update(cx, |app, cx| {
                            app.send_prompt_new_turn(prompt, img_data_url, attachments, cx);
                        });
                    }
                })
                .detach();
                cx.notify();
                return;
            }
        }

        let attached = self.attached_image.take();
        let attached_preview = self.attached_preview.take();
        let img_data_url = attached.as_ref().map(|e| e.data_url.clone());
        let attachments = std::mem::take(&mut self.attached_files);
        if let (Some(url), Some(prev)) = (&img_data_url, attached_preview) {
            self.image_cache.insert(url.clone(), prev);
        }
        self.send_prompt_new_turn(prompt, img_data_url, attachments, cx);
    }

    fn send_prompt_new_turn(
        &mut self,
        prompt: String,
        img_data_url: Option<String>,
        attachments: Vec<UploadedFileItem>,
        cx: &mut Context<Self>,
    ) {
        let conv_id = self.current_conv_id.clone();
        let initial_key = conv_id.clone().unwrap_or_else(|| "__pending__".to_string());
        if self.active_streams.contains_key(&initial_key)
            || self.active_takeovers.contains_key(&initial_key)
        {
            self.interrupt_stream_for(&initial_key, false, cx);
        }
        self.stream_gen_seq = self.stream_gen_seq.wrapping_add(1);
        let my_gen = self.stream_gen_seq;

        let bot_name = self
            .active_bot_item()
            .map(|c| c.title.clone())
            .unwrap_or_else(|| "Yuki".to_string());

        let user_id = format!("u-{}", uuid::Uuid::new_v4());
        let mut ai_id = format!("a-{}", uuid::Uuid::new_v4());

        let display_prompt = if attachments.is_empty() {
            prompt.clone()
        } else {
            let lines: Vec<String> = attachments
                .iter()
                .map(|a| {
                    let sz = if a.size >= 1024 {
                        format!("{:.1} KB", a.size as f64 / 1024.0)
                    } else {
                        format!("{} B", a.size)
                    };
                    format!("📎 {} ({}) -> {}", a.filename, sz, a.path)
                })
                .collect();
            format!("{prompt}\n\n{}", lines.join("\n"))
        };

        let is_group = self
            .active_bot_item()
            .map(|c| c.kind == "group")
            .unwrap_or(false);

        let user_msg = MessageItem {
            id: user_id,
            conversation_id: conv_id.clone().unwrap_or_default(),
            role: "user".into(),
            content: display_prompt,
            image_url: img_data_url.clone(),
            tool_events: Vec::new(),
            sender_id: "user".into(),
            sender_name: "你".into(),
            sender_avatar: String::new(),
            sender_role: String::new(),
        };
        let assistant_msg = MessageItem {
            id: ai_id.clone(),
            conversation_id: conv_id.clone().unwrap_or_default(),
            role: "assistant".into(),
            content: String::new(),
            image_url: None,
            tool_events: Vec::new(),
            sender_id: String::new(),
            sender_name: String::new(),
            sender_avatar: String::new(),
            sender_role: String::new(),
        };

        self.messages.push(user_msg.clone());
        if !is_group {
            self.messages.push(assistant_msg.clone());
        }
        self.scroll_chat_to_bottom(true);

        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let (tx, rx) = async_channel::unbounded::<ChatStreamEvent>();
        let join = rt.spawn(async move {
            client
                .stream_chat(&cfg, conv_id, prompt, img_data_url, attachments, tx)
                .await;
        });

        self.active_streams.insert(
            initial_key,
            ActiveStream {
                seq: my_gen,
                is_group,
                user_msg,
                assistant_msg,
                live_status: Some(format!("{bot_name} 正在思考…")),
                speaker_msgs: HashMap::new(),
                started_at: std::time::Instant::now(),
                handle: join,
            },
        );
        cx.notify();

        cx.spawn(async move |this, cx| {
            let mut batch: Vec<ChatStreamEvent> = Vec::with_capacity(32);
            while let Ok(first_ev) = rx.recv().await {
                batch.clear();
                batch.push(first_ev);
                // Drain all queued SSE events already buffered in the channel into one frame update
                while let Ok(more) = rx.try_recv() {
                    batch.push(more);
                }

                let mut only_deltas = true;
                let mut stream_ended = false;

                let keep = this
                    .update(cx, |app, cx| {
                        let Some(mut stream_key) = app.find_stream_key_by_gen(my_gen) else {
                            return false;
                        };
                        let mut is_viewing = app.current_conv_key() == stream_key;
                        let mut delta_bufs: HashMap<String, String> = HashMap::new();
                        let mut need_scroll = false;

                        let flush_deltas =
                            |app: &mut YukiDesktopApp,
                             stream_key: &str,
                             is_viewing: bool,
                             ai_id: &str,
                             delta_bufs: &mut HashMap<String, String>,
                             need_scroll: &mut bool| {
                                if delta_bufs.is_empty() {
                                    return;
                                }
                                for (target_id, chunk) in delta_bufs.drain() {
                                    if chunk.is_empty() {
                                        continue;
                                    }
                                    let tid = if target_id.is_empty() {
                                        ai_id.to_string()
                                    } else {
                                        target_id
                                    };
                                    if let Some(st) = app.active_streams.get_mut(stream_key) {
                                        if st.is_group {
                                            if let Some((sp_msg, sp_st)) = st.speaker_msgs.get_mut(&tid) {
                                                *sp_st = None;
                                                sp_msg.content.push_str(&chunk);
                                            }
                                        } else {
                                            st.live_status = None;
                                            st.assistant_msg.content.push_str(&chunk);
                                        }
                                    }
                                    if is_viewing {
                                        if let Some(m) =
                                            app.messages.iter_mut().find(|m| m.id == tid)
                                        {
                                            m.content.push_str(&chunk);
                                        }
                                        *need_scroll = true;
                                    }
                                }
                            };

                        for ev in batch.drain(..) {
                            match ev {
                                ChatStreamEvent::Delta { text, message_id } => {
                                    delta_bufs.entry(message_id).or_default().push_str(&text);
                                }
                                other => {
                                    only_deltas = false;
                                    flush_deltas(
                                        app,
                                        &stream_key,
                                        is_viewing,
                                        &ai_id,
                                        &mut delta_bufs,
                                        &mut need_scroll,
                                    );
                                    match other {
                                        ChatStreamEvent::Meta {
                                            conversation_id,
                                            message_id,
                                        } => {
                                            if !is_group && !message_id.is_empty() && ai_id != message_id {
                                                let old_ai = ai_id.clone();
                                                ai_id = message_id.clone();
                                                if let Some(st) = app.active_streams.get_mut(&stream_key) {
                                                    st.assistant_msg.id = message_id.clone();
                                                }
                                                if is_viewing {
                                                    if let Some(m) = app.messages.iter_mut().find(|m| m.id == old_ai) {
                                                        m.id = message_id;
                                                    }
                                                }
                                            }
                                            if stream_key != conversation_id {
                                                if let Some(mut st) =
                                                    app.active_streams.remove(&stream_key)
                                                {
                                                    st.user_msg.conversation_id =
                                                        conversation_id.clone();
                                                    st.assistant_msg.conversation_id =
                                                        conversation_id.clone();
                                                    app.active_streams
                                                        .insert(conversation_id.clone(), st);
                                                }
                                                stream_key = conversation_id.clone();
                                                if is_viewing {
                                                    if app.active_root_conv_id.is_none() {
                                                        app.active_root_conv_id =
                                                            Some(conversation_id.clone());
                                                    }
                                                    app.current_conv_id = Some(conversation_id);
                                                }
                                                is_viewing = app.current_conv_key() == stream_key;
                                            }
                                        }
                                        ChatStreamEvent::SpeakerStart {
                                            message_id,
                                            sender_id,
                                            sender_name,
                                            sender_avatar,
                                            sender_role,
                                            status,
                                        } => {
                                            let sp_msg = MessageItem {
                                                id: message_id.clone(),
                                                conversation_id: stream_key.clone(),
                                                role: "assistant".into(),
                                                content: String::new(),
                                                image_url: None,
                                                tool_events: Vec::new(),
                                                sender_id,
                                                sender_name,
                                                sender_avatar,
                                                sender_role,
                                            };
                                            if let Some(st) = app.active_streams.get_mut(&stream_key) {
                                                st.live_status = Some(status.clone());
                                                st.speaker_msgs.insert(
                                                    message_id.clone(),
                                                    (sp_msg.clone(), Some(status)),
                                                );
                                            }
                                            if is_viewing && !app.messages.iter().any(|m| m.id == message_id) {
                                                app.messages.push(sp_msg);
                                                need_scroll = true;
                                            }
                                        }
                                        ChatStreamEvent::SpeakerDone(sv) => {
                                            if let Some(st) = app.active_streams.get_mut(&stream_key) {
                                                st.speaker_msgs.remove(&sv.id);
                                            }
                                            if is_viewing {
                                                if let Some(m) = app.messages.iter_mut().find(|m| m.id == sv.id) {
                                                    *m = sv;
                                                } else {
                                                    app.messages.push(sv);
                                                }
                                                app.ensure_message_images_loaded(cx);
                                                need_scroll = true;
                                            }
                                        }
                                        ChatStreamEvent::Status { text: s, message_id } => {
                                            let tid = if message_id.is_empty() {
                                                ai_id.clone()
                                            } else {
                                                message_id
                                            };
                                            if let Some(st) = app.active_streams.get_mut(&stream_key)
                                            {
                                                if st.is_group {
                                                    if let Some((sp_msg, sp_st)) = st.speaker_msgs.get_mut(&tid) {
                                                        *sp_st = Some(s.clone());
                                                        sp_msg.tool_events.push(s.clone());
                                                    }
                                                } else {
                                                    st.live_status = Some(s.clone());
                                                    st.assistant_msg.tool_events.push(s.clone());
                                                }
                                            }
                                            if is_viewing {
                                                if let Some(m) =
                                                    app.messages.iter_mut().find(|m| m.id == tid)
                                                {
                                                    m.tool_events.push(s);
                                                }
                                                need_scroll = true;
                                            }
                                        }
                                        ChatStreamEvent::Image { url } => {
                                            if let Some(st) = app.active_streams.get_mut(&stream_key)
                                            {
                                                st.assistant_msg.image_url = Some(url.clone());
                                            }
                                            if is_viewing {
                                                if let Some(m) =
                                                    app.messages.iter_mut().find(|m| m.id == ai_id)
                                                {
                                                    m.image_url = Some(url);
                                                }
                                                app.ensure_message_images_loaded(cx);
                                                need_scroll = true;
                                            }
                                        }
                                        ChatStreamEvent::TaskStarted(t) => {
                                            app.upsert_task(t);
                                            if let Some(rid) = app.root_conv_id() {
                                                app.refresh_awaiting(rid, cx);
                                            }
                                        }
                                        ChatStreamEvent::Done(saved) => {
                                            stream_ended = true;
                                            app.active_streams.remove(&stream_key);
                                            if is_viewing {
                                                if let Some(sv) = saved {
                                                    if !is_group {
                                                        if let Some(m) = app
                                                            .messages
                                                            .iter_mut()
                                                            .find(|m| m.id == ai_id)
                                                        {
                                                            if !sv.id.is_empty() {
                                                                m.id = sv.id;
                                                            }
                                                            if !sv.content.is_empty() {
                                                                m.content = sv.content;
                                                            }
                                                            if sv.image_url.is_some() {
                                                                m.image_url = sv.image_url;
                                                            }
                                                            if !sv.tool_events.is_empty() {
                                                                m.tool_events = sv.tool_events;
                                                            }
                                                        }
                                                    } else if let Some(m) = app.messages.iter_mut().find(|m| m.id == sv.id) {
                                                        *m = sv;
                                                    }
                                                    app.ensure_message_images_loaded(cx);
                                                }
                                                app.flush_pending_bg_messages(cx);
                                                app.scroll_chat_to_bottom(false);
                                            }
                                            if let Some(rid) = app.root_conv_id() {
                                                app.refresh_queue(rid.clone(), cx);
                                                app.refresh_awaiting(rid, cx);
                                            }
                                            app.refresh_conversations(cx);
                                            cx.notify();
                                            return false;
                                        }
                                        ChatStreamEvent::Error(err) => {
                                            stream_ended = true;
                                            app.active_streams.remove(&stream_key);
                                            if is_viewing {
                                                app.flush_pending_bg_messages(cx);
                                            }
                                            if err.starts_with("连接中断") {
                                                // Detached turn keeps running on 10400: reconcile cleanly!
                                                app.sync_active_turns(cx);
                                                app.reload_current_messages(cx);
                                            } else {
                                                app.set_banner(format!("对话出错：{err}"), true, cx);
                                            }
                                            return false;
                                        }
                                        ChatStreamEvent::Delta { .. } => unreachable!(),
                                    }
                                }
                            }
                        }

                        flush_deltas(
                            app,
                            &stream_key,
                            is_viewing,
                            &ai_id,
                            &mut delta_bufs,
                            &mut need_scroll,
                        );
                        if need_scroll {
                            app.scroll_chat_to_bottom(false);
                        }
                        cx.notify();
                        true
                    })
                    .unwrap_or(false);
                if !keep || stream_ended {
                    break;
                }
                // Pace pure-delta UI repaints to the user's chosen target FPS (240/120/60)
                if only_deltas {
                    cx.background_executor()
                        .timer(Duration::from_millis(crate::platform::frame_interval_ms()))
                        .await;
                }
            }
            let _ = this.update(cx, |app, cx| {
                if let Some(stream_key) = app.find_stream_key_by_gen(my_gen) {
                    let is_viewing = app.current_conv_key() == stream_key;
                    app.active_streams.remove(&stream_key);
                    if is_viewing {
                        app.flush_pending_bg_messages(cx);
                    }
                    // Unexpected EOF before `Done`: reconcile with 10400 so we never freeze!
                    app.sync_active_turns(cx);
                    app.reload_current_messages(cx);
                    cx.notify();
                }
            });
        })
        .detach();
    }

    // ── Workspace Actions ───────────────────────────────────────────────────

    pub fn refresh_workspace(&mut self, window: Option<&mut Window>, cx: &mut Context<Self>) {
        self.refresh_workspace_handle(window.map(|w| w.window_handle()), cx);
    }

    pub fn refresh_workspace_handle(
        &mut self,
        win_h: Option<AnyWindowHandle>,
        cx: &mut Context<Self>,
    ) {
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.list_workspace_files(&cfg).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(files)) = rx.recv().await {
                let first_path = files.first().map(|f| f.path.clone());
                let _ = this.update(cx, |app, cx| {
                    let need_open = app.ws_active_path.is_none();
                    app.ws_files = files;
                    cx.notify();
                    if need_open {
                        if let (Some(fp), Some(wh)) = (first_path, win_h) {
                            app.open_workspace_file_handle(fp, wh, cx);
                        }
                    }
                });
            }
        })
        .detach();
    }

    pub fn open_workspace_file(
        &mut self,
        path: String,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        self.open_workspace_file_handle(path, window.window_handle(), cx);
    }

    pub fn open_workspace_file_handle(
        &mut self,
        path: String,
        win_h: AnyWindowHandle,
        cx: &mut Context<Self>,
    ) {
        self.ws_active_path = Some(path.clone());
        let editor = self.ws_editor.clone();
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.read_workspace_file(&cfg, &path).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(data)) = rx.recv().await {
                let _ = this.update(cx, |_, cx| {
                    let _ = win_h.update(cx, |_, win, cx| {
                        editor.update(cx, |s, cx| s.set_value(data.content, win, cx));
                    });
                    cx.notify();
                });
            }
        })
        .detach();
    }

    pub fn save_workspace_file(&mut self, cx: &mut Context<Self>) {
        let Some(path) = self.ws_active_path.clone() else {
            return;
        };
        let content = self.ws_editor.read(cx).value().to_string();
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let path_c = path.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx
                .send(client.write_workspace_file(&cfg, &path_c, &content).await)
                .await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(res) = rx.recv().await {
                let _ = this.update(cx, |app, cx| match res {
                    Ok(()) => app.set_banner(format!("工作区文件已保存：{path}"), false, cx),
                    Err(e) => app.set_banner(format!("保存失败：{e}"), true, cx),
                });
            }
        })
        .detach();
    }

    pub fn create_workspace_file(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let path = self.ws_new_path_input.read(cx).value().trim().to_string();
        if path.is_empty() {
            return;
        }
        self.ws_new_path_input
            .update(cx, |s, cx| s.set_value("", window, cx));
        let initial = format!("# {}\n\n", path.rsplit('/').next().unwrap_or(&path));
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let path_c = path.clone();
        let win_h = window.window_handle();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx
                .send(client.write_workspace_file(&cfg, &path_c, &initial).await)
                .await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(())) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    app.set_banner(format!("已创建工作区文件：{path}"), false, cx);
                    app.refresh_workspace_handle(Some(win_h), cx);
                    app.open_workspace_file_handle(path, win_h, cx);
                });
            }
        })
        .detach();
    }

    pub fn delete_workspace_file(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let Some(path) = self.ws_active_path.clone() else {
            return;
        };
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let path_c = path.clone();
        let win_h = window.window_handle();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.delete_workspace_file(&cfg, &path_c).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(())) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    app.ws_active_path = None;
                    app.set_banner(format!("已删除：{path}"), false, cx);
                    let editor = app.ws_editor.clone();
                    let _ = win_h.update(cx, |_, win, cx| {
                        editor.update(cx, |s, cx| s.set_value("", win, cx));
                    });
                    app.refresh_workspace_handle(Some(win_h), cx);
                });
            }
        })
        .detach();
    }

    // ── Memory Actions ──────────────────────────────────────────────────────

    pub fn refresh_memories(&mut self, cx: &mut Context<Self>) {
        self.mem_search_seq = self.mem_search_seq.wrapping_add(1);
        let my_seq = self.mem_search_seq;
        let query = self.mem_search_input.read(cx).value().to_string();
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        cx.spawn(async move |this, cx| {
            // 180ms debounce so typing in memory search doesn't spam 10400 per keystroke
            cx.background_executor().timer(Duration::from_millis(180)).await;
            let still_latest = this
                .read_with(cx, |app, _| app.mem_search_seq == my_seq)
                .unwrap_or(false);
            if !still_latest {
                return;
            }
            let (tx, rx) = async_channel::bounded(1);
            rt.spawn(async move {
                let _ = tx.send(client.list_memories(&cfg, &query).await).await;
            });
            if let Ok(Ok(list)) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    if app.mem_search_seq == my_seq {
                        app.memories = list;
                        cx.notify();
                    }
                });
            }
        })
        .detach();
    }

    pub fn consolidate_memories_now(&mut self, cx: &mut Context<Self>) {
        self.set_banner("正在整理合并重复记忆…", false, cx);
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.consolidate_memories(&cfg).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(res) = rx.recv().await {
                let _ = this.update(cx, |app, cx| match res {
                    Ok(v) => {
                        let upd = v.get("updated").and_then(|x| x.as_u64()).unwrap_or(0);
                        let del = v.get("deleted").and_then(|x| x.as_u64()).unwrap_or(0);
                        app.set_banner(
                            format!("记忆整理完成：合并更新 {upd} 条，清理冗余 {del} 条"),
                            false,
                            cx,
                        );
                        app.refresh_memories(cx);
                    }
                    Err(e) => {
                        app.set_banner(format!("整理记忆失败：{e}"), true, cx);
                    }
                });
            }
        })
        .detach();
    }

    pub fn add_memory(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let content = self.mem_content_input.read(cx).value().trim().to_string();
        if content.is_empty() {
            return;
        }
        let title = self.mem_title_input.read(cx).value().trim().to_string();
        let pinned = self.mem_pinned_new;
        self.mem_title_input
            .update(cx, |s, cx| s.set_value("", window, cx));
        self.mem_content_input
            .update(cx, |s, cx| s.set_value("", window, cx));
        self.mem_pinned_new = false;

        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx
                .send(client.add_memory(&cfg, &title, &content, "fact", pinned).await)
                .await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(_)) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    app.set_banner("已写入长期记忆库", false, cx);
                    app.refresh_memories(cx);
                });
            }
        })
        .detach();
    }

    pub fn toggle_pin_memory(&mut self, id: String, pinned: bool, cx: &mut Context<Self>) {
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.toggle_pin_memory(&cfg, &id, pinned).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(())) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    app.refresh_memories(cx);
                });
            }
        })
        .detach();
    }

    pub fn delete_memory(&mut self, id: String, cx: &mut Context<Self>) {
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.delete_memory(&cfg, &id).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(())) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    app.refresh_memories(cx);
                });
            }
        })
        .detach();
    }

    // ── Subagent Actions ────────────────────────────────────────────────────

    pub fn refresh_tasks(&mut self, cx: &mut Context<Self>) {
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.list_tasks(&cfg).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(list)) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    app.tasks = list;
                    cx.notify();
                });
            }
        })
        .detach();
    }

    pub fn dispatch_subagent(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let title = self.task_title_input.read(cx).value().trim().to_string();
        let goal = self.task_goal_input.read(cx).value().trim().to_string();
        if title.is_empty() || goal.is_empty() {
            return;
        }
        self.task_title_input
            .update(cx, |s, cx| s.set_value("", window, cx));
        self.task_goal_input
            .update(cx, |s, cx| s.set_value("", window, cx));

        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.dispatch_task(&cfg, &title, &goal).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(task)) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    app.set_banner(format!("已派发后台子智能体：{}", task.title), false, cx);
                    app.upsert_task(task);
                    cx.notify();
                });
            }
        })
        .detach();
    }

    pub fn delete_task(&mut self, id: String, cx: &mut Context<Self>) {
        if self.selected_task_id.as_deref() == Some(id.as_str()) {
            self.selected_task_id = None;
        }
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.delete_task(&cfg, &id).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(())) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    app.refresh_tasks(cx);
                });
            }
        })
        .detach();
    }

    // ── Settings Actions ────────────────────────────────────────────────────

    pub fn refresh_runtime_settings(&mut self, window: Option<&mut Window>, cx: &mut Context<Self>) {
        self.refresh_codex_status(cx);
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let model_input = self.set_model_input.clone();
        let win_h = window.map(|w| w.window_handle());
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.get_runtime_settings(&cfg).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(rc)) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    app.runtime_cfg = rc.clone();
                    app.set_effort = if rc.reasoning_effort.is_empty() {
                        "auto".into()
                    } else {
                        rc.reasoning_effort.clone()
                    };
                    if !rc.engine_mode.is_empty() {
                        app.set_engine_mode = rc.engine_mode.clone();
                    }
                    if let Some(wh) = win_h {
                        let _ = wh.update(cx, |_, win, cx| {
                            model_input.update(cx, |s, cx| s.set_value(rc.default_model, win, cx));
                        });
                    }
                    cx.notify();
                });
            }
        })
        .detach();
    }

    pub fn refresh_codex_status(&mut self, cx: &mut Context<Self>) {
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.get_codex_status(&cfg).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(st)) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    if !st.engine_mode.is_empty() {
                        app.set_engine_mode = st.engine_mode.clone();
                    }
                    app.codex_status = st;
                    cx.notify();
                });
            }
        })
        .detach();
    }

    pub fn start_codex_device_login(&mut self, cx: &mut Context<Self>) {
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.start_codex_login(&cfg).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(res) = rx.recv().await {
                let _ = this.update(cx, |app, cx| match res {
                    Ok(st) => {
                        let code = st.user_code.clone();
                        app.codex_status = st;
                        if !code.is_empty() {
                            app.set_banner(format!("设备码已生成：{code}，请在浏览器打开链接授权"), false, cx);
                        } else {
                            app.set_banner("正在向 OpenAI 请求 Codex 设备码…", false, cx);
                        }
                        cx.notify();
                    }
                    Err(e) => app.set_banner(format!("启动 Codex 登录失败：{e}"), true, cx),
                });
            }
        })
        .detach();
    }

    pub fn logout_codex_account(&mut self, cx: &mut Context<Self>) {
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(client.logout_codex(&cfg).await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(st)) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    app.codex_status = st;
                    app.set_banner("已退出 10400 Codex 登录", false, cx);
                    cx.notify();
                });
            }
        })
        .detach();
    }

    pub fn toggle_pc_bridge(&mut self, cx: &mut Context<Self>) {
        let next = !self.config.pc_bridge_enabled;
        self.config.pc_bridge_enabled = next;
        let _ = self.config.save();
        self.pc_bridge_enabled_flag.store(next, Ordering::Relaxed);
        if next {
            self.set_banner("已开启本机 Windows 电脑访问桥接（免 SSH）", false, cx);
        } else {
            self.set_banner("已暂停本机 Windows 电脑访问桥接", false, cx);
        }
        cx.notify();
    }

    pub fn is_pc_bridge_connected(&self) -> bool {
        self.pc_bridge_connected_flag.load(Ordering::Relaxed)
    }

    pub fn switch_engine_mode(&mut self, mode: String, cx: &mut Context<Self>) {
        self.set_engine_mode = mode;
        self.save_all_settings(cx);
    }

    pub fn save_all_settings(&mut self, cx: &mut Context<Self>) {
        self.config.server_url = self.set_url_input.read(cx).value().trim().to_string();
        self.config.auth_token = self.set_token_input.read(cx).value().trim().to_string();
        let _ = self.config.save();
        if let Ok(mut g) = self.shared_config.write() {
            *g = self.config.clone();
        }

        let model = self.set_model_input.read(cx).value().trim().to_string();
        let effort = self.set_effort.clone();
        let engine = self.set_engine_mode.clone();
        let client = self.client.clone();
        let cfg = self.config.clone();
        let rt = self.rt.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx
                .send(client.update_runtime_settings(&cfg, &model, &effort, &engine).await)
                .await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(res) = rx.recv().await {
                let _ = this.update(cx, |app, cx| match res {
                    Ok(rc) => {
                        app.runtime_cfg = rc;
                        app.online = true;
                        app.set_banner("设置已保存并同步到 10400 后端", false, cx);
                    }
                    Err(e) => {
                        app.set_banner(format!("本地已保存，但同步后端失败：{e}"), true, cx);
                    }
                });
            }
        })
        .detach();
    }

    // ── Auto-Update Actions (GitHub Releases) ───────────────────────────────

    pub fn check_for_updates(&mut self, silent: bool, cx: &mut Context<Self>) {
        if !silent {
            self.update_status = UpdateStatus::Checking;
            self.update_dismissed = false;
            cx.notify();
        }
        let rt = self.rt.clone();
        let (tx, rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let _ = tx.send(check_latest_release().await).await;
        });
        cx.spawn(async move |this, cx| {
            if let Ok(res) = rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    match res {
                        Ok(Some(info)) => {
                            let ver = info.version.clone();
                            app.update_status = UpdateStatus::Available(info);
                            app.update_dismissed = false;
                            if !silent {
                                app.set_banner(format!("发现 Yuki 新版本 v{ver}"), false, cx);
                            }
                        }
                        Ok(None) => {
                            if !silent {
                                app.update_status = UpdateStatus::UpToDate;
                                app.set_banner("当前已是最新版本", false, cx);
                            }
                        }
                        Err(e) => {
                            if !silent {
                                app.update_status = UpdateStatus::Error(format!("检查更新失败：{e}"));
                                app.set_banner(format!("检查更新失败：{e}"), true, cx);
                            }
                        }
                    }
                    cx.notify();
                });
            }
        })
        .detach();
    }

    pub fn install_available_update(&mut self, cx: &mut Context<Self>) {
        let info = match &self.update_status {
            UpdateStatus::Available(i) => i.clone(),
            _ => return,
        };
        let info_c = info.clone();
        self.update_status = UpdateStatus::Downloading {
            info: info.clone(),
            progress: 0,
        };
        cx.notify();

        let rt = self.rt.clone();
        let (prog_tx, prog_rx) = async_channel::bounded::<u8>(32);
        let (done_tx, done_rx) = async_channel::bounded(1);
        rt.spawn(async move {
            let res = download_installer(&info_c, prog_tx).await;
            let _ = done_tx.send(res).await;
        });

        let info_p = info.clone();
        cx.spawn(async move |this, cx| {
            while let Ok(pct) = prog_rx.recv().await {
                let _ = this.update(cx, |app, cx| {
                    if matches!(app.update_status, UpdateStatus::Downloading { .. }) {
                        app.update_status = UpdateStatus::Downloading {
                            info: info_p.clone(),
                            progress: pct,
                        };
                        cx.notify();
                    }
                });
            }
        })
        .detach();

        cx.spawn(async move |this, cx| {
            if let Ok(res) = done_rx.recv().await {
                let _ = this.update(cx, |app, cx| match res {
                    Ok(path) => {
                        app.update_status = UpdateStatus::Installing(format!(
                            "正在静默安装 v{} 并自动重启…",
                            info.version
                        ));
                        cx.notify();
                        match launch_silent_installer(&path) {
                            Ok(()) => {
                                crate::platform::cleanup_tray();
                                cx.quit();
                            }
                            Err(e) => {
                                app.update_status = UpdateStatus::Error(format!("{e}"));
                                app.set_banner(format!("启动更新程序失败：{e}"), true, cx);
                            }
                        }
                    }
                    Err(e) => {
                        app.update_status = UpdateStatus::Error(format!("下载失败：{e}"));
                        app.set_banner(format!("下载更新失败：{e}"), true, cx);
                    }
                });
            }
        })
        .detach();
    }
}
