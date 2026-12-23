"""The Figma REST source."""

from __future__ import annotations

import httpx
import pytest

from workctx.config import FigmaSource, figma_file_key
from workctx.corpus import build_output_path
from workctx.models import SourceType
from workctx.sources import figma as fg

KEY = "AbCdEf1234567890abcdef"
OTHER = "ZyXwVu0987654321zyxwvu"

DOCUMENT = {
    "name": "Brand",
    "editorType": "slides",
    "document": {
        "children": [
            {
                "type": "CANVAS",
                "name": "Page 1",
                "children": [
                    {
                        "type": "SLIDE_GRID",
                        "children": [
                            {
                                "type": "SLIDE",
                                "name": "Intro",
                                "children": [{"type": "TEXT", "characters": "Hello\nthere"}],
                            },
                            {"type": "SLIDE", "name": "Empty", "children": []},
                        ],
                    },
                    {"type": "STICKY", "characters": "A note"},
                    {"type": "TEXT", "characters": "hidden", "visible": False},
                ],
            }
        ]
    },
}


@pytest.mark.parametrize(
    "value",
    [
        KEY,
        f"https://www.figma.com/design/{KEY}/Name?node-id=1-2",
        f"https://figma.com/board/{KEY}",
        f"https://www.figma.com/slides/{KEY}/Deck",
    ],
)
def test_file_key_from_links(value):
    assert figma_file_key(value) == KEY


def test_a_link_to_somewhere_else_is_rejected():
    with pytest.raises(ValueError):
        FigmaSource(name="f", files=[f"https://evil.example/design/{KEY}"])


def test_render_groups_text_and_skips_hidden_and_empty():
    text = fg.render_file(DOCUMENT, name="Brand", kind="Figma Slides", changed="2026-01-02")
    assert text.count("## Page 1") == 1 and "### Intro" in text
    assert text.index("- A note") < text.index("### Intro")
    assert "- Hello\n  there" in text and "- A note" in text
    assert "hidden" not in text and "Empty" not in text


class Fake:
    def __init__(self):
        self.calls = []
        self.touched = "2026-01-02T00:00:00Z"
        self.file_status = 200
        self.meta_status = 200
        self.editor = "figma"

    def handler(self, request):
        assert request.url.host == "api.figma.com" and request.method == "GET"
        assert request.headers["X-Figma-Token"] == "tok"
        path = request.url.path
        self.calls.append(path)
        if path.endswith("/meta"):
            if self.meta_status != 200:
                return httpx.Response(self.meta_status)
            return httpx.Response(
                200,
                json={
                    "file": {
                        "name": "Brand",
                        "last_touched_at": self.touched,
                        "editorType": self.editor,
                    }
                },
            )
        if self.file_status == 429:
            return httpx.Response(429, headers={"Retry-After": "400000"})
        return httpx.Response(self.file_status, json=DOCUMENT)

    def downloads(self):
        return [c for c in self.calls if not c.endswith("/meta")]


class Stored:
    def __init__(self, source_id, version):
        self.source_id, self.source_version, self.last_error = source_id, version, None


class DB:
    def __init__(self, *objects):
        self.objects = list(objects)

    def get_objects_for_source(self, _name):
        return self.objects


def adapter(tmp_path, monkeypatch, fake, files=(KEY,), **kw):
    monkeypatch.setattr(fg, "get_secret", lambda _ref: "tok")
    config = FigmaSource(name="figma", files=list(files), **kw)
    client = httpx.Client(transport=httpx.MockTransport(fake.handler))
    return fg.FigmaAdapter(config, state_dir=tmp_path, http_client=client)


def test_a_changed_file_is_downloaded_and_an_unchanged_one_is_not(tmp_path, monkeypatch):
    fake = Fake()
    source = adapter(tmp_path, monkeypatch, fake)
    (change,) = source.discover_changes(DB(), None)
    assert change.title == "Brand" and change.source_url.endswith(f"/slides/{KEY}")
    again = source.discover_changes(DB(Stored(KEY, change.source_version)), None)
    assert again == [] and len(fake.downloads()) == 1


def test_downloads_stop_at_the_monthly_cap_across_runs(tmp_path, monkeypatch):
    fake = Fake()
    first = adapter(tmp_path, monkeypatch, fake, max_downloads_per_month=1)
    assert len(first.discover_changes(DB(), None)) == 1
    second = adapter(tmp_path, monkeypatch, fake, max_downloads_per_month=1)
    assert second.discover_changes(DB(), None) == []
    assert len(fake.downloads()) == 1


def test_a_used_up_allowance_is_not_retried_for_other_files(tmp_path, monkeypatch):
    fake = Fake()
    fake.file_status = 429
    source = adapter(tmp_path, monkeypatch, fake, files=(KEY, OTHER))
    with pytest.raises(RuntimeError, match="try again in about 5 day"):
        source.discover_changes(DB(), None)
    assert len(fake.downloads()) == 1


def test_a_refused_token_fails_the_source(tmp_path, monkeypatch):
    fake = Fake()
    fake.meta_status = 403
    with pytest.raises(RuntimeError, match="refused the token"):
        adapter(tmp_path, monkeypatch, fake).discover_changes(DB(), None)


def test_a_missing_token_says_how_to_add_one(tmp_path, monkeypatch):
    source = adapter(tmp_path, monkeypatch, Fake())
    monkeypatch.setattr(fg, "get_secret", lambda _ref: None)
    with pytest.raises(RuntimeError, match="workctx auth set workctx/figma"):
        source.discover_changes(DB(), None)


def test_output_path():
    path = build_output_path(SourceType.FIGMA, "figma", KEY, title="Brand: Work/2026")
    assert path.startswith("figma/figma/brand") and path.endswith(".md")


def test_a_refusal_passes_on_figmas_reason_without_the_token():
    body = {"status": 403, "err": "Invalid scope for tok"}
    http = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(403, json=body)))
    with pytest.raises(fg.FigmaError, match=r"Figma says: Invalid scope for \*\*\*"):
        fg.FigmaClient("tok", client=http).meta(KEY)


def test_a_refused_file_is_not_paid_for_again_until_it_changes(tmp_path, monkeypatch, caplog):
    fake = Fake()
    fake.file_status = 400
    for _ in range(2):
        with pytest.raises(RuntimeError, match="too large or unsupported"):
            adapter(tmp_path, monkeypatch, fake).discover_changes(DB(), None)
    assert len(fake.downloads()) == 1
    fake.touched, fake.file_status = "2026-02-03T00:00:00Z", 200
    assert len(adapter(tmp_path, monkeypatch, fake).discover_changes(DB(), None)) == 1
    assert len(fake.downloads()) == 2


def test_a_repeated_label_is_listed_once_in_each_section():
    def frame(name):
        labels = [{"type": "TEXT", "characters": "Sign up"}] * 3
        return {"type": "FRAME", "name": name, "children": labels}

    page = {"type": "CANVAS", "name": "P", "children": [frame("One"), frame("Two")]}
    text = fg.render_file({"document": {"children": [page]}}, name="n", kind="k", changed="")
    assert text.count("- Sign up") == 2


def test_a_slides_deck_is_refused_without_spending_a_download(tmp_path, monkeypatch):
    fake = Fake()
    fake.editor = "slides"
    with pytest.raises(RuntimeError, match="export it to PDF"):
        adapter(tmp_path, monkeypatch, fake).discover_changes(DB(), None)
    assert fake.downloads() == []
