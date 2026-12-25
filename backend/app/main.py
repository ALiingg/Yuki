import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
from typing import Any
import uuid

from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from openai import AsyncOpenAI
from pydantic import BaseModel, Field

from app import pc_bridge as pc_bridge_mod
from app import subagents as subagents_mod
from app.agent import stream_chat_turn
from app.codex_runtime import (
    INTERNAL_TOOL_TOKEN,
    get_codex_status,
    logout_codex,
    start_codex_device_login,
)
from app.pc_bridge import get_pc_status, pc_command_stream, submit_pc_job_result
from app.config import settings
from app.db import db
from app.infra import full_infra_health_report, get_docker_logs, list_docker_containers
from app.mcp_bridge import sync_mcp_server_tools
from app.personas import PERSONAS
from app.senmaas_cred import get_senmaas_cred_status, renew_senmaas_cred
from app.proactive import (
    get_next_heartbeat_at,
    is_in_quiet_hours,
    run_heartbeat_tick,
    schedule_next_random_heartbeat,
)
from app.scheduler import (
    execute_schedule_by_id,
    reload_schedule_jobs,
    start_scheduler,
    stop_scheduler,
)
from app.subagents import (
    cancel_subagent_task,
    event_bus,
    get_subagent_status_snapshot,
    launch_subagent_task,
    pick_bot_icon,
    pick_random_bot_name,
    sse_event_stream,
)
from app.turn_runner import (
    cancel_active_turn,
    list_active_turns,
    start_detached_chat_turn,
    steer_active_turn,
    stream_detached_response,
)
from app.workspace import workspace

ADMIN_HTML_PATH = Path(__file__).parent / "static" / "admin.html"


async def _nightly_memory_consolidator_loop() -> None:
    """Run Memory 2.0 consolidation once daily around 04:15 Toronto time."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.automemory import consolidate_memories

    last_run_day = ""
    while True:
        try:
            await asyncio.sleep(1800)  # Check every 30 minutes
            cfg = db.effective_config()
            tz = ZoneInfo(cfg.get("timezone") or settings.timezone)
            now_local = datetime.now(tz)
            day_str = now_local.strftime("%Y-%m-%d")
            if now_local.hour == 4 and last_run_day != day_str:
                last_run_day = day_str
                await consolidate_memories(db)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass


@asynccontextmanager
async def lifespan(_app: FastAPI):
    workspace.ensure_initialized()
    db.fail_orphaned_running_tasks()
    try:
        db.migrate_inline_base64_images(workspace)
    except Exception:
        pass
    start_scheduler()
    consolidator_task = asyncio.create_task(_nightly_memory_consolidator_loop())
    import subprocess, sys
    bridge = Path('/app/project/workspace/senmaas-monitor/ding_alert.py')
    folder = Path('/app/data/haru-ding')
    if bridge.is_file() and (folder/'client.json').is_file() and (folder/'autostart').is_file():
        with (folder/'run.log').open('a') as output:
            subprocess.Popen([sys.executable, str(bridge)], cwd=bridge.parent,
                             stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        yield
    finally:
        consolidator_task.cancel()
        stop_scheduler()


app = FastAPI(title="Yuki Personal Assistant API", version="0.2.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def verify_auth(authorization: str | None = Header(default=None)) -> None:
    if not settings.app_auth_token:
        return
    expected = f"Bearer {settings.app_auth_token}"
    if authorization != expected:
        raise HTTPException(status_code=401, detail="Invalid or missing auth token")


# --- Schemas ---


class CreateConversationReq(BaseModel):
    title: str = ""
    persona: str = "grok"
    kind: str = "worker"
    avatar: str = ""
    role_desc: str = ""
    session_id: str = ""
    project_id: str = "general"
    model_override: str = ""


class UpdateBotReq(BaseModel):
    title: str | None = None
    avatar: str | None = None
    role_desc: str | None = None
    project_id: str | None = None
    model_override: str | None = None
    member_ids: list[str] | None = None
    group_mode: str | None = None


class CreateGroupReq(BaseModel):
    title: str = Field(..., min_length=1)
    member_ids: list[str] = Field(default_factory=list)
    group_mode: str = "smart"
    role_desc: str = ""
    avatar: str = "group"


class UpdateGroupReq(BaseModel):
    title: str | None = None
    member_ids: list[str] | None = None
    group_mode: str | None = None
    role_desc: str | None = None


class ChatStreamReq(BaseModel):
    conversation_id: str | None = None
    message: str = Field(..., min_length=1)
    from_dingtalk: bool = False
    persona: str = "grok"
    image_base64: str | None = None
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    model: str | None = None
    reasoning_effort: str | None = None
    enable_search: bool = True


class SteerTurnReq(BaseModel):
    message: str = Field(..., min_length=1)
    image_base64: str | None = None
    attachments: list[dict[str, Any]] = Field(default_factory=list)


class CreateMemoryReq(BaseModel):
    content: str = Field(..., min_length=1)
    category: str = "fact"
    title: str = ""
    tags: list[str] = Field(default_factory=list)
    importance: int = 3
    pinned: bool = False
    memory_key: str = ""
    scope: str = "global"
    visibility: str | None = None


class UpdateMemoryReq(BaseModel):
    title: str | None = None
    content: str | None = None
    category: str | None = None
    tags: list[str] | None = None
    importance: int | None = None
    pinned: bool | None = None
    memory_key: str | None = None
    scope: str | None = None
    visibility: str | None = None


class CreateSideThreadReq(BaseModel):
    title: str = "新任务线程"
    thread_kind: str = "side_thread"
    started_by_bot: str = ""


class ArchiveSideThreadReq(BaseModel):
    archived: bool = True


class EnqueueMessageReq(BaseModel):
    content: str = ""
    thread_id: str = ""
    sender: str = "user"
    attachments_json: str | list[Any] = "[]"


class UpdateQueuedMessageReq(BaseModel):
    content: str = ""
    edit_token: str = ""


class RunInNewThreadReq(BaseModel):
    title: str = ""


class TaskInstructionReq(BaseModel):
    content: str = ""
    sender: str = "user"
    intent: str = ""


class CreateReminderReq(BaseModel):
    title: str = Field(..., min_length=1)
    trigger_at: str = Field(..., min_length=1)
    note: str = ""


class DispatchTaskReq(BaseModel):
    title: str = Field(..., min_length=1)
    goal: str = Field(..., min_length=1)
    conversation_id: str = ""


class WorkspaceWriteReq(BaseModel):
    path: str = Field(..., min_length=1)
    content: str = ""
    append: bool = False


class RuntimeSettingsReq(BaseModel):
    default_model: str | None = None
    engine_mode: str | None = None
    codex_model: str | None = None
    subagent_model: str | None = None
    subagent_reasoning_effort: str | None = None
    vision_model: str | None = None
    image_model: str | None = None
    reasoning_effort: str | None = None
    searxng_url: str | None = None
    ntfy_url: str | None = None
    ntfy_topic: str | None = None
    timezone: str | None = None
    proactive_enabled: str | None = None
    proactive_base_minutes: str | None = None
    proactive_jitter_minutes: str | None = None
    proactive_quiet_start: str | None = None
    proactive_quiet_end: str | None = None
    auto_memory_enabled: str | None = None


class CreateMcpServerReq(BaseModel):
    name: str = Field(..., min_length=1)
    url: str = Field(..., min_length=1)
    auth_header: str = ""
    enabled: bool = True


class UpdateMcpServerReq(BaseModel):
    name: str | None = None
    url: str | None = None
    auth_header: str | None = None
    enabled: bool | None = None


class SenmaasRenewReq(BaseModel):
    target: str = "ssh"
    check: bool = False
    verify: bool = False
    force: bool = False
    target_ip: str | None = None
    db_target: str | None = None


class CreateScheduleReq(BaseModel):
    name: str = Field(..., min_length=1)
    kind: str = "cron"
    expr: str = Field(..., min_length=1)
    prompt: str = Field(..., min_length=1)
    enabled: bool = True
    use_search: bool = False


class UpdateScheduleReq(BaseModel):
    name: str | None = None
    kind: str | None = None
    expr: str | None = None
    prompt: str | None = None
    enabled: bool | None = None
    use_search: bool | None = None


class MarkReadReq(BaseModel):
    ids: list[str] | None = None


class SpeechReq(BaseModel):
    text: str = Field(..., min_length=1)
    voice: str | None = None


# --- Web Admin Console Routes ---


@app.get("/", include_in_schema=False)
async def root_redirect():
    return RedirectResponse(url="/admin")


@app.get("/admin", response_class=HTMLResponse, include_in_schema=False)
async def admin_console():
    if not ADMIN_HTML_PATH.exists():
        raise HTTPException(status_code=404, detail="Admin UI not found")
    return HTMLResponse(ADMIN_HTML_PATH.read_text(encoding="utf-8"))


# --- Health & Admin Overview ---


@app.get("/health")
async def health() -> dict[str, Any]:
    cfg = db.effective_config()
    cx_stat = get_codex_status()
    return {
        "status": "ok",
        "default_model": cfg["default_model"],
        "engine_mode": cfg["engine_mode"],
        "codex_installed": cx_stat["installed"],
        "codex_logged_in": cx_stat["logged_in"],
        "reasoning_effort": cfg["reasoning_effort"],
        "auth_enabled": bool(settings.app_auth_token),
        "search_backend": (
            "searxng"
            if cfg["searxng_url"]
            else ("tavily" if settings.tavily_api_key else "duckduckgo")
        ),
    }


@app.get("/api/admin/overview", dependencies=[Depends(verify_auth)])
async def admin_overview() -> dict[str, Any]:
    cfg = db.effective_config()
    files = workspace.list_files()
    return {
        "stats": {**db.stats(), "workspace_files": len(files)},
        "config": {
            **cfg,
            "openai_base_url": settings.openai_base_url,
            "auth_enabled": bool(settings.app_auth_token),
            "workspace_root": str(workspace.root),
        },
        "personas": [
            {"id": p.id, "name": p.name, "tagline": p.tagline, "system_prompt": p.system_prompt}
            for p in PERSONAS.values()
        ],
    }


@app.get("/api/admin/settings", dependencies=[Depends(verify_auth)])
async def get_admin_settings() -> dict[str, Any]:
    return db.effective_config()


@app.put("/api/admin/settings", dependencies=[Depends(verify_auth)])
async def update_admin_settings(req: RuntimeSettingsReq) -> dict[str, Any]:
    updates = {k: v for k, v in req.model_dump().items() if v is not None}
    if updates:
        db.set_runtime_settings(updates)
        if any(k.startswith("proactive_") or k == "timezone" for k in updates):
            schedule_next_random_heartbeat(db.effective_config())
            reload_schedule_jobs()
    return db.effective_config()


@app.get("/api/admin/models", dependencies=[Depends(verify_auth)])
async def list_upstream_models() -> dict[str, Any]:
    client = AsyncOpenAI(
        api_key=settings.openai_api_key or "not-set",
        base_url=settings.openai_base_url,
    )
    try:
        resp = await client.models.list()
        ids = sorted([m.id for m in resp.data if getattr(m, "id", None)])
        return {"models": ids}
    except Exception as exc:
        return {"models": [], "error": str(exc)}


# --- Workspace API ---


@app.get("/api/workspace/files", dependencies=[Depends(verify_auth)])
async def list_workspace_files(subdir: str = "") -> list[dict[str, Any]]:
    try:
        return workspace.list_files(subdir)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/workspace/file", dependencies=[Depends(verify_auth)])
async def read_workspace_file(path: str = Query(..., min_length=1)) -> dict[str, Any]:
    try:
        return workspace.read_file(path, max_chars=200000)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.put("/api/workspace/file", dependencies=[Depends(verify_auth)])
async def write_workspace_file(req: WorkspaceWriteReq) -> dict[str, Any]:
    try:
        return workspace.write_file(req.path, req.content, append=req.append)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/workspace/file", dependencies=[Depends(verify_auth)])
async def delete_workspace_file(path: str = Query(..., min_length=1)) -> dict[str, bool]:
    try:
        deleted = workspace.delete_file(path)
        if not deleted:
            raise HTTPException(status_code=404, detail="File not found")
        return {"deleted": True}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# --- File Uploads (shared across Yuki, Haru, and all subagents) ---


@app.post("/api/uploads", dependencies=[Depends(verify_auth)])
async def upload_file(file: UploadFile = File(...)) -> dict[str, Any]:
    data = await file.read()
    max_bytes = 50 * 1024 * 1024  # 50 MB
    if len(data) > max_bytes:
        raise HTTPException(status_code=413, detail="文件超过 50MB 上限")
    return workspace.save_upload(file.filename or "file.bin", data)


@app.get("/api/uploads/{subpath:path}", dependencies=[Depends(verify_auth)])
async def download_uploaded_file(subpath: str) -> Response:
    import mimetypes
    import re
    from urllib.parse import quote

    try:
        target = workspace._safe_resolve(f"uploads/{subpath}")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="Uploaded file not found")

    clean_name = re.sub(r"^[0-9a-f]{8}_", "", target.name) or target.name
    mime, _ = mimetypes.guess_type(clean_name)
    media_type = mime or "application/octet-stream"
    disp_type = "inline" if media_type.startswith("image/") else "attachment"
    ascii_fallback = re.sub(r"[^A-Za-z0-9._-]+", "_", clean_name).strip("_") or "download"
    utf8_name = quote(clean_name, safe="")
    return Response(
        content=target.read_bytes(),
        media_type=media_type,
        headers={
            "Content-Disposition": f"{disp_type}; filename=\"{ascii_fallback}\"; filename*=UTF-8''{utf8_name}"
        },
    )


# --- Personas & Conversations ---


@app.get("/api/personas", dependencies=[Depends(verify_auth)])
async def list_personas() -> list[dict[str, str]]:
    return [
        {"id": p.id, "name": p.name, "tagline": p.tagline}
        for p in PERSONAS.values()
    ]


def _parse_visibility_filter(visibility: str | None) -> list[str] | None:
    if not visibility or not visibility.strip():
        return None
    raw = visibility.strip().lower()
    if raw == "all":
        return None
    items = [v.strip().lower() for v in raw.split(",") if v.strip()]
    return items or None


def _is_recent_iso(raw: str | None, max_age_hours: float = 24.0) -> bool:
    s = (raw or "").strip()
    if not s:
        return True
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)) <= timedelta(
            hours=max_age_hours
        )
    except Exception:
        return True


def _get_queued_message_row(conv_id: str, msg_id: str) -> dict[str, Any] | None:
    mid = (msg_id or "").strip()
    cid = (conv_id or "").strip()
    if not mid or not cid:
        return None
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM message_queue WHERE id = ? AND conversation_id = ?",
            (mid, cid),
        ).fetchone()
        return db._deserialize_queued_message(row) if row else None


@app.get("/api/conversations", dependencies=[Depends(verify_auth)])
async def list_conversations(
    include_side_threads: bool = False,
    include_archived: bool = False,
) -> list[dict[str, Any]]:
    return db.list_conversations(
        include_side_threads=include_side_threads,
        include_archived=include_archived,
    )


@app.get("/api/conversations/{conv_id}/threads", dependencies=[Depends(verify_auth)])
async def list_conversation_threads(
    conv_id: str,
    include_archived: bool = False,
) -> dict[str, Any]:
    threads = db.list_side_threads(conv_id, include_archived=include_archived)
    normalized: list[dict[str, Any]] = []
    for t in threads:
        item = dict(t)
        item.setdefault("id", "")
        item.setdefault("title", "")
        item.setdefault("parent_conv_id", conv_id)
        item.setdefault("thread_kind", "side_thread")
        item.setdefault("started_by_bot", "")
        item["archived"] = bool(item.get("archived", False))
        item.setdefault("updated_at", "")
        item.setdefault("bot_status", "idle")
        normalized.append(item)
    return {"threads": normalized}


@app.post("/api/conversations/{conv_id}/threads", dependencies=[Depends(verify_auth)])
async def create_conversation_thread(
    conv_id: str,
    req: CreateSideThreadReq | None = None,
) -> dict[str, Any]:
    parent = db.get_conversation(conv_id)
    if not parent:
        raise HTTPException(status_code=404, detail="Conversation not found")
    body = req or CreateSideThreadReq()
    clean_title = (body.title or "").strip() or "新任务线程"
    thread = db.create_side_thread(
        parent_conv_id=conv_id,
        title=clean_title,
        thread_kind=(body.thread_kind or "side_thread").strip() or "side_thread",
        started_by_bot=(body.started_by_bot or "").strip(),
        visibility=parent.get("visibility") or "private",
        channel=parent.get("channel") or "app",
        project_id=parent.get("project_id") or "general",
        persona=parent.get("persona") or "grok",
    )
    return {"thread": thread}


@app.post(
    "/api/conversations/{conv_id}/threads/{thread_id}/archive",
    dependencies=[Depends(verify_auth)],
)
async def archive_conversation_thread(
    conv_id: str,
    thread_id: str,
    req: ArchiveSideThreadReq | None = None,
) -> dict[str, Any]:
    existing = db.get_conversation(thread_id)
    if not existing or existing.get("parent_conv_id") != conv_id:
        raise HTTPException(status_code=404, detail="Side thread not found")
    archived = req.archived if req is not None else True
    updated = db.archive_side_thread(thread_id, archived=archived)
    if not updated:
        raise HTTPException(status_code=404, detail="Side thread not found")
    return {"thread": updated}


@app.get("/api/conversations/{conv_id}/queue", dependencies=[Depends(verify_auth)])
async def list_conversation_queue(
    conv_id: str,
    thread_id: str = "",
) -> dict[str, Any]:
    return {"items": db.list_queued_messages(conv_id, thread_id=thread_id)}


@app.post("/api/conversations/{conv_id}/queue", dependencies=[Depends(verify_auth)])
async def enqueue_conversation_message(
    conv_id: str,
    req: EnqueueMessageReq,
) -> dict[str, Any]:
    clean_content = (req.content or "").strip()
    if not clean_content:
        raise HTTPException(status_code=400, detail="Message content cannot be empty")
    item = db.enqueue_chat_message(
        conversation_id=conv_id,
        content=clean_content,
        thread_id=(req.thread_id or "").strip(),
        sender=(req.sender or "user").strip() or "user",
        attachments_json=req.attachments_json,
    )
    return {"item": item}


@app.patch("/api/conversations/{conv_id}/queue/{msg_id}", dependencies=[Depends(verify_auth)])
async def update_conversation_queue_item(
    conv_id: str,
    msg_id: str,
    req: UpdateQueuedMessageReq,
) -> dict[str, Any]:
    existing = _get_queued_message_row(conv_id, msg_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Queued message not found")
    clean_content = (req.content or "").strip()
    if not clean_content:
        raise HTTPException(status_code=400, detail="Message content cannot be empty")
    token = (req.edit_token or "").strip()
    if not token:
        token = uuid.uuid4().hex
        held = db.hold_queued_message_for_edit(msg_id, token)
        if not held:
            raise HTTPException(
                status_code=409,
                detail="Queued message is locked or no longer editable",
            )
    updated = db.update_queued_message(msg_id, token, clean_content)
    if not updated:
        raise HTTPException(
            status_code=409,
            detail="Edit token conflict or queued message is no longer editable",
        )
    return {"item": updated}


@app.delete("/api/conversations/{conv_id}/queue/{msg_id}", dependencies=[Depends(verify_auth)])
async def delete_conversation_queue_item(
    conv_id: str,
    msg_id: str,
) -> dict[str, bool]:
    existing = _get_queued_message_row(conv_id, msg_id)
    if not existing:
        return {"ok": False}
    return {"ok": db.cancel_queued_message(msg_id)}


@app.post(
    "/api/conversations/{conv_id}/queue/{msg_id}/run-in-new-thread",
    dependencies=[Depends(verify_auth)],
)
async def run_queued_message_in_new_thread(
    conv_id: str,
    msg_id: str,
    req: RunInNewThreadReq | None = None,
) -> dict[str, Any]:
    existing = _get_queued_message_row(conv_id, msg_id)
    if not existing or existing.get("status") not in ("queued", "editing"):
        raise HTTPException(status_code=404, detail="Queued message not found")
    parent = db.get_conversation(conv_id)
    if not parent:
        raise HTTPException(status_code=404, detail="Conversation not found")
    content = str(existing.get("content") or "")
    cancelled = db.cancel_queued_message(msg_id)
    if not cancelled:
        raise HTTPException(status_code=409, detail="Queued message could not be cancelled")
    req_title = (req.title or "").strip() if req is not None else ""
    fallback_title = re.sub(r"\s+", " ", content).strip()[:24] or "新任务线程"
    thread = db.create_side_thread(
        parent_conv_id=conv_id,
        title=req_title or fallback_title,
        thread_kind="side_thread",
        started_by_bot="",
        visibility=parent.get("visibility") or "private",
        channel=parent.get("channel") or "app",
        project_id=parent.get("project_id") or "general",
        persona=parent.get("persona") or "grok",
    )
    return {"thread": thread, "content": content}


@app.get("/api/conversations/{conv_id}/awaiting", dependencies=[Depends(verify_auth)])
async def list_conversation_awaiting_tasks(conv_id: str) -> dict[str, Any]:
    conv = db.get_conversation(conv_id)
    is_master = bool((conv and conv.get("kind") == "master") or conv_id == "yuki-master")

    all_convs = db.list_conversations(
        limit=500, include_side_threads=True, include_archived=True
    )
    conv_by_id: dict[str, dict[str, Any]] = {c["id"]: c for c in all_convs}
    bot_by_session: dict[str, dict[str, Any]] = {}
    for c in all_convs:
        sid = str(c.get("session_id") or "").strip()
        if sid and sid not in bot_by_session:
            bot_by_session[sid] = c

    session_name_cache: dict[str, str] = {}

    def _resolve_bot_info(task: dict[str, Any]) -> tuple[str, str]:
        sid = str(task.get("session_id") or "").strip()
        if sid and sid in bot_by_session:
            bc = bot_by_session[sid]
            return str(bc.get("title") or sid), str(bc.get("id") or "")
        t_thread = str(task.get("thread_conv_id") or "").strip()
        if t_thread and t_thread in conv_by_id:
            tc = conv_by_id[t_thread]
            bname = (
                str(tc.get("started_by_bot") or "").strip()
                or str(tc.get("title") or "").strip()
                or sid
                or "Subagent"
            )
            return bname, t_thread
        if sid:
            if sid not in session_name_cache:
                sess = db.get_subagent_session(sid)
                session_name_cache[sid] = (
                    str((sess or {}).get("name") or "").strip() or sid
                )
            return session_name_cache[sid], ""
        return "Subagent", ""

    tasks = db.list_subagent_tasks(limit=100)
    awaiting: list[dict[str, Any]] = []
    recent: list[dict[str, Any]] = []

    for t in tasks:
        src = str(t.get("source_conv_id") or "").strip()
        t_conv = str(t.get("conversation_id") or "").strip()
        t_thread = str(t.get("thread_conv_id") or "").strip()
        thread_parent = str((conv_by_id.get(t_thread) or {}).get("parent_conv_id") or "").strip()
        t_conv_parent = str((conv_by_id.get(t_conv) or {}).get("parent_conv_id") or "").strip()
        src_parent = str((conv_by_id.get(src) or {}).get("parent_conv_id") or "").strip()
        bot_name, bot_conv_id = _resolve_bot_info(t)

        matched = (
            src == conv_id
            or t_conv == conv_id
            or t_thread == conv_id
            or (thread_parent != "" and thread_parent == conv_id)
            or (t_conv_parent != "" and t_conv_parent == conv_id)
            or (src_parent != "" and src_parent == conv_id)
            or (bot_conv_id != "" and bot_conv_id == conv_id)
            or (is_master and not src and (not t_conv or t_conv == conv_id))
        )
        if not matched:
            continue

        item = {
            "task_id": t["id"],
            "title": str(t.get("title") or ""),
            "bot_name": bot_name,
            "bot_conv_id": bot_conv_id,
            "thread_conv_id": t_thread,
            "status": str(t.get("status") or "unknown"),
            "outcome": str(t.get("outcome") or "unknown"),
            "verification_status": str(t.get("verification_status") or "unverified"),
            "verification_reason": str(t.get("verification_reason") or ""),
            "delivery_status": str(t.get("delivery_status") or "pending"),
            "delivery_error": str(t.get("delivery_error") or ""),
            "failure_reason": str(t.get("failure_reason") or ""),
            "progress_text": str(t.get("progress_text") or ""),
            "report_path": str(t.get("report_path") or ""),
            "task_version": int(t.get("task_version") or 1),
            "instruction_version": int(t.get("instruction_version") or 1),
            "updated_at": str(t.get("updated_at") or ""),
        }

        st = item["status"]
        dst = item["delivery_status"]
        is_legacy_unmigrated = (
            item["outcome"] == "unknown"
            and item["verification_status"] == "unverified"
            and item["task_version"] <= 1
        )
        if st in ("queued", "running") or (
            st in ("done", "failed")
            and dst == "pending"
            and not is_legacy_unmigrated
            and _is_recent_iso(item["updated_at"])
        ):
            awaiting.append(item)
        elif st in ("done", "failed", "cancelled"):
            recent.append(item)

    recent.sort(key=lambda x: x["updated_at"], reverse=True)
    return {"awaiting": awaiting, "recent": recent[:5]}


@app.post("/api/conversations", dependencies=[Depends(verify_auth)])
async def create_conversation(req: CreateConversationReq) -> dict[str, Any]:
    raw_title = (req.title or "").strip()
    title = (
        raw_title
        if (raw_title and raw_title not in ("新机器人", "random"))
        else pick_random_bot_name(db)
    )
    avatar = (
        "snowflake"
        if req.kind == "master"
        else pick_bot_icon(req.role_desc, req.project_id, req.avatar)
    )
    bot = db.create_conversation(
        title=title,
        persona=req.persona,
        kind=req.kind,
        avatar=avatar,
        role_desc=req.role_desc,
        session_id=req.session_id,
        project_id=req.project_id,
        model_override=req.model_override,
    )
    event_bus.publish("bot_updated", {"bot": bot})
    return bot


@app.put("/api/conversations/{conv_id}", dependencies=[Depends(verify_auth)])
async def update_conversation_bot(conv_id: str, req: UpdateBotReq) -> dict[str, Any]:
    bot = db.update_conversation(
        conv_id=conv_id,
        title=req.title,
        avatar=req.avatar,
        role_desc=req.role_desc,
        project_id=req.project_id,
        model_override=req.model_override,
        member_ids=req.member_ids,
        group_mode=req.group_mode,
    )
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    event_bus.publish("bot_updated", {"bot": bot})
    return bot


@app.post("/api/groups", dependencies=[Depends(verify_auth)])
async def create_group_chat(req: CreateGroupReq) -> dict[str, Any]:
    group = db.create_conversation(
        title=req.title.strip() or "机器人群聊",
        persona="grok",
        kind="group",
        avatar=req.avatar.strip() or "group",
        role_desc=req.role_desc.strip(),
        member_ids=req.member_ids,
        group_mode=req.group_mode,
    )
    event_bus.publish("bot_updated", {"bot": group})
    return group


@app.patch("/api/groups/{group_id}", dependencies=[Depends(verify_auth)])
@app.put("/api/groups/{group_id}", dependencies=[Depends(verify_auth)])
async def update_group_chat(group_id: str, req: UpdateGroupReq) -> dict[str, Any]:
    existing = db.get_conversation(group_id)
    if not existing or existing.get("kind") != "group":
        raise HTTPException(status_code=404, detail="Group not found")
    updated = db.update_conversation(
        conv_id=group_id,
        title=req.title,
        role_desc=req.role_desc,
        member_ids=req.member_ids,
        group_mode=req.group_mode,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Group not found")
    event_bus.publish("bot_updated", {"bot": updated})
    return updated


@app.delete("/api/conversations/{conv_id}", dependencies=[Depends(verify_auth)])
async def delete_conversation(conv_id: str) -> dict[str, bool]:
    deleted = db.delete_conversation(conv_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {"deleted": True}


@app.get("/api/conversations/{conv_id}/messages", dependencies=[Depends(verify_auth)])
async def get_messages(conv_id: str, limit: int = 80) -> list[dict[str, Any]]:
    if not db.get_conversation(conv_id):
        raise HTTPException(status_code=404, detail="Conversation not found")
    return db.list_messages(conv_id, limit=max(1, min(200, limit)))


@app.post("/api/chat/stream", dependencies=[Depends(verify_auth)])
async def chat_stream(req: ChatStreamReq) -> StreamingResponse:
    turn, queue = start_detached_chat_turn(
        database=db,
        conversation_id=req.conversation_id,
        user_message=req.message,
        from_dingtalk=req.from_dingtalk,
        persona_id=req.persona,
        image_base64=req.image_base64,
        attachments=req.attachments,
        model_override=req.model,
        enable_search=req.enable_search,
        reasoning_effort_override=req.reasoning_effort,
    )
    return StreamingResponse(
        stream_detached_response(turn, queue),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/turns/active", dependencies=[Depends(verify_auth)])
async def get_active_turns() -> list[dict[str, Any]]:
    return list_active_turns()


@app.post("/api/turns/{conversation_id}/steer", dependencies=[Depends(verify_auth)])
async def steer_turn_api(conversation_id: str, req: SteerTurnReq) -> dict[str, Any]:
    return await steer_active_turn(
        database=db,
        conversation_id=conversation_id,
        user_message=req.message,
        image_base64=req.image_base64,
        attachments=req.attachments,
    )


@app.get("/api/blackboards", dependencies=[Depends(verify_auth)])
async def list_blackboards() -> list[dict[str, Any]]:
    return db.list_blackboards()


@app.get("/api/blackboards/{project_id}", dependencies=[Depends(verify_auth)])
async def get_blackboard(project_id: str) -> dict[str, Any]:
    return db.get_blackboard(project_id)


# --- Native Codex CLI Runtime & Device-Code Login ---


@app.get("/api/codex/status", dependencies=[Depends(verify_auth)])
async def codex_status_api() -> dict[str, Any]:
    cfg = db.effective_config()
    return {
        "engine_mode": cfg["engine_mode"],
        "codex_model": cfg.get("codex_model", ""),
        **get_codex_status(),
    }


@app.post("/api/codex/login/start", dependencies=[Depends(verify_auth)])
async def codex_login_start_api() -> dict[str, Any]:
    return await start_codex_device_login()


@app.post("/api/codex/logout", dependencies=[Depends(verify_auth)])
async def codex_logout_api() -> dict[str, Any]:
    return await logout_codex()


# --- Windows PC Companion Bridge (Zero-SSH Reverse Channel) ---


@app.get("/api/pc/status", dependencies=[Depends(verify_auth)])
@app.get("/api/pc-bridge/status", dependencies=[Depends(verify_auth)])
async def pc_status_api() -> dict[str, Any]:
    return pc_bridge_mod.get_pc_status()


@app.get("/api/pc/stream", dependencies=[Depends(verify_auth)])
@app.get("/api/pc-bridge/stream", dependencies=[Depends(verify_auth)])
async def pc_stream_api(
    hostname: str = "Windows-PC",
    username: str = "",
    os_name: str = "windows",
    device_id: str = "",
    supports_cancel: bool = False,
    conn_id: str | None = None,
    x_pc_device_id: str | None = Header(default=None),
    x_pc_conn_id: str | None = Header(default=None),
) -> StreamingResponse:
    eff_device_id = (device_id or "").strip() or (x_pc_device_id or "").strip()
    eff_conn_id = (conn_id or "").strip() or (x_pc_conn_id or "").strip() or None
    return StreamingResponse(
        pc_bridge_mod.pc_command_stream(
            hostname=hostname,
            username=username,
            os_name=os_name,
            device_id=eff_device_id,
            supports_cancel=supports_cancel,
            conn_id=eff_conn_id,
            database=db,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/pc/result/{job_id}", dependencies=[Depends(verify_auth)])
@app.post("/api/pc-bridge/result/{job_id}", dependencies=[Depends(verify_auth)])
async def pc_result_api(
    job_id: str,
    payload: dict[str, Any],
    device_id: str | None = None,
    conn_id: str | None = None,
    x_pc_device_id: str | None = Header(default=None),
    x_pc_conn_id: str | None = Header(default=None),
) -> dict[str, Any]:
    eff_device_id = device_id if device_id is not None else x_pc_device_id
    eff_conn_id = (
        conn_id
        if conn_id is not None
        else (
            x_pc_conn_id
            if x_pc_conn_id is not None
            else (
                str(payload.get("conn_id"))
                if isinstance(payload, dict) and payload.get("conn_id") is not None
                else None
            )
        )
    )
    ok = pc_bridge_mod.submit_pc_job_result(
        job_id,
        payload,
        device_id=eff_device_id,
        conn_id=eff_conn_id,
        database=db,
    )
    return {"ok": ok}


@app.post("/api/pc-bridge/result", dependencies=[Depends(verify_auth)])
async def pc_bridge_result_body_api(
    payload: dict[str, Any],
    job_id: str | None = None,
    device_id: str | None = None,
    conn_id: str | None = None,
    x_pc_device_id: str | None = Header(default=None),
    x_pc_conn_id: str | None = Header(default=None),
) -> dict[str, Any]:
    eff_job_id = (job_id or "").strip() or str(payload.get("job_id") or "").strip()
    if not eff_job_id:
        raise HTTPException(status_code=400, detail="job_id is required")
    eff_device_id = (
        device_id
        if device_id is not None
        else (
            x_pc_device_id
            if x_pc_device_id is not None
            else (str(payload["device_id"]) if payload.get("device_id") is not None else None)
        )
    )
    eff_conn_id = (
        conn_id
        if conn_id is not None
        else (
            x_pc_conn_id
            if x_pc_conn_id is not None
            else (str(payload["conn_id"]) if payload.get("conn_id") is not None else None)
        )
    )
    if isinstance(payload.get("result"), dict) and "ok" not in payload:
        result_body = dict(payload["result"])
        if payload.get("task_id") and "task_id" not in result_body:
            result_body["task_id"] = payload["task_id"]
    else:
        result_body = payload
    ok = pc_bridge_mod.submit_pc_job_result(
        eff_job_id,
        result_body,
        device_id=eff_device_id,
        conn_id=eff_conn_id,
        database=db,
    )
    return {"ok": ok}


class InternalToolReq(BaseModel):
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    conversation_id: str = "yuki-master"
    sender_name: str = "Yuki"
    sender_session_id: str = ""
    project_id: str = "general"


@app.post("/api/internal/tool", include_in_schema=False)
async def internal_tool_bridge(
    req: InternalToolReq,
    x_yuki_internal_token: str | None = Header(default=None),
) -> dict[str, Any]:
    if not x_yuki_internal_token or x_yuki_internal_token != INTERNAL_TOOL_TOKEN:
        raise HTTPException(status_code=403, detail="Forbidden")
    from app.subagents import (
        ensure_worker_bot,
        handoff_subagent_task,
        resolve_session_target,
        send_message_to_subagent,
        send_peer_message,
    )
    from app.tools import execute_tool

    name = req.name
    args = req.arguments or {}
    cid = req.conversation_id or "yuki-master"
    if name == "create_bot":
        sid, pid, _ = resolve_session_target(
            database=db,
            session_id=args.get("session_id"),
            project_id=args.get("project_id"),
            title=args.get("name") or "新成员",
        )
        bot = ensure_worker_bot(
            database=db,
            session_id=sid,
            project_id=pid,
            bot_name=args.get("name") or "",
            bot_role=args.get("role_desc") or "",
            bot_avatar=args.get("avatar") or "",
        )
        return {"output": json.dumps({"created": True, "bot": bot}, ensure_ascii=False)}
    if name == "delegate_task":
        task = launch_subagent_task(
            database=db,
            conversation_id=cid,
            title=args.get("title") or "后台任务",
            goal=args.get("goal") or "",
            effort_override=args.get("effort"),
            session_id=args.get("session_id"),
            project_id=args.get("project_id"),
            resume_task_id=args.get("resume_task_id"),
            bot_name=args.get("bot_name"),
            bot_role=args.get("bot_role"),
            bot_avatar=args.get("bot_avatar"),
            acceptance_criteria=args.get("acceptance_criteria") or "",
            depends_on=args.get("depends_on"),
        )
        return {"output": json.dumps({"delegated": True, "task": task}, ensure_ascii=False)}
    if name == "subagent_status":
        snap = get_subagent_status_snapshot(
            database=db,
            session_id=str(args.get("session_id") or ""),
            task_id=str(args.get("task_id") or ""),
            project_id=str(args.get("project_id") or ""),
        )
        return {"output": json.dumps(snap, ensure_ascii=False)}
    if name == "send_subagent_message":
        res = send_message_to_subagent(
            database=db,
            conversation_id=cid,
            session_id=str(args.get("session_id") or ""),
            message=str(args.get("message") or ""),
            title=str(args.get("title") or ""),
        )
        return {"output": json.dumps(res, ensure_ascii=False)}
    if name == "cancel_subagent_task":
        res = cancel_subagent_task(
            database=db,
            task_id=str(args.get("task_id") or ""),
            session_id=str(args.get("session_id") or ""),
        )
        return {"output": json.dumps(res, ensure_ascii=False)}
    if name == "message_peer":
        res = send_peer_message(
            database=db,
            sender_name=req.sender_name or "Yuki",
            sender_session_id=req.sender_session_id or "yuki-master",
            parent_conversation_id=cid,
            target_bot=str(args.get("target_bot") or ""),
            message=str(args.get("message") or ""),
            project_id=req.project_id or "general",
        )
        return {"output": json.dumps(res, ensure_ascii=False)}
    if name == "handoff_task":
        res = handoff_subagent_task(
            database=db,
            sender_name=req.sender_name or "Yuki",
            parent_conversation_id=cid,
            project_id=req.project_id or "general",
            title=str(args.get("title") or "协作任务"),
            goal=str(args.get("goal") or ""),
            target_bot=str(args.get("target_bot") or ""),
            bot_role=str(args.get("bot_role") or ""),
            bot_avatar=str(args.get("bot_avatar") or "orbit"),
            acceptance_criteria=str(args.get("acceptance_criteria") or ""),
        )
        return {"output": json.dumps(res, ensure_ascii=False)}

    oai = AsyncOpenAI(
        api_key=settings.openai_api_key or "not-set",
        base_url=settings.openai_base_url,
    )
    out_str, _ = await execute_tool(
        name=name,
        arguments_json=json.dumps(args, ensure_ascii=False),
        database=db,
        openai_client=oai,
        source=req.sender_name or "codex",
    )
    return {"output": out_str}


@app.post("/api/turns/{conv_id}/cancel", dependencies=[Depends(verify_auth)])
async def cancel_turn(conv_id: str) -> dict[str, bool]:
    return {"cancelled": cancel_active_turn(conv_id)}


# --- Upgraded Memory System ---


@app.get("/api/memories", dependencies=[Depends(verify_auth)])
async def list_memories(
    q: str | None = None,
    category: str | None = None,
    scope: str | None = None,
    visibility: str | None = None,
) -> list[dict[str, Any]]:
    allowed_vis = _parse_visibility_filter(visibility)
    return db.list_memories(
        category=category,
        query=q,
        scope=scope,
        allowed_visibilities=allowed_vis,
    )


@app.post("/api/memories", dependencies=[Depends(verify_auth)])
async def create_memory(req: CreateMemoryReq) -> dict[str, Any]:
    return db.add_memory(
        content=req.content,
        category=req.category,
        title=req.title,
        tags=req.tags,
        importance=req.importance,
        pinned=req.pinned,
        source="manual",
        memory_key=req.memory_key,
        scope=req.scope,
        visibility=req.visibility,
    )


@app.put("/api/memories/{memory_id}", dependencies=[Depends(verify_auth)])
async def update_memory(memory_id: str, req: UpdateMemoryReq) -> dict[str, Any]:
    updated = db.update_memory(
        memory_id=memory_id,
        title=req.title,
        content=req.content,
        category=req.category,
        tags=req.tags,
        importance=req.importance,
        pinned=req.pinned,
        memory_key=req.memory_key,
        scope=req.scope,
        visibility=req.visibility,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Memory not found")
    return updated


@app.delete("/api/memories/{memory_id}", dependencies=[Depends(verify_auth)])
async def delete_memory(memory_id: str) -> dict[str, bool]:
    if not db.delete_memory(memory_id):
        raise HTTPException(status_code=404, detail="Memory not found")
    return {"deleted": True}


@app.post("/api/memories/consolidate", dependencies=[Depends(verify_auth)])
async def trigger_memory_consolidation() -> dict[str, Any]:
    from app.automemory import consolidate_memories

    return await consolidate_memories(db)


@app.get("/api/team-events", dependencies=[Depends(verify_auth)])
async def list_team_events_api(
    project_id: str | None = None,
    limit: int = 20,
    visibility: str | None = None,
) -> list[dict[str, Any]]:
    raw_vis = (visibility or "").strip().lower()
    if raw_vis == "all":
        return db.list_team_events(
            limit=max(1, min(60, limit)),
            project_id=project_id,
            include_private=True,
        )
    allowed_vis = _parse_visibility_filter(visibility)
    return db.list_team_events(
        limit=max(1, min(60, limit)),
        project_id=project_id,
        allowed_visibilities=allowed_vis,
    )


# --- Proactive Heartbeat, Recurring Schedules & Notifications ---


@app.get("/api/proactive/status", dependencies=[Depends(verify_auth)])
async def proactive_status() -> dict[str, Any]:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    cfg = db.effective_config()
    try:
        tz = ZoneInfo(cfg.get("timezone") or settings.timezone)
    except Exception:
        tz = ZoneInfo("America/Toronto")
    now_local = datetime.now(tz)
    next_at = get_next_heartbeat_at(cfg)
    return {
        "enabled": cfg.get("proactive_enabled", "true").lower() in ("true", "1", "yes"),
        "base_minutes": int(cfg.get("proactive_base_minutes", "30")),
        "jitter_minutes": int(cfg.get("proactive_jitter_minutes", "12")),
        "quiet_start": cfg.get("proactive_quiet_start", "23:30"),
        "quiet_end": cfg.get("proactive_quiet_end", "08:00"),
        "timezone": cfg.get("timezone", "America/Toronto"),
        "in_quiet_hours": is_in_quiet_hours(cfg, now_local),
        "now_local": now_local.isoformat(),
        "next_heartbeat_at": next_at.isoformat(),
    }


@app.post("/api/proactive/trigger", dependencies=[Depends(verify_auth)])
async def trigger_proactive_now() -> dict[str, Any]:
    res = await run_heartbeat_tick(db, force=True)
    return {"ok": True, **(res or {})}


@app.get("/api/schedules", dependencies=[Depends(verify_auth)])
async def list_schedules() -> list[dict[str, Any]]:
    return db.list_schedules()


@app.post("/api/schedules", dependencies=[Depends(verify_auth)])
async def create_schedule(req: CreateScheduleReq) -> dict[str, Any]:
    sched = db.create_schedule(
        name=req.name,
        kind=req.kind,
        expr=req.expr,
        prompt=req.prompt,
        enabled=req.enabled,
        use_search=req.use_search,
    )
    reload_schedule_jobs()
    return sched


@app.put("/api/schedules/{sched_id}", dependencies=[Depends(verify_auth)])
async def update_schedule(sched_id: str, req: UpdateScheduleReq) -> dict[str, Any]:
    updated = db.update_schedule(
        sched_id=sched_id,
        name=req.name,
        kind=req.kind,
        expr=req.expr,
        prompt=req.prompt,
        enabled=req.enabled,
        use_search=req.use_search,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Schedule not found")
    reload_schedule_jobs()
    return updated


@app.delete("/api/schedules/{sched_id}", dependencies=[Depends(verify_auth)])
async def delete_schedule(sched_id: str) -> dict[str, bool]:
    if not db.delete_schedule(sched_id):
        raise HTTPException(status_code=404, detail="Schedule not found")
    reload_schedule_jobs()
    return {"deleted": True}


@app.post("/api/schedules/{sched_id}/trigger", dependencies=[Depends(verify_auth)])
async def trigger_schedule_now(sched_id: str) -> dict[str, Any]:
    res = await execute_schedule_by_id(sched_id)
    if res is None:
        raise HTTPException(status_code=404, detail="Schedule not found")
    return {"ok": True, **res}


@app.get("/api/notifications", dependencies=[Depends(verify_auth)])
async def list_notifications(
    unread_only: bool = False, limit: int = 30, since: str | None = None
) -> list[dict[str, Any]]:
    return db.list_notifications(unread_only=unread_only, limit=limit, since=since)


@app.post("/api/notifications/read", dependencies=[Depends(verify_auth)])
async def mark_notifications_read(req: MarkReadReq | None = None) -> dict[str, int]:
    ids = req.ids if req else None
    count = db.mark_notifications_read(ids=ids)
    return {"marked": count}


# --- Infrastructure Inspection & MCP Servers ---


@app.get("/api/infra/health", dependencies=[Depends(verify_auth)])
async def infra_health() -> dict[str, Any]:
    return await full_infra_health_report()


@app.get("/api/infra/docker", dependencies=[Depends(verify_auth)])
async def infra_docker() -> dict[str, Any]:
    return await list_docker_containers()


@app.get("/api/infra/docker/{container_name}/logs", dependencies=[Depends(verify_auth)])
async def infra_docker_logs(container_name: str, tail: int = 40) -> dict[str, Any]:
    return await get_docker_logs(container_name, tail=tail)


@app.get("/api/senmaas/cred/status", dependencies=[Depends(verify_auth)])
async def senmaas_cred_status_api() -> dict[str, Any]:
    return get_senmaas_cred_status()


@app.post("/api/senmaas/cred/renew", dependencies=[Depends(verify_auth)])
async def senmaas_cred_renew_api(req: SenmaasRenewReq) -> dict[str, Any]:
    return await renew_senmaas_cred(
        target=req.target,
        check=req.check,
        verify=req.verify,
        force=req.force,
        target_ip=req.target_ip,
        db_target=req.db_target,
    )


@app.get("/api/mcp/servers", dependencies=[Depends(verify_auth)])
async def list_mcp_servers() -> list[dict[str, Any]]:
    servers = db.list_mcp_servers()
    # Mask auth header in list response
    for s in servers:
        s["has_auth"] = bool(s.get("auth_header"))
        s["auth_header"] = ""
    return servers


@app.post("/api/mcp/servers", dependencies=[Depends(verify_auth)])
async def create_mcp_server(req: CreateMcpServerReq) -> dict[str, Any]:
    srv = db.create_mcp_server(
        name=req.name, url=req.url, auth_header=req.auth_header, enabled=req.enabled
    )
    srv["has_auth"] = bool(srv.get("auth_header"))
    srv["auth_header"] = ""
    return srv


@app.put("/api/mcp/servers/{server_id}", dependencies=[Depends(verify_auth)])
async def update_mcp_server(server_id: str, req: UpdateMcpServerReq) -> dict[str, Any]:
    srv = db.update_mcp_server(
        server_id=server_id,
        name=req.name,
        url=req.url,
        auth_header=req.auth_header,
        enabled=req.enabled,
    )
    if not srv:
        raise HTTPException(status_code=404, detail="MCP server not found")
    srv["has_auth"] = bool(srv.get("auth_header"))
    srv["auth_header"] = ""
    return srv


@app.post("/api/mcp/servers/{server_id}/sync", dependencies=[Depends(verify_auth)])
async def sync_mcp_server(server_id: str) -> dict[str, Any]:
    try:
        res = await sync_mcp_server_tools(db, server_id)
        if res.get("server"):
            res["server"]["has_auth"] = bool(res["server"].get("auth_header"))
            res["server"]["auth_header"] = ""
        return res
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/mcp/servers/{server_id}", dependencies=[Depends(verify_auth)])
async def delete_mcp_server(server_id: str) -> dict[str, bool]:
    if not db.delete_mcp_server(server_id):
        raise HTTPException(status_code=404, detail="MCP server not found")
    return {"deleted": True}


# --- Reminders & Subagent Tasks ---


@app.get("/api/reminders", dependencies=[Depends(verify_auth)])
async def list_reminders() -> list[dict[str, Any]]:
    return db.list_reminders()


@app.post("/api/reminders", dependencies=[Depends(verify_auth)])
async def create_reminder(req: CreateReminderReq) -> dict[str, Any]:
    return db.add_reminder(title=req.title, trigger_at=req.trigger_at, note=req.note)


@app.delete("/api/reminders/{reminder_id}", dependencies=[Depends(verify_auth)])
async def delete_reminder(reminder_id: str) -> dict[str, bool]:
    if not db.delete_reminder(reminder_id):
        raise HTTPException(status_code=404, detail="Reminder not found")
    return {"deleted": True}


@app.get("/api/tasks", dependencies=[Depends(verify_auth)])
@app.get("/api/subagents/tasks", dependencies=[Depends(verify_auth)])
async def list_tasks(limit: int = 35) -> list[dict[str, Any]]:
    return db.list_subagent_tasks(limit=max(1, min(100, limit)))


@app.post("/api/tasks", dependencies=[Depends(verify_auth)])
async def dispatch_task(req: DispatchTaskReq) -> dict[str, Any]:
    return launch_subagent_task(
        database=db,
        conversation_id=req.conversation_id,
        title=req.title,
        goal=req.goal,
    )


@app.delete("/api/tasks/{task_id}", dependencies=[Depends(verify_auth)])
async def delete_task(task_id: str) -> dict[str, bool]:
    if not db.delete_subagent_task(task_id):
        raise HTTPException(status_code=404, detail="Task not found")
    return {"deleted": True}


@app.post("/api/tasks/{task_id}/cancel", dependencies=[Depends(verify_auth)])
@app.post("/api/subagents/tasks/{task_id}/cancel", dependencies=[Depends(verify_auth)])
async def cancel_task_api(task_id: str) -> dict[str, Any]:
    return cancel_subagent_task(db, task_id=task_id)


@app.post("/api/subagents/tasks/{task_id}/retry-report", dependencies=[Depends(verify_auth)])
async def retry_subagent_task_report_api(task_id: str) -> dict[str, Any]:
    task = db.get_subagent_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return await subagents_mod.retry_task_report(db, task_id)


@app.post("/api/subagents/tasks/{task_id}/instructions", dependencies=[Depends(verify_auth)])
async def add_subagent_task_instruction_api(
    task_id: str,
    req: TaskInstructionReq,
) -> dict[str, Any]:
    clean_content = (req.content or "").strip()
    if not clean_content:
        raise HTTPException(status_code=400, detail="Instruction content cannot be empty")
    task = db.get_subagent_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return subagents_mod.send_message_to_subagent(
        database=db,
        conversation_id=task.get("source_conv_id")
        or task.get("conversation_id")
        or "yuki-master",
        session_id=task.get("session_id") or "",
        message=clean_content,
        task_id=task_id,
        sender=(req.sender or "user").strip() or "user",
        intent=(req.intent or "").strip(),
    )


@app.get("/api/subagents/tasks/{task_id}/instructions", dependencies=[Depends(verify_auth)])
async def list_subagent_task_instructions_api(
    task_id: str,
    after_version: int = 0,
) -> dict[str, Any]:
    return {"instructions": db.list_task_instructions(task_id, after_version=after_version)}


@app.get("/api/subagents/tasks/{task_id}/receipts", dependencies=[Depends(verify_auth)])
async def list_subagent_task_receipts_api(
    task_id: str,
    limit: int = 50,
) -> dict[str, Any]:
    return {"receipts": db.list_action_receipts(task_id=task_id, limit=max(1, min(200, limit)))}


@app.get("/api/subagent/sessions", dependencies=[Depends(verify_auth)])
async def list_subagent_sessions_api(project_id: str | None = None) -> dict[str, Any]:
    return get_subagent_status_snapshot(db, project_id=project_id or "")


@app.get("/api/events", dependencies=[Depends(verify_auth)])
async def subscribe_events() -> StreamingResponse:
    return StreamingResponse(
        sse_event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/audio/transcribe", dependencies=[Depends(verify_auth)])
async def transcribe_audio(file: UploadFile = File(...)) -> dict[str, str]:
    client = AsyncOpenAI(
        api_key=settings.openai_api_key or "not-set",
        base_url=settings.openai_base_url,
    )
    data = await file.read()
    resp = await client.audio.transcriptions.create(
        model=settings.stt_model,
        file=(file.filename or "audio.m4a", data),
    )
    return {"text": resp.text}


@app.post("/api/audio/speech", dependencies=[Depends(verify_auth)])
async def synthesize_speech(req: SpeechReq) -> Response:
    client = AsyncOpenAI(
        api_key=settings.openai_api_key or "not-set",
        base_url=settings.openai_base_url,
    )
    resp = await client.audio.speech.create(
        model=settings.tts_model,
        voice=req.voice or settings.tts_voice,
        input=req.text,
    )
    return Response(content=resp.content, media_type="audio/mpeg")
