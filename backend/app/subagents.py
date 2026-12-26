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
from app.tools import (
    detect_instruction_intent,
    execute_tool,
    format_tool_trace_line,
    get_active_stop_instruction,
    get_tool_definitions,
)
from app.workspace import workspace

logger = logging.getLogger("mygrok.subagents")

MAX_SUBAGENT_REWORKS = 2
MAX_SUBAGENT_API_ROUNDS = 25
VERIFIER_TIMEOUT_SECONDS = 30.0


def _make_openai_client() -> AsyncOpenAI:
    return AsyncOpenAI(
        api_key=settings.openai_api_key or "not-set",
        base_url=settings.openai_base_url,
    )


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
# Tasks currently in post-lock delivery phase, indexed by session_id
_DELIVERING_BY_SESSION: dict[str, str] = {}
# Legacy symbol kept for backward compatibility (live directives are now persisted per task_id in SQLite)
_LIVE_INBOX: dict[str, list[str]] = {}


def _session_lock(session_id: str) -> asyncio.Lock:
    lock = _SESSION_LOCKS.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _SESSION_LOCKS[session_id] = lock
    return lock


def _format_subagent_step(tool_name: str, args_json: str) -> str:
    return format_tool_trace_line(tool_name, args_json)


_TOOL_ERROR_TEXT_RE = re.compile(
    r"(sql\s*error\s*\d+|error\s+1055\b|only_full_group_by|"
    r"exit\s*code\s*[:=]\s*[1-9]\d*|returncode\s*[:=]\s*[1-9]\d*|"
    r"permission\s+denied|command\s+not\s+found|traceback\s+\(most\s+recent)",
    re.IGNORECASE,
)

_ACK_ONLY_PHRASES = (
    "收到",
    "好的",
    "明白",
    "了解",
    "马上处理",
    "正在处理",
    "这就去办",
    "我来处理",
    "稍等",
    "好的马上",
    "收到马上",
    "ok",
    "okay",
    "got it",
    "sure",
    "on it",
    "will do",
    "working on it",
    "acknowledged",
    "i'll handle",
    "i will handle",
)

_EVIDENCE_HINT_RE = re.compile(
    r"(```|https?://|/\w+/\w+|\b[a-zA-Z0-9_-]+\.(?:md|py|json|log|sql|txt|yaml|yml)\b|"
    r"\b250\b|\b200\b|message-id|receipt|回执|报错|error|输出|结果如下|结论)",
    re.IGNORECASE,
)


def _tool_result_failed(result_str: str) -> bool:
    try:
        parsed = json.loads(result_str)
        if isinstance(parsed, dict):
            if parsed.get("ok") is False or parsed.get("error"):
                return True
            if str(parsed.get("status") or "").lower() in ("failed", "error", "denied", "blocked", "unknown"):
                return True
            rc = parsed.get("returncode")
            if isinstance(rc, int) and rc != 0:
                return True
            for field in ("stderr", "stdout", "output", "message"):
                val = parsed.get(field)
                if isinstance(val, str) and _TOOL_ERROR_TEXT_RE.search(val):
                    return True
            return False
    except Exception:
        pass
    if isinstance(result_str, str) and _TOOL_ERROR_TEXT_RE.search(result_str):
        return True
    return False


def _only_acknowledges_request(text: str) -> bool:
    """OpenBot-style guard: detect hollow 'got it / working on it' replies with no real work."""
    clean = (text or "").strip()
    if not clean:
        return False
    if len(clean) > 100:
        return False
    if _EVIDENCE_HINT_RE.search(clean):
        return False
    low = re.sub(r"[\s，。！？!?,.;:~～、…\-]+", " ", clean.lower()).strip()
    if not low:
        return False
    if any(phrase in low for phrase in _ACK_ONLY_PHRASES):
        return True
    return False


def _detect_unrecovered_tool_failure(
    tool_log: list[str],
    tool_results: list[dict[str, Any]] | None = None,
) -> tuple[bool, str, str]:
    """Detect whether any executed tool failed without a subsequent successful recovery.

    Returns (has_failure, outcome_kind, reason).
    """
    if tool_results:
        last_by_tool: dict[str, dict[str, Any]] = {}
        for idx, item in enumerate(tool_results):
            tname = str(item.get("tool_name") or f"step_{idx}")
            last_by_tool[tname] = item
        for tname, item in last_by_tool.items():
            if item.get("blocked") or item.get("denied") or str(item.get("status") or "").lower() in ("blocked", "denied"):
                err = str(item.get("error") or item.get("reason") or f"{tname}_blocked")
                return True, "blocked", f"{tname}: {err[:180]}"
            if item.get("failed") or item.get("ok") is False or item.get("error"):
                err = str(item.get("error") or f"{tname}_failed")
                return True, "failed", f"{tname}: {err[:180]}"
        return False, "success", ""

    # Fallback when structured tool_results is absent: inspect tool_log lines (skip verifier meta-lines)
    for line in reversed(tool_log or []):
        s = str(line or "").strip()
        if not s or s.startswith(("Verified ", "Verifying ", "Received live update")):
            continue
        if "✗" in s or _TOOL_ERROR_TEXT_RE.search(s):
            return True, "failed", s[:180]
    return False, "success", ""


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
        ins = database.add_task_instruction(
            active_tid,
            peer_sid,
            formatted,
            sender=sender_name,
            intent=detect_instruction_intent(clean_msg),
        )
        database.update_subagent_task(active_tid, instruction_version=ins["version"])
        return {
            "ok": True,
            "mode": "steered_peer_live",
            "target_name": peer["title"],
            "session_id": peer_sid,
            "task_id": active_tid,
            "version": ins["version"],
            "status": ins["status"],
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
    *,
    tool_results: list[dict[str, Any]] | None = None,
    timeout_seconds: float = VERIFIER_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Strict fail-closed verifier: never defaults to pass on error, malformed JSON, or tool failure."""
    clean_answer = (final_answer or "").strip()
    if not clean_answer:
        return {
            "passed": False,
            "verified": False,
            "verification_status": "unverified",
            "outcome": "failed",
            "missing": "子智能体未输出有效内容",
            "rework_instruction": "请输出完整结构化结论与真实执行证据。",
            "reason": "empty_answer",
            "reportable_failure": False,
        }

    has_tool_fail, fail_outcome, fail_reason = _detect_unrecovered_tool_failure(
        tool_log, tool_results
    )

    if not tool_log and not tool_results and _only_acknowledges_request(clean_answer):
        return {
            "passed": False,
            "verified": False,
            "verification_status": "unverified",
            "outcome": "failed",
            "missing": "仅回复空口承诺（如收到/马上处理），未实际执行工具或交付结果",
            "rework_instruction": "请立即动手调用工具完成任务并给出真实可验证的结果与证据。",
            "reason": "only_acknowledges_request",
            "reportable_failure": False,
        }

    needs_check = bool(acceptance_criteria.strip()) or bool(tool_log) or bool(tool_results)
    if not needs_check:
        return {
            "passed": True,
            "verified": True,
            "verification_status": "verified",
            "outcome": "success",
            "missing": "",
            "rework_instruction": "",
            "reason": "direct_answer_ok",
            "reportable_failure": False,
        }

    criteria_text = (
        acceptance_criteria.strip()
        if acceptance_criteria.strip()
        else "必须基于真实工具执行结果给出可验证的明确证据（如实际命令输出、状态码/回执/路径），不得空口宣称已完成或仅返回模板占位话术。"
    )
    prompt = (
        "你是 Yuki 主脑的严格验收官（Verifier）。请对照任务目标、验收标准和原始工具回执，"
        "判断子智能体交回的结果是否真正达标。\n"
        "只输出严格 JSON（不要 markdown 代码块）：\n"
        '{"passed": true或false, "outcome": "success或partial或blocked或failed", "missing": "若未通过，简明写出缺什么真实证据（<=60字）", "rework_instruction": "若未通过，给子智能体的精准补查/修复指令"}\n'
        "判定原则：\n"
        "1. passed 必须是严格的 JSON 布尔值 true 或 false。\n"
        "2. 如果结果明显空洞（如只说“任务已执行完成”或“收到马上处理”）、声称发了邮件/改了配置但没有任何回执/输出证据、或漏掉了明确要求的步骤，则 passed=false。\n"
        "3. 如果【原始工具回执】或工具步骤出现未恢复的失败标记（如 ✗ / SQL 报错 / 非零退出码），即使准确描述了报错，outcome 必须是 failed 或 blocked，绝不能标为 success。\n"
        "4. 如果【原始工具回执】显示工具执行成功（ok=true）且内容与子智能体回报一致、满足验收标准，必须判 passed=true、outcome=success；做时间差/时区核对时必须严谨逐位换算，不得无依据拒收。"
    )
    # Strip verifier meta-lines so prior rework verdicts never masquerade as tool failures!
    exec_steps = [
        s for s in (tool_log or [])
        if str(s or "").strip() and not str(s).strip().startswith(("Verified ", "Verifying ", "Received live update"))
    ]
    receipt_lines: list[str] = []
    for item in (tool_results or [])[-8:]:
        tname = str(item.get("tool_name") or "tool")
        ok_flag = item.get("ok")
        if ok_flag is None:
            ok_flag = not bool(item.get("failed") or item.get("error"))
        raw_out = str(item.get("output") or item.get("result") or item.get("error") or "")
        # Scrub obvious credential/secret patterns (both JSON quoted and plain key=val) before passing to verifier
        raw_out = re.sub(
            r'(?i)("?(?:password|passwd|secret|token|private[_\s-]?key)"?\s*[:=]\s*)("[^"]*"|\'[^\']*\'|[^\s,}]+)',
            r'\1"[REDACTED]"',
            raw_out,
        )
        receipt_lines.append(
            f"- tool={tname} ok={str(bool(ok_flag)).lower()} output={raw_out[:700]}"
        )
    receipts_block = (
        "\n\n【原始工具回执（最新执行）】\n" + "\n".join(receipt_lines)
        if receipt_lines
        else ""
    )
    user_payload = (
        f"【任务标题】{title}\n"
        f"【任务目标】{goal[:1200]}\n"
        f"【验收标准】{criteria_text}\n"
        f"【已执行步骤】\n" + "\n".join(f"- {s}" for s in exec_steps[-15:])
        + receipts_block
        + f"\n\n【子智能体回报】\n{clean_answer[:3500]}"
    )

    try:
        async def _call_verifier() -> Any:
            try:
                return await oai.chat.completions.create(
                    model=model,
                    messages=[
                        {"role": "system", "content": prompt},
                        {"role": "user", "content": user_payload},
                    ],
                    reasoning_effort="medium",
                    stream=False,
                )
            except BadRequestError:
                return await oai.chat.completions.create(
                    model=model,
                    messages=[
                        {"role": "system", "content": prompt},
                        {"role": "user", "content": user_payload},
                    ],
                    stream=False,
                )

        resp = await asyncio.wait_for(_call_verifier(), timeout=timeout_seconds)
        raw = (resp.choices[0].message.content or "").strip()
    except Exception as exc:
        logger.warning("Verifier failed (fail-closed): %s", exc)
        return {
            "passed": False,
            "verified": False,
            "verification_status": "verifier_error",
            "outcome": fail_outcome if has_tool_fail else "unknown",
            "missing": f"验收接口异常（{type(exc).__name__}）",
            "rework_instruction": "",
            "reason": f"verifier_error:{type(exc).__name__}",
            "reportable_failure": has_tool_fail,
        }

    # Strict JSON parsing — fail-closed on empty, invalid JSON, missing/non-bool passed
    data: Any = None
    if raw:
        try:
            data = json.loads(raw)
        except Exception:
            m = re.search(r"\{.*\}", raw, re.DOTALL)
            if m:
                try:
                    data = json.loads(m.group(0))
                except Exception:
                    data = None

    if not isinstance(data, dict):
        return {
            "passed": False,
            "verified": False,
            "verification_status": "verifier_error",
            "outcome": fail_outcome if has_tool_fail else "unknown",
            "missing": "验收接口返回非法 JSON",
            "rework_instruction": "",
            "reason": "verifier_invalid_json",
            "reportable_failure": has_tool_fail,
        }

    if "passed" not in data:
        return {
            "passed": False,
            "verified": False,
            "verification_status": "verifier_error",
            "outcome": fail_outcome if has_tool_fail else "unknown",
            "missing": "验收结果缺少布尔字段 passed",
            "rework_instruction": "",
            "reason": "verifier_missing_passed",
            "reportable_failure": has_tool_fail,
        }

    raw_passed = data["passed"]
    if type(raw_passed) is not bool:
        return {
            "passed": False,
            "verified": False,
            "verification_status": "verifier_error",
            "outcome": fail_outcome if has_tool_fail else "unknown",
            "missing": f"验收字段 passed 类型非法（{type(raw_passed).__name__}）",
            "rework_instruction": "",
            "reason": f"verifier_non_bool_passed:{type(raw_passed).__name__}",
            "reportable_failure": has_tool_fail,
        }

    missing_txt = str(data.get("missing") or "")[:120]
    rework_ins = str(data.get("rework_instruction") or "")[:600]
    reported_outcome = str(data.get("outcome") or "").strip().lower()

    # Deterministic override: if an executed tool failed without recovery, NEVER allow outcome='success'
    if has_tool_fail:
        return {
            "passed": False,
            "verified": False,
            "verification_status": "verified" if raw_passed is True else "unverified",
            "outcome": fail_outcome,
            "missing": missing_txt or f"工具执行失败：{fail_reason}",
            "rework_instruction": "" if raw_passed is True else rework_ins,
            "reason": f"tool_execution_failed:{fail_reason}",
            "reportable_failure": True,
        }

    if raw_passed is False:
        out_val = reported_outcome if reported_outcome in ("partial", "blocked", "failed", "unknown") else "failed"
        return {
            "passed": False,
            "verified": False,
            "verification_status": "unverified",
            "outcome": out_val,
            "missing": missing_txt or "验收未通过，缺少可验证证据",
            "rework_instruction": rework_ins or "请补充真实工具输出或回执证据。",
            "reason": "verifier_rejected",
            "reportable_failure": False,
        }

    # raw_passed is strictly True and no tool failure detected
    if reported_outcome in ("failed", "blocked", "unknown"):
        return {
            "passed": False,
            "verified": False,
            "verification_status": "verified",
            "outcome": reported_outcome,
            "missing": missing_txt or f"任务结论为 {reported_outcome}",
            "rework_instruction": rework_ins,
            "reason": f"verifier_outcome_{reported_outcome}",
            "reportable_failure": True,
        }

    eff_outcome = "partial" if reported_outcome == "partial" else "success"
    return {
        "passed": eff_outcome == "success",
        "verified": True,
        "verification_status": "verified",
        "outcome": eff_outcome,
        "missing": missing_txt,
        "rework_instruction": rework_ins,
        "reason": "verified" if eff_outcome == "success" else "verified_partial",
        "reportable_failure": eff_outcome != "success",
    }


def _has_dependency_cycle(
    database: Database,
    task_id: str | None,
    deps: list[str],
) -> bool:
    """DFS cycle detection over subagent_tasks depends_on graph."""
    cache: dict[str, list[str]] = {}

    def _get_deps(tid: str) -> list[str]:
        if task_id and tid == task_id:
            return list(deps)
        if tid not in cache:
            t = database.get_subagent_task(tid)
            cache[tid] = list(t.get("depends_on") or []) if t else []
        return cache[tid]

    visiting: set[str] = set()
    visited: set[str] = set()

    def _dfs(node: str) -> bool:
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        for nxt in _get_deps(node):
            if _dfs(nxt):
                return True
        visiting.remove(node)
        visited.add(node)
        return False

    if task_id:
        visiting.add(task_id)
    for d in deps:
        if _dfs(d):
            return True
    return False


def _evaluate_dependencies(
    database: Database,
    depends_on: list[str] | None,
    *,
    task_id: str | None = None,
    allow_failed_upstream: bool = False,
) -> dict[str, Any]:
    """Unified strict DAG dependency evaluator shared by launch_subagent_task and _trigger_ready_dependents."""
    deps = [str(d).strip() for d in (depends_on or []) if str(d).strip()]
    if not deps:
        return {
            "state": "ready",
            "ready_count": 0,
            "total": 0,
            "upstream_blocks": [],
            "failure_reason": "",
        }

    if _has_dependency_cycle(database, task_id, deps):
        return {
            "state": "blocked",
            "ready_count": 0,
            "total": len(deps),
            "upstream_blocks": [],
            "failure_reason": "cycle_detected",
        }

    upstream_blocks: list[str] = []
    ready_count = 0
    for dep_id in deps:
        dep_task = database.get_subagent_task(dep_id)
        if not dep_task:
            return {
                "state": "blocked",
                "ready_count": ready_count,
                "total": len(deps),
                "upstream_blocks": [],
                "failure_reason": f"missing_dependency:{dep_id}",
            }
        st = str(dep_task.get("status") or "")
        oc = str(dep_task.get("outcome") or "unknown")
        vs = str(dep_task.get("verification_status") or "unverified")

        if allow_failed_upstream:
            if st in ("done", "failed", "cancelled"):
                ready_count += 1
                upstream_blocks.append(
                    f"### 前置任务已结束（{st}/{oc}）：{dep_task['title']}（{dep_task.get('session_id', '')}）\n"
                    f"{(dep_task.get('result') or '')[:2200]}"
                )
            continue

        if st == "cancelled":
            return {
                "state": "blocked",
                "ready_count": ready_count,
                "total": len(deps),
                "upstream_blocks": [],
                "failure_reason": f"upstream_cancelled:{dep_id}",
            }
        if st == "failed":
            return {
                "state": "blocked",
                "ready_count": ready_count,
                "total": len(deps),
                "upstream_blocks": [],
                "failure_reason": f"upstream_failed:{dep_id}",
            }
        if st == "done":
            if oc != "success" or vs != "verified":
                return {
                    "state": "blocked",
                    "ready_count": ready_count,
                    "total": len(deps),
                    "upstream_blocks": [],
                    "failure_reason": f"upstream_not_verified_success:{dep_id}:outcome={oc},verification={vs}",
                }
            ready_count += 1
            upstream_blocks.append(
                f"### 前置任务已完成：{dep_task['title']}（{dep_task.get('session_id', '')}）\n"
                f"{(dep_task.get('result') or '')[:2200]}"
            )

    if ready_count == len(deps):
        return {
            "state": "ready",
            "ready_count": ready_count,
            "total": len(deps),
            "upstream_blocks": upstream_blocks,
            "failure_reason": "",
        }
    return {
        "state": "waiting",
        "ready_count": ready_count,
        "total": len(deps),
        "upstream_blocks": upstream_blocks,
        "failure_reason": "",
    }


def _trigger_ready_dependents(
    database: Database, completed_task_id: str | None = None
) -> list[str]:
    """Unified DAG auto-relay & cascade-blocker using atomic CAS claim_queued_subagent_task."""
    launched_ids: list[str] = []
    # Loop to propagate multi-hop cascade blocks (e.g. A fails -> B blocked -> C blocked)
    for _ in range(32):
        cascaded = False
        queued = database.list_queued_tasks()
        if not queued:
            break
        for qt in queued:
            deps = qt.get("depends_on") or []
            if not deps:
                continue
            allow_failed = bool((qt.get("auth_quota") or {}).get("allow_failed_upstream", False))
            ev = _evaluate_dependencies(
                database,
                deps,
                task_id=qt["id"],
                allow_failed_upstream=allow_failed,
            )
            if ev["state"] == "blocked":
                # Do NOT call complete_task_execution_tx here (queued task never owned session/bot lock)
                fresh = database.get_subagent_task(qt["id"])
                if fresh and fresh.get("status") == "queued":
                    blocked = database.update_subagent_task(
                        qt["id"],
                        status="failed",
                        outcome="blocked",
                        verification_status="unverified",
                        delivery_status="failed",
                        failure_reason=ev["failure_reason"],
                        progress_text=f"前置依赖未满足，已阻塞：{ev['failure_reason']}",
                        bump_version=True,
                    )
                    if blocked:
                        event_bus.publish(
                            "task_failed",
                            {"task": blocked, "error": ev["failure_reason"]},
                        )
                    cascaded = True
                continue

            if ev["state"] == "waiting":
                if completed_task_id is None or completed_task_id in deps:
                    upd = database.update_subagent_task(
                        qt["id"],
                        progress_text=f"等待前置任务完成（{ev['ready_count']}/{ev['total']}）…",
                    )
                    if upd:
                        event_bus.publish("task_update", {"task": upd})
                continue

            # state == "ready": atomic CAS claim guarantees downstream starts AT MOST ONCE
            if not database.claim_queued_subagent_task(qt["id"]):
                continue

            enriched_goal = (
                f"{qt['goal']}\n\n【前置依赖任务已全部完成 · 自动接力上下文】\n"
                + "\n\n".join(ev["upstream_blocks"])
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
                progress_text="前置依赖已全部验证通过，自动唤醒接力执行…",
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
            launched_ids.append(qt["id"])
        if not cascaded:
            break
    return launched_ids


def _build_report_path(date_prefix: str, title: str, task_id: str) -> str:
    try:
        from app.workspace import build_report_path as _ws_build_report_path  # type: ignore[attr-defined]

        return _ws_build_report_path(title=title, task_id=task_id, date_str=date_prefix)
    except Exception:
        pass
    return f"reports/{date_prefix}-{_safe_report_slug(title)}-{task_id[:8]}.md"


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


def _drain_task_instructions(
    database: Database,
    task_id: str,
    after_version: int,
) -> tuple[list[dict[str, Any]], int, dict[str, Any] | None]:
    """Fetch new persistent task instructions, mark them adopted, and return (items, new_ver, stop_ins)."""
    new_items = database.list_task_instructions(task_id, after_version=after_version)
    next_ver = after_version
    if new_items:
        next_ver = max(next_ver, max(int(i["version"]) for i in new_items))
        database.mark_task_instructions_status(task_id, next_ver, "adopted")
        database.update_subagent_task(task_id, instruction_version=next_ver)
    stop_ins = get_active_stop_instruction(database, task_id)
    return new_items, next_ver, stop_ins


async def _synthesize_takeover_report(
    *,
    database: Database,
    oai: AsyncOpenAI,
    cfg: dict[str, Any],
    use_codex: bool,
    task: dict[str, Any],
    bot_label: str,
    now_local: str,
    takeover_msg_id: str,
    header_prefix: str,
    can_stream_takeover: bool,
) -> str:
    """Generate Yuki's takeover summary for a completed/failed task (isolated from session lock)."""
    conversation_id = task.get("conversation_id") or ""
    session_id = task.get("session_id") or ""
    project_id = task.get("project_id") or "general"
    title = task.get("title") or ""
    goal = task.get("goal") or ""
    final_answer = task.get("result") or ""
    report_path = task.get("report_path") or ""
    task_id = task["id"]
    task_outcome = task.get("outcome") or "unknown"
    failure_reason = task.get("failure_reason") or ""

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

    outcome_hint = (
        f"注意：该任务执行结果状态为 outcome={task_outcome}"
        + (f"（原因：{failure_reason}）" if failure_reason else "")
        + "，请如实向用户汇报失败/阻塞/待核验状态，绝不要把失败汇报成成功。"
        if task_outcome != "success"
        else "该任务已通过验收（outcome=success）。"
    )
    takeover_prompt = (
        f"{persona.system_prompt}\n\n"
        f"当前时间：{now_local}\n"
        f"【接管汇报指令】：{outcome_hint}\n"
        "现在请你以你自己的主脑身份和人格口吻**接管结果并主动汇报给用户**：\n"
        "1. 先用自然亲切的一句话自然承接（不要生硬套模板或原样照搬机器日志）。\n"
        "2. 提炼保留所有关键数据、状态、表格、链接与核心结论，不要丢重要信息。\n"
        "3. 结合你们刚才的上下文，动脑给出你的分析判断和清晰可执行的下一步建议。\n"
        "4. 直接输出给用户的最终回复（Markdown 格式，简洁有力）。"
    )
    takeover_user = (
        f"【最近对话上下文】\n{history_ctx or '（无）'}\n\n"
        f"【后台子智能体任务回报】\n"
        f"- 团队成员：{bot_label}（session_id={session_id}，项目：{project_id}）\n"
        f"- 任务标题：{title}\n"
        f"- 任务目标：{goal}\n"
        f"- 四轴状态：status={task.get('status')}, outcome={task_outcome}, verification={task.get('verification_status')}\n"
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
            elif ctype == "error":
                raise RuntimeError(cev.get("message") or "Codex takeover failed")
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
    return "".join(takeover_parts).strip()


async def _deliver_task_report(
    database: Database,
    task_id: str,
    *,
    expected_version: int | None = None,
    oai: AsyncOpenAI | None = None,
    use_codex: bool | None = None,
    cfg: dict[str, Any] | None = None,
    bot_label: str = "",
    now_local: str = "",
) -> dict[str, Any]:
    """Deliver a finalized task's report OUTSIDE _session_lock.

    Failures here ONLY update delivery_status/delivery_error and NEVER overwrite
    task execution status/outcome or touch session/bot locks.
    """
    task = database.get_subagent_task(task_id)
    if not task:
        return {"ok": False, "error": "task_not_found"}
    if task.get("delivery_status") == "delivered":
        return {"ok": True, "already_delivered": True, "delivery_status": "delivered", "task": task}

    eff_ver = int(expected_version) if expected_version is not None else int(task["task_version"])
    session_id = task.get("session_id") or ""
    conversation_id = task.get("conversation_id") or ""
    project_id = task.get("project_id") or "general"
    title = task.get("title") or ""
    goal = task.get("goal") or ""
    final_answer = task.get("result") or ""
    tool_log = list(task.get("steps") or [])
    generated_image_url = task.get("image_url")
    task_status = task.get("status") or "done"
    task_outcome = task.get("outcome") or "unknown"

    if not bot_label:
        bot = database.get_bot_by_session(session_id) if session_id else None
        bot_label = (bot or {}).get("title") or session_id or "Worker"

    bot_conv = database.get_bot_by_session(session_id) if session_id else None
    bot_conv_id = (bot_conv or {}).get("id") or ""

    eff_cfg = cfg or database.effective_config()
    if not now_local:
        try:
            now_local = datetime.now(ZoneInfo(eff_cfg["timezone"])).strftime("%Y-%m-%d %H:%M %Z")
        except Exception:
            now_local = datetime.now().strftime("%Y-%m-%d %H:%M")
    eff_use_codex = (
        use_codex
        if use_codex is not None
        else (eff_cfg.get("engine_mode", "codex") == "codex" and bool(get_codex_status().get("logged_in")))
    )
    eff_oai = oai or _make_openai_client()

    if session_id:
        _DELIVERING_BY_SESSION[session_id] = task_id
    try:
        # Checkpoint 1: Check latest task instructions before generating takeover
        stop_ins = get_active_stop_instruction(database, task_id)
        if stop_ins:
            stop_ver = int(stop_ins["version"])
            database.mark_task_instructions_status(task_id, stop_ver, "adopted")
            database.mark_task_instructions_status(task_id, stop_ver, "applied")
            database.update_task_delivery_status(
                task_id,
                delivery_status="suppressed",
                delivery_error=f"blocked_by_instruction:v{stop_ver}:{stop_ins['intent']}",
                expected_version=eff_ver,
            )
            return {
                "ok": False,
                "suppressed": True,
                "delivery_status": "suppressed",
                "instruction_version": stop_ver,
                "reason": f"blocked_by_instruction:v{stop_ver}:{stop_ins['intent']}",
            }

        can_stream_takeover = bool(
            conversation_id
            and conversation_id != bot_conv_id
            and database.get_conversation(conversation_id)
        )
        takeover_msg_id = uuid.uuid4().hex
        status_badge = "已完成" if (task_status == "done" and task_outcome == "success") else "执行未达标/失败"
        header_prefix = f"【{bot_label} {status_badge} · {title}】\n\n"

        try:
            takeover_text = await _synthesize_takeover_report(
                database=database,
                oai=eff_oai,
                cfg=eff_cfg,
                use_codex=eff_use_codex,
                task=task,
                bot_label=bot_label,
                now_local=now_local,
                takeover_msg_id=takeover_msg_id,
                header_prefix=header_prefix,
                can_stream_takeover=can_stream_takeover,
            )
        except Exception as exc:
            logger.warning("Report delivery failed for task %s: %s", task_id, exc)
            database.update_task_delivery_status(
                task_id,
                delivery_status="failed",
                delivery_error=str(exc)[:300],
                expected_version=eff_ver,
            )
            return {
                "ok": False,
                "delivery_status": "failed",
                "error": str(exc),
                "task_id": task_id,
            }

        # Checkpoint 2: Final check right before external/user delivery
        stop_ins_final = get_active_stop_instruction(database, task_id)
        if stop_ins_final:
            stop_ver = int(stop_ins_final["version"])
            database.mark_task_instructions_status(task_id, stop_ver, "adopted")
            database.mark_task_instructions_status(task_id, stop_ver, "applied")
            database.update_task_delivery_status(
                task_id,
                delivery_status="suppressed",
                delivery_error=f"blocked_by_instruction:v{stop_ver}:{stop_ins_final['intent']}",
                expected_version=eff_ver,
            )
            return {
                "ok": False,
                "suppressed": True,
                "delivery_status": "suppressed",
                "instruction_version": stop_ver,
                "reason": f"blocked_by_instruction:v{stop_ver}:{stop_ins_final['intent']}",
            }

        report_content = (
            f"{header_prefix}{takeover_text}"
            if takeover_text
            else f"{header_prefix}{final_answer}"
        )
        spoken_body = takeover_text or final_answer

        # Safe channel redaction if privacy module is present and target is non-private
        target_conv = database.get_conversation(conversation_id) if conversation_id else None
        if target_conv and (target_conv.get("visibility") == "group" or target_conv.get("channel") not in ("", "app")):
            try:
                from app.privacy import redact_for_channel  # type: ignore[import-not-found]

                target_vis = str(target_conv.get("visibility") or "group")
                sens = str(task.get("sensitivity") or "normal")
                report_content = redact_for_channel(
                    report_content, target_visibility=target_vis, sensitivity=sens
                )
                spoken_body = redact_for_channel(
                    spoken_body, target_visibility=target_vis, sensitivity=sens
                )
            except ImportError:
                pass
            except Exception:
                pass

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

        # Memory 2.0: only sync successful verified findings into long-term shared memory
        if task_status == "done" and task_outcome == "success":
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
            notif_kind = "task_done" if (task_status == "done" and task_outcome == "success") else "task_failed"
            notif_title = (
                f"{bot_label} 已完成：{title}"
                if notif_kind == "task_done"
                else f"{bot_label} 任务未成功：{title}"
            )
            task_notif = database.add_notification(
                title=notif_title,
                body=(spoken_body or f"后台任务「{title}」结束（{task_outcome}）")[:240],
                kind=notif_kind,
                conversation_id=conversation_id,
            )
        except Exception:
            task_notif = None

        database.update_task_delivery_status(
            task_id,
            delivery_status="delivered",
            delivery_error="",
            expected_version=eff_ver,
        )

        # Mark all adopted instructions up to latest as applied
        latest_ins = database.get_latest_instruction(task_id)
        if latest_ins:
            database.mark_task_instructions_status(task_id, int(latest_ins["version"]), "applied")

        fresh_task = database.get_subagent_task(task_id)
        if task_status == "done" and task_outcome == "success":
            event_bus.publish(
                "task_done",
                {
                    "task": fresh_task,
                    "message": saved_msg,
                    "notification": task_notif,
                    "spoken_summary": f"刚才交给{bot_label}处理的{title}已经完成了。{spoken_body[:90]}",
                },
            )
        else:
            event_bus.publish(
                "task_failed",
                {
                    "task": fresh_task,
                    "message": saved_msg,
                    "notification": task_notif,
                    "error": task.get("failure_reason") or task_outcome,
                },
            )
        return {
            "ok": True,
            "delivery_status": "delivered",
            "task": fresh_task,
            "message": saved_msg,
            "notification": task_notif,
        }
    finally:
        if session_id and _DELIVERING_BY_SESSION.get(session_id) == task_id:
            _DELIVERING_BY_SESSION.pop(session_id, None)


async def retry_task_report(
    database: Database,
    task_id: str,
    *,
    oai: AsyncOpenAI | None = None,
) -> dict[str, Any]:
    """Retry ONLY the report delivery for a finalized task. Never re-runs tools or acquires session lock."""
    task = database.get_subagent_task(task_id)
    if not task:
        return {"ok": False, "error": f"找不到任务 {task_id}"}
    return await _deliver_task_report(
        database=database,
        task_id=task_id,
        expected_version=int(task["task_version"]),
        oai=oai,
    )


async def reverify_subagent_task(
    database: Database,
    task_id: str,
    *,
    oai: AsyncOpenAI | None = None,
    timeout_seconds: float = VERIFIER_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Re-verify an already persisted task result without re-executing any tools."""
    task = database.get_subagent_task(task_id)
    if not task:
        return {"ok": False, "error": f"找不到任务 {task_id}"}
    cfg = database.effective_config()
    eff_oai = oai or _make_openai_client()
    verdict = await _verify_subagent_result(
        oai=eff_oai,
        model=cfg["default_model"],
        title=task.get("title") or "",
        goal=task.get("goal") or "",
        acceptance_criteria=task.get("acceptance_criteria") or "",
        final_answer=task.get("result") or "",
        tool_log=list(task.get("steps") or []),
        timeout_seconds=timeout_seconds,
    )
    if verdict["passed"] and verdict["outcome"] == "success" and verdict["verification_status"] == "verified":
        new_status = "done"
        new_outcome = "success"
        new_vstatus = "verified"
        new_freason = ""
    else:
        new_status = "failed"
        new_outcome = verdict["outcome"]
        new_vstatus = verdict["verification_status"]
        new_freason = verdict.get("reason") or verdict.get("missing") or "reverify_failed"

    updated = database.update_subagent_task(
        task_id,
        status=new_status,
        outcome=new_outcome,
        verification_status=new_vstatus,
        verification_reason=verdict.get("reason") or verdict.get("missing") or "",
        failure_reason=new_freason,
        bump_version=True,
    )
    if new_status == "done" and new_outcome == "success" and new_vstatus == "verified":
        _trigger_ready_dependents(database, task_id)
    return {"ok": True, "verdict": verdict, "task": updated}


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
    holding_lock = False
    execution_finalized = False
    should_deliver = False
    final_task_version: int | None = None
    post_lock_oai: AsyncOpenAI | None = None
    post_lock_cfg: dict[str, Any] | None = None
    post_lock_use_codex = False
    post_lock_bot_label = session_id
    post_lock_now_local = ""

    try:
        if lock.locked():
            queued = database.update_subagent_task(
                task_id, progress_text=f"正在排队等待同会话机器人（{session_id}）完成上一步…"
            )
            if queued:
                event_bus.publish("task_update", {"task": queued})

        async with lock:
            holding_lock = True
            _RUNNING_BY_SESSION[session_id] = task_id

            task_row = database.get_subagent_task(task_id)
            exec_version = int((task_row or {}).get("task_version") or 1)
            task_quota = dict((task_row or {}).get("auth_quota") or {})
            bound_grant_key = str(task_quota.get("grant_key") or "").strip() or None
            bound_tool_pattern = str(task_quota.get("tool_pattern") or "").strip()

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
            post_lock_cfg = cfg
            oai = _make_openai_client()
            post_lock_oai = oai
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
            post_lock_now_local = now_local

            sess = database.get_or_create_subagent_session(session_id, project_id, title)
            prior_summary = (sess.get("context_summary") or "").strip()
            prior_history: list[dict[str, Any]] = list(sess.get("history") or [])

            # Memory 2.0 Layer 1: Deterministic Core Memory
            core_mems = database.get_core_memories(limit=8)
            core_mem_hint = ""
            if core_mems:
                core_mem_hint = "\n\n【全队共享核心档案（Core Memory）】\n" + "\n".join(
                    f"- 📌 [{m['category']}] {m['title']}：{m['content']}" for m in core_mems
                )

            # Memory 2.0 Layer 2: Scoped Hybrid Recalled Memories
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

            # Memory 2.0 Layer 3: Cross-Bot Shared Episodic Feed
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
            post_lock_bot_label = my_bot_name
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
                "请直接动手调用所需工具拿到真实结果，不要空谈方案；最后用清晰、精炼的中文 Markdown 输出结构化结果（结论先行，附带真实命令输出/回执/路径证据），供主脑 Yuki 验收与汇报给用户。"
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
            tool_results: list[dict[str, Any]] = []
            seen_inst_ver = 0

            final_answer = ""
            final_status = "failed"
            final_outcome = "unknown"
            final_vstatus = "unverified"
            final_vreason = ""
            final_failure_reason = ""

            try:
                ended_with_tool_calls = False
                hit_round_limit = False
                last_call_sig = ""
                same_sig_streak = 0
                rework_count = 0
                api_rounds = 0
                use_codex = cfg.get("engine_mode", "codex") == "codex" and bool(get_codex_status().get("logged_in"))
                post_lock_use_codex = use_codex

                if use_codex:
                    codex_tid = (sess.get("codex_thread_id") or "").strip()
                    codex_model = (cfg.get("codex_model") or "").strip() or None
                    cur_prompt = user_turn_text
                    while True:
                        new_ins, seen_inst_ver, stop_ins = _drain_task_instructions(
                            database, task_id, seen_inst_ver
                        )
                        if new_ins:
                            cur_prompt += "\n\n【主脑 / 用户实时追加指令】\n" + "\n".join(
                                f"- [v{i['version']}/{i['intent']}] {i['content']}" for i in new_ins
                            )
                        if stop_ins and stop_ins.get("intent") == "cancel":
                            final_status = "cancelled"
                            final_outcome = "blocked"
                            final_vstatus = "unverified"
                            final_failure_reason = f"cancelled_by_instruction:v{stop_ins['version']}"
                            break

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
                            elif ctype == "tool_result":
                                tool_results.append(
                                    {
                                        "tool_name": str(cev.get("tool_name") or "tool"),
                                        "ok": bool(cev.get("ok", True)),
                                        "failed": bool(cev.get("failed", False)),
                                        "output": str(cev.get("output") or "")[:1200],
                                        "error": str(cev.get("error") or "")[:300],
                                    }
                                )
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

                        # NEVER swallow Codex mid-stream error just because partial turn_parts exist!
                        if codex_err:
                            partial_txt = "".join(turn_parts).strip()
                            final_answer = (
                                f"{partial_txt}\n\n[执行中断错误] {codex_err}"
                                if partial_txt
                                else f"Codex 执行失败：{codex_err}"
                            )
                            final_status = "failed"
                            final_outcome = "failed"
                            final_vstatus = "unverified"
                            final_failure_reason = f"codex_error:{codex_err[:180]}"
                            break

                        final_answer = "".join(turn_parts).strip()
                        new_ins_after, seen_inst_ver, stop_ins_after = _drain_task_instructions(
                            database, task_id, seen_inst_ver
                        )
                        if stop_ins_after and stop_ins_after.get("intent") == "cancel":
                            final_status = "cancelled"
                            final_outcome = "blocked"
                            final_vstatus = "unverified"
                            final_failure_reason = f"cancelled_by_instruction:v{stop_ins_after['version']}"
                            break
                        if new_ins_after and any(i.get("intent") == "update" for i in new_ins_after):
                            cur_prompt = "【继续处理新收到的实时追加指令】"
                            continue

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
                            tool_results=tool_results,
                        )
                        # Check instructions that arrived during verification phase
                        _, seen_inst_ver, _ = _drain_task_instructions(database, task_id, seen_inst_ver)

                        if verdict["passed"] and verdict["outcome"] == "success" and verdict["verification_status"] == "verified":
                            tool_log.append("Verified ✓ 通过主脑验收")
                            final_status = "done"
                            final_outcome = "success"
                            final_vstatus = "verified"
                            final_vreason = verdict.get("reason") or "verified"
                            final_failure_reason = ""
                            upd_ok = database.update_subagent_task(task_id, steps=tool_log[-40:])
                            if upd_ok:
                                event_bus.publish("task_update", {"task": upd_ok})
                            break

                        if verdict["verification_status"] == "verifier_error":
                            tool_log.append(f"Verified ? 验收异常：{verdict.get('missing') or verdict.get('reason')}")
                            final_status = "failed"
                            final_outcome = verdict["outcome"]
                            final_vstatus = "verifier_error"
                            final_vreason = verdict.get("reason") or "verifier_error"
                            final_failure_reason = verdict.get("reason") or "verifier_error"
                            break

                        if verdict.get("reportable_failure"):
                            tool_log.append(f"Verified ✗ 确认失败：{verdict.get('missing') or verdict.get('reason')}")
                            final_status = "failed"
                            final_outcome = verdict["outcome"]
                            final_vstatus = verdict["verification_status"]
                            final_vreason = verdict.get("reason") or ""
                            final_failure_reason = verdict.get("reason") or "tool_execution_failed"
                            break

                        if rework_count < MAX_SUBAGENT_REWORKS:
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

                        # Rework budget exhausted -> NEVER mark done/success!
                        missing_txt = verdict.get("missing") or "验收未通过"
                        tool_log.append(f"Verified ✗ 返工次数已耗尽（{rework_count}/{MAX_SUBAGENT_REWORKS}）：{missing_txt}")
                        final_status = "failed"
                        final_outcome = "failed"
                        final_vstatus = "unverified"
                        final_vreason = verdict.get("reason") or missing_txt
                        final_failure_reason = f"rework_exhausted:{missing_txt[:120]}"
                        break

                while not use_codex:
                    # Drain persisted task-scoped instructions
                    new_ins, seen_inst_ver, stop_ins = _drain_task_instructions(
                        database, task_id, seen_inst_ver
                    )
                    if new_ins:
                        joined = "\n".join(
                            f"- [v{i['version']}/{i['intent']}] {i['content']}" for i in new_ins
                        )
                        messages.append(
                            {
                                "role": "user",
                                "content": f"【主脑 Yuki / 用户实时追加指令】\n{joined}",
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
                    if stop_ins and stop_ins.get("intent") == "cancel":
                        final_status = "cancelled"
                        final_outcome = "blocked"
                        final_vstatus = "unverified"
                        final_failure_reason = f"cancelled_by_instruction:v{stop_ins['version']}"
                        break

                    api_rounds += 1
                    if api_rounds > MAX_SUBAGENT_API_ROUNDS:
                        hit_round_limit = True
                        final_status = "failed"
                        final_outcome = "failed"
                        final_vstatus = "unverified"
                        final_failure_reason = "max_rounds_exceeded"
                        break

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
                        # Check instructions that arrived while waiting on LLM
                        new_ins_llm, seen_inst_ver, stop_ins_llm = _drain_task_instructions(
                            database, task_id, seen_inst_ver
                        )
                        if stop_ins_llm and stop_ins_llm.get("intent") == "cancel":
                            final_status = "cancelled"
                            final_outcome = "blocked"
                            final_vstatus = "unverified"
                            final_failure_reason = f"cancelled_by_instruction:v{stop_ins_llm['version']}"
                            break
                        if new_ins_llm and any(i.get("intent") == "update" for i in new_ins_llm):
                            joined_u = "\n".join(
                                f"- [v{i['version']}/{i['intent']}] {i['content']}" for i in new_ins_llm
                            )
                            messages.append({"role": "assistant", "content": final_answer})
                            messages.append(
                                {
                                    "role": "user",
                                    "content": f"【主脑 Yuki / 用户实时追加指令】\n{joined_u}",
                                }
                            )
                            continue

                        # Always run strict verification (including final rework attempt!)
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
                            tool_results=tool_results,
                        )
                        # Verification-phase instruction checkpoint
                        _, seen_inst_ver, _ = _drain_task_instructions(database, task_id, seen_inst_ver)

                        if verdict["passed"] and verdict["outcome"] == "success" and verdict["verification_status"] == "verified":
                            tool_log.append("Verified ✓ 通过主脑验收")
                            final_status = "done"
                            final_outcome = "success"
                            final_vstatus = "verified"
                            final_vreason = verdict.get("reason") or "verified"
                            final_failure_reason = ""
                            upd_ok = database.update_subagent_task(
                                task_id, steps=tool_log[-40:]
                            )
                            if upd_ok:
                                event_bus.publish("task_update", {"task": upd_ok})
                            break

                        # Verifier error -> fail closed, NEVER default pass, NEVER auto-rework side effects!
                        if verdict["verification_status"] == "verifier_error":
                            tool_log.append(f"Verified ? 验收异常：{verdict.get('missing') or verdict.get('reason')}")
                            final_status = "failed"
                            final_outcome = verdict["outcome"]
                            final_vstatus = "verifier_error"
                            final_vreason = verdict.get("reason") or "verifier_error"
                            final_failure_reason = verdict.get("reason") or "verifier_error"
                            break

                        # Reportable tool failure / blocked -> do not mislabel as success
                        if verdict.get("reportable_failure"):
                            tool_log.append(f"Verified ✗ 确认失败：{verdict.get('missing') or verdict.get('reason')}")
                            final_status = "failed"
                            final_outcome = verdict["outcome"]
                            final_vstatus = verdict["verification_status"]
                            final_vreason = verdict.get("reason") or ""
                            final_failure_reason = verdict.get("reason") or "tool_execution_failed"
                            break

                        if rework_count < MAX_SUBAGENT_REWORKS:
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

                        # Rework exhausted -> MUST be failed, NEVER done/success!
                        missing_txt = verdict.get("missing") or "验收未通过"
                        tool_log.append(f"Verified ✗ 返工次数已耗尽（{rework_count}/{MAX_SUBAGENT_REWORKS}）：{missing_txt}")
                        final_status = "failed"
                        final_outcome = "failed"
                        final_vstatus = "unverified"
                        final_vreason = verdict.get("reason") or missing_txt
                        final_failure_reason = f"rework_exhausted:{missing_txt[:120]}"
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
                        hit_round_limit = True
                        final_status = "failed"
                        final_outcome = "failed"
                        final_vstatus = "unverified"
                        final_failure_reason = "repeated_tool_loop"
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
                        # Check task instructions right before each tool call
                        _, seen_inst_ver, stop_tc = _drain_task_instructions(
                            database, task_id, seen_inst_ver
                        )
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

                        if stop_tc and stop_tc.get("intent") == "cancel":
                            result_str = json.dumps(
                                {"ok": False, "blocked": True, "reason": f"cancelled_by_instruction:v{stop_tc['version']}"},
                                ensure_ascii=False,
                            )
                            ui_event = None
                        elif tc.function.name == "message_peer":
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
                            eff_grant = (
                                bound_grant_key
                                if (bound_grant_key and (not bound_tool_pattern or bound_tool_pattern in ("*", tc.function.name)))
                                else None
                            )
                            result_str, ui_event = await execute_tool(
                                name=tc.function.name,
                                arguments_json=tc.function.arguments or "{}",
                                database=database,
                                openai_client=oai,
                                source=my_bot_name,
                                task_id=task_id,
                                session_id=session_id,
                                conversation_id=conversation_id,
                                grant_key=eff_grant,
                            )
                        if ui_event and ui_event.get("type") == "image" and ui_event.get("url"):
                            generated_image_url = ui_event["url"]

                        tc_failed = _tool_result_failed(result_str)
                        parsed_tc: dict[str, Any] = {}
                        try:
                            p_tmp = json.loads(result_str)
                            if isinstance(p_tmp, dict):
                                parsed_tc = p_tmp
                        except Exception:
                            pass
                        tool_results.append(
                            {
                                "tool_name": tc.function.name,
                                "ok": not tc_failed,
                                "failed": tc_failed,
                                "blocked": bool(parsed_tc.get("blocked")),
                                "denied": bool(parsed_tc.get("denied")),
                                "status": parsed_tc.get("status", "failed" if tc_failed else "succeeded"),
                                "output": str(result_str or "")[:1200],
                                "error": str(parsed_tc.get("error") or parsed_tc.get("reason") or ""),
                            }
                        )

                        if tc_failed:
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

                # If API loop hit safety cap while still calling tools, synthesize evidence
                # but NEVER promote to done/success!
                if (not use_codex) and hit_round_limit:
                    upd = database.update_subagent_task(
                        task_id, progress_text=f"[{session_id}] 已达安全轮次上限，整理现有证据…"
                    )
                    if upd:
                        event_bus.publish("task_update", {"task": upd})
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "工具调用轮次已达安全上限，请停止调用工具。"
                                "请直接基于已有工具证据说明已完成和未完成项。"
                            ),
                        }
                    )
                    synth_kwargs: dict[str, Any] = {
                        "model": model,
                        "messages": messages,
                        "stream": False,
                    }
                    try:
                        s_resp = await oai.chat.completions.create(**synth_kwargs)
                        final_answer = (s_resp.choices[0].message.content or "").strip()
                    except Exception as synth_exc:
                        logger.warning("Subagent cap synthesis failed: %s", synth_exc)
                    final_status = "failed"
                    final_outcome = "partial" if final_answer else "failed"
                    final_vstatus = "unverified"
                    if not final_failure_reason:
                        final_failure_reason = "max_rounds_exceeded"

                # NEVER fabricate fake completion message on empty reply
                if not final_answer and generated_image_url:
                    final_answer = f"「{title}」图片已生成：{generated_image_url}"
                if not final_answer:
                    final_answer = f"「{title}」未产生有效输出（空回复）。"
                    final_status = "failed"
                    final_outcome = "failed"
                    final_vstatus = "unverified"
                    if not final_failure_reason:
                        final_failure_reason = "empty_response"

                # Persist updated session history & rolling summary (keep status='running' until atomic TX)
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
                    status="running",
                    context_summary=new_summary,
                    history=new_history,
                    last_task_id=task_id,
                    inc_turn=True,
                )

                # Non-overwriting report path: reports/{date}-{slug}-{task_id[:8]}.md
                report_path = _build_report_path(date_prefix, title, task_id)
                try:
                    workspace.write_file(
                        report_path,
                        (
                            f"# {title}\n\n"
                            f"- 时间：{now_local}\n"
                            f"- 任务 ID：`{task_id}`\n"
                            f"- 子智能体会话：`{session_id}`（项目：`{project_id}`）\n"
                            f"- 执行状态：`status={final_status}`, `outcome={final_outcome}`, `verification={final_vstatus}`\n"
                            f"- 任务目标：{goal}\n\n---\n\n{final_answer}\n"
                        ),
                    )
                except Exception as exc:
                    logger.warning("Failed to archive subagent report to workspace: %s", exc)

                final_progress = (
                    f"已完成 · {my_bot_name}（待主脑汇报）"
                    if (final_status == "done" and final_outcome == "success")
                    else f"执行未成功（{final_outcome}/{final_vstatus}）· {my_bot_name}"
                )

                # Atomic single-transaction completion: task 4-axis state + session idle + bot idle
                ok_tx, new_ver = database.complete_task_execution_tx(
                    task_id,
                    expected_version=exec_version,
                    status=final_status,
                    outcome=final_outcome,
                    verification_status=final_vstatus,
                    verification_reason=final_vreason,
                    delivery_status="pending",
                    result_summary=final_answer,
                    report_path=report_path,
                    failure_reason=final_failure_reason,
                    session_id=session_id,
                    session_status="idle",
                    bot_conv_id=bot_conv_id,
                    bot_name=my_bot_name,
                    bot_status="idle",
                    progress_text=final_progress,
                    steps=tool_log[-40:],
                    image_url=generated_image_url,
                )
                if ok_tx:
                    final_task_version = new_ver
                else:
                    fresh_t = database.get_subagent_task(task_id)
                    final_task_version = int((fresh_t or {}).get("task_version") or new_ver or exec_version)
                execution_finalized = True

                bot_done = database.get_conversation(bot_conv_id)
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

                should_deliver = final_status != "cancelled"

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Subagent task %s failed during execution", task_id)
                err_msg = str(exc)
                ok_tx, new_ver = database.complete_task_execution_tx(
                    task_id,
                    expected_version=exec_version,
                    status="failed",
                    outcome="failed",
                    verification_status="unverified",
                    verification_reason=f"worker_exception:{type(exc).__name__}",
                    delivery_status="pending",
                    result_summary=err_msg,
                    failure_reason=f"worker_exception:{type(exc).__name__}:{err_msg[:180]}",
                    session_id=session_id,
                    session_status="idle",
                    bot_conv_id=bot_conv_id,
                    bot_name=my_bot_name,
                    bot_status="idle",
                    progress_text=f"执行失败（{session_id}）：{err_msg[:120]}",
                    steps=tool_log[-40:],
                )
                final_task_version = new_ver if ok_tx else exec_version
                execution_finalized = True
                b_idle = database.get_conversation(bot_conv_id)
                if b_idle:
                    event_bus.publish("bot_updated", {"bot": b_idle})
                should_deliver = True
            finally:
                holding_lock = False
                # Clear running-session ownership BEFORE releasing _session_lock so the next task on this session sees a clean state
                if _RUNNING_BY_SESSION.get(session_id) == task_id:
                    _RUNNING_BY_SESSION.pop(session_id, None)

        # === OUTSIDE _session_lock ===
        # 1. Trigger/cascade DAG dependents (no longer blocked by delivery or same-session lock!)
        _trigger_ready_dependents(database, task_id)

        # 2. Decoupled report delivery (retryable independently without touching session/bot locks)
        if should_deliver:
            await _deliver_task_report(
                database=database,
                task_id=task_id,
                expected_version=final_task_version,
                oai=post_lock_oai,
                use_codex=post_lock_use_codex,
                cfg=post_lock_cfg,
                bot_label=post_lock_bot_label,
                now_local=post_lock_now_local,
            )

    except asyncio.CancelledError:
        if execution_finalized:
            # Execution already committed and lock was released; NEVER overwrite task status/outcome or touch session/bot!
            try:
                database.update_task_delivery_status(
                    task_id,
                    delivery_status="failed",
                    delivery_error="delivery_cancelled",
                    expected_version=final_task_version,
                )
            except Exception:
                pass
            raise
        if holding_lock:
            # Only reset session/bot if we actually held the lock (never clobber another task's running state!)
            task_now = database.get_subagent_task(task_id)
            cur_ver = int((task_now or {}).get("task_version") or 1)
            database.complete_task_execution_tx(
                task_id,
                expected_version=cur_ver,
                status="cancelled",
                outcome="failed",
                verification_status="unverified",
                delivery_status="failed",
                failure_reason="cancelled",
                session_id=session_id,
                session_status="idle",
                bot_conv_id=bot_conv_id,
                bot_status="idle",
                progress_text=f"已取消（{session_id}）",
            )
            b_idle = database.get_conversation(bot_conv_id)
            if b_idle:
                event_bus.publish("bot_updated", {"bot": b_idle})
        else:
            # Cancelled while waiting for lock -> do NOT touch session or bot status!
            database.update_subagent_task(
                task_id,
                status="cancelled",
                outcome="failed",
                verification_status="unverified",
                delivery_status="failed",
                failure_reason="cancelled_while_waiting",
                progress_text=f"排队期间已取消（{session_id}）",
                bump_version=True,
            )
        cancelled_task = database.get_subagent_task(task_id)
        event_bus.publish("task_failed", {"task": cancelled_task, "error": "任务已取消"})
        _trigger_ready_dependents(database, task_id)
        raise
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
    *,
    allow_failed_upstream: bool = False,
    auth_quota: dict[str, Any] | None = None,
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
    quota_payload = dict(auth_quota or {})
    if allow_failed_upstream:
        quota_payload["allow_failed_upstream"] = True

    dep_eval = _evaluate_dependencies(
        database,
        deps,
        allow_failed_upstream=allow_failed_upstream,
    )

    if dep_eval["state"] == "blocked":
        task = database.create_subagent_task(
            conversation_id=conversation_id,
            title=title,
            goal=goal,
            session_id=sid,
            project_id=pid,
            acceptance_criteria=acceptance_criteria,
            depends_on=deps,
            status="failed",
            outcome="blocked",
            verification_status="unverified",
            delivery_status="failed",
            failure_reason=dep_eval["failure_reason"],
            progress_text=f"前置依赖未满足，已拒绝启动：{dep_eval['failure_reason']}",
            auth_quota_json=quota_payload,
        )
        event_bus.publish("task_failed", {"task": task, "error": dep_eval["failure_reason"]})
        task["bot_id"] = bot["id"]
        task["bot_name"] = bot["title"]
        task["bot_role"] = bot["role_desc"]
        return task

    if dep_eval["state"] == "waiting":
        task = database.create_subagent_task(
            conversation_id=conversation_id,
            title=title,
            goal=goal,
            session_id=sid,
            project_id=pid,
            acceptance_criteria=acceptance_criteria,
            depends_on=deps,
            status="queued",
            progress_text=f"等待前置任务完成（{dep_eval['ready_count']}/{dep_eval['total']}）…",
            auth_quota_json=quota_payload,
        )
        event_bus.publish("task_created", {"task": task})
        # Re-check immediately in case upstream completed concurrently during task creation
        _trigger_ready_dependents(database, None)
        refreshed = database.get_subagent_task(task["id"]) or task
        refreshed["bot_id"] = bot["id"]
        refreshed["bot_name"] = bot["title"]
        refreshed["bot_role"] = bot["role_desc"]
        return refreshed

    # state == "ready": enrich goal with verified upstream context if deps exist
    launch_goal = goal
    if deps and dep_eval["upstream_blocks"]:
        launch_goal = (
            f"{goal}\n\n【前置依赖任务已全部完成 · 自动接力上下文】\n"
            + "\n\n".join(dep_eval["upstream_blocks"])
        )

    task = database.create_subagent_task(
        conversation_id=conversation_id,
        title=title,
        goal=launch_goal,
        session_id=sid,
        project_id=pid,
        acceptance_criteria=acceptance_criteria,
        depends_on=deps,
        auth_quota_json=quota_payload,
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
            goal=launch_goal,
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
    *,
    task_id: str = "",
    sender: str = "user",
    intent: str = "",
) -> dict[str, Any]:
    """Persist a versioned instruction bound strictly to task_id (never leaking across unrelated tasks)."""
    clean_msg = (message or "").strip()
    if not clean_msg:
        return {"ok": False, "error": "message 不能为空"}

    eff_intent = detect_instruction_intent(clean_msg, intent)
    sid = _normalize_id(session_id)
    target_task: dict[str, Any] | None = None

    if task_id and task_id.strip():
        target_task = database.get_subagent_task(task_id.strip())
        if not target_task:
            return {"ok": False, "error": f"找不到任务 {task_id}"}
        if not sid:
            sid = target_task.get("session_id") or ""
    else:
        if not sid:
            return {"ok": False, "error": "session_id 不能为空"}
        sess = database.get_subagent_session(sid)
        if not sess:
            return {"ok": False, "error": f"找不到子智能体会话 {sid}"}
        active_tid = _RUNNING_BY_SESSION.get(sid) or _DELIVERING_BY_SESSION.get(sid)
        if active_tid:
            target_task = database.get_subagent_task(active_tid)
        elif sess.get("last_task_id"):
            cand = database.get_subagent_task(sess["last_task_id"])
            if cand and (
                cand.get("status") in ("running", "queued")
                or cand.get("delivery_status") == "pending"
                or eff_intent in ("stop_delivery", "cancel")
            ):
                target_task = cand

    if target_task:
        tid = target_task["id"]
        receipts = database.list_action_receipts(task_id=tid)
        succeeded_receipts = [r for r in receipts if r.get("status") == "succeeded"]
        already_delivered = target_task.get("delivery_status") == "delivered"
        is_terminal = target_task.get("status") in ("done", "failed", "cancelled")

        # If task already delivered (or external send already succeeded on a finished task)
        if is_terminal and (already_delivered or (eff_intent in ("stop_delivery", "cancel") and succeeded_receipts)):
            if eff_intent in ("stop_delivery", "cancel"):
                ins = database.add_task_instruction(
                    tid, sid, clean_msg, sender=sender, intent=eff_intent
                )
                database.mark_task_instructions_status(tid, int(ins["version"]), "expired")
                sent_at = (
                    succeeded_receipts[0].get("updated_at", "")
                    if succeeded_receipts
                    else target_task.get("updated_at", "")
                )
                ext_receipt = (
                    succeeded_receipts[0].get("external_receipt", "")
                    if succeeded_receipts
                    else ""
                )
                return {
                    "ok": True,
                    "mode": "already_sent",
                    "already_sent": True,
                    "intercepted": False,
                    "task_id": tid,
                    "session_id": sid,
                    "version": ins["version"],
                    "intent": eff_intent,
                    "status": "expired",
                    "delivery_status": target_task.get("delivery_status", ""),
                    "sent_at": sent_at,
                    "external_receipt": ext_receipt,
                    "receipts": succeeded_receipts,
                    "detail": f"任务 {tid} 已完成并已发送（发送时间：{sent_at}），无法拦截；指令仅绑定该任务，不会带入后续新任务。",
                }
            # Normal update on an idle/completed task -> fall through to start a new resumed task
            target_task = None

    if target_task:
        tid = target_task["id"]
        receipts = database.list_action_receipts(task_id=tid)
        succeeded_receipts = [r for r in receipts if r.get("status") == "succeeded"]
        ins = database.add_task_instruction(
            tid,
            sid,
            clean_msg,
            sender=sender,
            intent=eff_intent,
        )
        database.update_subagent_task(tid, instruction_version=ins["version"])
        return {
            "ok": True,
            "mode": "steered_live",
            "session_id": sid,
            "task_id": tid,
            "version": ins["version"],
            "intent": eff_intent,
            "status": ins["status"],
            "instruction_id": ins["id"],
            "already_executed_receipts": succeeded_receipts,
            "detail": f"已为任务 {tid} 持久化第 v{ins['version']} 版追加指令（intent={eff_intent}）",
        }

    # No active/pending task: NEVER start a new task for a stop/cancel instruction
    if eff_intent in ("stop_delivery", "cancel"):
        return {
            "ok": True,
            "mode": "no_active_task",
            "intercepted": False,
            "session_id": sid,
            "intent": eff_intent,
            "detail": "当前没有正在执行或待发送的任务；停止指令不会带入后续新任务。",
        }

    sess = database.get_subagent_session(sid)
    if not sess:
        return {"ok": False, "error": f"找不到子智能体会话 {sid}"}

    # Session is idle -> wake it up seamlessly with its full history & context_summary
    follow_title = title.strip() or f"续跟 · {sess.get('name') or sid}"
    task = launch_subagent_task(
        database=database,
        conversation_id=conversation_id,
        title=follow_title,
        goal=clean_msg,
        session_id=sid,
        project_id=sess.get("project_id") or "general",
    )
    ins = database.add_task_instruction(
        task["id"], sid, clean_msg, sender=sender, intent=eff_intent
    )
    return {
        "ok": True,
        "mode": "resumed_session",
        "session_id": sid,
        "task_id": task["id"],
        "version": ins["version"],
        "intent": eff_intent,
        "status": ins["status"],
        "title": task["title"],
    }


def cancel_subagent_task(
    database: Database,
    task_id: str = "",
    session_id: str = "",
) -> dict[str, Any]:
    """Cancel a running or queued subagent task by task_id or session_id and cascade to DAG dependents."""
    tid = (task_id or "").strip()
    if not tid and session_id:
        tid = _RUNNING_BY_SESSION.get(_normalize_id(session_id), "")
    if not tid:
        return {"ok": False, "error": "未找到正在运行的匹配任务（请提供 task_id 或 session_id）"}

    atask = _RUNNING_TASKS.get(tid)
    if atask and not atask.done():
        atask.cancel()
        return {"ok": True, "cancelled": True, "task_id": tid}

    # Mark stale DB row cancelled if still listed as running or queued
    existing = database.get_subagent_task(tid)
    if existing and existing.get("status") in ("running", "queued"):
        was_running = existing.get("status") == "running"
        database.update_subagent_task(
            tid,
            status="cancelled",
            outcome="failed",
            verification_status="unverified",
            delivery_status="failed",
            failure_reason="cancelled",
            progress_text="已取消",
            bump_version=True,
        )
        if was_running and existing.get("session_id"):
            database.update_subagent_session(existing["session_id"], status="idle")
            bot = database.get_bot_by_session(existing["session_id"])
            if bot:
                database.update_conversation(bot["id"], bot_status="idle")
        _trigger_ready_dependents(database, tid)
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
            "outcome": t.get("outcome", "unknown"),
            "verification_status": t.get("verification_status", "unverified"),
            "delivery_status": t.get("delivery_status", "pending"),
            "failure_reason": t.get("failure_reason", ""),
            "report_path": t.get("report_path", ""),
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
