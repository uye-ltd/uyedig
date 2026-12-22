import asyncio
import html
import json
from collections.abc import Mapping
from datetime import UTC, datetime

import httpx
import pytest

from uyedig.core import (
    BlockedError,
    Capability,
    EntityKind,
    ErrorKind,
    IdKind,
    Link,
    LinkTarget,
    LookupContext,
    NotFoundError,
    Provenance,
    Query,
    RecordCandidate,
    RecordIdentity,
    RecordKey,
    RelationKind,
    SourceError,
    UnresolvedQuery,
    merge,
)
from uyedig.core.deadline import adapter_deadline
from uyedig.sources import LookupConfig, parse_query
from uyedig.sources import _adapter as adapter_module
from uyedig.sources._http import HttpResources
from uyedig.sources.adapters.bandcamp import BandcampAdapter
from uyedig.sources.adapters.bandcamp.adapter import (
    MOBILE_API,
    SEARCH_API,
    SEARCH_PAGE,
    _search_text,
)

ALBUM = "https://band.bandcamp.com/album/record"
TRACK = "https://band.bandcamp.com/track/song"
CHALLENGE = b"<html><title>Client Challenge</title><script src='/_fs-ch-x/a.js'></script></html>"

type Route = tuple[int, bytes]


def page(
    item_type: str,
    item_id: int,
    title: str,
    *,
    tracks: list[dict[str, object]] | None = None,
    album_url: str | None = None,
) -> bytes:
    tralbum = {
        "id": item_id,
        "item_type": item_type,
        "artist": "Band",
        "url": ALBUM if item_type == "album" else TRACK,
        "album_url": album_url,
        "current": {"title": title, "band_id": 7, "release_date": "01 Jan 2020 00:00:00 GMT"},
        "trackinfo": tracks or [],
    }
    ld: dict[str, object] = {
        "@type": "MusicAlbum" if item_type == "album" else "MusicRecording",
        "name": title,
        "keywords": ["drone"],
        "publisher": {"@id": "https://band.bandcamp.com", "name": "Band"},
    }
    if album_url:
        ld["inAlbum"] = {"name": "Record", "byArtist": {"name": "Band"}}
    return (
        f'<div data-tralbum="{html.escape(json.dumps(tralbum))}"></div>'
        f'<script type="application/ld+json">{json.dumps(ld)}</script>'
    ).encode()


def details(item_id: int, item_type: str, label: str | None = None) -> bytes:
    tags = [{"name": "drone"}, {"name": "Town", "isloc": True}]
    body = {"id": item_id, "type": item_type, "title": "Record", "label": label,
            "band": {"band_id": 7, "name": "Band"}, "tralbum_artist": "Band",
            "bandcamp_url": ALBUM, "tags": tags}  # fmt: skip
    return json.dumps(body).encode()


ALBUM_PAGE = page(
    "album",
    1,
    "Record",
    tracks=[{"id": 2, "title": "Song", "title_link": "/track/song"}],
)
TRACK_PAGE = page("track", 2, "Song", album_url="/album/record")


def adapter(routes: Mapping[str, Route], seen: list[str] | None = None) -> BandcampAdapter:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url.copy_with(query=None))
        if seen is not None:
            seen.append(f"{request.method} {url}")
        status, body = routes.get(url, (404, b"missing"))
        return httpx.Response(status, content=body)

    config = LookupConfig.model_validate(
        {"sources": {"bandcamp": {"rate": 1000}}, "http": {"retries": 0, "escalation": []}},
    )
    return BandcampAdapter(config, HttpResources(transport=httpx.MockTransport(handler)))


def search(*results: dict[str, object]) -> Route:
    return 200, json.dumps({"auto": {"results": list(results)}}).encode()


def result(
    item_type: str,
    item_id: int,
    name: str,
    url: str,
    band: str = "Band",
) -> dict[str, object]:
    return {"type": item_type, "id": item_id, "name": name, "band_id": 7, "band_name": band,
            "item_url_path": url}  # fmt: skip


def context(query: Query, *bandcamp: str) -> LookupContext:
    links = [
        Link(
            service="bandcamp",
            url=url,
            target=LinkTarget.ALBUM,
            sources=[Provenance(source="mb")],
        )
        for url in bandcamp
    ]
    return LookupContext(query=query, links=links)


@pytest.mark.asyncio
async def test_query_url_is_read_with_the_mobile_api() -> None:
    query = parse_query(ALBUM)
    found = adapter({ALBUM: (200, ALBUM_PAGE), MOBILE_API: (200, details(1, "a", "Label"))})

    partial = await found.lookup(query, LookupContext(query=query))

    assert found.resolves(query)
    assert partial.candidate is not None
    assert partial.candidate.ids == {IdKind.BANDCAMP_ALBUM: "1"}
    assert isinstance(partial.candidate, RecordCandidate)
    assert [label.name for label in partial.candidate.labels] == ["Label"]
    assert [tag.name for tag in partial.tags] == ["drone"]


@pytest.mark.asyncio
async def test_track_query_follows_the_track_page_of_an_album_link() -> None:
    query = parse_query("Band - Song", EntityKind.TRACK)
    seen: list[str] = []
    found = adapter({ALBUM: (200, ALBUM_PAGE), TRACK: (200, TRACK_PAGE)}, seen)

    partial = await found.lookup(query, context(query, ALBUM))

    assert partial.candidate is not None
    assert partial.candidate.kind is EntityKind.TRACK
    assert f"GET {TRACK}" in seen
    assert RelationKind.APPEARS_ON in {r.kind for r in partial.relations}


@pytest.mark.asyncio
async def test_track_missing_from_the_album() -> None:
    query = parse_query("Band - Other", EntityKind.TRACK)
    found = adapter({ALBUM: (200, ALBUM_PAGE)})

    with pytest.raises(NotFoundError, match="not on the Bandcamp album"):
        await found.lookup(query, context(query, ALBUM))


@pytest.mark.asyncio
async def test_album_query_moves_from_a_track_page_to_its_album() -> None:
    query = parse_query("Band - Record", EntityKind.ALBUM)
    found = adapter({TRACK: (200, TRACK_PAGE), ALBUM: (200, ALBUM_PAGE)})

    partial = await found.lookup(query, context(query, TRACK))

    assert partial.candidate is not None
    assert partial.candidate.kind is EntityKind.ALBUM


@pytest.mark.asyncio
async def test_track_page_without_album() -> None:
    query = parse_query("Band - Record", EntityKind.ALBUM)
    found = adapter({TRACK: (200, page("track", 2, "Song"))})

    with pytest.raises(NotFoundError, match="names no album"):
        await found.lookup(query, context(query, TRACK))


@pytest.mark.asyncio
async def test_page_without_release_data() -> None:
    query = parse_query(ALBUM)

    with pytest.raises(SourceError, match="no release data"):
        await adapter({ALBUM: (200, b"<html></html>")}).lookup(query, LookupContext(query=query))


@pytest.mark.asyncio
async def test_nothing_to_search_for() -> None:
    query = UnresolvedQuery(url="https://example.com/x")

    with pytest.raises(NotFoundError, match="neither the query"):
        await adapter({}).lookup(query, LookupContext(query=query))


@pytest.mark.asyncio
async def test_search_without_a_match() -> None:
    query = parse_query("Band - Record", EntityKind.ALBUM)
    seen: list[str] = []
    found = adapter({SEARCH_API: search(result("a", 9, "Else", ALBUM))}, seen)

    with pytest.raises(NotFoundError, match="no matching"):
        await found.lookup(query, LookupContext(query=query))
    assert f"GET {SEARCH_PAGE}" not in seen


@pytest.mark.asyncio
async def test_html_search_when_the_endpoint_fails() -> None:
    query = parse_query("Band - Record", EntityKind.ALBUM)
    search_page = (
        '<li class="searchresult"><div class="itemtype">ALBUM</div>'
        f'<div class="heading"><a href="{ALBUM}">Record</a></div>'
        '<div class="subhead">by Band</div></li>'
    ).encode()
    found = adapter(
        {SEARCH_API: (500, b"error"), SEARCH_PAGE: (200, search_page), ALBUM: (200, ALBUM_PAGE)},
    )

    partial = await found.lookup(query, LookupContext(query=query))

    assert isinstance(partial.candidate, RecordCandidate)
    assert partial.candidate.title == "Record"


@pytest.mark.asyncio
async def test_direct_page_when_both_search_routes_return_503() -> None:
    query = parse_query("Band - Record", EntityKind.ALBUM)
    seen: list[str] = []
    found = adapter(
        {
            SEARCH_API: (503, b"temporary failure"),
            SEARCH_PAGE: (503, b"temporary failure"),
            ALBUM: (200, ALBUM_PAGE),
        },
        seen,
    )

    partial = await found.lookup(query, context(query))

    assert partial.candidate is not None
    assert partial.candidate.url == ALBUM
    assert f"GET {ALBUM}" in seen


@pytest.mark.asyncio
async def test_direct_page_must_match_the_query() -> None:
    query = parse_query("Band - Record", EntityKind.ALBUM)
    found = adapter(
        {
            SEARCH_API: (503, b"temporary failure"),
            SEARCH_PAGE: (503, b"temporary failure"),
            ALBUM: (200, page("album", 1, "Other")),
        },
    )

    with pytest.raises(SourceError, match="HTTP 503"):
        await found.lookup(query, context(query))


@pytest.mark.asyncio
async def test_blocked_page_falls_back_to_the_mobile_api() -> None:
    query = parse_query("Band - Record", EntityKind.ALBUM)
    found = adapter(
        {
            SEARCH_API: search(result("a", 1, "Record", ALBUM)),
            ALBUM: (200, CHALLENGE),
            MOBILE_API: (200, details(1, "a")),
        },
    )

    partial = await found.lookup(query, LookupContext(query=query))

    assert partial.candidate is not None
    assert partial.candidate.url == ALBUM
    assert [tag.name for tag in partial.tags] == ["drone"]


@pytest.mark.asyncio
async def test_blocked_page_and_mobile_api() -> None:
    query = parse_query("Band - Record", EntityKind.ALBUM)
    found = adapter({SEARCH_API: search(result("a", 1, "Record", ALBUM)), ALBUM: (200, CHALLENGE)})

    with pytest.raises(BlockedError):
        await found.lookup(query, LookupContext(query=query))


@pytest.mark.asyncio
async def test_blocked_page_without_band_id() -> None:
    query = parse_query("Band - Record", EntityKind.ALBUM)
    hit = result("a", 1, "Record", ALBUM) | {"band_id": None}
    found = adapter({SEARCH_API: search(hit), ALBUM: (200, CHALLENGE)})

    with pytest.raises(BlockedError):
        await found.lookup(query, LookupContext(query=query))


@pytest.mark.asyncio
async def test_label_account_lists_label_releases() -> None:
    query = parse_query(ALBUM)
    grid = (
        b'<li class="music-grid-item" data-item-id="album-5"><a href="/album/other">'
        b'<p class="title">Other</p></a></li>'
    )
    found = adapter(
        {
            ALBUM: (200, ALBUM_PAGE),
            MOBILE_API: (200, details(1, "a", "Band")),
            "https://band.bandcamp.com/music": (200, grid),
        },
    )

    partial = await found.lookup(query, LookupContext(query=query))

    releases = [r for r in partial.relations if r.kind is RelationKind.LABEL_RELEASE]
    assert [r.target.name for r in releases] == ["Other"]


@pytest.mark.asyncio
async def test_label_page_is_not_read_without_the_relations_facet() -> None:
    query = parse_query(ALBUM)
    seen: list[str] = []
    found = adapter({ALBUM: (200, ALBUM_PAGE), MOBILE_API: (200, details(1, "a", "Band"))}, seen)
    wanted = LookupContext(query=query, facets=frozenset({Capability.TAGS}))

    partial = await found.lookup(query, wanted)

    assert partial.candidate is not None
    assert "GET https://band.bandcamp.com/music" not in seen


@pytest.mark.asyncio
async def test_self_released_record_does_not_read_a_label_catalog() -> None:
    query = parse_query(ALBUM)
    seen: list[str] = []
    album = ALBUM_PAGE.replace(b'"name": "Band"', b'"name": "Self-Released"')
    found = adapter(
        {ALBUM: (200, album), MOBILE_API: (200, details(1, "a", "Self-Released"))}, seen
    )

    partial = await found.lookup(query, LookupContext(query=query))

    assert isinstance(partial.candidate, RecordCandidate)
    assert [label.name for label in partial.candidate.labels] == ["Self-Released"]
    assert "GET https://band.bandcamp.com/music" not in seen
    assert all(r.kind is not RelationKind.LABEL_RELEASE for r in partial.relations)


@pytest.mark.asyncio
async def test_label_page_failure_costs_only_the_label_releases() -> None:
    query = parse_query(ALBUM)
    found = adapter({ALBUM: (200, ALBUM_PAGE), MOBILE_API: (200, details(1, "a", "Band"))})

    partial = await found.lookup(query, LookupContext(query=query))

    assert RelationKind.LABEL_RELEASE not in {r.kind for r in partial.relations}
    assert partial.candidate is not None


COMPILATION = "https://label.bandcamp.com/album/always-forever"


def compilation_page(artist: str) -> bytes:
    credited = html.escape(json.dumps({"artist": artist}))[1:-1].encode()
    return page("album", 9, "Always + Forever").replace(
        html.escape(json.dumps({"artist": "Band"}))[1:-1].encode(),
        credited,
    )


def compilation_query(label: str | None = "Label X") -> Query:
    return parse_query("VA - Always + Forever", EntityKind.ALBUM, hints={"label": label})


def compilation_adapter(band: str, seen: list[str] | None = None) -> BandcampAdapter:
    return adapter(
        {
            SEARCH_API: search(result("a", 9, "Always + Forever", COMPILATION, band)),
            COMPILATION: (200, compilation_page(band)),
        },
        seen,
    )


@pytest.mark.asyncio
async def test_compilation_credited_to_its_hinted_label_survives_the_merge() -> None:
    query = compilation_query()
    found = compilation_adapter("label x")

    partial = await found.lookup(query, LookupContext(query=query))
    dossier = merge(query, [partial], generated_at=datetime(2026, 1, 1, tzinfo=UTC))

    assert isinstance(partial.candidate, RecordCandidate)
    assert partial.candidate.artist == "Various Artists"
    assert [label.name for label in partial.candidate.labels] == ["label x"]
    assert dossier.errors == []
    assert [tag.name for tag in dossier.tags] == ["drone"]


@pytest.mark.asyncio
async def test_compilation_search_uses_the_title_and_the_label() -> None:
    bodies: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content)
        return httpx.Response(200, content=search()[1])

    config = LookupConfig.model_validate(
        {"sources": {"bandcamp": {"rate": 1000}}, "http": {"retries": 0, "escalation": []}},
    )
    found = BandcampAdapter(config, HttpResources(transport=httpx.MockTransport(handler)))

    for label in ("Label X", None):
        query = compilation_query(label)
        with pytest.raises(NotFoundError):
            await found.lookup(query, LookupContext(query=query))

    assert [json.loads(body)["search_text"] for body in bodies] == [
        "Always + Forever Label X",
        "Always + Forever",
    ]


@pytest.mark.asyncio
async def test_compilation_of_another_label_is_not_accepted() -> None:
    query = compilation_query()

    with pytest.raises(NotFoundError, match="no matching"):
        await compilation_adapter("Other Label").lookup(query, LookupContext(query=query))


@pytest.mark.asyncio
async def test_compilation_is_not_accepted_by_title_alone() -> None:
    query = compilation_query(None)

    with pytest.raises(NotFoundError, match="no matching"):
        await compilation_adapter("Label X").lookup(query, LookupContext(query=query))


@pytest.mark.asyncio
async def test_compilation_credited_to_various_artists_is_accepted() -> None:
    query = compilation_query(None)

    partial = await compilation_adapter("Various Artists").lookup(
        query,
        LookupContext(query=query),
    )

    assert isinstance(partial.candidate, RecordCandidate)
    assert partial.candidate.artist == "Various Artists"


@pytest.mark.asyncio
async def test_known_page_of_a_label_credited_compilation_survives_the_merge() -> None:
    query = compilation_query()
    found = adapter({COMPILATION: (200, compilation_page("Label X"))})

    partial = await found.lookup(query, context(query, COMPILATION))
    dossier = merge(query, [partial], generated_at=datetime(2026, 1, 1, tzinfo=UTC))

    assert all(error.kind is not ErrorKind.NO_MATCH for error in dossier.errors)
    assert isinstance(dossier.identity, RecordIdentity)
    assert dossier.identity.artist is not None
    assert dossier.identity.artist.value == "Various Artists"


@pytest.mark.asyncio
async def test_autocomplete_stays_on_httpx_while_pages_use_trawl() -> None:
    direct: list[httpx.Request] = []
    scrapes: list[dict[str, object]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "127.0.0.1":
            assert request.url.path == "/scrape"
            payload = json.loads(request.content)
            scrapes.append(payload)
            return httpx.Response(
                200,
                json={
                    "url": ALBUM,
                    "html": ALBUM_PAGE.decode(),
                    "statusCode": 200,
                    "tier": 1,
                    "sessionCached": False,
                },
            )
        direct.append(request)
        if request.url.path == "/api/bcsearch_public_api/1/autocomplete_elastic":
            status, body = search(result("a", 1, "Record", ALBUM))
            return httpx.Response(status, content=body)
        assert request.url.path == "/api/mobile/24/tralbum_details"
        return httpx.Response(200, content=details(1, "a", "Label"))

    config = LookupConfig.model_validate(
        {
            "sources": {"bandcamp": {"rate": 1000, "html_transports": ["browser"]}},
            "http": {"browser_backend": "trawl", "retries": 0, "escalation": ["browser"]},
        },
    )
    adapter = BandcampAdapter(config, HttpResources(transport=httpx.MockTransport(handle)))
    query = parse_query("Band - Record", EntityKind.ALBUM)
    try:
        partial = await adapter.lookup(query, LookupContext(query=query))
    finally:
        await adapter.aclose()

    search_request = next(
        request for request in direct if request.url.path.endswith("autocomplete_elastic")
    )
    assert search_request.method == "POST"
    assert json.loads(search_request.content)["search_text"] == "Band Record"
    (scrape,) = scrapes
    assert (scrape["url"], scrape.get("method")) == (ALBUM, None)
    assert scrape["maxTier"] == 3
    assert "hosts" not in scrape
    assert isinstance(partial.candidate, RecordCandidate)
    assert [label.name for label in partial.candidate.labels] == ["Label"]


@pytest.mark.parametrize(
    ("artist", "title", "kind", "expected"),
    [
        ("One x Two", "Waves EP", EntityKind.ALBUM, "One Two Waves"),
        ("One & Two", "Waves", EntityKind.ALBUM, "One Two Waves"),
        ("One & Two", "Waves EP", EntityKind.TRACK, "One & Two Waves EP"),
    ],
)
def test_search_text_leaves_out_optional_words(
    artist: str, title: str, kind: EntityKind, expected: str
) -> None:
    assert _search_text(RecordKey(artist, title, kind)) == expected


@pytest.mark.asyncio
async def test_failed_optional_requests_are_reported() -> None:
    query = parse_query(ALBUM)
    label_page = ALBUM_PAGE.replace(b'"name": "Band"', b'"name": "Label"')
    found = adapter({ALBUM: (200, ALBUM_PAGE), MOBILE_API: (500, b"")})
    named = adapter(
        {
            ALBUM: (200, label_page),
            MOBILE_API: (200, details(1, "a", "Label")),
            "https://band.bandcamp.com/music": (500, b""),
        },
    )

    without_details = await found.lookup(query, LookupContext(query=query))
    without_releases = await named.lookup(query, LookupContext(query=query))

    for partial in (without_details, without_releases):
        assert partial.candidate is not None
        assert [(e.source, e.status) for e in partial.errors] == [("bandcamp", 500)]


@pytest.mark.asyncio
async def test_a_slow_label_page_keeps_the_record(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter_module, "SECONDARY_RESERVE", 0.5)

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url.copy_with(query=None))
        if url == ALBUM:
            return httpx.Response(200, content=ALBUM_PAGE)
        if url == MOBILE_API:
            return httpx.Response(200, content=details(1, "a", "Band"))
        await asyncio.sleep(10)
        return httpx.Response(200)

    config = LookupConfig.model_validate(
        {"sources": {"bandcamp": {"rate": 1000}}, "http": {"retries": 0, "escalation": []}},
    )
    found = BandcampAdapter(config, HttpResources(transport=httpx.MockTransport(handler)))
    query = parse_query(ALBUM)

    async with adapter_deadline(1.0):
        partial = await found.lookup(query, LookupContext(query=query))
    await found.aclose()

    assert partial.candidate is not None
    assert [e.kind for e in partial.errors] == [ErrorKind.TIMEOUT]
