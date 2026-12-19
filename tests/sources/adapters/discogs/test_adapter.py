import json
from collections.abc import Callable, Mapping

import httpx
import pytest
from pydantic import SecretStr

from uyedig.core import (
    AlbumQuery,
    ArtistCandidate,
    ArtistIdentity,
    ArtistQuery,
    ArtworkKind,
    Capability,
    EntityKind,
    ErrorKind,
    ExternalId,
    IdKind,
    LabelCandidate,
    LinkTarget,
    LookupContext,
    NotFoundError,
    Provenance,
    Query,
    RecordCandidate,
    RecordIdentity,
    RelationKind,
    ReleaseType,
    Scope,
    Sourced,
    SourceState,
    TextKind,
    TrackQuery,
    UnresolvedQuery,
)
from uyedig.sources import LookupConfig, parse_query
from uyedig.sources._http import HttpResources
from uyedig.sources.adapters.discogs import DiscogsAdapter
from uyedig.sources.adapters.discogs.adapter import ANONYMOUS_RATE, DEFAULT_USER_AGENT

API = "https://api.discogs.com"
TRACKS = [{"position": "A1", "title": "Song"}, {"position": "A2", "title": "Other"}]
ARTISTS = [{"id": 3, "name": "Band"}]
MASTER = {"id": 1, "title": "Record", "main_release": 10, "artists": ARTISTS,
          "genres": ["Electronic"], "styles": ["Ambient"], "notes": "Master note"}  # fmt: skip
RELEASE = {"id": 10, "title": "Record", "master_id": 1, "released": "2020-02-03",
           "artists": ARTISTS, "labels": [{"id": 5, "name": "Label", "catno": "L1"}],
           "tracklist": TRACKS, "notes": "Release note"}  # fmt: skip
type Route = tuple[int, object]


def routes(**changes: Route) -> dict[str, Route]:
    base: dict[str, Route] = {
        f"{API}/masters/1": (200, MASTER),
        f"{API}/releases/10": (200, RELEASE),
        f"{API}/masters/1/versions": (200, {"versions": [{"id": 11, "title": "Record"}]}),
        f"{API}/artists/3": (200, {"id": 3, "name": "Band", "members": [{"id": 4, "name": "M"}]}),
        f"{API}/labels/5/releases": (200, {"releases": [{"id": 12, "title": "Next"}]}),
    }
    return base | {key.replace("__", "/"): value for key, value in changes.items()}


def make(
    table: Mapping[str, Route],
    *,
    token: str | None = None,
    seen: list[httpx.Request] | None = None,
    search: Callable[[httpx.Request], Route] | None = None,
) -> DiscogsAdapter:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.discogs.com"
        if seen is not None:
            seen.append(request)
        url = str(request.url.copy_with(query=None))
        if url == f"{API}/database/search" and search is not None:
            status, body = search(request)
        else:
            status, body = table.get(url, (404, {"message": "not found"}))
        content = body if isinstance(body, bytes) else json.dumps(body).encode()
        return httpx.Response(status, content=content)

    config = LookupConfig.model_validate(
        {
            "sources": {"discogs": {"rate": 1000, "token": token}},
            "http": {"retries": 0, "escalation": []},
        },
    )
    return DiscogsAdapter(config, HttpResources(transport=httpx.MockTransport(handler)))


def with_ids(query: Query, **ids: str) -> LookupContext:
    external = [
        ExternalId(kind=IdKind(kind), value=value, sources=[Provenance(source="musicbrainz")])
        for kind, value in ids.items()
    ]
    return LookupContext(query=query, identity=RecordIdentity(external_ids=external))


ALBUM = parse_query("Band - Record", EntityKind.ALBUM)
TRACK = parse_query("Band - Song", EntityKind.TRACK)


@pytest.mark.asyncio
async def test_artist_url_reads_profile_and_main_masters() -> None:
    query = parse_query("https://www.discogs.com/artist/3-Band")
    master = {"id": 20, "title": "Record", "type": "master", "role": "Main"}
    seen: list[httpx.Request] = []
    adapter = make(
        {
            f"{API}/artists/3": (
                200,
                {
                    "id": 3,
                    "name": "Band (2)",
                    "realname": " Real Name ",
                    "profile": " From Discogs.\r\n Biography.",
                    "aliases": [{"id": 4, "name": "Alias"}, {"id": 5, "name": "Unknown"}],
                    "namevariations": ["Alias", "Band", "The Band", "unknown", ""],
                    "members": [{"id": 6, "name": "Member", "active": False}],
                    "groups": [{"id": 7, "name": "Group"}],
                    "urls": [
                        "https://band.bandcamp.com",
                        "https://www.band.example",
                        "https://band.bandcamp.com",
                        "ftp://band.example",
                        "https://[bad",
                    ],
                },
            ),
            f"{API}/artists/3/releases": (
                200,
                {
                    "releases": [
                        {**master, "type": "release"},
                        {**master, "role": "Appearance"},
                        master,
                        master,
                        *({**master, "id": i} for i in range(21, 36)),
                    ],
                },
            ),
        },
        seen=seen,
    )
    assert adapter.resolves(query)
    partial = await adapter.lookup(query, LookupContext(query=query))
    assert isinstance(partial.candidate, ArtistCandidate)
    assert partial.candidate.name == "Band"
    assert partial.candidate.disambiguation == "Real Name"
    assert partial.candidate.ids == {IdKind.DISCOGS_ARTIST: "3"}
    [profile] = partial.texts
    assert (profile.title, profile.kind, profile.scope) == ("Profile", TextKind.WIKI, Scope.ARTIST)
    assert profile.body == "From Discogs.\n Biography."
    assert [r.target.name for r in partial.relations if r.kind is RelationKind.ALIAS] == [
        "Alias",
        "The Band",
    ]
    assert any(r.kind is RelationKind.MEMBER and r.note == "former" for r in partial.relations)
    assert any(
        r.kind is RelationKind.PROJECT and r.target.name == "Group" for r in partial.relations
    )
    masters = [r for r in partial.relations if r.kind is RelationKind.RELEASE]
    assert [r.target.ids[IdKind.DISCOGS_MASTER] for r in masters] == [str(i) for i in range(20, 32)]
    assert [(link.service, link.target) for link in partial.links] == [
        ("bandcamp", LinkTarget.ARTIST),
        ("band.example", LinkTarget.ARTIST),
    ]
    for fact in [*partial.relations, *partial.texts, *partial.links]:
        assert fact.sources == [Provenance(source="discogs", url=partial.candidate.url)]
    assert all("authorization" not in request.headers for request in seen)
    assert seen[-1].url.params["sort"] == "year"
    await adapter.aclose()


@pytest.mark.asyncio
async def test_label_url_reads_profile_hierarchy_and_catalog() -> None:
    query = parse_query("https://www.discogs.com/label/5-Label")
    adapter = make(
        {
            f"{API}/labels/5": (
                200,
                {
                    "id": 5,
                    "name": "Label (2)",
                    "profile": " A label ",
                    "parent_label": {"id": 6, "name": "Parent (2)"},
                    "sublabels": [{"id": 7, "name": "Imprint"}],
                    "urls": ["https://label.bandcamp.com"],
                },
            ),
            f"{API}/labels/5/releases": (
                200,
                {
                    "releases": [{"id": 10, "title": "Record"}, {"id": 11, "title": "Record"}],
                },
            ),
        },
    )
    assert adapter.resolves(query)
    partial = await adapter.lookup(query, LookupContext(query=query))
    assert isinstance(partial.candidate, LabelCandidate)
    assert partial.candidate.name == "Label"
    assert partial.candidate.ids == {IdKind.DISCOGS_LABEL: "5"}
    assert partial.texts[0].scope is Scope.LABEL
    assert partial.links[0].target is LinkTarget.LABEL
    assert [(r.kind, r.target.name, r.target.ids) for r in partial.relations] == [
        (RelationKind.PARENT_LABEL, "Parent", {IdKind.DISCOGS_LABEL: "6"}),
        (RelationKind.SUBLABEL, "Imprint", {IdKind.DISCOGS_LABEL: "7"}),
        (RelationKind.LABEL_RELEASE, "Record", {IdKind.DISCOGS_RELEASE: "10"}),
    ]
    await adapter.aclose()


@pytest.mark.parametrize(
    ("kind", "path"),
    [(EntityKind.ARTIST, "artists"), (EntityKind.LABEL, "labels")],
)
@pytest.mark.asyncio
async def test_name_search_ranks_results_and_skips_unrequested_discography(
    kind: EntityKind,
    path: str,
) -> None:
    query = parse_query("The Label", kind)
    seen: list[httpx.Request] = []

    def search(request: httpx.Request) -> Route:
        assert dict(request.url.params) == {"q": "The Label", "type": kind.value, "per_page": "25"}
        assert request.headers["authorization"] == "Discogs token=test"
        return 200, {
            "results": [
                {"id": 1, "type": "master", "title": "The Label"},
                {"id": 2, "type": kind.value, "title": "Other"},
                {"id": 3, "type": kind.value, "title": "The Label (2)"},
                {"id": 4, "type": kind.value, "title": "The Label"},
            ],
        }

    adapter = make(
        {f"{API}/{path}/3": (200, {"id": 3, "name": "The Label (2)"})},
        token="test",
        search=search,
        seen=seen,
    )
    partial = await adapter.lookup(
        query,
        LookupContext(query=query, facets=frozenset({Capability.IDENTITY})),
    )
    assert isinstance(partial.candidate, ArtistCandidate | LabelCandidate)
    assert partial.candidate.name == "The Label"
    assert partial.candidate.kind is kind
    assert not partial.relations
    assert [request.url.path for request in seen] == ["/database/search", f"/{path}/3"]
    await adapter.aclose()


@pytest.mark.asyncio
async def test_artist_and_label_search_without_a_token_are_skipped() -> None:
    seen: list[httpx.Request] = []
    adapter = make({}, seen=seen)
    for kind in (EntityKind.ARTIST, EntityKind.LABEL):
        query = parse_query("Missing", kind)
        partial = await adapter.lookup(query, LookupContext(query=query))
        assert [error.kind for error in partial.errors] == [ErrorKind.SKIPPED]
    assert not seen
    await adapter.aclose()


@pytest.mark.asyncio
async def test_name_search_empty_and_missing_profile() -> None:
    adapter = make({}, token="test", search=lambda _: (200, {"results": []}))
    for query in (
        parse_query("Missing", EntityKind.ARTIST),
        parse_query("https://www.discogs.com/label/5-Label"),
        parse_query("https://open.spotify.com/artist/abc"),
    ):
        with pytest.raises(NotFoundError):
            await adapter.lookup(query, LookupContext(query=query))
    await adapter.aclose()


@pytest.mark.asyncio
async def test_album_by_master_id_from_an_earlier_pass() -> None:
    seen: list[httpx.Request] = []
    adapter = make(routes(), seen=seen)

    partial = await adapter.lookup(ALBUM, with_ids(ALBUM, discogs_master="1"))

    assert partial.candidate is not None
    assert partial.candidate.ids[IdKind.DISCOGS_RELEASE] == "10"
    assert [t.title for t in partial.texts] == ["Master notes", "Release notes"]
    kinds = {r.kind for r in partial.relations}
    assert {RelationKind.OTHER_VERSION, RelationKind.MEMBER, RelationKind.LABEL_RELEASE} <= kinds
    assert {r.headers["user-agent"] for r in seen} == {DEFAULT_USER_AGENT}
    assert all("authorization" not in r.headers for r in seen)
    await adapter.aclose()


@pytest.mark.asyncio
async def test_release_url_reads_its_master_for_the_group_facts() -> None:
    query = parse_query("https://www.discogs.com/release/10-Band-Record")
    adapter = make(routes())

    partial = await adapter.lookup(query, LookupContext(query=query))

    assert adapter.resolves(query)
    assert partial.candidate is not None
    assert partial.candidate.url == "https://www.discogs.com/master/1"


@pytest.mark.asyncio
@pytest.mark.parametrize("release_kind", ["primary", "secondary"])
async def test_discogs_master_cover_is_a_fallback_for_the_releases_front(release_kind: str) -> None:
    pressing_url = "https://i.discogs.com/pressing.jpeg"
    master_url = "https://i.discogs.com/master.jpeg"
    other_url = "https://i.discogs.com/master-back.jpeg"
    release = RELEASE | {"images": [{"type": release_kind, "uri": pressing_url}]}
    master = MASTER | {
        "images": [
            {"type": "primary", "uri": master_url},
            {"type": "secondary", "uri": other_url},
        ],
    }
    adapter = make(
        routes(**{f"{API}/releases/10": (200, release), f"{API}/masters/1": (200, master)})
    )

    partial = await adapter.lookup(ALBUM, with_ids(ALBUM, discogs_release="10"))

    if release_kind == "primary":
        assert [(art.url, art.kind, art.scope) for art in partial.artwork] == [
            (pressing_url, ArtworkKind.FRONT, Scope.RELEASE),
        ]
    else:
        assert [(art.url, art.kind, art.scope) for art in partial.artwork] == [
            (pressing_url, ArtworkKind.OTHER, Scope.RELEASE),
            (master_url, ArtworkKind.FRONT, Scope.RELEASE_GROUP),
        ]
        assert [ref.url for ref in partial.artwork[-1].sources] == [
            "https://www.discogs.com/master/1",
        ]
    await adapter.aclose()


@pytest.mark.asyncio
async def test_release_without_master() -> None:
    release = RELEASE | {"master_id": None}
    adapter = make(routes(**{f"{API}/releases/10": (200, release)}))

    partial = await adapter.lookup(ALBUM, with_ids(ALBUM, discogs_release="10"))

    assert partial.candidate is not None
    assert RelationKind.OTHER_VERSION not in {r.kind for r in partial.relations}


@pytest.mark.asyncio
async def test_master_without_main_release() -> None:
    master = MASTER | {"main_release": None}
    adapter = make(routes(**{f"{API}/masters/1": (200, master)}))

    with pytest.raises(NotFoundError, match="no main release"):
        await adapter.lookup(ALBUM, with_ids(ALBUM, discogs_master="1"))


@pytest.mark.asyncio
async def test_without_ids_or_token_the_search_is_skipped() -> None:
    adapter = make(routes())

    partial = await adapter.lookup(ALBUM, LookupContext(query=ALBUM))

    assert partial.candidate is None
    assert [(e.kind, e.reason) for e in partial.errors] == [
        (
            ErrorKind.SKIPPED,
            "search needs sources.discogs.token, and earlier sources found no Discogs ID",
        ),
    ]
    assert adapter.status().state is SourceState.READY
    assert adapter.status().detail == "no sources.discogs.token: no search"


@pytest.mark.asyncio
async def test_nothing_to_search_for() -> None:
    query = UnresolvedQuery(url="https://example.com/x")

    with pytest.raises(NotFoundError, match="neither the query"):
        await make(routes(), token="t").lookup(query, LookupContext(query=query))


@pytest.mark.asyncio
async def test_track_search_with_a_token_finds_compilations() -> None:
    seen: list[httpx.Request] = []

    def search(request: httpx.Request) -> Route:
        if request.url.params.get("format") == "Compilation":
            hits = [{"id": 20, "type": "release", "title": "Various - Hits", "master_id": 21}]
            return 200, {"results": hits}
        return 200, {"results": [{"id": 10, "type": "release", "title": "Band - Record",
                                  "master_id": 1}]}  # fmt: skip

    adapter = make(routes(), token="t0ken", seen=seen, search=search)

    partial = await adapter.lookup(TRACK, LookupContext(query=TRACK))

    assert isinstance(partial.candidate, RecordCandidate)
    assert (partial.candidate.kind, partial.candidate.title) == (EntityKind.TRACK, "Song")
    kinds = {r.kind for r in partial.relations}
    assert {RelationKind.COMPILATION, RelationKind.APPEARS_ON} <= kinds
    assert seen[0].headers["authorization"] == "Discogs token=t0ken"
    assert seen[0].url.params["track"] == "Song"
    assert adapter.status().detail is None


@pytest.mark.asyncio
async def test_album_search_finds_a_master() -> None:
    def search(request: httpx.Request) -> Route:
        assert request.url.params["type"] == "master"
        return 200, {"results": [{"id": 1, "type": "master", "title": "Band - Record"}]}

    partial = await make(routes(), token="t", search=search).lookup(
        ALBUM,
        LookupContext(query=ALBUM),
    )

    assert partial.candidate is not None
    assert partial.candidate.ids[IdKind.DISCOGS_MASTER] == "1"


@pytest.mark.asyncio
async def test_soar_album_search_uses_the_year_from_an_earlier_pass() -> None:
    query = parse_query("Soar - Soar", EntityKind.ALBUM)
    found = {
        "results": [
            {"id": 52119, "type": "master", "title": "Soar - Soar", "year": "1999",
             "label": ["Stonehenge Records"], "catno": "STONE 023"},
            {"id": 4068814, "type": "master", "title": "Soar (3) - Soar", "year": "2025",
             "label": ["Efficient Space"], "catno": "ES048"},
            {"id": 695988, "type": "master", "title": "Soar (3) - Soar", "year": "1995",
             "label": ["Corazoo"], "catno": "Cora 4-1"},
        ],
    }  # fmt: skip
    master = {
        "id": 4068814,
        "title": "Soar",
        "main_release": 35890087,
        "genres": ["Electronic"],
        "styles": ["Ambient"],
    }
    release = {
        "id": 35890087,
        "title": "Soar",
        "master_id": 4068814,
        "artists": [{"name": "Soar (3)"}],
        "labels": [{"name": "Efficient Space", "catno": "ES048"}],
        "released": "2025-11-21",
    }
    identity = RecordIdentity(
        date=Sourced(value="2025-11-21", sources=[Provenance(source="musicbrainz")])
    )
    seen: list[httpx.Request] = []
    adapter = make(
        {
            f"{API}/masters/4068814": (200, master),
            f"{API}/releases/35890087": (200, release),
            f"{API}/masters/4068814/versions": (200, {}),
        },
        token="test",
        seen=seen,
        search=lambda _: (200, found),
    )

    partial = await adapter.lookup(query, LookupContext(query=query, identity=identity))

    assert partial.candidate is not None
    assert partial.candidate.ids[IdKind.DISCOGS_RELEASE] == "35890087"
    assert {tag.name for tag in partial.tags} == {"Electronic", "Ambient"}
    assert any(link.url == "https://www.discogs.com/release/35890087" for link in partial.links)
    assert [request.url.path for request in seen] == [
        "/database/search",
        "/masters/4068814",
        "/releases/35890087",
        "/masters/4068814/versions",
    ]
    await adapter.aclose()


@pytest.mark.asyncio
async def test_search_without_a_match() -> None:
    adapter = make(routes(), token="t", search=lambda _: (200, {"results": []}))

    with pytest.raises(NotFoundError, match="no matching Discogs release"):
        await adapter.lookup(ALBUM, LookupContext(query=ALBUM))


@pytest.mark.asyncio
async def test_release_search_without_master() -> None:
    def search(_: httpx.Request) -> Route:
        return 200, {"results": [{"id": 10, "type": "release", "title": "Band - Record"}]}

    partial = await make(routes(), token="t", search=search).lookup(
        TRACK,
        LookupContext(query=TRACK),
    )

    assert partial.candidate is not None


@pytest.mark.asyncio
async def test_track_not_on_the_release() -> None:
    query = parse_query("Band - Missing", EntityKind.TRACK)

    with pytest.raises(NotFoundError, match="not on the Discogs release"):
        await make(routes()).lookup(query, with_ids(query, discogs_master="1"))


@pytest.mark.asyncio
async def test_release_without_artist_or_label() -> None:
    release = RELEASE | {"artists": [{"name": "Band"}], "labels": []}
    adapter = make(routes(**{f"{API}/releases/10": (200, release)}))

    partial = await adapter.lookup(ALBUM, with_ids(ALBUM, discogs_release="10"))

    kinds = {r.kind for r in partial.relations}
    assert RelationKind.MEMBER not in kinds
    assert RelationKind.LABEL_RELEASE not in kinds


@pytest.mark.asyncio
async def test_self_released_record_does_not_read_a_label_catalog() -> None:
    release = RELEASE | {"labels": [{"id": 5, "name": "Self-Published", "catno": "SR1"}]}
    seen: list[httpx.Request] = []
    adapter = make(routes(**{f"{API}/releases/10": (200, release)}), seen=seen)

    partial = await adapter.lookup(ALBUM, with_ids(ALBUM, discogs_release="10"))

    assert isinstance(partial.candidate, RecordCandidate)
    assert [(label.name, label.catalog_number) for label in partial.candidate.labels] == [
        ("Self-Published", "SR1")
    ]
    assert all(request.url.path != "/labels/5/releases" for request in seen)
    assert all(r.kind is not RelationKind.LABEL_RELEASE for r in partial.relations)


def test_api_access_with_no_permitted_html_transports() -> None:
    config = LookupConfig.model_validate(
        {"http": {"escalation": []}, "sources": {"discogs": {"html_transports": ["browser"]}}},
    )
    adapter = DiscogsAdapter(config, HttpResources())

    assert adapter.status().ready
    access = adapter.access()
    assert access.api
    assert access.html_transports == []
    assert access.browser_headless is None
    assert not access.headed_fallback


@pytest.mark.parametrize(
    ("discogs", "rate"),
    [({}, ANONYMOUS_RATE), ({"token": "t"}, 1.0), ({"rate": 2.0}, 2.0)],
)
def test_rate_without_a_token(discogs: dict[str, object], rate: float) -> None:
    adapter = DiscogsAdapter(
        LookupConfig.model_validate({"sources": {"discogs": discogs}}),
        HttpResources(),
    )

    assert adapter.client.settings.rate == rate


def test_user_agent_setting_applies_to_the_api_client() -> None:
    config = LookupConfig.model_validate(
        {"sources": {"discogs": {"user_agent": "Mine/1.0", "token": SecretStr("t")}}},
    )
    adapter = DiscogsAdapter(config, HttpResources())

    assert adapter.client.spec.headers["user-agent"] == "Mine/1.0"


PRESSING = {"id": 10, "type": "release", "title": "Band - Record", "master_id": 1}


def hinted(**fields: object) -> AlbumQuery:
    return AlbumQuery.model_validate({"artist": "Band", "title": "Record", **fields})


async def hinted_search(
    query: AlbumQuery,
    answers: list[list[dict[str, object]]],
    context: LookupContext | None = None,
    table: Mapping[str, Route] | None = None,
) -> tuple[RecordCandidate, list[dict[str, str]]]:
    """Return the candidate found and the parameters of each search."""
    asked: list[dict[str, str]] = []
    left = iter(answers)

    def search(request: httpx.Request) -> Route:
        asked.append(dict(request.url.params))
        return 200, {"results": next(left)}

    releases = {f"{API}/releases/20": (200, RELEASE | {"id": 20}), **(table or {})}
    adapter = make(routes() | releases, token="t", search=search)
    partial = await adapter.lookup(query, context or LookupContext(query=query))
    await adapter.aclose()
    assert isinstance(partial.candidate, RecordCandidate)
    return partial.candidate, asked


@pytest.mark.asyncio
async def test_hinted_search_reads_the_pressing() -> None:
    pressings = [PRESSING | {"year": "1994"}, PRESSING | {"id": 20, "year": "2013"}]

    candidate, asked = await hinted_search(
        hinted(year=2013, label="Label"),
        [[*pressings, PRESSING | {"id": 30, "year": "2013"}]],
    )

    assert candidate.ids[IdKind.DISCOGS_RELEASE] == "20"
    assert candidate.ids[IdKind.DISCOGS_MASTER] == "1"
    assert asked == [
        {"artist": "Band", "release_title": "Record", "label": "Label", "year": "2013",
         "type": "release", "per_page": "25"},
    ]  # fmt: skip


@pytest.mark.asyncio
async def test_hinted_search_accepts_a_pressing_without_a_master() -> None:
    alone = RELEASE | {"id": 20, "master_id": None}
    masterless = PRESSING | {"id": 20, "master_id": 0}
    table: dict[str, Route] = {f"{API}/releases/20": (200, alone)}

    candidate, _ = await hinted_search(hinted(year=2013), [[masterless]], table=table)

    assert candidate.ids[IdKind.DISCOGS_RELEASE] == "20"


@pytest.mark.asyncio
async def test_a_barcode_typo_falls_back_to_the_other_hints_then_to_masters() -> None:
    query = hinted(barcode="123", year=2013)
    stranger = PRESSING | {"title": "Somebody - Else"}
    master = {"id": 1, "type": "master", "title": "Band - Record", "year": "1994"}

    by_year, _ = await hinted_search(query, [[stranger], [PRESSING | {"id": 20}]])
    by_master, asked = await hinted_search(query, [[], [], [master]])

    assert by_year.ids[IdKind.DISCOGS_RELEASE] == "20"
    assert by_master.ids[IdKind.DISCOGS_RELEASE] == "10"
    assert [params["type"] for params in asked] == ["release", "release", "master"]
    assert asked[0] == {"barcode": "123", "type": "release", "per_page": "25"}


@pytest.mark.asyncio
async def test_hinted_search_keeps_to_the_master_of_an_earlier_pass() -> None:
    query = hinted(year=2013)
    known = with_ids(query, discogs_master="1")
    foreign = PRESSING | {"id": 30, "master_id": 2}

    found, _ = await hinted_search(query, [[foreign, PRESSING | {"id": 20}]], known)
    kept, asked = await hinted_search(query, [[foreign]], known)

    assert found.ids[IdKind.DISCOGS_RELEASE] == "20"
    assert kept.ids[IdKind.DISCOGS_RELEASE] == "10"
    assert len(asked) == 1


@pytest.mark.asyncio
async def test_a_release_of_an_earlier_pass_yields_to_the_hints() -> None:
    query = hinted(year=2013)

    found, _ = await hinted_search(
        query,
        [[PRESSING | {"id": 20}]],
        with_ids(query, discogs_release="10"),
    )

    assert found.ids[IdKind.DISCOGS_RELEASE] == "20"


@pytest.mark.asyncio
async def test_no_hinted_search_when_the_query_names_the_release_or_gives_no_hints() -> None:
    named = hinted(year=2013, ids={IdKind.DISCOGS_RELEASE: "10"})
    plain = hinted()
    typed = hinted(release_type=ReleaseType.ALBUM)

    for query, context in (
        (named, LookupContext(query=named)),
        (plain, with_ids(plain, discogs_master="1")),
        (typed, with_ids(typed, discogs_master="1")),
    ):
        candidate, asked = await hinted_search(query, [], context)
        assert candidate.ids[IdKind.DISCOGS_RELEASE] == "10"
        assert asked == []


@pytest.mark.asyncio
async def test_hints_without_a_token_use_the_known_master() -> None:
    query = hinted(year=2013)
    seen: list[httpx.Request] = []

    partial = await make(routes(), seen=seen).lookup(query, with_ids(query, discogs_master="1"))

    assert partial.candidate is not None
    assert all(request.url.path != "/database/search" for request in seen)


LIVE_RELEASE = RELEASE | {"id": 20, "tracklist": [{"title": "Song (Live)"}]}


def hinted_track(**fields: object) -> TrackQuery:
    return TrackQuery.model_validate({"artist": "Band", "title": "Song", **fields})


async def track_search(
    query: TrackQuery,
    answers: list[list[dict[str, object]]],
    context: LookupContext | None = None,
    table: Mapping[str, Route] | None = None,
) -> tuple[RecordCandidate, list[dict[str, str]]]:
    """Return the candidate and the searches for a release, the compilation search aside."""
    asked: list[dict[str, str]] = []
    left = iter(answers)

    def search(request: httpx.Request) -> Route:
        params = dict(request.url.params)
        if params.get("format") == "Compilation":
            return 200, {"results": []}
        asked.append(params)
        return 200, {"results": next(left)}

    adapter = make(
        {**routes(), f"{API}/releases/20": (200, RELEASE | {"id": 20}), **(table or {})},
        token="t",
        search=search,
    )
    partial = await adapter.lookup(query, context or LookupContext(query=query))
    await adapter.aclose()
    assert isinstance(partial.candidate, RecordCandidate)
    return partial.candidate, asked


@pytest.mark.asyncio
async def test_a_track_is_read_from_the_hinted_album() -> None:
    query = hinted_track(album="Record", year=2013)
    pressings = [PRESSING, PRESSING | {"id": 20, "year": "2013"}]

    for context in (LookupContext(query=query), with_ids(query, discogs_master="7")):
        candidate, asked = await track_search(query, [pressings], context)

        assert candidate.title == "Song"
        assert candidate.ids[IdKind.DISCOGS_RELEASE] == "20"
        assert candidate.ids[IdKind.DISCOGS_MASTER] == "1"
        assert asked == [
            {"artist": "Band", "release_title": "Record", "type": "release", "per_page": "25"},
        ]


@pytest.mark.asyncio
async def test_a_track_is_searched_for_by_label_and_year_without_an_album() -> None:
    query = hinted_track(label="Warp Records", year=2013)

    candidate, asked = await track_search(query, [[PRESSING | {"id": 20}]])

    assert candidate.ids[IdKind.DISCOGS_RELEASE] == "20"
    assert asked == [
        {"artist": "Band", "track": "Song", "label": "Warp", "year": "2013", "type": "release",
         "per_page": "25"},
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("results", "table"),
    [
        ([], {}),
        ([PRESSING | {"title": "Band - Other"}], {}),
        ([PRESSING | {"id": 404}], {}),
        ([PRESSING | {"id": 20}], {f"{API}/releases/20": (200, RELEASE | {"tracklist": []})}),
        ([PRESSING | {"id": 20}], {f"{API}/releases/20": (200, LIVE_RELEASE)}),
    ],
)
@pytest.mark.asyncio
async def test_a_hinted_album_without_the_track_falls_back(
    results: list[dict[str, object]],
    table: dict[str, Route],
) -> None:
    query = hinted_track(album="Record")

    searched, asked = await track_search(query, [results, [PRESSING]], table=table)
    known, _ = await track_search(query, [results], with_ids(query, discogs_master="1"), table)

    assert searched.ids[IdKind.DISCOGS_RELEASE] == "10"
    assert known.ids[IdKind.DISCOGS_RELEASE] == "10"
    assert asked[1] == {"artist": "Band", "track": "Song", "type": "release", "per_page": "25"}


@pytest.mark.asyncio
async def test_no_hinted_track_search_for_a_known_release_or_a_mere_length() -> None:
    named = hinted_track(album="Record", ids={IdKind.DISCOGS_RELEASE: "10"})
    timed = hinted_track(duration=200)

    _, by_release = await track_search(named, [])
    _, by_length = await track_search(timed, [[PRESSING]])

    assert by_release == []
    assert [params.get("track") for params in by_length] == ["Song"]


async def artist_lookup(
    query: ArtistQuery,
    results: list[dict[str, object]],
    credited: list[dict[str, object]],
    identity: ArtistIdentity | None = None,
) -> tuple[str, list[str]]:
    """Return the Discogs artist found and what each search was for."""
    asked: list[str] = []

    def search(request: httpx.Request) -> Route:
        asked.append(request.url.params["type"])
        if asked[-1] == "release":
            assert request.url.params["release_title"] == query.release
            return 200, {"results": results}
        return 200, {"results": [{"id": 4, "type": "artist", "title": "Band"}]}

    artists = {f"{API}/artists/{n}": (200, {"id": n, "name": f"Band ({n})"}) for n in (3, 4)}
    release = {f"{API}/releases/10": (200, RELEASE | {"artists": credited})}
    adapter = make({**artists, **release}, token="t", search=search)
    context = LookupContext(
        query=query,
        identity=identity or RecordIdentity(),
        facets=frozenset({Capability.IDENTITY}),
    )
    partial = await adapter.lookup(query, context)
    await adapter.aclose()
    assert partial.candidate is not None
    return partial.candidate.ids[IdKind.DISCOGS_ARTIST], asked


HINTED_ARTIST = ArtistQuery(name="Band", release="Record")
CREDITS: list[dict[str, object]] = [
    {"id": 5, "name": "Someone"},
    {"name": "Band"},
    {"id": 3, "name": "Band (2)", "anv": "The Band"},
]


@pytest.mark.asyncio
async def test_a_release_tells_namesakes_apart() -> None:
    results = [PRESSING | {"title": "Band - Other"}, PRESSING | {"title": "Band (2) - Record"}]

    assert await artist_lookup(HINTED_ARTIST, results, CREDITS) == ("3", ["release"])


@pytest.mark.parametrize(
    ("results", "credited"),
    [
        ([], CREDITS),
        ([PRESSING | {"title": "Various - Record"}], CREDITS),
        ([PRESSING | {"id": 404}], CREDITS),
        ([PRESSING], [{"id": 194, "name": "Various"}]),
    ],
)
@pytest.mark.asyncio
async def test_an_unhelpful_release_leaves_the_name_search(
    results: list[dict[str, object]],
    credited: list[dict[str, object]],
) -> None:
    found = await artist_lookup(HINTED_ARTIST, results, credited)

    assert found == ("4", ["release", "artist"])


@pytest.mark.asyncio
async def test_a_known_artist_id_needs_no_release_search() -> None:
    external = ExternalId(kind=IdKind.DISCOGS_ARTIST, value="4", sources=[])
    identity = ArtistIdentity(external_ids=[external])

    assert await artist_lookup(HINTED_ARTIST, [PRESSING], CREDITS, identity) == ("4", [])


@pytest.mark.asyncio
async def test_a_release_survives_its_failed_secondary_requests() -> None:
    down: Route = (500, {})
    table = dict.fromkeys(routes(), down) | {f"{API}/releases/10": (200, RELEASE)}
    adapter = make(table, token="t", search=lambda _: down)

    album = await adapter.lookup(ALBUM, with_ids(ALBUM, discogs_release="10", discogs_master="1"))
    track = await adapter.lookup(TRACK, with_ids(TRACK, discogs_release="10"))
    await adapter.aclose()

    assert isinstance(album.candidate, RecordCandidate)
    assert album.candidate.title == "Record"
    # The master, the artist, and the label's releases; a track also searches compilations.
    assert [error.kind for error in album.errors] == [ErrorKind.FAILED] * 3
    assert isinstance(track.candidate, RecordCandidate)
    assert len(track.errors) == 4


@pytest.mark.asyncio
async def test_failed_versions_keep_the_master() -> None:
    adapter = make(routes(**{f"{API}/masters/1/versions": (500, {})}))

    partial = await adapter.lookup(ALBUM, with_ids(ALBUM, discogs_master="1"))
    await adapter.aclose()

    assert "Ambient" in {tag.name for tag in partial.tags}
    assert len(partial.errors) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "path", "body"),
    [
        ("artist", "artists/3", {"id": 3, "name": "Band"}),
        ("label", "labels/5", {"id": 5, "name": "Label"}),
    ],
)
async def test_a_failed_release_list_keeps_the_profile(
    kind: str,
    path: str,
    body: dict[str, object],
) -> None:
    query = parse_query(f"https://www.discogs.com/{kind}/{body['id']}-x")
    adapter = make({f"{API}/{path}": (200, body), f"{API}/{path}/releases": (500, {})})

    partial = await adapter.lookup(query, LookupContext(query=query))
    await adapter.aclose()

    assert partial.candidate is not None
    assert len(partial.errors) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("query", [ALBUM, TRACK])
async def test_relation_requests_are_skipped_without_the_relations_facet(query: Query) -> None:
    seen: list[httpx.Request] = []
    adapter = make(routes(), seen=seen)
    wanted = LookupContext(
        query=query,
        identity=with_ids(query, discogs_release="10", discogs_master="1").identity,
        facets=frozenset({Capability.TAGS}),
    )

    partial = await adapter.lookup(query, wanted)
    await adapter.aclose()

    assert "Ambient" in {tag.name for tag in partial.tags}
    assert not partial.errors
    assert {request.url.path for request in seen} == {"/releases/10", "/masters/1"}


@pytest.mark.asyncio
async def test_master_search_sends_discogs_name_of_various_artists() -> None:
    query = parse_query("VA - Record", EntityKind.ALBUM)
    sent: list[dict[str, str]] = []

    def search(request: httpx.Request) -> Route:
        sent.append(dict(request.url.params))
        return 200, {"results": []}

    adapter = make({}, token="test", search=search)

    with pytest.raises(NotFoundError):
        await adapter.lookup(query, LookupContext(query=query))

    assert sent[0]["artist"] == "Various"
    await adapter.aclose()


@pytest.mark.asyncio
async def test_album_without_a_master_is_found_among_releases() -> None:
    query = AlbumQuery(artist="Band", title="Record Mixtape")
    lone = {"id": 20, "type": "release", "title": "Band - Record"}

    candidate, asked = await hinted_search(query, [[], [lone]])

    assert candidate.ids[IdKind.DISCOGS_RELEASE] == "20"
    assert [(params["type"], params["release_title"]) for params in asked] == [
        ("master", "Record"),
        ("release", "Record"),
    ]
