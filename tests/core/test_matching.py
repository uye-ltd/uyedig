from collections.abc import Callable
from itertools import pairwise

import pytest

from uyedig import same_numbered_album_title
from uyedig.core import (
    AlbumQuery,
    EntityKind,
    Hints,
    IdKind,
    NameKey,
    RecordKey,
    ReleaseType,
    TrackQuery,
    Verdict,
    VersionInfo,
    VersionKind,
    artist_similarity,
    best_hint_rank,
    compare,
    compare_names,
    hint_rank,
    match_rank,
    query_hints,
    title_similarity,
)
from uyedig.core.matching import key_similarity, same_version


def track(artist: str, title: str, version: VersionInfo | None = None) -> RecordKey:
    return RecordKey(artist=artist, title=title, kind=EntityKind.TRACK, version=version)


@pytest.mark.parametrize(
    ("candidate", "verdict"),
    [
        (track("Everything But The Girl", "Missing"), Verdict.MATCH),
        (track("everything but the girl", "MISSING"), Verdict.MATCH),
        (track("Everything But the Girl", "Missing (Todd Terry Remix)"), Verdict.OTHER_VERSION),
        (track("Everything But the Girl", "Missing - Live"), Verdict.OTHER_VERSION),
        (track("Everything But the Girl", "Missing - 2013 Remaster"), Verdict.OTHER_VERSION),
        (track("Everything But the Girl", "Missing (Demo)"), Verdict.OTHER_VERSION),
        (track("Some Cover Band", "Missing"), Verdict.NO_MATCH),
        (track("Everything But the Girl", "Driving"), Verdict.NO_MATCH),
    ],
)
def test_original_query_against_candidates(candidate: RecordKey, verdict: Verdict) -> None:
    reference = track("Everything but the Girl", "Missing")

    assert compare(reference, candidate).verdict is verdict


@pytest.mark.parametrize(
    ("candidate", "verdict"),
    [
        (track("Everything but the Girl", "Missing - Todd Terry Remix"), Verdict.MATCH),
        (track("Everything but the Girl", "Missing (Todd Terry Club Mix)"), Verdict.MATCH),
        (track("Everything but the Girl", "Missing"), Verdict.OTHER_VERSION),
        (track("Everything but the Girl", "Missing (Kenny Dope Remix)"), Verdict.OTHER_VERSION),
    ],
)
def test_remix_query_against_candidates(candidate: RecordKey, verdict: Verdict) -> None:
    reference = track("Everything but the Girl", "Missing (Todd Terry Remix)")

    assert compare(reference, candidate).verdict is verdict


@pytest.mark.parametrize(
    ("reference", "candidate", "verdict"),
    [
        ("Track (Original Mix)", "Track", Verdict.MATCH),
        ("Track (Extended Mix)", "Track (Club Mix)", Verdict.MATCH),
        ("Track (Original Mix)", "Track (Extended Mix)", Verdict.OTHER_VERSION),
        ("Track (Radio Edit)", "Track (Extended Mix)", Verdict.OTHER_VERSION),
        ("Track (Dub)", "Track (Original Mix)", Verdict.OTHER_VERSION),
        ("Track (Kode9 Edit)", "Track (Theo Parrish Edit)", Verdict.OTHER_VERSION),
        ("Track (Kode9 Edit)", "Track (Kode9 Re-Edit)", Verdict.MATCH),
        ("Track (Todd Terry Remix)", "Track (Todd Terry Extended Remix)", Verdict.OTHER_VERSION),
        ("Track (Todd Terry Remix)", "Track (Todd Terry Dub)", Verdict.OTHER_VERSION),
        ("Track (Todd Terry Remix)", "Track (Todd Terry Remix - Intro)", Verdict.OTHER_VERSION),
        ("Track (Todd Terry Remix)", "Track (Todd Terry Club Mix)", Verdict.MATCH),
        ("Inner City Life (Burial Remix)", "Inner City Life (Break Remix)", Verdict.OTHER_VERSION),
    ],
)
def test_mix_names_tell_versions_apart(reference: str, candidate: str, verdict: Verdict) -> None:
    assert compare(track("Artist", reference), track("Artist", candidate)).verdict is verdict


@pytest.mark.parametrize(
    ("reference", "candidate", "verdict"),
    [
        ("There There", "There There. (The Boney King of Nowhere.)", Verdict.MATCH),
        ("There There. (The Boney King of Nowhere.)", "There There", Verdict.MATCH),
        ("Gimme! Gimme! Gimme!", "Gimme! Gimme! Gimme! (A Man After Midnight)", Verdict.MATCH),
        ("Song", "Song [Another Name for It]", Verdict.MATCH),
        ("Missing", "Missing (Tee Beat)", Verdict.NO_MATCH),
        ("Love Story", "Love Story (Taylor's Version)", Verdict.NO_MATCH),
        ("Song", "Song (Part 2)", Verdict.NO_MATCH),
        ("Song", "Song (Pt. II)", Verdict.NO_MATCH),
        ("Song", "Song (Reprise)", Verdict.NO_MATCH),
        ("Song", "Song (Interlude)", Verdict.NO_MATCH),
        ("Song", "Song (2011)", Verdict.NO_MATCH),
        ("Song", "Song (No. 3)", Verdict.NO_MATCH),
        ("There There (Live)", "There There. (The Boney King of Nowhere.)", Verdict.OTHER_VERSION),
    ],
)
def test_alternative_titles_in_brackets(reference: str, candidate: str, verdict: Verdict) -> None:
    assert compare(track("Radiohead", reference), track("Radiohead", candidate)).verdict is verdict


def test_explicit_candidate_version_overrides_title() -> None:
    reference = track("Radiohead", "Paranoid Android")
    live = track("Radiohead", "Paranoid Android", VersionInfo(kind=VersionKind.LIVE))

    assert compare(reference, live).verdict is Verdict.OTHER_VERSION


def test_live_recordings_from_different_concerts_differ() -> None:
    leeds = VersionInfo(kind=VersionKind.LIVE, detail="Live at Leeds")
    glastonbury = VersionInfo(kind=VersionKind.LIVE, detail="Live at Glastonbury 1997")
    unspecified = VersionInfo(kind=VersionKind.LIVE)

    assert not same_version(leeds, glastonbury)
    assert same_version(leeds, unspecified)
    assert same_version(
        VersionInfo(kind=VersionKind.REMASTER, detail="2009"),
        VersionInfo(kind=VersionKind.REMASTER, detail="2017"),
    )


def test_album_and_track_do_not_match() -> None:
    album = RecordKey(artist="Burial", title="Untrue", kind=EntityKind.ALBUM)
    title_track = RecordKey(artist="Burial", title="Untrue", kind=EntityKind.TRACK)

    assert compare(album, title_track).verdict is Verdict.NO_MATCH
    assert compare(album, RecordKey(artist="Burial", title="Untrue")).verdict is Verdict.MATCH


def test_title_alone_never_matches() -> None:
    match = compare(track("Kino", "Blood Type"), track("Viktor Tsoi Tribute", "Blood Type"))

    assert match.verdict is Verdict.NO_MATCH
    assert match.title_score == 1.0


def test_collaboration_credit_matches_one_artist() -> None:
    assert artist_similarity("Burial", "Burial & Four Tet") == 0.9
    assert artist_similarity("Burial & Four Tet", "Four Tet") == 0.9
    assert artist_similarity("The Beatles", "Beatles") == 1.0


@pytest.mark.parametrize(
    "credit",
    [
        "Skrillex, Fred again.., Flowdan",
        "Skrillex + Fred again.. + Flowdan",
        "Skrillex / Fred again.. / Flowdan",
        "SKRILLEX AND Fred again.. VS Flowdan",
        "Skrillex (feat. Someone), Fred again..",
    ],
)
def test_collaboration_separators_match_one_artist(credit: str) -> None:
    assert artist_similarity("Skrillex", credit) == 0.9


def test_slash_without_spaces_is_part_of_a_name() -> None:
    assert artist_similarity("AC/DC", "AC/DC") == 1.0
    assert artist_similarity("AC/DC", "DC") < 0.85
    assert artist_similarity("Earth, Wind & Fire", "Earth, Wind & Fire") == 1.0


def test_symbol_only_names_compare_by_their_symbols() -> None:
    assert artist_similarity("!!!", "!!!") == 1.0
    assert artist_similarity("÷", "\u00d7") < 0.85
    assert title_similarity("( )", "( )") == 1.0
    assert title_similarity("÷", "\u00d7") < 0.85
    assert artist_similarity("", "") == 0.0
    label = NameKey(name="!!!", kind=EntityKind.LABEL)
    assert compare_names(label, label).verdict is Verdict.MATCH


def test_similarity_tolerates_word_order_and_typos() -> None:
    assert key_similarity("four tet burial", "burial four tet") == 1.0
    assert key_similarity("radiohead", "radiohed") > 0.85
    assert key_similarity("", "radiohead") == 0.0


def test_non_latin_titles_compare_by_their_own_script() -> None:
    assert title_similarity("Группа крови", "ГРУППА КРОВИ") == 1.0
    assert title_similarity("Группа крови", "Gruppa krovi") < 0.5
    assert title_similarity("風をあつめて", "風をあつめて (Remastered)") == 1.0


MBID = {IdKind.MUSICBRAINZ_ARTIST: "f22942a1"}


@pytest.mark.parametrize(
    ("reference", "candidate", "verdict"),
    [
        (
            NameKey("Aphex Twin", EntityKind.ARTIST),
            NameKey("aphex twin", EntityKind.ARTIST),
            Verdict.MATCH,
        ),
        (
            NameKey("Aphex Twin", EntityKind.ARTIST),
            NameKey("Autechre", EntityKind.ARTIST),
            Verdict.NO_MATCH,
        ),
        (
            NameKey("Aphex Twin", EntityKind.ARTIST),
            NameKey("Aphex Twin & Squarepusher", EntityKind.ARTIST),
            Verdict.MATCH,
        ),
        (NameKey("Warp", EntityKind.LABEL), NameKey("Warp", EntityKind.ARTIST), Verdict.NO_MATCH),
        (NameKey("Warp", EntityKind.LABEL), NameKey("WARP", EntityKind.LABEL), Verdict.MATCH),
        (
            NameKey("Aphex Twin", EntityKind.ARTIST, MBID),
            NameKey("AFX", EntityKind.ARTIST, MBID),
            Verdict.MATCH,
        ),
        (
            NameKey("Aphex Twin", EntityKind.ARTIST, MBID),
            NameKey("Aphex Twin", EntityKind.ARTIST, {IdKind.MUSICBRAINZ_ARTIST: "other"}),
            Verdict.NO_MATCH,
        ),
        (
            NameKey("Aphex Twin", EntityKind.ARTIST, MBID),
            NameKey("Aphex Twin", EntityKind.ARTIST, {IdKind.DISCOGS_ARTIST: "45"}),
            Verdict.MATCH,
        ),
    ],
)
def test_names_match_by_shared_ids_else_by_name(
    reference: NameKey,
    candidate: NameKey,
    verdict: Verdict,
) -> None:
    assert compare_names(reference, candidate).verdict is verdict


def test_name_comparison_is_traced(traced: Callable[[str], list[dict[str, object]]]) -> None:
    compare_names(
        NameKey("Aphex Twin", EntityKind.ARTIST, MBID),
        NameKey("Aphex Twin", EntityKind.ARTIST, {IdKind.MUSICBRAINZ_ARTIST: "other"}),
    )

    [event] = traced("match.compare")
    assert event["failed"] == ["ids"]
    assert event["name_score"] == 1.0
    assert event["reference"] == {"name": "Aphex Twin", "kind": "artist", "ids": MBID}


@pytest.mark.parametrize(
    ("wanted", "agrees", "differs"),
    [
        (Hints(barcodes=("0 12345 67890 5",)), Hints(barcodes=("12345678905",)),
         Hints(barcodes=("999",))),
        (Hints(catalog_numbers=("warp-25",)), Hints(catalog_numbers=("X", "WARP 25")),
         Hints(catalog_numbers=("WARP 26",))),
        (Hints(labels=("Warp",)), Hints(labels=("Sire", "Warp Records")),
         Hints(labels=("Sire",))),
        (Hints(labels=("NOT ON LABEL",)), Hints(labels=("Self\N{NON-BREAKING HYPHEN}Released",)),
         Hints(labels=("Self-Released Records",))),
        (Hints(labels=("self-published",)), Hints(labels=("not-on-label",)),
         Hints(labels=("Warp",))),
        (Hints(year=1994), Hints(year=1994), Hints(year=1995)),
        (Hints(release_types=(ReleaseType.EP,)),
         Hints(release_types=(ReleaseType.EP, ReleaseType.SINGLE)),
         Hints(release_types=(ReleaseType.ALBUM,))),
        (Hints(countries=("UK",)), Hints(countries=("GB",)), Hints(countries=("US",))),
        (Hints(formats=("Vinyl",)), Hints(formats=('12" Vinyl',)), Hints(formats=("CD",))),
    ],
)  # fmt: skip
def test_hint_rank_of_each_hint(wanted: Hints, agrees: Hints, differs: Hints) -> None:
    unknown = Hints()

    assert hint_rank(wanted, agrees) == best_hint_rank(wanted)
    assert sum(hint_rank(wanted, agrees)) == 1
    assert hint_rank(wanted, agrees) > hint_rank(wanted, unknown) > hint_rank(wanted, differs)
    assert hint_rank(unknown, agrees) == hint_rank(unknown, differs)


def test_hint_rank_puts_the_most_specific_hint_first() -> None:
    wanted = Hints(
        barcodes=("1234567",),
        catalog_numbers=("C1",),
        labels=("L",),
        year=1994,
        release_types=(ReleaseType.ALBUM,),
        countries=("UK",),
        formats=("CD",),
    )
    ordered = [
        Hints(barcodes=("1234567",), catalog_numbers=("X",), labels=("X",), year=1),
        Hints(catalog_numbers=("C1",), labels=("X",), year=1),
        Hints(labels=("L",), year=1),
        Hints(year=1994, release_types=(ReleaseType.EP,)),
        Hints(release_types=(ReleaseType.ALBUM,), countries=("US",)),
        Hints(countries=("GB",), formats=("Vinyl",)),
        Hints(formats=("CD",)),
        Hints(),
    ]

    ranks = [hint_rank(wanted, hints) for hints in ordered]
    assert all(better > worse for better, worse in pairwise(ranks))


def test_hints_never_change_a_verdict() -> None:
    reference = RecordKey("Band", "Record", hints=Hints(year=1994, labels=("Warp",)))
    candidate = RecordKey("Band", "Record", hints=Hints(year=2020, labels=("Sire",)))

    assert compare(reference, candidate).verdict is Verdict.MATCH


def test_query_hints() -> None:
    query = AlbumQuery(artist="B", title="R", year=1994, label="Warp", barcode="123", format="CD")

    hints = query_hints(query)

    assert hints == Hints(barcodes=("123",), labels=("Warp",), year=1994, formats=("CD",))
    assert RecordKey("B", "R", hints=hints).describe()["hints"] == {
        "barcodes": ["123"],
        "labels": ["Warp"],
        "year": 1994,
        "formats": ["CD"],
    }
    assert "hints" not in RecordKey("B", "R").describe()
    assert not query_hints(TrackQuery(artist="B", title="R"))


@pytest.mark.parametrize(
    ("wanted", "found", "rank"),
    [
        (Hints(albums=("Untrue",)), Hints(albums=("Hits", "Untrue (Remastered)")), 1),
        (Hints(albums=("Untrue",)), Hints(albums=("Hits",)), -1),
        (Hints(albums=("Untrue",)), Hints(), 0),
        (Hints(albums=("!!!",)), Hints(albums=("!!!",)), 1),
        (Hints(albums=("÷",)), Hints(albums=("\u00d7",)), -1),
        (Hints(duration=200), Hints(duration=203), 1),
        (Hints(duration=200), Hints(duration=196.5), 0),
        (Hints(duration=200), Hints(duration=210), 0),
        (Hints(duration=200), Hints(duration=210.5), -1),
        (Hints(duration=200), Hints(), 0),
    ],
)
def test_hint_rank_of_album_and_duration(wanted: Hints, found: Hints, rank: int) -> None:
    assert sum(hint_rank(wanted, found)) == rank


def test_hint_rank_of_a_track_goes_from_album_to_duration() -> None:
    wanted = Hints(albums=("Record",), labels=("L",), year=1994, duration=200)
    ordered = [
        Hints(albums=("Record",), labels=("X",), year=1, duration=1),
        Hints(labels=("L",), year=1, duration=1),
        Hints(year=1994, duration=1),
        Hints(duration=200),
        Hints(),
        Hints(duration=1),
    ]

    ranks = [hint_rank(wanted, hints) for hints in ordered]
    assert all(better > worse for better, worse in pairwise(ranks))


def test_track_query_hints() -> None:
    query = TrackQuery(artist="B", title="S", album="Record", label="Warp", year=1994, duration=200)

    assert query_hints(query) == Hints(
        albums=("Record",), labels=("Warp",), year=1994, duration=200
    )


def test_various_artists_variants_match_each_other_and_not_other_names() -> None:
    for variant in ("VA", "V.A.", "V/A", "Various", "Various Artist"):
        assert artist_similarity(variant, "Various Artists") == 1.0
    assert artist_similarity("Various Production", "Various Artists") < 0.85
    # A collaborator named Various is not the compilation credit.
    assert artist_similarity("Various Artists", "Burial & Various") < 0.85
    assert artist_similarity("Various", "Burial & Various") < 0.85


@pytest.mark.parametrize(
    ("wanted", "offered", "verdict"),
    [
        ("Metro Area 5", "Metro Area 7", Verdict.NO_MATCH),
        ("Metro Area 6", "Metro Area", Verdict.NO_MATCH),
        ("Metro Area", "Metro Area 6", Verdict.NO_MATCH),
        ("Metro Area 5", "Metro Area 5", Verdict.MATCH),
        ("Reincarnations II", "Reincarnations", Verdict.NO_MATCH),
        ("Loopworks", "Loopworks 2", Verdict.NO_MATCH),
        ("Title Vol. 2", "Title Vol. 3", Verdict.NO_MATCH),
        ("Title 2012", "Title 2013", Verdict.MATCH),
    ],
)
def test_numbered_albums_remain_distinct(wanted: str, offered: str, verdict: Verdict) -> None:
    reference = RecordKey("Artist", wanted, EntityKind.ALBUM)
    candidate = RecordKey("Artist", offered, EntityKind.ALBUM)

    assert compare(reference, candidate).verdict is verdict


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("Disco Mantras Vol.1", "Disco Mantras, Vol. I", True),
        ("New Beta Vol. 1", "New Beta Vol. I", True),
        ("Movement Building Vol. III", "Movement Building Vol. 3", True),
        ("Movement Building Vol. I", "Movement Building Vol. III", False),
        ("Movement Building Vol. I", "Movement Building", False),
        ("Disco Mantras Vol. 1", "New Beta Vol. 1", False),
        ("Disco Mantras", "Disco Mantras", False),
        ("Compilation 2012", "Compilation 2012", False),
        ("Disco Mantras Vol. 1 (Todd Terry Remix)", "Disco Mantras Vol. I (Four Tet Remix)", False),
    ],
)
def test_same_numbered_album_title(left: str, right: str, expected: bool) -> None:
    assert same_numbered_album_title(left, right) is expected
    assert same_numbered_album_title(right, left) is expected


@pytest.mark.parametrize(
    ("wanted", "offered", "kind", "verdict"),
    [
        ("Pes", "Pes EP", EntityKind.ALBUM, Verdict.MATCH),
        ("Cypher Mixtape", "Cypher", EntityKind.ALBUM, Verdict.MATCH),
        ("Swansong", "Swansong - EP", EntityKind.ALBUM, Verdict.MATCH),
        ("Safe", "Safe E.P.", EntityKind.ALBUM, Verdict.MATCH),
        ("Series Vol. 1", "Series Vol. 1 EP", EntityKind.ALBUM, Verdict.MATCH),
        ("Series Vol. 1", "Series Vol. 2 EP", EntityKind.ALBUM, Verdict.NO_MATCH),
        ("Pes", "Dom EP", EntityKind.ALBUM, Verdict.NO_MATCH),
        ("The EP", "The", EntityKind.ALBUM, Verdict.NO_MATCH),
        ("Pes", "Pes EP", EntityKind.TRACK, Verdict.NO_MATCH),
    ],
)
def test_album_format_word_is_optional(
    wanted: str, offered: str, kind: EntityKind, verdict: Verdict
) -> None:
    left, right = RecordKey("Band", wanted, kind), RecordKey("Band", offered, kind)

    assert compare(left, right).verdict is verdict
    assert compare(right, left).verdict is verdict


def test_match_rank_prefers_the_same_format_word_after_the_hints() -> None:
    wanted = RecordKey("Band", "Pes EP", EntityKind.ALBUM, hints=Hints(year=2015))
    same = RecordKey("Band", "Pes E.P.", EntityKind.ALBUM)
    bare = RecordKey("Band", "Pes", EntityKind.ALBUM)
    dated = RecordKey("Band", "Pes", EntityKind.ALBUM, hints=Hints(year=2015))

    assert match_rank(wanted, dated) > match_rank(wanted, same) > match_rank(wanted, bare)


@pytest.mark.parametrize(
    ("title", "kind", "expected"),
    [
        ("Cypher Mixtape", EntityKind.ALBUM, "Cypher"),
        ("Swansong - E.P.", EntityKind.ALBUM, "Swansong"),
        ("The EP", EntityKind.ALBUM, "The EP"),
        ("EP", EntityKind.ALBUM, "EP"),
        ("Deep", EntityKind.ALBUM, "Deep"),
        ("Pes EP", EntityKind.TRACK, "Pes EP"),
    ],
)
def test_search_title(title: str, kind: EntityKind, expected: str) -> None:
    assert RecordKey("Band", title, kind).search_title == expected
