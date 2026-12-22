"""Detect and repair *drift*: indexed documents whose files are gone from disk.

The state DB lives outside the (usually cloud-synced) output folder, so the two can
disagree: the cloud client resets or restores the folder, a user deletes files, a disk is
swapped. Incremental discovery only looks at what changed at the source, so on its own it
never rebuilds a file that vanished locally and the corpus silently stays incomplete
(incident of Oct 2026: ~26k of ~30k files missing while the DB said everything was synced).

Every sync therefore checks the disk first and marks rows whose files are missing so that
the normal discovery path fetches and writes them again. The check is repeated every run,
so a document that fails to rebuild is retried until it succeeds.
"""

from __future__ import annotations

import logging
import os
import posixpath
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from workctx.corpus import document_matcher

if TYPE_CHECKING:
    from workctx.config import ProjectConfig
    from workctx.models import SourceObject
    from workctx.state import StateDB

logger = logging.getLogger(__name__)

MISSING_OUTPUT_ERROR = "missing:output_file"


def find_missing_outputs(output_root: Path, objects: Iterable[SourceObject]) -> list[SourceObject]:
    """Objects none of whose corpus files exist under ``output_root``.

    Each directory is listed once. Only "does not exist" counts as missing: any other
    filesystem error (a busy cloud folder answers EDEADLK/ETIMEDOUT) means *unknown*, and
    unknown is treated as present so a flaky mount can never trigger a mass re-download.
    """
    by_dir: dict[str, list[tuple[SourceObject, Callable[[str], bool]]]] = defaultdict(list)
    for o in objects:
        if not o.output_path:
            continue
        parent, is_member = document_matcher(o.output_path)
        by_dir[parent].append((o, is_member))

    missing: list[SourceObject] = []
    unreadable = 0
    for parent, entries in by_dir.items():
        try:
            names = os.listdir(output_root / parent if parent else output_root)
        except (FileNotFoundError, NotADirectoryError):
            missing.extend(o for o, _ in entries)
            continue
        except OSError as exc:
            unreadable += len(entries)
            logger.debug("Cannot list %s (%s); not treating its files as missing", parent, exc)
            continue
        missing.extend(o for o, is_member in entries if not any(is_member(n) for n in names))
    if unreadable:
        logger.warning(
            "Drift check: %d document(s) in unreadable folders were not checked", unreadable
        )
    return missing


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _split_by_window(
    missing: list[SourceObject], cutoff: datetime | None
) -> tuple[list[SourceObject], list[SourceObject]]:
    """``(repairable, retained)``: ``retained`` rows are older than the source's window.

    Rolling-window sources (mail, calendar, Slack, Teams chats) only ever read the last
    ``since_days``; a digest that has aged out of the window and lost its file can never be
    rebuilt, so flagging it would make every sync (and the daemon's drift check) chase it
    forever - for Slack that meant a full thread crawl, throttled for minutes, every run.
    A row without a date is never assumed to be old.
    """
    if cutoff is None:
        return missing, []
    cutoff = _aware(cutoff)
    repairable: list[SourceObject] = []
    retained: list[SourceObject] = []
    for o in missing:
        old = o.source_updated_at is not None and _aware(o.source_updated_at) < cutoff
        (retained if old else repairable).append(o)
    return repairable, retained


def repair_drift(
    source_name: str,
    db: StateDB,
    output_root: Path,
    *,
    dry_run: bool = False,
    cutoff: datetime | None = None,
) -> int:
    """Mark every document of ``source_name`` whose file is missing for re-fetching.

    Returns how many can be repaired. With ``dry_run`` the DB is left untouched. Documents
    older than ``cutoff`` (the source's rolling window) are left alone - see
    :func:`_split_by_window` - and any "missing" flag an older version put on them is cleared.
    """
    missing = find_missing_outputs(output_root, db.get_objects_for_source(source_name))
    repairable, retained = _split_by_window(missing, cutoff)
    if retained:
        logger.info(
            "%s: %d older document(s) are missing on disk but fall outside the sync window, "
            "so they cannot be rebuilt and are left alone",
            source_name,
            len(retained),
        )
        if not dry_run:
            db.clear_missing_flag(source_name, [o.source_id for o in retained])
    if not repairable:
        return 0
    sample = posixpath.basename(repairable[0].output_path or "")
    logger.warning(
        "%s: %d indexed file(s) are missing on disk (e.g. %s) — %s",
        source_name,
        len(repairable),
        sample[:80],
        "would be re-fetched" if dry_run else "re-fetching them from the source",
    )
    if not dry_run:
        db.mark_for_refetch(source_name, [o.source_id for o in repairable])
    return len(repairable)


def retention_cutoffs(config: ProjectConfig) -> dict[str, datetime]:
    """``{source_name: oldest instant the source still reads}`` for rolling-window sources.

    Mirrors each adapter's ``retention_cutoff()`` from configuration alone, so callers that
    have no adapters (``workctx verify``, the daemon's drift check) see the same windows.
    """
    now = datetime.now(UTC)
    src = config.sources
    cutoffs: dict[str, datetime] = {}
    for mail in src.mail:
        cutoffs[mail.name] = now - timedelta(days=mail.since_days)
    for cal in src.calendar:
        cutoffs[cal.name] = now - timedelta(days=cal.past_days)
    for slack in src.slack:
        cutoffs[slack.name] = now - timedelta(days=slack.since_days)
    for chat in src.teams_chat:
        cutoffs[chat.name] = now - timedelta(days=chat.since_days)
    for tx in src.transcripts:
        if tx.since_days:
            cutoffs[tx.name] = now - timedelta(days=tx.since_days)
    return cutoffs


def drift_report(
    db: StateDB,
    output_root: Path,
    cutoffs: Mapping[str, datetime | None] | None = None,
) -> dict[str, tuple[int, int]]:
    """``{source_name: (indexed_documents, missing_on_disk)}`` — read-only.

    With ``cutoffs`` (see :func:`retention_cutoffs`), documents that fell out of a
    rolling-window source's window are not counted as missing: nothing can repair them.
    """
    names = [
        r["source_name"]
        for r in db.conn.execute("SELECT DISTINCT source_name FROM source_objects ORDER BY 1")
    ]
    report: dict[str, tuple[int, int]] = {}
    for name in names:
        objects = db.get_objects_for_source(name)
        missing = find_missing_outputs(output_root, objects)
        repairable, _retained = _split_by_window(missing, (cutoffs or {}).get(name))
        report[name] = (len(objects), len(repairable))
    return report
