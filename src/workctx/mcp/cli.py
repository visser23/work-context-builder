"""``workctx mcp ...`` — the command line an agent (or a human) uses with the MCP bridge."""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import click
from rich.console import Console
from rich.table import Table

from workctx.config import ProjectConfig
from workctx.mcp.protocol import (
    RESULT_FILE,
    RequestStatus,
    Result,
    ResultStatus,
    iso,
    parse_document,
    utcnow,
)
from workctx.mcp.workspace import BUDGET_WINDOWS, McpWorkspace

console = Console(highlight=False)


def say(message: str = "") -> None:
    """Print without wrapping: agents copy paths and commands straight out of this output."""
    console.print(message, soft_wrap=True)


def _table_console() -> Console:
    """A console wide enough for the status table when output is piped (not a terminal)."""
    if sys.stdout.isatty():
        return Console(highlight=False)
    # Height must be set too: with TERM=dumb (common in agent shells) rich ignores a lone width.
    return Console(highlight=False, width=200, height=25)


EXAMPLE_FIGMA = """\
sources:
  mcp:
    - name: figma
      description: "Design source of truth for the checkout redesign."
      server:
        name: figma                          # the name in YOUR agent's MCP config
        url: https://mcp.figma.com/mcp       # Figma's remote MCP server (informational)
        docs: https://developers.figma.com/docs/figma-mcp-server/
        allowed_tools: [whoami, get_metadata, get_design_context, get_variable_defs]
        budget_per_day: 60                   # rate limits are real (Figma: 20/month on View seats)
      refresh_hours: 24
      requests:
        - id: design-system
          title: "Design system: variables, styles and key components"
          targets:
            - "https://www.figma.com/design/<fileKey>/<name>?node-id=<id>"
          instructions: |
            Read the variables and the component inventory of the target file and write
            one Markdown document for the tokens (colours, spacing, typography) and one
            per component family (anatomy, variants, usage notes).
          freshness_check: |
            Call get_metadata once for the file; if its last-modified date is not newer
            than the last fulfilment, report --unchanged.
          max_tool_calls: 12
          max_documents: 20
"""


def _load(config: str | None) -> tuple[ProjectConfig, Path, McpWorkspace]:
    from workctx.cli import _find_config
    from workctx.config import load_config

    path = _find_config(config)
    cfg = load_config(path)
    return cfg, path, McpWorkspace(cfg, path)


def _fail(message: str) -> None:
    say(f"[red]{message}[/red]")
    sys.exit(1)


def _ago(dt: datetime | None, now: datetime) -> str:
    if dt is None:
        return "never"
    seconds = int((now - dt).total_seconds())
    if seconds < 0:
        return "in " + _span(-seconds)
    return _span(seconds) + " ago"


def _span(seconds: int) -> str:
    if seconds < 90:
        return f"{seconds}s"
    if seconds < 90 * 60:
        return f"{round(seconds / 60)}m"
    if seconds < 36 * 3600:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


CONFIG_HELP = "Path to workctx.yaml (default: $WORKCTX_CONFIG, else ./workctx.yaml)"
config_option = click.option("--config", "-c", type=str, default=None, help=CONFIG_HELP)


@click.group("mcp")
def mcp_group() -> None:
    """Agent-assisted MCP sources: requests, answers and status.

    The daemon never calls MCP servers itself. It writes request files; an agent with the
    server connected answers them with Markdown files; the next sync ingests those. Start
    with `workctx mcp guide`.
    """


@mcp_group.command("guide")
@config_option
def guide_cmd(config: str | None) -> None:
    """Print the agent guide (the protocol, rules and cost advice)."""
    from workctx.mcp.guide import render_agent_guide

    _cfg, _path, ws = _load(config)
    if not ws.sources():
        _fail("No MCP sources are configured. See `workctx mcp example`.")
    click.echo(render_agent_guide(ws))


@mcp_group.command("example")
def example_cmd() -> None:
    """Print an example Figma MCP source to paste into workctx.yaml."""
    click.echo(EXAMPLE_FIGMA)


@mcp_group.command("status")
@config_option
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
def status_cmd(config: str | None, as_json: bool) -> None:
    """Show every request: state, last answer, when it is next due, spend."""
    _cfg, _path, ws = _load(config)
    now = utcnow()
    rows = ws.status_rows(now)
    if as_json:
        click.echo(
            json.dumps(
                [
                    {
                        "source": r.source,
                        "request_id": r.request_id,
                        "state": r.state,
                        "enabled": r.enabled,
                        "last_answer": iso(r.settled_at),
                        "next_due": iso(r.due_at),
                        "documents": r.documents,
                        "tool_calls": r.tool_calls,
                        "blocked": r.blocked,
                        "error": r.error,
                    }
                    for r in rows
                ],
                indent=2,
            )
        )
        return
    if not rows:
        say("[yellow]No MCP sources configured.[/yellow] Try: workctx mcp example")
        return
    table = Table(show_header=True)
    for col in ("Request", "State", "Last answer", "Next due", "Docs", "Calls", "Note"):
        table.add_column(col)
    colours = {"pending": "yellow", "fulfilled": "green", "failed": "red"}
    for r in rows:
        colour = colours.get(r.state, "white")
        note = r.blocked or r.error or ("" if r.enabled else "disabled")
        table.add_row(
            f"{r.source}/{r.request_id}",
            f"[{colour}]{r.state}[/{colour}]",
            _ago(r.settled_at, now) if r.settled_at else "—",
            _ago(r.due_at, now) if r.due_at else ("now" if r.state == "never-requested" else "—"),
            str(r.documents),
            "—" if r.tool_calls is None else str(r.tool_calls),
            note,
        )
    _table_console().print(table)
    for src in ws.sources():
        used_day = ws.calls_used(src, now, BUDGET_WINDOWS["day"])
        used_month = ws.calls_used(src, now, BUDGET_WINDOWS["month"])
        cap_day = src.server.budget_per_day
        cap_month = src.server.budget_per_month
        say(
            f"  {src.name}: tool calls last 24 h {used_day}"
            + (f"/{cap_day}" if cap_day else "")
            + f", last 30 d {used_month}"
            + (f"/{cap_month}" if cap_month else "")
        )
    say(f"\nWorkspace: {ws.root}")


def _pending_payload(ws: McpWorkspace, src: Any, req: Any, rec: Any) -> dict[str, Any]:
    return {
        "source": src.name,
        "request_id": req.id,
        "title": req.title or req.id,
        "nonce": rec.nonce,
        "created_at": iso(rec.created_at),
        "reason": rec.reason,
        "mcp_server": src.server.name,
        "allowed_tools": src.server.allowed_tools,
        "max_tool_calls": req.max_tool_calls,
        "max_documents": req.max_documents,
        "request_file": str(ws.request_file(src, req.id)),
        "response_dir": str(ws.response_dir(src, req.id)),
        "guide": str(ws.guide_file),
        "complete_command": ws.cli(f"complete {src.name} {req.id} --tool-calls <N>"),
    }


@mcp_group.command("requests")
@config_option
@click.option("--source", "-s", default=None, help="Only this source")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
def requests_cmd(config: str | None, source: str | None, as_json: bool) -> None:
    """List the requests waiting for an agent (start here if you are an agent)."""
    _cfg, _path, ws = _load(config)
    ws.settle()
    items = [(s, r, rec) for s, r, rec in ws.pending() if source is None or s.name == source]
    if as_json:
        click.echo(json.dumps([_pending_payload(ws, s, r, rec) for s, r, rec in items], indent=2))
        return
    if not items:
        say("Nothing is waiting for an agent.")
        return
    say(f"{len(items)} MCP request(s) waiting. Read the agent guide first: {ws.guide_file}\n")
    for s, r, rec in items:
        p = _pending_payload(ws, s, r, rec)
        say(f"[bold]{s.name} / {r.id}[/bold] — {p['title']}")
        say(f"  MCP server    : {p['mcp_server']} (budget {r.max_tool_calls} tool calls)")
        say(f"  request file  : {p['request_file']}")
        say(f"  write docs to : {p['response_dir']}")
        say(f"  then run      : {p['complete_command']}\n")


@mcp_group.command("show")
@click.argument("source")
@click.argument("request_id")
@config_option
def show_cmd(source: str, request_id: str, config: str | None) -> None:
    """Print one request file."""
    _cfg, _path, ws = _load(config)
    try:
        src = ws.source(source)
        ws.request(src, request_id)
    except ValueError as exc:
        _fail(str(exc))
    path = ws.request_file(src, request_id)
    if not path.exists():
        _fail(f"{source}/{request_id} has not been raised yet. Run: workctx mcp request")
    click.echo(path.read_text(encoding="utf-8"))


@mcp_group.command("request")
@click.argument("source", required=False)
@click.argument("request_id", required=False)
@config_option
@click.option(
    "--reissue",
    is_flag=True,
    help="Also replace a request that is already pending (new nonce)",
)
def request_cmd(
    source: str | None, request_id: str | None, config: str | None, reissue: bool
) -> None:
    """Raise a request now instead of waiting for its schedule (respects budgets)."""
    _cfg, _path, ws = _load(config)
    only: set[tuple[str, str]] = set()
    if request_id and not source:
        _fail("Name the source as well: workctx mcp request <source> <request-id>")
    try:
        sources = [ws.source(source)] if source else ws.sources()
        for src in sources:
            reqs = [ws.request(src, request_id)] if request_id else src.requests
            only.update((src.name, req.id) for req in reqs)
    except ValueError as exc:
        _fail(str(exc))
    raised, skipped = ws.raise_due(only=only, force=True, reissue=reissue)
    ws.write_overview()
    for rec in raised:
        say(f"[green]Raised[/green] {rec.source}/{rec.request_id} (nonce {rec.nonce})")
    for sk in skipped:
        say(f"[yellow]Skipped[/yellow] {sk.source}/{sk.request_id}: {sk.reason}")
    if raised:
        say(f"\nAgents: start with `{ws.cli('requests')}`")


@mcp_group.command("tick")
@config_option
def tick_cmd(config: str | None) -> None:
    """Settle answered requests and raise due ones (the daemon does this continuously)."""
    _cfg, _path, ws = _load(config)
    report = ws.tick()
    for item in report.settled:
        say(f"settled  {item.source}/{item.request_id}: {item.record.status.value}")
    for rec in report.raised:
        say(f"raised   {rec.source}/{rec.request_id} ({rec.reason})")
    for sk in report.skipped:
        if sk.reason != "already pending":
            say(f"skipped  {sk.source}/{sk.request_id}: {sk.reason}")
    if not (report.settled or report.raised):
        say("Nothing to do.")


@mcp_group.command("validate")
@click.argument("source")
@click.argument("request_id", required=False)
@config_option
def validate_cmd(source: str, request_id: str | None, config: str | None) -> None:
    """Check response documents against the format (no changes are made)."""
    _cfg, _path, ws = _load(config)
    try:
        src = ws.source(source)
        reqs = [ws.request(src, request_id)] if request_id else list(src.requests)
    except ValueError as exc:
        _fail(str(exc))
    bad = 0
    for req in reqs:
        errors, warnings, count = _check_documents(ws, src, req)
        say(f"[bold]{src.name}/{req.id}[/bold]: {count} document(s)")
        for line in errors:
            say(f"  [red]error[/red]   {line}")
        for line in warnings:
            say(f"  [yellow]warning[/yellow] {line}")
        if not errors and not warnings:
            say("  [green]ok[/green]")
        bad += len(errors)
    if bad:
        sys.exit(1)


def _check_documents(ws: McpWorkspace, src: Any, req: Any) -> tuple[list[str], list[str], int]:
    scan = ws.scan(src, req)
    errors: list[str] = []
    warnings: list[str] = []
    for rel, reason in scan.skipped:
        warnings.append(f"{rel}: not ingested — {reason}")
    if scan.truncated:
        warnings.append(
            f"{scan.truncated} document(s) beyond max_documents={req.max_documents} "
            "will not be ingested"
        )
    for doc in scan.docs:
        text = doc.path.read_text(encoding="utf-8", errors="replace")
        parsed = parse_document(text, doc.rel_path)
        errors += [f"{doc.rel_path}: {e}" for e in parsed.errors]
        warnings += [f"{doc.rel_path}: {w}" for w in parsed.warnings]
    return errors, warnings, len(scan.docs)


@mcp_group.command("complete")
@click.argument("source")
@click.argument("request_id")
@config_option
@click.option("--tool-calls", type=click.IntRange(min=0), default=None, help="MCP calls you made")
@click.option("--unchanged", is_flag=True, help="Nothing changed; keep the existing documents")
@click.option("--failed", "failure", default=None, metavar="WHY", help="You could not do it")
@click.option("--notes", default=None, help="Anything the human should know")
@click.option("--agent", default=None, help="Who you are (e.g. cursor, claude-code)")
@click.option("--ingest", is_flag=True, help="Ingest into the corpus right now (runs a sync)")
def complete_cmd(
    source: str,
    request_id: str,
    config: str | None,
    tool_calls: int | None,
    unchanged: bool,
    failure: str | None,
    notes: str | None,
    agent: str | None,
    ingest: bool,
) -> None:
    """Validate your documents and write the completion marker for a request."""
    from workctx.corpus import write_text_atomic

    if unchanged and failure:
        _fail("Use either --unchanged or --failed, not both.")
    cfg, _path, ws = _load(config)
    try:
        src = ws.source(source)
        req = ws.request(src, request_id)
    except ValueError as exc:
        _fail(str(exc))
    rec = ws.load_record(src, req.id)
    if rec is None or rec.status is not RequestStatus.PENDING:
        state = rec.status.value if rec else "never raised"
        _fail(
            f"{source}/{request_id} is not pending ({state}); nothing to complete. "
            f"See: {ws.cli('requests')}"
        )

    errors, warnings, count = _check_documents(ws, src, req)
    if failure:
        status = ResultStatus.FAILED
    elif unchanged:
        status = ResultStatus.UNCHANGED
        if count == 0:
            warnings.append("--unchanged, but there are no documents on disk to keep")
    else:
        status = ResultStatus.COMPLETE
        if count == 0:
            errors.append(
                f"no documents found in {ws.response_dir(src, req.id)} — write at least one "
                ".md file, or use --unchanged / --failed"
            )
    for line in warnings:
        say(f"[yellow]warning[/yellow] {line}")
    if status is ResultStatus.COMPLETE and errors:
        for line in errors:
            say(f"[red]error[/red]   {line}")
        _fail("Fix the errors above, then run complete again. Nothing was recorded.")
    if tool_calls is None:
        say(
            "[yellow]warning[/yellow] --tool-calls not given: this run is charged at the cap "
            f"({req.max_tool_calls}) against the budget"
        )
    elif tool_calls > req.max_tool_calls:
        say(
            f"[yellow]warning[/yellow] you used {tool_calls} tool calls; the budget was "
            f"{req.max_tool_calls}"
        )

    result = Result(
        request_id=req.id,
        nonce=rec.nonce,
        status=status,
        completed_at=utcnow(),
        tool_calls=tool_calls,
        documents=count,
        agent=agent,
        notes=notes,
        error=failure,
    )
    write_text_atomic(ws.response_dir(src, req.id) / RESULT_FILE, result.to_json())
    ws.settle()
    ws.write_overview()
    verb = {
        "complete": "Delivered",
        "unchanged": "Confirmed unchanged",
        "failed": "Reported failed",
    }[status.value]
    say(f"[green]{verb}[/green]: {source}/{request_id} ({count} document(s))")
    if ingest and status is ResultStatus.COMPLETE:
        from workctx.logging_config import generate_run_id, setup_logging
        from workctx.sync import run_sync

        setup_logging(cfg.state_dir, generate_run_id(), verbose=False)
        outcome = run_sync(
            cfg, run_id=generate_run_id(), quiet=True, only_sources=frozenset({src.name})
        )
        say(f"Ingested: {outcome.aggregate_status().value}")
    elif status is ResultStatus.COMPLETE:
        say(
            "The daemon ingests it within a minute or so. To do it now: "
            f"workctx sync --source {src.name}"
        )
