"""Teams chat: HTML rendering, conversation handling and the adapter against a fake service."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tests.fake_web import (
    TEAMS_ME,
    days_ago,
    teams_conversation,
    teams_message,
)
from workctx.config import TeamsChatSource
from workctx.models import ChangeAction, SourceType
from workctx.normalise import teams_chat as nt
from workctx.sources.teams_chat import (
    TeamsApiError,
    TeamsAuthError,
    TeamsChatAdapter,
    TeamsClient,
    classify,
)
from workctx.state import StateDB

ALICE = "8:orgid:11111111-1111-1111-1111-111111111111"
BOB = "8:orgid:22222222-2222-2222-2222-222222222222"
ALICE_NAME = "ALPHA, Alice (ACME LTD)"
BOB_NAME = "BOB, Robert (ACME LTD)"
ME_NAME = "SELF, Sam (ACME LTD)"
DIRECT_ID = (
    "19:11111111-1111-1111-1111-111111111111_00000000-0000-0000-0000-00000000000a@unq.gbl.spaces"
)
GROUP_ID = "19:aaaaaaaabbbbccccddddeeeeeeeeeeee@thread.v2"
MEETING_ID = "19:meeting_NzgxMjM0@thread.v2"
CHANNEL_ID = "19:ch1111111111111111111111111111111@thread.tacv2"
TEAM_ID = "19:team222222222222222222222222222222@thread.tacv2"


def cfg(**kw) -> TeamsChatSource:
    kw.setdefault("since_days", 14)
    return TeamsChatSource(name="chats", profile="p", **kw)


@pytest.fixture
def db(tmp_path):
    database = StateDB(tmp_path / "state.sqlite")
    yield database
    database.close()


def discover(adapter, db, **kw):
    try:
        return adapter.discover_changes(db, None, **kw)
    finally:
        adapter.close()


def by_id(changes):
    return {c.source_id: c for c in changes}


@pytest.fixture
def chats(teams_api):
    api = teams_api
    api.conversations = [
        teams_conversation(DIRECT_ID, "OneToOneChat"),
        teams_conversation(GROUP_ID, "Chat"),
        teams_conversation(MEETING_ID, "Meeting", topic="Sprint review"),
        teams_conversation(TEAM_ID, "TeamsTeam", spaceThreadTopic="Platform team"),
        teams_conversation(CHANNEL_ID, "TeamsStandardChannel", topic="Releases", spaceId=TEAM_ID),
        teams_conversation("48:notifications", "StreamOfNotifications"),
        teams_conversation("48:notes", "StreamOfNotes"),
    ]
    yesterday, today = days_ago(1, 9), days_ago(0, 8)
    api.messages[DIRECT_ID] = [
        teams_message("1001", yesterday, ALICE_NAME, ALICE, "<p>Morning &amp; welcome</p>"),
        teams_message(
            "1002", yesterday + timedelta(minutes=5), ME_NAME, TEAMS_ME, "<p>Thanks!</p>"
        ),
        teams_message("1003", today, ALICE_NAME, ALICE, "<p>Today's note</p>"),
    ]
    api.messages[GROUP_ID] = [
        teams_message("2001", today, BOB_NAME, BOB, "<p>Group hello</p>"),
        teams_message("2002", today + timedelta(minutes=1), ALICE_NAME, ALICE, "<p>Hi all</p>"),
    ]
    api.messages[MEETING_ID] = [
        teams_message(
            "3001",
            today,
            "",
            ALICE,
            '<ended/><partlist count="1"><part identity="x">'
            "<displayName>ALPHA, Alice (ACME LTD)</displayName>"
            "<duration>3680</duration></part></partlist>",
            mtype="Event/Call",
        ),
        teams_message(
            "3002", today + timedelta(minutes=2), ALICE_NAME, ALICE, "<p>Slides attached</p>"
        ),
    ]
    api.messages[TEAM_ID] = [
        teams_message("4001", today, BOB_NAME, BOB, "<p>Welcome to the team</p>", subject="Hello"),
    ]
    api.messages[CHANNEL_ID] = [
        teams_message("5001", today, ALICE_NAME, ALICE, "<p>Release 1.2 is out</p>"),
        teams_message(
            "5002",
            today + timedelta(minutes=3),
            BOB_NAME,
            BOB,
            "<p>Great news</p>",
        ),
    ]
    api.messages[CHANNEL_ID][1]["rootMessageId"] = "5001"
    api.messages["48:notes"] = [
        teams_message("6001", today, ME_NAME, TEAMS_ME, "<p>remember the milk</p>")
    ]
    return api


# ---------------------------------------------------------------- normalisation


class TestHtmlToMarkdown:
    def test_plain_text_passes_through(self):
        assert nt.html_to_markdown("just text") == "just text"
        assert nt.html_to_markdown(None) == ""

    def test_paragraphs_links_mentions_and_emphasis(self):
        html = (
            '<p>Hi <span itemtype="http://schema.skype.com/Mention" itemscope itemid="0">'
            "Matt</span>,"
            ' see <a href="https://example.com/a">the doc</a> &amp; <strong>this</strong></p>'
            "<p>second<br>line</p>"
        )
        assert nt.html_to_markdown(html) == (
            "Hi @Matt, see [the doc](https://example.com/a) & **this**\nsecond\nline"
        )

    def test_a_link_whose_text_is_its_address_stays_plain(self):
        html = '<a href="https://example.com/x">https://example.com/x</a>'
        assert nt.html_to_markdown(html) == "https://example.com/x"

    def test_empty_emphasis_leaves_no_markers_and_keeps_spacing(self):
        html = "<p><strong>one</strong> <strong>two</strong><strong> </strong> end</p>"
        assert nt.html_to_markdown(html) == "**one** **two** end"

    def test_quoted_reply_becomes_one_line(self):
        html = (
            '<blockquote itemscope itemtype="http://schema.skype.com/Reply" itemid="1">'
            '<strong itemprop="mri" itemid="8:orgid:x">ALPHA, Alice (ACME LTD)</strong>'
            '<span itemprop="time" itemid="1"></span><p itemprop="preview">earlier text</p>'
            "</blockquote><p>my answer</p>"
        )
        assert nt.html_to_markdown(html) == '> ↪ reply to Alice Alpha: "earlier text"\nmy answer'

    def test_lists_tables_images_and_emoji(self):
        html = (
            "<ul><li>one</li><li>two<ul><li>deep</li></ul></li></ul><ol><li>a</li><li>b</li></ol>"
            "<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>"
            '<p><img itemtype="http://schema.skype.com/Emoji" alt="😀">'
            '<img itemtype="http://schema.skype.com/AMSImage" alt="image"></p>'
        )
        assert nt.html_to_markdown(html) == (
            "- one\n- two\n  - deep\n1. a\n2. b\n| A | B |\n| 1 | 2 |\n😀[image]"
        )

    def test_scripts_are_dropped_and_broken_markup_never_raises(self):
        assert nt.html_to_markdown("<p>a</p><script>alert(1)</script>") == "a"
        assert "open link" in nt.html_to_markdown('<p><a href="https://x.io">open link <b>bold')


class TestNames:
    def test_tidy_name(self):
        assert nt.tidy_name("EXTERNAL-SMITH, Jo (ACME LTD)") == "Jo Smith"
        assert nt.tidy_name("BUCK, Sara (NHS ENGLAND)") == "Sara Buck"
        assert nt.tidy_name("Jo Bloggs") == "Jo Bloggs"
        assert nt.tidy_name(None) == ""

    def test_mri_of(self):
        assert nt.mri_of(f"https://x.example.com/v1/users/ME/contacts/{ALICE}") == ALICE
        assert nt.mri_of("") == ""


class TestEvents:
    def test_call_event(self):
        xml = (
            '<ended/><partlist count="2"><part><displayName>A, Ann (X)</displayName>'
            "<duration>3680</duration></part><part><displayName>B, Bo (X)</displayName>"
            "<duration>60</duration></part></partlist>"
        )
        assert (
            nt.describe_call_event(xml) == "📞 Call ended after 1h 01m (participants: Ann A, Bo B)"
        )
        assert nt.describe_call_event("<missed/>") == "📞 Missed call"

    def test_recording_only_reports_the_outcome_not_the_progress_chunks(self):
        ok = '<URIObject><RecordingStatus status="Success" code="200"/></URIObject>'
        assert nt.describe_recording(ok) == "🎥 Meeting recording available"
        failed = '<URIObject><RecordingStatus status="Failure" code="500"/></URIObject>'
        assert nt.describe_recording(failed) == "🎥 Meeting recording failed"
        for progress in ("initial", "chunkfinished"):
            assert nt.describe_recording(f'<RecordingStatus status="{progress}"/>') == ""

    def test_bare_call_bookkeeping_is_dropped(self):
        assert nt.describe_call_event("<ringing/>") == ""
        assert nt.describe_call_event("<started/>") == "📞 Call started"

    def test_repeated_event_lines_collapse(self):
        when = datetime(2026, 1, 1, 9, 0, tzinfo=UTC)
        events = [
            nt.TeamsMessage(str(i), when, "", "🎥 Meeting recording available", event=True)
            for i in (1, 2)
        ]
        body = nt.render_day_markdown(
            conversation="M", kind="meeting", day="2026-01-01", messages=events
        )
        assert body.count("Meeting recording available") == 1


class TestRendering:
    def test_a_quoted_reply_sits_on_its_own_line_and_long_previews_are_cut(self):
        html = (
            '<blockquote itemscope itemtype="http://schema.skype.com/Reply" itemid="1">'
            '<strong itemprop="mri" itemid="x">A, Al (X)</strong>'
            f'<p itemprop="preview">{"word " * 80}</p></blockquote><p>answer</p>'
        )
        message = nt.TeamsMessage(
            "1", datetime(2026, 1, 1, 9, 0, tzinfo=UTC), "Bo B", nt.html_to_markdown(html)
        )
        text = nt.format_message(message)
        assert text.startswith("**[09:00] Bo B**:\n  > ↪ reply to Al A:")
        assert "…" in text and len(text) < 400 and text.rstrip().endswith("answer")

    def test_attachment_names_are_listed_once(self):
        raw = teams_message(
            "1",
            datetime(2026, 1, 1, tzinfo=UTC),
            "A",
            ALICE,
            "<p>x</p>",
            files='[{"fileName": "a.pdf"}, {"fileName": "a.pdf"}, {"fileName": "b.pdf"}]',
        )
        assert nt.attachment_names(raw) == ["a.pdf", "b.pdf"]


class TestFingerprint:
    def base(self, **props):
        return teams_message(
            "1", datetime(2026, 1, 1, tzinfo=UTC), "A", ALICE, "<p>hi</p>", **props
        )

    def test_changes_with_edit_reaction_delete_and_files(self):
        original = nt.message_fingerprint(self.base())
        assert nt.message_fingerprint(self.base()) == original
        for props in (
            {"edittime": 5},
            {"deletetime": 5},
            {"emotions": [{"key": "like", "users": [{"mri": BOB}]}]},
            {"files": '[{"fileName": "a.pdf"}]'},
        ):
            assert nt.message_fingerprint(self.base(**props)) != original

    def test_reaction_and_file_parsing(self):
        raw = self.base(
            emotions=[{"key": "like", "users": [{"mri": BOB}, {"mri": ALICE}]}],
            files='[{"fileName": "plan.pptx"}, {"title": "x.docx"}]',
        )
        assert nt.reaction_counts(raw) == [("like", 2)]
        assert nt.attachment_names(raw) == ["plan.pptx", "x.docx"]


# ------------------------------------------------------------------ classification


def test_classify():
    assert classify(teams_conversation(DIRECT_ID, "OneToOneChat")) == "direct"
    assert classify(teams_conversation(GROUP_ID, "Chat")) == "group"
    assert classify(teams_conversation(MEETING_ID, "Meeting")) == "meeting"
    assert classify(teams_conversation(CHANNEL_ID, "TeamsStandardChannel")) == "channel"
    assert classify(teams_conversation(TEAM_ID, "TeamsTeam")) == "channel"
    assert classify(teams_conversation("48:notes", "StreamOfNotes")) == "direct"
    assert classify(teams_conversation("48:notifications", "StreamOfNotifications")) is None
    # No product type: fall back on the id shape.
    assert classify({"id": DIRECT_ID}) == "direct"
    assert classify({"id": "19:meeting_abc@thread.v2"}) == "meeting"
    assert classify({"id": GROUP_ID}) == "group"


# ----------------------------------------------------------------------- adapter


def test_discovers_every_conversation_kind(chats, db):
    changes = discover(TeamsChatAdapter(cfg()), db)
    titles = {c.metadata["front_matter"]["channel"] for c in changes}
    assert titles == {
        "Chat with Alice Alpha",
        "Group chat: Alice Alpha, Robert Bob",
        "Meeting: Sprint review",
        "Channel: Platform team / General",
        "Channel: Platform team / Releases",
        "Notes to self",
    }
    kinds = {c.metadata["front_matter"]["conversation_type"] for c in changes}
    assert kinds == {"direct", "group", "meeting", "channel"}
    assert all(c.action == ChangeAction.ADD for c in changes)


def test_one_digest_per_conversation_day_with_stable_ids_and_folders(chats, db):
    changes = by_id(discover(TeamsChatAdapter(cfg()), db))
    day_old, day_new = days_ago(1).strftime("%Y-%m-%d"), days_ago(0).strftime("%Y-%m-%d")
    older = changes[f"{DIRECT_ID}|{day_old}"]
    assert f"{DIRECT_ID}|{day_new}" in changes
    assert older.metadata["occurred_on"] == day_old
    assert older.metadata["subpath"].startswith("direct/chat-with-alice-alpha-")
    fm = older.metadata["front_matter"]
    assert fm["message_count"] == 2 and fm["participants"] == ["Alice Alpha", "Sam Self"]
    assert older.source_url.startswith("https://teams.microsoft.com/l/message/")
    body = older.content_text
    assert "Morning & welcome" in body and "Thanks!" in body
    assert "ALPHA" not in body  # names are tidied


def test_meeting_chat_keeps_call_events_but_not_membership_noise(chats, db):
    chats.messages[MEETING_ID].append(
        teams_message(
            "3003", days_ago(0, 8), "", ALICE, "<addmember/>", mtype="ThreadActivity/AddMember"
        )
    )
    changes = by_id(discover(TeamsChatAdapter(cfg()), db))
    body = changes[f"{MEETING_ID}|{days_ago(0).strftime('%Y-%m-%d')}"].content_text
    assert "📞 Call ended after 1h 01m" in body and "Slides attached" in body
    assert "addmember" not in body.lower() and "member" not in body.lower()


def test_system_events_on_request(chats, db):
    chats.messages[MEETING_ID].append(
        teams_message(
            "3003",
            days_ago(0, 8),
            "",
            ALICE,
            "<topicupdate><value>New title</value></topicupdate>",
            mtype="ThreadActivity/TopicUpdate",
        )
    )
    body = next(
        c.content_text
        for c in discover(TeamsChatAdapter(cfg(include_system_events=True)), db)
        if "Sprint review" in c.title and "Topic set" in c.content_text
    )
    assert 'Topic set to "New title"' in body


def test_channel_replies_point_at_the_post_they_answer(chats, db):
    changes = by_id(discover(TeamsChatAdapter(cfg()), db))
    body = changes[f"{CHANNEL_ID}|{days_ago(0).strftime('%Y-%m-%d')}"].content_text
    assert "↳ **[" in body and 'reply in thread "Release 1.2 is out"' in body


def test_post_subjects_attachments_reactions_and_edits_are_rendered(chats, db):
    chats.messages[DIRECT_ID][2] = teams_message(
        "1003",
        days_ago(0, 8),
        ALICE_NAME,
        ALICE,
        "<p>See attached</p>",
        subject="Plan",
        files='[{"fileName": "plan.pptx"}]',
        emotions=[{"key": "like", "users": [{"mri": BOB}]}],
        edittime=123,
    )
    changes = by_id(discover(TeamsChatAdapter(cfg()), db))
    body = changes[f"{DIRECT_ID}|{days_ago(0).strftime('%Y-%m-%d')}"].content_text
    assert "**Plan**" in body and "files: plan.pptx" in body
    assert "reactions: like x1" in body and "edited" in body


def test_deleted_messages_are_not_rendered(chats, db):
    chats.messages[DIRECT_ID][0]["properties"]["deletetime"] = 99
    chats.messages[DIRECT_ID][0]["content"] = ""
    changes = by_id(discover(TeamsChatAdapter(cfg()), db))
    body = changes[f"{DIRECT_ID}|{days_ago(1).strftime('%Y-%m-%d')}"].content_text
    assert "Morning" not in body and "Thanks!" in body


def test_filters(chats, db):
    only_direct = discover(TeamsChatAdapter(cfg(conversation_types=["direct"])), db)
    assert {c.metadata["front_matter"]["conversation_type"] for c in only_direct} == {"direct"}
    excluded = discover(TeamsChatAdapter(cfg(exclude_chats=["meeting:*", "notes*"])), db)
    assert not any("Sprint review" in c.title or "Notes" in c.title for c in excluded)
    included = discover(TeamsChatAdapter(cfg(include_chats=["chat with *"])), db)
    assert {c.metadata["front_matter"]["channel"] for c in included} == {"Chat with Alice Alpha"}


def test_system_streams_are_never_read(chats, db):
    discover(TeamsChatAdapter(cfg()), db)
    assert not any("48:notifications" in p for p in chats.message_requests())


def test_read_only_and_credentials_only_to_the_chat_host(chats, db):
    discover(TeamsChatAdapter(cfg()), db)
    assert chats.requests and all(r.method == "GET" for r in chats.requests)
    assert {r.url.host for r in chats.requests} == {"test.ng.msg.teams.microsoft.com"}
    assert all(r.headers["Authentication"] == "skypetoken=skype-good-token" for r in chats.requests)


def stored_from(changes, db_path_dir=None):
    """Pretend the changes were written: build the ``stored`` rows an adapter sees."""
    from workctx.models import SourceObject

    rows = {}
    for c in changes:
        rows[c.source_id] = SourceObject(
            source_name="chats",
            source_type=SourceType.TEAMS_CHAT,
            source_id=c.source_id,
            source_version=c.source_version,
            source_updated_at=c.source_updated_at,
            output_path=f"teams_chat/chats/{c.metadata['subpath']}/{c.metadata['occurred_on']}.md",
        )
    return rows


def run_stored(adapter, stored, **kw):
    try:
        return adapter._discover(stored, full=kw.get("full", False), force_session=False)
    finally:
        adapter.close()


def test_a_second_run_with_nothing_new_changes_nothing(chats, db):
    first = discover(TeamsChatAdapter(cfg()), db)
    assert run_stored(TeamsChatAdapter(cfg()), stored_from(first)) == []


def test_a_new_message_updates_only_its_day(chats, db):
    first = discover(TeamsChatAdapter(cfg()), db)
    chats.messages[GROUP_ID].append(
        teams_message("2003", days_ago(0, 10), BOB_NAME, BOB, "<p>One more thing</p>")
    )
    again = run_stored(TeamsChatAdapter(cfg()), stored_from(first))
    assert [c.source_id for c in again] == [f"{GROUP_ID}|{days_ago(0).strftime('%Y-%m-%d')}"]
    assert again[0].action == ChangeAction.UPDATE and "One more thing" in again[0].content_text


def test_an_edit_and_a_reaction_update_the_day(chats, db):
    first = discover(TeamsChatAdapter(cfg()), db)
    msg = chats.messages[DIRECT_ID][2]
    msg["content"] = "<p>Today's note (corrected)</p>"
    msg["properties"]["edittime"] = 555
    again = run_stored(TeamsChatAdapter(cfg()), stored_from(first))
    assert (
        len(again) == 1
        and "corrected" in again[0].content_text
        and "edited" in again[0].content_text
    )
    chats.messages[GROUP_ID][0]["properties"]["emotions"] = [
        {"key": "heart", "users": [{"mri": ALICE}]}
    ]
    later = run_stored(TeamsChatAdapter(cfg()), stored_from(first) | stored_from(again))
    assert any(c.title.startswith("Group chat") and "heart x1" in c.content_text for c in later)


def test_a_day_whose_messages_were_all_deleted_is_removed(chats, db):
    first = discover(TeamsChatAdapter(cfg()), db)
    for m in chats.messages[DIRECT_ID]:
        if m["originalarrivaltime"][:10] == days_ago(0).strftime("%Y-%m-%d"):
            m["properties"]["deletetime"] = 7
    again = run_stored(TeamsChatAdapter(cfg()), stored_from(first))
    deletes = [c for c in again if c.action == ChangeAction.DELETE]
    assert [c.source_id for c in deletes] == [f"{DIRECT_ID}|{days_ago(0).strftime('%Y-%m-%d')}"]


def test_an_empty_answer_never_deletes_anything(chats, db):
    first = discover(TeamsChatAdapter(cfg()), db)
    chats.messages[DIRECT_ID] = []
    again = run_stored(TeamsChatAdapter(cfg()), stored_from(first))
    assert not any(c.action == ChangeAction.DELETE for c in again)


def test_quiet_conversations_are_not_read_at_all(chats, db):
    old = days_ago(30)
    chats.conversations[0] = teams_conversation(DIRECT_ID, "OneToOneChat", active=old)
    discover(TeamsChatAdapter(cfg()), db)
    assert not any(DIRECT_ID in p for p in chats.message_requests())


def stored_row(conversation_id: str, day: str):
    from workctx.models import SourceObject

    return SourceObject(
        source_name="chats",
        source_type=SourceType.TEAMS_CHAT,
        source_id=f"{conversation_id}|{day}",
        source_version="v",
        output_path=f"teams_chat/chats/direct/x-1/{day}.md",
    )


def test_incremental_runs_skip_conversations_with_no_new_activity(chats):
    """A conversation whose last change predates what we already hold is not read again."""
    yesterday = days_ago(1).strftime("%Y-%m-%d")
    stored = {f"{c['id']}|{yesterday}": stored_row(c["id"], yesterday) for c in chats.conversations}
    quiet = int(days_ago(20).timestamp() * 1000)
    for conv in chats.conversations:
        conv["lastUpdatedMessageVersion"] = quiet
    run_stored(TeamsChatAdapter(cfg(since_days=60)), stored)
    assert chats.message_requests() == []


def test_a_conversation_with_newer_activity_is_read_again(chats):
    yesterday = days_ago(1).strftime("%Y-%m-%d")
    stored = {f"{DIRECT_ID}|{yesterday}": stored_row(DIRECT_ID, yesterday)}
    run_stored(TeamsChatAdapter(cfg(since_days=60)), stored)
    assert any(DIRECT_ID in p for p in chats.message_requests())


def test_a_folder_never_moves_when_the_title_changes(chats, db):
    first = discover(TeamsChatAdapter(cfg()), db)
    stored = stored_from(first)
    original = next(c.metadata["subpath"] for c in first if c.title.startswith("Group chat"))
    chats.messages[GROUP_ID].append(
        teams_message(
            "2003",
            days_ago(0, 10),
            "NEW, Nina (ACME LTD)",
            "8:orgid:33333333-3333-3333-3333-333333333333",
            "<p>hi</p>",
        )
    )
    again = run_stored(TeamsChatAdapter(cfg()), stored)
    assert again and {c.metadata["subpath"] for c in again} == {original}
    assert "Nina New" in again[0].title or "Nina New" in again[0].content_text


def test_a_person_known_only_from_another_chat_still_names_a_one_to_one(chats, db):
    chats.messages[DIRECT_ID] = [
        teams_message("1002", days_ago(0, 9), ME_NAME, TEAMS_ME, "<p>anyone there?</p>")
    ]
    titles = {c.title for c in discover(TeamsChatAdapter(cfg()), db)}
    assert "Chat with Alice Alpha - " + days_ago(0).strftime("%Y-%m-%d") in titles


def test_paging_through_many_conversations_and_messages(chats, db):
    chats.conv_page_size = 2
    chats.msg_page_size = 1
    changes = discover(TeamsChatAdapter(cfg()), db)
    assert len(changes) == 7  # same as an unpaged read
    assert sum("Sam Self" in c.content_text and "Thanks!" in c.content_text for c in changes) == 1


def test_unreadable_conversations_are_skipped(chats, db):
    chats.errors[GROUP_ID] = 403
    changes = discover(TeamsChatAdapter(cfg()), db)
    assert not any(c.title.startswith("Group chat") for c in changes) and changes


def test_every_conversation_failing_is_an_error(chats, db):
    for conv in chats.conversations:
        chats.errors[conv["id"]] = 500
    with pytest.raises(RuntimeError, match="failed"):
        discover(TeamsChatAdapter(cfg()), db)


def test_throttling_is_retried(chats, db):
    chats.rate_limit_once = 3
    assert discover(TeamsChatAdapter(cfg()), db)


def test_a_rejected_token_refreshes_the_session_once(chats, db):
    chats.unauthorised_calls = 1
    changes = discover(TeamsChatAdapter(cfg()), db)
    assert changes and chats.session_requests == [False, True]


def test_a_dead_login_surfaces_as_auth_error(chats, db):
    chats.unauthorised_calls = 999
    with pytest.raises(TeamsAuthError):
        discover(TeamsChatAdapter(cfg()), db)


def test_links_to_other_hosts_are_never_followed(chats, db):
    chats.conv_page_size = 2
    chats.foreign_link = True
    with pytest.raises(TeamsApiError, match="untrusted_link"):
        discover(TeamsChatAdapter(cfg()), db)
    assert {r.url.host for r in chats.requests} == {"test.ng.msg.teams.microsoft.com"}


def test_client_refuses_untrusted_chat_hosts():
    from workctx.auth.webtokens import TeamsSession

    for url in (
        "http://x.teams.microsoft.com",
        "https://evil.example.com",
        "https://a.b@teams.microsoft.com.evil.io",
    ):
        with pytest.raises(ValueError):
            TeamsClient(TeamsSession("t", url, 9e12))


def test_retention_window_and_capabilities():
    adapter = TeamsChatAdapter(cfg(since_days=10))
    cutoff = adapter.retention_cutoff()
    assert cutoff is not None and abs((datetime.now(UTC) - cutoff).days - 10) <= 1
    assert adapter.source_type == SourceType.TEAMS_CHAT
    assert adapter.refetch_needs_full is True
    assert adapter.reconcile_supported() is False and adapter.get_current_ids() == set()


def test_max_conversations_keeps_the_most_recently_active(chats, db):
    chats.conversations[0] = teams_conversation(DIRECT_ID, "OneToOneChat", active=days_ago(5))
    changes = discover(TeamsChatAdapter(cfg(max_conversations=1)), db)
    assert len({c.metadata["subpath"] for c in changes}) == 1
    assert not any(c.title.startswith("Chat with") for c in changes)


# --------------------------------------------------------------------- read marks


class TestReadMarks:
    def test_round_trip_and_currency(self, tmp_path):
        from workctx.sources.teams_chat import ReadMarks

        path = tmp_path / "marks.json"
        marks = ReadMarks(path, 30)
        marks.set("c1", 100)
        marks.save()
        again = ReadMarks(path, 30)
        assert again.is_current("c1", 100) and again.is_current("c1", 50)
        assert not again.is_current("c1", 101)  # it has changed since
        assert not again.is_current("other", 100) and not again.is_current("c1", 0)
        again.forget("c1")
        again.save()
        assert not ReadMarks(path, 30).is_current("c1", 100)

    def test_a_longer_window_or_a_damaged_file_means_reading_everything(self, tmp_path):
        from workctx.sources.teams_chat import ReadMarks

        path = tmp_path / "marks.json"
        marks = ReadMarks(path, 30)
        marks.set("c1", 100)
        marks.save()
        assert not ReadMarks(path, 90).is_current("c1", 100)
        assert ReadMarks(path, 7).is_current("c1", 100)  # a shorter window is covered
        path.write_text("{not json")
        assert not ReadMarks(path, 30).is_current("c1", 100)
        path.write_text('{"version": 99, "since_days": 30, "marks": {"c1": 100}}')
        assert not ReadMarks(path, 30).is_current("c1", 100)

    def test_no_path_means_in_memory_only(self):
        from workctx.sources.teams_chat import ReadMarks

        marks = ReadMarks(None, 30)
        marks.set("c1", 5)
        marks.save()
        assert marks.is_current("c1", 5)


def adapter_with_state(tmp_path, **kw):
    return TeamsChatAdapter(cfg(**kw), state_dir=tmp_path / "state")


def test_conversations_with_nothing_to_write_are_not_read_twice(chats, db, tmp_path):
    # The meeting holds only a membership event: it never produces a digest.
    chats.messages[MEETING_ID] = [
        teams_message("3003", days_ago(0, 8), "", ALICE, "<x/>", mtype="ThreadActivity/AddMember")
    ]
    first = discover(adapter_with_state(tmp_path), db)
    assert not any("Sprint review" in c.title for c in first)
    assert any(MEETING_ID in p for p in chats.message_requests())
    chats.requests.clear()
    discover(adapter_with_state(tmp_path), db)
    assert not any(MEETING_ID in p for p in chats.message_requests())


def test_new_activity_after_a_mark_is_read_again(chats, db, tmp_path):
    chats.messages[MEETING_ID] = [
        teams_message("3003", days_ago(0, 8), "", ALICE, "<x/>", mtype="ThreadActivity/AddMember")
    ]
    discover(adapter_with_state(tmp_path), db)
    chats.messages[MEETING_ID].append(
        teams_message("3004", days_ago(0, 9), ALICE_NAME, ALICE, "<p>now there is news</p>")
    )
    chats.conversations[2]["lastUpdatedMessageVersion"] += 60_000
    chats.requests.clear()
    changes = discover(adapter_with_state(tmp_path), db)
    assert any("now there is news" in c.content_text for c in changes)


def test_a_conversation_with_pending_changes_is_never_marked_read(chats, db, tmp_path):
    discover(adapter_with_state(tmp_path), db)
    chats.requests.clear()
    # Nothing was stored (the sync did not run), so the same changes must come back.
    again = discover(adapter_with_state(tmp_path), db)
    assert {c.metadata["front_matter"]["conversation_type"] for c in again} == {
        "direct",
        "group",
        "meeting",
        "channel",
    }


def test_a_full_read_ignores_the_marks(chats, db, tmp_path):
    chats.messages[MEETING_ID] = []
    discover(adapter_with_state(tmp_path), db)
    chats.requests.clear()
    discover(adapter_with_state(tmp_path), db, full=True)
    assert any(MEETING_ID in p for p in chats.message_requests())


def test_an_empty_answer_is_never_remembered_as_read(chats, db, tmp_path):
    chats.messages[MEETING_ID] = []
    discover(adapter_with_state(tmp_path), db)
    chats.requests.clear()
    discover(adapter_with_state(tmp_path), db)
    assert any(MEETING_ID in p for p in chats.message_requests())
