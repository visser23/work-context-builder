"""Shared builders for the MCP bridge tests."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from workctx.config import ProjectConfig
from workctx.mcp.protocol import Result, ResultStatus, utcnow
from workctx.mcp.workspace import McpWorkspace

DOC = """\
---
title: "{title}"
source_url: "https://example.test/{slug}"
retrieved_at: "2026-01-31T09:30:00Z"
mcp_tool: "get_design_context"
---

# {title}

{body}
"""


def doc(title: str = "Buttons", body: str = "Primary and secondary.", slug: str = "buttons") -> str:
    return DOC.format(title=title, body=body, slug=slug)


def mcp_source(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "name": "figma",
        "description": "Design source of truth",
        "server": {
            "name": "figma",
            "url": "https://mcp.figma.com/mcp",
            "allowed_tools": ["get_metadata", "get_design_context"],
        },
        "refresh_hours": 24,
        "retry_hours": 6,
        "requests": [
            {
                "id": "design-system",
                "title": "Design system",
                "instructions": "Read the tokens and components.",
                "targets": ["https://figma.test/design/abc"],
                "max_tool_calls": 10,
                "max_documents": 20,
            }
        ],
    }
    base.update(copy.deepcopy(overrides))
    return base


def make_config(
    tmp_path: Path,
    *,
    mcp: list[dict[str, Any]] | None = None,
    schedule: dict[str, Any] | None = None,
    sources: dict[str, Any] | None = None,
    mcp_settings: dict[str, Any] | None = None,
) -> ProjectConfig:
    raw: dict[str, Any] = {
        "version": 1,
        "project": {
            "id": "p",
            "name": "P",
            "output_root": str(tmp_path / "out"),
            "state_dir": str(tmp_path / "state"),
        },
        "sources": {"mcp": mcp if mcp is not None else [mcp_source()], **(sources or {})},
    }
    if schedule:
        raw["schedule"] = schedule
    if mcp_settings:
        raw["mcp"] = mcp_settings
    cfg = ProjectConfig.model_validate(raw)
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    return cfg


def answer(
    ws: McpWorkspace,
    source: str,
    request_id: str,
    docs: dict[str, str] | None = None,
    *,
    status: ResultStatus = ResultStatus.COMPLETE,
    tool_calls: int | None = 3,
    nonce: str | None = None,
    error: str | None = None,
) -> Path:
    """Play the agent: write documents and the completion marker for the current request."""
    src = ws.source(source)
    rec = ws.load_record(src, request_id)
    assert rec is not None
    resp = ws.response_dir(src, request_id)
    for rel, text in (docs or {}).items():
        target = resp / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    result = Result(
        request_id=request_id,
        nonce=nonce or rec.nonce,
        status=status,
        completed_at=utcnow(),
        tool_calls=tool_calls,
        error=error,
    )
    marker = resp / "_result.json"
    marker.write_text(result.to_json(), encoding="utf-8")
    return marker
