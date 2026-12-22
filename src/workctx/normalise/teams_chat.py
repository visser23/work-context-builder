"""Render Microsoft Teams chat messages as a per-conversation, per-day Markdown digest.

Pure functions: raw chat-service message dicts in, Markdown out. Teams sends rich text as
HTML (mentions, quoted replies, tables, emoji, images); this module turns that into compact,
greppable Markdown and summarises the non-text messages (calls, recordings) in a line.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any

# Membership / settings noise that is not conversation (kept only on request).
SYSTEM_PREFIX = "ThreadActivity/"
CALL_EVENT = "Event/Call"
RECORDING = "RichText/Media_CallRecording"
TRANSCRIPT = "RichText/Media_CallTranscript"
TEXT_TYPES = frozenset({"RichText/Html", "Text", "RichText"})

_ORG_SUFFIX = re.compile(r"\s*\([^()]*\)\s*$")
_MRI = re.compile(r"(8:[a-z0-9]+:[A-Za-z0-9._-]+)")
_MANY_BLANKS = re.compile(r"\n{3,}")


# ------------------------------------------------------------------------ names


def tidy_name(raw: str | None) -> str:
    """``EXTERNAL-SMITH, Jo (ACME LTD)`` -> ``Jo Smith``.

    Teams display names are ``SURNAME, Forename (Organisation)`` with an ``EXTERNAL-``
    prefix for guests; searching an agent would never type that. Other shapes are kept as
    they are (minus the trailing organisation).
    """
    name = " ".join((raw or "").split())
    if not name:
        return ""
    name = _ORG_SUFFIX.sub("", name).strip()
    if name.upper().startswith("EXTERNAL-"):
        name = name[len("EXTERNAL-") :]
    if "," in name:
        surname, _, forename = (part.strip() for part in name.partition(","))
        if surname and forename:
            if surname.isupper():
                surname = surname.title()
            name = f"{forename} {surname}"
    return name


def mri_of(sender: str | None) -> str:
    """The ``8:orgid:<guid>`` id in a message's ``from`` (a URL ending in the id)."""
    match = _MRI.search(sender or "")
    return match.group(1) if match else ""


# ------------------------------------------------------------------------- HTML


class _HtmlToMarkdown(HTMLParser):
    """Teams' rich-text HTML as Markdown (best effort, never raises on odd markup)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._stack: list[list[str]] = [[]]
        self._ctx: list[dict[str, Any]] = []  # open elements that need work at their end
        self._lists: list[dict[str, Any]] = []
        self._row: list[str] | None = None
        self._pre = 0
        self._skip = 0

    # -- output helpers
    def _emit(self, text: str) -> None:
        self._stack[-1].append(text)

    def _text(self) -> str:
        return "".join(self._stack[-1])

    def _newline(self) -> None:
        current = self._text()
        if current and not current.endswith("\n"):
            self._emit("\n")

    def _push(self) -> None:
        self._stack.append([])

    def _pop(self) -> str:
        return "".join(self._stack.pop())

    # -- parser callbacks
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: (v or "") for k, v in attrs}
        itemtype = a.get("itemtype", "")
        if tag in ("style", "script"):
            self._skip += 1
        elif tag == "br":
            self._emit("\n")
        elif tag in ("p", "div"):
            if a.get("itemprop") == "preview" and self._in_reply():
                self._push()
                self._ctx.append({"tag": tag, "kind": "preview"})
                return
            self._newline()
            self._ctx.append({"tag": tag, "kind": "block"})
        elif tag in ("strong", "b"):
            if a.get("itemprop") == "mri" and self._in_reply():
                self._push()
                self._ctx.append({"tag": tag, "kind": "reply_author"})
                return
            self._open_emphasis(tag, "bold", "**")
        elif tag in ("em", "i"):
            self._open_emphasis(tag, "italic", "_")
        elif tag in ("s", "strike", "del"):
            self._open_emphasis(tag, "strike", "~~")
        elif tag == "a":
            self._push()
            self._ctx.append({"tag": tag, "kind": "link", "href": a.get("href", "")})
        elif tag in ("ul", "ol"):
            self._newline()
            self._lists.append({"ordered": tag == "ol", "n": 0})
        elif tag == "li":
            self._newline()
            depth = max(len(self._lists) - 1, 0)
            marker = "-"
            if self._lists:
                self._lists[-1]["n"] += 1
                if self._lists[-1]["ordered"]:
                    marker = f"{self._lists[-1]['n']}."
            self._emit("  " * depth + marker + " ")
        elif tag == "blockquote":
            self._newline()
            self._push()
            reply = "schema.skype.com/Reply" in itemtype
            self._ctx.append({"tag": tag, "kind": "quote", "reply": reply, "author": "", "pv": ""})
        elif tag == "span" and "schema.skype.com/Mention" in itemtype:
            self._push()
            self._ctx.append({"tag": tag, "kind": "mention"})
        elif tag == "img":
            self._emit(self._image(a))
        elif tag == "table":
            self._newline()
        elif tag == "tr":
            self._row = []
        elif tag in ("td", "th"):
            self._push()
            self._ctx.append({"tag": tag, "kind": "cell"})
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._newline()
            self._emit("**")
            self._ctx.append({"tag": tag, "kind": "heading"})
        elif tag == "pre":
            self._newline()
            self._emit("```\n")
            self._pre += 1
        elif tag == "code" and not self._pre:
            self._emit("`")
            self._ctx.append({"tag": tag, "kind": "code"})
        elif tag == "hr":
            self._newline()
            self._emit("---\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("style", "script"):
            self._skip = max(self._skip - 1, 0)
            return
        if tag in ("ul", "ol"):
            if self._lists:
                self._lists.pop()
            self._newline()
            return
        if tag == "li":
            self._newline()
            return
        if tag == "tr":
            if self._row is not None:
                self._emit("| " + " | ".join(self._row) + " |\n")
            self._row = None
            return
        if tag == "pre":
            self._pre = max(self._pre - 1, 0)
            self._newline()
            self._emit("```\n")
            return
        ctx = self._pop_ctx(tag)
        if ctx is None:
            return
        kind = ctx["kind"]
        if kind == "block":
            self._newline()
        elif kind in ("bold", "italic", "strike"):
            self._close_emphasis(ctx)
        elif kind == "code":
            self._emit("`")
        elif kind == "heading":
            self._emit("**\n")
        elif kind == "link":
            self._end_link(ctx)
        elif kind == "mention":
            name = " ".join(self._pop().split()).lstrip("@")
            self._emit(f"@{name}" if name else "")
        elif kind == "cell":
            cell = " ".join(self._pop().split())
            if self._row is not None:
                self._row.append(cell)
        elif kind == "reply_author":
            self._parent_quote()["author"] = " ".join(self._pop().split())
        elif kind == "preview":
            self._parent_quote()["pv"] = " ".join(self._pop().split())
        elif kind == "quote":
            self._end_quote(ctx)

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._pre:
            self._emit(data)
        else:
            self._emit(data.replace("\xa0", " ").replace("\n", " "))

    def _open_emphasis(self, tag: str, kind: str, marker: str) -> None:
        self._ctx.append({"tag": tag, "kind": kind, "marker": marker, "at": len(self._stack[-1])})
        self._emit(marker)

    def _close_emphasis(self, ctx: dict[str, Any]) -> None:
        """Close bold/italic/strike; an element holding only whitespace leaves no markers."""
        marker, at = ctx["marker"], ctx["at"]
        chunk = self._stack[-1]
        inner = "".join(chunk[at + 1 :]) if at < len(chunk) else ""
        if inner.strip():
            self._emit(marker)
        else:
            del chunk[at:]
            self._emit(inner)

    # -- element endings
    def _pop_ctx(self, tag: str) -> dict[str, Any] | None:
        for i in range(len(self._ctx) - 1, -1, -1):
            if self._ctx[i]["tag"] == tag:
                ctx = self._ctx[i]
                del self._ctx[i:]  # anything left open inside is abandoned (malformed HTML)
                return ctx
        return None

    def _in_reply(self) -> bool:
        return any(c["kind"] == "quote" and c["reply"] for c in self._ctx)

    def _parent_quote(self) -> dict[str, Any]:
        return next(c for c in reversed(self._ctx) if c["kind"] == "quote")

    def _end_link(self, ctx: dict[str, Any]) -> None:
        label = " ".join(self._pop().split())
        href = str(ctx.get("href") or "")
        if href.startswith(("http://", "https://")) and label and label != href:
            self._emit(f"[{label}]({href})")
        else:
            self._emit(label or href)

    def _end_quote(self, ctx: dict[str, Any]) -> None:
        body = self._pop().strip()
        if ctx["reply"]:
            who = tidy_name(ctx["author"]) or "someone"
            preview = _preview(ctx["pv"], 120)
            self._newline()
            self._emit(f'> ↪ reply to {who}: "{preview}"\n' if preview else f"> ↪ reply to {who}\n")
            return
        if body:
            self._newline()
            self._emit("\n".join(f"> {line}" if line else ">" for line in body.split("\n")) + "\n")

    @staticmethod
    def _image(a: dict[str, str]) -> str:
        itemtype = a.get("itemtype", "")
        alt = a.get("alt", "").strip()
        if "schema.skype.com/Emoji" in itemtype:
            return alt
        if alt and alt.lower() not in {"image", "picture"}:
            return f"[image: {alt}]"
        return "[image]"

    def markdown(self) -> str:
        while len(self._stack) > 1:  # unterminated links/quotes: keep their text
            text = self._pop()
            self._emit(text)
        text = self._text()
        lines = [line.rstrip() for line in text.split("\n")]
        if not self._pre:
            lines = [re.sub(r"(?<=\S)[ \t]{2,}", " ", line) for line in lines]
        return _MANY_BLANKS.sub("\n\n", "\n".join(lines)).strip()


def html_to_markdown(content: str | None) -> str:
    """Teams message HTML as Markdown. Plain text passes through unchanged."""
    if not content:
        return ""
    if "<" not in content:
        return content.replace("\xa0", " ").strip()
    parser = _HtmlToMarkdown()
    try:
        parser.feed(content)
        parser.close()
    except Exception:  # malformed markup must never fail a sync
        return re.sub(r"<[^>]+>", " ", content).strip()
    return parser.markdown()


# --------------------------------------------------------------- non-text messages


def _format_duration(seconds: int) -> str:
    hours, rest = divmod(max(seconds, 0), 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m"
    return f"{secs}s"


def describe_call_event(content: str | None) -> str:
    """One line for an ``Event/Call`` message (call started / ended / missed)."""
    xml = content or ""
    names = [tidy_name(n) for n in re.findall(r"<displayName>(.*?)</displayName>", xml, re.S)]
    names = [n for n in dict.fromkeys(names) if n]
    durations = [int(d) for d in re.findall(r"<duration>(\d+)</duration>", xml)]
    if "<missed" in xml:
        return "📞 Missed call"
    if "<ended" in xml:
        text = "📞 Call ended"
        if durations:
            text += f" after {_format_duration(max(durations))}"
        if names:
            text += f" (participants: {', '.join(names)})"
        return text
    if "<started" in xml:
        return "📞 Call started"
    return ""  # bare call bookkeeping (ringing, joining) says nothing worth keeping


def describe_recording(content: str | None) -> str:
    """One line when a recording is ready (or failed); progress chunks are noise -> ``""``."""
    status = re.search(r'RecordingStatus\s+status="([^"]*)"', content or "")
    state = status.group(1).lower() if status else "success"
    if state in ("success", ""):
        return "🎥 Meeting recording available"
    if state in ("failure", "failed", "error"):
        return "🎥 Meeting recording failed"
    return ""


def properties_of(raw: dict[str, Any]) -> dict[str, Any]:
    props = raw.get("properties")
    return props if isinstance(props, dict) else {}


def _json_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip().startswith("["):
        try:
            parsed = json.loads(value)
        except ValueError:
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def attachment_names(raw: dict[str, Any]) -> list[str]:
    """File names attached to a message (``properties.files`` is a JSON string)."""
    names: list[str] = []
    for item in _json_list(properties_of(raw).get("files")):
        if isinstance(item, dict):
            name = item.get("fileName") or item.get("title") or item.get("name")
            if name:
                names.append(str(name))
    return list(dict.fromkeys(names))  # the same file is often listed more than once


def reaction_counts(raw: dict[str, Any]) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    for item in _json_list(properties_of(raw).get("emotions")):
        if isinstance(item, dict) and item.get("key"):
            out.append((str(item["key"]), len(item.get("users") or [])))
    return [(k, c) for k, c in out if c]


def is_deleted(raw: dict[str, Any]) -> bool:
    return bool(properties_of(raw).get("deletetime"))


def is_system(raw: dict[str, Any]) -> bool:
    return str(raw.get("messagetype") or "").startswith(SYSTEM_PREFIX)


def arrival(raw: dict[str, Any]) -> datetime | None:
    """When the message arrived (UTC). Falls back to ``composetime``."""
    for key in ("originalarrivaltime", "composetime"):
        value = raw.get(key)
        if not value:
            continue
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            continue
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def day_of(raw: dict[str, Any]) -> str | None:
    when = arrival(raw)
    return when.astimezone(UTC).strftime("%Y-%m-%d") if when else None


def message_fingerprint(raw: dict[str, Any]) -> str:
    """Stable digest of the parts of a message that can change (text, edits, reactions...)."""
    props = properties_of(raw)
    reactions = ",".join(f"{k}:{c}" for k, c in reaction_counts(raw))
    parts = (
        str(raw.get("id")),
        str(raw.get("version") or ""),
        str(props.get("edittime") or ""),
        str(props.get("deletetime") or ""),
        hashlib.sha1((raw.get("content") or "").encode("utf-8")).hexdigest()[:12],
        reactions,
        ",".join(attachment_names(raw)),
    )
    return hashlib.sha1("\x1f".join(parts).encode("utf-8")).hexdigest()[:16]


def version_for(fingerprints: list[str]) -> str:
    """Version string for a day digest: message count + hash of every fingerprint."""
    digest = hashlib.sha1("\n".join(sorted(fingerprints)).encode("utf-8")).hexdigest()[:12]
    return f"{len(fingerprints)}:{digest}"


# --------------------------------------------------------------------- rendering


@dataclass
class TeamsMessage:
    """One message prepared for rendering."""

    id: str
    when: datetime
    user: str
    text: str
    reply_to: str = ""  # preview of the channel post this replies to
    subject: str = ""
    files: list[str] = field(default_factory=list)
    reactions: list[tuple[str, int]] = field(default_factory=list)
    edited: bool = False
    event: bool = False  # calls / recordings / membership events (not written by a person)


def _preview(text: str, limit: int = 60) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def thread_preview(text: str) -> str:
    return _preview(text)


def format_message(message: TeamsMessage) -> str:
    """One message as Markdown (multi-line bodies keep their line breaks)."""
    stamp = message.when.strftime("%H:%M")
    if message.event:
        return f"_[{stamp}] {message.text}_"
    prefix = f"**[{stamp}] {message.user or 'unknown'}**"
    if message.reply_to:
        prefix = f'↳ {prefix} _(reply in thread "{message.reply_to}")_'
    body = (message.text or "").strip()
    if message.subject:
        body = f"**{message.subject}**\n{body}" if body else f"**{message.subject}**"
    lines = body.split("\n") if body else [""]
    if lines[0].startswith(">"):  # a quoted reply: start the body on its own line
        lines.insert(0, "")
    text = f"{prefix}: {lines[0]}".rstrip()
    if len(lines) > 1:
        text += "\n" + "\n".join(f"  {line}" if line else "" for line in lines[1:])
    extras: list[str] = []
    if message.files:
        extras.append("files: " + ", ".join(message.files))
    if message.reactions:
        extras.append("reactions: " + ", ".join(f"{n} x{c}" for n, c in message.reactions))
    if message.edited:
        extras.append("edited")
    if extras:
        text += f"\n  _({'; '.join(extras)})_"
    return text


def render_day_markdown(
    *,
    conversation: str,
    kind: str,
    day: str,
    messages: list[TeamsMessage],
) -> str:
    """Markdown digest of one conversation on one (UTC) day."""
    ordered: list[TeamsMessage] = []
    for m in sorted(messages, key=lambda m: (m.when, m.id)):
        if ordered and m.event and ordered[-1].event and ordered[-1].text == m.text:
            continue  # the service repeats the same call/recording event
        ordered.append(m)
    speakers = sorted({m.user for m in ordered if m.user and not m.event})
    count = sum(1 for m in ordered if not m.event)
    lines = [
        f"# {conversation} - {day}",
        "",
        f"- **Conversation type**: {kind}",
        f"- **Date**: {day} (times are UTC)",
        f"- **Messages**: {count}",
    ]
    if speakers:
        lines.append(f"- **Participants**: {', '.join(speakers)}")
    lines += ["", "## Messages", ""]
    lines.append("\n\n".join(format_message(m) for m in ordered))
    return "\n".join(lines).rstrip() + "\n"
