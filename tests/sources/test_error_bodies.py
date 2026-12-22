import html
import json
from pathlib import Path

import httpx
import pytest

from uyedig.core import EntityKind, LookupContext, NotFoundError, Partial, SourceError
from uyedig.sources import LookupConfig, parse_query
from uyedig.sources._adapter import HttpAdapter
from uyedig.sources._http import HttpResources, ResponseCache
from uyedig.sources.adapters.bandcamp import BandcampAdapter
from uyedig.sources.adapters.deezer import DeezerAdapter
from uyedig.sources.adapters.lastfm import LastfmAdapter
from uyedig.sources.adapters.ra import ResidentAdvisorAdapter

ALBUM = parse_query("Band - Record", EntityKind.ALBUM)
TRACK_URL = "https://www.deezer.com/track/1"
BANDCAMP_URL = "https://band.bandcamp.com/album/record"

type Answer = tuple[int, bytes]


async def look_up(
    adapter: type[HttpAdapter],
    cache_path: Path,
    answers: dict[str, list[Answer]],
    seen: list[str],
    query: str | None = None,
) -> Partial:
    """Run one lookup on a fresh client; each path serves its answers in turn, then the last."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        seen.append(path)
        queue = answers.get(path, [(404, b"missing")])
        status, body = queue.pop(0) if len(queue) > 1 else queue[0]
        return httpx.Response(status, content=body)

    config = LookupConfig.model_validate(
        {
            "sources": {
                "bandcamp": {"rate": 1000},
                "deezer": {"rate": 1000},
                "lastfm": {"rate": 1000, "api_key": "k3y"},
                "ra": {"rate": 1000},
            },
            "http": {"retries": 0, "escalation": []},
        },
    )
    cache = ResponseCache(cache_path)
    found = adapter(config, HttpResources(cache=cache, transport=httpx.MockTransport(handler)))
    parsed = ALBUM if query is None else parse_query(query)
    try:
        return await found.lookup(parsed, LookupContext(query=parsed))
    finally:
        await found.aclose()
        cache.close()


def answer(body: object) -> Answer:
    return 200, json.dumps(body).encode()


DEEZER_TRACK = answer({"id": 1, "title": "Song", "link": TRACK_URL, "artist": {"name": "Band"}})
DEEZER_QUOTA = answer(
    {"error": {"type": "QuotaException", "message": "Quota limit exceeded", "code": 4}}
)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [DEEZER_QUOTA, (200, b"<html>busy</html>")])
async def test_deezer_error_is_not_cached(tmp_path: Path, error: Answer) -> None:
    cache = tmp_path / "cache.sqlite"
    answers = {
        "/track/1": [error, (200, b"<html></html>"), DEEZER_TRACK],
    }
    seen: list[str] = []

    # The API and the page share the path: the API answers first, then the page.
    with pytest.raises(SourceError, match="no record data"):
        await look_up(DeezerAdapter, cache, answers, seen, TRACK_URL)
    partial = await look_up(DeezerAdapter, cache, answers, seen, TRACK_URL)

    assert partial.candidate is not None
    assert seen == ["/track/1"] * 3


@pytest.mark.asyncio
async def test_deezer_missing_record_stays_cached(tmp_path: Path) -> None:
    cache = tmp_path / "cache.sqlite"
    answers = {
        "/track/1": [
            answer({"error": {"type": "DataException", "message": "no data", "code": 800}})
        ]
    }
    seen: list[str] = []

    for _ in range(2):
        with pytest.raises(NotFoundError, match="Deezer API has no data: no data"):
            await look_up(DeezerAdapter, cache, answers, seen, TRACK_URL)

    assert seen == ["/track/1"]


@pytest.mark.asyncio
async def test_deezer_page_of_another_kind_is_cached_as_missing(tmp_path: Path) -> None:
    cache = tmp_path / "cache.sqlite"
    album_url = "https://www.deezer.com/track/2"
    # The API answers with a quota error, then the page redirects to an album.
    redirect = {"location": "https://www.deezer.com/album/3"}
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.url.host}{request.url.path}")
        if request.url.host == "api.deezer.com":
            return httpx.Response(200, content=DEEZER_QUOTA[1])
        if request.url.path == "/track/2":
            return httpx.Response(302, headers=redirect)
        return httpx.Response(200, content=b"<html></html>")

    config = LookupConfig.model_validate(
        {"sources": {"deezer": {"rate": 1000}}, "http": {"retries": 0, "escalation": []}},
    )
    query = parse_query(album_url)
    for _ in range(2):
        store = ResponseCache(cache)
        found = DeezerAdapter(
            config, HttpResources(cache=store, transport=httpx.MockTransport(handler))
        )
        try:
            with pytest.raises(NotFoundError, match="wrong record kind"):
                await found.lookup(query, LookupContext(query=query))
        finally:
            await found.aclose()
            store.close()

    assert seen.count("www.deezer.com/track/2") == 1


LASTFM_ALBUM = answer({"album": {"name": "Record", "artist": "Band"}})
LASTFM_EMPTY = answer({})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [answer({"error": 16, "message": "temporarily unavailable"}), (200, b"<html>busy</html>")],
)
async def test_lastfm_error_is_not_cached(tmp_path: Path, error: Answer) -> None:
    cache = tmp_path / "cache.sqlite"
    # getInfo fails once; the optional methods that follow share the path.
    answers = {"/2.0/": [error, LASTFM_ALBUM, LASTFM_EMPTY]}
    seen: list[str] = []

    with pytest.raises(SourceError):
        await look_up(LastfmAdapter, cache, answers, seen)
    partial = await look_up(LastfmAdapter, cache, answers, seen)

    assert partial.candidate is not None
    assert seen[:2] == ["/2.0/", "/2.0/"]


@pytest.mark.asyncio
async def test_lastfm_missing_record_stays_cached(tmp_path: Path) -> None:
    cache = tmp_path / "cache.sqlite"
    answers = {"/2.0/": [answer({"error": 6, "message": "Album not found"})]}
    seen: list[str] = []

    for _ in range(2):
        with pytest.raises(NotFoundError, match="Album not found"):
            await look_up(LastfmAdapter, cache, answers, seen)

    assert seen == ["/2.0/"]


RA_SEARCH = answer({"data": {"search": [{"value": "Band - Record", "contentUrl": "/reviews/1"}]}})
RA_REVIEW = answer(
    {
        "data": {
            "review": {
                "type": "ALBUM",
                "title": "Band - Record",
                "content": "<p>Review.</p>",
                "artists": [{"name": "Band"}],
            }
        }
    }
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "message"),
    [
        (answer({"errors": [{"message": "down"}]}), "GraphQL returned errors"),
        ((200, b"<html>busy</html>"), "invalid Resident Advisor GraphQL response"),
    ],
)
async def test_ra_error_is_not_cached(tmp_path: Path, error: Answer, message: str) -> None:
    cache = tmp_path / "cache.sqlite"
    answers = {"/graphql": [error, RA_SEARCH, RA_REVIEW]}
    seen: list[str] = []

    with pytest.raises(SourceError, match=message):
        await look_up(ResidentAdvisorAdapter, cache, answers, seen)
    partial = await look_up(ResidentAdvisorAdapter, cache, answers, seen)

    assert [text.body for text in partial.texts] == ["Review."]
    assert seen == ["/graphql"] * 3


def bandcamp_page() -> Answer:
    tralbum = {"id": 1, "item_type": "album", "artist": "Band", "current": {"title": "Record"}}
    return 200, f'<div data-tralbum="{html.escape(json.dumps(tralbum))}"></div>'.encode()


@pytest.mark.asyncio
async def test_bandcamp_page_without_data_is_not_cached(tmp_path: Path) -> None:
    cache = tmp_path / "cache.sqlite"
    answers = {"/album/record": [(200, b"<html></html>"), bandcamp_page()]}
    seen: list[str] = []

    with pytest.raises(SourceError, match="no release data"):
        await look_up(BandcampAdapter, cache, answers, seen, BANDCAMP_URL)
    partial = await look_up(BandcampAdapter, cache, answers, seen, BANDCAMP_URL)

    assert partial.candidate is not None
    assert seen.count("/album/record") == 2


@pytest.mark.asyncio
async def test_bandcamp_invalid_autocomplete_is_not_cached(tmp_path: Path) -> None:
    cache = tmp_path / "cache.sqlite"
    autocomplete = "/api/bcsearch_public_api/1/autocomplete_elastic"
    hit = {"type": "a", "id": 1, "name": "Record", "band_name": "Band"}
    results = answer({"auto": {"results": [hit | {"item_url_path": BANDCAMP_URL}]}})
    answers = {
        autocomplete: [(200, b"<html>busy</html>"), results],
        "/search": [(200, b"<html></html>")],
        "/album/record": [bandcamp_page()],
    }
    seen: list[str] = []

    # The first lookup falls back to the HTML search, which lists nothing.
    with pytest.raises(NotFoundError):
        await look_up(BandcampAdapter, cache, answers, seen)
    partial = await look_up(BandcampAdapter, cache, answers, seen)

    assert partial.candidate is not None
    assert seen.count(autocomplete) == 2
