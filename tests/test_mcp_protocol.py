"""File-format helpers of the MCP bridge."""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime

import pytest

from tests.mcp_helpers import doc
from workctx.mcp.protocol import (
    RequestRecord,
    RequestStatus,
    Result,
    ResultStatus,
    dump_front_matter,
    parse_document,
    parse_dt,
    read_request_record,
    scan_response_dir,
    split_front_matter,
)


class TestFrontMatter:
    def test_splits_front_matter_and_body(self):
        meta, body, err = split_front_matter("---\ntitle: Hi\nn: 2\n---\n\n# Body\n")
        assert (meta, err) == ({"title": "Hi", "n": 2}, None)
        assert body.strip() == "# Body"

    def test_no_front_matter_is_not_an_error(self):
        assert split_front_matter("# Just text\n") == ({}, "# Just text\n", None)

    def test_bom_and_crlf_tolerated(self):
        meta, body, err = split_front_matter("\ufeff---\r\ntitle: X\r\n---\r\nbody\r\n")
        assert meta == {"title": "X"} and err is None and body.strip() == "body"

    def test_invalid_yaml_reported_and_text_preserved(self):
        text = "---\ntitle: [unclosed\n---\nbody\n"
        meta, body, err = split_front_matter(text)
        assert meta == {} and body == text and "YAML" in (err or "")

    def test_non_mapping_front_matter_reported(self):
        _meta, _body, err = split_front_matter("---\n- a\n- b\n---\nbody")
        assert err and "mapping" in err

    def test_round_trip_survives_awkward_values(self):
        meta = {"title": 'He said "hi": # not a comment', "n": 3, "when": "2026-01-01T00:00:00Z"}
        parsed, body, err = split_front_matter(dump_front_matter(meta) + "\nbody")
        assert parsed == meta and err is None and body.strip() == "body"


class TestParseDt:
    @pytest.mark.parametrize(
        "value",
        ["2026-01-31T09:30:00Z", "2026-01-31T09:30:00+00:00", datetime(2026, 1, 31, 9, 30)],
    )
    def test_accepts_common_forms(self, value):
        dt = parse_dt(value)
        assert dt == datetime(2026, 1, 31, 9, 30, tzinfo=UTC)

    def test_date_only_and_junk(self):
        assert parse_dt(date(2026, 1, 31)) == datetime(2026, 1, 31, tzinfo=UTC)
        assert parse_dt("not a date") is None
        assert parse_dt(None) is None


class TestRequestRecord:
    def test_round_trip(self, tmp_path):
        rec = RequestRecord(
            source="figma",
            request_id="ds",
            nonce="abc123",
            status=RequestStatus.FULFILLED,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            settled_at=datetime(2026, 1, 1, 1, tzinfo=UTC),
            tool_calls=4,
            documents=2,
            notes="all good",
        )
        path = tmp_path / "ds.request.md"
        path.write_text(dump_front_matter({**rec.to_meta(), "kind": "request"}) + "\n# body\n")
        again = read_request_record(path)
        assert again == rec

    def test_unreadable_or_foreign_files_are_none(self, tmp_path):
        assert read_request_record(tmp_path / "missing.md") is None
        (tmp_path / "x.md").write_text("---\nkind: something-else\n---\n")
        assert read_request_record(tmp_path / "x.md") is None
        (tmp_path / "y.md").write_text("garbage")
        assert read_request_record(tmp_path / "y.md") is None


class TestResult:
    def good(self, **over):
        data = {"nonce": "n1", "status": "complete", "tool_calls": 5, "request_id": "r"}
        data.update(over)
        return json.dumps(data)

    def test_parses_minimal_marker(self):
        res = Result.parse(self.good())
        assert res.status is ResultStatus.COMPLETE and res.tool_calls == 5 and res.nonce == "n1"

    def test_round_trip(self):
        res = Result.parse(self.good(status="unchanged", notes="no edits", agent="cursor"))
        again = Result.parse(res.to_json())
        assert again.status is ResultStatus.UNCHANGED and again.agent == "cursor"

    @pytest.mark.parametrize(
        ("payload", "needle"),
        [
            ("{not json", "valid JSON"),
            ("[]", "object"),
            (json.dumps({"status": "complete"}), "nonce"),
            (json.dumps({"nonce": "n", "status": "done"}), "status"),
            (json.dumps({"nonce": "n", "status": "complete", "tool_calls": -1}), "tool_calls"),
            (json.dumps({"nonce": "n", "status": "complete", "tool_calls": "7"}), "tool_calls"),
            (json.dumps({"nonce": "n", "status": "complete", "tool_calls": True}), "tool_calls"),
        ],
    )
    def test_rejects_bad_markers_with_actionable_message(self, payload, needle):
        with pytest.raises(ValueError, match=needle):
            Result.parse(payload)


class TestScan:
    def scan(self, path, **kw):
        return scan_response_dir(path, max_documents=kw.pop("max_documents", 50), max_bytes=10_000)

    def test_missing_dir_is_empty(self, tmp_path):
        assert self.scan(tmp_path / "nope").docs == []

    def test_lists_markdown_recursively_and_ignores_control_files(self, tmp_path):
        (tmp_path / "a.md").write_text("a")
        (tmp_path / "sub").mkdir()
        (tmp_path / "sub" / "b.MD").write_text("b")
        (tmp_path / "_result.json").write_text("{}")
        (tmp_path / ".hidden.md").write_text("x")
        (tmp_path / "_drafts").mkdir()
        (tmp_path / "_drafts" / "c.md").write_text("c")
        result = self.scan(tmp_path)
        assert [d.rel_path for d in result.docs] == ["a.md", "sub/b.MD"]
        assert result.skipped == []

    def test_reports_what_it_skips(self, tmp_path):
        (tmp_path / "image.png").write_bytes(b"\x89PNG")
        (tmp_path / "big.md").write_text("x" * 20_000)
        (tmp_path / "bad|name.md").write_text("x")
        reasons = dict(self.scan(tmp_path).skipped)
        assert "not a Markdown" in reasons["image.png"]
        assert "larger than" in reasons["big.md"]
        assert "control characters" in reasons["bad|name.md"]

    def test_symlinks_are_never_followed(self, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.md").write_text("secret")
        resp = tmp_path / "resp"
        resp.mkdir()
        os.symlink(outside / "secret.md", resp / "link.md")
        os.symlink(outside, resp / "linkdir")
        result = self.scan(resp)
        assert result.docs == []
        assert any("symbolic" in reason for _rel, reason in result.skipped)

    def test_caps_documents_and_counts_overflow(self, tmp_path):
        for i in range(5):
            (tmp_path / f"d{i}.md").write_text("x")
        result = self.scan(tmp_path, max_documents=3)
        assert [d.rel_path for d in result.docs] == ["d0.md", "d1.md", "d2.md"]
        assert result.truncated == 2


class TestParseDocument:
    def test_good_document(self):
        parsed = parse_document(doc(title="Buttons"), "buttons.md")
        assert parsed.title == "Buttons"
        assert parsed.source_url == "https://example.test/buttons"
        assert parsed.tool == "get_design_context"
        assert parsed.retrieved_at == datetime(2026, 1, 31, 9, 30, tzinfo=UTC)
        assert parsed.updated_at is None
        assert not parsed.errors and not parsed.warnings

    def test_bare_markdown_falls_back_with_warnings(self):
        parsed = parse_document("# Heading\n\ntext", "dir/file.md")
        assert parsed.title == "Heading"
        assert not parsed.errors
        assert len(parsed.warnings) == 2  # title, source_url (retrieved_at is daemon-stamped)

    def test_title_falls_back_to_filename(self):
        assert parse_document("just text", "notes/plan-b.md").title == "plan-b"

    def test_empty_body_and_bad_yaml_are_errors(self):
        assert parse_document("---\ntitle: x\n---\n\n  \n", "e.md").errors
        assert parse_document("---\ntitle: [oops\n---\nbody", "e.md").errors

    def test_unquoted_yaml_timestamp_is_understood(self):
        text = "---\ntitle: T\nretrieved_at: 2026-01-31T09:30:00Z\n---\nbody"
        assert parse_document(text, "t.md").retrieved_at == datetime(2026, 1, 31, 9, 30, tzinfo=UTC)
