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
from app.privacy import (
    allowed_visibilities_for,
    classify_sensitivity,
    contains_secret,
    is_sensitive_or_restricted,
    max_sensitivity,
    normalize_sensitivity,
    normalize_visibility,
    redact_for_channel,
    resolve_conversation_visibility,
    safe_fallback_summary,
)
from app.subagents import event_bus

logger = logging.getLogger("mygrok.automemory")

SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_\-]{12,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9_\-\.]{16,}", re.I),
    re.compile(r"(password|passwd|secret|token|api_key|private_key)\s*[:=]\s*\S+", re.I),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]


def _contains_secret(text: str) -> bool:
    return contains_secret(text) or any(p.search(text or "") for p in SECRET_PATTERNS)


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


def _enforce_isolated_scope(
    requested_scope: str,
    *,
    conv_vis: str,
    sensitivity: str,
    project_id: str,
    session_id: str,
    source_conv_id: str,
) -> str:
    """Ensure private/sensitive/group memories never leak into shared global scope."""
    scope = (requested_scope or "").strip()
    if scope and scope not in ("global",) and not scope.startswith(("project:", "bot:", "group:", "private:")):
        scope = f"project:{scope}"

    if conv_vis == "private" or is_sensitive_or_restricted(sensitivity):
        if not scope or scope == "global":
            if project_id and project_id not in ("general",):
                return f"project:{project_id}"
            if session_id:
                return f"bot:{session_id}"
            if source_conv_id:
                return f"private:{source_conv_id}"
            return "project:private"
        return scope

    if conv_vis == "group":
        if not scope or scope == "global":
            if project_id and project_id not in ("general", "master"):
                return f"project:{project_id}"
            if source_conv_id:
                return f"group:{source_conv_id}"
            return "project:group"
        return scope

    return scope or "global"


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
    visibility: str | None = None,
    sensitivity: str | None = None,
    from_dingtalk: bool = False,
) -> dict[str, Any]:
    """Extract ADD/UPDATE/DELETE durable memories + an episodic event with privacy hard isolation."""
    cfg = database.effective_config()
    auto_enabled = cfg.get("auto_memory_enabled", "true").lower() in ("true", "1", "yes")
    clean_user = (user_message or "").strip()
    clean_reply = (assistant_reply or "").strip()
    clean_fallback = (fallback_episode or "").strip()

    # Inherit visibility, source_conv_id, and project_id from the source conversation
    conv = database.get_conversation(conversation_id) if conversation_id else None
    eff_project_id = (project_id or "").strip()
    if conv and eff_project_id in ("", "general") and conv.get("project_id"):
        eff_project_id = str(conv["project_id"]).strip() or "general"
    if not eff_project_id:
        eff_project_id = "general"

    if from_dingtalk:
        conv_vis = "external"
    elif visibility is not None and str(visibility).strip():
        conv_vis = normalize_visibility(visibility, "private")
    else:
        conv_vis = resolve_conversation_visibility(conv, from_dingtalk=from_dingtalk)

    source_conv_id = (conversation_id or (str(conv["id"]) if conv else "")).strip()

    # Pre-classification: inspect user message, assistant reply, and fallback episode BEFORE any LLM/DB write
    detected_sensitivity = max_sensitivity(
        sensitivity,
        classify_sensitivity(clean_user),
        classify_sensitivity(clean_reply),
        classify_sensitivity(clean_fallback),
    )
    is_private = conv_vis == "private"
    is_sensitive = detected_sensitivity == "sensitive"
    is_restricted_or_more = is_sensitive_or_restricted(detected_sensitivity)

    def _safe_fallback_episode() -> tuple[str, str, str]:
        """Return (summary, event_visibility, event_sensitivity) without ever quoting raw sensitive/private text."""
        if is_private or is_restricted_or_more:
            return (
                safe_fallback_summary(sensitivity=detected_sensitivity, visibility="private"),
                "private",
                detected_sensitivity,
            )
        if clean_fallback:
            return (
                redact_for_channel(
                    clean_fallback,
                    target_visibility=conv_vis,
                    sensitivity=detected_sensitivity,
                ),
                conv_vis,
                detected_sensitivity,
            )
        return (
            safe_fallback_summary(sensitivity=detected_sensitivity, visibility=conv_vis),
            conv_vis,
            detected_sensitivity,
        )

    if not auto_enabled:
        if clean_fallback:
            fb_text, fb_vis, fb_sens = _safe_fallback_episode()
            if fb_text and not _contains_secret(fb_text):
                ev = database.add_team_event(
                    bot_name=bot_name,
                    summary=fb_text,
                    project_id=eff_project_id,
                    session_id=session_id,
                    conversation_id=conversation_id,
                    kind=kind,
                    visibility=fb_vis,
                    sensitivity=fb_sens,
                    source_conv_id=source_conv_id,
                )
                return {"memories": [], "episode": ev}
        return {"memories": [], "episode": None}

    if len(clean_user) < 4 and len(clean_reply) < 20:
        return {"memories": [], "episode": None}

    # Pre-filter gate: sensitive content MUST NEVER be sent to cross-scope shared summarizer LLM
    # or written into shared team_events / global SSE broadcasts.
    if is_sensitive:
        safe_ep = safe_fallback_summary(sensitivity="sensitive", visibility="private")
        saved_episode = database.add_team_event(
            bot_name=bot_name,
            summary=safe_ep,
            project_id=eff_project_id,
            session_id=session_id,
            conversation_id=conversation_id,
            kind=kind,
            visibility="private",
            sensitivity="sensitive",
            source_conv_id=source_conv_id,
        )
        return {
            "memories": [],
            "episode": saved_episode,
            "filtered": True,
            "sensitivity": "sensitive",
        }

    # Retrieve strictly visibility-scoped existing memories so private/sensitive facts never cross scopes
    allowed_vis = allowed_visibilities_for(conv_vis)
    exclude_sens = conv_vis != "private"
    eff_scope_proj = eff_project_id if eff_project_id not in ("", "general", "master") else None

    relevant = database.search_memories(
        f"{clean_user[:400]} {clean_reply[:600]}",
        limit=18,
        scope_project=eff_scope_proj,
        bot_session=session_id or None,
        include_pinned=True,
        allowed_visibilities=allowed_vis,
        exclude_sensitive=exclude_sens,
    )
    recent = database.list_memories(
        limit=15,
        allowed_visibilities=allowed_vis,
        exclude_sensitive=exclude_sens,
    )
    if eff_scope_proj:
        allowed_scopes = {"global", f"project:{eff_scope_proj}"}
        if session_id:
            allowed_scopes.add(f"bot:{session_id}")
        recent = [m for m in recent if m.get("scope") in allowed_scopes]

    seen_ids: set[str] = set()
    existing: list[dict[str, Any]] = []
    for m in relevant + recent:
        # Never expose sensitive entries from another conversation into this extractor prompt
        if m.get("sensitivity") == "sensitive" and m.get("source_conv_id") and m.get("source_conv_id") != source_conv_id:
            continue
        if m["id"] not in seen_ids:
            seen_ids.add(m["id"])
            existing.append(m)
        if len(existing) >= 28:
            break

    existing_lines = "\n".join(
        f"- id={m['id'][:10]} | key={m.get('memory_key') or '-'} | scope={m.get('scope') or 'global'} | "
        f"vis={m.get('visibility') or 'private'} | [{m['category']}] {m['title']}：{m['content']}"
        for m in existing
    )

    default_scope = _enforce_isolated_scope(
        f"project:{eff_project_id}" if (eff_project_id and eff_project_id != "general") else "global",
        conv_vis=conv_vis,
        sensitivity=detected_sensitivity,
        project_id=eff_project_id,
        session_id=session_id,
        source_conv_id=source_conv_id,
    )
    system_prompt = (
        "你是 Yuki 记忆系统的静默记忆提炼与冲突消解器。\n"
        f"当前对话发生于机器人「{bot_name}」（project={eff_project_id}, visibility={conv_vis}, 默认作用域={default_scope}）。\n"
        "请分析下面这轮对话/任务，输出严格 JSON 对象（不要用 Markdown 代码块包裹），包含两个字段：\n"
        "1. `episode`: 一句话精简事件摘要（≤110字），不含任何个人隐私、账号、凭据或身份映射；若只是无实质内容的闲聊/打招呼，请返回空字符串 `\"\"`。\n"
        "2. `ops`: 长期记忆操作数组（最多 3 条，无值得长期记住的新事实/变更则返回 `[]`），每条格式：\n"
        '   {"op":"ADD|UPDATE|DELETE","id":"旧记忆id前缀(仅UPDATE/DELETE时填)","memory_key":"稳定英文点分键","scope":"' + default_scope + '","title":"简短标题","category":"preference|profile|project|fact","content":"精炼完整的最新事实","tags":["标签"],"importance":3,"pinned":false}\n'
        "严格规则：\n"
        "- **冲突覆写优先**：如果新事实更新了【已有记忆】中的旧状态，务必用 `UPDATE`（带上旧 `id` 或相同 `memory_key`）覆盖同作用域同可见性旧记忆。\n"
        "- **严禁跨可见性/跨作用域改写**，严禁提取或写入任何密码、API Key、Token、Cookie、私钥、手机号、身份证号、员工号或姓名-账号-用途身份映射。\n"
        + (f"\n【已有相关记忆（用于去重与冲突更新）】\n{existing_lines}" if existing_lines else "")
    )

    user_prompt = (
        f"【输入/派单】\n{clean_user[:1600]}\n\n"
        f"【{bot_name} 的回复/执行结论】\n{clean_reply[:3800]}"
    )

    parsed: dict[str, Any] = {}
    llm_failed = False
    try:
        raw = _strip_code_fence(await _call_memory_llm(database, system_prompt, user_prompt))
        obj = json.loads(raw)
        if isinstance(obj, dict):
            parsed = obj
        elif isinstance(obj, list):
            parsed = {"episode": "", "ops": obj}
    except Exception as exc:
        llm_failed = True
        logger.debug("Auto-memory 2.0 LLM call skipped: %s", exc)

    # 1. Record Episodic Event with strict privacy/visibility isolation
    ep_text = str(parsed.get("episode") or "").strip()
    ep_vis = "private" if (is_private or is_restricted_or_more) else conv_vis
    ep_sens = max_sensitivity(detected_sensitivity, classify_sensitivity(ep_text))

    if llm_failed or (not ep_text and clean_fallback):
        # On LLM failure or fallback: NEVER quote raw first line for private/sensitive/restricted chats!
        if is_private or is_restricted_or_more or ep_sens != "normal":
            ep_text = safe_fallback_summary(sensitivity=ep_sens, visibility="private")
            ep_vis = "private"
        elif clean_fallback:
            ep_text = redact_for_channel(
                clean_fallback,
                target_visibility=conv_vis,
                sensitivity=ep_sens,
            )
            ep_vis = conv_vis
        else:
            ep_text = ""
    elif ep_text:
        if ep_sens == "sensitive":
            ep_text = safe_fallback_summary(sensitivity="sensitive", visibility="private")
            ep_vis = "private"
        elif ep_vis != "private":
            ep_text = redact_for_channel(
                ep_text,
                target_visibility=ep_vis,
                sensitivity=ep_sens,
            )

    saved_episode = None
    if ep_text and len(ep_text) >= 6 and not _contains_secret(ep_text):
        saved_episode = database.add_team_event(
            bot_name=bot_name,
            summary=ep_text,
            project_id=eff_project_id,
            session_id=session_id,
            conversation_id=conversation_id,
            kind=kind,
            visibility=ep_vis,
            sensitivity=ep_sens,
            source_conv_id=source_conv_id,
        )
        # NEVER SSE-broadcast private or sensitive/restricted episodic events on the global bus
        if ep_vis != "private" and not is_sensitive_or_restricted(ep_sens):
            event_bus.publish("team_event", {"event": saved_episode})

    # 2. Apply Mem0-style ADD / UPDATE / DELETE ops strictly within visibility & sensitivity bounds
    ops = parsed.get("ops") if isinstance(parsed.get("ops"), list) else []
    existing_by_id = {m["id"]: m for m in existing}
    id_lookup = {m["id"][:10]: m["id"] for m in existing}
    full_ids = set(existing_by_id.keys())
    saved_mems: list[dict[str, Any]] = []

    for item in ops[:3]:
        if not isinstance(item, dict):
            continue
        op = str(item.get("op") or "ADD").strip().upper()
        raw_id = str(item.get("id") or "").strip()
        target_id = raw_id if raw_id in full_ids else id_lookup.get(raw_id[:10], "")
        target_mem = existing_by_id.get(target_id) if target_id else None
        mkey = str(item.get("memory_key") or "").strip()

        if op == "DELETE":
            if target_mem:
                # Never allow cross-visibility deletion or deletion of sensitive memories from another conv
                if target_mem.get("visibility") != conv_vis:
                    continue
                if target_mem.get("sensitivity") == "sensitive":
                    continue
                database.delete_memory(target_mem["id"])
                logger.info("Auto-memory deleted outdated id=%s", target_mem["id"][:10])
            continue

        content = str(item.get("content") or "").strip()
        title = str(item.get("title") or "").strip()
        if len(content) < 4 or _contains_secret(content):
            continue

        item_sens = max_sensitivity(
            detected_sensitivity,
            classify_sensitivity(f"{title}\n{content}"),
        )
        # Never persist sensitive content from non-private channels
        if item_sens == "sensitive" and not is_private:
            continue

        mem_vis = "private" if (is_private or is_sensitive_or_restricted(item_sens)) else (
            "shared" if conv_vis == "external" else conv_vis
        )
        scope = _enforce_isolated_scope(
            str(item.get("scope") or default_scope),
            conv_vis=mem_vis,
            sensitivity=item_sens,
            project_id=eff_project_id,
            session_id=session_id,
            source_conv_id=source_conv_id,
        )

        cat = str(item.get("category") or "fact").strip()
        if cat not in ("preference", "profile", "project", "fact"):
            cat = "fact"
        tags = item.get("tags") if isinstance(item.get("tags"), list) else []
        imp = int(item.get("importance") or 3)
        # Never auto-pin private/sensitive items into global core memory
        pinned = bool(item.get("pinned", False)) and imp >= 5 and mem_vis != "private" and item_sens == "normal"

        if op == "UPDATE" and target_mem:
            # Strict same-visibility and same-scope update guard
            if target_mem.get("visibility") == mem_vis and target_mem.get("scope") == scope:
                mem = database.update_memory(
                    memory_id=target_mem["id"],
                    title=title or None,
                    content=content,
                    category=cat,
                    tags=[str(t) for t in tags[:6]],
                    importance=imp,
                    pinned=True if pinned else None,
                    memory_key=mkey or None,
                    scope=scope,
                    author_bot=bot_name,
                    visibility=mem_vis,
                    sensitivity=item_sens,
                    source_conv_id=source_conv_id,
                )
                if mem:
                    saved_mems.append(mem)
                    if mem_vis != "private" and not is_sensitive_or_restricted(item_sens):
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
            visibility=mem_vis,
            sensitivity=item_sens,
            source_conv_id=source_conv_id,
        )
        saved_mems.append(mem)
        if mem_vis != "private" and not is_sensitive_or_restricted(item_sens):
            event_bus.publish("memory_learned", {"memory": mem})
        logger.info("Auto-memory saved: [%s] %s", mem.get("memory_key") or mem["id"][:8], mem["title"])

    return {"memories": saved_mems, "episode": saved_episode}


async def consolidate_memories(database: Database) -> dict[str, Any]:
    """Periodic memory consolidation strictly bucketed by (scope, visibility, sensitivity).

    NEVER merges or rewrites across scope, visibility, or sensitivity boundaries,
    and completely skips sensitive entries from automatic consolidation.
    """
    all_mems = database.list_memories(limit=200)
    if len(all_mems) < 2:
        return {
            "ok": True,
            "checked": len(all_mems),
            "updated": 0,
            "deleted": 0,
            "buckets": 0,
            "skipped_sensitive": 0,
        }

    buckets: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    skipped_sensitive = 0
    for m in all_mems:
        m_scope = str(m.get("scope") or "global").strip() or "global"
        m_vis = normalize_visibility(m.get("visibility"), "private")
        m_sens = max_sensitivity(
            m.get("sensitivity"),
            classify_sensitivity(f"{m.get('title', '')}\n{m.get('content', '')}"),
        )
        if m_sens == "sensitive":
            skipped_sensitive += 1
            continue
        buckets.setdefault((m_scope, m_vis, m_sens), []).append(m)

    updated_cnt = 0
    deleted_cnt = 0
    processed_buckets = 0
    had_error = False
    last_error = ""

    for (b_scope, b_vis, b_sens), bucket_mems in buckets.items():
        if len(bucket_mems) < 2:
            continue
        processed_buckets += 1
        mem_lines = "\n".join(
            f"- id={m['id'][:10]} | key={m.get('memory_key') or '-'} | scope={b_scope} | "
            f"visibility={b_vis} | sensitivity={b_sens} | pinned={m['pinned']} | "
            f"imp={m['importance']} | updated={m['updated_at'][:10]} | "
            f"[{m['category']}] {m['title']}：{m['content']}"
            for m in bucket_mems
        )
        system_prompt = (
            "你是 Yuki 的定期记忆库整理器（Memory Consolidator）。\n"
            f"当前整理桶严格限定为：scope=`{b_scope}`, visibility=`{b_vis}`, sensitivity=`{b_sens}`。\n"
            "请审阅下方同一桶内的记忆列表，找出：\n"
            "1. **重复或高度重叠的条目**：合并为一条最新、最完整、带规范 `memory_key` 的记忆（保留新信息，删掉旧冗余）；\n"
            "2. **明显冲突且已有更新记录覆盖的旧条目**：删除被新记录替代的旧条目；\n"
            "3. **缺少 `memory_key` 的重要条目**：补全清晰的点分 `memory_key`。\n"
            "安全硬规则：\n"
            "- **严禁跨 scope / visibility / sensitivity 合并或修改桶归属**；\n"
            "- **绝不删除 `pinned=True` 的核心记忆**（只可合并更新其内容或补 key）；\n"
            "- 宁缺毋滥，如果不确定是否过时就保留不动；单次最多输出 12 条操作。\n"
            "只输出纯 JSON 数组（不要代码块），格式：\n"
            '[{"op":"UPDATE","id":"10位id","memory_key":"...","scope":"' + b_scope + '","title":"...","content":"...","importance":4},'
            '{"op":"DELETE","id":"10位id","reason":"与xxx重复/已被新状态替代"}]'
        )
        try:
            raw = _strip_code_fence(await _call_memory_llm(database, system_prompt, mem_lines))
            ops = json.loads(raw)
            if not isinstance(ops, list):
                continue
        except Exception as exc:
            had_error = True
            last_error = str(exc)
            logger.warning("Memory consolidation failed for bucket (%s, %s, %s): %s", b_scope, b_vis, b_sens, exc)
            continue

        by_prefix = {m["id"][:10]: m for m in bucket_mems}
        for item in ops[:12]:
            if not isinstance(item, dict):
                continue
            op = str(item.get("op") or "").upper()
            pid = str(item.get("id") or "").strip()[:10]
            target = by_prefix.get(pid)
            if not target:
                # Reject any op targeting a memory outside this (scope, visibility, sensitivity) bucket
                continue
            if op == "DELETE":
                if target.get("pinned") or target.get("sensitivity") == "sensitive":
                    continue
                if database.delete_memory(target["id"]):
                    deleted_cnt += 1
            elif op == "UPDATE":
                req_scope = str(item.get("scope") or "").strip()
                if req_scope and req_scope != b_scope:
                    # Reject cross-scope rewrite attempt
                    continue
                req_vis = str(item.get("visibility") or "").strip()
                if req_vis and normalize_visibility(req_vis, b_vis) != b_vis:
                    # Reject cross-visibility rewrite attempt
                    continue
                req_sens = str(item.get("sensitivity") or "").strip()
                if req_sens and normalize_sensitivity(req_sens, b_sens) != b_sens:
                    # Reject cross-sensitivity rewrite attempt
                    continue
                content = str(item.get("content") or "").strip()
                if content and (_contains_secret(content) or classify_sensitivity(content) == "sensitive"):
                    continue
                res = database.update_memory(
                    memory_id=target["id"],
                    title=str(item.get("title") or "").strip() or None,
                    content=content or None,
                    memory_key=str(item.get("memory_key") or "").strip() or None,
                    scope=b_scope,
                    visibility=b_vis,
                    sensitivity=b_sens,
                    importance=int(item["importance"]) if item.get("importance") else None,
                )
                if res:
                    updated_cnt += 1

    logger.info(
        "Memory consolidation finished: checked=%d buckets=%d skipped_sensitive=%d updated=%d deleted=%d",
        len(all_mems),
        processed_buckets,
        skipped_sensitive,
        updated_cnt,
        deleted_cnt,
    )
    result: dict[str, Any] = {
        "ok": not (had_error and updated_cnt == 0 and deleted_cnt == 0 and processed_buckets > 0),
        "checked": len(all_mems),
        "updated": updated_cnt,
        "deleted": deleted_cnt,
        "buckets": processed_buckets,
        "skipped_sensitive": skipped_sensitive,
    }
    if had_error and last_error:
        result["error"] = last_error
    return result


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
    visibility: str | None = None,
    sensitivity: str | None = None,
    from_dingtalk: bool = False,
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
                visibility=visibility,
                sensitivity=sensitivity,
                from_dingtalk=from_dingtalk,
            )
        )
    except RuntimeError:
        pass
