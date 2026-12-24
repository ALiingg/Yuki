"""Reverse PC Companion Bridge for Yuki Desktop (Zero-SSH OpenClaw Node pattern).

Yuki Desktop connects to `GET /api/pc/stream` (SSE) and posts execution results
to `POST /api/pc/result/{job_id}`. When Master Yuki or any subagent (Codex MCP
or API mode) invokes `pc_exec` / `pc_read_file` / `pc_write_file` / `pc_list_dir`
/ `pc_screenshot` / `pc_open`, the request is dispatched live to the user's
running Windows PC with zero SSH setup and zero open ports on the PC.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from typing import Any

from app.workspace import workspace


@dataclass
class PcConnection:
    conn_id: str
    hostname: str
    username: str
    os_name: str
    connected_at: float = field(default_factory=time.time)
    queue: asyncio.Queue[dict[str, Any]] = field(default_factory=lambda: asyncio.Queue(maxsize=64))


_ACTIVE_PC: PcConnection | None = None
_PENDING_JOBS: dict[str, asyncio.Future[dict[str, Any]]] = {}


def get_pc_status() -> dict[str, Any]:
    pc = _ACTIVE_PC
    if pc is None:
        return {
            "online": False,
            "hostname": "",
            "username": "",
            "os_name": "",
            "connected_seconds": 0,
        }
    return {
        "online": True,
        "hostname": pc.hostname,
        "username": pc.username,
        "os_name": pc.os_name,
        "connected_seconds": int(max(0, time.time() - pc.connected_at)),
    }


def submit_pc_job_result(job_id: str, payload: dict[str, Any]) -> bool:
    fut = _PENDING_JOBS.pop(job_id, None)
    if fut is None or fut.done():
        return False
    fut.set_result(payload)
    return True


async def dispatch_pc_action(
    action: str,
    args: dict[str, Any],
    timeout: float = 90.0,
) -> dict[str, Any]:
    pc = _ACTIVE_PC
    if pc is None:
        return {
            "ok": False,
            "error": "用户的 Windows 电脑当前未连接（请确认 Yuki 桌面端已打开且设置中已开启「本机电脑访问桥接」）。",
        }

    job_id = uuid.uuid4().hex
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[dict[str, Any]] = loop.create_future()
    _PENDING_JOBS[job_id] = fut

    try:
        pc.queue.put_nowait({"job_id": job_id, "action": action, "args": args})
    except asyncio.QueueFull:
        _PENDING_JOBS.pop(job_id, None)
        return {"ok": False, "error": "本机任务队列已满，请稍后再试"}

    try:
        res = await asyncio.wait_for(fut, timeout=max(5.0, min(timeout, 300.0)))
    except asyncio.TimeoutError:
        _PENDING_JOBS.pop(job_id, None)
        return {"ok": False, "error": f"本机执行超时（>{int(timeout)}s）"}

    # If the desktop returned a screenshot as base64 PNG/JPEG, save it into 10400 workspace
    # so both Codex (`imageView` / file path) and API mode can inspect it cleanly.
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

    return res


async def pc_command_stream(
    hostname: str = "Windows-PC",
    username: str = "",
    os_name: str = "windows",
) -> AsyncGenerator[str, None]:
    global _ACTIVE_PC
    conn = PcConnection(
        conn_id=uuid.uuid4().hex,
        hostname=(hostname or "Windows-PC").strip()[:64],
        username=(username or "").strip()[:64],
        os_name=(os_name or "windows").strip()[:32],
    )
    _ACTIVE_PC = conn
    try:
        yield f"event: connected\ndata: {json.dumps({'ok': True, 'conn_id': conn.conn_id})}\n\n"
        while True:
            try:
                job = await asyncio.wait_for(conn.queue.get(), timeout=15.0)
                yield f"event: job\ndata: {json.dumps(job, ensure_ascii=False)}\n\n"
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"
    finally:
        if _ACTIVE_PC is conn:
            _ACTIVE_PC = None
        for jid, fut in list(_PENDING_JOBS.items()):
            if not fut.done():
                fut.set_result({"ok": False, "error": "本机桌面端连接已断开"})
            _PENDING_JOBS.pop(jid, None)
