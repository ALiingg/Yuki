use std::path::PathBuf;
use std::time::Duration;

use anyhow::{Context, Result, anyhow};
use futures_util::StreamExt;
use reqwest::Client;
use serde::{Deserialize, Serialize};

fn default_true() -> bool {
    true
}

fn de_string_any<'de, D>(deserializer: D) -> std::result::Result<String, D::Error>
where
    D: serde::Deserializer<'de>,
{
    let val = Option::<serde_json::Value>::deserialize(deserializer)?;
    Ok(match val {
        None | Some(serde_json::Value::Null) => String::new(),
        Some(serde_json::Value::String(s)) => s,
        Some(serde_json::Value::Bool(b)) => {
            if b {
                "true".to_string()
            } else {
                String::new()
            }
        }
        Some(serde_json::Value::Number(n)) => n.to_string(),
        Some(other) => other.to_string(),
    })
}

fn de_u32_any<'de, D>(deserializer: D) -> std::result::Result<u32, D::Error>
where
    D: serde::Deserializer<'de>,
{
    let val = Option::<serde_json::Value>::deserialize(deserializer)?;
    Ok(match val {
        Some(serde_json::Value::Number(n)) => n
            .as_u64()
            .or_else(|| n.as_i64().map(|x| x.max(0) as u64))
            .or_else(|| n.as_f64().map(|x| x.max(0.0) as u64))
            .unwrap_or(0) as u32,
        Some(serde_json::Value::String(s)) => s.trim().parse::<u32>().unwrap_or(0),
        _ => 0,
    })
}

fn de_bool_any<'de, D>(deserializer: D) -> std::result::Result<bool, D::Error>
where
    D: serde::Deserializer<'de>,
{
    let val = Option::<serde_json::Value>::deserialize(deserializer)?;
    Ok(match val {
        Some(serde_json::Value::Bool(b)) => b,
        Some(serde_json::Value::Number(n)) => n.as_i64().unwrap_or(0) != 0,
        Some(serde_json::Value::String(s)) => {
            matches!(s.trim().to_ascii_lowercase().as_str(), "true" | "1" | "yes")
        }
        _ => false,
    })
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct DesktopConfig {
    pub server_url: String,
    pub auth_token: String,
    pub persona_id: String,
    pub enable_search: bool,
    pub dark_mode: Option<bool>,
    /// Target frame rate cap: 0 = auto (follow monitor Hz), or explicit 60 / 120 / 240.
    #[serde(default)]
    pub target_fps: u32,
    /// Allow 10400 Yuki & subagents to access this Windows PC via reverse bridge (no SSH).
    #[serde(default = "default_true")]
    pub pc_bridge_enabled: bool,
}

impl Default for DesktopConfig {
    fn default() -> Self {
        Self {
            server_url: "http://192.168.1.50:8000".to_string(),
            auth_token: String::new(),
            persona_id: "grok".to_string(),
            enable_search: true,
            dark_mode: None,
            target_fps: 0,
            pc_bridge_enabled: true,
        }
    }
}

impl DesktopConfig {
    pub fn effective_target_fps(&self, display_hz: u32) -> u32 {
        match self.target_fps {
            60 | 120 | 240 => self.target_fps,
            _ => {
                if display_hz >= 200 {
                    240
                } else if display_hz >= 100 {
                    120
                } else {
                    60
                }
            }
        }
    }

    fn config_path() -> PathBuf {
        let base = std::env::var("APPDATA")
            .map(PathBuf::from)
            .unwrap_or_else(|_| PathBuf::from("."));
        base.join("Yuki").join("desktop.json")
    }

    pub fn load() -> Self {
        let p = Self::config_path();
        if let Ok(raw) = std::fs::read_to_string(&p) {
            if let Ok(cfg) = serde_json::from_str::<Self>(&raw) {
                return cfg;
            }
        }
        Self::default()
    }

    pub fn save(&self) -> Result<()> {
        let p = Self::config_path();
        if let Some(parent) = p.parent() {
            std::fs::create_dir_all(parent)?;
        }
        std::fs::write(p, serde_json::to_string_pretty(self)?)?;
        Ok(())
    }
}

#[derive(Clone, Debug, Deserialize)]
pub struct HealthResp {
    pub status: String,
    #[serde(default)]
    pub default_model: String,
    #[serde(default)]
    pub reasoning_effort: String,
    #[serde(default)]
    pub search_backend: String,
}

#[derive(Clone, Debug, Deserialize)]
pub struct PersonaItem {
    pub id: String,
    pub name: String,
    pub tagline: String,
}

#[derive(Clone, Debug, Deserialize)]
pub struct ConversationItem {
    pub id: String,
    pub title: String,
    #[serde(default)]
    pub persona: String,
    #[serde(default = "default_bot_kind")]
    pub kind: String,
    #[serde(default = "default_bot_avatar")]
    pub avatar: String,
    #[serde(default)]
    pub role_desc: String,
    #[serde(default)]
    pub bot_status: String,
    #[serde(default)]
    pub session_id: String,
    #[serde(default)]
    pub project_id: String,
    #[serde(default)]
    pub member_ids: Vec<String>,
    #[serde(default = "default_group_mode")]
    pub group_mode: String,
    #[serde(default)]
    pub last_message: Option<String>,
    #[serde(default, deserialize_with = "de_string_any")]
    pub parent_conv_id: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub thread_kind: String,
}

fn default_bot_kind() -> String {
    "worker".to_string()
}

fn default_bot_avatar() -> String {
    "🤖".to_string()
}

fn default_group_mode() -> String {
    "smart".to_string()
}

#[derive(Clone, Debug, Deserialize)]
pub struct MessageItem {
    pub id: String,
    #[serde(default)]
    pub conversation_id: String,
    pub role: String,
    pub content: String,
    #[serde(default)]
    pub image_url: Option<String>,
    #[serde(default)]
    pub tool_events: Vec<String>,
    #[serde(default)]
    pub sender_id: String,
    #[serde(default)]
    pub sender_name: String,
    #[serde(default)]
    pub sender_avatar: String,
    #[serde(default)]
    pub sender_role: String,
}

#[derive(Clone, Debug, Deserialize)]
pub struct MemoryItem {
    pub id: String,
    #[serde(default)]
    pub memory_key: String,
    #[serde(default)]
    pub scope: String,
    #[serde(default)]
    pub author_bot: String,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub category: String,
    pub content: String,
    #[serde(default)]
    pub tags: Vec<String>,
    #[serde(default)]
    pub importance: i32,
    #[serde(default)]
    pub pinned: bool,
    #[serde(default)]
    pub source: String,
}

#[derive(Clone, Debug, Deserialize)]
pub struct WorkspaceFileItem {
    pub path: String,
    pub name: String,
    #[serde(default)]
    pub folder: String,
    #[serde(default)]
    pub size: u64,
}

#[derive(Clone, Debug, Deserialize)]
pub struct WorkspaceFileContent {
    pub path: String,
    pub content: String,
}

#[derive(Clone, Debug, Deserialize)]
pub struct SubagentTaskItem {
    pub id: String,
    #[serde(default)]
    pub conversation_id: String,
    #[serde(default)]
    pub session_id: String,
    #[serde(default)]
    pub project_id: String,
    pub title: String,
    #[serde(default)]
    pub goal: String,
    #[serde(default)]
    pub status: String,
    #[serde(default)]
    pub progress_text: String,
    #[serde(default)]
    pub result: String,
    #[serde(default)]
    pub steps: Vec<String>,
    #[serde(default)]
    pub depends_on: Vec<String>,
    #[serde(default)]
    pub rework_count: u32,
    #[serde(default, deserialize_with = "de_string_any")]
    pub bot_name: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub bot_conv_id: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub outcome: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub verification_status: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub verification_reason: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub delivery_status: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub delivery_error: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub failure_reason: String,
    #[serde(default, deserialize_with = "de_u32_any")]
    pub task_version: u32,
    #[serde(default, deserialize_with = "de_u32_any")]
    pub instruction_version: u32,
    #[serde(default, deserialize_with = "de_string_any")]
    pub thread_conv_id: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub report_path: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub updated_at: String,
}

#[derive(Clone, Debug, Default, Deserialize)]
pub struct SideThreadItem {
    #[serde(default)]
    pub id: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub title: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub parent_conv_id: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub thread_kind: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub started_by_bot: String,
    #[serde(default, deserialize_with = "de_bool_any")]
    pub archived: bool,
    #[serde(default, deserialize_with = "de_string_any")]
    pub updated_at: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub bot_status: String,
}

#[derive(Clone, Debug, Default, Deserialize)]
pub struct QueuedMessageItem {
    #[serde(default)]
    pub id: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub conversation_id: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub thread_id: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub sender: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub content: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub status: String,
    #[serde(default, deserialize_with = "de_u32_any")]
    pub position: u32,
    #[serde(default, deserialize_with = "de_string_any")]
    pub created_at: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub updated_at: String,
}

#[derive(Clone, Debug, Default, Deserialize)]
pub struct RunInNewThreadResp {
    #[serde(default)]
    pub thread: SideThreadItem,
    #[serde(default, deserialize_with = "de_string_any")]
    pub content: String,
}

#[derive(Clone, Debug, Default, Deserialize)]
pub struct AwaitingTaskItem {
    #[serde(default, alias = "id")]
    pub task_id: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub title: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub bot_name: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub bot_conv_id: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub thread_conv_id: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub status: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub outcome: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub verification_status: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub verification_reason: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub delivery_status: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub delivery_error: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub failure_reason: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub progress_text: String,
    #[serde(default, deserialize_with = "de_string_any")]
    pub report_path: String,
    #[serde(default, deserialize_with = "de_u32_any")]
    pub task_version: u32,
    #[serde(default, deserialize_with = "de_u32_any")]
    pub instruction_version: u32,
    #[serde(default, deserialize_with = "de_string_any")]
    pub updated_at: String,
}

#[derive(Clone, Debug, Default, Deserialize)]
pub struct AwaitingResp {
    #[serde(default)]
    pub awaiting: Vec<AwaitingTaskItem>,
    #[serde(default)]
    pub recent: Vec<AwaitingTaskItem>,
}

#[derive(Clone, Debug, Default, Deserialize)]
pub struct RuntimeConfigResp {
    #[serde(default)]
    pub default_model: String,
    #[serde(default)]
    pub engine_mode: String,
    #[serde(default)]
    pub vision_model: String,
    #[serde(default)]
    pub image_model: String,
    #[serde(default)]
    pub reasoning_effort: String,
    #[serde(default)]
    pub searxng_url: String,
}

#[derive(Clone, Debug, Default, Deserialize)]
pub struct CodexStatusResp {
    #[serde(default)]
    pub engine_mode: String,
    #[serde(default)]
    pub installed: bool,
    #[serde(default)]
    pub version: String,
    #[serde(default)]
    pub logged_in: bool,
    #[serde(default)]
    pub auth_detail: String,
    #[serde(default)]
    pub login_in_progress: bool,
    #[serde(default)]
    pub verification_url: String,
    #[serde(default)]
    pub user_code: String,
    #[serde(default)]
    pub login_message: String,
    #[serde(default)]
    pub last_error: String,
}

#[derive(Clone, Debug)]
pub enum ChatStreamEvent {
    Meta {
        conversation_id: String,
        message_id: String,
    },
    SpeakerStart {
        message_id: String,
        sender_id: String,
        sender_name: String,
        sender_avatar: String,
        sender_role: String,
        status: String,
    },
    SpeakerDone(MessageItem),
    Status {
        text: String,
        message_id: String,
    },
    Delta {
        text: String,
        message_id: String,
    },
    Image { url: String },
    TaskStarted(SubagentTaskItem),
    Done(Option<MessageItem>),
    Error(String),
}

#[derive(Clone, Debug)]
pub enum BgEvent {
    Connected,
    Disconnected,
    TaskCreated(SubagentTaskItem),
    TaskUpdate(SubagentTaskItem),
    TaskDone {
        task: SubagentTaskItem,
        message: Option<MessageItem>,
    },
    TaskFailed(SubagentTaskItem),
    ProactiveMessage {
        title: String,
        body: String,
        conversation_id: String,
        message: Option<MessageItem>,
    },
    BotUpdated(ConversationItem),
    TakeoverStart {
        conversation_id: String,
        message_id: String,
        status: String,
        sender_id: String,
        sender_name: String,
        sender_avatar: String,
        sender_role: String,
    },
    TakeoverDelta {
        conversation_id: String,
        message_id: String,
        delta: String,
    },
    TurnDone {
        conversation_id: String,
        message_id: String,
        message: Option<MessageItem>,
    },
    CollabSync {
        conversation_id: String,
    },
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct UploadedFileItem {
    #[serde(default)]
    pub path: String,
    #[serde(default)]
    pub abs_path: String,
    #[serde(default)]
    pub filename: String,
    #[serde(default)]
    pub size: u64,
    #[serde(default)]
    pub sha256: String,
    #[serde(default)]
    pub url: String,
    #[serde(default)]
    pub is_text: bool,
    #[serde(default)]
    pub text_preview: String,
}

#[derive(Debug, Clone, Deserialize)]
pub struct ActiveTurnItem {
    #[serde(default)]
    pub conversation_id: String,
    #[serde(default)]
    pub message_id: String,
    #[serde(default)]
    pub status: Option<String>,
    #[serde(default)]
    pub content: String,
    #[serde(default)]
    pub tool_events: Vec<String>,
    #[serde(default)]
    pub image_url: Option<String>,
    #[serde(default)]
    pub sender_id: String,
    #[serde(default)]
    pub sender_name: String,
    #[serde(default)]
    pub sender_avatar: String,
    #[serde(default)]
    pub sender_role: String,
}

#[derive(Clone)]
pub struct YukiClient {
    http: Client,
    sse_http: Client,
}

impl YukiClient {
    pub fn new() -> Self {
        let http = Client::builder()
            .connect_timeout(Duration::from_secs(10))
            .timeout(Duration::from_secs(60))
            .build()
            .expect("reqwest client");
        let sse_http = Client::builder()
            .connect_timeout(Duration::from_secs(10))
            .read_timeout(Duration::from_secs(40))
            .tcp_keepalive(Some(Duration::from_secs(20)))
            .build()
            .expect("reqwest sse client");
        Self { http, sse_http }
    }

    fn url(cfg: &DesktopConfig, path: &str) -> String {
        let base = cfg.server_url.trim().trim_end_matches('/');
        let base = if base.is_empty() {
            "http://192.168.1.50:8000"
        } else {
            base
        };
        format!("{base}{path}")
    }

    fn apply_auth(req: reqwest::RequestBuilder, cfg: &DesktopConfig) -> reqwest::RequestBuilder {
        if cfg.auth_token.trim().is_empty() {
            req
        } else {
            req.bearer_auth(cfg.auth_token.trim())
        }
    }

    pub async fn health(&self, cfg: &DesktopConfig) -> Result<HealthResp> {
        let resp = self
            .http
            .get(Self::url(cfg, "/health"))
            .send()
            .await
            .context("无法连接 Yuki 后端")?;
        if !resp.status().is_success() {
            return Err(anyhow!("HTTP {}", resp.status()));
        }
        Ok(resp.json().await?)
    }

    pub async fn list_personas(&self, cfg: &DesktopConfig) -> Result<Vec<PersonaItem>> {
        let resp = Self::apply_auth(self.http.get(Self::url(cfg, "/api/personas")), cfg)
            .send()
            .await?;
        Ok(resp.error_for_status()?.json().await?)
    }

    pub async fn list_conversations(&self, cfg: &DesktopConfig) -> Result<Vec<ConversationItem>> {
        let resp = Self::apply_auth(self.http.get(Self::url(cfg, "/api/conversations")), cfg)
            .send()
            .await?;
        Ok(resp.error_for_status()?.json().await?)
    }

    pub async fn create_bot(
        &self,
        cfg: &DesktopConfig,
        name: &str,
        role_desc: &str,
        avatar: &str,
    ) -> Result<ConversationItem> {
        let body = serde_json::json!({
            "title": name,
            "kind": "worker",
            "avatar": avatar,
            "role_desc": role_desc,
            "persona": "geek",
        });
        let resp = Self::apply_auth(
            self.http
                .post(Self::url(cfg, "/api/conversations"))
                .json(&body),
            cfg,
        )
        .send()
        .await?;
        Ok(resp.error_for_status()?.json().await?)
    }

    pub async fn create_group(
        &self,
        cfg: &DesktopConfig,
        title: &str,
        member_ids: &[String],
        group_mode: &str,
    ) -> Result<ConversationItem> {
        let body = serde_json::json!({
            "title": title,
            "member_ids": member_ids,
            "group_mode": group_mode,
        });
        let resp = Self::apply_auth(
            self.http.post(Self::url(cfg, "/api/groups")).json(&body),
            cfg,
        )
        .send()
        .await?;
        Ok(resp.error_for_status()?.json().await?)
    }

    pub async fn update_group(
        &self,
        cfg: &DesktopConfig,
        group_id: &str,
        title: Option<&str>,
        member_ids: Option<&[String]>,
        group_mode: Option<&str>,
    ) -> Result<ConversationItem> {
        let mut body = serde_json::Map::new();
        if let Some(t) = title {
            body.insert("title".into(), serde_json::Value::String(t.to_string()));
        }
        if let Some(m) = member_ids {
            body.insert(
                "member_ids".into(),
                serde_json::to_value(m).unwrap_or_default(),
            );
        }
        if let Some(gm) = group_mode {
            body.insert(
                "group_mode".into(),
                serde_json::Value::String(gm.to_string()),
            );
        }
        let resp = Self::apply_auth(
            self.http
                .patch(Self::url(cfg, &format!("/api/groups/{group_id}")))
                .json(&body),
            cfg,
        )
        .send()
        .await?;
        Ok(resp.error_for_status()?.json().await?)
    }

    pub async fn delete_conversation(&self, cfg: &DesktopConfig, id: &str) -> Result<()> {
        Self::apply_auth(
            self.http
                .delete(Self::url(cfg, &format!("/api/conversations/{id}"))),
            cfg,
        )
        .send()
        .await?
        .error_for_status()?;
        Ok(())
    }

    pub async fn list_messages(
        &self,
        cfg: &DesktopConfig,
        conv_id: &str,
    ) -> Result<Vec<MessageItem>> {
        let resp = Self::apply_auth(
            self.http
                .get(Self::url(cfg, &format!("/api/conversations/{conv_id}/messages"))),
            cfg,
        )
        .send()
        .await?;
        Ok(resp.error_for_status()?.json().await?)
    }

    pub async fn list_workspace_files(
        &self,
        cfg: &DesktopConfig,
    ) -> Result<Vec<WorkspaceFileItem>> {
        let resp = Self::apply_auth(self.http.get(Self::url(cfg, "/api/workspace/files")), cfg)
            .send()
            .await?;
        Ok(resp.error_for_status()?.json().await?)
    }

    pub async fn read_workspace_file(
        &self,
        cfg: &DesktopConfig,
        path: &str,
    ) -> Result<WorkspaceFileContent> {
        let resp = Self::apply_auth(
            self.http
                .get(Self::url(cfg, "/api/workspace/file"))
                .query(&[("path", path)]),
            cfg,
        )
        .send()
        .await?;
        Ok(resp.error_for_status()?.json().await?)
    }

    pub async fn write_workspace_file(
        &self,
        cfg: &DesktopConfig,
        path: &str,
        content: &str,
    ) -> Result<()> {
        let body = serde_json::json!({ "path": path, "content": content, "append": false });
        Self::apply_auth(
            self.http
                .put(Self::url(cfg, "/api/workspace/file"))
                .json(&body),
            cfg,
        )
        .send()
        .await?
        .error_for_status()?;
        Ok(())
    }

    pub async fn delete_workspace_file(&self, cfg: &DesktopConfig, path: &str) -> Result<()> {
        Self::apply_auth(
            self.http
                .delete(Self::url(cfg, "/api/workspace/file"))
                .query(&[("path", path)]),
            cfg,
        )
        .send()
        .await?
        .error_for_status()?;
        Ok(())
    }

    pub async fn list_memories(
        &self,
        cfg: &DesktopConfig,
        query: &str,
    ) -> Result<Vec<MemoryItem>> {
        let mut req = Self::apply_auth(self.http.get(Self::url(cfg, "/api/memories")), cfg);
        if !query.trim().is_empty() {
            req = req.query(&[("q", query.trim())]);
        }
        Ok(req.send().await?.error_for_status()?.json().await?)
    }

    pub async fn add_memory(
        &self,
        cfg: &DesktopConfig,
        title: &str,
        content: &str,
        category: &str,
        pinned: bool,
    ) -> Result<MemoryItem> {
        let body = serde_json::json!({
            "title": title,
            "content": content,
            "category": category,
            "pinned": pinned,
            "importance": if pinned { 5 } else { 3 }
        });
        let resp = Self::apply_auth(
            self.http.post(Self::url(cfg, "/api/memories")).json(&body),
            cfg,
        )
        .send()
        .await?;
        Ok(resp.error_for_status()?.json().await?)
    }

    pub async fn toggle_pin_memory(
        &self,
        cfg: &DesktopConfig,
        id: &str,
        pinned: bool,
    ) -> Result<()> {
        let body = serde_json::json!({ "pinned": pinned });
        Self::apply_auth(
            self.http
                .put(Self::url(cfg, &format!("/api/memories/{id}")))
                .json(&body),
            cfg,
        )
        .send()
        .await?
        .error_for_status()?;
        Ok(())
    }

    pub async fn delete_memory(&self, cfg: &DesktopConfig, id: &str) -> Result<()> {
        Self::apply_auth(
            self.http
                .delete(Self::url(cfg, &format!("/api/memories/{id}"))),
            cfg,
        )
        .send()
        .await?
        .error_for_status()?;
        Ok(())
    }

    pub async fn list_tasks(&self, cfg: &DesktopConfig) -> Result<Vec<SubagentTaskItem>> {
        let resp = Self::apply_auth(self.http.get(Self::url(cfg, "/api/tasks")), cfg)
            .send()
            .await?;
        let resp = if resp.status() == reqwest::StatusCode::NOT_FOUND {
            Self::apply_auth(self.http.get(Self::url(cfg, "/api/subagents/tasks")), cfg)
                .send()
                .await?
        } else {
            resp
        };
        let v: serde_json::Value = resp.error_for_status()?.json().await?;
        if let Some(arr) = v.get("tasks") {
            Ok(serde_json::from_value(arr.clone())?)
        } else {
            Ok(serde_json::from_value(v)?)
        }
    }

    pub async fn retry_task_report(
        &self,
        cfg: &DesktopConfig,
        task_id: &str,
    ) -> Result<serde_json::Value> {
        let resp = Self::apply_auth(
            self.http.post(Self::url(
                cfg,
                &format!("/api/subagents/tasks/{task_id}/retry-report"),
            )),
            cfg,
        )
        .send()
        .await?;
        let resp = if resp.status() == reqwest::StatusCode::NOT_FOUND {
            Self::apply_auth(
                self.http
                    .post(Self::url(cfg, &format!("/api/tasks/{task_id}/retry-report"))),
                cfg,
            )
            .send()
            .await?
        } else {
            resp
        };
        let resp = resp.error_for_status()?;
        Ok(resp.json().await.unwrap_or_default())
    }

    pub async fn append_task_instruction(
        &self,
        cfg: &DesktopConfig,
        task_id: &str,
        content: &str,
    ) -> Result<serde_json::Value> {
        let body = serde_json::json!({ "content": content, "sender": "user" });
        let resp = Self::apply_auth(
            self.http
                .post(Self::url(
                    cfg,
                    &format!("/api/subagents/tasks/{task_id}/instructions"),
                ))
                .json(&body),
            cfg,
        )
        .send()
        .await?;
        let resp = if resp.status() == reqwest::StatusCode::NOT_FOUND {
            Self::apply_auth(
                self.http
                    .post(Self::url(cfg, &format!("/api/tasks/{task_id}/instructions")))
                    .json(&body),
                cfg,
            )
            .send()
            .await?
        } else {
            resp
        };
        let resp = resp.error_for_status()?;
        Ok(resp.json().await.unwrap_or_default())
    }

    pub async fn list_side_threads(
        &self,
        cfg: &DesktopConfig,
        conv_id: &str,
        include_archived: bool,
    ) -> Result<Vec<SideThreadItem>> {
        let resp = Self::apply_auth(
            self.http
                .get(Self::url(cfg, &format!("/api/conversations/{conv_id}/threads")))
                .query(&[(
                    "include_archived",
                    if include_archived { "true" } else { "false" },
                )]),
            cfg,
        )
        .send()
        .await?;
        if matches!(
            resp.status(),
            reqwest::StatusCode::NOT_FOUND
                | reqwest::StatusCode::METHOD_NOT_ALLOWED
                | reqwest::StatusCode::NOT_IMPLEMENTED
        ) {
            return Ok(Vec::new());
        }
        let v: serde_json::Value = resp.error_for_status()?.json().await?;
        if let Some(arr) = v.get("threads") {
            Ok(serde_json::from_value(arr.clone())?)
        } else if v.is_array() {
            Ok(serde_json::from_value(v)?)
        } else {
            Ok(Vec::new())
        }
    }

    pub async fn create_side_thread(
        &self,
        cfg: &DesktopConfig,
        conv_id: &str,
        title: &str,
    ) -> Result<SideThreadItem> {
        let body = serde_json::json!({
            "title": title,
            "thread_kind": "side_thread",
        });
        let resp = Self::apply_auth(
            self.http
                .post(Self::url(cfg, &format!("/api/conversations/{conv_id}/threads")))
                .json(&body),
            cfg,
        )
        .send()
        .await?;
        let v: serde_json::Value = resp.error_for_status()?.json().await?;
        if let Some(t) = v.get("thread") {
            Ok(serde_json::from_value(t.clone())?)
        } else {
            Ok(serde_json::from_value(v)?)
        }
    }

    pub async fn archive_side_thread(
        &self,
        cfg: &DesktopConfig,
        conv_id: &str,
        thread_id: &str,
        archived: bool,
    ) -> Result<Option<SideThreadItem>> {
        let body = serde_json::json!({ "archived": archived });
        let resp = Self::apply_auth(
            self.http
                .post(Self::url(
                    cfg,
                    &format!("/api/conversations/{conv_id}/threads/{thread_id}/archive"),
                ))
                .json(&body),
            cfg,
        )
        .send()
        .await?;
        let v: serde_json::Value = resp.error_for_status()?.json().await.unwrap_or_default();
        if let Some(t) = v.get("thread") {
            Ok(serde_json::from_value(t.clone()).ok())
        } else {
            Ok(serde_json::from_value(v).ok())
        }
    }

    pub async fn cancel_subagent_task(&self, cfg: &DesktopConfig, task_id: &str) -> Result<()> {
        let resp = Self::apply_auth(
            self.http.post(Self::url(
                cfg,
                &format!("/api/subagents/tasks/{task_id}/cancel"),
            )),
            cfg,
        )
        .send()
        .await?;
        if resp.status() == reqwest::StatusCode::NOT_FOUND {
            return Ok(());
        }
        resp.error_for_status()?;
        Ok(())
    }

    pub async fn list_queue(
        &self,
        cfg: &DesktopConfig,
        conv_id: &str,
        thread_id: &str,
    ) -> Result<Vec<QueuedMessageItem>> {
        let mut req = Self::apply_auth(
            self.http.get(Self::url(cfg, &format!("/api/conversations/{conv_id}/queue"))),
            cfg,
        );
        if !thread_id.is_empty() {
            req = req.query(&[("thread_id", thread_id)]);
        }
        let resp = req.send().await?;
        if matches!(
            resp.status(),
            reqwest::StatusCode::NOT_FOUND
                | reqwest::StatusCode::METHOD_NOT_ALLOWED
                | reqwest::StatusCode::NOT_IMPLEMENTED
        ) {
            return Ok(Vec::new());
        }
        let v: serde_json::Value = resp.error_for_status()?.json().await?;
        if let Some(arr) = v.get("items") {
            Ok(serde_json::from_value(arr.clone())?)
        } else if v.is_array() {
            Ok(serde_json::from_value(v)?)
        } else {
            Ok(Vec::new())
        }
    }

    pub async fn enqueue_message(
        &self,
        cfg: &DesktopConfig,
        conv_id: &str,
        content: &str,
        thread_id: &str,
    ) -> Result<QueuedMessageItem> {
        let body = serde_json::json!({
            "content": content,
            "thread_id": thread_id,
            "sender": "user",
        });
        let resp = Self::apply_auth(
            self.http
                .post(Self::url(cfg, &format!("/api/conversations/{conv_id}/queue")))
                .json(&body),
            cfg,
        )
        .send()
        .await?;
        let v: serde_json::Value = resp.error_for_status()?.json().await?;
        if let Some(item) = v.get("item") {
            Ok(serde_json::from_value(item.clone())?)
        } else {
            Ok(serde_json::from_value(v)?)
        }
    }

    pub async fn delete_queued_message(
        &self,
        cfg: &DesktopConfig,
        conv_id: &str,
        msg_id: &str,
    ) -> Result<bool> {
        let resp = Self::apply_auth(
            self.http.delete(Self::url(
                cfg,
                &format!("/api/conversations/{conv_id}/queue/{msg_id}"),
            )),
            cfg,
        )
        .send()
        .await?;
        let v: serde_json::Value = resp.error_for_status()?.json().await.unwrap_or_default();
        Ok(v.get("ok").and_then(|x| x.as_bool()).unwrap_or(true))
    }

    pub async fn run_queued_in_new_thread(
        &self,
        cfg: &DesktopConfig,
        conv_id: &str,
        msg_id: &str,
        title: &str,
    ) -> Result<RunInNewThreadResp> {
        let body = serde_json::json!({ "title": title });
        let resp = Self::apply_auth(
            self.http
                .post(Self::url(
                    cfg,
                    &format!("/api/conversations/{conv_id}/queue/{msg_id}/run-in-new-thread"),
                ))
                .json(&body),
            cfg,
        )
        .send()
        .await?;
        Ok(resp.error_for_status()?.json().await?)
    }

    pub async fn get_awaiting(
        &self,
        cfg: &DesktopConfig,
        conv_id: &str,
    ) -> Result<Option<AwaitingResp>> {
        let resp = Self::apply_auth(
            self.http.get(Self::url(
                cfg,
                &format!("/api/conversations/{conv_id}/awaiting"),
            )),
            cfg,
        )
        .send()
        .await?;
        if matches!(
            resp.status(),
            reqwest::StatusCode::NOT_FOUND
                | reqwest::StatusCode::METHOD_NOT_ALLOWED
                | reqwest::StatusCode::NOT_IMPLEMENTED
        ) {
            return Ok(None);
        }
        Ok(Some(resp.error_for_status()?.json().await?))
    }

    pub async fn dispatch_task(
        &self,
        cfg: &DesktopConfig,
        title: &str,
        goal: &str,
    ) -> Result<SubagentTaskItem> {
        let body = serde_json::json!({ "title": title, "goal": goal });
        let resp = Self::apply_auth(
            self.http.post(Self::url(cfg, "/api/tasks")).json(&body),
            cfg,
        )
        .send()
        .await?;
        Ok(resp.error_for_status()?.json().await?)
    }

    pub async fn delete_task(&self, cfg: &DesktopConfig, id: &str) -> Result<()> {
        Self::apply_auth(
            self.http.delete(Self::url(cfg, &format!("/api/tasks/{id}"))),
            cfg,
        )
        .send()
        .await?
        .error_for_status()?;
        Ok(())
    }

    pub async fn get_runtime_settings(&self, cfg: &DesktopConfig) -> Result<RuntimeConfigResp> {
        let resp = Self::apply_auth(self.http.get(Self::url(cfg, "/api/admin/settings")), cfg)
            .send()
            .await?;
        Ok(resp.error_for_status()?.json().await?)
    }

    pub async fn update_runtime_settings(
        &self,
        cfg: &DesktopConfig,
        default_model: &str,
        reasoning_effort: &str,
        engine_mode: &str,
    ) -> Result<RuntimeConfigResp> {
        let body = serde_json::json!({
            "default_model": default_model,
            "reasoning_effort": reasoning_effort,
            "engine_mode": engine_mode
        });
        let resp = Self::apply_auth(
            self.http
                .put(Self::url(cfg, "/api/admin/settings"))
                .json(&body),
            cfg,
        )
        .send()
        .await?;
        Ok(resp.error_for_status()?.json().await?)
    }

    pub async fn get_codex_status(&self, cfg: &DesktopConfig) -> Result<CodexStatusResp> {
        let resp = Self::apply_auth(self.http.get(Self::url(cfg, "/api/codex/status")), cfg)
            .send()
            .await?;
        Ok(resp.error_for_status()?.json().await?)
    }

    pub async fn start_codex_login(&self, cfg: &DesktopConfig) -> Result<CodexStatusResp> {
        let resp = Self::apply_auth(
            self.http.post(Self::url(cfg, "/api/codex/login/start")),
            cfg,
        )
        .send()
        .await?;
        Ok(resp.error_for_status()?.json().await?)
    }

    pub async fn logout_codex(&self, cfg: &DesktopConfig) -> Result<CodexStatusResp> {
        let resp = Self::apply_auth(self.http.post(Self::url(cfg, "/api/codex/logout")), cfg)
            .send()
            .await?;
        Ok(resp.error_for_status()?.json().await?)
    }

    pub async fn trigger_proactive(&self, cfg: &DesktopConfig) -> Result<()> {
        Self::apply_auth(self.http.post(Self::url(cfg, "/api/proactive/trigger")), cfg)
            .send()
            .await?
            .error_for_status()?;
        Ok(())
    }

    pub async fn consolidate_memories(&self, cfg: &DesktopConfig) -> Result<serde_json::Value> {
        let resp = Self::apply_auth(
            self.http.post(Self::url(cfg, "/api/memories/consolidate")),
            cfg,
        )
        .send()
        .await?
        .error_for_status()?;
        Ok(resp.json().await?)
    }

    pub async fn fetch_image_bytes(&self, url: &str) -> Result<Vec<u8>> {
        let resp = self.http.get(url).send().await?.error_for_status()?;
        Ok(resp.bytes().await?.to_vec())
    }

    pub async fn list_active_turns(&self, cfg: &DesktopConfig) -> Result<Vec<ActiveTurnItem>> {
        let resp = Self::apply_auth(self.http.get(Self::url(cfg, "/api/turns/active")), cfg)
            .send()
            .await?;
        Ok(resp.error_for_status()?.json().await?)
    }

    pub async fn cancel_turn(&self, cfg: &DesktopConfig, conv_id: &str) -> Result<()> {
        Self::apply_auth(
            self.http
                .post(Self::url(cfg, &format!("/api/turns/{conv_id}/cancel"))),
            cfg,
        )
        .send()
        .await?
        .error_for_status()?;
        Ok(())
    }

    pub async fn steer_turn(
        &self,
        cfg: &DesktopConfig,
        conv_id: &str,
        message: &str,
        image_base64: Option<String>,
        attachments: &[UploadedFileItem],
    ) -> Result<bool> {
        let mut payload = serde_json::json!({ "message": message });
        if let Some(img) = image_base64 {
            payload["image_base64"] = serde_json::Value::String(img);
        }
        if !attachments.is_empty() {
            payload["attachments"] = serde_json::to_value(attachments).unwrap_or_default();
        }
        let resp = Self::apply_auth(
            self.http
                .post(Self::url(cfg, &format!("/api/turns/{conv_id}/steer")))
                .json(&payload),
            cfg,
        )
        .send()
        .await?
        .error_for_status()?;
        let val: serde_json::Value = resp.json().await.unwrap_or_default();
        Ok(val.get("steered").and_then(|v| v.as_bool()).unwrap_or(false))
    }

    pub async fn upload_file(
        &self,
        cfg: &DesktopConfig,
        local_path: &std::path::Path,
    ) -> Result<UploadedFileItem> {
        let bytes = tokio::fs::read(local_path).await?;
        let fname = local_path
            .file_name()
            .map(|s| s.to_string_lossy().to_string())
            .unwrap_or_else(|| "file.bin".to_string());
        let part = reqwest::multipart::Part::bytes(bytes).file_name(fname);
        let form = reqwest::multipart::Form::new().part("file", part);
        let resp = Self::apply_auth(
            self.http
                .post(Self::url(cfg, "/api/uploads"))
                .multipart(form),
            cfg,
        )
        .send()
        .await?;
        Ok(resp.error_for_status()?.json().await?)
    }

    pub async fn stream_chat(
        &self,
        cfg: &DesktopConfig,
        conversation_id: Option<String>,
        message: String,
        image_base64: Option<String>,
        attachments: Vec<UploadedFileItem>,
        tx: async_channel::Sender<ChatStreamEvent>,
    ) {
        let mut payload = serde_json::json!({
            "conversation_id": conversation_id,
            "message": message,
            "persona": cfg.persona_id,
            "enable_search": cfg.enable_search
        });
        if let Some(img) = image_base64 {
            payload["image_base64"] = serde_json::Value::String(img);
        }
        if !attachments.is_empty() {
            payload["attachments"] = serde_json::to_value(&attachments).unwrap_or_default();
        }

        let resp = match Self::apply_auth(
            self.sse_http
                .post(Self::url(cfg, "/api/chat/stream"))
                .header("Accept", "text/event-stream")
                .json(&payload),
            cfg,
        )
        .send()
        .await
        {
            Ok(r) => r,
            Err(e) => {
                let _ = tx.send(ChatStreamEvent::Error(e.to_string())).await;
                return;
            }
        };

        if !resp.status().is_success() {
            let status = resp.status();
            let text = resp.text().await.unwrap_or_default();
            let _ = tx
                .send(ChatStreamEvent::Error(format!("HTTP {status}: {text}")))
                .await;
            return;
        }

        let mut stream = resp.bytes_stream();
        let mut raw_buf: Vec<u8> = Vec::with_capacity(4096);
        let mut cur_event = String::new();

        while let Some(chunk) = stream.next().await {
            let bytes = match chunk {
                Ok(b) => b,
                Err(e) => {
                    let _ = tx.send(ChatStreamEvent::Error(format!("连接中断: {e}"))).await;
                    return;
                }
            };
            raw_buf.extend_from_slice(&bytes);
            while let Some(pos) = raw_buf.iter().position(|&b| b == b'\n') {
                let mut line_bytes: Vec<u8> = raw_buf.drain(..=pos).collect();
                while matches!(line_bytes.last(), Some(b'\n' | b'\r')) {
                    line_bytes.pop();
                }
                let line = String::from_utf8_lossy(&line_bytes);
                if line.is_empty() {
                    cur_event.clear();
                    continue;
                }
                if let Some(ev) = line.strip_prefix("event:") {
                    cur_event = ev.trim().to_string();
                } else if let Some(raw) = line.strip_prefix("data:") {
                    let raw = raw.trim();
                    if raw.is_empty() {
                        continue;
                    }
                    if let Ok(v) = serde_json::from_str::<serde_json::Value>(raw) {
                        match cur_event.as_str() {
                            "meta" => {
                                if let Some(cid) = v.get("conversation_id").and_then(|x| x.as_str()) {
                                    let mid = v
                                        .get("message_id")
                                        .and_then(|x| x.as_str())
                                        .unwrap_or("")
                                        .to_string();
                                    let _ = tx
                                        .send(ChatStreamEvent::Meta {
                                            conversation_id: cid.to_string(),
                                            message_id: mid,
                                        })
                                        .await;
                                }
                            }
                            "speaker_start" => {
                                let mid = v.get("message_id").and_then(|x| x.as_str()).unwrap_or("").to_string();
                                let sid = v.get("sender_id").and_then(|x| x.as_str()).unwrap_or("").to_string();
                                let sname = v.get("sender_name").and_then(|x| x.as_str()).unwrap_or("").to_string();
                                let sav = v.get("sender_avatar").and_then(|x| x.as_str()).unwrap_or("").to_string();
                                let srole = v.get("sender_role").and_then(|x| x.as_str()).unwrap_or("").to_string();
                                let st = v.get("status").and_then(|x| x.as_str()).unwrap_or("正在思考…").to_string();
                                if !mid.is_empty() {
                                    let _ = tx
                                        .send(ChatStreamEvent::SpeakerStart {
                                            message_id: mid,
                                            sender_id: sid,
                                            sender_name: sname,
                                            sender_avatar: sav,
                                            sender_role: srole,
                                            status: st,
                                        })
                                        .await;
                                }
                            }
                            "speaker_done" => {
                                if let Some(msg) = v
                                    .get("message")
                                    .and_then(|m| serde_json::from_value::<MessageItem>(m.clone()).ok())
                                {
                                    let _ = tx.send(ChatStreamEvent::SpeakerDone(msg)).await;
                                }
                            }
                            "status" => {
                                if let Some(t) = v.get("text").and_then(|x| x.as_str()) {
                                    let mid = v.get("message_id").and_then(|x| x.as_str()).unwrap_or("").to_string();
                                    let _ = tx
                                        .send(ChatStreamEvent::Status {
                                            text: t.to_string(),
                                            message_id: mid,
                                        })
                                        .await;
                                }
                            }
                            "delta" => {
                                if let Some(t) = v.get("text").and_then(|x| x.as_str()) {
                                    let mid = v.get("message_id").and_then(|x| x.as_str()).unwrap_or("").to_string();
                                    let _ = tx
                                        .send(ChatStreamEvent::Delta {
                                            text: t.to_string(),
                                            message_id: mid,
                                        })
                                        .await;
                                }
                            }
                            "image" => {
                                if let Some(u) = v.get("url").and_then(|x| x.as_str()) {
                                    let _ = tx.send(ChatStreamEvent::Image { url: u.to_string() }).await;
                                }
                            }
                            "task_started" => {
                                if let Some(task) = v
                                    .get("task")
                                    .and_then(|t| serde_json::from_value::<SubagentTaskItem>(t.clone()).ok())
                                {
                                    let _ = tx.send(ChatStreamEvent::TaskStarted(task)).await;
                                }
                            }
                            "done" => {
                                let msg = v
                                    .get("message")
                                    .and_then(|m| serde_json::from_value::<MessageItem>(m.clone()).ok());
                                let _ = tx.send(ChatStreamEvent::Done(msg)).await;
                            }
                            "error" => {
                                let m = v
                                    .get("message")
                                    .and_then(|x| x.as_str())
                                    .unwrap_or("流式错误");
                                let _ = tx.send(ChatStreamEvent::Error(m.to_string())).await;
                            }
                            _ => {}
                        }
                    }
                }
            }
        }
    }

    pub async fn subscribe_events(
        &self,
        cfg: &DesktopConfig,
        tx: async_channel::Sender<BgEvent>,
    ) -> bool {
        let Ok(resp) = Self::apply_auth(
            self.sse_http
                .get(Self::url(cfg, "/api/events"))
                .header("Accept", "text/event-stream"),
            cfg,
        )
        .send()
        .await
        else {
            let _ = tx.send(BgEvent::Disconnected).await;
            return false;
        };
        if !resp.status().is_success() {
            let _ = tx.send(BgEvent::Disconnected).await;
            return false;
        }
        let _ = tx.send(BgEvent::Connected).await;
        let mut stream = resp.bytes_stream();
        let mut raw_buf: Vec<u8> = Vec::with_capacity(4096);
        let mut cur_event = String::new();

        while let Some(chunk) = stream.next().await {
            let Ok(bytes) = chunk else { break };
            raw_buf.extend_from_slice(&bytes);
            while let Some(pos) = raw_buf.iter().position(|&b| b == b'\n') {
                let mut line_bytes: Vec<u8> = raw_buf.drain(..=pos).collect();
                while matches!(line_bytes.last(), Some(b'\n' | b'\r')) {
                    line_bytes.pop();
                }
                let line = String::from_utf8_lossy(&line_bytes);
                if line.is_empty() {
                    cur_event.clear();
                    continue;
                }
                if let Some(ev) = line.strip_prefix("event:") {
                    cur_event = ev.trim().to_string();
                } else if let Some(raw) = line.strip_prefix("data:") {
                    let raw = raw.trim();
                    if raw.is_empty() {
                        continue;
                    }
                    if let Ok(v) = serde_json::from_str::<serde_json::Value>(raw) {
                        let task_opt = v
                            .get("task")
                            .and_then(|t| serde_json::from_value::<SubagentTaskItem>(t.clone()).ok());
                        match cur_event.as_str() {
                            "task_created" => {
                                if let Some(t) = task_opt {
                                    let _ = tx.send(BgEvent::TaskCreated(t)).await;
                                }
                            }
                            "task_update" => {
                                if let Some(t) = task_opt {
                                    let _ = tx.send(BgEvent::TaskUpdate(t)).await;
                                }
                            }
                            "task_done" => {
                                if let Some(t) = task_opt {
                                    let msg = v.get("message").and_then(|m| {
                                        serde_json::from_value::<MessageItem>(m.clone()).ok()
                                    });
                                    let _ = tx.send(BgEvent::TaskDone { task: t, message: msg }).await;
                                }
                            }
                            "task_failed" => {
                                if let Some(t) = task_opt {
                                    let _ = tx.send(BgEvent::TaskFailed(t)).await;
                                }
                            }
                            "proactive_message" => {
                                if let Some(n) = v.get("notification") {
                                    let title = n
                                        .get("title")
                                        .and_then(|x| x.as_str())
                                        .unwrap_or("Yuki 主动找你啦")
                                        .to_string();
                                    let body = n
                                        .get("body")
                                        .and_then(|x| x.as_str())
                                        .unwrap_or("")
                                        .to_string();
                                    let cid = n
                                        .get("conversation_id")
                                        .and_then(|x| x.as_str())
                                        .unwrap_or("")
                                        .to_string();
                                    let msg = v.get("message").and_then(|m| {
                                        serde_json::from_value::<MessageItem>(m.clone()).ok()
                                    });
                                    let _ = tx
                                        .send(BgEvent::ProactiveMessage {
                                            title,
                                            body,
                                            conversation_id: cid,
                                            message: msg,
                                        })
                                        .await;
                                }
                            }
                            "bot_updated" => {
                                if let Some(bot) = v.get("bot").and_then(|b| {
                                    serde_json::from_value::<ConversationItem>(b.clone()).ok()
                                }) {
                                    let _ = tx.send(BgEvent::BotUpdated(bot)).await;
                                }
                            }
                            "takeover_start" => {
                                let cid = v
                                    .get("conversation_id")
                                    .and_then(|x| x.as_str())
                                    .unwrap_or("")
                                    .to_string();
                                let mid = v
                                    .get("message_id")
                                    .and_then(|x| x.as_str())
                                    .unwrap_or("")
                                    .to_string();
                                let status = v
                                    .get("status")
                                    .and_then(|x| x.as_str())
                                    .unwrap_or("Yuki 正在整理汇报…")
                                    .to_string();
                                let sender_id = v.get("sender_id").and_then(|x| x.as_str()).unwrap_or("").to_string();
                                let sender_name = v.get("sender_name").and_then(|x| x.as_str()).unwrap_or("").to_string();
                                let sender_avatar = v.get("sender_avatar").and_then(|x| x.as_str()).unwrap_or("").to_string();
                                let sender_role = v.get("sender_role").and_then(|x| x.as_str()).unwrap_or("").to_string();
                                if !cid.is_empty() && !mid.is_empty() {
                                    let _ = tx
                                        .send(BgEvent::TakeoverStart {
                                            conversation_id: cid,
                                            message_id: mid,
                                            status,
                                            sender_id,
                                            sender_name,
                                            sender_avatar,
                                            sender_role,
                                        })
                                        .await;
                                }
                            }
                            "takeover_delta" => {
                                let cid = v
                                    .get("conversation_id")
                                    .and_then(|x| x.as_str())
                                    .unwrap_or("")
                                    .to_string();
                                let mid = v
                                    .get("message_id")
                                    .and_then(|x| x.as_str())
                                    .unwrap_or("")
                                    .to_string();
                                let delta = v
                                    .get("delta")
                                    .and_then(|x| x.as_str())
                                    .unwrap_or("")
                                    .to_string();
                                if !cid.is_empty() && !mid.is_empty() && !delta.is_empty() {
                                    let _ = tx
                                        .send(BgEvent::TakeoverDelta {
                                            conversation_id: cid,
                                            message_id: mid,
                                            delta,
                                        })
                                        .await;
                                }
                            }
                            "turn_done" => {
                                let cid = v
                                    .get("conversation_id")
                                    .and_then(|x| x.as_str())
                                    .unwrap_or("")
                                    .to_string();
                                let mid = v
                                    .get("message_id")
                                    .and_then(|x| x.as_str())
                                    .unwrap_or("")
                                    .to_string();
                                let msg = v.get("message").and_then(|m| {
                                    serde_json::from_value::<MessageItem>(m.clone()).ok()
                                });
                                if !cid.is_empty() {
                                    let _ = tx
                                        .send(BgEvent::TurnDone {
                                            conversation_id: cid,
                                            message_id: mid,
                                            message: msg,
                                        })
                                        .await;
                                }
                            }
                            "queue_updated" | "thread_created" | "thread_updated" | "awaiting_updated" => {
                                let cid = v
                                    .get("conversation_id")
                                    .or_else(|| v.get("parent_conv_id"))
                                    .and_then(|x| x.as_str())
                                    .unwrap_or("")
                                    .to_string();
                                let _ = tx.send(BgEvent::CollabSync { conversation_id: cid }).await;
                            }
                            _ => {}
                        }
                    }
                }
            }
        }
        let _ = tx.send(BgEvent::Disconnected).await;
        true
    }
}
