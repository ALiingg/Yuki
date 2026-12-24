import asyncio
import json
import logging
import re
from typing import Any

from openai import AsyncOpenAI, BadRequestError

from app.config import settings
from app.db import Database
from app.subagents import event_bus

logger = logging.getLogger("mygrok.automemory")

SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_\-]{12,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9_\-\.]{16,}", re.I),
    re.compile(r"(password|passwd|secret|token|api_key)\s*[:=]\s*\S+", re.I),
]


def _contains_secret(text: str) -> bool:
    return any(p.search(text) for p in SECRET_PATTERNS)


async def extract_and_save_memories(
    database: Database,
    user_message: str,
    assistant_reply: str,
) -> list[dict[str, Any]]:
    cfg = database.effective_config()
    if cfg.get("auto_memory_enabled", "true").lower() not in ("true", "1", "yes"):
        return []

    clean_user = (user_message or "").strip()
    if len(clean_user) < 6:
        return []

    existing = database.list_memories(limit=30)
    existing_lines = "\n".join(
        f"- [{m['category']}] {m['title']}：{m['content']}" for m in existing
    )

    system_prompt = (
        "你是 Yuki 的静默长期记忆提炼器。请分析下面这一轮用户与 Yuki 的对话，"
        "判断其中是否包含**值得长期记住的用户事实**（个人偏好、城市/时区/作息、常用项目与服务器架构、人际/兴趣、重要约定）。\n"
        "严格规则：\n"
        "1. 闲聊、一次性提问（如查今天天气）、或【已有记忆】中已包含的事实，一律不要重复提取，返回空数组 `[]`。\n"
        "2. 严禁提取任何密码、API Key、Token、Cookie 或敏感凭据。\n"
        "3. 每次最多返回 2 条，严格输出纯 JSON 数组（不要 Markdown 代码块包裹），格式：\n"
        '[{"title":"简短标题","category":"preference|profile|project|fact","content":"精炼一句描述","tags":["标签1"],"importance":3,"pinned":false}]\n'
        + (f"\n【已有记忆（勿重复）】\n{existing_lines}" if existing_lines else "")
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
            {
                "role": "user",
                "content": f"用户说：{clean_user[:1200]}\n\nYuki回复：{(assistant_reply or '')[:800]}",
            },
        ],
        "stream": False,
    }

    try:
        if effort and effort not in ("none", "off", "disabled"):
            try:
                resp = await oai.chat.completions.create(**req_kwargs, reasoning_effort=effort)
            except BadRequestError:
                resp = await oai.chat.completions.create(**req_kwargs)
        else:
            resp = await oai.chat.completions.create(**req_kwargs)
    except Exception as exc:
        logger.debug("Auto-memory LLM call skipped: %s", exc)
        return []

    raw = (resp.choices[0].message.content or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.S).strip()

    try:
        items = json.loads(raw)
        if not isinstance(items, list):
            return []
    except Exception:
        return []

    saved: list[dict[str, Any]] = []
    for item in items[:2]:
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or "").strip()
        if len(content) < 4 or _contains_secret(content):
            continue
        title = str(item.get("title") or "").strip()
        cat = str(item.get("category") or "fact").strip()
        if cat not in ("preference", "profile", "project", "fact"):
            cat = "fact"
        tags = item.get("tags") if isinstance(item.get("tags"), list) else []
        imp = int(item.get("importance") or 3)
        pinned = bool(item.get("pinned", False)) and imp >= 5

        mem = database.add_memory(
            content=content,
            category=cat,
            title=title,
            tags=[str(t) for t in tags[:5]],
            importance=imp,
            pinned=pinned,
            source="auto_memory",
        )
        saved.append(mem)
        event_bus.publish("memory_learned", {"memory": mem})
        logger.info("Auto-memory saved: %s", mem["title"])

    return saved


def schedule_auto_memory(
    database: Database,
    user_message: str,
    assistant_reply: str,
) -> None:
    try:
        asyncio.create_task(
            extract_and_save_memories(database, user_message, assistant_reply)
        )
    except RuntimeError:
        pass
