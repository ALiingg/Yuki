import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

import httpx

from app.db import Database
from app.infra import redact_sensitive

logger = logging.getLogger("mygrok.mcp")


def _slug(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]+", "_", name.strip()).strip("_").lower() or "srv"


def _parse_json_or_sse(resp: httpx.Response) -> dict[str, Any]:
    ctype = resp.headers.get("content-type", "")
    text = resp.text.strip()
    if "text/event-stream" in ctype or text.startswith("event:") or text.startswith("data:"):
        last_data = ""
        for line in text.splitlines():
            if line.startswith("data:"):
                val = line[5:].strip()
                if val:
                    last_data = val
        if last_data:
            return json.loads(last_data)
    return resp.json()


async def _rpc_call(
    url: str,
    auth_header: str,
    method: str,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if auth_header.strip():
        headers["Authorization"] = auth_header.strip()

    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": params or {},
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        data = _parse_json_or_sse(resp)
        if "error" in data and data["error"]:
            raise RuntimeError(str(data["error"]))
        return data.get("result") or {}


async def sync_mcp_server_tools(database: Database, server_id: str) -> dict[str, Any]:
    srv = database.get_mcp_server(server_id)
    if not srv:
        raise ValueError("MCP 服务器不存在")

    # Best-effort initialize (some stateless HTTP MCP servers skip it)
    try:
        await _rpc_call(
            srv["url"],
            srv["auth_header"],
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "yuki", "version": "0.2.0"},
            },
        )
    except Exception:
        pass

    result = await _rpc_call(srv["url"], srv["auth_header"], "tools/list", {})
    tools = result.get("tools") if isinstance(result, dict) else []
    if not isinstance(tools, list):
        tools = []

    now = datetime.now(timezone.utc).isoformat()
    updated = database.update_mcp_server(
        server_id,
        tools_cache=tools,
        last_sync_at=now,
    )
    return {"server": updated, "tool_count": len(tools)}


def build_dynamic_mcp_tool_definitions(database: Database) -> list[dict[str, Any]]:
    defs: list[dict[str, Any]] = []
    for srv in database.list_mcp_servers():
        if not srv.get("enabled"):
            continue
        prefix = f"mcp__{_slug(srv['name'])}__"
        for t in srv.get("tools_cache") or []:
            tname = t.get("name")
            if not tname:
                continue
            schema = t.get("inputSchema") or {"type": "object", "properties": {}}
            defs.append(
                {
                    "type": "function",
                    "function": {
                        "name": f"{prefix}{tname}"[:64],
                        "description": f"[MCP:{srv['name']}] {t.get('description') or tname}",
                        "parameters": schema,
                    },
                }
            )
    return defs


async def call_dynamic_mcp_tool(
    database: Database,
    namespaced_name: str,
    arguments: dict[str, Any],
) -> str:
    for srv in database.list_mcp_servers():
        if not srv.get("enabled"):
            continue
        prefix = f"mcp__{_slug(srv['name'])}__"
        if namespaced_name.startswith(prefix):
            raw_tool = namespaced_name[len(prefix) :]
            try:
                res = await _rpc_call(
                    srv["url"],
                    srv["auth_header"],
                    "tools/call",
                    {"name": raw_tool, "arguments": arguments},
                )
                return redact_sensitive(json.dumps(res, ensure_ascii=False))[:8000]
            except Exception as exc:
                return json.dumps({"error": f"MCP {srv['name']}/{raw_tool} 失败: {exc}"}, ensure_ascii=False)
    return json.dumps({"error": f"未找到匹配的 MCP 工具: {namespaced_name}"}, ensure_ascii=False)
