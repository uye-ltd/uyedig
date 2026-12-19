import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from difflib import SequenceMatcher
from enum import StrEnum

from uyedig.core.events import TraceEvent, trace
from uyedig.core.models import VersionInfo, VersionKind
from uyedig.core.normalize import (
    normalize_artist,
    normalize_barcode,
    normalize_country,
    normalize_label,
    normalize_name,
    normalize_text,
    split_artists,
)
from uyedig.core.query import (
    AlbumQuery,
    EntityKind,
    IdKind,
    Query,
    ReleaseType,
    TrackQuery,
    normalize_code,
)
from uyedig.core.versions import parse_title

ARTIST_THRESHOLD = 0.85
TITLE_THRESHOLD = 0.85
NAME_THRESHOLD = 0.85

# Seconds by which two lengths of one recording may differ, and from which they surely do.
_SAME_DURATION = 3
_OTHER_DURATION = 10

# Score for an artist found as one name of a collaboration rather than the whole credit.
COLLABORATION_SCORE = 0.9

# Versions whose marker names a person or event: different details mean different recordings.
_DETAILED_KINDS = frozenset({VersionKind.REMIX, VersionKind.LIVE})
_DETAIL_THRESHOLD = 0.6

# Words that make one remixer's version another cut of it, such as 'Extended Remix'.
_CUTS = frozenset({"extended", "radio", "dub", "instrumental", "intro"})

# A trailing bracket left after version markers, such as an alternative title.
_TRAILING_BRACKET = re.compile(r"^(?P<title>.*\S)\s*[\(\[](?P<inner>[^()\[\]]+)[\)\]]\s*$")

# Shorter bracket text is more often an unmarked mix name, such as 'Tee Beat', than a title.
_ALTERNATIVE_TITLE_WORDS = 3

# Bracket words that tell recordings apart, so the bracket stays part of the title.
_DISTINCT_BRACKET = re.compile(
    r"\b(?:part|pt|no|vol|volume|chapter|movement|act|op|reprise|interlude|intro|outro|"
    r"prelude|version|mix|take|session|recording|demo|\d+|[ivx]+)\b",
)

# Words that only name the format of an album, as 'Pes EP' and 'Pes' may be one release.
_FORMAT_SUFFIX = re.compile(r"^(?P<base>.+?)\s+(?:ep|e p|single|mixtape)$")
_ARTICLES = frozenset({"a", "an", "the"})

# The same suffix in a title as written, with the dash that may set it off.
_WRITTEN_FORMAT = re.compile(
    r"^(?P<base>.*\w.*?)(?:\s+[-\u2013\u2014])?\s+(?:e\.?p\.?|single|mixtape)$",
    re.IGNORECASE,
)

# Only compare numbering when the rest of the album title agrees. Year suffixes are dates.
_SERIAL = re.compile(
    r"^(?P<base>.+?)\s+(?P<marker>(?:(?:part|pt|vol|volume|no)\s+)?)"
    r"(?P<number>[0-9]+|i|ii|iii|iv|v|vi|vii|viii|ix|x)$"
)
_ROMAN_SERIALS = dict(
    zip(("i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x"), range(1, 11), strict=True)
)
_RELEASE_YEARS = range(1900, 2100)
_REMIX_TERMS = (
    frozenset(
        {
            "remix",
            "rmx",
            "re",
            "mix",
            "rework",
            "edit",
            "club",
            "vip",
            "bootleg",
            "flip",
            "refix",
        }
    )
    | _CUTS
)

logger = logging.getLogger(__name__)


class Verdict(StrEnum):
    """Outcome of comparing a candidate with the reference record."""

    MATCH = "match"
    OTHER_VERSION = "other_version"
    NO_MATCH = "no_match"


@dataclass(frozen=True, slots=True)
class Hints:
    """Details that rank records which match by artist and title.

    A reference states what the query asks for, a candidate what its source lists; a
    candidate may list several values. An empty field is unknown.
    """

    barcodes: tuple[str, ...] = ()
    catalog_numbers: tuple[str, ...] = ()
    labels: tuple[str, ...] = ()
    year: int | None = None
    albums: tuple[str, ...] = ()
    duration: float | None = None
    release_types: tuple[ReleaseType, ...] = ()
    countries: tuple[str, ...] = ()
    formats: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        """Whether any detail is known."""
        return self != Hints()

    def describe(self) -> dict[str, object]:
        """Return the known details as JSON values for trace events."""
        values = {item.name: getattr(self, item.name) for item in fields(self)}
        return {
            name: list(value) if isinstance(value, tuple) else value
            for name, value in values.items()
            if value
        }


type HintRank = tuple[int, ...]


@dataclass(frozen=True, slots=True)
class RecordKey:
    """Fields that identify a record for matching."""

    artist: str
    title: str
    kind: EntityKind | None = None
    version: VersionInfo | None = None
    hints: Hints = Hints()

    @property
    def resolved_version(self) -> VersionInfo:
        """Explicit version, or the one derived from the title."""
        return self.version if self.version is not None else parse_title(self.title).version

    def describe(self) -> dict[str, object]:
        """Return the key as JSON values for trace events."""
        version = self.resolved_version
        label = str(version.kind) if version.detail is None else f"{version.kind}: {version.detail}"
        key = {"artist": self.artist, "title": self.title, "kind": self.kind, "version": label}
        return key | ({"hints": self.hints.describe()} if self.hints else {})

    @property
    def search_title(self) -> str:
        """Title to search for; an album's without a format word its source may leave out."""
        match = _WRITTEN_FORMAT.match(self.title) if self.kind is EntityKind.ALBUM else None
        if match is None or normalize_text(match["base"]) in _ARTICLES:
            return self.title
        return match["base"]


@dataclass(frozen=True, slots=True)
class NameKey:
    """Fields that identify an artist or label for matching."""

    name: str
    kind: EntityKind
    ids: Mapping[IdKind, str] = field(default_factory=dict)

    def describe(self) -> dict[str, object]:
        """Return the key as JSON values for trace events."""
        return {"name": self.name, "kind": self.kind, "ids": dict(self.ids)}


@dataclass(frozen=True, slots=True)
class Match:
    """Scores and verdict of one comparison."""

    verdict: Verdict
    artist_score: float
    title_score: float


@dataclass(frozen=True, slots=True)
class NameMatch:
    """Score and verdict of comparing two artists or labels."""

    verdict: Verdict
    name_score: float


def key_similarity(left: str, right: str) -> float:
    """Compare two normalized keys by characters and by sorted words, from 0 to 1."""
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    by_characters = SequenceMatcher(None, left, right).ratio()
    by_words = SequenceMatcher(
        None,
        " ".join(sorted(left.split())),
        " ".join(sorted(right.split())),
    )
    return max(by_characters, by_words.ratio())


def artist_similarity(left: str, right: str) -> float:
    """Compare artist credits, accepting one name of a collaboration."""
    left_key, right_key = normalize_artist(left), normalize_artist(right)
    score = key_similarity(left_key, right_key)
    if score < 1.0 and (left_key in split_artists(right) or right_key in split_artists(left)):
        score = max(score, COLLABORATION_SCORE)
    return score


def _title_keys(title: str) -> set[str]:
    """Return the title key, and the key without a trailing alternative title in brackets."""
    base = parse_title(title).base
    keys = {normalize_name(base)}
    if (bracket := _TRAILING_BRACKET.match(base)) is not None:
        inner = normalize_text(bracket["inner"])
        if len(inner.split()) >= _ALTERNATIVE_TITLE_WORDS and not _DISTINCT_BRACKET.search(inner):
            keys.add(normalize_text(bracket["title"]))
    return keys


def _without_format(key: str) -> str:
    """Drop a trailing format word from a normalized album title, unless little else is left."""
    match = _FORMAT_SUFFIX.match(key)
    return key if match is None or match["base"] in _ARTICLES else match["base"]


def title_similarity(left: str, right: str, *, album: bool = False) -> float:
    """Compare titles without version markers, featured artists, and alternative titles.

    Album titles also compare without a trailing 'EP', 'Single', or 'Mixtape'.
    """
    left_keys, right_keys = _title_keys(left), _title_keys(right)
    score = max(key_similarity(one, other) for one in left_keys for other in right_keys)
    if not album:
        return score
    bare = (
        key_similarity(_without_format(one), _without_format(other))
        for one in left_keys
        for other in right_keys
    )
    return max(score, *bare)


def _same_format_wording(left: str, right: str) -> bool:
    """Whether both album titles, or neither, end with a format word such as 'EP'."""

    def named(title: str) -> bool:
        key = normalize_name(parse_title(title).base)
        return _without_format(key) != key

    return named(left) == named(right)


def _album_serial(title: str) -> tuple[str, int] | None:
    key = _without_format(normalize_name(parse_title(title).base))
    match = _SERIAL.fullmatch(key)
    if match is None:
        return None
    token = match["number"]
    number = _ROMAN_SERIALS[token] if token in _ROMAN_SERIALS else int(token)
    if not match["marker"] and number in _RELEASE_YEARS:
        return None
    return match["base"], number


def same_numbered_album_title(left: str, right: str) -> bool:
    """Check that two numbered album titles share a series, number, and version."""
    serial = _album_serial(left)
    return (
        serial is not None
        and serial == _album_serial(right)
        and same_version(parse_title(left).version, parse_title(right).version)
    )


def _serial_conflict(reference: str, candidate: str) -> bool:
    left, right = _album_serial(reference), _album_serial(candidate)
    if left is not None and right is not None:
        return left[0] == right[0] and left[1] != right[1]
    if left is not None:
        return left[0] == _without_format(normalize_name(parse_title(candidate).base))
    return right is not None and right[0] == _without_format(
        normalize_name(parse_title(reference).base)
    )


def same_version(left: VersionInfo, right: VersionInfo) -> bool:
    """Whether two versions denote the same recording or release variant."""
    if left.kind != right.kind:
        return False
    if left.kind not in _DETAILED_KINDS or left.detail is None or right.detail is None:
        return True
    left_detail, right_detail = normalize_text(left.detail), normalize_text(right.detail)
    if _CUTS.intersection(left_detail.split()) != _CUTS.intersection(right_detail.split()):
        return False
    if left.kind is VersionKind.REMIX:
        left_credit = set(left_detail.split()) - _REMIX_TERMS
        right_credit = set(right_detail.split()) - _REMIX_TERMS
        if left_credit and right_credit:
            return left_credit == right_credit
    return key_similarity(left_detail, right_detail) >= _DETAIL_THRESHOLD


def compare(reference: RecordKey, candidate: RecordKey) -> Match:
    """Decide whether a candidate is the reference record, another version of it, or unrelated."""
    artist_score = artist_similarity(reference.artist, candidate.artist)
    album = EntityKind.ALBUM in (reference.kind, candidate.kind)
    title_score = title_similarity(reference.title, candidate.title, album=album)
    failed: list[str] = []
    if None not in (reference.kind, candidate.kind) and reference.kind != candidate.kind:
        failed.append("kind")
    if artist_score < ARTIST_THRESHOLD:
        failed.append("artist")
    if title_score < TITLE_THRESHOLD:
        failed.append("title")
    if album and _serial_conflict(reference.title, candidate.title):
        failed.append("release_number")
    if failed:
        verdict = Verdict.NO_MATCH
    elif same_version(reference.resolved_version, candidate.resolved_version):
        verdict = Verdict.MATCH
    else:
        verdict = Verdict.OTHER_VERSION

    trace(
        logger,
        TraceEvent.MATCH_COMPARE,
        reference=reference.describe(),
        candidate=candidate.describe(),
        artist_score=round(artist_score, 3),
        title_score=round(title_score, 3),
        verdict=verdict,
        failed=failed,
    )
    return Match(verdict=verdict, artist_score=artist_score, title_score=title_score)


def query_hints(query: Query) -> Hints:
    """Return the details a record query states besides its artist and title."""
    if isinstance(query, TrackQuery):
        return Hints(
            albums=_present(query.album),
            labels=_present(query.label),
            year=query.year,
            duration=query.duration,
        )
    if not isinstance(query, AlbumQuery):
        return Hints()
    return Hints(
        barcodes=_present(query.barcode),
        catalog_numbers=_present(query.catalog_number),
        labels=_present(query.label),
        year=query.year,
        release_types=_present(query.release_type),
        countries=_present(query.country),
        formats=_present(query.format),
    )


def _present[T](value: T | None) -> tuple[T, ...]:
    return () if value is None else (value,)


def _exact_values(hints: Hints) -> tuple[frozenset[object], ...]:
    """Values of the hints that agree by being equal, in rank order; none when one is unknown."""
    return (
        frozenset(key for code in hints.barcodes if (key := normalize_barcode(code))),
        frozenset(key for code in hints.catalog_numbers if (key := normalize_code(code))),
        frozenset(key for label in hints.labels if (key := normalize_label(label))),
        frozenset(_present(hints.year)),
        frozenset(hints.release_types),
        frozenset(key for country in hints.countries if (key := normalize_country(country))),
    )


def _format_words(hints: Hints) -> frozenset[str]:
    return frozenset(word for name in hints.formats for word in normalize_text(name).split())


def _agreement(wanted: frozenset[object], found: frozenset[object], *, agrees: bool) -> int:
    if not wanted or not found:
        return 0
    return 1 if agrees else -1


def _album_agreement(wanted: tuple[str, ...], found: tuple[str, ...]) -> int:
    scores = [
        title_similarity(left, right)
        for left in wanted
        for right in found
        if any(_title_keys(left)) and any(_title_keys(right))
    ]
    if not scores:
        return 0
    return 1 if max(scores) >= TITLE_THRESHOLD else -1


def _duration_agreement(wanted: float | None, found: float | None) -> int:
    if wanted is None or found is None:
        return 0
    difference = abs(wanted - found)
    if difference <= _SAME_DURATION:
        return 1
    return -1 if difference > _OTHER_DURATION else 0


def hint_rank(reference: Hints, candidate: Hints) -> HintRank:
    """Rank a matching candidate by the hints of the reference; a greater rank fits better.

    An album's hints rank from barcode, catalog number, label, year, type, and country to
    format; a track's from album, label, and year to duration. Each gives 1 when the candidate
    agrees, 0 when either side does not know it, and -1 when they differ. The rank never
    decides whether records match.
    """
    ranks = [
        _agreement(wanted, found, agrees=bool(wanted & found))
        for wanted, found in zip(
            _exact_values(reference),
            _exact_values(candidate),
            strict=True,
        )
    ]

    # A format names a medium by some of its words: 'Vinyl' is one kind of '12" Vinyl'.
    wanted, found = _format_words(reference), _format_words(candidate)
    ranks.append(_agreement(wanted, found, agrees=wanted <= found))

    album = _album_agreement(reference.albums, candidate.albums)
    return (album, *ranks, _duration_agreement(reference.duration, candidate.duration))


def best_hint_rank(reference: Hints) -> HintRank:
    """Return the rank of a candidate that agrees with every hint of the reference."""
    return hint_rank(reference, reference)


def match_rank(reference: RecordKey, candidate: RecordKey) -> HintRank:
    """Rank a matching record by the hints, then prefer a title with the same format word.

    'Pes' and 'Pes EP' match, but an artist may have released both.
    """
    same = reference.kind is not EntityKind.ALBUM or _same_format_wording(
        reference.title, candidate.title
    )
    return (*hint_rank(reference.hints, candidate.hints), int(same))


def name_similarity(left: str, right: str, kind: EntityKind) -> float:
    """Compare names of artists, accepting one name of a collaboration, or of labels."""
    if kind is EntityKind.ARTIST:
        return artist_similarity(left, right)
    return key_similarity(normalize_name(left), normalize_name(right))


def _ids_agree(reference: NameKey, candidate: NameKey) -> bool | None:
    """Whether identifiers of a shared namespace agree; None when no namespace is shared."""
    shared = reference.ids.keys() & candidate.ids.keys()
    if not shared:
        return None
    return any(reference.ids[kind] == candidate.ids[kind] for kind in shared)


def compare_names(reference: NameKey, candidate: NameKey) -> NameMatch:
    """Decide whether a candidate is the reference artist or label.

    An identifier both carry decides; otherwise the names must be similar. Namesakes are
    told apart only by identifiers.
    """
    name_score = name_similarity(reference.name, candidate.name, reference.kind)
    failed: list[str] = []
    if reference.kind != candidate.kind:
        failed.append("kind")
    ids = _ids_agree(reference, candidate)
    if ids is False:
        failed.append("ids")
    elif ids is None and name_score < NAME_THRESHOLD:
        failed.append("name")
    verdict = Verdict.NO_MATCH if failed else Verdict.MATCH

    trace(
        logger,
        TraceEvent.MATCH_COMPARE,
        reference=reference.describe(),
        candidate=candidate.describe(),
        name_score=round(name_score, 3),
        verdict=verdict,
        failed=failed,
    )
    return NameMatch(verdict=verdict, name_score=name_score)
