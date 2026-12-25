"""Lightweight stdio MCP server exposing Yuki's Swarm 2.0, Memory, Blackboard,
Reminder/Schedule, and SenMaaS Ops tools to the local Codex app-server runtime.

Invoked by Codex via `/root/.codex/config.toml`:
  [mcp_servers.yuki_swarm]
  command = "python3"
  args = ["-m", "app.yuki_mcp_server"]
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from typing import Any

INTERNAL_BASE = os.environ.get("YUKI_INTERNAL_API", "http://127.0.0.1:8000").rstrip("/")


def _get_internal_token() -> str:
    t = os.environ.get("YUKI_INTERNAL_TOKEN", "").strip()
    if t:
        return t
    try:
        with open("/tmp/.yuki_internal_token", "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


INTERNAL_TOKEN = _get_internal_token()
ROLE_MODE = os.environ.get("YUKI_MCP_ROLE", "all")

# Tools exposed through Yuki MCP (Codex already has native shell/file/web_search!)
EXPOSED_TOOL_NAMES = {
    "create_bot",
    "delegate_task",
    "subagent_status",
    "send_subagent_message",
    "cancel_subagent_task",
    "blackboard_read",
    "blackboard_update",
    "message_peer",
    "handoff_task",
    "save_memory",
    "search_memory",
    "delete_memory",
    "recent_team_events",
    "create_reminder",
    "create_schedule",
    "generate_image",
    "infra_host_health",
    "infra_docker_status",
    "infra_docker_logs",
    "senmaas_cred_status",
    "senmaas_cred_renew",
    "senmaas_prod_status",
    "senmaas_archive_status",
    "senmaas_archive_config",
    "senmaas_prod_logs",
    "senmaas_archive_set_limit",
    "senmaas_ssh_exec",
    "pc_exec",
    "pc_read_file",
    "pc_write_file",
    "pc_list_dir",
    "pc_screenshot",
    "pc_open",
}

HIGH_RISK_TOOL_NAMES = {
    "senmaas_ssh_exec",
    "senmaas_archive_set_limit",
    "senmaas_cred_renew",
    "host_shell_exec",
    "pc_exec",
    "pc_write_file",
    "pc_open",
    "pc_screenshot",
    "delete_memory",
    "cancel_subagent_task",
    "mcp_manage_server",
}

READONLY_TOOL_NAMES = {
    "subagent_status",
    "blackboard_read",
    "search_memory",
    "recent_team_events",
    "infra_host_health",
    "infra_docker_status",
    "infra_docker_logs",
    "senmaas_cred_status",
    "senmaas_prod_status",
    "senmaas_archive_status",
    "senmaas_archive_config",
    "senmaas_prod_logs",
    "pc_read_file",
    "pc_list_dir",
}

RESTRICTED_TOOL_NAMES = EXPOSED_TOOL_NAMES - HIGH_RISK_TOOL_NAMES

MAIN_BRAIN_TOOL_NAMES = {
    "create_bot",
    "delegate_task",
    "subagent_status",
    "send_subagent_message",
    "cancel_subagent_task",
    "blackboard_read",
    "blackboard_update",
    "message_peer",
    "handoff_task",
    "save_memory",
    "search_memory",
    "recent_team_events",
    "create_reminder",
    "create_schedule",
}


def get_effective_role_mode(role_mode: str | None = None) -> str:
    if role_mode is not None:
        return role_mode.strip().lower() or "readonly"
    env_val = os.environ.get("YUKI_MCP_ROLE")
    if env_val is not None and env_val.strip():
        return env_val.strip().lower()
    return (ROLE_MODE or "readonly").strip().lower()


def get_allowed_tool_names(role_mode: str | None = None) -> set[str]:
    """Enforce ROLE_MODE tool boundary (fail-closed to readonly on unknown mode)."""
    mode = get_effective_role_mode(role_mode)
    if mode in ("all", "full", "admin"):
        return set(EXPOSED_TOOL_NAMES)
    if mode in ("restricted", "safe", "standard"):
        return set(RESTRICTED_TOOL_NAMES)
    if mode in ("main", "master", "orchestrator"):
        return set(MAIN_BRAIN_TOOL_NAMES)
    if mode in ("readonly", "read_only", "read-only", "audit"):
        return set(READONLY_TOOL_NAMES)
    # Unknown mode: fail-closed to readonly
    return set(READONLY_TOOL_NAMES)


def _http_json(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    url = f"{INTERNAL_BASE}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"}
    if INTERNAL_TOKEN:
        headers["X-Yuki-Internal-Token"] = INTERNAL_TOKEN
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=180) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _list_tools(role_mode: str | None = None) -> list[dict[str, Any]]:
    try:
        from app.tools import TOOL_DEFINITIONS
    except Exception:
        return []
    allowed = get_allowed_tool_names(role_mode)
    out = []
    for item in TOOL_DEFINITIONS:
        fn = item.get("function") or {}
        name = fn.get("name", "")
        if name not in allowed:
            continue
        out.append(
            {
                "name": name,
                "description": fn.get("description", ""),
                "inputSchema": fn.get("parameters", {"type": "object", "properties": {}}),
            }
        )
    return out


def handle_tool_call(
    tool_name: str,
    tool_args: dict[str, Any] | None = None,
    *,
    role_mode: str | None = None,
) -> tuple[str, bool]:
    """Execute a tool call if permitted by ROLE_MODE; returns (text_payload, is_error)."""
    t_name = str(tool_name or "").strip()
    eff_mode = get_effective_role_mode(role_mode)
    allowed = get_allowed_tool_names(eff_mode)
    if t_name not in allowed:
        return (
            json.dumps(
                {
                    "ok": False,
                    "error": f"Tool '{t_name}' is not permitted under ROLE_MODE='{eff_mode}'",
                    "role_mode": eff_mode,
                },
                ensure_ascii=False,
            ),
            True,
        )
    try:
        res = _http_json(
            "POST",
            "/api/internal/tool",
            {
                "name": t_name,
                "arguments": tool_args or {},
                "conversation_id": os.environ.get("YUKI_ACTIVE_CONV_ID", "yuki-master"),
                "sender_name": os.environ.get("YUKI_ACTIVE_SENDER", "Yuki"),
                "sender_session_id": os.environ.get("YUKI_ACTIVE_SESSION_ID", ""),
                "project_id": os.environ.get("YUKI_ACTIVE_PROJECT_ID", "general"),
            },
        )
        text = res.get("output") if isinstance(res, dict) else json.dumps(res, ensure_ascii=False)
        return str(text), False
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), True


def _write_msg(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> None:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        req_id = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params") or {}

        if method == "initialize":
            _write_msg(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": params.get("protocolVersion") or "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "yuki-swarm", "version": "1.0.22"},
                    },
                }
            )
            continue

        if method in ("notifications/initialized", "initialized"):
            continue

        if method == "ping":
            _write_msg({"jsonrpc": "2.0", "id": req_id, "result": {}})
            continue

        if method == "tools/list":
            _write_msg(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"tools": _list_tools()},
                }
            )
            continue

        if method == "tools/call":
            t_name = str(params.get("name") or "")
            t_args = params.get("arguments") or {}
            text, is_err = handle_tool_call(t_name, t_args)
            _write_msg(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": text}],
                        "isError": is_err,
                    },
                }
            )
            continue

        if req_id is not None:
            _write_msg(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
            )


if __name__ == "__main__":
    main()
