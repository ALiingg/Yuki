import logging
import random
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from openai import AsyncOpenAI, BadRequestError

from app.config import settings
from app.db import Database
from app.personas import get_persona
from app.privacy import (
    classify_sensitivity,
    redact_for_channel,
    redact_for_notification,
    redact_for_voice,
)
from app.subagents import event_bus
from app.tools import run_web_search
from app.workspace import workspace

logger = logging.getLogger("mygrok.proactive")

HEARTBEAT_SEEDS_MORNING = [
    "结合多伦多早上的感觉和用户最近的记忆/聊过的话题，轻声问候一句，简短自然 1~2 句。",
    "像刚泡好热茶的朋友一样顺口问问他今天打算先忙什么，别说教，温柔俏皮 1~2 句。",
]

HEARTBEAT_SEEDS_DAYTIME = [
    "顺着最近和用户聊过的内容，自然地轻声问一句近况或进展（前提是别问已经正在做或刚做完的事），像贴心朋友突然想到他一样。",
    "轻轻提醒用户喝一口温水、活动一下肩膀和眼睛，带一点温柔俏皮的关心，1~2 句即可。",
    "结合用户的长期记忆和爱好，自然抛一个轻松有趣的小话题或温柔鼓励，1~2 句。",
]

HEARTBEAT_SEEDS_EVENING = [
    "现在是晚上，结合多伦多夜色和今天他忙的事，温柔关心一句忙完没有、别太累着自己，1~2 句。",
    "像窝在暖灯下的朋友随口打个招呼，问问晚饭吃了什么或今晚打算怎么放松，不要提“摸鱼”之类白天的话，1~2 句。",
]


def _pick_time_aware_seed(now_local: datetime) -> str:
    h = now_local.hour
    if h < 11:
        return random.choice(HEARTBEAT_SEEDS_MORNING)
    if h < 18:
        return random.choice(HEARTBEAT_SEEDS_DAYTIME)
    return random.choice(HEARTBEAT_SEEDS_EVENING)


def _seconds_since_iso(ts: str) -> float | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        now = datetime.now(dt.tzinfo)
        return max(0.0, (now - dt).total_seconds())
    except Exception:
        return None


def _is_proactive_msg(msg: dict[str, Any]) -> bool:
    if msg.get("role") != "assistant":
        return False
    events = msg.get("tool_events") or []
    return any(isinstance(e, str) and ("Yuki 主动找你" in e or "定时" in e) for e in events)


def _has_active_work(database: Database) -> bool:
    """Return True if ANY chat turn or background subagent is currently running."""
    try:
        from app.turn_runner import list_active_turns

        if list_active_turns():
            return True
    except Exception:
        pass
    try:
        tasks = database.list_subagent_tasks(limit=15)
        if any(t.get("status") in ("running", "queued") for t in tasks):
            return True
    except Exception:
        pass
    return False


def _should_skip_heartbeat(database: Database, now_local: datetime) -> str | None:
    """Smart context-aware gate: returns a skip reason string if now is a bad time to interrupt."""
    # 1. Never fire while Yuki or any bot/subagent is actively running
    if _has_active_work(database):
        return "active_turn_or_subagent"

    # 2. After 22:35 local time, goodnight schedule owns the night — no random heartbeats
    if now_local.hour == 22 and now_local.minute >= 35:
        return "post_goodnight_window"

    # 3. Respect recent chat activity across ALL conversations (cooldown: 25 min)
    convs = database.list_conversations(limit=10)
    for c in convs:
        age = _seconds_since_iso(str(c.get("updated_at") or ""))
        if age is not None and age < 25 * 60:
            return f"recent_chat_activity ({int(age)}s ago)"

    # 4. Respect recent proactive / scheduled notifications (cooldown: 45 min)
    recent_notifs = database.list_notifications(limit=3)
    for n in recent_notifs:
        if n.get("kind") in ("heartbeat", "schedule", "proactive"):
            age = _seconds_since_iso(str(n.get("created_at") or ""))
            if age is not None and age < 45 * 60:
                return f"recent_proactive_notif ({int(age)}s ago)"

    # 5. Anti-spam: if the user hasn't replied to the last 2 proactive messages, stay quiet
    master = database.get_master_bot()
    tail = database.list_messages(master["id"], limit=4)
    unanswered_proactive = 0
    for m in reversed(tail):
        if m.get("role") == "user":
            break
        if _is_proactive_msg(m):
            unanswered_proactive += 1
    if unanswered_proactive >= 2:
        return "unanswered_proactive_backoff"

    return None

# Runtime state for randomized next heartbeat timestamp (UTC ISO)
_next_heartbeat_at: datetime | None = None


def _parse_hhmm(val: str, fallback: tuple[int, int]) -> tuple[int, int]:
    try:
        h, m = val.strip().split(":")
        return int(h) % 24, int(m) % 60
    except Exception:
        return fallback


def is_in_quiet_hours(cfg: dict[str, str], now_local: datetime) -> bool:
    sh, sm = _parse_hhmm(cfg.get("proactive_quiet_start", "23:30"), (23, 30))
    eh, em = _parse_hhmm(cfg.get("proactive_quiet_end", "08:00"), (8, 0))
    cur = now_local.hour * 60 + now_local.minute
    start = sh * 60 + sm
    end = eh * 60 + em
    if start == end:
        return False
    if start < end:
        return start <= cur < end
    # Overnight window (e.g. 23:30 -> 08:00)
    return cur >= start or cur < end


def schedule_next_random_heartbeat(cfg: dict[str, str]) -> datetime:
    global _next_heartbeat_at
    try:
        base = max(5, int(cfg.get("proactive_base_minutes", "30")))
    except ValueError:
        base = 30
    try:
        jitter = max(0, int(cfg.get("proactive_jitter_minutes", "12")))
    except ValueError:
        jitter = 12

    low = max(5, base - jitter)
    high = max(low + 1, base + jitter)
    delay_mins = random.uniform(low, high)
    try:
        tz = ZoneInfo(cfg.get("timezone") or settings.timezone)
    except Exception:
        tz = ZoneInfo("America/Toronto")
    _next_heartbeat_at = datetime.now(tz) + timedelta(minutes=delay_mins)
    logger.info(
        "Next Yuki proactive heartbeat scheduled in %.1f min at %s",
        delay_mins,
        _next_heartbeat_at.isoformat(),
    )
    return _next_heartbeat_at


def get_next_heartbeat_at(cfg: dict[str, str]) -> datetime:
    global _next_heartbeat_at
    if _next_heartbeat_at is None:
        return schedule_next_random_heartbeat(cfg)
    return _next_heartbeat_at


async def push_ntfy(cfg: dict[str, str], title: str, body: str) -> None:
    ntfy_url = cfg.get("ntfy_url", "").strip()
    ntfy_topic = cfg.get("ntfy_topic", "").strip()
    if not ntfy_url or not ntfy_topic:
        return
    safe_title, safe_body = redact_for_notification(
        title,
        body,
        target_visibility="external",
    )
    url = f"{ntfy_url.rstrip('/')}/{ntfy_topic.lstrip('/')}"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            await client.post(
                url,
                content=safe_body.encode("utf-8"),
                headers={"Title": safe_title.encode("utf-8").decode("latin-1", "ignore")},
            )
    except Exception as exc:
        logger.warning("ntfy push failed: %s", exc)


def build_proactive_prompt_context(
    database: Database,
    *,
    conv_id: str,
    now_local: str,
    search_context: str = "",
) -> tuple[str, str]:
    """Build privacy-filtered proactive system prompt and return (system_prompt, last_msg_id_before)."""
    recent_msgs = database.list_messages(conv_id, limit=8)
    last_msg_id_before = recent_msgs[-1]["id"] if recent_msgs else ""
    recent_chat_text = "\n".join(
        f"{'用户' if m['role'] == 'user' else 'Yuki'}：{m['content'][:160]}"
        for m in recent_msgs
        if classify_sensitivity(str(m.get("content") or "")) == "normal"
    )

    recent_events = database.list_team_events(
        limit=6,
        allowed_visibilities=["team", "shared"],
        exclude_sensitive=True,
    )
    team_events_text = "\n".join(
        f"- [{e.get('bot_name', 'Yuki')}] {e.get('summary', '')[:140]}"
        for e in recent_events
        if classify_sensitivity(str(e.get("summary") or "")) == "normal"
    )

    recent_notifs = database.list_notifications(limit=4)
    recent_proactive_text = "\n".join(
        f"- [{n['created_at'][:16]}] {n['body'][:120]}"
        for n in recent_notifs
        if str(n.get("sensitivity") or "normal").lower() == "normal"
        and classify_sensitivity(f"{n.get('title', '')}\n{n.get('body', '')}") == "normal"
    )

    memories = database.list_memories(
        limit=12,
        allowed_visibilities=["team", "shared"],
        exclude_sensitive=True,
    )
    safe_memories = [
        m
        for m in memories
        if classify_sensitivity(f"{m.get('title', '')}\n{m.get('content', '')}") == "normal"
    ]
    mem_text = "\n".join(
        f"- {'📌' if m.get('pinned') else ''}{m['content']}" for m in safe_memories[:8]
    )

    persona = get_persona("grok")
    raw_ws_snippet = workspace.get_context_snippet(max_chars=900)
    ws_safe_lines = [
        redact_for_channel(line, target_visibility="shared")
        for line in raw_ws_snippet.splitlines()
        if classify_sensitivity(line) == "normal"
    ]
    ws_snippet = "\n".join(ws_safe_lines).strip()

    system_prompt = (
        f"{persona.system_prompt}\n\n"
        f"现在是你主动给用户发消息的时刻。请只输出你要发给用户的自然短消息本身（1~2句，像手机上亲近的人随手发来的微信），"
        f"不要加任何前缀、引号、标题或解释，不要重复刚刚发过的内容，也不要反问用户“还要不要做”刚才已经正在执行或刚结束的事。\n"
        f"当前多伦多时间：{now_local}\n"
        + (f"\n【Yuki 灵魂与用户档案】\n{ws_snippet}" if ws_snippet else "")
        + (f"\n\n【已知记忆】\n{mem_text}" if mem_text else "")
        + (f"\n\n【全队最新动态】\n{team_events_text}" if team_events_text else "")
        + (f"\n\n【最近对话片段】\n{recent_chat_text}" if recent_chat_text else "")
        + (f"\n\n【你最近已主动发过的消息（请换个角度避免重复）】\n{recent_proactive_text}" if recent_proactive_text else "")
        + search_context
    )
    return system_prompt, last_msg_id_before


async def generate_and_deliver_proactive_message(
    database: Database,
    title: str,
    instruction: str,
    kind: str = "heartbeat",
    use_search: bool = False,
) -> dict[str, Any]:
    cfg = database.effective_config()
    try:
        tz = ZoneInfo(cfg.get("timezone") or settings.timezone)
    except Exception:
        tz = ZoneInfo("America/Toronto")
    now_local = datetime.now(tz).strftime("%Y-%m-%d %H:%M (%A) %Z")

    # Always deliver Yuki's companion messages into Yuki Master conversation (never a worker or group)
    master = database.get_master_bot()
    conv_id = master["id"]

    search_context = ""
    if use_search:
        try:
            res = await run_web_search(
                "Toronto weather today forecast",
                max_results=4,
                searxng_url=cfg.get("searxng_url", ""),
            )
            snippets = [
                f"- {r.get('title', '')}: {r.get('snippet', '')}"
                for r in res.get("results", [])[:4]
            ]
            if snippets:
                search_context = "\n\n【刚刚查到的多伦多实时天气参考】\n" + "\n".join(snippets)
        except Exception as exc:
            logger.warning("Proactive web search skipped: %s", exc)

    system_prompt, last_msg_id_before = build_proactive_prompt_context(
        database,
        conv_id=conv_id,
        now_local=now_local,
        search_context=search_context,
    )

    oai = AsyncOpenAI(
        api_key=settings.openai_api_key or "not-set",
        base_url=settings.openai_base_url,
    )
    model = cfg["default_model"]
    effort = (cfg.get("reasoning_effort") or "low").strip().lower()
    req_kwargs: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": instruction},
        ],
        "stream": False,
    }

    if effort and effort not in ("none", "off", "disabled"):
        try:
            resp = await oai.chat.completions.create(**req_kwargs, reasoning_effort=effort)
        except BadRequestError:
            resp = await oai.chat.completions.create(**req_kwargs)
    else:
        resp = await oai.chat.completions.create(**req_kwargs)

    text = (resp.choices[0].message.content or "").strip()
    if not text:
        text = "刚泡了杯热可可，忽然想到你啦～在忙什么呢？"

    # Race-window guard: if user started chatting or a turn began while the LLM was generating
    # a random heartbeat, silently abort instead of dropping a stale interruption mid-conversation!
    if kind == "heartbeat":
        if _has_active_work(database):
            logger.info("Aborted heartbeat delivery: active turn/subagent started during generation")
            return {"skipped": True, "reason": "active_work_race"}
        latest_after = database.list_messages(conv_id, limit=1)
        latest_id_after = latest_after[-1]["id"] if latest_after else ""
        if latest_id_after != last_msg_id_before:
            logger.info("Aborted heartbeat delivery: new chat message arrived during generation")
            return {"skipped": True, "reason": "new_message_race"}

    # Persist into conversation + redacted notifications table + broadcast live SSE + redacted ntfy
    out_sens = classify_sensitivity(f"{title}\n{text}")
    safe_title, safe_body = redact_for_notification(
        title,
        text,
        sensitivity=out_sens,
        target_visibility="shared",
    )
    spoken = redact_for_voice(safe_body, sensitivity=out_sens)
    saved_msg = database.add_message(
        conversation_id=conv_id,
        role="assistant",
        content=safe_body if out_sens == "sensitive" else text,
        tool_events=[f"Yuki 主动找你 · {safe_title}"],
    )
    notif = database.add_notification(
        title=safe_title,
        body=safe_body,
        kind=kind,
        conversation_id=conv_id,
        visibility="private",
        sensitivity=out_sens,
    )
    event_bus.publish(
        "proactive_message",
        {
            "notification": notif,
            "message": saved_msg,
            "spoken_summary": spoken,
        },
    )
    await push_ntfy(cfg, f"Yuki · {safe_title}", safe_body)
    return {"notification": notif, "message": saved_msg}


async def run_heartbeat_tick(database: Database, force: bool = False) -> dict[str, Any] | None:
    cfg = database.effective_config()
    if not force and cfg.get("proactive_enabled", "true").lower() not in ("true", "1", "yes"):
        return None

    try:
        tz = ZoneInfo(cfg.get("timezone") or settings.timezone)
    except Exception:
        tz = ZoneInfo("America/Toronto")
    now_local = datetime.now(tz)

    if not force:
        if is_in_quiet_hours(cfg, now_local):
            return None
        next_at = get_next_heartbeat_at(cfg)
        if now_local < next_at:
            return None

    # Reschedule next random interval right away
    schedule_next_random_heartbeat(cfg)

    if not force:
        skip_reason = _should_skip_heartbeat(database, now_local)
        if skip_reason:
            logger.info("Skipping proactive heartbeat: %s", skip_reason)
            return None

    seed = _pick_time_aware_seed(now_local)
    return await generate_and_deliver_proactive_message(
        database=database,
        title="Yuki 想你啦",
        instruction=seed,
        kind="heartbeat",
        use_search=False,
    )
