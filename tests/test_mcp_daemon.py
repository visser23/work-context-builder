"""Daemon scheduling (syncs per day, active hours) and the MCP service loop."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from tests.mcp_helpers import answer, doc, make_config, mcp_source
from workctx.daemon import Daemon
from workctx.mcp.protocol import ResultStatus
from workctx.mcp.workspace import McpWorkspace
from workctx.models import SourceType, SyncCheckpoint
from workctx.state import StateDB


def make_daemon(tmp_path, **kwargs) -> Daemon:
    cfg = make_config(tmp_path, **kwargs)
    return Daemon(cfg, str(tmp_path / "workctx.yaml"))


def checkpoint(daemon: Daemon, hours_ago: float | None, name: str = "figma") -> None:
    db = StateDB(daemon.config.state_dir / "state.sqlite")
    last = None if hours_ago is None else datetime.now(UTC) - timedelta(hours=hours_ago)
    db.save_checkpoint(
        SyncCheckpoint(source_name=name, source_type=SourceType.MCP, last_success=last)
    )
    db.close()


def around_now(hours_each_side: float = 1.0, shift_hours: float = 0.0) -> str:
    now = datetime.now() + timedelta(hours=shift_hours)
    a = now - timedelta(hours=hours_each_side)
    b = now + timedelta(hours=hours_each_side)
    return f"{a:%H:%M}-{b:%H:%M}"


@pytest.fixture
def notified():
    with patch.object(Daemon, "_notify") as m:
        yield m


class TestScheduleCheck:
    def test_syncs_when_the_interval_has_elapsed(self, tmp_path):
        d = make_daemon(tmp_path, schedule={"syncs_per_day": 4})  # every 6 h
        checkpoint(d, 7)
        with patch.object(d, "trigger_sync") as trig:
            d._check_and_sync()
        trig.assert_called_once()

    def test_waits_until_the_shorter_interval_elapses(self, tmp_path):
        d = make_daemon(tmp_path, schedule={"syncs_per_day": 4})
        checkpoint(d, 5)
        with patch.object(d, "trigger_sync") as trig:
            d._check_and_sync()
        trig.assert_not_called()

    def test_default_is_still_once_a_day(self, tmp_path):
        d = make_daemon(tmp_path)
        checkpoint(d, 20)
        with patch.object(d, "trigger_sync") as trig:
            d._check_and_sync()
        trig.assert_not_called()
        checkpoint(d, 25)
        with patch.object(d, "trigger_sync") as trig:
            d._check_and_sync()
        trig.assert_called_once()

    def test_five_a_day_means_every_four_point_eight_hours(self, tmp_path):
        d = make_daemon(tmp_path, schedule={"syncs_per_day": 5})
        checkpoint(d, 4.5)
        with patch.object(d, "trigger_sync") as trig:
            d._check_and_sync()
        trig.assert_not_called()
        checkpoint(d, 5)
        with patch.object(d, "trigger_sync") as trig:
            d._check_and_sync()
        trig.assert_called_once()

    def test_routine_sync_waits_for_the_active_window(self, tmp_path):
        outside = around_now(0.5, shift_hours=6)
        d = make_daemon(tmp_path, schedule={"syncs_per_day": 4, "active_hours": outside})
        checkpoint(d, 30)
        with patch.object(d, "trigger_sync") as trig:
            d._check_and_sync()
        trig.assert_not_called()

    def test_routine_sync_runs_inside_the_active_window(self, tmp_path):
        d = make_daemon(tmp_path, schedule={"syncs_per_day": 4, "active_hours": around_now()})
        checkpoint(d, 30)
        with patch.object(d, "trigger_sync") as trig:
            d._check_and_sync()
        trig.assert_called_once()

    def test_first_ever_sync_does_not_wait_for_the_window(self, tmp_path):
        outside = around_now(0.5, shift_hours=6)
        d = make_daemon(tmp_path, schedule={"syncs_per_day": 4, "active_hours": outside})
        checkpoint(d, None)
        with patch.object(d, "trigger_sync") as trig:
            d._check_and_sync()
        trig.assert_called_once()

    def test_attempts_are_rate_limited(self, tmp_path):
        d = make_daemon(tmp_path, schedule={"syncs_per_day": 4})
        checkpoint(d, 30)
        d._last_sync_attempt = datetime.now(UTC) - timedelta(minutes=5)
        with patch.object(d, "trigger_sync") as trig:
            d._check_and_sync()
        trig.assert_not_called()

    def test_stalest_source_decides(self, tmp_path):
        d = make_daemon(
            tmp_path,
            mcp=[mcp_source(), mcp_source(name="other")],
            schedule={"syncs_per_day": 4},
        )
        checkpoint(d, 1, "figma")
        checkpoint(d, 8, "other")
        with patch.object(d, "trigger_sync") as trig:
            d._check_and_sync()
        trig.assert_called_once()


class TestMcpService:
    def test_new_request_is_raised_and_announced_once(self, tmp_path, notified):
        d = make_daemon(tmp_path)
        d._service_mcp()
        d._service_mcp()
        msgs = [c.args[0] for c in notified.call_args_list]
        waiting = [m for m in msgs if "MCP requests waiting" in m]
        assert len(waiting) == 1
        assert "figma/design-system" in waiting[0] and "AGENT_GUIDE.md" in waiting[0]

    def test_failed_request_is_reported_with_the_reason(self, tmp_path, notified):
        d = make_daemon(tmp_path)
        d._service_mcp()
        ws = McpWorkspace(d.config)
        answer(ws, "figma", "design-system", status=ResultStatus.FAILED, error="signed out")
        d._service_mcp()
        text = "\n".join(c.args[0] for c in notified.call_args_list)
        assert "MCP request failed: figma/design-system" in text and "signed out" in text

    def test_failure_settled_by_the_agents_cli_is_still_announced_once(self, tmp_path, notified):
        d = make_daemon(tmp_path)
        d._service_mcp()
        ws = McpWorkspace(d.config)
        answer(ws, "figma", "design-system", status=ResultStatus.FAILED, error="no access")
        ws.settle()  # `workctx mcp complete --failed` settles before the daemon looks
        d._service_mcp()
        d._service_mcp()
        failures = [c.args[0] for c in notified.call_args_list if "request failed" in c.args[0]]
        assert len(failures) == 1 and "no access" in failures[0]

    def test_failures_from_before_the_daemon_started_are_not_replayed(self, tmp_path, notified):
        first = make_daemon(tmp_path)
        first._service_mcp()
        ws = McpWorkspace(first.config)
        answer(ws, "figma", "design-system", status=ResultStatus.FAILED, error="old news")
        ws.settle()
        restarted = make_daemon(tmp_path)
        notified.reset_mock()
        restarted._service_mcp()
        assert not any("request failed" in c.args[0] for c in notified.call_args_list)

    def test_fresh_answer_triggers_an_ingest_of_only_that_source(self, tmp_path, notified):
        d = make_daemon(tmp_path)
        d._service_mcp()
        ws = McpWorkspace(d.config)
        answer(ws, "figma", "design-system", {"buttons.md": doc()})
        with patch.object(d, "trigger_sync", return_value="ok") as trig:
            d._service_mcp()
            d._service_mcp()  # the same answer is never ingested twice
        trig.assert_called_once()
        assert trig.call_args.kwargs["only_sources"] == frozenset({"figma"})
        assert trig.call_args.kwargs["source"] == "mcp-answer"

    def test_answer_older_than_the_last_sync_is_not_reingested(self, tmp_path, notified):
        d = make_daemon(tmp_path)
        d._service_mcp()
        answer(McpWorkspace(d.config), "figma", "design-system", {"b.md": doc()})
        with patch.object(d, "trigger_sync", return_value="ok"):
            d._service_mcp()  # settles and ingests once
        checkpoint(d, 0)  # a sync completed after the answer
        d._mcp_ingest_tried.clear()
        with patch.object(d, "trigger_sync") as trig:
            d._service_mcp()
        trig.assert_not_called()

    def test_unchanged_answers_do_not_trigger_an_ingest(self, tmp_path, notified):
        d = make_daemon(tmp_path)
        d._service_mcp()
        answer(McpWorkspace(d.config), "figma", "design-system", status=ResultStatus.UNCHANGED)
        with patch.object(d, "trigger_sync") as trig:
            d._service_mcp()
        trig.assert_not_called()

    def test_no_ingest_while_a_sync_is_running(self, tmp_path, notified):
        d = make_daemon(tmp_path)
        d._service_mcp()
        answer(McpWorkspace(d.config), "figma", "design-system", {"b.md": doc()})
        d._syncing = True
        with patch.object(d, "trigger_sync") as trig:
            d._service_mcp()
        trig.assert_not_called()

    def test_check_mcp_swallows_errors(self, tmp_path, caplog):
        d = make_daemon(tmp_path)
        with patch.object(d, "_service_mcp", side_effect=RuntimeError("boom")):
            d._check_mcp()  # must not raise

    def test_check_mcp_is_a_noop_without_sources(self, tmp_path):
        d = make_daemon(tmp_path, mcp=[])
        with patch.object(d, "_service_mcp") as svc:
            d._check_mcp()
        svc.assert_not_called()

    def test_status_text_for_telegram(self, tmp_path, notified):
        d = make_daemon(tmp_path)
        assert "figma/design-system: never-requested" in d.get_mcp_status()
        d._service_mcp()
        assert "figma/design-system: pending" in d.get_mcp_status()
        assert make_daemon(tmp_path / "x", mcp=[]).get_mcp_status() == "No MCP sources configured."


class TestAgentLaunch:
    def agent_daemon(self, tmp_path, **agent):
        cfg = {"command": ["/bin/true"], **agent}
        return make_daemon(tmp_path, mcp=[mcp_source(agent=cfg)])

    def test_agent_is_launched_for_pending_requests_and_not_announced(self, tmp_path, notified):
        d = self.agent_daemon(tmp_path)
        with patch.object(d, "_run_mcp_agent") as run:
            d._service_mcp()
            thread = d._mcp_agent_threads["figma"]
            thread.join(2)
        run.assert_called_once()
        assert not any("MCP requests waiting" in c.args[0] for c in notified.call_args_list)

    def test_agent_launch_respects_min_interval(self, tmp_path, notified):
        d = self.agent_daemon(tmp_path, min_interval_minutes=60)
        with patch.object(d, "_run_mcp_agent") as run:
            d._service_mcp()
            d._mcp_agent_threads["figma"].join(2)
            d._service_mcp()
        assert run.call_count == 1

    def test_agent_failure_and_unanswered_are_reported(self, tmp_path, notified):
        d = self.agent_daemon(tmp_path)
        ws = McpWorkspace(d.config)
        ws.tick()
        src = ws.source("figma")
        recs = [rec for _s, _r, rec in ws.pending()]
        from workctx.mcp.runner import RunOutcome

        bad = RunOutcome("figma", datetime.now(UTC), False, 2, "agent exited with status 2")
        with patch("workctx.mcp.runner.run_agent", return_value=bad):
            d._run_mcp_agent(ws, src, recs)
        assert "MCP agent failed for figma" in notified.call_args_list[-1].args[0]

        ok = RunOutcome("figma", datetime.now(UTC), True, 0, "agent finished")
        with patch("workctx.mcp.runner.run_agent", return_value=ok):
            d._run_mcp_agent(ws, src, recs)
        assert "left request(s) unanswered" in notified.call_args_list[-1].args[0]
