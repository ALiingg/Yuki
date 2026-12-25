"""Server-side decoupled chat turn runner.

Runs every `/api/chat/stream` turn inside an independent asyncio.Task on 10400 so
closing the Desktop/Android client or dropping Wi-Fi NEVER aborts Yuki or any
worker bot mid-flight. Clients can also re-attach to live in-flight turns via
`GET /api/turns/active` + `/api/events` SSE, and explicitly stop a turn via
`POST /api/turns/{conversation_id}/cancel`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator

from .agent import stream_chat_turn
from .codex_runtime import persist_data_url_image
from .db import Database
from .privacy import (
    classify_sensitivity,
    max_sensitivity,
    redact_for_notification,
    redact_for_voice,
    resolve_conversation_visibility,
    safe_fallback_summary,
)
from .subagents import event_bus

logger = logging.getLogger(__name__)


@dataclass
class ActiveTurn:
    turn_id: str
    conversation_id: str
    message_id: str
    status: str | None = None
    content: str = ""
    tool_events: list[str] = field(default_factory=list)
    image_url: str | None = None
    sender_id: str = ""
    sender_name: str = ""
    sender_avatar: str = ""
    sender_role: str = ""
    visibility: str = "private"
    sensitivity: str = "normal"
    started_at: float = field(default_factory=time.time)
    done: bool = False
    replaced: bool = False
    subscribers: list[asyncio.Queue[str | None]] = field(default_factory=list)
    steer_queue: asyncio.Queue[dict[str, Any] | None] = field(default_factory=asyncio.Queue)
    task: asyncio.Task[Any] | None = None

    def snapshot(self) -> dict[str, Any]:
        snap_content = (
            safe_fallback_summary(sensitivity=self.sensitivity, visibility=self.visibility)
            if self.sensitivity == "sensitive"
            else self.content
        )
        return {
            "turn_id": self.turn_id,
            "conversation_id": self.conversation_id,
            "message_id": self.message_id,
            "status": self.status,
            "content": snap_content,
            "tool_events": list(self.tool_events),
            "image_url": self.image_url,
            "sender_id": self.sender_id,
            "sender_name": self.sender_name,
            "sender_avatar": self.sender_avatar,
            "sender_role": self.sender_role,
            "visibility": self.visibility,
            "sensitivity": self.sensitivity,
            "started_at": self.started_at,
        }


# Keyed by conversation_id (or temporary turn_id until meta resolves conversation_id)
_ACTIVE_TURNS: dict[str, ActiveTurn] = {}


def list_active_turns() -> list[dict[str, Any]]:
    return [t.snapshot() for t in _ACTIVE_TURNS.values() if not t.done and t.conversation_id]


def cancel_active_turn(conversation_id: str) -> bool:
    turn = _ACTIVE_TURNS.get(conversation_id)
    if not turn or turn.done:
        return False
    if turn.task and not turn.task.done():
        turn.task.cancel()
        return True
    return False


async def steer_active_turn(
    *,
    database: Database,
    conversation_id: str,
    user_message: str,
    image_base64: str | None = None,
    attachments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Inject a live user steer message into a running turn WITHOUT interrupting or wiping its trace."""
    turn = _ACTIVE_TURNS.get(conversation_id)
    if not turn or turn.done:
        return {"steered": False, "reason": "no_active_turn"}

    att_list = attachments or []
    display_content = user_message.strip()
    att_ctx = ""
    if att_list:
        summary_lines = []
        detail_blocks = []
        for att in att_list:
            fname = str(att.get("filename") or "file")
            rel_p = str(att.get("path") or "")
            abs_p = str(att.get("abs_path") or (f"/app/workspace/{rel_p}" if rel_p else ""))
            sz = int(att.get("size") or 0)
            sz_str = f"{sz / 1024:.1f} KB" if sz >= 1024 else f"{sz} B"
            summary_lines.append(f"📎 {fname} ({sz_str}) -> {rel_p}")
            detail_blocks.append(f"### 上传文件：{fname}\n- 容器绝对路径：`{abs_p}`\n")
        if "📎 " not in display_content:
            display_content = f"{display_content}\n\n" + "\n".join(summary_lines)
        att_ctx = "\n\n【用户追加上传的文件】\n" + "\n".join(detail_blocks)

    img_data_url = (
        image_base64
        if (image_base64 and image_base64.startswith("data:"))
        else (f"data:image/jpeg;base64,{image_base64}" if image_base64 else None)
    )
    full_prompt = user_message.strip() + att_ctx

    loop = asyncio.get_running_loop()
    ack: asyncio.Future[bool] = loop.create_future()
    await turn.steer_queue.put(
        {
            "prompt": full_prompt,
            "display": user_message.strip(),
            "image_data_url": img_data_url,
            "ack": ack,
        }
    )
    try:
        accepted = bool(await asyncio.wait_for(ack, timeout=6.0))
    except Exception:
        accepted = False

    if not accepted:
        return {"steered": False, "reason": "steer_not_accepted"}

    stored_img_url = img_data_url
    if img_data_url:
        persisted = persist_data_url_image(img_data_url, prefix="steer_img")
        if persisted and persisted.get("url"):
            stored_img_url = persisted["url"]

    saved_user = database.add_message(
        conversation_id=conversation_id,
        role="user",
        content=display_content,
        image_url=stored_img_url,
        sender_id="user",
        sender_name="你",
    )
    return {
        "steered": True,
        "conversation_id": conversation_id,
        "message_id": turn.message_id,
        "user_message": saved_user,
    }


def _parse_sse_frame(frame: str) -> tuple[str, dict[str, Any] | None]:
    ev_name = ""
    data_str = ""
    for line in frame.splitlines():
        if line.startswith("event:"):
            ev_name = line[6:].strip()
        elif line.startswith("data:"):
            data_str = line[5:].strip()
    if not ev_name or not data_str:
        return ev_name, None
    try:
        return ev_name, json.loads(data_str)
    except Exception:
        return ev_name, None


def _fanout(turn: ActiveTurn, frame: str | None) -> None:
    for q in list(turn.subscribers):
        try:
            q.put_nowait(frame)
        except Exception:
            pass


def start_detached_chat_turn(
    *,
    database: Database,
    conversation_id: str | None,
    user_message: str,
    from_dingtalk: bool = False,
    persona_id: str = "grok",
    image_base64: str | None = None,
    attachments: list[dict[str, Any]] | None = None,
    model_override: str | None = None,
    enable_search: bool = True,
    reasoning_effort_override: str | None = None,
) -> tuple[ActiveTurn, asyncio.Queue[str | None]]:
    """Spawn a client-independent chat turn task and return (ActiveTurn, subscriber_queue)."""
    turn_id = uuid.uuid4().hex
    message_id = uuid.uuid4().hex
    initial_key = conversation_id or f"pending-{turn_id}"

    # Cancel any stale in-flight turn for the exact same conversation when user sends a new prompt
    if conversation_id and conversation_id in _ACTIVE_TURNS:
        old = _ACTIVE_TURNS[conversation_id]
        old.replaced = True
        old.done = True
        if old.task and not old.task.done():
            old.task.cancel()

    q: asyncio.Queue[str | None] = asyncio.Queue()
    init_conv = database.get_conversation(conversation_id) if conversation_id else None
    init_vis = resolve_conversation_visibility(init_conv, from_dingtalk=from_dingtalk)
    init_sens = classify_sensitivity(user_message)
    turn = ActiveTurn(
        turn_id=turn_id,
        conversation_id=conversation_id or "",
        message_id=message_id,
        visibility=init_vis,
        sensitivity=init_sens,
        subscribers=[q],
    )
    _ACTIVE_TURNS[initial_key] = turn

    async def _run() -> None:
        current_key = initial_key
        published_start = False
        worker = None
        try:
            if from_dingtalk and conversation_id:
                info = database.get_conversation(conversation_id)
                if info and info.get("session_id") == "senmaas-ops":
                    worker = database.update_conversation(conversation_id, bot_status="running")
                    event_bus.publish("bot_updated", {"bot": worker})

            gen = stream_chat_turn(
                database=database,
                conversation_id=conversation_id,
                user_message=user_message,
                from_dingtalk=from_dingtalk,
                persona_id=persona_id,
                image_base64=image_base64,
                attachments=attachments,
                model_override=model_override,
                enable_search=enable_search,
                reasoning_effort_override=reasoning_effort_override,
                message_id=message_id,
                steer_queue=turn.steer_queue,
            )
            async for frame in gen:
                _fanout(turn, frame)
                ev_name, payload = _parse_sse_frame(frame)
                if not payload:
                    continue

                if ev_name == "meta":
                    real_cid = str(payload.get("conversation_id") or "").strip()
                    is_group_meta = bool(payload.get("is_group"))
                    if real_cid:
                        if current_key != real_cid:
                            if _ACTIVE_TURNS.get(current_key) is turn:
                                _ACTIVE_TURNS.pop(current_key, None)
                            current_key = real_cid
                            turn.conversation_id = real_cid
                            _ACTIVE_TURNS[real_cid] = turn
                        if not published_start and not is_group_meta:
                            published_start = True
                            event_bus.publish(
                                "takeover_start",
                                {
                                    "conversation_id": real_cid,
                                    "message_id": message_id,
                                    "status": turn.status or "正在思考…",
                                    "source": "chat_turn",
                                },
                            )
                elif ev_name == "speaker_start":
                    sp_mid = str(payload.get("message_id") or message_id)
                    sp_sid = str(payload.get("sender_id") or "")
                    sp_name = str(payload.get("sender_name") or "")
                    sp_avatar = str(payload.get("sender_avatar") or "")
                    sp_role = str(payload.get("sender_role") or "")
                    sp_status = str(payload.get("status") or f"{sp_name} 正在思考…")
                    turn.message_id = sp_mid
                    turn.sender_id = sp_sid
                    turn.sender_name = sp_name
                    turn.sender_avatar = sp_avatar
                    turn.sender_role = sp_role
                    turn.status = sp_status
                    turn.content = ""
                    turn.tool_events = []
                    if turn.conversation_id:
                        event_bus.publish(
                            "takeover_start",
                            {
                                "conversation_id": turn.conversation_id,
                                "message_id": sp_mid,
                                "status": sp_status,
                                "sender_id": sp_sid,
                                "sender_name": sp_name,
                                "sender_avatar": sp_avatar,
                                "sender_role": sp_role,
                                "source": "group_chat",
                            },
                        )
                elif ev_name == "speaker_done":
                    sp_msg = payload.get("message")
                    sp_mid = str((sp_msg or {}).get("id") or turn.message_id)
                    if turn.conversation_id and sp_msg:
                        sp_content = str((sp_msg or {}).get("content") or "")
                        sp_sens = max_sensitivity(
                            turn.sensitivity,
                            classify_sensitivity(sp_content),
                        )
                        broadcast_sp = (
                            {
                                **sp_msg,
                                "content": safe_fallback_summary(
                                    sensitivity=sp_sens, visibility=turn.visibility
                                ),
                            }
                            if (sp_sens == "sensitive" and isinstance(sp_msg, dict))
                            else sp_msg
                        )
                        event_bus.publish(
                            "turn_done",
                            {
                                "conversation_id": turn.conversation_id,
                                "message_id": sp_mid,
                                "message": broadcast_sp,
                                "spoken_summary": redact_for_voice(sp_content[:200], sensitivity=sp_sens),
                                "visibility": turn.visibility,
                                "sensitivity": sp_sens,
                                "group_speaker_done": True,
                            },
                        )
                elif ev_name == "status":
                    st = str(payload.get("text") or "").strip()
                    st_mid = str(payload.get("message_id") or turn.message_id)
                    if st:
                        st_sens = classify_sensitivity(st)
                        safe_st = (
                            "正在执行受限核查…"
                            if st_sens == "sensitive"
                            else st
                        )
                        turn.status = safe_st
                        turn.tool_events.append(safe_st)
                        if turn.conversation_id:
                            event_bus.publish(
                                "takeover_start",
                                {
                                    "conversation_id": turn.conversation_id,
                                    "message_id": st_mid,
                                    "status": safe_st,
                                    "sender_id": str(payload.get("sender_id") or turn.sender_id),
                                    "sender_name": str(payload.get("sender_name") or turn.sender_name),
                                    "sender_avatar": str(payload.get("sender_avatar") or turn.sender_avatar),
                                    "sender_role": str(payload.get("sender_role") or turn.sender_role),
                                    "source": "chat_turn",
                                },
                            )
                elif ev_name == "delta":
                    chunk = str(payload.get("text") or "")
                    d_mid = str(payload.get("message_id") or turn.message_id)
                    if chunk:
                        turn.status = None
                        turn.content += chunk
                        turn.sensitivity = max_sensitivity(
                            turn.sensitivity,
                            classify_sensitivity(turn.content),
                        )
                        # Never broadcast raw sensitive plaintext chunks over the global SSE bus
                        if turn.conversation_id and turn.sensitivity != "sensitive":
                            event_bus.publish(
                                "takeover_delta",
                                {
                                    "conversation_id": turn.conversation_id,
                                    "message_id": d_mid,
                                    "delta": chunk,
                                },
                            )
                elif ev_name == "image":
                    url = payload.get("url")
                    if url:
                        turn.image_url = str(url)
                elif ev_name == "done":
                    saved_msg = payload.get("message")
                    if turn.conversation_id:
                        reply_notif = None
                        reply_txt = str((saved_msg or {}).get("content") or turn.content or "").strip()
                        conv_info = database.get_conversation(turn.conversation_id) or {}
                        conv_vis = resolve_conversation_visibility(conv_info, from_dingtalk=from_dingtalk)
                        turn.visibility = conv_vis
                        turn_sens = max_sensitivity(
                            turn.sensitivity,
                            classify_sensitivity(user_message),
                            classify_sensitivity(reply_txt),
                        )
                        turn.sensitivity = turn_sens
                        spoken_summary = redact_for_voice(reply_txt[:200], sensitivity=turn_sens) if reply_txt else ""
                        if reply_txt:
                            try:
                                bot_title = str(conv_info.get("title") or "Yuki").strip() or "Yuki"
                                sender_prefix = (
                                    f"{saved_msg.get('sender_name')}: "
                                    if conv_info.get("kind") == "group" and isinstance(saved_msg, dict) and saved_msg.get("sender_name")
                                    else ""
                                )
                                notif_title = bot_title if conv_info.get("kind") == "group" else f"{bot_title} 回复了你"
                                safe_title, safe_body = redact_for_notification(
                                    notif_title,
                                    (sender_prefix + reply_txt)[:240],
                                    sensitivity=turn_sens,
                                    target_visibility=conv_vis,
                                )
                                reply_notif = database.add_notification(
                                    title=safe_title,
                                    body=safe_body,
                                    kind="reply",
                                    conversation_id=turn.conversation_id,
                                    visibility=conv_vis,
                                    sensitivity=turn_sens,
                                )
                            except Exception:
                                reply_notif = None
                        broadcast_msg = (
                            {
                                **saved_msg,
                                "content": safe_fallback_summary(
                                    sensitivity=turn_sens, visibility=conv_vis
                                ),
                            }
                            if (turn_sens == "sensitive" and isinstance(saved_msg, dict))
                            else saved_msg
                        )
                        event_bus.publish(
                            "turn_done",
                            {
                                "conversation_id": turn.conversation_id,
                                "message_id": str((saved_msg or {}).get("id") or turn.message_id),
                                "message": broadcast_msg,
                                "notification": reply_notif,
                                "spoken_summary": spoken_summary,
                                "visibility": conv_vis,
                                "sensitivity": turn_sens,
                            },
                        )
                elif ev_name == "error":
                    if turn.conversation_id:
                        event_bus.publish(
                            "turn_done",
                            {
                                "conversation_id": turn.conversation_id,
                                "message_id": message_id,
                                "message": None,
                                "error": payload.get("message"),
                            },
                        )
        except asyncio.CancelledError:
            # Explicit user cancel via POST /api/turns/{conv_id}/cancel:
            # ALWAYS preserve partial reply AND/OR accumulated thinking/tool_events so traces never vanish!
            partial = turn.content.strip()
            saved_partial = None
            if (partial or turn.tool_events or turn.image_url) and turn.conversation_id and database.get_conversation(turn.conversation_id):
                try:
                    saved_partial = database.add_message(
                        conversation_id=turn.conversation_id,
                        role="assistant",
                        content=partial or "（已中止，以上为已执行的思考与工具调用记录）",
                        image_url=turn.image_url,
                        tool_events=turn.tool_events,
                        message_id=message_id,
                    )
                except Exception:
                    pass
            if turn.conversation_id and not turn.replaced:
                cancel_sens = max_sensitivity(
                    turn.sensitivity,
                    classify_sensitivity(partial),
                )
                broadcast_partial = (
                    {
                        **saved_partial,
                        "content": safe_fallback_summary(
                            sensitivity=cancel_sens, visibility=turn.visibility
                        ),
                    }
                    if (cancel_sens == "sensitive" and isinstance(saved_partial, dict))
                    else saved_partial
                )
                event_bus.publish(
                    "turn_done",
                    {
                        "conversation_id": turn.conversation_id,
                        "message_id": message_id,
                        "message": broadcast_partial,
                        "cancelled": True,
                        "visibility": turn.visibility,
                        "sensitivity": cancel_sens,
                    },
                )
            raise
        except Exception as exc:
            logger.exception("Detached chat turn %s crashed: %s", turn_id, exc)
            err_frame = f"event: error\ndata: {json.dumps({'message': str(exc)}, ensure_ascii=False)}\n\n"
            _fanout(turn, err_frame)
            if turn.conversation_id and not turn.replaced:
                event_bus.publish(
                    "turn_done",
                    {
                        "conversation_id": turn.conversation_id,
                        "message_id": message_id,
                        "message": None,
                        "error": str(exc),
                    },
                )
        finally:
            turn.done = True
            while not turn.steer_queue.empty():
                try:
                    pending_req = turn.steer_queue.get_nowait()
                    if isinstance(pending_req, dict):
                        ack_fut = pending_req.get("ack")
                        if ack_fut and not ack_fut.done():
                            ack_fut.set_result(False)
                except Exception:
                    break
            _fanout(turn, None)
            if _ACTIVE_TURNS.get(current_key) is turn:
                _ACTIVE_TURNS.pop(current_key, None)
                if worker:
                    from .subagents import get_subagent_status_snapshot
                    session = get_subagent_status_snapshot(database, session_id="senmaas-ops").get("session") or {}
                    if not session.get("active_task_id"):
                        info = database.update_conversation(current_key, bot_status="idle")
                        event_bus.publish("bot_updated", {"bot": info})

    turn.task = asyncio.create_task(_run())
    return turn, q


async def stream_detached_response(
    turn: ActiveTurn,
    queue: asyncio.Queue[str | None],
) -> AsyncGenerator[str, None]:
    """Yield SSE frames to an HTTP client without cancelling `turn.task` on disconnect."""
    try:
        while True:
            try:
                frame = await asyncio.wait_for(queue.get(), timeout=12.0)
            except asyncio.TimeoutError:
                if turn.done:
                    break
                # Keep mobile Wi-Fi/5G & proxy connections alive during long tool/SSH calls
                yield ": keepalive\n\n"
                continue
            if frame is None:
                break
            yield frame
    finally:
        # Detach this HTTP client ONLY; `turn.task` continues running to completion on 10400!
        if queue in turn.subscribers:
            turn.subscribers.remove(queue)
