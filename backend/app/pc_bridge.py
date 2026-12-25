"""Reverse PC Companion Bridge for Yuki Desktop (Zero-SSH OpenClaw Node pattern).

Yuki Desktop connects to `GET /api/pc/stream` (SSE) and posts execution results
to `POST /api/pc/result/{job_id}`. When Master Yuki or any subagent (Codex MCP
or API mode) invokes `pc_exec` / `pc_read_file` / `pc_write_file` / `pc_list_dir`
/ `pc_screenshot` / `pc_open`, the request is dispatched live to the user's
running Windows PC with zero SSH setup and zero open ports on the PC.

P1-A Hardening:
- Durable `pc_jobs` persistence for every dispatched remote action.
- Duplicate-launch guard per `task_id` while a prior job is still running or
  `timed_out_unknown`.
- Timeout transitions to `timed_out_unknown` (`status="unknown"`,
  `reconcile_required=True`) instead of silent discard.
- Strict `(job_id, device_id)` ownership, terminal-state, and expiry checks on
  `submit_pc_job_result` with safe late-receipt reconciliation.
- Explicit cancel protocol distinguishing `cancel_requested`, `cancelled`, and
  `cancel_unconfirmed` (with backwards-compatible `legacy_client=True` fallback).
- Connection-scoped cleanup on SSE disconnect so closing an old stream never
  kills in-flight jobs on a newer connection.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from app.db import Database
from app.db import db as default_db
from app.workspace import workspace

db: Database = default_db

DEFAULT_LATE_RECEIPT_TTL_SECONDS: float = 3600.0

ACTIVE_BLOCKING_STATUSES = (
    "pending",
    "queued",
    "running",
    "timed_out_unknown",
    "cancel_requested",
    "cancel_unconfirmed",
)

TERMINAL_JOB_STATUSES = frozenset(
    {"done", "completed", "failed", "cancelled", "expired"}
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: datetime | None = None) -> str:
    return (dt or _utc_now()).isoformat()


def _parse_iso(raw: str | None) -> datetime | None:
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


def _parse_json_dict(raw: str | dict[str, Any] | None) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except Exception:
        return {"raw": str(raw)}


@dataclass
class PcConnection:
    conn_id: str
    hostname: str
    username: str
    os_name: str
    device_id: str = ""
    supports_cancel: bool = False
    legacy_client: bool = True
    connected_at: float = field(default_factory=time.time)
    queue: asyncio.Queue[dict[str, Any]] = field(
        default_factory=lambda: asyncio.Queue(maxsize=64)
    )


@dataclass
class _PendingJobEntry:
    job_id: str
    conn_id: str
    device_id: str
    task_id: str
    action: str
    future: asyncio.Future[dict[str, Any]]
    legacy_client: bool = True
    created_at: float = field(default_factory=time.time)
    late_receipt_ttl: float = DEFAULT_LATE_RECEIPT_TTL_SECONDS


_ACTIVE_PC: PcConnection | None = None
_CONNECTIONS: dict[str, PcConnection] = {}
_PENDING_JOBS: dict[str, _PendingJobEntry] = {}
_JOB_RUNTIME_META: dict[str, dict[str, Any]] = {}


def _resolve_db(database: Database | None = None) -> Database:
    return database if database is not None else db


def reset_pc_bridge_state() -> None:
    """Clear in-memory connection and pending job registries (primarily for tests)."""
    global _ACTIVE_PC
    _ACTIVE_PC = None
    _CONNECTIONS.clear()
    _PENDING_JOBS.clear()
    _JOB_RUNTIME_META.clear()


def _find_blocking_task_job(
    db_inst: Database, *, task_id: str = "", job_id: str = ""
) -> dict[str, Any] | None:
    """Find an existing non-terminal PC job for the same task_id or job_id."""
    clean_jid = (job_id or "").strip()
    if clean_jid:
        existing = db_inst.get_pc_job(clean_jid)
        if existing and str(existing.get("status") or "") in ACTIVE_BLOCKING_STATUSES:
            return existing

    clean_tid = (task_id or "").strip()
    if not clean_tid:
        return None

    # Check active jobs via public DB primitive first, then also check timed_out_unknown / cancel_requested
    active = db_inst.list_active_pc_jobs(task_id=clean_tid)
    if active:
        return active[0]

    placeholders = ",".join("?" for _ in ACTIVE_BLOCKING_STATUSES)
    with db_inst.connect() as conn:
        row = conn.execute(
            f"""
            SELECT * FROM pc_jobs
            WHERE task_id = ? AND status IN ({placeholders})
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (clean_tid, *ACTIVE_BLOCKING_STATUSES),
        ).fetchone()
        return dict(row) if row else None


def get_pc_status() -> dict[str, Any]:
    pc = _ACTIVE_PC
    if pc is None:
        return {
            "online": False,
            "hostname": "",
            "username": "",
            "os_name": "",
            "conn_id": "",
            "device_id": "",
            "supports_cancel": False,
            "legacy_client": True,
            "connected_seconds": 0,
        }
    return {
        "online": True,
        "hostname": pc.hostname,
        "username": pc.username,
        "os_name": pc.os_name,
        "conn_id": pc.conn_id,
        "device_id": pc.device_id,
        "supports_cancel": pc.supports_cancel,
        "legacy_client": pc.legacy_client,
        "connected_seconds": int(max(0, time.time() - pc.connected_at)),
    }


def _is_job_receipt_expired(
    job: dict[str, Any],
    runtime_meta: dict[str, Any],
    result: dict[str, Any],
) -> bool:
    if isinstance(result, dict) and result.get("expired") is True:
        return True

    now = _utc_now()
    expires_raw = runtime_meta.get("expires_at")
    if not expires_raw:
        stored = _parse_json_dict(job.get("result_json"))
        expires_raw = stored.get("expires_at")
    if expires_raw:
        exp_dt = _parse_iso(str(expires_raw))
        if exp_dt is not None and now > exp_dt:
            return True

    # Also enforce TTL relative to updated_at/created_at if explicit ttl configured
    ttl = runtime_meta.get("late_receipt_ttl")
    if ttl is not None:
        try:
            ttl_val = float(ttl)
            ref_dt = _parse_iso(str(job.get("updated_at") or job.get("created_at") or ""))
            if ref_dt is not None and now > ref_dt + timedelta(seconds=ttl_val):
                return True
        except (TypeError, ValueError):
            pass

    return False


def _save_screenshot_if_present(job_id: str, res: dict[str, Any]) -> None:
    """Save desktop base64 screenshot into workspace if returned."""
    img_b64 = res.pop("image_base64", None)
    if img_b64 and isinstance(img_b64, str):
        try:
            raw = base64.b64decode(img_b64)
            ext = "jpg" if res.get("image_format") == "jpeg" else "png"
            saved = workspace.save_upload(f"pc_screen_{job_id[:8]}.{ext}", raw)
            res["workspace_path"] = saved["path"]
            res["abs_path"] = saved["abs_path"]
            res["url"] = saved["url"]
            res["size"] = saved["size"]
        except Exception as exc:
            res["save_error"] = str(exc)


def submit_pc_job_result(
    job_id: str,
    result: dict[str, Any],
    *,
    device_id: str | None = None,
    conn_id: str | None = None,
    database: Database | None = None,
) -> bool:
    """Validate and accept a PC job result (in-flight or late reconciliation).

    Strict guards:
    - Rejects unknown job_id.
    - Rejects terminal jobs (completed/done/failed/cancelled/expired) to prevent
      stale/duplicate receipts from overwriting finished or confirmed-stopped work.
    - Enforces device_id ownership: if a job is bound to a device_id, the
      callback MUST provide a matching device_id (either via kwarg or payload).
    - Rejects cross-task payloads (mismatched task_id) and expired receipts.
    - Safely reconciles legal late receipts for `timed_out_unknown` jobs into
      `completed` status (readable via `reconcile_pc_job`).
    """
    jid = (job_id or "").strip()
    if not jid or not isinstance(result, dict):
        return False

    db_inst = _resolve_db(database)
    job = db_inst.get_pc_job(jid)
    pending = _PENDING_JOBS.get(jid)

    if job is None and pending is None:
        return False

    current_status = str((job or {}).get("status") or "running").strip().lower()
    if current_status in TERMINAL_JOB_STATUSES:
        return False

    owner_device = str(
        (job or {}).get("device_id") or (pending.device_id if pending else "")
    ).strip()
    owner_conn = str(
        (job or {}).get("conn_id") or (pending.conn_id if pending else "")
    ).strip()
    owner_task = str(
        (job or {}).get("task_id") or (pending.task_id if pending else "")
    ).strip()

    # Cross-task mismatch guard
    payload_task = str(result.get("task_id") or "").strip()
    if payload_task and owner_task and payload_task != owner_task:
        return False

    # Extract caller device_id (explicit kwarg takes precedence over payload field)
    if device_id is not None:
        req_device = str(device_id).strip()
    elif result.get("device_id") is not None:
        req_device = str(result.get("device_id")).strip()
    else:
        req_device = ""

    # Device ownership validation
    if owner_device:
        if not req_device or req_device != owner_device:
            return False
    else:
        # Legacy job (no device_id bound): reject spoofed non-empty device_id
        if req_device:
            return False
        # If caller explicitly supplies conn_id on a legacy job, ensure it matches
        if conn_id is not None:
            req_conn = str(conn_id).strip()
            if owner_conn and req_conn and req_conn != owner_conn:
                return False

    # Expiry / staleness validation
    runtime_meta = _JOB_RUNTIME_META.get(jid, {})
    if job is not None and _is_job_receipt_expired(job, runtime_meta, result):
        db_inst.update_pc_job_status(
            jid,
            status="expired",
            device_id=owner_device if owner_device else "",
            error="迟到回执已超过有效期，已拒绝写入",
        )
        _JOB_RUNTIME_META.pop(jid, None)
        return False

    # Check whether this is a cancel confirmation vs execution result
    is_cancel_ack = (
        result.get("cancelled") is True
        or str(result.get("status") or "").strip().lower() == "cancelled"
    )

    stored_payload = dict(result)
    now_iso = _utc_iso()
    if is_cancel_ack:
        next_status = "cancelled"
        stored_payload["cancelled"] = True
        stored_payload.setdefault("cancelled_at", now_iso)
        err_text = str(result.get("error") or "")
    elif current_status == "timed_out_unknown":
        next_status = "completed"
        _save_screenshot_if_present(jid, stored_payload)
        stored_payload["reconciled_late"] = True
        stored_payload["reconciled_at"] = now_iso
        err_text = str(result.get("error") or "")
    else:
        ok_flag = result.get("ok", True)
        next_status = "completed" if ok_flag is not False else "failed"
        err_text = str(result.get("error") or "") if next_status == "failed" else ""

    if job is not None:
        updated = db_inst.update_pc_job_status(
            jid,
            status=next_status,
            device_id=owner_device if owner_device else "",
            result_json=stored_payload,
            error=err_text,
        )
        if not updated:
            return False

    _JOB_RUNTIME_META.pop(jid, None)
    entry = _PENDING_JOBS.pop(jid, None)
    if entry is not None and not entry.future.done():
        entry.future.set_result(dict(stored_payload))

    return True


def reconcile_pc_job(
    job_id: str,
    *,
    database: Database | None = None,
) -> dict[str, Any]:
    """Read durable job state and any reconciled late result from pc_jobs."""
    jid = (job_id or "").strip()
    if not jid:
        return {
            "found": False,
            "job_id": "",
            "status": "not_found",
            "reconciled": False,
            "reconcile_required": False,
        }

    db_inst = _resolve_db(database)
    job = db_inst.get_pc_job(jid)
    if not job:
        return {
            "found": False,
            "job_id": jid,
            "status": "not_found",
            "reconciled": False,
            "reconcile_required": False,
        }

    status = str(job.get("status") or "").strip().lower()
    parsed_result = _parse_json_dict(job.get("result_json"))
    return {
        "found": True,
        "job_id": job["job_id"],
        "task_id": job.get("task_id", ""),
        "device_id": job.get("device_id", ""),
        "conn_id": job.get("conn_id", ""),
        "action": job.get("action", ""),
        "status": status,
        "reconciled": status in ("completed", "done", "cancelled", "failed"),
        "reconcile_required": status
        in ("timed_out_unknown", "cancel_requested", "cancel_unconfirmed"),
        "result": parsed_result,
        "error": job.get("error", ""),
        "created_at": job.get("created_at", ""),
        "updated_at": job.get("updated_at", ""),
        "completed_at": job.get("completed_at", ""),
    }


def cancel_pc_job(
    job_id: str,
    *,
    reason: str = "",
    database: Database | None = None,
) -> dict[str, Any]:
    """Request cancellation of a remote PC job on its bound connection.

    Distinguishes:
    - `cancel_requested`: cancel control message sent; waiting for remote confirmation.
    - `cancelled`: remote explicitly confirmed job stopped (via `submit_pc_job_result`).
    - `cancel_unconfirmed`: legacy desktop client lacks cancel support, or connection offline.
    """
    jid = (job_id or "").strip()
    if not jid:
        return {"ok": False, "job_id": "", "status": "not_found", "error": "job_id 不能为空"}

    db_inst = _resolve_db(database)
    job = db_inst.get_pc_job(jid)
    if not job:
        return {
            "ok": False,
            "job_id": jid,
            "status": "not_found",
            "error": "未找到对应的远端作业",
        }

    current_status = str(job.get("status") or "").strip().lower()
    if current_status in TERMINAL_JOB_STATUSES:
        return {
            "ok": current_status == "cancelled",
            "job_id": jid,
            "status": current_status,
            "confirmed": current_status == "cancelled",
            "already_terminal": True,
        }

    owner_conn_id = str(job.get("conn_id") or "").strip()
    owner_device_id = str(job.get("device_id") or "").strip()
    conn = _CONNECTIONS.get(owner_conn_id)
    if conn is None and owner_device_id and _ACTIVE_PC is not None:
        if _ACTIVE_PC.device_id == owner_device_id:
            conn = _ACTIVE_PC

    if conn is None:
        db_inst.update_pc_job_status(
            jid,
            status="cancel_unconfirmed",
            device_id=owner_device_id if owner_device_id else "",
            error="目标桌面端已离线，无法下发取消指令",
        )
        return {
            "ok": False,
            "job_id": jid,
            "status": "cancel_unconfirmed",
            "confirmed": False,
            "legacy_client": True,
            "error": "目标桌面端已离线，无法下发取消指令",
        }

    if not conn.supports_cancel:
        db_inst.update_pc_job_status(
            jid,
            status="cancel_unconfirmed",
            device_id=owner_device_id if owner_device_id else "",
            error="旧版桌面端不支持取消回执协议，无法确认远端任务已停止",
        )
        return {
            "ok": False,
            "job_id": jid,
            "status": "cancel_unconfirmed",
            "confirmed": False,
            "legacy_client": True,
            "conn_id": conn.conn_id,
            "error": "旧版桌面端不支持取消回执协议，无法确认远端任务已停止",
        }

    cancel_msg = {
        "type": "cancel",
        "action": "__cancel__",
        "job_id": jid,
        "task_id": job.get("task_id", ""),
        "device_id": owner_device_id,
        "reason": reason or "user_requested",
    }
    try:
        conn.queue.put_nowait(cancel_msg)
    except asyncio.QueueFull:
        db_inst.update_pc_job_status(
            jid,
            status="cancel_unconfirmed",
            device_id=owner_device_id if owner_device_id else "",
            error="本机控制队列已满，取消指令未能发出",
        )
        return {
            "ok": False,
            "job_id": jid,
            "status": "cancel_unconfirmed",
            "confirmed": False,
            "legacy_client": conn.legacy_client,
            "conn_id": conn.conn_id,
            "error": "本机控制队列已满，取消指令未能发出",
        }

    db_inst.update_pc_job_status(
        jid,
        status="cancel_requested",
        device_id=owner_device_id if owner_device_id else "",
        error=reason or "cancel_requested",
    )
    return {
        "ok": True,
        "job_id": jid,
        "status": "cancel_requested",
        "confirmed": False,
        "legacy_client": conn.legacy_client,
        "conn_id": conn.conn_id,
    }


async def dispatch_pc_action(
    action: str,
    args: dict[str, Any],
    timeout: float = 90.0,
    *,
    task_id: str = "",
    job_id: str = "",
    allow_duplicate: bool = False,
    late_receipt_ttl: float = DEFAULT_LATE_RECEIPT_TTL_SECONDS,
    database: Database | None = None,
) -> dict[str, Any]:
    """Dispatch an action to the active PC companion with durable tracking.

    - Prevents duplicate remote launches when the same `task_id` already has a
      `running` or `timed_out_unknown` job.
    - Persists job startup to `pc_jobs`.
    - On timeout, transitions to `timed_out_unknown` and returns a structured
      `status="unknown"` response with `reconcile_required=True`.
    """
    db_inst = _resolve_db(database)
    clean_task_id = (task_id or "").strip()
    clean_job_id = (job_id or "").strip()

    if not allow_duplicate:
        existing = _find_blocking_task_job(
            db_inst, task_id=clean_task_id, job_id=clean_job_id
        )
        if existing is not None:
            ex_status = str(existing.get("status") or "")
            return {
                "ok": False,
                "status": "duplicate_blocked",
                "duplicate_blocked": True,
                "reconcile_required": ex_status
                in ("timed_out_unknown", "cancel_requested", "cancel_unconfirmed"),
                "job_id": existing["job_id"],
                "existing_job_id": existing["job_id"],
                "existing_status": ex_status,
                "task_id": clean_task_id or existing.get("task_id", ""),
                "device_id": existing.get("device_id", ""),
                "error": (
                    f"任务 {clean_task_id or existing['job_id']} 已有未决远端作业 "
                    f"{existing['job_id']}（状态：{ex_status}），已拒绝重复启动，请先对账。"
                ),
            }

    pc = _ACTIVE_PC
    if pc is None:
        return {
            "ok": False,
            "status": "offline",
            "error": "用户的 Windows 电脑当前未连接（请确认 Yuki 桌面端已打开且设置中已开启「本机电脑访问桥接」）。",
        }

    jid = clean_job_id or uuid.uuid4().hex
    effective_timeout = max(0.01, min(float(timeout), 300.0))
    effective_ttl = max(0.0, float(late_receipt_ttl))

    db_inst.upsert_pc_job(
        job_id=jid,
        action=action,
        device_id=pc.device_id,
        conn_id=pc.conn_id,
        task_id=clean_task_id,
        args_json=args,
        status="running",
    )

    loop = asyncio.get_running_loop()
    fut: asyncio.Future[dict[str, Any]] = loop.create_future()
    _PENDING_JOBS[jid] = _PendingJobEntry(
        job_id=jid,
        conn_id=pc.conn_id,
        device_id=pc.device_id,
        task_id=clean_task_id,
        action=action,
        future=fut,
        legacy_client=pc.legacy_client,
        late_receipt_ttl=effective_ttl,
    )
    _JOB_RUNTIME_META[jid] = {
        "late_receipt_ttl": effective_ttl,
        "legacy_client": pc.legacy_client,
    }

    try:
        pc.queue.put_nowait(
            {
                "job_id": jid,
                "action": action,
                "args": args,
                "task_id": clean_task_id,
                "device_id": pc.device_id,
                "conn_id": pc.conn_id,
            }
        )
    except asyncio.QueueFull:
        _PENDING_JOBS.pop(jid, None)
        _JOB_RUNTIME_META.pop(jid, None)
        db_inst.update_pc_job_status(
            jid,
            status="failed",
            device_id=pc.device_id,
            error="本机任务队列已满，请稍后再试",
        )
        return {
            "ok": False,
            "status": "queue_full",
            "job_id": jid,
            "device_id": pc.device_id,
            "legacy_client": pc.legacy_client,
            "error": "本机任务队列已满，请稍后再试",
        }

    try:
        res = await asyncio.wait_for(fut, timeout=effective_timeout)
    except asyncio.TimeoutError:
        _PENDING_JOBS.pop(jid, None)
        now = _utc_now()
        now_iso = _utc_iso(now)
        expires_iso = _utc_iso(now + timedelta(seconds=effective_ttl))
        timeout_meta = {
            "timed_out_at": now_iso,
            "timeout_seconds": effective_timeout,
            "expires_at": expires_iso,
            "legacy_client": pc.legacy_client,
            "reconcile_required": True,
        }
        _JOB_RUNTIME_META[jid] = {
            "expires_at": expires_iso,
            "late_receipt_ttl": effective_ttl,
            "legacy_client": pc.legacy_client,
        }
        db_inst.update_pc_job_status(
            jid,
            status="timed_out_unknown",
            device_id=pc.device_id,
            result_json=timeout_meta,
            error=f"本机执行超时（>{effective_timeout:g}s），远端结果未知，等待迟到回执对账",
        )
        return {
            "ok": False,
            "status": "unknown",
            "job_status": "timed_out_unknown",
            "job_id": jid,
            "task_id": clean_task_id,
            "device_id": pc.device_id,
            "conn_id": pc.conn_id,
            "legacy_client": pc.legacy_client,
            "reconcile_required": True,
            "timed_out_at": now_iso,
            "expires_at": expires_iso,
            "error": f"本机执行超时（>{int(timeout)}s），远端状态未知，等待对账",
        }

    if isinstance(res, dict):
        _save_screenshot_if_present(jid, res)
        res.setdefault("job_id", jid)
        res.setdefault("device_id", pc.device_id)
        res.setdefault("legacy_client", pc.legacy_client)
        if clean_task_id:
            res.setdefault("task_id", clean_task_id)

    return res


async def pc_command_stream(
    hostname: str = "Windows-PC",
    username: str = "",
    os_name: str = "windows",
    *,
    device_id: str = "",
    supports_cancel: bool = False,
    conn_id: str | None = None,
    database: Database | None = None,
) -> AsyncGenerator[str, None]:
    global _ACTIVE_PC
    clean_device_id = (device_id or "").strip()[:128]
    can_cancel = bool(supports_cancel)
    is_legacy = (not bool(clean_device_id)) or (not can_cancel)

    conn = PcConnection(
        conn_id=(conn_id or "").strip() or uuid.uuid4().hex,
        hostname=(hostname or "Windows-PC").strip()[:64],
        username=(username or "").strip()[:64],
        os_name=(os_name or "windows").strip()[:32],
        device_id=clean_device_id,
        supports_cancel=can_cancel,
        legacy_client=is_legacy,
    )
    _CONNECTIONS[conn.conn_id] = conn
    _ACTIVE_PC = conn
    db_inst = _resolve_db(database)
    try:
        connected_payload = {
            "ok": True,
            "conn_id": conn.conn_id,
            "device_id": conn.device_id,
            "supports_cancel": conn.supports_cancel,
            "legacy_client": conn.legacy_client,
        }
        yield f"event: connected\ndata: {json.dumps(connected_payload, ensure_ascii=False)}\n\n"
        while True:
            try:
                job = await asyncio.wait_for(conn.queue.get(), timeout=15.0)
                event_name = "cancel" if job.get("type") == "cancel" else "job"
                yield f"event: {event_name}\ndata: {json.dumps(job, ensure_ascii=False)}\n\n"
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"
    finally:
        _CONNECTIONS.pop(conn.conn_id, None)
        if _ACTIVE_PC is conn:
            _ACTIVE_PC = None
        # Only fail/cleanup pending jobs bound to THIS disconnected conn_id;
        # NEVER kill in-flight jobs belonging to a newer connection!
        for jid, entry in list(_PENDING_JOBS.items()):
            if entry.conn_id != conn.conn_id:
                continue
            _PENDING_JOBS.pop(jid, None)
            _JOB_RUNTIME_META.pop(jid, None)
            db_inst.update_pc_job_status(
                jid,
                status="disconnected",
                device_id=entry.device_id,
                error="本机桌面端连接已断开",
            )
            if not entry.future.done():
                entry.future.set_result(
                    {
                        "ok": False,
                        "status": "disconnected",
                        "job_id": jid,
                        "conn_id": conn.conn_id,
                        "device_id": entry.device_id,
                        "error": "本机桌面端连接已断开",
                    }
                )
