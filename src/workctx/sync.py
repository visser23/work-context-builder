"""Sync orchestration: discover → fetch → normalise → write → index."""

from __future__ import annotations

import contextlib
import logging
import os
import posixpath
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from pathlib import Path

from workctx import drift
from workctx.config import ProjectConfig
from workctx.corpus import (
    _PART_NAME_RE,
    MAX_TOTAL_PATH_CHARS,
    PART_SUFFIX_RESERVE,
    build_output_path,
    clamp_output_path,
    document_files,
    generate_agents_md,
    generate_chatgpt_instructions,
    generate_claude_md,
    generate_context_md,
    generate_health,
    generate_index_md,
    generate_jira_summary,
    generate_manifest,
    generate_project_brief,
    generate_readme,
    remove_corpus_file,
    write_corpus_file,
)
from workctx.indexing import SearchIndex
from workctx.locking import ExecutionLock, LockError
from workctx.macos_fs import enable_dataless_materialization
from workctx.models import (
    ChangeAction,
    DiscoveredChange,
    FrontMatter,
    RunStatus,
    SourceObject,
    SourceResult,
    SourceType,
    SyncCheckpoint,
    SyncResult,
)
from workctx.normalise.common import content_hash, split_large_document, wrap_with_front_matter
from workctx.progress import SyncProgress
from workctx.sources.base import Source
from workctx.state import StateDB

logger = logging.getLogger(__name__)

_HEAVY_CONVERSION_LIMIT = 3
_HEAVY_CONVERSION_SEMAPHORE = threading.Semaphore(_HEAVY_CONVERSION_LIMIT)
_DB_WRITE_LOCK = threading.Lock()
_PART_NUMBER_RE = re.compile(r"\.part-(\d{3,})\.[^./]+$")


def _migrate_long_paths(db: StateDB, idx: SearchIndex, output_root: Path) -> int:
    """Detect and migrate corpus files whose paths exceed cloud storage limits.

    Renames the physical file, updates the state database, and refreshes
    the search index.  Returns the number of files migrated.
    """
    cursor = db.conn.execute(
        "SELECT source_name, source_id, output_path "
        "FROM source_objects WHERE output_path IS NOT NULL"
    )
    rows = cursor.fetchall()
    migrated = 0

    for row in rows:
        old_path: str = row["output_path"]
        # Judge a split document by its base path, as the writer does: a stored
        # ``x.part-001.md`` is meant to be up to PART_SUFFIX_RESERVE longer than ``x.md``.
        # (Checking the part path itself renamed only part 001, so the document looked
        # missing, was fetched again at the old path and migrated again, every run.)
        old_parent, old_name = posixpath.split(old_path)
        part = _PART_NAME_RE.match(old_name)
        old_base = (
            posixpath.join(old_parent, f"{part['stem']}{part['ext']}") if part else old_path
        )
        if len(str(output_root / old_base)) <= MAX_TOTAL_PATH_CHARS - PART_SUFFIX_RESERVE:
            continue

        new_base = clamp_output_path(output_root, old_base)
        new_stem, new_ext = posixpath.splitext(new_base)

        def renamed(rel: str, new_stem: str = new_stem, new_ext: str = new_ext) -> str:
            number = _PART_NUMBER_RE.search(posixpath.basename(rel))
            return f"{new_stem}.part-{number[1]}{new_ext}" if number else f"{new_stem}{new_ext}"

        new_path = renamed(old_path) if part else new_base
        for rel in document_files(output_root, old_path):
            target = renamed(rel)
            (output_root / target).parent.mkdir(parents=True, exist_ok=True)
            (output_root / rel).rename(output_root / target)
            idx.remove(rel)
            logger.info("Migrated: %s → %s", rel[-80:], target[-80:])

        idx.remove(old_path)
        db.conn.execute(
            "UPDATE source_objects SET output_path = ? WHERE source_name = ? AND source_id = ?",
            (new_path, row["source_name"], row["source_id"]),
        )
        db.conn.commit()
        migrated += 1

    return migrated


CONVERTER_REVISION = 2
"""Bump when document converters gain abilities (OCR, LibreOffice, ODF ...): stubs that
previously gave up are then retried once, instead of waiting for the file to change."""


def _retry_stubs_after_converter_upgrade(config: ProjectConfig, db: StateDB) -> int:
    marker = config.state_dir / "converter.rev"
    try:
        current = int(marker.read_text().strip())
    except (OSError, ValueError):
        current = 0
    if current >= CONVERTER_REVISION:
        return 0
    reset = db.reset_stub_retries()
    marker.write_text(str(CONVERTER_REVISION))
    if reset:
        logger.info("Converters upgraded: %d unconverted document(s) will be retried", reset)
    return reset


def _prune_stale_twins(db: StateDB, idx: SearchIndex, output_root: Path) -> int:
    """Remove single-file copies that sit next to the ``.part-NNN`` files of the same document.

    Older versions left ``x.pdf.md`` behind when a document grew large enough to be split.
    Idempotent and cheap: only multipart documents are looked at.
    """
    rows = db.conn.execute(
        "SELECT output_path FROM source_objects WHERE output_path LIKE '%.part-001.%'"
    ).fetchall()
    removed = 0
    for row in rows:
        stored: str = row["output_path"]
        match = re.match(r"^(?P<stem>.+)\.part-001(?P<ext>\.[^./]+)$", stored)
        if not match:
            continue
        twin = f"{match['stem']}{match['ext']}"
        try:
            if not (output_root / twin).is_file():
                continue
            remove_corpus_file(output_root, twin)
        except OSError as exc:
            # A cloud-synced folder answers some calls with EDEADLK/EAGAIN while it is busy.
            # Pruning is idempotent, so leave this one for the next run.
            logger.warning("Could not prune %s (%s); will retry next run", twin[-100:], exc)
            continue
        idx.remove(twin)
        removed += 1
        logger.info("Removed stale single-file copy of a split document: %s", twin[-100:])
    return removed


def _best_effort(label: str, func, *args):
    """Run an idempotent housekeeping step; a filesystem error must not abort the sync."""
    try:
        return func(*args)
    except OSError as exc:
        logger.warning(
            "Housekeeping step '%s' skipped (%s); it will run again next time", label, exc
        )
        return None


def run_sync(
    config: ProjectConfig,
    *,
    run_id: str,
    dry_run: bool = False,
    full: bool = False,
    quiet: bool = False,
    only_sources: frozenset[str] | None = None,
) -> SyncResult:
    """Execute a full sync across all configured sources.

    ``only_sources`` restricts the run to the named sources (the rest are left
    untouched, including their checkpoints).
    """

    result = SyncResult(
        run_id=run_id,
        started_at=datetime.now(UTC),
    )

    enable_dataless_materialization()  # no-op off macOS; see macos_fs

    lock = ExecutionLock(config.state_dir / "run.lock")
    try:
        lock.acquire()
    except LockError as e:
        logger.error("Lock acquisition failed: %s", e)
        result.status = RunStatus.FAILED
        result.completed_at = datetime.now(UTC)
        return result

    progress = SyncProgress(quiet=quiet or dry_run)
    db: StateDB | None = None
    idx: SearchIndex | None = None
    sources: list[Source] = []

    try:
        db = StateDB(config.state_dir / "state.sqlite")
        idx = SearchIndex(config.state_dir / "state.sqlite")
        output_root = config.output_root_path
        output_root.mkdir(parents=True, exist_ok=True)

        if not dry_run:
            # Idempotent: renames SharePoint documents written under the old, deeply
            # nested layout (no download). A no-op once everything is where it belongs.
            from workctx.relayout import relayout_sharepoint

            _best_effort("relayout", relayout_sharepoint, config, db, idx)

        if not dry_run:
            _best_effort("prune twins", _prune_stale_twins, db, idx, output_root)
            _best_effort("prune index", idx.prune_missing, output_root)
            _retry_stubs_after_converter_upgrade(config, db)

        migrated = _best_effort("long paths", _migrate_long_paths, db, idx, output_root)
        if migrated:
            logger.info(
                "Migrated %d files exceeding %d-char path limit",
                migrated,
                MAX_TOTAL_PATH_CHARS,
            )

        sources = _build_sources(config)
        if only_sources is not None:
            unknown = only_sources - {s.name for s in sources}
            if unknown:
                raise ValueError(f"Unknown source(s): {', '.join(sorted(unknown))}")
            for skipped in [s for s in sources if s.name not in only_sources]:
                with contextlib.suppress(Exception):
                    skipped.close()
            sources = [s for s in sources if s.name in only_sources]

        if not sources:
            logger.warning("No sources configured — nothing to sync")
            result.completed_at = datetime.now(UTC)
            result.status = RunStatus.HEALTHY
            return result

        max_workers = max(1, config.sync.max_concurrency)
        with (
            progress.live(),
            ThreadPoolExecutor(
                max_workers=max_workers,
                thread_name_prefix="worker",
            ) as shared_pool,
            ThreadPoolExecutor(
                max_workers=_lane_size(max_workers),
                thread_name_prefix="heavy",
            ) as heavy_pool,
            ThreadPoolExecutor(
                max_workers=len(sources),
                thread_name_prefix="source",
            ) as source_pool,
        ):
            futures = {
                source_pool.submit(
                    _sync_source,
                    source,
                    config,
                    db,
                    idx,
                    output_root,
                    dry_run=dry_run,
                    full=full,
                    progress=progress,
                    worker_pool=_pick_pool(source, sources, shared_pool, heavy_pool),
                    max_workers=max_workers,
                ): source
                for source in sources
            }
            for future in as_completed(futures):
                result.source_results.append(future.result())

        if not dry_run:
            generate_manifest(db, output_root)
            generate_health(db, output_root, result.aggregate_status().value)
            generate_index_md(config, db, output_root)
            generate_jira_summary(config, db, output_root)
            generate_context_md(config, output_root)
            generate_agents_md(config, output_root)
            generate_claude_md(config, output_root)
            generate_chatgpt_instructions(config, output_root)
            generate_project_brief(config, db, output_root)
            generate_readme(config, output_root)
            _service_mcp_workspace(config, only_sources)

        result.completed_at = datetime.now(UTC)
        result.status = result.aggregate_status()

        if not quiet:
            progress.print_summary()

    except Exception:
        logger.exception("Sync failed with unhandled exception")
        result.status = RunStatus.FAILED
        result.completed_at = datetime.now(UTC)
    finally:
        for source in sources:
            with contextlib.suppress(Exception):
                source.close()
        if db:
            db.close()
        if idx:
            idx.close()
        lock.release()

    return result


def _service_mcp_workspace(config: ProjectConfig, only_sources: frozenset[str] | None) -> None:
    """Raise MCP requests that have fallen due (never lets a workspace problem fail a sync)."""
    mcp_names = {s.name for s in config.sources.mcp}
    if not mcp_names or (only_sources is not None and not (only_sources & mcp_names)):
        return
    try:
        from workctx.mcp.workspace import McpWorkspace

        report = McpWorkspace(config).tick()
        if report.raised:
            logger.info(
                "MCP: %d request(s) now waiting for an agent: %s",
                len(report.raised),
                ", ".join(f"{r.source}/{r.request_id}" for r in report.raised),
            )
    except Exception:
        logger.exception("MCP workspace housekeeping failed")


def run_reconciliation(config: ProjectConfig, *, run_id: str, force: bool = False) -> None:
    """Force reconciliation across all sources to detect deletions.

    ``force`` lifts the mass-deletion safety check for genuine large clean-ups.
    """
    db = StateDB(config.state_dir / "state.sqlite")
    idx = SearchIndex(config.state_dir / "state.sqlite")
    sources: list[Source] = []
    try:
        output_root = config.output_root_path
        sources = _build_sources(config)
        for source in sources:
            _reconcile_source(source, db, idx, output_root, force=force)
    finally:
        for source in sources:
            with contextlib.suppress(Exception):
                source.close()
        db.close()
        idx.close()


def _lane_size(max_workers: int) -> int:
    """Workers in the lane for slow, CPU-heavy sources: half the pool, at most two."""
    return max(1, min(2, max_workers // 2))


def _pick_pool(
    source: Source,
    sources: list[Source],
    shared_pool: ThreadPoolExecutor,
    heavy_pool: ThreadPoolExecutor,
) -> ThreadPoolExecutor:
    """The pool ``source`` runs its conversions on.

    Heavy sources (SharePoint documents) get their own lane so they cannot sit in front of
    the quick text sources in the shared FIFO queue. If *every* source is heavy there is
    nothing to protect, so they all share the full pool.
    """
    heavy = [getattr(s, "heavy_conversion", False) for s in sources]
    if getattr(source, "heavy_conversion", False) and not all(heavy):
        return heavy_pool
    return shared_pool


def _build_sources(config: ProjectConfig) -> list[Source]:
    """Instantiate source adapters from configuration."""
    from workctx.mcp.workspace import McpWorkspace
    from workctx.sources.confluence import ConfluenceAdapter
    from workctx.sources.figma import FigmaAdapter
    from workctx.sources.jira import JiraAdapter
    from workctx.sources.local_folder import LocalFolderAdapter
    from workctx.sources.mcp import McpAdapter
    from workctx.sources.outlook import CalendarAdapter, MailAdapter
    from workctx.sources.sharepoint import SharePointLocalSource
    from workctx.sources.sharepoint_web import SharePointWebSource
    from workctx.sources.slack import SlackAdapter
    from workctx.sources.teams_chat import TeamsChatAdapter
    from workctx.sources.teams_transcripts import TeamsTranscriptSource

    sources: list[Source] = []
    overlap = config.sync.overlap_minutes
    max_workers = max(1, config.sync.max_concurrency)

    for sp_config in config.sources.sharepoint:
        if sp_config.mode == "onedrive_local":
            sources.append(SharePointLocalSource(sp_config))
        elif sp_config.mode == "browser":
            sources.append(SharePointWebSource(sp_config, max_workers=max_workers))

    for jira_config in config.sources.jira:
        sources.append(JiraAdapter(jira_config, overlap_minutes=overlap))

    for conf_config in config.sources.confluence:
        sources.append(ConfluenceAdapter(conf_config, overlap_minutes=overlap))

    for lf_config in config.sources.local_folders:
        sources.append(
            LocalFolderAdapter(
                lf_config,
                state_dir=config.state_dir,
                output_root=config.output_root_path,
            )
        )

    sp_by_name = {sp.name: sp for sp in config.sources.sharepoint}
    for tx_config in config.sources.transcripts:
        sources.append(
            TeamsTranscriptSource(tx_config, sharepoint_sources=sp_by_name, max_workers=max_workers)
        )
    for mail_config in config.sources.mail:
        sources.append(
            MailAdapter(mail_config, sharepoint_sources=sp_by_name, max_workers=max_workers)
        )
    for cal_config in config.sources.calendar:
        sources.append(
            CalendarAdapter(cal_config, sharepoint_sources=sp_by_name, max_workers=max_workers)
        )
    for slack_config in config.sources.slack:
        sources.append(
            SlackAdapter(slack_config, sharepoint_sources=sp_by_name, max_workers=max_workers)
        )
    for chat_config in config.sources.teams_chat:
        sources.append(
            TeamsChatAdapter(
                chat_config,
                sharepoint_sources=sp_by_name,
                max_workers=max_workers,
                state_dir=config.state_dir,
            )
        )
    for figma_config in config.sources.figma:
        sources.append(FigmaAdapter(figma_config, state_dir=config.state_dir))
    if config.sources.mcp:
        mcp_workspace = McpWorkspace(config)
        for mcp_config in config.sources.mcp:
            sources.append(McpAdapter(mcp_config, mcp_workspace))

    return sources


def _sync_source(
    source: Source,
    config: ProjectConfig,
    db: StateDB,
    idx: SearchIndex,
    output_root: Path,
    *,
    dry_run: bool = False,
    full: bool = False,
    progress: SyncProgress | None = None,
    worker_pool: ThreadPoolExecutor | None = None,
    max_workers: int = 4,
) -> SourceResult:
    """Sync a single source."""
    sr = SourceResult(source_name=source.name, source_type=source.source_type)

    try:
        checkpoint = db.get_checkpoint(source.name)
        should_reconcile = _should_reconcile(checkpoint, config.sync.reconciliation_days)

        # The state DB can outlive the files it describes (cloud folder reset, deletions).
        # Mark such documents so discovery below re-fetches them; sources that only look
        # at "what changed since the checkpoint" additionally need a full listing.
        cutoff_fn = getattr(source, "retention_cutoff", None)
        drifted = drift.repair_drift(
            source.name,
            db,
            output_root,
            dry_run=dry_run,
            cutoff=cutoff_fn() if callable(cutoff_fn) else None,
        )
        if drifted and source.refetch_needs_full:
            full = True

        if progress:
            progress.begin_discovery(source.name)

        changes = source.discover_changes(db, checkpoint, full=full)
        sr.objects_checked = len(changes)

        if progress:
            progress.end_discovery(source.name, len(changes))

        if dry_run:
            for c in changes:
                if c.action == ChangeAction.ADD:
                    sr.objects_added += 1
                elif c.action == ChangeAction.UPDATE:
                    sr.objects_updated += 1
                elif c.action == ChangeAction.DELETE:
                    sr.objects_deleted += 1
            return sr

        latest_success_ts: str | None = None
        earliest_failure_ts: str | None = None

        deletes = [c for c in changes if c.action == ChangeAction.DELETE]
        upserts = [c for c in changes if c.action != ChangeAction.DELETE]

        for change in deletes:
            try:
                _handle_delete(source, change, db, idx, output_root)
                sr.objects_deleted += 1
                if progress:
                    progress.advance(source.name, deleted=1)
                if change.source_updated_at:
                    ts = change.source_updated_at.isoformat()
                    if latest_success_ts is None or ts > latest_success_ts:
                        latest_success_ts = ts
            except Exception as e:
                sr.objects_failed += 1
                sr.errors.append(f"{change.source_id}: {e}")
                if progress:
                    progress.advance(source.name, failed=1)
                logger.error("Failed to delete %s/%s: %s", source.name, change.source_id, e)

        def _process_one(
            change: DiscoveredChange,
        ) -> tuple[DiscoveredChange, str | None, bool, Exception | None]:
            try:
                body_md, is_stub = _fetch_and_convert(source, change)
                return (change, body_md, is_stub, None)
            except Exception as exc:
                return (change, None, True, exc)

        pool = worker_pool or ThreadPoolExecutor(max_workers=max_workers)
        try:
            futures = {pool.submit(_process_one, c): c for c in upserts}
            for future in as_completed(futures):
                change, body_md, is_stub, exc = future.result()
                if exc:
                    if change.source_updated_at:
                        ts = change.source_updated_at.isoformat()
                        if earliest_failure_ts is None or ts < earliest_failure_ts:
                            earliest_failure_ts = ts
                    sr.objects_failed += 1
                    sr.errors.append(f"{change.source_id}: {exc}")
                    if progress:
                        progress.advance(source.name, failed=1)
                    logger.error(
                        "Failed to process %s/%s: %s",
                        source.name,
                        change.source_id,
                        exc,
                        exc_info=True,
                    )
                    continue

                try:
                    _write_and_index(
                        source,
                        change,
                        config,
                        db,
                        idx,
                        output_root,
                        body_md,
                        is_stub,
                    )
                    if change.action == ChangeAction.ADD:
                        sr.objects_added += 1
                        if progress:
                            progress.advance(source.name, added=1)
                    else:
                        sr.objects_updated += 1
                        if progress:
                            progress.advance(source.name, updated=1)

                    if change.source_updated_at:
                        ts = change.source_updated_at.isoformat()
                        if latest_success_ts is None or ts > latest_success_ts:
                            latest_success_ts = ts

                except Exception as e:
                    if change.source_updated_at:
                        ts = change.source_updated_at.isoformat()
                        if earliest_failure_ts is None or ts < earliest_failure_ts:
                            earliest_failure_ts = ts
                    sr.objects_failed += 1
                    sr.errors.append(f"{change.source_id}: {e}")
                    if progress:
                        progress.advance(source.name, failed=1)
                    logger.error(
                        "Failed to write %s/%s: %s",
                        source.name,
                        change.source_id,
                        e,
                        exc_info=True,
                    )
        finally:
            if not worker_pool:
                pool.shutdown(wait=True)

        if should_reconcile and not full:
            _reconcile_source(source, db, idx, output_root)

        now = datetime.now(UTC)

        # Don't advance the checkpoint past any failed objects — rewind to
        # just before the earliest failure so those items are retried next run.
        if earliest_failure_ts and (
            latest_success_ts is None or earliest_failure_ts <= latest_success_ts
        ):
            cp_value = checkpoint.last_checkpoint if checkpoint else None
        else:
            cp_value = latest_success_ts or (checkpoint.last_checkpoint if checkpoint else None)
        cp_metadata = dict(checkpoint.metadata) if checkpoint and checkpoint.metadata else {}

        new_cp = SyncCheckpoint(
            source_name=source.name,
            source_type=source.source_type,
            last_checkpoint=cp_value,
            last_success=now
            if sr.objects_failed == 0
            else (checkpoint.last_success if checkpoint else None),
            last_reconciliation=now
            if should_reconcile
            else (checkpoint.last_reconciliation if checkpoint else None),
            metadata=cp_metadata,
        )
        db.save_checkpoint(new_cp)

        if sr.objects_failed > 0:
            sr.status = RunStatus.DEGRADED
        else:
            sr.status = RunStatus.HEALTHY

        if progress:
            progress.finish_source(source.name, sr.status.value)

    except Exception as e:
        sr.status = RunStatus.FAILED
        sr.errors.append(str(e))
        logger.exception("Source %s failed: %s", source.name, e)

    return sr


def _fetch_and_convert(
    source: Source,
    change: DiscoveredChange,
) -> tuple[str | None, bool]:
    """Download/extract content and convert to Markdown. Thread-safe.

    Returns (body_md, is_stub).
    """
    label = change.source_key or change.title or change.source_id
    logger.info(
        "%s/%s: processing %s",
        source.source_type.value,
        source.name,
        label[:120],
    )

    body_md: str | None = None

    if change.content_text:
        body_md = change.content_text
    elif hasattr(source, "render_content") and source.render_content is not None:
        body_md = source.render_content(change)
    elif change.local_path:
        body_md = _convert_local_file(Path(change.local_path))
    elif change.content:
        body_md = change.content.decode("utf-8", errors="replace")
    elif source.source_type == SourceType.SHAREPOINT and hasattr(source, "download_file"):
        body_md = _download_and_convert(source, change)

    if not body_md:
        body_md = _make_unsupported_stub(change) if change.local_path else _make_empty_stub(change)
        logger.debug(
            "%s/%s: %s → stub",
            source.source_type.value,
            source.name,
            label[:80],
        )
        return body_md, True

    return body_md, False


def _write_and_index(
    source: Source,
    change: DiscoveredChange,
    config: ProjectConfig,
    db: StateDB,
    idx: SearchIndex,
    output_root: Path,
    body_md: str | None,
    is_stub: bool,
) -> None:
    """Write content to corpus and update DB/index. Thread-safe via _DB_WRITE_LOCK."""
    with _DB_WRITE_LOCK:
        change.metadata.pop("_raw_issue", None)

        if body_md is None:
            body_md = _make_empty_stub(change)
            is_stub = True

        label = change.source_key or change.title or change.source_id
        space = change.metadata.get("space")
        project = change.metadata.get("project")

        file_source_types = (SourceType.SHAREPOINT, SourceType.LOCAL_FOLDER, SourceType.MCP)

        output_path = build_output_path(
            source.source_type,
            source.name,
            change.source_id,
            source_key=change.source_key,
            title=change.title,
            space=space,
            project=project,
            relative_source_path=(
                (change.metadata.get("relative_path") or change.source_id)
                if source.source_type in file_source_types
                else None
            ),
            occurred_on=change.metadata.get("occurred_on") or change.metadata.get("meeting_date"),
            subpath=change.metadata.get("subpath"),
        )
        output_path = clamp_output_path(output_root, output_path)

        now = datetime.now(UTC)
        # Adapters may contribute extra provenance fields (e.g. meeting_date,
        # participants) via metadata["front_matter"]; unknown keys are ignored.
        extra_fm = {
            k: v
            for k, v in (change.metadata.get("front_matter") or {}).items()
            if k in FrontMatter.model_fields and v is not None
        }
        fm = FrontMatter(
            **extra_fm,
            source_type=source.source_type.value,
            source_name=source.name,
            source_id=change.source_id,
            title=change.title or change.source_id,
            source_url=change.source_url,
            source_key=change.source_key,
            issue_key=change.source_key if source.source_type == SourceType.JIRA else None,
            project=project,
            space=space,
            source_path=(change.source_id if source.source_type in file_source_types else None),
            status=change.metadata.get("status"),
            source_version=change.source_version,
            updated_at=change.source_updated_at,
            synced_at=now,
        )

        # ``synced_at`` is bookkeeping, not content: leaving it in the hash made every item
        # look changed on every run, so sources that re-emit a window (calendar) rewrote
        # unchanged files and file-sync clients re-uploaded them.
        stable_fm = fm.model_copy(update={"synced_at": None})
        c_hash = content_hash(wrap_with_front_matter(stable_fm, body_md))

        existing = db.get_object(source.name, change.source_id)
        if existing and existing.content_sha256 == c_hash:
            if existing.source_version != change.source_version:
                db.update_version(source.name, change.source_id, change.source_version)
            if is_stub:
                # An identical stub is not rewritten, but the attempt still counts towards
                # the retry cap (otherwise a file that cannot be converted retries forever).
                db.bump_retry(source.name, change.source_id)
            logger.debug(
                "%s/%s: %s → unchanged",
                source.source_type.value,
                source.name,
                label[:80],
            )
            return

        parts = split_large_document(fm, body_md, config.sync.large_document_chars, output_path)

        for part_fm, part_body, part_path in parts:
            part_content = wrap_with_front_matter(part_fm, part_body)
            write_corpus_file(output_root, part_path, part_content)

            idx.upsert(
                output_path=part_path,
                title=part_fm.title,
                body=part_body,
                source_type=source.source_type.value,
                source_name=source.name,
                source_key=change.source_key or "",
                source_url=change.source_url,
                updated_at=(
                    change.source_updated_at.isoformat() if change.source_updated_at else None
                ),
            )

        # The new files are in place; now drop every file of the previous version that is
        # not part of the new one (old parts, a single-file copy that has become parts or
        # vice versa, or a previous path after a rename). Never glob: names contain [ ].
        keep = {part_path for _, _, part_path in parts}
        stale = set(document_files(output_root, output_path))
        if existing and existing.output_path:
            stale.update(document_files(output_root, existing.output_path))
        for rel in sorted(stale - keep):
            remove_corpus_file(output_root, rel)
            idx.remove(rel)
        if existing and existing.output_path and existing.output_path not in keep:
            idx.remove(existing.output_path)  # exact stored form (legacy paths had "//")

        actual_output = parts[0][2] if parts else output_path

        obj = SourceObject(
            source_name=source.name,
            source_type=source.source_type,
            source_id=change.source_id,
            source_key=change.source_key,
            title=change.title,
            source_url=change.source_url,
            source_version=change.source_version,
            source_updated_at=change.source_updated_at,
            content_sha256=c_hash,
            output_path=actual_output,
            file_size=change.file_size,
            file_mtime=change.file_mtime,
            last_processed_at=now,
            last_error="stub:conversion_failed" if is_stub else None,
            retry_count=0 if not is_stub else ((existing.retry_count + 1) if existing else 1),
            sp_item_id=change.metadata.get("sp_item_id"),
        )
        db.upsert_object(obj)


def _handle_delete(
    source: Source,
    change: DiscoveredChange,
    db: StateDB,
    idx: SearchIndex,
    output_root: Path,
) -> None:
    """Process a deletion. Thread-safe via _DB_WRITE_LOCK."""
    with _DB_WRITE_LOCK:
        existing = db.get_object(source.name, change.source_id)
        if existing and existing.output_path:
            for rel in document_files(output_root, existing.output_path) or [existing.output_path]:
                remove_corpus_file(output_root, rel)
                idx.remove(rel)
            idx.remove(existing.output_path)

        db.delete_object(source.name, change.source_id)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


RECONCILE_MASS_DELETE_MIN = 100
RECONCILE_MASS_DELETE_RATIO = 0.5


def _reconcile_source(
    source: Source,
    db: StateDB,
    idx: SearchIndex,
    output_root: Path,
    *,
    force: bool = False,
) -> None:
    """Reconcile a source: find and remove deleted objects."""
    if not source.reconcile_supported():
        return
    try:
        current_ids = source.get_current_ids()
    except Exception:
        logger.error("Reconciliation failed for %s", source.name, exc_info=True)
        return

    stored_ids = db.get_all_source_ids(source.name)
    cutoff = source.retention_cutoff()
    if cutoff is not None:
        # Rolling-window sources: objects older than the window are retained, not deleted.
        retained = {
            o.source_id
            for o in db.get_objects_for_source(source.name)
            if o.source_updated_at is not None and _aware(o.source_updated_at) < cutoff
        }
        stored_ids -= retained
    deleted_ids = stored_ids - current_ids

    # A listing that "lost" most of what we hold is far more likely a broken listing
    # than a genuine clean-up; deleting on that evidence is how corpora get wiped.
    if (
        len(deleted_ids) >= RECONCILE_MASS_DELETE_MIN
        and len(deleted_ids) > RECONCILE_MASS_DELETE_RATIO * len(stored_ids)
        and not force
    ):
        logger.error(
            "Reconciliation for %s refused: %d of %d stored objects look deleted. "
            "Re-run a full sync/reconcile if that is genuine.",
            source.name,
            len(deleted_ids),
            len(stored_ids),
        )
        return

    for source_id in deleted_ids:
        logger.info("Reconciliation: deleting %s/%s", source.name, source_id)
        change = DiscoveredChange(
            source_id=source_id,
            action=ChangeAction.DELETE,
        )
        _handle_delete(source, change, db, idx, output_root)


def _convert_local_file(file_path: Path) -> str | None:
    """Convert a local file to Markdown using appropriate converter.

    PDF and Office conversions acquire a semaphore so at most 3 heavy
    conversions run at once — the remaining thread-pool threads stay free
    for fast I/O (downloads, text reads).
    """
    from workctx.normalise.convertibility import TEXT_EXTENSIONS
    from workctx.normalise.office import can_handle as office_handles
    from workctx.normalise.office import convert_office
    from workctx.normalise.pdf import can_handle as pdf_handles
    from workctx.normalise.pdf import convert_pdf

    if pdf_handles(file_path):
        with _HEAVY_CONVERSION_SEMAPHORE:
            return convert_pdf(file_path)

    if office_handles(file_path):
        with _HEAVY_CONVERSION_SEMAPHORE:
            return convert_office(file_path)

    suffix = file_path.suffix.lower()
    if suffix in TEXT_EXTENSIONS:
        try:
            return file_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    with _HEAVY_CONVERSION_SEMAPHORE:
        result = convert_office(file_path)
    if result:
        return result

    if _looks_like_text(file_path):
        try:
            return file_path.read_text(encoding="utf-8", errors="replace")
        except (OSError, UnicodeDecodeError):
            return None

    return None


def _looks_like_text(file_path: Path) -> bool:
    """Heuristic: read first 8KB and check if it looks like text."""
    try:
        with open(file_path, "rb") as f:
            chunk = f.read(8192)
        if not chunk:
            return True
        if b"\x00" in chunk:
            return False
        try:
            chunk.decode("utf-8")
            return True
        except UnicodeDecodeError:
            return False
    except OSError:
        return False


def _make_unsupported_stub(change: DiscoveredChange) -> str:
    """Create a metadata-only stub for unsupported file types."""
    path = Path(change.local_path) if change.local_path else None
    lines = [
        f"# {change.title or change.source_id}",
        "",
        "This document could not be converted to Markdown.",
        "",
        f"- **File**: {change.source_id}",
    ]
    if path:
        lines.append(f"- **Type**: {path.suffix}")
        if change.file_size:
            lines.append(f"- **Size**: {change.file_size:,} bytes")
    if change.source_url:
        lines.append(f"- **Source**: {change.source_url}")
    return "\n".join(lines)


def _make_empty_stub(change: DiscoveredChange) -> str:
    """Create a minimal stub for pages with no retrievable content."""
    lines = [
        f"# {change.title or change.source_id}",
        "",
        "*This page had no retrievable content (restricted, draft, or empty).*",
        "",
    ]
    if change.source_url:
        lines.append(f"- **Source**: [{change.source_url}]({change.source_url})")
    if change.source_key:
        lines.append(f"- **Key**: {change.source_key}")
    return "\n".join(lines)


def _download_and_convert(source: Source, change: DiscoveredChange) -> str | None:
    """Download a file from SharePoint web source and convert to Markdown."""
    tmp_path = source.download_file(change.source_id)
    if not tmp_path:
        return None
    try:
        return _convert_local_file(tmp_path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)


def _should_reconcile(checkpoint: SyncCheckpoint | None, days: int) -> bool:
    if not checkpoint or not checkpoint.last_reconciliation:
        return True
    elapsed = (datetime.now(UTC) - checkpoint.last_reconciliation).days
    return elapsed >= days
