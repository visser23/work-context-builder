"""Figma source: the text of Design and FigJam files, over Figma's REST API.

One Markdown document per configured file. No agent is involved; it needs a Figma
personal access token (scopes ``file_content:read`` and ``file_metadata:read``) stored
with ``workctx auth set <token_ref>``.

Figma meters the calls very differently, and low (View / Collab) seats get very few file
downloads a month, so each sync asks the cheap ``/meta`` endpoint whether a file changed
and downloads it only when it did, never more than ``max_downloads_per_month`` times.
Slides decks cannot be read: the API answers "File type not supported by this endpoint".

Strictly read-only: only ``GET`` is used, and the token only ever goes to
``api.figma.com``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from workctx.config import FigmaSource, figma_file_key
from workctx.corpus import write_text_atomic
from workctx.models import ChangeAction, DiscoveredChange, SourceType, SyncCheckpoint
from workctx.secrets import get_secret
from workctx.sources.base import Source
from workctx.state import StateDB

logger = logging.getLogger(__name__)

API_BASE = "https://api.figma.com/v1"
TIMEOUT_SECONDS = 300.0
META_ATTEMPTS = 3
MAX_RETRY_WAIT_SECONDS = 90.0
BUDGET_WINDOW = timedelta(days=30)
FAILED_RETRY_AFTER = timedelta(days=7)

# editorType in API responses -> (name people use, URL path)
_KINDS = {
    "figma": ("Figma Design", "design"),
    "figjam": ("FigJam", "board"),
    "slides": ("Figma Slides", "slides"),
}
_HEADED = frozenset({"SECTION", "SLIDE"})  # headings at any depth
_TOP_HEADED = frozenset({"FRAME", "COMPONENT", "COMPONENT_SET", "INSTANCE", "GROUP"})
_PASS_THROUGH = frozenset({"SLIDE_GRID", "SLIDE_ROW"})


class FigmaError(RuntimeError):
    """A file could not be read; the message says what to do about it."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status  # Figma's HTTP status, if it answered


class FigmaRateLimitedError(FigmaError):
    def __init__(self, retry_after: float) -> None:
        hours = retry_after / 3600
        when = f"about {hours / 24:.0f} day(s)" if hours > 48 else f"about {hours:.1f} hour(s)"
        if retry_after < 120:
            when = f"{retry_after:.0f} seconds"
        super().__init__(f"Figma's rate limit is used up; try again in {when}")
        self.retry_after = retry_after


class FigmaClient:
    """The two read-only calls this source makes."""

    def __init__(self, token: str, *, client: httpx.Client | None = None) -> None:
        self._token = token
        self._http = client or httpx.Client(timeout=TIMEOUT_SECONDS, follow_redirects=False)

    def close(self) -> None:
        self._http.close()

    def meta(self, key: str) -> dict[str, Any]:
        """Name, editor type and last change of a file (cheap)."""
        for attempt in range(1, META_ATTEMPTS + 1):
            try:
                data = self._get(f"/files/{key}/meta")
            except FigmaRateLimitedError as exc:
                if attempt == META_ATTEMPTS or exc.retry_after > MAX_RETRY_WAIT_SECONDS:
                    raise
                time.sleep(exc.retry_after)
                continue
            meta = data.get("file", data)
            return meta if isinstance(meta, dict) else {}
        raise AssertionError("unreachable")

    def file(self, key: str) -> dict[str, Any]:
        """The whole document tree (expensive: never retried)."""
        return self._get(f"/files/{key}")

    def _reason(self, resp: httpx.Response) -> str:
        """Figma's own explanation (such as the missing scope), never the token."""
        try:
            text = str(resp.json().get("err") or "")
        except (ValueError, AttributeError):
            return ""
        text = " ".join(text.replace(self._token, "***").split())[:200]
        return f". Figma says: {text}" if text else ""

    def _get(self, path: str) -> dict[str, Any]:
        try:
            resp = self._http.get(f"{API_BASE}{path}", headers={"X-Figma-Token": self._token})
        except httpx.HTTPError as exc:
            raise FigmaError(f"could not reach Figma ({type(exc).__name__})") from exc
        if resp.status_code == 429:
            try:
                wait = float(resp.headers.get("Retry-After", 60))
            except ValueError:
                wait = 60.0
            raise FigmaRateLimitedError(max(1.0, wait))
        if resp.status_code != 200:
            code = resp.status_code
            if code in (401, 403):
                problem = (
                    "Figma refused the token or access to this file (expired token, missing "
                    "scope, or no permission)"
                )
            elif code == 404:
                problem = "Figma cannot find this file for your account"
            elif code == 400:
                problem = "Figma refused the request (the file may be too large or unsupported)"
            else:
                problem = f"Figma returned HTTP {code}"
            raise FigmaError(f"{problem}{self._reason(resp)}", status=code)
        try:
            data = resp.json()
        except ValueError as exc:
            raise FigmaError("Figma returned a response that is not JSON") from exc
        if not isinstance(data, dict):
            raise FigmaError("Figma returned an unexpected response")
        return data


class _Heading:
    """A heading that is written only once there is something to put under it."""

    def __init__(self, level: int, title: Any) -> None:
        self.text = f"{'#' * min(level, 6)} {' '.join(str(title).split())}"
        self.written = False
        self.seen: set[str] = set()  # designs repeat the same labels hundreds of times


def _loose_first(children: list[Any]) -> list[dict[str, Any]]:
    """Text sitting directly on a page goes before the frames, not under the last one."""
    headed = _HEADED | _TOP_HEADED | _PASS_THROUGH
    return sorted(
        (c for c in children if isinstance(c, dict)), key=lambda c: c.get("type") in headed
    )


def render_file(data: dict[str, Any], *, name: str, kind: str, changed: str) -> str:
    """Markdown of every piece of visible text, grouped by page and frame/section/slide."""
    lines = [f"# {name}", "", f"*{kind} file, last changed {changed or 'unknown'}*"]
    found = 0

    def walk(node: dict[str, Any], *, top: bool, path: tuple[_Heading, ...]) -> None:
        nonlocal found
        if node.get("visible") is False:
            return
        node_type = str(node.get("type") or "")
        if node_type in _HEADED or (top and node_type in _TOP_HEADED):
            path = (*path, _Heading(len(path) + 2, node.get("name") or node_type.title()))
        text = node.get("characters")
        if isinstance(text, str) and text.strip() and text.strip() not in path[-1].seen:
            path[-1].seen.add(text.strip())
            pending = [h for h in path if not h.written]
            for heading in pending:
                lines.extend(["", heading.text])
                heading.written = True
            if pending or not found:
                lines.append("")
            found += 1
            lines.append("- " + text.strip().replace("\r", "").replace("\n", "\n  "))
        for child in node.get("children") or []:
            if isinstance(child, dict):
                walk(child, top=top and node_type in _PASS_THROUGH, path=path)

    for page in (data.get("document") or {}).get("children") or []:
        if not isinstance(page, dict):
            continue
        heading = (_Heading(2, page.get("name") or "Page"),)
        for child in _loose_first(page.get("children") or []):
            walk(child, top=True, path=heading)

    if not found:
        lines.extend(["", "No text was found in this file."])
    return "\n".join(lines) + "\n"


class FigmaAdapter(Source):
    """One Markdown document per configured Figma file."""

    def __init__(
        self,
        config: FigmaSource,
        *,
        state_dir: Path | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.config = config
        self._ledger = state_dir / f"figma-{config.name}.json" if state_dir else None
        self._http_client = http_client
        self._memory: dict[str, Any] = {}  # the ledger when there is no state_dir

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def source_type(self) -> SourceType:
        return SourceType.FIGMA

    def keys(self) -> list[str]:
        return list(dict.fromkeys(figma_file_key(f) for f in self.config.files))

    def get_current_ids(self) -> set[str]:
        return set(self.keys())

    # -- budget --------------------------------------------------------------------

    def _load_ledger(self) -> dict[str, Any]:
        """Downloads spent and files Figma would not hand over, kept between runs."""
        data: Any = None
        if self._ledger and self._ledger.exists():
            with contextlib.suppress(OSError, ValueError):
                data = json.loads(self._ledger.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = self._memory
        since = (datetime.now(UTC) - BUDGET_WINDOW).isoformat()
        downloads = data.get("downloads") or []
        return {
            "downloads": [d for d in downloads if isinstance(d, str) and d >= since],
            "failed": dict(data.get("failed") or {}),
        }

    def _record_download(self, key: str, version: str, error: str | None = None) -> None:
        ledger = self._load_ledger()
        now = datetime.now(UTC).isoformat()
        ledger["downloads"].append(now)
        if error:
            ledger["failed"][key] = {"version": version, "at": now, "error": error}
        else:
            ledger["failed"].pop(key, None)
        self._memory = ledger
        if self._ledger:
            write_text_atomic(self._ledger, json.dumps(ledger))

    def _earlier_failure(self, key: str, version: str) -> str | None:
        """Why this version of a file failed recently, so it is not paid for again."""
        entry = self._load_ledger()["failed"].get(key)
        since = (datetime.now(UTC) - FAILED_RETRY_AFTER).isoformat()
        if entry and entry.get("version") == version and entry.get("at", "") >= since:
            return str(entry.get("error") or "the last download failed")
        return None

    # -- discovery -----------------------------------------------------------------

    def discover_changes(
        self,
        db: StateDB,
        checkpoint: SyncCheckpoint | None,
        *,
        full: bool = False,
    ) -> list[DiscoveredChange]:
        token = get_secret(self.config.token_ref)
        if not token:
            raise RuntimeError(
                f"{self.name}: no Figma token. Run: workctx auth set {self.config.token_ref}"
            )
        stored = {o.source_id: o for o in db.get_objects_for_source(self.name)}
        client = FigmaClient(token, client=self._http_client)
        changes: list[DiscoveredChange] = []
        errors: list[str] = []
        blocked: FigmaError | None = None  # set once downloads are rate limited
        try:
            for key in self.keys():
                try:
                    meta = client.meta(key)
                    version = f"{meta.get('last_touched_at') or ''}|{meta.get('version') or ''}"
                    existing = stored.get(key)
                    if (
                        not full
                        and existing
                        and not existing.last_error
                        and existing.source_version == version
                    ):
                        continue
                    if str(meta.get("editorType") or "").lower() == "slides":
                        raise FigmaError(
                            f"'{meta.get('name') or key}' is a Slides deck, which Figma's API "
                            "cannot read; export it to PDF instead"
                        )
                    failure = None if full else self._earlier_failure(key, version)
                    if failure:
                        raise FigmaError(f"{failure} (not retried until the file changes)")
                    if blocked:
                        raise blocked
                    if len(self._load_ledger()["downloads"]) >= self.config.max_downloads_per_month:
                        logger.warning(
                            "Figma/%s: %d downloads in the last 30 days, the configured limit; "
                            "'%s' waits",
                            self.name,
                            self.config.max_downloads_per_month,
                            meta.get("name") or key,
                        )
                        continue
                    try:
                        data = client.file(key)
                    except FigmaRateLimitedError as exc:
                        blocked = exc
                        raise
                    except FigmaError as exc:
                        # Figma answered, so the call was probably counted against us.
                        if exc.status not in (None, 401, 403):
                            self._record_download(key, version, str(exc))
                        raise
                    self._record_download(key, version)
                    changes.append(self._change(key, meta, data, version, stored))
                except FigmaError as exc:
                    errors.append(f"{key}: {exc}")
        finally:
            if self._http_client is None:
                client.close()
        for error in errors:
            logger.warning("Figma/%s: %s", self.name, error)
        if errors and len(errors) == len(self.keys()):
            raise RuntimeError(f"{self.name}: no Figma file could be read. {errors[0]}")
        return changes

    def _change(
        self,
        key: str,
        meta: dict[str, Any],
        data: dict[str, Any],
        version: str,
        stored: dict[str, Any],
    ) -> DiscoveredChange:
        editor = str(data.get("editorType") or meta.get("editorType") or "figma").lower()
        kind, path = _KINDS.get(editor, ("Figma", "design"))
        name = str(data.get("name") or meta.get("name") or key)
        touched = str(meta.get("last_touched_at") or data.get("lastModified") or "")
        updated: datetime | None = None
        with contextlib.suppress(ValueError):
            updated = datetime.fromisoformat(touched.replace("Z", "+00:00"))
        return DiscoveredChange(
            source_id=key,
            source_key=name,
            title=name,
            source_url=f"https://www.figma.com/{path}/{key}",
            source_version=version,
            source_updated_at=updated,
            action=ChangeAction.UPDATE if key in stored else ChangeAction.ADD,
            content_text=render_file(data, name=name, kind=kind, changed=touched[:10]),
        )
