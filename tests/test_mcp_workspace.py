"""Request lifecycle, cadence, budgets and generated guidance of the MCP workspace."""

from __future__ import annotations

from datetime import timedelta

from tests.mcp_helpers import answer, doc, make_config, mcp_source
from workctx.mcp.protocol import RequestStatus, ResultStatus, utcnow
from workctx.mcp.workspace import McpWorkspace, cli_invocation, request_config_hash


def ws_for(tmp_path, **kw) -> McpWorkspace:
    return McpWorkspace(make_config(tmp_path, **kw))


class TestRaising:
    def test_first_tick_raises_every_request(self, tmp_path):
        ws = ws_for(tmp_path)
        report = ws.tick()
        assert [r.request_id for r in report.raised] == ["design-system"]
        rec = ws.load_record("figma", "design-system")
        assert rec.status is RequestStatus.PENDING and rec.reason == "initial"
        assert ws.response_dir("figma", "design-system").is_dir()

    def test_request_file_tells_the_agent_what_to_do(self, tmp_path):
        ws = ws_for(tmp_path)
        ws.tick()
        text = ws.request_file("figma", "design-system").read_text()
        rec = ws.load_record("figma", "design-system")
        assert f"nonce `{rec.nonce}`" in text
        assert "Read the tokens and components." in text
        assert "https://figma.test/design/abc" in text
        assert "`get_metadata`" in text and "`get_design_context`" in text
        assert "10 tool calls" in text
        assert "complete figma design-system" in text
        assert str(ws.response_dir("figma", "design-system")) in text
        assert "Never call a tool that creates, changes, sends or deletes" in text

    def test_pending_request_is_not_raised_twice(self, tmp_path):
        ws = ws_for(tmp_path)
        first = ws.tick().raised[0]
        second = ws.tick()
        assert second.raised == []
        assert ws.load_record("figma", "design-system").nonce == first.nonce

    def test_disabled_requests_are_never_raised(self, tmp_path):
        raw = mcp_source()
        raw["requests"][0]["enabled"] = False
        ws = ws_for(tmp_path, mcp=[raw])
        report = ws.tick()
        assert report.raised == [] and report.skipped[0].reason == "disabled"

    def test_editing_instructions_while_pending_refreshes_text_in_place(self, tmp_path):
        ws = ws_for(tmp_path)
        nonce = ws.tick().raised[0].nonce
        raw = mcp_source()
        raw["requests"][0]["instructions"] = "A completely different ask."
        ws2 = ws_for(tmp_path, mcp=[raw])
        ws2.tick()
        rec = ws2.load_record("figma", "design-system")
        assert rec.nonce == nonce  # an in-flight answer stays valid
        assert (
            "A completely different ask." in ws2.request_file("figma", "design-system").read_text()
        )


class TestSettling:
    def test_matching_result_fulfils_the_request(self, tmp_path):
        ws = ws_for(tmp_path)
        ws.tick()
        answer(ws, "figma", "design-system", {"a.md": doc()}, tool_calls=4)
        report = ws.tick()
        rec = ws.load_record("figma", "design-system")
        assert [s.request_id for s in report.settled] == ["design-system"]
        assert rec.status is RequestStatus.FULFILLED
        assert rec.result_status == "complete" and rec.tool_calls == 4 and rec.documents == 1
        assert report.raised == []  # fresh answer: not due again

    def test_result_with_the_wrong_nonce_is_ignored(self, tmp_path):
        ws = ws_for(tmp_path)
        ws.tick()
        answer(ws, "figma", "design-system", {"a.md": doc()}, nonce="stale-nonce")
        assert ws.settle() == []
        assert ws.load_record("figma", "design-system").status is RequestStatus.PENDING

    def test_half_written_marker_is_ignored(self, tmp_path):
        ws = ws_for(tmp_path)
        ws.tick()
        marker = ws.result_file("figma", "design-system")
        marker.write_text('{"nonce": "abc", "sta')
        assert ws.settle() == []

    def test_failed_result_is_recorded_with_its_reason(self, tmp_path):
        ws = ws_for(tmp_path)
        ws.tick()
        answer(ws, "figma", "design-system", status=ResultStatus.FAILED, error="signed out")
        report = ws.tick()
        rec = ws.load_record("figma", "design-system")
        assert rec.status is RequestStatus.FAILED and rec.error == "signed out"
        assert [f.request_id for f in report.failures] == ["design-system"]

    def test_settling_twice_is_idempotent_and_charges_once(self, tmp_path):
        ws = ws_for(tmp_path)
        ws.tick()
        answer(ws, "figma", "design-system", {"a.md": doc()}, tool_calls=4)
        assert len(ws.settle()) == 1
        assert ws.settle() == []
        lines = ws.usage_file("figma").read_text().strip().splitlines()
        assert len(lines) == 1

    def test_new_request_clears_the_stale_marker(self, tmp_path):
        ws = ws_for(tmp_path)
        ws.tick()
        answer(ws, "figma", "design-system", {"a.md": doc()})
        ws.settle()
        later = utcnow() + timedelta(hours=25)
        raised, _ = ws.raise_due(later)
        assert len(raised) == 1
        assert not ws.result_file("figma", "design-system").exists()
        assert (ws.response_dir("figma", "design-system") / "a.md").exists()  # docs are kept


class TestCadence:
    def fulfilled(self, tmp_path, **kw):
        ws = ws_for(tmp_path, **kw)
        ws.tick()
        answer(ws, "figma", "design-system", {"a.md": doc()})
        ws.settle()
        return ws

    def test_not_due_before_refresh_hours(self, tmp_path):
        ws = self.fulfilled(tmp_path)
        assert ws.raise_due(utcnow() + timedelta(hours=23))[0] == []

    def test_due_after_refresh_hours(self, tmp_path):
        ws = self.fulfilled(tmp_path)
        raised, _ = ws.raise_due(utcnow() + timedelta(hours=24, minutes=1))
        assert raised[0].reason == "scheduled"
        assert raised[0].last_fulfilled_at is not None

    def test_per_request_refresh_overrides_source(self, tmp_path):
        raw = mcp_source()
        raw["requests"][0]["refresh_hours"] = 168
        ws = self.fulfilled(tmp_path, mcp=[raw])
        assert ws.raise_due(utcnow() + timedelta(hours=100))[0] == []
        assert ws.raise_due(utcnow() + timedelta(hours=169))[0] != []

    def test_failed_requests_retry_after_retry_hours(self, tmp_path):
        ws = ws_for(tmp_path)
        ws.tick()
        answer(ws, "figma", "design-system", status=ResultStatus.FAILED, error="boom")
        ws.settle()
        assert ws.raise_due(utcnow() + timedelta(hours=5))[0] == []
        raised, _ = ws.raise_due(utcnow() + timedelta(hours=6, minutes=1))
        assert raised[0].reason == "retry"

    def test_changing_the_request_makes_it_due_immediately(self, tmp_path):
        self.fulfilled(tmp_path)
        raw = mcp_source()
        raw["requests"][0]["targets"] = ["https://figma.test/design/new-file"]
        ws2 = ws_for(tmp_path, mcp=[raw])
        raised, _ = ws2.raise_due()
        assert raised[0].reason == "config-changed"

    def test_config_hash_ignores_cadence_but_not_instructions(self, tmp_path):
        base = ws_for(tmp_path).config.sources.mcp[0]
        other = mcp_source(refresh_hours=1)
        faster = ws_for(tmp_path, mcp=[other]).config.sources.mcp[0]
        assert request_config_hash(base, base.requests[0]) == request_config_hash(
            faster, faster.requests[0]
        )
        raw = mcp_source()
        raw["requests"][0]["instructions"] = "changed"
        changed = ws_for(tmp_path, mcp=[raw]).config.sources.mcp[0]
        assert request_config_hash(base, base.requests[0]) != request_config_hash(
            changed, changed.requests[0]
        )

    def test_force_raises_a_fulfilled_request_but_not_a_pending_one(self, tmp_path):
        ws = self.fulfilled(tmp_path)
        raised, _ = ws.raise_due(force=True)
        assert raised[0].reason == "manual"
        again, skipped = ws.raise_due(force=True)
        assert again == [] and skipped[0].reason == "already pending"

    def test_reissue_replaces_a_pending_request_with_a_new_nonce(self, tmp_path):
        ws = ws_for(tmp_path)
        old = ws.tick().raised[0].nonce
        raised, _ = ws.raise_due(force=True, reissue=True)
        assert raised[0].nonce != old


class TestBudget:
    def test_unreported_calls_are_charged_at_the_cap(self, tmp_path):
        raw = mcp_source()
        raw["server"]["budget_per_day"] = 15
        ws = ws_for(tmp_path, mcp=[raw])
        ws.tick()
        answer(ws, "figma", "design-system", {"a.md": doc()}, tool_calls=None)
        ws.settle()
        assert ws.calls_used("figma", utcnow(), timedelta(hours=24)) == 10

    def test_budget_holds_back_a_due_request(self, tmp_path):
        raw = mcp_source(refresh_hours=1)
        raw["server"]["budget_per_day"] = 15
        ws = ws_for(tmp_path, mcp=[raw])
        ws.tick()
        answer(ws, "figma", "design-system", {"a.md": doc()}, tool_calls=8)
        ws.settle()
        raised, skipped = ws.raise_due(utcnow() + timedelta(hours=2))
        assert raised == []
        assert "daily" in skipped[0].reason and "8/15" in skipped[0].reason

    def test_budget_frees_up_after_the_window(self, tmp_path):
        raw = mcp_source(refresh_hours=1)
        raw["server"]["budget_per_day"] = 15
        ws = ws_for(tmp_path, mcp=[raw])
        ws.tick()
        answer(ws, "figma", "design-system", {"a.md": doc()}, tool_calls=8)
        ws.settle()
        raised, _ = ws.raise_due(utcnow() + timedelta(hours=25))
        assert len(raised) == 1

    def test_monthly_budget(self, tmp_path):
        raw = mcp_source(refresh_hours=1)
        raw["server"]["budget_per_month"] = 12
        ws = ws_for(tmp_path, mcp=[raw])
        ws.tick()
        answer(ws, "figma", "design-system", {"a.md": doc()}, tool_calls=5)
        ws.settle()
        raised, skipped = ws.raise_due(utcnow() + timedelta(days=3))
        assert raised == [] and "monthly" in skipped[0].reason


class TestStatusAndOverview:
    def test_status_rows_follow_the_lifecycle(self, tmp_path):
        ws = ws_for(tmp_path)
        assert ws.status_rows()[0].state == "never-requested"
        ws.tick()
        assert ws.status_rows()[0].state == "pending"
        answer(ws, "figma", "design-system", {"a.md": doc()})
        ws.settle()
        row = ws.status_rows()[0]
        assert row.state == "fulfilled" and row.documents == 1 and row.due_at is not None

    def test_guide_and_pending_files_are_written(self, tmp_path):
        ws = ws_for(tmp_path)
        ws.tick()
        guide = ws.guide_file.read_text()
        assert "Hard rules" in guide and "Read-only" in guide
        assert "modelcontextprotocol.io/specification/latest/server/resources" in guide
        assert "figma" in guide and "get_metadata" in guide
        pending = ws.pending_file.read_text()
        assert "figma / design-system" in pending
        answer(ws, "figma", "design-system", {"a.md": doc()})
        ws.tick()
        assert "Nothing is pending" in ws.pending_file.read_text()

    def test_unchanged_overviews_are_not_rewritten(self, tmp_path):
        ws = ws_for(tmp_path)
        ws.tick()
        before = ws.guide_file.stat().st_mtime_ns
        ws.tick()
        assert ws.guide_file.stat().st_mtime_ns == before

    def test_no_mcp_sources_means_no_files(self, tmp_path):
        ws = ws_for(tmp_path, mcp=[])
        ws.tick()
        assert not ws.root.exists()

    def test_cli_command_includes_the_config_path(self, tmp_path):
        cfg_path = tmp_path / "workctx.yaml"
        cfg_path.write_text("x")
        ws = McpWorkspace(make_config(tmp_path), cfg_path)
        cmd = ws.cli("complete figma ds")
        assert "mcp complete figma ds" in cmd and "--config" in cmd and "workctx.yaml" in cmd


class TestCliOutsideAProject:
    def test_uses_the_installed_script_when_uv_has_no_project(self, tmp_path, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda name: "uv" if name == "uv" else None)
        monkeypatch.setattr("workctx.mcp.workspace._installed_workctx", lambda: "/venv/workctx")
        config = make_config(tmp_path)
        assert cli_invocation(config, tmp_path / "workctx.yaml") == ["/venv/workctx"]

    def test_keeps_uv_run_inside_a_project(self, tmp_path, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda name: "uv" if name == "uv" else None)
        monkeypatch.setattr("workctx.mcp.workspace._installed_workctx", lambda: "/venv/workctx")
        (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
        config = make_config(tmp_path)
        assert cli_invocation(config, tmp_path / "workctx.yaml")[:2] == ["uv", "run"]
