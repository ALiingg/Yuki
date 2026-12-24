import json
from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from openai import AsyncOpenAI, BadRequestError

from app.automemory import schedule_auto_memory
from app.config import settings
from app.db import Database
from app.personas import get_persona
from app.reasoning import choose_reasoning_effort
from app.subagents import (
    cancel_subagent_task,
    get_subagent_status_snapshot,
    launch_subagent_task,
    send_message_to_subagent,
)
from app.tools import execute_tool, get_tool_definitions
from app.workspace import workspace


def _sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _build_client(api_key: str | None = None, base_url: str | None = None) -> AsyncOpenAI:
    return AsyncOpenAI(
        api_key=api_key or settings.openai_api_key or "not-set",
        base_url=base_url or settings.openai_base_url,
    )


def _format_status(tool_name: str, args_json: str) -> str:
    try:
        args = json.loads(args_json) if args_json else {}
    except json.JSONDecodeError:
        args = {}
    if tool_name == "delegate_task":
        sid = args.get("session_id") or args.get("project_id") or ""
        suffix = f"（{sid}）" if sid else ""
        return f"已派发后台子智能体{suffix}：{args.get('title', '后台任务')}"
    if tool_name == "subagent_status":
        return "正在查看后台小雪人状态…"
    if tool_name == "send_subagent_message":
        return f"正在向小雪人 {args.get('session_id', '')} 追加指令…"
    if tool_name == "cancel_subagent_task":
        return "正在取消后台子智能体任务…"
    if tool_name == "web_search":
        return f"正在联网搜索：{args.get('query', '')}"
    if tool_name == "fetch_webpage":
        return f"正在读取网页：{args.get('url', '')}"
    if tool_name == "save_memory":
        return "正在写入长期记忆…"
    if tool_name == "search_memory":
        return "正在检索长期记忆…"
    if tool_name == "workspace_list":
        return "正在查看工作区文件…"
    if tool_name == "workspace_read":
        return f"正在读取工作区：{args.get('path', '')}"
    if tool_name == "workspace_write":
        return f"正在写入工作区：{args.get('path', '')}"
    if tool_name == "generate_image":
        return "正在生成图片…"
    if tool_name == "infra_host_health":
        return "正在巡检 10400 节点与服务健康…"
    if tool_name == "infra_docker_status":
        return "正在检查 10400 Docker 容器状态…"
    if tool_name == "infra_docker_logs":
        return f"正在查看容器日志：{args.get('container_name', '')}"
    if tool_name == "infra_http_probe":
        return f"正在探测服务：{args.get('url', '')}"
    if tool_name == "senmaas_cred_status":
        return "正在查询 SenMaaS 堡垒机与数据库凭证有效期…"
    if tool_name == "senmaas_cred_renew":
        return f"正在安全检查/续期 SenMaaS 凭证（{args.get('target', 'ssh')}）…"
    if tool_name.startswith("mcp__"):
        return f"正在调用外部 MCP 工具：{tool_name}"
    if tool_name == "create_reminder":
        return f"正在创建提醒：{args.get('title', '')}"
    return f"正在调用工具：{tool_name}"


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


async def stream_chat_turn(
    database: Database,
    conversation_id: str | None,
    user_message: str,
    persona_id: str = "grok",
    image_base64: str | None = None,
    model_override: str | None = None,
    enable_search: bool = True,
    reasoning_effort_override: str | None = None,
    client: AsyncOpenAI | None = None,
) -> AsyncGenerator[str, None]:
    cfg = database.effective_config()

    # 1. Ensure conversation exists
    conv = database.get_conversation(conversation_id) if conversation_id else None
    if conv is None:
        title = user_message.strip()[:28] or "新对话"
        conv = database.create_conversation(title=title, persona=persona_id)
        conversation_id = conv["id"]
    else:
        if persona_id and conv["persona"] != persona_id:
            database.update_conversation(conversation_id, persona=persona_id)

    yield _sse("meta", {"conversation_id": conversation_id, "persona": persona_id})

    # 2. Persist user message
    user_img_data_url = (
        image_base64
        if (image_base64 and image_base64.startswith("data:"))
        else (f"data:image/jpeg;base64,{image_base64}" if image_base64 else None)
    )
    database.add_message(
        conversation_id=conversation_id,
        role="user",
        content=user_message,
        image_url=user_img_data_url,
    )

    # 3. Build system prompt with live time + workspace SOUL/USER + recalled memories
    persona = get_persona(persona_id)
    try:
        now_local = datetime.now(ZoneInfo(cfg["timezone"])).strftime("%Y-%m-%d %H:%M %Z")
    except Exception:
        now_local = datetime.now().strftime("%Y-%m-%d %H:%M")

    memories = database.search_memories(user_message, limit=10)
    memory_block = ""
    if memories:
        lines = []
        for m in memories:
            pin_mark = "📌" if m.get("pinned") else ""
            title_part = f"{m['title']}：" if m.get("title") and m["title"] not in m["content"][:28] else ""
            lines.append(f"- {pin_mark}[{m['category']}] {title_part}{m['content']}")
        memory_block = "\n\n【已知用户长期记忆】\n" + "\n".join(lines)

    ws_snippet = workspace.get_context_snippet(max_chars=1200)
    ws_block = (
        f"\n\n【Yuki 专属工作区摘要（可通过 workspace_* 工具读写 notes/ 与 reports/）】\n{ws_snippet}"
        if ws_snippet
        else ""
    )

    sessions = database.list_subagent_sessions(limit=6)
    sess_block = ""
    if sessions:
        s_lines = []
        for s in sessions:
            summ = (s.get("context_summary") or "").replace("\n", " ")[:100]
            s_lines.append(
                f"- session_id=`{s['id']}` [project={s['project_id']}, {s['status']}, {s['turn_count']}轮]: {summ or s['name']}"
            )
        sess_block = (
            "\n\n【当前已有的持久化小雪人会话（同项目连续任务请直接复用相同 session_id 或用 send_subagent_message 续跟）】\n"
            + "\n".join(s_lines)
        )

    system_content = (
        f"{persona.system_prompt}\n\n"
        f"当前时间：{now_local}"
        f"{ws_block}"
        f"{sess_block}"
        f"{memory_block}"
    )

    # 4. Build history messages
    history = database.list_messages(conversation_id, limit=24)
    oai_messages: list[dict[str, Any]] = [{"role": "system", "content": system_content}]
    for msg in history:
        if msg["role"] == "user" and msg.get("image_url"):
            oai_messages.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": msg["content"] or "请帮我看看这张图"},
                        {"type": "image_url", "image_url": {"url": msg["image_url"]}},
                    ],
                }
            )
        else:
            oai_messages.append({"role": msg["role"], "content": msg["content"]})

    # 5. Stream with up to 4 tool-call rounds
    oai = client or _build_client()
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
    effort, effort_label = choose_reasoning_effort(
        user_message=user_message,
        has_image=bool(user_img_data_url),
        configured=configured_effort,
    )
    tools = get_tool_definitions(enable_search=enable_search, database=database)

    final_text_parts: list[str] = []
    generated_image_url: str | None = None
    tool_events_log: list[str] = []

    if effort_label:
        yield _sse("status", {"text": effort_label})

    try:
        for _ in range(4):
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
                break

            ordered_calls = [tool_calls_acc[i] for i in sorted(tool_calls_acc.keys())]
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

                if call["name"] == "delegate_task":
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
                    )
                    yield _sse("task_started", {"task": task})
                    result_str = json.dumps(
                        {
                            "delegated": True,
                            "task_id": task["id"],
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
                else:
                    result_str, ui_event = await execute_tool(
                        name=call["name"],
                        arguments_json=call["arguments"],
                        database=database,
                        openai_client=oai,
                        source="auto",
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

        assistant_text = "".join(final_text_parts).strip()
        if not assistant_text and generated_image_url:
            assistant_text = "图片已生成。"

        saved = database.add_message(
            conversation_id=conversation_id,
            role="assistant",
            content=assistant_text,
            image_url=generated_image_url,
            tool_events=tool_events_log,
        )
        # Fire-and-forget silent Auto-Memory extraction in background (0ms chat latency)
        schedule_auto_memory(database, user_message, assistant_text)
        yield _sse("done", {"message": saved})
    except Exception as exc:
        yield _sse("error", {"message": str(exc)})
