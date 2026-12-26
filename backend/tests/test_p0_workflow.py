import asyncio
import json
import os
import sqlite3
import tempfile
from types import SimpleNamespace
from typing import Any

import pytest

from app import subagents
from app import tools as app_tools
from app import yuki_mcp_server
from app.db import Database
from app.workspace import WorkspaceManager


def _new_temp_env() -> tuple[Database, WorkspaceManager, str, str]:
    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    ws_dir = tempfile.mkdtemp(prefix="yuki_p0_ws_")
    db = Database(db_path=db_path)
    ws = WorkspaceManager(root_path=ws_dir)
    # Force API mode (never invoke local codex binary in tests)
    db.set_runtime_settings({"engine_mode": "api", "default_model": "test-brain", "subagent_model": "test-worker"})
    return db, ws, db_path, ws_dir


def _cleanup_db(path: str) -> None:
    for suffix in ("", "-wal", "-shm"):
        p = path + suffix
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


def _reset_subagent_runtime() -> None:
    subagents._SESSION_LOCKS.clear()
    subagents._RUNNING_TASKS.clear()
    subagents._RUNNING_BY_SESSION.clear()
    subagents._DELIVERING_BY_SESSION.clear()
    subagents._LIVE_INBOX.clear()


def _make_llm_msg(content: str = "", tool_calls: list[dict[str, Any]] | None = None) -> Any:
    tc_objs = []
    for idx, tc in enumerate(tool_calls or []):
        tc_objs.append(
            SimpleNamespace(
                id=tc.get("id") or f"call_{idx}",
                function=SimpleNamespace(
                    name=tc["name"],
                    arguments=json.dumps(tc.get("arguments", {}), ensure_ascii=False)
                    if isinstance(tc.get("arguments"), dict)
                    else str(tc.get("arguments", "{}")),
                ),
            )
        )
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content, tool_calls=tc_objs)
            )
        ]
    )


async def _make_stream_chunks(text: str):
    yield SimpleNamespace(
        choices=[SimpleNamespace(delta=SimpleNamespace(content=text))]
    )


class _ScriptedOpenAI:
    """Deterministic fake AsyncOpenAI client routing worker/verifier/takeover calls."""

    def __init__(self, handler):
        self._handler = handler
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self._create)
        )

    async def _create(self, **kwargs):
        return await self._handler(**kwargs)


# ---------------------------------------------------------------------------
# T03: SQL 1055 tool failure accurately described by worker -> outcome='failed',
#      single-use grant used_calls==1 (re-use denied), downstream calls == 0
# ---------------------------------------------------------------------------
def test_t03_sql_1055_failure_grant_exhaustion_and_downstream_blocked(monkeypatch):
    async def _run():
        _reset_subagent_runtime()
        db, ws, db_path, _ = _new_temp_env()
        monkeypatch.setattr(subagents, "workspace", ws)
        try:
            master = db.get_master_bot()
            grant_key = "grant-t03-sql-once"
            db.create_action_grant(
                grant_key=grant_key,
                tool_pattern="host_shell_exec",
                max_calls=1,
                granted_by="user",
            )

            sql_exec_calls = 0

            async def fake_host_shell_exec(command: str, cwd: str = "/app/project", timeout: int = 60):
                nonlocal sql_exec_calls
                sql_exec_calls += 1
                return {
                    "ok": False,
                    "returncode": 1,
                    "stderr": "ERROR 1055 (42000): Expression #1 of SELECT list is not in GROUP BY clause (ONLY_FULL_GROUP_BY)",
                }

            monkeypatch.setattr(app_tools, "host_shell_exec", fake_host_shell_exec)

            worker_round = 0

            async def llm_handler(**kwargs):
                nonlocal worker_round
                if kwargs.get("stream"):
                    return _make_stream_chunks("SQL 聚合查询触发 1055 报错，已中止后续流程。")
                msgs = kwargs.get("messages", [])
                sys_txt = msgs[0]["content"] if msgs else ""
                if "严格验收官" in sys_txt:
                    # Even if verifier LLM thinks the error description is accurate and returns passed=true,
                    # deterministic tool-failure guard MUST force outcome='failed'!
                    return _make_llm_msg(json.dumps({"passed": True, "outcome": "success"}))
                worker_round += 1
                if worker_round == 1:
                    return _make_llm_msg(
                        "",
                        tool_calls=[
                            {
                                "id": "tc_sql_1",
                                "name": "host_shell_exec",
                                "arguments": {"command": "mysql -e 'SELECT col, COUNT(*) FROM t'"},
                            }
                        ],
                    )
                return _make_llm_msg(
                    "执行 SQL 查询失败：数据库返回 ERROR 1055 (ONLY_FULL_GROUP_BY)，未获取到统计数据。"
                )

            monkeypatch.setattr(subagents, "_make_openai_client", lambda: _ScriptedOpenAI(llm_handler))

            downstream_calls = 0
            orig_worker = subagents._run_subagent_worker

            async def spy_worker(*args, **kwargs):
                nonlocal downstream_calls
                if kwargs.get("title") == "T03下游汇总":
                    downstream_calls += 1
                return await orig_worker(*args, **kwargs)

            monkeypatch.setattr(subagents, "_run_subagent_worker", spy_worker)

            # Launch upstream task with single-use grant bound
            t_up = subagents.launch_subagent_task(
                database=db,
                conversation_id=master["id"],
                title="T03 SQL 查询",
                goal="查询分组统计数据",
                session_id="t03-sql-worker",
                project_id="proj-t03",
                acceptance_criteria="必须返回真实统计结果",
                auth_quota={"grant_key": grant_key, "tool_pattern": "host_shell_exec"},
            )
            # Launch downstream task depending on upstream data
            t_down = subagents.launch_subagent_task(
                database=db,
                conversation_id=master["id"],
                title="T03下游汇总",
                goal="根据上游统计数据发报表",
                session_id="t03-down-worker",
                project_id="proj-t03",
                depends_on=[t_up["id"]],
            )
            assert t_down["status"] == "queued"

            # Wait for upstream worker to finish
            up_atask = subagents._RUNNING_TASKS.get(t_up["id"])
            if up_atask:
                await up_atask

            final_up = db.get_subagent_task(t_up["id"])
            assert final_up is not None
            assert final_up["status"] == "failed"
            assert final_up["outcome"] == "failed"
            assert final_up["delivery_status"] == "delivered"  # Failure report cleanly delivered
            assert sql_exec_calls == 1

            # Single-use grant was consumed and NEVER refunded; retry MUST be denied
            grant = db.get_action_grant(grant_key)
            assert grant is not None
            assert grant["used_calls"] == 1
            assert grant["status"] == "exhausted"

            retry_res = await app_tools.execute_guarded_action(
                "t03-retry-sql",
                "host_shell_exec",
                lambda: fake_host_shell_exec("SELECT 1"),
                database=db,
                task_id=t_up["id"],
                grant_key=grant_key,
            )
            assert retry_res["ok"] is False
            assert retry_res["denied"] is True
            assert sql_exec_calls == 1
            assert db.get_action_grant(grant_key)["used_calls"] == 1

            # Downstream task depending on failed upstream MUST be blocked and invoked 0 times
            final_down = db.get_subagent_task(t_down["id"])
            assert final_down is not None
            assert final_down["status"] == "failed"
            assert final_down["outcome"] == "blocked"
            assert final_down["failure_reason"] == f"upstream_failed:{t_up['id']}"
            assert downstream_calls == 0
        finally:
            _reset_subagent_runtime()
            _cleanup_db(db_path)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# T04: Strict verifier fail-closed on timeout / {} / {"passed": "false"} /
#      invalid JSON / rework exhaustion; zero false pass, side effect runs once,
#      result remains re-verifiable
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_name,verifier_mode,expected_vstatus,expected_outcome,expected_reworks",
    [
        ("timeout", "timeout", "verifier_error", "unknown", 0),
        ("empty_json", "empty_obj", "verifier_error", "unknown", 0),
        ("string_false", "str_false", "verifier_error", "unknown", 0),
        ("invalid_json", "invalid_json", "verifier_error", "unknown", 0),
        ("rework_exhausted", "always_reject", "unverified", "failed", 2),
    ],
)
def test_t04_verifier_fail_closed_and_no_side_effect_redo(
    monkeypatch, case_name, verifier_mode, expected_vstatus, expected_outcome, expected_reworks
):
    async def _run():
        _reset_subagent_runtime()
        db, ws, db_path, _ = _new_temp_env()
        monkeypatch.setattr(subagents, "workspace", ws)
        try:
            master = db.get_master_bot()
            side_effect_calls = 0
            action_key = f"t04-ext-send-{case_name}"

            async def fake_execute_tool(name, arguments_json, database, openai_client, **kwargs):
                nonlocal side_effect_calls

                async def _send():
                    nonlocal side_effect_calls
                    side_effect_calls += 1
                    return {"ok": True, "external_receipt": f"ext-rcpt-{case_name}"}

                res = await app_tools.execute_guarded_action(
                    action_key,
                    name,
                    _send,
                    database=database,
                    task_id=kwargs.get("task_id", ""),
                    session_id=kwargs.get("session_id", ""),
                    actor=kwargs.get("source", "worker"),
                )
                return json.dumps(res, ensure_ascii=False), None

            monkeypatch.setattr(subagents, "execute_tool", fake_execute_tool)

            worker_calls = 0

            async def llm_handler(**kwargs):
                nonlocal worker_calls
                if kwargs.get("stream"):
                    return _make_stream_chunks("任务状态同步。")
                msgs = kwargs.get("messages", [])
                sys_txt = msgs[0]["content"] if msgs else ""
                if "严格验收官" in sys_txt:
                    if verifier_mode == "timeout":
                        raise asyncio.TimeoutError("verifier timed out")
                    if verifier_mode == "empty_obj":
                        return _make_llm_msg("{}")
                    if verifier_mode == "str_false":
                        return _make_llm_msg('{"passed": "false", "missing": "bad type"}')
                    if verifier_mode == "invalid_json":
                        return _make_llm_msg("not-json-at-all!!!")
                    if verifier_mode == "always_reject":
                        return _make_llm_msg(
                            json.dumps(
                                {
                                    "passed": False,
                                    "missing": "缺少最终签收证明",
                                    "rework_instruction": "补充签收证明",
                                },
                                ensure_ascii=False,
                            )
                        )
                worker_calls += 1
                # First call triggers the external side-effect tool; even on rework calls,
                # calling the same tool with same action_key MUST reuse receipt and NOT redo side effect!
                if worker_calls in (1, 3):
                    return _make_llm_msg(
                        "",
                        tool_calls=[
                            {
                                "id": f"tc_{worker_calls}",
                                "name": "workspace_write",
                                "arguments": {"path": "notes/ext.md", "content": "sent"},
                            }
                        ],
                    )
                return _make_llm_msg("已执行外部动作，回执 ext-rcpt。")

            monkeypatch.setattr(subagents, "_make_openai_client", lambda: _ScriptedOpenAI(llm_handler))

            task = subagents.launch_subagent_task(
                database=db,
                conversation_id=master["id"],
                title=f"T04验收-{case_name}",
                goal="执行外部动作并提交验收",
                session_id=f"t04-sess-{case_name}",
                project_id="proj-t04",
                acceptance_criteria="必须通过严格验收",
            )
            atask = subagents._RUNNING_TASKS.get(task["id"])
            if atask:
                await atask

            after = db.get_subagent_task(task["id"])
            assert after is not None
            assert after["status"] == "failed"
            assert after["outcome"] == expected_outcome
            assert after["outcome"] != "success"
            assert after["verification_status"] == expected_vstatus
            assert after["rework_count"] == expected_reworks
            # External side effect was NEVER redone automatically!
            assert side_effect_calls == 1
            # Result & report are persisted and re-verifiable without re-running tools
            assert after["result"] != ""
            assert after["report_path"].startswith("reports/")

            # Re-verify with a healthy verifier -> transitions to done/success/verified without touching tool
            async def healthy_verifier(**kwargs):
                return _make_llm_msg(json.dumps({"passed": True, "outcome": "success"}))

            rev = await subagents.reverify_subagent_task(
                db, task["id"], oai=_ScriptedOpenAI(healthy_verifier)
            )
            assert rev["ok"] is True
            assert rev["task"]["status"] == "done"
            assert rev["task"]["outcome"] == "success"
            assert rev["task"]["verification_status"] == "verified"
            assert side_effect_calls == 1
        finally:
            _reset_subagent_runtime()
            _cleanup_db(db_path)

    asyncio.run(_run())


def test_t04_extra_empty_reply_ack_only_codex_error_and_api_cap(monkeypatch):
    async def _run():
        _reset_subagent_runtime()
        db, ws, db_path, _ = _new_temp_env()
        monkeypatch.setattr(subagents, "workspace", ws)
        try:
            master = db.get_master_bot()

            # 1. OpenBot onlyAcknowledgesRequest -> verifier rejects
            verdict_ack = await subagents._verify_subagent_result(
                oai=_ScriptedOpenAI(lambda **kw: None),
                model="test",
                title="查日志",
                goal="查询服务日志",
                acceptance_criteria="",
                final_answer="收到，马上处理！",
                tool_log=[],
            )
            assert verdict_ack["passed"] is False
            assert verdict_ack["outcome"] == "failed"
            assert verdict_ack["reason"] == "only_acknowledges_request"

            # 2. Empty reply -> NEVER fabricated "后台任务已执行完成。"
            async def empty_llm(**kwargs):
                if kwargs.get("stream"):
                    return _make_stream_chunks("空回复说明。")
                return _make_llm_msg("")

            monkeypatch.setattr(subagents, "_make_openai_client", lambda: _ScriptedOpenAI(empty_llm))
            t_empty = subagents.launch_subagent_task(
                database=db,
                conversation_id=master["id"],
                title="空回复测试",
                goal="测试空回复",
                session_id="sess-empty",
            )
            if t_empty["id"] in subagents._RUNNING_TASKS:
                await subagents._RUNNING_TASKS[t_empty["id"]]
            r_empty = db.get_subagent_task(t_empty["id"])
            assert r_empty["status"] == "failed"
            assert r_empty["outcome"] == "failed"
            assert "后台任务已执行完成" not in r_empty["result"]

            # 3. Codex mid-stream error with partial turn_parts -> MUST fail, never swallow!
            db.set_runtime_settings({"engine_mode": "codex"})
            monkeypatch.setattr(subagents, "get_codex_status", lambda: {"logged_in": True})

            async def fake_codex_stream(**kwargs):
                yield {"type": "delta", "text": "部分输出内容..."}
                yield {"type": "error", "message": "codex stream disconnected mid-turn"}

            monkeypatch.setattr(subagents, "stream_codex_turn", fake_codex_stream)
            t_codex = subagents.launch_subagent_task(
                database=db,
                conversation_id=master["id"],
                title="Codex中断测试",
                goal="测试中途出错",
                session_id="sess-codex-err",
            )
            if t_codex["id"] in subagents._RUNNING_TASKS:
                await subagents._RUNNING_TASKS[t_codex["id"]]
            r_codex = db.get_subagent_task(t_codex["id"])
            assert r_codex["status"] == "failed"
            assert r_codex["outcome"] == "failed"
            assert "codex_error" in r_codex["failure_reason"]

            # 4. API loop cap exceeded -> fails instead of 'done'
            db.set_runtime_settings({"engine_mode": "api"})
            monkeypatch.setattr(subagents, "MAX_SUBAGENT_API_ROUNDS", 2)
            round_idx = 0

            async def infinite_tool_llm(**kwargs):
                nonlocal round_idx
                if kwargs.get("stream"):
                    return _make_stream_chunks("已达轮次上限。")
                if not kwargs.get("tools"):
                    return _make_llm_msg("已整理部分工具证据。")
                round_idx += 1
                return _make_llm_msg(
                    "",
                    tool_calls=[
                        {
                            "id": f"c_{round_idx}",
                            "name": "workspace_list",
                            "arguments": {"subdir": f"notes_{round_idx}"},
                        }
                    ],
                )

            monkeypatch.setattr(subagents, "_make_openai_client", lambda: _ScriptedOpenAI(infinite_tool_llm))
            t_cap = subagents.launch_subagent_task(
                database=db,
                conversation_id=master["id"],
                title="轮次上限测试",
                goal="测试上限",
                session_id="sess-cap",
            )
            if t_cap["id"] in subagents._RUNNING_TASKS:
                await subagents._RUNNING_TASKS[t_cap["id"]]
            r_cap = db.get_subagent_task(t_cap["id"])
            assert r_cap["status"] == "failed"
            assert r_cap["outcome"] != "success"
            assert r_cap["failure_reason"] == "max_rounds_exceeded"
        finally:
            _reset_subagent_runtime()
            _cleanup_db(db_path)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# T05: Unified DAG gate (failed, cancelled, missing, cycle, post-complete launch,
#      multi-upstream concurrent completion -> downstream starts EXACTLY ONCE)
# ---------------------------------------------------------------------------
def test_t05_unified_dag_gate_and_single_start_cas(monkeypatch):
    async def _run():
        _reset_subagent_runtime()
        db, ws, db_path, _ = _new_temp_env()
        monkeypatch.setattr(subagents, "workspace", ws)
        try:
            master = db.get_master_bot()
            launched_titles: list[str] = []

            async def fake_worker(database, task_id, *args, **kwargs):
                launched_titles.append(kwargs.get("title") or "")
                database.complete_task_execution_tx(
                    task_id,
                    status="done",
                    outcome="success",
                    verification_status="verified",
                    delivery_status="delivered",
                    result_summary="ok",
                    session_id=kwargs.get("session_id", ""),
                    session_status="idle",
                    bot_conv_id=kwargs.get("bot_conv_id", ""),
                    bot_status="idle",
                )
                subagents._RUNNING_TASKS.pop(task_id, None)

            monkeypatch.setattr(subagents, "_run_subagent_worker", fake_worker)

            # 1. Missing upstream -> rejected immediately on launch
            t_miss = subagents.launch_subagent_task(
                db, master["id"], "缺失上游下游", "goal", depends_on=["nonexistent-id"]
            )
            assert t_miss["status"] == "failed"
            assert t_miss["outcome"] == "blocked"
            assert t_miss["failure_reason"] == "missing_dependency:nonexistent-id"

            # 2. Failed upstream -> rejected on direct launch AND cascade-blocked on queued wakeup
            t_fail = db.create_subagent_task(
                master["id"], "失败上游", "g", status="failed", outcome="failed"
            )
            t_after_fail = subagents.launch_subagent_task(
                db, master["id"], "直接依赖失败上游", "g", depends_on=[t_fail["id"]]
            )
            assert t_after_fail["status"] == "failed"
            assert t_after_fail["outcome"] == "blocked"
            assert t_after_fail["failure_reason"] == f"upstream_failed:{t_fail['id']}"

            # 3. Cancelled upstream -> rejected on direct launch AND cascade-blocked via cancel_subagent_task
            t_run_cancel = db.create_subagent_task(master["id"], "待取消上游", "g", status="running")
            t_q_cancel = subagents.launch_subagent_task(
                db, master["id"], "等待取消的下游", "g", depends_on=[t_run_cancel["id"]]
            )
            assert t_q_cancel["status"] == "queued"
            subagents.cancel_subagent_task(db, task_id=t_run_cancel["id"])
            q_after_cancel = db.get_subagent_task(t_q_cancel["id"])
            assert q_after_cancel["status"] == "failed"
            assert q_after_cancel["outcome"] == "blocked"
            assert q_after_cancel["failure_reason"] == f"upstream_cancelled:{t_run_cancel['id']}"

            t_direct_cancel = subagents.launch_subagent_task(
                db, master["id"], "直接依赖已取消上游", "g", depends_on=[t_run_cancel["id"]]
            )
            assert t_direct_cancel["status"] == "failed"
            assert t_direct_cancel["outcome"] == "blocked"
            assert t_direct_cancel["failure_reason"] == f"upstream_cancelled:{t_run_cancel['id']}"

            # 4. Done but NOT verified/success upstream -> MUST block on both paths
            t_unverified = db.create_subagent_task(
                master["id"],
                "未验收上游",
                "g",
                status="done",
                outcome="unknown",
                verification_status="unverified",
            )
            t_after_unv = subagents.launch_subagent_task(
                db, master["id"], "依赖未验收上游", "g", depends_on=[t_unverified["id"]]
            )
            assert t_after_unv["status"] == "failed"
            assert t_after_unv["outcome"] == "blocked"
            assert "upstream_not_verified_success" in t_after_unv["failure_reason"]

            # 5. Cycle detection (A <-> B) -> blocked with failure_reason='cycle_detected'
            t_cyc_a = db.create_subagent_task(master["id"], "环A", "g", status="queued")
            t_cyc_b = db.create_subagent_task(
                master["id"], "环B", "g", status="queued", depends_on=[t_cyc_a["id"]]
            )
            # Point A -> B in SQLite to simulate a 2-node cycle
            with db.connect() as conn:
                conn.execute(
                    "UPDATE subagent_tasks SET depends_on_json = ? WHERE id = ?",
                    (json.dumps([t_cyc_b["id"]]), t_cyc_a["id"]),
                )
            subagents._trigger_ready_dependents(db, None)
            assert db.get_subagent_task(t_cyc_a["id"])["failure_reason"] == "cycle_detected"
            assert db.get_subagent_task(t_cyc_b["id"])["failure_reason"] == "cycle_detected"

            # 6. Post-completion launch (upstream already done + success + verified) -> launches directly
            t_ok1 = db.create_subagent_task(
                master["id"],
                "已验证上游1",
                "g",
                status="done",
                outcome="success",
                verification_status="verified",
            )
            t_post = subagents.launch_subagent_task(
                db, master["id"], "完成后派单", "g", depends_on=[t_ok1["id"]]
            )
            if t_post["id"] in subagents._RUNNING_TASKS:
                await subagents._RUNNING_TASKS[t_post["id"]]
            assert db.get_subagent_task(t_post["id"])["status"] == "done"
            assert launched_titles.count("完成后派单") == 1

            # 7. Multi-upstream concurrent completion + duplicate triggers -> downstream starts EXACTLY ONCE
            t_u1 = db.create_subagent_task(master["id"], "上游U1", "g", status="running")
            t_u2 = db.create_subagent_task(master["id"], "上游U2", "g", status="running")
            t_join = subagents.launch_subagent_task(
                db, master["id"], "双上游汇合下游", "g", depends_on=[t_u1["id"], t_u2["id"]]
            )
            assert t_join["status"] == "queued"

            # Complete both upstreams
            db.complete_task_execution_tx(
                t_u1["id"], status="done", outcome="success", verification_status="verified"
            )
            db.complete_task_execution_tx(
                t_u2["id"], status="done", outcome="success", verification_status="verified"
            )

            # Fire duplicate triggers concurrently
            res1 = subagents._trigger_ready_dependents(db, t_u1["id"])
            res2 = subagents._trigger_ready_dependents(db, t_u2["id"])
            res3 = subagents._trigger_ready_dependents(db, t_u1["id"])

            if t_join["id"] in subagents._RUNNING_TASKS:
                await subagents._RUNNING_TASKS[t_join["id"]]

            assert (len(res1) + len(res2) + len(res3)) == 1
            assert launched_titles.count("双上游汇合下游") == 1
            assert db.get_subagent_task(t_join["id"])["status"] == "done"
        finally:
            _reset_subagent_runtime()
            _cleanup_db(db_path)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# T06: Decoupled lock & delivery (Section 9 minimal repro)
#      - Pause Yuki delivery of Task A with asyncio.Event
#      - Task B on SAME session_id completes immediately without waiting for A
#      - A fails delivery while Task C is running on SAME session_id
#      - Retry A delivery -> A's tool count remains 1, B & C untouched!
# ---------------------------------------------------------------------------
def test_t06_lock_release_decoupled_delivery_and_safe_retry(monkeypatch):
    async def _run():
        _reset_subagent_runtime()
        db, ws, db_path, _ = _new_temp_env()
        monkeypatch.setattr(subagents, "workspace", ws)
        try:
            master = db.get_master_bot()
            shared_sid = "t06-shared-session"

            tool_counts = {"A": 0, "B": 0, "C": 0}
            a_delivery_started = asyncio.Event()
            a_delivery_gate = asyncio.Event()
            a_delivery_should_fail = {"flag": True}
            c_entered_tool = asyncio.Event()
            c_tool_gate = asyncio.Event()

            async def fake_execute_tool(name, arguments_json, database, openai_client, **kwargs):
                args = json.loads(arguments_json or "{}")
                tag = args.get("path", "")
                if "task_a" in tag:
                    tool_counts["A"] += 1
                    return json.dumps({"ok": True, "receipt": "rcpt-A"}, ensure_ascii=False), None
                if "task_b" in tag:
                    tool_counts["B"] += 1
                    return json.dumps({"ok": True, "receipt": "rcpt-B"}, ensure_ascii=False), None
                if "task_c" in tag:
                    tool_counts["C"] += 1
                    c_entered_tool.set()
                    await c_tool_gate.wait()
                    return json.dumps({"ok": True, "receipt": "rcpt-C"}, ensure_ascii=False), None
                return json.dumps({"ok": True}, ensure_ascii=False), None

            monkeypatch.setattr(subagents, "execute_tool", fake_execute_tool)

            async def fake_takeover(**kwargs):
                task = kwargs["task"]
                if task["title"] == "任务A":
                    a_delivery_started.set()
                    await a_delivery_gate.wait()
                    if a_delivery_should_fail["flag"]:
                        raise RuntimeError("simulated_yuki_delivery_timeout")
                    return "任务A 补发汇报成功。"
                return f"{task['title']} 汇报完成。"

            monkeypatch.setattr(subagents, "_synthesize_takeover_report", fake_takeover)

            call_seq: dict[str, int] = {}

            async def llm_handler(**kwargs):
                msgs = kwargs.get("messages", [])
                sys_txt = msgs[0]["content"] if msgs else ""
                if "严格验收官" in sys_txt:
                    return _make_llm_msg(json.dumps({"passed": True, "outcome": "success"}))
                # Identify current task by the first line ("任务标题：...") of the latest user prompt
                user_msgs = [str(m.get("content") or "") for m in msgs if m.get("role") == "user"]
                first_line = (user_msgs[-1].splitlines()[0] if user_msgs and user_msgs[-1] else "")
                tag = "task_a" if "任务A" in first_line else ("task_b" if "任务B" in first_line else "task_c")
                call_seq[tag] = call_seq.get(tag, 0) + 1
                if call_seq[tag] == 1:
                    return _make_llm_msg(
                        "",
                        tool_calls=[
                            {
                                "id": f"tc_{tag}",
                                "name": "workspace_write",
                                "arguments": {"path": f"notes/{tag}.md", "content": tag},
                            }
                        ],
                    )
                return _make_llm_msg(f"{tag} 已完成并落库，回执确认。")

            monkeypatch.setattr(subagents, "_make_openai_client", lambda: _ScriptedOpenAI(llm_handler))

            # 1. Launch Task A and wait until A finishes execution, releases lock, and pauses in delivery
            task_a = subagents.launch_subagent_task(
                db, master["id"], "任务A", "执行任务A", session_id=shared_sid, project_id="proj-t06"
            )
            await asyncio.wait_for(a_delivery_started.wait(), timeout=5.0)

            # Assert A's execution result is ALREADY persisted and queryable, and session is idle!
            snap_a = db.get_subagent_task(task_a["id"])
            assert snap_a["status"] == "done"
            assert snap_a["outcome"] == "success"
            assert snap_a["verification_status"] == "verified"
            assert snap_a["delivery_status"] == "pending"
            assert snap_a["report_path"] != ""
            assert tool_counts["A"] == 1
            assert db.get_subagent_session(shared_sid)["status"] == "idle"

            # 2. Immediately submit Task B on the SAME session_id while A is STILL stuck in delivery!
            task_b = subagents.launch_subagent_task(
                db, master["id"], "任务B", "执行任务B", session_id=shared_sid, project_id="proj-t06"
            )
            atask_b = subagents._RUNNING_TASKS[task_b["id"]]
            await asyncio.wait_for(atask_b, timeout=5.0)

            # Task B completed WITHOUT waiting for A's delivery!
            snap_b = db.get_subagent_task(task_b["id"])
            assert snap_b["status"] == "done"
            assert snap_b["outcome"] == "success"
            assert snap_b["delivery_status"] == "delivered"
            assert tool_counts["B"] == 1
            # Reports do NOT overwrite each other
            assert snap_a["report_path"] != snap_b["report_path"]

            # 3. Start Task C on the SAME session_id and pause C mid-execution (running!)
            task_c = subagents.launch_subagent_task(
                db, master["id"], "任务C", "执行任务C", session_id=shared_sid, project_id="proj-t06"
            )
            await asyncio.wait_for(c_entered_tool.wait(), timeout=5.0)
            assert db.get_subagent_session(shared_sid)["status"] == "running"
            bot_c = db.get_bot_by_session(shared_sid)
            assert bot_c["bot_status"] == "running"

            # 4. Now let Task A's delivery FAIL while C is running
            a_delivery_gate.set()
            atask_a = subagents._RUNNING_TASKS.get(task_a["id"])
            if atask_a:
                await asyncio.wait_for(atask_a, timeout=5.0)

            snap_a_failed_deliv = db.get_subagent_task(task_a["id"])
            # A's delivery_status is 'failed', but execution status/outcome stays done/success!
            assert snap_a_failed_deliv["delivery_status"] == "failed"
            assert "simulated_yuki_delivery_timeout" in snap_a_failed_deliv["delivery_error"]
            assert snap_a_failed_deliv["status"] == "done"
            assert snap_a_failed_deliv["outcome"] == "success"
            assert tool_counts["A"] == 1

            # CRITICAL: A's delivery failure MUST NOT reset C's running status or B's done status!
            assert db.get_subagent_task(task_b["id"])["status"] == "done"
            assert db.get_subagent_task(task_c["id"])["status"] == "running"
            assert db.get_subagent_session(shared_sid)["status"] == "running"
            assert db.get_bot_by_session(shared_sid)["bot_status"] == "running"

            # 5. Retry ONLY A's report delivery while C is STILL running
            a_delivery_should_fail["flag"] = False
            retry_out = await subagents.retry_task_report(db, task_a["id"])
            assert retry_out["ok"] is True
            assert retry_out["delivery_status"] == "delivered"

            snap_a_retried = db.get_subagent_task(task_a["id"])
            assert snap_a_retried["delivery_status"] == "delivered"
            assert snap_a_retried["status"] == "done"
            assert snap_a_retried["outcome"] == "success"
            # Tool was NEVER re-executed!
            assert tool_counts["A"] == 1
            # C is STILL running untouched!
            assert db.get_subagent_task(task_c["id"])["status"] == "running"
            assert db.get_subagent_session(shared_sid)["status"] == "running"

            # Unblock C and finish cleanly
            c_tool_gate.set()
            atask_c = subagents._RUNNING_TASKS.get(task_c["id"])
            if atask_c:
                await asyncio.wait_for(atask_c, timeout=5.0)
            assert db.get_subagent_task(task_c["id"])["status"] == "done"
            assert db.get_subagent_session(shared_sid)["status"] == "idle"
        finally:
            _reset_subagent_runtime()
            _cleanup_db(db_path)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# T07: Mid-flight versioned instruction ("先别发") during:
#      1) Execution phase  2) Verification phase  3) Pre-delivery phase
#      4) Already-sent returns truthful receipt   5) Strict per-task isolation
# ---------------------------------------------------------------------------
def test_t07_versioned_stop_delivery_all_phases_and_task_isolation(monkeypatch):
    async def _run():
        _reset_subagent_runtime()
        db, ws, db_path, _ = _new_temp_env()
        monkeypatch.setattr(subagents, "workspace", ws)
        try:
            master = db.get_master_bot()
            sid = "t07-worker-sess"

            # --- Phase 1: "先别发" arrives during EXECUTION phase ---
            exec_started = asyncio.Event()
            exec_gate = asyncio.Event()
            ext_send_calls = {"exec_phase": 0}

            async def fake_exec_phase_tool(name, arguments_json, database, openai_client, **kwargs):
                args = json.loads(arguments_json or "{}")
                if args.get("path") == "step1":
                    exec_started.set()
                    await exec_gate.wait()
                    return json.dumps({"ok": True, "prepared": True}, ensure_ascii=False), None
                # Second tool is an external send guarded by execute_guarded_action
                res = await app_tools.execute_guarded_action(
                    f"send-{kwargs.get('task_id')}",
                    "external_send",
                    lambda: (ext_send_calls.__setitem__("exec_phase", ext_send_calls["exec_phase"] + 1) or {"ok": True}),
                    database=database,
                    task_id=kwargs.get("task_id", ""),
                    session_id=kwargs.get("session_id", ""),
                )
                return json.dumps(res, ensure_ascii=False), None

            monkeypatch.setattr(subagents, "execute_tool", fake_exec_phase_tool)
            step_cnt = {"n": 0}

            async def llm_phase1(**kwargs):
                if kwargs.get("stream"):
                    return _make_stream_chunks("汇报内容。")
                msgs = kwargs.get("messages", [])
                sys_txt = msgs[0]["content"] if msgs else ""
                if "严格验收官" in sys_txt:
                    return _make_llm_msg(json.dumps({"passed": True, "outcome": "success"}))
                step_cnt["n"] += 1
                if step_cnt["n"] == 1:
                    return _make_llm_msg("", tool_calls=[{"id": "p1_1", "name": "workspace_write", "arguments": {"path": "step1", "content": "prep"}}])
                if step_cnt["n"] == 2:
                    return _make_llm_msg("", tool_calls=[{"id": "p1_2", "name": "workspace_write", "arguments": {"path": "send", "content": "go"}}])
                return _make_llm_msg("已按指示停止发送。")

            monkeypatch.setattr(subagents, "_make_openai_client", lambda: _ScriptedOpenAI(llm_phase1))
            t1 = subagents.launch_subagent_task(db, master["id"], "T07执行期", "准备并发送", session_id=sid)
            await asyncio.wait_for(exec_started.wait(), timeout=5.0)

            ins1 = subagents.send_message_to_subagent(db, master["id"], sid, "先别发", task_id=t1["id"])
            assert ins1["ok"] is True
            assert ins1["task_id"] == t1["id"]
            assert ins1["version"] == 1
            assert ins1["intent"] == "stop_delivery"
            assert ins1["status"] == "received"

            exec_gate.set()
            await asyncio.wait_for(subagents._RUNNING_TASKS[t1["id"]], timeout=5.0)

            assert ext_send_calls["exec_phase"] == 0  # External send was BLOCKED!
            t1_after = db.get_subagent_task(t1["id"])
            assert t1_after["delivery_status"] == "suppressed"
            t1_insts = db.list_task_instructions(t1["id"])
            assert t1_insts[0]["status"] == "applied"
            assert t1_insts[0]["adopted_at"] != ""
            assert t1_insts[0]["applied_at"] != ""

            # --- Phase 2: "先别发" arrives during VERIFICATION phase ---
            verify_started = asyncio.Event()
            verify_gate = asyncio.Event()

            async def fake_ok_tool(name, arguments_json, database, openai_client, **kwargs):
                return json.dumps({"ok": True, "data": "ready"}, ensure_ascii=False), None

            monkeypatch.setattr(subagents, "execute_tool", fake_ok_tool)
            p2_step = {"n": 0}

            async def llm_phase2(**kwargs):
                if kwargs.get("stream"):
                    return _make_stream_chunks("不应发出。")
                msgs = kwargs.get("messages", [])
                sys_txt = msgs[0]["content"] if msgs else ""
                if "严格验收官" in sys_txt:
                    verify_started.set()
                    await verify_gate.wait()
                    return _make_llm_msg(json.dumps({"passed": True, "outcome": "success"}))
                p2_step["n"] += 1
                if p2_step["n"] == 1:
                    return _make_llm_msg("", tool_calls=[{"id": "p2_1", "name": "workspace_write", "arguments": {"path": "draft", "content": "ok"}}])
                return _make_llm_msg("草稿已就绪，证据完整。")

            monkeypatch.setattr(subagents, "_make_openai_client", lambda: _ScriptedOpenAI(llm_phase2))
            msgs_before_p2 = len(db.list_messages(master["id"]))
            t2 = subagents.launch_subagent_task(db, master["id"], "T07验收期", "生成草稿", session_id=sid)
            await asyncio.wait_for(verify_started.wait(), timeout=5.0)

            ins2 = subagents.send_message_to_subagent(db, master["id"], sid, "先别发", task_id=t2["id"])
            assert ins2["status"] == "received"
            assert ins2["intent"] == "stop_delivery"

            verify_gate.set()
            await asyncio.wait_for(subagents._RUNNING_TASKS[t2["id"]], timeout=5.0)

            t2_after = db.get_subagent_task(t2["id"])
            assert t2_after["status"] == "done"
            assert t2_after["delivery_status"] == "suppressed"
            assert db.list_task_instructions(t2["id"])[0]["status"] == "applied"
            assert len(db.list_messages(master["id"])) == msgs_before_p2  # Zero user messages sent!

            # --- Phase 3: "先别发" arrives during PRE-DELIVERY phase (after lock release) ---
            pre_deliv_started = asyncio.Event()
            pre_deliv_gate = asyncio.Event()

            async def pause_takeover(**kwargs):
                pre_deliv_started.set()
                await pre_deliv_gate.wait()
                return "准备外发的总结。"

            monkeypatch.setattr(subagents, "_synthesize_takeover_report", pause_takeover)
            p3_step = {"n": 0}

            async def llm_phase3(**kwargs):
                msgs = kwargs.get("messages", [])
                sys_txt = msgs[0]["content"] if msgs else ""
                if "严格验收官" in sys_txt:
                    return _make_llm_msg(json.dumps({"passed": True, "outcome": "success"}))
                p3_step["n"] += 1
                if p3_step["n"] == 1:
                    return _make_llm_msg("", tool_calls=[{"id": "p3_1", "name": "workspace_write", "arguments": {"path": "draft3", "content": "ok"}}])
                return _make_llm_msg("结果已备好。")

            monkeypatch.setattr(subagents, "_make_openai_client", lambda: _ScriptedOpenAI(llm_phase3))
            msgs_before_p3 = len(db.list_messages(master["id"]))
            t3 = subagents.launch_subagent_task(db, master["id"], "T07汇报前", "准备汇报", session_id=sid)
            await asyncio.wait_for(pre_deliv_started.wait(), timeout=5.0)

            # Send "先别发" by session_id only (tests _DELIVERING_BY_SESSION resolution!)
            ins3 = subagents.send_message_to_subagent(db, master["id"], sid, "先别发")
            assert ins3["task_id"] == t3["id"]
            assert ins3["status"] == "received"

            pre_deliv_gate.set()
            await asyncio.wait_for(subagents._RUNNING_TASKS[t3["id"]], timeout=5.0)

            assert db.get_subagent_task(t3["id"])["delivery_status"] == "suppressed"
            assert db.list_task_instructions(t3["id"])[0]["status"] == "applied"
            assert len(db.list_messages(master["id"])) == msgs_before_p3

            # --- Phase 4 & 5: Unrelated Task C on SAME session_id delivers normally (NO bleed!),
            #     and late "先别发" returns real receipt without lying ---
            async def fast_takeover(**kwargs):
                return "任务C正常汇报给用户。"

            monkeypatch.setattr(subagents, "_synthesize_takeover_report", fast_takeover)
            p4_step = {"n": 0}

            async def llm_phase4(**kwargs):
                msgs = kwargs.get("messages", [])
                sys_txt = msgs[0]["content"] if msgs else ""
                if "严格验收官" in sys_txt:
                    return _make_llm_msg(json.dumps({"passed": True, "outcome": "success"}))
                p4_step["n"] += 1
                if p4_step["n"] == 1:
                    return _make_llm_msg("", tool_calls=[{"id": "p4_1", "name": "workspace_write", "arguments": {"path": "c_out", "content": "ok"}}])
                return _make_llm_msg("任务C执行完成，证据齐全。")

            monkeypatch.setattr(subagents, "_make_openai_client", lambda: _ScriptedOpenAI(llm_phase4))
            t4 = subagents.launch_subagent_task(db, master["id"], "T07后续无关任务", "全新任务", session_id=sid)
            await asyncio.wait_for(subagents._RUNNING_TASKS[t4["id"]], timeout=5.0)

            t4_after = db.get_subagent_task(t4["id"])
            # MUST NOT inherit "先别发" from t1/t2/t3!
            assert t4_after["status"] == "done"
            assert t4_after["outcome"] == "success"
            assert t4_after["delivery_status"] == "delivered"
            assert len(db.list_messages(master["id"])) == msgs_before_p3 + 1

            # Record a succeeded external receipt on t4, then send late "先别发"
            db.upsert_action_receipt(
                "act-t4-sent",
                "send_email",
                status="succeeded",
                task_id=t4["id"],
                external_receipt="msg-2026-real-receipt",
                result_summary="250 OK",
            )
            late_res = subagents.send_message_to_subagent(db, master["id"], sid, "先别发", task_id=t4["id"])
            assert late_res["already_sent"] is True
            assert late_res["intercepted"] is False
            assert late_res["external_receipt"] == "msg-2026-real-receipt"
            assert late_res["sent_at"] != ""
        finally:
            _reset_subagent_runtime()
            _cleanup_db(db_path)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# T09: Crash before DB persistence / platform disconnect ->
#      idempotent reconciles & reuses receipt without resend;
#      non-verifiable stays 'unknown' and refuses blind resend
# ---------------------------------------------------------------------------
def test_t09_action_receipt_crash_reconcile_and_unknown_guard():
    async def _run():
        db, _, db_path, _ = _new_temp_env()
        try:
            # Scenario A: Tool succeeds externally, then crash leaves receipt in 'pending'
            external_ledger: dict[str, dict[str, Any]] = {}
            send_calls_a = 0

            async def send_a():
                nonlocal send_calls_a
                send_calls_a += 1
                external_ledger["act-crash-1"] = {
                    "status": "succeeded",
                    "external_receipt": "smtp-250-id-A1",
                    "summary": "Delivered to platform",
                }
                # Simulate crash after platform accepted, before DB wrote 'succeeded'
                raise ConnectionError("process crashed / socket dropped after accept")

            res_a1 = await app_tools.execute_guarded_action(
                "act-crash-1",
                "send_notice",
                send_a,
                database=db,
                task_id="task-t09-a",
                idempotent=True,
            )
            assert res_a1["ok"] is False
            assert res_a1["status"] == "unknown"
            assert send_calls_a == 1
            assert db.get_action_receipt("act-crash-1")["status"] == "unknown"

            # Retry with same action_key + idempotent reconcile_fn -> reconciles & reuses receipt, NO resend!
            res_a2 = await app_tools.execute_guarded_action(
                "act-crash-1",
                "send_notice",
                send_a,
                database=db,
                task_id="task-t09-a",
                idempotent=True,
                reconcile_fn=lambda k: external_ledger.get(k, {"status": "unknown"}),
            )
            assert res_a2["ok"] is True
            assert res_a2["reconciled"] is True
            assert res_a2["reused_receipt"] is True
            assert res_a2["external_receipt"] == "smtp-250-id-A1"
            assert send_calls_a == 1  # NEVER resent!
            assert db.get_action_receipt("act-crash-1")["status"] == "succeeded"

            # Subsequent call with same action_key reuses succeeded receipt directly
            res_a3 = await app_tools.execute_guarded_action(
                "act-crash-1",
                "send_notice",
                send_a,
                database=db,
                task_id="task-t09-a",
                idempotent=True,
            )
            assert res_a3["ok"] is True
            assert res_a3["reused_receipt"] is True
            assert send_calls_a == 1

            # Scenario B: Pending receipt left by hard crash before final upsert (no disconnect error)
            db.upsert_action_receipt("act-hard-crash", "send_notice", status="pending", task_id="task-t09-b")
            external_ledger["act-hard-crash"] = {
                "found": True,
                "status": "succeeded",
                "external_receipt": "rcpt-hard-crash",
            }
            send_calls_b = 0

            def send_b():
                nonlocal send_calls_b
                send_calls_b += 1
                return {"ok": True}

            res_b = await app_tools.execute_guarded_action(
                "act-hard-crash",
                "send_notice",
                send_b,
                database=db,
                task_id="task-t09-b",
                idempotent=True,
                reconcile_fn=lambda k: external_ledger.get(k, {"status": "unknown"}),
            )
            assert res_b["ok"] is True
            assert res_b["reconciled"] is True
            assert res_b["external_receipt"] == "rcpt-hard-crash"
            assert send_calls_b == 0

            # Scenario C: Non-idempotent / unverifiable disconnect -> MUST remain 'unknown', NEVER blindly resend!
            send_calls_c = 0

            async def send_c():
                nonlocal send_calls_c
                send_calls_c += 1
                raise TimeoutError("gateway timed out after dispatch")

            res_c1 = await app_tools.execute_guarded_action(
                "act-non-idempotent",
                "wire_transfer",
                send_c,
                database=db,
                task_id="task-t09-c",
                idempotent=False,
            )
            assert res_c1["ok"] is False
            assert res_c1["status"] == "unknown"
            assert send_calls_c == 1

            # Retry without verifiable reconcile -> stays 'unknown', call count stays 1!
            res_c2 = await app_tools.execute_guarded_action(
                "act-non-idempotent",
                "wire_transfer",
                send_c,
                database=db,
                task_id="task-t09-c",
                idempotent=False,
            )
            assert res_c2["ok"] is False
            assert res_c2["status"] == "unknown"
            assert res_c2["blocked_reason"] == "unverified_previous_attempt"
            assert send_calls_c == 1
        finally:
            _cleanup_db(db_path)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# T13: Upgrade / Restart recovery (fail_orphaned_running_tasks):
#      legacy history readable, no duplicate dispatch, no outbound delivery,
#      consumed action_grant quota NEVER reset
# ---------------------------------------------------------------------------
def test_t13_restart_recovery_preserves_history_blocks_reissue_and_keeps_quota():
    async def _run():
        _reset_subagent_runtime()
        fd, db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            # 1. Seed legacy-compatible database + active tasks + consumed grant + succeeded receipt
            db1 = Database(db_path=db_path)
            master = db1.get_master_bot()
            t_hist = db1.create_subagent_task(
                master["id"], "历史已完成任务", "历史查询", status="done", outcome="success", verification_status="verified"
            )
            db1.update_subagent_task(t_hist["id"], result="历史结果完整保留", delivery_status="delivered")

            t_orphan = db1.create_subagent_task(
                master["id"], "重启中断任务", "执行变更", session_id="s-restart", status="running"
            )
            t_dep = db1.create_subagent_task(
                master["id"],
                "依赖中断任务的下游",
                "外发通知",
                session_id="s-restart-down",
                status="queued",
                depends_on=[t_orphan["id"]],
            )
            db1.create_action_grant("grant-t13-once", "external_send", task_id=t_orphan["id"], max_calls=1)
            assert db1.consume_action_grant("grant-t13-once") is True
            db1.upsert_action_receipt(
                "act-t13-sent",
                "external_send",
                status="succeeded",
                task_id=t_orphan["id"],
                external_receipt="rcpt-pre-restart",
            )

            # 2. Simulate process restart: new Database instance + fail_orphaned_running_tasks()
            db2 = Database(db_path=db_path)
            recovered = db2.fail_orphaned_running_tasks()
            assert recovered == 2

            # Legacy history remains readable
            hist_after = db2.get_subagent_task(t_hist["id"])
            assert hist_after is not None
            assert hist_after["status"] == "done"
            assert hist_after["result"] == "历史结果完整保留"

            # Orphaned running task & dependent queued task cleanly failed/blocked (NO re-dispatch)
            orphan_after = db2.get_subagent_task(t_orphan["id"])
            assert orphan_after["status"] == "failed"
            assert orphan_after["outcome"] == "unknown"
            assert orphan_after["failure_reason"] == "orphaned_on_restart"

            dep_after = db2.get_subagent_task(t_dep["id"])
            assert dep_after["status"] == "failed"
            assert dep_after["outcome"] == "blocked"
            assert dep_after["failure_reason"] == "upstream_failed_or_missing"

            # Triggering DAG after restart MUST NOT launch any task
            launched = subagents._trigger_ready_dependents(db2, None)
            assert launched == []
            assert len(subagents._RUNNING_TASKS) == 0

            # Consumed grant quota MUST NOT be reset after restart
            grant_after = db2.get_action_grant("grant-t13-once")
            assert grant_after["used_calls"] == 1
            assert grant_after["status"] == "exhausted"

            # Attempting guarded action after restart with same grant OR same action_key does NOT execute
            exec_count = 0

            def _should_not_run():
                nonlocal exec_count
                exec_count += 1
                return {"ok": True}

            res_grant = await app_tools.execute_guarded_action(
                "act-t13-new-key",
                "external_send",
                _should_not_run,
                database=db2,
                grant_key="grant-t13-once",
            )
            assert res_grant["ok"] is False
            assert res_grant["denied"] is True

            res_dedup = await app_tools.execute_guarded_action(
                "act-t13-sent",
                "external_send",
                _should_not_run,
                database=db2,
            )
            assert res_dedup["ok"] is True
            assert res_dedup["reused_receipt"] is True
            assert res_dedup["external_receipt"] == "rcpt-pre-restart"
            assert exec_count == 0
        finally:
            _reset_subagent_runtime()
            _cleanup_db(db_path)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Additional checks: tools.py NameError fix, blackboard visibility/scope,
#                    yuki_mcp_server ROLE_MODE enforcement
# ---------------------------------------------------------------------------
def test_tools_save_memory_blackboard_visibility_and_mcp_role_mode(monkeypatch):
    async def _run():
        db, ws, db_path, _ = _new_temp_env()
        try:
            # 1. tools.py:L978 NameError fix (save_memory uses source instead of undefined sender_name)
            out_str, _ = await app_tools.execute_tool(
                name="save_memory",
                arguments_json=json.dumps({"content": "测试记忆内容", "title": "测试标题", "memory_key": "test.key"}),
                database=db,
                openai_client=_ScriptedOpenAI(lambda **kw: None),
                ws=ws,
                source="WorkerAlpha",
            )
            parsed = json.loads(out_str)
            assert parsed["saved"] is True
            assert parsed["memory"]["author_bot"] == "WorkerAlpha"

            # 2. blackboard_update & blackboard_read visibility/scope validation
            upd_priv, _ = await app_tools.execute_tool(
                name="blackboard_update",
                arguments_json=json.dumps(
                    {"project_id": "proj-sec", "content": "机密部署要点", "visibility": "private"}
                ),
                database=db,
                openai_client=_ScriptedOpenAI(lambda **kw: None),
                ws=ws,
                source="Yuki",
            )
            assert json.loads(upd_priv)["ok"] is True

            # Reading private blackboard with group-only allowed_visibilities MUST be denied
            rd_denied, _ = await app_tools.execute_tool(
                name="blackboard_read",
                arguments_json=json.dumps({"project_id": "proj-sec"}),
                database=db,
                openai_client=_ScriptedOpenAI(lambda **kw: None),
                ws=ws,
                source="GroupBot",
                allowed_visibilities=["group"],
            )
            assert json.loads(rd_denied)["ok"] is False
            assert json.loads(rd_denied)["error"] == "blackboard_visibility_denied"

            # Invalid visibility rejected
            bad_vis, _ = await app_tools.execute_tool(
                name="blackboard_update",
                arguments_json=json.dumps({"project_id": "proj-sec", "content": "x", "visibility": "public_world"}),
                database=db,
                openai_client=_ScriptedOpenAI(lambda **kw: None),
                ws=ws,
                source="Yuki",
            )
            assert json.loads(bad_vis)["ok"] is False

            # 3. yuki_mcp_server ROLE_MODE enforcement (discovery AND direct tools/call)
            monkeypatch.setenv("YUKI_MCP_ROLE", "readonly")
            ro_names = {t["name"] for t in yuki_mcp_server._list_tools()}
            assert "senmaas_ssh_exec" not in ro_names
            assert "pc_exec" not in ro_names
            assert "pc_write_file" not in ro_names
            assert "senmaas_archive_set_limit" not in ro_names
            assert "blackboard_update" not in ro_names
            assert "blackboard_read" in ro_names
            assert "subagent_status" in ro_names

            err_txt, is_err = yuki_mcp_server.handle_tool_call("senmaas_ssh_exec", {"command": "id"})
            assert is_err is True
            assert "not permitted" in err_txt

            monkeypatch.setenv("YUKI_MCP_ROLE", "restricted")
            res_names = {t["name"] for t in yuki_mcp_server._list_tools()}
            assert "senmaas_ssh_exec" not in res_names
            assert "pc_exec" not in res_names
            assert "pc_write_file" not in res_names
            assert "senmaas_cred_renew" not in res_names
            assert "blackboard_update" in res_names
            assert "delegate_task" in res_names

            # Unknown mode fails closed to readonly
            monkeypatch.setenv("YUKI_MCP_ROLE", "unknown_weird_mode")
            unk_names = {t["name"] for t in yuki_mcp_server._list_tools()}
            assert unk_names == yuki_mcp_server.READONLY_TOOL_NAMES & {
                t["function"]["name"] for t in app_tools.TOOL_DEFINITIONS
            }

            monkeypatch.setenv("YUKI_MCP_ROLE", "all")
            all_names = {t["name"] for t in yuki_mcp_server._list_tools()}
            assert "senmaas_ssh_exec" in all_names
            assert "pc_exec" in all_names
        finally:
            _cleanup_db(db_path)

    asyncio.run(_run())


def test_verifier_strips_prior_verdict_lines_and_forwards_raw_tool_receipts():
    """Regression: rework verifier must NEVER see prior 'Verified ✗' lines as tool failures,
    and MUST receive redacted raw tool_results receipts from Codex/API execution."""
    captured_prompts: list[str] = []

    class _CaptureCompletions:
        async def create(self, **kwargs):
            msgs = kwargs.get("messages") or []
            user_msg = next((m["content"] for m in msgs if m.get("role") == "user"), "")
            captured_prompts.append(user_msg)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=json.dumps(
                                {
                                    "passed": True,
                                    "outcome": "success",
                                    "missing": "",
                                    "rework_instruction": "",
                                }
                            )
                        )
                    )
                ]
            )

    fake_oai = SimpleNamespace(chat=SimpleNamespace(completions=_CaptureCompletions()))

    async def _run():
        verdict = await subagents._verify_subagent_result(
            oai=fake_oai,
            model="fake-model",
            title="凭据巡检",
            goal="只读核对到期时间",
            acceptance_criteria="报告到期时间、下次检查时间和是否续期",
            final_answer="到期时间 2026-12-28 01:15:41 UTC，晚于下次检查 36 小时 0 分 41 秒，未续期。",
            tool_log=[
                "Checked SenMaaS credential validity",
                "Verified ✗ 上轮误判打回 → 自动打回重做（第 1 次）",
                "Checked SenMaaS credential validity",
            ],
            tool_results=[
                {
                    "tool_name": "senmaas_cred_status",
                    "ok": True,
                    "failed": False,
                    "output": '{"valid": true, "expires_at": "2026-12-27T20:15:41-05:00", "password": "super-secret-value"}',
                    "error": "",
                }
            ],
        )
        assert verdict["passed"] is True
        assert verdict["outcome"] == "success"
        assert verdict["verification_status"] == "verified"
        assert len(captured_prompts) == 1
        sent = captured_prompts[0]
        # Prior verifier rejection lines MUST NOT leak into verifier input
        assert "Verified ✗" not in sent
        assert "上轮误判打回" not in sent
        # Raw tool receipt MUST be forwarded and secrets scrubbed
        assert "【原始工具回执（最新执行）】" in sent
        assert "senmaas_cred_status" in sent
        assert "2026-12-27T20:15:41-05:00" in sent
        assert "super-secret-value" not in sent

    asyncio.run(_run())

