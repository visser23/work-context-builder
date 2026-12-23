"""The MCP workspace: request lifecycle, cadence, budgets and the files agents read.

State lives in the files themselves (see :mod:`workctx.mcp.protocol`), so the daemon, the
CLI and an agent can all act on the same workspace without a shared process. Every
operation here is idempotent and safe to repeat.

Lifecycle of one request::

    (none) ──raise──▶ pending ──agent writes _result.json──▶ fulfilled ──refresh_hours──▶ pending …
                         │                                      ▲
                         └──result.status == failed──▶ failed ──retry_hours──┘
"""

from __future__ import annotations

import hashlib
import json
import logging
import shlex
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from workctx.config import McpRequest, McpSource, ProjectConfig
from workctx.corpus import write_text_atomic
from workctx.mcp.protocol import (
    REQUEST_SUFFIX,
    RESULT_FILE,
    RequestRecord,
    RequestStatus,
    Result,
    ResultStatus,
    ScanResult,
    iso,
    new_nonce,
    parse_dt,
    read_request_record,
    read_result,
    scan_response_dir,
    utcnow,
)

logger = logging.getLogger(__name__)

_SETTLE_LOCK = threading.RLock()  # the daemon loop and Telegram-triggered syncs share a process
BUDGET_WINDOWS = {"day": timedelta(hours=24), "month": timedelta(days=30)}


@dataclass
class Settled:
    source: str
    request_id: str
    record: RequestRecord


@dataclass
class Skipped:
    source: str
    request_id: str
    reason: str


@dataclass
class TickReport:
    settled: list[Settled] = field(default_factory=list)
    raised: list[RequestRecord] = field(default_factory=list)
    skipped: list[Skipped] = field(default_factory=list)

    @property
    def failures(self) -> list[Settled]:
        return [s for s in self.settled if s.record.status is RequestStatus.FAILED]


@dataclass
class StatusRow:
    source: str
    request_id: str
    title: str
    enabled: bool
    state: str  # never-requested | pending | fulfilled | failed
    created_at: datetime | None
    settled_at: datetime | None
    due_at: datetime | None
    documents: int
    tool_calls: int | None
    result_status: str | None
    error: str | None
    blocked: str | None  # why a due request is being held back (budget)


def request_config_hash(src: McpSource, req: McpRequest) -> str:
    """Fingerprint of everything that changes what the agent is asked to do."""
    payload = {
        "server": src.server.name,
        "tools": sorted(src.server.allowed_tools),
        "title": req.title,
        "instructions": req.instructions.strip(),
        "targets": req.targets,
        "max_tool_calls": req.max_tool_calls,
        "max_documents": req.max_documents,
        "freshness_check": req.freshness_check,
    }
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:12]


def _installed_workctx() -> str | None:
    """The ``workctx`` script installed beside the running interpreter, if any."""
    name = "workctx.exe" if sys.platform == "win32" else "workctx"
    candidate = Path(sys.executable).parent / name
    return str(candidate) if candidate.is_file() else None


def cli_invocation(config: ProjectConfig, config_path: Path | None) -> list[str]:
    """Best argv prefix for running ``workctx`` the way this deployment runs it.

    Mirrors the daemon's own choice (self-contained local venv on cloud-synced storage,
    ``uv run`` otherwise) so an agent can paste the command from a request file.
    """
    if config_path is not None:
        # ``uv run --project`` only works if the config lives inside a uv project. An
        # install that keeps its config outside the source folder needs the real script.
        folder = config_path.resolve().parent
        if not any((d / "pyproject.toml").is_file() for d in (folder, *folder.parents)):
            own = _installed_workctx()
            if own and shutil.which("workctx") is None:
                return [own]
        try:
            from workctx.scheduler import _build_service_command

            args, _env = _build_service_command(config, config_path, "\0sub")
            return args[: args.index("\0sub")]
        except Exception:
            logger.debug("Could not derive workctx invocation", exc_info=True)
    return ["workctx"]


def _quote(args: list[str]) -> str:
    if sys.platform == "win32":
        return subprocess.list2cmdline(args)
    return shlex.join(args)


class McpWorkspace:
    """Everything about the request/response files of one project."""

    def __init__(self, config: ProjectConfig, config_path: str | Path | None = None) -> None:
        self.config = config
        chosen = config_path or config.source_path
        self.config_path = Path(chosen).resolve() if chosen else None
        self.root = config.mcp_workspace_path
        self._cli_prefix: list[str] | None = None

    # ── paths ─────────────────────────────────────────────────────

    def sources(self) -> list[McpSource]:
        return list(self.config.sources.mcp)

    def source(self, name: str) -> McpSource:
        for src in self.config.sources.mcp:
            if src.name == name:
                return src
        known = ", ".join(s.name for s in self.config.sources.mcp) or "none configured"
        raise ValueError(f"No MCP source named '{name}' (configured: {known})")

    def request(self, src: McpSource, request_id: str) -> McpRequest:
        for req in src.requests:
            if req.id == request_id:
                return req
        known = ", ".join(r.id for r in src.requests)
        raise ValueError(f"MCP source '{src.name}' has no request '{request_id}' (has: {known})")

    def source_dir(self, src: McpSource | str) -> Path:
        return self.root / (src if isinstance(src, str) else src.name)

    def request_file(self, src: McpSource | str, request_id: str) -> Path:
        return self.source_dir(src) / "requests" / f"{request_id}{REQUEST_SUFFIX}"

    def response_dir(self, src: McpSource | str, request_id: str) -> Path:
        return self.source_dir(src) / "responses" / request_id

    def result_file(self, src: McpSource | str, request_id: str) -> Path:
        return self.response_dir(src, request_id) / RESULT_FILE

    def usage_file(self, src: McpSource | str) -> Path:
        return self.source_dir(src) / "usage.jsonl"

    @property
    def guide_file(self) -> Path:
        return self.root / "AGENT_GUIDE.md"

    @property
    def pending_file(self) -> Path:
        return self.root / "PENDING.md"

    def cli(self, subcommand: str) -> str:
        """A ready-to-run ``workctx mcp <subcommand>`` command line for this deployment."""
        if self._cli_prefix is None:
            self._cli_prefix = cli_invocation(self.config, self.config_path)
        args = [*self._cli_prefix]
        tail = f"{_quote(args)} mcp {subcommand}"
        if self.config_path is not None:
            tail += f" --config {_quote([str(self.config_path)])}"
        return tail

    # ── reading state ─────────────────────────────────────────────

    def load_record(self, src: McpSource | str, request_id: str) -> RequestRecord | None:
        return read_request_record(self.request_file(src, request_id))

    def scan(self, src: McpSource, req: McpRequest) -> ScanResult:
        return scan_response_dir(
            self.response_dir(src, req.id),
            max_documents=req.max_documents,
            max_bytes=self.config.mcp.max_document_bytes,
        )

    def pending(self) -> list[tuple[McpSource, McpRequest, RequestRecord]]:
        out: list[tuple[McpSource, McpRequest, RequestRecord]] = []
        for src in self.sources():
            for req in src.requests:
                rec = self.load_record(src, req.id)
                if rec and rec.status is RequestStatus.PENDING:
                    out.append((src, req, rec))
        return out

    # ── cadence and budget ────────────────────────────────────────

    def due(
        self, src: McpSource, req: McpRequest, rec: RequestRecord | None, now: datetime
    ) -> tuple[bool, str, datetime | None]:
        """Is this request due? Returns (due, reason, due_at)."""
        if rec is None:
            return True, "initial", None
        if rec.status is RequestStatus.PENDING:
            return False, "awaiting-agent", None
        if rec.config_hash != request_config_hash(src, req):
            return True, "config-changed", None
        if rec.settled_at is None:
            return True, "scheduled", None
        if rec.status is RequestStatus.FAILED:
            due_at = rec.settled_at + timedelta(hours=src.retry_hours)
            return now >= due_at, "retry", due_at
        due_at = rec.settled_at + timedelta(hours=src.refresh_for(req))
        return now >= due_at, "scheduled", due_at

    def _usage_entries(self, src: McpSource | str) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        try:
            lines = self.usage_file(src).read_text(encoding="utf-8").splitlines()
        except OSError:
            return entries
        for line in lines:
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                entries.append(data)
        return entries

    def calls_used(self, src: McpSource | str, now: datetime, window: timedelta) -> int:
        """Tool calls charged to ``src`` within ``window`` (unreported calls count as the cap)."""
        total = 0
        for entry in self._usage_entries(src):
            at = parse_dt(entry.get("at"))
            if at is not None and now - at <= window:
                total += int(entry.get("counted") or 0)
        return total

    def budget_blocker(self, src: McpSource, req: McpRequest, now: datetime) -> str | None:
        """Reason this request must wait for budget, or ``None`` if it may run."""
        for window, label, cap in (
            ("day", "daily (24 h)", src.server.budget_per_day),
            ("month", "monthly (30 d)", src.server.budget_per_month),
        ):
            if cap is None:
                continue
            used = self.calls_used(src, now, BUDGET_WINDOWS[window])
            if used + req.max_tool_calls > cap:
                return (
                    f"{label} budget: {used}/{cap} tool calls used, "
                    f"this request may use up to {req.max_tool_calls}"
                )
        return None

    # ── writing ───────────────────────────────────────────────────

    def _write_request(self, src: McpSource, req: McpRequest, rec: RequestRecord) -> None:
        from workctx.mcp.guide import render_request_file

        write_text_atomic(self.request_file(src, req.id), render_request_file(self, src, req, rec))

    def _append_usage(self, src: McpSource, req: McpRequest, rec: RequestRecord) -> None:
        counted = rec.tool_calls if rec.tool_calls is not None else req.max_tool_calls
        if any(e.get("nonce") == rec.nonce for e in self._usage_entries(src)):
            return  # already charged (another process settled it first)
        entry = {
            "at": iso(rec.settled_at or utcnow()),
            "request": req.id,
            "nonce": rec.nonce,
            "status": rec.result_status,
            "tool_calls": rec.tool_calls,
            "counted": counted,
            "documents": rec.documents,
            "agent": rec.agent,
        }
        path = self.usage_file(src)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({k: v for k, v in entry.items() if v is not None}) + "\n")

    # ── lifecycle ─────────────────────────────────────────────────

    def settle(self) -> list[Settled]:
        """Move requests whose agent has reported in from ``pending`` to fulfilled/failed."""
        settled: list[Settled] = []
        with _SETTLE_LOCK:
            for src in self.sources():
                for req in src.requests:
                    rec = self.load_record(src, req.id)
                    if rec is None or rec.status is not RequestStatus.PENDING:
                        continue
                    result = read_result(self.result_file(src, req.id))
                    if result is None or result.nonce != rec.nonce:
                        continue
                    self._apply_result(src, req, rec, result)
                    settled.append(Settled(src.name, req.id, rec))
        return settled

    def _apply_result(
        self, src: McpSource, req: McpRequest, rec: RequestRecord, result: Result
    ) -> None:
        failed = result.status is ResultStatus.FAILED
        rec.status = RequestStatus.FAILED if failed else RequestStatus.FULFILLED
        rec.settled_at = result.completed_at
        rec.result_status = result.status.value
        rec.tool_calls = result.tool_calls
        rec.agent = result.agent
        rec.notes = result.notes
        rec.error = result.error if failed else None
        if result.documents is not None:
            rec.documents = result.documents
        else:
            rec.documents = len(self.scan(src, req).docs)
        if not failed:
            rec.last_fulfilled_at = result.completed_at
        self._write_request(src, req, rec)
        self._append_usage(src, req, rec)
        logger.info(
            "MCP %s/%s %s (%s tool calls, %s documents)",
            src.name,
            req.id,
            rec.status.value,
            rec.tool_calls if rec.tool_calls is not None else "unreported",
            rec.documents,
        )

    def raise_request(
        self,
        src: McpSource,
        req: McpRequest,
        *,
        reason: str,
        now: datetime | None = None,
        previous: RequestRecord | None = None,
    ) -> RequestRecord:
        """Write a fresh pending request (new nonce), clearing any stale completion marker."""
        now = now or utcnow()
        previous = previous or self.load_record(src, req.id)
        last_good = None
        if previous is not None:
            last_good = previous.last_fulfilled_at
            if previous.status is RequestStatus.FULFILLED and previous.settled_at:
                last_good = previous.settled_at
        rec = RequestRecord(
            source=src.name,
            request_id=req.id,
            nonce=new_nonce(),
            status=RequestStatus.PENDING,
            created_at=now,
            reason=reason,
            config_hash=request_config_hash(src, req),
            last_fulfilled_at=last_good,
            max_tool_calls=req.max_tool_calls,
            max_documents=req.max_documents,
        )
        resp = self.response_dir(src, req.id)
        resp.mkdir(parents=True, exist_ok=True)
        try:
            self.result_file(src, req.id).unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not remove stale %s for %s/%s", RESULT_FILE, src.name, req.id)
        self._write_request(src, req, rec)
        logger.info("MCP request raised: %s/%s (%s)", src.name, req.id, reason)
        return rec

    def raise_due(
        self,
        now: datetime | None = None,
        *,
        only: set[tuple[str, str]] | None = None,
        force: bool = False,
        reissue: bool = False,
    ) -> tuple[list[RequestRecord], list[Skipped]]:
        """Raise every request that is due (or, with ``force``, every enabled one)."""
        with _SETTLE_LOCK:
            now = now or utcnow()
            raised: list[RequestRecord] = []
            skipped: list[Skipped] = []
            for src in self.sources():
                for req in src.requests:
                    if only is not None and (src.name, req.id) not in only:
                        continue
                    rec = self.load_record(src, req.id)
                    if not req.enabled:
                        skipped.append(Skipped(src.name, req.id, "disabled"))
                        continue
                    pending = rec is not None and rec.status is RequestStatus.PENDING
                    if pending and not reissue:
                        if rec is not None and rec.config_hash != request_config_hash(src, req):
                            # Instructions changed while the agent has not answered yet: refresh
                            # the text in place (same nonce, so an in-flight answer stays valid).
                            rec.config_hash = request_config_hash(src, req)
                            rec.max_tool_calls = req.max_tool_calls
                            rec.max_documents = req.max_documents
                            self._write_request(src, req, rec)
                        skipped.append(Skipped(src.name, req.id, "already pending"))
                        continue
                    is_due, reason, _due_at = self.due(src, req, rec, now)
                    if force or reissue:
                        reason = "manual"
                    elif not is_due:
                        continue
                    blocker = self.budget_blocker(src, req, now)
                    if blocker:
                        skipped.append(Skipped(src.name, req.id, blocker))
                        continue
                    raised.append(
                        self.raise_request(src, req, reason=reason, now=now, previous=rec)
                    )
            return raised, skipped

    def tick(self, now: datetime | None = None, *, raise_due: bool = True) -> TickReport:
        """One housekeeping pass: settle answered requests, raise due ones, refresh overviews."""
        now = now or utcnow()
        report = TickReport(settled=self.settle())
        if raise_due:
            report.raised, report.skipped = self.raise_due(now)
        self.write_overview()
        return report

    def write_overview(self) -> None:
        """(Re)write ``AGENT_GUIDE.md`` and ``PENDING.md`` — only when their content changes."""
        if not self.sources():
            return
        from workctx.mcp.guide import render_agent_guide, render_pending

        for path, text in (
            (self.guide_file, render_agent_guide(self)),
            (self.pending_file, render_pending(self)),
        ):
            try:
                if path.read_text(encoding="utf-8") == text:
                    continue
            except OSError:
                pass
            write_text_atomic(path, text)

    # ── reporting ─────────────────────────────────────────────────

    def status_rows(self, now: datetime | None = None) -> list[StatusRow]:
        now = now or utcnow()
        rows: list[StatusRow] = []
        for src in self.sources():
            for req in src.requests:
                rec = self.load_record(src, req.id)
                is_due, _reason, due_at = self.due(src, req, rec, now)
                awaiting = rec is not None and rec.status is RequestStatus.PENDING
                blocked = (
                    self.budget_blocker(src, req, now)
                    if is_due and req.enabled and not awaiting
                    else None
                )
                rows.append(
                    StatusRow(
                        source=src.name,
                        request_id=req.id,
                        title=req.title or req.id,
                        enabled=req.enabled,
                        state=rec.status.value if rec else "never-requested",
                        created_at=rec.created_at if rec else None,
                        settled_at=rec.settled_at if rec else None,
                        due_at=due_at,
                        documents=len(self.scan(src, req).docs),
                        tool_calls=rec.tool_calls if rec else None,
                        result_status=rec.result_status if rec else None,
                        error=rec.error if rec else None,
                        blocked=blocked,
                    )
                )
        return rows
