"""Tests for FTS5 search indexing."""

import re

import pytest

from workctx.indexing import SearchIndex


@pytest.fixture
def index(tmp_path):
    idx = SearchIndex(tmp_path / "test.sqlite")
    yield idx
    idx.close()


def test_upsert_and_search(index):
    index.upsert(
        output_path="jira/test/TEST-1.md",
        title="Implement supplier onboarding",
        body="This issue covers the supplier onboarding flow including validation and approval.",
        source_type="jira",
        source_name="test-jira",
        source_key="TEST-1",
        source_url="https://test.atlassian.net/browse/TEST-1",
        updated_at="2026-09-01",
    )

    results = index.search("supplier onboarding")
    assert len(results) == 1
    assert results[0]["output_path"] == "jira/test/TEST-1.md"
    assert results[0]["title"] == "Implement supplier onboarding"


def test_search_no_results(index):
    results = index.search("nonexistent term xyz")
    assert len(results) == 0


def test_upsert_replaces(index):
    index.upsert(
        output_path="test.md",
        title="Original",
        body="original body",
        source_type="test",
        source_name="test",
        source_key=None,
        source_url=None,
        updated_at=None,
    )
    index.upsert(
        output_path="test.md",
        title="Updated",
        body="updated body",
        source_type="test",
        source_name="test",
        source_key=None,
        source_url=None,
        updated_at=None,
    )

    results = index.search("original")
    assert len(results) == 0

    results = index.search("updated")
    assert len(results) == 1
    assert results[0]["title"] == "Updated"


def test_remove(index):
    index.upsert(
        output_path="to-delete.md",
        title="Delete Me",
        body="will be removed",
        source_type="test",
        source_name="test",
        source_key=None,
        source_url=None,
        updated_at=None,
    )
    results = index.search("removed")
    assert len(results) == 1

    index.remove("to-delete.md")
    results = index.search("removed")
    assert len(results) == 0


def test_multiple_results(index):
    for i in range(5):
        index.upsert(
            output_path=f"doc-{i}.md",
            title=f"Architecture document {i}",
            body=f"Architecture details for component {i}",
            source_type="confluence",
            source_name="wiki",
            source_key=None,
            source_url=None,
            updated_at=None,
        )

    results = index.search("architecture", limit=3)
    assert len(results) == 3

    results = index.search("architecture", limit=10)
    assert len(results) == 5


def test_rebuild_from_corpus(index, tmp_path):
    corpus_dir = tmp_path / "corpus"
    corpus_dir.mkdir()

    (corpus_dir / "test.md").write_text(
        "---\ntitle: Test Document\nsource_type: test\nsource_name: s\n"
        "---\n\n# Test\n\nBody text here"
    )
    (corpus_dir / "CONTEXT.md").write_text("Should be skipped")
    meta = corpus_dir / "_meta"
    meta.mkdir()
    (meta / "INDEX.md").write_text("Should also be skipped")

    count = index.rebuild_from_corpus(corpus_dir)
    assert count == 1

    results = index.search("Body text")
    assert len(results) == 1


# ------------------------------------------------- path map (no full-index scans)
#
# FTS5 cannot index a column, so ``DELETE ... WHERE output_path = ?`` scanned the whole
# index: ~5 s per document at 30k documents, i.e. a 27k-document repair would take days.


def _doc(index, path, body="alpha beta"):
    index.upsert(
        output_path=path,
        title=path,
        body=body,
        source_type="jira",
        source_name="s",
        source_key=None,
        source_url=None,
        updated_at=None,
    )


def _consistent(index) -> bool:
    fts = {r[0]: r[1] for r in index.conn.execute("SELECT output_path, rowid FROM fts_index")}
    mapped = {
        r[0]: r[1] for r in index.conn.execute("SELECT output_path, fts_rowid FROM fts_paths")
    }
    return fts == mapped


def test_no_statement_filters_the_fts_table_by_path(index):
    """Behavioural guard: any WHERE on the FTS ``output_path`` column is a full scan."""
    seen: list[str] = []
    index.conn.set_trace_callback(seen.append)
    _doc(index, "a.md")
    _doc(index, "a.md", body="changed")
    index.rename("a.md", "b.md")
    index.remove("b.md")
    index.remove("never-existed.md")
    offenders = [
        s
        for s in seen
        if "fts_index" in s and "fts_paths" not in s and re.search(r"WHERE\s+output_path", s)
    ]
    assert offenders == []


def test_map_follows_upsert_rename_remove(index):
    _doc(index, "a.md")
    _doc(index, "b.md")
    _doc(index, "a.md", body="new text gamma")  # replace, not duplicate
    assert _consistent(index)
    assert index.conn.execute("SELECT COUNT(*) FROM fts_index").fetchone()[0] == 2
    assert [r["output_path"] for r in index.search("gamma")] == ["a.md"]

    index.rename("a.md", "c.md")
    assert _consistent(index)
    assert [r["output_path"] for r in index.search("gamma")] == ["c.md"]

    index.remove("c.md")
    index.remove("c.md")  # idempotent
    assert _consistent(index)
    assert index.search("gamma") == []


def test_rename_over_an_existing_path_keeps_one_row(index):
    _doc(index, "a.md", body="from a")
    _doc(index, "b.md", body="from b")
    index.rename("a.md", "b.md")
    assert _consistent(index)
    assert index.conn.execute("SELECT COUNT(*) FROM fts_index").fetchone()[0] == 1
    assert [r["output_path"] for r in index.search("from")] == ["b.md"]


def test_existing_database_without_a_map_is_upgraded_and_deduplicated(tmp_path):
    import sqlite3

    from workctx.indexing import FTS_CREATE, SearchIndex

    db = tmp_path / "old.sqlite"
    con = sqlite3.connect(db)
    con.execute(FTS_CREATE)
    for path, body in (("a.md", "old a"), ("b.md", "bee"), ("a.md", "newer duplicate a")):
        con.execute(
            "INSERT INTO fts_index (title, body, source_type, source_name, source_key,"
            " source_url, output_path, updated_at) VALUES ('t', ?, '', '', '', '', ?, '')",
            (body, path),
        )
    con.commit()
    con.close()

    idx = SearchIndex(db)
    try:
        assert _consistent(idx)
        assert idx.conn.execute("SELECT COUNT(*) FROM fts_index").fetchone()[0] == 2
        assert [r["output_path"] for r in idx.search("duplicate")] == ["a.md"]  # newest kept
        idx.remove("a.md")
        assert [r["output_path"] for r in idx.search("bee")] == ["b.md"]
    finally:
        idx.close()


def test_map_is_rebuilt_if_it_ever_disagrees_with_the_index(tmp_path):
    from workctx.indexing import SearchIndex

    idx = SearchIndex(tmp_path / "s.sqlite")
    _doc(idx, "a.md")
    _doc(idx, "b.md")
    idx.conn.execute("DELETE FROM fts_paths WHERE output_path = 'b.md'")  # simulated crash
    idx.conn.commit()
    idx.close()

    again = SearchIndex(tmp_path / "s.sqlite")
    try:
        assert _consistent(again)
    finally:
        again.close()


def test_rebuild_from_corpus_resets_the_map(index, tmp_path):
    _doc(index, "stale.md")
    (tmp_path / "x").mkdir()
    (tmp_path / "x" / "doc.md").write_text("---\ntitle: T\n---\nbody text\n")
    index.rebuild_from_corpus(tmp_path)
    assert _consistent(index)
    assert [r[0] for r in index.conn.execute("SELECT output_path FROM fts_paths")] == ["x/doc.md"]


# ------------------------------------------------------------- query handling for agents
#
# What an agent types is not FTS5 syntax: ``HOTE-1570`` used to be read as a column filter
# and fail, and any query containing "or" inside a word ("workflow") skipped quoting.


def _doc2(index, path, title="", body="", key=None, source_type="jira"):
    index.upsert(
        output_path=path,
        title=title,
        body=body,
        source_type=source_type,
        source_name="s",
        source_key=key,
        source_url=None,
        updated_at=None,
    )


def test_an_issue_key_is_found_by_its_key(index):
    _doc2(index, "jira/HOTE-1570.md", "Salford contractual agreements", "text", key="HOTE-1570")
    _doc2(index, "jira/HOTE-1571.md", "Something else", "text", key="HOTE-1571")
    assert [r["output_path"] for r in index.search("HOTE-1570")] == ["jira/HOTE-1570.md"]
    assert [r["output_path"] for r in index.search("hote-1571")] == ["jira/HOTE-1571.md"]


def test_words_containing_operator_letters_are_not_treated_as_operators(index):
    _doc2(index, "a.md", "Workflow", "the rollout workflow for ordering kits")
    assert [r["output_path"] for r in index.search("workflow ordering")] == ["a.md"]
    assert [r["output_path"] for r in index.search("workflow ordering-kits")] == ["a.md"]


@pytest.mark.parametrize(
    "query",
    [
        '"',
        '"unterminated phrase',
        "(",
        ")",
        "*",
        "NOT",
        "AND OR",
        "a:b",
        "C++",
        "-x",
        "x -",
        "^",
        "''",
    ],
)
def test_hostile_or_malformed_queries_never_raise(index, query):
    _doc2(index, "a.md", "Alpha", "alpha beta")
    assert isinstance(index.search(query), list)


def test_phrase_prefix_and_explicit_operators(index):
    _doc2(index, "a.md", "A", "home test kit ordering")
    _doc2(index, "b.md", "B", "test home kit")
    _doc2(index, "c.md", "C", "prescription service")
    assert [r["output_path"] for r in index.search('"home test"')] == ["a.md"]
    assert [r["output_path"] for r in index.search("prescri*")] == ["c.md"]
    assert {r["output_path"] for r in index.search("kit AND home")} == {"a.md", "b.md"}
    assert {r["output_path"] for r in index.search("ordering OR prescription")} == {"a.md", "c.md"}
    assert [r["output_path"] for r in index.search("kit NOT ordering")] == ["b.md"]
    assert {r["output_path"] for r in index.search("OR kit")} == {"a.md", "b.md"}  # stray operator


def test_a_long_question_falls_back_to_any_word(index):
    _doc2(index, "a.md", "Launch plan", "the DDTX launch checklist")
    hits = index.search("which chat discussed the DDTX launch last week")
    assert [r["output_path"] for r in hits] == ["a.md"]


def test_all_words_beats_some_words(index):
    _doc2(index, "both.md", "Both", "supplier onboarding flow")
    _doc2(index, "one.md", "One", "supplier only")
    assert [r["output_path"] for r in index.search("supplier onboarding")] == ["both.md"]


def test_title_and_key_matches_outrank_body_mentions(index):
    _doc2(index, "body.md", "Meeting notes", "we talked about migration " * 5)
    _doc2(index, "title.md", "Migration plan", "short text")
    _doc2(index, "key.md", "Other", "short text", key="migration")
    ranked = [r["output_path"] for r in index.search("migration")]
    assert ranked.index("title.md") < ranked.index("body.md")
    assert ranked.index("key.md") < ranked.index("body.md")


def test_search_can_be_limited_to_one_source_type(index):
    _doc2(index, "j.md", "Alpha", "shared word", source_type="jira")
    _doc2(index, "s.md", "Alpha", "shared word", source_type="slack")
    _doc2(index, "t.md", "Alpha", "shared word", source_type="teams_chat")
    assert [r["output_path"] for r in index.search("shared", source_type="teams_chat")] == ["t.md"]
    assert len(index.search("shared")) == 3


def test_snippet_is_given_for_a_title_only_match(index):
    _doc2(index, "a.md", "Zebracrossing", "unrelated body text")
    (hit,) = index.search("zebracrossing")
    assert "Zebracrossing" in hit["snippet"] or "zebracrossing" in hit["snippet"].lower()


# -------------------------------------------------------------------- index health


def test_check_reports_a_consistent_index(index):
    _doc2(index, "a.md", "A", "x")
    _doc2(index, "b.md", "B", "y")
    assert index.check() == {"indexed": 2, "mapped": 2, "unmapped": 0, "dangling": 0}
    assert index.integrity_ok()


def test_check_spots_rows_the_path_map_does_not_know(index):
    _doc2(index, "a.md", "A", "x")
    index.conn.execute("DELETE FROM fts_paths")
    index.conn.commit()
    assert index.check()["unmapped"] == 1


def test_opening_does_not_scan_the_index(tmp_path):
    """COUNT(*) over an FTS5 table is a full scan (~20 s at 40k documents)."""
    path = tmp_path / "w.sqlite"
    SearchIndex(path).close()
    seen: list[str] = []
    idx = SearchIndex.__new__(SearchIndex)
    import sqlite3

    idx.conn = sqlite3.connect(str(path))
    idx.conn.row_factory = sqlite3.Row
    idx.conn.set_trace_callback(seen.append)
    idx._ensure_table()
    idx._ensure_path_map()
    assert not [s for s in seen if re.search(r"COUNT\(\*\) FROM fts_index\b(?!_)", s)]


def test_prune_missing_drops_only_rows_whose_file_is_gone(index, tmp_path):
    root = tmp_path / "corpus"
    root.mkdir()
    (root / "here.md").write_text("x")
    _doc2(index, "here.md", "Here", "findme")
    _doc2(index, "gone.md", "Gone", "findme")
    assert index.prune_missing(root) == 1
    assert [r["output_path"] for r in index.search("findme")] == ["here.md"]
    assert index.prune_missing(root) == 0
    assert _consistent(index)


def test_prune_missing_refuses_when_the_folder_looks_offline(index, tmp_path):
    root = tmp_path / "corpus"
    root.mkdir()
    (root / "d0.md").write_text("x")
    for i in range(150):
        _doc2(index, f"d{i}.md", f"D{i}", "findme")
    # 149 of 150 files "missing": that is an unavailable folder, not a clean-up.
    assert index.prune_missing(root) == 0
    assert len(index.search("findme", limit=500)) == 150
    # A wholly empty folder is treated the same way.
    (root / "d0.md").unlink()
    assert index.prune_missing(root) == 0


def test_rebuild_skips_tooling_folders(index, tmp_path):
    root = tmp_path / "corpus"
    (root / "jira").mkdir(parents=True)
    (root / ".work" / "node_modules" / "pkg").mkdir(parents=True)
    (root / "jira" / "a.md").write_text("---\ntitle: A\n---\n\nneedle")
    (root / ".work" / "node_modules" / "pkg" / "readme.md").write_text("needle")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "r.md").write_text("needle")
    assert index.rebuild_from_corpus(root) == 1
