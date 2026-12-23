from collections.abc import Callable, Mapping

import httpx
import pytest

from uyedig.core import (
    AlbumQuery,
    Capability,
    EntityKind,
    ErrorKind,
    Identity,
    IdKind,
    LookupContext,
    NotFoundError,
    Partial,
    Provenance,
    Query,
    RecordCandidate,
    RecordIdentity,
    RelationKind,
    ReleaseType,
    Sourced,
    TrackQuery,
    VersionKind,
)
from uyedig.sources import (
    LookupConfig,
    MusicBrainzSettings,
    PerSourceSettings,
    parse_query,
)
from uyedig.sources._http import HttpResources
from uyedig.sources.adapters.musicbrainz import MusicBrainzAdapter

MBID = "{}0000000-0000-0000-0000-000000000000"
ARTIST = {"id": MBID.format(1), "name": "Everything but the Girl"}
CREDIT = [{"name": ARTIST["name"], "joinphrase": "", "artist": ARTIST}]
RECORDING = {"id": MBID.format(2), "title": "Missing", "artist-credit": CREDIT}
REMIX = {
    "id": MBID.format(3),
    "title": "Missing",
    "disambiguation": "Todd Terry remix",
    "artist-credit": CREDIT,
}
GROUP = {"id": MBID.format(4), "title": "Amplified Heart", "artist-credit": CREDIT}
SOURCES = [Provenance(source="itunes")]

type Route = Callable[[httpx.Request], object]


def respond(routes: dict[str, object]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/ws/2/")
        body = routes.get(path)
        if callable(body):
            body = body(request)
        if body is None:
            return httpx.Response(404, json={"error": "Not Found"})
        return httpx.Response(200, json=body)

    return handler


async def lookup(
    query: Query,
    routes: dict[str, object],
    identity: Identity | None = None,
    facets: frozenset[Capability] | None = None,
) -> Partial:
    resources = HttpResources(transport=httpx.MockTransport(respond(routes)))
    config = LookupConfig(sources=PerSourceSettings(musicbrainz=MusicBrainzSettings(rate=1000)))
    adapter = MusicBrainzAdapter(config, resources)
    context = LookupContext(query=query, identity=identity or RecordIdentity(), facets=facets)
    try:
        return await adapter.lookup(query, context)
    finally:
        await adapter.aclose()


def artist_route() -> dict[str, object]:
    return {f"artist/{ARTIST['id']}": ARTIST | {"relations": []}}


@pytest.mark.asyncio
async def test_recording_url_is_read_directly() -> None:
    query = parse_query(f"https://musicbrainz.org/recording/{RECORDING['id']}")
    routes = {f"recording/{RECORDING['id']}": RECORDING, **artist_route()}

    partial = await lookup(query, routes)

    assert partial.candidate is not None
    assert partial.candidate.ids[IdKind.MUSICBRAINZ_RECORDING] == RECORDING["id"]
    assert isinstance(partial.candidate, RecordCandidate)
    assert partial.candidate.labels == []


@pytest.mark.asyncio
async def test_release_url_leads_to_its_release_group() -> None:
    release_id = MBID.format(5)
    query = parse_query(f"https://musicbrainz.org/release/{release_id}")
    routes = {
        f"release/{release_id}": {"id": release_id, "title": "x", "release-group": GROUP},
        f"release-group/{GROUP['id']}": GROUP,
        **artist_route(),
    }

    partial = await lookup(query, routes)

    assert partial.candidate is not None
    assert partial.candidate.kind is EntityKind.ALBUM
    assert partial.candidate.upcs == []


@pytest.mark.asyncio
async def test_release_without_group_is_not_found() -> None:
    release_id = MBID.format(5)
    query = parse_query(f"https://musicbrainz.org/release/{release_id}")

    with pytest.raises(NotFoundError):
        await lookup(query, {f"release/{release_id}": {"id": release_id, "title": "x"}})


@pytest.mark.parametrize(
    "relation",
    [
        {"type": "free streaming", "target-type": "release_group", "release_group": GROUP},
        {
            "type": "download for free",
            "target-type": "release",
            "release": {"id": MBID.format(5), "title": "x"},
        },
    ],
)
@pytest.mark.asyncio
async def test_other_urls_are_looked_up(relation: dict[str, object]) -> None:
    query = parse_query("https://brianleeds.bandcamp.com/album/x")
    routes = {
        "url": {"id": MBID.format(6), "resource": query.url, "relations": [relation]},
        f"release/{MBID.format(5)}": {"id": MBID.format(5), "title": "x", "release-group": GROUP},
        f"release-group/{GROUP['id']}": GROUP,
        **artist_route(),
    }

    partial = await lookup(query, routes)

    assert partial.candidate is not None
    assert partial.candidate.ids[IdKind.MUSICBRAINZ_RELEASE_GROUP] == GROUP["id"]


@pytest.mark.asyncio
async def test_spotify_share_link_is_asked_in_its_canonical_form() -> None:
    query = parse_query("https://open.spotify.com/intl-de/track/4uLU6hMCjMI75M1A2tKUQC?si=abc")
    canonical = "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC"

    def url_route(request: httpx.Request) -> object:
        if request.url.params["resource"] != canonical:
            return None
        recording = {"type": "free streaming", "target-type": "recording", "recording": RECORDING}
        return {"id": MBID.format(6), "resource": canonical, "relations": [recording]}

    routes = {"url": url_route, f"recording/{RECORDING['id']}": RECORDING, **artist_route()}

    partial = await lookup(query, routes)

    assert partial.candidate is not None
    assert partial.candidate.ids[IdKind.MUSICBRAINZ_RECORDING] == RECORDING["id"]


@pytest.mark.asyncio
async def test_unknown_url_without_earlier_results_is_not_found() -> None:
    query = parse_query("https://brianleeds.bandcamp.com/album/x")
    routes: dict[str, object] = {
        "url": {"id": MBID.format(6), "resource": query.url, "relations": []},
    }

    with pytest.raises(NotFoundError):
        await lookup(query, routes)
    with pytest.raises(NotFoundError):
        await lookup(query, {})


@pytest.mark.asyncio
async def test_isrc_from_an_earlier_pass_finds_the_recording() -> None:
    query = parse_query("https://music.apple.com/us/song/missing/1")
    identity = RecordIdentity(
        kind=EntityKind.TRACK,
        artist=Sourced(value="Everything but the Girl", sources=SOURCES),
        title=Sourced(value="Missing", sources=SOURCES),
        isrcs=[
            Sourced(value="GBAAA0000001", sources=SOURCES),
            Sourced(value="GBAAA0000002", sources=SOURCES),
        ],
    )
    routes = {
        "isrc/GBAAA0000002": {"isrc": "GBAAA0000002", "recordings": [REMIX, RECORDING]},
        f"recording/{RECORDING['id']}": RECORDING,
        **artist_route(),
    }

    partial = await lookup(query, routes, identity)

    assert partial.candidate is not None
    assert partial.candidate.ids[IdKind.MUSICBRAINZ_RECORDING] == RECORDING["id"]


@pytest.mark.asyncio
async def test_isrc_of_the_query_finds_the_recording_without_a_search() -> None:
    query = parse_query(
        "Everything but the Girl - Missing",
        EntityKind.TRACK,
        isrc="GB-AAA-00-00002",
    )
    routes = {
        "isrc/GBAAA0000002": {"isrc": "GBAAA0000002", "recordings": [REMIX, RECORDING]},
        f"recording/{RECORDING['id']}": RECORDING,
        **artist_route(),
    }

    partial = await lookup(query, routes)

    assert partial.candidate is not None
    assert partial.candidate.ids[IdKind.MUSICBRAINZ_RECORDING] == RECORDING["id"]


@pytest.mark.asyncio
async def test_version_only_in_the_comment_is_found_with_the_base_title() -> None:
    query = parse_query("Everything but the Girl - Missing (Todd Terry Remix)", EntityKind.TRACK)

    def search(request: httpx.Request) -> object:
        by_base_title = 'recording:"Missing" AND' in request.url.params["query"]
        return {"recordings": [RECORDING, REMIX] if by_base_title else []}

    routes = {"recording": search, f"recording/{REMIX['id']}": REMIX, **artist_route()}

    partial = await lookup(query, routes)

    assert isinstance(partial.candidate, RecordCandidate)
    assert partial.candidate.version is not None
    assert partial.candidate.version.kind is VersionKind.REMIX


@pytest.mark.asyncio
async def test_search_narrowing_is_traced(
    traced: Callable[[str], list[dict[str, object]]],
) -> None:
    query = parse_query("Everything but the Girl - Missing", EntityKind.TRACK)
    other = {**RECORDING, "id": MBID.format(5), "title": "Driving"}
    routes = {
        "recording": {"recordings": [other, RECORDING]},
        f"recording/{RECORDING['id']}": RECORDING,
        **artist_route(),
    }

    await lookup(query, routes)

    [event, *_] = traced("search.ranked")
    assert event["results"] == 2
    assert event["picked"] == RECORDING["id"]
    assert event["matched"] == [{"id": RECORDING["id"], "title": "Missing"}]


@pytest.mark.parametrize(
    "query",
    [
        parse_query("Everything but the Girl - Missing", EntityKind.TRACK),
        parse_query("Everything but the Girl - Walking Wounded", EntityKind.ALBUM),
    ],
)
@pytest.mark.asyncio
async def test_no_match_is_not_found(query: Query) -> None:
    routes: dict[str, object] = {
        "recording": {"recordings": []},
        "release-group": {"release-groups": [GROUP]},
    }

    with pytest.raises(NotFoundError, match="no matching record"):
        await lookup(query, routes)


@pytest.mark.asyncio
async def test_recording_without_artist_credit() -> None:
    query = parse_query(f"https://musicbrainz.org/recording/{RECORDING['id']}")
    anonymous = RECORDING | {"artist-credit": []}

    partial = await lookup(query, {f"recording/{RECORDING['id']}": anonymous})

    assert partial.relations == []
    assert partial.candidate is not None
    assert IdKind.MUSICBRAINZ_ARTIST not in partial.candidate.ids


def test_resolves_musicbrainz_and_spotify_urls() -> None:
    adapter = MusicBrainzAdapter(LookupConfig(), HttpResources())

    assert adapter.resolves(parse_query("https://open.spotify.com/track/1"))
    assert adapter.resolves(parse_query(f"https://musicbrainz.org/recording/{RECORDING['id']}"))
    assert not adapter.resolves(parse_query("https://music.apple.com/us/song/x/1"))


@pytest.mark.asyncio
async def test_artist_relations_are_not_read_without_the_relations_facet() -> None:
    query = parse_query(f"https://musicbrainz.org/recording/{RECORDING['id']}")

    def refuse(request: httpx.Request) -> object:
        raise AssertionError(f"unexpected request {request.url}")

    routes = {f"recording/{RECORDING['id']}": RECORDING, f"artist/{ARTIST['id']}": refuse}

    partial = await lookup(query, routes, facets=frozenset({Capability.TAGS}))

    assert partial.candidate is not None
    assert partial.relations == []


UNREADABLE: list[object] = []
COVER_WORK = {"id": MBID.format(8), "title": "Original Song"}
COVER_RECORDING = {
    **RECORDING,
    "id": MBID.format(7),
    "relations": [
        {"type": "performance", "target-type": "work", "attributes": ["cover"], "work": COVER_WORK},
    ],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("title", ["Missing", "Missing (cover)"])
async def test_cover_link_survives_missing_work_details(title: str) -> None:
    query = parse_query(f"Everything but the Girl - {title}", EntityKind.TRACK)
    routes = {
        "recording": {"recordings": [COVER_RECORDING]},
        f"recording/{COVER_RECORDING['id']}": COVER_RECORDING,
        f"work/{COVER_WORK['id']}": UNREADABLE,
        **artist_route(),
    }

    partial = await lookup(query, routes)

    assert isinstance(partial.candidate, RecordCandidate)
    assert partial.candidate.title == "Missing"
    assert partial.candidate.version is not None
    assert partial.candidate.version.kind is (
        VersionKind.COVER if "(cover)" in title else VersionKind.ORIGINAL
    )
    (cover,) = [
        relation for relation in partial.relations if relation.kind is RelationKind.COVER_OF
    ]
    assert cover.target.ids == {IdKind.MUSICBRAINZ_WORK: COVER_WORK["id"]}
    assert cover.sources == [
        Provenance(
            source="musicbrainz", url=f"https://musicbrainz.org/recording/{COVER_RECORDING['id']}"
        ),
    ]
    assert [error.kind for error in partial.errors] == [ErrorKind.FAILED]


@pytest.mark.asyncio
async def test_unmarked_original_does_not_answer_cover_query() -> None:
    query = parse_query("Everything but the Girl - Missing (cover)", EntityKind.TRACK)
    routes = {
        "recording": {"recordings": [REMIX, RECORDING, COVER_RECORDING]},
        f"recording/{RECORDING['id']}": RECORDING,
    }

    with pytest.raises(NotFoundError, match="no matching record"):
        await lookup(query, routes)


REISSUE_GROUP = GROUP | {"id": MBID.format(7), "first-release-date": "1994"}


def edition(group: Mapping[str, object], **fields: object) -> dict[str, object]:
    return {
        "id": MBID.format(8),
        "title": "Amplified Heart",
        "artist-credit": CREDIT,
        "release-group": {"id": group["id"], "primary-type": "Album"},
        **fields,
    }


def hinted(**fields: object) -> AlbumQuery:
    base = {"artist": "Everything but the Girl", "title": "Amplified Heart"}
    return AlbumQuery.model_validate(base | fields)


async def album_lookup(
    query: AlbumQuery,
    *searches: list[dict[str, object]],
) -> tuple[str, list[str]]:
    """Return the release group found and the release searches that ran before it."""
    asked: list[str] = []
    answers = iter(searches)

    def releases(request: httpx.Request) -> object:
        asked.append(request.url.params["query"])
        return {"releases": next(answers)}

    partial = await lookup(
        query,
        {
            "release": releases,
            "release-group": {"release-groups": [GROUP, REISSUE_GROUP]},
            f"release-group/{GROUP['id']}": GROUP,
            f"release-group/{REISSUE_GROUP['id']}": REISSUE_GROUP,
            **artist_route(),
        },
    )
    assert partial.candidate is not None
    return partial.candidate.ids[IdKind.MUSICBRAINZ_RELEASE_GROUP], asked


@pytest.mark.asyncio
async def test_hinted_album_search_resolves_the_best_release() -> None:
    warp = {"label": {"id": "l", "name": "Warp Records"}, "catalog-number": "W 1"}
    releases = [
        edition(GROUP, title="Another Record", date="1994", **{"label-info": [warp]}),
        edition(GROUP, date="1994-05", **{"label-info": [{"label": None}]}),
        edition(GROUP, **{"release-group": None}),
        edition(
            REISSUE_GROUP,
            date="2013",
            country="GB",
            barcode="123",
            media=[{"format": "CD"}, {}],
            **{"label-info": [warp]},
        ),
        edition(GROUP, date="1994"),
    ]

    query = hinted(year=1994, label="Warp Records", country="UK", format="CD")
    found, asked = await album_lookup(query, releases)

    assert found == REISSUE_GROUP["id"]
    assert asked == [
        'release:"Amplified Heart" AND artist:"Everything but the Girl"'
        ' AND (label:"Warp" OR date:1994* OR country:GB OR format:"CD")',
    ]


@pytest.mark.asyncio
async def test_album_codes_are_searched_first() -> None:
    query = hinted(barcode="0 12345", catalog_number="W 1", year=1994)

    found, asked = await album_lookup(query, [edition(REISSUE_GROUP, title="Amplified heart")])

    assert found == REISSUE_GROUP["id"]
    assert asked == [
        'artist:"Everything but the Girl" AND (barcode:012345 OR barcode:12345 OR catno:"W 1")',
    ]


@pytest.mark.asyncio
async def test_a_wrong_code_falls_back_to_the_other_hints_then_to_release_groups() -> None:
    query = hinted(barcode="99999", year=1994)
    stranger = edition(REISSUE_GROUP, title="Somebody Else")

    found, asked = await album_lookup(query, [stranger], [])
    by_year, _ = await album_lookup(query, [], [edition(GROUP, date="1994")])

    # The group search knows the year of a group, so the hint ranks it there too.
    assert found == REISSUE_GROUP["id"]
    assert len(asked) == 2
    assert by_year == GROUP["id"]


@pytest.mark.asyncio
async def test_hints_that_name_no_release_detail_need_no_release_search() -> None:
    for query in (
        hinted(),
        hinted(release_type=ReleaseType.ALBUM),
        hinted(country="Atlantis", barcode="none"),
    ):
        found, asked = await album_lookup(query)
        assert asked == []
        assert found == REISSUE_GROUP["id"]


def take(mbid: str, *releases: dict[str, object], **fields: object) -> dict[str, object]:
    return RECORDING | {"id": MBID.format(mbid), "releases": list(releases), **fields}


def listed_release(mbid: str, title: str, date: str) -> dict[str, object]:
    return {
        "id": MBID.format(mbid),
        "title": title,
        "date": date,
        "status": "Official",
        "release-group": {"id": GROUP["id"], "primary-type": "Album"},
    }


HEART = listed_release("a", "Amplified Heart", "1994")
BEST = listed_release("b", "The Best Of", "1990")


async def track_lookup(
    query: TrackQuery,
    *searches: list[dict[str, object]],
    **extra: object,
) -> tuple[RecordCandidate, list[str]]:
    """Return the track found and the recording searches that ran before it."""
    asked: list[str] = []
    answers = iter(searches)
    routes: dict[str, object] = {f"release-group/{GROUP['id']}": GROUP, **artist_route(), **extra}
    for release in (HEART, BEST):
        routes[f"release/{release['id']}"] = release

    def recordings(request: httpx.Request) -> object:
        asked.append(request.url.params["query"])
        found = next(answers)
        routes.update({f"recording/{recording['id']}": recording for recording in found})
        return {"recordings": found}

    routes["recording"] = recordings
    partial = await lookup(query, routes)
    assert isinstance(partial.candidate, RecordCandidate)
    return partial.candidate, asked


def hinted_track(**fields: object) -> TrackQuery:
    base = {"artist": "Everything but the Girl", "title": "Missing"}
    return TrackQuery.model_validate(base | fields)


TAKES = [take("c", BEST, length=240000), take("d", BEST, HEART, length=300000), take("e")]


@pytest.mark.parametrize(
    ("hints", "term", "found"),
    [
        ({"album": "Amplified heart"}, '(release:"Amplified heart")', "d"),
        ({"album": "The Best of", "duration": 299}, '(release:"The Best of")', "d"),
        ({"year": 1994}, "(date:1994*)", "d"),
        ({"duration": 241.5}, "(dur:[238500 TO 244500])", "c"),
        ({"duration": 2, "year": 1990}, "(date:1990* OR dur:[0 TO 5000])", "d"),
    ],
)
@pytest.mark.asyncio
async def test_hinted_track_search(hints: dict[str, object], term: str, found: str) -> None:
    candidate, asked = await track_lookup(hinted_track(**hints), TAKES)

    assert candidate.ids[IdKind.MUSICBRAINZ_RECORDING] == MBID.format(found)
    assert asked == [f'recording:"Missing" AND artist:"Everything but the Girl" AND {term}']


@pytest.mark.asyncio
async def test_hinted_track_search_falls_back_to_the_plain_one() -> None:
    candidate, asked = await track_lookup(hinted_track(album="Nowhere"), [], TAKES[:1])

    # The only match is kept though its album is another.
    assert candidate.ids[IdKind.MUSICBRAINZ_RECORDING] == MBID.format("c")
    assert "release:" in asked[0]
    assert asked[1].endswith("AND status:official AND primarytype:(album OR single OR ep)")


@pytest.mark.asyncio
async def test_a_label_hint_needs_no_track_search_of_its_own() -> None:
    for query in (hinted_track(), hinted_track(label="Blanco y Negro")):
        _, asked = await track_lookup(query, TAKES[:1])
        assert [term for term in asked if "status:official" not in term] == []


@pytest.mark.asyncio
async def test_a_track_shows_the_release_of_the_hinted_album() -> None:
    plain, _ = await track_lookup(hinted_track(), TAKES[1:2])
    hinted_one, _ = await track_lookup(hinted_track(album="Amplified Heart"), TAKES[1:2])
    unknown, _ = await track_lookup(hinted_track(album="Nowhere"), TAKES[1:2])

    releases = [c.ids[IdKind.MUSICBRAINZ_RELEASE] for c in (plain, hinted_one, unknown)]
    assert releases == [BEST["id"], HEART["id"], BEST["id"]]


@pytest.mark.asyncio
async def test_recordings_of_an_isrc_rank_by_the_hints() -> None:
    query = hinted_track(duration=300, ids={IdKind.ISRC: "GBAYE9701376"})
    recordings = [take("c", length=100000), take("d", length=300000)]

    candidate, asked = await track_lookup(
        query,
        **{
            "isrc/GBAYE9701376": {"recordings": recordings},
            f"recording/{MBID.format('d')}": recordings[1],
        },
    )

    assert candidate.ids[IdKind.MUSICBRAINZ_RECORDING] == MBID.format("d")
    assert asked == []


@pytest.mark.asyncio
async def test_a_recording_alone_gives_a_candidate_when_the_rest_fails() -> None:
    release = {"id": MBID.format(8), "title": "Amplified Heart", "release-group": GROUP}
    recording = {
        **RECORDING,
        "releases": [release],
        "relations": [{"type": "performance", "target-type": "work", "work": COVER_WORK}],
    }
    query = parse_query(f"https://musicbrainz.org/recording/{RECORDING['id']}")
    routes: dict[str, object] = {
        f"recording/{RECORDING['id']}": recording,
        f"release/{release['id']}": UNREADABLE,
        f"release-group/{GROUP['id']}": UNREADABLE,
        f"work/{COVER_WORK['id']}": UNREADABLE,
        f"artist/{ARTIST['id']}": UNREADABLE,
    }

    partial = await lookup(query, routes)

    assert isinstance(partial.candidate, RecordCandidate)
    assert partial.candidate.title == "Missing"
    assert [error.kind for error in partial.errors] == [ErrorKind.FAILED] * 4


@pytest.mark.asyncio
async def test_an_album_survives_its_failed_release_and_artist() -> None:
    release = {"id": MBID.format(8), "title": "Amplified Heart"}
    query = parse_query(f"https://musicbrainz.org/release-group/{GROUP['id']}")
    routes: dict[str, object] = {
        f"release-group/{GROUP['id']}": {**GROUP, "releases": [release]},
        f"release/{release['id']}": UNREADABLE,
        f"artist/{ARTIST['id']}": UNREADABLE,
    }

    partial = await lookup(query, routes)

    assert isinstance(partial.candidate, RecordCandidate)
    assert partial.candidate.title == "Amplified Heart"
    assert len(partial.errors) == 2


@pytest.mark.asyncio
async def test_an_artist_survives_failed_releases() -> None:
    query = parse_query(f"https://musicbrainz.org/artist/{ARTIST['id']}")

    partial = await lookup(query, {f"artist/{ARTIST['id']}": ARTIST, "release-group": UNREADABLE})

    assert partial.candidate is not None
    assert len(partial.errors) == 1


@pytest.mark.asyncio
async def test_album_searches_leave_out_the_written_format_word() -> None:
    asked: list[str] = []

    def nothing(key: str) -> Route:
        def route(request: httpx.Request) -> object:
            asked.append(request.url.params["query"])
            return {key: []}

        return route

    routes: dict[str, object] = {
        "release": nothing("releases"),
        "release-group": nothing("release-groups"),
    }

    with pytest.raises(NotFoundError):
        await lookup(hinted(title="Amplified Heart EP", year=1994), routes)

    assert asked == [
        'release:"Amplified Heart" AND artist:"Everything but the Girl" AND (date:1994*)',
        'releasegroup:"Amplified Heart" AND artist:"Everything but the Girl"',
    ]
