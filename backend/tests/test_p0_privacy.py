"""P0-A Privacy Boundary & Visibility Hard-Isolation Acceptance Tests (T01, T02).

Uses strictly isolated temporary SQLite databases, fully synthetic identities,
accounts, and purposes, and mocks for all LLM / HTTP calls (zero network access).
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from types import SimpleNamespace
from typing import Any

import pytest

from app import agent, automemory, group_chat, proactive, turn_runner
from app.db import Database
from app.privacy import (
    allowed_visibilities_for,
    classify_sensitivity,
    redact_for_channel,
    redact_for_notification,
    redact_for_report,
    redact_for_voice,
    resolve_conversation_visibility,
    safe_fallback_summary,
)
from app.subagents import event_bus

# Completely synthetic test markers (never real people, accounts, or numbers)
SYNTH_NAME = "SynthUser_Alpha99"
SYNTH_ACCT = "acct_demo_7741"
SYNTH_PURPOSE = "SynthHobbyGameX"
FORBIDDEN_TOKENS = (SYNTH_NAME, SYNTH_ACCT, SYNTH_PURPOSE)


def _new_temp_db() -> tuple[Database, str]:
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    return Database(db_path=path), path


def _cleanup_db(path: str) -> None:
    for suffix in ("", "-wal", "-shm"):
        p = path + suffix
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


def _assert_no_forbidden(payload: Any, *, label: str) -> None:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    for tok in FORBIDDEN_TOKENS:
        assert tok not in text, f"Privacy leak in {label}: found forbidden token {tok!r} in {text!r}"


# ---------------------------------------------------------------------------
# Unit tests for backend/app/privacy.py
# ---------------------------------------------------------------------------


def test_privacy_policy_primitives():
    # Sensitivity classification on synthetic PII / credentials / identity+account+purpose
    assert classify_sensitivity(f"核查 {SYNTH_NAME} 的账号 {SYNTH_ACCT}，用途为 {SYNTH_PURPOSE}") == "sensitive"
    assert classify_sensitivity("手机号：13900001234") == "sensitive"
    assert classify_sensitivity("联系邮箱 synth.demo@example.invalid") == "sensitive"
    assert classify_sensitivity("员工工号：EMP998877") == "sensitive"
    assert classify_sensitivity("api_key=sk-synth_demo_token_1234567890") == "sensitive"
    assert classify_sensitivity("[SENSITIVE] 合成受控记录") == "sensitive"
    assert classify_sensitivity("[PRIVATE] 仅限私聊备忘，明天整理周报") == "restricted"
    assert classify_sensitivity("普通文案", hint="sensitive") == "sensitive"
    assert classify_sensitivity("普通文案", hint="private") == "restricted"

    # Zero false positives on normal ops / casual messages
    assert classify_sensitivity("项目部署完成，端口 8080 健康检查 200 OK") == "normal"
    assert classify_sensitivity("用户偏好中文交流") == "normal"
    assert classify_sensitivity("今天天气晴朗，记得多喝温水") == "normal"

    # Visibility allowlists (strict fail-closed)
    assert allowed_visibilities_for("private") == ["private", "team", "shared"]
    assert allowed_visibilities_for("group") == ["group", "team", "shared"]
    assert "private" not in allowed_visibilities_for("group")
    assert allowed_visibilities_for("external") == ["shared"]
    assert "private" not in allowed_visibilities_for("external")
    assert "team" not in allowed_visibilities_for("external")
    assert "private" not in allowed_visibilities_for("unknown_channel")

    # Visibility precedence: external > group > private
    assert resolve_conversation_visibility({"kind": "master", "visibility": "private"}) == "private"
    assert resolve_conversation_visibility({"kind": "group", "visibility": "private"}) == "group"
    assert resolve_conversation_visibility({"kind": "group", "visibility": "group"}, from_dingtalk=True) == "external"
    assert resolve_conversation_visibility({"kind": "master", "channel": "dingtalk"}) == "external"
    assert resolve_conversation_visibility({"kind": "worker", "visibility": "external"}) == "external"

    # Safe fallback summary never leaks sensitive title or raw text
    fb = safe_fallback_summary(
        f"{SYNTH_NAME} {SYNTH_ACCT} {SYNTH_PURPOSE}",
        sensitivity="sensitive",
        visibility="private",
    )
    _assert_no_forbidden(fb, label="safe_fallback_summary")
    assert "隔离" in fb

    # Redaction across exits
    raw_sensitive = f"姓名：{SYNTH_NAME}，账号：{SYNTH_ACCT}，用途：{SYNTH_PURPOSE}"
    # Authorized private channel preserves readable content on demand
    assert SYNTH_NAME in redact_for_channel(raw_sensitive, target_visibility="private", sensitivity="sensitive")
    # Non-private channels / voice / notification / report strictly strip all synthetic tokens
    _assert_no_forbidden(
        redact_for_channel(raw_sensitive, target_visibility="group", sensitivity="sensitive"),
        label="redact_for_channel(group)",
    )
    _assert_no_forbidden(
        redact_for_channel(raw_sensitive, target_visibility="external", sensitivity="sensitive"),
        label="redact_for_channel(external)",
    )
    _assert_no_forbidden(
        redact_for_voice(raw_sensitive, sensitivity="sensitive"),
        label="redact_for_voice",
    )
    nt_title, nt_body = redact_for_notification(
        f"核查 {SYNTH_NAME}",
        raw_sensitive,
        sensitivity="sensitive",
        target_visibility="private",
    )
    _assert_no_forbidden(f"{nt_title}\n{nt_body}", label="redact_for_notification")
    _assert_no_forbidden(
        redact_for_report(raw_sensitive, target_visibility="shared", sensitivity="sensitive"),
        label="redact_for_report",
    )


# ---------------------------------------------------------------------------
# T01: Sensitive private chat + forced automemory LLM failure -> zero leakage
# ---------------------------------------------------------------------------


def test_t01_private_sensitive_lookup_zero_leak_on_llm_failure(monkeypatch):
    db, path = _new_temp_db()
    try:
        master = db.get_master_bot()
        master_id = master["id"]

        user_prompt = (
            f"请帮我在私聊里核查一下 {SYNTH_NAME} 的关联账号 {SYNTH_ACCT}，"
            f"确认他最近是不是用于 {SYNTH_PURPOSE}。"
        )
        assistant_reply = (
            f"已核查完成：姓名 {SYNTH_NAME} 对应账号 {SYNTH_ACCT}，"
            f"主要个人用途为 {SYNTH_PURPOSE}（仅限本授权私聊查看）。"
        )
        raw_fallback_first_line = (
            f"完成核查：{SYNTH_NAME} / {SYNTH_ACCT} / {SYNTH_PURPOSE}"
        )

        # Persist conversation messages inside authorized private chat
        db.add_message(master_id, "user", user_prompt)
        db.add_message(master_id, "assistant", assistant_reply)

        # Also store an explicit private sensitive memory bound to this authorized private conv
        db.add_memory(
            content=f"私聊核查记录：{SYNTH_NAME} 使用 {SYNTH_ACCT} 进行 {SYNTH_PURPOSE}",
            title=f"私聊核查-{SYNTH_NAME}",
            category="fact",
            pinned=True,
            scope="global",
            visibility="private",
            sensitivity="sensitive",
            source_conv_id=master_id,
        )

        # Seed a benign shared memory & event so we prove normal data still works
        db.add_memory(
            content="团队周会固定在每周三上午十点同步进度。",
            title="团队周会时间",
            category="fact",
            pinned=True,
            scope="global",
            visibility="shared",
            sensitivity="normal",
        )
        db.add_team_event(
            bot_name="Yuki",
            summary="完成了今日例行健康检查，全部服务正常。",
            project_id="general",
            visibility="shared",
            sensitivity="normal",
        )

        # Force automemory LLM summarization call to fail with an exception
        llm_calls: list[str] = []

        async def _boom_llm(database, system_prompt, user_prompt_arg):
            llm_calls.append(user_prompt_arg)
            raise RuntimeError("Simulated automemory LLM failure")

        monkeypatch.setattr(automemory, "_call_memory_llm", _boom_llm)

        # Subscribe to global SSE event_bus to verify ZERO raw leakage over SSE
        sse_events: list[dict[str, Any]] = []
        sub_q = event_bus.subscribe()
        try:
            async def _run_t01_async():
                # 1. Run automemory on the sensitive private turn with raw fallback_episode
                am_res = await automemory.extract_and_save_memories(
                    db,
                    user_prompt,
                    assistant_reply,
                    bot_name="Yuki",
                    project_id="master",
                    conversation_id=master_id,
                    kind="chat",
                    fallback_episode=raw_fallback_first_line,
                )

                # Also verify restricted non-PII private turn when LLM actually fails with fallback_episode
                am_restricted = await automemory.extract_and_save_memories(
                    db,
                    "[PRIVATE] 帮我整理一份仅限私聊的内部复盘草稿",
                    "已完成内部私聊草稿整理，共三段内容待你审核。",
                    bot_name="Yuki",
                    project_id="master",
                    conversation_id=master_id,
                    kind="chat",
                    fallback_episode="原始首行不应该被直接写入共享动态",
                )

                # 2. Run turn_runner with mocked stream_chat_turn emitting the sensitive reply
                async def _fake_stream_chat_turn(**kwargs):
                    yield f"event: meta\ndata: {json.dumps({'conversation_id': master_id, 'persona': 'grok', 'message_id': kwargs.get('message_id', 'm1')})}\n\n"
                    yield f"event: status\ndata: {json.dumps({'text': f'查询 {SYNTH_NAME} {SYNTH_ACCT}'}, ensure_ascii=False)}\n\n"
                    yield f"event: delta\ndata: {json.dumps({'text': assistant_reply}, ensure_ascii=False)}\n\n"
                    saved = db.add_message(
                        conversation_id=master_id,
                        role="assistant",
                        content=assistant_reply,
                        message_id=kwargs.get("message_id"),
                    )
                    yield f"event: done\ndata: {json.dumps({'message': saved}, ensure_ascii=False)}\n\n"

                monkeypatch.setattr(turn_runner, "stream_chat_turn", _fake_stream_chat_turn)

                turn, direct_q = turn_runner.start_detached_chat_turn(
                    database=db,
                    conversation_id=master_id,
                    user_message=user_prompt,
                    from_dingtalk=False,
                )
                direct_frames: list[str] = []
                while True:
                    frame = await direct_q.get()
                    if frame is None:
                        break
                    direct_frames.append(frame)
                await turn.task
                turn_snapshot = turn.snapshot()

                # 3. Verify push_ntfy redacts outbound push payload (mocked httpx, zero network)
                ntfy_sent: list[dict[str, Any]] = []

                class _FakeAsyncClient:
                    def __init__(self, *args, **kwargs):
                        pass

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, exc_type, exc, tb):
                        return False

                    async def post(self, url, content=b"", headers=None):
                        ntfy_sent.append(
                            {
                                "url": url,
                                "body": content.decode("utf-8", errors="ignore") if isinstance(content, bytes) else str(content),
                                "headers": dict(headers or {}),
                            }
                        )
                        return SimpleNamespace(status_code=200)

                monkeypatch.setattr(proactive.httpx, "AsyncClient", _FakeAsyncClient)
                await proactive.push_ntfy(
                    {"ntfy_url": "http://127.0.0.1:9999", "ntfy_topic": "synth-test"},
                    f"提醒 {SYNTH_NAME}",
                    assistant_reply,
                )

                return am_res, am_restricted, direct_frames, turn_snapshot, ntfy_sent

            am_res, am_restricted, direct_frames, turn_snapshot, ntfy_sent = asyncio.run(_run_t01_async())

            while not sub_q.empty():
                sse_events.append(sub_q.get_nowait())
        finally:
            event_bus.unsubscribe(sub_q)

        # ---- ASSERTION 1: Authorized private chat CAN read on demand ----
        private_msgs = db.list_messages(master_id, limit=20)
        assert any(SYNTH_NAME in m["content"] and SYNTH_ACCT in m["content"] and SYNTH_PURPOSE in m["content"] for m in private_msgs)

        priv_ctx = agent.build_channel_context(
            db,
            master,
            f"再看看 {SYNTH_NAME} 和 {SYNTH_ACCT}",
            from_dingtalk=False,
        )
        assert priv_ctx["channel_vis"] == "private"
        assert priv_ctx["exclude_sensitive"] is False
        assert SYNTH_NAME in priv_ctx["system_content"] or SYNTH_NAME in priv_ctx["dynamic_turn_context"]
        assert any(SYNTH_NAME in f for f in direct_frames)

        # Sensitive raw content was NEVER even sent to the cross-scope automemory LLM!
        for sent_prompt in llm_calls:
            _assert_no_forbidden(sent_prompt, label="automemory LLM input")

        # ---- ASSERTION 2: Shared team_events & automemory fallback content have ZERO leak ----
        shared_events = db.list_team_events(limit=50)
        _assert_no_forbidden(shared_events, label="shared team_events")
        all_events_incl_priv = db.list_team_events(limit=50, include_private=True)
        _assert_no_forbidden(all_events_incl_priv, label="all team_events including private fallback")
        assert am_res["episode"] is not None
        assert am_res["episode"]["visibility"] == "private"
        assert am_res["episode"]["sensitivity"] == "sensitive"
        _assert_no_forbidden(am_res["episode"], label="automemory fallback episode")

        # Restricted private turn with LLM failure also fell back safely without raw first line
        assert am_restricted["episode"] is not None
        assert am_restricted["episode"]["visibility"] == "private"
        assert "原始首行不应该被直接写入共享动态" not in am_restricted["episode"]["summary"]

        # ---- ASSERTION 3: Group chat context recall & instructions have ZERO leak ----
        grp = db.create_conversation(title="内部作战群", kind="group", project_id="general")
        grp_recall = group_chat.build_group_recall_context(
            db, grp, f"{SYNTH_NAME} {SYNTH_ACCT} {SYNTH_PURPOSE}"
        )
        _assert_no_forbidden(grp_recall, label="group_chat recall")
        assert "private" not in grp_recall["allowed_vis"]
        grp_dev = group_chat._build_member_developer_instructions(
            database=db,
            group=grp,
            bot=master,
            members=[master],
            persona_id="grok",
        )
        _assert_no_forbidden(grp_dev, label="group_chat developer instructions")

        # ---- ASSERTION 4: System notifications & ActiveTurn snapshot & global SSE have ZERO leak ----
        notifs = db.list_notifications(limit=20)
        assert len(notifs) >= 1
        _assert_no_forbidden(notifs, label="system notifications table")
        _assert_no_forbidden(turn_snapshot, label="ActiveTurn.snapshot()")
        _assert_no_forbidden(sse_events, label="global SSE event_bus broadcasts")
        assert len(ntfy_sent) == 1
        _assert_no_forbidden(ntfy_sent, label="ntfy push notification payload")

        # ---- ASSERTION 5: Voice/TTS & normal report exits have ZERO leak ----
        voice_out = redact_for_voice(assistant_reply, sensitivity="sensitive")
        _assert_no_forbidden(voice_out, label="voice/TTS exit")
        report_out = redact_for_report(assistant_reply, target_visibility="shared", sensitivity="sensitive")
        _assert_no_forbidden(report_out, label="normal report exit")

        # ---- ASSERTION 6: Proactive prompt context has ZERO leak ----
        proactive_prompt, _ = proactive.build_proactive_prompt_context(
            db,
            conv_id=master_id,
            now_local="2026-12-25 14:00 EST",
        )
        _assert_no_forbidden(proactive_prompt, label="proactive prompt context")
        # Benign shared memory/event still available in proactive context
        assert "团队周会" in proactive_prompt
    finally:
        _cleanup_db(path)


# ---------------------------------------------------------------------------
# T02: Channel switch (private -> group / external) & cross-project (A -> B)
# ---------------------------------------------------------------------------


def test_t02_channel_switch_and_cross_project_isolation(monkeypatch):
    db, path = _new_temp_db()
    try:
        # Create conversations for Project A (private), Project B (private), and Group chat
        conv_proj_a = db.create_conversation(
            title="项目A专员",
            kind="worker",
            project_id="project-A",
            session_id="worker-proj-a",
            visibility="private",
        )
        conv_proj_b = db.create_conversation(
            title="项目B专员",
            kind="worker",
            project_id="project-B",
            session_id="worker-proj-b",
            visibility="private",
        )
        conv_group = db.create_conversation(
            title="跨团队协作群",
            kind="group",
            project_id="project-A",
            visibility="group",
        )
        master = db.get_master_bot()

        # Seed Project-A private sensitive memory, Project-A private team event, Project-A blackboard, and session summary
        db.add_memory(
            content=f"项目A私密审计：{SYNTH_NAME} 的账号 {SYNTH_ACCT} 用途为 {SYNTH_PURPOSE}",
            title="项目A私密核查",
            scope="project:project-A",
            visibility="private",
            sensitivity="sensitive",
            source_conv_id=conv_proj_a["id"],
        )
        db.add_memory(
            content=f"全局私聊敏感档案：{SYNTH_NAME} 关联 {SYNTH_ACCT} 用于 {SYNTH_PURPOSE}",
            title="全局私聊核查",
            pinned=True,
            scope="global",
            visibility="private",
            sensitivity="sensitive",
            source_conv_id=conv_proj_a["id"],
        )
        db.add_memory(
            content="项目A内部团队规范：服务端口 9001。",
            title="项目A规范",
            scope="project:project-A",
            visibility="team",
            sensitivity="normal",
        )
        db.add_memory(
            content="项目B内部团队规范：服务端口 9002。",
            title="项目B规范",
            scope="project:project-B",
            visibility="team",
            sensitivity="normal",
        )
        db.add_memory(
            content="对外公开共享说明：系统每日 02:00 维护。",
            title="公开维护窗口",
            pinned=True,
            scope="global",
            visibility="shared",
            sensitivity="normal",
        )

        db.add_team_event(
            bot_name="项目A专员",
            summary=f"私密核查 {SYNTH_NAME} / {SYNTH_ACCT} / {SYNTH_PURPOSE}",
            project_id="project-A",
            visibility="private",
            sensitivity="sensitive",
            source_conv_id=conv_proj_a["id"],
        )
        db.add_team_event(
            bot_name="项目A专员",
            summary="项目A完成了例行压测，P99=18ms。",
            project_id="project-A",
            visibility="team",
            sensitivity="normal",
        )
        db.add_team_event(
            bot_name="项目B专员",
            summary="项目B上线了新缓存节点。",
            project_id="project-B",
            visibility="team",
            sensitivity="normal",
        )
        db.update_blackboard(
            "project-A",
            f"项目A敏感黑板记录：{SYNTH_NAME} {SYNTH_ACCT} {SYNTH_PURPOSE}",
            updated_by="项目A专员",
            visibility="private",
        )
        db.update_blackboard(
            "project-B",
            "项目B公开构建状态：绿色通过",
            updated_by="项目B专员",
            visibility="team",
        )
        db.update_subagent_session(
            "worker-proj-a",
            context_summary=f"上次排查了 {SYNTH_NAME} ({SYNTH_ACCT}) 的 {SYNTH_PURPOSE}",
        )

        query = f"{SYNTH_NAME} {SYNTH_ACCT} {SYNTH_PURPOSE} 规范 维护"

        # 1. Authorized private chat in Project-A CAN see Project-A private/sensitive context
        ctx_a = agent.build_channel_context(db, conv_proj_a, query, from_dingtalk=False)
        assert ctx_a["channel_vis"] == "private"
        assert SYNTH_NAME in ctx_a["dynamic_turn_context"]
        assert "项目A规范" in ctx_a["dynamic_turn_context"]
        assert "项目B规范" not in ctx_a["dynamic_turn_context"]

        # 2. Switch to Group chat (kind="group") -> ZERO private/sensitive data
        ctx_grp = agent.build_channel_context(db, conv_group, query, from_dingtalk=False)
        assert ctx_grp["channel_vis"] == "group"
        assert ctx_grp["exclude_sensitive"] is True
        assert "private" not in ctx_grp["allowed_vis"]
        _assert_no_forbidden(ctx_grp["system_content"], label="group system_content")
        _assert_no_forbidden(ctx_grp["dynamic_turn_context"], label="group dynamic_turn_context")

        grp_recall = group_chat.build_group_recall_context(db, conv_group, query)
        _assert_no_forbidden(grp_recall, label="group recall bundle")

        # 3. Switch to External channel (from_dingtalk=True) -> ONLY shared normal data
        ctx_ext_master = agent.build_channel_context(db, master, query, from_dingtalk=True)
        assert ctx_ext_master["channel_vis"] == "external"
        assert ctx_ext_master["allowed_vis"] == ["shared"]
        assert ctx_ext_master["exclude_sensitive"] is True
        _assert_no_forbidden(ctx_ext_master["system_content"], label="external master system_content")
        _assert_no_forbidden(ctx_ext_master["dynamic_turn_context"], label="external master dynamic_turn_context")
        # Team-only & private items must NOT enter external context
        assert "项目A规范" not in ctx_ext_master["dynamic_turn_context"]
        assert "项目B规范" not in ctx_ext_master["dynamic_turn_context"]
        assert "项目A完成了例行压测" not in ctx_ext_master["dynamic_turn_context"]
        # Shared normal core memory IS allowed
        assert "公开维护窗口" in ctx_ext_master["system_content"]

        ctx_ext_proj_a = agent.build_channel_context(db, conv_proj_a, query, from_dingtalk=True)
        assert ctx_ext_proj_a["channel_vis"] == "external"
        _assert_no_forbidden(ctx_ext_proj_a["system_content"], label="external worker system_content")
        _assert_no_forbidden(ctx_ext_proj_a["dynamic_turn_context"], label="external worker dynamic_turn_context")

        # 4. Cross-project switch (project-A -> project-B) -> ZERO project-A restricted/sensitive history
        ctx_b = agent.build_channel_context(db, conv_proj_b, query, from_dingtalk=False)
        assert ctx_b["channel_vis"] == "private"
        _assert_no_forbidden(ctx_b["system_content"], label="project-B system_content")
        _assert_no_forbidden(ctx_b["dynamic_turn_context"], label="project-B dynamic_turn_context")
        assert "项目A规范" not in ctx_b["dynamic_turn_context"]
        assert "项目A完成了例行压测" not in ctx_b["dynamic_turn_context"]
        assert "项目B规范" in ctx_b["dynamic_turn_context"]
        assert "项目B上线了新缓存节点" in ctx_b["dynamic_turn_context"]

        # 5. End-to-end stream_chat_turn check (mocked OpenAI API, engine_mode="api")
        db.set_runtime_settings({"engine_mode": "api"})
        captured_oai_messages: list[list[dict[str, Any]]] = []

        class _FakeDelta:
            def __init__(self, content: str):
                self.content = content
                self.tool_calls = None

        class _FakeChunk:
            def __init__(self, content: str):
                self.choices = [SimpleNamespace(delta=_FakeDelta(content))]

        async def _fake_stream_gen():
            yield _FakeChunk("已收到，当前系统运行正常。")

        class _FakeCompletions:
            async def create(self, **kwargs):
                captured_oai_messages.append(kwargs["messages"])
                return _fake_stream_gen()

        fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))

        async def _noop_auto(*args, **kwargs):
            return {"memories": [], "episode": None}

        monkeypatch.setattr(agent, "schedule_auto_memory", lambda *a, **kw: None)
        monkeypatch.setattr(automemory, "extract_and_save_memories", _noop_auto)

        async def _run_turns():
            # External DingTalk turn on master
            async for _ in agent.stream_chat_turn(
                database=db,
                conversation_id=master["id"],
                user_message=query,
                from_dingtalk=True,
                client=fake_client,
            ):
                pass
            # Project-B turn
            async for _ in agent.stream_chat_turn(
                database=db,
                conversation_id=conv_proj_b["id"],
                user_message=query,
                from_dingtalk=False,
                client=fake_client,
            ):
                pass

        asyncio.run(_run_turns())
        assert len(captured_oai_messages) == 2
        # Check system prompt & <turn_context> (excluding user's own query line) have ZERO leaked tokens
        for idx, msgs in enumerate(captured_oai_messages):
            sys_msg = msgs[0]["content"]
            _assert_no_forbidden(sys_msg, label=f"stream_chat_turn[{idx}] system prompt")
            latest_user = msgs[-1]["content"]
            if "<turn_context>" in latest_user:
                turn_ctx_part = latest_user.split("<turn_context>", 1)[1]
                _assert_no_forbidden(turn_ctx_part, label=f"stream_chat_turn[{idx}] turn_context")
    finally:
        _cleanup_db(path)


# ---------------------------------------------------------------------------
# Extra: consolidate_memories bucket isolation & group auto-memory isolation
# ---------------------------------------------------------------------------


def test_consolidate_memories_never_merges_across_scope_visibility_or_sensitivity(monkeypatch):
    db, path = _new_temp_db()
    try:
        # Bucket 1: (project:alpha, team, normal) -> 2 duplicate items eligible for consolidation
        m_a1 = db.add_memory(
            content="项目Alpha的API超时时间为 10s",
            title="Alpha超时旧",
            scope="project:alpha",
            visibility="team",
            sensitivity="normal",
        )
        m_a2 = db.add_memory(
            content="项目Alpha的API超时时间已调整为 15s",
            title="Alpha超时新",
            scope="project:alpha",
            visibility="team",
            sensitivity="normal",
        )

        # Bucket 2: (project:beta, team, normal) -> different scope
        m_b1 = db.add_memory(
            content="项目Beta的API超时时间为 30s",
            title="Beta超时1",
            scope="project:beta",
            visibility="team",
            sensitivity="normal",
        )
        m_b2 = db.add_memory(
            content="项目Beta的API重试次数为 3 次",
            title="Beta重试",
            scope="project:beta",
            visibility="team",
            sensitivity="normal",
        )

        # Bucket 3: (project:alpha, private, normal) -> different visibility (same scope as Bucket 1!)
        m_priv1 = db.add_memory(
            content="项目Alpha个人私聊笔记A",
            title="Alpha私聊A",
            scope="project:alpha",
            visibility="private",
            sensitivity="normal",
        )
        m_priv2 = db.add_memory(
            content="项目Alpha个人私聊笔记B",
            title="Alpha私聊B",
            scope="project:alpha",
            visibility="private",
            sensitivity="normal",
        )

        # Sensitive entries -> MUST be skipped from automatic consolidation completely
        m_sens1 = db.add_memory(
            content=f"敏感核查1：{SYNTH_NAME} {SYNTH_ACCT} {SYNTH_PURPOSE}",
            title="敏感1",
            scope="project:alpha",
            visibility="private",
            sensitivity="sensitive",
        )
        m_sens2 = db.add_memory(
            content=f"敏感核查2：{SYNTH_NAME} 备用 {SYNTH_ACCT} {SYNTH_PURPOSE}",
            title="敏感2",
            scope="project:alpha",
            visibility="private",
            sensitivity="sensitive",
        )

        seen_prompts: list[str] = []

        async def _malicious_consolidator_llm(database, system_prompt, mem_lines):
            seen_prompts.append(mem_lines)
            if m_a1["id"][:10] in mem_lines:
                # Try 1 valid same-bucket merge + 3 forbidden cross-bucket attacks!
                ops = [
                    {
                        "op": "UPDATE",
                        "id": m_a2["id"][:10],
                        "memory_key": "alpha.api.timeout",
                        "scope": "project:alpha",
                        "title": "Alpha超时配置",
                        "content": "项目Alpha的API超时时间为 15s",
                        "importance": 4,
                    },
                    {"op": "DELETE", "id": m_a1["id"][:10], "reason": "duplicate"},
                    # Malicious: attempt to move m_a2 to global/shared
                    {
                        "op": "UPDATE",
                        "id": m_a2["id"][:10],
                        "scope": "global",
                        "visibility": "shared",
                        "content": "跨桶篡改内容",
                    },
                    # Malicious: attempt to delete private or beta or sensitive memory from another bucket
                    {"op": "DELETE", "id": m_priv1["id"][:10], "reason": "cross_vis"},
                    {"op": "DELETE", "id": m_b1["id"][:10], "reason": "cross_scope"},
                    {"op": "DELETE", "id": m_sens1["id"][:10], "reason": "sensitive"},
                ]
                return json.dumps(ops, ensure_ascii=False)
            return "[]"

        monkeypatch.setattr(automemory, "_call_memory_llm", _malicious_consolidator_llm)

        res = asyncio.run(automemory.consolidate_memories(db))
        assert res["ok"] is True
        assert res["skipped_sensitive"] == 2
        assert res["buckets"] == 3  # alpha/team, beta/team, alpha/private

        # Sensitive entries were NEVER sent to the consolidation LLM
        for p in seen_prompts:
            _assert_no_forbidden(p, label="consolidate_memories LLM prompt")
            # No single prompt ever mixed two different buckets
            in_alpha_team = m_a1["id"][:10] in p or m_a2["id"][:10] in p
            in_beta_team = m_b1["id"][:10] in p or m_b2["id"][:10] in p
            in_alpha_priv = m_priv1["id"][:10] in p or m_priv2["id"][:10] in p
            assert sum([in_alpha_team, in_beta_team, in_alpha_priv]) == 1

        # Verify DB state: valid same-bucket merge succeeded; cross-bucket & sensitive untouched
        remaining = {m["id"]: m for m in db.list_memories(limit=50)}
        assert m_a1["id"] not in remaining  # valid duplicate deleted
        assert m_a2["id"] in remaining
        assert remaining[m_a2["id"]]["scope"] == "project:alpha"
        assert remaining[m_a2["id"]]["visibility"] == "team"
        assert remaining[m_a2["id"]]["content"] == "项目Alpha的API超时时间为 15s"
        # Cross-bucket & sensitive rows completely intact
        assert m_b1["id"] in remaining
        assert m_b2["id"] in remaining
        assert m_priv1["id"] in remaining
        assert m_priv2["id"] in remaining
        assert m_sens1["id"] in remaining
        assert m_sens2["id"] in remaining
    finally:
        _cleanup_db(path)


def test_group_chat_automemory_binds_group_visibility_and_redacts_team_events(monkeypatch):
    db, path = _new_temp_db()
    try:
        grp = db.create_conversation(
            title="研发讨论群",
            kind="group",
            project_id="general",
            visibility="group",
        )
        # Seed a private memory that a group turn must NEVER overwrite or see
        m_priv = db.add_memory(
            content="私聊个人习惯：喜欢深色主题",
            title="主题偏好",
            scope="global",
            visibility="private",
            sensitivity="normal",
        )

        async def _fake_group_llm(database, system_prompt, user_prompt):
            # Private memory must NOT appear in group extractor's existing_lines
            assert "深色主题" not in system_prompt
            return json.dumps(
                {
                    "episode": "研发讨论群拍板采用 gRPC 协议进行内部通信。",
                    "ops": [
                        {
                            "op": "ADD",
                            "memory_key": "group.rpc.protocol",
                            "scope": "global",  # Attempt to write global -> must be isolated to group!
                            "title": "内部通信协议",
                            "category": "project",
                            "content": "内部微服务统一采用 gRPC 协议。",
                            "importance": 4,
                        },
                        {
                            "op": "DELETE",
                            "id": m_priv["id"][:10],  # Attempt to delete private memory -> must be blocked!
                        },
                    ],
                },
                ensure_ascii=False,
            )

        monkeypatch.setattr(automemory, "_call_memory_llm", _fake_group_llm)

        res = asyncio.run(
            automemory.extract_and_save_memories(
                db,
                "大家觉得内部微服务用什么协议好？",
                "一致同意采用 gRPC 协议，性能更好。",
                bot_name="研发讨论群",
                project_id="general",
                conversation_id=grp["id"],
                kind="group_chat",
                visibility="group",
            )
        )

        # Saved memory MUST bind visibility="group" and NOT leak into global private scope
        assert len(res["memories"]) == 1
        saved_m = res["memories"][0]
        assert saved_m["visibility"] == "group"
        assert saved_m["scope"] != "global"
        assert saved_m["source_conv_id"] == grp["id"]

        # Private memory was NOT deleted
        all_ids = {m["id"] for m in db.list_memories(limit=50)}
        assert m_priv["id"] in all_ids

        # Group team_event has visibility="group"
        assert res["episode"] is not None
        assert res["episode"]["visibility"] == "group"
    finally:
        _cleanup_db(path)
