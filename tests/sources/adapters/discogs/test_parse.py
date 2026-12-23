from collections.abc import Callable

import pytest

from uyedig.core import (
    ArtworkKind,
    Discrepancy,
    EntityKind,
    Hints,
    IdKind,
    LabelRef,
    NotFoundError,
    RecordIdentity,
    RecordKey,
    RelationKind,
    ReleaseType,
    Scope,
    Sourced,
    TagKind,
    TextKind,
)
from uyedig.sources.adapters.discogs import models
from uyedig.sources.adapters.discogs import parse as p

Recorded = Callable[[str, str], bytes]
API = "https://api.discogs.com"


@pytest.fixture
def ok_computer(recorded: Recorded) -> models.Release:
    body = recorded("paranoid_android", f"GET {API}/releases/4950798")
    return models.Release.model_validate_json(body)


@pytest.fixture
def huerco(recorded: Recorded) -> tuple[models.Master, models.Release]:
    master = models.Master.model_validate_json(recorded("huerco_s", f"GET {API}/masters/1016511"))
    release = models.Release.model_validate_json(
        recorded("huerco_s", f"GET {API}/releases/8541536"),
    )
    return master, release


def test_album_candidate(huerco: tuple[models.Master, models.Release]) -> None:
    master, release = huerco

    candidate = p.album_candidate(release, master)

    assert (candidate.artist, candidate.date, candidate.url) == (
        "Huerco S.",
        "2016-06-20",
        "https://www.discogs.com/master/1016511",
    )
    assert [(label.name, label.catalog_number) for label in candidate.labels] == [
        ("Proibito", "PRB018"),
    ]
    assert candidate.ids == {
        IdKind.DISCOGS_RELEASE: "8541536",
        IdKind.DISCOGS_MASTER: "1016511",
        IdKind.DISCOGS_ARTIST: "2367552",
    }


def test_release_without_master(ok_computer: models.Release) -> None:
    candidate = p.album_candidate(ok_computer, None)

    assert candidate.url == "https://www.discogs.com/release/4950798"
    assert candidate.upcs == ["724385522918"]
    assert candidate.ids[IdKind.DISCOGS_MASTER] == "21491"


def test_track_credits_cover_release_wide_and_track_credits(ok_computer: models.Release) -> None:
    track = p.find_track(ok_computer, RecordKey("Radiohead", "Paranoid Android", EntityKind.TRACK))

    assert track is not None
    people = p.release_credits(ok_computer, track)
    candidate = p.track_candidate(ok_computer, None, track)

    assert ("mixed", "Nigel Godrich") in {(c.role, c.name) for c in people}
    assert {c.scope for c in people} <= {Scope.RELEASE, Scope.RECORDING}
    assert (candidate.kind, candidate.title) == (EntityKind.TRACK, "Paranoid Android")
    assert p.find_track(ok_computer, RecordKey("Radiohead", "Creep", EntityKind.TRACK)) is None


def test_album_credits_name_their_tracks() -> None:
    release = models.Release(
        id=1,
        title="R",
        extraartists=[models.ArtistCredit(name="A (2)", role="Mixed By", tracks="A1 to A2")],
        tracklist=[
            models.Track(position="A1", title="One"),
            models.Track(
                position="A2",
                title="Two",
                extraartists=[models.ArtistCredit(name="B", anv="Bee", role="Vocals [Lead]")],
            ),
        ],
    )

    people = p.release_credits(release)
    for_two = p.release_credits(release, release.tracklist[1])

    assert [(c.role, c.name, c.detail, c.scope) for c in people] == [
        ("mixed", "A", "tracks A1 to A2", Scope.RELEASE),
        ("vocals", "Bee", "Lead, track A2", Scope.RECORDING),
    ]
    assert [(c.role, c.name, c.scope) for c in for_two] == [
        ("mixed", "A", Scope.RECORDING),
        ("vocals", "Bee", Scope.RECORDING),
    ]


def test_roles_and_track_ranges() -> None:
    assert p.roles("Producer, Arranged By [Strings, Brass], Written-By") == [
        ("producer", None),
        ("arranged", "Strings, Brass"),
        ("written", None),
    ]
    assert p.roles("") == []

    positions = ["A1", "A2", "B1", "B2"]
    assert p.covers("A1, B1", "B1", positions)
    assert p.covers("A2 to B2", "B1", positions)
    assert not p.covers("A1 to A2", "B1", positions)
    assert not p.covers("C1 to C2", "C1", positions)


def test_names() -> None:
    artists = [
        models.ArtistCredit(name="Deadbeat (3)", join="&"),
        models.ArtistCredit(name="Camara", join=","),
        models.ArtistCredit(name="X", anv="Ex"),
    ]

    assert p.credit_name(artists) == "Deadbeat & Camara, Ex"
    assert p.clean_name("Pendant (2)") == "Pendant"
    assert p.split_title("Various - Club Mix") == ("Various", "Club Mix")
    assert p.split_title("No separator") == ("", "No separator")


def test_tags_and_notes(huerco: tuple[models.Master, models.Release]) -> None:
    master, release = huerco

    tags = p.tags(master.genres, master.styles, Scope.RELEASE_GROUP, None)
    notes = p.notes(release.notes, "Release notes", Scope.RELEASE, "https://d")

    assert [(t.name, t.kind) for t in tags] == [
        ("Electronic", TagKind.GENRE),
        ("Ambient", TagKind.STYLE),
        ("Experimental", TagKind.STYLE),
    ]
    assert notes[0].kind is TextKind.WIKI
    assert notes[0].body.startswith("Recorded between 2014")
    assert p.notes("  ", "x", Scope.RELEASE, "https://d") == []


def test_placeholder_labels_and_dates() -> None:
    release = models.Release(
        id=1,
        title="R",
        released="1988-00-00",
        labels=[
            models.LabelCredit(id=1818, name="Not On Label", catno="none"),
            models.LabelCredit(id=5, name="Real (2)", catno="none"),
            models.LabelCredit(id=5, name="Real (2)", catno="R1"),
            models.LabelCredit(name="No Id", catno=""),
        ],
    )

    assert [(label.name, label.catalog_number) for label in p.labels(release)] == [
        ("Real", None),
        ("Real", "R1"),
        ("No Id", None),
    ]
    assert [r.target.name for r in p.label_relations(release)] == ["Real", "No Id"]
    assert p.album_candidate(release, None).date == "1988"
    assert p.album_candidate(models.Release(id=2, title="R", year=1990), None).date == "1990"
    assert p.album_candidate(models.Release(id=3, title="R", released="0"), None).date is None


def test_versions_and_label_releases(recorded: Recorded) -> None:
    versions = models.Versions.model_validate_json(
        recorded("paranoid_android", f"GET {API}/masters/21491/versions?per_page=25"),
    )
    catalog = models.LabelReleases(
        releases=[
            models.LabelRelease(id=1, title="OK Computer", artist="Radiohead"),
            models.LabelRelease(id=2, title="Other", artist="A (2)", catno="C1", year=2000),
            models.LabelRelease(id=3, title="Other", artist="A"),
            *(models.LabelRelease(id=10 + n, title=f"T{n}") for n in range(20)),
        ],
    )

    others = p.version_relations(versions.versions, 4950798)
    releases = p.label_release_relations(catalog.releases, "Parlophone", 2294, "OK Computer")

    assert 0 < len(others) <= p.VERSIONS_LIMIT
    assert "4950798" not in {r.target.ids[IdKind.DISCOGS_RELEASE] for r in others}
    assert releases[0].target.name == "Other"
    assert releases[0].note == "Parlophone, C1"
    assert len(releases) == p.LABEL_RELEASES_LIMIT


def test_artist_relations(recorded: Recorded) -> None:
    radiohead = models.Artist.model_validate_json(
        recorded("paranoid_android", f"GET {API}/artists/3840"),
    )
    person = models.Artist(
        id=1,
        name="P",
        groups=[models.ArtistRef(id=2, name="G")],
        aliases=[models.ArtistRef(id=3, name="Unknown (21)"), models.ArtistRef(id=4, name="Alias")],
        members=[models.ArtistRef(id=5, name="Old", active=False)],
    )

    relations = p.artist_relations(person)

    assert "Thom Yorke" in {r.target.name for r in p.artist_relations(radiohead)}
    assert [(r.kind, r.target.name, r.note) for r in relations] == [
        (RelationKind.MEMBER, "Old", "former"),
        (RelationKind.PROJECT, "G", None),
        (RelationKind.PROJECT, "Alias", "alias"),
    ]


def test_compilations() -> None:
    results = [
        models.SearchResult(id=1, type="release", title="Various - Hits", master_id=100,
                            label=["L"], catno="C"),
        models.SearchResult(id=2, type="release", title="Various - Hits", master_id=100),
        models.SearchResult(id=3, type="release", title="Band - Own", master_id=7),
        models.SearchResult(id=4, type="release", title="Band - Own Release"),
        *(models.SearchResult(id=10 + n, type="release", title=f"V - C{n}") for n in range(20)),
    ]  # fmt: skip

    relations = p.compilation_relations(results, {7, 4})

    assert relations[0].target.name == "Hits"
    assert relations[0].note == "L, C"
    assert [r.target.ids[IdKind.DISCOGS_RELEASE] for r in relations[:2]] == ["1", "10"]
    assert len(relations) == p.COMPILATIONS_LIMIT


def test_search_results() -> None:
    results = [
        models.SearchResult(id=1, type="master", title="Radiohead - Kid A"),
        models.SearchResult(id=2, type="master", title="Radiohead - OK Computer"),
    ]

    album = p.pick_result(RecordKey("Radiohead", "OK Computer", EntityKind.ALBUM), results)
    track = p.pick_result(RecordKey("Radiohead", "Airbag", EntityKind.TRACK), results)
    nobody = p.pick_result(RecordKey("Blur", "Song 2", EntityKind.TRACK), results)

    assert album is not None
    assert album.id == 2
    assert track is not None
    assert track.id == 1
    assert nobody is None


def test_album_search_prefers_an_edition_with_the_same_label_and_catalog_number() -> None:
    reference = RecordKey("Band", "Record", EntityKind.ALBUM)
    identity = RecordIdentity(
        date=Sourced(value="2025", sources=[]),
        labels=[LabelRef(name="Label", catalog_number="L-01", sources=[])],
    )
    results = [
        models.SearchResult(id=1, type="master", title="Band - Record", year="2025",
                            label=["Other"], catno="L01"),
        models.SearchResult(id=2, type="master", title="Band - Record", year="2025",
                            label=["Label"], catno="L02"),
        models.SearchResult(id=3, type="master", title="Band (2) - Record", year="2024",
                            label=["Label (2)"], catno="L 01"),
    ]  # fmt: skip

    assert p.pick_result(reference, results, identity) == results[2]
    assert p.pick_result(reference, results[:2], identity) == results[1]


def test_album_search_reports_ambiguity_when_the_year_is_disputed() -> None:
    reference = RecordKey("Band", "Record", EntityKind.ALBUM)
    identity = RecordIdentity(
        date=Sourced(value="2025", sources=[]),
        discrepancies=[
            Discrepancy(
                field="date",
                values=[Sourced(value="2025", sources=[]), Sourced(value="2020", sources=[])],
            )
        ],
    )
    results = [
        models.SearchResult(id=1, type="master", title="Band - Record", year="2025"),
        models.SearchResult(id=2, type="master", title="Band (2) - Record", year="2020"),
    ]

    with pytest.raises(NotFoundError, match="ambiguous Discogs album"):
        p.pick_result(reference, results, identity)


def test_album_search_skips_a_candidate_with_only_conflicting_evidence() -> None:
    reference = RecordKey("Band", "Record", EntityKind.ALBUM)
    identity = RecordIdentity(date=Sourced(value="2025", sources=[]))
    result = models.SearchResult(id=1, type="master", title="Band - Record", year="1999")

    assert p.pick_result(reference, [result], identity) is None
    missing_year = result.model_copy(update={"year": "0000"})
    assert p.pick_result(reference, [missing_year], identity) == missing_year


def test_links_and_appearance(huerco: tuple[models.Master, models.Release]) -> None:
    master, release = huerco

    links = p.links(release, master)
    on_master = p.appears_on(release, master)
    on_release = p.appears_on(release, None)

    assert [link.url for link in links] == [
        "https://www.discogs.com/master/1016511",
        "https://www.discogs.com/release/8541536",
        "https://www.discogs.com/artist/2367552",
    ]
    assert on_master.target.ids[IdKind.DISCOGS_MASTER] == "1016511"
    assert IdKind.DISCOGS_MASTER not in on_release.target.ids


def test_images_mark_the_primary_one_and_skip_those_without_a_url(
    huerco: tuple[models.Master, models.Release],
) -> None:
    _, release = huerco
    url = p.page("release", release.id)

    images = p.images(
        [*release.images[:2], models.Image(type="primary", uri="")],
        ArtworkKind.FRONT,
        Scope.RELEASE,
        url,
    )

    assert [(i.kind, i.width, i.height) for i in images] == [
        (ArtworkKind.FRONT, 600, 600),
        (ArtworkKind.OTHER, 600, 600),
    ]
    assert images[0].url.startswith("https://i.discogs.com/")
    assert images[0].thumbnail_url is not None
    assert images[0].sources[0].url == url


def result(result_id: int, **fields: object) -> models.SearchResult:
    base = {"id": result_id, "type": "master", "title": "Band - Record"}
    return models.SearchResult.model_validate(base | fields)


def hinted(**hints: object) -> RecordKey:
    return RecordKey("Band", "Record", EntityKind.ALBUM, hints=Hints(**hints))  # type: ignore[arg-type]


def test_hints_rank_album_results_before_earlier_evidence() -> None:
    identity = RecordIdentity(date=Sourced(value="1994", sources=[]))
    original = result(1, year="1994")
    reissue = result(2, year="2013", label=["Warp (2)", "Not On Label"], catno="W1, W2")

    assert p.pick_result(hinted(year=2013), [original, reissue], identity) == reissue
    assert p.pick_result(hinted(labels=("Warp",)), [original, reissue], identity) == reissue
    assert p.pick_result(hinted(catalog_numbers=("W-2",)), [original, reissue]) == reissue

    # Evidence decides between results the hints do not tell apart.
    assert p.pick_result(hinted(countries=("UK",)), [original, reissue], identity) == original


def test_hints_keep_the_only_match() -> None:
    identity = RecordIdentity(date=Sourced(value="1994", sources=[]))
    reissue = result(2, year="2013", label=["Warp"])

    assert p.pick_result(hinted(year=1980, labels=("Sire",)), [reissue], identity) == reissue


def test_self_release_category_is_neutral_in_earlier_label_evidence() -> None:
    identity = RecordIdentity(labels=[LabelRef(name="self-released", sources=[])])
    found = result(1, label=["Warp"])

    assert p.pick_result(hinted(), [found], identity) == found


def test_result_types_come_from_its_formats() -> None:
    best_of = result(1, format=["CD", "Album", "Compilation"])
    ep = result(2, format=["Vinyl", "EP"])
    compilation = hinted(release_types=(ReleaseType.COMPILATION,))
    album = hinted(release_types=(ReleaseType.ALBUM,))

    assert p.pick_result(compilation, [ep, best_of]) == best_of
    assert p.pick_result(hinted(release_types=(ReleaseType.EP,)), [best_of, ep]) == ep
    assert p.pick_release(album, [best_of, ep]) == best_of


def test_several_pressings_are_not_ambiguous() -> None:
    pressings = [result(n, type="release", master_id=7, year="2013") for n in (1, 2)]

    assert p.pick_release(hinted(year=2013), pressings) == pressings[0]
    assert p.pick_release(hinted(year=2013), pressings, "8") is None
    with pytest.raises(NotFoundError, match="ambiguous"):
        p.pick_result(hinted(year=2013), pressings)


def test_release_params() -> None:
    record = {"artist": "Band", "release_title": "Record"}
    key = hinted(
        barcodes=("0 123-4",),
        catalog_numbers=("W 1",),
        labels=("Warp Records",),
        year=2013,
        countries=("GB",),
        formats=("Vinyl",),
    )

    assert p.release_params(key) == [
        {"barcode": "01234"},
        record | {"catno": "W 1"},
        record | {"label": "Warp", "year": "2013", "country": "UK", "format": "Vinyl"},
    ]
    assert p.release_params(hinted(release_types=(ReleaseType.EP,), barcodes=("x",))) == []


def test_release_params_send_discogs_name_of_various_artists() -> None:
    key = RecordKey("Various Artists", "Record", EntityKind.ALBUM, hints=Hints(year=2023))

    assert p.release_params(key) == [
        {"artist": "Various", "release_title": "Record", "year": "2023"}
    ]


def test_album_search_prefers_the_same_format_word_after_the_evidence() -> None:
    key = RecordKey("Band", "Record", EntityKind.ALBUM)
    ep = models.SearchResult(id=1, type="master", title="Band - Record EP")
    record = models.SearchResult(id=2, type="master", title="Band - Record")

    assert p.pick_result(key, [ep, record]) == record
    assert p.pick_result(key, [ep]) == ep


def indexed_release() -> models.Release:
    return models.Release.model_validate(
        {
            "id": 1,
            "title": "R",
            "artists": [{"name": "Band"}],
            "extraartists": [{"name": "Mixer", "role": "Mixed By", "tracks": "A1a to A2"}],
            "tracklist": [
                {
                    "position": "",
                    "type_": "index",
                    "title": "Suite",
                    "artists": [{"name": "Guest"}],
                    "extraartists": [{"name": "Writer", "role": "Written-By"}],
                    "sub_tracks": [
                        {"position": "A1a", "title": "Dawn"},
                        {
                            "position": "A1b",
                            "title": "Dusk",
                            "extraartists": [{"name": "Player", "role": "Cello"}],
                        },
                    ],
                },
                {"position": "A2", "title": "Coda"},
            ],
        },
    )


def test_part_of_an_index_track_is_found_with_its_inherited_artist() -> None:
    release = indexed_release()

    track = p.find_track(release, RecordKey("Guest", "Dusk", EntityKind.TRACK))

    assert track is not None
    assert (track.position, track.title) == ("A1b", "Dusk")
    assert p.track_candidate(release, None, track).artist == "Guest"
    assert p.lists_version(release, RecordKey("Guest", "Dusk", EntityKind.TRACK))


def test_album_credits_include_those_of_parts() -> None:
    people = p.release_credits(indexed_release())

    assert [(c.name, c.detail) for c in people] == [
        ("Mixer", "tracks A1a to A2"),
        ("Writer", "Suite"),
        ("Player", "track A1b"),
    ]


@pytest.mark.parametrize(
    ("artist", "title", "expected"),
    [
        ("Band", "Coda", ["Mixer"]),
        ("Guest", "Dusk", ["Mixer", "Writer", "Player"]),
    ],
)
def test_track_ranges_and_index_credits_reach_tracks_and_parts(
    artist: str,
    title: str,
    expected: list[str],
) -> None:
    release = indexed_release()
    track = p.find_track(release, RecordKey(artist, title, EntityKind.TRACK))

    assert track is not None
    assert [c.name for c in p.release_credits(release, track)] == expected


def test_barcodes_are_kept_as_printed_without_repeats() -> None:
    values = [
        "0 42283 15822 1",
        "0042283158221",
        "042283158221",
        "",
        "000",
        "none",
        "123 (sticker)",
    ]
    release = models.Release.model_validate(
        {
            "id": 1,
            "title": "R",
            "identifiers": [{"type": "Barcode", "value": value} for value in values],
        },
    )

    assert p.barcodes(release) == ["042283158221", "123"]
