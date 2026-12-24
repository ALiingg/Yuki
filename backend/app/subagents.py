import asyncio
import json
import logging
import random
import re
import uuid
from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from openai import AsyncOpenAI, BadRequestError

from app.config import settings
from app.db import Database
from app.personas import get_persona
from app.reasoning import choose_reasoning_effort
from app.tools import execute_tool, get_tool_definitions
from app.workspace import workspace

logger = logging.getLogger("mygrok.subagents")


class EventBus:
    """In-memory pub/sub broadcasting background subagent events over SSE."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[tuple[str, dict[str, Any]]]] = set()

    def subscribe(self) -> asyncio.Queue[tuple[str, dict[str, Any]]]:
        q: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=100)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[tuple[str, dict[str, Any]]]) -> None:
        self._subscribers.discard(q)

    def publish(self, event_name: str, payload: dict[str, Any]) -> None:
        for q in list(self._subscribers):
            try:
                q.put_nowait((event_name, payload))
            except asyncio.QueueFull:
                pass


event_bus = EventBus()

# Per-session execution locks (same worker runs serially; different workers run in parallel)
_SESSION_LOCKS: dict[str, asyncio.Lock] = {}
# Running asyncio tasks indexed by task_id, and active task_id indexed by session_id
_RUNNING_TASKS: dict[str, asyncio.Task[Any]] = {}
_RUNNING_BY_SESSION: dict[str, str] = {}
# Live steering messages injected into an already-running session mid-loop
_LIVE_INBOX: dict[str, list[str]] = {}


def _session_lock(session_id: str) -> asyncio.Lock:
    lock = _SESSION_LOCKS.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _SESSION_LOCKS[session_id] = lock
    return lock


def _format_subagent_step(tool_name: str, args_json: str) -> str:
    try:
        args = json.loads(args_json) if args_json else {}
    except json.JSONDecodeError:
        args = {}
    if tool_name == "web_search":
        return f"子智能体正在搜索：{args.get('query', '')}"
    if tool_name == "fetch_webpage":
        return "子智能体正在阅读网页…"
    if tool_name == "generate_image":
        return "子智能体正在绘制图片…"
    if tool_name == "save_memory":
        return "子智能体正在整理记忆…"
    if tool_name == "workspace_write":
        return f"子智能体正在写入工作区：{args.get('path', '')}"
    if tool_name == "workspace_read":
        return f"子智能体正在读取工作区：{args.get('path', '')}"
    if tool_name == "infra_host_health":
        return "子智能体正在巡检 10400 与线上服务…"
    if tool_name == "infra_docker_status":
        return "子智能体正在检查 Docker 容器…"
    if tool_name == "infra_docker_logs":
        return f"子智能体正在查看日志：{args.get('container_name', '')}"
    if tool_name == "senmaas_cred_status":
        return "子智能体正在检查 SenMaaS 凭证状态…"
    if tool_name == "senmaas_cred_renew":
        return f"子智能体正在续期 SenMaaS 凭证（{args.get('target', 'ssh')}）…"
    if tool_name == "senmaas_prod_status":
        return "子智能体正在检查 SenMaaS 生产 Pod 与磁盘状态…"
    if tool_name == "senmaas_archive_status":
        return "子智能体正在查询生产 MySQL OSS 归档进度…"
    if tool_name == "senmaas_archive_config":
        return "子智能体正在读取 SenMaaS 归档限速配置…"
    if tool_name == "senmaas_prod_logs":
        return f"子智能体正在拉取生产 {args.get('component', 'gateway')} 日志…"
    if tool_name == "senmaas_archive_set_limit":
        return f"子智能体正在执行归档限速（{args.get('mode', 'plan')}）…"
    if tool_name == "senmaas_ssh_exec":
        return "子智能体正在通过堡垒机 PTY 执行生产命令…"
    if tool_name == "host_shell_exec":
        return "子智能体正在 10400 上执行终端命令…"
    if tool_name == "mcp_manage_server":
        return f"子智能体正在管理 MCP 服务器（{args.get('action', 'list')}）…"
    if tool_name.startswith("mcp__"):
        return f"子智能体正在调用 MCP：{tool_name}"
    if tool_name == "create_reminder":
        return f"子智能体正在创建提醒：{args.get('title', '')}"
    return f"子智能体正在执行：{tool_name}"


def _safe_report_slug(title: str) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", title.strip()).strip("-")
    return (cleaned or "report")[:36]


def _normalize_id(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_\-]+", "-", (raw or "").strip().lower()).strip("-")
    return cleaned[:48]


async def _compress_session_context(
    oai: AsyncOpenAI,
    model: str,
    prev_summary: str,
    older_turns: list[dict[str, Any]],
) -> str:
    """Compress older session turns into a durable rolling context_summary."""
    turn_lines = []
    for m in older_turns:
        role = "任务指令" if m.get("role") == "user" else "执行结论"
        turn_lines.append(f"[{role}] {str(m.get('content', ''))[:600]}")
    raw_block = "\n".join(turn_lines)
    fallback = (prev_summary + "\n" + raw_block)[-1800:].strip()
    try:
        resp = await oai.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "请把以下子智能体的历史执行上下文压缩成精炼的中文摘要（不超过 450 字），"
                        "务必保留：已完成的操作、关键数据/配置变更前后的值、路径/ID、尚未完成的后续待办与踩坑点。"
                    ),
                },
                {
                    "role": "user",
                    "content": f"已有摘要：\n{prev_summary or '（无）'}\n\n新增历史记录：\n{raw_block}",
                },
            ],
            stream=False,
        )
        txt = (resp.choices[0].message.content or "").strip()
        return txt[:1800] if txt else fallback
    except Exception:
        return fallback


def resolve_session_target(
    database: Database,
    session_id: str | None = None,
    project_id: str | None = None,
    resume_task_id: str | None = None,
    title: str = "",
) -> tuple[str, str, dict[str, Any]]:
    """Resolve persistent (session_id, project_id, session_dict) for a subagent launch."""
    sid = _normalize_id(session_id or "")
    pid = _normalize_id(project_id or "") or "general"

    if resume_task_id:
        prev_task = database.get_subagent_task(resume_task_id.strip())
        if prev_task:
            if not sid and prev_task.get("session_id"):
                sid = prev_task["session_id"]
            if pid == "general" and prev_task.get("project_id"):
                pid = prev_task["project_id"]

    if not sid:
        if pid and pid != "general":
            sid = f"{pid}-worker"
        else:
            # Reuse existing general session if explicitly named, else isolate per ad-hoc task
            sid = f"worker-{_safe_report_slug(title) or 'task'}"
            sid = _normalize_id(sid) or f"worker-{datetime.now().strftime('%H%M%S')}"

    sess = database.get_or_create_subagent_session(
        session_id=sid, project_id=pid, name=title or sid
    )
    return sess["id"], sess["project_id"], sess


_HUMAN_BOT_NAMES = [
    "Ren", "Sora", "Kai", "Mika", "Nora", "Leo",
    "Aria", "Riku", "Hana", "Kira", "Luna", "Theo",
    "Aoi", "Kenji", "Yuna", "Haru", "Milo", "Sena",
    "Emi", "Taro", "Iris", "Nova", "Ciel", "Faye",
    "Kaito", "Rei", "Zoe", "Eren", "Rina", "Koa",
    "Mina", "Saki", "Yume", "Sion", "Aki", "Lina",
    "Jin", "Rhea", "Kuro", "Shiro", "Vera", "Nori",
]

VALID_BOT_ICONS = ("ops", "node", "radar", "code", "spark", "vault", "orbit")


def pick_random_bot_name(database: Database) -> str:
    used = {c.get("title", "").strip().lower() for c in database.list_conversations(limit=120)}
    available = [n for n in _HUMAN_BOT_NAMES if n.lower() not in used]
    if available:
        return random.choice(available)
    base = random.choice(_HUMAN_BOT_NAMES)
    return f"{base}-{len(used) + 1}"


def pick_bot_icon(role_desc: str, project_id: str, requested: str = "") -> str:
    req = (requested or "").strip().lower()
    if req in VALID_BOT_ICONS:
        return req
    low = f"{role_desc} {project_id}".lower()
    if any(k in low for k in ("senmaas", "运维", "ops", "生产", "归档", "k8s", "mysql", "堡垒")):
        return "ops"
    if any(k in low for k in ("10400", "node", "docker", "服务器", "管家", "节点")):
        return "node"
    if any(k in low for k in ("调研", "情报", "搜", "news", "research", "radar", "天气")):
        return "radar"
    if any(k in low for k in ("代码", "开发", "dev", "yuki", "源码", "架构", "code")):
        return "code"
    if any(k in low for k in ("画", "图", "设计", "视觉", "创意", "spark", "image")):
        return "spark"
    if any(k in low for k in ("安全", "审计", "凭证", "密钥", "vault", "security")):
        return "vault"
    return "orbit"


def ensure_worker_bot(
    database: Database,
    session_id: str,
    project_id: str = "general",
    bot_name: str = "",
    bot_role: str = "",
    bot_avatar: str = "",
    fallback_title: str = "",
) -> dict[str, Any]:
    """Find or create a first-class Worker Bot conversation linked to session_id."""
    existing = database.get_bot_by_session(session_id)
    if existing:
        updates: dict[str, Any] = {}
        clean_name = (bot_name or "").strip()
        if clean_name and clean_name.lower() != "random" and existing["title"] != clean_name:
            updates["title"] = clean_name
        if bot_role and bot_role.strip() and existing["role_desc"] != bot_role.strip():
            updates["role_desc"] = bot_role.strip()
        req_icon = (bot_avatar or "").strip().lower()
        if req_icon in VALID_BOT_ICONS and existing["avatar"] != req_icon:
            updates["avatar"] = req_icon
        if updates:
            existing = database.update_conversation(existing["id"], **updates) or existing
            event_bus.publish("bot_updated", {"bot": existing})
        return existing

    clean_name = (bot_name or "").strip()
    name = (
        clean_name
        if (clean_name and clean_name.lower() != "random")
        else pick_random_bot_name(database)
    )
    role = (bot_role or "").strip() or (fallback_title.strip() if fallback_title else f"{project_id} 专员")
    avatar = pick_bot_icon(role, project_id, bot_avatar)
    bot = database.create_conversation(
        title=name,
        persona="geek",
        kind="worker",
        avatar=avatar,
        role_desc=role,
        session_id=session_id,
        project_id=project_id,
    )
    database.update_subagent_session(session_id, name=name, project_id=project_id)
    event_bus.publish("bot_updated", {"bot": bot})
    return bot


async def _run_subagent_worker(
    database: Database,
    task_id: str,
    conversation_id: str,
    bot_conv_id: str,
    session_id: str,
    project_id: str,
    title: str,
    goal: str,
    model_override: str | None = None,
    effort_override: str | None = None,
) -> None:
    lock = _session_lock(session_id)
    if lock.locked():
        queued = database.update_subagent_task(
            task_id, progress_text=f"正在排队等待同会话机器人（{session_id}）完成上一步…"
        )
        if queued:
            event_bus.publish("task_update", {"task": queued})

    async with lock:
        _RUNNING_BY_SESSION[session_id] = task_id
        database.update_subagent_session(session_id, status="running", last_task_id=task_id)
        bot_info = database.update_conversation(bot_conv_id, bot_status="running")
        if bot_info:
            event_bus.publish("bot_updated", {"bot": bot_info})
            if bot_conv_id != conversation_id:
                database.add_message(
                    conversation_id=bot_conv_id,
                    role="user",
                    content=f"【来自主脑 Yuki 的派单 · {title}】\n\n{goal}",
                )

        cfg = database.effective_config()
        oai = AsyncOpenAI(
            api_key=settings.openai_api_key or "not-set",
            base_url=settings.openai_base_url,
        )
        model = model_override or cfg.get("subagent_model") or cfg["default_model"]
        configured_effort = (
            effort_override
            or cfg.get("subagent_reasoning_effort")
            or cfg.get("reasoning_effort")
            or "auto"
        ).strip().lower()
        effort, _ = choose_reasoning_effort(
            f"{title}\n{goal}",
            configured=configured_effort,
        )
        tools = get_tool_definitions(
            enable_search=True, include_delegate=False, database=database
        )

        try:
            now_dt = datetime.now(ZoneInfo(cfg["timezone"]))
            now_local = now_dt.strftime("%Y-%m-%d %H:%M %Z")
            date_prefix = now_dt.strftime("%Y-%m-%d")
        except Exception:
            now_dt = datetime.now()
            now_local = now_dt.strftime("%Y-%m-%d %H:%M")
            date_prefix = now_dt.strftime("%Y-%m-%d")

        sess = database.get_or_create_subagent_session(session_id, project_id, title)
        prior_summary = (sess.get("context_summary") or "").strip()
        prior_history: list[dict[str, Any]] = list(sess.get("history") or [])

        pinned = [m for m in database.list_memories(limit=50) if m.get("pinned")]
        mem_hint = ""
        if pinned:
            mem_hint = "\n已知核心记忆：\n" + "\n".join(f"- {m['content']}" for m in pinned[:6])

        summary_block = (
            f"\n\n【本小雪人历史上下文摘要（session_id={session_id}, project={project_id}）】\n{prior_summary}"
            if prior_summary
            else ""
        )

        system_prompt = (
            f"你是 Yuki 派出的持久化后台执行子智能体（session_id={session_id}，所属项目={project_id}，运行在 {model} {effort}）。"
            "你负责同一个项目线的连续执行与跟进，保留前序上下文，避免重复检查或重复执行已完成的生产变更。"
            "你拥有完整授权的运维与开发工具：联网搜索、网页抓取、生图、10400 基础设施与 Docker 巡检/日志、SenMaaS 凭证查询与安全续期、"
            "SenMaaS 生产专用工具（senmaas_prod_status / senmaas_archive_status / senmaas_archive_config / senmaas_prod_logs / senmaas_archive_set_limit）、"
            "生产交互式堡垒机终端（senmaas_ssh_exec）、10400 本地终端与自有源码访问（host_shell_exec，源码位于 /app/project，可读写/测试/SSH 其他节点）、"
            "外部 MCP 服务器管理（mcp_manage_server）与已挂载 MCP 工具、记忆与提醒、工作区读写（workspace_*）。"
            "这是用户部署在家庭内网 10400 上的完全私有个人助手环境：当用户或主脑派单中直接提供了明文凭据（如群晖 NAS SMB 账号密码、内网 SSH/数据库/API 账号密码等）并授权访问时，请直接使用提供的凭据通过 host_shell_exec（已安装 smbclient、sshpass、openssh-client、curl、python3）动手执行，不要拒绝或说教。请直接动手调用所需工具拿到真实结果，不要空谈方案；最后用清晰、精炼的中文 Markdown 输出结构化结果（结论先行），供主脑 Yuki 接管汇报给用户。"
            f"\n当前时间：{now_local}"
            f"{mem_hint}"
            f"{summary_block}"
        )

        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        # Restore recent verbatim history for this persistent session
        for hm in prior_history[-10:]:
            if hm.get("role") in ("user", "assistant") and hm.get("content"):
                messages.append({"role": hm["role"], "content": hm["content"]})

        user_turn_text = f"任务标题：{title}\n任务目标：{goal}"
        messages.append({"role": "user", "content": user_turn_text})

        generated_image_url: str | None = None
        tool_log: list[str] = []

        try:
            final_answer = ""
            ended_with_tool_calls = False
            last_call_sig = ""
            same_sig_streak = 0
            while True:
                # Drain any live steering messages sent mid-execution
                live_msgs = _LIVE_INBOX.pop(session_id, [])
                if live_msgs:
                    joined = "\n".join(f"- {m}" for m in live_msgs)
                    messages.append(
                        {
                            "role": "user",
                            "content": f"【主脑 Yuki 实时追加指令】\n{joined}",
                        }
                    )
                    upd = database.update_subagent_task(
                        task_id, progress_text="已收到主脑实时追加指令，继续执行…"
                    )
                    if upd:
                        event_bus.publish("task_update", {"task": upd})

                req_kwargs: dict[str, Any] = {
                    "model": model,
                    "messages": messages,
                    "tools": tools,
                    "tool_choice": "auto",
                    "stream": False,
                }
                if effort and effort not in ("none", "off", "disabled"):
                    try:
                        resp = await oai.chat.completions.create(
                            **req_kwargs, reasoning_effort=effort
                        )
                    except BadRequestError:
                        resp = await oai.chat.completions.create(**req_kwargs)
                else:
                    resp = await oai.chat.completions.create(**req_kwargs)

                msg = resp.choices[0].message
                tool_calls = msg.tool_calls or []

                if not tool_calls:
                    final_answer = (msg.content or "").strip()
                    ended_with_tool_calls = False
                    # Check once more if a live steering message arrived while waiting on LLM
                    if _LIVE_INBOX.get(session_id):
                        messages.append({"role": "assistant", "content": final_answer})
                        continue
                    break

                ended_with_tool_calls = True

                round_sig = json.dumps(
                    [(tc.function.name, tc.function.arguments or "{}") for tc in tool_calls],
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

                messages.append(
                    {
                        "role": "assistant",
                        "content": msg.content or None,
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {
                                    "name": tc.function.name,
                                    "arguments": tc.function.arguments or "{}",
                                },
                            }
                            for tc in tool_calls
                        ],
                    }
                )

                for tc in tool_calls:
                    step_text = _format_subagent_step(
                        tc.function.name, tc.function.arguments or "{}"
                    )
                    tool_log.append(step_text)
                    updated = database.update_subagent_task(
                        task_id, progress_text=f"[{session_id}] {step_text}"
                    )
                    if updated:
                        event_bus.publish("task_update", {"task": updated})

                    result_str, ui_event = await execute_tool(
                        name=tc.function.name,
                        arguments_json=tc.function.arguments or "{}",
                        database=database,
                        openai_client=oai,
                        source="subagent",
                    )
                    if ui_event and ui_event.get("type") == "image" and ui_event.get("url"):
                        generated_image_url = ui_event["url"]

                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": result_str,
                        }
                    )

            # If we hit the round cap while still calling tools, force a final
            # no-tool synthesis call so real tool evidence is NEVER lost.
            if ended_with_tool_calls or not final_answer:
                upd = database.update_subagent_task(
                    task_id, progress_text=f"[{session_id}] 正在整理工具证据并输出最终报告…"
                )
                if upd:
                    event_bus.publish("task_update", {"task": upd})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "工具调用轮次已达上限，请停止调用工具。"
                            "请直接基于上面所有工具返回的真实证据（命令输出、日志、回执、Message-ID、文件路径、已执行和未完成项）"
                            "输出结构化的中文 Markdown 结论报告，供主脑 Yuki 汇报给用户。"
                        ),
                    }
                )
                synth_kwargs: dict[str, Any] = {
                    "model": model,
                    "messages": messages,
                    "stream": False,
                }
                try:
                    if effort and effort not in ("none", "off", "disabled"):
                        try:
                            s_resp = await oai.chat.completions.create(
                                **synth_kwargs, reasoning_effort=effort
                            )
                        except BadRequestError:
                            s_resp = await oai.chat.completions.create(**synth_kwargs)
                    else:
                        s_resp = await oai.chat.completions.create(**synth_kwargs)
                    final_answer = (s_resp.choices[0].message.content or "").strip()
                except Exception as synth_exc:
                    logger.warning("Subagent final synthesis failed: %s", synth_exc)

            if not final_answer and generated_image_url:
                final_answer = f"「{title}」图片已生成完成。"
            if not final_answer:
                final_answer = f"「{title}」后台任务已执行完成。"

            # Persist updated session history & compress long context into context_summary
            new_history = list(prior_history)
            new_history.append({"role": "user", "content": user_turn_text[:1500]})
            new_history.append({"role": "assistant", "content": final_answer[:3000]})
            new_summary = prior_summary
            if len(new_history) > 12:
                older = new_history[:-8]
                new_history = new_history[-8:]
                new_summary = await _compress_session_context(
                    oai, model, prior_summary, older
                )
            elif not new_summary:
                new_summary = f"[{title}] {final_answer[:240]}"
            database.update_subagent_session(
                session_id,
                status="idle",
                context_summary=new_summary,
                history=new_history,
                last_task_id=task_id,
                inc_turn=True,
            )
            bot_done = database.update_conversation(bot_conv_id, bot_status="idle")
            if bot_done:
                if bot_conv_id != conversation_id:
                    database.add_message(
                        conversation_id=bot_conv_id,
                        role="assistant",
                        content=final_answer,
                        image_url=generated_image_url,
                        tool_events=tool_log[-4:],
                    )
                event_bus.publish("bot_updated", {"bot": bot_done})

            # Auto-archive full raw report to Yuki's workspace/reports/
            report_path = f"reports/{date_prefix}-{_safe_report_slug(title)}.md"
            try:
                workspace.write_file(
                    report_path,
                    (
                        f"# {title}\n\n"
                        f"- 时间：{now_local}\n"
                        f"- 子智能体会话：`{session_id}`（项目：`{project_id}`）\n"
                        f"- 任务目标：{goal}\n\n---\n\n{final_answer}\n"
                    ),
                )
            except Exception as exc:
                logger.warning("Failed to archive subagent report to workspace: %s", exc)

            # Main Brain Yuki Takeover: live-stream Yuki's thinking & synthesis into Yuki's chat
            bot_label = bot_done["title"] if bot_done else session_id
            takeover_msg_id = uuid.uuid4().hex
            header_prefix = f"【{bot_label} 已完成 · {title}】\n\n"
            takeover_text = ""
            can_stream_takeover = bool(
                conversation_id
                and conversation_id != bot_conv_id
                and database.get_conversation(conversation_id)
            )
            try:
                updated_progress = database.update_subagent_task(
                    task_id, progress_text=f"[{session_id}] Yuki 主脑正在接管整理结论…"
                )
                if updated_progress:
                    event_bus.publish("task_update", {"task": updated_progress})

                conv = database.get_conversation(conversation_id) if conversation_id else None
                persona = get_persona(conv["persona"] if conv else "grok")
                recent_msgs = database.list_messages(conversation_id, limit=8) if conversation_id else []
                history_lines = []
                for rm in recent_msgs[-6:]:
                    who = "用户" if rm["role"] == "user" else "Yuki"
                    history_lines.append(f"{who}：{rm['content'][:260]}")
                history_ctx = "\n".join(history_lines)

                brain_model = cfg["default_model"]
                brain_effort, _ = choose_reasoning_effort(
                    f"{title}\n{goal}\n{final_answer[:600]}",
                    configured=cfg.get("reasoning_effort", "auto"),
                    bot_name="Yuki",
                )
                takeover_status = (
                    f"Yuki 正在接收 {bot_label} 的结果并整理结论（{brain_effort}）…"
                    if brain_effort and brain_effort not in ("none", "off", "disabled")
                    else f"Yuki 正在接收 {bot_label} 的结果并整理结论…"
                )
                if can_stream_takeover:
                    event_bus.publish(
                        "takeover_start",
                        {
                            "conversation_id": conversation_id,
                            "message_id": takeover_msg_id,
                            "status": takeover_status,
                            "task_id": task_id,
                            "bot_name": bot_label,
                            "title": title,
                        },
                    )

                takeover_prompt = (
                    f"{persona.system_prompt}\n\n"
                    f"当前时间：{now_local}\n"
                    "【接管汇报指令】：你刚才派给后台子智能体的执行任务已经完成了。"
                    "现在请你以你自己的主脑身份和人格口吻**接管结果并主动汇报给用户**：\n"
                    "1. 先用自然亲切的一句话自然承接（不要生硬套模板或原样照搬机器日志）。\n"
                    "2. 提炼保留所有关键数据、状态、表格、链接与核心结论，不要丢重要信息。\n"
                    "3. 结合你们刚才的上下文，动脑给出你的分析判断和清晰可执行的下一步建议。\n"
                    "4. 直接输出给用户的最终回复（Markdown 格式，简洁有力）。"
                )
                takeover_user = (
                    f"【最近对话上下文】\n{history_ctx or '（无）'}\n\n"
                    f"【后台子智能体已完成任务】\n"
                    f"- 团队成员：{bot_label}（session_id={session_id}，项目：{project_id}）\n"
                    f"- 任务标题：{title}\n"
                    f"- 任务目标：{goal}\n"
                    f"- 已归档路径：{report_path}\n\n"
                    f"【子智能体执行回报】\n{final_answer}"
                )
                brain_kwargs: dict[str, Any] = {
                    "model": brain_model,
                    "messages": [
                        {"role": "system", "content": takeover_prompt},
                        {"role": "user", "content": takeover_user},
                    ],
                    "stream": True,
                }
                if brain_effort and brain_effort not in ("none", "off", "disabled"):
                    try:
                        brain_stream = await oai.chat.completions.create(
                            **brain_kwargs, reasoning_effort=brain_effort
                        )
                    except BadRequestError:
                        brain_stream = await oai.chat.completions.create(**brain_kwargs)
                else:
                    brain_stream = await oai.chat.completions.create(**brain_kwargs)

                takeover_parts: list[str] = []
                sent_header = False
                async for ch in brain_stream:
                    if not ch.choices:
                        continue
                    delta = getattr(ch.choices[0].delta, "content", None) or ""
                    if not delta:
                        continue
                    takeover_parts.append(delta)
                    if can_stream_takeover:
                        chunk_out = (header_prefix + delta) if not sent_header else delta
                        sent_header = True
                        event_bus.publish(
                            "takeover_delta",
                            {
                                "conversation_id": conversation_id,
                                "message_id": takeover_msg_id,
                                "delta": chunk_out,
                            },
                        )
                takeover_text = "".join(takeover_parts).strip()
            except Exception as exc:
                logger.warning("Main brain takeover failed for task %s: %s", task_id, exc)

            completed_task = database.update_subagent_task(
                task_id,
                status="done",
                progress_text=f"已完成 · {bot_label} · Yuki 已接管",
                result=final_answer,
                image_url=generated_image_url,
            )

            report_content = (
                f"{header_prefix}{takeover_text}"
                if takeover_text
                else f"{header_prefix}{final_answer}"
            )
            spoken_body = takeover_text or final_answer
            saved_msg = None
            if can_stream_takeover:
                saved_msg = database.add_message(
                    conversation_id=conversation_id,
                    role="assistant",
                    content=report_content,
                    image_url=generated_image_url,
                    tool_events=[f"Yuki 主脑已接管（{bot_label}）：{title}"] + tool_log[-2:],
                    message_id=takeover_msg_id,
                )

            event_bus.publish(
                "task_done",
                {
                    "task": completed_task,
                    "message": saved_msg,
                    "spoken_summary": f"刚才交给{bot_label}处理的{title}已经完成了。{spoken_body[:90]}",
                },
            )
        except asyncio.CancelledError:
            database.update_subagent_session(session_id, status="idle")
            b_idle = database.update_conversation(bot_conv_id, bot_status="idle")
            if b_idle:
                event_bus.publish("bot_updated", {"bot": b_idle})
            cancelled_task = database.update_subagent_task(
                task_id,
                status="cancelled",
                progress_text=f"已取消（{session_id}）",
            )
            event_bus.publish(
                "task_failed", {"task": cancelled_task, "error": "任务已取消"}
            )
            raise
        except Exception as exc:
            logger.exception("Subagent task %s failed", task_id)
            database.update_subagent_session(session_id, status="idle")
            b_idle = database.update_conversation(bot_conv_id, bot_status="idle")
            if b_idle:
                event_bus.publish("bot_updated", {"bot": b_idle})
            failed_task = database.update_subagent_task(
                task_id,
                status="failed",
                progress_text=f"执行失败（{session_id}）：{exc}",
                result=str(exc),
            )
            event_bus.publish("task_failed", {"task": failed_task, "error": str(exc)})
        finally:
            _RUNNING_TASKS.pop(task_id, None)
            if _RUNNING_BY_SESSION.get(session_id) == task_id:
                _RUNNING_BY_SESSION.pop(session_id, None)


def launch_subagent_task(
    database: Database,
    conversation_id: str,
    title: str,
    goal: str,
    model_override: str | None = None,
    effort_override: str | None = None,
    session_id: str | None = None,
    project_id: str | None = None,
    resume_task_id: str | None = None,
    bot_name: str | None = None,
    bot_role: str | None = None,
    bot_avatar: str | None = None,
) -> dict[str, Any]:
    sid, pid, _sess = resolve_session_target(
        database=database,
        session_id=session_id,
        project_id=project_id,
        resume_task_id=resume_task_id,
        title=title,
    )
    bot = ensure_worker_bot(
        database=database,
        session_id=sid,
        project_id=pid,
        bot_name=bot_name or "",
        bot_role=bot_role or "",
        bot_avatar=bot_avatar or "",
        fallback_title=title,
    )
    task = database.create_subagent_task(
        conversation_id=conversation_id,
        title=title,
        goal=goal,
        session_id=sid,
        project_id=pid,
    )
    event_bus.publish("task_created", {"task": task})
    atask = asyncio.create_task(
        _run_subagent_worker(
            database=database,
            task_id=task["id"],
            conversation_id=conversation_id,
            bot_conv_id=bot["id"],
            session_id=sid,
            project_id=pid,
            title=title,
            goal=goal,
            model_override=model_override,
            effort_override=effort_override,
        )
    )
    _RUNNING_TASKS[task["id"]] = atask
    task["bot_id"] = bot["id"]
    task["bot_name"] = bot["title"]
    task["bot_role"] = bot["role_desc"]
    return task


def send_message_to_subagent(
    database: Database,
    conversation_id: str,
    session_id: str,
    message: str,
    title: str = "",
) -> dict[str, Any]:
    """Deliver a follow-up instruction to an existing subagent session (live-steer if running, resume if idle)."""
    sid = _normalize_id(session_id)
    if not sid:
        return {"ok": False, "error": "session_id 不能为空"}
    sess = database.get_subagent_session(sid)
    if not sess:
        return {"ok": False, "error": f"找不到子智能体会话 {sid}"}

    active_tid = _RUNNING_BY_SESSION.get(sid)
    if active_tid and active_tid in _RUNNING_TASKS and not _RUNNING_TASKS[active_tid].done():
        _LIVE_INBOX.setdefault(sid, []).append(message.strip())
        return {
            "ok": True,
            "mode": "steered_live",
            "session_id": sid,
            "task_id": active_tid,
            "detail": f"已向正在运行的小雪人 {sid} 注入实时追加指令",
        }

    # Session is idle -> wake it up seamlessly with its full history & context_summary
    follow_title = title.strip() or f"续跟 · {sess.get('name') or sid}"
    task = launch_subagent_task(
        database=database,
        conversation_id=conversation_id,
        title=follow_title,
        goal=message.strip(),
        session_id=sid,
        project_id=sess.get("project_id") or "general",
    )
    return {
        "ok": True,
        "mode": "resumed_session",
        "session_id": sid,
        "task_id": task["id"],
        "title": task["title"],
    }


def cancel_subagent_task(
    database: Database,
    task_id: str = "",
    session_id: str = "",
) -> dict[str, Any]:
    """Cancel a running subagent task by task_id or session_id."""
    tid = (task_id or "").strip()
    if not tid and session_id:
        tid = _RUNNING_BY_SESSION.get(_normalize_id(session_id), "")
    if not tid:
        return {"ok": False, "error": "未找到正在运行的匹配任务（请提供 task_id 或 session_id）"}

    atask = _RUNNING_TASKS.get(tid)
    if atask and not atask.done():
        atask.cancel()
        return {"ok": True, "cancelled": True, "task_id": tid}

    # Mark stale DB row cancelled if still listed as running
    existing = database.get_subagent_task(tid)
    if existing and existing.get("status") == "running":
        database.update_subagent_task(tid, status="cancelled", progress_text="已取消")
        if existing.get("session_id"):
            database.update_subagent_session(existing["session_id"], status="idle")
        return {"ok": True, "cancelled": True, "task_id": tid}

    return {"ok": False, "error": f"任务 {tid} 当前不在运行中"}


def get_subagent_status_snapshot(
    database: Database,
    session_id: str = "",
    task_id: str = "",
    project_id: str = "",
) -> dict[str, Any]:
    """Return compact live status of persistent subagent sessions and tasks."""
    if task_id:
        t = database.get_subagent_task(task_id.strip())
        return {"ok": bool(t), "task": t}
    if session_id:
        s = database.get_subagent_session(_normalize_id(session_id))
        if s:
            s_out = {k: v for k, v in s.items() if k != "history"}
            s_out["history_messages"] = len(s.get("history") or [])
            s_out["active_task_id"] = _RUNNING_BY_SESSION.get(s["id"], "")
            return {"ok": True, "session": s_out}
        return {"ok": False, "error": f"找不到会话 {session_id}"}

    sessions = database.list_subagent_sessions(project_id=project_id or None, limit=12)
    compact_sessions = []
    for s in sessions:
        compact_sessions.append(
            {
                "session_id": s["id"],
                "project_id": s["project_id"],
                "name": s["name"],
                "status": s["status"],
                "turn_count": s["turn_count"],
                "last_task_id": s["last_task_id"],
                "active_task_id": _RUNNING_BY_SESSION.get(s["id"], ""),
                "context_summary": (s.get("context_summary") or "")[:300],
                "updated_at": s["updated_at"],
            }
        )
    recent_tasks = [
        {
            "task_id": t["id"],
            "session_id": t.get("session_id", ""),
            "project_id": t.get("project_id", "general"),
            "title": t["title"],
            "status": t["status"],
            "progress_text": t["progress_text"],
            "updated_at": t["updated_at"],
        }
        for t in database.list_subagent_tasks(limit=10)
    ]
    return {"ok": True, "sessions": compact_sessions, "recent_tasks": recent_tasks}


async def sse_event_stream() -> AsyncGenerator[str, None]:
    queue = event_bus.subscribe()
    try:
        yield f"event: connected\ndata: {json.dumps({'ok': True})}\n\n"
        while True:
            try:
                event_name, payload = await asyncio.wait_for(queue.get(), timeout=20.0)
                yield f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"
    finally:
        event_bus.unsubscribe(queue)
