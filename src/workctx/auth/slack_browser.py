"""Slack calls made by the browser itself, for sign-ins Slack ties to that browser.

Slack now binds some sessions to the browser that created them (Device Bound Session
Credentials): the ``d`` cookie copied into any other HTTP client is refused with
``dbsc_cookie_invalid``. Rather than work around that protection, this module leaves the
cookies where they are and asks a headless browser on the signed-in profile to send each
request, as the web client does. It offers the ``post`` method of ``httpx.Client``, which
is all :class:`workctx.sources.slack.SlackClient` needs.

Playwright objects may only be used from the thread that made them, so one worker thread
owns the browser. It gives the profile up when idle, and at least every minute, so other
sources that need the same profile are not starved.
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
from collections import deque
from collections.abc import Iterator
from concurrent.futures import Future
from typing import Any
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

IDLE_SECONDS = 15.0
"""Close the browser after this long with nothing to send."""
HOLD_SECONDS = 60.0
"""Longest one browser session keeps the profile while requests keep coming."""
YIELD_SECONDS = 0.5
"""Pause between sessions so another source can take the profile."""
BATCH_SIZE = 4
REFRESH_WAIT_MS = 5_000

# Takes [[url, form], ...]; also used to check a session from the signed-in client page.
FETCH_JS = """async (requests) => Promise.all(requests.map(async ([url, form]) => {
  try {
    const r = await fetch(url, {method: 'POST', body: new URLSearchParams(form),
      credentials: 'include', redirect: 'manual', signal: AbortSignal.timeout(60000)});
    return {status: r.type === 'opaqueredirect' ? 302 : r.status,
            retryAfter: r.headers.get('Retry-After'), text: await r.text()};
  } catch (e) {
    return {status: 0, error: String((e && e.name) || e)};
  }
}))"""

_Job = tuple[str, dict[str, str], "Future[dict[str, Any]]"]


@contextlib.contextmanager
def _browser_page(profile: str) -> Iterator[Any]:
    """A headless page on the signed-in ``profile`` (tests replace this)."""
    from playwright.sync_api import sync_playwright

    from workctx.auth.sharepoint import _BROWSER_LOCK, get_profile_dir
    from workctx.auth.webtokens import _launch_context
    from workctx.browsers import configure_browsers_path, ensure_chromium

    configure_browsers_path()  # before the driver starts: never run from a cache dir
    with _BROWSER_LOCK, sync_playwright() as p:
        ensure_chromium(p)
        context = _launch_context(p, get_profile_dir(profile), True)
        try:
            yield context.new_page()
        finally:
            context.close()


def _is_slack_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and host.endswith(".slack.com") and not parsed.username


def _is_bound_error(result: dict[str, Any]) -> bool:
    try:
        data = json.loads(result.get("text") or "")
    except ValueError:
        return False
    return isinstance(data, dict) and str(data.get("error") or "").startswith("dbsc_")


class SlackBrowserTransport:
    """``post`` Slack Web API requests from inside the signed-in browser."""

    def __init__(
        self,
        profile: str,
        client_url: str,
        *,
        idle_seconds: float = IDLE_SECONDS,
        hold_seconds: float = HOLD_SECONDS,
    ) -> None:
        self._profile = profile
        self._client_url = client_url
        self._idle = idle_seconds
        self._hold = hold_seconds
        self._jobs: deque[_Job] = deque()
        self._cond = threading.Condition()
        self._worker: threading.Thread | None = None
        self._stopping = False

    def post(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Send one request. The browser adds its own cookies; the token goes in the form."""
        if not _is_slack_url(url):
            raise ValueError(f"refusing to send Slack credentials to {url!r}")
        token = (headers or {}).get("Authorization", "").removeprefix("Bearer ")
        future: Future[dict[str, Any]] = Future()
        with self._cond:
            self._jobs.append((url, {**(data or {}), "token": token}, future))
            if self._worker is None:
                self._worker = threading.Thread(
                    target=self._work, name="slack-browser", daemon=True
                )
                self._worker.start()
            self._cond.notify_all()
        result = future.result()
        request = httpx.Request("POST", url)
        if not result.get("status"):
            raise httpx.TransportError(
                f"Slack browser request failed: {result.get('error')}", request=request
            )
        retry_after = result.get("retryAfter")
        return httpx.Response(
            result["status"],
            headers={"Retry-After": retry_after} if retry_after else {},
            content=str(result.get("text") or "").encode(),
            request=request,
        )

    def close(self) -> None:
        """Finish anything queued and shut the browser. The transport can be used again."""
        with self._cond:
            worker = self._worker
            self._stopping = True
            self._cond.notify_all()
        if worker:
            worker.join(timeout=60)
        with self._cond:
            self._stopping = False

    # -- worker thread -------------------------------------------------------------

    def _work(self) -> None:
        while True:
            try:
                self._serve()
            except Exception as exc:
                logger.warning("Slack browser session failed: %s", type(exc).__name__)
                with self._cond:
                    queued, self._jobs = self._jobs, deque()
                self._fail(list(queued), exc)
            with self._cond:
                if not self._jobs:
                    self._worker = None
                    return
            time.sleep(YIELD_SECONDS)

    def _serve(self) -> None:
        """One browser session: send batches until idle or the hold time is up."""
        with _browser_page(self._profile) as page:
            until = time.monotonic() + self._hold
            while time.monotonic() < until:
                batch = self._take()
                if not batch:
                    return
                self._send(page, batch)

    def _take(self) -> list[_Job]:
        with self._cond:
            if not self._jobs and not self._stopping:
                self._cond.wait(self._idle)
            return [self._jobs.popleft() for _ in range(min(BATCH_SIZE, len(self._jobs)))]

    def _send(self, page: Any, batch: list[_Job]) -> None:
        by_origin: dict[str, list[_Job]] = {}
        for job in batch:
            by_origin.setdefault(f"https://{urlparse(job[0]).hostname}", []).append(job)
        try:
            for origin, jobs in by_origin.items():
                results = self._fetch(page, origin, jobs)
                stale = [i for i, result in enumerate(results) if _is_bound_error(result)]
                if stale:
                    # The short-lived bound cookie lapsed: let the web client renew it.
                    page.goto(self._client_url, wait_until="domcontentloaded", timeout=60_000)
                    page.wait_for_timeout(REFRESH_WAIT_MS)
                    again = self._fetch(page, origin, [jobs[i] for i in stale])
                    for i, result in zip(stale, again, strict=True):
                        results[i] = result
                for (_url, _form, future), result in zip(jobs, results, strict=True):
                    future.set_result(result)
        except Exception as exc:
            self._fail(batch, exc)
            raise  # the page may be dead: start a fresh browser for what is left

    @staticmethod
    def _fetch(page: Any, origin: str, jobs: list[_Job]) -> list[dict[str, Any]]:
        if not str(page.url).startswith(f"{origin}/"):
            # A tiny same-origin page: loading the real client could mark messages read.
            page.goto(f"{origin}/robots.txt", wait_until="domcontentloaded", timeout=60_000)
        return list(page.evaluate(FETCH_JS, [[url, form] for url, form, _ in jobs]))

    @staticmethod
    def _fail(jobs: list[_Job], exc: Exception) -> None:
        for url, _form, future in jobs:
            if not future.done():
                error = httpx.TransportError(
                    f"Slack browser request failed: {type(exc).__name__}",
                    request=httpx.Request("POST", url),
                )
                future.set_exception(error)
