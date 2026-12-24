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

from app.codex_runtime import get_codex_status, stream_codex_turn
from app.config import settings
from app.db import Database
from app.personas import get_persona
from app.reasoning import choose_reasoning_effort
from app.tools import execute_tool, format_tool_trace_line, get_tool_definitions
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
    return format_tool_trace_line(tool_name, args_json)


def _tool_result_failed(result_str: str) -> bool:
    try:
        parsed = json.loads(result_str)
        if isinstance(parsed, dict):
            if parsed.get("ok") is False or parsed.get("error"):
                return True
            rc = parsed.get("returncode")
            if isinstance(rc, int) and rc != 0:
                return True
    except Exception:
        pass
    return False


def _resolve_peer_bot(database: Database, target_bot: str) -> dict[str, Any] | None:
    needle = (target_bot or "").strip().lower()
    if not needle:
        return None
    convs = database.list_conversations(limit=60)
    for c in convs:
        if c.get("kind") != "worker":
            continue
        if (
            (c.get("session_id") or "").strip().lower() == needle
            or (c.get("title") or "").strip().lower() == needle
            or (c.get("id") or "").strip().lower() == needle
        ):
            return c
    for c in convs:
        if c.get("kind") != "worker":
            continue
        if needle in (c.get("title") or "").strip().lower() or needle in (c.get("session_id") or "").strip().lower():
            return c
    return None


def send_peer_message(
    database: Database,
    sender_name: str,
    sender_session_id: str,
    parent_conversation_id: str,
    target_bot: str,
    message: str,
    project_id: str = "general",
) -> dict[str, Any]:
    """Allow any bot (or Yuki) to message a peer teammate directly."""
    clean_msg = (message or "").strip()
    if not clean_msg:
        return {"ok": False, "error": "message 不能为空"}
    needle = (target_bot or "").strip().lower()
    if needle in ("yuki", "master", "yuki-master", "主脑"):
        database.update_blackboard(
            project_id,
            f"### 来自 @{sender_name} 给主脑 Yuki 的同步\n{clean_msg}",
            updated_by=sender_name,
            mode="append",
        )
        return {"ok": True, "mode": "posted_to_blackboard", "target": "Yuki"}

    peer = _resolve_peer_bot(database, target_bot)
    if not peer:
        return {"ok": False, "error": f"未找到名为 {target_bot} 的队友机器人"}
    peer_sid = peer.get("session_id") or ""
    if not peer_sid:
        return {"ok": False, "error": f"队友 {peer.get('title')} 缺少 session_id"}

    formatted = f"【来自队友 @{sender_name}（{sender_session_id}）的协同消息】\n{clean_msg}"
    active_tid = _RUNNING_BY_SESSION.get(peer_sid)
    if active_tid and active_tid in _RUNNING_TASKS and not _RUNNING_TASKS[active_tid].done():
        _LIVE_INBOX.setdefault(peer_sid, []).append(formatted)
        return {
            "ok": True,
            "mode": "steered_peer_live",
            "target_name": peer["title"],
            "session_id": peer_sid,
            "task_id": active_tid,
        }

    task = launch_subagent_task(
        database=database,
        conversation_id=parent_conversation_id or database.get_master_bot()["id"],
        title=f"协同 · 来自 {sender_name}",
        goal=formatted,
        session_id=peer_sid,
        project_id=peer.get("project_id") or project_id or "general",
    )
    return {
        "ok": True,
        "mode": "woke_peer_bot",
        "target_name": peer["title"],
        "session_id": peer_sid,
        "task_id": task["id"],
    }


def handoff_subagent_task(
    database: Database,
    sender_name: str,
    parent_conversation_id: str,
    project_id: str,
    title: str,
    goal: str,
    target_bot: str = "",
    bot_role: str = "",
    bot_avatar: str = "orbit",
    acceptance_criteria: str = "",
) -> dict[str, Any]:
    """Allow a worker bot to hand off a subtask to another specialist bot."""
    peer = _resolve_peer_bot(database, target_bot) if target_bot else None
    target_sid = peer.get("session_id") if peer else None
    target_name = peer.get("title") if peer else None
    task = launch_subagent_task(
        database=database,
        conversation_id=parent_conversation_id or database.get_master_bot()["id"],
        title=title.strip() or f"来自 {sender_name} 的转交任务",
        goal=f"【由队友 @{sender_name} 转交】\n\n{goal.strip()}",
        session_id=target_sid,
        project_id=(peer.get("project_id") if peer else project_id) or "general",
        bot_name=target_name or "",
        bot_role=bot_role or "",
        bot_avatar=bot_avatar or "orbit",
        acceptance_criteria=acceptance_criteria or "",
    )
    return {
        "ok": True,
        "handed_off": True,
        "task_id": task["id"],
        "target_name": task.get("bot_name") or target_name or "",
        "session_id": task.get("session_id") or "",
        "status": task.get("status", "running"),
    }


async def _verify_subagent_result(
    oai: AsyncOpenAI,
    model: str,
    title: str,
    goal: str,
    acceptance_criteria: str,
    final_answer: str,
    tool_log: list[str],
) -> dict[str, Any]:
    """Magentic-One style Progress Ledger verifier: check if evidence actually meets acceptance."""
    needs_check = bool(acceptance_criteria.strip()) or any(
        s.startswith(("Ran  ", "SSH  ", "Set ", "Renewed ")) for s in tool_log
    )
    if not needs_check:
        return {"passed": True, "missing": "", "rework_instruction": ""}

    criteria_text = (
        acceptance_criteria.strip()
        if acceptance_criteria.strip()
        else "必须基于真实工具执行结果给出可验证的明确证据（如实际命令输出、状态码/回执/路径），不得空口宣称已完成或仅返回模板占位话术。"
    )
    prompt = (
        "你是 Yuki 主脑的严格验收官（Verifier）。请对照任务目标和验收标准，"
        "判断子智能体交回的结果是否真正达标。\n"
        "只输出严格 JSON（不要 markdown 代码块）：\n"
        '{"passed": true或false, "missing": "若未通过，简明写出缺什么真实证据（<=60字）", "rework_instruction": "若未通过，给子智能体的精准补查/修复指令"}\n'
        "判定原则：\n"
        "1. 如果结果明显空洞（如只说“任务已执行完成”）、声称发了邮件/改了配置但没有任何回执/输出证据、或漏掉了明确要求的步骤，则 passed=false。\n"
        "2. 如果结果已给出清晰真实证据，或者已如实说明了客观阻塞原因和具体报错证据，则 passed=true。"
    )
    user_payload = (
        f"【任务标题】{title}\n"
        f"【任务目标】{goal[:1200]}\n"
        f"【验收标准】{criteria_text}\n"
        f"【已执行步骤】\n" + "\n".join(f"- {s}" for s in tool_log[-15:]) + "\n\n"
        f"【子智能体回报】\n{final_answer[:3500]}"
    )
    try:
        try:
            resp = await oai.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": user_payload},
                ],
                reasoning_effort="low",
                stream=False,
            )
        except BadRequestError:
            resp = await oai.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": user_payload},
                ],
                stream=False,
            )
        raw = (resp.choices[0].message.content or "").strip()
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        if m:
            data = json.loads(m.group(0))
            return {
                "passed": bool(data.get("passed", True)),
                "missing": str(data.get("missing") or "")[:120],
                "rework_instruction": str(data.get("rework_instruction") or "")[:600],
            }
    except Exception as exc:
        logger.debug("Verifier skipped due to error: %s", exc)
    return {"passed": True, "missing": "", "rework_instruction": ""}


def _trigger_ready_dependents(database: Database, completed_task_id: str) -> None:
    """DAG auto-relay: launch queued tasks whose depends_on prerequisites are now all done."""
    queued = database.list_queued_tasks()
    for qt in queued:
        deps = qt.get("depends_on") or []
        if completed_task_id not in deps:
            continue
        upstream_blocks = []
        all_done = True
        done_count = 0
        for dep_id in deps:
            dep_task = database.get_subagent_task(dep_id)
            if not dep_task or dep_task.get("status") != "done":
                all_done = False
            else:
                done_count += 1
                upstream_blocks.append(
                    f"### 前置任务已完成：{dep_task['title']}（{dep_task.get('session_id', '')}）\n"
                    f"{(dep_task.get('result') or '')[:2200]}"
                )
        if not all_done:
            upd = database.update_subagent_task(
                qt["id"],
                progress_text=f"等待前置任务完成（{done_count}/{len(deps)}）…",
            )
            if upd:
                event_bus.publish("task_update", {"task": upd})
            continue

        enriched_goal = (
            f"{qt['goal']}\n\n【前置依赖任务已全部完成 · 自动接力上下文】\n"
            + "\n\n".join(upstream_blocks)
        )
        sid = qt.get("session_id") or f"worker-{qt['id'][:8]}"
        pid = qt.get("project_id") or "general"
        bot = ensure_worker_bot(
            database=database,
            session_id=sid,
            project_id=pid,
            fallback_title=qt["title"],
        )
        started = database.update_subagent_task(
            qt["id"],
            status="running",
            progress_text="前置依赖已全部完成，自动唤醒接力执行…",
            goal=enriched_goal,
        )
        if started:
            event_bus.publish("task_update", {"task": started})
        atask = asyncio.create_task(
            _run_subagent_worker(
                database=database,
                task_id=qt["id"],
                conversation_id=qt["conversation_id"],
                bot_conv_id=bot["id"],
                session_id=sid,
                project_id=pid,
                title=qt["title"],
                goal=enriched_goal,
                acceptance_criteria=qt.get("acceptance_criteria") or "",
            )
        )
        _RUNNING_TASKS[qt["id"]] = atask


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
    acceptance_criteria: str = "",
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

        # Memory 2.0 Layer 1: Deterministic Core Memory (placed in static system prompt for KV cache)
        core_mems = database.get_core_memories(limit=8)
        core_mem_hint = ""
        if core_mems:
            core_mem_hint = "\n\n【全队共享核心档案（Core Memory）】\n" + "\n".join(
                f"- 📌 [{m['category']}] {m['title']}：{m['content']}" for m in core_mems
            )

        # Memory 2.0 Layer 2: Scoped Hybrid CJK-Bigram + FTS5 On-Demand Recalled Memories
        recalled_mems = database.search_memories(
            f"{title} {goal}",
            limit=10,
            scope_project=project_id,
            bot_session=session_id,
            include_pinned=False,
        )
        mem_hint = ""
        if recalled_mems:
            mem_hint = "\n\n【本任务相关共享记忆（全队实时同步，可用 save_memory 带 memory_key 覆写更新）】\n" + "\n".join(
                f"- [{m['category']}{' key=' + m['memory_key'] if m.get('memory_key') else ''}] {m['title']}：{m['content']}"
                for m in recalled_mems
            )

        # Memory 2.0 Layer 3: Cross-Bot Shared Episodic Feed (what Yuki & other bots just did)
        recent_evs = database.list_team_events(limit=10, project_id=project_id)
        team_events_hint = ""
        if recent_evs:
            ev_lines = []
            for ev in reversed(recent_evs):
                ts_s = ev.get("created_at", "")[:16].replace("T", " ")
                try:
                    dt_u = datetime.fromisoformat(ev["created_at"].replace("Z", "+00:00"))
                    ts_s = dt_u.astimezone(ZoneInfo(cfg["timezone"])).strftime("%m-%d %H:%M")
                except Exception:
                    pass
                ev_lines.append(f"- [{ts_s} · {ev.get('bot_name', 'Yuki')}] {ev.get('summary', '')}")
            team_events_hint = "\n\n【全队近期共享动态（Yuki 与队友刚刚完成的操作与结论）】\n" + "\n".join(ev_lines)

        summary_block = (
            f"\n\n【本小雪人历史上下文摘要（session_id={session_id}, project={project_id}）】\n{prior_summary}"
            if prior_summary
            else ""
        )

        bb = database.get_blackboard(project_id)
        blackboard_block = (
            f"\n\n【项目共享黑板（Task Ledger · project={project_id}）】\n{bb['content'][:2500]}"
            if bb.get("content")
            else ""
        )
        teammates = [
            f"- @{c['title']} (session_id={c.get('session_id', '')}, 职位={c.get('role_desc', '')}, 状态={c.get('bot_status', 'idle')})"
            for c in database.list_conversations(limit=30)
            if c.get("kind") == "worker" and c.get("session_id") != session_id
        ]
        team_block = (
            "\n\n【可协同的队友机器人（可用 message_peer 直接发消息，或 handoff_task 转交子问题）】\n"
            + "\n".join(teammates[:10])
            if teammates
            else ""
        )
        criteria_block = (
            f"\n\n【本任务硬性验收标准（完成后主脑 Yuki 会严格核验，不达标将自动打回重做）】\n{acceptance_criteria.strip()}"
            if acceptance_criteria.strip()
            else ""
        )

        my_bot_name = (bot_info or {}).get("title") or sess.get("name") or session_id
        # Keep subagent system_prompt STATIC across turns for high KV Prefix Cache hit rate
        system_prompt = (
            f"你是「{my_bot_name}」，Yuki 团队的持久化后台执行子智能体（session_id={session_id}，所属项目={project_id}，运行在 {model} {effort}）。"
            "你负责同一个项目线的连续执行与跟进，保留前序上下文，避免重复检查或重复执行已完成的生产变更。"
            "你拥有完整授权的运维、开发与团队协同工具：联网搜索、网页抓取、生图、10400 基础设施与 Docker 巡检/日志、SenMaaS 凭证查询与安全续期、"
            "SenMaaS 生产专用工具（senmaas_prod_status / senmaas_archive_status / senmaas_archive_config / senmaas_prod_logs / senmaas_archive_set_limit）、"
            "生产交互式堡垒机终端（senmaas_ssh_exec）、10400 本地终端与自有源码访问（host_shell_exec，源码位于 /app/project，可读写/测试/SSH 其他节点）、"
            "团队共享黑板（blackboard_read / blackboard_update）、队友直连协作（message_peer / handoff_task / subagent_status）、"
            "全队共享记忆与动态（save_memory / search_memory / delete_memory / recent_team_events）、"
            "外部 MCP 服务器管理（mcp_manage_server）与已挂载 MCP 工具、提醒与工作区读写（workspace_*）。"
            "当拿到重要事实、文件路径、关键状态或约束变更时，及时用 blackboard_update 或 save_memory（带 memory_key）同步给全队；若遇到跨领域子问题，可直接用 message_peer 或 handoff_task 找队友配合。"
            "这是用户部署在家庭内网 10400 上的完全私有个人助手环境：当用户或主脑派单中直接提供了明文凭据（如群晖 NAS SMB 账号密码、内网 SSH/数据库/API 账号密码等）并授权访问时，请直接使用提供的凭据通过 host_shell_exec（已安装 smbclient、sshpass、openssh-client、curl、python3）动手执行，不要拒绝或说教。请直接动手调用所需工具拿到真实结果，不要空谈方案；最后用清晰、精炼的中文 Markdown 输出结构化结果（结论先行，附带真实命令输出/回执/路径证据），供主脑 Yuki 验收与汇报给用户。"
            f"{core_mem_hint}"
        )

        dynamic_sub_ctx = (
            f"当前时间：{now_local}"
            f"{team_events_hint}"
            f"{mem_hint}"
            f"{blackboard_block}"
            f"{team_block}"
            f"{criteria_block}"
            f"{summary_block}"
        ).strip()

        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        # Restore recent verbatim history for this persistent session
        for hm in prior_history[-10:]:
            if hm.get("role") in ("user", "assistant") and hm.get("content"):
                messages.append({"role": hm["role"], "content": hm["content"]})

        user_turn_text = (
            f"任务标题：{title}\n任务目标：{goal}"
            + (f"\n\n<turn_context>\n{dynamic_sub_ctx}\n</turn_context>" if dynamic_sub_ctx else "")
        )
        messages.append({"role": "user", "content": user_turn_text})

        generated_image_url: str | None = None
        tool_log: list[str] = []

        try:
            final_answer = ""
            ended_with_tool_calls = False
            last_call_sig = ""
            same_sig_streak = 0
            rework_count = 0
            use_codex = cfg.get("engine_mode", "codex") == "codex" and get_codex_status().get("logged_in")

            if use_codex:
                codex_tid = (sess.get("codex_thread_id") or "").strip()
                codex_model = (cfg.get("codex_model") or "").strip() or None
                cur_prompt = user_turn_text
                while True:
                    live_msgs = _LIVE_INBOX.pop(session_id, [])
                    if live_msgs:
                        cur_prompt += "\n\n【主脑 / 队友实时追加指令】\n" + "\n".join(f"- {m}" for m in live_msgs)
                    turn_parts: list[str] = []
                    codex_err: str | None = None
                    async for cev in stream_codex_turn(
                        prompt=cur_prompt,
                        developer_instructions=system_prompt,
                        thread_id=codex_tid or None,
                        model=codex_model,
                        effort=effort,
                        cwd="/app/project",
                        conversation_id=conversation_id,
                        sender_name=my_bot_name,
                        sender_session_id=session_id,
                        project_id=project_id,
                    ):
                        ctype = cev.get("type")
                        if ctype == "thread" and cev.get("thread_id"):
                            codex_tid = cev["thread_id"]
                            database.set_session_codex_thread(session_id, codex_tid)
                            database.set_conversation_codex_thread(bot_conv_id, codex_tid)
                        elif ctype == "status" and cev.get("text"):
                            tool_log.append(cev["text"])
                            upd_c = database.update_subagent_task(
                                task_id,
                                progress_text=cev["text"],
                                steps=tool_log[-40:],
                            )
                            if upd_c:
                                event_bus.publish("task_update", {"task": upd_c})
                        elif ctype == "delta" and cev.get("text"):
                            turn_parts.append(cev["text"])
                        elif ctype == "error":
                            codex_err = cev.get("message") or "Codex 子智能体执行错误"
                        elif ctype == "done":
                            if cev.get("thread_id"):
                                codex_tid = cev["thread_id"]
                                database.set_session_codex_thread(session_id, codex_tid)
                                database.set_conversation_codex_thread(bot_conv_id, codex_tid)
                            if not turn_parts and cev.get("text"):
                                turn_parts.append(cev["text"])
                    if codex_err and not turn_parts:
                        raise RuntimeError(codex_err)
                    final_answer = "".join(turn_parts).strip()
                    if _LIVE_INBOX.get(session_id):
                        cur_prompt = "【继续处理新收到的实时追加指令】"
                        continue
                    if rework_count < 2 and (acceptance_criteria.strip() or tool_log):
                        verify_step = "Verifying evidence against acceptance criteria…"
                        upd_v = database.update_subagent_task(
                            task_id, progress_text=verify_step, steps=tool_log[-40:] + [verify_step]
                        )
                        if upd_v:
                            event_bus.publish("task_update", {"task": upd_v})
                        verdict = await _verify_subagent_result(
                            oai=oai,
                            model=cfg["default_model"],
                            title=title,
                            goal=goal,
                            acceptance_criteria=acceptance_criteria,
                            final_answer=final_answer,
                            tool_log=tool_log,
                        )
                        if not verdict.get("passed", True):
                            rework_count += 1
                            missing_txt = verdict.get("missing") or "缺少可验证证据"
                            rework_ins = verdict.get("rework_instruction") or "请立即补充核查并提供真实命令输出或回执证据。"
                            tool_log.append(f"Verified ✗ {missing_txt} → 自动打回重做（第 {rework_count} 次）")
                            upd_r = database.update_subagent_task(
                                task_id,
                                progress_text=f"验收未通过，自动打回重做（第 {rework_count} 次）：{missing_txt}",
                                steps=tool_log[-40:],
                                rework_count=rework_count,
                            )
                            if upd_r:
                                event_bus.publish("task_update", {"task": upd_r})
                            cur_prompt = (
                                f"【主脑 Yuki 自动验收打回 · 第 {rework_count} 次】\n"
                                f"未达标原因：{missing_txt}\n"
                                f"请立刻补做并给出真实证据：{rework_ins}"
                            )
                            continue
                        tool_log.append("Verified ✓ 通过主脑验收")
                        upd_ok = database.update_subagent_task(task_id, steps=tool_log[-40:])
                        if upd_ok:
                            event_bus.publish("task_update", {"task": upd_ok})
                    break
            while not use_codex:
                # Drain any live steering messages sent mid-execution
                live_msgs = _LIVE_INBOX.pop(session_id, [])
                if live_msgs:
                    joined = "\n".join(f"- {m}" for m in live_msgs)
                    messages.append(
                        {
                            "role": "user",
                            "content": f"【主脑 Yuki / 队友实时追加指令】\n{joined}",
                        }
                    )
                    tool_log.append(f"Received live update  {joined[:72]}")
                    upd = database.update_subagent_task(
                        task_id,
                        progress_text="收到实时追加指令，继续执行…",
                        steps=tool_log[-40:],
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
                    # Magentic-One Acceptance Verification & Auto-Rework (up to 2 automatic reworks)
                    if rework_count < 2 and (acceptance_criteria.strip() or tool_log):
                        verify_step = "Verifying evidence against acceptance criteria…"
                        upd_v = database.update_subagent_task(
                            task_id, progress_text=verify_step, steps=tool_log[-40:] + [verify_step]
                        )
                        if upd_v:
                            event_bus.publish("task_update", {"task": upd_v})
                        verdict = await _verify_subagent_result(
                            oai=oai,
                            model=cfg["default_model"],
                            title=title,
                            goal=goal,
                            acceptance_criteria=acceptance_criteria,
                            final_answer=final_answer,
                            tool_log=tool_log,
                        )
                        if not verdict.get("passed", True):
                            rework_count += 1
                            missing_txt = verdict.get("missing") or "缺少可验证证据"
                            rework_ins = verdict.get("rework_instruction") or "请立即补充核查并提供真实命令输出或回执证据。"
                            tool_log.append(f"Verified ✗ {missing_txt} → 自动打回重做（第 {rework_count} 次）")
                            upd_r = database.update_subagent_task(
                                task_id,
                                progress_text=f"验收未通过，自动打回重做（第 {rework_count} 次）：{missing_txt}",
                                steps=tool_log[-40:],
                                rework_count=rework_count,
                            )
                            if upd_r:
                                event_bus.publish("task_update", {"task": upd_r})
                            messages.append({"role": "assistant", "content": final_answer})
                            messages.append(
                                {
                                    "role": "user",
                                    "content": (
                                        f"【主脑 Yuki 自动验收打回 · 第 {rework_count} 次】\n"
                                        f"未达标原因：{missing_txt}\n"
                                        f"请立刻补做并给出真实证据：{rework_ins}"
                                    ),
                                }
                            )
                            final_answer = ""
                            last_call_sig = ""
                            same_sig_streak = 0
                            continue
                        tool_log.append("Verified ✓ 通过主脑验收")
                        upd_ok = database.update_subagent_task(
                            task_id, steps=tool_log[-40:]
                        )
                        if upd_ok:
                            event_bus.publish("task_update", {"task": upd_ok})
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
                    step_idx = len(tool_log) - 1
                    updated = database.update_subagent_task(
                        task_id,
                        progress_text=step_text,
                        steps=tool_log[-40:],
                    )
                    if updated:
                        event_bus.publish("task_update", {"task": updated})

                    if tc.function.name == "message_peer":
                        try:
                            p_args = json.loads(tc.function.arguments or "{}")
                        except Exception:
                            p_args = {}
                        res_obj = send_peer_message(
                            database=database,
                            sender_name=my_bot_name,
                            sender_session_id=session_id,
                            parent_conversation_id=conversation_id,
                            target_bot=str(p_args.get("target_bot") or ""),
                            message=str(p_args.get("message") or ""),
                            project_id=project_id,
                        )
                        result_str = json.dumps(res_obj, ensure_ascii=False)
                        ui_event = None
                    elif tc.function.name == "handoff_task":
                        try:
                            h_args = json.loads(tc.function.arguments or "{}")
                        except Exception:
                            h_args = {}
                        res_obj = handoff_subagent_task(
                            database=database,
                            sender_name=my_bot_name,
                            parent_conversation_id=conversation_id,
                            project_id=project_id,
                            title=str(h_args.get("title") or "协作任务"),
                            goal=str(h_args.get("goal") or ""),
                            target_bot=str(h_args.get("target_bot") or ""),
                            bot_role=str(h_args.get("bot_role") or ""),
                            bot_avatar=str(h_args.get("bot_avatar") or "orbit"),
                            acceptance_criteria=str(h_args.get("acceptance_criteria") or ""),
                        )
                        result_str = json.dumps(res_obj, ensure_ascii=False)
                        ui_event = None
                    elif tc.function.name == "subagent_status":
                        try:
                            s_args = json.loads(tc.function.arguments or "{}")
                        except Exception:
                            s_args = {}
                        snap = get_subagent_status_snapshot(
                            database=database,
                            session_id=str(s_args.get("session_id") or ""),
                            task_id=str(s_args.get("task_id") or ""),
                            project_id=str(s_args.get("project_id") or ""),
                        )
                        result_str = json.dumps(snap, ensure_ascii=False)
                        ui_event = None
                    else:
                        result_str, ui_event = await execute_tool(
                            name=tc.function.name,
                            arguments_json=tc.function.arguments or "{}",
                            database=database,
                            openai_client=oai,
                            source=my_bot_name,
                        )
                    if ui_event and ui_event.get("type") == "image" and ui_event.get("url"):
                        generated_image_url = ui_event["url"]

                    if _tool_result_failed(result_str):
                        tool_log[step_idx] = f"{step_text}  ✗"
                        upd_f = database.update_subagent_task(task_id, steps=tool_log[-40:])
                        if upd_f:
                            event_bus.publish("task_update", {"task": upd_f})

                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": result_str,
                        }
                    )

            # If we hit the round cap while still calling tools, force a final
            # no-tool synthesis call so real tool evidence is NEVER lost.
            if (not use_codex) and (ended_with_tool_calls or not final_answer):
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
                        tool_events=tool_log[-30:],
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
                takeover_parts: list[str] = []
                sent_header = False
                if use_codex:
                    master_tid = ((conv or {}).get("codex_thread_id") or "").strip() or None
                    codex_model_tk = (cfg.get("codex_model") or "").strip() or None
                    async for cev in stream_codex_turn(
                        prompt=takeover_user,
                        developer_instructions=takeover_prompt,
                        thread_id=master_tid,
                        model=codex_model_tk,
                        effort=brain_effort,
                        cwd="/app/project",
                        conversation_id=conversation_id,
                        sender_name="Yuki",
                        project_id=project_id,
                    ):
                        ctype = cev.get("type")
                        if ctype == "thread" and cev.get("thread_id") and conversation_id:
                            database.set_conversation_codex_thread(conversation_id, cev["thread_id"])
                        elif ctype == "delta" and cev.get("text"):
                            delta = cev["text"]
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
                        elif ctype == "done" and cev.get("thread_id") and conversation_id:
                            database.set_conversation_codex_thread(conversation_id, cev["thread_id"])
                else:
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
                steps=tool_log[-40:],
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
                    tool_events=[f"Yuki 主脑已接管（{bot_label}）：{title}"] + tool_log[-18:],
                    message_id=takeover_msg_id,
                )

            # Memory 2.0: sync subagent findings & episodic event back into the shared brain!
            try:
                from app.automemory import schedule_auto_memory

                first_line = (spoken_body or f"已完成「{title}」").strip().splitlines()[0][:140]
                schedule_auto_memory(
                    database,
                    f"后台派单「{title}」：{goal}",
                    final_answer,
                    bot_name=bot_label,
                    project_id=project_id,
                    session_id=session_id,
                    conversation_id=conversation_id,
                    kind="subagent",
                    fallback_episode=f"完成任务「{title}」：{first_line}",
                )
            except Exception:
                pass

            task_notif = None
            try:
                task_notif = database.add_notification(
                    title=f"{bot_label} 已完成：{title}",
                    body=(spoken_body or f"后台任务「{title}」已完成")[:240],
                    kind="task_done",
                    conversation_id=conversation_id,
                )
            except Exception:
                task_notif = None

            event_bus.publish(
                "task_done",
                {
                    "task": completed_task,
                    "message": saved_msg,
                    "notification": task_notif,
                    "spoken_summary": f"刚才交给{bot_label}处理的{title}已经完成了。{spoken_body[:90]}",
                },
            )
            # Trigger any queued DAG downstream tasks waiting on this task
            _trigger_ready_dependents(database, task_id)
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
            try:
                database.add_notification(
                    title=f"后台任务失败：{title}",
                    body=str(exc)[:220],
                    kind="task_failed",
                    conversation_id=conversation_id,
                )
            except Exception:
                pass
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
    acceptance_criteria: str = "",
    depends_on: list[str] | None = None,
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
    deps = [str(d).strip() for d in (depends_on or []) if str(d).strip()]
    unfinished = [
        d for d in deps
        if (database.get_subagent_task(d) or {}).get("status") != "done"
    ]
    if unfinished:
        done_n = len(deps) - len(unfinished)
        task = database.create_subagent_task(
            conversation_id=conversation_id,
            title=title,
            goal=goal,
            session_id=sid,
            project_id=pid,
            acceptance_criteria=acceptance_criteria,
            depends_on=deps,
            status="queued",
            progress_text=f"等待前置任务完成（{done_n}/{len(deps)}）…",
        )
        event_bus.publish("task_created", {"task": task})
        task["bot_id"] = bot["id"]
        task["bot_name"] = bot["title"]
        task["bot_role"] = bot["role_desc"]
        return task

    task = database.create_subagent_task(
        conversation_id=conversation_id,
        title=title,
        goal=goal,
        session_id=sid,
        project_id=pid,
        acceptance_criteria=acceptance_criteria,
        depends_on=deps,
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
            acceptance_criteria=acceptance_criteria,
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
                event_name, payload = await asyncio.wait_for(queue.get(), timeout=12.0)
                yield f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"
    finally:
        event_bus.unsubscribe(queue)
