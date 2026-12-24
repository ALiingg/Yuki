import asyncio
import json
import logging
import re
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


async def _run_subagent_worker(
    database: Database,
    task_id: str,
    conversation_id: str,
    title: str,
    goal: str,
    model_override: str | None = None,
    effort_override: str | None = None,
) -> None:
    cfg = database.effective_config()
    oai = AsyncOpenAI(
        api_key=settings.openai_api_key or "not-set",
        base_url=settings.openai_base_url,
    )
    model = model_override or cfg.get("subagent_model") or cfg["default_model"]
    effort = (
        effort_override
        or cfg.get("subagent_reasoning_effort")
        or cfg.get("reasoning_effort")
        or "low"
    ).strip().lower()
    if effort == "auto":
        effort = "low"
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

    pinned = [m for m in database.list_memories(limit=50) if m.get("pinned")]
    mem_hint = ""
    if pinned:
        mem_hint = "\n已知核心记忆：\n" + "\n".join(f"- {m['content']}" for m in pinned[:6])

    system_prompt = (
        "你是 Yuki 派出的后台执行子智能体（默认运行在快速执行模型 gpt-6.2-sol low 上），负责独立、彻底、利落地完成所有动手执行类任务。"
        "你拥有完整授权的运维与开发工具：联网搜索、网页抓取、生图、10400 基础设施与 Docker 巡检/日志、SenMaaS 凭证查询与安全续期、"
        "SenMaaS 生产专用工具（senmaas_prod_status / senmaas_archive_status / senmaas_archive_config / senmaas_prod_logs / senmaas_archive_set_limit）、"
        "生产交互式堡垒机终端（senmaas_ssh_exec）、10400 本地终端与自有源码访问（host_shell_exec，源码位于 /app/project，可读写/测试/SSH 其他节点）、"
        "外部 MCP 服务器管理（mcp_manage_server）与已挂载 MCP 工具、记忆与提醒、工作区读写（workspace_*）。"
        "严禁输出任何明文密码、TOTP、API Key 或私钥内容！请直接动手调用所需工具拿到真实结果，不要空谈方案；最后用清晰、精炼的中文 Markdown 输出结构化结果（结论先行），供主脑 Yuki 接管汇报给用户。"
        f"\n当前时间：{now_local}"
        f"{mem_hint}"
    )

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": f"任务标题：{title}\n任务目标：{goal}"},
    ]

    generated_image_url: str | None = None
    tool_log: list[str] = []

    try:
        final_answer = ""
        for _ in range(6):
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
                step_text = _format_subagent_step(tc.function.name, tc.function.arguments or "{}")
                tool_log.append(step_text)
                updated = database.update_subagent_task(task_id, progress_text=step_text)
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

        if not final_answer and generated_image_url:
            final_answer = f"「{title}」图片已生成完成。"
        if not final_answer:
            final_answer = f"「{title}」后台任务已执行完成。"

        # Auto-archive full raw report to Yuki's workspace/reports/
        report_path = f"reports/{date_prefix}-{_safe_report_slug(title)}.md"
        try:
            workspace.write_file(
                report_path,
                f"# {title}\n\n- 时间：{now_local}\n- 任务目标：{goal}\n\n---\n\n{final_answer}\n",
            )
        except Exception as exc:
            logger.warning("Failed to archive subagent report to workspace: %s", exc)

        # Main Brain Yuki Takeover: synthesize subagent findings in Yuki's own persona & context
        takeover_text = ""
        try:
            updated_progress = database.update_subagent_task(
                task_id, progress_text="Yuki 主脑正在接管整理结论…"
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
            )
            takeover_prompt = (
                f"{persona.system_prompt}\n\n"
                f"当前时间：{now_local}\n"
                "【接管汇报指令】：你刚才派给后台子智能体（gpt-6.2-sol）的执行任务已经完成了。"
                "现在请你以你自己的主脑身份和人格口吻**接管结果并主动汇报给用户**：\n"
                "1. 先用自然亲切的一句话自然承接（不要生硬套模板或原样照搬机器日志）。\n"
                "2. 提炼保留所有关键数据、状态、表格、链接与核心结论，不要丢重要信息。\n"
                "3. 结合你们刚才的上下文，动脑给出你的分析判断和清晰可执行的下一步建议（如果子智能体遇到权限/工具卡点，明确告诉用户原因和下一步该怎么配合推进）。\n"
                "4. 直接输出给用户的最终回复（Markdown 格式，简洁有力）。"
            )
            takeover_user = (
                f"【最近对话上下文】\n{history_ctx or '（无）'}\n\n"
                f"【后台子智能体已完成任务】\n"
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
                "stream": False,
            }
            if brain_effort and brain_effort not in ("none", "off", "disabled"):
                try:
                    brain_resp = await oai.chat.completions.create(
                        **brain_kwargs, reasoning_effort=brain_effort
                    )
                except BadRequestError:
                    brain_resp = await oai.chat.completions.create(**brain_kwargs)
            else:
                brain_resp = await oai.chat.completions.create(**brain_kwargs)
            takeover_text = (brain_resp.choices[0].message.content or "").strip()
        except Exception as exc:
            logger.warning("Main brain takeover failed for task %s: %s", task_id, exc)

        completed_task = database.update_subagent_task(
            task_id,
            status="done",
            progress_text="已完成 · Yuki 已接管汇报",
            result=final_answer,
            image_url=generated_image_url,
        )

        report_content = (
            f"【后台子智能体已完成 · {title}】\n\n{takeover_text}"
            if takeover_text
            else f"【后台子智能体已完成 · {title}】\n\n{final_answer}"
        )
        spoken_body = takeover_text or final_answer
        saved_msg = None
        if conversation_id and database.get_conversation(conversation_id):
            saved_msg = database.add_message(
                conversation_id=conversation_id,
                role="assistant",
                content=report_content,
                image_url=generated_image_url,
                tool_events=[f"Yuki 主脑已接管汇报：{title}"] + tool_log[-2:],
            )

        event_bus.publish(
            "task_done",
            {
                "task": completed_task,
                "message": saved_msg,
                "spoken_summary": f"刚才交给后台处理的{title}已经完成了。{spoken_body[:90]}",
            },
        )
    except Exception as exc:
        logger.exception("Subagent task %s failed", task_id)
        failed_task = database.update_subagent_task(
            task_id,
            status="failed",
            progress_text=f"执行失败：{exc}",
            result=str(exc),
        )
        event_bus.publish("task_failed", {"task": failed_task, "error": str(exc)})


def launch_subagent_task(
    database: Database,
    conversation_id: str,
    title: str,
    goal: str,
    model_override: str | None = None,
    effort_override: str | None = None,
) -> dict[str, Any]:
    task = database.create_subagent_task(
        conversation_id=conversation_id,
        title=title,
        goal=goal,
    )
    event_bus.publish("task_created", {"task": task})
    asyncio.create_task(
        _run_subagent_worker(
            database=database,
            task_id=task["id"],
            conversation_id=conversation_id,
            title=title,
            goal=goal,
            model_override=model_override,
            effort_override=effort_override,
        )
    )
    return task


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
