"""MCP bridge: let an agent mirror content from MCP servers through plain request files.

See ``MCP.md`` for the design and the README ("MCP sources") for usage.
"""

from workctx.mcp.protocol import (
    RequestRecord,
    RequestStatus,
    Result,
    ResultStatus,
)
from workctx.mcp.workspace import McpWorkspace, TickReport

__all__ = [
    "McpWorkspace",
    "RequestRecord",
    "RequestStatus",
    "Result",
    "ResultStatus",
    "TickReport",
]
