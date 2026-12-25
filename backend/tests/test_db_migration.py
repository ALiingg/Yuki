import os
import sqlite3
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor

from app.db import Database


def _new_temp_db_path() -> str:
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    return path


def _cleanup_db_files(path: str) -> None:
    for suffix in ("", "-wal", "-shm"):
        p = path + suffix
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


def test_legacy_sqlite_migration_preserves_data_and_unknown_outcome():
    path = _new_temp_db_path()
    try:
        # Build a legacy SQLite database without any of the new P0/P1/OpenBot columns or tables
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE conversations (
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

            CREATE TABLE memories (
                id TEXT PRIMARY KEY,
                category TEXT NOT NULL DEFAULT 'fact',
                content TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE team_events (
                id TEXT PRIMARY KEY,
                bot_name TEXT NOT NULL DEFAULT 'Yuki',
                session_id TEXT NOT NULL DEFAULT '',
                conversation_id TEXT NOT NULL DEFAULT '',
                project_id TEXT NOT NULL DEFAULT 'general',
                kind TEXT NOT NULL DEFAULT 'chat',
                summary TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE project_blackboards (
                project_id TEXT PRIMARY KEY,
                content TEXT NOT NULL DEFAULT '',
                updated_by TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE notifications (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'heartbeat',
                is_read INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE subagent_tasks (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                title TEXT NOT NULL,
                goal TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'running',
                progress_text TEXT NOT NULL DEFAULT '',
                result TEXT NOT NULL DEFAULT '',
                image_url TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        ts = "2026-01-15T10:00:00+00:00"
        conn.execute(
            "INSERT INTO conversations (id, title, persona, kind, created_at, updated_at) VALUES (?, ?, 'grok', 'worker', ?, ?)",
            ("conv-legacy", "老助手", ts, ts),
        )
        conn.execute(
            "INSERT INTO memories (id, category, content, created_at, updated_at) VALUES (?, 'fact', ?, ?, ?)",
            ("mem-legacy", "老记忆内容保留完整", ts, ts),
        )
        conn.execute(
            "INSERT INTO team_events (id, bot_name, project_id, summary, created_at) VALUES (?, 'Haru', 'alpha', '老事件记录', ?)",
            ("ev-legacy", ts),
        )
        conn.execute(
            "INSERT INTO project_blackboards (project_id, content, updated_by, updated_at) VALUES ('alpha', '旧黑板内容', 'Haru', ?)",
            (ts,),
        )
        conn.execute(
            "INSERT INTO notifications (id, conversation_id, title, body, created_at) VALUES ('notif-legacy', 'conv-legacy', '旧提醒', '内容', ?)",
            (ts,),
        )
        # Critical invariant: legacy status='done' row MUST NOT be backfilled to outcome='success'
        conn.execute(
            """
            INSERT INTO subagent_tasks (id, conversation_id, title, goal, status, progress_text, result, created_at, updated_at)
            VALUES ('task-legacy-done', 'conv-legacy', '历史已完成任务', '检查日志', 'done', '已完成', '历史结果文本', ?, ?)
            """,
            (ts, ts),
        )
        conn.commit()
        conn.close()

        # Run Database init_schema() twice to verify idempotent migration
        db = Database(db_path=path)
        db.init_schema()

        # Verify legacy conversation readable with safe defaults
        conv = db.get_conversation("conv-legacy")
        assert conv is not None
        assert conv["title"] == "老助手"
        assert conv["visibility"] == "private"
        assert conv["channel"] == "app"
        assert conv["parent_conv_id"] == ""
        assert conv["thread_kind"] == "main"
        assert conv["started_by_bot"] == ""
        assert conv["archived"] is False

        # Verify legacy memory readable with safe defaults
        mems = db.list_memories()
        assert len(mems) == 1
        assert mems[0]["id"] == "mem-legacy"
        assert mems[0]["content"] == "老记忆内容保留完整"
        assert mems[0]["visibility"] == "private"
        assert mems[0]["sensitivity"] == "normal"
        assert mems[0]["version"] == 1
        assert mems[0]["observed_at"] == ""

        # Verify legacy blackboard readable with safe defaults
        bb = db.get_blackboard("alpha")
        assert bb["content"] == "旧黑板内容"
        assert bb["visibility"] == "team"
        assert bb["version"] == 1

        # Verify legacy notification readable with safe defaults
        notifs = db.list_notifications()
        assert len(notifs) == 1
        assert notifs[0]["visibility"] == "private"
        assert notifs[0]["sensitivity"] == "normal"

        # Verify legacy team event readable with safe defaults (visibility='private' fail-closed)
        evs_priv = db.list_team_events(project_id="alpha", include_private=True)
        assert len(evs_priv) == 1
        assert evs_priv[0]["summary"] == "老事件记录"
        assert evs_priv[0]["visibility"] == "private"
        assert evs_priv[0]["sensitivity"] == "normal"

        # Verify legacy 'done' task keeps outcome='unknown' and verification_status='unverified'
        task = db.get_subagent_task("task-legacy-done")
        assert task is not None
        assert task["status"] == "done"
        assert task["result"] == "历史结果文本"
        assert task["outcome"] == "unknown"
        assert task["verification_status"] == "unverified"
        assert task["delivery_status"] == "pending"
        assert task["task_version"] == 1
        assert task["instruction_version"] == 1
        assert task["visibility"] == "private"
        assert task["auth_quota"] == {}

        # Verify all 5 new business tables exist
        with db.connect() as c2:
            tables = {
                r["name"]
                for r in c2.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
        assert {
            "action_receipts",
            "action_grants",
            "task_instructions",
            "message_queue",
            "pc_jobs",
        }.issubset(tables)
    finally:
        _cleanup_db_files(path)


def test_privacy_isolation_memories_and_team_events():
    path = _new_temp_db_path()
    try:
        db = Database(db_path=path)

        # Core & searchable memories with different visibility and sensitivity
        m_priv = db.add_memory(
            "私人财务偏好记录",
            title="私人财务",
            pinned=True,
            scope="global",
            visibility="private",
            sensitivity="sensitive",
            source_conv_id="yuki-master",
        )
        m_group_norm = db.add_memory(
            "群组公开的架构共识",
            title="架构共识",
            pinned=True,
            scope="global",
            visibility="group",
            sensitivity="normal",
            source_conv_id="grp-1",
        )
        m_group_sens = db.add_memory(
            "群组内的敏感凭证备注",
            title="群组敏感备注",
            pinned=True,
            scope="global",
            visibility="group",
            sensitivity="sensitive",
        )
        m_team = db.add_memory(
            "项目部署规范与端口约定",
            title="部署规范",
            pinned=False,
            scope="project:proj-a",
            visibility="team",
            sensitivity="normal",
        )
        assert m_priv["source_conv_id"] == "yuki-master"

        # Default get_core_memories preserves backward compat (all 3 pinned global)
        all_core = db.get_core_memories(limit=10)
        assert {m["id"] for m in all_core} == {m_priv["id"], m_group_norm["id"], m_group_sens["id"]}

        # Filtered get_core_memories for group + exclude_sensitive
        group_core = db.get_core_memories(
            limit=10, allowed_visibilities=["group"], exclude_sensitive=True
        )
        assert [m["id"] for m in group_core] == [m_group_norm["id"]]

        # Empty allowed_visibilities fails closed
        assert db.get_core_memories(allowed_visibilities=[]) == []
        assert db.search_memories("架构", allowed_visibilities=[]) == []

        # Filtered search_memories excludes private & sensitive
        group_search = db.search_memories(
            "私人财务 架构共识 敏感",
            limit=10,
            allowed_visibilities=["group"],
            exclude_sensitive=True,
        )
        ids = {m["id"] for m in group_search}
        assert m_group_norm["id"] in ids
        assert m_priv["id"] not in ids
        assert m_group_sens["id"] not in ids

        # Project search sees team memory when allowed
        proj_search = db.search_memories(
            "部署规范",
            limit=10,
            scope_project="proj-a",
            allowed_visibilities=["team", "group"],
            exclude_sensitive=True,
        )
        assert any(m["id"] == m_team["id"] for m in proj_search)

        # Team events leak fix: Yuki private master chat MUST NOT leak into project_id='proj-a'
        db.add_team_event(
            "Yuki",
            "主脑私聊中的隐私话题",
            project_id="master",
            visibility="private",
            sensitivity="sensitive",
            source_conv_id="yuki-master",
        )
        db.add_team_event(
            "Yuki",
            "通用公共公告",
            project_id="general",
            visibility="group",
            sensitivity="normal",
        )
        db.add_team_event(
            "Haru",
            "项目A私密排查笔记",
            project_id="proj-a",
            visibility="private",
            sensitivity="sensitive",
        )
        db.add_team_event(
            "Haru",
            "项目A团队同步结论",
            project_id="proj-a",
            visibility="team",
            sensitivity="normal",
        )

        # Default project query: strictly proj-a, no general, no Yuki master private, no private
        ev_proj = db.list_team_events(project_id="proj-a")
        assert [e["summary"] for e in ev_proj] == ["项目A团队同步结论"]

        # With include_general=True: adds general non-private, still NO Yuki master private
        ev_proj_gen = db.list_team_events(project_id="proj-a", include_general=True)
        assert {e["summary"] for e in ev_proj_gen} == {"项目A团队同步结论", "通用公共公告"}

        # With include_private=True & exclude_sensitive=True: excludes sensitive
        ev_proj_priv_nosens = db.list_team_events(
            project_id="proj-a", include_private=True, exclude_sensitive=True
        )
        assert [e["summary"] for e in ev_proj_priv_nosens] == ["项目A团队同步结论"]

        # Notification visibility & sensitivity
        n = db.add_notification(
            "安全告警",
            "仅私聊可见",
            kind="alert",
            conversation_id="yuki-master",
            visibility="private",
            sensitivity="restricted",
        )
        assert n["visibility"] == "private"
        assert n["sensitivity"] == "restricted"
    finally:
        _cleanup_db_files(path)


def test_consume_action_grant_atomic_concurrency_and_no_reset():
    path = _new_temp_db_path()
    try:
        db = Database(db_path=path)
        g = db.create_action_grant(
            grant_key="grant-send-once",
            tool_pattern="email_send",
            task_id="task-1",
            max_calls=1,
            granted_by="user",
        )
        assert g["max_calls"] == 1
        assert g["used_calls"] == 0
        assert g["status"] == "active"

        # 16 concurrent threads race to consume a single-use grant -> EXACTLY 1 succeeds
        barrier = threading.Barrier(16)

        def _worker(_: int) -> bool:
            barrier.wait()
            return db.consume_action_grant("grant-send-once", count=1)

        with ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(_worker, range(16)))

        assert results.count(True) == 1
        assert results.count(False) == 15

        after = db.get_action_grant("grant-send-once")
        assert after is not None
        assert after["used_calls"] == 1
        assert after["status"] == "exhausted"

        # Rework calling create_action_grant with the same key MUST NOT reset quota
        g_rework = db.create_action_grant(
            grant_key="grant-send-once",
            tool_pattern="email_send",
            task_id="task-1",
            max_calls=5,
        )
        assert g_rework["used_calls"] == 1
        assert g_rework["max_calls"] == 1
        assert g_rework["status"] == "exhausted"
        assert db.consume_action_grant("grant-send-once") is False

        # Revoke & expiry checks
        db.create_action_grant("grant-rev", "shell_exec", max_calls=3)
        assert db.consume_action_grant("grant-rev", count=1) is True
        assert db.revoke_action_grant("grant-rev") is True
        assert db.consume_action_grant("grant-rev", count=1) is False

        db.create_action_grant(
            "grant-exp", "shell_exec", max_calls=2, expires_at="2000-01-01T00:00:00+00:00"
        )
        assert db.consume_action_grant("grant-exp", count=1) is False
        assert db.get_action_grant("grant-exp")["status"] == "expired"
    finally:
        _cleanup_db_files(path)


def test_claim_queued_subagent_task_concurrent_cas():
    path = _new_temp_db_path()
    try:
        db = Database(db_path=path)
        t = db.create_subagent_task(
            "yuki-master", "下游汇总", "合并结果", status="queued"
        )
        assert t["status"] == "queued"
        assert t["task_version"] == 1

        barrier = threading.Barrier(16)

        def _claim(_: int) -> bool:
            barrier.wait()
            return db.claim_queued_subagent_task(t["id"])

        with ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(_claim, range(16)))

        assert results.count(True) == 1
        assert results.count(False) == 15

        after = db.get_subagent_task(t["id"])
        assert after["status"] == "running"
        assert after["task_version"] == 2
    finally:
        _cleanup_db_files(path)


def test_complete_task_execution_tx_version_guard_and_delivery_status():
    path = _new_temp_db_path()
    try:
        db = Database(db_path=path)
        bot = db.create_conversation(
            title="运维助手", kind="worker", session_id="ops-sess", project_id="proj-x"
        )
        db.update_conversation(bot["id"], bot_status="running")
        db.update_subagent_session("ops-sess", status="running")

        task = db.create_subagent_task(
            "yuki-master",
            "巡检服务",
            "检查状态",
            session_id="ops-sess",
            project_id="proj-x",
            status="running",
        )
        assert task["task_version"] == 1

        # Stale version rejected before touching task/session/bot
        ok_stale, cur_ver = db.complete_task_execution_tx(
            task["id"],
            expected_version=99,
            status="done",
            outcome="success",
            verification_status="verified",
            session_id="ops-sess",
            session_status="idle",
            bot_name="运维助手",
            bot_status="idle",
        )
        assert ok_stale is False
        assert cur_ver == 1
        assert db.get_subagent_task(task["id"])["status"] == "running"
        assert db.get_subagent_session("ops-sess")["status"] == "running"
        assert db.get_conversation(bot["id"])["bot_status"] == "running"

        # Matching expected_version atomically updates task, session, and bot
        ok, new_ver = db.complete_task_execution_tx(
            task["id"],
            expected_version=1,
            status="done",
            outcome="partial",
            verification_status="verified",
            verification_reason="缺少次要指标但核心已验证",
            delivery_status="pending",
            result_summary="已完成核心检查",
            report_path="reports/check_01.md",
            failure_reason="",
            session_id="ops-sess",
            session_status="idle",
            bot_name="运维助手",
            bot_status="idle",
        )
        assert ok is True
        assert new_ver == 2

        done_task = db.get_subagent_task(task["id"])
        assert done_task["status"] == "done"
        assert done_task["outcome"] == "partial"
        assert done_task["verification_status"] == "verified"
        assert done_task["verification_reason"] == "缺少次要指标但核心已验证"
        assert done_task["delivery_status"] == "pending"
        assert done_task["result"] == "已完成核心检查"
        assert done_task["report_path"] == "reports/check_01.md"
        assert done_task["task_version"] == 2
        assert db.get_subagent_session("ops-sess")["status"] == "idle"
        assert db.get_conversation(bot["id"])["bot_status"] == "idle"

        # Old version (1) can no longer overwrite new version (2)
        ok_old, ver_now = db.complete_task_execution_tx(
            task["id"],
            expected_version=1,
            status="failed",
            outcome="failed",
            verification_status="unverified",
            failure_reason="late_error",
        )
        assert ok_old is False
        assert ver_now == 2
        assert db.get_subagent_task(task["id"])["outcome"] == "partial"

        # Independent delivery status update with expected_version guard
        assert (
            db.update_task_delivery_status(
                task["id"],
                delivery_status="delivered",
                expected_version=1,
            )
            is False
        )
        assert (
            db.update_task_delivery_status(
                task["id"],
                delivery_status="failed",
                delivery_error="timeout",
                expected_version=2,
            )
            is True
        )
        after_deliv = db.get_subagent_task(task["id"])
        assert after_deliv["delivery_status"] == "failed"
        assert after_deliv["delivery_error"] == "timeout"
        assert after_deliv["outcome"] == "partial"
        assert after_deliv["result"] == "已完成核心检查"
        assert after_deliv["rework_count"] == 0
    finally:
        _cleanup_db_files(path)


def test_fail_orphaned_running_and_queued_dag_tasks_preserves_grants():
    path = _new_temp_db_path()
    try:
        db = Database(db_path=path)
        db.create_action_grant("grant-keep", "prod_apply", max_calls=1)
        assert db.consume_action_grant("grant-keep") is True

        t_done = db.create_subagent_task("yuki-master", "已完成上游", "ok", status="done")
        t_run = db.create_subagent_task("yuki-master", "运行中孤儿", "run", status="running")
        t_q_chain1 = db.create_subagent_task(
            "yuki-master", "级联下游1", "dep run", status="queued", depends_on=[t_run["id"]]
        )
        t_q_chain2 = db.create_subagent_task(
            "yuki-master", "级联下游2", "dep chain1", status="queued", depends_on=[t_q_chain1["id"]]
        )
        t_q_missing = db.create_subagent_task(
            "yuki-master", "缺失上游", "dep missing", status="queued", depends_on=["no-such-task"]
        )
        t_q_ready = db.create_subagent_task(
            "yuki-master", "可继续下游", "dep done", status="queued", depends_on=[t_done["id"]]
        )

        count = db.fail_orphaned_running_tasks()
        assert count == 4

        r_run = db.get_subagent_task(t_run["id"])
        assert r_run["status"] == "failed"
        assert r_run["outcome"] == "unknown"
        assert r_run["failure_reason"] == "orphaned_on_restart"

        for qid in (t_q_chain1["id"], t_q_chain2["id"], t_q_missing["id"]):
            rq = db.get_subagent_task(qid)
            assert rq["status"] == "failed"
            assert rq["outcome"] == "blocked"
            assert rq["failure_reason"] == "upstream_failed_or_missing"

        # Task whose upstream is 'done' remains queued
        assert db.get_subagent_task(t_q_ready["id"])["status"] == "queued"

        # Action grant MUST NOT be reset on restart recovery
        g = db.get_action_grant("grant-keep")
        assert g["used_calls"] == 1
        assert g["status"] == "exhausted"
    finally:
        _cleanup_db_files(path)


def test_memory_monotonic_observed_at_and_no_cross_scope_overwrite():
    path = _new_temp_db_path()
    try:
        db = Database(db_path=path)

        m_global = db.add_memory(
            "全局配置值为 A",
            memory_key="service.mode",
            scope="global",
            observed_at="2026-06-01T12:00:00+00:00",
        )
        m_proj = db.add_memory(
            "项目配置值为 B",
            memory_key="service.mode",
            scope="project:alpha",
            observed_at="2026-06-01T12:00:00+00:00",
        )
        # Same memory_key across different scopes MUST NOT silently overwrite each other
        assert m_global["id"] != m_proj["id"]
        assert len(db.list_memories()) == 2

        # Older observed_at arriving late MUST be ignored (no overwrite, version unchanged)
        m_stale = db.add_memory(
            "过期的旧结论",
            memory_key="service.mode",
            scope="global",
            observed_at="2026-06-01T08:00:00+00:00",
        )
        assert m_stale["id"] == m_global["id"]
        assert m_stale["content"] == "全局配置值为 A"
        assert m_stale["version"] == 1

        # Newer observed_at updates content and increments version
        m_new = db.add_memory(
            "最新结论值 C",
            memory_key="service.mode",
            scope="global",
            observed_at="2026-06-01T15:00:00+00:00",
        )
        assert m_new["id"] == m_global["id"]
        assert m_new["content"] == "最新结论值 C"
        assert m_new["version"] == 2

        # update_memory also respects observed_at monotonic guard and bumps version
        m_upd_stale = db.update_memory(
            m_global["id"], content="倒退内容", observed_at="2026-06-01T14:00:00+00:00"
        )
        assert m_upd_stale["content"] == "最新结论值 C"
        assert m_upd_stale["version"] == 2

        m_upd_new = db.update_memory(
            m_global["id"], content="二次更新值 D", observed_at="2026-06-01T16:00:00+00:00"
        )
        assert m_upd_new["content"] == "二次更新值 D"
        assert m_upd_new["version"] == 3
    finally:
        _cleanup_db_files(path)


def test_blackboard_concurrent_append_version_and_observed_at_guard():
    path = _new_temp_db_path()
    try:
        db = Database(db_path=path)

        # 20 concurrent appends MUST NOT lose any entry
        total = 20
        barrier = threading.Barrier(total)

        def _append(idx: int) -> dict:
            barrier.wait()
            return db.update_blackboard(
                "concurrent-proj",
                f"ENTRY-{idx:02d}",
                updated_by=f"bot-{idx}",
                mode="append",
            )

        with ThreadPoolExecutor(max_workers=total) as pool:
            list(pool.map(_append, range(total)))

        bb = db.get_blackboard("concurrent-proj")
        assert bb["version"] == total
        for idx in range(total):
            assert f"ENTRY-{idx:02d}" in bb["content"]

        # expected_version mismatch rejects write
        conflict = db.update_blackboard(
            "concurrent-proj",
            "SHOULD-NOT-APPLY",
            mode="replace",
            expected_version=total - 1,
        )
        assert conflict["applied"] is False
        assert conflict["conflict"] is True
        assert db.get_blackboard("concurrent-proj")["version"] == total

        # Monotonic observed_at guard on blackboard
        ok_ts = db.update_blackboard(
            "ts-proj",
            "newer state",
            mode="replace",
            observed_at="2026-06-02T12:00:00+00:00",
        )
        assert ok_ts["applied"] is True
        assert ok_ts["version"] == 1

        stale_ts = db.update_blackboard(
            "ts-proj",
            "older state",
            mode="replace",
            observed_at="2026-06-02T09:00:00+00:00",
        )
        assert stale_ts["applied"] is False
        assert stale_ts["stale"] is True
        assert db.get_blackboard("ts-proj")["content"] == "newer state"
        assert db.get_blackboard("ts-proj")["version"] == 1
    finally:
        _cleanup_db_files(path)


def test_task_instructions_action_receipts_pc_jobs_side_threads_and_fifo_queue():
    path = _new_temp_db_path()
    try:
        db = Database(db_path=path)

        # 1. task_instructions versioning & transitions
        i1 = db.add_task_instruction("t-100", "s-1", "改用保守方案", sender="user", intent="update")
        i2 = db.add_task_instruction("t-100", "s-1", "顺便检查指标", sender="user", intent="update")
        i3 = db.add_task_instruction("t-100", "s-1", "先暂停发送", sender="user", intent="cancel")
        assert [i1["version"], i2["version"], i3["version"]] == [1, 2, 3]
        assert i1["status"] == "received"

        assert [x["version"] for x in db.list_task_instructions("t-100", after_version=1)] == [2, 3]
        assert db.mark_task_instructions_status("t-100", 2, "adopted") == 2
        assert db.mark_task_instructions_status("t-100", 2, "applied") == 2
        # Attempting to downgrade applied back to adopted must not affect applied rows
        assert db.mark_task_instructions_status("t-100", 2, "adopted") == 0

        all_inst = db.list_task_instructions("t-100")
        assert all_inst[0]["status"] == "applied"
        assert all_inst[0]["adopted_at"] != ""
        assert all_inst[0]["applied_at"] != ""
        assert all_inst[2]["status"] == "received"
        assert db.get_latest_instruction("t-100")["version"] == 3
        assert db.get_latest_instruction("t-100", intent="update")["version"] == 2

        # 2. action_receipts idempotent key & status flow
        r1 = db.upsert_action_receipt(
            "act-key-1",
            "send_webhook",
            status="pending",
            task_id="t-100",
            risk_level="high",
            args_hash="sha256:abc",
            instruction_version=2,
        )
        r2 = db.upsert_action_receipt(
            "act-key-1",
            "send_webhook",
            status="succeeded",
            result_summary="200 OK",
            external_receipt="msg-98765",
            instruction_version=2,
        )
        assert r1["id"] == r2["id"]
        fetched_r = db.get_action_receipt("act-key-1")
        assert fetched_r is not None
        assert fetched_r["status"] == "succeeded"
        assert fetched_r["result_summary"] == "200 OK"
        assert fetched_r["external_receipt"] == "msg-98765"
        assert fetched_r["args_hash"] == "sha256:abc"

        # 3. pc_jobs CRUD & device ownership check
        j = db.upsert_pc_job(
            "job-001",
            action="run_script",
            device_id="dev-owner-1",
            conn_id="conn-a",
            task_id="t-100",
            args_json={"cmd": "echo ok"},
            status="running",
        )
        assert j["status"] == "running"
        assert len(db.list_active_pc_jobs(task_id="t-100")) == 1
        assert len(db.list_active_pc_jobs(conn_id="conn-a")) == 1

        # Wrong device_id MUST be rejected
        assert (
            db.update_pc_job_status(
                "job-001",
                status="done",
                device_id="dev-attacker-2",
                result_json={"stdout": "spoofed"},
            )
            is False
        )
        assert db.get_pc_job("job-001")["status"] == "running"

        # Matching device_id succeeds
        assert (
            db.update_pc_job_status(
                "job-001",
                status="done",
                device_id="dev-owner-1",
                result_json={"stdout": "ok"},
            )
            is True
        )
        j_done = db.get_pc_job("job-001")
        assert j_done["status"] == "done"
        assert j_done["completed_at"] != ""
        assert db.list_active_pc_jobs(task_id="t-100") == []

        # 4. Side threads CRUD & isolation from default main roster
        parent = db.create_conversation(title="主会话", kind="worker", project_id="proj-s")
        st1 = db.create_side_thread(
            parent["id"],
            "排查分支 A",
            thread_kind="side_thread",
            started_by_bot="Haru",
            visibility="private",
        )
        st2 = db.create_side_thread(
            parent["id"],
            "队友讨论 B",
            thread_kind="teammate_thread",
            started_by_bot="Kira",
            visibility="team",
        )
        assert st1["parent_conv_id"] == parent["id"]
        assert st1["thread_kind"] == "side_thread"
        assert st1["started_by_bot"] == "Haru"
        assert len(db.list_side_threads(parent["id"])) == 2

        # Default list_conversations excludes side threads
        main_ids = {c["id"] for c in db.list_conversations()}
        assert parent["id"] in main_ids
        assert st1["id"] not in main_ids
        assert st2["id"] not in main_ids

        # Archive hides thread by default, visible when include_archived=True
        arch = db.archive_side_thread(st1["id"], archived=True)
        assert arch is not None and arch["archived"] is True
        assert [x["id"] for x in db.list_side_threads(parent["id"])] == [st2["id"]]
        assert len(db.list_side_threads(parent["id"], include_archived=True)) == 2

        # 5. FIFO message_queue CRUD + edit-hold protection
        q1 = db.enqueue_chat_message(parent["id"], "第一条指令", attachments_json=["a.png"])
        q2 = db.enqueue_chat_message(parent["id"], "第二条指令")
        q3 = db.enqueue_chat_message(parent["id"], "第三条指令")
        assert [q1["position"], q2["position"], q3["position"]] == [1, 2, 3]
        assert q1["attachments"] == ["a.png"]
        assert [m["id"] for m in db.list_queued_messages(parent["id"])] == [q1["id"], q2["id"], q3["id"]]

        # Hold q1 for edit -> strict FIFO pop returns None while head is being edited
        held = db.hold_queued_message_for_edit(q1["id"], "tok-123")
        assert held is not None and held["status"] == "editing"
        assert db.pop_next_queued_message(parent["id"]) is None

        # Wrong edit_token rejected; right edit_token updates and returns q1 to head
        assert db.update_queued_message(q1["id"], "wrong-tok", "非法修改") is None
        edited = db.update_queued_message(q1["id"], "tok-123", "第一条指令（已修订）")
        assert edited is not None
        assert edited["status"] == "queued"
        assert edited["content"] == "第一条指令（已修订）"
        assert edited["position"] == 1

        # Cancel q2 -> FIFO pop yields q1, then q3, then None
        assert db.cancel_queued_message(q2["id"]) is True
        pop1 = db.pop_next_queued_message(parent["id"])
        assert pop1 is not None and pop1["id"] == q1["id"] and pop1["content"] == "第一条指令（已修订）"
        pop2 = db.pop_next_queued_message(parent["id"])
        assert pop2 is not None and pop2["id"] == q3["id"]
        assert db.pop_next_queued_message(parent["id"]) is None
    finally:
        _cleanup_db_files(path)
