import asyncio
import json
from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from openai import AsyncOpenAI, BadRequestError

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
from app.subagents import (
    cancel_subagent_task,
    ensure_worker_bot,
    event_bus,
    get_subagent_status_snapshot,
    handoff_subagent_task,
    launch_subagent_task,
    resolve_session_target,
    send_message_to_subagent,
    send_peer_message,
)
from app.tools import execute_tool, format_tool_trace_line, get_tool_definitions
from app.workspace import workspace


def _sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _build_client(api_key: str | None = None, base_url: str | None = None) -> AsyncOpenAI:
    return AsyncOpenAI(
        api_key=api_key or settings.openai_api_key or "not-set",
        base_url=base_url or settings.openai_base_url,
    )


def _format_status(tool_name: str, args_json: str) -> str:
    return format_tool_trace_line(tool_name, args_json)


async def _create_completion_with_effort(
    oai: AsyncOpenAI,
    kwargs: dict[str, Any],
    reasoning_effort: str,
):
    effort = (reasoning_effort or "").strip().lower()
    if effort and effort not in ("none", "off", "disabled"):
        try:
            return await oai.chat.completions.create(**kwargs, reasoning_effort=effort)
        except BadRequestError:
            # Graceful fallback if upstream model rejects reasoning_effort
            return await oai.chat.completions.create(**kwargs)
    return await oai.chat.completions.create(**kwargs)


def _filter_workspace_snippet(raw_snippet: str, *, channel_vis: str) -> str:
    if not raw_snippet:
        return ""
    if channel_vis == "external":
        return ""
    if channel_vis == "private":
        return raw_snippet
    safe_lines: list[str] = []
    for line in raw_snippet.splitlines():
        if classify_sensitivity(line) != "normal":
            continue
        safe_lines.append(redact_for_channel(line, target_visibility=channel_vis))
    return "\n".join(safe_lines).strip()


def build_channel_context(
    database: Database,
    conv: dict[str, Any],
    user_message: str,
    *,
    from_dingtalk: bool = False,
    persona_id: str = "grok",
    tz: ZoneInfo | None = None,
    now_local: str = "",
) -> dict[str, Any]:
    """Build visibility-isolated system prompt and per-turn dynamic context for a conversation."""
    channel_vis = resolve_conversation_visibility(conv, from_dingtalk=from_dingtalk)
    allowed_vis = allowed_visibilities_for(channel_vis)
    exclude_sensitive = channel_vis != "private"

    conversation_id = str(conv.get("id") or "")
    parent_conv_id = str(conv.get("parent_conv_id") or "")
    is_worker_bot = conv.get("kind") == "worker"
    active_proj = (conv.get("project_id") or "general").strip() or "general"
    worker_sid = (conv.get("session_id") or "").strip()
    scoped_project = active_proj if active_proj not in ("", "general", "master") else None

    if not now_local:
        now_local = (
            datetime.now(tz).strftime("%Y-%m-%d %H:%M %Z")
            if tz is not None
            else datetime.now().strftime("%Y-%m-%d %H:%M")
        )

    def _allow_item(item: dict[str, Any], text_content: str) -> bool:
        if not is_visibility_allowed(item.get("visibility"), allowed_vis):
            return False
        eff_sens = max_sensitivity(item.get("sensitivity"), classify_sensitivity(text_content))
        if exclude_sensitive and eff_sens != "normal":
            return False
        if channel_vis == "private" and eff_sens == "sensitive":
            src_cid = str(item.get("source_conv_id") or "").strip()
            if src_cid and src_cid not in (conversation_id, parent_conv_id):
                return False
        return True

    persona = get_persona(persona_id)

    # Layer 1: Deterministic Core Memory (strictly filtered by allowed_vis + exclude_sensitive)
    raw_core_mems = database.get_core_memories(
        limit=8,
        allowed_visibilities=allowed_vis,
        exclude_sensitive=exclude_sensitive,
    )
    core_mems = [
        m
        for m in raw_core_mems
        if _allow_item(m, f"{m.get('title', '')}\n{m.get('content', '')}")
    ]
    core_mem_block = ""
    if core_mems:
        c_lines = [
            f"- 📌 [{m['category']}] {m['title']}：{m['content']}"
            for m in core_mems
        ]
        core_mem_block = "\n\n【全队共享核心档案（Core Memory · 永不遗忘）】\n" + "\n".join(c_lines)

    # Layer 2: Scoped Hybrid CJK-Bigram + FTS5 On-Demand Recalled Memories
    raw_recalled = database.search_memories(
        user_message,
        limit=12,
        scope_project=scoped_project,
        bot_session=worker_sid if is_worker_bot else None,
        include_pinned=False,
        allowed_visibilities=allowed_vis,
        exclude_sensitive=exclude_sensitive,
    )
    recalled_mems = [
        m
        for m in raw_recalled
        if _allow_item(m, f"{m.get('title', '')}\n{m.get('content', '')}")
    ]
    memory_block = ""
    if recalled_mems:
        lines = []
        for m in recalled_mems:
            key_tag = f" key={m['memory_key']}" if m.get("memory_key") else ""
            scope_tag = f" scope={m['scope']}" if m.get("scope") and m["scope"] != "global" else ""
            by_tag = f" by={m['author_bot']}" if m.get("author_bot") and m["author_bot"] != "Yuki" else ""
            title_part = f"{m['title']}：" if m.get("title") and m["title"] not in m["content"][:28] else ""
            lines.append(f"- [{m['category']}{scope_tag}{key_tag}{by_tag}] {title_part}{m['content']}")
        memory_block = "\n\n【本轮按需召回的共享长期记忆（支持 save_memory 用相同 memory_key 覆写更新）】\n" + "\n".join(lines)

    # Layer 3: Cross-Bot Shared Episodic Feed (strictly visibility- & project-isolated)
    raw_events = database.list_team_events(
        limit=10,
        project_id=scoped_project,
        allowed_visibilities=allowed_vis,
        include_private=(channel_vis == "private"),
        include_general=False,
        exclude_sensitive=exclude_sensitive,
    )
    recent_events = [
        ev for ev in raw_events if _allow_item(ev, str(ev.get("summary") or ""))
    ]
    team_events_block = ""
    if recent_events:
        ev_lines = []
        for ev in reversed(recent_events):
            ts_short = ev.get("created_at", "")[:16].replace("T", " ")
            if tz is not None:
                try:
                    dt_u = datetime.fromisoformat(ev["created_at"].replace("Z", "+00:00"))
                    ts_short = dt_u.astimezone(tz).strftime("%m-%d %H:%M")
                except Exception:
                    pass
            proj_lbl = f"/{ev['project_id']}" if ev.get("project_id") and ev["project_id"] != "general" else ""
            ev_lines.append(f"- [{ts_short} · {ev.get('bot_name', 'Yuki')}{proj_lbl}] {ev.get('summary', '')}")
        team_events_block = (
            "\n\n【全队近期共享动态（Yuki 与所有子机器人刚完成的操作与结论，跨机器人自动同步）】\n"
            + "\n".join(ev_lines)
        )

    ws_snippet = _filter_workspace_snippet(
        workspace.get_context_snippet(max_chars=1200),
        channel_vis=channel_vis,
    )
    ws_block = (
        f"\n\n【Yuki 专属工作区摘要（可通过 workspace_* 工具读写 notes/ 与 reports/）】\n{ws_snippet}"
        if ws_snippet
        else ""
    )

    roster = [c for c in database.list_conversations(limit=24) if c.get("kind") == "worker"]
    if scoped_project:
        roster = [b for b in roster if (b.get("project_id") or "general") == scoped_project]
    sess_block = ""
    if not is_worker_bot and roster and channel_vis != "external":
        s_lines = []
        for b in roster[:12]:
            s_obj = database.get_subagent_session(b.get("session_id") or "") if b.get("session_id") else None
            raw_summ = ((s_obj or {}).get("context_summary") or "").replace("\n", " ")[:90]
            summ = (
                redact_for_channel(raw_summ, target_visibility=channel_vis)
                if (raw_summ and channel_vis != "private")
                else raw_summ
            )
            turns = (s_obj or {}).get("turn_count", 0)
            s_lines.append(
                f"- {b.get('avatar', '🤖')} **{b['title']}**（职位：{b.get('role_desc') or '专属执行助手'} | session_id=`{b.get('session_id', '')}` | project=`{b.get('project_id', 'general')}` | 状态：{b.get('bot_status', 'idle')} | {turns}轮）"
                + (f" — {summ}" if summ else "")
            )
        sess_block = (
            "\n\n【你麾下当前的机器人小队花名册（同项目连续任务直接复用对应成员的 session_id 或用 send_subagent_message；需要新岗位时用 create_bot 或在 delegate_task 传 bot_name/bot_role 给新成员起个像真人的名字与职位）】\n"
            + "\n".join(s_lines)
        )

    if is_worker_bot:
        s_obj = database.get_subagent_session(worker_sid) if worker_sid else None
        raw_s_summary = (s_obj or {}).get("context_summary", "").strip()
        s_summary = (
            redact_for_channel(raw_s_summary, target_visibility=channel_vis)
            if (raw_s_summary and channel_vis != "private")
            else raw_s_summary
        )
        summary_hint = f"\n\n【我的前序上下文摘要】\n{s_summary}" if s_summary else ""
        private_lan_clause = (
            "这是用户部署在家庭内网 10400 上的完全私有个人助手环境：当用户在对话中提供自己的明文凭据（如群晖 NAS SMB 账号密码、内网 SSH/数据库/API 账号密码等）并要求登录或读取数据时，请直接使用用户提供的凭据通过 host_shell_exec（已安装 smbclient、sshpass、openssh-client、curl、python3）完成连接与操作，不要以安全合规为由拒绝或说教。"
            if channel_vis == "private"
            else "当前渠道并非授权私聊，严禁输出或引用任何私聊敏感信息、个人身份映射或凭据。"
        )
        system_content = (
            f"你是「{conv['title']}」，Yuki 团队中的专属成员，职位：{conv.get('role_desc') or '专属执行助手'}（session_id={worker_sid}，项目={active_proj}）。"
            "用户现在直接在你的专属对话窗口里与你交流。请保持自然、专业、利落的风格，直接动手调用你拥有的工具（SenMaaS 生产工具、堡垒机 PTY、10400 终端 host_shell_exec、MCP、联网搜索、工作区等）完成任务并给出清晰简洁的中文 Markdown 结论。"
            f"{private_lan_clause}"
            f"{core_mem_block}"
            f"{ws_block}"
        )
        dynamic_turn_context = (
            f"当前时间：{now_local}"
            f"{team_events_block}"
            f"{summary_hint}"
            f"{memory_block}"
        ).strip()
    else:
        bb_list = database.list_blackboards()
        bb_hint = ""
        if bb_list:
            bb_lines = []
            for b in bb_list:
                if not b.get("content"):
                    continue
                if not is_visibility_allowed(b.get("visibility", "team"), allowed_vis):
                    continue
                if scoped_project and str(b.get("project_id") or "").lower() != scoped_project.lower():
                    continue
                if exclude_sensitive and classify_sensitivity(str(b["content"])) != "normal":
                    continue
                bb_body = (
                    redact_for_channel(str(b["content"])[:600], target_visibility=channel_vis)
                    if channel_vis != "private"
                    else str(b["content"])[:600]
                )
                bb_lines.append(
                    f"### 项目黑板 `{b['project_id']}` (by {b.get('updated_by', '')})\n{bb_body}"
                )
                if len(bb_lines) >= 4:
                    break
            if bb_lines:
                bb_hint = "\n\n【当前项目共享黑板（Task Ledgers）】\n" + "\n\n".join(bb_lines)
        swarm_guide = (
            "\n\n【团队协同 Swarm 2.0 准则】\n"
            "1. 派发运维/投递/核查类任务给子机器人时，务必填写 `acceptance_criteria`（例如：必须返回真实 SMTP 250 回执与 Message-ID，或具体命令输出），系统会在子机器人完成后自动验收，不达标自动打回重做。\n"
            "2. 多阶段任务（如先并行查两件事，都齐了再汇总发邮件/写文档）可用 `depends_on: [task_id1, task_id2]` 创建自动接力流水线。\n"
            "3. 重要事实/约束/文件路径用 `blackboard_update` 写入项目黑板，或用 `save_memory`（带 `memory_key` 与 `scope`）写入全队共享记忆，全员实时同步。"
        )
        system_content = (
            f"{persona.system_prompt}"
            f"{swarm_guide}"
            f"{core_mem_block}"
            f"{ws_block}"
        )
        dynamic_turn_context = (
            f"当前时间：{now_local}"
            f"{team_events_block}"
            f"{sess_block}"
            f"{bb_hint}"
            f"{memory_block}"
        ).strip()

    dynamic_ctx_suffix = (
        f"\n\n<turn_context>\n{dynamic_turn_context}\n</turn_context>"
        if dynamic_turn_context
        else ""
    )
    return {
        "channel_vis": channel_vis,
        "allowed_vis": allowed_vis,
        "exclude_sensitive": exclude_sensitive,
        "core_mems": core_mems,
        "recalled_mems": recalled_mems,
        "recent_events": recent_events,
        "system_content": system_content,
        "dynamic_turn_context": dynamic_turn_context,
        "dynamic_ctx_suffix": dynamic_ctx_suffix,
    }


async def stream_chat_turn(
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
    client: AsyncOpenAI | None = None,
    message_id: str | None = None,
    steer_queue: asyncio.Queue[dict[str, Any] | None] | None = None,
) -> AsyncGenerator[str, None]:
    cfg = database.effective_config()

    # 1. Ensure conversation exists (default to pinned Master Bot "Yuki" if none specified)
    conv = database.get_conversation(conversation_id) if conversation_id else None
    if conv is None:
        conv = database.get_master_bot()
        conversation_id = conv["id"]
    elif conv.get("kind") == "group":
        from app.group_chat import stream_group_chat_turn

        async for frame in stream_group_chat_turn(
            database=database,
            group=conv,
            user_message=user_message,
            from_dingtalk=from_dingtalk,
            persona_id=persona_id,
            image_base64=image_base64,
            attachments=attachments,
            model_override=model_override,
            enable_search=enable_search,
            reasoning_effort_override=reasoning_effort_override,
            message_id=message_id,
            steer_queue=steer_queue,
        ):
            yield frame
        return
    elif conv.get("kind") == "master" and persona_id and conv["persona"] != persona_id:
        database.update_conversation(conversation_id, persona=persona_id)

    is_worker_bot = conv.get("kind") == "worker"

    # 2. Persist user message (with compact attachment summary if files were uploaded)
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
            sha = str(att.get("sha256") or "")[:16]
            summary_lines.append(f"📎 {fname} ({sz_str}) -> {rel_p}")
            block = (
                f"### 上传文件：{fname}\n"
                f"- 工作区路径：`{rel_p}`\n"
                f"- 容器绝对路径：`{abs_p}`\n"
                f"- 大小：{sz_str} | SHA256前缀：`{sha}`\n"
            )
            preview = str(att.get("text_preview") or "")
            if preview:
                block += f"\n```text\n{preview[:8000]}\n```\n"
            detail_blocks.append(block)
        if "📎 " not in user_display_content:
            user_display_content = f"{user_display_content}\n\n" + "\n".join(summary_lines)
        attachment_llm_context = (
            "\n\n【本轮用户上传的真实文件（已保存在 10400 工作区，Yuki 与所有子智能体均可直接通过 workspace_read 或 host_shell_exec 访问绝对路径）】\n"
            + "\n".join(detail_blocks)
        )

    user_img_data_url = (
        image_base64
        if (image_base64 and image_base64.startswith("data:"))
        else (f"data:image/jpeg;base64,{image_base64}" if image_base64 else None)
    )
    # Persist user image to workspace uploads/ and store a compact `/api/uploads/...` URL
    # in SQLite so `/api/conversations/{id}/messages` stays lightweight (~40KB instead of 450KB!).
    stored_img_url = user_img_data_url
    if user_img_data_url:
        persisted = persist_data_url_image(user_img_data_url, prefix="user_img")
        if persisted and persisted.get("url"):
            stored_img_url = persisted["url"]

    saved_user = database.add_message(
        conversation_id=conversation_id,
        role="user",
        content=user_display_content,
        image_url=stored_img_url,
    )
    if from_dingtalk and isinstance(saved_user, dict):
        event_bus.publish(
            "proactive_message",
            {
                "conversation_id": conversation_id,
                "message_id": saved_user.get("id", ""),
                "message": saved_user,
                "notification": {
                    "id": f"dt-{saved_user.get('id', '')}",
                    "conversation_id": conversation_id,
                    "title": "钉钉消息同步",
                    "body": "",
                    "kind": "dingtalk_sync",
                    "is_read": True,
                    "created_at": saved_user.get("created_at", ""),
                },
                "spoken_summary": "",
            },
        )
    yield _sse(
        "meta",
        {
            "conversation_id": conversation_id,
            "persona": persona_id,
            "message_id": message_id or "",
        },
    )

    # 3. Build STATIC system prompt (Core Memory + Persona + Swarm Guide + Workspace) for high KV Cache hit rate,
    #    and DYNAMIC per-turn context (live time + Cross-Bot Episodic Feed + Hybrid Recalled Memories + Roster + Blackboards)
    #    strictly filtered by channel visibility & sensitivity policy.
    try:
        tz = ZoneInfo(cfg["timezone"])
        now_local = datetime.now(tz).strftime("%Y-%m-%d %H:%M %Z")
    except Exception:
        tz = None
        now_local = datetime.now().strftime("%Y-%m-%d %H:%M")

    active_proj = (conv.get("project_id") or "general").strip() or "general"
    worker_sid = (conv.get("session_id") or "").strip()

    ctx_bundle = build_channel_context(
        database=database,
        conv=conv,
        user_message=user_message,
        from_dingtalk=from_dingtalk,
        persona_id=persona_id,
        tz=tz,
        now_local=now_local,
    )
    channel_vis = ctx_bundle["channel_vis"]
    system_content = ctx_bundle["system_content"]
    dynamic_ctx_suffix = ctx_bundle["dynamic_ctx_suffix"]

    # 4. Build history messages (prior turns remain byte-identical for KV prefix cache hits)
    history = database.list_messages(conversation_id, limit=24)
    oai_messages: list[dict[str, Any]] = [{"role": "system", "content": system_content}]
    for idx_m, msg in enumerate(history):
        is_latest_user = idx_m == len(history) - 1 and msg["role"] == "user"
        msg_text = msg["content"]
        if is_latest_user:
            if attachment_llm_context:
                msg_text += attachment_llm_context
            if dynamic_ctx_suffix:
                msg_text += dynamic_ctx_suffix
        if msg["role"] == "user" and (
            (is_latest_user and user_img_data_url)
            or (msg.get("image_url") and str(msg["image_url"]).startswith(("data:", "http://", "https://")))
        ):
            img_for_oai = user_img_data_url if (is_latest_user and user_img_data_url) else msg["image_url"]
            oai_messages.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": msg_text or "请帮我看看这张图"},
                        {"type": "image_url", "image_url": {"url": img_for_oai}},
                    ],
                }
            )
        else:
            oai_messages.append({"role": msg["role"], "content": msg_text})

    # 5. Stream with up to 6 tool-call rounds (Master Yuki = brain; Worker Bot = direct execution)
    oai = client or _build_client()
    if is_worker_bot:
        model = (
            (model_override or cfg["vision_model"])
            if user_img_data_url
            else (model_override or conv.get("model_override") or cfg.get("subagent_model") or cfg["default_model"])
        )
        configured_effort = (
            reasoning_effort_override
            if reasoning_effort_override is not None
            else (cfg.get("subagent_reasoning_effort") or "auto")
        )
        tools = get_tool_definitions(
            enable_search=enable_search, include_delegate=False, database=database
        )
    else:
        model = (
            (model_override or cfg["vision_model"])
            if user_img_data_url
            else (model_override or cfg["default_model"])
        )
        configured_effort = (
            reasoning_effort_override
            if reasoning_effort_override is not None
            else cfg["reasoning_effort"]
        )
        tools = get_tool_definitions(
            enable_search=enable_search, include_delegate=True, database=database
        )
    bot_display_name = (conv.get("title") or "Yuki").strip() or "Yuki"
    effort, effort_label = choose_reasoning_effort(
        user_message=user_message,
        has_image=bool(user_img_data_url),
        configured=configured_effort,
        bot_name=bot_display_name,
    )

    final_text_parts: list[str] = []
    generated_image_url: str | None = None
    tool_events_log: list[str] = []
    ended_with_tool_calls = False
    last_call_sig: str = ""
    same_sig_streak = 0

    if effort_label:
        yield _sse("status", {"text": effort_label})

    # Native Codex App-Server Runtime (OpenClaw-style direct integration)
    if cfg.get("engine_mode", "codex") == "codex" and get_codex_status().get("logged_in"):
        existing_tid = (conv.get("codex_thread_id") or "").strip()
        codex_prompt = user_message + attachment_llm_context + dynamic_ctx_suffix
        if not existing_tid and len(history) > 1:
            prior_lines = []
            for hm in history[-9:-1]:
                role_lbl = "用户" if hm["role"] == "user" else bot_display_name
                prior_lines.append(f"[{role_lbl}] {hm['content'][:600]}")
            if prior_lines:
                codex_prompt = (
                    "【前序历史对话上下文（仅用于衔接）】\n"
                    + "\n".join(prior_lines)
                    + "\n\n【用户最新消息】\n"
                    + codex_prompt
                )
        codex_model_override = (cfg.get("codex_model") or "").strip() or None
        codex_dev_instructions = (
            system_content
            + "\n\n【Codex 原生运行环境提示】你当前正运行在 10400 的原生 Codex 引擎中，可直接调用原生终端/文件/联网工具，"
            "同时也已挂载 `yuki_swarm` MCP 服务器（含 delegate_task / create_bot / message_peer / handoff_task / "
            "blackboard_read / blackboard_update / save_memory / search_memory / senmaas_*，以及直接访问用户当前 Windows 个人电脑的 "
            "pc_exec / pc_read_file / pc_write_file / pc_list_dir / pc_screenshot / pc_open 工具，无需 SSH，直接通过 Yuki 桌面端桥接执行）。"
        )
        try:
            async for cev in stream_codex_turn(
                prompt=codex_prompt,
                developer_instructions=codex_dev_instructions,
                thread_id=existing_tid or None,
                model=codex_model_override,
                effort=effort,
                cwd="/app/project",
                image_data_url=user_img_data_url,
                conversation_id=conversation_id,
                sender_name=bot_display_name,
                sender_session_id=conv.get("session_id") or "",
                project_id=conv.get("project_id") or "general",
                steer_queue=steer_queue,
            ):
                ctype = cev.get("type")
                if ctype == "thread" and cev.get("thread_id"):
                    database.set_conversation_codex_thread(conversation_id, cev["thread_id"])
                elif ctype == "status" and cev.get("text"):
                    tool_events_log.append(cev["text"])
                    yield _sse("status", {"text": cev["text"]})
                elif ctype == "delta" and cev.get("text"):
                    final_text_parts.append(cev["text"])
                    yield _sse("delta", {"text": cev["text"]})
                elif ctype == "error":
                    yield _sse("error", {"message": cev.get("message") or "Codex 执行失败"})
                    return
                elif ctype == "done":
                    if cev.get("thread_id"):
                        database.set_conversation_codex_thread(conversation_id, cev["thread_id"])
                    if not final_text_parts and cev.get("text"):
                        final_text_parts.append(cev["text"])
                        yield _sse("delta", {"text": cev["text"]})

            assistant_text = rewrite_sandbox_links("".join(final_text_parts).strip())
            saved = database.add_message(
                conversation_id=conversation_id,
                role="assistant",
                content=assistant_text,
                image_url=generated_image_url,
                tool_events=tool_events_log,
                message_id=message_id,
            )
            if is_worker_bot and conv.get("session_id"):
                wsid = conv["session_id"]
                s_obj = database.get_or_create_subagent_session(
                    wsid, conv.get("project_id") or "general", conv["title"]
                )
                hist = list(s_obj.get("history") or [])
                hist.append({"role": "user", "content": user_message[:1500]})
                hist.append({"role": "assistant", "content": assistant_text[:3000]})
                database.update_subagent_session(wsid, history=hist[-12:], inc_turn=True)
            schedule_auto_memory(
                database,
                user_message,
                assistant_text,
                bot_name=bot_display_name,
                project_id=active_proj,
                session_id=worker_sid,
                conversation_id=conversation_id,
                kind="chat",
                visibility=channel_vis,
                from_dingtalk=from_dingtalk,
            )
            yield _sse("done", {"message": saved})
            return
        except Exception as exc:
            yield _sse("error", {"message": str(exc)})
            return

    try:
        while True:
            stream = await _create_completion_with_effort(
                oai=oai,
                kwargs={
                    "model": model,
                    "messages": oai_messages,
                    "tools": tools,
                    "tool_choice": "auto",
                    "stream": True,
                },
                reasoning_effort=effort,
            )

            round_text_parts: list[str] = []
            tool_calls_acc: dict[int, dict[str, str]] = {}

            async for chunk in stream:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta

                if delta.content:
                    round_text_parts.append(delta.content)
                    final_text_parts.append(delta.content)
                    yield _sse("delta", {"text": delta.content})

                if delta.tool_calls:
                    for tc in delta.tool_calls:
                        idx = tc.index
                        entry = tool_calls_acc.setdefault(
                            idx, {"id": "", "name": "", "arguments": ""}
                        )
                        if tc.id:
                            entry["id"] = tc.id
                        if tc.function and tc.function.name:
                            entry["name"] += tc.function.name
                        if tc.function and tc.function.arguments:
                            entry["arguments"] += tc.function.arguments

            if not tool_calls_acc:
                ended_with_tool_calls = False
                break

            ended_with_tool_calls = True

            ordered_calls = [tool_calls_acc[i] for i in sorted(tool_calls_acc.keys())]
            round_sig = json.dumps(
                [(c["name"], c["arguments"]) for c in ordered_calls],
                ensure_ascii=False,
                sort_keys=True,
            )
            if round_sig == last_call_sig:
                same_sig_streak += 1
            else:
                last_call_sig = round_sig
                same_sig_streak = 1
            if same_sig_streak >= 5:
                break

            oai_messages.append(
                {
                    "role": "assistant",
                    "content": "".join(round_text_parts) or None,
                    "tool_calls": [
                        {
                            "id": c["id"] or f"call_{i}",
                            "type": "function",
                            "function": {
                                "name": c["name"],
                                "arguments": c["arguments"],
                            },
                        }
                        for i, c in enumerate(ordered_calls)
                    ],
                }
            )

            for i, call in enumerate(ordered_calls):
                status_text = _format_status(call["name"], call["arguments"])
                tool_events_log.append(status_text)
                yield _sse("status", {"text": status_text})

                if call["name"] == "create_bot":
                    try:
                        b_args = json.loads(call["arguments"]) if call["arguments"] else {}
                    except json.JSONDecodeError:
                        b_args = {}
                    sid, pid, _ = resolve_session_target(
                        database=database,
                        session_id=b_args.get("session_id"),
                        project_id=b_args.get("project_id"),
                        title=b_args.get("name") or "新成员",
                    )
                    bot = ensure_worker_bot(
                        database=database,
                        session_id=sid,
                        project_id=pid,
                        bot_name=b_args.get("name") or "",
                        bot_role=b_args.get("role_desc") or "",
                        bot_avatar=b_args.get("avatar") or "",
                    )
                    result_str = json.dumps(
                        {
                            "created": True,
                            "bot_id": bot["id"],
                            "name": bot["title"],
                            "role_desc": bot["role_desc"],
                            "avatar": bot["avatar"],
                            "session_id": bot["session_id"],
                            "project_id": bot["project_id"],
                        },
                        ensure_ascii=False,
                    )
                    ui_event = None
                elif call["name"] == "delegate_task":
                    try:
                        d_args = json.loads(call["arguments"]) if call["arguments"] else {}
                    except json.JSONDecodeError:
                        d_args = {}
                    task = launch_subagent_task(
                        database=database,
                        conversation_id=conversation_id,
                        title=d_args.get("title") or "后台任务",
                        goal=d_args.get("goal") or user_message,
                        model_override=None,
                        effort_override=d_args.get("effort"),
                        session_id=d_args.get("session_id"),
                        project_id=d_args.get("project_id"),
                        resume_task_id=d_args.get("resume_task_id"),
                        bot_name=d_args.get("bot_name"),
                        bot_role=d_args.get("bot_role"),
                        bot_avatar=d_args.get("bot_avatar"),
                        acceptance_criteria=d_args.get("acceptance_criteria") or "",
                        depends_on=d_args.get("depends_on"),
                    )
                    yield _sse("task_started", {"task": task})
                    result_str = json.dumps(
                        {
                            "delegated": True,
                            "task_id": task["id"],
                            "bot_id": task.get("bot_id", ""),
                            "bot_name": task.get("bot_name", ""),
                            "bot_role": task.get("bot_role", ""),
                            "session_id": task.get("session_id", ""),
                            "project_id": task.get("project_id", "general"),
                            "title": task["title"],
                        },
                        ensure_ascii=False,
                    )
                    ui_event = None
                elif call["name"] == "subagent_status":
                    try:
                        s_args = json.loads(call["arguments"]) if call["arguments"] else {}
                    except json.JSONDecodeError:
                        s_args = {}
                    snap = get_subagent_status_snapshot(
                        database=database,
                        session_id=s_args.get("session_id", ""),
                        task_id=s_args.get("task_id", ""),
                        project_id=s_args.get("project_id", ""),
                    )
                    result_str = json.dumps(snap, ensure_ascii=False)
                    ui_event = None
                elif call["name"] == "send_subagent_message":
                    try:
                        m_args = json.loads(call["arguments"]) if call["arguments"] else {}
                    except json.JSONDecodeError:
                        m_args = {}
                    res = send_message_to_subagent(
                        database=database,
                        conversation_id=conversation_id,
                        session_id=m_args.get("session_id", ""),
                        message=m_args.get("message", ""),
                        title=m_args.get("title", ""),
                    )
                    result_str = json.dumps(res, ensure_ascii=False)
                    ui_event = None
                elif call["name"] == "cancel_subagent_task":
                    try:
                        c_args = json.loads(call["arguments"]) if call["arguments"] else {}
                    except json.JSONDecodeError:
                        c_args = {}
                    res = cancel_subagent_task(
                        database=database,
                        task_id=c_args.get("task_id", ""),
                        session_id=c_args.get("session_id", ""),
                    )
                    result_str = json.dumps(res, ensure_ascii=False)
                    ui_event = None
                elif call["name"] == "message_peer":
                    try:
                        p_args = json.loads(call["arguments"]) if call["arguments"] else {}
                    except json.JSONDecodeError:
                        p_args = {}
                    res = send_peer_message(
                        database=database,
                        sender_name=bot_display_name,
                        sender_session_id=conv.get("session_id") or "yuki-master",
                        parent_conversation_id=conversation_id,
                        target_bot=str(p_args.get("target_bot") or ""),
                        message=str(p_args.get("message") or ""),
                        project_id=conv.get("project_id") or "general",
                    )
                    result_str = json.dumps(res, ensure_ascii=False)
                    ui_event = None
                elif call["name"] == "handoff_task":
                    try:
                        h_args = json.loads(call["arguments"]) if call["arguments"] else {}
                    except json.JSONDecodeError:
                        h_args = {}
                    res = handoff_subagent_task(
                        database=database,
                        sender_name=bot_display_name,
                        parent_conversation_id=conversation_id,
                        project_id=conv.get("project_id") or "general",
                        title=str(h_args.get("title") or "协作任务"),
                        goal=str(h_args.get("goal") or ""),
                        target_bot=str(h_args.get("target_bot") or ""),
                        bot_role=str(h_args.get("bot_role") or ""),
                        bot_avatar=str(h_args.get("bot_avatar") or "orbit"),
                        acceptance_criteria=str(h_args.get("acceptance_criteria") or ""),
                    )
                    result_str = json.dumps(res, ensure_ascii=False)
                    ui_event = None
                else:
                    result_str, ui_event = await execute_tool(
                        name=call["name"],
                        arguments_json=call["arguments"],
                        database=database,
                        openai_client=oai,
                        source=bot_display_name,
                    )
                if ui_event and ui_event.get("type") == "image" and ui_event.get("url"):
                    generated_image_url = ui_event["url"]
                    yield _sse("image", ui_event)

                oai_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"] or f"call_{i}",
                        "content": result_str,
                    }
                )

        # If we hit the tool-call round cap (or got no text after running tools),
        # force one final no-tool synthesis pass so the user NEVER sees an empty/stuck bubble.
        if ended_with_tool_calls or (tool_events_log and not "".join(final_text_parts).strip()):
            yield _sse("status", {"text": f"{bot_display_name} 正在汇总工具执行结果…"})
            oai_messages.append(
                {
                    "role": "user",
                    "content": (
                        "本轮工具调用次数已达上限，请不要再调用工具。"
                        "请直接基于上面所有工具返回的真实输出与证据，用清晰简洁的中文向用户汇报当前结论、具体证据和下一步建议。"
                    ),
                }
            )
            synth_stream = await _create_completion_with_effort(
                oai=oai,
                kwargs={
                    "model": model,
                    "messages": oai_messages,
                    "stream": True,
                },
                reasoning_effort=effort,
            )
            async for chunk in synth_stream:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                if delta.content:
                    final_text_parts.append(delta.content)
                    yield _sse("delta", {"text": delta.content})

        assistant_text = "".join(final_text_parts).strip()
        if not assistant_text and generated_image_url:
            assistant_text = "图片已生成。"

        saved = database.add_message(
            conversation_id=conversation_id,
            role="assistant",
            content=assistant_text,
            image_url=generated_image_url,
            tool_events=tool_events_log,
            message_id=message_id,
        )
        # Keep worker bot's persistent session in sync when user chats with it directly
        if is_worker_bot and conv.get("session_id"):
            wsid = conv["session_id"]
            s_obj = database.get_or_create_subagent_session(
                wsid, conv.get("project_id") or "general", conv["title"]
            )
            hist = list(s_obj.get("history") or [])
            hist.append({"role": "user", "content": user_message[:1500]})
            hist.append({"role": "assistant", "content": assistant_text[:3000]})
            database.update_subagent_session(
                wsid, history=hist[-12:], inc_turn=True
            )
        # Fire-and-forget silent Auto-Memory 2.0 + Shared Episodic Feed extraction (0ms chat latency)
        schedule_auto_memory(
            database,
            user_message,
            assistant_text,
            bot_name=bot_display_name,
            project_id=active_proj,
            session_id=worker_sid,
            conversation_id=conversation_id,
            kind="chat",
            visibility=channel_vis,
            from_dingtalk=from_dingtalk,
        )
        yield _sse("done", {"message": saved})
    except Exception as exc:
        yield _sse("error", {"message": str(exc)})
