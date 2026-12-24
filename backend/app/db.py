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
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.connect() as conn:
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
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS project_blackboards (
                    project_id TEXT PRIMARY KEY,
                    content TEXT NOT NULL DEFAULT '',
                    updated_by TEXT NOT NULL DEFAULT '',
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
                """
            )
            self._seed_default_schedules(conn)
            # Safe migrations for existing SQLite databases on 10400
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
            if "session_id" not in task_cols:
                conn.execute("ALTER TABLE subagent_tasks ADD COLUMN session_id TEXT NOT NULL DEFAULT ''")
            if "project_id" not in task_cols:
                conn.execute("ALTER TABLE subagent_tasks ADD COLUMN project_id TEXT NOT NULL DEFAULT 'general'")
            if "steps_json" not in task_cols:
                conn.execute("ALTER TABLE subagent_tasks ADD COLUMN steps_json TEXT NOT NULL DEFAULT '[]'")
            if "acceptance_criteria" not in task_cols:
                conn.execute("ALTER TABLE subagent_tasks ADD COLUMN acceptance_criteria TEXT NOT NULL DEFAULT ''")
            if "depends_on_json" not in task_cols:
                conn.execute("ALTER TABLE subagent_tasks ADD COLUMN depends_on_json TEXT NOT NULL DEFAULT '[]'")
            if "rework_count" not in task_cols:
                conn.execute("ALTER TABLE subagent_tasks ADD COLUMN rework_count INTEGER NOT NULL DEFAULT 0")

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
            ]
            for col_name, ddl in conv_migrations:
                if col_name not in conv_cols:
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
    ) -> dict[str, Any]:
        nid = uuid.uuid4().hex
        now = _utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO notifications (id, conversation_id, title, body, kind, is_read, created_at)
                VALUES (?, ?, ?, ?, ?, 0, ?)
                """,
                (nid, conversation_id, title.strip(), body.strip(), kind, now),
            )
        return {
            "id": nid,
            "conversation_id": conversation_id,
            "title": title.strip(),
            "body": body.strip(),
            "kind": kind,
            "is_read": False,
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
        return d

    def list_conversations(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT c.id, c.title, c.persona, c.kind, c.avatar, c.role_desc,
                       c.bot_status, c.session_id, c.project_id, c.model_override,
                       c.member_ids, c.group_mode,
                       c.created_at, c.updated_at,
                       (SELECT m.content FROM messages m
                        WHERE m.conversation_id = c.id
                        ORDER BY m.created_at DESC LIMIT 1) AS last_message
                FROM conversations c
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
        clean_sid = (session_id or (f"bot-{cid[:8]}" if clean_kind == "worker" else "")).strip()
        clean_pid = (project_id or ("group-" + cid[:8] if clean_kind == "group" else "general")).strip()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO conversations
                (id, title, persona, kind, avatar, role_desc, bot_status, session_id, project_id, model_override, member_ids, group_mode, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'idle', ?, ?, ?, ?, ?, ?, ?)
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
                    now,
                    now,
                ),
            )
        if clean_kind == "worker" and clean_sid:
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
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE conversations
                SET title = ?, persona = ?, avatar = ?, role_desc = ?,
                    bot_status = ?, session_id = ?, project_id = ?, model_override = ?,
                    member_ids = ?, group_mode = ?, updated_at = ?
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
                    now,
                    conv_id,
                ),
            )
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
    ) -> dict[str, Any]:
        clean = content.strip()
        clean_title = title.strip() or clean[:28]
        clean_tags = [t.strip() for t in (tags or []) if t.strip()]
        clean_key = _normalize_memory_key(memory_key)
        clean_scope = (scope or "global").strip() or "global"
        clean_author = (author_bot or "Yuki").strip() or "Yuki"
        imp = max(1, min(5, int(importance)))
        pin_int = 1 if pinned else 0
        now = _utc_now()
        with self.connect() as conn:
            existing = None
            # 1. Mem0-style key-based upsert: overwrite stale value for the same memory_key
            if clean_key:
                existing = conn.execute(
                    "SELECT * FROM memories WHERE memory_key = ? AND scope = ? LIMIT 1",
                    (clean_key, clean_scope),
                ).fetchone()
                if not existing:
                    existing = conn.execute(
                        "SELECT * FROM memories WHERE memory_key = ? LIMIT 1",
                        (clean_key,),
                    ).fetchone()
            # 2. Same normalized title + category + scope upsert (prevents duplicate facts with tweaked wording)
            if not existing and len(clean_title) >= 4:
                existing = conn.execute(
                    "SELECT * FROM memories WHERE LOWER(title) = LOWER(?) AND category = ? AND scope = ? LIMIT 1",
                    (clean_title, category, clean_scope),
                ).fetchone()
            # 3. Exact content dedup
            if not existing:
                existing = conn.execute(
                    "SELECT * FROM memories WHERE content = ? LIMIT 1", (clean,)
                ).fetchone()

            if existing:
                merged_key = clean_key or (existing["memory_key"] or "")
                merged_pin = 1 if (pin_int or existing["pinned"]) else 0
                conn.execute(
                    """
                    UPDATE memories
                    SET memory_key = ?, scope = ?, author_bot = ?, title = ?, content = ?,
                        category = ?, tags = ?, importance = ?, pinned = ?, source = ?, updated_at = ?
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
            conn.execute(
                """
                INSERT INTO memories
                (id, memory_key, scope, author_bot, title, category, content, tags, importance, pinned, source, access_count, last_accessed_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', ?, ?)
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
    ) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
            if not row:
                return None
            cur = self._deserialize_memory(row)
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
            conn.execute(
                """
                UPDATE memories
                SET memory_key = ?, scope = ?, author_bot = ?, title = ?, content = ?,
                    category = ?, tags = ?, importance = ?, pinned = ?, updated_at = ?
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

    def get_core_memories(self, limit: int = 8) -> list[dict[str, Any]]:
        """Deterministic pinned global core memories (ordered by created_at ASC so static prefix stays cache-stable)."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM memories
                WHERE pinned = 1 AND scope = 'global'
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [self._deserialize_memory(r) for r in rows]

    def search_memories(
        self,
        query: str,
        limit: int = 12,
        scope_project: str | None = None,
        bot_session: str | None = None,
        include_pinned: bool = True,
    ) -> list[dict[str, Any]]:
        """Hybrid CJK-Bigram + English + SQLite FTS5 BM25 + recency/importance/scope memory recall."""
        all_rows = self.list_memories(limit=400)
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
    ) -> dict[str, Any]:
        clean = re.sub(r"\s+", " ", (summary or "").strip())[:320]
        if not clean:
            return {}
        eid = uuid.uuid4().hex
        now = _utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO team_events (id, bot_name, session_id, conversation_id, project_id, kind, summary, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    eid,
                    (bot_name or "Yuki").strip() or "Yuki",
                    (session_id or "").strip(),
                    (conversation_id or "").strip(),
                    (project_id or "general").strip() or "general",
                    (kind or "chat").strip() or "chat",
                    clean,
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
            "bot_name": (bot_name or "Yuki").strip() or "Yuki",
            "session_id": (session_id or "").strip(),
            "conversation_id": (conversation_id or "").strip(),
            "project_id": (project_id or "general").strip() or "general",
            "kind": (kind or "chat").strip() or "chat",
            "summary": clean,
            "created_at": now,
        }

    def list_team_events(
        self,
        limit: int = 12,
        project_id: str | None = None,
    ) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if project_id and project_id != "general":
                # Combine project-specific events + recent global/master events so bots have full awareness
                rows = conn.execute(
                    """
                    SELECT * FROM team_events
                    WHERE project_id = ? OR project_id = 'general' OR bot_name = 'Yuki'
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (project_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM team_events ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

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
    ) -> dict[str, Any]:
        tid = uuid.uuid4().hex
        now = _utc_now()
        deps = [str(x).strip() for x in (depends_on or []) if str(x).strip()]
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO subagent_tasks
                (id, conversation_id, session_id, project_id, title, goal, status, progress_text, result, image_url,
                 steps_json, acceptance_criteria, depends_on_json, rework_count, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', NULL, '[]', ?, ?, 0, ?, ?)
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
    ) -> dict[str, Any] | None:
        existing = self.get_subagent_task(task_id)
        if not existing:
            return None
        now = _utc_now()
        new_status = status if status is not None else existing["status"]
        new_progress = progress_text if progress_text is not None else existing["progress_text"]
        new_result = result if result is not None else existing["result"]
        new_img = image_url if image_url is not None else existing["image_url"]
        new_steps = steps if steps is not None else existing.get("steps", [])
        new_rework = rework_count if rework_count is not None else int(existing.get("rework_count", 0))
        new_goal = goal if goal is not None else existing["goal"]
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE subagent_tasks
                SET status = ?, progress_text = ?, result = ?, image_url = ?,
                    steps_json = ?, rework_count = ?, goal = ?, updated_at = ?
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
                    now,
                    task_id,
                ),
            )
        return self.get_subagent_task(task_id)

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
                return dict(row)
        return {"project_id": pid, "content": "", "updated_by": "", "updated_at": ""}

    def update_blackboard(
        self,
        project_id: str,
        content: str,
        updated_by: str = "yuki",
        mode: str = "append",
    ) -> dict[str, Any]:
        pid = (project_id or "general").strip().lower() or "general"
        now = _utc_now()
        clean = (content or "").strip()
        existing = self.get_blackboard(pid)
        if mode == "replace" or not existing.get("content"):
            final_text = clean[:12000]
        else:
            final_text = f"{existing['content'].rstrip()}\n\n{clean}"[-12000:]
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO project_blackboards (project_id, content, updated_by, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(project_id) DO UPDATE SET
                    content = excluded.content,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                (pid, final_text, updated_by[:40], now),
            )
        return self.get_blackboard(pid)

    def list_blackboards(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM project_blackboards ORDER BY updated_at DESC LIMIT 30"
            ).fetchall()
            return [dict(r) for r in rows]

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
        now = _utc_now()
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE subagent_tasks
                SET status = 'failed',
                    progress_text = '服务重启已中止',
                    updated_at = ?
                WHERE status = 'running'
                """,
                (now,),
            )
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
            return cur.rowcount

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
