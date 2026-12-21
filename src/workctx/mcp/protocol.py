"""File formats of the MCP request/response bridge.

The daemon cannot (and, by design, does not) call MCP servers itself. Instead it and an
agent exchange plain files:

* **Request file** — written by the daemon, one per configured request::

      <workspace>/<source>/requests/<request-id>.request.md

  YAML front matter holds the machine-readable state (status, nonce, timestamps); the
  Markdown body tells the agent what to fetch and how.

* **Response folder** — written by the agent::

      <workspace>/<source>/responses/<request-id>/**/*.md
      <workspace>/<source>/responses/<request-id>/_result.json   <- completion marker

  Each ``.md`` file is one document of read-only content with optional front matter.
  Nothing is ingested until ``_result.json`` echoes the request's ``nonce``.

Everything here is pure file handling (no network, no sync state), so it is easy to
test and safe to call from the daemon loop.
"""

from __future__ import annotations

import json
import os
import re
import secrets
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml

PROTOCOL_VERSION = 1
REQUEST_SUFFIX = ".request.md"
RESULT_FILE = "_result.json"
DOCUMENT_SUFFIXES = (".md", ".markdown")

_FRONT_MATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_BAD_NAME_CHARS = re.compile(r'[\x00-\x1f<>:"|?*\\]')
_H1_RE = re.compile(r"^#\s+(.+?)\s*#*\s*$", re.MULTILINE)


class RequestStatus(StrEnum):
    PENDING = "pending"
    FULFILLED = "fulfilled"
    FAILED = "failed"


class ResultStatus(StrEnum):
    COMPLETE = "complete"
    UNCHANGED = "unchanged"
    FAILED = "failed"


# ── helpers ───────────────────────────────────────────────────────


def utcnow() -> datetime:
    return datetime.now(UTC)


def parse_dt(value: Any) -> datetime | None:
    """Coerce a YAML/JSON value (datetime, date or ISO string) to an aware datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime(value.year, value.month, value.day)
    else:
        text = str(value).strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def new_nonce() -> str:
    return secrets.token_hex(6)


def split_front_matter(text: str) -> tuple[dict[str, Any], str, str | None]:
    """Split ``text`` into (front matter dict, body, error).

    No front matter is not an error. Malformed front matter returns ``({}, text, reason)``
    so the caller can decide whether to be strict (validation) or lenient (ingestion).
    """
    text = text.lstrip("\ufeff")
    match = _FRONT_MATTER_RE.match(text)
    if not match:
        return {}, text, None
    try:
        meta = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError as exc:
        first = str(exc).splitlines()[0] if str(exc) else "invalid YAML"
        return {}, text, f"front matter is not valid YAML ({first})"
    if not isinstance(meta, dict):
        return {}, text, "front matter must be a YAML mapping"
    return meta, text[match.end() :], None


def dump_front_matter(meta: dict[str, Any]) -> str:
    body = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, default_flow_style=False)
    return f"---\n{body.rstrip()}\n---\n"


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text or None


# ── request records ───────────────────────────────────────────────


@dataclass
class RequestRecord:
    """Machine-readable state of one request (the front matter of its request file)."""

    source: str
    request_id: str
    nonce: str
    status: RequestStatus
    created_at: datetime
    reason: str = "scheduled"
    config_hash: str = ""
    settled_at: datetime | None = None
    last_fulfilled_at: datetime | None = None
    result_status: str | None = None
    tool_calls: int | None = None
    documents: int | None = None
    agent: str | None = None
    notes: str | None = None
    error: str | None = None
    max_tool_calls: int | None = None
    max_documents: int | None = None

    def to_meta(self) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "workctx_mcp": PROTOCOL_VERSION,
            "kind": "request",
            "source": self.source,
            "request_id": self.request_id,
            "nonce": self.nonce,
            "status": self.status.value,
            "reason": self.reason,
            "created_at": iso(self.created_at),
            "config_hash": self.config_hash,
            "max_tool_calls": self.max_tool_calls,
            "max_documents": self.max_documents,
            "settled_at": iso(self.settled_at),
            "last_fulfilled_at": iso(self.last_fulfilled_at),
            "result_status": self.result_status,
            "tool_calls": self.tool_calls,
            "documents": self.documents,
            "agent": self.agent,
            "notes": self.notes,
            "error": self.error,
        }
        return {k: v for k, v in meta.items() if v is not None}

    @classmethod
    def from_meta(cls, meta: dict[str, Any]) -> RequestRecord:
        created = parse_dt(meta.get("created_at"))
        status = RequestStatus(str(meta["status"]))
        if created is None:
            raise ValueError("created_at missing")

        def _int(key: str) -> int | None:
            val = meta.get(key)
            return int(val) if isinstance(val, int | float) and not isinstance(val, bool) else None

        return cls(
            source=str(meta["source"]),
            request_id=str(meta["request_id"]),
            nonce=str(meta["nonce"]),
            status=status,
            created_at=created,
            reason=str(meta.get("reason") or "scheduled"),
            config_hash=str(meta.get("config_hash") or ""),
            settled_at=parse_dt(meta.get("settled_at")),
            last_fulfilled_at=parse_dt(meta.get("last_fulfilled_at")),
            result_status=_text(meta.get("result_status")),
            tool_calls=_int("tool_calls"),
            documents=_int("documents"),
            agent=_text(meta.get("agent")),
            notes=_text(meta.get("notes")),
            error=_text(meta.get("error")),
            max_tool_calls=_int("max_tool_calls"),
            max_documents=_int("max_documents"),
        )


def read_request_record(path: Path) -> RequestRecord | None:
    """Parse a request file; ``None`` if missing or unreadable (the daemon then re-raises)."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    meta, _body, error = split_front_matter(text)
    if error or meta.get("kind") != "request":
        return None
    try:
        return RequestRecord.from_meta(meta)
    except (KeyError, ValueError, TypeError):
        return None


# ── result marker ─────────────────────────────────────────────────


@dataclass
class Result:
    """The completion marker an agent leaves in the response folder."""

    request_id: str
    nonce: str
    status: ResultStatus
    completed_at: datetime
    tool_calls: int | None = None
    documents: int | None = None
    agent: str | None = None
    notes: str | None = None
    error: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> str:
        data: dict[str, Any] = {
            "workctx_mcp": PROTOCOL_VERSION,
            "request_id": self.request_id,
            "nonce": self.nonce,
            "status": self.status.value,
            "completed_at": iso(self.completed_at),
            "tool_calls": self.tool_calls,
            "documents": self.documents,
            "agent": self.agent,
            "notes": self.notes,
            "error": self.error,
        }
        return json.dumps({k: v for k, v in data.items() if v is not None}, indent=2) + "\n"

    @classmethod
    def parse(cls, text: str) -> Result:
        """Parse ``_result.json``. Raises ``ValueError`` with a reason an agent can act on."""
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"_result.json is not valid JSON ({exc.msg})") from exc
        if not isinstance(data, dict):
            raise ValueError("_result.json must be a JSON object")
        nonce = data.get("nonce")
        if not isinstance(nonce, str) or not nonce:
            raise ValueError("_result.json needs the request's 'nonce' (copy it from the request)")
        try:
            status = ResultStatus(str(data.get("status", "")).lower())
        except ValueError as exc:
            allowed = ", ".join(s.value for s in ResultStatus)
            raise ValueError(f"_result.json 'status' must be one of: {allowed}") from exc

        def _count(key: str) -> int | None:
            val = data.get(key)
            if val is None:
                return None
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise ValueError(f"_result.json '{key}' must be a non-negative integer")
            return val

        return cls(
            request_id=str(data.get("request_id") or ""),
            nonce=nonce,
            status=status,
            completed_at=parse_dt(data.get("completed_at")) or utcnow(),
            tool_calls=_count("tool_calls"),
            documents=_count("documents"),
            agent=_text(data.get("agent")),
            notes=_text(data.get("notes")),
            error=_text(data.get("error")),
        )


def read_result(path: Path) -> Result | None:
    """Read a marker if present and well-formed; ``None`` otherwise (agent may be mid-write)."""
    try:
        return Result.parse(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# ── response documents ────────────────────────────────────────────


@dataclass
class ResponseDoc:
    rel_path: str  # POSIX path relative to the response folder
    path: Path
    size: int
    mtime: float


@dataclass
class ScanResult:
    docs: list[ResponseDoc] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (rel_path, reason)
    truncated: int = 0  # documents beyond max_documents that were left out


def _name_problem(rel: str) -> str | None:
    for part in rel.split("/"):
        if part in ("", ".", ".."):
            return "unsafe path"
        if _BAD_NAME_CHARS.search(part):
            return 'file names may not contain control characters or < > : " | ? * \\'
        if part != part.rstrip(" ."):
            return "file names may not end with a space or dot"
    return None


def scan_response_dir(resp_dir: Path, *, max_documents: int, max_bytes: int) -> ScanResult:
    """List the ingestible documents of a response folder (never follows symlinks).

    Files and folders starting with ``.`` or ``_`` are control files and ignored silently.
    Anything else that cannot be ingested is reported in ``skipped`` with the reason.
    """
    result = ScanResult()
    if not resp_dir.is_dir():
        return result
    found: list[ResponseDoc] = []
    for root, dirs, files in os.walk(resp_dir, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not d.startswith((".", "_")))
        root_path = Path(root)
        for name in sorted(files):
            if name.startswith((".", "_")):
                continue
            path = root_path / name
            rel = path.relative_to(resp_dir).as_posix()
            if path.is_symlink():
                result.skipped.append((rel, "symbolic links are not followed"))
                continue
            if not name.lower().endswith(DOCUMENT_SUFFIXES):
                result.skipped.append((rel, "not a Markdown (.md) file"))
                continue
            problem = _name_problem(rel)
            if problem:
                result.skipped.append((rel, problem))
                continue
            try:
                stat = path.stat()
            except OSError as exc:
                result.skipped.append((rel, f"unreadable ({exc.strerror or exc})"))
                continue
            if stat.st_size > max_bytes:
                result.skipped.append(
                    (rel, f"larger than {max_bytes:,} bytes — split it into several documents")
                )
                continue
            found.append(ResponseDoc(rel, path, stat.st_size, stat.st_mtime))
    found.sort(key=lambda d: d.rel_path)
    result.docs = found[:max_documents]
    result.truncated = max(0, len(found) - max_documents)
    return result


@dataclass
class ParsedDoc:
    title: str
    body: str
    meta: dict[str, Any]
    source_url: str | None
    updated_at: datetime | None
    retrieved_at: datetime | None
    tool: str | None
    errors: list[str] = field(default_factory=list)
    """Defects that stop the document being used (``mcp complete`` refuses these)."""
    warnings: list[str] = field(default_factory=list)
    """Missing provenance; the document is still ingested."""


def parse_document(text: str, rel_path: str) -> ParsedDoc:
    """Parse one response document into what ingestion and ``mcp validate`` need."""
    meta, body, fm_error = split_front_matter(text)
    errors: list[str] = []
    warnings: list[str] = []
    if fm_error:
        errors.append(fm_error)
    if not body.strip():
        errors.append("document body is empty")
    title = _text(meta.get("title"))
    if not title:
        heading = _H1_RE.search(body)
        title = heading.group(1).strip() if heading else Path(rel_path).stem
        warnings.append("no 'title' in front matter (using first heading / file name)")
    source_url = _text(meta.get("source_url"))
    if not source_url:
        warnings.append("no 'source_url' — add the link back to the original")
    retrieved = parse_dt(meta.get("retrieved_at"))  # optional: the daemon stamps its own
    return ParsedDoc(
        title=title,
        body=body,
        meta=meta,
        source_url=source_url,
        updated_at=parse_dt(meta.get("source_updated_at")),
        retrieved_at=retrieved,
        tool=_text(meta.get("mcp_tool")),
        errors=errors,
        warnings=warnings,
    )
