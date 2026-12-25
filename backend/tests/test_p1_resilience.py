import asyncio
import json
import os
import shutil
import tempfile

from app import pc_bridge
from app.db import Database
from app.monitor_guard import AlertStateTracker, evaluate_analysis_quality
from app.workspace import WorkspaceManager, build_report_path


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


# ---------------------------------------------------------------------------
# T08: P1-A Remote Long Task, Timeout Unknown, Duplicate Guard, Late Receipt,
#      Device Ownership, Cancel Protocol, and Connection-Scoped Disconnect
# ---------------------------------------------------------------------------


def test_t08_pc_bridge_timeout_duplicate_guard_and_late_receipt():
    db_path = _new_temp_db_path()
    try:
        test_db = Database(db_path=db_path)

        async def _run() -> None:
            pc_bridge.reset_pc_bridge_state()

            stream = pc_bridge.pc_command_stream(
                hostname="WORKSTATION-SYNTH-01",
                username="synth_user",
                os_name="windows",
                device_id="dev-synth-01",
                supports_cancel=True,
                conn_id="conn-synth-01",
                database=test_db,
            )
            connected_evt = await anext(stream)
            assert "event: connected" in connected_evt
            status = pc_bridge.get_pc_status()
            assert status["online"] is True
            assert status["device_id"] == "dev-synth-01"
            assert status["supports_cancel"] is True
            assert status["legacy_client"] is False

            # 1. Dispatch a long job that times out -> status must be unknown / timed_out_unknown
            res_timeout = await pc_bridge.dispatch_pc_action(
                "exec",
                {"command": "synthetic_long_task"},
                timeout=0.05,
                task_id="task-t08-alpha",
                job_id="job-t08-001",
                database=test_db,
            )
            assert res_timeout["ok"] is False
            assert res_timeout["status"] == "unknown"
            assert res_timeout["job_status"] == "timed_out_unknown"
            assert res_timeout["job_id"] == "job-t08-001"
            assert res_timeout["device_id"] == "dev-synth-01"
            assert res_timeout["reconcile_required"] is True

            # Verify exactly one job event was enqueued onto the desktop SSE stream
            job_evt = await anext(stream)
            assert "event: job" in job_evt
            assert "job-t08-001" in job_evt

            db_job = test_db.get_pc_job("job-t08-001")
            assert db_job is not None
            assert db_job["status"] == "timed_out_unknown"

            # 2. Re-dispatching the same task_id MUST be blocked (zero duplicate remote process)
            dup_res = await pc_bridge.dispatch_pc_action(
                "exec",
                {"command": "synthetic_long_task"},
                timeout=0.05,
                task_id="task-t08-alpha",
                database=test_db,
            )
            assert dup_res["ok"] is False
            assert dup_res["status"] == "duplicate_blocked"
            assert dup_res["duplicate_blocked"] is True
            assert dup_res["reconcile_required"] is True
            assert dup_res["existing_job_id"] == "job-t08-001"
            # Desktop queue must still be empty (no duplicate launch!)
            assert pc_bridge._ACTIVE_PC is not None
            assert pc_bridge._ACTIVE_PC.queue.empty()

            # 3. Wrong device_id / missing device_id / wrong task_id MUST be strictly rejected
            assert (
                pc_bridge.submit_pc_job_result(
                    "job-t08-001",
                    {"ok": True, "stdout": "spoofed"},
                    device_id="dev-spoof-99",
                    database=test_db,
                )
                is False
            )
            assert (
                pc_bridge.submit_pc_job_result(
                    "job-t08-001",
                    {"ok": True, "stdout": "missing-device"},
                    database=test_db,
                )
                is False
            )
            assert (
                pc_bridge.submit_pc_job_result(
                    "job-t08-001",
                    {"ok": True, "stdout": "wrong-task", "task_id": "task-other"},
                    device_id="dev-synth-01",
                    database=test_db,
                )
                is False
            )
            assert test_db.get_pc_job("job-t08-001")["status"] == "timed_out_unknown"

            # 4. Legal late receipt with matching (job_id, device_id) reconciles safely
            accepted = pc_bridge.submit_pc_job_result(
                "job-t08-001",
                {"ok": True, "stdout": "synthetic_output_ok"},
                device_id="dev-synth-01",
                database=test_db,
            )
            assert accepted is True

            reconciled = pc_bridge.reconcile_pc_job("job-t08-001", database=test_db)
            assert reconciled["found"] is True
            assert reconciled["status"] == "completed"
            assert reconciled["reconciled"] is True
            assert reconciled["reconcile_required"] is False
            assert reconciled["result"]["stdout"] == "synthetic_output_ok"
            assert reconciled["result"]["reconciled_late"] is True

            # 5. Stale/duplicate receipt after terminal completion MUST be rejected
            assert (
                pc_bridge.submit_pc_job_result(
                    "job-t08-001",
                    {"ok": True, "stdout": "stale_overwrite"},
                    device_id="dev-synth-01",
                    database=test_db,
                )
                is False
            )
            assert (
                pc_bridge.reconcile_pc_job("job-t08-001", database=test_db)["result"]["stdout"]
                == "synthetic_output_ok"
            )

            await stream.aclose()
            pc_bridge.reset_pc_bridge_state()

        asyncio.run(_run())
    finally:
        _cleanup_db_files(db_path)


def test_t08_expired_receipt_cancel_protocol_legacy_compat_and_disconnect_isolation():
    db_path = _new_temp_db_path()
    try:
        test_db = Database(db_path=db_path)

        async def _run() -> None:
            pc_bridge.reset_pc_bridge_state()

            # A. Legacy desktop client (no device_id, no cancel support) -> legacy_client=True
            legacy_stream = pc_bridge.pc_command_stream(
                hostname="LEGACY-PC",
                username="legacy_u",
                os_name="windows",
                conn_id="conn-legacy-1",
                database=test_db,
            )
            await anext(legacy_stream)
            assert pc_bridge.get_pc_status()["legacy_client"] is True

            legacy_task = asyncio.create_task(
                pc_bridge.dispatch_pc_action(
                    "exec",
                    {"command": "echo legacy"},
                    timeout=5.0,
                    task_id="task-legacy-1",
                    job_id="job-legacy-1",
                    database=test_db,
                )
            )
            await asyncio.sleep(0.02)
            # Cancel on legacy client MUST explicitly report cancel_unconfirmed
            c_leg = pc_bridge.cancel_pc_job("job-legacy-1", database=test_db)
            assert c_leg["ok"] is False
            assert c_leg["status"] == "cancel_unconfirmed"
            assert c_leg["legacy_client"] is True
            # Legacy callback without device_id still works if job wasn't confirmed cancelled
            assert (
                pc_bridge.submit_pc_job_result(
                    "job-legacy-1",
                    {"ok": True, "stdout": "legacy_done"},
                    database=test_db,
                )
                is True
            )
            leg_res = await legacy_task
            assert leg_res["ok"] is True
            assert leg_res["stdout"] == "legacy_done"
            await legacy_stream.aclose()

            # B. Modern client: expired receipt rejected & cancel_requested -> cancelled rejects late receipt
            modern_stream = pc_bridge.pc_command_stream(
                hostname="MODERN-PC",
                username="modern_u",
                os_name="windows",
                device_id="dev-modern-01",
                supports_cancel=True,
                conn_id="conn-modern-1",
                database=test_db,
            )
            await anext(modern_stream)

            # Expired late receipt
            exp_res = await pc_bridge.dispatch_pc_action(
                "exec",
                {"command": "slow_expiring"},
                timeout=0.03,
                late_receipt_ttl=0.02,
                task_id="task-exp-1",
                job_id="job-exp-1",
                database=test_db,
            )
            assert exp_res["status"] == "unknown"
            await anext(modern_stream)  # drain job event
            await asyncio.sleep(0.04)  # exceed late_receipt_ttl
            assert (
                pc_bridge.submit_pc_job_result(
                    "job-exp-1",
                    {"ok": True, "stdout": "too_late"},
                    device_id="dev-modern-01",
                    database=test_db,
                )
                is False
            )
            assert test_db.get_pc_job("job-exp-1")["status"] == "expired"

            # Cancel protocol: cancel_requested -> remote confirms cancelled -> subsequent receipt rejected
            cancel_task = asyncio.create_task(
                pc_bridge.dispatch_pc_action(
                    "exec",
                    {"command": "cancellable_job"},
                    timeout=5.0,
                    task_id="task-cancel-1",
                    job_id="job-cancel-1",
                    database=test_db,
                )
            )
            await asyncio.sleep(0.02)
            _job_evt = await anext(modern_stream)
            c_req = pc_bridge.cancel_pc_job("job-cancel-1", reason="user_stop", database=test_db)
            assert c_req["ok"] is True
            assert c_req["status"] == "cancel_requested"
            assert c_req["confirmed"] is False

            cancel_evt = await anext(modern_stream)
            assert "event: cancel" in cancel_evt
            assert "job-cancel-1" in cancel_evt

            assert (
                pc_bridge.submit_pc_job_result(
                    "job-cancel-1",
                    {"ok": False, "cancelled": True, "status": "cancelled"},
                    device_id="dev-modern-01",
                    database=test_db,
                )
                is True
            )
            cancel_res = await cancel_task
            assert cancel_res["cancelled"] is True
            assert test_db.get_pc_job("job-cancel-1")["status"] == "cancelled"

            # Late receipt arriving after confirmed cancel MUST be rejected
            assert (
                pc_bridge.submit_pc_job_result(
                    "job-cancel-1",
                    {"ok": True, "stdout": "ghost_after_cancel"},
                    device_id="dev-modern-01",
                    database=test_db,
                )
                is False
            )
            assert test_db.get_pc_job("job-cancel-1")["status"] == "cancelled"

            # C. Old connection disconnect MUST NOT kill pending jobs on a newer connection
            old_job_task = asyncio.create_task(
                pc_bridge.dispatch_pc_action(
                    "exec",
                    {"command": "old_conn_job"},
                    timeout=5.0,
                    task_id="task-old-conn",
                    job_id="job-old-conn",
                    database=test_db,
                )
            )
            await asyncio.sleep(0.02)

            # Duplicate launch for an actively running task_id MUST also be blocked
            dup_running = await pc_bridge.dispatch_pc_action(
                "exec",
                {"command": "old_conn_job_retry"},
                timeout=5.0,
                task_id="task-old-conn",
                database=test_db,
            )
            assert dup_running["ok"] is False
            assert dup_running["status"] == "duplicate_blocked"
            assert dup_running["existing_status"] == "running"
            assert dup_running["existing_job_id"] == "job-old-conn"

            # New connection attaches while old connection is still open
            new_stream = pc_bridge.pc_command_stream(
                hostname="MODERN-PC-2",
                username="modern_u",
                os_name="windows",
                device_id="dev-modern-02",
                supports_cancel=True,
                conn_id="conn-modern-2",
                database=test_db,
            )
            await anext(new_stream)

            new_job_task = asyncio.create_task(
                pc_bridge.dispatch_pc_action(
                    "exec",
                    {"command": "new_conn_job"},
                    timeout=5.0,
                    task_id="task-new-conn",
                    job_id="job-new-conn",
                    database=test_db,
                )
            )
            await asyncio.sleep(0.02)

            # Disconnect ONLY the old stream!
            await modern_stream.aclose()

            old_res = await old_job_task
            assert old_res["ok"] is False
            assert old_res["status"] == "disconnected"
            assert test_db.get_pc_job("job-old-conn")["status"] == "disconnected"

            # New connection's job MUST still be running and untouched!
            assert not new_job_task.done()
            assert test_db.get_pc_job("job-new-conn")["status"] == "running"

            # Complete new connection's job cleanly
            assert (
                pc_bridge.submit_pc_job_result(
                    "job-new-conn",
                    {"ok": True, "stdout": "new_conn_survived"},
                    device_id="dev-modern-02",
                    database=test_db,
                )
                is True
            )
            new_res = await new_job_task
            assert new_res["ok"] is True
            assert new_res["stdout"] == "new_conn_survived"
            assert test_db.get_pc_job("job-new-conn")["status"] == "completed"

            await new_stream.aclose()
            pc_bridge.reset_pc_bridge_state()

        asyncio.run(_run())
    finally:
        _cleanup_db_files(db_path)


# ---------------------------------------------------------------------------
# T10: P1-C Versioned Non-Overwriting Reports & Monotonic observed_at Facts
# ---------------------------------------------------------------------------


def test_t10_versioned_reports_no_overwrite_and_monotonic_facts():
    db_path = _new_temp_db_path()
    ws_dir = tempfile.mkdtemp(prefix="yuki_t10_ws_")
    try:
        ws = WorkspaceManager(root_path=ws_dir)
        test_db = Database(db_path=db_path)

        # 1. Path builder produces deterministic date+slug+task_id[:8] and unique fallback when task_id empty
        p1 = build_report_path("每日巡检汇总", task_id="task1111aaaa", date_str="2026-08-10")
        p2 = build_report_path("每日巡检汇总", task_id="task2222bbbb", date_str="2026-08-10")
        assert p1 == "reports/2026-08-10-每日巡检汇总-task1111.md"
        assert p2 == "reports/2026-08-10-每日巡检汇总-task2222.md"
        assert p1 != p2

        p_auto_1 = build_report_path("每日巡检汇总", task_id="", date_str="2026-08-10")
        p_auto_2 = build_report_path("每日巡检汇总", task_id="", date_str="2026-08-10")
        assert p_auto_1 != p_auto_2
        assert p_auto_1.startswith("reports/2026-08-10-每日巡检汇总-")

        # 2. Same-day, same-title reports NEVER overwrite each other (different task_ids & even repeated task_id)
        r1 = ws.save_versioned_report(
            "系统巡检日报",
            "# 版本 1\n内容 A",
            task_id="taskaaaa0001",
            date_str="2026-08-10",
            visibility="team",
            metadata={"run": 1},
        )
        r2 = ws.save_versioned_report(
            "系统巡检日报",
            "# 版本 2\n内容 B",
            task_id="taskbbbb0002",
            date_str="2026-08-10",
            visibility="team",
            metadata={"run": 2},
        )
        r3_same_tid = ws.save_versioned_report(
            "系统巡检日报",
            "# 版本 3 (私密补充)\n内容 C",
            task_id="taskbbbb0002",
            date_str="2026-08-10",
            visibility="private",
            metadata={"run": 3},
        )

        # All 3 paths are distinct and all 3 files preserve exact content on disk
        assert len({r1["path"], r2["path"], r3_same_tid["path"]}) == 3
        assert ws.read_file(r1["path"])["content"] == "# 版本 1\n内容 A"
        assert ws.read_file(r2["path"])["content"] == "# 版本 2\n内容 B"
        assert ws.read_file(r3_same_tid["path"])["content"] == "# 版本 3 (私密补充)\n内容 C"

        # Full listing returns newest first with is_latest marker
        all_versions = ws.list_reports_by_title("系统巡检日报")
        assert [v["version"] for v in all_versions] == [3, 2, 1]
        assert all_versions[0]["path"] == r3_same_tid["path"]
        assert all_versions[0]["is_latest"] is True
        assert all_versions[1]["is_latest"] is False
        assert all_versions[2]["is_latest"] is False

        # Visibility enforcement: team scope sees v2 as latest and NEVER sees private v3
        team_versions = ws.list_reports_by_title(
            "系统巡检日报", allowed_visibilities=["team"]
        )
        assert [v["version"] for v in team_versions] == [2, 1]
        assert team_versions[0]["path"] == r2["path"]
        assert team_versions[0]["is_latest"] is True
        assert all(v["visibility"] == "team" for v in team_versions)

        # Empty allowed_visibilities fails closed
        assert ws.list_reports_by_title("系统巡检日报", allowed_visibilities=[]) == []

        # 3. Monotonic observed_at guard on memories & project blackboard
        m_latest = test_db.add_memory(
            "已确认状态：服务已切至主线路",
            memory_key="routing.primary_state",
            scope="project:synth-ops",
            observed_at="2026-08-10T15:00:00+00:00",
        )
        assert m_latest["version"] == 1

        # Late-arriving older observation MUST NOT overwrite newer confirmed memory
        m_late_old = test_db.add_memory(
            "滞后旧状态：服务仍在备用线路",
            memory_key="routing.primary_state",
            scope="project:synth-ops",
            observed_at="2026-08-10T11:30:00+00:00",
        )
        assert m_late_old["id"] == m_latest["id"]
        assert m_late_old["content"] == "已确认状态：服务已切至主线路"
        assert m_late_old["version"] == 1

        # Blackboard monotonic observed_at + optimistic version guard
        bb_new = test_db.update_blackboard(
            "synth-ops",
            "状态：节点全部健康 (15:00)",
            updated_by="worker-a",
            mode="replace",
            observed_at="2026-08-10T15:00:00+00:00",
        )
        assert bb_new["applied"] is True
        assert bb_new["version"] == 1

        bb_stale_ts = test_db.update_blackboard(
            "synth-ops",
            "过期事件：节点告警 (12:00)",
            updated_by="worker-b",
            mode="replace",
            expected_version=1,
            observed_at="2026-08-10T12:00:00+00:00",
        )
        assert bb_stale_ts["applied"] is False
        assert bb_stale_ts["stale"] is True
        assert test_db.get_blackboard("synth-ops")["content"] == "状态：节点全部健康 (15:00)"
        assert test_db.get_blackboard("synth-ops")["version"] == 1
    finally:
        _cleanup_db_files(db_path)
        shutil.rmtree(ws_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# T11: P1-D Alert Health Separation (Collection vs Per-Object Business Health)
# ---------------------------------------------------------------------------


def test_t11_alert_state_tracker_no_swallow_no_fake_recovery_single_true_recovery():
    tracker = AlertStateTracker(recovery_window=2)

    # Tick 1: Two synthetic accounts alert simultaneously under the same rule + one missing object_id
    t1 = tracker.ingest_batch(
        [
            {
                "env": "prod-synth",
                "rule": "quota_saturation",
                "object_id": "acct-synth-01",
                "is_alert": True,
                "message": "usage 96%",
            },
            {
                "env": "prod-synth",
                "rule": "quota_saturation",
                "object_id": "acct-synth-02",
                "is_alert": True,
                "message": "usage 93%",
            },
            {
                "env": "prod-synth",
                "rule": "quota_saturation",
                "object_id": "",
                "is_alert": True,
                "message": "missing id sample",
            },
        ],
        collection_ok=True,
        observed_at="2026-08-10T10:00:00+00:00",
    )
    opened = [n for n in t1["notifications"] if n["kind"] == "alert_opened"]
    assert len(opened) == 3
    assert {n["object_id"] for n in opened} == {
        "acct-synth-01",
        "acct-synth-02",
        "unidentified",
    }

    inc_01 = tracker.get_object_state("prod-synth", "quota_saturation", "acct-synth-01")["incident_id"]
    inc_02 = tracker.get_object_state("prod-synth", "quota_saturation", "acct-synth-02")["incident_id"]
    assert inc_01 != inc_02

    # Tick 2 & 3: Collection outage (short interruption) -> MUST NOT send fake recovery!
    outage_1 = tracker.ingest_batch(
        [],
        collection_ok=False,
        collection_error="metrics_endpoint_timeout",
        observed_at="2026-08-10T10:01:00+00:00",
    )
    assert outage_1["collection_health"] == "interrupted"
    assert not any(n["kind"] == "business_recovered" for n in outage_1["notifications"])
    assert any(n["kind"] == "collection_interrupted" for n in outage_1["notifications"])

    outage_2 = tracker.ingest_batch(
        [],
        collection_ok=False,
        collection_error="metrics_endpoint_timeout",
        observed_at="2026-08-10T10:02:00+00:00",
    )
    assert outage_2["notifications"] == []  # no duplicate outage spam, zero fake recovery

    # Last valid business states preserved & flagged collection_interrupted
    for oid in ("acct-synth-01", "acct-synth-02", "unidentified"):
        st = tracker.get_object_state("prod-synth", "quota_saturation", oid)
        assert st is not None
        assert st["status"] == "alerting"
        assert st["last_valid_status"] == "alerting"
        assert st["collection_interrupted"] is True

    # Tick 4: Collection recovers while both accounts are STILL alerting -> merge counts, NO new incidents
    resume = tracker.ingest_batch(
        [
            {
                "env": "prod-synth",
                "rule": "quota_saturation",
                "object_id": "acct-synth-01",
                "is_alert": True,
                "message": "still 95%",
            },
            {
                "env": "prod-synth",
                "rule": "quota_saturation",
                "object_id": "acct-synth-02",
                "is_alert": True,
                "message": "still 91%",
            },
        ],
        collection_ok=True,
        observed_at="2026-08-10T10:03:00+00:00",
    )
    assert resume["collection_health"] == "ok"
    assert not any(n["kind"] == "alert_opened" for n in resume["notifications"])
    assert not any(n["kind"] == "business_recovered" for n in resume["notifications"])
    assert any(n["kind"] == "collection_recovered" for n in resume["notifications"])

    st1_after = tracker.get_object_state("prod-synth", "quota_saturation", "acct-synth-01")
    st2_after = tracker.get_object_state("prod-synth", "quota_saturation", "acct-synth-02")
    assert st1_after["incident_id"] == inc_01
    assert st1_after["observation_count"] == 2
    assert st1_after["collection_interrupted"] is False
    assert st2_after["incident_id"] == inc_02
    assert st2_after["observation_count"] == 2

    # Tick 5: First fresh healthy tick (window=2 not yet met) -> still alerting, 0 recovery notices
    healthy_1 = tracker.ingest_batch(
        [
            {"env": "prod-synth", "rule": "quota_saturation", "object_id": "acct-synth-01", "is_alert": False},
            {"env": "prod-synth", "rule": "quota_saturation", "object_id": "acct-synth-02", "is_alert": False},
        ],
        collection_ok=True,
        observed_at="2026-08-10T10:04:00+00:00",
    )
    assert not any(n["kind"] == "business_recovered" for n in healthy_1["notifications"])
    assert tracker.get_object_state("prod-synth", "quota_saturation", "acct-synth-01")["status"] == "alerting"

    # Tick 5b: Brief collection dip before recovery window completes MUST reset healthy streak & emit no fake recovery
    dip = tracker.ingest_batch(
        [],
        collection_ok=False,
        collection_error="transient_scrape_error",
        observed_at="2026-08-10T10:04:30+00:00",
    )
    assert not any(n["kind"] == "business_recovered" for n in dip["notifications"])
    assert tracker.get_object_state("prod-synth", "quota_saturation", "acct-synth-01")["healthy_streak"] == 0

    # Need a fresh consecutive 2-tick healthy window after collection recovers
    healthy_after_dip_1 = tracker.ingest_batch(
        [
            {"env": "prod-synth", "rule": "quota_saturation", "object_id": "acct-synth-01", "is_alert": False},
            {"env": "prod-synth", "rule": "quota_saturation", "object_id": "acct-synth-02", "is_alert": False},
        ],
        collection_ok=True,
        observed_at="2026-08-10T10:05:00+00:00",
    )
    assert not any(n["kind"] == "business_recovered" for n in healthy_after_dip_1["notifications"])

    # Tick 6: Second consecutive fresh healthy tick -> emits EXACTLY 1 recovery per account
    healthy_2 = tracker.ingest_batch(
        [
            {"env": "prod-synth", "rule": "quota_saturation", "object_id": "acct-synth-01", "is_alert": False},
            {"env": "prod-synth", "rule": "quota_saturation", "object_id": "acct-synth-02", "is_alert": False},
        ],
        collection_ok=True,
        observed_at="2026-08-10T10:06:00+00:00",
    )
    recovers = [n for n in healthy_2["notifications"] if n["kind"] == "business_recovered"]
    assert len(recovers) == 2
    assert {n["object_id"] for n in recovers} == {"acct-synth-01", "acct-synth-02"}
    assert tracker.get_object_state("prod-synth", "quota_saturation", "acct-synth-01")["status"] == "ok"
    assert tracker.get_object_state("prod-synth", "quota_saturation", "acct-synth-02")["status"] == "ok"

    # Tick 7: Subsequent healthy tick MUST NOT emit duplicate recovery notifications
    healthy_3 = tracker.ingest_batch(
        [
            {"env": "prod-synth", "rule": "quota_saturation", "object_id": "acct-synth-01", "is_alert": False},
            {"env": "prod-synth", "rule": "quota_saturation", "object_id": "acct-synth-02", "is_alert": False},
        ],
        collection_ok=True,
        observed_at="2026-08-10T10:06:00+00:00",
    )
    assert healthy_3["notifications"] == []


# ---------------------------------------------------------------------------
# T12: P2 Small-Sample Analysis Quality Guard
# ---------------------------------------------------------------------------


def test_t12_analysis_quality_denominators_insufficient_and_counter_evidence():
    synthetic_records = [
        # 1. Empty input (acct-alpha, sess-1)
        {
            "request_id": "r-01",
            "session_id": "sess-1",
            "account_id": "acct-alpha",
            "input_text": "   ",
        },
        # 2. Two-word short English input (acct-alpha, sess-1)
        {
            "request_id": "r-02",
            "session_id": "sess-1",
            "account_id": "acct-alpha",
            "input_text": "hello world",
        },
        # 3. Ultra-short CJK <= 2 chars (acct-alpha, sess-2)
        {
            "request_id": "r-03",
            "session_id": "sess-2",
            "account_id": "acct-alpha",
            "input_text": "测试",
        },
        # 4. Suspected sample WITH business campaign counter-evidence (acct-alpha, sess-2)
        {
            "request_id": "r-04",
            "session_id": "sess-2",
            "account_id": "acct-alpha",
            "input_text": "请帮我起草官方营销推广活动的游戏联名海报文案",
            "campaign_tag": "seasonal_promo_event",
        },
        # 5. Standalone entertainment sample WITHOUT business counter-evidence (acct-alpha, sess-3)
        {
            "request_id": "r-05",
            "session_id": "sess-3",
            "account_id": "acct-alpha",
            "input_text": "帮我推荐几部周末在家追剧的热门悬疑电影清单",
        },
        # 6. Normal work sample (acct-beta, sess-4)
        {
            "request_id": "r-06",
            "session_id": "sess-4",
            "account_id": "acct-beta",
            "input_text": "请总结本周数据库索引优化压测报告的关键指标",
        },
        # 7. Duplicate input text under another session (acct-beta, sess-5)
        {
            "request_id": "r-07",
            "session_id": "sess-5",
            "account_id": "acct-beta",
            "input_text": "请总结本周数据库索引优化压测报告的关键指标",
        },
    ]

    report = evaluate_analysis_quality(synthetic_records)

    # 1. Denominators are strictly separated: 7 requests, 5 sessions, 2 accounts, 5 unique non-empty inputs
    denoms = report["denominators"]
    assert denoms["request_count"] == 7
    assert denoms["session_count"] == 5
    assert denoms["account_count"] == 2
    assert denoms["unique_input_count"] == 5

    # Per-account summary distinguishes multi-session single-account usage
    assert report["per_account_summary"]["acct-alpha"]["request_count"] == 5
    assert report["per_account_summary"]["acct-alpha"]["session_count"] == 3
    assert report["per_account_summary"]["acct-beta"]["request_count"] == 2
    assert report["per_account_summary"]["acct-beta"]["session_count"] == 2

    # 2. Empty & <=2-word inputs isolated as insufficient_evidence (not forced into normal/risk)
    insuff = report["insufficient_evidence"]
    assert insuff["count"] == 3
    assert insuff["empty_count"] == 1
    assert insuff["short_input_count"] == 2
    assert {i["request_id"] for i in insuff["items"]} == {"r-01", "r-02", "r-03"}

    # 3. Suspected samples: business campaign sample includes counter_evidence; standalone sample flagged for review
    suspected_by_id = {s["request_id"]: s for s in report["suspected_samples"]}
    assert set(suspected_by_id.keys()) == {"r-04", "r-05"}

    s_campaign = suspected_by_id["r-04"]
    assert s_campaign["has_counter_evidence"] is True
    assert s_campaign["classification"] == "needs_manual_review"
    assert "seasonal_promo_event" in s_campaign["counter_evidence"]
    assert s_campaign["counter_evidence"] != ""

    s_ent = suspected_by_id["r-05"]
    assert s_ent["has_counter_evidence"] is False
    assert s_ent["classification"] == "suspected_non_work_review"

    # 4. Normal work count
    assert report["classified_normal_count"] == 2

    # 5. Strictly NO direct personal-violation verdict label anywhere in output
    serialized = json.dumps(report, ensure_ascii=False).lower()
    assert "个人违规" not in serialized
    assert "personal_violation" not in serialized
    assert report["quality_checks"]["forbids_direct_violation_verdict"] is True
    assert report["quality_checks"]["counter_evidence_documented"] is True
