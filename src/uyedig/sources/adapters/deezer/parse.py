import json
import re
from collections.abc import Sequence
from typing import cast
from urllib.parse import urlsplit

from pydantic import ValidationError

from uyedig.core import (
    Artwork,
    ArtworkKind,
    CandidateLabel,
    EntityKind,
    Hints,
    IdKind,
    Link,
    LinkTarget,
    NotFoundError,
    Partial,
    Provenance,
    RecordCandidate,
    RecordKey,
    ReleaseType,
    Scope,
    SourceError,
    Tag,
    TagKind,
    Verdict,
    compare,
    fitting_size,
    match_rank,
    year_of,
)
from uyedig.sources._html import json_ld, parse_html
from uyedig.sources.adapters.deezer.models import (
    Album,
    Covers,
    ErrorBody,
    Genres,
    Named,
    Track,
)

SITE = "https://www.deezer.com"
API = "https://api.deezer.com"
SOURCE = "deezer"

# Release types by the API's record type.
_RELEASE_TYPES = {
    "album": (ReleaseType.ALBUM,),
    "ep": (ReleaseType.EP,),
    "single": (ReleaseType.SINGLE,),
    "compile": (ReleaseType.COMPILATION,),
    "compilation": (ReleaseType.COMPILATION,),
}
_STATE = re.compile(r"window\.__DZR_APP_STATE__\s*=\s*")
PATH = re.compile(r"^/(?:[a-z]{2}/)?(album|track)/(\d+)(?:/|$)")
MAX_CANDIDATES = 10


def artwork(covers: Covers, sources: list[Provenance], min_size: int | None) -> list[Artwork]:
    """Album cover at the smallest rendition that reaches `min_size`, else the largest."""
    offered = ((250, covers.cover_medium), (500, covers.cover_big), (1000, covers.cover_xl))
    renditions = {size: url for size, url in offered if url}
    if not renditions:
        return []
    size = fitting_size(renditions, min_size) or max(renditions)
    return [
        Artwork(
            kind=ArtworkKind.FRONT,
            url=renditions[size],
            width=size,
            height=size,
            thumbnail_url=covers.cover_medium,
            scope=Scope.RELEASE,
            sources=sources,
        ),
    ]


def track_partial(track: Track, min_size: int | None = None) -> Partial:
    """Describe a track with its Deezer, album and artist links."""
    sources = [Provenance(source=SOURCE, url=track.link)]

    links = []
    if track.link:
        links.append(
            Link(
                service="deezer",
                url=track.link,
                target=LinkTarget.TRACK,
                preview_url=track.preview or None,
                sources=sources,
            ),
        )
    if track.album is not None and track.album.link:
        links.append(
            Link(service="deezer", url=track.album.link, target=LinkTarget.ALBUM, sources=sources),
        )
    if track.artist.link:
        links.append(
            Link(
                service="deezer",
                url=track.artist.link,
                target=LinkTarget.ARTIST,
                sources=sources,
            ),
        )

    return Partial(
        source=SOURCE,
        candidate=RecordCandidate(
            kind=EntityKind.TRACK,
            artist=track.artist.name or "",
            title=track.title,
            date=track.release_date,
            isrcs=[track.isrc] if track.isrc else [],
            ids={IdKind.DEEZER: str(track.id)},
            url=track.link,
        ),
        links=links,
        artwork=artwork(track.album, sources, min_size) if track.album is not None else [],
    )


def album_partial(album: Album, min_size: int | None = None) -> Partial:
    """Describe an album with its label, barcode, genres and links."""
    sources = [Provenance(source=SOURCE, url=album.link)]

    links = []
    if album.link:
        links.append(
            Link(service="deezer", url=album.link, target=LinkTarget.ALBUM, sources=sources),
        )
    if album.artist.link:
        links.append(
            Link(
                service="deezer",
                url=album.artist.link,
                target=LinkTarget.ARTIST,
                sources=sources,
            ),
        )

    tags = [
        Tag(name=genre.name, kind=TagKind.GENRE, scope=Scope.RELEASE, sources=sources)
        for genre in album.genres.data
        if genre.name
    ]

    return Partial(
        source=SOURCE,
        candidate=RecordCandidate(
            kind=EntityKind.ALBUM,
            artist=album.artist.name or "",
            title=album.title,
            date=album.release_date,
            labels=[CandidateLabel(name=album.label)] if album.label else [],
            upcs=[album.upc] if album.upc else [],
            ids={IdKind.DEEZER: str(album.id)},
            url=album.link,
        ),
        tags=tags,
        links=links,
        artwork=artwork(album, sources, min_size),
    )


def matches(reference: RecordKey, artist: str | None, title: str, kind: EntityKind) -> bool:
    """Whether a listed record is the one searched for."""
    candidate = RecordKey(artist or "", title, kind)
    return compare(reference, candidate).verdict is Verdict.MATCH


def pick(
    reference: RecordKey,
    items: Sequence[Track | Album],
    kind: EntityKind,
) -> Track | Album | None:
    """Return the search result of the record that fits the hints best, else the first one."""
    matching = [
        (match_rank(reference, RecordKey("", item.title, kind, hints=_hints(item))), item)
        for item in items[:MAX_CANDIDATES]
        if matches(reference, item.artist.name, item.title, kind)
    ]
    return max(matching, key=lambda match: match[0], default=((), None))[1]


def _hints(item: Track | Album) -> Hints:
    if not isinstance(item, Album):
        title = item.album.title if item.album is not None else None
        return Hints(
            albums=(title,) if title else (),
            year=year_of(item.release_date),
            duration=item.duration or None,
        )
    return Hints(release_types=_RELEASE_TYPES.get(item.record_type or "", ()))


def api_error(content: bytes, url: str | None = None) -> None:
    """Raise for an API body that reports an error instead of data.

    `DataException` is the API's honest answer that it knows no such record; any other
    error type is a failure of the source.
    """
    try:
        body = ErrorBody.model_validate_json(content)
    except ValidationError:
        raise SourceError("invalid Deezer API response", url=url) from None
    if body.error is None:
        return
    if body.error.type == "DataException":
        raise NotFoundError(f"Deezer API has no data: {body.error.message}", url=url)
    raise SourceError(f"Deezer API error: {body.error.message}", url=url)


def with_album_link(track: Track) -> Track:
    """Give an API track's album reference the link its answer omits."""
    if track.album is None or track.album.id is None or track.album.link is not None:
        return track
    album = track.album.model_copy(update={"link": f"{SITE}/album/{track.album.id}"})
    return track.model_copy(update={"album": album})


def page_data(content: bytes, kind: EntityKind) -> dict[str, object] | None:
    """Read the album or track state embedded in a Deezer page."""
    document = parse_html(content)
    for script in document.css("script"):
        text = script.text()
        if marker := _STATE.search(text):
            try:
                state, _ = json.JSONDecoder().raw_decode(text[marker.end() :].lstrip())
            except ValueError:
                continue
            if isinstance(state, dict) and isinstance(state.get("DATA"), dict):
                return cast(dict[str, object], state["DATA"])
    schema = "MusicAlbum" if kind is EntityKind.ALBUM else "MusicRecording"
    return next(iter(json_ld(document, schema)), None)


def record_data(content: bytes, url: str, kind: EntityKind) -> tuple[str, dict[str, object]]:
    """Read the id and state of a record page; raise when it is not a page of that record."""
    match = PATH.match(urlsplit(url).path)
    if match is None or match.group(1) != kind.value:
        raise NotFoundError("Deezer page has the wrong record kind", url=url)
    data = page_data(content, kind)
    if data is None:
        raise SourceError("Deezer page has no record data", url=url)
    return match.group(2), data


def _value(data: dict[str, object], *names: str) -> str | None:
    for name in names:
        value = data.get(name)
        if isinstance(value, (str, int)) and str(value):
            return str(value)
    return None


def _artist(data: dict[str, object]) -> Named:
    raw = data.get("byArtist")
    artist = raw if isinstance(raw, dict) else {}
    artist_id = _value(data, "ART_ID")
    return Named(
        name=_value(data, "ART_NAME") or _value(artist, "name"),
        link=f"{SITE}/artist/{artist_id}" if artist_id else None,
    )


def album_from_state(data: dict[str, object], item_id: str, url: str) -> Album:
    """Build an album from the page state."""
    genres = data.get("GENRES")
    genre_items = genres.get("data", []) if isinstance(genres, dict) else []
    names = [Named(name=item.get("name")) for item in genre_items if isinstance(item, dict)]
    return Album(
        id=int(item_id),
        title=_value(data, "ALB_TITLE", "name") or "",
        upc=_value(data, "UPC"),
        link=url,
        label=_value(data, "LABEL_NAME"),
        release_date=_value(data, "DIGITAL_RELEASE_DATE", "datePublished"),
        artist=_artist(data),
        genres=Genres(data=names),
    )


def track_from_state(data: dict[str, object], item_id: str, url: str) -> Track:
    """Build a track from the page state."""
    album_id = _value(data, "ALB_ID")
    return Track(
        id=int(item_id),
        title=_value(data, "SNG_TITLE", "name") or "",
        isrc=_value(data, "ISRC"),
        link=url,
        release_date=_value(data, "DIGITAL_RELEASE_DATE", "datePublished"),
        artist=_artist(data),
        album=Named(
            id=int(album_id) if album_id and album_id.isdigit() else None,
            title=_value(data, "ALB_TITLE"),
            link=f"{SITE}/album/{album_id}" if album_id else None,
        )
        if album_id
        else None,
    )
