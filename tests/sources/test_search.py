from collections.abc import Callable, Mapping

import httpx
import pytest

from uyedig.core import (
    AlbumQuery,
    ArtistIdentity,
    EntityKind,
    ExternalId,
    Hints,
    IdKind,
    LabelIdentity,
    Link,
    LinkTarget,
    LookupContext,
    NotFoundError,
    Partial,
    Pass,
    Provenance,
    Query,
    RecordCandidate,
    RecordIdentity,
    RecordKey,
    Sourced,
    SourceGroup,
    TrackQuery,
    VersionInfo,
    VersionKind,
)
from uyedig.sources import LookupConfig, SourceSettings, parse_query
from uyedig.sources._http import HttpResources
from uyedig.sources._search import (
    ReviewSite,
    SearchHit,
    SearchPageAdapter,
    name_key,
    pick_hit,
    read_review,
    search_key,
)

SOURCES = [Provenance(source="musicbrainz")]


SEARCH = "https://shop.example/search"
TRACK = parse_query("Burial - Archangel", EntityKind.TRACK)


class FakeShop(SearchPageAdapter):
    """Search results are lines of 'artist|title|url'; a page holds 'artist|title'."""

    name = "fakeshop"
    group = SourceGroup.SHOPS
    pass_ = Pass.ENRICH
    capabilities = frozenset()
    service = "bandcamp"

    @property
    def settings(self) -> SourceSettings:
        return SourceSettings()

    def search_request(self, key: RecordKey) -> tuple[str, Mapping[str, str]]:
        return SEARCH, {"q": f"{key.artist} {key.title}"}

    def search_hits(self, content: bytes, url: str) -> list[SearchHit]:
        hits = []
        for line in content.decode().splitlines():
            artist, title, page = line.split("|")
            hits.append(SearchHit(page, RecordKey(artist, title, EntityKind.TRACK)))
        return hits

    def read_page(self, content: bytes, url: str, key: RecordKey | None) -> Partial:
        artist, title = content.decode().split("|")
        candidate = RecordCandidate(kind=EntityKind.TRACK, artist=artist, title=title, url=url)
        return Partial(source=self.name, candidate=candidate)


def shop(config: LookupConfig, pages: dict[str, str], requested: list[str]) -> FakeShop:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested.append(url)
        page = pages.get(url.split("?", maxsplit=1)[0])
        return httpx.Response(200, text=page) if page is not None else httpx.Response(404)

    return FakeShop(config, HttpResources(transport=httpx.MockTransport(handler)))


async def looked_up(
    adapter: FakeShop,
    query: Query = TRACK,
    context: LookupContext | None = None,
) -> Partial:
    try:
        return await adapter.lookup(query, context or LookupContext(query=query))
    finally:
        await adapter.aclose()


def hit(title: str, url: str) -> SearchHit:
    return SearchHit(url, RecordKey("Everything but the Girl", title, EntityKind.TRACK))


def test_search_key_prefers_the_query_text() -> None:
    query = parse_query("Radiohead - Paranoid Android", EntityKind.TRACK)

    key = search_key(query, LookupContext(query=query))

    assert key is not None
    assert (key.artist, key.title, key.kind) == ("Radiohead", "Paranoid Android", EntityKind.TRACK)


@pytest.mark.parametrize("artist", ["VA", "V/A", "Various", "Various Artists"])
def test_search_key_names_an_albums_various_artists_as_sources_do(artist: str) -> None:
    query = parse_query(f"{artist} - Compilation", EntityKind.ALBUM, hints={"label": "Label X"})
    track = parse_query(f"{artist} - Song", EntityKind.TRACK)

    album_key = search_key(query, LookupContext(query=query))
    track_key = search_key(track, LookupContext(query=track))

    assert album_key is not None
    assert album_key.artist == "Various Artists"
    assert album_key.hints.labels == ("Label X",)
    assert track_key is not None
    assert track_key.artist == artist


def test_search_key_of_a_url_query_comes_from_earlier_passes() -> None:
    query = parse_query("https://example.org/record")
    remix = VersionInfo(kind=VersionKind.REMIX, detail="Todd Terry remix")
    identity = RecordIdentity(
        kind=EntityKind.TRACK,
        artist=Sourced(value="Everything but the Girl", sources=SOURCES),
        title=Sourced(value="Missing (Todd Terry remix)", sources=SOURCES),
        version=remix,
    )

    key = search_key(query, LookupContext(query=query, identity=identity))

    assert search_key(query, LookupContext(query=query)) is None
    assert key is not None
    assert (key.kind, key.version) == (EntityKind.TRACK, remix)


@pytest.mark.asyncio
async def test_search_page_adapter_searches_picks_and_reads_the_page(
    config: LookupConfig,
) -> None:
    requested: list[str] = []
    pages = {
        SEARCH: "Burial|Ghost Hardware|/ghost\nBurial|Archangel|/archangel",
        "https://shop.example/archangel": "Burial|Archangel",
    }

    partial = await looked_up(shop(config, pages, requested))

    assert isinstance(partial.candidate, RecordCandidate)
    assert partial.candidate.title == "Archangel"
    assert partial.candidate.url == "https://shop.example/archangel"
    assert requested == [f"{SEARCH}?q=Burial+Archangel", "https://shop.example/archangel"]


@pytest.mark.asyncio
async def test_search_page_adapter_reads_a_resolved_url_without_searching(
    config: LookupConfig,
) -> None:
    requested: list[str] = []
    url = "https://burial.bandcamp.com/track/archangel"
    adapter = shop(config, {url: "Burial|Archangel"}, requested)
    query = parse_query(url)

    partial = await looked_up(adapter, query)

    assert adapter.resolves(query)
    assert not adapter.resolves(TRACK)
    assert partial.candidate is not None
    assert requested == [url]


@pytest.mark.asyncio
async def test_search_page_adapter_reads_a_page_found_by_earlier_passes(
    config: LookupConfig,
) -> None:
    requested: list[str] = []
    url = "https://burial.bandcamp.com/track/archangel"
    link = Link(service="bandcamp", target=LinkTarget.TRACK, url=url, sources=SOURCES)

    await looked_up(
        shop(config, {url: "Burial|Archangel"}, requested),
        context=LookupContext(query=TRACK, links=[link]),
    )

    assert requested == [url]


@pytest.mark.asyncio
async def test_search_page_adapter_searches_when_the_known_link_opens_another_kind(
    config: LookupConfig,
) -> None:
    requested: list[str] = []
    album = "https://burial.bandcamp.com/album/untrue"
    link = Link(service="bandcamp", target=LinkTarget.ALBUM, url=album, sources=SOURCES)
    page = "https://shop.example/archangel"
    pages = {SEARCH: f"Burial|Archangel|{page}", page: "Burial|Archangel"}

    await looked_up(
        shop(config, pages, requested),
        context=LookupContext(query=TRACK, links=[link]),
    )

    assert album not in requested
    assert requested[0].startswith(SEARCH)


@pytest.mark.asyncio
async def test_search_page_adapter_reads_a_release_link_when_pages_list_tracks(
    config: LookupConfig,
) -> None:
    requested: list[str] = []
    album = "https://burial.bandcamp.com/album/untrue"
    link = Link(service="bandcamp", target=LinkTarget.ALBUM, url=album, sources=SOURCES)
    adapter = shop(config, {album: "Burial|Archangel"}, requested)
    adapter.track_on_release_page = True

    await looked_up(adapter, context=LookupContext(query=TRACK, links=[link]))

    assert requested == [album]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "results", "message"),
    [
        (parse_query("https://shop.example/record"), "", "neither the query nor"),
        (TRACK, "Burial|Untrue|/untrue\nKode9|Archangel|/kode9", "no matching fakeshop"),
    ],
)
async def test_search_page_adapter_not_found(
    config: LookupConfig,
    query: Query,
    results: str,
    message: str,
) -> None:
    adapter = shop(config, {SEARCH: results}, [])

    with pytest.raises(NotFoundError, match=message):
        await looked_up(adapter, query)


def test_pick_hit_prefers_the_record_and_falls_back_to_another_version() -> None:
    reference = RecordKey("Everything but the Girl", "Missing", EntityKind.TRACK)
    unrelated = hit("Driving", "/driving")
    remix = hit("Missing (Todd Terry Remix)", "/remix")
    original = hit("Missing", "/missing")

    assert pick_hit(reference, [unrelated, remix, original]) == original
    assert pick_hit(reference, [unrelated, remix]) == remix
    assert pick_hit(reference, [unrelated]) is None


def test_pick_hit_traces_the_hits_it_compared(
    traced: Callable[[str], list[dict[str, object]]],
) -> None:
    reference = RecordKey("Everything but the Girl", "Missing", EntityKind.TRACK)

    pick_hit(reference, [hit("Driving", "/driving"), hit("Missing", "/missing"), hit("X", "/x")])

    [event] = traced("search.pick")
    assert event["picked"] == "/missing"
    assert event["compared"] == 2
    assert [(h["url"], h["verdict"]) for h in event["hits"]] == [  # type: ignore[attr-defined]
        ("/driving", "no_match"),
        ("/missing", "match"),
    ]


def test_name_key_takes_the_query_name() -> None:
    query = parse_query("Burial", EntityKind.ARTIST)

    key = name_key(query, LookupContext(query=query))

    assert key is not None
    assert (key.name, key.kind, dict(key.ids)) == ("Burial", EntityKind.ARTIST, {})


def test_name_key_of_a_url_takes_the_name_and_ids_found_earlier() -> None:
    query = parse_query("https://www.discogs.com/artist/166535")
    identity = ArtistIdentity(
        name=Sourced(value="Burial", sources=SOURCES),
        external_ids=[
            ExternalId(kind=IdKind.MUSICBRAINZ_ARTIST, value="a", sources=SOURCES),
            ExternalId(kind=IdKind.MUSICBRAINZ_ARTIST, value="b", sources=SOURCES),
        ],
    )

    key = name_key(query, LookupContext(query=query, identity=identity))

    assert key is not None
    assert key.name == "Burial"
    assert dict(key.ids) == {IdKind.MUSICBRAINZ_ARTIST: "a", IdKind.DISCOGS_ARTIST: "166535"}


def test_name_key_ignores_an_identity_of_another_kind() -> None:
    query = parse_query("https://www.discogs.com/artist/166535")
    identity = LabelIdentity(name=Sourced(value="Hyperdub", sources=SOURCES))

    assert name_key(query, LookupContext(query=query, identity=identity)) is None


def test_name_key_of_a_record_query_is_none() -> None:
    assert name_key(TRACK, LookupContext(query=TRACK)) is None


def test_search_key_carries_the_hints_of_an_album_query() -> None:
    named = AlbumQuery(artist="Band", title="Record", year=1994)
    by_url = AlbumQuery(url="https://example.org/record", label="Warp")
    identity = RecordIdentity(
        kind=EntityKind.ALBUM,
        artist=Sourced(value="Band", sources=SOURCES),
        title=Sourced(value="Record", sources=SOURCES),
    )

    key = search_key(named, LookupContext(query=named))
    url_key = search_key(by_url, LookupContext(query=by_url, identity=identity))

    assert key == RecordKey("Band", "Record", EntityKind.ALBUM, hints=Hints(year=1994))
    assert url_key is not None
    assert url_key.hints == Hints(labels=("Warp",))


def album(url: str, title: str = "Record", year: int | None = None) -> SearchHit:
    return SearchHit(url, RecordKey("Band", title, EntityKind.ALBUM, hints=Hints(year=year)))


def test_pick_hit_takes_the_match_that_fits_the_hints_best(
    traced: Callable[[str], list[dict[str, object]]],
) -> None:
    reference = RecordKey("Band", "Record", EntityKind.ALBUM, hints=Hints(year=1994))
    live = album("/live", "Record (Live)", 1994)
    later, unknown = album("/later", year=2020), album("/unknown")
    first, second = album("/first", year=1994), album("/second", year=1994)

    assert pick_hit(reference, [live, later, unknown, first, second]) == first
    assert pick_hit(reference, [live, later, unknown]) == unknown
    assert pick_hit(reference, [live, later]) == later
    assert pick_hit(reference, [album("/a", "Record (Live)"), live]) == live

    event = traced("search.pick")[1]
    assert [h["hint_rank"][4] for h in event["hits"]] == [1, -1, 0]  # type: ignore[attr-defined]
    assert event["picked"] == "/unknown"


def test_search_key_carries_the_hints_of_a_track_query() -> None:
    query = TrackQuery(artist="Band", title="Song", album="Record", duration=200)

    key = search_key(query, LookupContext(query=query))

    assert key is not None
    assert key.hints == Hints(albums=("Record",), duration=200)


def test_pick_hit_tells_an_album_from_the_ep_of_the_same_name() -> None:
    record, ep = album("/record", "Record"), album("/ep", "Record EP")

    assert pick_hit(RecordKey("Band", "Record", EntityKind.ALBUM), [ep, record]) == record
    assert pick_hit(RecordKey("Band", "Record EP", EntityKind.ALBUM), [record, ep]) == ep
    assert pick_hit(RecordKey("Band", "Record", EntityKind.ALBUM), [ep]) == ep


@pytest.mark.parametrize(
    ("html", "body"), [("<article></article>", None), ("<p>Deep.</p>", "Deep.")]
)
def test_read_review_needs_a_text_but_not_an_author(html: str, body: str | None) -> None:
    site = ReviewSite(
        domain="shop.example",
        publication="Shop",
        source="fakeshop",
        selector="p",
        identity=lambda _page: ("Burial", "Untrue"),
        rating=lambda _page: None,
    )
    key = RecordKey(artist="Burial", title="Untrue", kind=EntityKind.ALBUM)
    found = read_review(site, html.encode(), "https://shop.example/review", key)
    assert (None if found is None else found[1].body) == body
    assert found is None or found[1].author is None
