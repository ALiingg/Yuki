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
from .db import Database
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
    started_at: float = field(default_factory=time.time)
    done: bool = False
    replaced: bool = False
    subscribers: list[asyncio.Queue[str | None]] = field(default_factory=list)
    task: asyncio.Task[Any] | None = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "conversation_id": self.conversation_id,
            "message_id": self.message_id,
            "status": self.status,
            "content": self.content,
            "tool_events": list(self.tool_events),
            "image_url": self.image_url,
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
    turn = ActiveTurn(
        turn_id=turn_id,
        conversation_id=conversation_id or "",
        message_id=message_id,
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
            )
            async for frame in gen:
                _fanout(turn, frame)
                ev_name, payload = _parse_sse_frame(frame)
                if not payload:
                    continue

                if ev_name == "meta":
                    real_cid = str(payload.get("conversation_id") or "").strip()
                    if real_cid:
                        if current_key != real_cid:
                            if _ACTIVE_TURNS.get(current_key) is turn:
                                _ACTIVE_TURNS.pop(current_key, None)
                            current_key = real_cid
                            turn.conversation_id = real_cid
                            _ACTIVE_TURNS[real_cid] = turn
                        if not published_start:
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
                elif ev_name == "status":
                    st = str(payload.get("text") or "").strip()
                    if st:
                        turn.status = st
                        turn.tool_events.append(st)
                        if turn.conversation_id:
                            event_bus.publish(
                                "takeover_start",
                                {
                                    "conversation_id": turn.conversation_id,
                                    "message_id": message_id,
                                    "status": st,
                                    "source": "chat_turn",
                                },
                            )
                elif ev_name == "delta":
                    chunk = str(payload.get("text") or "")
                    if chunk:
                        turn.status = None
                        turn.content += chunk
                        if turn.conversation_id:
                            event_bus.publish(
                                "takeover_delta",
                                {
                                    "conversation_id": turn.conversation_id,
                                    "message_id": message_id,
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
                        if reply_txt:
                            try:
                                conv_info = database.get_conversation(turn.conversation_id) or {}
                                bot_title = str(conv_info.get("title") or "Yuki").strip() or "Yuki"
                                reply_notif = database.add_notification(
                                    title=f"{bot_title} 回复了你",
                                    body=reply_txt[:240],
                                    kind="reply",
                                    conversation_id=turn.conversation_id,
                                )
                            except Exception:
                                reply_notif = None
                        event_bus.publish(
                            "turn_done",
                            {
                                "conversation_id": turn.conversation_id,
                                "message_id": message_id,
                                "message": saved_msg,
                                "notification": reply_notif,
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
            # Explicit user cancel via POST /api/turns/{conv_id}/cancel: save partial reply if any
            partial = turn.content.strip()
            saved_partial = None
            if partial and turn.conversation_id and database.get_conversation(turn.conversation_id):
                try:
                    saved_partial = database.add_message(
                        conversation_id=turn.conversation_id,
                        role="assistant",
                        content=partial,
                        image_url=turn.image_url,
                        tool_events=turn.tool_events,
                        message_id=message_id,
                    )
                except Exception:
                    pass
            if turn.conversation_id and not turn.replaced:
                event_bus.publish(
                    "turn_done",
                    {
                        "conversation_id": turn.conversation_id,
                        "message_id": message_id,
                        "message": saved_partial,
                        "cancelled": True,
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
