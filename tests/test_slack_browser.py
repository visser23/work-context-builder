"""Slack requests sent from inside the browser, for browser-bound sign-ins."""

from __future__ import annotations

import contextlib
import json

import httpx
import pytest

from workctx.auth import slack_browser as sb
from workctx.auth import webtokens as wt

API = "https://d.slack.com/api/auth.test"
CLIENT = "https://app.slack.com/client/T1/"
OK = {"status": 200, "text": '{"ok": true}'}
BOUND = {"status": 200, "text": '{"ok": false, "error": "dbsc_cookie_invalid"}'}
REAL_PROBE = wt.probe_slack_session


class Page:
    def __init__(self, *results):
        self.results = list(results)
        self.url = "about:blank"
        self.visited, self.sent = [], []

    def goto(self, url, **_kw):
        self.url = url
        self.visited.append(url)

    def wait_for_timeout(self, _ms):
        pass

    def evaluate(self, _script, requests):
        self.sent.extend(requests)
        return [dict(self.results.pop(0)) for _ in requests]


@pytest.fixture
def browser(monkeypatch):
    def install(page):
        @contextlib.contextmanager
        def fake(_profile):
            yield page

        monkeypatch.setattr(sb, "_browser_page", fake)
        return sb.SlackBrowserTransport("p", CLIENT, idle_seconds=0.05)

    return install


def post(transport, url=API):
    return transport.post(url, headers={"Authorization": "Bearer xoxc-1"}, data={"limit": "1"})


def test_request_is_sent_by_the_browser_with_the_token_in_the_form(browser):
    page = Page(OK)
    transport = browser(page)
    assert post(transport).json() == {"ok": True}
    assert page.visited == ["https://d.slack.com/robots.txt"]  # never the full client
    assert page.sent == [[API, {"limit": "1", "token": "xoxc-1"}]]
    transport.close()


def test_a_lapsed_bound_cookie_is_renewed_by_the_web_client_once(browser):
    page = Page(BOUND, OK)
    transport = browser(page)
    assert post(transport).json() == {"ok": True}
    assert CLIENT in page.visited and len(page.sent) == 2
    transport.close()


def test_throttling_reaches_the_caller(browser):
    transport = browser(Page({"status": 429, "retryAfter": "7", "text": ""}))
    resp = post(transport)
    assert resp.status_code == 429 and resp.headers["Retry-After"] == "7"
    transport.close()


def test_a_failed_fetch_is_a_transport_error(browser):
    transport = browser(Page({"status": 0, "error": "TimeoutError"}))
    with pytest.raises(httpx.TransportError):
        post(transport)
    transport.close()


def test_a_browser_that_will_not_start_fails_the_request_not_the_process(monkeypatch):
    @contextlib.contextmanager
    def broken(_profile):
        raise RuntimeError("no browser")
        yield

    monkeypatch.setattr(sb, "_browser_page", broken)
    transport = sb.SlackBrowserTransport("p", CLIENT, idle_seconds=0.05)
    with pytest.raises(httpx.TransportError):
        post(transport)
    transport.close()


def test_credentials_only_go_to_slack(browser):
    with pytest.raises(ValueError):
        post(browser(Page()), "https://evil.example/api/auth.test")


# -- recognising a bound session ------------------------------------------------------


class Ctx:
    def __init__(self, *names):
        self.names = names

    def cookies(self):
        return [{"name": n, "value": "v", "domain": ".slack.com"} for n in self.names]


def a_session():
    return wt.SlackSession([wt.SlackTeam("T1", "n", "d", "https://d.slack.com", "xoxc-1")], "ck")


def test_the_direct_probe_recognises_a_bound_login(monkeypatch):
    body = {"ok": False, "error": "dbsc_cookie_invalid"}
    monkeypatch.setattr(wt.httpx, "post", lambda *a, **k: httpx.Response(200, json=body))
    assert REAL_PROBE(a_session()) == wt.SLACK_BROWSER_BOUND


@pytest.mark.parametrize(
    ("body", "bound"),
    [({"ok": True}, True), ({"ok": False, "error": "invalid_auth"}, None)],
)
def test_a_bound_login_is_checked_from_the_page(monkeypatch, body, bound):
    monkeypatch.setattr(wt, "probe_slack_session", lambda _s: wt.SLACK_BROWSER_BOUND)
    page = Page({"status": 200, "text": json.dumps(body)})
    accepted = wt._accept_slack_session(page, Ctx(), a_session())
    assert (accepted.browser_bound if accepted else None) is bound


def test_a_login_with_a_bound_cookie_is_never_sent_outside_the_browser(monkeypatch):
    sent = []
    monkeypatch.setattr(wt, "probe_slack_session", lambda s: sent.append(s))
    accepted = wt._accept_slack_session(Page(OK), Ctx("d", "dbd"), a_session())
    assert accepted.browser_bound and sent == []


def test_adapter_uses_the_browser_only_for_bound_sessions(slack_api):
    from workctx.config import SlackSource
    from workctx.sources.slack import SlackAdapter

    adapter = SlackAdapter(SlackSource(name="slack", client_url=CLIENT, sharepoint_source="p"))
    plain = adapter._client(slack_api.team, a_session())
    assert not isinstance(plain._http, sb.SlackBrowserTransport)
    adapter.close()
    bound = wt.SlackSession([slack_api.team], "ck", browser_bound=True)
    assert isinstance(adapter._client(slack_api.team, bound)._http, sb.SlackBrowserTransport)
    adapter.close()


# -- throttling -----------------------------------------------------------------------


def throttled_client(monkeypatch, refusals):
    from workctx.sources import slack as sl

    waits = []
    monkeypatch.setattr(sl.time, "sleep", waits.append)
    left = [refusals]

    def handler(_request):
        if left[0]:
            left[0] -= 1
            return httpx.Response(429, headers={"Retry-After": "10"})
        return httpx.Response(200, json={"ok": True})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    return sl.SlackClient(a_session().teams[0], "d=ck", client=http), waits


def test_a_long_run_of_throttling_is_waited_out(monkeypatch):
    client, waits = throttled_client(monkeypatch, refusals=12)
    assert client.call("conversations.replies") == {"ok": True}
    assert waits and all(0 < w <= 10 for w in waits)


def test_endless_throttling_gives_up_with_a_clear_error(monkeypatch):
    from workctx.sources import slack as sl

    client, _waits = throttled_client(monkeypatch, refusals=1000)
    with pytest.raises(sl.SlackApiError, match="retries_exhausted"):
        client.call("conversations.replies")
