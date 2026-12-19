import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from uyedig.core import (
    Artwork,
    ArtworkKind,
    EntityKind,
    Hints,
    IdKind,
    Link,
    LinkTarget,
    LookupContext,
    Partial,
    Provenance,
    Query,
    RecordCandidate,
    RecordKey,
    Scope,
    Tag,
    TagKind,
    Verdict,
    compare,
    match_rank,
    year_of,
)
from uyedig.sources.adapters.itunes.models import Item
from uyedig.sources.services import recognize

SOURCE = "itunes"
API = "https://itunes.apple.com/"
SERVICE = "apple_music"
SEARCH_LIMIT = "25"

# Square size requested without a minimum; Apple serves the original when it is smaller.
ARTWORK_SIZE = 3000
THUMBNAIL_SIZE = 600

# Size segment of an artwork URL, such as '100x100bb.jpg'; any size can be requested.
_ARTWORK_SEGMENT = re.compile(r"/\d+x\d+bb(\.\w+)$")


def clean_url(url: str, *, album: bool = False) -> str:
    """Drop the affiliate parameter iTunes adds, and for an album link the track parameter."""
    dropped = {"uo", "i"} if album else {"uo"}
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k not in dropped]
    return urlunsplit(parts._replace(query=urlencode(query)))


def _hints(item: Item) -> Hints:
    year = year_of(item.release_date)
    if item.kind is not EntityKind.TRACK:
        return Hints(year=year)
    return Hints(
        albums=(item.collection_name,) if item.collection_name else (),
        year=year,
        duration=item.track_time_millis / 1000 if item.track_time_millis else None,
    )


def pick(reference: RecordKey, items: list[Item]) -> Item | None:
    """Return the matching item that fits the hints best, the earliest of equal ones."""
    matching = []
    for item in items:
        key = RecordKey(item.artist_name, item.title, item.kind, hints=_hints(item))
        if item.kind is reference.kind and compare(reference, key).verdict is Verdict.MATCH:
            matching.append((match_rank(reference, key), item))

    matching.sort(key=lambda match: match[1].release_date or "9999")
    return max(matching, key=lambda match: match[0], default=((), None))[1]


def artwork(item: Item, sources: list[Provenance], min_size: int | None) -> list[Artwork]:
    """Cover of the item's album, rendered at `min_size` or else at the largest size."""
    match = _ARTWORK_SEGMENT.search(item.artwork_url or "")
    if item.artwork_url is None or match is None:
        return []
    size = min_size or ARTWORK_SIZE
    prefix, extension = item.artwork_url[: match.start()], match.group(1)
    return [
        Artwork(
            kind=ArtworkKind.FRONT,
            url=f"{prefix}/{size}x{size}bb{extension}",
            thumbnail_url=f"{prefix}/{THUMBNAIL_SIZE}x{THUMBNAIL_SIZE}bb{extension}",
            scope=Scope.RELEASE,
            sources=sources,
        ),
    ]


def partial(item: Item, min_size: int | None = None) -> Partial:
    """Describe a track or album with its store, album, artist and preview links."""
    kind = item.kind or EntityKind.TRACK
    if kind is EntityKind.TRACK:
        own_url, own_id, target = item.track_view_url, item.track_id, LinkTarget.TRACK
    else:
        own_url, own_id, target = item.collection_view_url, item.collection_id, LinkTarget.ALBUM

    url = clean_url(own_url) if own_url else None
    sources = [Provenance(source=SOURCE, url=url)]

    links = []
    if url is not None:
        links.append(
            Link(
                service=SERVICE,
                url=url,
                target=target,
                preview_url=item.preview_url,
                sources=sources,
            ),
        )
    if kind is EntityKind.TRACK and item.collection_view_url:
        album_url = clean_url(item.collection_view_url, album=True)
        links.append(Link(service=SERVICE, url=album_url, target=LinkTarget.ALBUM, sources=sources))
    if item.artist_view_url:
        artist_url = clean_url(item.artist_view_url)
        links.append(
            Link(service=SERVICE, url=artist_url, target=LinkTarget.ARTIST, sources=sources),
        )

    tags = []
    if item.primary_genre_name:
        tags.append(
            Tag(
                name=item.primary_genre_name,
                kind=TagKind.GENRE,
                scope=Scope.RELEASE,
                sources=sources,
            ),
        )

    return Partial(
        source=SOURCE,
        candidate=RecordCandidate(
            kind=kind,
            artist=item.artist_name,
            title=item.title,
            date=item.release_date[:10] if item.release_date else None,
            ids={IdKind.APPLE_MUSIC: str(own_id)} if own_id is not None else {},
            url=url,
        ),
        tags=tags,
        links=links,
        artwork=artwork(item, sources, min_size),
    )


def linked_id(query: Query, context: LookupContext) -> str | None:
    """Apple Music ID of the record from a link an earlier source curated, such as MusicBrainz."""
    kind = query.kind or context.identity.kind
    for url in context.urls(SERVICE):
        url_kind, ids = recognize(url)
        if url_kind is kind and IdKind.APPLE_MUSIC in ids:
            return ids[IdKind.APPLE_MUSIC]
    return None
