"""MCP source — ingests the Markdown an agent delivered through the MCP workspace.

The daemon does not talk to MCP servers. An agent does (see :mod:`workctx.mcp`) and leaves
read-only Markdown copies in ``<workspace>/<source>/responses/<request-id>/``. This adapter
treats those folders like a local-folder source:

* a request that is **pending** (a refresh is in flight) is left alone — its documents may be
  half-written, and what is already in the corpus is kept;
* otherwise every well-formed ``.md`` file becomes one corpus document
  (``mcp/<source>/<request-id>/<path>.md``) and a deleted file is deleted from the corpus.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime

from workctx.config import McpSource
from workctx.mcp.protocol import RequestStatus, ResponseDoc, iso, parse_document
from workctx.mcp.workspace import McpWorkspace
from workctx.models import (
    ChangeAction,
    DiscoveredChange,
    SourceType,
    SyncCheckpoint,
)
from workctx.sources.base import Source
from workctx.state import StateDB

logger = logging.getLogger(__name__)


class McpAdapter(Source):
    def __init__(self, config: McpSource, workspace: McpWorkspace) -> None:
        self.config = config
        self.ws = workspace

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def source_type(self) -> SourceType:
        return SourceType.MCP

    def validate(self) -> list[str]:
        issues: list[str] = []
        root = self.ws.root
        if root.exists() and not root.is_dir():
            issues.append(f"{self.name}: MCP workspace is not a directory: {root}")
        return issues

    # ── discovery ─────────────────────────────────────────────────

    def discover_changes(
        self,
        db: StateDB,
        checkpoint: SyncCheckpoint | None,
        *,
        full: bool = False,
    ) -> list[DiscoveredChange]:
        self.ws.settle()  # idempotent: accept answers that arrived since the last tick
        known = {obj.source_id: obj for obj in db.get_objects_for_source(self.name)}
        changes: list[DiscoveredChange] = []
        seen: set[str] = set()
        in_flight: set[str] = set()

        for req in self.config.requests:
            rec = self.ws.load_record(self.config, req.id)
            if rec is not None and rec.status is RequestStatus.PENDING:
                in_flight.add(req.id)
                continue
            scan = self.ws.scan(self.config, req)
            if scan.truncated:
                logger.warning(
                    "MCP/%s/%s: %d document(s) beyond max_documents=%d were not ingested",
                    self.name,
                    req.id,
                    scan.truncated,
                    req.max_documents,
                )
            for skipped, reason in scan.skipped:
                logger.warning("MCP/%s/%s: skipped %s — %s", self.name, req.id, skipped, reason)
            for doc in scan.docs:
                source_id = f"{req.id}/{doc.rel_path}"
                existing = known.get(source_id)
                if (
                    existing
                    and not full
                    and existing.file_mtime is not None
                    and abs(existing.file_mtime - doc.mtime) <= 1.0
                    and existing.file_size == doc.size
                ):
                    seen.add(source_id)
                    continue
                change = self._read(
                    req.id,
                    source_id,
                    doc,
                    ChangeAction.UPDATE if existing else ChangeAction.ADD,
                    answered_at=rec.settled_at if rec else None,
                )
                if change is None:
                    continue  # unreadable or empty: treated as absent (and so not ingested)
                seen.add(source_id)
                if (
                    existing
                    and not full
                    and existing.source_version
                    and existing.source_version == change.source_version
                ):
                    # Same bytes, newer mtime (e.g. the agent rewrote an identical file).
                    db.upsert_object(
                        existing.model_copy(update={"file_mtime": doc.mtime, "file_size": doc.size})
                    )
                    continue
                changes.append(change)

        for source_id, obj in known.items():
            if source_id in seen or source_id.split("/", 1)[0] in in_flight:
                continue
            changes.append(
                DiscoveredChange(source_id=source_id, title=obj.title, action=ChangeAction.DELETE)
            )

        logger.info(
            "MCP/%s: %d document(s) on disk, %d change(s), %d request(s) in flight",
            self.name,
            len(seen),
            len(changes),
            len(in_flight),
        )
        return changes

    def get_current_ids(self) -> set[str]:
        """Documents on disk — including those of in-flight refreshes (files are the truth)."""
        ids: set[str] = set()
        for req in self.config.requests:
            for doc in self.ws.scan(self.config, req).docs:
                ids.add(f"{req.id}/{doc.rel_path}")
        return ids

    # ── helpers ───────────────────────────────────────────────────

    def _read(
        self,
        request_id: str,
        source_id: str,
        doc: ResponseDoc,
        action: ChangeAction,
        *,
        answered_at: datetime | None = None,
    ) -> DiscoveredChange | None:
        try:
            raw = doc.path.read_bytes()
        except OSError as exc:
            logger.warning("MCP/%s: cannot read %s: %s", self.name, source_id, exc)
            return None
        parsed = parse_document(raw.decode("utf-8", errors="replace"), doc.rel_path)
        if not parsed.body.strip():
            logger.warning("MCP/%s: %s has no content — skipped", self.name, source_id)
            return None
        # Agents guess clocks badly, so the daemon's own record of when the answer was accepted
        # caps whatever `retrieved_at` the document claims (and fills it in when absent).
        retrieved = parsed.retrieved_at
        if answered_at is not None and (retrieved is None or retrieved > answered_at):
            retrieved = answered_at
        front: dict[str, str | None] = {
            "mcp_request": request_id,
            "mcp_tool": parsed.tool,
            "mcp_resource": _text(parsed.meta.get("mcp_resource")),
            "retrieved_at": iso(retrieved),
        }
        return DiscoveredChange(
            source_id=source_id,
            title=parsed.title,
            source_url=parsed.source_url,
            source_version=hashlib.sha256(raw).hexdigest()[:16],
            source_updated_at=(
                parsed.updated_at or retrieved or datetime.fromtimestamp(doc.mtime, UTC)
            ),
            action=action,
            content_text=parsed.body,
            file_size=doc.size,
            file_mtime=doc.mtime,
            metadata={"relative_path": source_id, "front_matter": front},
        )


def _text(value: object) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text or None
