"""Config models for MCP sources and the sync schedule."""

from __future__ import annotations

from datetime import datetime

import pytest
from pydantic import ValidationError

from tests.mcp_helpers import make_config, mcp_source
from workctx.config import (
    McpSource,
    ScheduleConfig,
    looks_like_write_tool,
)


class TestMcpSourceConfig:
    def test_valid_source_loads_with_defaults(self, tmp_path):
        cfg = make_config(tmp_path)
        src = cfg.sources.mcp[0]
        assert src.name == "figma"
        assert src.refresh_hours == 24
        assert src.requests[0].max_tool_calls == 10
        assert src.agent is None
        assert "figma" in cfg.all_source_names()

    def test_workspace_defaults_under_output_root(self, tmp_path):
        cfg = make_config(tmp_path)
        assert cfg.mcp_workspace_path == tmp_path / "out" / "_mcp"

    def test_workspace_override(self, tmp_path):
        cfg = make_config(tmp_path, mcp_settings={"workspace": str(tmp_path / "ws")})
        assert cfg.mcp_workspace_path == tmp_path / "ws"

    @pytest.mark.parametrize("bad", ["has space", "../escape", "a/b", "", ".hidden", "x" * 80])
    def test_rejects_unsafe_source_names(self, bad):
        with pytest.raises(ValidationError):
            McpSource.model_validate(mcp_source(name=bad))

    @pytest.mark.parametrize("bad", ["has space", "../x", "a/b", ""])
    def test_rejects_unsafe_request_ids(self, bad):
        raw = mcp_source()
        raw["requests"][0]["id"] = bad
        with pytest.raises(ValidationError):
            McpSource.model_validate(raw)

    def test_rejects_duplicate_request_ids(self):
        raw = mcp_source()
        raw["requests"].append(dict(raw["requests"][0]))
        with pytest.raises(ValidationError, match="duplicate request"):
            McpSource.model_validate(raw)

    def test_requires_at_least_one_request(self):
        with pytest.raises(ValidationError):
            McpSource.model_validate(mcp_source(requests=[]))

    def test_rejects_empty_instructions(self):
        raw = mcp_source()
        raw["requests"][0]["instructions"] = "   "
        with pytest.raises(ValidationError):
            McpSource.model_validate(raw)

    def test_budget_smaller_than_request_cap_is_an_error(self):
        raw = mcp_source()
        raw["server"]["budget_per_month"] = 5
        with pytest.raises(ValidationError, match="could never run"):
            McpSource.model_validate(raw)

    def test_source_names_must_be_unique_across_types(self, tmp_path):
        with pytest.raises(ValidationError, match="Duplicate source name"):
            make_config(
                tmp_path,
                sources={"local_folders": [{"name": "figma", "paths": [str(tmp_path)]}]},
            )

    def test_invalid_tool_name_rejected(self):
        raw = mcp_source()
        raw["server"]["allowed_tools"] = ["get metadata; rm -rf"]
        with pytest.raises(ValidationError):
            McpSource.model_validate(raw)

    def test_per_request_refresh_overrides_source_default(self):
        raw = mcp_source(refresh_hours=24)
        raw["requests"][0]["refresh_hours"] = 168
        src = McpSource.model_validate(raw)
        assert src.refresh_for(src.requests[0]) == 168

    @pytest.mark.parametrize(
        ("tool", "expected"),
        [
            ("get_design_context", False),
            ("whoami", False),
            ("search_design_system", False),
            ("use_figma", True),
            ("create_new_file", True),
            ("add_code_connect_map", True),
            ("send_feedback", True),
            ("mcp__figma__generate_diagram", True),
            ("mcp__figma__get_metadata", False),
        ],
    )
    def test_write_tool_heuristic(self, tool, expected):
        assert looks_like_write_tool(tool) is expected


class TestSchedule:
    def test_default_is_daily(self):
        sched = ScheduleConfig()
        assert sched.syncs_per_day == 1
        assert sched.interval_hours == 24

    def test_syncs_per_day_sets_interval(self):
        assert ScheduleConfig(syncs_per_day=5).interval_hours == pytest.approx(4.8)
        assert ScheduleConfig(syncs_per_day=4).interval_hours == 6

    def test_active_window_spreads_syncs_across_the_window(self):
        sched = ScheduleConfig(syncs_per_day=5, active_hours="07:00-20:00")
        assert sched.interval_hours == pytest.approx(13 / 5)

    def test_window_wrapping_midnight(self):
        sched = ScheduleConfig(syncs_per_day=4, active_hours="22:00-06:00")
        assert sched.interval_hours == pytest.approx(2.0)
        assert sched.in_active_hours(datetime(2026, 1, 1, 23, 0))
        assert sched.in_active_hours(datetime(2026, 1, 2, 5, 59))
        assert not sched.in_active_hours(datetime(2026, 1, 2, 6, 0))
        assert not sched.in_active_hours(datetime(2026, 1, 2, 12, 0))

    def test_in_active_hours_boundaries(self):
        sched = ScheduleConfig(active_hours="07:00-20:00")
        assert not sched.in_active_hours(datetime(2026, 1, 1, 6, 59))
        assert sched.in_active_hours(datetime(2026, 1, 1, 7, 0))
        assert sched.in_active_hours(datetime(2026, 1, 1, 19, 59))
        assert not sched.in_active_hours(datetime(2026, 1, 1, 20, 0))

    def test_no_window_is_always_active(self):
        assert ScheduleConfig().in_active_hours(datetime(2026, 1, 1, 3, 0))

    def test_active_hours_normalised(self):
        assert ScheduleConfig(active_hours="7:00 - 20:30").active_hours == "07:00-20:30"

    @pytest.mark.parametrize(
        "bad", ["7-20", "25:00-26:00", "07:00-07:00", "nonsense", "07:61-08:00"]
    )
    def test_bad_active_hours_rejected(self, bad):
        with pytest.raises(ValidationError):
            ScheduleConfig(active_hours=bad)

    @pytest.mark.parametrize("bad", [0, -1, 49])
    def test_syncs_per_day_bounds(self, bad):
        with pytest.raises(ValidationError):
            ScheduleConfig(syncs_per_day=bad)
