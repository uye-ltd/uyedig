import logging
import re
from collections.abc import Iterable, Iterator, Sequence
from itertools import islice
from urllib.parse import urlsplit

from uyedig.core import (
    AdapterError,
    ArtistCandidate,
    Artwork,
    ArtworkKind,
    CandidateLabel,
    CatalogExpansion,
    Credit,
    Entity,
    EntityKind,
    EntityType,
    ErrorKind,
    HintRank,
    Hints,
    IdKind,
    LabelCandidate,
    Link,
    LinkTarget,
    NameKey,
    NotFoundError,
    Provenance,
    RecordCandidate,
    RecordIdentity,
    RecordKey,
    Relation,
    RelationKind,
    ReleaseTrack,
    ReleaseType,
    Scope,
    Tag,
    TagKind,
    Text,
    TextKind,
    Verdict,
    compare,
    compare_names,
    country_name,
    is_self_released,
    is_various,
    match_rank,
    normalize_barcode,
    normalize_code,
    normalize_text,
    strip_label_suffix,
    year_of,
)
from uyedig.sources.adapters.discogs import models
from uyedig.sources.services import link_target, service_of

logger = logging.getLogger(__name__)

SOURCE = "discogs"
SITE = "https://www.discogs.com"
VERSIONS_LIMIT = 15
LABEL_RELEASES_LIMIT = 12
ARTIST_RELEASES_LIMIT = 12
COMPILATIONS_LIMIT = 12

# Placeholder artists Discogs uses for unknown credits.
_PLACEHOLDERS = frozenset({"unknown", "unknown artist", "no artist"})

# Placeholders and the artists of compilations: credits that name nobody.
_NOBODY = _PLACEHOLDERS | {"various", "various artists"}

# Placeholder label of self-released records, and its catalog number.
_NO_LABEL = "not on label"
_NO_CATNO = frozenset({"", "none"})

# Discogs adds " (2)" to names shared by several artists or labels.
_DISAMBIGUATION = re.compile(r"\s+\(\d+\)$")
_ROLE = re.compile(r"^(?P<role>[^\[]+?)\s*(?:\[(?P<detail>[^\]]*)\])?$")
_ROLE_SPLIT = re.compile(r",\s*(?![^\[]*\])")
_RANGE = re.compile(r"^(?P<start>\S+)\s+to\s+(?P<end>\S+)$", re.IGNORECASE)


def page(entity: str, discogs_id: int) -> str:
    """Return the Discogs page of a master, release, artist, or label."""
    return f"{SITE}/{entity}/{discogs_id}"


def clean_name(name: str) -> str:
    """Remove the numeric suffix Discogs adds to tell namesakes apart."""
    return _DISAMBIGUATION.sub("", name.strip())


def credit_name(artists: Sequence[models.ArtistCredit]) -> str:
    """Join an artist credit as printed, using the names credited on the release."""
    parts: list[str] = []
    for index, artist in enumerate(artists):
        parts.append(clean_name(artist.anv or artist.name))
        if index < len(artists) - 1:
            join = artist.join.strip() or ","
            parts.append(f" {join} " if join != "," else ", ")
    return "".join(parts)


def _track_entries(
    tracks: Sequence[models.Track],
    artists: Sequence[models.ArtistCredit],
) -> Iterator[tuple[models.Track, Sequence[models.ArtistCredit]]]:
    for track in tracks:
        credited = track.artists or artists
        if track.sub_tracks:
            yield from _track_entries(track.sub_tracks, credited)
        elif track.type_ == "track":
            yield track, credited


def _all_entries(tracks: Sequence[models.Track]) -> Iterator[models.Track]:
    for track in tracks:
        yield track
        yield from _all_entries(track.sub_tracks)


def release_tracklist(release: models.Release, limit: int) -> CatalogExpansion[ReleaseTrack]:
    """Read playable track entries, including the parts of index tracks."""
    url = page("release", release.id)
    entity = Entity(
        type=EntityType.RELEASE,
        name=release.title,
        url=url,
        ids={IdKind.DISCOGS_RELEASE: str(release.id)},
    )
    items = []
    entries = _track_entries(release.tracklist, release.artists)
    for track, artists in islice(entries, limit + 1):
        credit = credit_name(artists) or None
        items.append(
            ReleaseTrack(
                title=track.title,
                artist_credit=credit,
                position=track.position or None,
                recording=Entity(type=EntityType.RECORDING, name=track.title, artist=credit),
                sources=[Provenance(source=SOURCE, url=url)],
            )
        )
    errors = (
        []
        if items
        else [
            AdapterError(
                source=SOURCE, kind=ErrorKind.NOT_FOUND, reason="no release tracklist", url=url
            )
        ]
    )
    return CatalogExpansion[ReleaseTrack](
        entity=entity,
        items=items[:limit],
        truncated=len(items) > limit,
        errors=errors,
    )


def images(
    found: Iterable[models.Image],
    primary: ArtworkKind,
    scope: Scope,
    url: str,
) -> list[Artwork]:
    """Images with URLs; the primary one shows `primary`, such as a release's front cover."""
    sources = [Provenance(source=SOURCE, url=url)]
    return [
        Artwork(
            kind=primary if image.type == "primary" else ArtworkKind.OTHER,
            url=image.uri,
            width=image.width or None,
            height=image.height or None,
            thumbnail_url=image.uri150 or None,
            scope=scope,
            sources=sources,
        )
        for image in found
        if image.uri
    ]


def release_artwork(release: models.Release, master: models.Master | None) -> list[Artwork]:
    """Keep the pressing's images and use a linked master's front when needed."""
    artwork = images(release.images, ArtworkKind.FRONT, Scope.RELEASE, page("release", release.id))
    if master is None or any(item.kind is ArtworkKind.FRONT for item in artwork):
        return artwork
    return artwork + images(
        (image for image in master.images if image.type == "primary"),
        ArtworkKind.FRONT,
        Scope.RELEASE_GROUP,
        page("master", master.id),
    )


def tags(genres: Iterable[str], styles: Iterable[str], scope: Scope, url: str | None) -> list[Tag]:
    """Return Discogs genres and styles."""
    sources = [Provenance(source=SOURCE, url=url)]
    return [
        *(Tag(name=g, kind=TagKind.GENRE, scope=scope, sources=sources) for g in genres),
        *(Tag(name=s, kind=TagKind.STYLE, scope=scope, sources=sources) for s in styles),
    ]


def roles(role: str) -> list[tuple[str, str | None]]:
    """Split 'Producer, Arranged By [Strings]' into (role, detail) pairs."""
    result = []
    for part in _ROLE_SPLIT.split(role):
        match = _ROLE.match(part.strip())
        if match is None or not match["role"]:
            continue
        name = re.sub(r"[\s-]+by$", "", match["role"].strip(), flags=re.IGNORECASE)
        result.append((name.lower(), match["detail"] or None))
    return result


def _positions(tracklist: Sequence[models.Track]) -> list[str]:
    return [track.position for track, _ in _track_entries(tracklist, []) if track.position]


def covers(tracks: str, position: str, positions: Sequence[str]) -> bool:
    """Whether a credit's track list, such as 'A1, B2' or 'A1 to A3', includes a position."""
    for part in (p.strip() for p in tracks.split(",")):
        if part == position:
            return True
        span = _RANGE.match(part)
        if span is not None and span["start"] in positions and span["end"] in positions:
            start, end = positions.index(span["start"]), positions.index(span["end"])
            if position in positions[start : end + 1]:
                return True
    return False


def _credits_of(
    artists: Iterable[models.ArtistCredit],
    scope: Scope,
    sources: list[Provenance],
    note: str | None,
) -> list[Credit]:
    result = []
    for artist in artists:
        for role, detail in roles(artist.role):
            details = ", ".join(d for d in (detail, note) if d) or None
            result.append(
                Credit(
                    role=role,
                    name=clean_name(artist.anv or artist.name),
                    detail=details,
                    scope=scope,
                    sources=sources,
                ),
            )
    return result


def release_credits(release: models.Release, track: models.Track | None = None) -> list[Credit]:
    """Credits of the release; for a track, only release-wide ones and those of that track."""
    sources = [Provenance(source=SOURCE, url=page("release", release.id))]

    if track is None:
        result = []
        for artist in release.extraartists:
            note = f"tracks {artist.tracks}" if artist.tracks else None
            result += _credits_of([artist], Scope.RELEASE, sources, note)
        for entry in _all_entries(release.tracklist):
            note = f"track {entry.position}" if entry.position else entry.title
            result += _credits_of(entry.extraartists, Scope.RECORDING, sources, note)
        return result

    positions = _positions(release.tracklist)
    of_index = [
        artist
        for entry in release.tracklist
        for part, _ in _track_entries(entry.sub_tracks, [])
        if (part.position, part.title) == (track.position, track.title)
        for artist in entry.extraartists
    ]
    release_wide = [a for a in release.extraartists if not a.tracks]
    for_track = [
        a for a in release.extraartists if a.tracks and covers(a.tracks, track.position, positions)
    ]
    return [
        *_credits_of(release_wide, Scope.RELEASE, sources, None),
        *_credits_of([*for_track, *of_index, *track.extraartists], Scope.RECORDING, sources, None),
    ]


def notes(text: str | None, title: str, scope: Scope, url: str) -> list[Text]:
    """Return the database notes of a master or release."""
    if not text or not text.strip():
        return []
    body = text.replace("\r\n", "\n").strip()
    return [
        Text(
            kind=TextKind.WIKI,
            title=title,
            body=body,
            publication="Discogs",
            scope=scope,
            sources=[Provenance(source=SOURCE, url=url)],
        ),
    ]


def real_labels(release: models.Release) -> list[models.LabelCredit]:
    """Labels of the release without the 'Not On Label' placeholder of self-releases."""
    return [
        label
        for label in release.labels
        if not clean_name(label.name).lower().startswith(_NO_LABEL)
    ]


def catalog_number(label: models.LabelCredit) -> str | None:
    """Catalog number, or None for the placeholder 'none'."""
    catno = label.catno.strip()
    return None if catno.lower() in _NO_CATNO else catno


def labels(release: models.Release) -> list[CandidateLabel]:
    """Labels with catalog numbers, without repeats."""
    found = {
        (clean_name(label.name), catalog_number(label)): None for label in real_labels(release)
    }
    return [CandidateLabel(name=name, catalog_number=catno) for name, catno in found]


def label_relations(release: models.Release) -> list[Relation]:
    """Labels of the release as related entities."""
    sources = [Provenance(source=SOURCE, url=page("release", release.id))]
    seen: dict[int | str, Relation] = {}
    for label in real_labels(release):
        key: int | str = label.id if label.id is not None else label.name
        if key in seen:
            continue
        seen[key] = Relation(
            kind=RelationKind.LABEL,
            target=Entity(
                type=EntityType.LABEL,
                name=clean_name(label.name),
                url=page("label", label.id) if label.id is not None else None,
                ids={IdKind.DISCOGS_LABEL: str(label.id)} if label.id is not None else {},
            ),
            note=catalog_number(label),
            scope=Scope.RELEASE,
            sources=sources,
        )

    return list(seen.values())


def barcodes(release: models.Release) -> list[str]:
    """Barcodes printed on the release, as digits, without repeats of the same UPC or EAN."""
    found: dict[str, str] = {}
    for identifier in release.identifiers:
        if identifier.type == "Barcode" and (code := normalize_barcode(identifier.value)):
            found.setdefault(code, _digits(identifier.value))
    return list(found.values())


def _date(release: models.Release) -> str | None:
    released = (release.released or "").removesuffix("-00").removesuffix("-00")
    if released and released != "0":
        return released
    return str(release.year) if release.year else None


def _ids(release: models.Release, master: models.Master | None) -> dict[IdKind, str]:
    ids = {IdKind.DISCOGS_RELEASE: str(release.id)}
    master_id = master.id if master is not None else release.master_id
    if master_id:
        ids[IdKind.DISCOGS_MASTER] = str(master_id)
    artist_ids = [a.id for a in release.artists if a.id is not None]
    if artist_ids:
        ids[IdKind.DISCOGS_ARTIST] = str(artist_ids[0])
    return ids


def album_candidate(release: models.Release, master: models.Master | None) -> RecordCandidate:
    """Describe the album by its master's title and the main release's labels and barcode."""
    url = page("master", master.id) if master is not None else page("release", release.id)
    return RecordCandidate(
        kind=EntityKind.ALBUM,
        artist=credit_name(master.artists if master is not None else release.artists),
        title=master.title if master is not None else release.title,
        date=_date(release),
        labels=labels(release),
        upcs=barcodes(release),
        ids=_ids(release, master),
        url=url,
    )


def find_track(release: models.Release, reference: RecordKey) -> models.Track | None:
    """Return the tracklist entry of the queried track, with the artists of its index track."""
    for track, artists in _track_entries(release.tracklist, release.artists):
        artist = credit_name(artists)
        candidate = RecordKey(artist=artist, title=track.title, kind=EntityKind.TRACK)
        if compare(reference, candidate).verdict is Verdict.NO_MATCH:
            continue
        if not track.artists and artists != release.artists:
            return track.model_copy(update={"artists": list(artists)})
        return track
    return None


def lists_version(release: models.Release, reference: RecordKey) -> bool:
    """Whether the tracklist entry of the queried track is the queried version of it."""
    track = find_track(release, reference)
    if track is None:
        return False
    artist = credit_name(track.artists or release.artists)
    listed = RecordKey(artist=artist, title=track.title, kind=EntityKind.TRACK)
    return compare(reference, listed).verdict is Verdict.MATCH


def track_candidate(
    release: models.Release,
    master: models.Master | None,
    track: models.Track,
) -> RecordCandidate:
    """Describe a track by its tracklist entry on the main release."""
    artists = track.artists or release.artists
    return RecordCandidate(
        kind=EntityKind.TRACK,
        artist=credit_name(artists),
        title=track.title,
        date=_date(release),
        labels=labels(release),
        ids=_ids(release, master),
        url=page("release", release.id),
    )


def appears_on(release: models.Release, master: models.Master | None) -> Relation:
    """The album a track was found on."""
    url = page("master", master.id) if master is not None else page("release", release.id)
    ids = {IdKind.DISCOGS_RELEASE: str(release.id)}
    if master is not None:
        ids[IdKind.DISCOGS_MASTER] = str(master.id)
    return Relation(
        kind=RelationKind.APPEARS_ON,
        target=Entity(
            type=EntityType.RELEASE,
            name=master.title if master is not None else release.title,
            artist=credit_name(release.artists) or None,
            date=_date(release),
            url=url,
            ids=ids,
        ),
        scope=Scope.RELEASE,
        sources=[Provenance(source=SOURCE, url=url)],
    )


def version_relations(versions: Iterable[models.Version], exclude: int) -> list[Relation]:
    """Other versions of the master: reissues, remasters, and other formats."""
    result = []
    for version in versions:
        if version.id == exclude:
            continue
        url = page("release", version.id)
        details = [version.format, version.country, version.label, version.catno]
        result.append(
            Relation(
                kind=RelationKind.OTHER_VERSION,
                target=Entity(
                    type=EntityType.RELEASE,
                    name=version.title,
                    date=version.released or None,
                    url=url,
                    ids={IdKind.DISCOGS_RELEASE: str(version.id)},
                ),
                note=", ".join(d for d in details if d) or None,
                scope=Scope.RELEASE_GROUP,
                sources=[Provenance(source=SOURCE, url=url)],
            ),
        )
        if len(result) >= VERSIONS_LIMIT:
            break

    return result


def _artist_relation(
    kind: RelationKind,
    ref: models.ArtistRef,
    note: str | None,
    url: str,
) -> Relation:
    return Relation(
        kind=kind,
        target=Entity(
            type=EntityType.ARTIST,
            name=clean_name(ref.name),
            url=page("artist", ref.id),
            ids={IdKind.DISCOGS_ARTIST: str(ref.id)},
        ),
        note=note,
        scope=Scope.ARTIST,
        sources=[Provenance(source=SOURCE, url=url)],
    )


def artist_relations(
    artist: models.Artist,
    *,
    aliases_as_aliases: bool = False,
) -> list[Relation]:
    """Members of a group, groups of a person, and other names the artist records under."""
    url = page("artist", artist.id)
    aliases = [a for a in artist.aliases if clean_name(a.name).lower() not in _PLACEHOLDERS]
    kind = RelationKind.ALIAS if aliases_as_aliases else RelationKind.PROJECT
    relations = [
        *(
            _artist_relation(
                RelationKind.MEMBER,
                m,
                None if m.active is not False else "former",
                url,
            )
            for m in artist.members
        ),
        *(_artist_relation(RelationKind.PROJECT, g, None, url) for g in artist.groups),
        *(_artist_relation(kind, a, None if aliases_as_aliases else "alias", url) for a in aliases),
    ]
    if aliases_as_aliases:
        seen = {normalize_text(clean_name(a.name)) for a in aliases}
        seen.add(normalize_text(clean_name(artist.name)))
        for variation in artist.namevariations:
            name = clean_name(variation)
            key = normalize_text(name)
            if not key or key in seen or name.lower() in _PLACEHOLDERS:
                continue
            seen.add(key)
            relations.append(
                Relation(
                    kind=RelationKind.ALIAS,
                    target=Entity(type=EntityType.ARTIST, name=name),
                    scope=Scope.ARTIST,
                    sources=[Provenance(source=SOURCE, url=url)],
                ),
            )
    return relations


def artist_candidate(artist: models.Artist) -> ArtistCandidate:
    """Identify the artist by the Discogs profile."""
    return ArtistCandidate(
        name=clean_name(artist.name),
        disambiguation=(artist.realname or "").strip() or None,
        ids={IdKind.DISCOGS_ARTIST: str(artist.id)},
        url=page("artist", artist.id),
    )


def label_candidate(label: models.Label) -> LabelCandidate:
    """Identify the label by the Discogs profile."""
    return LabelCandidate(
        name=clean_name(label.name),
        ids={IdKind.DISCOGS_LABEL: str(label.id)},
        url=page("label", label.id),
    )


def label_hierarchy(label: models.Label) -> list[Relation]:
    """Return directional relations to the parent label and sublabels."""
    entries = [(RelationKind.SUBLABEL, ref) for ref in label.sublabels]
    if label.parent_label is not None:
        entries.insert(0, (RelationKind.PARENT_LABEL, label.parent_label))
    return [
        Relation(
            kind=kind,
            target=Entity(
                type=EntityType.LABEL,
                name=clean_name(ref.name),
                url=page("label", ref.id),
                ids={IdKind.DISCOGS_LABEL: str(ref.id)},
            ),
            scope=Scope.LABEL,
            sources=[Provenance(source=SOURCE, url=page("label", label.id))],
        )
        for kind, ref in entries
    ]


def artist_release_relations(releases: Iterable[models.ArtistRelease], url: str) -> list[Relation]:
    """Return the artist's main masters in discography order."""
    result = []
    seen: set[int] = set()
    for item in releases:
        if item.type != "master" or item.role != "Main" or item.id in seen:
            continue
        seen.add(item.id)
        result.append(
            Relation(
                kind=RelationKind.RELEASE,
                target=Entity(
                    type=EntityType.RELEASE,
                    name=item.title.strip(),
                    artist=clean_name(item.artist or "") or None,
                    date=str(item.year) if item.year else None,
                    url=page("master", item.id),
                    ids={IdKind.DISCOGS_MASTER: str(item.id)},
                ),
                scope=Scope.ARTIST,
                sources=[Provenance(source=SOURCE, url=url)],
            ),
        )
        if len(result) >= ARTIST_RELEASES_LIMIT:
            break
    return result


def label_release_relations(
    releases: Iterable[models.LabelRelease],
    label: str,
    label_id: int,
    record_title: str | None = None,
) -> list[Relation]:
    """Other releases of the label, one per artist and title."""
    url = page("label", label_id)
    seen: set[tuple[str, str]] = set()
    if record_title is not None:
        seen.add((normalize_text(record_title), ""))
    result = []
    for item in releases:
        artist = clean_name(item.artist or "")
        key = (normalize_text(item.title), normalize_text(artist))
        if key in seen or (normalize_text(item.title), "") in seen:
            continue
        seen.add(key)
        result.append(
            Relation(
                kind=RelationKind.LABEL_RELEASE,
                target=Entity(
                    type=EntityType.RELEASE,
                    name=item.title.strip(),
                    artist=artist or None,
                    date=str(item.year) if item.year else None,
                    url=page("release", item.id),
                    ids={IdKind.DISCOGS_RELEASE: str(item.id)},
                ),
                note=", ".join(d.strip() for d in (label, item.catno) if d and d.strip()),
                scope=Scope.LABEL,
                sources=[Provenance(source=SOURCE, url=url)],
            ),
        )
        if len(result) >= LABEL_RELEASES_LIMIT:
            break

    return result


def split_title(title: str) -> tuple[str, str]:
    """Split a search result title 'Artist - Title'."""
    artist, separator, rest = title.partition(" - ")
    return (clean_name(artist), rest) if separator else ("", title)


def compilation_relations(
    results: Iterable[models.SearchResult],
    exclude: set[int],
) -> list[Relation]:
    """Compilations a track appears on, from a database search."""
    result = []
    seen: set[int] = set()
    for item in results:
        group = item.master_id or item.id
        if (
            item.id in exclude
            or (item.master_id is not None and item.master_id in exclude)
            or group in seen
        ):
            continue
        seen.add(group)
        artist, title = split_title(item.title)
        url = page("release", item.id)
        result.append(
            Relation(
                kind=RelationKind.COMPILATION,
                target=Entity(
                    type=EntityType.RELEASE,
                    name=title,
                    artist=artist or None,
                    date=item.year or None,
                    url=url,
                    ids={IdKind.DISCOGS_RELEASE: str(item.id)},
                ),
                note=", ".join([*item.label[:1], *(c for c in [item.catno] if c)]) or None,
                scope=Scope.RECORDING,
                sources=[Provenance(source=SOURCE, url=url)],
            ),
        )
        if len(result) >= COMPILATIONS_LIMIT:
            break

    return result


def _result_hints(item: models.SearchResult) -> Hints:
    formats = {name.casefold() for name in item.format}
    types = tuple(kind for kind in ReleaseType if kind in formats)
    catno = item.catno or ""
    return Hints(
        barcodes=tuple(item.barcode),
        catalog_numbers=() if catno.strip().casefold() in _NO_CATNO else tuple(catno.split(",")),
        labels=tuple(clean_name(name) for name in item.label if _search_label(name)),
        year=year_of(item.year),
        # A compilation is one whatever else its format says.
        release_types=((ReleaseType.COMPILATION,) if ReleaseType.COMPILATION in types else types),
        countries=(item.country,) if item.country else (),
        formats=tuple(item.format),
    )


def discogs_artist(artist: str) -> str:
    """Name the artist as Discogs searches it: 'Various' for a compilation's credit."""
    return "Various" if is_various(artist) else artist


def release_params(reference: RecordKey) -> list[dict[str, str]]:
    """Release searches for the hints of an album, the most specific first.

    The codes are searched each on its own, so a typo in one leaves the others to find it.
    """
    hints = reference.hints
    record = {"artist": discogs_artist(reference.artist), "release_title": reference.search_title}
    searches = [{"barcode": key} for code in hints.barcodes if (key := _digits(code))]
    searches += [record | {"catno": number} for number in hints.catalog_numbers]
    details = {
        "label": next((strip_label_suffix(name) for name in hints.labels), None),
        "year": str(hints.year) if hints.year is not None else None,
        "country": next((country_name(name) for name in hints.countries), None),
        "format": next(iter(hints.formats), None),
    }
    stated = {name: value for name, value in details.items() if value}
    return [*searches, record | stated] if stated else searches


def track_release_key(reference: RecordKey) -> RecordKey:
    """Record a hinted track's release is searched for: its album when hinted, else the track."""
    hints = reference.hints
    if not hints.albums:
        return reference
    wanted = Hints(labels=hints.labels, year=hints.year)
    return RecordKey(reference.artist, hints.albums[0], EntityKind.ALBUM, hints=wanted)


def track_release_params(reference: RecordKey) -> dict[str, str] | None:
    """Release search for the hints of a track, if any of them tells releases apart.

    An album is searched for alone, as other hints rank what it finds.
    """
    hints = reference.hints
    if hints.albums:
        return {"artist": discogs_artist(reference.artist), "release_title": hints.albums[0]}
    stated = {}
    if hints.labels:
        stated["label"] = strip_label_suffix(hints.labels[0])
    if hints.year is not None:
        stated["year"] = str(hints.year)
    return (
        {"artist": discogs_artist(reference.artist), "track": reference.title, **stated}
        if stated
        else None
    )


def _digits(code: str) -> str:
    return "".join(char for char in code if char.isdecimal())


def pick_release(
    reference: RecordKey,
    results: Iterable[models.SearchResult],
    master_id: str | None = None,
) -> models.SearchResult | None:
    """Pick the release that fits the hints best, of one master if given; ties keep their order."""
    matches = [
        match
        for match in _matching_results(reference, results)
        if master_id is None or str(match[0].master_id) == master_id
    ]
    return max(matches, key=lambda match: match[1], default=(None, ()))[0]


def _matching_results(
    reference: RecordKey,
    results: Iterable[models.SearchResult],
) -> Iterator[tuple[models.SearchResult, HintRank]]:
    """Results that match the reference, each with its rank by the reference's hints."""
    for item in results:
        artist, title = split_title(item.title)
        key = RecordKey(
            artist=artist,
            title=reference.title if reference.kind is EntityKind.TRACK else title,
            kind=reference.kind,
            hints=_result_hints(item),
        )
        if compare(reference, key).verdict is Verdict.MATCH:
            yield item, match_rank(reference, key)


def _search_label(name: str) -> str:
    normalized = normalize_text(clean_name(name))
    return "" if normalized == _NO_LABEL else normalized


def _search_year(value: str | None) -> str | None:
    year = (value or "")[:4]
    return year if year != "0000" and re.fullmatch(r"[0-9]{4}", year) else None


# Agreement with the hints, whether evidence does not rule it out, that evidence, then the
# format word of the title.
type _ResultScore = tuple[HintRank, bool, tuple[bool, bool, bool], int]


def pick_result(
    reference: RecordKey,
    results: Iterable[models.SearchResult],
    identity: RecordIdentity | None = None,
) -> models.SearchResult | None:
    """Rank album matches by the reference's hints, then by earlier evidence.

    A match that contradicts the evidence is dropped, unless hints say which record is meant:
    then it only ranks lower. For tracks, the release tracklist decides later.
    """
    matches = _matching_results(reference, results)
    if reference.kind is EntityKind.TRACK:
        return next((item for item, _ in matches), None)

    labels = {
        (_search_label(label.name), normalize_code(label.catalog_number or ""))
        for label in (identity.labels if identity else [])
        if not is_self_released(label.name)
    }
    names = {name for name, _ in labels if name}
    year = None
    if identity and identity.date and not any(d.field == "date" for d in identity.discrepancies):
        year = _search_year(identity.date.value)

    ranked: dict[int, tuple[_ResultScore, models.SearchResult]] = {}
    for item, rank in matches:
        item_year = _search_year(item.year)
        item_names = {_search_label(label) for label in item.label} - {""}
        catno = normalize_code(item.catno or "")
        same_catalog = catno not in {"", "NONE"} and any(
            (name, catno) in labels for name in item_names
        )
        same_year = year is not None and year == item_year
        same_label = bool(names & item_names)
        score = (same_catalog, same_year, same_label)
        conflicts = (year and item_year and year != item_year) or (
            names and item_names and not same_label
        )
        fits = any(score) or not conflicts
        if fits or reference.hints:
            ranked[item.id] = ((rank[:-1], fits, score, rank[-1]), item)

    if not ranked:
        return None
    best = max(score for score, _ in ranked.values())
    winners = [item for score, item in ranked.values() if score == best]
    if len(winners) != 1:
        raise NotFoundError("ambiguous Discogs album: multiple matching releases")
    return winners[0]


def links(release: models.Release, master: models.Master | None) -> list[Link]:
    """Pages of the master, the main release, and the artist on Discogs."""
    sources = [Provenance(source=SOURCE, url=page("release", release.id))]
    result = []
    if master is not None:
        result.append(
            Link(
                service=SOURCE,
                url=page("master", master.id),
                target=LinkTarget.ALBUM,
                sources=sources,
            ),
        )

    result.append(
        Link(
            service=SOURCE,
            url=page("release", release.id),
            target=LinkTarget.ALBUM,
            sources=sources,
        ),
    )

    result += [
        Link(service=SOURCE, url=page("artist", a.id), target=LinkTarget.ARTIST, sources=sources)
        for a in release.artists
        if a.id is not None
    ]

    return result


def pick_titled(
    reference: NameKey,
    title: str,
    results: Iterable[models.SearchResult],
) -> models.SearchResult | None:
    """Pick the release of that title by the artist, in search order for equal titles."""
    wanted = RecordKey(reference.name, title, EntityKind.ALBUM)
    found = []
    for item in results:
        match = compare(wanted, RecordKey(*split_title(item.title), EntityKind.ALBUM))
        if match.verdict is not Verdict.NO_MATCH:
            found.append((match.title_score, item))
    return max(found, key=lambda entry: entry[0], default=(0.0, None))[1]


def credited_artist(reference: NameKey, artists: Iterable[models.ArtistCredit]) -> str | None:
    """Return the ID of the credited artist whose name fits the reference best."""
    found = []
    for artist in artists:
        if artist.id is None or normalize_text(clean_name(artist.name)) in _NOBODY:
            continue
        for name in dict.fromkeys([artist.name, artist.anv or artist.name]):
            key = NameKey(name=clean_name(name), kind=EntityKind.ARTIST)
            match = compare_names(reference, key)
            if match.verdict is Verdict.MATCH:
                found.append((match.name_score, str(artist.id)))
    return max(found, key=lambda entry: entry[0], default=(0.0, None))[1]


def pick_name(
    reference: NameKey,
    results: Iterable[models.SearchResult],
    id_kind: IdKind,
) -> models.SearchResult | None:
    """Pick the best matching artist or label, in search order for tied names."""
    best = None
    score = -1.0
    for item in results:
        if item.type != reference.kind:
            continue
        key = NameKey(name=clean_name(item.title), kind=reference.kind, ids={id_kind: str(item.id)})
        match = compare_names(reference, key)
        if match.verdict is Verdict.MATCH and match.name_score > score:
            best, score = item, match.name_score
    return best


def profile_links(urls: Iterable[str], target: LinkTarget, profile_url: str) -> list[Link]:
    """External links listed on a Discogs artist or label profile."""
    result = []
    for url in dict.fromkeys(raw.strip() for raw in urls):
        try:
            parts = urlsplit(url)
        except ValueError:
            continue
        if parts.scheme not in {"https", "http"} or not parts.hostname:
            continue
        service = service_of(url)
        result.append(
            Link(
                service=service.name
                if service is not None
                else parts.hostname.removeprefix("www."),
                url=url,
                target=link_target(url, target),
                sources=[Provenance(source=SOURCE, url=profile_url)],
            ),
        )
    return result
