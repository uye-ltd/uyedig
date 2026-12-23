import re
from collections.abc import Iterable, Sequence
from itertools import chain, islice

from uyedig.core import (
    AdapterError,
    ArtistCandidate,
    ArtistType,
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
    Provenance,
    RecordKey,
    Relation,
    RelationKind,
    ReleaseTrack,
    ReleaseType,
    ReviewLink,
    Scope,
    Tag,
    TagKind,
    Verdict,
    VersionInfo,
    VersionKind,
    WorkPerformance,
    classify_marker,
    compare,
    compare_names,
    country_code,
    fitting_size,
    hint_rank,
    normalize_barcode,
    normalize_text,
    parse_title,
    strip_label_suffix,
    year_of,
)
from uyedig.sources.adapters.musicbrainz import models
from uyedig.sources.services import link_target, recognize, service_for_url

SOURCE = "musicbrainz"
SITE = "https://musicbrainz.org"
COVER_ART_ARCHIVE = "https://coverartarchive.org"

# Thumbnail sizes the Cover Art Archive renders, in pixels on the longer side.
COVER_SIZES = (250, 500, 1200)

# Comments that mark a recording as an excerpt of a DJ mix, which is never the record itself.
_MIX_EXCERPT = re.compile(r"\bpart of\b|\bDJ[\s\-\u2010]?mix\b", re.IGNORECASE)
_ORIGINAL_COMMENT = re.compile(r"\b(?:original|album) (?:mix|version)\b", re.IGNORECASE)

# Version kinds a MusicBrainz comment can establish; other keywords in comments are too loose.
_COMMENT_KINDS = frozenset(
    {
        VersionKind.LIVE,
        VersionKind.DEMO,
        VersionKind.INSTRUMENTAL,
        VersionKind.ACOUSTIC,
        VersionKind.REMIX,
        VersionKind.EDIT,
        VersionKind.REMASTER,
        VersionKind.ALTERNATE,
    },
)

# Recording-to-recording relation types: (kind when this recording is entity0, kind otherwise).
_RECORDING_RELATIONS: dict[str, tuple[RelationKind, RelationKind, str | None]] = {
    "remix": (RelationKind.REMIX_OF, RelationKind.REMIXED_BY, None),
    "samples material": (RelationKind.SAMPLES, RelationKind.SAMPLED_BY, None),
    "mashes up": (RelationKind.SAMPLES, RelationKind.SAMPLED_BY, "mash-up"),
    "edit": (RelationKind.OTHER_VERSION, RelationKind.OTHER_VERSION, "edit"),
    "karaoke": (RelationKind.OTHER_VERSION, RelationKind.OTHER_VERSION, "karaoke"),
}

# MusicBrainz's artist of compilations; it names nobody.
_VARIOUS_ARTISTS = "89ad4ac3-39f7-470e-963a-56509c546377"

# Milliseconds around a hinted length in which a recording is searched for.
_LENGTH_MARGIN = 3000

# MusicBrainz's placeholder for self-released records; it names no label.
_NO_LABEL = "157afde4-4bf5-4039-8ad2-5a15acc85176"

# Album-like release group types on which the original release of a recording appears.
_MAIN_TYPES = ("Album", "EP", "Single")


def page(entity: str, mbid: str) -> str:
    """Return the MusicBrainz page of an entity."""
    return f"{SITE}/{entity}/{mbid}"


def provenance(entity: str, mbid: str) -> list[Provenance]:
    """Return provenance pointing at an entity's page."""
    return [Provenance(source=SOURCE, url=page(entity, mbid))]


def phrase(text: str) -> str:
    """Quote text as a Lucene phrase."""
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def credit_name(artist_credit: Sequence[models.ArtistCredit]) -> str:
    """Join an artist credit into the name printed on the record."""
    return "".join(f"{credit.name}{credit.joinphrase}" for credit in artist_credit)


def is_mix_excerpt(comment: str) -> bool:
    """Whether a disambiguation comment marks an excerpt of a DJ mix."""
    return bool(_MIX_EXCERPT.search(comment))


def comment_version(comment: str) -> VersionInfo | None:
    """Read a version from a disambiguation comment, when the comment clearly names one."""
    if not comment or _ORIGINAL_COMMENT.search(comment):
        return None
    kind = classify_marker(comment)
    if kind not in _COMMENT_KINDS:
        return None
    return VersionInfo(kind=kind, detail=comment)


def recording_version(title: str, comment: str) -> VersionInfo:
    """Combine the version in a title with the one in its disambiguation comment."""
    version = parse_title(title).version
    if version.kind is VersionKind.ORIGINAL:
        return comment_version(comment) or version
    return version


def _date_key(date: str | None) -> str:
    return date or "9999"


def _year_key(date: str | None) -> str:
    """Compare by year only: partial dates such as '1997-05' would sort before full ones."""
    return (date or "9999")[:4]


def _is_main(release: models.ReleaseRef) -> bool:
    """Whether a release is an official album, EP or single without secondary types."""
    group = release.release_group
    return (
        release.status == "Official"
        and group is not None
        and group.primary_type in _MAIN_TYPES
        and not group.secondary_types
    )


def rank_recordings(
    reference: RecordKey,
    recordings: Iterable[models.Recording],
) -> list[models.Recording]:
    """Return the recordings that match the reference, those that fit its hints best first.

    Equally fitting ones are ordered by how likely they are the original.
    """
    matching = [
        recording
        for recording in recordings
        if not recording.video
        and not is_mix_excerpt(recording.disambiguation)
        and compare(
            reference,
            RecordKey(
                artist=credit_name(recording.artist_credit),
                title=recording.title,
                kind=EntityKind.TRACK,
                version=recording_version(recording.title, recording.disambiguation),
            ),
        ).verdict
        is Verdict.MATCH
    ]

    matching.sort(
        key=lambda r: (
            not any(_is_main(release) for release in r.releases),
            _year_key(r.first_release_date),
            -len(r.releases),
        ),
    )
    matching.sort(key=lambda r: _recording_rank(reference.hints, r), reverse=True)
    return matching


def _release_rank(hints: Hints, release: models.ReleaseRef, duration: float | None) -> HintRank:
    albums = (release.title,) if release.title else ()
    found = Hints(albums=albums, year=year_of(release.date), duration=duration)
    return hint_rank(hints, found)


def _recording_rank(hints: Hints, recording: models.Recording) -> HintRank:
    """Rank a recording by the one of its releases that fits the hints best."""
    duration = recording.length / 1000 if recording.length else None
    year = year_of(recording.first_release_date)
    return max(
        (_release_rank(hints, release, duration) for release in recording.releases),
        default=hint_rank(hints, Hints(year=year, duration=duration)),
    )


def recording_query(reference: RecordKey) -> str | None:
    """Recording search for the hints of a track: its album, else its year and length."""
    hints = reference.hints
    if hints.albums:
        wanted = _any_of([f"release:{phrase(album)}" for album in hints.albums])
    else:
        terms = []
        if hints.year is not None:
            terms.append(f"date:{hints.year}*")
        if hints.duration is not None:
            length = round(hints.duration * 1000)
            shortest = max(length - _LENGTH_MARGIN, 0)
            terms.append(f"dur:[{shortest} TO {length + _LENGTH_MARGIN}]")
        if not terms:
            return None
        wanted = _any_of(terms)
    title = phrase(parse_title(reference.title).base)
    return f"recording:{title} AND artist:{phrase(reference.artist)} AND {wanted}"


def release_types(group: models.ReleaseGroup | models.ReleaseGroupRef) -> tuple[ReleaseType, ...]:
    """Type of a release group; a compilation is one whatever its primary type."""
    if "Compilation" in group.secondary_types:
        return (ReleaseType.COMPILATION,)
    name = (group.primary_type or "").casefold()
    return (ReleaseType(name),) if name in ReleaseType else ()


def _any_of(terms: Sequence[str]) -> str:
    return f"({' OR '.join(terms)})"


def _written_type(reference: RecordKey) -> ReleaseType | None:
    """Type named by the format word that the searched title leaves out."""
    words = reference.title.removeprefix(reference.search_title).casefold().replace(".", "").split()
    word = words[-1] if words else ""
    return ReleaseType(word) if word in ReleaseType else None


def release_queries(reference: RecordKey) -> list[str]:
    """Release searches for the hints of an album: by its codes, then by its other details.

    One matching term is enough within a search, as any one of the hints may be wrong.
    """
    hints = reference.hints
    artist = f"artist:{phrase(reference.artist)}"
    title = f"release:{phrase(reference.search_title)}"

    codes = []
    for barcode in hints.barcodes:
        digits = "".join(char for char in barcode if char.isdecimal())
        bare = normalize_barcode(barcode)

        # A UPC is stored with or without the zero that makes it an EAN.
        codes += [f"barcode:{code}" for code in dict.fromkeys([digits, bare, f"0{bare}"]) if bare]
    codes += [f"catno:{phrase(number)}" for number in hints.catalog_numbers]

    details = [f"label:{phrase(strip_label_suffix(label))}" for label in hints.labels]
    if hints.year is not None:
        details.append(f"date:{hints.year}*")
    details += [f"country:{code}" for name in hints.countries if (code := country_code(name))]
    details += [f"format:{phrase(name)}" for name in hints.formats]

    queries = []
    if codes:
        queries.append(f"{artist} AND {_any_of(codes)}")
    if details:
        queries.append(f"{title} AND {artist} AND {_any_of(details)}")
    return queries


def _release_key(release: models.Release, group: models.ReleaseGroupRef) -> RecordKey:
    labels = [info.label for info in release.label_info if info.label is not None]
    return RecordKey(
        artist=credit_name(release.artist_credit),
        title=release.title,
        kind=EntityKind.ALBUM,
        version=parse_title(release.title).version,
        hints=Hints(
            barcodes=(release.barcode,) if release.barcode else (),
            catalog_numbers=tuple(
                info.catalog_number for info in release.label_info if info.catalog_number
            ),
            labels=tuple(label.name for label in labels if label.id != _NO_LABEL),
            year=year_of(release.date),
            release_types=release_types(group),
            countries=(release.country,) if release.country else (),
            formats=tuple(medium.format for medium in release.media if medium.format),
        ),
    )


def rank_releases(
    reference: RecordKey,
    releases: Iterable[models.Release],
) -> list[models.ReleaseGroupRef]:
    """Return the groups of the releases that match the reference, those that fit its hints first.

    Equally fitting ones are ordered as release groups are: the type written in the title
    first, then plain albums.
    """
    matching = [
        (release, group, key)
        for release in releases
        if (group := release.release_group) is not None
        and compare(reference, key := _release_key(release, group)).verdict is Verdict.MATCH
    ]
    matching.sort(key=lambda m: (bool(m[1].secondary_types), _date_key(m[0].date)))
    written = _written_type(reference)
    matching.sort(key=lambda m: written in release_types(m[1]), reverse=True)
    matching.sort(key=lambda m: hint_rank(reference.hints, m[2].hints), reverse=True)
    groups: dict[str, models.ReleaseGroupRef] = {}
    for _, group, _ in matching:
        groups.setdefault(group.id, group)
    return list(groups.values())


def rank_release_groups(
    reference: RecordKey,
    groups: Iterable[models.ReleaseGroup],
) -> list[models.ReleaseGroup]:
    """Return the release groups that match the reference, plain albums first.

    Groups whose first year and type agree with the hints of the reference go before the rest,
    then those of the type written in its title.
    """
    matching = []
    for group in groups:
        key = RecordKey(
            artist=credit_name(group.artist_credit),
            title=group.title,
            kind=EntityKind.ALBUM,
            version=parse_title(group.title).version,
            hints=Hints(year=year_of(group.first_release_date), release_types=release_types(group)),
        )
        if compare(reference, key).verdict is Verdict.MATCH:
            matching.append((group, hint_rank(reference.hints, key.hints)))

    matching.sort(key=lambda m: (bool(m[0].secondary_types), _date_key(m[0].first_release_date)))
    written = _written_type(reference)
    matching.sort(key=lambda m: written in release_types(m[0]), reverse=True)
    matching.sort(key=lambda m: m[1], reverse=True)
    return [group for group, _ in matching]


def first_release(
    releases: Iterable[models.ReleaseRef],
    hints: Hints | None = None,
) -> models.ReleaseRef | None:
    """Pick the earliest official release, preferring albums, EPs and singles.

    A release that agrees with the hints of a track goes before all others.
    """
    ordered = sorted(
        releases,
        key=lambda r: (r.status != "Official", not _is_main(r), _date_key(r.date)),
    )
    if hints:
        # A release that only does not contradict the hints is no better than any other.
        neutral = hint_rank(hints, Hints())
        ordered.sort(key=lambda r: max(_release_rank(hints, r, None), neutral), reverse=True)
    return ordered[0] if ordered else None


def tags(
    folksonomy: Sequence[models.Tag],
    genres: Sequence[models.Tag],
    scope: Scope,
    url: str,
) -> list[Tag]:
    """Turn genres and tags with positive votes into weighted tags."""
    voted = [tag for tag in [*genres, *folksonomy] if tag.count > 0]
    if not voted:
        return []

    top = max(tag.count for tag in voted)
    genre_names = {genre.name for genre in genres}
    result: list[Tag] = []
    seen: set[str] = set()
    for tag in voted:
        if tag.name in seen:
            continue
        seen.add(tag.name)
        result.append(
            Tag(
                name=tag.name,
                kind=TagKind.GENRE if tag.name in genre_names else TagKind.TAG,
                weight=round(tag.count / top, 3),
                scope=scope,
                sources=[Provenance(source=SOURCE, url=url)],
            ),
        )
    return result


def artist_credits(relations: Iterable[models.Relation], scope: Scope, url: str) -> list[Credit]:
    """Turn artist relations into credits; attributes such as instruments become the detail."""
    return [
        Credit(
            role=relation.type,
            name=relation.artist.name,
            detail=", ".join(relation.attributes) or None,
            scope=scope,
            sources=[Provenance(source=SOURCE, url=url)],
        )
        for relation in relations
        if relation.target_type == "artist" and relation.artist is not None
    ]


def _recording_entity(recording: models.RecordingRef | models.Recording) -> Entity:
    return Entity(
        type=EntityType.RECORDING,
        name=recording.title,
        artist=credit_name(recording.artist_credit) or None,
        url=page("recording", recording.id),
        ids={IdKind.MUSICBRAINZ_RECORDING: recording.id},
    )


def release_tracklist(release: models.Release, limit: int) -> CatalogExpansion[ReleaseTrack]:
    """Read release tracks in medium order with their own titles and credits."""
    url = page("release", release.id)
    entity = Entity(
        type=EntityType.RELEASE,
        name=release.title,
        url=url,
        ids={IdKind.MUSICBRAINZ_RELEASE: release.id},
    )
    entries = (
        (medium.position, track)
        for medium in release.media
        for track in chain((medium.pregap,) if medium.pregap else (), medium.tracks)
    )
    items = [
        ReleaseTrack(
            title=track.title,
            artist_credit=credit_name(track.artist_credit) or None,
            medium=medium,
            position=track.number,
            ids={IdKind.MUSICBRAINZ_TRACK: track.id} if track.id else {},
            recording=_recording_entity(track.recording),
            isrcs=track.recording.isrcs,
            sources=[Provenance(source=SOURCE, url=url)],
        )
        for medium, track in islice(entries, limit + 1)
    ]
    incomplete = any((medium.track_count or 0) > len(medium.tracks) for medium in release.media)
    errors = []
    if not items or incomplete:
        errors.append(
            AdapterError(
                source=SOURCE,
                kind=ErrorKind.NOT_FOUND,
                reason="release tracklist is missing or incomplete",
                url=url,
            )
        )
    return CatalogExpansion[ReleaseTrack](
        entity=entity,
        items=items[:limit],
        truncated=len(items) > limit,
        errors=errors,
    )


def _performance_version(recording: models.RecordingRef, attributes: list[str]) -> VersionInfo:
    version = recording_version(recording.title, recording.disambiguation)
    if version.kind is VersionKind.ORIGINAL:
        for attribute, kind in (
            ("live", VersionKind.LIVE),
            ("instrumental", VersionKind.INSTRUMENTAL),
            ("cover", VersionKind.COVER),
        ):
            if attribute in attributes:
                return VersionInfo(kind=kind, detail=attribute)
    return version


def work_performances(work: models.Work, limit: int) -> CatalogExpansion[WorkPerformance]:
    """Keep work identity separate from the recording and performance attributes."""
    url = page("work", work.id)
    entity = Entity(
        type=EntityType.WORK,
        name=work.title,
        url=url,
        ids={IdKind.MUSICBRAINZ_WORK: work.id},
    )
    entries = (
        (relation.recording, relation.attributes)
        for relation in work.relations
        if relation.type == "performance" and relation.recording is not None
    )
    items = [
        WorkPerformance(
            recording=_recording_entity(recording),
            version=_performance_version(recording, attributes),
            attributes=attributes,
            sources=[Provenance(source=SOURCE, url=url)],
        )
        for recording, attributes in islice(entries, limit + 1)
    ]
    errors = (
        []
        if items
        else [
            AdapterError(
                source=SOURCE, kind=ErrorKind.NOT_FOUND, reason="no recording performances", url=url
            )
        ]
    )
    return CatalogExpansion[WorkPerformance](
        entity=entity,
        items=items[:limit],
        truncated=len(items) > limit,
        errors=errors,
    )


def recording_relations(
    relations: Iterable[models.Relation],
    scope: Scope,
    url: str,
) -> list[Relation]:
    """Turn remix, sample, mash-up and edit relations between recordings into relations."""
    result = []
    for relation in relations:
        mapping = _RECORDING_RELATIONS.get(relation.type)
        if relation.recording is None or mapping is None or relation.recording.video:
            continue
        forward, backward, note = mapping
        result.append(
            Relation(
                kind=forward if relation.direction == "forward" else backward,
                target=_recording_entity(relation.recording),
                note=note,
                scope=scope,
                sources=[Provenance(source=SOURCE, url=url)],
            ),
        )
    return result


def appearances(
    releases: Iterable[models.ReleaseRef],
    skip_group: str | None,
    url: str,
) -> list[Relation]:
    """Turn the official releases of a recording into appearances, one per release group."""
    result: list[Relation] = []
    seen = {skip_group}
    for release in sorted(releases, key=lambda r: _date_key(r.date)):
        group = release.release_group
        if release.status != "Official" or group is None or group.id in seen:
            continue
        seen.add(group.id)
        if "Live" in group.secondary_types:
            continue
        if "DJ-mix" in group.secondary_types:
            kind = RelationKind.MIX
        elif "Compilation" in group.secondary_types:
            kind = RelationKind.COMPILATION
        else:
            kind = RelationKind.APPEARS_ON
        result.append(
            Relation(
                kind=kind,
                target=Entity(
                    type=EntityType.RELEASE,
                    name=group.title or release.title,
                    date=group.first_release_date or release.date,
                    url=page("release-group", group.id),
                    ids={IdKind.MUSICBRAINZ_RELEASE_GROUP: group.id},
                ),
                scope=Scope.RECORDING,
                sources=[Provenance(source=SOURCE, url=url)],
            ),
        )

    return result


def artwork(release: models.Release, min_size: int | None) -> list[Artwork]:
    """Front and back covers the Cover Art Archive holds for the release.

    The image is the original upload, or the smallest thumbnail that reaches `min_size`.
    """
    archive = release.cover_art_archive
    if archive.darkened:
        return []
    size = fitting_size(COVER_SIZES, min_size)
    suffix = "" if size is None else f"-{size}"
    base = f"{COVER_ART_ARCHIVE}/release/{release.id}"
    sources = [Provenance(source=SOURCE, url=page("release", release.id))]
    sides = ((ArtworkKind.FRONT, "front", archive.front), (ArtworkKind.BACK, "back", archive.back))
    return [
        Artwork(
            kind=kind,
            url=f"{base}/{side}{suffix}",
            thumbnail_url=f"{base}/{side}-{COVER_SIZES[0]}",
            scope=Scope.RELEASE,
            sources=sources,
        )
        for kind, side, present in sides
        if present
    ]


def links(relations: Iterable[models.Relation], default: LinkTarget, url: str) -> list[Link]:
    """Turn URL relations to streaming and store services into links."""
    result = []
    for relation in relations:
        if relation.url is None:
            continue
        service = service_for_url(relation.url.resource)
        if service is None:
            continue
        result.append(
            Link(
                service=service,
                url=relation.url.resource,
                target=link_target(relation.url.resource, default),
                sources=[Provenance(source=SOURCE, url=url)],
            ),
        )
    return result


def review_links(relations: Iterable[models.Relation], url: str) -> list[ReviewLink]:
    """Keep MusicBrainz URL relations to reviews for later press lookups."""
    return [
        ReviewLink(url=relation.url.resource, sources=[Provenance(source=SOURCE, url=url)])
        for relation in relations
        if relation.url is not None and "review" in relation.type.casefold()
    ]


_WIKIDATA = re.compile(r"^https?://(?:www\.)?wikidata\.org/wiki/(Q\d+)$")


_RECORD_URL_IDS = (IdKind.DISCOGS_MASTER, IdKind.DISCOGS_RELEASE)


def url_ids(
    relations: Iterable[models.Relation],
    kinds: Iterable[IdKind] = _RECORD_URL_IDS,
) -> dict[IdKind, str]:
    """Collect the Wikidata identifier and those of the given kinds from URL relations."""
    wanted = tuple(kinds)
    ids: dict[IdKind, str] = {}
    for relation in relations:
        if relation.url is None:
            continue
        resource = relation.url.resource
        wikidata = _WIKIDATA.match(resource)
        if wikidata:
            ids.setdefault(IdKind.WIKIDATA, wikidata[1])
            continue
        _, found = recognize(resource)
        for kind in wanted:
            if kind in found:
                ids.setdefault(kind, found[kind])
    return ids


def labels(release: models.Release) -> list[CandidateLabel]:
    """Return the labels and catalog numbers of a release."""
    return [
        CandidateLabel(name=info.label.name, catalog_number=info.catalog_number)
        for info in release.label_info
        if info.label is not None and info.label.id != _NO_LABEL
    ]


def label_relations(release: models.Release) -> list[Relation]:
    """Return the labels of a release as relations for further digging."""
    url = page("release", release.id)
    return [
        Relation(
            kind=RelationKind.LABEL,
            target=Entity(
                type=EntityType.LABEL,
                name=info.label.name,
                url=page("label", info.label.id),
                ids={IdKind.MUSICBRAINZ_LABEL: info.label.id},
            ),
            note=info.catalog_number,
            scope=Scope.RELEASE,
            sources=[Provenance(source=SOURCE, url=url)],
        )
        for info in release.label_info
        if info.label is not None and info.label.id != _NO_LABEL
    ]


MEMBER_TYPE = "member of band"

# Artist relation types kept as leads; mixhound V1 used the same set.
ASSOCIATED_TYPES = frozenset(
    {
        "is person",
        "collaboration",
        "supporting musician",
        "subgroup",
        "founder",
        "artist rename",
        "vocal supporting musician",
        "instrumental supporting musician",
        "tribute",
        "producer",
    },
)


def artist_relations(artist: models.Artist) -> list[Relation]:
    """Return members, groups, and other associated artists, in MusicBrainz order.

    `member of band` gives `member` (backward) or `project`; the types in `ASSOCIATED_TYPES`
    give `associated` with the type, and its attributes, in the note.
    """
    url = page("artist", artist.id)
    result = []
    for relation in artist.relations:
        if relation.artist is None:
            continue
        attributes = ", ".join(relation.attributes)
        if relation.type == MEMBER_TYPE:
            backward = relation.direction == "backward"
            kind = RelationKind.MEMBER if backward else RelationKind.PROJECT
            note = attributes or None
        elif relation.type in ASSOCIATED_TYPES:
            kind = RelationKind.ASSOCIATED
            note = f"{relation.type}: {attributes}" if attributes else relation.type
        else:
            continue
        result.append(
            Relation(
                kind=kind,
                target=Entity(
                    type=EntityType.ARTIST,
                    name=relation.artist.name,
                    url=page("artist", relation.artist.id),
                    ids={IdKind.MUSICBRAINZ_ARTIST: relation.artist.id},
                ),
                note=note,
                scope=Scope.ARTIST,
                sources=[Provenance(source=SOURCE, url=url)],
            ),
        )

    return result


def cover_relations(recording: models.Recording) -> list[Relation]:
    """Read cover links directly from the recording's performance relationships."""
    sources = [Provenance(source=SOURCE, url=page("recording", recording.id))]
    return [
        Relation(
            kind=RelationKind.COVER_OF,
            target=Entity(
                type=EntityType.WORK,
                name=work.title,
                url=page("work", work.id),
                ids={IdKind.MUSICBRAINZ_WORK: work.id},
            ),
            scope=Scope.WORK,
            note="the song this recording performs",
            sources=sources,
        )
        for relation in recording.relations
        if relation.type == "performance"
        and "cover" in relation.attributes
        and (work := relation.work) is not None
    ]


def work_relations(
    work: models.Work,
    recording_id: str,
    version: VersionInfo,
    is_cover: bool,
    limit: int = 50,
) -> list[Relation]:
    """Relate a recording to its work and the work's other recordings.

    A cover points at the work as `cover_of`, a remix as `remix_of`, and any other derived
    version as `other_version`; only an original lists the work's covers as `covered_by`.
    """
    url = page("work", work.id)
    sources = [Provenance(source=SOURCE, url=url)]

    if is_cover or version.kind is not VersionKind.ORIGINAL:
        if is_cover:
            kind = RelationKind.COVER_OF
        elif version.kind is VersionKind.REMIX:
            kind = RelationKind.REMIX_OF
        else:
            kind = RelationKind.OTHER_VERSION
        target = Entity(
            type=EntityType.WORK,
            name=work.title,
            url=url,
            ids={IdKind.MUSICBRAINZ_WORK: work.id},
        )
        note = "the song this recording performs"
        return [Relation(kind=kind, target=target, note=note, scope=Scope.WORK, sources=sources)]

    covers = [
        relation.recording
        for relation in work.relations
        if relation.type == "performance"
        and "cover" in relation.attributes
        and relation.recording is not None
        and relation.recording.id != recording_id
    ]
    return [
        Relation(
            kind=RelationKind.COVERED_BY,
            target=_recording_entity(recording),
            scope=Scope.WORK,
            sources=sources,
        )
        for recording in covers[:limit]
    ]


def track_credits(release: models.Release) -> list[Credit]:
    """Collect per-track artist relations of a release, one credit per person, role and detail.

    The detail lists the instruments or vocals, followed by the tracks they apply to.
    """
    url = page("release", release.id)
    grouped: dict[tuple[str, str, str], list[str]] = {}
    for medium in release.media:
        for track in medium.tracks:
            for relation in track.recording.relations:
                if relation.target_type != "artist" or relation.artist is None:
                    continue
                key = (relation.type, relation.artist.name, ", ".join(relation.attributes))
                titles = grouped.setdefault(key, [])
                if track.title not in titles:
                    titles.append(track.title)

    return [
        Credit(
            role=role,
            name=name,
            detail=f"{attributes} ({'; '.join(titles)})" if attributes else "; ".join(titles),
            scope=Scope.RECORDING,
            sources=[Provenance(source=SOURCE, url=url)],
        )
        for (role, name, attributes), titles in grouped.items()
    ]


ARTIST_TYPES = {
    "Person": ArtistType.PERSON,
    "Group": ArtistType.GROUP,
    "Orchestra": ArtistType.ORCHESTRA,
    "Choir": ArtistType.CHOIR,
    "Character": ArtistType.CHARACTER,
    "Other": ArtistType.OTHER,
}

# Main release groups listed as an artist's releases, oldest first.
RELEASES_LIMIT = 25

# Alias types that only help search and name nothing the artist or label used.
_SEARCH_HINT = "Search hint"

# Label-to-label relation types whose forward direction points at a label the queried one owns.
_SUBLABEL_TYPES = frozenset({"imprint", "label ownership"})


def artist_of_release(
    reference: NameKey,
    title: str,
    groups: Iterable[models.ReleaseGroup],
) -> str | None:
    """Return the ID of the artist of the reference's name credited on the titled release."""
    wanted = RecordKey(reference.name, title, EntityKind.ALBUM)
    found: list[tuple[float, float, str]] = []
    for group in groups:
        key = RecordKey(credit_name(group.artist_credit), group.title, EntityKind.ALBUM)
        match = compare(wanted, key)
        if match.verdict is Verdict.NO_MATCH:
            continue
        for credit in group.artist_credit:
            if credit.artist.id == _VARIOUS_ARTISTS:
                continue
            for name in dict.fromkeys([credit.artist.name, credit.name]):
                named = compare_names(reference, NameKey(name=name, kind=EntityKind.ARTIST))
                if named.verdict is Verdict.MATCH:
                    found.append((match.title_score, named.name_score, credit.artist.id))
    return max(found, key=lambda entry: entry[:2], default=(0.0, 0.0, None))[2]


def rank_names(
    reference: NameKey,
    entities: Sequence[models.Artist | models.Label],
    id_kind: IdKind,
) -> list[models.Artist | models.Label]:
    """Keep the artists or labels that match the reference, in search order."""
    return [
        entity
        for entity in entities
        if compare_names(
            reference,
            NameKey(name=entity.name, kind=reference.kind, ids={id_kind: entity.id}),
        ).verdict
        is Verdict.MATCH
    ]


def aliases(
    entity: models.Artist | models.Label,
    entity_type: EntityType,
    scope: Scope,
    url: str,
) -> list[Relation]:
    """Return other names of an artist or label, without search hints and the name itself."""
    seen = {normalize_text(entity.name)}
    result = []
    for alias in entity.aliases:
        key = normalize_text(alias.name)
        if alias.type == _SEARCH_HINT or not key or key in seen:
            continue
        seen.add(key)
        result.append(
            Relation(
                kind=RelationKind.ALIAS,
                target=Entity(type=entity_type, name=alias.name),
                note=alias.type,
                scope=scope,
                sources=[Provenance(source=SOURCE, url=url)],
            ),
        )
    return result


def _label_entity(label: models.LabelRef) -> Entity:
    return Entity(
        type=EntityType.LABEL,
        name=label.name,
        url=page("label", label.id),
        ids={IdKind.MUSICBRAINZ_LABEL: label.id},
    )


def artist_labels(artist: models.Artist) -> list[Relation]:
    """Return the labels an artist had a recording contract with."""
    url = page("artist", artist.id)
    return [
        Relation(
            kind=RelationKind.LABEL,
            target=_label_entity(relation.label),
            note=relation.type,
            scope=Scope.ARTIST,
            sources=[Provenance(source=SOURCE, url=url)],
        )
        for relation in artist.relations
        if relation.label is not None and relation.type == "recording contract"
    ]


def label_hierarchy(label: models.Label) -> list[Relation]:
    """Return the labels that own the label or that it owns, such as imprints."""
    url = page("label", label.id)
    result = []
    for relation in label.relations:
        if relation.label is None or relation.type not in _SUBLABEL_TYPES:
            continue
        kind = (
            RelationKind.SUBLABEL if relation.direction == "forward" else RelationKind.PARENT_LABEL
        )
        result.append(
            Relation(
                kind=kind,
                target=_label_entity(relation.label),
                note=relation.type,
                scope=Scope.LABEL,
                sources=[Provenance(source=SOURCE, url=url)],
            ),
        )
    return result


def label_artists(label: models.Label) -> list[Relation]:
    """Return artists related to the label, such as its founders and signed artists."""
    url = page("label", label.id)
    result = []
    for relation in label.relations:
        if relation.artist is None:
            continue
        attributes = ", ".join(relation.attributes)
        result.append(
            Relation(
                kind=RelationKind.ASSOCIATED,
                target=Entity(
                    type=EntityType.ARTIST,
                    name=relation.artist.name,
                    url=page("artist", relation.artist.id),
                    ids={IdKind.MUSICBRAINZ_ARTIST: relation.artist.id},
                ),
                note=f"{relation.type}: {attributes}" if attributes else relation.type,
                scope=Scope.LABEL,
                sources=[Provenance(source=SOURCE, url=url)],
            ),
        )
    return result


def releases(groups: Iterable[models.ReleaseGroup], artist: models.Artist) -> list[Relation]:
    """Return an artist's albums and EPs without secondary types, oldest first."""
    url = page("artist", artist.id)
    main = [
        group
        for group in groups
        if group.primary_type in {"Album", "EP"} and not group.secondary_types
    ]
    main.sort(key=lambda group: (_date_key(group.first_release_date), group.title))
    return [
        Relation(
            kind=RelationKind.RELEASE,
            target=Entity(
                type=EntityType.RELEASE,
                name=group.title,
                artist=credit_name(group.artist_credit) or None,
                date=group.first_release_date or None,
                url=page("release-group", group.id),
                ids={IdKind.MUSICBRAINZ_RELEASE_GROUP: group.id},
            ),
            note=group.primary_type,
            scope=Scope.ARTIST,
            sources=[Provenance(source=SOURCE, url=url)],
        )
        for group in main[:RELEASES_LIMIT]
    ]


def artist_candidate(artist: models.Artist) -> ArtistCandidate:
    """Describe an artist with the identifiers of its URL relations."""
    ids = {
        IdKind.MUSICBRAINZ_ARTIST: artist.id,
        **url_ids(artist.relations, (IdKind.DISCOGS_ARTIST, IdKind.BANDCAMP_ACCOUNT)),
    }
    return ArtistCandidate(
        name=artist.name,
        disambiguation=artist.disambiguation or None,
        type=ARTIST_TYPES.get(artist.type) if artist.type is not None else None,
        country=artist.country,
        begin=artist.life_span.begin,
        end=artist.life_span.end,
        ids=ids,
        url=page("artist", artist.id),
    )


def label_candidate(label: models.Label) -> LabelCandidate:
    """Describe a label with the identifiers of its URL relations."""
    ids = {
        IdKind.MUSICBRAINZ_LABEL: label.id,
        **url_ids(label.relations, (IdKind.DISCOGS_LABEL, IdKind.BANDCAMP_ACCOUNT)),
    }
    return LabelCandidate(
        name=label.name,
        disambiguation=label.disambiguation or None,
        country=label.country,
        begin=label.life_span.begin,
        end=label.life_span.end,
        ids=ids,
        url=page("label", label.id),
    )
