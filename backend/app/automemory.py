"""Yuki Memory 2.0: Mem0-style ADD/UPDATE/DELETE extractor, Shared Episodic Feed,
and periodic Memory Consolidator.

Keeps Yuki, Haru, Kira, and all future worker bots synchronized with a single
conflict-free shared brain while preserving static prompt prefix caching.
"""

from __future__ import annotations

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
    re.compile(r"(password|passwd|secret|token|api_key|private_key)\s*[:=]\s*\S+", re.I),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]


def _contains_secret(text: str) -> bool:
    return any(p.search(text or "") for p in SECRET_PATTERNS)


def _strip_code_fence(raw: str) -> str:
    s = (raw or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.S).strip()
    return s


async def _call_memory_llm(
    database: Database, system_prompt: str, user_prompt: str
) -> str:
    cfg = database.effective_config()
    oai = AsyncOpenAI(
        api_key=settings.openai_api_key or "not-set",
        base_url=settings.openai_base_url,
    )
    model = cfg["default_model"]
    effort = (cfg.get("reasoning_effort") or "low").strip().lower()
    if effort == "auto":
        effort = "low"
    req_kwargs: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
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
    return (resp.choices[0].message.content or "").strip()


async def extract_and_save_memories(
    database: Database,
    user_message: str,
    assistant_reply: str,
    *,
    bot_name: str = "Yuki",
    project_id: str = "general",
    session_id: str = "",
    conversation_id: str = "",
    kind: str = "chat",
    fallback_episode: str = "",
) -> dict[str, Any]:
    """Extract ADD/UPDATE/DELETE durable memories + a 1-sentence cross-bot episodic event."""
    cfg = database.effective_config()
    auto_enabled = cfg.get("auto_memory_enabled", "true").lower() in ("true", "1", "yes")
    clean_user = (user_message or "").strip()
    clean_reply = (assistant_reply or "").strip()

    if not auto_enabled:
        if fallback_episode and not _contains_secret(fallback_episode):
            ev = database.add_team_event(
                bot_name=bot_name,
                summary=fallback_episode,
                project_id=project_id,
                session_id=session_id,
                conversation_id=conversation_id,
                kind=kind,
            )
            return {"memories": [], "episode": ev}
        return {"memories": [], "episode": None}

    if len(clean_user) < 4 and len(clean_reply) < 20:
        return {"memories": [], "episode": None}

    # Retrieve BOTH query-relevant existing memories (CJK-bigram + FTS5) AND recent memories
    # so the extractor can accurately UPDATE or DELETE outdated facts instead of duplicating!
    relevant = database.search_memories(
        f"{clean_user[:400]} {clean_reply[:600]}",
        limit=18,
        include_pinned=True,
    )
    recent = database.list_memories(limit=15)
    seen_ids: set[str] = set()
    existing: list[dict[str, Any]] = []
    for m in relevant + recent:
        if m["id"] not in seen_ids:
            seen_ids.add(m["id"])
            existing.append(m)
        if len(existing) >= 28:
            break

    existing_lines = "\n".join(
        f"- id={m['id'][:10]} | key={m.get('memory_key') or '-'} | scope={m.get('scope') or 'global'} | "
        f"[{m['category']}] {m['title']}：{m['content']}"
        for m in existing
    )

    default_scope = f"project:{project_id}" if (project_id and project_id != "general") else "global"
    system_prompt = (
        "你是 Yuki 全队共享大脑（Memory 2.0）的静默记忆提炼与冲突消解器。\n"
        f"当前对话发生于机器人「{bot_name}」（project={project_id}, 默认项目作用域={default_scope}）。\n"
        "请分析下面这轮对话/任务，输出严格 JSON 对象（不要用 Markdown 代码块包裹），包含两个字段：\n"
        "1. `episode`: 一句话精简事件摘要（≤110字），供 Yuki、Haru、Kira 等其他机器人立刻知道刚刚发生了什么重要动作、线上变更、排查结论或新约定；若只是无实质内容的闲聊/打招呼，请返回空字符串 `\"\"`。\n"
        "2. `ops`: 长期记忆操作数组（最多 3 条，无值得长期记住的新事实/变更则返回 `[]`），每条格式：\n"
        '   {"op":"ADD|UPDATE|DELETE","id":"旧记忆id前缀(仅UPDATE/DELETE时填)","memory_key":"稳定英文点分键如 senmaas.oss_archive.rate_limit 或 user.travel.quebec","scope":"global 或 project:<项目名>","title":"简短标题","category":"preference|profile|project|fact","content":"精炼完整的最新事实","tags":["标签"],"importance":3,"pinned":false}\n'
        "严格规则：\n"
        "- **冲突覆写优先**：如果新事实更新了【已有记忆】中的旧状态（例如限速解除、新版本发布、时间/配置改变），务必用 `UPDATE`（带上旧 `id` 或相同 `memory_key`）覆盖旧记忆，绝不要留下矛盾的旧记录！\n"
        "- 如果某条旧记忆已明确过时失效，可用 `DELETE`（填旧 `id`）。\n"
        "- 个人偏好/身份/常驻设备用 `scope=\"global\"`；某项目专属配置/发布/排障结论用 `scope=\"project:<项目名>\"`。\n"
        "- **严禁**提取或写入任何密码、API Key、Token、Cookie、私钥或 TOTP 秘钥。\n"
        + (f"\n【已有相关记忆（用于去重与冲突更新）】\n{existing_lines}" if existing_lines else "")
    )

    user_prompt = (
        f"【输入/派单】\n{clean_user[:1600]}\n\n"
        f"【{bot_name} 的回复/执行结论】\n{clean_reply[:3800]}"
    )

    parsed: dict[str, Any] = {}
    try:
        raw = _strip_code_fence(await _call_memory_llm(database, system_prompt, user_prompt))
        obj = json.loads(raw)
        if isinstance(obj, dict):
            parsed = obj
        elif isinstance(obj, list):
            parsed = {"episode": "", "ops": obj}
    except Exception as exc:
        logger.debug("Auto-memory 2.0 LLM call skipped: %s", exc)

    # 1. Record Shared Episodic Event for cross-bot awareness
    ep_text = str(parsed.get("episode") or "").strip()
    if not ep_text and fallback_episode:
        ep_text = fallback_episode.strip()
    saved_episode = None
    if ep_text and len(ep_text) >= 6 and not _contains_secret(ep_text):
        saved_episode = database.add_team_event(
            bot_name=bot_name,
            summary=ep_text,
            project_id=project_id,
            session_id=session_id,
            conversation_id=conversation_id,
            kind=kind,
        )
        event_bus.publish("team_event", {"event": saved_episode})

    # 2. Apply Mem0-style ADD / UPDATE / DELETE ops
    ops = parsed.get("ops") if isinstance(parsed.get("ops"), list) else []
    id_lookup = {m["id"][:10]: m["id"] for m in existing}
    full_ids = {m["id"] for m in existing}
    saved_mems: list[dict[str, Any]] = []

    for item in ops[:3]:
        if not isinstance(item, dict):
            continue
        op = str(item.get("op") or "ADD").strip().upper()
        raw_id = str(item.get("id") or "").strip()
        target_id = raw_id if raw_id in full_ids else id_lookup.get(raw_id[:10], "")
        mkey = str(item.get("memory_key") or "").strip()
        scope = str(item.get("scope") or "global").strip() or "global"
        if scope not in ("global",) and not scope.startswith(("project:", "bot:")):
            scope = f"project:{scope}"

        if op == "DELETE":
            if target_id:
                database.delete_memory(target_id)
                logger.info("Auto-memory deleted outdated id=%s", target_id[:10])
            elif mkey:
                database.delete_memory_by_key(mkey)
                logger.info("Auto-memory deleted outdated key=%s", mkey)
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

        if op == "UPDATE" and target_id:
            mem = database.update_memory(
                memory_id=target_id,
                title=title or None,
                content=content,
                category=cat,
                tags=[str(t) for t in tags[:6]],
                importance=imp,
                pinned=True if pinned else None,
                memory_key=mkey or None,
                scope=scope,
                author_bot=bot_name,
            )
            if mem:
                saved_mems.append(mem)
                event_bus.publish("memory_learned", {"memory": mem})
                logger.info("Auto-memory updated: [%s] %s", mem.get("memory_key") or mem["id"][:8], mem["title"])
                continue

        mem = database.add_memory(
            content=content,
            category=cat,
            title=title,
            tags=[str(t) for t in tags[:6]],
            importance=imp,
            pinned=pinned,
            source=f"auto:{bot_name}",
            memory_key=mkey,
            scope=scope,
            author_bot=bot_name,
        )
        saved_mems.append(mem)
        event_bus.publish("memory_learned", {"memory": mem})
        logger.info("Auto-memory saved: [%s] %s", mem.get("memory_key") or mem["id"][:8], mem["title"])

    return {"memories": saved_mems, "episode": saved_episode}


async def consolidate_memories(database: Database) -> dict[str, Any]:
    """Periodic memory consolidation: merge duplicates, assign memory_keys, drop obsolete duplicates."""
    all_mems = database.list_memories(limit=120)
    if len(all_mems) < 6:
        return {"ok": True, "checked": len(all_mems), "updated": 0, "deleted": 0}

    mem_lines = "\n".join(
        f"- id={m['id'][:10]} | key={m.get('memory_key') or '-'} | scope={m.get('scope') or 'global'} | "
        f"pinned={m['pinned']} | imp={m['importance']} | updated={m['updated_at'][:10]} | "
        f"[{m['category']}] {m['title']}：{m['content']}"
        for m in all_mems
    )
    system_prompt = (
        "你是 Yuki 的定期记忆库整理器（Memory Consolidator）。\n"
        "请审阅下方记忆列表，找出：\n"
        "1. **重复或高度重叠的条目**：合并为一条最新、最完整、带规范 `memory_key` 的记忆（保留新信息，删掉旧冗余）；\n"
        "2. **明显冲突且已有更新记录覆盖的旧条目**：删除被新记录替代的旧条目；\n"
        "3. **缺少 `memory_key` 的重要条目**：补全清晰的点分 `memory_key`。\n"
        "安全硬规则：\n"
        "- **绝不删除 `pinned=True` 的核心记忆**（只可合并更新其内容或补 key）；\n"
        "- 宁缺毋滥，如果不确定是否过时就保留不动；单次最多输出 12 条操作。\n"
        "只输出纯 JSON 数组（不要代码块），格式：\n"
        '[{"op":"UPDATE","id":"10位id","memory_key":"...","scope":"global|project:...","title":"...","content":"...","importance":4},'
        '{"op":"DELETE","id":"10位id","reason":"与xxx重复/已被新状态替代"}]'
    )
    try:
        raw = _strip_code_fence(await _call_memory_llm(database, system_prompt, mem_lines))
        ops = json.loads(raw)
        if not isinstance(ops, list):
            return {"ok": True, "checked": len(all_mems), "updated": 0, "deleted": 0}
    except Exception as exc:
        logger.warning("Memory consolidation failed: %s", exc)
        return {"ok": False, "error": str(exc), "checked": len(all_mems), "updated": 0, "deleted": 0}

    by_prefix = {m["id"][:10]: m for m in all_mems}
    updated_cnt = 0
    deleted_cnt = 0
    for item in ops[:12]:
        if not isinstance(item, dict):
            continue
        op = str(item.get("op") or "").upper()
        pid = str(item.get("id") or "").strip()[:10]
        target = by_prefix.get(pid)
        if not target:
            continue
        if op == "DELETE":
            if target.get("pinned"):
                continue  # Never auto-delete pinned core memory
            if database.delete_memory(target["id"]):
                deleted_cnt += 1
        elif op == "UPDATE":
            content = str(item.get("content") or "").strip()
            if content and _contains_secret(content):
                continue
            res = database.update_memory(
                memory_id=target["id"],
                title=str(item.get("title") or "").strip() or None,
                content=content or None,
                memory_key=str(item.get("memory_key") or "").strip() or None,
                scope=str(item.get("scope") or "").strip() or None,
                importance=int(item["importance"]) if item.get("importance") else None,
            )
            if res:
                updated_cnt += 1

    logger.info(
        "Memory consolidation finished: checked=%d updated=%d deleted=%d",
        len(all_mems),
        updated_cnt,
        deleted_cnt,
    )
    return {
        "ok": True,
        "checked": len(all_mems),
        "updated": updated_cnt,
        "deleted": deleted_cnt,
    }


def schedule_auto_memory(
    database: Database,
    user_message: str,
    assistant_reply: str,
    *,
    bot_name: str = "Yuki",
    project_id: str = "general",
    session_id: str = "",
    conversation_id: str = "",
    kind: str = "chat",
    fallback_episode: str = "",
) -> None:
    try:
        asyncio.create_task(
            extract_and_save_memories(
                database,
                user_message,
                assistant_reply,
                bot_name=bot_name,
                project_id=project_id,
                session_id=session_id,
                conversation_id=conversation_id,
                kind=kind,
                fallback_episode=fallback_episode,
            )
        )
    except RuntimeError:
        pass
