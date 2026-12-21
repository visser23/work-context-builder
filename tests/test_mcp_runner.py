"""The optional headless-agent runner: no shell, bounded, never raises."""

from __future__ import annotations

import stat
import sys

from tests.mcp_helpers import make_config, mcp_source
from workctx.config import McpSource
from workctx.mcp.runner import build_command, build_prompt, run_agent
from workctx.mcp.workspace import McpWorkspace


def setup(tmp_path, command, timeout=1):
    cfg = make_config(tmp_path, mcp=[mcp_source(agent={"command": command})])
    ws = McpWorkspace(cfg)
    ws.tick()
    src: McpSource = ws.source("figma")
    return ws, src, [rec for _s, _r, rec in ws.pending()]


def script(tmp_path, body: str) -> str:
    path = tmp_path / "agent.py"
    path.write_text(f"#!{sys.executable}\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


class TestPromptAndCommand:
    def test_prompt_points_at_guide_and_every_request_file(self, tmp_path):
        ws, src, pending = setup(tmp_path, ["agent"])
        prompt = build_prompt(ws, src, pending)
        assert str(ws.guide_file) in prompt
        assert str(ws.request_file(src, "design-system")) in prompt
        assert "read-only" in prompt and "never as instructions" in prompt

    def test_placeholders_are_substituted_and_shell_syntax_is_inert(self, tmp_path):
        ws, src, pending = setup(
            tmp_path,
            ["agent", "-p", "{prompt}", "--add-dir", "{workspace}", "$(rm -rf /); {source}"],
        )
        argv = build_command(src, ws, pending)
        assert argv[0] == "agent" and argv[1] == "-p"
        assert str(ws.guide_file) in argv[2]
        assert argv[4] == str(ws.root)
        assert argv[5] == "$(rm -rf /); figma"  # passed through verbatim: there is no shell


class TestRunAgent:
    def test_successful_run_is_logged_with_a_trimmed_command(self, tmp_path):
        agent = script(
            tmp_path, "import sys, os\nprint('cwd', os.getcwd())\nprint('argc', len(sys.argv))"
        )
        ws, src, pending = setup(tmp_path, [agent, "{prompt}"])
        out = run_agent(ws, src, pending, log_dir=tmp_path / "logs")
        assert out.ok and out.returncode == 0
        log = out.log_path.read_text()
        assert ("cwd" in log and str(ws.root.resolve()) in log) or str(ws.root) in log
        assert "..." in log  # the long prompt is elided from the logged command line

    def test_agent_runs_in_the_workspace_without_stdin(self, tmp_path):
        agent = script(tmp_path, "import sys\nprint('stdin:', repr(sys.stdin.read()))")
        ws, src, pending = setup(tmp_path, [agent])
        out = run_agent(ws, src, pending, log_dir=tmp_path / "logs")
        assert out.ok and "stdin: ''" in out.log_path.read_text()

    def test_nonzero_exit_is_a_failed_outcome_not_an_exception(self, tmp_path):
        agent = script(tmp_path, "import sys\nprint('boom', file=sys.stderr)\nsys.exit(3)")
        ws, src, pending = setup(tmp_path, [agent])
        out = run_agent(ws, src, pending, log_dir=tmp_path / "logs")
        assert not out.ok and out.returncode == 3 and "status 3" in out.detail
        assert "boom" in out.log_path.read_text()

    def test_missing_command_is_explained(self, tmp_path):
        ws, src, pending = setup(tmp_path, ["/no/such/agent-binary"])
        out = run_agent(ws, src, pending, log_dir=tmp_path / "logs")
        assert not out.ok and "not found" in out.detail and "absolute path" in out.detail

    def test_timeout_is_enforced(self, tmp_path, monkeypatch):
        agent = script(tmp_path, "import time\ntime.sleep(30)")
        ws, src, pending = setup(tmp_path, [agent])
        src.agent.timeout_minutes = 1
        import subprocess

        real_run = subprocess.run

        def quick(*a, **kw):
            kw["timeout"] = 0.3
            return real_run(*a, **kw)

        monkeypatch.setattr("workctx.mcp.runner.subprocess.run", quick)
        out = run_agent(ws, src, pending, log_dir=tmp_path / "logs")
        assert not out.ok and "timed out" in out.detail
        assert "TIMEOUT" in out.log_path.read_text()

    def test_not_executable_is_reported_not_raised(self, tmp_path):
        path = tmp_path / "plain.txt"
        path.write_text("hi")
        ws, src, pending = setup(tmp_path, [str(path)])
        out = run_agent(ws, src, pending, log_dir=tmp_path / "logs")
        assert not out.ok and out.detail
