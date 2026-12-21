"""End to end: agent answers → sync → corpus (and what must *not* be ingested)."""

from __future__ import annotations

import os
import time

from tests.mcp_helpers import answer, doc, make_config, mcp_source
from workctx.indexing import SearchIndex
from workctx.mcp.protocol import RequestStatus
from workctx.mcp.workspace import McpWorkspace
from workctx.models import RunStatus
from workctx.state import StateDB
from workctx.sync import run_reconciliation, run_sync


def sync(cfg, **kw):
    return run_sync(cfg, run_id="t", quiet=True, **kw)


def corpus(cfg, rel=""):
    return cfg.output_root_path / "mcp" / "figma" / rel


def setup(tmp_path, docs=None, **kw):
    cfg = make_config(tmp_path, **kw)
    ws = McpWorkspace(cfg)
    ws.tick()
    answer(ws, "figma", "design-system", docs if docs is not None else {"buttons.md": doc()})
    return cfg, ws


class TestIngestion:
    def test_delivered_documents_land_in_the_corpus_with_provenance(self, tmp_path):
        cfg, _ws = setup(
            tmp_path, {"buttons.md": doc(), "tokens/colour.md": doc("Colour", "Blue.", "c")}
        )
        result = sync(cfg)
        assert result.aggregate_status() is RunStatus.HEALTHY
        sr = result.source_results[0]
        assert (sr.objects_added, sr.objects_failed) == (2, 0)

        written = corpus(cfg, "design-system/buttons.md")
        text = written.read_text()
        assert text.startswith("---\n")
        for needle in (
            "source_type: mcp",
            "source_name: figma",
            "source_id: design-system/buttons.md",
            "title: Buttons",
            'source_url: "https://example.test/buttons"',
            "mcp_request: design-system",
            "mcp_tool: get_design_context",
            'retrieved_at: "2026-01-31T09:30:00Z"',
        ):
            assert needle in text, needle
        assert "Primary and secondary." in text
        assert corpus(cfg, "design-system/tokens/colour.md").exists()

    def test_retrieved_at_is_stamped_by_the_daemon_not_trusted_from_the_agent(self, tmp_path):
        future = doc().replace("2026-01-31T09:30:00Z", "2999-01-01T00:00:00Z")
        bare = "---\ntitle: Bare\nsource_url: https://example.test/bare\n---\n\nNo clock here."
        cfg, ws = setup(tmp_path, {"future.md": future, "bare.md": bare})
        sync(cfg)
        answered = ws.load_record("figma", "design-system").settled_at.strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        for name in ("future.md", "bare.md"):
            text = corpus(cfg, f"design-system/{name}").read_text()
            assert f'retrieved_at: "{answered}"' in text, name
        assert "2999" not in corpus(cfg, "design-system/future.md").read_text()

    def test_documents_are_searchable(self, tmp_path):
        cfg, _ws = setup(tmp_path, {"b.md": doc(body="A distinctive zebracrossing token.")})
        sync(cfg)
        idx = SearchIndex(cfg.state_dir / "state.sqlite")
        try:
            hits = idx.search("zebracrossing")
        finally:
            idx.close()
        assert [h["output_path"] for h in hits] == ["mcp/figma/design-system/b.md"]

    def test_request_is_settled_and_overview_regenerated_by_the_sync(self, tmp_path):
        cfg, ws = setup(tmp_path)
        sync(cfg)
        assert ws.load_record("figma", "design-system").status is RequestStatus.FULFILLED
        assert "Nothing is pending" in ws.pending_file.read_text()

    def test_sync_raises_requests_that_are_due(self, tmp_path):
        cfg = make_config(tmp_path)
        sync(cfg)
        rec = McpWorkspace(cfg).load_record("figma", "design-system")
        assert rec is not None and rec.status is RequestStatus.PENDING
        assert not corpus(cfg).exists()  # nothing delivered yet, nothing ingested

    def test_workspace_is_not_part_of_the_corpus_index(self, tmp_path):
        cfg, _ws = setup(tmp_path)
        sync(cfg)
        idx = SearchIndex(cfg.state_dir / "state.sqlite")
        try:
            idx.rebuild_from_corpus(cfg.output_root_path)
            paths = [h["output_path"] for h in idx.search("tokens")]
        finally:
            idx.close()
        assert not any(p.startswith("_mcp/") for p in paths)


class TestWhatIsNotIngested:
    def test_a_pending_refresh_is_left_alone_and_keeps_existing_documents(self, tmp_path):
        cfg, ws = setup(tmp_path)
        sync(cfg)
        # Refresh raised; the agent has half-written a new version but not finished.
        ws.raise_due(force=True)
        (ws.response_dir("figma", "design-system") / "buttons.md").write_text(
            doc(body="HALF WRITTEN")
        )
        (ws.response_dir("figma", "design-system") / "extra.md").write_text(doc("Extra"))
        result = sync(cfg)
        sr = result.source_results[0]
        assert (sr.objects_added, sr.objects_updated, sr.objects_deleted) == (0, 0, 0)
        text = corpus(cfg, "design-system/buttons.md").read_text()
        assert "Primary and secondary." in text and "HALF WRITTEN" not in text
        assert not corpus(cfg, "design-system/extra.md").exists()

    def test_pending_refresh_survives_reconciliation(self, tmp_path):
        cfg, ws = setup(tmp_path)
        sync(cfg)
        ws.raise_due(force=True)
        run_reconciliation(cfg, run_id="r")
        assert corpus(cfg, "design-system/buttons.md").exists()

    def test_documents_without_a_matching_marker_are_not_ingested(self, tmp_path):
        cfg, ws = setup(tmp_path)
        ws.result_file("figma", "design-system").unlink()
        sync(cfg)
        assert not corpus(cfg).exists()

    def test_only_markdown_inside_the_response_folder_is_ingested(self, tmp_path):
        cfg, ws = setup(tmp_path, {"ok.md": doc("OK")})
        resp = ws.response_dir("figma", "design-system")
        (resp / "notes.txt").write_text("text")
        (resp / "_scratch.md").write_text(doc("Scratch"))
        outside = tmp_path / "outside.md"
        outside.write_text(doc("Outside"))
        os.symlink(outside, resp / "linked.md")
        sync(cfg)
        names = sorted(p.name for p in corpus(cfg).rglob("*.md"))
        assert names == ["ok.md"]

    def test_empty_documents_are_skipped(self, tmp_path):
        cfg, _ws = setup(tmp_path, {"empty.md": "---\ntitle: x\n---\n", "ok.md": doc()})
        sync(cfg)
        assert sorted(p.name for p in corpus(cfg).rglob("*.md")) == ["ok.md"]

    def test_max_documents_caps_ingestion(self, tmp_path):
        raw = mcp_source()
        raw["requests"][0]["max_documents"] = 2
        cfg, _ws = setup(tmp_path, {f"d{i}.md": doc(f"D{i}") for i in range(5)}, mcp=[raw])
        sync(cfg)
        assert sorted(p.name for p in corpus(cfg).rglob("*.md")) == ["d0.md", "d1.md"]

    def test_unconfigured_requests_are_not_ingested(self, tmp_path):
        cfg, ws = setup(tmp_path)
        stray = ws.source_dir("figma") / "responses" / "not-configured"
        stray.mkdir(parents=True)
        (stray / "x.md").write_text(doc("Stray"))
        sync(cfg)
        assert not (corpus(cfg) / "not-configured").exists()


class TestRefreshSemantics:
    def test_edited_document_is_updated_and_unchanged_one_is_not_touched(self, tmp_path):
        cfg, ws = setup(tmp_path, {"a.md": doc("A"), "b.md": doc("B")})
        sync(cfg)
        b_before = corpus(cfg, "design-system/b.md").stat().st_mtime_ns

        ws.raise_due(force=True)
        time.sleep(0.01)
        (ws.response_dir("figma", "design-system") / "a.md").write_text(doc("A", "New body."))
        answer(ws, "figma", "design-system")
        result = sync(cfg)
        sr = result.source_results[0]
        assert (sr.objects_added, sr.objects_updated, sr.objects_deleted) == (0, 1, 0)
        assert "New body." in corpus(cfg, "design-system/a.md").read_text()
        assert corpus(cfg, "design-system/b.md").stat().st_mtime_ns == b_before

    def test_deleting_a_response_document_removes_it_from_the_corpus(self, tmp_path):
        cfg, ws = setup(tmp_path, {"a.md": doc("A"), "gone.md": doc("Gone")})
        sync(cfg)
        ws.raise_due(force=True)
        (ws.response_dir("figma", "design-system") / "gone.md").unlink()
        answer(ws, "figma", "design-system")
        result = sync(cfg)
        assert result.source_results[0].objects_deleted == 1
        assert not corpus(cfg, "design-system/gone.md").exists()
        assert corpus(cfg, "design-system/a.md").exists()

    def test_identical_rewrite_is_not_an_update(self, tmp_path):
        cfg, ws = setup(tmp_path, {"a.md": doc("A")})
        sync(cfg)
        ws.raise_due(force=True)
        path = ws.response_dir("figma", "design-system") / "a.md"
        time.sleep(0.01)
        path.write_text(path.read_text())
        os.utime(path, (time.time() + 5, time.time() + 5))
        answer(ws, "figma", "design-system")
        result = sync(cfg)
        assert result.source_results[0].objects_updated == 0

    def test_unchanged_answer_keeps_everything(self, tmp_path):
        from workctx.mcp.protocol import ResultStatus

        cfg, ws = setup(tmp_path, {"a.md": doc("A")})
        sync(cfg)
        ws.raise_due(force=True)
        answer(ws, "figma", "design-system", status=ResultStatus.UNCHANGED, tool_calls=1)
        result = sync(cfg)
        sr = result.source_results[0]
        assert (sr.objects_updated, sr.objects_deleted, sr.objects_failed) == (0, 0, 0)
        assert corpus(cfg, "design-system/a.md").exists()
        assert ws.load_record("figma", "design-system").result_status == "unchanged"

    def test_removing_a_request_from_config_removes_its_documents(self, tmp_path):
        cfg, _ws = setup(tmp_path)
        sync(cfg)
        second = mcp_source()
        second["requests"][0]["id"] = "other"
        cfg2 = make_config(tmp_path, mcp=[second])
        sync(cfg2)
        assert not corpus(cfg2, "design-system/buttons.md").exists()


class TestIndexPagesAndAgentDocs:
    def test_generated_pages_describe_the_mcp_source(self, tmp_path):
        cfg, _ws = setup(tmp_path)
        sync(cfg)
        root = cfg.output_root_path
        assert "MCP: figma" in (root / "_meta" / "INDEX.md").read_text()
        assert "mcp/" in (root / "CONTEXT.md").read_text()
        assert "_mcp/AGENT_GUIDE.md" in (root / "AGENTS.md").read_text()
        assert "figma" in (root / "PROJECT_BRIEF.md").read_text()
        manifest = (root / "_meta" / "manifest.jsonl").read_text()
        assert "design-system/buttons.md" in manifest

    def test_dry_run_does_not_write_the_corpus(self, tmp_path):
        cfg, _ws = setup(tmp_path)
        result = sync(cfg, dry_run=True)
        assert result.source_results[0].objects_added == 1
        assert not corpus(cfg).exists()
        db = StateDB(cfg.state_dir / "state.sqlite")
        try:
            assert db.count_objects("figma") == 0
        finally:
            db.close()
