"""The ``workctx mcp`` command line, as an agent would drive it."""

from __future__ import annotations

import json

import pytest
import yaml
from click.testing import CliRunner

from tests.mcp_helpers import doc, make_config, mcp_source
from workctx.cli import main
from workctx.mcp.protocol import RequestStatus
from workctx.mcp.workspace import McpWorkspace


@pytest.fixture
def project(tmp_path):
    """A config file on disk (the CLI loads from a path) with one MCP source."""
    cfg = make_config(tmp_path)
    raw = {
        "version": 1,
        "project": {
            "id": "p",
            "name": "P",
            "output_root": str(cfg.output_root_path),
            "state_dir": str(cfg.state_dir),
        },
        "sources": {"mcp": [mcp_source()]},
    }
    path = tmp_path / "workctx.yaml"
    path.write_text(yaml.safe_dump(raw))
    return path


def run(project, *args, expect=0):
    result = CliRunner().invoke(main, ["mcp", *args, "--config", str(project)])
    assert result.exit_code == expect, result.output
    return result.output


def ws_of(project) -> McpWorkspace:
    from workctx.config import load_config

    return McpWorkspace(load_config(project), project)


def write_doc(project, name="a.md", text=None):
    ws = ws_of(project)
    target = ws.response_dir("figma", "design-system") / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text if text is not None else doc())


class TestAgentFlow:
    def test_full_happy_path(self, project):
        assert "Nothing is waiting" in run(project, "requests")
        assert "Raised" in run(project, "request")

        out = run(project, "requests")
        assert "figma / design-system" in out and "write docs to" in out
        assert "mcp complete figma design-system" in out

        payload = json.loads(run(project, "requests", "--json"))
        assert payload[0]["request_id"] == "design-system"
        assert payload[0]["allowed_tools"] == ["get_metadata", "get_design_context"]
        assert payload[0]["max_tool_calls"] == 10

        write_doc(project)
        out = run(project, "complete", "figma", "design-system", "--tool-calls", "4")
        assert "Delivered" in out and "1 document" in out

        rec = ws_of(project).load_record("figma", "design-system")
        assert rec.status is RequestStatus.FULFILLED and rec.tool_calls == 4
        assert "Nothing is waiting" in run(project, "requests")

    def test_request_file_can_be_shown(self, project):
        run(project, "request")
        out = run(project, "show", "figma", "design-system")
        assert "MCP request" in out and "nonce" in out

    def test_complete_refuses_when_there_are_no_documents(self, project):
        run(project, "request")
        out = run(project, "complete", "figma", "design-system", expect=1)
        assert "no documents found" in out
        assert ws_of(project).load_record("figma", "design-system").status is RequestStatus.PENDING

    def test_complete_refuses_invalid_documents_and_records_nothing(self, project):
        run(project, "request")
        write_doc(project, "bad.md", "---\ntitle: [oops\n---\nbody")
        out = run(project, "complete", "figma", "design-system", "--tool-calls", "1", expect=1)
        assert "not valid YAML" in out
        assert not ws_of(project).result_file("figma", "design-system").exists()

    def test_complete_warns_about_missing_provenance_but_succeeds(self, project):
        run(project, "request")
        write_doc(project, "bare.md", "# Bare\n\ncontent")
        out = run(project, "complete", "figma", "design-system", "--tool-calls", "2")
        assert "source_url" in out and "Delivered" in out

    def test_unreported_tool_calls_warn_about_the_charge(self, project):
        run(project, "request")
        write_doc(project)
        assert "charged at the cap" in run(project, "complete", "figma", "design-system")

    def test_unchanged_and_failed_outcomes(self, project):
        run(project, "request")
        out = run(project, "complete", "figma", "design-system", "--unchanged", "--tool-calls", "1")
        assert "unchanged" in out.lower()
        assert ws_of(project).load_record("figma", "design-system").result_status == "unchanged"

        run(project, "request", "figma", "design-system")
        out = run(project, "complete", "figma", "design-system", "--failed", "signed out")
        rec = ws_of(project).load_record("figma", "design-system")
        assert rec.status is RequestStatus.FAILED and rec.error == "signed out"

    def test_cannot_complete_a_request_that_is_not_pending(self, project):
        out = run(project, "complete", "figma", "design-system", "--unchanged", expect=1)
        assert "not pending" in out

    def test_unknown_names_give_helpful_errors(self, project):
        out = run(project, "complete", "nope", "x", expect=1)
        assert "No MCP source named 'nope'" in out and "figma" in out
        out = run(project, "complete", "figma", "nope", expect=1)
        assert "no request 'nope'" in out and "design-system" in out

    def test_unchanged_and_failed_together_is_rejected(self, project):
        run(project, "request")
        out = run(
            project, "complete", "figma", "design-system", "--unchanged", "--failed", "x", expect=1
        )
        assert "not both" in out


class TestOtherCommands:
    def test_validate_reports_errors_and_warnings(self, project):
        run(project, "request")
        write_doc(project, "ok.md")
        write_doc(project, "bare.md", "# Bare\n\ntext")
        (ws_of(project).response_dir("figma", "design-system") / "pic.png").write_bytes(b"x")
        out = run(project, "validate", "figma")
        assert "2 document(s)" in out and "pic.png" in out and "source_url" in out
        write_doc(project, "empty.md", "---\ntitle: t\n---\n")
        out = run(project, "validate", "figma", "design-system", expect=1)
        assert "document body is empty" in out

    def test_status_table_and_json(self, project):
        out = run(project, "status")
        assert "figma/design-system" in out and "never-requested" in out
        run(project, "request")
        data = json.loads(run(project, "status", "--json"))
        assert data[0]["state"] == "pending"

    def test_tick_raises_and_reports(self, project):
        assert "raised" in run(project, "tick")
        assert "Nothing to do" in run(project, "tick")

    def test_guide_and_example(self, project):
        assert "Hard rules" in run(project, "guide")
        result = CliRunner().invoke(main, ["mcp", "example"])
        assert result.exit_code == 0
        snippet = yaml.safe_load(result.output)
        from workctx.config import McpSource

        McpSource.model_validate(snippet["sources"]["mcp"][0])  # the example is valid config

    def test_request_command_validates_names(self, project):
        out = run(project, "request", "figma", "nope", expect=1)
        assert "no request 'nope'" in out
        out = (
            CliRunner()
            .invoke(main, ["mcp", "request", "--config", str(project), "--reissue"])
            .output
        )
        assert "Raised" in out

    def test_mcp_group_is_registered_on_the_main_cli(self):
        result = CliRunner().invoke(main, ["--help"])
        assert "mcp" in result.output


def test_sources_listing_includes_mcp(project):
    out = CliRunner().invoke(main, ["sources", "--config", str(project)]).output
    assert "mcp" in out and "figma" in out and "1 request(s)" in out
