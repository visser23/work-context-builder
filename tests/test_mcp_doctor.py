"""``workctx doctor`` understands MCP sources and the sync cadence."""

from __future__ import annotations

import yaml

from tests.mcp_helpers import make_config, mcp_source
from workctx.doctor import run_doctor


def write(tmp_path, *, mcp=None, schedule=None) -> object:
    cfg = make_config(tmp_path)
    raw = {
        "version": 1,
        "project": {
            "id": "p",
            "name": "P",
            "output_root": str(cfg.output_root_path),
            "state_dir": str(cfg.state_dir),
        },
        "sources": {"mcp": [mcp or mcp_source()]},
    }
    if schedule:
        raw["schedule"] = schedule
    path = tmp_path / "workctx.yaml"
    path.write_text(yaml.safe_dump(raw))
    return path


def doctor(path, capsys):
    ok = run_doctor(path)
    return ok, capsys.readouterr().out


def test_healthy_mcp_source_passes_and_budget_is_shown(tmp_path, capsys):
    path = write(tmp_path, schedule={"syncs_per_day": 5})
    ok, out = doctor(path, capsys)
    assert ok
    assert "MCP: figma" in out and "Allowed tools: get_metadata, get_design_context" in out
    assert "5 sync(s) a day" in out and "No budget_per_day" in out


def test_write_looking_tool_fails_the_check(tmp_path, capsys):
    src = mcp_source()
    src["server"]["allowed_tools"] = ["get_metadata", "create_new_file"]
    ok, out = doctor(write(tmp_path, mcp=src), capsys)
    assert not ok and "create_new_file" in out and "read-only" in out


def test_missing_agent_command_fails_and_relative_one_warns(tmp_path, capsys):
    ok, out = doctor(
        write(tmp_path, mcp=mcp_source(agent={"command": ["no-such-agent-xyz"]})), capsys
    )
    assert not ok and "Agent command not found" in out
    ok, out = doctor(
        write(tmp_path, mcp=mcp_source(agent={"command": ["sh", "-c", "true"]})), capsys
    )
    assert ok and "minimal" in out


def test_budget_smaller_than_the_worst_case_is_flagged(tmp_path, capsys):
    src = mcp_source(refresh_hours=1)
    src["server"]["budget_per_day"] = 50
    ok, out = doctor(write(tmp_path, mcp=src), capsys)
    assert ok and "over the" in out


def test_pending_requests_are_surfaced(tmp_path, capsys):
    from workctx.config import load_config
    from workctx.mcp.workspace import McpWorkspace

    path = write(tmp_path)
    McpWorkspace(load_config(path), path).tick()
    _, out = doctor(path, capsys)
    assert "waiting for an agent" in out
