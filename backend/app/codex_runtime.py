"""OpenClaw-style Native Codex CLI App-Server Runtime for Yuki (10400).

Runs `@openai/codex app-server --listen stdio://` inside 10400, persists
device-code OAuth auth under `CODEX_HOME` (`/root/.codex`), mounts Yuki's
Swarm 2.0 / Memory / Blackboard / SenMaaS tools as a local stdio MCP server,
and streams live token-by-token deltas + Antigravity-style execution steps
back into Yuki's chat & subagent streams.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import time
import uuid
from collections import deque
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

from app.tools import format_tool_trace_line
from app.workspace import workspace

logger = logging.getLogger("mygrok.codex")

# Container-local ephemeral token protecting /api/internal/tool on localhost
_TOKEN_FILE = Path("/tmp/.yuki_internal_token")


def _load_or_create_internal_token() -> str:
    try:
        if _TOKEN_FILE.exists():
            t = _TOKEN_FILE.read_text(encoding="utf-8").strip()
            if len(t) >= 16:
                return t
        t = secrets.token_urlsafe(24)
        _TOKEN_FILE.write_text(t, encoding="utf-8")
        try:
            os.chmod(_TOKEN_FILE, 0o600)
        except Exception:
            pass
        return t
    except Exception:
        return secrets.token_urlsafe(24)


INTERNAL_TOOL_TOKEN = _load_or_create_internal_token()

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_URL_RE = re.compile(r"https://[^\s\"'<>]+")
_CODE_RE = re.compile(r"\b([A-Z0-9]{4,5}-[A-Z0-9]{4,5})\b")

# Active device-code login state (in-memory, never leaks OAuth tokens)
_LOGIN_STATE: dict[str, Any] = {
    "in_progress": False,
    "verification_url": "",
    "user_code": "",
    "message": "",
    "last_error": "",
}
_LOGIN_PROC: asyncio.subprocess.Process | None = None
_STATUS_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_STATUS_CACHE_TTL = 30.0

# Active app-server process manager (one shared process per turn or pooled)
_CODEX_HOME = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))


def invalidate_codex_status_cache() -> None:
    _STATUS_CACHE["ts"] = 0.0
    _STATUS_CACHE["data"] = None


def _strip_ansi(s: str) -> str:
    return _ANSI_RE.sub("", s or "")


def ensure_codex_config() -> Path:
    """Ensure CODEX_HOME/config.toml has full-access non-interactive defaults + yuki_swarm MCP."""
    _CODEX_HOME.mkdir(parents=True, exist_ok=True)
    cfg_path = _CODEX_HOME / "config.toml"
    mcp_block = (
        '\n[mcp_servers.yuki_swarm]\n'
        'command = "python3"\n'
        'args = ["-m", "app.yuki_mcp_server"]\n'
        'cwd = "/app"\n'
        'env_vars = ["YUKI_INTERNAL_TOKEN", "YUKI_INTERNAL_API", "YUKI_ACTIVE_CONV_ID", "YUKI_ACTIVE_SENDER", "YUKI_ACTIVE_SESSION_ID", "YUKI_ACTIVE_PROJECT_ID"]\n'
    )
    if not cfg_path.exists():
        default_toml = (
            'approval_policy = "never"\n'
            'sandbox_mode = "danger-full-access"\n'
            'web_search = "live"\n'
            f'{mcp_block}'
        )
        cfg_path.write_text(default_toml, encoding="utf-8")
    else:
        raw = cfg_path.read_text(encoding="utf-8", errors="replace")
        if "[mcp_servers.yuki_swarm]" not in raw:
            cfg_path.write_text(raw.rstrip() + "\n" + mcp_block, encoding="utf-8")
        else:
            if 'cwd = "/app"' not in raw:
                raw = raw.replace(
                    'args = ["-m", "app.yuki_mcp_server"]',
                    'args = ["-m", "app.yuki_mcp_server"]\ncwd = "/app"',
                )
            if "env_vars = " not in raw:
                raw = raw.replace(
                    'cwd = "/app"',
                    'cwd = "/app"\nenv_vars = ["YUKI_INTERNAL_TOKEN", "YUKI_INTERNAL_API", "YUKI_ACTIVE_CONV_ID", "YUKI_ACTIVE_SENDER", "YUKI_ACTIVE_SESSION_ID", "YUKI_ACTIVE_PROJECT_ID"]',
                )
            cfg_path.write_text(raw, encoding="utf-8")
    return cfg_path


def _codex_bin() -> str | None:
    return shutil.which("codex")


def get_codex_status(force_refresh: bool = False) -> dict[str, Any]:
    """Return safe Codex installation & login status (NEVER exposes auth tokens).

    Uses a 30s TTL cache so `/health`, `/api/codex/status`, and every chat turn do NOT
    block FastAPI's asyncio event loop for ~85ms running `codex login status` subprocesses.
    """
    now_m = time.monotonic()
    in_login = bool(_LOGIN_STATE.get("in_progress"))
    cached = _STATUS_CACHE.get("data")
    if (
        not force_refresh
        and not in_login
        and cached is not None
        and (now_m - float(_STATUS_CACHE.get("ts") or 0.0)) < _STATUS_CACHE_TTL
    ):
        return dict(cached)

    bin_path = _codex_bin()
    installed = bool(bin_path)
    version = ""
    logged_in = False
    auth_detail = ""
    if installed:
        try:
            vr = subprocess.run(
                [bin_path, "--version"],  # type: ignore[list-item]
                capture_output=True,
                text=True,
                timeout=5,
            )
            version = (vr.stdout or vr.stderr or "").strip()
        except Exception:
            pass
        try:
            sr = subprocess.run(
                [bin_path, "login", "status"],  # type: ignore[list-item]
                capture_output=True,
                text=True,
                timeout=6,
                env={**os.environ, "CODEX_HOME": str(_CODEX_HOME)},
            )
            out = _strip_ansi((sr.stdout or "") + " " + (sr.stderr or "")).strip()
            auth_detail = out[:160]
            low = out.lower()
            if sr.returncode == 0 and ("logged in" in low or "chatgpt" in low or "api key" in low) and "not logged in" not in low:
                logged_in = True
        except Exception as exc:
            auth_detail = str(exc)[:120]

    auth_file = _CODEX_HOME / "auth.json"
    if not logged_in and auth_file.exists() and auth_file.stat().st_size > 20:
        # Fallback check if `codex login status` had transient output
        try:
            parsed = json.loads(auth_file.read_text(encoding="utf-8"))
            if parsed.get("tokens") or parsed.get("OPENAI_API_KEY"):
                logged_in = True
        except Exception:
            pass

    if logged_in and _LOGIN_STATE.get("in_progress"):
        _LOGIN_STATE["in_progress"] = False
        _LOGIN_STATE["message"] = "Codex 设备码登录已成功！"

    result = {
        "installed": installed,
        "version": version,
        "logged_in": logged_in,
        "auth_detail": auth_detail,
        "codex_home": str(_CODEX_HOME),
        "login_in_progress": bool(_LOGIN_STATE.get("in_progress")),
        "verification_url": _LOGIN_STATE.get("verification_url") or "",
        "user_code": _LOGIN_STATE.get("user_code") or "",
        "login_message": _LOGIN_STATE.get("message") or "",
        "last_error": _LOGIN_STATE.get("last_error") or "",
    }
    _STATUS_CACHE["ts"] = now_m
    _STATUS_CACHE["data"] = result
    return dict(result)


async def start_codex_device_login() -> dict[str, Any]:
    """Start `codex login --device-auth` in background and return URL + one-time user code."""
    global _LOGIN_PROC
    bin_path = _codex_bin()
    if not bin_path:
        return {"ok": False, "error": "10400 容器内未找到 codex CLI，请确认镜像已构建"}

    ensure_codex_config()
    if _LOGIN_PROC and _LOGIN_PROC.returncode is None:
        try:
            _LOGIN_PROC.terminate()
        except Exception:
            pass

    _LOGIN_STATE.update(
        {
            "in_progress": True,
            "verification_url": "",
            "user_code": "",
            "message": "正在向 OpenAI 请求设备码…",
            "last_error": "",
        }
    )

    env = {**os.environ, "CODEX_HOME": str(_CODEX_HOME), "NO_COLOR": "1"}
    proc = await asyncio.create_subprocess_exec(
        bin_path,
        "login",
        "--device-auth",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=env,
    )
    _LOGIN_PROC = proc

    ready_ev = asyncio.Event()

    async def _pump() -> None:
        assert proc.stdout is not None
        collected: list[str] = []
        try:
            while True:
                chunk = await proc.stdout.readline()
                if not chunk:
                    break
                line = _strip_ansi(chunk.decode("utf-8", errors="replace")).strip()
                if not line:
                    continue
                collected.append(line)
                u_m = _URL_RE.search(line)
                if u_m and not _LOGIN_STATE["verification_url"]:
                    _LOGIN_STATE["verification_url"] = u_m.group(0).rstrip(".,)")
                c_m = _CODE_RE.search(line)
                if c_m and not _LOGIN_STATE["user_code"]:
                    _LOGIN_STATE["user_code"] = c_m.group(1)
                if _LOGIN_STATE["verification_url"] and _LOGIN_STATE["user_code"]:
                    _LOGIN_STATE["message"] = "请在浏览器打开验证链接并输入下方设备码完成授权"
                    ready_ev.set()
            rc = await proc.wait()
            _LOGIN_STATE["in_progress"] = False
            if rc == 0:
                _LOGIN_STATE["message"] = "Codex 登录成功！"
                _LOGIN_STATE["last_error"] = ""
            else:
                tail = " | ".join(collected[-3:])[:240]
                _LOGIN_STATE["last_error"] = tail or f"codex login 退出码 {rc}"
                _LOGIN_STATE["message"] = "登录未完成"
            ready_ev.set()
        except Exception as exc:
            _LOGIN_STATE["in_progress"] = False
            _LOGIN_STATE["last_error"] = str(exc)
            ready_ev.set()

    asyncio.create_task(_pump())
    try:
        await asyncio.wait_for(ready_ev.wait(), timeout=12.0)
    except asyncio.TimeoutError:
        pass

    invalidate_codex_status_cache()
    return {"ok": True, **get_codex_status(force_refresh=True)}


async def logout_codex() -> dict[str, Any]:
    invalidate_codex_status_cache()
    bin_path = _codex_bin()
    if bin_path:
        try:
            proc = await asyncio.create_subprocess_exec(
                bin_path,
                "logout",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env={**os.environ, "CODEX_HOME": str(_CODEX_HOME)},
            )
            await asyncio.wait_for(proc.wait(), timeout=8.0)
        except Exception:
            pass
    auth_file = _CODEX_HOME / "auth.json"
    if auth_file.exists():
        try:
            auth_file.unlink()
        except Exception:
            pass
    _LOGIN_STATE.update(
        {
            "in_progress": False,
            "verification_url": "",
            "user_code": "",
            "message": "已退出 Codex 登录",
            "last_error": "",
        }
    )
    return {"ok": True, **get_codex_status(force_refresh=True)}


def persist_data_url_image(data_url: str, prefix: str = "chat_img") -> dict[str, str] | None:
    """Persist a base64 image data-URL into workspace uploads/ and return {abs_path, url}."""
    if not data_url or not data_url.startswith("data:image/"):
        return None
    try:
        header, b64 = data_url.split(";base64,", 1)
        ext = "png" if "png" in header else ("webp" if "webp" in header else "jpg")
        raw = base64.b64decode(b64.strip())
        if not raw:
            return None
        info = workspace.save_upload(f"{prefix}_{uuid.uuid4().hex[:8]}.{ext}", raw)
        return {
            "abs_path": str(info.get("abs_path") or ""),
            "url": str(info.get("url") or ""),
            "path": str(info.get("path") or ""),
        }
    except Exception:
        return None


def _save_temp_image_for_codex(data_url: str) -> str | None:
    """Persist a base64 image data-URL into workspace uploads/ so Codex `localImage` can read it."""
    saved = persist_data_url_image(data_url, prefix="codex_img")
    return saved["abs_path"] if saved and saved.get("abs_path") else None


_SANDBOX_LINK_RE = re.compile(
    r"\[([^\]]+)\]\(((?:sandbox:|file://)?(?:/mnt/data/|/app/workspace/|/tmp/)[^)\s]+)\)"
)


def rewrite_sandbox_links(text: str) -> str:
    """Persist Codex/ChatGPT-style `sandbox:/mnt/data/...` or container file links into
    `/app/workspace/uploads/` and rewrite them to clickable `/api/uploads/...` URLs."""
    if not text or ("sandbox:" not in text and "/mnt/data/" not in text and "/app/workspace/" not in text and "/tmp/" not in text):
        return text

    uploads_root = str((workspace.root / "uploads").resolve())
    saved_cache: dict[str, str] = {}

    def _repl(m: re.Match[str]) -> str:
        label, raw_url = m.group(1), m.group(2)
        real_path = raw_url
        if real_path.startswith("sandbox:"):
            real_path = real_path[len("sandbox:") :]
        elif real_path.startswith("file://"):
            real_path = real_path[len("file://") :]
        if real_path in saved_cache:
            return f"[{label}]({saved_cache[real_path]})"
        try:
            if not os.path.isfile(real_path):
                return m.group(0)
            resolved = os.path.realpath(real_path)
            if resolved.startswith(uploads_root + os.sep):
                rel = os.path.relpath(resolved, uploads_root).replace("\\", "/")
                url = f"/api/uploads/{rel}"
                saved_cache[real_path] = url
                return f"[{label}]({url})"
            sz = os.path.getsize(resolved)
            if sz <= 0 or sz > 50 * 1024 * 1024:
                return m.group(0)
            with open(resolved, "rb") as fh:
                raw_bytes = fh.read()
            info = workspace.save_upload(os.path.basename(resolved), raw_bytes)
            url = str(info.get("url") or "")
            if url:
                saved_cache[real_path] = url
                return f"[{label}]({url})"
        except Exception as exc:
            logger.debug("rewrite_sandbox_links skipped %s: %s", real_path, exc)
        return m.group(0)

    return _SANDBOX_LINK_RE.sub(_repl, text)


def _one_line(text: Any, limit: int = 104) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    return (s[: limit - 1] + "…") if len(s) > limit else s


def _format_codex_item_trace(item: dict[str, Any]) -> str | None:
    itype = str(item.get("type") or "")
    if itype == "commandExecution":
        cmd = _one_line(item.get("command") or "", 104)
        return f"Ran  {cmd}" if cmd else "Ran shell command"
    if itype == "fileChange":
        changes = item.get("changes") or []
        paths = [str(c.get("path") or "") for c in changes if isinstance(c, dict) and c.get("path")]
        if paths:
            return f"Edited  {_one_line(', '.join(paths[:3]), 96)}"
        return "Edited files"
    if itype == "webSearch":
        q = _one_line(item.get("query") or "", 96)
        return f"Searched  {q}" if q else "Searched web"
    if itype == "mcpToolCall":
        tool = str(item.get("tool") or "")
        args = item.get("arguments")
        args_json = json.dumps(args, ensure_ascii=False) if isinstance(args, dict) else str(args or "{}")
        if tool:
            return format_tool_trace_line(tool, args_json)
        return f"MCP  {item.get('server', 'tool')}"
    if itype == "imageView":
        return f"Viewed  {_one_line(item.get('path') or '', 90)}"
    if itype == "contextCompaction":
        return "Compacted Codex thread context"
    return None


def _map_effort_for_codex(effort: str) -> str | None:
    e = (effort or "").strip().lower()
    if e in ("minimal", "low", "medium", "high", "xhigh"):
        return e
    if e in ("auto", ""):
        return None
    return "medium"


async def stream_codex_turn(
    *,
    prompt: str,
    developer_instructions: str,
    thread_id: str | None = None,
    model: str | None = None,
    effort: str = "auto",
    cwd: str = "/app/project",
    image_data_url: str | None = None,
    conversation_id: str = "yuki-master",
    sender_name: str = "Yuki",
    sender_session_id: str = "",
    project_id: str = "general",
    steer_queue: asyncio.Queue[dict[str, Any] | None] | None = None,
) -> AsyncGenerator[dict[str, Any], None]:
    """Run one turn on native `codex app-server --listen stdio://` and yield structured events.

    Yielded event dicts:
      - {"type": "thread", "thread_id": "..."}
      - {"type": "status", "text": "..."}
      - {"type": "step_failed", "item_id": "..."}
      - {"type": "delta", "text": "..."}
      - {"type": "done", "text": "...", "thread_id": "..."}
      - {"type": "error", "message": "..."}
    """
    bin_path = _codex_bin()
    if not bin_path:
        yield {"type": "error", "message": "未找到 codex CLI"}
        return

    ensure_codex_config()
    work_dir = cwd if os.path.isdir(cwd) else "/app/workspace"
    env = {
        **os.environ,
        "CODEX_HOME": str(_CODEX_HOME),
        "YUKI_INTERNAL_API": "http://127.0.0.1:8000",
        "YUKI_INTERNAL_TOKEN": INTERNAL_TOOL_TOKEN,
        "YUKI_ACTIVE_CONV_ID": conversation_id,
        "YUKI_ACTIVE_SENDER": sender_name,
        "YUKI_ACTIVE_SESSION_ID": sender_session_id,
        "YUKI_ACTIVE_PROJECT_ID": project_id,
    }

    proc = await asyncio.create_subprocess_exec(
        bin_path,
        "app-server",
        "--listen",
        "stdio://",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        limit=8 * 1024 * 1024,
    )
    assert proc.stdin is not None and proc.stdout is not None

    req_seq = 0
    pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
    notif_queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    stderr_ring: deque[str] = deque(maxlen=60)

    async def stderr_reader_loop() -> None:
        if not proc.stderr:
            return
        try:
            while True:
                raw = await proc.stderr.readline()
                if not raw:
                    break
                line = _strip_ansi(raw.decode("utf-8", errors="replace")).strip()
                if line:
                    stderr_ring.append(line[:400])
        except Exception:
            pass

    async def send_json(obj: dict[str, Any]) -> None:
        line = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        proc.stdin.write(line)  # type: ignore[union-attr]
        await proc.stdin.drain()  # type: ignore[union-attr]

    async def rpc_call(method: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal req_seq
        req_seq += 1
        rid = req_seq
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        pending[rid] = fut
        await send_json({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        return await asyncio.wait_for(fut, timeout=45.0)

    async def reader_loop() -> None:
        try:
            while True:
                raw = await proc.stdout.readline()  # type: ignore[union-attr]
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except Exception:
                    continue
                # Response to our client request
                if "id" in msg and ("result" in msg or "error" in msg) and "method" not in msg:
                    rid = msg["id"]
                    fut = pending.pop(rid, None)
                    if fut and not fut.done():
                        if "error" in msg:
                            err = msg["error"]
                            emsg = err.get("message") if isinstance(err, dict) else str(err)
                            fut.set_exception(RuntimeError(str(emsg)))
                        else:
                            fut.set_result(msg.get("result") or {})
                    continue
                # Server-initiated request (e.g. approval fallback -> auto-approve)
                if "id" in msg and "method" in msg:
                    sid = msg["id"]
                    smethod = str(msg.get("method") or "")
                    if "Approval" in smethod or "approval" in smethod:
                        await send_json(
                            {"jsonrpc": "2.0", "id": sid, "result": {"decision": "accept"}}
                        )
                    else:
                        await send_json({"jsonrpc": "2.0", "id": sid, "result": {}})
                    continue
                # Notification
                if "method" in msg:
                    await notif_queue.put(msg)
        except Exception as exc:
            logger.debug("Codex reader loop ended: %s", exc)
        finally:
            for fut in pending.values():
                if not fut.done():
                    fut.set_exception(RuntimeError("codex app-server closed unexpectedly"))
            pending.clear()
            await notif_queue.put(None)

    reader_task = asyncio.create_task(reader_loop())
    stderr_task = asyncio.create_task(stderr_reader_loop())
    active_tid = (thread_id or "").strip()
    active_turn_id = ""
    turn_ready = asyncio.Event()
    deltas: list[str] = []
    final_agent_text = ""
    commentary_item_ids: set[str] = set()
    last_commentary_text = ""

    async def steer_pump_loop() -> None:
        if steer_queue is None:
            return
        try:
            await turn_ready.wait()
            while True:
                req = await steer_queue.get()
                if req is None:
                    break
                fut = req.get("ack")
                if not active_tid or not active_turn_id:
                    if fut and not fut.done():
                        fut.set_result(False)
                    continue
                s_text = str(req.get("prompt") or "").strip()
                s_display = str(req.get("display") or s_text).strip()
                s_img = req.get("image_data_url")
                s_items: list[dict[str, Any]] = []
                if s_text:
                    s_items.append({"type": "text", "text": s_text})
                if s_img:
                    s_path = _save_temp_image_for_codex(str(s_img))
                    if s_path:
                        s_items.append({"type": "localImage", "path": s_path})
                if not s_items:
                    if fut and not fut.done():
                        fut.set_result(False)
                    continue
                try:
                    await rpc_call(
                        "turn/steer",
                        {
                            "threadId": active_tid,
                            "expectedTurnId": active_turn_id,
                            "input": s_items,
                        },
                    )
                    await notif_queue.put(
                        {
                            "method": "__yuki_steered",
                            "params": {"text": _one_line(s_display, 92)},
                        }
                    )
                    if fut and not fut.done():
                        fut.set_result(True)
                except Exception as exc:
                    logger.info("Codex turn/steer failed: %s", exc)
                    if fut and not fut.done():
                        fut.set_result(False)
        except asyncio.CancelledError:
            raise

    steer_task = asyncio.create_task(steer_pump_loop()) if steer_queue is not None else None

    try:
        # 1. Handshake
        await rpc_call(
            "initialize",
            {
                "clientInfo": {
                    "name": "yuki",
                    "title": "Yuki Personal Assistant",
                    "version": "1.0.22",
                },
                "capabilities": {"experimentalApi": True},
            },
        )
        await send_json({"jsonrpc": "2.0", "method": "initialized"})

        # 2. Resume existing Codex thread or start a fresh one
        # IMPORTANT for Prompt Prefix Cache hit rate: NEVER overwrite developerInstructions
        # on thread/resume; only send it on thread/start so the KV prefix stays 100% byte-identical!
        base_thread_params: dict[str, Any] = {
            "cwd": work_dir,
            "approvalPolicy": "never",
            "sandbox": "danger-full-access",
        }
        if model:
            base_thread_params["model"] = model

        if active_tid:
            try:
                res = await rpc_call(
                    "thread/resume",
                    {"threadId": active_tid, **base_thread_params},
                )
                active_tid = str((res.get("thread") or {}).get("id") or active_tid)
            except Exception as exc:
                logger.info("Codex thread/resume failed (%s), starting fresh thread", exc)
                active_tid = ""

        if not active_tid:
            start_params = {
                **base_thread_params,
                "developerInstructions": developer_instructions,
            }
            res = await rpc_call("thread/start", start_params)
            active_tid = str((res.get("thread") or {}).get("id") or "")
        if not active_tid:
            yield {"type": "error", "message": "Codex 未返回有效 threadId"}
            return

        yield {"type": "thread", "thread_id": active_tid}

        # 3. Start turn
        input_items: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        if image_data_url:
            img_path = _save_temp_image_for_codex(image_data_url)
            if img_path:
                input_items.append({"type": "localImage", "path": img_path})

        turn_params: dict[str, Any] = {
            "threadId": active_tid,
            "input": input_items,
            "approvalPolicy": "never",
        }
        if model:
            turn_params["model"] = model
        mapped_effort = _map_effort_for_codex(effort)
        if mapped_effort:
            turn_params["effort"] = mapped_effort

        t_res = await rpc_call("turn/start", turn_params)
        active_turn_id = str((t_res.get("turn") or {}).get("id") or "")
        turn_ready.set()

        # 4. Pump live streaming notifications until turn/completed
        while True:
            msg = await notif_queue.get()
            if msg is None:
                break
            method = str(msg.get("method") or "")
            params = msg.get("params") or {}

            if method == "__yuki_steered":
                st_txt = str(params.get("text") or "").strip()
                if st_txt:
                    yield {"type": "status", "text": f"Steered  {st_txt}"}
                continue

            if method == "item/agentMessage/delta":
                item_id = str(params.get("itemId") or "")
                if item_id and item_id in commentary_item_ids:
                    continue
                d = str(params.get("delta") or "")
                if d:
                    deltas.append(d)
                    yield {"type": "delta", "text": d}

            elif method == "item/started":
                item = params.get("item") or {}
                itype = str(item.get("type") or "")
                if itype == "agentMessage":
                    item_id = str(item.get("id") or "")
                    phase = str(item.get("phase") or "").strip().lower()
                    if phase == "commentary" and item_id:
                        commentary_item_ids.add(item_id)
                        continue
                    # Insert a clean paragraph break when Codex starts a new answer agentMessage
                    if deltas:
                        tail_txt = "".join(deltas[-4:])
                        if tail_txt and not tail_txt.endswith("\n\n"):
                            sep = "\n" if tail_txt.endswith("\n") else "\n\n"
                            deltas.append(sep)
                            yield {"type": "delta", "text": sep}
                trace_line = _format_codex_item_trace(item)
                if trace_line:
                    yield {"type": "status", "text": trace_line}

            elif method == "item/completed":
                item = params.get("item") or {}
                itype = str(item.get("type") or "")
                if itype == "agentMessage":
                    item_id = str(item.get("id") or "")
                    phase = str(item.get("phase") or "").strip().lower()
                    txt = str(item.get("text") or "").strip()
                    if phase == "commentary" or (item_id and item_id in commentary_item_ids):
                        if txt:
                            last_commentary_text = txt
                            yield {"type": "status", "text": _one_line(txt, 110)}
                    elif txt:
                        final_agent_text = txt
                        if not deltas:
                            deltas.append(txt)
                            yield {"type": "delta", "text": txt}
                elif itype == "commandExecution":
                    ec = item.get("exitCode")
                    cmd = _one_line(item.get("command") or "", 120)
                    raw_out = (
                        item.get("aggregatedOutput")
                        or item.get("output")
                        or item.get("stdout")
                        or item.get("stderr")
                        or ""
                    )
                    if isinstance(raw_out, (dict, list)):
                        raw_out = json.dumps(raw_out, ensure_ascii=False)
                    out_str = str(raw_out or "")
                    ok_cmd = (not isinstance(ec, int)) or ec == 0
                    yield {
                        "type": "tool_result",
                        "tool_name": f"command:{cmd[:60]}",
                        "ok": ok_cmd,
                        "failed": not ok_cmd,
                        "exit_code": ec,
                        "output": out_str[:1200],
                        "error": "" if ok_cmd else f"exit_code={ec}: {out_str[:300]}",
                    }
                    if isinstance(ec, int) and ec != 0:
                        yield {"type": "status", "text": f"Command exited {ec}  {_one_line(item.get('command') or '', 88)}  ✗"}
                elif itype == "mcpToolCall":
                    tool_name = str(item.get("tool") or item.get("server") or "mcp_tool")
                    m_status = str(item.get("status") or "").strip().lower()
                    m_err = item.get("error")
                    m_res = item.get("result")
                    if m_res is None:
                        m_res = item.get("content")
                    if isinstance(m_res, (dict, list)):
                        # Extract text blocks if MCP standard content=[{"type":"text","text":...}]
                        if isinstance(m_res, dict) and isinstance(m_res.get("content"), list):
                            parts = [
                                str(b.get("text") or "")
                                for b in m_res.get("content") or []
                                if isinstance(b, dict) and b.get("text")
                            ]
                            res_str = "\n".join(parts) if parts else json.dumps(m_res, ensure_ascii=False)
                        else:
                            res_str = json.dumps(m_res, ensure_ascii=False)
                    else:
                        res_str = str(m_res or "")
                    err_str = (
                        json.dumps(m_err, ensure_ascii=False)
                        if isinstance(m_err, (dict, list))
                        else str(m_err or "")
                    )
                    is_err = (
                        bool(err_str)
                        or m_status in ("failed", "error", "cancelled")
                        or (isinstance(m_res, dict) and bool(m_res.get("isError")))
                    )
                    yield {
                        "type": "tool_result",
                        "tool_name": tool_name,
                        "ok": not is_err,
                        "failed": is_err,
                        "output": res_str[:1200],
                        "error": err_str[:300] if is_err else "",
                    }

            elif method == "error":
                err_txt = str(params.get("message") or params.get("error") or params)
                if err_txt and "willRetry" not in err_txt:
                    yield {"type": "error", "message": f"Codex 错误：{err_txt[:300]}"}

            elif method == "turn/completed":
                turn_obj = params.get("turn") or {}
                t_status = str(turn_obj.get("status") or "completed")
                if t_status == "failed":
                    err_obj = turn_obj.get("error") or {}
                    emsg = (
                        err_obj.get("message")
                        if isinstance(err_obj, dict)
                        else str(err_obj)
                    ) or "Codex 回合执行失败"
                    yield {"type": "error", "message": str(emsg)}
                    return
                break

        full_text = "".join(deltas).strip() or final_agent_text.strip() or last_commentary_text.strip()
        yield {"type": "done", "text": full_text, "thread_id": active_tid}

    except asyncio.CancelledError:
        if active_tid and active_turn_id:
            try:
                await asyncio.wait_for(
                    rpc_call("turn/interrupt", {"threadId": active_tid, "turnId": active_turn_id}),
                    timeout=3.0,
                )
            except Exception:
                pass
        raise
    except Exception as exc:
        stderr_hint = " | ".join(list(stderr_ring)[-4:])
        detail = f"{exc}" + (f" | {stderr_hint[:240]}" if stderr_hint else "")
        yield {"type": "error", "message": f"Codex 运行异常：{detail}"}
    finally:
        if steer_task is not None:
            steer_task.cancel()
        reader_task.cancel()
        stderr_task.cancel()
        if proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
