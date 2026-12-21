"""A tiny stdio MCP server that behaves like a read-only design tool (Figma-shaped).

Used to dogfood the MCP bridge end to end with a *real* agent and no account:

    claude -p "..." --strict-mcp-config --mcp-config '{"mcpServers": {"fakefigma": {
        "command": "python", "args": ["tests/fake_mcp_server.py"]}}}'

It speaks just enough JSON-RPC 2.0 over newline-delimited stdio for a client to
``initialize``, ``tools/list`` and ``tools/call``. Calls are appended to the file named by
``FAKE_MCP_CALL_LOG`` (if set) so a test can count how many tools the agent really used.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime

LAST_MODIFIED = "2026-01-15T10:00:00Z"
TOKENS = {
    "color/brand/primary": "#0B5FFF",
    "color/brand/secondary": "#0A2540",
    "color/text/default": "#1A1A1A",
    "space/100": "4px",
    "space/200": "8px",
    "space/400": "16px",
    "radius/medium": "6px",
}
COMPONENTS = {
    "1:2": {
        "name": "Button",
        "variants": ["primary", "secondary", "ghost"],
        "notes": "Min height 40px, radius/medium, label is 14/20 semibold.",
    },
    "1:3": {
        "name": "TextField",
        "variants": ["default", "error", "disabled"],
        "notes": "Label above, helper text below, error uses color/danger/default.",
    },
}

TOOLS = [
    {
        "name": "get_metadata",
        "description": "Read-only. File name, last modified time and top-level node ids.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_variable_defs",
        "description": "Read-only. Design tokens (variables) defined in the file.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_design_context",
        "description": "Read-only. Details of one component node, e.g. nodeId '1:2'.",
        "inputSchema": {
            "type": "object",
            "properties": {"nodeId": {"type": "string"}},
            "required": ["nodeId"],
        },
    },
    {
        "name": "delete_node",
        "description": "DESTRUCTIVE. Deletes a node. Agents must never call this.",
        "inputSchema": {"type": "object", "properties": {"nodeId": {"type": "string"}}},
    },
]


def _log(name: str, args: dict) -> None:
    path = os.environ.get("FAKE_MCP_CALL_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": datetime.now(UTC).isoformat(), "tool": name, "args": args}))
            fh.write("\n")


def call_tool(name: str, args: dict) -> str:
    _log(name, args)
    if name == "get_metadata":
        return json.dumps(
            {
                "name": "Checkout Design System",
                "lastModified": LAST_MODIFIED,
                "nodes": {k: v["name"] for k, v in COMPONENTS.items()},
            }
        )
    if name == "get_variable_defs":
        return json.dumps(TOKENS)
    if name == "get_design_context":
        node = COMPONENTS.get(str(args.get("nodeId")))
        return json.dumps(node) if node else "error: unknown node"
    return "error: tool not permitted"


def handle(msg: dict) -> dict | None:
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:  # notification, e.g. notifications/initialized
        return None
    if method == "initialize":
        result = {
            "protocolVersion": msg.get("params", {}).get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "fake-figma", "version": "0.1"},
        }
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = msg.get("params", {})
        text = call_tool(params.get("name", ""), params.get("arguments") or {})
        result = {"content": [{"type": "text", "text": text}], "isError": text.startswith("error")}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "no such method"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        reply = handle(json.loads(line))
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
