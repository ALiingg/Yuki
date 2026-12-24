import os
import tempfile

from fastapi.testclient import TestClient

from app import main as app_main
from app.db import Database
from app.workspace import WorkspaceManager


def _make_client():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    ws_dir = tempfile.mkdtemp(prefix="yuki_ws_")
    test_db = Database(db_path=path)
    test_ws = WorkspaceManager(root_path=ws_dir)
    app_main.db = test_db
    app_main.workspace = test_ws
    return TestClient(app_main.app), path, ws_dir


def test_health_admin_and_personas():
    client, path, _ws = _make_client()
    try:
        r = client.get("/health")
        assert r.status_code == 200
        assert r.json()["status"] == "ok"
        assert r.json()["reasoning_effort"] == "auto"

        admin = client.get("/admin")
        assert admin.status_code == 200
        assert "Yuki" in admin.text

        ov = client.get("/api/admin/overview")
        assert ov.status_code == 200
        assert ov.json()["config"]["reasoning_effort"] == "auto"
        assert ov.json()["config"]["subagent_model"] == "gpt-6.3-astra"
        assert ov.json()["config"]["subagent_reasoning_effort"] == "auto"

        upd = client.put("/api/admin/settings", json={"reasoning_effort": "medium"})
        assert upd.status_code == 200
        assert upd.json()["reasoning_effort"] == "medium"

        p = client.get("/api/personas")
        assert p.status_code == 200
        ids = {item["id"] for item in p.json()}
        assert {"grok", "geek", "concise"}.issubset(ids)
    finally:
        os.remove(path)


def test_conversations_memories_workspace_and_tasks_crud():
    client, path, _ws = _make_client()
    try:
        # Conversation
        c = client.post("/api/conversations", json={"title": "测试对话", "persona": "grok"})
        assert c.status_code == 200
        cid = c.json()["id"]

        # Upgraded Memory (title, tags, importance, pinned, update)
        m = client.post(
            "/api/memories",
            json={
                "title": "语言偏好",
                "content": "用户偏好中文交流",
                "category": "preference",
                "tags": ["中文", "风格"],
                "importance": 5,
                "pinned": True,
            },
        )
        assert m.status_code == 200
        mid = m.json()["id"]
        assert m.json()["pinned"] is True
        upd = client.put(f"/api/memories/{mid}", json={"pinned": False, "importance": 4})
        assert upd.status_code == 200
        assert upd.json()["pinned"] is False
        assert len(client.get("/api/memories?q=中文").json()) == 1
        assert client.delete(f"/api/memories/{mid}").status_code == 200

        # Workspace CRUD + Path Traversal Guard
        files = client.get("/api/workspace/files").json()
        assert any(f["path"] == "SOUL.md" for f in files)
        w = client.put("/api/workspace/file", json={"path": "notes/test.md", "content": "# Hello"})
        assert w.status_code == 200
        rd = client.get("/api/workspace/file?path=notes/test.md")
        assert rd.status_code == 200
        assert rd.json()["content"] == "# Hello"
        bad = client.get("/api/workspace/file?path=../secret.txt")
        assert bad.status_code == 400
        assert client.delete("/api/workspace/file?path=notes/test.md").status_code == 200

        # Reminder
        rem = client.post(
            "/api/reminders",
            json={"title": "查看服务器状态", "trigger_at": "2099-01-01T09:00:00+08:00", "note": "k3s"},
        )
        assert rem.status_code == 200
        rid = rem.json()["id"]
        assert client.delete(f"/api/reminders/{rid}").status_code == 200

        # Subagent task
        t = app_main.db.create_subagent_task(cid, "调研测试", "搜索最新消息")
        assert len(client.get("/api/tasks").json()) == 1
        assert client.delete(f"/api/tasks/{t['id']}").status_code == 200

        # Schedules & proactive status & notifications
        ps = client.get("/api/proactive/status")
        assert ps.status_code == 200
        assert ps.json()["base_minutes"] == 30
        scheds = client.get("/api/schedules").json()
        assert len(scheds) >= 4
        sc = client.post(
            "/api/schedules",
            json={"name": "测试喝水", "kind": "interval", "expr": "45", "prompt": "提醒喝水"},
        )
        assert sc.status_code == 200
        assert client.delete(f"/api/schedules/{sc.json()['id']}").status_code == 200
        app_main.db.add_notification("Yuki 想你啦", "记得喝点热可可～", kind="heartbeat")
        assert len(client.get("/api/notifications?unread_only=true").json()) == 1
        assert client.post("/api/notifications/read").json()["marked"] == 1

        # MCP server CRUD
        ms = client.post(
            "/api/mcp/servers",
            json={"name": "test-mcp", "url": "http://127.0.0.1:9999/mcp", "auth_header": "Bearer secret"},
        )
        assert ms.status_code == 200
        assert ms.json()["has_auth"] is True
        assert ms.json()["auth_header"] == ""
        assert len(client.get("/api/mcp/servers").json()) == 1
        assert client.delete(f"/api/mcp/servers/{ms.json()['id']}").status_code == 200

        # Delete conversation
        assert client.delete(f"/api/conversations/{cid}").status_code == 200
    finally:
        os.remove(path)


def test_senmaas_cred_status_never_leaks_secrets():
    client, path, _ws = _make_client()
    cred_dir = tempfile.mkdtemp(prefix="yuki_cred_")
    ssh_dir = tempfile.mkdtemp(prefix="yuki_ssh_")
    prev_cred = os.environ.get("SENMAAS_CRED_DIR")
    prev_ssh = os.environ.get("YUKI_SSH_DIR")
    try:
        with open(os.path.join(cred_dir, ".env"), "w", encoding="utf-8") as f:
            f.write(
                "JUMP_USER=root_demo\n"
                "JUMP_HOST=jumptransit01.baison.net\n"
                "JUMP_PORT=8022\n"
                "JUMP_PASS=SUPER_SECRET_SSH_PASS_12345\n"
                "JUMP_EXPIRES_AT=2099-01-01T12:00:00-05:00\n"
            )
        with open(os.path.join(cred_dir, ".env.db"), "w", encoding="utf-8") as f:
            f.write(
                "DB_NAME=胜券积分\n"
                "DB_USER=sqjf\n"
                "DB_AUTH_USER=auth_demo\n"
                "DB_AUTH_PASS=SUPER_SECRET_DB_PASS_67890\n"
                "DB_PROXY_HOST=10.20.51.8\n"
                "DB_PROXY_PORT=30000\n"
                "DB_EXPIRES_AT=2099-01-01T12:00:00-05:00\n"
            )
        with open(os.path.join(cred_dir, ".jump_web_pass"), "w", encoding="utf-8") as f:
            f.write("WEB_SECRET_999\n")
        with open(os.path.join(cred_dir, ".totp_secret"), "w", encoding="utf-8") as f:
            f.write("JBSWY3DPEHPK3PXP\n")
        with open(os.path.join(ssh_dir, "baison_jump_rsa"), "w", encoding="utf-8") as f:
            f.write("-----BEGIN OPENSSH PRIVATE KEY-----\nSECRET_KEY_BODY\n")

        os.environ["SENMAAS_CRED_DIR"] = cred_dir
        os.environ["YUKI_SSH_DIR"] = ssh_dir

        r = client.get("/api/senmaas/cred/status")
        assert r.status_code == 200
        body_text = r.text
        for forbidden in (
            "SUPER_SECRET_SSH_PASS_12345",
            "SUPER_SECRET_DB_PASS_67890",
            "WEB_SECRET_999",
            "JBSWY3DPEHPK3PXP",
            "SECRET_KEY_BODY",
        ):
            assert forbidden not in body_text

        data = r.json()
        assert data["vault"]["has_web_pass"] is True
        assert data["vault"]["has_totp_secret"] is True
        assert "baison_jump_rsa" in data["vault"]["ssh_keys"]
        assert data["ssh_prod"]["valid"] is True
        assert data["ssh_prod"]["host"] == "jumptransit01.baison.net"
        assert data["db"]["valid"] is True
        assert data["db"]["db_name"] == "胜券积分"
    finally:
        if prev_cred is None:
            os.environ.pop("SENMAAS_CRED_DIR", None)
        else:
            os.environ["SENMAAS_CRED_DIR"] = prev_cred
        if prev_ssh is None:
            os.environ.pop("YUKI_SSH_DIR", None)
        else:
            os.environ["YUKI_SSH_DIR"] = prev_ssh
        os.remove(path)


def test_auto_reasoning_effort_router():
    from app.reasoning import choose_reasoning_effort

    e_low, _ = choose_reasoning_effort("好的", configured="auto")
    assert e_low == "low"

    e_exec, _ = choose_reasoning_effort("帮我续期一下 SenMaaS 凭证", configured="auto")
    assert e_exec == "low"

    e_med, _ = choose_reasoning_effort("帮我排查一下这个 SQL 为什么慢查询很严重，怎么建索引优化", configured="auto")
    assert e_med == "medium"

    e_high, _ = choose_reasoning_effort("帮我深度分析一下这个微服务架构设计和分布式事务权衡方案", configured="auto")
    assert e_high == "high"

    e_fixed, _ = choose_reasoning_effort("好的", configured="high")
    assert e_fixed == "high"


def test_senmaas_archive_limit_validation_and_tool_split():
    from app.senmaas_ops import validate_archive_limit_params
    from app.tools import get_tool_definitions

    # Main brain must NOT hold direct prod ops tools; subagent MUST hold all 5
    main_names = {t["function"]["name"] for t in get_tool_definitions(include_delegate=True)}
    sub_names = {t["function"]["name"] for t in get_tool_definitions(include_delegate=False)}
    expected_ops = {
        "senmaas_prod_status",
        "senmaas_archive_status",
        "senmaas_archive_config",
        "senmaas_prod_logs",
        "senmaas_archive_set_limit",
        "senmaas_ssh_exec",
        "host_shell_exec",
        "mcp_manage_server",
    }
    assert expected_ops.isdisjoint(main_names)
    assert expected_ops.issubset(sub_names)

    # Validation guardrails
    d_ok, err = validate_archive_limit_params(mode="plan", rate_limit_mbps=0, min_interval_ms=0)
    assert err is None and d_ok == {
        "SENMAAS_REQUEST_LOG_ARCHIVE_RATE_LIMIT_MBPS": "0",
        "SENMAAS_REQUEST_LOG_ARCHIVE_MIN_INTERVAL_MS": "0",
    }
    _, err_no_confirm = validate_archive_limit_params(mode="apply", rate_limit_mbps=20, confirm_apply=False)
    assert err_no_confirm is not None
    _, err_oob = validate_archive_limit_params(mode="plan", rate_limit_mbps=9999)
    assert err_oob is not None
    d_apply, err_apply = validate_archive_limit_params(mode="apply", rate_limit_mbps=50, confirm_apply=True)
    assert err_apply is None and d_apply["SENMAAS_REQUEST_LOG_ARCHIVE_RATE_LIMIT_MBPS"] == "50"


def test_persistent_subagent_sessions_and_orchestration():
    from app.subagents import cancel_subagent_task, get_subagent_status_snapshot, resolve_session_target
    from app.tools import get_tool_definitions

    client, path, _ws = _make_client()
    try:
        # Main brain must have all orchestration tools including create_bot
        main_names = {t["function"]["name"] for t in get_tool_definitions(include_delegate=True)}
        assert {"create_bot", "delegate_task", "subagent_status", "send_subagent_message", "cancel_subagent_task"}.issubset(main_names)

        # Pinned master bot "Yuki" exists and cannot be deleted
        convs = client.get("/api/conversations").json()
        assert len(convs) >= 1
        assert convs[0]["id"] == "yuki-master"
        assert convs[0]["kind"] == "master"
        assert convs[0]["title"] == "Yuki"
        assert client.delete("/api/conversations/yuki-master").status_code == 404

        # Create a named human-like worker bot via API
        wb = client.post(
            "/api/conversations",
            json={
                "title": "林澈",
                "kind": "worker",
                "avatar": "🛠️",
                "role_desc": "SenMaaS 生产运维工程师",
                "project_id": "senmaas",
                "session_id": "senmaas-ops",
            },
        )
        assert wb.status_code == 200
        wbd = wb.json()
        assert wbd["title"] == "林澈"
        assert wbd["role_desc"] == "SenMaaS 生产运维工程师"
        assert wbd["kind"] == "worker"

        # Create/reuse session by session_id + project_id
        sid1, pid1, _ = resolve_session_target(app_main.db, session_id="senmaas-ops", project_id="senmaas", title="巡检")
        assert sid1 == "senmaas-ops"
        assert pid1 == "senmaas"
        t1 = app_main.db.create_subagent_task("conv1", "巡检", "查归档", session_id=sid1, project_id=pid1)
        app_main.db.update_subagent_session(
            sid1,
            context_summary="已检查归档：rate_limit=5",
            history=[{"role": "user", "content": "查归档"}, {"role": "assistant", "content": "rate_limit=5"}],
            last_task_id=t1["id"],
            inc_turn=True,
        )

        # Resume by resume_task_id -> resolves to exact same session_id & project_id
        sid2, pid2, s2 = resolve_session_target(app_main.db, resume_task_id=t1["id"], title="续跟")
        assert sid2 == "senmaas-ops"
        assert pid2 == "senmaas"
        assert "rate_limit=5" in s2["context_summary"]
        assert s2["turn_count"] == 1

        # Cancel running task marks cancelled cleanly
        cres = cancel_subagent_task(app_main.db, task_id=t1["id"])
        assert cres["ok"] is True
        assert app_main.db.get_subagent_task(t1["id"])["status"] == "cancelled"

        # REST endpoint /api/subagent/sessions
        r = client.get("/api/subagent/sessions?project_id=senmaas")
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert len(body["sessions"]) == 1
        assert body["sessions"][0]["session_id"] == "senmaas-ops"

        snap = get_subagent_status_snapshot(app_main.db, session_id="senmaas-ops")
        assert snap["ok"] is True
        assert snap["session"]["history_messages"] == 2
    finally:
        os.remove(path)


def test_file_upload_and_download():
    client, path, _ws = _make_client()
    try:
        md_bytes = "# 魁北克城行程\n- 12月27日出发\n".encode("utf-8")
        r = client.post(
            "/api/uploads",
            files={"file": ("trip_plan.md", md_bytes, "text/markdown")},
        )
        assert r.status_code == 200
        info = r.json()
        assert info["filename"] == "trip_plan.md"
        assert info["path"].startswith("uploads/")
        assert info["is_text"] is True
        assert "魁北克城行程" in info["text_preview"]
        assert info["size"] == len(md_bytes)
        assert len(info["sha256"]) == 64

        dl = client.get(info["url"])
        assert dl.status_code == 200
        assert dl.content == md_bytes
    finally:
        os.remove(path)


def test_swarm2_blackboard_traces_and_dag():
    from app.tools import format_tool_trace_line

    client, path, _ws = _make_client()
    try:
        # 1. Antigravity concrete trace formatting
        assert format_tool_trace_line("host_shell_exec", '{"command": "ls -la /app/workspace"}') == "Ran  ls -la /app/workspace"
        assert format_tool_trace_line("web_search", '{"query": "Quebec winter carnival"}') == "Searched  Quebec winter carnival"
        assert format_tool_trace_line("message_peer", '{"target_bot": "Kira", "message": "查下天气"}').startswith("Messaged @Kira")

        # 2. Project Shared Blackboard
        bb1 = app_main.db.update_blackboard("senmaas", "- SMTP: 250 OK", updated_by="Haru")
        assert "SMTP: 250 OK" in bb1["content"]
        bb2 = app_main.db.update_blackboard("senmaas", "- Backup: verified", updated_by="Yuki", mode="append")
        assert "SMTP: 250 OK" in bb2["content"] and "Backup: verified" in bb2["content"]
        r = client.get("/api/blackboards/senmaas")
        assert r.status_code == 200
        assert "Backup: verified" in r.json()["content"]

        # 3. Task live steps + DAG queued status
        t1 = app_main.db.create_subagent_task(
            "conv1", "查日志", "查日志目标", session_id="haru", project_id="senmaas",
            acceptance_criteria="必须有真实日志",
        )
        t1_upd = app_main.db.update_subagent_task(
            t1["id"], steps=["Ran  tail -n 20 /var/log/mail.log", "Verified ✓ 通过主脑验收"], rework_count=1
        )
        assert len(t1_upd["steps"]) == 2
        assert t1_upd["rework_count"] == 1
        t2 = app_main.db.create_subagent_task(
            "conv1", "汇总发信", "汇总上游结果", session_id="kira", project_id="senmaas",
            depends_on=[t1["id"]], status="queued", progress_text="等待前置任务完成（0/1）…",
        )
        assert t2["status"] == "queued"
        assert t2["depends_on"] == [t1["id"]]
        assert len(app_main.db.list_queued_tasks()) == 1

        # 4. Codex status & engine_mode switch
        cs = client.get("/api/codex/status")
        assert cs.status_code == 200
        assert cs.json()["engine_mode"] in ("codex", "api")
        sw = client.put("/api/admin/settings", json={"engine_mode": "api"})
        assert sw.status_code == 200
        assert sw.json()["engine_mode"] == "api"
        sw2 = client.put("/api/admin/settings", json={"engine_mode": "codex"})
        assert sw2.status_code == 200
        assert sw2.json()["engine_mode"] == "codex"
    finally:
        os.remove(path)
