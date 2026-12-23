import pytest

from uyedig.core import (
    ArtworkKind,
    EntityKind,
    Hints,
    IdKind,
    LinkTarget,
    RecordKey,
    RelationKind,
    ReleaseType,
    Scope,
    VersionInfo,
    VersionKind,
)
from uyedig.sources.adapters.musicbrainz import models
from uyedig.sources.adapters.musicbrainz import parse as p

ARTIST = {"id": "a1", "name": "Everything but the Girl"}
CREDIT = [{"name": "Everything but the Girl", "joinphrase": "", "artist": ARTIST}]


def recording(rid: str, **fields: object) -> models.Recording:
    return models.Recording.model_validate(
        {"id": rid, "title": "Missing", "artist-credit": CREDIT} | fields,
    )


def relation(**fields: object) -> models.Relation:
    return models.Relation.model_validate(fields)


@pytest.mark.parametrize(
    ("title", "comment", "expected"),
    [
        ("Missing", "", VersionKind.ORIGINAL),
        ("Missing", "“Amplified Heart” album original mix", VersionKind.ORIGINAL),
        ("Missing", "live, 1997: London, England", VersionKind.LIVE),
        ("Missing", "Todd Terry remix", VersionKind.REMIX),
        ("Missing", "single version", VersionKind.EDIT),
        ("Missing", "explicit", VersionKind.ORIGINAL),
        ("Missing", "clean", VersionKind.EDIT),
        ("Missing", "deluxe", VersionKind.ORIGINAL),
        ("Missing (Todd Terry remix)", "", VersionKind.REMIX),
        ("Missing (Todd Terry remix)", "live", VersionKind.REMIX),
    ],
)
def test_recording_version(title: str, comment: str, expected: VersionKind) -> None:
    assert p.recording_version(title, comment).kind is expected


@pytest.mark.parametrize(
    ("comment", "excerpt"),
    [
        ("part of “Grandmix: The 90s Edition” DJ-mix", True),
        ("part of a “Pacha Classics” (AU) DJ\u2010mix", True),
        ("DJ mix version", True),
        ("live, 1996", False),
        ("", False),
    ],
)
def test_mix_excerpts(comment: str, excerpt: bool) -> None:
    assert p.is_mix_excerpt(comment) is excerpt


def test_ranking_prefers_official_main_releases_then_year_then_release_count() -> None:
    album = {"id": "rg1", "primary-type": "Album"}
    compilation = {"id": "rg2", "primary-type": "Album", "secondary-types": ["Compilation"]}
    official = {"status": "Official"}
    candidates = [
        recording(
            "partial-date",
            **{
                "first-release-date": "1994-06",
                "releases": [official | {"id": "1", "release-group": compilation}],
            },
        ),
        recording(
            "few",
            **{
                "first-release-date": "1994-06-13",
                "releases": [official | {"id": "2", "release-group": album}],
            },
        ),
        recording(
            "many",
            **{
                "first-release-date": "1994-06-13",
                "releases": [official | {"id": str(i), "release-group": album} for i in range(3)],
            },
        ),
        recording("excerpt", disambiguation="part of “x” DJ-mix"),
        recording("video", video=True),
        recording("other", title="Walking Wounded"),
    ]

    ranked = p.rank_recordings(
        RecordKey("Everything but the Girl", "Missing", EntityKind.TRACK),
        candidates,
    )

    assert [r.id for r in ranked] == ["many", "few", "partial-date"]


def test_ranking_reads_an_alternative_title_in_brackets() -> None:
    album = {"id": "rg1", "primary-type": "Album"}
    compilation = {"id": "rg2", "primary-type": "Album", "secondary-types": ["Compilation"]}
    official = {"status": "Official"}
    candidates = [
        recording(
            "compilation",
            title="There There",
            **{
                "first-release-date": "2003-08-18",
                "releases": [official | {"id": "1", "release-group": compilation}],
            },
        ),
        recording(
            "album",
            title="There There. (The Boney King of Nowhere.)",
            **{
                "first-release-date": "2003-05-19",
                "releases": [official | {"id": "2", "release-group": album}],
            },
        ),
    ]

    ranked = p.rank_recordings(
        RecordKey("Everything but the Girl", "There There", EntityKind.TRACK),
        candidates,
    )

    assert [r.id for r in ranked] == ["album", "compilation"]


def test_first_release_prefers_official_main_releases() -> None:
    releases = [
        models.ReleaseRef.model_validate({"id": "bootleg", "status": "Bootleg", "date": "1990"}),
        models.ReleaseRef.model_validate(
            {
                "id": "comp",
                "status": "Official",
                "date": "1993",
                "release-group": {
                    "id": "g",
                    "secondary-types": ["Compilation"],
                    "primary-type": "Album",
                },
            },
        ),
        models.ReleaseRef.model_validate(
            {
                "id": "album",
                "status": "Official",
                "date": "1994",
                "release-group": {"id": "h", "primary-type": "Album"},
            },
        ),
    ]

    first = p.first_release(releases)

    assert first is not None
    assert first.id == "album"
    assert p.first_release([]) is None


@pytest.mark.parametrize(
    ("kind", "direction", "expected", "note"),
    [
        ("remix", "forward", RelationKind.REMIX_OF, None),
        ("remix", "backward", RelationKind.REMIXED_BY, None),
        ("samples material", "forward", RelationKind.SAMPLES, None),
        ("samples material", "backward", RelationKind.SAMPLED_BY, None),
        ("mashes up", "backward", RelationKind.SAMPLED_BY, "mash-up"),
        ("edit", "forward", RelationKind.OTHER_VERSION, "edit"),
    ],
)
def test_recording_relation_directions(
    kind: str,
    direction: str,
    expected: RelationKind,
    note: str | None,
) -> None:
    target = {"id": "r9", "title": "Other", "artist-credit": CREDIT}
    found = p.recording_relations(
        [
            relation(
                type=kind,
                direction=direction,
                **{"target-type": "recording"},
                recording=target,
            ),
            relation(
                type="music video",
                direction="forward",
                **{"target-type": "recording"},
                recording=target,
            ),
            relation(
                type=kind,
                direction=direction,
                **{"target-type": "recording"},
                recording=target | {"video": True},
            ),
        ],
        Scope.RECORDING,
        "https://musicbrainz.org/recording/r1",
    )

    assert [(r.kind, r.note, r.target.artist) for r in found] == [
        (expected, note, "Everything but the Girl"),
    ]


WORK = models.Work.model_validate(
    {
        "id": "w1",
        "title": "Missing",
        "relations": [
            {
                "type": "performance",
                "target-type": "recording",
                "attributes": ["cover"],
                "recording": {"id": "c1", "title": "Missing"},
            },
            {
                "type": "performance",
                "target-type": "recording",
                "attributes": [],
                "recording": {"id": "o1", "title": "Missing"},
            },
            {
                "type": "performance",
                "target-type": "recording",
                "attributes": ["cover"],
                "recording": {"id": "r1", "title": "Missing"},
            },
        ],
    },
)


@pytest.mark.parametrize(
    ("version", "is_cover", "expected"),
    [
        (VersionKind.ORIGINAL, False, [(RelationKind.COVERED_BY, "c1")]),
        (VersionKind.ORIGINAL, True, [(RelationKind.COVER_OF, "w1")]),
        (VersionKind.REMIX, False, [(RelationKind.REMIX_OF, "w1")]),
        (VersionKind.LIVE, False, [(RelationKind.OTHER_VERSION, "w1")]),
    ],
)
def test_work_relations(
    version: VersionKind,
    is_cover: bool,
    expected: list[tuple[RelationKind, str]],
) -> None:
    found = p.work_relations(WORK, "r1", VersionInfo(kind=version), is_cover)

    assert [(r.kind, next(iter(r.target.ids.values()))) for r in found] == expected


def test_tags_are_weighted_and_genres_marked() -> None:
    tags = p.tags(
        [
            models.Tag(name="90s", count=2),
            models.Tag(name="house", count=4),
            models.Tag(name="bad", count=-1),
        ],
        [models.Tag(name="house", count=4)],
        Scope.RECORDING,
        "https://musicbrainz.org/recording/r1",
    )

    assert [(t.name, t.kind.value, t.weight) for t in tags] == [
        ("house", "genre", 1.0),
        ("90s", "tag", 0.5),
    ]
    assert p.tags([], [], Scope.RECORDING, "u") == []


def test_url_relations_give_ids_and_links() -> None:
    relations = [
        relation(
            type="wikidata",
            **{"target-type": "url"},
            url={"resource": "https://www.wikidata.org/wiki/Q3859219"},
        ),
        relation(
            type="discogs",
            **{"target-type": "url"},
            url={"resource": "https://www.discogs.com/master/21491"},
        ),
        relation(
            type="free streaming",
            **{"target-type": "url"},
            url={"resource": "https://open.spotify.com/album/1"},
        ),
        relation(
            type="other databases",
            **{"target-type": "url"},
            url={"resource": "https://rateyourmusic.com/x"},
        ),
        relation(type="producer", **{"target-type": "artist"}, artist=ARTIST),
    ]

    assert p.url_ids(relations) == {"wikidata": "Q3859219", "discogs_master": "21491"}
    assert [(link.service, link.target) for link in p.links(relations, LinkTarget.TRACK, "u")] == [
        ("spotify", LinkTarget.ALBUM),
        ("rateyourmusic", LinkTarget.TRACK),
    ]


def test_phrase_escapes_quotes() -> None:
    assert p.phrase('Say "Hi" \\ bye') == '"Say \\"Hi\\" \\\\ bye"'


def test_artist_relations() -> None:
    def related(type_: str, name: str, direction: str, *attributes: str) -> dict[str, object]:
        artist = {"id": f"id-{name}", "name": name}
        return {
            "type": type_,
            "target-type": "artist",
            "direction": direction,
            "attributes": attributes,
            "artist": artist,
        }

    artist = models.Artist.model_validate(
        {
            "id": "a1",
            "name": "Band",
            "relations": [
                related("member of band", "Singer", "backward", "lead vocals"),
                related("married", "Spouse", "forward"),
                related("subgroup", "Offshoot", "forward"),
                {"type": "collaboration", "target-type": "artist"},
                related("supporting musician", "Session", "backward", "guitar", "bass"),
                related("member of band", "Supergroup", "forward"),
            ],
        },
    )

    relations = p.artist_relations(artist)

    assert [(r.kind, r.target.name, r.note) for r in relations] == [
        (RelationKind.MEMBER, "Singer", "lead vocals"),
        (RelationKind.ASSOCIATED, "Offshoot", "subgroup"),
        (RelationKind.ASSOCIATED, "Session", "supporting musician: guitar, bass"),
        (RelationKind.PROJECT, "Supergroup", None),
    ]
    assert relations[1].target.ids == {IdKind.MUSICBRAINZ_ARTIST: "id-Offshoot"}
    assert {r.scope for r in relations} == {Scope.ARTIST}
    assert relations[0].sources[0].url == "https://musicbrainz.org/artist/a1"


def release_with(**archive: bool) -> models.Release:
    return models.Release.model_validate(
        {"id": "r1", "title": "Missing", "cover-art-archive": archive},
    )


def test_artwork_lists_the_covers_the_archive_holds() -> None:
    images = p.artwork(release_with(front=True, back=True), None)

    assert [(i.kind, i.url, i.thumbnail_url) for i in images] == [
        (
            ArtworkKind.FRONT,
            "https://coverartarchive.org/release/r1/front",
            "https://coverartarchive.org/release/r1/front-250",
        ),
        (
            ArtworkKind.BACK,
            "https://coverartarchive.org/release/r1/back",
            "https://coverartarchive.org/release/r1/back-250",
        ),
    ]
    assert images[0].scope is Scope.RELEASE
    assert images[0].sources[0].url == "https://musicbrainz.org/release/r1"
    assert (images[0].width, images[0].height) == (None, None)


@pytest.mark.parametrize(
    ("minimum", "suffix"),
    [(400, "front-500"), (600, "front-1200"), (2000, "front")],
)
def test_artwork_takes_the_smallest_thumbnail_that_reaches_the_minimum(
    minimum: int,
    suffix: str,
) -> None:
    [front] = p.artwork(release_with(front=True), minimum)

    assert front.url == f"https://coverartarchive.org/release/r1/{suffix}"


@pytest.mark.parametrize("archive", [{}, {"front": True, "darkened": True}])
def test_artwork_is_empty_without_served_covers(archive: dict[str, bool]) -> None:
    assert p.artwork(release_with(**archive), None) == []


def group(mbid: str, **fields: object) -> models.ReleaseGroup:
    credit = [{"name": "Band", "artist": {"id": "a", "name": "Band"}}]
    return models.ReleaseGroup.model_validate(
        {"id": mbid, "title": "Record", "artist-credit": credit, **fields},
    )


def test_release_groups_rank_by_the_hinted_year_and_type() -> None:
    album = group("album", **{"primary-type": "Album", "first-release-date": "1990"})
    single = group("single", **{"primary-type": "Single", "first-release-date": "1994"})
    best_of = group(
        "best",
        **{
            "primary-type": "Album",
            "secondary-types": ["Compilation"],
            "first-release-date": "2000",
        },
    )
    groups = [album, single, best_of]

    def order(hints: Hints) -> list[str]:
        key = RecordKey("Band", "Record", EntityKind.ALBUM, hints=hints)
        return [found.id for found in p.rank_release_groups(key, groups)]

    assert order(Hints()) == ["album", "single", "best"]
    assert order(Hints(year=1994)) == ["single", "album", "best"]
    assert order(Hints(release_types=(ReleaseType.COMPILATION,)))[0] == "best"
    assert order(Hints(year=1234)) == ["album", "single", "best"]


@pytest.mark.parametrize(
    ("title", "hints", "expected"),
    [
        ("Come to Daddy EP", Hints(), ["ep", "single"]),
        ("Come to Daddy - E.P.", Hints(), ["ep", "single"]),
        ("Come to Daddy Single", Hints(), ["single", "ep"]),
        ("Come to Daddy EP", Hints(release_types=(ReleaseType.SINGLE,)), ["single", "ep"]),
    ],
)
def test_the_written_format_word_ranks_its_type_first(
    title: str,
    hints: Hints,
    expected: list[str],
) -> None:
    fields = {"title": "Come to Daddy", "artist-credit": CREDIT}
    types = {"single": "Single", "ep": "EP"}
    # The type the query does not name comes first, so that only ranking can move it.
    listed = list(reversed(expected))
    groups = [
        models.ReleaseGroup.model_validate(
            fields | {"id": name, "primary-type": types[name], "first-release-date": "1997"},
        )
        for name in listed
    ]
    releases = [
        models.Release.model_validate(
            fields
            | {
                "id": name,
                "date": "1997",
                "release-group": {"id": name, "primary-type": types[name]},
            },
        )
        for name in listed
    ]
    key = RecordKey("Everything but the Girl", title, EntityKind.ALBUM, hints=hints)

    assert [found.id for found in p.rank_release_groups(key, groups)] == expected
    assert [found.id for found in p.rank_releases(key, releases)] == expected


@pytest.mark.parametrize("title", ["Come to Daddy", "Come to Daddy Mixtape"])
def test_without_a_written_type_the_ranking_keeps_its_order(title: str) -> None:
    fields = {"title": "Come to Daddy", "artist-credit": CREDIT}
    groups = [
        models.ReleaseGroup.model_validate(fields | {"id": kind, "primary-type": kind})
        for kind in ("Single", "EP")
    ]
    key = RecordKey("Everything but the Girl", title, EntityKind.ALBUM)

    assert [found.id for found in p.rank_release_groups(key, groups)] == ["Single", "EP"]
