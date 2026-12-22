"""Microsoft Teams chat source: per-conversation, per-day digests via your browser session.

Uses the Skype token that Teams on the web itself obtains (see
:mod:`workctx.auth.webtokens`) to call the same chat service the web client calls.
Strictly read-only: only ``GET`` requests that list conversations and read messages, so
nothing is posted, edited or marked as read.

Conversations covered: 1:1 chats (and your own notes), group chats, meeting chats and
channels. Output: one Markdown file per conversation per UTC day,
``teams_chat/<source>/<kind>/<title>-<id>/<YYYY-MM-DD>.md``. Each run re-reads only the
last few days of conversations that have had activity, so new messages, edits, deletions and
reactions flow into the day they belong to without re-reading history.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from workctx.auth import webtokens
from workctx.auth.webtokens import TeamsSession, is_trusted_teams_url
from workctx.config import SharePointSource, TeamsChatSource
from workctx.models import ChangeAction, DiscoveredChange, SourceType, SyncCheckpoint
from workctx.normalise.teams_chat import (
    CALL_EVENT,
    RECORDING,
    TEXT_TYPES,
    TRANSCRIPT,
    TeamsMessage,
    arrival,
    attachment_names,
    day_of,
    describe_call_event,
    describe_recording,
    html_to_markdown,
    is_deleted,
    is_system,
    message_fingerprint,
    mri_of,
    properties_of,
    reaction_counts,
    render_day_markdown,
    thread_preview,
    tidy_name,
    version_for,
)
from workctx.sources.base import Source
from workctx.state import StateDB

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT = 60.0
PAGE_SIZE = 200
CONVERSATION_PAGE_SIZE = 100
MAX_RETRIES = 5
MAX_RETRY_WAIT_SECONDS = 60.0
MAX_PAGES = 500  # hard stop for a runaway paging loop
# Days before the newest stored digest that every run re-reads, so edits, deletions and late
# reactions on recent messages are picked up.
OVERLAP_DAYS = 3
_VIEW = "msnp24Equivalent|supportsMessageProperties"

# Per-conversation HTTP statuses that mean "not readable by you": skip, do not fail the run.
_SKIPPABLE_STATUS = frozenset({403, 404, 410})


class TeamsApiError(RuntimeError):
    def __init__(self, what: str, error: str) -> None:
        super().__init__(f"Teams {what} failed: {error}")
        self.error = error


class TeamsAuthError(TeamsApiError):
    """The Skype token was rejected."""


def slugify_segment(value: str, max_length: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug[:max_length].strip("-") or "x"


def short_id(conversation_id: str) -> str:
    return hashlib.sha1(conversation_id.encode("utf-8")).hexdigest()[:8]


def day_start(day: str) -> datetime:
    return datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC)


class TeamsClient:
    """Read-only chat-service client for one signed-in user."""

    def __init__(self, session: TeamsSession, *, client: httpx.Client | None = None) -> None:
        if not is_trusted_teams_url(session.chat_service):
            raise ValueError(f"refusing to send Teams credentials to {session.chat_service!r}")
        self.session = session
        self._base = session.chat_service.rstrip("/")
        self._host = (urlparse(self._base).hostname or "").lower()
        self._http = client or httpx.Client(timeout=REQUEST_TIMEOUT, follow_redirects=False)
        self._owns_http = client is None

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def get(self, what: str, url: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        """GET a chat-service URL (absolute links must stay on the chat-service host)."""
        parsed = urlparse(url)
        if parsed.scheme != "https" or (parsed.hostname or "").lower() != self._host:
            raise TeamsApiError(what, "untrusted_link")
        for attempt in range(MAX_RETRIES):
            resp = self._http.get(url, headers=self.session.headers, params=params)
            status = resp.status_code
            if status == 429:
                wait = _retry_after(resp, default=2.0 ** (attempt + 1))
                logger.warning("Teams %s throttled, waiting %.0fs", what, wait)
                time.sleep(wait)
                continue
            if status in (301, 302, 303, 307, 308, 401):
                raise TeamsAuthError(what, f"http_{status}")
            if status in _SKIPPABLE_STATUS:
                raise TeamsApiError(what, f"http_{status}")
            if status >= 500:
                time.sleep(min(2.0 ** (attempt + 1), 10.0))
                continue
            if status != 200:
                raise TeamsApiError(what, f"http_{status}")
            try:
                data = resp.json()
            except ValueError:
                time.sleep(min(2.0 ** (attempt + 1), 10.0))
                continue
            if not isinstance(data, dict):
                raise TeamsApiError(what, "bad_response")
            return data
        raise TeamsApiError(what, "retries_exhausted")

    def probe(self) -> int:
        """Cheap connectivity check: how many conversations the first (small) page holds."""
        data = self.get(
            "conversations",
            f"{self._base}/v1/users/ME/conversations",
            {"view": "msnp24Equivalent", "pageSize": "5"},
        )
        return len(data.get("conversations") or [])

    def conversations(self) -> list[dict[str, Any]]:
        """Every conversation in the user's chat list, newest activity first."""
        url = f"{self._base}/v1/users/ME/conversations"
        params: dict[str, str] | None = {
            "view": "msnp24Equivalent",
            "pageSize": str(CONVERSATION_PAGE_SIZE),
        }
        seen: set[str] = set()
        items: list[dict[str, Any]] = []
        for _ in range(MAX_PAGES):
            data = self.get("conversations", url, params)
            for conv in data.get("conversations") or []:
                cid = conv.get("id")
                if isinstance(cid, str) and cid not in seen:
                    seen.add(cid)
                    items.append(conv)
            url = str((data.get("_metadata") or {}).get("backwardLink") or "")
            params = None
            if not url:
                break
        return items

    def messages(self, conversation_id: str, oldest: datetime) -> list[dict[str, Any]]:
        """Messages of one conversation sent since ``oldest``, newest first per page."""
        url = f"{self._base}/v1/users/ME/conversations/{quote(conversation_id, safe='')}/messages"
        params: dict[str, str] | None = {
            "startTime": "1",
            "pageSize": str(PAGE_SIZE),
            "view": _VIEW,
        }
        out: list[dict[str, Any]] = []
        for _ in range(MAX_PAGES):
            data = self.get("messages", url, params)
            page = [m for m in data.get("messages") or [] if isinstance(m, dict)]
            out.extend(page)
            url = str((data.get("_metadata") or {}).get("backwardLink") or "")
            params = None
            times = [t for t in (arrival(m) for m in page) if t]
            if not url or not page or (times and min(times) < oldest):
                break
        return [m for m in out if (arrival(m) or oldest) >= oldest]


def _retry_after(resp: httpx.Response, *, default: float) -> float:
    try:
        wait = float(resp.headers.get("Retry-After", default))
    except ValueError:
        wait = default
    return max(1.0, min(wait, MAX_RETRY_WAIT_SECONDS))


# ------------------------------------------------------------------ conversations


class _Conversation:
    """A chat / meeting / channel with its kind and recent-activity time."""

    def __init__(self, raw: dict[str, Any], kind: str, topic: str, activity_ms: int) -> None:
        self.raw = raw
        self.id: str = raw["id"]
        self.kind = kind
        self.topic = topic
        self.activity_ms = activity_ms
        self.title = topic  # refined from participants once messages are read


def _thread_props(raw: dict[str, Any]) -> dict[str, Any]:
    props = raw.get("threadProperties")
    return props if isinstance(props, dict) else {}


def classify(raw: dict[str, Any]) -> str | None:
    """``direct`` / ``group`` / ``meeting`` / ``channel``, or ``None`` for system streams."""
    cid = str(raw.get("id") or "")
    if cid.startswith("48:notes"):
        return "direct"  # your own notes-to-self chat
    if cid.startswith("48:"):
        return None  # notifications, mentions, call logs: not conversations
    product = str(_thread_props(raw).get("productThreadType") or "")
    thread_type = str(_thread_props(raw).get("threadType") or "")
    if product == "OneToOneChat" or cid.endswith("@unq.gbl.spaces"):
        return "direct"
    if product == "Meeting" or cid.startswith("19:meeting_") or thread_type == "meeting":
        return "meeting"
    if (
        product.startswith("Teams")
        or thread_type in ("space", "topic")
        or cid.endswith("@thread.tacv2")
    ):
        return "channel"
    if product == "Chat" or cid.endswith("@thread.v2") or thread_type == "chat":
        return "group"
    return None


def conversation_activity_ms(raw: dict[str, Any]) -> int:
    """Epoch ms of the last change in a conversation (edits and deletions included)."""
    best = 0
    try:
        best = int(raw.get("lastUpdatedMessageVersion") or 0)
    except (TypeError, ValueError):
        best = 0
    last = raw.get("lastMessage")
    if isinstance(last, dict):
        when = arrival(last)
        if when:
            best = max(best, int(when.timestamp() * 1000))
    return best


class ReadMarks:
    """Per conversation: the activity time up to which we have read it and found nothing to
    write. A conversation whose activity has not moved past its mark is skipped exactly,
    which keeps idle runs cheap even with hundreds of meeting chats that hold only
    system events (no digest, so nothing else would remember we looked).

    Marks are only ever recorded for conversations that produced no change, so a crash
    between discovery and writing can never hide a change. They are advisory: a missing or
    corrupt file just means one full read.
    """

    VERSION = 1

    def __init__(self, path: Path | None, since_days: int) -> None:
        self._path = path
        self._since_days = since_days
        self._marks: dict[str, int] = {}
        self._dirty = False
        self._load()

    def _load(self) -> None:
        if self._path is None or not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            marks = data["marks"]
            valid = (
                data.get("version") == self.VERSION
                and int(data.get("since_days", 0)) >= self._since_days
                and isinstance(marks, dict)
            )
            if valid:  # a longer window than before means older days were never read
                self._marks = {str(k): int(v) for k, v in marks.items()}
        except (OSError, ValueError, KeyError, TypeError):
            logger.debug("Teams read marks unreadable; reading everything once")

    def is_current(self, conversation_id: str, activity_ms: int) -> bool:
        return bool(activity_ms) and self._marks.get(conversation_id, -1) >= activity_ms

    def set(self, conversation_id: str, activity_ms: int) -> None:
        if activity_ms and self._marks.get(conversation_id) != activity_ms:
            self._marks[conversation_id] = activity_ms
            self._dirty = True

    def forget(self, conversation_id: str) -> None:
        if self._marks.pop(conversation_id, None) is not None:
            self._dirty = True

    def save(self) -> None:
        if self._path is None or not self._dirty:
            return
        payload = {"version": self.VERSION, "since_days": self._since_days, "marks": self._marks}
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(self._path.name + ".tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, self._path)
            self._dirty = False
        except OSError as exc:
            logger.debug("Could not save Teams read marks: %s", exc)


class TeamsChatAdapter(Source):
    """Teams chats, meeting chats and channels as per-day Markdown digests."""

    refetch_needs_full = True  # incremental discovery; see Source.refetch_needs_full

    def __init__(
        self,
        config: TeamsChatSource,
        *,
        sharepoint_sources: dict[str, SharePointSource] | None = None,
        max_workers: int = 4,
        session_provider: Any = None,
        http_client: httpx.Client | None = None,
        state_dir: Path | None = None,
    ) -> None:
        self.config = config
        self._max_workers = max(1, max_workers)
        self._profile = config.profile_name(sharepoint_sources)
        self._session_provider = session_provider or self._default_session
        self._http_client = http_client
        self._client_obj: TeamsClient | None = None
        self._names: dict[str, str] = {}
        self._lock = threading.Lock()
        self._state_dir = state_dir

    # ------------------------------------------------------------------ plumbing

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def source_type(self) -> SourceType:
        return SourceType.TEAMS_CHAT

    def retention_cutoff(self) -> datetime | None:
        return datetime.now(UTC) - timedelta(days=self.config.since_days)

    def reconcile_supported(self) -> bool:
        # Chats are a rolling window; deletions are handled per re-read day instead.
        return False

    def get_current_ids(self) -> set[str]:
        return set()

    def _default_session(self, force: bool) -> TeamsSession:
        return webtokens.get_teams_session(self._profile, self.config.teams_url, force=force)

    def _client(self, session: TeamsSession) -> TeamsClient:
        with self._lock:
            if self._client_obj is None:
                self._client_obj = TeamsClient(session, client=self._http_client)
            return self._client_obj

    def close(self) -> None:
        with self._lock:
            if self._client_obj is not None:
                self._client_obj.close()
                self._client_obj = None

    # ----------------------------------------------------------------- discovery

    def discover_changes(
        self,
        db: StateDB,
        checkpoint: SyncCheckpoint | None,
        *,
        full: bool = False,
    ) -> list[DiscoveredChange]:
        stored = {o.source_id: o for o in db.get_objects_for_source(self.name)}
        try:
            return self._discover(stored, full=full, force_session=False)
        except TeamsAuthError:
            logger.info("Teams/%s: credentials rejected, refreshing the browser session", self.name)
            webtokens.clear_teams_cache()
            self.close()
            return self._discover(stored, full=full, force_session=True)

    def _window_start(self) -> datetime:
        today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        return today - timedelta(days=self.config.since_days)

    @staticmethod
    def _split_id(source_id: str) -> tuple[str, str] | None:
        conv_id, sep, day = source_id.rpartition("|")
        return (conv_id, day) if sep and conv_id and day else None

    def _latest_stored_days(self, stored: dict[str, Any]) -> dict[str, str]:
        latest: dict[str, str] = {}
        for source_id in stored:
            parts = self._split_id(source_id)
            if parts and latest.get(parts[0], "") < parts[1]:
                latest[parts[0]] = parts[1]
        return latest

    def _known_directories(self, stored: dict[str, Any]) -> dict[str, str]:
        """Conversation id -> the folder its digests already live in.

        A conversation keeps its folder for life even when its title changes (a renamed
        group, a person who finally speaks), so files are never moved or duplicated.
        """
        known: dict[str, str] = {}
        for source_id, obj in stored.items():
            parts = self._split_id(source_id)
            path = getattr(obj, "output_path", None)
            if not parts or not path:
                continue
            segments = [s for s in path.split("/") if s]
            if len(segments) >= 4 and parts[0] not in known:  # type/source/<kind>/<dir>/day.md
                known[parts[0]] = "/".join(segments[2:-1])
        return known

    def _select(self, raw_conversations: list[dict[str, Any]]) -> list[_Conversation]:
        wanted = set(self.config.conversation_types)
        convs: list[_Conversation] = []
        spaces = {
            c["id"]: str(_thread_props(c).get("spaceThreadTopic") or "")
            for c in raw_conversations
            if isinstance(c.get("id"), str)
        }
        for raw in raw_conversations:
            if not isinstance(raw.get("id"), str):
                continue
            kind = classify(raw)
            if kind is None or kind not in wanted:
                continue
            props = _thread_props(raw)
            topic = str(props.get("topic") or "").strip()
            if kind == "channel":
                team = spaces.get(str(props.get("spaceId") or raw["id"]), "")
                channel = topic or ("General" if props.get("spaceThreadTopic") else "")
                topic = " / ".join(p for p in (team or "Team", channel or "Channel") if p)
            conv = _Conversation(raw, kind, topic, conversation_activity_ms(raw))
            convs.append(conv)
        convs.sort(key=lambda c: c.activity_ms, reverse=True)
        if len(convs) > self.config.max_conversations:
            logger.warning(
                "Teams/%s: %d conversations; limiting to max_conversations=%d",
                self.name,
                len(convs),
                self.config.max_conversations,
            )
            convs = convs[: self.config.max_conversations]
        return convs

    def _discover(
        self, stored: dict[str, Any], *, full: bool, force_session: bool
    ) -> list[DiscoveredChange]:
        session: TeamsSession = self._session_provider(force_session)
        client = self._client(session)
        convs = self._select(client.conversations())
        latest = {} if full else self._latest_stored_days(stored)
        window_start = self._window_start()

        marks = ReadMarks(
            self._state_dir / f"teams_chat-{slugify_segment(self.name, 60)}.json"
            if self._state_dir
            else None,
            self.config.since_days,
        )
        jobs: list[tuple[_Conversation, datetime]] = []
        for conv in convs:
            if not full and marks.is_current(conv.id, conv.activity_ms):
                continue  # read in full since it last changed; nothing to write
            oldest = window_start
            last_day = latest.get(conv.id)
            if last_day:
                oldest = max(window_start, day_start(last_day) - timedelta(days=OVERLAP_DAYS))
            if conv.activity_ms and conv.activity_ms / 1000.0 < oldest.timestamp():
                continue  # nothing in this conversation changed since the last read
            jobs.append((conv, oldest))

        fetched: dict[str, list[dict[str, Any]]] = {}
        errors: list[str] = []
        with ThreadPoolExecutor(max_workers=self._max_workers) as pool:
            futures = {
                pool.submit(self._fetch, client, conv, oldest): conv for conv, oldest in jobs
            }
            for future in as_completed(futures):
                conv = futures[future]
                try:
                    fetched[conv.id] = future.result()
                except TeamsAuthError:
                    raise
                except Exception as exc:
                    errors.append(f"{conv.title or conv.id[:24]}: {exc}")
        if errors:
            logger.warning(
                "Teams/%s: %d conversation(s) failed (retried next run): %s",
                self.name,
                len(errors),
                "; ".join(errors[:3]),
            )
        if jobs and len(errors) == len(jobs):
            raise RuntimeError(f"{self.name}: all {len(jobs)} Teams conversations failed")

        # Names first (one conversation often only shows a person who speaks in another).
        for raw_messages in fetched.values():
            self._learn_names(raw_messages)
        me = session.my_id
        directories = self._known_directories(stored)

        changes: list[DiscoveredChange] = []
        for conv, oldest in jobs:
            raw_messages = fetched.get(conv.id)
            if raw_messages is None:
                continue
            conv_changes = self._conversation_changes(
                conv, raw_messages, oldest, stored, full, me, directories
            )
            changes.extend(conv_changes)
            if conv_changes or not raw_messages:
                # Pending writes, or an empty answer that may have been a hiccup: look again.
                marks.forget(conv.id)
            else:
                marks.set(conv.id, conv.activity_ms)
        marks.save()
        logger.info(
            "Teams/%s: %d conversations listed, %d read, %d new/changed day digests",
            self.name,
            len(convs),
            len(jobs),
            len(changes),
        )
        return changes

    # -- messages ------------------------------------------------------------------

    def _fetch(
        self, client: TeamsClient, conv: _Conversation, oldest: datetime
    ) -> list[dict[str, Any]]:
        try:
            return client.messages(conv.id, oldest)
        except TeamsAuthError:
            raise
        except TeamsApiError as exc:
            if exc.error.startswith("http_") and int(exc.error[5:] or 0) in _SKIPPABLE_STATUS:
                logger.debug("Teams/%s: skipping %s (%s)", self.name, conv.id[:24], exc.error)
                return []
            raise

    def _learn_names(self, raw_messages: list[dict[str, Any]]) -> None:
        for raw in raw_messages:
            mri = mri_of(raw.get("from"))
            name = tidy_name(raw.get("imdisplayname"))
            if mri and name:
                self._names[mri] = name

    def _sender(self, raw: dict[str, Any]) -> str:
        mri = mri_of(raw.get("from"))
        return tidy_name(raw.get("imdisplayname")) or self._names.get(mri, "") or "Unknown"

    def _title(self, conv: _Conversation, raw_messages: list[dict[str, Any]], me: str) -> str:
        if conv.topic:
            prefix = {"meeting": "Meeting: ", "channel": "Channel: "}.get(conv.kind, "")
            return f"{prefix}{conv.topic}"
        if conv.id.startswith("48:notes"):
            return "Notes to self"
        others: list[str] = []
        for mri in self._participants(conv, raw_messages, me):
            name = self._names.get(mri)
            if name and name not in others:
                others.append(name)
        if conv.kind == "direct":
            return f"Chat with {others[0]}" if others else "Chat with unknown contact"
        if conv.kind == "meeting":
            return "Meeting chat"
        if others:
            others.sort(key=str.lower)  # stable whatever order people happened to speak in
            shown = ", ".join(others[:4]) + (f" +{len(others) - 4}" if len(others) > 4 else "")
            return f"Group chat: {shown}"
        return "Group chat"

    @staticmethod
    def _participants(
        conv: _Conversation, raw_messages: list[dict[str, Any]], me: str
    ) -> list[str]:
        """Other people's ids: from a 1:1 chat's own id, then from who has spoken."""
        found: list[str] = []
        if conv.id.endswith("@unq.gbl.spaces"):
            for guid in re.findall(
                r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", conv.id
            ):
                mri = f"8:orgid:{guid}"
                if mri != me:
                    found.append(mri)
        for raw in raw_messages:
            mri = mri_of(raw.get("from"))
            if mri and mri != me and mri not in found:
                found.append(mri)
        return found

    def _selected(self, title: str) -> bool:
        lowered = title.lower()
        if self.config.include_chats and not any(
            fnmatch.fnmatch(lowered, p.lower()) for p in self.config.include_chats
        ):
            return False
        return not any(fnmatch.fnmatch(lowered, p.lower()) for p in self.config.exclude_chats)

    def _to_message(
        self, raw: dict[str, Any], parents: dict[str, dict[str, Any]]
    ) -> TeamsMessage | None:
        """A renderable message, or ``None`` for noise (deleted, membership events, ...)."""
        when = arrival(raw)
        if when is None or is_deleted(raw):
            return None
        mtype = str(raw.get("messagetype") or "")
        mid = str(raw.get("id") or "")
        props = properties_of(raw)
        if mtype in (CALL_EVENT, RECORDING):
            describe = describe_call_event if mtype == CALL_EVENT else describe_recording
            line = describe(raw.get("content"))
            return TeamsMessage(mid, when, "", line, event=True) if line else None
        if mtype == TRANSCRIPT:
            return None  # the transcripts source holds the transcript itself
        if is_system(raw):
            if not self.config.include_system_events:
                return None
            return TeamsMessage(mid, when, "", _describe_system(raw), event=True)
        if mtype not in TEXT_TYPES and not mtype.startswith("RichText"):
            return None
        text = html_to_markdown(raw.get("content"))
        files = attachment_names(raw)
        subject = str(props.get("subject") or "").strip()
        if not (text.strip() or files or subject):
            return None
        reply_to = ""
        root = str(raw.get("rootMessageId") or "")
        if root and root != mid:
            parent = parents.get(root)
            reply_to = thread_preview(html_to_markdown(parent.get("content"))) if parent else ""
            reply_to = reply_to or "earlier post"
        return TeamsMessage(
            id=mid,
            when=when,
            user=self._sender(raw),
            text=text,
            reply_to=reply_to,
            subject=subject,
            files=files,
            reactions=reaction_counts(raw),
            edited=bool(props.get("edittime")),
        )

    def _conversation_changes(
        self,
        conv: _Conversation,
        raw_messages: list[dict[str, Any]],
        oldest: datetime,
        stored: dict[str, Any],
        full: bool,
        me: str,
        directories: dict[str, str],
    ) -> list[DiscoveredChange]:
        if not raw_messages:
            return []
        title = self._title(conv, raw_messages, me)
        if not self._selected(title):
            return []
        conv.title = title
        subpath = (
            directories.get(conv.id) or f"{conv.kind}/{slugify_segment(title)}-{short_id(conv.id)}"
        )

        by_day: dict[str, list[dict[str, Any]]] = {}
        for raw in raw_messages:
            day = day_of(raw)
            if day:
                by_day.setdefault(day, []).append(raw)
        parents = {str(r.get("id")): r for r in raw_messages}

        changes: list[DiscoveredChange] = []
        rendered_days: set[str] = set()
        for day, day_raw in sorted(by_day.items()):
            source_id = f"{conv.id}|{day}"
            messages = [m for r in day_raw if (m := self._to_message(r, parents)) is not None]
            if not messages:
                continue
            rendered_days.add(day)
            version = version_for([message_fingerprint(r) for r in day_raw])
            existing = None if full else stored.get(source_id)
            if existing and not existing.last_error and existing.source_version == version:
                continue
            first = min(messages, key=lambda m: (m.when, m.id))
            last = max(messages, key=lambda m: (m.when, m.id))
            speakers = sorted({m.user for m in messages if m.user and not m.event})
            body = render_day_markdown(
                conversation=title, kind=conv.kind, day=day, messages=messages
            )
            changes.append(
                DiscoveredChange(
                    source_id=source_id,
                    source_key=f"{title} {day}",
                    title=f"{title} - {day}",
                    source_url=self._link(conv.id, first.id),
                    source_version=version,
                    source_updated_at=last.when,
                    action=ChangeAction.UPDATE if source_id in stored else ChangeAction.ADD,
                    content_text=body,
                    metadata={
                        "occurred_on": day,
                        "subpath": subpath,
                        "front_matter": {
                            "channel": title,
                            "conversation_type": conv.kind,
                            "message_count": sum(1 for m in messages if not m.event),
                            "participants": speakers,
                        },
                    },
                )
            )

        # Days re-read in full that no longer hold anything (every message deleted): drop
        # their digest. Only reached when the read returned messages, so an empty answer
        # from a hiccup can never wipe a conversation.
        for source_id in stored:
            parts = self._split_id(source_id)
            if (
                parts
                and parts[0] == conv.id
                and parts[1] not in rendered_days
                and day_start(parts[1]) >= oldest
            ):
                changes.append(DiscoveredChange(source_id=source_id, action=ChangeAction.DELETE))
        return changes

    def _link(self, conversation_id: str, message_id: str) -> str:
        host = urlparse(self.config.teams_url).hostname or "teams.microsoft.com"
        return f"https://{host}/l/message/{quote(conversation_id, safe='')}/{message_id}"


def _describe_system(raw: dict[str, Any]) -> str:
    """One line for a membership / settings event (only recorded on request)."""
    mtype = str(raw.get("messagetype") or "").removeprefix("ThreadActivity/")
    content = str(raw.get("content") or "")
    value = re.search(r"<value>(.*?)</value>", content, re.S)
    if mtype == "TopicUpdate" and value:
        return f'Topic set to "{value.group(1).strip()}"'
    label = re.sub(r"(?<!^)(?=[A-Z])", " ", mtype).lower() or "event"
    return f"Conversation event: {label}"
