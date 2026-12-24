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
from app.subagents import event_bus
from app.tools import run_web_search
from app.workspace import workspace

logger = logging.getLogger("mygrok.proactive")

HEARTBEAT_SEEDS = [
    "顺着最近和用户聊过的内容，自然地轻声问一句近况或后续，像贴心朋友突然想到他一样。",
    "轻轻提醒用户喝一口温水、活动一下肩膀和眼睛，带一点温柔俏皮的关心。",
    "根据当前多伦多的时间段（早晨/午后/傍晚/夜晚），聊一句窗外雪夜微光感的小心情，顺便问问他现在在忙什么。",
    "结合用户的长期记忆和爱好，自然抛一个轻松有趣的小话题或温柔鼓励。",
    "撒一点点小娇，说刚刚在工作区里整理小笔记时想到他，随便打个招呼陪他说两句话。",
]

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
    url = f"{ntfy_url.rstrip('/')}/{ntfy_topic.lstrip('/')}"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            await client.post(
                url,
                content=body.encode("utf-8"),
                headers={"Title": title.encode("utf-8").decode("latin-1", "ignore")},
            )
    except Exception as exc:
        logger.warning("ntfy push failed: %s", exc)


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

    # Target the most recent conversation or create Yuki's companion thread
    convs = database.list_conversations(limit=1)
    if convs:
        conv_id = convs[0]["id"]
    else:
        conv = database.create_conversation(title="Yuki 日常陪伴", persona="grok")
        conv_id = conv["id"]

    recent_msgs = database.list_messages(conv_id, limit=6)
    recent_chat_text = "\n".join(
        f"{'用户' if m['role'] == 'user' else 'Yuki'}：{m['content'][:160]}"
        for m in recent_msgs
    )

    recent_notifs = database.list_notifications(limit=4)
    recent_proactive_text = "\n".join(
        f"- [{n['created_at'][:16]}] {n['body'][:120]}" for n in recent_notifs
    )

    memories = database.list_memories(limit=12)
    mem_text = "\n".join(
        f"- {'📌' if m.get('pinned') else ''}{m['content']}" for m in memories[:8]
    )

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

    persona = get_persona("grok")
    ws_snippet = workspace.get_context_snippet(max_chars=900)
    system_prompt = (
        f"{persona.system_prompt}\n\n"
        f"现在是你主动给用户发消息的时刻。请只输出你要发给用户的自然短消息本身（1~3句，像手机上亲近的人随手发来的微信），"
        f"不要加任何前缀、引号、标题或解释，也不要重复刚刚发过的内容。\n"
        f"当前多伦多时间：{now_local}\n"
        + (f"\n【Yuki 灵魂与用户档案】\n{ws_snippet}" if ws_snippet else "")
        + (f"\n\n【已知记忆】\n{mem_text}" if mem_text else "")
        + (f"\n\n【最近对话片段】\n{recent_chat_text}" if recent_chat_text else "")
        + (f"\n\n【你最近已主动发过的消息（请换个角度避免重复）】\n{recent_proactive_text}" if recent_proactive_text else "")
        + search_context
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

    # Persist into conversation + notifications table + broadcast live SSE + optional ntfy
    saved_msg = database.add_message(
        conversation_id=conv_id,
        role="assistant",
        content=text,
        tool_events=[f"Yuki 主动找你 · {title}"],
    )
    notif = database.add_notification(
        title=title,
        body=text,
        kind=kind,
        conversation_id=conv_id,
    )
    event_bus.publish(
        "proactive_message",
        {
            "notification": notif,
            "message": saved_msg,
            "spoken_summary": text,
        },
    )
    await push_ntfy(cfg, f"Yuki · {title}", text)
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

    # Reschedule next random 30 +/- jitter interval right away
    schedule_next_random_heartbeat(cfg)

    seed = random.choice(HEARTBEAT_SEEDS)
    return await generate_and_deliver_proactive_message(
        database=database,
        title="Yuki 想你啦",
        instruction=seed,
        kind="heartbeat",
        use_search=False,
    )
