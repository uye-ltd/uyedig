from pathlib import Path

import httpx
import pytest

from uyedig import AlbumQuery, LookupConfig, TrackQuery, lookup
from uyedig.core import (
    EntityKind,
    Link,
    LinkTarget,
    LookupContext,
    RecordCandidate,
    RecordKey,
    RelationKind,
    SourceError,
    TextKind,
)
from uyedig.sources._http import HttpResources
from uyedig.sources._search import pick_hit
from uyedig.sources.adapters.bleep import BleepAdapter
from uyedig.sources.adapters.bleep.parse import page_partial as bleep_page
from uyedig.sources.adapters.bleep.parse import search_hits as bleep_hits

FIXTURES = Path(__file__).resolve().parents[3] / "fixtures"


def test_bleep_saved_pages() -> None:
    key = RecordKey(artist="Burial", title="Untrue", kind=EntityKind.ALBUM)
    search = (FIXTURES / "bleep/pages/search_untrue.html").read_bytes()
    picked = pick_hit(key, bleep_hits(search))
    assert picked is not None
    assert picked.url.endswith("-burial-untrue")

    page = (FIXTURES / "bleep/pages/untrue.html").read_bytes()
    partial = bleep_page(page, "https://bleep.com/release/288787-burial-untrue", key)
    assert isinstance(partial.candidate, RecordCandidate)
    assert partial.candidate.title == "Untrue"
    assert partial.candidate.date == "2007-11-05"
    assert partial.texts[0].kind is TextKind.SHOP
    assert "Archangel" in partial.texts[0].body
    assert {tag.name for tag in partial.tags} == {"Bass", "Dubstep"}


def test_bleep_live_search_result_page() -> None:
    # Captured from https://bleep.com/release/13113-burial-untrue through TRAWL
    # on 2026-12-14: the live search returns this release, whose genre module
    # publishes Bass alone, unlike the 288787 page's Bass and Dubstep rows.
    page = (FIXTURES / "bleep/pages/13113.html").read_bytes()
    partial = bleep_page(page, "https://bleep.com/release/13113-burial-untrue", None)
    assert isinstance(partial.candidate, RecordCandidate)
    assert partial.candidate.title == "Untrue"
    assert partial.candidate.url == "https://bleep.com/release/13113-burial-untrue"
    assert {tag.name for tag in partial.tags} == {"Bass"}


def test_bleep_missing_page() -> None:
    with pytest.raises(SourceError):
        bleep_page(b"<html></html>", "https://bleep.com/release/missing", None)


@pytest.mark.asyncio
async def test_bleep_searches_titles_and_reads_the_matching_release() -> None:
    seen: list[httpx.URL] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        page = "search_untrue" if request.url.path == "/search/query" else "untrue"
        return httpx.Response(200, content=(FIXTURES / f"bleep/pages/{page}.html").read_bytes())

    config = LookupConfig.model_validate(
        {
            "http": {"retries": 0, "escalation": []},
            "sources": {"bleep": {"html_transports": ["httpx"], "rate": 1000}},
        }
    )
    dossier = await lookup(
        AlbumQuery(artist="Burial", title="Untrue"),
        config,
        include=("bleep",),
        transport=httpx.MockTransport(respond),
    )

    search, release = seen
    assert dict(search.params) == {"q": "Untrue"}
    assert release.path.endswith("-burial-untrue")
    assert dossier.errors == []
    assert [text.kind for text in dossier.texts] == [TextKind.SHOP]
    assert {tag.name for tag in dossier.tags} == {"Bass", "Dubstep"}


@pytest.mark.asyncio
async def test_bleep_relates_a_listed_track_to_its_release() -> None:
    url = "https://bleep.com/release/288787-burial-untrue"
    seen: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, content=(FIXTURES / "bleep/pages/untrue.html").read_bytes())

    config = LookupConfig.model_validate(
        {
            "http": {"retries": 0, "escalation": []},
            "sources": {"bleep": {"html_transports": ["httpx"], "rate": 1000}},
        }
    )
    adapter = BleepAdapter(config, HttpResources(transport=httpx.MockTransport(respond)))
    query = TrackQuery(artist="Burial", title="Archangel")
    link = Link(service="bleep", url=url, target=LinkTarget.ALBUM, sources=[])
    try:
        partial = await adapter.lookup(query, LookupContext(query=query, links=[link]))
    finally:
        await adapter.aclose()

    assert seen == [url]
    assert isinstance(partial.candidate, RecordCandidate)
    assert (partial.candidate.kind, partial.candidate.title) == (EntityKind.TRACK, "Archangel")
    [relation] = partial.relations
    assert (relation.kind, relation.target.name) == (RelationKind.APPEARS_ON, "Untrue")
