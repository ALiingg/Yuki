import json
import math
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

from app.config import settings

_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_TOK_RE = re.compile(r"[a-z0-9][a-z0-9_.\-/:]*")


def _extract_search_tokens(text: str) -> list[str]:
    """Extract mixed English/identifier tokens + CJK bigrams for accurate Chinese/English recall."""
    low = (text or "").lower()
    seen: set[str] = set()
    out: list[str] = []

    def _add(tok: str) -> None:
        if tok and tok not in seen:
            seen.add(tok)
            out.append(tok)

    for m in _ASCII_TOK_RE.finditer(low):
        w = m.group(0).strip("._-/:")
        if len(w) >= 2:
            _add(w)
            # Also split dotted/slashed/hyphenated keys (e.g. senmaas.oss_archive -> senmaas, oss, archive)
            for sub in re.split(r"[._\-/:]+", w):
                if len(sub) >= 2:
                    _add(sub)

    for m in _CJK_RUN_RE.finditer(low):
        run = m.group(0)
        n = len(run)
        if n == 1:
            continue
        if n <= 4:
            _add(run)
        for i in range(n - 1):
            _add(run[i : i + 2])
    return out


def _build_fts_text(
    title: str, content: str, tags: list[str], memory_key: str = "", category: str = ""
) -> str:
    combined = f"{title} {memory_key} {category} {' '.join(tags)} {content}"
    toks = _extract_search_tokens(combined)
    return " ".join(toks)


def _normalize_memory_key(key: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_.\-\u4e00-\u9fff]+", "_", (key or "").strip().lower())
    return s.strip("_.")[:96]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso_ts(raw: str | None) -> datetime | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _is_earlier_observed_at(candidate: str | None, existing: str | None) -> bool:
    """Return True if candidate timestamp is strictly earlier than existing timestamp."""
    c_str = (candidate or "").strip()
    e_str = (existing or "").strip()
    if not c_str or not e_str:
        return False
    c_dt = _parse_iso_ts(c_str)
    e_dt = _parse_iso_ts(e_str)
    if c_dt is not None and e_dt is not None:
        return c_dt < e_dt
    return c_str < e_str


def _normalize_visibility(value: str | None, default: str = "private") -> str:
    v = (value or "").strip().lower()
    return v or default


def _normalize_sensitivity(value: str | None, default: str = "normal") -> str:
    v = (value or "").strip().lower()
    if v in ("normal", "restricted", "sensitive"):
        return v
    return default


def _ensure_parent_dir(db_path: str) -> None:
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)


class Database:
    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = db_path or settings.database_path
        _ensure_parent_dir(self.db_path)
        self.init_schema()

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def _immediate_tx(self):
        """Acquire a RESERVED write lock upfront (BEGIN IMMEDIATE) to avoid SQLITE_BUSY upgrades under concurrency."""
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("BEGIN IMMEDIATE;")
        try:
            yield conn
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    persona TEXT NOT NULL DEFAULT 'grok',
                    kind TEXT NOT NULL DEFAULT 'worker',
                    avatar TEXT NOT NULL DEFAULT '🤖',
                    role_desc TEXT NOT NULL DEFAULT '',
                    bot_status TEXT NOT NULL DEFAULT 'idle',
                    session_id TEXT NOT NULL DEFAULT '',
                    project_id TEXT NOT NULL DEFAULT 'general',
                    model_override TEXT NOT NULL DEFAULT '',
                    codex_thread_id TEXT NOT NULL DEFAULT '',
                    member_ids TEXT NOT NULL DEFAULT '[]',
                    group_mode TEXT NOT NULL DEFAULT 'smart',
                    visibility TEXT NOT NULL DEFAULT 'private',
                    channel TEXT NOT NULL DEFAULT 'app',
                    parent_conv_id TEXT NOT NULL DEFAULT '',
                    thread_kind TEXT NOT NULL DEFAULT 'main',
                    started_by_bot TEXT NOT NULL DEFAULT '',
                    archived INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    image_url TEXT,
                    tool_events TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_messages_conv_created
                    ON messages(conversation_id, created_at);

                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    memory_key TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT 'global',
                    author_bot TEXT NOT NULL DEFAULT 'Yuki',
                    title TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT 'fact',
                    content TEXT NOT NULL,
                    tags TEXT NOT NULL DEFAULT '[]',
                    importance INTEGER NOT NULL DEFAULT 3,
                    pinned INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL DEFAULT 'manual',
                    access_count INTEGER NOT NULL DEFAULT 0,
                    last_accessed_at TEXT NOT NULL DEFAULT '',
                    visibility TEXT NOT NULL DEFAULT 'private',
                    sensitivity TEXT NOT NULL DEFAULT 'normal',
                    source_conv_id TEXT NOT NULL DEFAULT '',
                    version INTEGER NOT NULL DEFAULT 1,
                    observed_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS team_events (
                    id TEXT PRIMARY KEY,
                    bot_name TEXT NOT NULL DEFAULT 'Yuki',
                    session_id TEXT NOT NULL DEFAULT '',
                    conversation_id TEXT NOT NULL DEFAULT '',
                    project_id TEXT NOT NULL DEFAULT 'general',
                    kind TEXT NOT NULL DEFAULT 'chat',
                    summary TEXT NOT NULL,
                    visibility TEXT NOT NULL DEFAULT 'private',
                    sensitivity TEXT NOT NULL DEFAULT 'normal',
                    source_conv_id TEXT NOT NULL DEFAULT '',
                    observed_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_team_events_created
                    ON team_events(created_at DESC);

                CREATE TABLE IF NOT EXISTS reminders (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    trigger_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS subagent_tasks (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL,
                    session_id TEXT NOT NULL DEFAULT '',
                    project_id TEXT NOT NULL DEFAULT 'general',
                    title TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'running',
                    progress_text TEXT NOT NULL DEFAULT '已启动子智能体…',
                    result TEXT NOT NULL DEFAULT '',
                    image_url TEXT,
                    steps_json TEXT NOT NULL DEFAULT '[]',
                    acceptance_criteria TEXT NOT NULL DEFAULT '',
                    depends_on_json TEXT NOT NULL DEFAULT '[]',
                    rework_count INTEGER NOT NULL DEFAULT 0,
                    outcome TEXT NOT NULL DEFAULT 'unknown',
                    verification_status TEXT NOT NULL DEFAULT 'unverified',
                    verification_reason TEXT NOT NULL DEFAULT '',
                    delivery_status TEXT NOT NULL DEFAULT 'pending',
                    delivery_error TEXT NOT NULL DEFAULT '',
                    failure_reason TEXT NOT NULL DEFAULT '',
                    report_path TEXT NOT NULL DEFAULT '',
                    task_version INTEGER NOT NULL DEFAULT 1,
                    instruction_version INTEGER NOT NULL DEFAULT 1,
                    visibility TEXT NOT NULL DEFAULT 'private',
                    sensitivity TEXT NOT NULL DEFAULT 'normal',
                    source_conv_id TEXT NOT NULL DEFAULT '',
                    thread_conv_id TEXT NOT NULL DEFAULT '',
                    auth_quota_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS project_blackboards (
                    project_id TEXT PRIMARY KEY,
                    content TEXT NOT NULL DEFAULT '',
                    updated_by TEXT NOT NULL DEFAULT '',
                    visibility TEXT NOT NULL DEFAULT 'team',
                    version INTEGER NOT NULL DEFAULT 1,
                    observed_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS subagent_sessions (
                    id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL DEFAULT 'general',
                    name TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'idle',
                    context_summary TEXT NOT NULL DEFAULT '',
                    history_json TEXT NOT NULL DEFAULT '[]',
                    last_task_id TEXT NOT NULL DEFAULT '',
                    turn_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS runtime_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS schedules (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'cron',
                    expr TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    use_search INTEGER NOT NULL DEFAULT 0,
                    last_run_at TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS notifications (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'heartbeat',
                    is_read INTEGER NOT NULL DEFAULT 0,
                    visibility TEXT NOT NULL DEFAULT 'private',
                    sensitivity TEXT NOT NULL DEFAULT 'normal',
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_notifications_created
                    ON notifications(created_at DESC);

                CREATE TABLE IF NOT EXISTS mcp_servers (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    url TEXT NOT NULL,
                    auth_header TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    tools_cache TEXT NOT NULL DEFAULT '[]',
                    last_sync_at TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS group_member_threads (
                    group_id TEXT NOT NULL,
                    bot_id TEXT NOT NULL,
                    codex_thread_id TEXT NOT NULL DEFAULT '',
                    last_seen_msg_id TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (group_id, bot_id)
                );

                CREATE TABLE IF NOT EXISTS action_receipts (
                    id TEXT PRIMARY KEY,
                    action_key TEXT UNIQUE NOT NULL,
                    task_id TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    conversation_id TEXT NOT NULL DEFAULT '',
                    actor TEXT NOT NULL DEFAULT '',
                    tool_name TEXT NOT NULL,
                    risk_level TEXT NOT NULL DEFAULT 'normal',
                    args_hash TEXT NOT NULL DEFAULT '',
                    instruction_version INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL,
                    result_summary TEXT NOT NULL DEFAULT '',
                    external_receipt TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_action_receipts_task
                    ON action_receipts(task_id, created_at);

                CREATE TABLE IF NOT EXISTS action_grants (
                    id TEXT PRIMARY KEY,
                    grant_key TEXT UNIQUE NOT NULL,
                    task_id TEXT NOT NULL DEFAULT '',
                    scope_type TEXT NOT NULL DEFAULT 'task',
                    scope_id TEXT NOT NULL DEFAULT '',
                    tool_pattern TEXT NOT NULL,
                    max_calls INTEGER NOT NULL DEFAULT 1,
                    used_calls INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'active',
                    expires_at TEXT NOT NULL DEFAULT '',
                    granted_by TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_action_grants_task
                    ON action_grants(task_id, status);

                CREATE TABLE IF NOT EXISTS task_instructions (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    session_id TEXT NOT NULL DEFAULT '',
                    version INTEGER NOT NULL,
                    sender TEXT NOT NULL DEFAULT 'user',
                    content TEXT NOT NULL,
                    intent TEXT NOT NULL DEFAULT 'update',
                    status TEXT NOT NULL DEFAULT 'received',
                    created_at TEXT NOT NULL,
                    adopted_at TEXT NOT NULL DEFAULT '',
                    applied_at TEXT NOT NULL DEFAULT ''
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_task_instructions_task_version
                    ON task_instructions(task_id, version);

                CREATE TABLE IF NOT EXISTS message_queue (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL,
                    thread_id TEXT NOT NULL DEFAULT '',
                    sender TEXT NOT NULL DEFAULT 'user',
                    content TEXT NOT NULL,
                    attachments_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'queued',
                    position INTEGER NOT NULL DEFAULT 0,
                    edit_token TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_message_queue_conv_status_pos
                    ON message_queue(conversation_id, thread_id, status, position);

                CREATE TABLE IF NOT EXISTS pc_jobs (
                    job_id TEXT PRIMARY KEY,
                    device_id TEXT NOT NULL DEFAULT '',
                    conn_id TEXT NOT NULL DEFAULT '',
                    task_id TEXT NOT NULL DEFAULT '',
                    action TEXT NOT NULL,
                    args_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'running',
                    result_json TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_pc_jobs_status_task
                    ON pc_jobs(status, task_id);

                CREATE INDEX IF NOT EXISTS idx_pc_jobs_conn
                    ON pc_jobs(conn_id, status);
                """
            )
            self._seed_default_schedules(conn)
            # Safe idempotent migrations for existing SQLite databases
            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(memories)").fetchall()
            }
            migrations = [
                ("memory_key", "ALTER TABLE memories ADD COLUMN memory_key TEXT NOT NULL DEFAULT ''"),
                ("scope", "ALTER TABLE memories ADD COLUMN scope TEXT NOT NULL DEFAULT 'global'"),
                ("author_bot", "ALTER TABLE memories ADD COLUMN author_bot TEXT NOT NULL DEFAULT 'Yuki'"),
                ("title", "ALTER TABLE memories ADD COLUMN title TEXT NOT NULL DEFAULT ''"),
                ("tags", "ALTER TABLE memories ADD COLUMN tags TEXT NOT NULL DEFAULT '[]'"),
                ("importance", "ALTER TABLE memories ADD COLUMN importance INTEGER NOT NULL DEFAULT 3"),
                ("pinned", "ALTER TABLE memories ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0"),
                ("source", "ALTER TABLE memories ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'"),
                ("access_count", "ALTER TABLE memories ADD COLUMN access_count INTEGER NOT NULL DEFAULT 0"),
                ("last_accessed_at", "ALTER TABLE memories ADD COLUMN last_accessed_at TEXT NOT NULL DEFAULT ''"),
                ("visibility", "ALTER TABLE memories ADD COLUMN visibility TEXT NOT NULL DEFAULT 'private'"),
                ("sensitivity", "ALTER TABLE memories ADD COLUMN sensitivity TEXT NOT NULL DEFAULT 'normal'"),
                ("source_conv_id", "ALTER TABLE memories ADD COLUMN source_conv_id TEXT NOT NULL DEFAULT ''"),
                ("version", "ALTER TABLE memories ADD COLUMN version INTEGER NOT NULL DEFAULT 1"),
                ("observed_at", "ALTER TABLE memories ADD COLUMN observed_at TEXT NOT NULL DEFAULT ''"),
            ]
            for col_name, ddl in migrations:
                if col_name not in existing_cols:
                    conn.execute(ddl)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_key_scope ON memories(memory_key, scope)"
            )
            # SQLite FTS5 virtual table for fast CJK-bigram + English BM25 memory recall
            try:
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                        memory_id UNINDEXED,
                        search_text
                    );
                    """
                )
                mem_cnt = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
                fts_cnt = conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0]
                if mem_cnt != fts_cnt:
                    conn.execute("DELETE FROM memories_fts")
                    for mr in conn.execute("SELECT * FROM memories").fetchall():
                        dm = self._deserialize_memory(mr)
                        conn.execute(
                            "INSERT INTO memories_fts (memory_id, search_text) VALUES (?, ?)",
                            (
                                dm["id"],
                                _build_fts_text(
                                    dm["title"],
                                    dm["content"],
                                    dm["tags"],
                                    dm.get("memory_key", ""),
                                    dm.get("category", ""),
                                ),
                            ),
                        )
            except Exception:
                # Graceful fallback if FTS5 extension is unavailable in a minimal SQLite build
                pass

            task_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(subagent_tasks)").fetchall()
            }
            task_migrations = [
                ("session_id", "ALTER TABLE subagent_tasks ADD COLUMN session_id TEXT NOT NULL DEFAULT ''"),
                ("project_id", "ALTER TABLE subagent_tasks ADD COLUMN project_id TEXT NOT NULL DEFAULT 'general'"),
                ("steps_json", "ALTER TABLE subagent_tasks ADD COLUMN steps_json TEXT NOT NULL DEFAULT '[]'"),
                ("acceptance_criteria", "ALTER TABLE subagent_tasks ADD COLUMN acceptance_criteria TEXT NOT NULL DEFAULT ''"),
                ("depends_on_json", "ALTER TABLE subagent_tasks ADD COLUMN depends_on_json TEXT NOT NULL DEFAULT '[]'"),
                ("rework_count", "ALTER TABLE subagent_tasks ADD COLUMN rework_count INTEGER NOT NULL DEFAULT 0"),
                ("outcome", "ALTER TABLE subagent_tasks ADD COLUMN outcome TEXT NOT NULL DEFAULT 'unknown'"),
                ("verification_status", "ALTER TABLE subagent_tasks ADD COLUMN verification_status TEXT NOT NULL DEFAULT 'unverified'"),
                ("verification_reason", "ALTER TABLE subagent_tasks ADD COLUMN verification_reason TEXT NOT NULL DEFAULT ''"),
                ("delivery_status", "ALTER TABLE subagent_tasks ADD COLUMN delivery_status TEXT NOT NULL DEFAULT 'pending'"),
                ("delivery_error", "ALTER TABLE subagent_tasks ADD COLUMN delivery_error TEXT NOT NULL DEFAULT ''"),
                ("failure_reason", "ALTER TABLE subagent_tasks ADD COLUMN failure_reason TEXT NOT NULL DEFAULT ''"),
                ("report_path", "ALTER TABLE subagent_tasks ADD COLUMN report_path TEXT NOT NULL DEFAULT ''"),
                ("task_version", "ALTER TABLE subagent_tasks ADD COLUMN task_version INTEGER NOT NULL DEFAULT 1"),
                ("instruction_version", "ALTER TABLE subagent_tasks ADD COLUMN instruction_version INTEGER NOT NULL DEFAULT 1"),
                ("visibility", "ALTER TABLE subagent_tasks ADD COLUMN visibility TEXT NOT NULL DEFAULT 'private'"),
                ("sensitivity", "ALTER TABLE subagent_tasks ADD COLUMN sensitivity TEXT NOT NULL DEFAULT 'normal'"),
                ("source_conv_id", "ALTER TABLE subagent_tasks ADD COLUMN source_conv_id TEXT NOT NULL DEFAULT ''"),
                ("thread_conv_id", "ALTER TABLE subagent_tasks ADD COLUMN thread_conv_id TEXT NOT NULL DEFAULT ''"),
                ("auth_quota_json", "ALTER TABLE subagent_tasks ADD COLUMN auth_quota_json TEXT NOT NULL DEFAULT '{}'"),
            ]
            for col_name, ddl in task_migrations:
                if col_name not in task_cols:
                    conn.execute(ddl)

            conv_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(conversations)").fetchall()
            }
            conv_migrations = [
                ("kind", "ALTER TABLE conversations ADD COLUMN kind TEXT NOT NULL DEFAULT 'worker'"),
                ("avatar", "ALTER TABLE conversations ADD COLUMN avatar TEXT NOT NULL DEFAULT '🤖'"),
                ("role_desc", "ALTER TABLE conversations ADD COLUMN role_desc TEXT NOT NULL DEFAULT ''"),
                ("bot_status", "ALTER TABLE conversations ADD COLUMN bot_status TEXT NOT NULL DEFAULT 'idle'"),
                ("session_id", "ALTER TABLE conversations ADD COLUMN session_id TEXT NOT NULL DEFAULT ''"),
                ("project_id", "ALTER TABLE conversations ADD COLUMN project_id TEXT NOT NULL DEFAULT 'general'"),
                ("model_override", "ALTER TABLE conversations ADD COLUMN model_override TEXT NOT NULL DEFAULT ''"),
                ("codex_thread_id", "ALTER TABLE conversations ADD COLUMN codex_thread_id TEXT NOT NULL DEFAULT ''"),
                ("member_ids", "ALTER TABLE conversations ADD COLUMN member_ids TEXT NOT NULL DEFAULT '[]'"),
                ("group_mode", "ALTER TABLE conversations ADD COLUMN group_mode TEXT NOT NULL DEFAULT 'smart'"),
                ("visibility", "ALTER TABLE conversations ADD COLUMN visibility TEXT NOT NULL DEFAULT 'private'"),
                ("channel", "ALTER TABLE conversations ADD COLUMN channel TEXT NOT NULL DEFAULT 'app'"),
                ("parent_conv_id", "ALTER TABLE conversations ADD COLUMN parent_conv_id TEXT NOT NULL DEFAULT ''"),
                ("thread_kind", "ALTER TABLE conversations ADD COLUMN thread_kind TEXT NOT NULL DEFAULT 'main'"),
                ("started_by_bot", "ALTER TABLE conversations ADD COLUMN started_by_bot TEXT NOT NULL DEFAULT ''"),
                ("archived", "ALTER TABLE conversations ADD COLUMN archived INTEGER NOT NULL DEFAULT 0"),
            ]
            for col_name, ddl in conv_migrations:
                if col_name not in conv_cols:
                    conn.execute(ddl)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_conversations_parent_thread ON conversations(parent_conv_id, thread_kind, archived)"
            )

            ev_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(team_events)").fetchall()
            }
            ev_migrations = [
                ("visibility", "ALTER TABLE team_events ADD COLUMN visibility TEXT NOT NULL DEFAULT 'private'"),
                ("sensitivity", "ALTER TABLE team_events ADD COLUMN sensitivity TEXT NOT NULL DEFAULT 'normal'"),
                ("source_conv_id", "ALTER TABLE team_events ADD COLUMN source_conv_id TEXT NOT NULL DEFAULT ''"),
                ("observed_at", "ALTER TABLE team_events ADD COLUMN observed_at TEXT NOT NULL DEFAULT ''"),
            ]
            for col_name, ddl in ev_migrations:
                if col_name not in ev_cols:
                    conn.execute(ddl)

            bb_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(project_blackboards)").fetchall()
            }
            bb_migrations = [
                ("visibility", "ALTER TABLE project_blackboards ADD COLUMN visibility TEXT NOT NULL DEFAULT 'team'"),
                ("version", "ALTER TABLE project_blackboards ADD COLUMN version INTEGER NOT NULL DEFAULT 1"),
                ("observed_at", "ALTER TABLE project_blackboards ADD COLUMN observed_at TEXT NOT NULL DEFAULT ''"),
            ]
            for col_name, ddl in bb_migrations:
                if col_name not in bb_cols:
                    conn.execute(ddl)

            notif_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(notifications)").fetchall()
            }
            notif_migrations = [
                ("visibility", "ALTER TABLE notifications ADD COLUMN visibility TEXT NOT NULL DEFAULT 'private'"),
                ("sensitivity", "ALTER TABLE notifications ADD COLUMN sensitivity TEXT NOT NULL DEFAULT 'normal'"),
            ]
            for col_name, ddl in notif_migrations:
                if col_name not in notif_cols:
                    conn.execute(ddl)

            msg_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(messages)").fetchall()
            }
            msg_migrations = [
                ("sender_id", "ALTER TABLE messages ADD COLUMN sender_id TEXT NOT NULL DEFAULT ''"),
                ("sender_name", "ALTER TABLE messages ADD COLUMN sender_name TEXT NOT NULL DEFAULT ''"),
                ("sender_avatar", "ALTER TABLE messages ADD COLUMN sender_avatar TEXT NOT NULL DEFAULT ''"),
                ("sender_role", "ALTER TABLE messages ADD COLUMN sender_role TEXT NOT NULL DEFAULT ''"),
            ]
            for col_name, ddl in msg_migrations:
                if col_name not in msg_cols:
                    conn.execute(ddl)

            sess_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(subagent_sessions)").fetchall()
            }
            if "codex_thread_id" not in sess_cols:
                conn.execute("ALTER TABLE subagent_sessions ADD COLUMN codex_thread_id TEXT NOT NULL DEFAULT ''")

            # Ensure pinned Master Bot "Yuki" always exists
            master = conn.execute(
                "SELECT id FROM conversations WHERE kind = 'master' LIMIT 1"
            ).fetchone()
            if not master:
                now = _utc_now()
                conn.execute(
                    """
                    INSERT OR IGNORE INTO conversations
                    (id, title, persona, kind, avatar, role_desc, bot_status, session_id, project_id, model_override, created_at, updated_at)
                    VALUES ('yuki-master', 'Yuki', 'grok', 'master', '❄', '主脑 · 总控与陪伴', 'idle', '', 'master', '', ?, ?)
                    """,
                    (now, now),
                )

    # --- Runtime Settings (Persisted Admin Console Overrides) ---

    def get_runtime_settings(self) -> dict[str, str]:
        with self.connect() as conn:
            rows = conn.execute("SELECT key, value FROM runtime_settings").fetchall()
            return {r["key"]: r["value"] for r in rows}

    def set_runtime_settings(self, updates: dict[str, str]) -> dict[str, str]:
        now = _utc_now()
        with self.connect() as conn:
            for k, v in updates.items():
                conn.execute(
                    """
                    INSERT INTO runtime_settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                    """,
                    (k, str(v), now),
                )
        return self.get_runtime_settings()

    def effective_config(self) -> dict[str, str]:
        ov = self.get_runtime_settings()
        return {
            "default_model": ov.get("default_model") or settings.default_model,
            "engine_mode": (ov.get("engine_mode") or "codex").strip().lower(),
            "codex_model": ov.get("codex_model") or "",
            "subagent_model": ov.get("subagent_model") or settings.subagent_model,
            "subagent_reasoning_effort": ov.get(
                "subagent_reasoning_effort", settings.subagent_reasoning_effort
            ),
            "vision_model": ov.get("vision_model") or settings.vision_model or ov.get("default_model") or settings.default_model,
            "image_model": ov.get("image_model") or settings.image_model,
            "reasoning_effort": ov.get("reasoning_effort", settings.reasoning_effort),
            "searxng_url": ov.get("searxng_url") if "searxng_url" in ov else settings.searxng_url,
            "ntfy_url": ov.get("ntfy_url") if "ntfy_url" in ov else settings.ntfy_url,
            "ntfy_topic": ov.get("ntfy_topic") if "ntfy_topic" in ov else settings.ntfy_topic,
            "timezone": ov.get("timezone") or settings.timezone,
            "proactive_enabled": ov.get("proactive_enabled", "true"),
            "proactive_base_minutes": ov.get("proactive_base_minutes", "30"),
            "proactive_jitter_minutes": ov.get("proactive_jitter_minutes", "12"),
            "proactive_quiet_start": ov.get("proactive_quiet_start", "23:30"),
            "proactive_quiet_end": ov.get("proactive_quiet_end", "08:00"),
            "auto_memory_enabled": ov.get("auto_memory_enabled", "true"),
        }

    def _seed_default_schedules(self, conn: sqlite3.Connection) -> None:
        count = conn.execute("SELECT COUNT(*) FROM schedules").fetchone()[0]
        if count > 0:
            return
        now = _utc_now()
        defaults = [
            (
                "sched-morning-toronto",
                "早安多伦多 · 暖心气象",
                "cron",
                "30 8 * * *",
                "请查一下多伦多今天的实时天气与体感温度，用 Yuki 温柔治愈雪女的口吻说早安，顺便贴心提醒穿衣或带伞，简短暖心 2~4 句。",
                1,
                1,
            ),
            (
                "sched-noon-checkin",
                "午间小憩 · 提醒吃饭",
                "cron",
                "30 12 * * *",
                "现在是多伦多中午，用 Yuki 温柔带点小俏皮的语气关心用户中午吃什么、别一直盯着屏幕，结合最近聊过的话题自然发 2~3 句。",
                1,
                0,
            ),
            (
                "sched-evening-breeze",
                "傍晚收工 · 暖灯相伴",
                "cron",
                "0 18 * * *",
                "现在是多伦多傍晚，用 Yuki 温柔治愈的语气问候辛苦了一天，提醒放松和晚间保暖，简短亲切 2~3 句。",
                1,
                0,
            ),
            (
                "sched-goodnight",
                "睡前晚安 · 温柔陪伴",
                "cron",
                "45 22 * * *",
                "现在是多伦多晚上快十一点啦，用 Yuki 轻柔治愈的语气陪用户说声晚安、提醒早点休息别熬夜，2~3 句即可。",
                1,
                0,
            ),
        ]
        for sid, name, kind, expr, prompt, enabled, use_search in defaults:
            conn.execute(
                """
                INSERT OR IGNORE INTO schedules (id, name, kind, expr, prompt, enabled, use_search, last_run_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (sid, name, kind, expr, prompt, enabled, use_search, now),
            )

    # --- Recurring Schedules ---

    def list_schedules(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM schedules ORDER BY created_at ASC"
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["enabled"] = bool(d["enabled"])
                d["use_search"] = bool(d["use_search"])
                out.append(d)
            return out

    def get_schedule(self, sched_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM schedules WHERE id = ?", (sched_id,)).fetchone()
            if not row:
                return None
            d = dict(row)
            d["enabled"] = bool(d["enabled"])
            d["use_search"] = bool(d["use_search"])
            return d

    def create_schedule(
        self,
        name: str,
        expr: str,
        prompt: str,
        kind: str = "cron",
        enabled: bool = True,
        use_search: bool = False,
    ) -> dict[str, Any]:
        sid = uuid.uuid4().hex
        now = _utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO schedules (id, name, kind, expr, prompt, enabled, use_search, last_run_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    sid,
                    name.strip(),
                    kind.strip() or "cron",
                    expr.strip(),
                    prompt.strip(),
                    1 if enabled else 0,
                    1 if use_search else 0,
                    now,
                ),
            )
        return self.get_schedule(sid)  # type: ignore[return-value]

    def update_schedule(
        self,
        sched_id: str,
        name: str | None = None,
        kind: str | None = None,
        expr: str | None = None,
        prompt: str | None = None,
        enabled: bool | None = None,
        use_search: bool | None = None,
        last_run_at: str | None = None,
    ) -> dict[str, Any] | None:
        cur = self.get_schedule(sched_id)
        if not cur:
            return None
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE schedules
                SET name = ?, kind = ?, expr = ?, prompt = ?, enabled = ?, use_search = ?, last_run_at = ?
                WHERE id = ?
                """,
                (
                    name.strip() if name is not None else cur["name"],
                    kind.strip() if kind is not None else cur["kind"],
                    expr.strip() if expr is not None else cur["expr"],
                    prompt.strip() if prompt is not None else cur["prompt"],
                    1 if (enabled if enabled is not None else cur["enabled"]) else 0,
                    1 if (use_search if use_search is not None else cur["use_search"]) else 0,
                    last_run_at if last_run_at is not None else cur["last_run_at"],
                    sched_id,
                ),
            )
        return self.get_schedule(sched_id)

    def delete_schedule(self, sched_id: str) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM schedules WHERE id = ?", (sched_id,))
            return cur.rowcount > 0

    # --- Proactive Notifications ---

    def add_notification(
        self,
        title: str,
        body: str,
        kind: str = "heartbeat",
        conversation_id: str = "",
        visibility: str = "private",
        sensitivity: str = "normal",
    ) -> dict[str, Any]:
        nid = uuid.uuid4().hex
        now = _utc_now()
        vis = _normalize_visibility(visibility, "private")
        sens = _normalize_sensitivity(sensitivity, "normal")
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO notifications (id, conversation_id, title, body, kind, is_read, visibility, sensitivity, created_at)
                VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)
                """,
                (nid, conversation_id, title.strip(), body.strip(), kind, vis, sens, now),
            )
        return {
            "id": nid,
            "conversation_id": conversation_id,
            "title": title.strip(),
            "body": body.strip(),
            "kind": kind,
            "is_read": False,
            "visibility": vis,
            "sensitivity": sens,
            "created_at": now,
        }

    def list_notifications(
        self, unread_only: bool = False, limit: int = 30, since: str | None = None
    ) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if since and since.strip():
                rows = conn.execute(
                    "SELECT * FROM notifications WHERE created_at > ? ORDER BY created_at ASC LIMIT ?",
                    (since.strip(), limit),
                ).fetchall()
            elif unread_only:
                rows = conn.execute(
                    "SELECT * FROM notifications WHERE is_read = 0 ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM notifications ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["is_read"] = bool(d["is_read"])
                out.append(d)
            return out

    def mark_notifications_read(self, ids: list[str] | None = None) -> int:
        with self.connect() as conn:
            if ids:
                placeholders = ",".join("?" for _ in ids)
                cur = conn.execute(
                    f"UPDATE notifications SET is_read = 1 WHERE id IN ({placeholders})",
                    ids,
                )
            else:
                cur = conn.execute("UPDATE notifications SET is_read = 1 WHERE is_read = 0")
            return cur.rowcount

    # --- Conversations / Bot Roster ---

    @staticmethod
    def _deserialize_conversation(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        raw_members = d.get("member_ids")
        if isinstance(raw_members, str):
            try:
                parsed = json.loads(raw_members)
                d["member_ids"] = [str(x) for x in parsed if x] if isinstance(parsed, list) else []
            except Exception:
                d["member_ids"] = []
        elif isinstance(raw_members, list):
            d["member_ids"] = [str(x) for x in raw_members if x]
        else:
            d["member_ids"] = []
        d["group_mode"] = str(d.get("group_mode") or "smart")
        d["visibility"] = str(d.get("visibility") or "private")
        d["channel"] = str(d.get("channel") or "app")
        d["parent_conv_id"] = str(d.get("parent_conv_id") or "")
        d["thread_kind"] = str(d.get("thread_kind") or "main")
        d["started_by_bot"] = str(d.get("started_by_bot") or "")
        d["archived"] = bool(d.get("archived", 0))
        return d

    def list_conversations(
        self,
        limit: int = 50,
        include_side_threads: bool = False,
        include_archived: bool = False,
    ) -> list[dict[str, Any]]:
        conditions: list[str] = []
        if not include_side_threads:
            conditions.append("COALESCE(c.thread_kind, 'main') NOT IN ('side_thread', 'teammate_thread')")
        if not include_archived:
            conditions.append("COALESCE(c.archived, 0) = 0")
        where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT c.id, c.title, c.persona, c.kind, c.avatar, c.role_desc,
                       c.bot_status, c.session_id, c.project_id, c.model_override,
                       c.member_ids, c.group_mode,
                       c.visibility, c.channel, c.parent_conv_id, c.thread_kind,
                       c.started_by_bot, c.archived,
                       c.created_at, c.updated_at,
                       (SELECT m.content FROM messages m
                        WHERE m.conversation_id = c.id
                        ORDER BY m.created_at DESC LIMIT 1) AS last_message
                FROM conversations c
                {where_sql}
                ORDER BY CASE WHEN c.kind = 'master' THEN 0
                              WHEN c.kind = 'group' THEN 1
                              ELSE 2 END,
                         CASE WHEN c.bot_status = 'running' THEN 0 ELSE 1 END,
                         c.updated_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [self._deserialize_conversation(r) for r in rows]

    def get_master_bot(self) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM conversations WHERE kind = 'master' LIMIT 1"
            ).fetchone()
            if row:
                return self._deserialize_conversation(row)
        return self.create_conversation(
            title="Yuki",
            persona="grok",
            conv_id="yuki-master",
            kind="master",
            avatar="❄",
            role_desc="主脑 · 总控与陪伴",
            project_id="master",
        )

    def get_bot_by_session(self, session_id: str) -> dict[str, Any] | None:
        if not session_id:
            return None
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM conversations WHERE session_id = ? LIMIT 1",
                (session_id.strip(),),
            ).fetchone()
            return self._deserialize_conversation(row) if row else None

    def get_conversation(self, conv_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM conversations WHERE id = ?", (conv_id,)
            ).fetchone()
            return self._deserialize_conversation(row) if row else None

    def create_conversation(
        self,
        title: str = "新机器人",
        persona: str = "grok",
        conv_id: str | None = None,
        kind: str = "worker",
        avatar: str = "🤖",
        role_desc: str = "",
        session_id: str = "",
        project_id: str = "general",
        model_override: str = "",
        member_ids: list[str] | None = None,
        group_mode: str = "smart",
        visibility: str | None = None,
        channel: str = "app",
        parent_conv_id: str = "",
        thread_kind: str | None = None,
        started_by_bot: str = "",
        archived: bool = False,
    ) -> dict[str, Any]:
        cid = conv_id or uuid.uuid4().hex
        now = _utc_now()
        clean_kind = kind if kind in ("master", "worker", "group") else "worker"
        clean_title = (title or ("机器人群聊" if clean_kind == "group" else "新机器人")).strip()
        clean_avatar = (
            avatar
            or ("❄" if clean_kind == "master" else ("group" if clean_kind == "group" else "🤖"))
        ).strip()
        clean_members = [str(x).strip() for x in (member_ids or []) if str(x).strip()]
        if clean_kind == "group" and not clean_members:
            clean_members = [self.get_master_bot()["id"]]
        clean_mode = group_mode if group_mode in ("smart", "roundtable") else "smart"
        default_role = (
            "主脑 · 总控与陪伴"
            if clean_kind == "master"
            else (
                f"{len(clean_members)} 位成员 · {'圆桌讨论' if clean_mode == 'roundtable' else '智能调度'}"
                if clean_kind == "group"
                else "专属执行助手"
            )
        )
        clean_role = (role_desc or default_role).strip()
        clean_parent = (parent_conv_id or "").strip()
        default_thread_kind = (
            "side_thread"
            if clean_parent
            else ("group" if clean_kind == "group" else "main")
        )
        clean_thread_kind = (thread_kind or default_thread_kind).strip() or default_thread_kind
        default_vis = "group" if clean_kind == "group" else "private"
        clean_vis = _normalize_visibility(visibility, default_vis)
        clean_channel = (channel or "app").strip() or "app"
        clean_started_by = (started_by_bot or "").strip()
        clean_archived = 1 if archived else 0
        is_side = clean_thread_kind in ("side_thread", "teammate_thread")
        clean_sid = (
            session_id
            or (f"bot-{cid[:8]}" if (clean_kind == "worker" and not is_side) else "")
        ).strip()
        clean_pid = (project_id or ("group-" + cid[:8] if clean_kind == "group" else "general")).strip()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO conversations
                (id, title, persona, kind, avatar, role_desc, bot_status, session_id, project_id, model_override,
                 member_ids, group_mode, visibility, channel, parent_conv_id, thread_kind, started_by_bot, archived,
                 created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'idle', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    clean_title,
                    persona,
                    clean_kind,
                    clean_avatar,
                    clean_role,
                    clean_sid,
                    clean_pid,
                    (model_override or "").strip(),
                    json.dumps(clean_members, ensure_ascii=False),
                    clean_mode,
                    clean_vis,
                    clean_channel,
                    clean_parent,
                    clean_thread_kind,
                    clean_started_by,
                    clean_archived,
                    now,
                    now,
                ),
            )
        if clean_kind == "worker" and clean_sid and not is_side:
            self.get_or_create_subagent_session(
                session_id=clean_sid, project_id=clean_pid, name=clean_title
            )
        return self.get_conversation(cid)  # type: ignore[return-value]

    def update_conversation(
        self,
        conv_id: str,
        title: str | None = None,
        persona: str | None = None,
        avatar: str | None = None,
        role_desc: str | None = None,
        bot_status: str | None = None,
        session_id: str | None = None,
        project_id: str | None = None,
        model_override: str | None = None,
        member_ids: list[str] | None = None,
        group_mode: str | None = None,
        visibility: str | None = None,
        channel: str | None = None,
        parent_conv_id: str | None = None,
        thread_kind: str | None = None,
        started_by_bot: str | None = None,
        archived: bool | None = None,
    ) -> dict[str, Any] | None:
        existing = self.get_conversation(conv_id)
        if not existing:
            return None
        now = _utc_now()
        next_members = (
            [str(x).strip() for x in member_ids if str(x).strip()]
            if member_ids is not None
            else existing.get("member_ids", [])
        )
        next_mode = (
            group_mode
            if (group_mode in ("smart", "roundtable"))
            else existing.get("group_mode", "smart")
        )
        next_role = role_desc.strip() if role_desc is not None else existing["role_desc"]
        if existing.get("kind") == "group" and role_desc is None and (member_ids is not None or group_mode is not None):
            next_role = f"{len(next_members)} 位成员 · {'圆桌讨论' if next_mode == 'roundtable' else '智能调度'}"
        next_vis = _normalize_visibility(visibility, existing.get("visibility", "private")) if visibility is not None else existing.get("visibility", "private")
        next_channel = (channel.strip() or "app") if channel is not None else existing.get("channel", "app")
        next_parent = parent_conv_id.strip() if parent_conv_id is not None else existing.get("parent_conv_id", "")
        next_thread_kind = (thread_kind.strip() or existing.get("thread_kind", "main")) if thread_kind is not None else existing.get("thread_kind", "main")
        next_started_by = started_by_bot.strip() if started_by_bot is not None else existing.get("started_by_bot", "")
        next_archived = (1 if archived else 0) if archived is not None else (1 if existing.get("archived") else 0)
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE conversations
                SET title = ?, persona = ?, avatar = ?, role_desc = ?,
                    bot_status = ?, session_id = ?, project_id = ?, model_override = ?,
                    member_ids = ?, group_mode = ?, visibility = ?, channel = ?,
                    parent_conv_id = ?, thread_kind = ?, started_by_bot = ?, archived = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    title.strip() if title is not None else existing["title"],
                    persona if persona is not None else existing["persona"],
                    avatar.strip() if avatar is not None else existing["avatar"],
                    next_role,
                    bot_status if bot_status is not None else existing["bot_status"],
                    session_id.strip() if session_id is not None else existing["session_id"],
                    project_id.strip() if project_id is not None else existing["project_id"],
                    model_override.strip() if model_override is not None else existing["model_override"],
                    json.dumps(next_members, ensure_ascii=False),
                    next_mode,
                    next_vis,
                    next_channel,
                    next_parent,
                    next_thread_kind,
                    next_started_by,
                    next_archived,
                    now,
                    conv_id,
                ),
            )
        return self.get_conversation(conv_id)

    # --- Side Threads (OpenBot Side Threads / Teammate Threads) ---

    def create_side_thread(
        self,
        parent_conv_id: str,
        title: str,
        thread_kind: str = "side_thread",
        started_by_bot: str = "",
        visibility: str = "private",
        channel: str = "",
        project_id: str | None = None,
        persona: str = "grok",
        avatar: str = "🧵",
        role_desc: str = "",
    ) -> dict[str, Any]:
        parent = self.get_conversation(parent_conv_id)
        eff_project = (
            project_id
            if project_id is not None
            else (parent.get("project_id", "general") if parent else "general")
        )
        eff_channel = (
            channel.strip()
            if channel and channel.strip()
            else (parent.get("channel", "app") if parent else "app")
        )
        clean_tk = (
            thread_kind
            if thread_kind in ("side_thread", "teammate_thread", "main", "group")
            else "side_thread"
        )
        return self.create_conversation(
            title=title or "子线程",
            persona=persona,
            kind="worker",
            avatar=avatar,
            role_desc=role_desc or "分支讨论线程",
            session_id="",
            project_id=eff_project,
            visibility=visibility,
            channel=eff_channel,
            parent_conv_id=parent_conv_id,
            thread_kind=clean_tk,
            started_by_bot=started_by_bot,
            archived=False,
        )

    def list_side_threads(
        self,
        parent_conv_id: str,
        include_archived: bool = False,
    ) -> list[dict[str, Any]]:
        arch_sql = "" if include_archived else "AND COALESCE(c.archived, 0) = 0"
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT c.*,
                       (SELECT m.content FROM messages m
                        WHERE m.conversation_id = c.id
                        ORDER BY m.created_at DESC LIMIT 1) AS last_message
                FROM conversations c
                WHERE c.parent_conv_id = ? {arch_sql}
                ORDER BY c.updated_at DESC
                """,
                ((parent_conv_id or "").strip(),),
            ).fetchall()
            return [self._deserialize_conversation(r) for r in rows]

    def archive_side_thread(
        self, conv_id: str, archived: bool = True
    ) -> dict[str, Any] | None:
        now = _utc_now()
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE conversations
                SET archived = ?, updated_at = ?
                WHERE id = ? AND kind != 'master'
                """,
                (1 if archived else 0, now, conv_id),
            )
            if cur.rowcount == 0:
                return None
        return self.get_conversation(conv_id)

    def delete_conversation(self, conv_id: str) -> bool:
        existing = self.get_conversation(conv_id)
        if not existing or existing.get("kind") == "master":
            return False
        with self.connect() as conn:
            conn.execute("DELETE FROM group_member_threads WHERE group_id = ? OR bot_id = ?", (conv_id, conv_id))
            # If deleting a worker bot, prune it from any group's member_ids
            if existing.get("kind") == "worker":
                groups = conn.execute("SELECT id, member_ids, group_mode FROM conversations WHERE kind = 'group'").fetchall()
                for g in groups:
                    try:
                        mids = json.loads(g["member_ids"] or "[]")
                    except Exception:
                        mids = []
                    if conv_id in mids:
                        mids = [x for x in mids if x != conv_id]
                        mode_lbl = "圆桌讨论" if g["group_mode"] == "roundtable" else "智能调度"
                        conn.execute(
                            "UPDATE conversations SET member_ids = ?, role_desc = ? WHERE id = ?",
                            (json.dumps(mids, ensure_ascii=False), f"{len(mids)} 位成员 · {mode_lbl}", g["id"]),
                        )
            cur = conn.execute("DELETE FROM conversations WHERE id = ?", (conv_id,))
            return cur.rowcount > 0

    def list_group_members(self, group_id: str) -> list[dict[str, Any]]:
        group = self.get_conversation(group_id)
        if not group or group.get("kind") != "group":
            return []
        mids = group.get("member_ids") or []
        members: list[dict[str, Any]] = []
        seen: set[str] = set()
        for mid in mids:
            if mid in seen:
                continue
            bot = self.get_conversation(mid)
            if bot and bot.get("kind") in ("master", "worker"):
                members.append(bot)
                seen.add(mid)
        if not members:
            members.append(self.get_master_bot())
        return members

    def get_group_member_thread(self, group_id: str, bot_id: str) -> dict[str, str]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT codex_thread_id, last_seen_msg_id FROM group_member_threads WHERE group_id = ? AND bot_id = ?",
                (group_id, bot_id),
            ).fetchone()
            if row:
                return {
                    "codex_thread_id": str(row["codex_thread_id"] or ""),
                    "last_seen_msg_id": str(row["last_seen_msg_id"] or ""),
                }
            return {"codex_thread_id": "", "last_seen_msg_id": ""}

    def upsert_group_member_thread(
        self,
        group_id: str,
        bot_id: str,
        codex_thread_id: str | None = None,
        last_seen_msg_id: str | None = None,
    ) -> None:
        cur = self.get_group_member_thread(group_id, bot_id)
        next_tid = codex_thread_id if codex_thread_id is not None else cur["codex_thread_id"]
        next_seen = last_seen_msg_id if last_seen_msg_id is not None else cur["last_seen_msg_id"]
        now = _utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO group_member_threads (group_id, bot_id, codex_thread_id, last_seen_msg_id, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(group_id, bot_id) DO UPDATE SET
                    codex_thread_id = excluded.codex_thread_id,
                    last_seen_msg_id = excluded.last_seen_msg_id,
                    updated_at = excluded.updated_at
                """,
                (group_id, bot_id, next_tid, next_seen, now),
            )

    # --- Messages ---

    def add_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        image_url: str | None = None,
        tool_events: list[str] | None = None,
        message_id: str | None = None,
        sender_id: str = "",
        sender_name: str = "",
        sender_avatar: str = "",
        sender_role: str = "",
    ) -> dict[str, Any]:
        mid = message_id or uuid.uuid4().hex
        now = _utc_now()
        tool_json = json.dumps(tool_events, ensure_ascii=False) if tool_events else None
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO messages (id, conversation_id, role, content, image_url, tool_events, sender_id, sender_name, sender_avatar, sender_role, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mid,
                    conversation_id,
                    role,
                    content,
                    image_url,
                    tool_json,
                    sender_id,
                    sender_name,
                    sender_avatar,
                    sender_role,
                    now,
                ),
            )
            conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ?",
                (now, conversation_id),
            )
        return {
            "id": mid,
            "conversation_id": conversation_id,
            "role": role,
            "content": content,
            "image_url": image_url,
            "tool_events": tool_events or [],
            "sender_id": sender_id,
            "sender_name": sender_name,
            "sender_avatar": sender_avatar,
            "sender_role": sender_role,
            "created_at": now,
        }

    def list_messages(self, conversation_id: str, limit: int = 80) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM (
                    SELECT * FROM messages
                    WHERE conversation_id = ?
                    ORDER BY created_at DESC
                    LIMIT ?
                ) sub
                ORDER BY created_at ASC
                """,
                (conversation_id, limit),
            ).fetchall()
            result = []
            for r in rows:
                d = dict(r)
                d["tool_events"] = json.loads(d["tool_events"]) if d["tool_events"] else []
                d.setdefault("sender_id", "")
                d.setdefault("sender_name", "")
                d.setdefault("sender_avatar", "")
                d.setdefault("sender_role", "")
                result.append(d)
            return result

    def migrate_inline_base64_images(self, workspace_mgr: Any) -> int:
        """One-time safe migration: extract legacy inline `data:image/...;base64,...` strings
        from `messages.image_url` to `/app/workspace/uploads/` so message fetches stay fast & small."""
        import base64 as _b64

        migrated = 0
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, image_url FROM messages WHERE image_url LIKE 'data:image/%'"
            ).fetchall()
            for r in rows:
                raw_url = str(r["image_url"] or "")
                if ";base64," not in raw_url:
                    continue
                try:
                    header, b64_data = raw_url.split(";base64,", 1)
                    ext = "png" if "png" in header else ("webp" if "webp" in header else "jpg")
                    raw_bytes = _b64.b64decode(b64_data.strip())
                    if not raw_bytes:
                        continue
                    info = workspace_mgr.save_upload(f"hist_{r['id'][:10]}.{ext}", raw_bytes)
                    new_url = str(info.get("url") or "")
                    if new_url:
                        conn.execute(
                            "UPDATE messages SET image_url = ? WHERE id = ?",
                            (new_url, r["id"]),
                        )
                        migrated += 1
                except Exception:
                    continue
        return migrated

    # --- Memories (Upgraded: title, tags, importance, pinned, source) ---

    def _deserialize_memory(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            d["tags"] = json.loads(d.get("tags") or "[]")
        except Exception:
            d["tags"] = []
        d["pinned"] = bool(d.get("pinned", 0))
        d["importance"] = int(d.get("importance", 3))
        d["memory_key"] = str(d.get("memory_key") or "")
        d["scope"] = str(d.get("scope") or "global")
        d["author_bot"] = str(d.get("author_bot") or "Yuki")
        d["access_count"] = int(d.get("access_count") or 0)
        d["last_accessed_at"] = str(d.get("last_accessed_at") or "")
        d["visibility"] = str(d.get("visibility") or "private")
        d["sensitivity"] = str(d.get("sensitivity") or "normal")
        d["source_conv_id"] = str(d.get("source_conv_id") or "")
        d["version"] = int(d.get("version") or 1)
        d["observed_at"] = str(d.get("observed_at") or "")
        return d

    def _sync_memory_fts(self, conn: sqlite3.Connection, mem: dict[str, Any]) -> None:
        try:
            conn.execute("DELETE FROM memories_fts WHERE memory_id = ?", (mem["id"],))
            conn.execute(
                "INSERT INTO memories_fts (memory_id, search_text) VALUES (?, ?)",
                (
                    mem["id"],
                    _build_fts_text(
                        mem["title"],
                        mem["content"],
                        mem["tags"],
                        mem.get("memory_key", ""),
                        mem.get("category", ""),
                    ),
                ),
            )
        except Exception:
            pass

    def add_memory(
        self,
        content: str,
        category: str = "fact",
        title: str = "",
        tags: list[str] | None = None,
        importance: int = 3,
        pinned: bool = False,
        source: str = "manual",
        memory_key: str = "",
        scope: str = "global",
        author_bot: str = "Yuki",
        visibility: str | None = None,
        sensitivity: str | None = None,
        source_conv_id: str | None = None,
        observed_at: str = "",
    ) -> dict[str, Any]:
        clean = content.strip()
        clean_title = title.strip() or clean[:28]
        clean_tags = [t.strip() for t in (tags or []) if t.strip()]
        clean_key = _normalize_memory_key(memory_key)
        clean_scope = (scope or "global").strip() or "global"
        clean_author = (author_bot or "Yuki").strip() or "Yuki"
        clean_obs = (observed_at or "").strip()
        imp = max(1, min(5, int(importance)))
        pin_int = 1 if pinned else 0
        now = _utc_now()
        with self._immediate_tx() as conn:
            existing = None
            # 1. Mem0-style key-based upsert strictly within the SAME scope (never overwrite across scopes!)
            if clean_key:
                existing = conn.execute(
                    "SELECT * FROM memories WHERE memory_key = ? AND scope = ? LIMIT 1",
                    (clean_key, clean_scope),
                ).fetchone()
            # 2. Same normalized title + category + scope upsert (prevents duplicate facts with tweaked wording)
            if not existing and len(clean_title) >= 4:
                existing = conn.execute(
                    "SELECT * FROM memories WHERE LOWER(title) = LOWER(?) AND category = ? AND scope = ? LIMIT 1",
                    (clean_title, category, clean_scope),
                ).fetchone()
            # 3. Exact content dedup strictly within the SAME scope
            if not existing:
                existing = conn.execute(
                    "SELECT * FROM memories WHERE content = ? AND scope = ? LIMIT 1",
                    (clean, clean_scope),
                ).fetchone()

            if existing:
                existing_obs = str(existing["observed_at"] or "")
                # Monotonic observed_at guard: reject stale fact overwrite
                if clean_obs and existing_obs and _is_earlier_observed_at(clean_obs, existing_obs):
                    return self._deserialize_memory(existing)

                merged_key = clean_key or (existing["memory_key"] or "")
                merged_pin = 1 if (pin_int or existing["pinned"]) else 0
                next_vis = (
                    _normalize_visibility(visibility, "private")
                    if visibility is not None
                    else str(existing["visibility"] or "private")
                )
                next_sens = (
                    _normalize_sensitivity(sensitivity, "normal")
                    if sensitivity is not None
                    else str(existing["sensitivity"] or "normal")
                )
                next_src_conv = (
                    (source_conv_id or "").strip()
                    if source_conv_id is not None
                    else str(existing["source_conv_id"] or "")
                )
                next_obs = clean_obs or existing_obs
                next_version = int(existing["version"] or 1) + 1
                conn.execute(
                    """
                    UPDATE memories
                    SET memory_key = ?, scope = ?, author_bot = ?, title = ?, content = ?,
                        category = ?, tags = ?, importance = ?, pinned = ?, source = ?,
                        visibility = ?, sensitivity = ?, source_conv_id = ?,
                        version = ?, observed_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        merged_key,
                        clean_scope,
                        clean_author,
                        clean_title,
                        clean,
                        category,
                        json.dumps(clean_tags, ensure_ascii=False),
                        max(imp, int(existing["importance"] or 3)),
                        merged_pin,
                        source,
                        next_vis,
                        next_sens,
                        next_src_conv,
                        next_version,
                        next_obs,
                        now,
                        existing["id"],
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM memories WHERE id = ?", (existing["id"],)
                ).fetchone()
                mem = self._deserialize_memory(row)
                self._sync_memory_fts(conn, mem)
                return mem

            mid = uuid.uuid4().hex
            ins_vis = _normalize_visibility(visibility, "private")
            ins_sens = _normalize_sensitivity(sensitivity, "normal")
            ins_src_conv = (source_conv_id or "").strip()
            conn.execute(
                """
                INSERT INTO memories
                (id, memory_key, scope, author_bot, title, category, content, tags, importance, pinned, source,
                 access_count, last_accessed_at, visibility, sensitivity, source_conv_id, version, observed_at,
                 created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    mid,
                    clean_key,
                    clean_scope,
                    clean_author,
                    clean_title,
                    category,
                    clean,
                    json.dumps(clean_tags, ensure_ascii=False),
                    imp,
                    pin_int,
                    source,
                    ins_vis,
                    ins_sens,
                    ins_src_conv,
                    clean_obs,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
            mem = self._deserialize_memory(row)
            self._sync_memory_fts(conn, mem)
            return mem

    def update_memory(
        self,
        memory_id: str,
        title: str | None = None,
        content: str | None = None,
        category: str | None = None,
        tags: list[str] | None = None,
        importance: int | None = None,
        pinned: bool | None = None,
        memory_key: str | None = None,
        scope: str | None = None,
        author_bot: str | None = None,
        visibility: str | None = None,
        sensitivity: str | None = None,
        source_conv_id: str | None = None,
        observed_at: str | None = None,
    ) -> dict[str, Any] | None:
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
            if not row:
                return None
            cur = self._deserialize_memory(row)
            clean_obs = (observed_at or "").strip() if observed_at is not None else ""
            if clean_obs and cur["observed_at"] and _is_earlier_observed_at(clean_obs, cur["observed_at"]):
                return cur

            now = _utc_now()
            new_title = title.strip() if title is not None else cur["title"]
            new_content = content.strip() if content is not None else cur["content"]
            new_cat = category if category is not None else cur["category"]
            new_tags = [t.strip() for t in tags if t.strip()] if tags is not None else cur["tags"]
            new_imp = max(1, min(5, int(importance))) if importance is not None else cur["importance"]
            new_pin = 1 if (pinned if pinned is not None else cur["pinned"]) else 0
            new_key = _normalize_memory_key(memory_key) if memory_key is not None else cur["memory_key"]
            new_scope = (scope.strip() or "global") if scope is not None else cur["scope"]
            new_author = (author_bot.strip() or cur["author_bot"]) if author_bot is not None else cur["author_bot"]
            new_vis = _normalize_visibility(visibility, cur["visibility"]) if visibility is not None else cur["visibility"]
            new_sens = _normalize_sensitivity(sensitivity, cur["sensitivity"]) if sensitivity is not None else cur["sensitivity"]
            new_src_conv = source_conv_id.strip() if source_conv_id is not None else cur["source_conv_id"]
            new_obs = clean_obs or cur["observed_at"]
            next_version = int(cur.get("version") or 1) + 1
            conn.execute(
                """
                UPDATE memories
                SET memory_key = ?, scope = ?, author_bot = ?, title = ?, content = ?,
                    category = ?, tags = ?, importance = ?, pinned = ?,
                    visibility = ?, sensitivity = ?, source_conv_id = ?,
                    version = ?, observed_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_key,
                    new_scope,
                    new_author,
                    new_title,
                    new_content,
                    new_cat,
                    json.dumps(new_tags, ensure_ascii=False),
                    new_imp,
                    new_pin,
                    new_vis,
                    new_sens,
                    new_src_conv,
                    next_version,
                    new_obs,
                    now,
                    memory_id,
                ),
            )
            updated = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
            mem = self._deserialize_memory(updated)
            self._sync_memory_fts(conn, mem)
            return mem

    def list_memories(
        self,
        limit: int = 200,
        category: str | None = None,
        query: str | None = None,
        scope: str | None = None,
        allowed_visibilities: list[str] | tuple[str, ...] | set[str] | None = None,
        exclude_sensitive: bool = False,
    ) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM memories ORDER BY pinned DESC, importance DESC, updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            items = [self._deserialize_memory(r) for r in rows]
        if category and category != "all":
            items = [m for m in items if m["category"] == category]
        if scope and scope != "all":
            items = [m for m in items if m["scope"] == scope]
        if allowed_visibilities is not None:
            vis_set = {str(v).strip().lower() for v in allowed_visibilities if str(v).strip()}
            if not vis_set:
                return []
            items = [m for m in items if m.get("visibility", "private").lower() in vis_set]
        if exclude_sensitive:
            items = [m for m in items if m.get("sensitivity", "normal").lower() != "sensitive"]
        if query and query.strip():
            q = query.strip().lower()
            q_toks = _extract_search_tokens(q)
            def _matches(m: dict[str, Any]) -> bool:
                hay = f"{m['title']} {m['memory_key']} {m['scope']} {m['content']} {' '.join(m['tags'])} {m['category']}".lower()
                if q in hay:
                    return True
                return bool(q_toks) and any(t in hay for t in q_toks)
            items = [m for m in items if _matches(m)]
        return items

    def get_core_memories(
        self,
        limit: int = 8,
        allowed_visibilities: list[str] | tuple[str, ...] | set[str] | None = None,
        exclude_sensitive: bool = False,
    ) -> list[dict[str, Any]]:
        """Deterministic pinned global core memories (ordered by created_at ASC so static prefix stays cache-stable)."""
        conditions = ["pinned = 1", "scope = 'global'"]
        params: list[Any] = []
        if allowed_visibilities is not None:
            vis_list = [str(v).strip().lower() for v in allowed_visibilities if str(v).strip()]
            if not vis_list:
                return []
            placeholders = ",".join("?" for _ in vis_list)
            conditions.append(f"LOWER(COALESCE(visibility, 'private')) IN ({placeholders})")
            params.extend(vis_list)
        if exclude_sensitive:
            conditions.append("LOWER(COALESCE(sensitivity, 'normal')) != 'sensitive'")
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM memories
                WHERE {' AND '.join(conditions)}
                ORDER BY created_at ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [self._deserialize_memory(r) for r in rows]

    def search_memories(
        self,
        query: str,
        limit: int = 12,
        scope_project: str | None = None,
        bot_session: str | None = None,
        include_pinned: bool = True,
        allowed_visibilities: list[str] | tuple[str, ...] | set[str] | None = None,
        exclude_sensitive: bool = False,
    ) -> list[dict[str, Any]]:
        """Hybrid CJK-Bigram + English + SQLite FTS5 BM25 + recency/importance/scope memory recall."""
        all_rows = self.list_memories(
            limit=400,
            allowed_visibilities=allowed_visibilities,
            exclude_sensitive=exclude_sensitive,
        )
        if not all_rows:
            return []

        # Scope visibility filter: Master (scope_project=None & bot_session=None) sees ALL scopes.
        # Workers see global + their active project + their own bot scope.
        if scope_project or bot_session:
            allowed_scopes = {"global"}
            if scope_project:
                allowed_scopes.add(f"project:{scope_project}")
            if bot_session:
                allowed_scopes.add(f"bot:{bot_session}")
            visible = [r for r in all_rows if r["scope"] in allowed_scopes]
        else:
            visible = all_rows

        pinned_rows = [r for r in visible if r["pinned"]][:6] if include_pinned else []
        pinned_ids = {r["id"] for r in pinned_rows}
        pool = [r for r in visible if r["id"] not in pinned_ids]
        recall_budget = max(6, limit - len(pinned_rows))

        q_clean = (query or "").strip().lower()
        q_tokens = _extract_search_tokens(q_clean)
        if not q_tokens:
            return (pinned_rows + pool[:recall_budget])[: max(limit, len(pinned_rows) + 4)]

        # 1. SQLite FTS5 BM25 scores (sub-ms, handles Chinese bigrams + English tokens)
        fts_scores: dict[str, float] = {}
        try:
            fts_terms = [t.replace('"', "") for t in q_tokens[:24] if len(t) >= 2]
            if fts_terms:
                fts_expr = " OR ".join(f'"{t}"' for t in fts_terms)
                with self.connect() as conn:
                    rows = conn.execute(
                        "SELECT memory_id, bm25(memories_fts) AS rank FROM memories_fts WHERE memories_fts MATCH ? ORDER BY rank LIMIT 40",
                        (fts_expr,),
                    ).fetchall()
                    for r in rows:
                        # SQLite bm25() is negative (more negative = better match)
                        fts_scores[r["memory_id"]] = max(0.0, -float(r["rank"] or 0.0))
        except Exception:
            pass

        now_ts = datetime.now(timezone.utc).timestamp()
        scored: list[tuple[float, dict[str, Any]]] = []
        for row in pool:
            title_low = row["title"].lower()
            key_low = row["memory_key"].lower()
            tags_low = " ".join(row["tags"]).lower()
            content_low = row["content"].lower()
            hay = f"{title_low} {key_low} {row['category'].lower()} {tags_low} {content_low}"

            lex = 0.0
            for tok in q_tokens:
                if tok in title_low or tok in key_low:
                    lex += 2.6
                elif tok in tags_low:
                    lex += 2.0
                elif tok in content_low:
                    lex += 1.0
            if len(q_clean) >= 3 and q_clean in hay:
                lex += 4.0

            bm25_boost = min(8.0, fts_scores.get(row["id"], 0.0) * 1.2)
            if lex <= 0.0 and bm25_boost <= 0.0:
                continue

            # Recency + importance + project-scope boost
            recency_boost = 0.0
            try:
                upd_ts = datetime.fromisoformat(row["updated_at"].replace("Z", "+00:00")).timestamp()
                age_days = max(0.0, (now_ts - upd_ts) / 86400.0)
                recency_boost = 1.2 * math.exp(-age_days / 14.0)
            except Exception:
                pass
            scope_boost = 1.4 if (scope_project and row["scope"] == f"project:{scope_project}") else 0.0
            imp_boost = float(row["importance"]) * 0.45
            total_score = lex + bm25_boost + recency_boost + scope_boost + imp_boost
            scored.append((total_score, row))

        scored.sort(key=lambda x: (x[0], x[1]["updated_at"]), reverse=True)
        recalled = [r for _, r in scored[:recall_budget]]
        if len(recalled) < min(4, recall_budget):
            recalled_ids = {r["id"] for r in recalled}
            for r in pool:
                if r["id"] not in recalled_ids:
                    recalled.append(r)
                    recalled_ids.add(r["id"])
                if len(recalled) >= min(4, recall_budget):
                    break

        final_list = pinned_rows + recalled
        # Lightweight access tracking for recalled memories
        try:
            now_iso = _utc_now()
            with self.connect() as conn:
                for m in recalled[:8]:
                    conn.execute(
                        "UPDATE memories SET access_count = access_count + 1, last_accessed_at = ? WHERE id = ?",
                        (now_iso, m["id"]),
                    )
        except Exception:
            pass
        return final_list

    def delete_memory(self, memory_id: str) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
            try:
                conn.execute("DELETE FROM memories_fts WHERE memory_id = ?", (memory_id,))
            except Exception:
                pass
            return cur.rowcount > 0

    def delete_memory_by_key(self, memory_key: str, scope: str | None = None) -> int:
        clean_key = _normalize_memory_key(memory_key)
        if not clean_key:
            return 0
        with self.connect() as conn:
            if scope:
                rows = conn.execute(
                    "SELECT id FROM memories WHERE memory_key = ? AND scope = ?",
                    (clean_key, scope.strip()),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id FROM memories WHERE memory_key = ?", (clean_key,)
                ).fetchall()
            ids = [r["id"] for r in rows]
            if not ids:
                return 0
            placeholders = ",".join("?" for _ in ids)
            conn.execute(f"DELETE FROM memories WHERE id IN ({placeholders})", ids)
            try:
                conn.execute(f"DELETE FROM memories_fts WHERE memory_id IN ({placeholders})", ids)
            except Exception:
                pass
            return len(ids)

    # --- Shared Cross-Bot Episodic Feed (team_events) ---

    def add_team_event(
        self,
        bot_name: str,
        summary: str,
        project_id: str = "general",
        session_id: str = "",
        conversation_id: str = "",
        kind: str = "chat",
        visibility: str = "private",
        sensitivity: str = "normal",
        source_conv_id: str = "",
        observed_at: str = "",
    ) -> dict[str, Any]:
        clean = re.sub(r"\s+", " ", (summary or "").strip())[:320]
        if not clean:
            return {}
        eid = uuid.uuid4().hex
        now = _utc_now()
        clean_bot = (bot_name or "Yuki").strip() or "Yuki"
        clean_sid = (session_id or "").strip()
        clean_cid = (conversation_id or "").strip()
        clean_pid = (project_id or "general").strip() or "general"
        clean_kind = (kind or "chat").strip() or "chat"
        clean_vis = _normalize_visibility(visibility, "private")
        clean_sens = _normalize_sensitivity(sensitivity, "normal")
        clean_src_conv = (source_conv_id or clean_cid).strip()
        clean_obs = (observed_at or "").strip()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO team_events
                (id, bot_name, session_id, conversation_id, project_id, kind, summary,
                 visibility, sensitivity, source_conv_id, observed_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    eid,
                    clean_bot,
                    clean_sid,
                    clean_cid,
                    clean_pid,
                    clean_kind,
                    clean,
                    clean_vis,
                    clean_sens,
                    clean_src_conv,
                    clean_obs,
                    now,
                ),
            )
            # Keep table bounded to latest 300 episodic entries
            conn.execute(
                """
                DELETE FROM team_events WHERE id NOT IN (
                    SELECT id FROM team_events ORDER BY created_at DESC LIMIT 300
                )
                """
            )
        return {
            "id": eid,
            "bot_name": clean_bot,
            "session_id": clean_sid,
            "conversation_id": clean_cid,
            "project_id": clean_pid,
            "kind": clean_kind,
            "summary": clean,
            "visibility": clean_vis,
            "sensitivity": clean_sens,
            "source_conv_id": clean_src_conv,
            "observed_at": clean_obs,
            "created_at": now,
        }

    def list_team_events(
        self,
        limit: int = 12,
        project_id: str | None = None,
        allowed_visibilities: list[str] | tuple[str, ...] | set[str] | None = None,
        include_private: bool = False,
        include_general: bool = False,
        exclude_sensitive: bool = False,
    ) -> list[dict[str, Any]]:
        conditions: list[str] = []
        params: list[Any] = []
        if project_id:
            clean_pid = project_id.strip()
            if clean_pid and clean_pid != "general":
                if include_general:
                    conditions.append("(project_id = ? OR project_id = 'general')")
                    params.append(clean_pid)
                else:
                    conditions.append("project_id = ?")
                    params.append(clean_pid)
            elif clean_pid == "general":
                conditions.append("project_id = 'general'")

        if allowed_visibilities is not None:
            vis_list = [str(v).strip().lower() for v in allowed_visibilities if str(v).strip()]
            if not vis_list:
                return []
            placeholders = ",".join("?" for _ in vis_list)
            conditions.append(f"LOWER(COALESCE(visibility, 'private')) IN ({placeholders})")
            params.extend(vis_list)
        elif not include_private:
            conditions.append("LOWER(COALESCE(visibility, 'private')) != 'private'")

        if exclude_sensitive:
            conditions.append("LOWER(COALESCE(sensitivity, 'normal')) != 'sensitive'")

        where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM team_events {where_sql} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["visibility"] = str(d.get("visibility") or "private")
                d["sensitivity"] = str(d.get("sensitivity") or "normal")
                d["source_conv_id"] = str(d.get("source_conv_id") or "")
                d["observed_at"] = str(d.get("observed_at") or "")
                out.append(d)
            return out

    # --- Reminders ---

    def add_reminder(self, title: str, trigger_at: str, note: str = "") -> dict[str, Any]:
        rid = uuid.uuid4().hex
        now = _utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO reminders (id, title, note, trigger_at, status, created_at)
                VALUES (?, ?, ?, ?, 'pending', ?)
                """,
                (rid, title.strip(), note.strip(), trigger_at.strip(), now),
            )
        return {
            "id": rid,
            "title": title.strip(),
            "note": note.strip(),
            "trigger_at": trigger_at.strip(),
            "status": "pending",
            "created_at": now,
        }

    def list_reminders(self, status: str | None = None) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM reminders WHERE status = ? ORDER BY trigger_at ASC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM reminders ORDER BY created_at DESC LIMIT 100"
                ).fetchall()
            return [dict(r) for r in rows]

    def mark_reminder_triggered(self, reminder_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE reminders SET status = 'triggered' WHERE id = ?",
                (reminder_id,),
            )

    def delete_reminder(self, reminder_id: str) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM reminders WHERE id = ?", (reminder_id,))
            return cur.rowcount > 0

    # --- Background Subagent Tasks & Persistent Sessions ---

    def _deserialize_session(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            d["history"] = json.loads(d.pop("history_json", "[]") or "[]")
        except Exception:
            d["history"] = []
        return d

    def get_subagent_session(self, session_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM subagent_sessions WHERE id = ?", (session_id.strip(),)
            ).fetchone()
            return self._deserialize_session(row) if row else None

    def get_or_create_subagent_session(
        self,
        session_id: str,
        project_id: str = "general",
        name: str = "",
    ) -> dict[str, Any]:
        sid = session_id.strip() or f"worker-{uuid.uuid4().hex[:8]}"
        pid = (project_id or "general").strip() or "general"
        existing = self.get_subagent_session(sid)
        if existing:
            if name and not existing.get("name"):
                self.update_subagent_session(sid, name=name)
                existing["name"] = name
            return existing
        now = _utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO subagent_sessions
                (id, project_id, name, status, context_summary, history_json, last_task_id, turn_count, created_at, updated_at)
                VALUES (?, ?, ?, 'idle', '', '[]', '', 0, ?, ?)
                """,
                (sid, pid, (name or sid).strip(), now, now),
            )
        return self.get_subagent_session(sid)  # type: ignore[return-value]

    def update_subagent_session(
        self,
        session_id: str,
        status: str | None = None,
        name: str | None = None,
        project_id: str | None = None,
        context_summary: str | None = None,
        history: list[dict[str, Any]] | None = None,
        last_task_id: str | None = None,
        inc_turn: bool = False,
    ) -> dict[str, Any] | None:
        existing = self.get_subagent_session(session_id)
        if not existing:
            return None
        now = _utc_now()
        new_status = status if status is not None else existing["status"]
        new_name = name if name is not None else existing["name"]
        new_pid = project_id if project_id is not None else existing["project_id"]
        new_summary = context_summary if context_summary is not None else existing["context_summary"]
        new_hist = history if history is not None else existing["history"]
        new_last = last_task_id if last_task_id is not None else existing["last_task_id"]
        new_turns = int(existing.get("turn_count", 0)) + (1 if inc_turn else 0)
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE subagent_sessions
                SET status = ?, name = ?, project_id = ?, context_summary = ?,
                    history_json = ?, last_task_id = ?, turn_count = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_status,
                    new_name,
                    new_pid,
                    new_summary,
                    json.dumps(new_hist, ensure_ascii=False),
                    new_last,
                    new_turns,
                    now,
                    session_id,
                ),
            )
        return self.get_subagent_session(session_id)

    def list_subagent_sessions(
        self, project_id: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if project_id:
                rows = conn.execute(
                    """
                    SELECT * FROM subagent_sessions
                    WHERE project_id = ?
                    ORDER BY updated_at DESC LIMIT ?
                    """,
                    (project_id.strip(), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM subagent_sessions ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [self._deserialize_session(r) for r in rows]

    def _deserialize_task(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            d["steps"] = json.loads(d.pop("steps_json", "[]") or "[]")
        except Exception:
            d["steps"] = []
        try:
            d["depends_on"] = json.loads(d.pop("depends_on_json", "[]") or "[]")
        except Exception:
            d["depends_on"] = []
        d["acceptance_criteria"] = d.get("acceptance_criteria") or ""
        d["rework_count"] = int(d.get("rework_count") or 0)
        d["outcome"] = str(d.get("outcome") or "unknown")
        d["verification_status"] = str(d.get("verification_status") or "unverified")
        d["verification_reason"] = str(d.get("verification_reason") or "")
        d["delivery_status"] = str(d.get("delivery_status") or "pending")
        d["delivery_error"] = str(d.get("delivery_error") or "")
        d["failure_reason"] = str(d.get("failure_reason") or "")
        d["report_path"] = str(d.get("report_path") or "")
        d["task_version"] = int(d.get("task_version") or 1)
        d["instruction_version"] = int(d.get("instruction_version") or 1)
        d["visibility"] = str(d.get("visibility") or "private")
        d["sensitivity"] = str(d.get("sensitivity") or "normal")
        d["source_conv_id"] = str(d.get("source_conv_id") or "")
        d["thread_conv_id"] = str(d.get("thread_conv_id") or "")
        raw_quota = d.get("auth_quota_json") or "{}"
        d["auth_quota_json"] = str(raw_quota)
        try:
            parsed_q = json.loads(raw_quota)
            d["auth_quota"] = parsed_q if isinstance(parsed_q, dict) else {}
        except Exception:
            d["auth_quota"] = {}
        return d

    def create_subagent_task(
        self,
        conversation_id: str,
        title: str,
        goal: str,
        session_id: str = "",
        project_id: str = "general",
        acceptance_criteria: str = "",
        depends_on: list[str] | None = None,
        status: str = "running",
        progress_text: str = "已派发给后台子智能体…",
        outcome: str = "unknown",
        verification_status: str = "unverified",
        verification_reason: str = "",
        delivery_status: str = "pending",
        delivery_error: str = "",
        failure_reason: str = "",
        report_path: str = "",
        task_version: int = 1,
        instruction_version: int = 1,
        visibility: str = "private",
        sensitivity: str = "normal",
        source_conv_id: str = "",
        thread_conv_id: str = "",
        auth_quota_json: str | dict[str, Any] = "{}",
    ) -> dict[str, Any]:
        tid = uuid.uuid4().hex
        now = _utc_now()
        deps = [str(x).strip() for x in (depends_on or []) if str(x).strip()]
        quota_str = (
            json.dumps(auth_quota_json, ensure_ascii=False)
            if isinstance(auth_quota_json, dict)
            else str(auth_quota_json or "{}")
        )
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO subagent_tasks
                (id, conversation_id, session_id, project_id, title, goal, status, progress_text, result, image_url,
                 steps_json, acceptance_criteria, depends_on_json, rework_count,
                 outcome, verification_status, verification_reason, delivery_status, delivery_error,
                 failure_reason, report_path, task_version, instruction_version,
                 visibility, sensitivity, source_conv_id, thread_conv_id, auth_quota_json,
                 created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', NULL, '[]', ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tid,
                    conversation_id,
                    session_id.strip(),
                    (project_id or "general").strip(),
                    title.strip(),
                    goal.strip(),
                    status,
                    progress_text,
                    (acceptance_criteria or "").strip(),
                    json.dumps(deps, ensure_ascii=False),
                    (outcome or "unknown").strip() or "unknown",
                    (verification_status or "unverified").strip() or "unverified",
                    (verification_reason or "").strip(),
                    (delivery_status or "pending").strip() or "pending",
                    (delivery_error or "").strip(),
                    (failure_reason or "").strip(),
                    (report_path or "").strip(),
                    max(1, int(task_version)),
                    max(1, int(instruction_version)),
                    _normalize_visibility(visibility, "private"),
                    _normalize_sensitivity(sensitivity, "normal"),
                    (source_conv_id or "").strip(),
                    (thread_conv_id or "").strip(),
                    quota_str,
                    now,
                    now,
                ),
            )
        return self.get_subagent_task(tid)  # type: ignore[return-value]

    def get_subagent_task(self, task_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM subagent_tasks WHERE id = ?", (task_id,)
            ).fetchone()
            return self._deserialize_task(row) if row else None

    def update_subagent_task(
        self,
        task_id: str,
        status: str | None = None,
        progress_text: str | None = None,
        result: str | None = None,
        image_url: str | None = None,
        steps: list[str] | None = None,
        rework_count: int | None = None,
        goal: str | None = None,
        outcome: str | None = None,
        verification_status: str | None = None,
        verification_reason: str | None = None,
        delivery_status: str | None = None,
        delivery_error: str | None = None,
        failure_reason: str | None = None,
        report_path: str | None = None,
        instruction_version: int | None = None,
        visibility: str | None = None,
        sensitivity: str | None = None,
        source_conv_id: str | None = None,
        thread_conv_id: str | None = None,
        auth_quota_json: str | dict[str, Any] | None = None,
        bump_version: bool = False,
    ) -> dict[str, Any] | None:
        with self._immediate_tx() as conn:
            row = conn.execute(
                "SELECT * FROM subagent_tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if not row:
                return None
            existing = self._deserialize_task(row)
            now = _utc_now()
            new_status = status if status is not None else existing["status"]
            new_progress = progress_text if progress_text is not None else existing["progress_text"]
            new_result = result if result is not None else existing["result"]
            new_img = image_url if image_url is not None else existing["image_url"]
            new_steps = steps if steps is not None else existing.get("steps", [])
            new_rework = rework_count if rework_count is not None else int(existing.get("rework_count", 0))
            new_goal = goal if goal is not None else existing["goal"]
            new_outcome = outcome if outcome is not None else existing["outcome"]
            new_vstatus = verification_status if verification_status is not None else existing["verification_status"]
            new_vreason = verification_reason if verification_reason is not None else existing["verification_reason"]
            new_dstatus = delivery_status if delivery_status is not None else existing["delivery_status"]
            new_derr = delivery_error if delivery_error is not None else existing["delivery_error"]
            new_freason = failure_reason if failure_reason is not None else existing["failure_reason"]
            new_report = report_path if report_path is not None else existing["report_path"]
            new_iver = int(instruction_version) if instruction_version is not None else int(existing["instruction_version"])
            new_vis = _normalize_visibility(visibility, existing["visibility"]) if visibility is not None else existing["visibility"]
            new_sens = _normalize_sensitivity(sensitivity, existing["sensitivity"]) if sensitivity is not None else existing["sensitivity"]
            new_src_conv = source_conv_id.strip() if source_conv_id is not None else existing["source_conv_id"]
            new_thread_conv = thread_conv_id.strip() if thread_conv_id is not None else existing["thread_conv_id"]
            if auth_quota_json is None:
                new_quota = existing["auth_quota_json"]
            elif isinstance(auth_quota_json, dict):
                new_quota = json.dumps(auth_quota_json, ensure_ascii=False)
            else:
                new_quota = str(auth_quota_json)
            new_tver = int(existing["task_version"]) + (1 if bump_version else 0)
            conn.execute(
                """
                UPDATE subagent_tasks
                SET status = ?, progress_text = ?, result = ?, image_url = ?,
                    steps_json = ?, rework_count = ?, goal = ?,
                    outcome = ?, verification_status = ?, verification_reason = ?,
                    delivery_status = ?, delivery_error = ?, failure_reason = ?,
                    report_path = ?, task_version = ?, instruction_version = ?,
                    visibility = ?, sensitivity = ?, source_conv_id = ?,
                    thread_conv_id = ?, auth_quota_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_status,
                    new_progress,
                    new_result,
                    new_img,
                    json.dumps(new_steps, ensure_ascii=False),
                    new_rework,
                    new_goal,
                    new_outcome,
                    new_vstatus,
                    new_vreason,
                    new_dstatus,
                    new_derr,
                    new_freason,
                    new_report,
                    new_tver,
                    new_iver,
                    new_vis,
                    new_sens,
                    new_src_conv,
                    new_thread_conv,
                    new_quota,
                    now,
                    task_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM subagent_tasks WHERE id = ?", (task_id,)
            ).fetchone()
            return self._deserialize_task(updated) if updated else None

    def complete_task_execution_tx(
        self,
        task_id: str,
        *,
        expected_version: int | None = None,
        status: str,
        outcome: str,
        verification_status: str,
        verification_reason: str = "",
        delivery_status: str = "pending",
        result_summary: str = "",
        report_path: str = "",
        failure_reason: str = "",
        session_id: str = "",
        session_status: str = "idle",
        bot_name: str = "",
        bot_status: str = "idle",
        progress_text: str | None = None,
        steps: list[str] | None = None,
        image_url: str | None = None,
        bot_conv_id: str = "",
    ) -> tuple[bool, int]:
        """Atomically finalize task execution, session status, and bot status in one SQLite transaction."""
        now = _utc_now()
        with self._immediate_tx() as conn:
            row = conn.execute(
                "SELECT * FROM subagent_tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if not row:
                return False, 0
            cur_version = int(row["task_version"] or 1)
            if expected_version is not None and cur_version != expected_version:
                return False, cur_version

            new_version = cur_version + 1
            next_result = result_summary if result_summary != "" else (row["result"] or "")
            next_report = report_path if report_path != "" else (row["report_path"] or "")
            next_progress = progress_text if progress_text is not None else (row["progress_text"] or "")
            next_steps = (
                json.dumps(steps, ensure_ascii=False)
                if steps is not None
                else (row["steps_json"] or "[]")
            )
            next_img = image_url if image_url is not None else row["image_url"]

            if expected_version is not None:
                cur = conn.execute(
                    """
                    UPDATE subagent_tasks
                    SET status = ?, outcome = ?, verification_status = ?, verification_reason = ?,
                        delivery_status = ?, result = ?, report_path = ?, failure_reason = ?,
                        progress_text = ?, steps_json = ?, image_url = ?,
                        task_version = ?, updated_at = ?
                    WHERE id = ? AND task_version = ?
                    """,
                    (
                        status,
                        outcome,
                        verification_status,
                        verification_reason,
                        delivery_status,
                        next_result,
                        next_report,
                        failure_reason,
                        next_progress,
                        next_steps,
                        next_img,
                        new_version,
                        now,
                        task_id,
                        expected_version,
                    ),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE subagent_tasks
                    SET status = ?, outcome = ?, verification_status = ?, verification_reason = ?,
                        delivery_status = ?, result = ?, report_path = ?, failure_reason = ?,
                        progress_text = ?, steps_json = ?, image_url = ?,
                        task_version = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        status,
                        outcome,
                        verification_status,
                        verification_reason,
                        delivery_status,
                        next_result,
                        next_report,
                        failure_reason,
                        next_progress,
                        next_steps,
                        next_img,
                        new_version,
                        now,
                        task_id,
                    ),
                )
            if cur.rowcount == 0:
                return False, cur_version

            eff_sid = (session_id or row["session_id"] or "").strip()
            if eff_sid:
                conn.execute(
                    """
                    UPDATE subagent_sessions
                    SET status = ?, last_task_id = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (session_status, task_id, now, eff_sid),
                )

            # Update bot status on conversations (mygrok's bot roster table)
            updated_bot = 0
            if bot_conv_id and bot_conv_id.strip():
                bc = conn.execute(
                    "UPDATE conversations SET bot_status = ?, updated_at = ? WHERE id = ?",
                    (bot_status, now, bot_conv_id.strip()),
                )
                updated_bot = bc.rowcount
            if updated_bot == 0 and eff_sid:
                bc = conn.execute(
                    "UPDATE conversations SET bot_status = ?, updated_at = ? WHERE session_id = ?",
                    (bot_status, now, eff_sid),
                )
                updated_bot = bc.rowcount
            if updated_bot == 0 and bot_name and bot_name.strip():
                conn.execute(
                    """
                    UPDATE conversations
                    SET bot_status = ?, updated_at = ?
                    WHERE title = ? AND kind IN ('worker', 'master')
                    """,
                    (bot_status, now, bot_name.strip()),
                )

            return True, new_version

    def update_task_delivery_status(
        self,
        task_id: str,
        *,
        delivery_status: str,
        delivery_error: str = "",
        expected_version: int | None = None,
    ) -> bool:
        """Independently update report delivery state without touching execution outcome or counters."""
        now = _utc_now()
        with self._immediate_tx() as conn:
            if expected_version is not None:
                cur = conn.execute(
                    """
                    UPDATE subagent_tasks
                    SET delivery_status = ?, delivery_error = ?, updated_at = ?
                    WHERE id = ? AND task_version = ?
                    """,
                    (delivery_status, delivery_error, now, task_id, expected_version),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE subagent_tasks
                    SET delivery_status = ?, delivery_error = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (delivery_status, delivery_error, now, task_id),
                )
            return cur.rowcount > 0

    def claim_queued_subagent_task(self, task_id: str) -> bool:
        """Atomic CAS: transition a queued DAG task to running exactly once."""
        now = _utc_now()
        with self._immediate_tx() as conn:
            cur = conn.execute(
                """
                UPDATE subagent_tasks
                SET status = 'running',
                    task_version = COALESCE(task_version, 1) + 1,
                    updated_at = ?
                WHERE id = ? AND status = 'queued'
                """,
                (now, task_id),
            )
            return cur.rowcount > 0

    def list_subagent_tasks(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM subagent_tasks ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [self._deserialize_task(r) for r in rows]

    def list_queued_tasks(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM subagent_tasks WHERE status = 'queued' ORDER BY created_at ASC"
            ).fetchall()
            return [self._deserialize_task(r) for r in rows]

    # --- Project Shared Blackboards (Task Ledgers) ---

    def get_blackboard(self, project_id: str) -> dict[str, Any]:
        pid = (project_id or "general").strip().lower() or "general"
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM project_blackboards WHERE project_id = ?", (pid,)
            ).fetchone()
            if row:
                d = dict(row)
                d["visibility"] = str(d.get("visibility") or "team")
                d["version"] = int(d.get("version") or 1)
                d["observed_at"] = str(d.get("observed_at") or "")
                return d
        return {
            "project_id": pid,
            "content": "",
            "updated_by": "",
            "visibility": "team",
            "version": 0,
            "observed_at": "",
            "updated_at": "",
        }

    def update_blackboard(
        self,
        project_id: str,
        content: str,
        updated_by: str = "yuki",
        mode: str = "append",
        visibility: str | None = None,
        expected_version: int | None = None,
        observed_at: str = "",
    ) -> dict[str, Any]:
        pid = (project_id or "general").strip().lower() or "general"
        now = _utc_now()
        clean = (content or "").strip()
        clean_obs = (observed_at or "").strip()
        with self._immediate_tx() as conn:
            row = conn.execute(
                "SELECT * FROM project_blackboards WHERE project_id = ?", (pid,)
            ).fetchone()
            if row:
                cur_ver = int(row["version"] or 1)
                cur_content = str(row["content"] or "")
                cur_vis = str(row["visibility"] or "team")
                cur_obs = str(row["observed_at"] or "")
                if expected_version is not None and cur_ver != expected_version:
                    d = dict(row)
                    d["visibility"] = cur_vis
                    d["version"] = cur_ver
                    d["observed_at"] = cur_obs
                    d["applied"] = False
                    d["conflict"] = True
                    return d
                if clean_obs and cur_obs and _is_earlier_observed_at(clean_obs, cur_obs):
                    d = dict(row)
                    d["visibility"] = cur_vis
                    d["version"] = cur_ver
                    d["observed_at"] = cur_obs
                    d["applied"] = False
                    d["stale"] = True
                    return d
                if mode == "replace" or not cur_content:
                    final_text = clean[:12000]
                else:
                    final_text = f"{cur_content.rstrip()}\n\n{clean}"[-12000:]
                next_ver = cur_ver + 1
                next_vis = _normalize_visibility(visibility, cur_vis) if visibility is not None else cur_vis
                next_obs = clean_obs or cur_obs
                conn.execute(
                    """
                    UPDATE project_blackboards
                    SET content = ?, updated_by = ?, visibility = ?, version = ?, observed_at = ?, updated_at = ?
                    WHERE project_id = ?
                    """,
                    (final_text, updated_by[:40], next_vis, next_ver, next_obs, now, pid),
                )
            else:
                if expected_version is not None and expected_version != 0:
                    return {
                        "project_id": pid,
                        "content": "",
                        "updated_by": "",
                        "visibility": "team",
                        "version": 0,
                        "observed_at": "",
                        "updated_at": "",
                        "applied": False,
                        "conflict": True,
                    }
                final_text = clean[:12000]
                next_vis = _normalize_visibility(visibility, "team")
                conn.execute(
                    """
                    INSERT INTO project_blackboards
                    (project_id, content, updated_by, visibility, version, observed_at, updated_at)
                    VALUES (?, ?, ?, ?, 1, ?, ?)
                    """,
                    (pid, final_text, updated_by[:40], next_vis, clean_obs, now),
                )
            saved = conn.execute(
                "SELECT * FROM project_blackboards WHERE project_id = ?", (pid,)
            ).fetchone()
            d = dict(saved)
            d["visibility"] = str(d.get("visibility") or "team")
            d["version"] = int(d.get("version") or 1)
            d["observed_at"] = str(d.get("observed_at") or "")
            d["applied"] = True
            return d

    def list_blackboards(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM project_blackboards ORDER BY updated_at DESC LIMIT 30"
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["visibility"] = str(d.get("visibility") or "team")
                d["version"] = int(d.get("version") or 1)
                d["observed_at"] = str(d.get("observed_at") or "")
                out.append(d)
            return out

    def set_conversation_codex_thread(self, conv_id: str, thread_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE conversations SET codex_thread_id = ? WHERE id = ?",
                ((thread_id or "").strip(), conv_id),
            )

    def set_session_codex_thread(self, session_id: str, thread_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE subagent_sessions SET codex_thread_id = ? WHERE id = ?",
                ((thread_id or "").strip(), session_id),
            )

    def delete_subagent_task(self, task_id: str) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM subagent_tasks WHERE id = ?", (task_id,))
            return cur.rowcount > 0

    def fail_orphaned_running_tasks(self) -> int:
        """Restart recovery: mark orphaned running tasks and orphaned/cascading queued DAG tasks as failed.
        NEVER resets action_grants."""
        now = _utc_now()
        with self._immediate_tx() as conn:
            cur = conn.execute(
                """
                UPDATE subagent_tasks
                SET status = 'failed',
                    outcome = 'unknown',
                    failure_reason = 'orphaned_on_restart',
                    progress_text = '服务重启已中止',
                    task_version = COALESCE(task_version, 1) + 1,
                    updated_at = ?
                WHERE status = 'running'
                """,
                (now,),
            )
            failed_count = cur.rowcount

            conn.execute(
                """
                UPDATE subagent_sessions
                SET status = 'idle', updated_at = ?
                WHERE status = 'running'
                """,
                (now,),
            )
            conn.execute(
                """
                UPDATE conversations
                SET bot_status = 'idle', updated_at = ?
                WHERE bot_status = 'running'
                """,
                (now,),
            )

            # Cascade-fail queued DAG tasks whose upstream failed, was cancelled, or is missing
            status_map = {
                str(r["id"]): str(r["status"])
                for r in conn.execute("SELECT id, status FROM subagent_tasks").fetchall()
            }
            changed = True
            while changed:
                changed = False
                queued_rows = conn.execute(
                    "SELECT id, depends_on_json FROM subagent_tasks WHERE status = 'queued'"
                ).fetchall()
                for qr in queued_rows:
                    qid = str(qr["id"])
                    try:
                        deps = json.loads(qr["depends_on_json"] or "[]")
                        if not isinstance(deps, list):
                            deps = []
                    except Exception:
                        deps = []
                    if not deps:
                        continue
                    broken = any(
                        (str(dep) not in status_map)
                        or (status_map[str(dep)] in ("failed", "cancelled"))
                        for dep in deps
                    )
                    if broken:
                        uc = conn.execute(
                            """
                            UPDATE subagent_tasks
                            SET status = 'failed',
                                outcome = 'blocked',
                                failure_reason = 'upstream_failed_or_missing',
                                progress_text = '前置依赖失败或缺失，已中止',
                                task_version = COALESCE(task_version, 1) + 1,
                                updated_at = ?
                            WHERE id = ? AND status = 'queued'
                            """,
                            (now, qid),
                        )
                        if uc.rowcount > 0:
                            status_map[qid] = "failed"
                            failed_count += uc.rowcount
                            changed = True

            return failed_count

    # --- Action Receipts (Idempotency & External Side-Effect Ledger) ---

    def get_action_receipt(self, action_key: str) -> dict[str, Any] | None:
        key = (action_key or "").strip()
        if not key:
            return None
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM action_receipts WHERE action_key = ?", (key,)
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["instruction_version"] = int(d.get("instruction_version") or 1)
            return d

    def upsert_action_receipt(
        self,
        action_key: str,
        tool_name: str,
        status: str = "pending",
        task_id: str = "",
        session_id: str = "",
        conversation_id: str = "",
        actor: str = "",
        risk_level: str = "normal",
        args_hash: str = "",
        instruction_version: int = 1,
        result_summary: str = "",
        external_receipt: str = "",
        receipt_id: str | None = None,
    ) -> dict[str, Any]:
        key = (action_key or "").strip()
        if not key:
            raise ValueError("action_key must be non-empty")
        rid = (receipt_id or uuid.uuid4().hex).strip()
        now = _utc_now()
        clean_tool = (tool_name or "").strip()
        clean_status = (status or "pending").strip() or "pending"
        with self._immediate_tx() as conn:
            conn.execute(
                """
                INSERT INTO action_receipts
                (id, action_key, task_id, session_id, conversation_id, actor, tool_name,
                 risk_level, args_hash, instruction_version, status, result_summary,
                 external_receipt, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(action_key) DO UPDATE SET
                    task_id = CASE WHEN excluded.task_id != '' THEN excluded.task_id ELSE action_receipts.task_id END,
                    session_id = CASE WHEN excluded.session_id != '' THEN excluded.session_id ELSE action_receipts.session_id END,
                    conversation_id = CASE WHEN excluded.conversation_id != '' THEN excluded.conversation_id ELSE action_receipts.conversation_id END,
                    actor = CASE WHEN excluded.actor != '' THEN excluded.actor ELSE action_receipts.actor END,
                    tool_name = CASE WHEN excluded.tool_name != '' THEN excluded.tool_name ELSE action_receipts.tool_name END,
                    risk_level = CASE WHEN excluded.risk_level != '' THEN excluded.risk_level ELSE action_receipts.risk_level END,
                    args_hash = CASE WHEN excluded.args_hash != '' THEN excluded.args_hash ELSE action_receipts.args_hash END,
                    instruction_version = excluded.instruction_version,
                    status = excluded.status,
                    result_summary = CASE WHEN excluded.result_summary != '' THEN excluded.result_summary ELSE action_receipts.result_summary END,
                    external_receipt = CASE WHEN excluded.external_receipt != '' THEN excluded.external_receipt ELSE action_receipts.external_receipt END,
                    updated_at = excluded.updated_at
                """,
                (
                    rid,
                    key,
                    (task_id or "").strip(),
                    (session_id or "").strip(),
                    (conversation_id or "").strip(),
                    (actor or "").strip(),
                    clean_tool,
                    (risk_level or "normal").strip() or "normal",
                    (args_hash or "").strip(),
                    max(1, int(instruction_version)),
                    clean_status,
                    result_summary or "",
                    external_receipt or "",
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM action_receipts WHERE action_key = ?", (key,)
            ).fetchone()
            d = dict(row)
            d["instruction_version"] = int(d.get("instruction_version") or 1)
            return d

    def list_action_receipts(
        self, task_id: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if task_id:
                rows = conn.execute(
                    "SELECT * FROM action_receipts WHERE task_id = ? ORDER BY created_at DESC LIMIT ?",
                    (task_id.strip(), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM action_receipts ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["instruction_version"] = int(d.get("instruction_version") or 1)
                out.append(d)
            return out

    # --- Action Grants (Atomic Quota-Bound Authorization) ---

    def create_action_grant(
        self,
        grant_key: str,
        tool_pattern: str,
        task_id: str = "",
        scope_type: str = "task",
        scope_id: str = "",
        max_calls: int = 1,
        expires_at: str = "",
        granted_by: str = "",
        status: str = "active",
    ) -> dict[str, Any]:
        key = (grant_key or "").strip()
        if not key:
            raise ValueError("grant_key must be non-empty")
        gid = uuid.uuid4().hex
        now = _utc_now()
        clean_max = max(0, int(max_calls))
        with self._immediate_tx() as conn:
            # INSERT OR IGNORE guarantees rework/restart NEVER resets an existing grant's used_calls or status
            conn.execute(
                """
                INSERT OR IGNORE INTO action_grants
                (id, grant_key, task_id, scope_type, scope_id, tool_pattern,
                 max_calls, used_calls, status, expires_at, granted_by, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
                """,
                (
                    gid,
                    key,
                    (task_id or "").strip(),
                    (scope_type or "task").strip() or "task",
                    (scope_id or "").strip(),
                    (tool_pattern or "").strip(),
                    clean_max,
                    (status or "active").strip() or "active",
                    (expires_at or "").strip(),
                    (granted_by or "").strip(),
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM action_grants WHERE grant_key = ?", (key,)
            ).fetchone()
            d = dict(row)
            d["max_calls"] = int(d.get("max_calls") or 0)
            d["used_calls"] = int(d.get("used_calls") or 0)
            return d

    def get_action_grant(self, grant_key: str) -> dict[str, Any] | None:
        key = (grant_key or "").strip()
        if not key:
            return None
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM action_grants WHERE grant_key = ?", (key,)
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["max_calls"] = int(d.get("max_calls") or 0)
            d["used_calls"] = int(d.get("used_calls") or 0)
            return d

    def consume_action_grant(self, grant_key: str, count: int = 1) -> bool:
        """Atomically deduct quota from an active grant. Rework/restart never resets consumed quota."""
        key = (grant_key or "").strip()
        step = int(count)
        if not key or step <= 0:
            return False
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        with self._immediate_tx() as conn:
            row = conn.execute(
                "SELECT expires_at, status FROM action_grants WHERE grant_key = ?",
                (key,),
            ).fetchone()
            if not row or row["status"] != "active":
                return False
            exp_raw = str(row["expires_at"] or "").strip()
            if exp_raw:
                exp_dt = _parse_iso_ts(exp_raw)
                if exp_dt is not None and exp_dt <= now_dt:
                    conn.execute(
                        "UPDATE action_grants SET status = 'expired', updated_at = ? WHERE grant_key = ? AND status = 'active'",
                        (now, key),
                    )
                    return False
            cur = conn.execute(
                """
                UPDATE action_grants
                SET used_calls = used_calls + ?,
                    status = CASE WHEN used_calls + ? >= max_calls THEN 'exhausted' ELSE status END,
                    updated_at = ?
                WHERE grant_key = ?
                  AND status = 'active'
                  AND used_calls + ? <= max_calls
                """,
                (step, step, now, key, step),
            )
            return cur.rowcount > 0

    def revoke_action_grant(self, grant_key: str) -> bool:
        key = (grant_key or "").strip()
        if not key:
            return False
        now = _utc_now()
        with self._immediate_tx() as conn:
            cur = conn.execute(
                """
                UPDATE action_grants
                SET status = 'revoked', updated_at = ?
                WHERE grant_key = ? AND status != 'revoked'
                """,
                (now, key),
            )
            return cur.rowcount > 0

    # --- Task Instructions (Mid-Flight Versioned Directives) ---

    def add_task_instruction(
        self,
        task_id: str,
        session_id: str,
        content: str,
        sender: str = "user",
        intent: str = "update",
    ) -> dict[str, Any]:
        tid = (task_id or "").strip()
        if not tid:
            raise ValueError("task_id must be non-empty")
        iid = uuid.uuid4().hex
        now = _utc_now()
        with self._immediate_tx() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS max_ver FROM task_instructions WHERE task_id = ?",
                (tid,),
            ).fetchone()
            next_ver = int(row["max_ver"] or 0) + 1
            conn.execute(
                """
                INSERT INTO task_instructions
                (id, task_id, session_id, version, sender, content, intent, status, created_at, adopted_at, applied_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'received', ?, '', '')
                """,
                (
                    iid,
                    tid,
                    (session_id or "").strip(),
                    next_ver,
                    (sender or "user").strip() or "user",
                    (content or "").strip(),
                    (intent or "update").strip() or "update",
                    now,
                ),
            )
            saved = conn.execute(
                "SELECT * FROM task_instructions WHERE id = ?", (iid,)
            ).fetchone()
            d = dict(saved)
            d["version"] = int(d["version"])
            return d

    def list_task_instructions(
        self, task_id: str, after_version: int = 0
    ) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM task_instructions
                WHERE task_id = ? AND version > ?
                ORDER BY version ASC
                """,
                ((task_id or "").strip(), int(after_version)),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["version"] = int(d["version"])
                out.append(d)
            return out

    def mark_task_instructions_status(
        self, task_id: str, up_to_version: int, status: str
    ) -> int:
        tid = (task_id or "").strip()
        st = (status or "").strip()
        ver = int(up_to_version)
        if not tid or not st:
            return 0
        now = _utc_now()
        with self._immediate_tx() as conn:
            if st == "adopted":
                cur = conn.execute(
                    """
                    UPDATE task_instructions
                    SET status = 'adopted',
                        adopted_at = CASE WHEN adopted_at = '' THEN ? ELSE adopted_at END
                    WHERE task_id = ? AND version <= ? AND status = 'received'
                    """,
                    (now, tid, ver),
                )
            elif st == "applied":
                cur = conn.execute(
                    """
                    UPDATE task_instructions
                    SET status = 'applied',
                        adopted_at = CASE WHEN adopted_at = '' THEN ? ELSE adopted_at END,
                        applied_at = CASE WHEN applied_at = '' THEN ? ELSE applied_at END
                    WHERE task_id = ? AND version <= ? AND status IN ('received', 'adopted')
                    """,
                    (now, now, tid, ver),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE task_instructions
                    SET status = ?
                    WHERE task_id = ? AND version <= ?
                    """,
                    (st, tid, ver),
                )
            return cur.rowcount

    def get_latest_instruction(
        self, task_id: str, intent: str | None = None
    ) -> dict[str, Any] | None:
        tid = (task_id or "").strip()
        if not tid:
            return None
        with self.connect() as conn:
            if intent is not None and intent.strip():
                row = conn.execute(
                    """
                    SELECT * FROM task_instructions
                    WHERE task_id = ? AND intent = ?
                    ORDER BY version DESC LIMIT 1
                    """,
                    (tid, intent.strip()),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT * FROM task_instructions
                    WHERE task_id = ?
                    ORDER BY version DESC LIMIT 1
                    """,
                    (tid,),
                ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["version"] = int(d["version"])
            return d

    # --- PC Bridge Jobs (Durable Execution & Device Ownership Guard) ---

    def upsert_pc_job(
        self,
        job_id: str,
        action: str,
        device_id: str = "",
        conn_id: str = "",
        task_id: str = "",
        args_json: str | dict[str, Any] = "{}",
        status: str = "running",
        result_json: str | dict[str, Any] = "",
        error: str = "",
        completed_at: str = "",
    ) -> dict[str, Any]:
        jid = (job_id or "").strip()
        if not jid:
            raise ValueError("job_id must be non-empty")
        now = _utc_now()
        args_str = (
            json.dumps(args_json, ensure_ascii=False)
            if isinstance(args_json, (dict, list))
            else str(args_json or "{}")
        )
        res_str = (
            json.dumps(result_json, ensure_ascii=False)
            if isinstance(result_json, (dict, list))
            else str(result_json or "")
        )
        clean_status = (status or "running").strip() or "running"
        is_terminal = clean_status in ("done", "completed", "failed", "cancelled", "timed_out", "disconnected")
        eff_completed = (completed_at or "").strip() or (now if is_terminal else "")
        with self._immediate_tx() as conn:
            conn.execute(
                """
                INSERT INTO pc_jobs
                (job_id, device_id, conn_id, task_id, action, args_json, status,
                 result_json, error, created_at, updated_at, completed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    device_id = CASE WHEN excluded.device_id != '' THEN excluded.device_id ELSE pc_jobs.device_id END,
                    conn_id = CASE WHEN excluded.conn_id != '' THEN excluded.conn_id ELSE pc_jobs.conn_id END,
                    task_id = CASE WHEN excluded.task_id != '' THEN excluded.task_id ELSE pc_jobs.task_id END,
                    action = CASE WHEN excluded.action != '' THEN excluded.action ELSE pc_jobs.action END,
                    args_json = excluded.args_json,
                    status = excluded.status,
                    result_json = CASE WHEN excluded.result_json != '' THEN excluded.result_json ELSE pc_jobs.result_json END,
                    error = CASE WHEN excluded.error != '' THEN excluded.error ELSE pc_jobs.error END,
                    updated_at = excluded.updated_at,
                    completed_at = CASE WHEN excluded.completed_at != '' THEN excluded.completed_at ELSE pc_jobs.completed_at END
                """,
                (
                    jid,
                    (device_id or "").strip(),
                    (conn_id or "").strip(),
                    (task_id or "").strip(),
                    (action or "").strip(),
                    args_str,
                    clean_status,
                    res_str,
                    error or "",
                    now,
                    now,
                    eff_completed,
                ),
            )
            row = conn.execute(
                "SELECT * FROM pc_jobs WHERE job_id = ?", (jid,)
            ).fetchone()
            return dict(row)

    def get_pc_job(self, job_id: str) -> dict[str, Any] | None:
        jid = (job_id or "").strip()
        if not jid:
            return None
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM pc_jobs WHERE job_id = ?", (jid,)
            ).fetchone()
            return dict(row) if row else None

    def list_active_pc_jobs(
        self, task_id: str | None = None, conn_id: str | None = None
    ) -> list[dict[str, Any]]:
        conditions = ["status IN ('pending', 'queued', 'running')"]
        params: list[Any] = []
        if task_id is not None and task_id.strip():
            conditions.append("task_id = ?")
            params.append(task_id.strip())
        if conn_id is not None and conn_id.strip():
            conditions.append("conn_id = ?")
            params.append(conn_id.strip())
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM pc_jobs WHERE {' AND '.join(conditions)} ORDER BY created_at ASC",
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def update_pc_job_status(
        self,
        job_id: str,
        *,
        status: str,
        device_id: str | None = None,
        result_json: str | dict[str, Any] | None = None,
        error: str | None = None,
    ) -> bool:
        """Update PC job status. Rejects writes if device_id does not match the job's owner device."""
        jid = (job_id or "").strip()
        if not jid:
            return False
        now = _utc_now()
        clean_status = (status or "").strip()
        if not clean_status:
            return False
        with self._immediate_tx() as conn:
            row = conn.execute(
                "SELECT * FROM pc_jobs WHERE job_id = ?", (jid,)
            ).fetchone()
            if not row:
                return False
            if device_id is not None:
                owner_device = str(row["device_id"] or "").strip()
                req_device = str(device_id or "").strip()
                if req_device != owner_device:
                    return False

            if result_json is None:
                next_result = row["result_json"]
            elif isinstance(result_json, (dict, list)):
                next_result = json.dumps(result_json, ensure_ascii=False)
            else:
                next_result = str(result_json)
            next_error = error if error is not None else row["error"]
            is_terminal = clean_status in ("done", "completed", "failed", "cancelled", "timed_out", "disconnected")
            next_completed = now if (is_terminal and not row["completed_at"]) else row["completed_at"]
            cur = conn.execute(
                """
                UPDATE pc_jobs
                SET status = ?, result_json = ?, error = ?, updated_at = ?, completed_at = ?
                WHERE job_id = ?
                """,
                (clean_status, next_result, next_error, now, next_completed, jid),
            )
            return cur.rowcount > 0

    # --- FIFO Message Queue (OpenBot Queue + Edit Hold) ---

    @staticmethod
    def _deserialize_queued_message(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["position"] = int(d.get("position") or 0)
        raw_att = str(d.get("attachments_json") or "[]")
        d["attachments_json"] = raw_att
        try:
            parsed = json.loads(raw_att)
            d["attachments"] = parsed if isinstance(parsed, list) else []
        except Exception:
            d["attachments"] = []
        return d

    def enqueue_chat_message(
        self,
        conversation_id: str,
        content: str,
        thread_id: str = "",
        sender: str = "user",
        attachments_json: str | list[Any] = "[]",
    ) -> dict[str, Any]:
        cid = (conversation_id or "").strip()
        tid = (thread_id or "").strip()
        if not cid:
            raise ValueError("conversation_id must be non-empty")
        mid = uuid.uuid4().hex
        now = _utc_now()
        att_str = (
            json.dumps(attachments_json, ensure_ascii=False)
            if isinstance(attachments_json, list)
            else str(attachments_json or "[]")
        )
        with self._immediate_tx() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(MAX(position), 0) AS max_pos
                FROM message_queue
                WHERE conversation_id = ? AND thread_id = ?
                """,
                (cid, tid),
            ).fetchone()
            pos = int(row["max_pos"] or 0) + 1
            conn.execute(
                """
                INSERT INTO message_queue
                (id, conversation_id, thread_id, sender, content, attachments_json,
                 status, position, edit_token, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, '', ?, ?)
                """,
                (
                    mid,
                    cid,
                    tid,
                    (sender or "user").strip() or "user",
                    (content or "").strip(),
                    att_str,
                    pos,
                    now,
                    now,
                ),
            )
            saved = conn.execute(
                "SELECT * FROM message_queue WHERE id = ?", (mid,)
            ).fetchone()
            return self._deserialize_queued_message(saved)

    def list_queued_messages(
        self,
        conversation_id: str,
        thread_id: str = "",
        include_editing: bool = True,
    ) -> list[dict[str, Any]]:
        cid = (conversation_id or "").strip()
        tid = (thread_id or "").strip()
        status_sql = "status IN ('queued', 'editing')" if include_editing else "status = 'queued'"
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM message_queue
                WHERE conversation_id = ? AND thread_id = ? AND {status_sql}
                ORDER BY position ASC, created_at ASC
                """,
                (cid, tid),
            ).fetchall()
            return [self._deserialize_queued_message(r) for r in rows]

    def hold_queued_message_for_edit(
        self, msg_id: str, edit_token: str
    ) -> dict[str, Any] | None:
        mid = (msg_id or "").strip()
        tok = (edit_token or "").strip()
        if not mid or not tok:
            return None
        now = _utc_now()
        with self._immediate_tx() as conn:
            cur = conn.execute(
                """
                UPDATE message_queue
                SET status = 'editing', edit_token = ?, updated_at = ?
                WHERE id = ? AND status = 'queued'
                """,
                (tok, now, mid),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM message_queue WHERE id = ?", (mid,)
            ).fetchone()
            return self._deserialize_queued_message(row) if row else None

    def update_queued_message(
        self, msg_id: str, edit_token: str, content: str
    ) -> dict[str, Any] | None:
        mid = (msg_id or "").strip()
        tok = (edit_token or "").strip()
        if not mid or not tok:
            return None
        now = _utc_now()
        with self._immediate_tx() as conn:
            cur = conn.execute(
                """
                UPDATE message_queue
                SET content = ?, status = 'queued', edit_token = '', updated_at = ?
                WHERE id = ? AND status = 'editing' AND edit_token = ?
                """,
                ((content or "").strip(), now, mid, tok),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM message_queue WHERE id = ?", (mid,)
            ).fetchone()
            return self._deserialize_queued_message(row) if row else None

    def cancel_queued_message(self, msg_id: str) -> bool:
        mid = (msg_id or "").strip()
        if not mid:
            return False
        now = _utc_now()
        with self._immediate_tx() as conn:
            cur = conn.execute(
                """
                UPDATE message_queue
                SET status = 'cancelled', edit_token = '', updated_at = ?
                WHERE id = ? AND status IN ('queued', 'editing')
                """,
                (now, mid),
            )
            return cur.rowcount > 0

    def pop_next_queued_message(
        self,
        conversation_id: str,
        thread_id: str = "",
        skip_editing: bool = False,
    ) -> dict[str, Any] | None:
        """Atomically pop the next FIFO queued message.
        By default enforces strict FIFO: if the head message is held for edit, waits (returns None)."""
        cid = (conversation_id or "").strip()
        tid = (thread_id or "").strip()
        if not cid:
            return None
        now = _utc_now()
        with self._immediate_tx() as conn:
            if skip_editing:
                head = conn.execute(
                    """
                    SELECT * FROM message_queue
                    WHERE conversation_id = ? AND thread_id = ? AND status = 'queued'
                    ORDER BY position ASC, created_at ASC
                    LIMIT 1
                    """,
                    (cid, tid),
                ).fetchone()
            else:
                head = conn.execute(
                    """
                    SELECT * FROM message_queue
                    WHERE conversation_id = ? AND thread_id = ? AND status IN ('queued', 'editing')
                    ORDER BY position ASC, created_at ASC
                    LIMIT 1
                    """,
                    (cid, tid),
                ).fetchone()
                if head and head["status"] == "editing":
                    return None
            if not head:
                return None
            cur = conn.execute(
                """
                UPDATE message_queue
                SET status = 'dispatched', edit_token = '', updated_at = ?
                WHERE id = ? AND status = 'queued'
                """,
                (now, head["id"]),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM message_queue WHERE id = ?", (head["id"],)
            ).fetchone()
            return self._deserialize_queued_message(row) if row else None

    # --- MCP Servers ---

    def _deserialize_mcp(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["enabled"] = bool(d["enabled"])
        try:
            d["tools_cache"] = json.loads(d.get("tools_cache") or "[]")
        except Exception:
            d["tools_cache"] = []
        return d

    def list_mcp_servers(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM mcp_servers ORDER BY created_at ASC").fetchall()
            return [self._deserialize_mcp(r) for r in rows]

    def get_mcp_server(self, server_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM mcp_servers WHERE id = ?", (server_id,)).fetchone()
            return self._deserialize_mcp(row) if row else None

    def create_mcp_server(
        self, name: str, url: str, auth_header: str = "", enabled: bool = True
    ) -> dict[str, Any]:
        sid = uuid.uuid4().hex
        now = _utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO mcp_servers (id, name, url, auth_header, enabled, tools_cache, last_sync_at, created_at)
                VALUES (?, ?, ?, ?, ?, '[]', NULL, ?)
                """,
                (sid, name.strip(), url.strip(), auth_header.strip(), 1 if enabled else 0, now),
            )
        return self.get_mcp_server(sid)  # type: ignore[return-value]

    def update_mcp_server(
        self,
        server_id: str,
        name: str | None = None,
        url: str | None = None,
        auth_header: str | None = None,
        enabled: bool | None = None,
        tools_cache: list[dict[str, Any]] | None = None,
        last_sync_at: str | None = None,
    ) -> dict[str, Any] | None:
        cur = self.get_mcp_server(server_id)
        if not cur:
            return None
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE mcp_servers
                SET name = ?, url = ?, auth_header = ?, enabled = ?, tools_cache = ?, last_sync_at = ?
                WHERE id = ?
                """,
                (
                    name.strip() if name is not None else cur["name"],
                    url.strip() if url is not None else cur["url"],
                    auth_header.strip() if auth_header is not None else cur["auth_header"],
                    1 if (enabled if enabled is not None else cur["enabled"]) else 0,
                    json.dumps(
                        tools_cache if tools_cache is not None else cur["tools_cache"],
                        ensure_ascii=False,
                    ),
                    last_sync_at if last_sync_at is not None else cur["last_sync_at"],
                    server_id,
                ),
            )
        return self.get_mcp_server(server_id)

    def delete_mcp_server(self, server_id: str) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM mcp_servers WHERE id = ?", (server_id,))
            return cur.rowcount > 0

    def stats(self) -> dict[str, int]:
        with self.connect() as conn:
            return {
                "conversations": conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0],
                "messages": conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
                "memories": conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0],
                "pinned_memories": conn.execute("SELECT COUNT(*) FROM memories WHERE pinned = 1").fetchone()[0],
                "reminders_pending": conn.execute("SELECT COUNT(*) FROM reminders WHERE status = 'pending'").fetchone()[0],
                "tasks_running": conn.execute("SELECT COUNT(*) FROM subagent_tasks WHERE status = 'running'").fetchone()[0],
                "tasks_total": conn.execute("SELECT COUNT(*) FROM subagent_tasks").fetchone()[0],
            }


db = Database()
