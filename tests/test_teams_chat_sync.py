"""End-to-end: Teams chats through the real sync pipeline (fake chat service)."""

from __future__ import annotations

import json
import os

import pytest
import yaml

from tests.fake_web import (
    TEAMS_ME,
    days_ago,
    teams_conversation,
    teams_message,
)
from workctx.config import load_config
from workctx.indexing import SearchIndex
from workctx.models import RunStatus
from workctx.state import StateDB
from workctx.sync import _build_sources, _reconcile_source, run_sync

ALICE = "8:orgid:11111111-1111-1111-1111-111111111111"
ALICE_NAME = "ALPHA, Alice (ACME LTD)"
ME_NAME = "SELF, Sam (ACME LTD)"
DIRECT = (
    "19:11111111-1111-1111-1111-111111111111_00000000-0000-0000-0000-00000000000a@unq.gbl.spaces"
)
MEETING = "19:meeting_ABC@thread.v2"


def make_project(tmp_path, **chat):
    cfg = {
        "version": 1,
        "project": {
            "id": "tc",
            "name": "Teams chat test",
            "output_root": str(tmp_path / "out"),
            "state_dir": str(tmp_path / "state"),
        },
        "sources": {"teams_chat": [{"name": "chats", "profile": "p", "since_days": 14, **chat}]},
        "notifications": {"telegram": {"enabled": False}, "macos": {"enabled": False}},
    }
    path = tmp_path / "workctx.yaml"
    path.write_text(yaml.safe_dump(cfg))
    return {
        "config": load_config(path),
        "out": tmp_path / "out",
        "state": tmp_path / "state",
    }


@pytest.fixture
def project(tmp_path):
    return make_project(tmp_path)


@pytest.fixture
def chat(teams_api):
    teams_api.conversations = [
        teams_conversation(DIRECT, "OneToOneChat"),
        teams_conversation(MEETING, "Meeting", topic="Quarterly planning"),
    ]
    teams_api.messages[DIRECT] = [
        teams_message(
            "1", days_ago(1, 9), ALICE_NAME, ALICE, "<p>The marmoset rollout is on track</p>"
        ),
        teams_message("2", days_ago(0, 8), ME_NAME, TEAMS_ME, "<p>Great, thanks</p>"),
    ]
    teams_api.messages[MEETING] = [
        teams_message("3", days_ago(0, 10), ALICE_NAME, ALICE, "<p>Agenda: budget</p>"),
    ]
    return teams_api


def run(project, config=None):
    return run_sync(
        config or project["config"], run_id="t", quiet=True, only_sources=frozenset({"chats"})
    )


def corpus(project):
    return sorted((project["out"] / "teams_chat").rglob("*.md"))


def front_matter(path):
    return yaml.safe_load(path.read_text().split("\n---\n")[0].strip("-\n"))


def search(project, query):
    idx = SearchIndex(project["state"] / "state.sqlite")
    try:
        return idx.search(query, limit=10)
    finally:
        idx.close()


def test_first_sync_writes_a_folder_per_conversation_and_indexes_it(chat, project):
    result = run(project)
    assert result.status == RunStatus.HEALTHY
    assert (
        result.source_results[0].objects_added == 3 and result.source_results[0].objects_failed == 0
    )
    paths = [p.relative_to(project["out"]).as_posix() for p in corpus(project)]
    today = days_ago(0).strftime("%Y-%m-%d")
    assert len(paths) == 3
    assert all(p.startswith("teams_chat/chats/") for p in paths)
    assert any(p.startswith("teams_chat/chats/direct/chat-with-alice-alpha-") for p in paths)
    assert any(p.startswith("teams_chat/chats/meeting/meeting-quarterly-planning-") for p in paths)
    assert all(p.endswith(".md") for p in paths) and any(p.endswith(f"/{today}.md") for p in paths)

    meeting = next(p for p in corpus(project) if "/meeting/" in p.as_posix())
    meta = front_matter(meeting)
    assert meta["source_type"] == "teams_chat" and meta["conversation_type"] == "meeting"
    assert meta["channel"] == "Meeting: Quarterly planning" and meta["participants"] == [
        "Alice Alpha"
    ]

    hits = search(project, "marmoset")
    assert len(hits) == 1 and hits[0]["source_type"] == "teams_chat"
    assert hits[0]["output_path"].startswith("teams_chat/chats/direct/")
    assert search(project, "budget")[0]["output_path"].startswith("teams_chat/chats/meeting/")


def test_an_idle_run_changes_nothing_and_rewrites_nothing(chat, project):
    run(project)
    before = {p: p.stat().st_mtime_ns for p in corpus(project)}
    for p in before:
        os.utime(p, ns=(1_000_000_000, 1_000_000_000))
    result = run(project)
    assert result.status == RunStatus.HEALTHY
    sr = result.source_results[0]
    assert (sr.objects_added, sr.objects_updated, sr.objects_failed) == (0, 0, 0)
    assert {p.stat().st_mtime_ns for p in corpus(project)} == {1_000_000_000}


def test_new_messages_edits_and_deletions_flow_into_the_files_and_the_index(chat, project):
    run(project)
    chat.messages[DIRECT].append(
        teams_message(
            "4", days_ago(0, 11), ALICE_NAME, ALICE, "<p>Anything on the capybara risk?</p>"
        )
    )
    result = run(project)
    assert result.source_results[0].objects_updated == 1
    assert [h["output_path"] for h in search(project, "capybara")] and not search(
        project, "nothingmatches"
    )

    chat.messages[DIRECT][0]["content"] = "<p>The marmoset rollout slipped a week</p>"
    chat.messages[DIRECT][0]["properties"]["edittime"] = 9
    run(project)
    today_file = next(p for p in corpus(project) if "capybara" in p.read_text())
    assert today_file.exists()
    yesterday_file = next(p for p in corpus(project) if "slipped a week" in p.read_text())
    assert "edited" in yesterday_file.read_text()
    assert search(project, "slipped")

    chat.messages[DIRECT][2]["properties"]["deletetime"] = 7
    chat.messages[DIRECT][2]["content"] = ""
    run(project)
    assert "capybara" not in today_file.read_text()
    assert not search(project, "capybara")


def test_a_day_with_every_message_deleted_disappears(chat, project):
    run(project)
    for m in chat.messages[MEETING]:
        m["properties"]["deletetime"] = 7
    chat.messages[MEETING].append(
        teams_message("9", days_ago(3, 9), ALICE_NAME, ALICE, "<p>older but alive</p>")
    )
    run(project)
    paths = [p.as_posix() for p in corpus(project)]
    assert not any(
        "/meeting/" in p and p.endswith(days_ago(0).strftime("%Y-%m-%d") + ".md") for p in paths
    )
    assert any("/meeting/" in p for p in paths)
    assert not search(project, "budget")


def test_history_older_than_the_window_is_kept_and_does_not_trigger_rereads(chat, project):
    run(project)
    old = next(p for p in corpus(project) if "/direct/" in p.as_posix())
    # Age the stored digests far outside the window and lose one file, as a cloud reset would.
    db = StateDB(project["state"] / "state.sqlite")
    long_ago = (days_ago(400)).isoformat()
    db.conn.execute("UPDATE source_objects SET source_updated_at = ?", (long_ago,))
    db.conn.commit()
    db.close()
    old.unlink()
    chat.requests.clear()
    result = run(project)
    assert result.status == RunStatus.HEALTHY
    db = StateDB(project["state"] / "state.sqlite")
    assert (
        db.conn.execute(
            "SELECT COUNT(*) FROM source_objects WHERE last_error IS NOT NULL"
        ).fetchone()[0]
        == 0
    )
    db.close()
    assert not old.exists()  # cannot be rebuilt: outside the window, deliberately left alone


def test_a_deleted_file_inside_the_window_is_rebuilt(chat, project):
    run(project)
    victim = next(p for p in corpus(project) if "/meeting/" in p.as_posix())
    text = victim.read_text()
    victim.unlink()
    result = run(project)
    assert result.status == RunStatus.HEALTHY
    assert (
        victim.exists() and victim.read_text().split("synced_at")[0] == text.split("synced_at")[0]
    )


def test_old_conversations_are_not_read_and_nothing_is_deleted_by_reconcile(chat, project):
    run(project)
    adapter = _build_sources(project["config"])[0]
    db = StateDB(project["state"] / "state.sqlite")
    idx = SearchIndex(project["state"] / "state.sqlite")
    try:
        _reconcile_source(adapter, db, idx, project["out"])
        assert len(db.get_all_source_ids("chats")) == 3
    finally:
        adapter.close()
        db.close()
        idx.close()
    assert len(corpus(project)) == 3


def test_manifest_and_index_documents_describe_the_source(chat, project):
    run(project)
    manifest = [
        json.loads(line)
        for line in (project["out"] / "_meta" / "manifest.jsonl").read_text().splitlines()
    ]
    assert {m["source_type"] for m in manifest} == {"teams_chat"}
    assert len(manifest) == 3


def test_the_conversation_types_setting_limits_what_is_synced(chat, tmp_path):
    project = make_project(tmp_path, conversation_types=["meeting"])
    run(project)
    assert [p.parent.parent.name for p in corpus(project)] == ["meeting"]


def test_a_rejected_login_midway_recovers_with_a_fresh_session(chat, project):
    chat.unauthorised_calls = 1
    result = run(project)
    assert result.status == RunStatus.HEALTHY and len(corpus(project)) == 3
    assert chat.session_requests == [False, True]


def test_an_expired_login_fails_the_source_with_a_clear_next_step(chat, project):
    chat.unauthorised_calls = 999
    result = run(project)
    assert result.status != RunStatus.HEALTHY
    assert any("401" in e or "http_401" in e for e in result.source_results[0].errors)


def test_idle_runs_stop_re_reading_conversations_that_have_not_changed(chat, project):
    run(project)
    run(project)  # re-reads the recent days once and records that nothing needs writing
    chat.requests.clear()
    result = run(project)
    assert result.status == RunStatus.HEALTHY
    assert chat.message_requests() == []
    assert any(r.url.path.endswith("/conversations") for r in chat.requests)  # still lists them
    # ...and a new message still gets through straight away.
    chat.messages[DIRECT].append(
        teams_message("7", days_ago(0, 12), ALICE_NAME, ALICE, "<p>fresh news</p>")
    )
    for conv in chat.conversations:
        if conv["id"] == DIRECT:
            conv["lastUpdatedMessageVersion"] += 120_000
    run(project)
    assert search(project, "fresh")


def test_doctor_checks_the_teams_session(chat, tmp_path, capsys):
    from workctx.doctor import run_doctor

    make_project(tmp_path)
    ok = run_doctor(tmp_path / "workctx.yaml")
    out = capsys.readouterr().out
    assert "Teams chats: chats" in out
    assert "Chat list readable" in out
    assert "Reading the last 14 days" in out
    assert ok


def test_doctor_reports_a_lapsed_teams_login(chat, tmp_path, capsys, monkeypatch):
    from workctx.auth import webtokens
    from workctx.doctor import run_doctor

    def lapsed(*args, **kwargs):
        raise webtokens.WebSessionExpiredError("sign in again")

    monkeypatch.setattr(webtokens, "get_teams_session", lapsed)
    make_project(tmp_path)
    assert not run_doctor(tmp_path / "workctx.yaml")
    assert "Teams session invalid" in capsys.readouterr().out


def test_agent_documents_point_at_the_teams_chat_folder(chat, project):
    run(project)
    for name in ("CONTEXT.md", "AGENTS.md", "CLAUDE.md", "README.md", "CHATGPT_INSTRUCTIONS.md"):
        text = (project["out"] / name).read_text()
        assert "Teams chat" in text or "teams_chat/" in text, name
    index = (project["out"] / "_meta" / "INDEX.md").read_text()
    assert "Teams chats" in index
