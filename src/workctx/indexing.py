"""SQLite FTS5 full-text search indexing."""

from __future__ import annotations

import logging
import re
import sqlite3
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

MAX_INDEX_BODY_CHARS = 400_000
"""Per-document cap on indexed body text.

Sized above ``sync.large_document_chars`` (300k default, the split threshold) so
every part of a long document - e.g. a multi-hour meeting transcript - is fully
searchable rather than only its first few pages.
"""

FTS_CREATE = """
CREATE VIRTUAL TABLE IF NOT EXISTS fts_index USING fts5(
    title,
    body,
    source_type,
    source_name,
    source_key,
    source_url,
    output_path,
    updated_at
)
"""


BM25_WEIGHTS = "8.0, 1.0, 1.0, 1.0, 10.0, 0.5, 2.0, 0.0"
"""bm25 weight per ``fts_index`` column (title, body, source_type, source_name, source_key,
source_url, output_path, updated_at): a hit in the title / issue key beats one in a body."""


PRUNE_MIN_GUARD = 100
PRUNE_MAX_RATIO = 0.25
"""``prune_missing`` refuses to remove more than this share (once above the minimum)."""


PATH_MAP_CREATE = """
CREATE TABLE IF NOT EXISTS fts_paths (
    output_path TEXT PRIMARY KEY,
    fts_rowid INTEGER NOT NULL
)
"""


class SearchIndex:
    """SQLite FTS5 search index over the normalised corpus.

    FTS5 cannot index a column, so ``WHERE output_path = ?`` on ``fts_index`` scans the
    whole index (~5 s at 30k documents). ``fts_paths`` maps each output path to its FTS
    rowid so replacing, removing and renaming a document address it by rowid instead.
    """

    def __init__(self, db_path: Path) -> None:
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._ensure_table()
        self._ensure_path_map()

    def _ensure_table(self) -> None:
        # Look in the catalogue: COUNT(*) on an FTS5 table scans the whole index (~20 s at 40k
        # documents), and this runs every time the index is opened.
        exists = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'fts_index'"
        ).fetchone()
        if not exists:
            self.conn.execute(FTS_CREATE)
            self.conn.commit()

    def _ensure_path_map(self) -> None:
        """Create the path map, and (re)build it when it disagrees with the index.

        Runs once for databases created before the map existed, and again only if the two
        ever diverge (e.g. a crash mid-update). Historical duplicate paths are collapsed,
        keeping the newest row, which is what ``upsert`` always intended.
        """
        self.conn.execute(PATH_MAP_CREATE)
        indexed = self._indexed_count()
        mapped = self.conn.execute("SELECT COUNT(*) FROM fts_paths").fetchone()[0]
        if indexed == mapped:
            self.conn.commit()
            return

        logger.info("Rebuilding FTS path map (%d indexed, %d mapped)", indexed, mapped)
        latest: dict[str, int] = {}
        superseded: list[int] = []
        for rowid, path in self.conn.execute(
            "SELECT rowid, output_path FROM fts_index ORDER BY rowid"
        ):
            if path in latest:
                superseded.append(latest[path])
            latest[path] = rowid
        for rowid in superseded:
            self.conn.execute("DELETE FROM fts_index WHERE rowid = ?", (rowid,))
        self.conn.execute("DELETE FROM fts_paths")
        self.conn.executemany("INSERT INTO fts_paths VALUES (?, ?)", latest.items())
        self.conn.commit()

    def _indexed_count(self) -> int:
        """Number of indexed documents, from the (small) docsize table when there is one."""
        try:
            return int(self.conn.execute("SELECT COUNT(*) FROM fts_index_docsize").fetchone()[0])
        except sqlite3.OperationalError:
            return int(self.conn.execute("SELECT COUNT(*) FROM fts_index").fetchone()[0])

    def _rowid_of(self, output_path: str) -> int | None:
        row = self.conn.execute(
            "SELECT fts_rowid FROM fts_paths WHERE output_path = ?", (output_path,)
        ).fetchone()
        return int(row[0]) if row else None

    def _drop(self, output_path: str) -> None:
        """Remove ``output_path`` from the index and the map (no commit)."""
        rowid = self._rowid_of(output_path)
        if rowid is not None:
            self.conn.execute("DELETE FROM fts_index WHERE rowid = ?", (rowid,))
            self.conn.execute("DELETE FROM fts_paths WHERE output_path = ?", (output_path,))

    def close(self) -> None:
        self.conn.close()

    def upsert(
        self,
        output_path: str,
        title: str,
        body: str,
        source_type: str,
        source_name: str,
        source_key: str | None,
        source_url: str | None,
        updated_at: str | None,
    ) -> None:
        """Insert or replace a document in the FTS index."""
        self._drop(output_path)
        cur = self.conn.execute(
            """
            INSERT INTO fts_index
            (title, body, source_type, source_name, source_key, source_url, output_path, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                title or "",
                body[:MAX_INDEX_BODY_CHARS],
                source_type,
                source_name,
                source_key or "",
                source_url or "",
                output_path,
                updated_at or "",
            ),
        )
        self.conn.execute(
            "INSERT OR REPLACE INTO fts_paths VALUES (?, ?)", (output_path, cur.lastrowid)
        )
        self.conn.commit()

    def remove(self, output_path: str) -> None:
        self._drop(output_path)
        self.conn.commit()

    def rename(self, old_path: str, new_path: str) -> None:
        """Re-point an indexed document at a moved corpus file (body is untouched)."""
        rowid = self._rowid_of(old_path)
        if rowid is None or old_path == new_path:
            return
        self._drop(new_path)  # the moved document replaces whatever sat at the destination
        self.conn.execute("UPDATE fts_index SET output_path = ? WHERE rowid = ?", (new_path, rowid))
        self.conn.execute(
            "UPDATE fts_paths SET output_path = ? WHERE output_path = ?", (new_path, old_path)
        )
        self.conn.commit()

    def search(
        self,
        query: str,
        limit: int = 10,
        *,
        source_type: str | None = None,
    ) -> list[dict[str, Any]]:
        """Search the FTS index, best matches first.

        Every word must match; when that finds nothing and the query has several words
        (typically a natural-language question) it is retried as "any word", so an agent
        asking a long question still gets the closest documents instead of nothing. A match
        in the title or issue key outranks one deep in a body. ``source_type`` restricts
        the search to one kind of source (``slack``, ``teams_chat``, ``jira`` ...).
        """
        queries = [_sanitise_fts_query(query)]
        loose = _sanitise_fts_query(query, match_any=True)
        if loose != queries[0]:
            queries.append(loose)
        for fts_query in queries:
            rows = self._run_search(fts_query, limit, source_type)
            if rows:
                return rows
        return []

    def _run_search(
        self, fts_query: str, limit: int, source_type: str | None
    ) -> list[dict[str, Any]]:
        sql = f"""
            SELECT output_path, title, source_type, source_name,
                   source_key, source_url, updated_at,
                   snippet(fts_index, -1, '>>>', '<<<', '...', 48) AS snippet
            FROM fts_index
            WHERE fts_index MATCH ?
            {"AND source_type = ?" if source_type else ""}
            ORDER BY bm25(fts_index, {BM25_WEIGHTS})
            LIMIT ?
        """
        params: list[Any] = [fts_query]
        if source_type:
            params.append(source_type)
        params.append(limit)
        try:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]
        except sqlite3.OperationalError:
            logger.warning("FTS query failed: %s", fts_query, exc_info=True)
            return []

    def check(self) -> dict[str, int]:
        """Cheap consistency figures: indexed documents, mapped paths, orphans each way."""
        indexed = self._indexed_count()
        mapped = self.conn.execute("SELECT COUNT(*) FROM fts_paths").fetchone()[0]
        unmapped = self.conn.execute(
            "SELECT COUNT(*) FROM fts_index_docsize"
            " WHERE id NOT IN (SELECT fts_rowid FROM fts_paths)"
        ).fetchone()[0]
        dangling = self.conn.execute(
            "SELECT COUNT(*) FROM fts_paths"
            " WHERE fts_rowid NOT IN (SELECT id FROM fts_index_docsize)"
        ).fetchone()[0]
        return {"indexed": indexed, "mapped": mapped, "unmapped": unmapped, "dangling": dangling}

    def prune_missing(self, output_root: Path) -> int:
        """Drop index rows whose Markdown file is no longer on disk; returns how many.

        A search hit that points at a file an agent cannot open is worse than no hit. If a
        document is rebuilt later, the sync indexes it again. Refuses to act when most of
        the corpus looks missing (an unmounted or offline cloud folder) and leaves any row
        it cannot positively confirm as absent.
        """
        rows = self.conn.execute("SELECT output_path FROM fts_paths").fetchall()
        gone: list[str] = []
        for row in rows:
            rel = row[0]
            try:
                if not (output_root / rel).exists():
                    gone.append(rel)
            except OSError:
                continue  # cloud folder busy: not proof of absence
        if (
            len(gone) >= PRUNE_MIN_GUARD
            and len(gone) > PRUNE_MAX_RATIO * len(rows)
            and output_root.exists()
        ):
            logger.error(
                "Not pruning the search index: %d of %d files look missing (is %s available?)",
                len(gone),
                len(rows),
                output_root,
            )
            return 0
        if len(gone) == len(rows) and rows:
            return 0  # nothing at all is present: the folder is almost certainly offline
        for rel in gone:
            self._drop(rel)
        self.conn.commit()
        if gone:
            logger.info("Removed %d search-index entries whose files are gone", len(gone))
        return len(gone)

    def integrity_ok(self) -> bool:
        """Run FTS5's own integrity check (the index structure agrees with its content)."""
        try:
            self.conn.execute("INSERT INTO fts_index(fts_index) VALUES('integrity-check')")
        except sqlite3.DatabaseError:
            return False
        return True

    def rebuild_from_corpus(self, output_root: Path) -> int:
        """Rebuild the entire FTS index from corpus Markdown files."""
        self.conn.execute("DELETE FROM fts_index")
        self.conn.execute("DELETE FROM fts_paths")

        count = 0
        for md_file in output_root.rglob("*.md"):
            rel_path = md_file.relative_to(output_root).as_posix()
            if any(part.startswith(".") or part == "node_modules" for part in rel_path.split("/")):
                continue  # tooling folders (.git, node_modules ...) are not corpus documents
            if rel_path.startswith(("_meta/", "_mcp/")) or rel_path in (
                "CONTEXT.md",
                "AGENTS.md",
                "CLAUDE.md",
                "README.md",
                "CHATGPT_INSTRUCTIONS.md",
                "PROJECT_BRIEF.md",
            ):
                continue

            text = md_file.read_text(encoding="utf-8", errors="replace")
            front_matter, body = _split_front_matter(text)

            cur = self.conn.execute(
                """
                INSERT INTO fts_index
                (title, body, source_type, source_name,
                 source_key, source_url, output_path, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    front_matter.get("title", md_file.stem),
                    body[:MAX_INDEX_BODY_CHARS],
                    front_matter.get("source_type", ""),
                    front_matter.get("source_name", ""),
                    front_matter.get("source_key", front_matter.get("issue_key", "")),
                    front_matter.get("source_url", ""),
                    rel_path,
                    front_matter.get("updated_at", ""),
                ),
            )
            self.conn.execute(
                "INSERT OR REPLACE INTO fts_paths VALUES (?, ?)", (rel_path, cur.lastrowid)
            )
            count += 1

        self.conn.commit()
        logger.info("FTS index rebuilt: %d documents", count)
        return count


_OPERATORS = {"AND", "OR", "NOT"}
_STOPWORDS = frozenset(
    (
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "did",
        "do",
        "does",
        "for",
        "from",
        "how",
        "i",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "our",
        "that",
        "the",
        "this",
        "to",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "with",
        "about",
    )
)
_QUERY_TOKEN_RE = re.compile(r'"([^"]*)"|(\S+)')


def _sanitise_fts_query(query: str, *, match_any: bool = False) -> str:
    """Turn what a person (or agent) typed into a safe FTS5 MATCH expression.

    Every word is quoted, so ``HOTE-1570``, ``file_name.py`` or ``C++`` can never be read as
    FTS5 syntax (an unquoted ``HOTE-1570`` is a column filter and raises an error). A
    "quoted phrase" stays a phrase, a trailing ``*`` keeps its prefix meaning, and an
    upper-case ``AND`` / ``OR`` / ``NOT`` between words is honoured. By default every word
    must match; ``match_any`` joins the words with OR instead (dropping filler words).
    """
    terms: list[str] = []  # quoted FTS5 terms and, between them, operators
    for match in _QUERY_TOKEN_RE.finditer(query or ""):
        phrase, word = match.group(1), match.group(2)
        if phrase is not None:
            text = " ".join(re.findall(r"\w+", phrase))
            if text:
                terms.append(f'"{text}"')
            continue
        if word in _OPERATORS:
            terms.append(word)
            continue
        pieces = re.findall(r"\w+", word)
        if not pieces:
            continue
        quoted = '"' + " ".join(pieces) + '"'
        terms.append(quoted + "*" if word.endswith("*") else quoted)

    # Drop operators that cannot work (leading/trailing/doubled) rather than fail the search.
    cleaned: list[str] = []
    for term in terms:
        if term in _OPERATORS and (not cleaned or cleaned[-1] in _OPERATORS):
            continue
        cleaned.append(term)
    while cleaned and cleaned[-1] in _OPERATORS:
        cleaned.pop()
    if not cleaned:
        return '""'

    if match_any:
        words = [t for t in cleaned if t not in _OPERATORS]
        keep = [t for t in words if t.strip('"*').lower() not in _STOPWORDS] or words
        return " OR ".join(keep)
    return " ".join(cleaned)


def _split_front_matter(text: str) -> tuple[dict[str, str], str]:
    """Split YAML front matter from Markdown body."""
    if not text.startswith("---"):
        return {}, text

    end = text.find("\n---", 3)
    if end == -1:
        return {}, text

    fm_text = text[3:end].strip()
    body = text[end + 4 :].strip()

    fm: dict[str, str] = {}
    for line in fm_text.split("\n"):
        if ":" in line:
            key, _, val = line.partition(":")
            fm[key.strip()] = val.strip().strip('"')

    return fm, body
