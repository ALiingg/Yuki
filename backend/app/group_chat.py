"""Multi-bot Group Chat Orchestrator for Yuki.

Supports:
- Explicit `@BotName` mentions (multiple `@mentions` execute in parallel!).
- `@all` / `@所有人` or `group_mode == "roundtable"` (all members take turns, master summarizes).
- `group_mode == "smart"` (default): host Yuki (or best-matched specialist) speaks first,
  and any bot can organically `@Teammate` to hand off up to MAX_AUTO_HOPS = 3 without loops.
- Per-(group, bot) isolated Codex threads + incremental group transcript feeding for high
  Prompt Prefix Cache hit rates and low token cost.
- Native Codex `turn/steer` support routed into active speaker(s).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from openai import AsyncOpenAI

from app.automemory import schedule_auto_memory
from app.codex_runtime import (
    get_codex_status,
    persist_data_url_image,
    rewrite_sandbox_links,
    stream_codex_turn,
)
from app.config import settings
from app.db import Database
from app.personas import get_persona
from app.privacy import (
    allowed_visibilities_for,
    classify_sensitivity,
    is_visibility_allowed,
    max_sensitivity,
    redact_for_channel,
    resolve_conversation_visibility,
)
from app.reasoning import choose_reasoning_effort
from app.workspace import workspace

logger = logging.getLogger("mygrok.group_chat")

MAX_AUTO_HOPS = 3


def _sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _bot_icon_key(bot: dict[str, Any]) -> str:
    if bot.get("kind") == "master":
        return "snowflake"
    av = str(bot.get("avatar") or "").strip()
    return av or "orbit"


def _parse_mentions(text: str, members: list[dict[str, Any]]) -> tuple[bool, list[dict[str, Any]]]:
    """Return (is_all, matched_members_in_order) from `@mentions` in text."""
    if not text:
        return False, []
    if re.search(r"@(?:所有人|全员|全体|all)\b", text, re.IGNORECASE):
        return True, list(members)

    # Sort candidates by name length descending so longer names match first
    candidates: list[tuple[str, dict[str, Any]]] = []
    for m in members:
        title = str(m.get("title") or "").strip()
        if title:
            candidates.append((title, m))
        sid = str(m.get("session_id") or "").strip()
        if sid and sid.lower() != title.lower():
            candidates.append((sid, m))
    candidates.sort(key=lambda x: len(x[0]), reverse=True)

    found_positions: list[tuple[int, dict[str, Any]]] = []
    seen_ids: set[str] = set()
    for name, bot in candidates:
        pattern = re.compile(r"@" + re.escape(name) + r"(?=$|[\s,，。.:：!！?？;；\)）\]】])", re.IGNORECASE)
        m_obj = pattern.search(text)
        if m_obj and bot["id"] not in seen_ids:
            seen_ids.add(bot["id"])
            found_positions.append((m_obj.start(), bot))

    found_positions.sort(key=lambda x: x[0])
    return False, [b for _, b in found_positions]


def _specialist_domain_keywords(bot: dict[str, Any]) -> list[str]:
    """Build domain keywords for a specialist bot from its title, role_desc, and session_id."""
    hay = f"{bot.get('title', '')} {bot.get('role_desc', '')} {bot.get('session_id', '')}".lower()
    kws = [t for t in re.split(r"[\s·/、,，_-]+", hay) if len(t) >= 2]
    if "senmaas" in hay or "告警" in hay or "监控" in hay:
        kws.extend([
            "senmaas", "归档", "oss", "告警", "prometheus", "mysql", "pod", "k8s",
            "账号池", "额度", "出网", "流量", "生产", "回读", "401", "503",
        ])
    if "10400" in hay or "管家" in hay or "宿主机" in hay:
        kws.extend([
            "10400", "宿主机", "docker", "容器", "镜像", "registry", "yuki-backend",
            "searxng", "cloudflared",
        ])
    if "旅行" in hay or "魁北克" in hay or "trip" in hay:
        kws.extend(["旅行", "行程", "酒店", "机票", "景点", "餐厅", "攻略", "魁北克", "蒙特利尔"])
    return list(dict.fromkeys(kws))


def _pick_best_initial_speaker(
    user_message: str,
    members: list[dict[str, Any]],
    recent_messages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Pick the most natural responder when user didn't explicitly `@` anyone:
    1. If user explicitly asks for master/coordination/everyone -> master Yuki.
    2. If message clearly matches a specialist's domain keywords -> that specialist directly.
    3. If this is a natural follow-up within 15 min to the last specialist who spoke -> keep talking to them!
    4. Fallback -> master Yuki (or first member).
    """
    master = next((m for m in members if m.get("kind") == "master"), None)
    specialists = [m for m in members if m.get("kind") != "master"]
    low = (user_message or "").strip().lower()

    # 1. Explicit master/coordination cues
    if master and any(k in low for k in ("yuki", "总结", "你们", "大家", "协调", "拉人", "安排一下")):
        return master

    # 2. Domain keyword match against specialists
    scored: list[tuple[int, dict[str, Any]]] = []
    for sp in specialists:
        kws = _specialist_domain_keywords(sp)
        score = sum(2 if k in (sp.get("title", "").lower(), sp.get("session_id", "").lower()) else 1 for k in kws if k in low)
        scored.append((score, sp))
    scored.sort(key=lambda x: x[0], reverse=True)
    if scored and scored[0][0] > 0:
        if len(scored) == 1 or scored[0][0] > scored[1][0]:
            return scored[0][1]

    # 3. Conversation continuity: follow-up right after a specialist spoke (within 15 min)
    if recent_messages and specialists:
        spec_by_id = {sp["id"]: sp for sp in specialists}
        last_ai = next((m for m in reversed(recent_messages) if m.get("role") == "assistant"), None)
        if last_ai and last_ai.get("sender_id") in spec_by_id:
            created = str(last_ai.get("created_at") or "")
            is_recent = True
            if created:
                try:
                    dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
                    now_utc = datetime.now(dt.tzinfo)
                    is_recent = (now_utc - dt).total_seconds() <= 900
                except Exception:
                    is_recent = True
            if is_recent:
                return spec_by_id[last_ai["sender_id"]]

    return master or members[0]


def _build_incremental_transcript(
    all_messages: list[dict[str, Any]],
    last_seen_msg_id: str,
    self_bot_id: str,
    max_items: int = 24,
) -> str:
    """Format only the messages after `last_seen_msg_id` so each bot gets concise multi-speaker context."""
    slice_msgs = all_messages
    if last_seen_msg_id:
        for i, m in enumerate(all_messages):
            if m.get("id") == last_seen_msg_id:
                slice_msgs = all_messages[i + 1 :]
                break
    if not slice_msgs:
        slice_msgs = all_messages[-6:]
    else:
        slice_msgs = slice_msgs[-max_items:]

    lines: list[str] = []
    for m in slice_msgs:
        role = m.get("role") or "user"
        txt = str(m.get("content") or "").strip()
        if not txt:
            continue
        if role == "user":
            who = "用户"
        elif m.get("sender_id") == self_bot_id:
            who = f"{m.get('sender_name') or '我'}（你自己）"
        else:
            who = m.get("sender_name") or "队友"
        lines.append(f"[{who}]: {txt[:2200]}")
    return "\n\n".join(lines)


def _effective_group_visibility(group: dict[str, Any], *, from_dingtalk: bool = False) -> str:
    vis = resolve_conversation_visibility(group, from_dingtalk=from_dingtalk)
    # A group chat must NEVER inherit private visibility
    return "group" if vis == "private" else vis


def build_group_recall_context(
    database: Database,
    group: dict[str, Any],
    user_message: str,
    *,
    from_dingtalk: bool = False,
) -> dict[str, Any]:
    """Recall core & query-matched memories for a group chat with hard private/sensitive exclusion."""
    channel_vis = _effective_group_visibility(group, from_dingtalk=from_dingtalk)
    allowed_vis = allowed_visibilities_for(channel_vis)

    raw_core = database.get_core_memories(
        limit=8,
        allowed_visibilities=allowed_vis,
        exclude_sensitive=True,
    )
    core_mems = [
        m
        for m in raw_core
        if is_visibility_allowed(m.get("visibility"), allowed_vis)
        and max_sensitivity(
            m.get("sensitivity"),
            classify_sensitivity(f"{m.get('title', '')}\n{m.get('content', '')}"),
        )
        == "normal"
    ]

    group_proj = (group.get("project_id") or "").strip() or None
    if group_proj in ("general", "master"):
        group_proj = None
    raw_recalled = database.search_memories(
        user_message,
        limit=8,
        scope_project=group_proj,
        include_pinned=False,
        allowed_visibilities=allowed_vis,
        exclude_sensitive=True,
    )
    recalled = [
        m
        for m in raw_recalled
        if is_visibility_allowed(m.get("visibility"), allowed_vis)
        and max_sensitivity(
            m.get("sensitivity"),
            classify_sensitivity(f"{m.get('title', '')}\n{m.get('content', '')}"),
        )
        == "normal"
    ]
    return {
        "channel_vis": channel_vis,
        "allowed_vis": allowed_vis,
        "core_mems": core_mems,
        "recalled": recalled,
    }


def _build_member_developer_instructions(
    *,
    database: Database,
    group: dict[str, Any],
    bot: dict[str, Any],
    members: list[dict[str, Any]],
    persona_id: str,
    from_dingtalk: bool = False,
) -> str:
    """Build static cache-stable developer instructions for a bot inside a group chat."""
    is_master = bot.get("kind") == "master"
    bot_name = str(bot.get("title") or "Yuki").strip() or "Yuki"
    bot_role = str(bot.get("role_desc") or ("主脑 · 总控与陪伴" if is_master else "专属执行助手")).strip()
    group_title = str(group.get("title") or "机器人群聊").strip()
    group_mode = str(group.get("group_mode") or "smart")

    roster_lines = []
    for m in members:
        tag = "（你自己）" if m["id"] == bot["id"] else ""
        k_tag = "主脑" if m.get("kind") == "master" else "专职成员"
        roster_lines.append(
            f"- @{m['title']}{tag} [{k_tag}]：{m.get('role_desc') or '专属助手'}"
        )
    roster_text = "\n".join(roster_lines)

    channel_vis = _effective_group_visibility(group, from_dingtalk=from_dingtalk)
    allowed_vis = allowed_visibilities_for(channel_vis)
    raw_core = database.get_core_memories(
        limit=8,
        allowed_visibilities=allowed_vis,
        exclude_sensitive=True,
    )
    core_mems = [
        m
        for m in raw_core
        if is_visibility_allowed(m.get("visibility"), allowed_vis)
        and max_sensitivity(
            m.get("sensitivity"),
            classify_sensitivity(f"{m.get('title', '')}\n{m.get('content', '')}"),
        )
        == "normal"
    ]
    core_block = ""
    if core_mems:
        core_block = "\n\n【全队共享核心档案（Core Memory）】\n" + "\n".join(
            f"- 📌 [{m['category']}] {m['title']}：{m['content']}" for m in core_mems
        )

    base_persona = get_persona(persona_id).system_prompt if is_master else (
        f"你是机器人小队成员「{bot_name}」，职位是「{bot_role}」。"
        "说话干练、直接给结论与证据，必要时直接调用终端/工具核实真实情况，不编造数据。"
    )

    rules = (
        f"\n\n【你当前所在群聊】\n"
        f"- 群名称：{group_title}（模式：{'圆桌讨论' if group_mode == 'roundtable' else '智能调度'}）\n"
        f"- 群成员名单：\n{roster_text}\n\n"
        f"【重要权限与边界声明（必读）】\n"
        f"- 这是**用户本人的私有 Yuki App 内部作战群**（里面只有用户本人与你自己的机器人小队，不是外部钉钉群，也不是 Prometheus 自动告警）。\n"
        f"- 记忆中关于「告警只读 / 钉钉群只读」的限制仅适用于无人值守告警与外部群，**不适用于本私有 App 群里用户本人的直接明确授权**。\n"
        f"- 当用户本人在本群明确拍板或指令执行（如“好的按你说的做 @Haru”）时，负责该领域的成员应按工程规范做好前置核验/备份后**直接在本群动手完成并汇报结果**，严禁以“本群只有只读权限”为由推诿、踢皮球或让用户切去私聊！\n"
        f"- **严禁对已经在群里的成员调用 `delegate_task` 或循环查 `subagent_status` 绕回私聊！** 需要群里队友配合时，直接在回复末尾 `@对方名字` 把话筒递给 TA，让 TA 当场在本群里干活。\n\n"
        f"【群聊沟通风格（像 Slack / 微信团队群里的真人队友）】\n"
        f"1. 你代表「{bot_name}（{bot_role}）」发言，正文开头不要写自己的名字前缀（前端会展示你的头像与名字）。\n"
        f"2. **说人话、短平快、直给结论与关键数字**：日常追问 2~5 句话说清楚即可；除非用户要求完整巡检或对比方案，否则不要动辄甩一堆大标题和长表格，更不要复述刚才队友已经说过的内容。\n"
        f"3. 严禁无意义客套（“收到”“好的谢谢”“赞同楼上”）。工具调用前的“我先查一下…”过渡句也尽量省略，直接调工具拿完结果再一次性输出干净回复。\n"
        f"4. 接力规则：只有确实需要另一位群成员继续动手或补充专业观点时，才在末尾写 `@队友名字`；问题已经回答完就别随便 `@` 别人。\n"
        f"5. 主脑 Yuki 在群里负责统筹与拍板：遇到明显属于某位群成员职责的查询/运维（如 Haru 负责 SenMaaS、Vera 负责 10400），**不要自己越俎代庖去跑对应运维命令**，直接简短一句 `@对方名字` 交给专人处理。"
    )
    return base_persona + core_block + rules


async def stream_group_chat_turn(
    *,
    database: Database,
    group: dict[str, Any],
    user_message: str,
    from_dingtalk: bool = False,
    persona_id: str = "grok",
    image_base64: str | None = None,
    attachments: list[dict[str, Any]] | None = None,
    model_override: str | None = None,
    enable_search: bool = True,
    reasoning_effort_override: str | None = None,
    message_id: str | None = None,
    steer_queue: asyncio.Queue[dict[str, Any] | None] | None = None,
) -> AsyncGenerator[str, None]:
    """Run a multi-bot group chat turn with concurrent `@mentions`, smart handoff, and live steer."""
    group_id = group["id"]
    group_vis = _effective_group_visibility(group, from_dingtalk=from_dingtalk)
    cfg = database.effective_config()
    members = database.list_group_members(group_id)
    if not members:
        members = [database.get_master_bot()]

    # 1. Persist user message with attachments/image
    att_list = attachments or []
    user_display_content = user_message
    attachment_llm_context = ""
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
            block = f"### 上传文件：{fname}\n- 容器绝对路径：`{abs_p}`\n- 大小：{sz_str}\n"
            preview = str(att.get("text_preview") or "")
            if preview:
                block += f"\n```text\n{preview[:6000]}\n```\n"
            detail_blocks.append(block)
        if "📎 " not in user_display_content:
            user_display_content = f"{user_display_content}\n\n" + "\n".join(summary_lines)
        attachment_llm_context = "\n\n【本轮群聊用户上传的文件】\n" + "\n".join(detail_blocks)

    user_img_data_url = (
        image_base64
        if (image_base64 and image_base64.startswith("data:"))
        else (f"data:image/jpeg;base64,{image_base64}" if image_base64 else None)
    )
    stored_img_url = user_img_data_url
    if user_img_data_url:
        persisted = persist_data_url_image(user_img_data_url, prefix="group_img")
        if persisted and persisted.get("url"):
            stored_img_url = persisted["url"]

    database.add_message(
        conversation_id=group_id,
        role="user",
        content=user_display_content,
        image_url=stored_img_url,
        sender_id="user",
        sender_name="你",
    )

    yield _sse(
        "meta",
        {
            "conversation_id": group_id,
            "persona": persona_id,
            "message_id": message_id or "",
            "is_group": True,
        },
    )

    # 2. Shared live steer distributor: forwards any incoming steer to ALL currently running speaker queues
    active_speaker_steers: set[asyncio.Queue[dict[str, Any] | None]] = set()

    async def _steer_forwarder() -> None:
        if steer_queue is None:
            return
        try:
            while True:
                req = await steer_queue.get()
                if req is None:
                    break
                targets = list(active_speaker_steers)
                if not targets:
                    fut = req.get("ack")
                    if fut and not fut.done():
                        fut.set_result(False)
                    continue
                # Forward to primary active speaker (with ack) and fan out copies to parallel peers
                primary = targets[0]
                await primary.put(req)
                for peer_q in targets[1:]:
                    await peer_q.put(
                        {
                            "prompt": req.get("prompt"),
                            "display": req.get("display"),
                            "image_data_url": req.get("image_data_url"),
                            "ack": None,
                        }
                    )
        except asyncio.CancelledError:
            raise

    steer_fwd_task = asyncio.create_task(_steer_forwarder()) if steer_queue is not None else None

    # 3. Helper to run ONE bot speaker and push SSE events into `out_q`
    try:
        tz = ZoneInfo(cfg["timezone"])
        now_local = datetime.now(tz).strftime("%Y-%m-%d %H:%M %Z")
    except Exception:
        now_local = datetime.now().strftime("%Y-%m-%d %H:%M")

    use_codex = cfg.get("engine_mode", "codex") == "codex" and get_codex_status().get("logged_in")
    codex_model_override = (cfg.get("codex_model") or "").strip() or None
    configured_effort = (
        reasoning_effort_override
        if reasoning_effort_override is not None
        else cfg.get("reasoning_effort", "auto")
    )
    oai = AsyncOpenAI(
        api_key=settings.openai_api_key or "not-set",
        base_url=settings.openai_base_url,
    )

    async def _run_speaker(
        bot: dict[str, Any],
        out_q: asyncio.Queue[tuple[str, Any]],
        wave_hint: str,
        first_speaker_msg_id: str | None = None,
    ) -> dict[str, Any] | None:
        bot_id = bot["id"]
        bot_name = str(bot.get("title") or "Yuki").strip() or "Yuki"
        bot_avatar = _bot_icon_key(bot)
        bot_role = str(bot.get("role_desc") or ("主脑 · 总控与陪伴" if bot.get("kind") == "master" else "专属执行助手")).strip()
        msg_id = first_speaker_msg_id or uuid.uuid4().hex
        local_steer_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        active_speaker_steers.add(local_steer_q)

        tool_events_log: list[str] = []
        text_parts: list[str] = []

        await out_q.put(
            (
                "sse",
                _sse(
                    "speaker_start",
                    {
                        "conversation_id": group_id,
                        "message_id": msg_id,
                        "sender_id": bot_id,
                        "sender_name": bot_name,
                        "sender_avatar": bot_avatar,
                        "sender_role": bot_role,
                        "status": f"{bot_name} 正在思考…",
                    },
                ),
            )
        )

        try:
            all_msgs = database.list_messages(group_id, limit=60)
            t_state = database.get_group_member_thread(group_id, bot_id)
            existing_tid = t_state["codex_thread_id"]
            last_seen_id = t_state["last_seen_msg_id"]
            transcript = _build_incremental_transcript(all_msgs, last_seen_id, bot_id)

            recall_bundle = build_group_recall_context(
                database=database,
                group=group,
                user_message=user_message,
                from_dingtalk=from_dingtalk,
            )
            recalled = recall_bundle["recalled"]
            mem_ctx = ""
            if recalled:
                mem_ctx = "\n\n【相关共享记忆】\n" + "\n".join(
                    f"- [{m['category']}] {m['content']}" for m in recalled
                )

            prompt_body = (
                f"【当前时间：{now_local}｜群聊：{group.get('title', '群聊')}】\n"
                f"{wave_hint}\n\n"
                f"【群聊最新消息记录】\n{transcript}"
                f"{attachment_llm_context}"
                f"{mem_ctx}"
            )
            dev_inst = _build_member_developer_instructions(
                database=database,
                group=group,
                bot=bot,
                members=members,
                persona_id=persona_id,
                from_dingtalk=from_dingtalk,
            )
            effort, effort_label = choose_reasoning_effort(
                user_message=user_message,
                has_image=bool(user_img_data_url),
                configured=configured_effort,
                bot_name=bot_name,
            )
            if effort_label:
                tool_events_log.append(effort_label)
                await out_q.put(
                    (
                        "sse",
                        _sse(
                            "status",
                            {
                                "text": effort_label,
                                "message_id": msg_id,
                                "sender_id": bot_id,
                                "sender_name": bot_name,
                                "sender_avatar": bot_avatar,
                                "sender_role": bot_role,
                            },
                        ),
                    )
                )

            if use_codex:
                async for cev in stream_codex_turn(
                    prompt=prompt_body,
                    developer_instructions=dev_inst,
                    thread_id=existing_tid or None,
                    model=codex_model_override,
                    effort=effort,
                    cwd="/app/project",
                    image_data_url=user_img_data_url,
                    conversation_id=group_id,
                    sender_name=bot_name,
                    sender_session_id=str(bot.get("session_id") or ""),
                    project_id=str(group.get("project_id") or "general"),
                    steer_queue=local_steer_q,
                ):
                    ctype = cev.get("type")
                    if ctype == "thread" and cev.get("thread_id"):
                        database.upsert_group_member_thread(
                            group_id, bot_id, codex_thread_id=str(cev["thread_id"])
                        )
                    elif ctype == "status" and cev.get("text"):
                        st_txt = str(cev["text"])
                        tool_events_log.append(st_txt)
                        await out_q.put(
                            (
                                "sse",
                                _sse(
                                    "status",
                                    {
                                        "text": st_txt,
                                        "message_id": msg_id,
                                        "sender_id": bot_id,
                                        "sender_name": bot_name,
                                        "sender_avatar": bot_avatar,
                                        "sender_role": bot_role,
                                    },
                                ),
                            )
                        )
                    elif ctype == "delta" and cev.get("text"):
                        chunk = str(cev["text"])
                        text_parts.append(chunk)
                        await out_q.put(
                            (
                                "sse",
                                _sse(
                                    "delta",
                                    {
                                        "text": chunk,
                                        "message_id": msg_id,
                                        "sender_id": bot_id,
                                    },
                                ),
                            )
                        )
                    elif ctype == "done":
                        if cev.get("thread_id"):
                            database.upsert_group_member_thread(
                                group_id, bot_id, codex_thread_id=str(cev["thread_id"])
                            )
                        if not text_parts and cev.get("text"):
                            chunk = str(cev["text"])
                            text_parts.append(chunk)
                            await out_q.put(
                                (
                                    "sse",
                                    _sse(
                                        "delta",
                                        {
                                            "text": chunk,
                                            "message_id": msg_id,
                                            "sender_id": bot_id,
                                        },
                                    ),
                                )
                            )
                    elif ctype == "error":
                        err_txt = str(cev.get("message") or "执行出错")
                        text_parts.append(f"⚠️ {err_txt}")
                        await out_q.put(
                            (
                                "sse",
                                _sse(
                                    "delta",
                                    {
                                        "text": f"⚠️ {err_txt}",
                                        "message_id": msg_id,
                                        "sender_id": bot_id,
                                    },
                                ),
                            )
                        )
                        break
            else:
                # OpenAI API fallback if Codex is not logged in
                model_name = (model_override or "").strip() or cfg["default_model"]
                stream = await oai.chat.completions.create(
                    model=model_name,
                    messages=[
                        {"role": "system", "content": dev_inst},
                        {"role": "user", "content": prompt_body},
                    ],
                    stream=True,
                )
                async for chunk_ev in stream:
                    if not chunk_ev.choices:
                        continue
                    d = chunk_ev.choices[0].delta.content or ""
                    if d:
                        text_parts.append(d)
                        await out_q.put(
                            (
                                "sse",
                                _sse(
                                    "delta",
                                    {
                                        "text": d,
                                        "message_id": msg_id,
                                        "sender_id": bot_id,
                                    },
                                ),
                            )
                        )

            final_text = rewrite_sandbox_links("".join(text_parts).strip())
            if not final_text and not tool_events_log:
                return None
            saved = database.add_message(
                conversation_id=group_id,
                role="assistant",
                content=final_text or "（已完成执行）",
                tool_events=tool_events_log,
                message_id=msg_id,
                sender_id=bot_id,
                sender_name=bot_name,
                sender_avatar=bot_avatar,
                sender_role=bot_role,
            )
            database.upsert_group_member_thread(group_id, bot_id, last_seen_msg_id=saved["id"])
            try:
                ev_sens = max_sensitivity(
                    classify_sensitivity(user_message),
                    classify_sensitivity(final_text),
                )
                raw_summary = f"[群聊·{group.get('title', '')}] {final_text[:200]}"
                safe_summary = redact_for_channel(
                    raw_summary,
                    target_visibility=group_vis,
                    sensitivity=ev_sens,
                )
                database.add_team_event(
                    bot_name=bot_name,
                    summary=safe_summary,
                    session_id=str(bot.get("session_id") or ""),
                    conversation_id=group_id,
                    project_id=str(group.get("project_id") or "general"),
                    kind="group_chat",
                    visibility=group_vis,
                    sensitivity=ev_sens,
                    source_conv_id=group_id,
                )
            except Exception:
                pass
            await out_q.put(("sse", _sse("speaker_done", {"message": saved})))
            return saved
        except asyncio.CancelledError:
            partial = "".join(text_parts).strip()
            if partial or tool_events_log:
                try:
                    saved_partial = database.add_message(
                        conversation_id=group_id,
                        role="assistant",
                        content=partial or "（已中止，以上为已执行的思考与工具调用记录）",
                        tool_events=tool_events_log,
                        message_id=msg_id,
                        sender_id=bot_id,
                        sender_name=bot_name,
                        sender_avatar=bot_avatar,
                        sender_role=bot_role,
                    )
                    await out_q.put(("sse", _sse("speaker_done", {"message": saved_partial})))
                except Exception:
                    pass
            raise
        finally:
            active_speaker_steers.discard(local_steer_q)
            while not local_steer_q.empty():
                try:
                    leftover = local_steer_q.get_nowait()
                    if isinstance(leftover, dict):
                        f = leftover.get("ack")
                        if f and not f.done():
                            f.set_result(False)
                except Exception:
                    break

    async def _run_wave(
        wave_bots: list[dict[str, Any]],
        wave_hint: str,
        first_msg_id: str | None = None,
    ) -> AsyncGenerator[tuple[str, Any], None]:
        """Run 1+ bots in parallel, yielding ('sse', frame) live and finally ('results', saved_list)."""
        out_q: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

        async def _worker(idx: int, b: dict[str, Any]) -> dict[str, Any] | None:
            try:
                return await _run_speaker(
                    b,
                    out_q,
                    wave_hint,
                    first_speaker_msg_id=(first_msg_id if idx == 0 else None),
                )
            finally:
                await out_q.put(("worker_done", None))

        tasks = [asyncio.create_task(_worker(i, b)) for i, b in enumerate(wave_bots)]
        remaining = len(tasks)
        try:
            while remaining > 0:
                kind, payload = await out_q.get()
                if kind == "worker_done":
                    remaining -= 1
                else:
                    yield (kind, payload)
            results = []
            for t in tasks:
                res = await t
                if res is not None:
                    results.append(res)
            yield ("results", results)
        except asyncio.CancelledError:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    # 4. Determine initial speaking plan
    is_all_mention, explicit_mentions = _parse_mentions(user_message, members)
    group_mode = str(group.get("group_mode") or "smart")
    all_saved: list[dict[str, Any]] = []
    spoken_ids: set[str] = set()
    used_initial_msg_id = False

    try:
        if is_all_mention or (group_mode == "roundtable" and not explicit_mentions):
            # Roundtable: specialists speak in sequence, then master Yuki summarizes
            specialists = [m for m in members if m.get("kind") != "master"]
            masters = [m for m in members if m.get("kind") == "master"]
            order = specialists + masters
            for idx, bot in enumerate(order):
                is_final_host = bot.get("kind") == "master" and len(order) > 1
                hint = (
                    "【圆桌总结轮】群内所有成员已发表观点，请你作为主脑整合各方意见，指出共识与分歧，给出清晰可落地的结论。"
                    if is_final_host
                    else f"【圆桌讨论 第 {idx + 1}/{len(order)} 位发言】请结合你的职责发表独立见解，可回应前面队友的观点，简洁精炼，不要客套。"
                )
                mid_arg = message_id if not used_initial_msg_id else None
                used_initial_msg_id = True
                async for kind, payload in _run_wave([bot], hint, first_msg_id=mid_arg):
                    if kind == "sse":
                        yield payload
                    elif kind == "results":
                        all_saved.extend(payload)
                        spoken_ids.add(bot["id"])
        else:
            # Wave 0: either user's explicit @mentions (parallel!) or smart coordinator host
            if explicit_mentions:
                initial_wave = explicit_mentions
                wave_hint = (
                    "【用户点名发言】用户在群里直接 @ 了你，请紧扣你的职责直接响应或动手查证。"
                    if len(initial_wave) == 1
                    else "【用户并发点名】用户同时 @ 了多位成员，请聚焦属于你职责的那一部分，简洁高效输出。"
                )
            else:
                recent_hist = database.list_messages(group_id, limit=12)
                host = _pick_best_initial_speaker(user_message, members, recent_messages=recent_hist)
                initial_wave = [host]
                if host.get("kind") == "master":
                    wave_hint = (
                        "【智能调度群聊】用户未点名特定成员。若问题简单直接简洁回答；若明显属于群内某位专职成员的职责，不要自己越权跑运维工具，直接简短说明并 `@对方名字` 交给 TA。"
                    )
                else:
                    wave_hint = (
                        "【智能路由】系统根据话题职责/连续对话把用户的问题直接交给了你。请直接、简洁地回答或动手处理；无需多余客套，也不用再转给 Yuki 除非确实需要跨人协调。"
                    )

            current_wave = initial_wave
            for hop in range(MAX_AUTO_HOPS + 1):
                if not current_wave:
                    break
                mid_arg = message_id if not used_initial_msg_id else None
                used_initial_msg_id = True
                wave_saved: list[dict[str, Any]] = []
                async for kind, payload in _run_wave(current_wave, wave_hint, first_msg_id=mid_arg):
                    if kind == "sse":
                        yield payload
                    elif kind == "results":
                        wave_saved = payload
                        all_saved.extend(payload)
                for b in current_wave:
                    spoken_ids.add(b["id"])

                if hop >= MAX_AUTO_HOPS:
                    break

                # Scan wave replies for `@Teammate` handoffs (never re-trigger someone who already spoke!)
                next_wave: list[dict[str, Any]] = []
                next_seen: set[str] = set()
                for msg_item in wave_saved:
                    _, mentioned = _parse_mentions(str(msg_item.get("content") or ""), members)
                    for mb in mentioned:
                        if mb["id"] not in spoken_ids and mb["id"] not in next_seen:
                            next_seen.add(mb["id"])
                            next_wave.append(mb)
                if not next_wave:
                    break
                current_wave = next_wave
                wave_hint = (
                    "【队友接力 @ 了你】请承接上面队友的讨论与指派，直接推进或给出你的专业结论；若任务已收尾，不要再无谓 @ 其他人。"
                )

        if all_saved:
            schedule_auto_memory(
                database,
                user_message,
                "\n".join(f"[{m.get('sender_name', '')}] {m.get('content', '')[:800]}" for m in all_saved),
                bot_name=str(group.get("title") or "群聊"),
                project_id=str(group.get("project_id") or "general"),
                conversation_id=group_id,
                kind="group_chat",
                visibility=group_vis,
                from_dingtalk=from_dingtalk,
            )

        yield _sse(
            "done",
            {
                "message": all_saved[-1] if all_saved else None,
                "messages": all_saved,
            },
        )
    finally:
        if steer_fwd_task is not None:
            steer_fwd_task.cancel()
