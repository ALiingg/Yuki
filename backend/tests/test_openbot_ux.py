import os
import shutil
import tempfile
from typing import Any

from fastapi.testclient import TestClient

from app import main as app_main
from app import pc_bridge as pc_bridge_mod
from app import subagents as subagents_mod
from app.db import Database
from app.workspace import WorkspaceManager


def _make_client():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    ws_dir = tempfile.mkdtemp(prefix="yuki_openbot_ws_")
    test_db = Database(db_path=path)
    test_ws = WorkspaceManager(root_path=ws_dir)
    app_main.db = test_db
    app_main.workspace = test_ws
    pc_bridge_mod.reset_pc_bridge_state()
    pc_bridge_mod.db = test_db
    return TestClient(app_main.app), test_db, path, ws_dir


def _cleanup(path: str, ws_dir: str) -> None:
    pc_bridge_mod.reset_pc_bridge_state()
    if os.path.exists(path):
        os.remove(path)
    shutil.rmtree(ws_dir, ignore_errors=True)


def test_side_threads_crud_archive_and_legacy_isolation():
    client, test_db, path, ws_dir = _make_client()
    try:
        # Create a custom worker bot with non-default persona/project_id/visibility
        bot = test_db.create_conversation(
            title="Haru",
            persona="geek",
            kind="worker",
            project_id="senmaas",
            visibility="team",
            channel="app",
            session_id="haru-ops",
        )
        bot_id = bot["id"]

        # Non-existent parent must return 404
        missing = client.post(
            "/api/conversations/nonexistent-conv-id/threads",
            json={"title": "幽灵线程"},
        )
        assert missing.status_code == 404

        # Create a side thread under Haru
        r_create = client.post(
            f"/api/conversations/{bot_id}/threads",
            json={
                "title": "排查慢查询",
                "thread_kind": "side_thread",
                "started_by_bot": "Haru",
            },
        )
        assert r_create.status_code == 200
        thread = r_create.json()["thread"]
        tid = thread["id"]
        assert thread["title"] == "排查慢查询"
        assert thread["parent_conv_id"] == bot_id
        assert thread["thread_kind"] == "side_thread"
        assert thread["started_by_bot"] == "Haru"
        assert thread["archived"] is False
        # Inherited parent metadata
        assert thread["persona"] == "geek"
        assert thread["project_id"] == "senmaas"
        assert thread["visibility"] == "team"

        # List side threads
        r_list = client.get(f"/api/conversations/{bot_id}/threads")
        assert r_list.status_code == 200
        threads = r_list.json()["threads"]
        assert len(threads) == 1
        item = threads[0]
        for field in (
            "id",
            "title",
            "parent_conv_id",
            "thread_kind",
            "started_by_bot",
            "archived",
            "updated_at",
            "bot_status",
        ):
            assert field in item
        assert item["id"] == tid

        # Legacy GET /api/conversations MUST NOT be polluted by side threads
        legacy_convs = client.get("/api/conversations").json()
        legacy_ids = {c["id"] for c in legacy_convs}
        assert "yuki-master" in legacy_ids
        assert bot_id in legacy_ids
        assert tid not in legacy_ids

        # Opt-in include_side_threads=true returns the side thread
        all_convs = client.get("/api/conversations?include_side_threads=true").json()
        assert tid in {c["id"] for c in all_convs}

        # Wrong parent on archive returns 404
        bad_arch = client.post(
            f"/api/conversations/yuki-master/threads/{tid}/archive",
            json={"archived": True},
        )
        assert bad_arch.status_code == 404

        # Archive the side thread
        r_arch = client.post(
            f"/api/conversations/{bot_id}/threads/{tid}/archive",
            json={"archived": True},
        )
        assert r_arch.status_code == 200
        assert r_arch.json()["thread"]["archived"] is True

        # Default threads list hides archived; include_archived=true reveals it
        assert client.get(f"/api/conversations/{bot_id}/threads").json()["threads"] == []
        with_arch = client.get(
            f"/api/conversations/{bot_id}/threads?include_archived=true"
        ).json()["threads"]
        assert len(with_arch) == 1
        assert with_arch[0]["id"] == tid
        assert with_arch[0]["archived"] is True

        # Unarchive restores it
        r_unarch = client.post(
            f"/api/conversations/{bot_id}/threads/{tid}/archive",
            json={"archived": False},
        )
        assert r_unarch.status_code == 200
        assert r_unarch.json()["thread"]["archived"] is False
        assert len(client.get(f"/api/conversations/{bot_id}/threads").json()["threads"]) == 1
    finally:
        _cleanup(path, ws_dir)


def test_fifo_queue_crud_edit_token_and_run_in_new_thread():
    client, test_db, path, ws_dir = _make_client()
    try:
        conv_id = "yuki-master"

        # Empty / whitespace content rejected with 400
        bad_empty = client.post(
            f"/api/conversations/{conv_id}/queue",
            json={"content": "   "},
        )
        assert bad_empty.status_code == 400

        # Enqueue 3 messages in FIFO order
        q1 = client.post(
            f"/api/conversations/{conv_id}/queue",
            json={"content": "第一条排队消息", "sender": "user"},
        )
        q2 = client.post(
            f"/api/conversations/{conv_id}/queue",
            json={"content": "第二条需要开新线程执行的长消息内容用于测试默认标题截取超过二十四字", "sender": "user"},
        )
        q3 = client.post(
            f"/api/conversations/{conv_id}/queue",
            json={"content": "第三条将被撤回", "sender": "user"},
        )
        assert q1.status_code == 200 and q2.status_code == 200 and q3.status_code == 200
        id1 = q1.json()["item"]["id"]
        id2 = q2.json()["item"]["id"]
        id3 = q3.json()["item"]["id"]

        # Verify FIFO order via GET
        listed = client.get(f"/api/conversations/{conv_id}/queue").json()["items"]
        assert [x["id"] for x in listed] == [id1, id2, id3]
        assert [x["position"] for x in listed] == [1, 2, 3]

        # PATCH without edit_token auto-holds and updates seamlessly
        p1 = client.patch(
            f"/api/conversations/{conv_id}/queue/{id1}",
            json={"content": "第一条已编辑消息"},
        )
        assert p1.status_code == 200
        assert p1.json()["item"]["content"] == "第一条已编辑消息"
        assert p1.json()["item"]["status"] == "queued"

        # PATCH with edit_token protection
        held = test_db.hold_queued_message_for_edit(id1, "tok-secret-1")
        assert held is not None and held["status"] == "editing"

        # Auto-hold attempt while already held -> 409 Conflict
        conflict_no_tok = client.patch(
            f"/api/conversations/{conv_id}/queue/{id1}",
            json={"content": "抢占失败"},
        )
        assert conflict_no_tok.status_code == 409

        # Wrong edit_token -> 409 Conflict
        conflict_wrong_tok = client.patch(
            f"/api/conversations/{conv_id}/queue/{id1}",
            json={"content": "错误令牌", "edit_token": "tok-wrong"},
        )
        assert conflict_wrong_tok.status_code == 409

        # Correct edit_token -> 200 and back to queued
        ok_tok = client.patch(
            f"/api/conversations/{conv_id}/queue/{id1}",
            json={"content": "带令牌更新成功", "edit_token": "tok-secret-1"},
        )
        assert ok_tok.status_code == 200
        assert ok_tok.json()["item"]["content"] == "带令牌更新成功"
        assert ok_tok.json()["item"]["status"] == "queued"

        # Non-existent queue item PATCH -> 404
        assert (
            client.patch(
                f"/api/conversations/{conv_id}/queue/no-such-msg",
                json={"content": "x"},
            ).status_code
            == 404
        )

        # DELETE cancels item
        d3 = client.delete(f"/api/conversations/{conv_id}/queue/{id3}")
        assert d3.status_code == 200
        assert d3.json()["ok"] is True
        # Deleting already-cancelled item returns ok=False
        d3_again = client.delete(f"/api/conversations/{conv_id}/queue/{id3}")
        assert d3_again.status_code == 200
        assert d3_again.json()["ok"] is False

        # run-in-new-thread cancels q2 and creates a Side Thread returning original content
        r_new = client.post(
            f"/api/conversations/{conv_id}/queue/{id2}/run-in-new-thread",
            json={},
        )
        assert r_new.status_code == 200
        body = r_new.json()
        assert (
            body["content"]
            == "第二条需要开新线程执行的长消息内容用于测试默认标题截取超过二十四字"
        )
        new_thread = body["thread"]
        assert new_thread["parent_conv_id"] == conv_id
        assert new_thread["thread_kind"] == "side_thread"
        assert len(new_thread["title"]) <= 24
        assert new_thread["title"] == body["content"][:24]

        # Queue now only has id1
        remaining = client.get(f"/api/conversations/{conv_id}/queue").json()["items"]
        assert [x["id"] for x in remaining] == [id1]

        # Calling run-in-new-thread again on already-cancelled id2 returns 404
        r_new_again = client.post(
            f"/api/conversations/{conv_id}/queue/{id2}/run-in-new-thread",
            json={},
        )
        assert r_new_again.status_code == 404
    finally:
        _cleanup(path, ws_dir)


def test_awaiting_tasks_four_axes_and_scoping():
    client, test_db, path, ws_dir = _make_client()
    try:
        haru = test_db.create_conversation(
            title="Haru",
            kind="worker",
            project_id="senmaas",
            session_id="haru-ops",
        )
        vera = test_db.create_conversation(
            title="Vera",
            kind="worker",
            project_id="other",
            session_id="vera-qa",
        )
        side = test_db.create_side_thread(
            parent_conv_id="yuki-master",
            title="Haru 执行线程",
            thread_kind="teammate_thread",
            started_by_bot="Haru",
        )

        # 1. Running task linked to yuki-master via source_conv_id and thread_conv_id
        t_run = test_db.create_subagent_task(
            conversation_id="yuki-master",
            title="检查归档速率",
            goal="查询归档参数",
            session_id="haru-ops",
            project_id="senmaas",
            status="running",
            progress_text="正在读取配置…",
            source_conv_id="yuki-master",
            thread_conv_id=side["id"],
        )

        # 2. Unspecified-source master queued task
        t_queued = test_db.create_subagent_task(
            conversation_id="",
            title="主控默认队列任务",
            goal="等待执行",
            session_id="haru-ops",
            status="queued",
            progress_text="排队中…",
        )

        # 3. Recently finished task with delivery_status == pending -> stays in awaiting
        t_pending_delivery = test_db.create_subagent_task(
            conversation_id="yuki-master",
            title="待汇报巡检",
            goal="巡检完成待汇总",
            session_id="haru-ops",
            status="done",
            outcome="success",
            verification_status="verified",
            verification_reason="已核验日志证据",
            delivery_status="pending",
            report_path="reports/inspect.md",
            source_conv_id="yuki-master",
        )

        # 4. 6 completed/failed tasks -> recent capped at 5
        recent_ids = []
        for idx in range(6):
            is_fail = idx == 5
            tr = test_db.create_subagent_task(
                conversation_id="yuki-master",
                title=f"历史任务 #{idx}",
                goal="历史目标",
                session_id="haru-ops",
                status="failed" if is_fail else "done",
                outcome="failed" if is_fail else "success",
                verification_status="failed" if is_fail else "verified",
                verification_reason="缺少真实证据" if is_fail else "核验通过",
                delivery_status="failed" if is_fail else "delivered",
                delivery_error="推送超时" if is_fail else "",
                failure_reason="verification_failed" if is_fail else "",
                report_path=f"reports/r{idx}.md",
                task_version=2,
                instruction_version=3 if is_fail else 1,
                source_conv_id="yuki-master",
            )
            recent_ids.append(tr["id"])

        # 5. Unrelated task bound exclusively to Vera
        t_vera = test_db.create_subagent_task(
            conversation_id=vera["id"],
            title="Vera 独立任务",
            goal="独立测试",
            session_id="vera-qa",
            status="running",
            source_conv_id=vera["id"],
        )

        # Check yuki-master awaiting endpoint
        resp = client.get("/api/conversations/yuki-master/awaiting")
        assert resp.status_code == 200
        data = resp.json()
        awaiting_map = {item["task_id"]: item for item in data["awaiting"]}
        assert {t_run["id"], t_queued["id"], t_pending_delivery["id"]}.issubset(
            set(awaiting_map.keys())
        )
        assert t_vera["id"] not in awaiting_map

        # Verify all 17 required fields on awaiting item
        run_item = awaiting_map[t_run["id"]]
        expected_fields = {
            "task_id",
            "title",
            "bot_name",
            "bot_conv_id",
            "thread_conv_id",
            "status",
            "outcome",
            "verification_status",
            "verification_reason",
            "delivery_status",
            "delivery_error",
            "failure_reason",
            "progress_text",
            "report_path",
            "task_version",
            "instruction_version",
            "updated_at",
        }
        assert expected_fields.issubset(set(run_item.keys()))
        assert run_item["bot_name"] == "Haru"
        assert run_item["bot_conv_id"] == haru["id"]
        assert run_item["thread_conv_id"] == side["id"]

        # Recent capped at 5 and carries 4-axis fields
        assert len(data["recent"]) == 5
        recent_map = {item["task_id"]: item for item in data["recent"]}
        assert recent_ids[-1] in recent_map
        failed_item = recent_map[recent_ids[-1]]
        assert failed_item["status"] == "failed"
        assert failed_item["outcome"] == "failed"
        assert failed_item["verification_status"] == "failed"
        assert failed_item["verification_reason"] == "缺少真实证据"
        assert failed_item["delivery_status"] == "failed"
        assert failed_item["delivery_error"] == "推送超时"
        assert failed_item["failure_reason"] == "verification_failed"
        assert failed_item["report_path"] == "reports/r5.md"
        assert failed_item["task_version"] == 2
        assert failed_item["instruction_version"] == 3

        # Vera conversation only sees Vera's task, not Yuki's unspecified-source master task
        vera_resp = client.get(f"/api/conversations/{vera['id']}/awaiting").json()
        vera_ids = {x["task_id"] for x in vera_resp["awaiting"]}
        assert vera_ids == {t_vera["id"]}
    finally:
        _cleanup(path, ws_dir)


def test_task_instructions_receipts_and_retry_report(monkeypatch):
    client, test_db, path, ws_dir = _make_client()
    try:
        test_db.get_or_create_subagent_session("haru-ops", project_id="senmaas", name="Haru")
        task = test_db.create_subagent_task(
            conversation_id="yuki-master",
            title="发版前巡检",
            goal="检查生产健康状态",
            session_id="haru-ops",
            project_id="senmaas",
            status="running",
            source_conv_id="yuki-master",
        )
        tid = task["id"]

        # 1. Empty instruction content -> 400; missing task -> 404
        assert (
            client.post(
                f"/api/subagents/tasks/{tid}/instructions",
                json={"content": "   "},
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/subagents/tasks/missing-task-id/instructions",
                json={"content": "补充检查 Redis"},
            ).status_code
            == 404
        )

        # 2. Append versioned instructions v1 & v2
        r1 = client.post(
            f"/api/subagents/tasks/{tid}/instructions",
            json={"content": "顺便核对一下归档延迟指标", "sender": "user"},
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["ok"] is True
        assert d1["task_id"] == tid
        assert d1["version"] == 1
        assert d1["status"] == "received"
        assert d1["intent"] == "update"

        r2 = client.post(
            f"/api/subagents/tasks/{tid}/instructions",
            json={"content": "先别发外部通知，我确认后再发", "sender": "user"},
        )
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["ok"] is True
        assert d2["version"] == 2
        assert d2["intent"] == "stop_delivery"

        # 3. List instructions returns v1 & v2 in ascending order
        r_ins = client.get(f"/api/subagents/tasks/{tid}/instructions")
        assert r_ins.status_code == 200
        ins_list = r_ins.json()["instructions"]
        assert [x["version"] for x in ins_list] == [1, 2]
        assert ins_list[0]["content"] == "顺便核对一下归档延迟指标"
        assert ins_list[1]["intent"] == "stop_delivery"

        # 4. Action receipts endpoint
        test_db.upsert_action_receipt(
            action_key=f"act-{tid}-1",
            tool_name="senmaas_prod_status",
            status="succeeded",
            task_id=tid,
            session_id="haru-ops",
            conversation_id="yuki-master",
            actor="Haru",
            risk_level="normal",
            instruction_version=1,
            result_summary="all pods healthy",
            external_receipt="pod-check-ok",
        )
        r_rec = client.get(f"/api/subagents/tasks/{tid}/receipts")
        assert r_rec.status_code == 200
        recs = r_rec.json()["receipts"]
        assert len(recs) == 1
        assert recs[0]["tool_name"] == "senmaas_prod_status"
        assert recs[0]["status"] == "succeeded"
        assert recs[0]["external_receipt"] == "pod-check-ok"

        # 5. retry-report: missing task returns 404
        assert (
            client.post("/api/subagents/tasks/missing-task-id/retry-report").status_code
            == 404
        )

        # 6. retry-report on finalized task with delivery_status="failed" (zero network, no tool re-run)
        done_task = test_db.create_subagent_task(
            conversation_id="yuki-master",
            title="汇报补发测试",
            goal="生成日报",
            session_id="haru-ops",
            project_id="senmaas",
            status="done",
            outcome="success",
            verification_status="verified",
            verification_reason="已验证",
            delivery_status="failed",
            delivery_error="网络抖动导致上次汇报失败",
            source_conv_id="yuki-master",
        )
        test_db.update_subagent_task(done_task["id"], result="所有节点状态正常，0 异常。")

        async def _fake_takeover(*_args: Any, **_kwargs: Any) -> str:
            return "巡检完成，所有节点正常，已补发汇报。"

        monkeypatch.setattr(subagents_mod, "_synthesize_takeover_report", _fake_takeover)
        monkeypatch.setattr(
            subagents_mod,
            "_make_openai_client",
            lambda: object(),
        )
        import app.automemory as automemory_mod

        monkeypatch.setattr(automemory_mod, "schedule_auto_memory", lambda *a, **kw: None)

        r_retry = client.post(
            f"/api/subagents/tasks/{done_task['id']}/retry-report"
        )
        assert r_retry.status_code == 200
        retry_body = r_retry.json()
        assert retry_body["ok"] is True
        assert retry_body["delivery_status"] == "delivered"
        refreshed = test_db.get_subagent_task(done_task["id"])
        assert refreshed is not None
        assert refreshed["delivery_status"] == "delivered"
        assert refreshed["delivery_error"] == ""
    finally:
        _cleanup(path, ws_dir)


def test_pc_bridge_result_device_id_forwarding_and_legacy_compat(monkeypatch):
    client, test_db, path, ws_dir = _make_client()
    try:
        # 1. Device-bound job in timed_out_unknown state (tests /api/pc-bridge/result and /api/pc/result/{job_id})
        test_db.upsert_pc_job(
            job_id="job-dev-1",
            action="pc_exec",
            device_id="win-laptop-01",
            conn_id="conn-1",
            task_id="task-pc-1",
            status="timed_out_unknown",
        )

        # Wrong device_id -> rejected
        r_wrong = client.post(
            "/api/pc-bridge/result",
            json={
                "job_id": "job-dev-1",
                "device_id": "evil-pc-99",
                "ok": True,
                "stdout": "spoofed",
            },
        )
        assert r_wrong.status_code == 200
        assert r_wrong.json()["ok"] is False
        assert test_db.get_pc_job("job-dev-1")["status"] == "timed_out_unknown"

        # Missing device_id on device-bound job -> rejected
        r_missing_dev = client.post(
            "/api/pc-bridge/result/job-dev-1",
            json={"ok": True, "stdout": "no-device-id"},
        )
        assert r_missing_dev.status_code == 200
        assert r_missing_dev.json()["ok"] is False
        assert test_db.get_pc_job("job-dev-1")["status"] == "timed_out_unknown"

        # Matching device_id via /api/pc-bridge/result -> accepted & reconciled to completed
        r_ok = client.post(
            "/api/pc-bridge/result",
            json={
                "job_id": "job-dev-1",
                "device_id": "win-laptop-01",
                "ok": True,
                "stdout": "reconciled-ok",
            },
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["ok"] is True
        reconciled = pc_bridge_mod.reconcile_pc_job("job-dev-1", database=test_db)
        assert reconciled["status"] == "completed"
        assert reconciled["result"]["reconciled_late"] is True
        assert reconciled["result"]["stdout"] == "reconciled-ok"

        # 2. Legacy job (no device_id bound): old client without device_id MUST stay compatible
        test_db.upsert_pc_job(
            job_id="job-legacy-1",
            action="pc_list_dir",
            device_id="",
            conn_id="conn-legacy",
            task_id="task-legacy-1",
            status="running",
        )

        # Spoofed device_id on legacy job -> rejected
        r_spoof = client.post(
            "/api/pc/result/job-legacy-1?device_id=fake-dev",
            json={"ok": True, "entries": []},
        )
        assert r_spoof.status_code == 200
        assert r_spoof.json()["ok"] is False

        # Old client posting to /api/pc/result/{job_id} without device_id -> accepted!
        r_legacy = client.post(
            "/api/pc/result/job-legacy-1",
            json={"ok": True, "entries": ["a.txt"]},
        )
        assert r_legacy.status_code == 200
        assert r_legacy.json()["ok"] is True
        assert test_db.get_pc_job("job-legacy-1")["status"] == "completed"

        # 3. Verify /api/pc-bridge/stream and /api/pc/stream forward device_id, supports_cancel, conn_id
        captured: list[dict[str, Any]] = []

        async def _stub_stream(**kwargs: Any):
            captured.append(kwargs)
            yield 'event: connected\ndata: {"ok": true}\n\n'

        monkeypatch.setattr(pc_bridge_mod, "pc_command_stream", _stub_stream)

        s1 = client.get(
            "/api/pc-bridge/stream?hostname=MyPC&device_id=win-01&supports_cancel=true&conn_id=c-42"
        )
        assert s1.status_code == 200
        assert captured[-1]["device_id"] == "win-01"
        assert captured[-1]["supports_cancel"] is True
        assert captured[-1]["conn_id"] == "c-42"

        # Legacy stream without new params still works
        s2 = client.get("/api/pc/stream?hostname=OldPC")
        assert s2.status_code == 200
        assert captured[-1]["device_id"] == ""
        assert captured[-1]["supports_cancel"] is False
        assert captured[-1]["conn_id"] is None
    finally:
        _cleanup(path, ws_dir)


def test_memories_and_team_events_optional_visibility_filter():
    client, test_db, path, ws_dir = _make_client()
    try:
        test_db.add_memory(
            content="仅自己可见的私密偏好",
            title="私密偏好",
            visibility="private",
        )
        test_db.add_memory(
            content="团队共享发布规范",
            title="团队规范",
            visibility="team",
        )

        # Without visibility filter -> backward-compatible full list
        all_mems = client.get("/api/memories").json()
        assert len(all_mems) == 2

        team_mems = client.get("/api/memories?visibility=team").json()
        assert len(team_mems) == 1
        assert team_mems[0]["visibility"] == "team"

        priv_mems = client.get("/api/memories?visibility=private").json()
        assert len(priv_mems) == 1
        assert priv_mems[0]["visibility"] == "private"

        # Team events with optional visibility filter
        test_db.add_team_event(
            bot_name="Yuki",
            summary="私密复盘笔记",
            project_id="senmaas",
            visibility="private",
        )
        test_db.add_team_event(
            bot_name="Haru",
            summary="团队可见巡检结论",
            project_id="senmaas",
            visibility="team",
        )

        default_events = client.get("/api/team-events?project_id=senmaas").json()
        assert len(default_events) == 1
        assert default_events[0]["visibility"] == "team"

        priv_events = client.get(
            "/api/team-events?project_id=senmaas&visibility=private"
        ).json()
        assert len(priv_events) == 1
        assert priv_events[0]["visibility"] == "private"

        all_events = client.get(
            "/api/team-events?project_id=senmaas&visibility=all"
        ).json()
        assert len(all_events) == 2
    finally:
        _cleanup(path, ws_dir)
