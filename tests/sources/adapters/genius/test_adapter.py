import json

import httpx
import pytest
from pydantic import SecretStr

from uyedig.core import Capability, EntityKind, LookupContext, RelationKind, TextKind
from uyedig.sources import GeniusSettings, LookupConfig, PerSourceSettings, parse_query
from uyedig.sources._http import HttpResources
from uyedig.sources.adapters.genius import GeniusAdapter
from uyedig.sources.adapters.genius.parse import lyrics

SONG = {
    "id": 42,
    "title": "Example Song",
    "url": "https://genius.com/Example-song-lyrics",
    "primary_artist": {"name": "Example Artist"},
    "description": {"plain": "A song about weather."},
    "writer_artists": [{"name": "A Writer"}],
    "producer_artists": [{"name": "A Producer"}],
    "song_relationships": [
        {
            "relationship_type": "samples",
            "songs": [{"title": "Earlier Song", "primary_artist": {"name": "Another Artist"}}],
        },
    ],
}


def response(request: httpx.Request) -> httpx.Response:
    payload: dict[str, object]
    if request.url.path == "/search":
        payload = {"response": {"hits": [{"result": SONG}]}}
    elif request.url.path == "/songs/42":
        payload = {"response": {"song": SONG}}
    elif request.url.path == "/referents":
        payload = {
            "response": {
                "referents": [
                    {
                        "annotations": [
                            {
                                "body": {"plain": "An explanation."},
                                "url": "https://genius.com/annotations/1",
                            },
                        ],
                    },
                ],
            },
        }
    else:
        return httpx.Response(
            200,
            text='<div data-lyrics-container="true">First line<br>Second line</div>',
        )
    return httpx.Response(200, content=json.dumps(payload).encode())


@pytest.mark.asyncio
async def test_song_facts_and_lyrics() -> None:
    config = LookupConfig(
        sources=PerSourceSettings(genius=GeniusSettings(token=SecretStr("test-token"))),
    )
    adapter = GeniusAdapter(config, HttpResources(transport=httpx.MockTransport(response)))
    query = parse_query("Example Artist - Example Song", kind=EntityKind.TRACK)
    try:
        partial = await adapter.lookup(query, LookupContext(query=query))
    finally:
        await adapter.aclose()

    assert partial.candidate is not None
    assert {text.kind for text in partial.texts} == {
        TextKind.EDITORIAL,
        TextKind.USER,
        TextKind.LYRICS,
    }
    assert (
        next(text.body for text in partial.texts if text.kind is TextKind.LYRICS)
        == "First line\nSecond line"
    )
    assert {credit.role for credit in partial.credits} == {"writer", "producer"}
    assert partial.relations[0].kind is RelationKind.SAMPLES
    assert partial.errors == []


@pytest.mark.asyncio
async def test_page_requests_use_the_configured_user_agent_without_the_token() -> None:
    seen: dict[str, httpx.Headers] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen[request.url.host] = request.headers
        return response(request)

    settings = GeniusSettings(token=SecretStr("test-token"), user_agent="custom-agent")
    adapter = GeniusAdapter(
        LookupConfig(sources=PerSourceSettings(genius=settings)),
        HttpResources(transport=httpx.MockTransport(handler)),
    )
    query = parse_query("Example Artist - Example Song", kind=EntityKind.TRACK)
    try:
        await adapter.lookup(query, LookupContext(query=query))
    finally:
        await adapter.aclose()

    assert seen["api.genius.com"]["user-agent"] == "custom-agent"
    assert seen["genius.com"]["user-agent"] == "custom-agent"
    assert "authorization" not in seen["genius.com"]


def test_empty_lyrics() -> None:
    assert lyrics(b"<html></html>") == ""


@pytest.mark.asyncio
async def test_missing_song() -> None:
    def empty(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"response": {"hits": []}})

    config = LookupConfig(
        sources=PerSourceSettings(genius=GeniusSettings(token=SecretStr("test-token"))),
    )
    adapter = GeniusAdapter(config, HttpResources(transport=httpx.MockTransport(empty)))
    query = parse_query("Example Artist - Example Song", kind=EntityKind.TRACK)
    try:
        with pytest.raises(Exception, match="no matching Genius song"):
            await adapter.lookup(query, LookupContext(query=query))
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_blocked_page_keeps_api_facts() -> None:
    def blocked(request: httpx.Request) -> httpx.Response:
        if request.url.host == "genius.com":
            return httpx.Response(403, text="Just a moment...")
        return response(request)

    config = LookupConfig(
        sources=PerSourceSettings(genius=GeniusSettings(token=SecretStr("test-token"))),
    )
    adapter = GeniusAdapter(config, HttpResources(transport=httpx.MockTransport(blocked)))
    query = parse_query("Example Artist - Example Song", kind=EntityKind.TRACK)
    try:
        partial = await adapter.lookup(query, LookupContext(query=query))
    finally:
        await adapter.aclose()

    assert partial.candidate is not None
    assert any(text.kind is TextKind.EDITORIAL for text in partial.texts)
    assert all(text.kind is not TextKind.LYRICS for text in partial.texts)
    assert partial.errors


@pytest.mark.asyncio
async def test_failed_annotations_keep_the_song() -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/referents":
            return httpx.Response(200, text="<html>")
        return response(request)

    config = LookupConfig(
        sources=PerSourceSettings(genius=GeniusSettings(token=SecretStr("test-token"))),
    )
    adapter = GeniusAdapter(config, HttpResources(transport=httpx.MockTransport(broken)))
    query = parse_query("Example Artist - Example Song", kind=EntityKind.TRACK)
    try:
        partial = await adapter.lookup(query, LookupContext(query=query))
    finally:
        await adapter.aclose()

    assert {text.kind for text in partial.texts} == {TextKind.EDITORIAL, TextKind.LYRICS}
    assert len(partial.errors) == 1


@pytest.mark.asyncio
async def test_annotations_and_lyrics_are_skipped_without_the_texts_facet() -> None:
    config = LookupConfig(
        sources=PerSourceSettings(genius=GeniusSettings(token=SecretStr("test-token"))),
    )
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return response(request)

    adapter = GeniusAdapter(config, HttpResources(transport=httpx.MockTransport(handler)))
    query = parse_query("Example Artist - Example Song", kind=EntityKind.TRACK)
    wanted = LookupContext(query=query, facets=frozenset({Capability.CREDITS}))
    try:
        partial = await adapter.lookup(query, wanted)
    finally:
        await adapter.aclose()

    assert partial.credits
    assert not partial.texts
    assert seen == ["/search", "/songs/42"]


@pytest.mark.asyncio
async def test_song_html_reaches_trawl_without_the_api_token() -> None:
    api_headers: dict[str, str] = {}
    scrapes: list[dict[str, object]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.genius.com":
            api_headers.update(request.headers)
            return response(request)
        if request.url.host == "genius.com":
            return httpx.Response(
                403,
                headers={"cf-mitigated": "challenge"},
                text="Just a moment...",
            )
        assert request.url.path == "/scrape"
        payload = json.loads(request.content)
        scrapes.append(payload)
        return httpx.Response(
            200,
            json={
                "url": "https://genius.com/Example-song-lyrics",
                "html": '<div data-lyrics-container="true">First line<br>Second line</div>',
                "statusCode": 200,
                "tier": 1,
                "sessionCached": False,
            },
        )

    config = LookupConfig.model_validate(
        {
            "sources": {"genius": {"token": "test-token"}},
            "http": {"browser_backend": "trawl", "retries": 0, "escalation": ["browser"]},
        },
    )
    adapter = GeniusAdapter(config, HttpResources(transport=httpx.MockTransport(handle)))
    query = parse_query("Example Artist - Example Song", kind=EntityKind.TRACK)
    try:
        partial = await adapter.lookup(query, LookupContext(query=query))
    finally:
        await adapter.aclose()

    assert api_headers["authorization"] == "Bearer test-token"
    (scrape,) = scrapes
    assert (scrape["url"], scrape.get("method")) == ("https://genius.com/Example-song-lyrics", None)
    assert scrape["maxTier"] == 3
    trawl_headers = scrape.get("headers")
    assert not isinstance(trawl_headers, dict) or "authorization" not in trawl_headers
    assert next(text.body for text in partial.texts if text.kind is TextKind.LYRICS) == (
        "First line\nSecond line"
    )


@pytest.mark.asyncio
async def test_annotations_continue_to_the_next_page() -> None:
    pages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/referents":
            return response(request)
        page = request.url.params["page"]
        pages.append(page)
        annotation = {
            "body": {"plain": f"Note {page}."},
            "url": f"https://genius.com/annotations/{page}",
        }
        following = 2 if page == "1" else None
        referents = {"referents": [{"annotations": [annotation]}], "next_page": following}
        return httpx.Response(200, json={"response": referents})

    config = LookupConfig(
        sources=PerSourceSettings(genius=GeniusSettings(token=SecretStr("test-token"))),
    )
    adapter = GeniusAdapter(config, HttpResources(transport=httpx.MockTransport(handler)))
    query = parse_query("Example Artist - Example Song", kind=EntityKind.TRACK)
    try:
        partial = await adapter.lookup(query, LookupContext(query=query))
    finally:
        await adapter.aclose()

    assert pages == ["1", "2"]
    assert [text.body for text in partial.texts if text.kind is TextKind.USER] == [
        "Note 1.",
        "Note 2.",
    ]
