import contextlib
import logging
import re
from urllib.parse import urlsplit

from selectolax.lexbor import LexborHTMLParser

from uyedig.core import (
    Artwork,
    ArtworkKind,
    Credit,
    Entity,
    EntityKind,
    EntityType,
    Partial,
    Provenance,
    Rating,
    RecordCandidate,
    RecordKey,
    Relation,
    RelationKind,
    ReviewLink,
    Scope,
    SourceError,
    Tag,
    TagKind,
    Text,
    TextKind,
    TraceEvent,
    trace,
)
from uyedig.sources._html import attribute, parse_html, text_of
from uyedig.sources._search import SearchHit

logger = logging.getLogger(__name__)

SOURCE = "allmusic"

# Body text kept in the journal when a page cannot be read.
_SNIPPET_CHARS = 300


def search_hits(content: bytes, url: str) -> list[SearchHit]:
    """Read matching records in search results."""
    page = parse_html(content)
    kind = EntityKind.TRACK if "/songs/" in urlsplit(url).path else EntityKind.ALBUM
    found = []
    for row in page.css(".search-results li, .search-results .result, div.album, div.song"):
        link = row.css_first("a.title, .title a, h4 a")
        title = text_of(link)
        artist = text_of(row.css_first(".artist, .artists"))
        href = attribute(link, "href")
        if title and artist and href:
            found.append(
                SearchHit(
                    url=href,
                    key=RecordKey(artist=artist, title=title, kind=kind),
                ),
            )
    return found


def _record_identity(page: LexborHTMLParser, url: str) -> tuple[str, str]:
    headline = page.css_first("h1#albumTitle")
    if headline is not None:
        title = text_of(headline.css_first(".albumTitleText"))
        artist = text_of(headline.css_first("#albumArtists"))
    else:
        title = text_of(page.css_first(".albumTitleText")) or text_of(
            page.css_first("h1.album-title, h1.song-title, h1"),
        )
        artist = text_of(
            page.css_first("#albumArtists, .album-artist, .song-artist, .artist-name"),
        )
    if not title or not artist:
        body = text_of(page.css_first("body")) or ""
        trace(
            logger,
            TraceEvent.PARSE_UNRECOGNIZED,
            url=url,
            title=text_of(page.css_first("title")),
            snippet=body[:_SNIPPET_CHARS],
        )
        raise SourceError("the AllMusic page names no record", url=url)
    return artist, title


def check_page(content: bytes, url: str) -> None:
    """Reject incomplete record pages before caching."""
    _record_identity(parse_html(content), url)


def _artwork(page: LexborHTMLParser, provenance: Provenance) -> list[Artwork]:
    """Read the album's own front image from AllMusic's release CDN."""
    image = attribute(page.css_first('meta[property="og:image"]'), "content")
    if image is None:
        return []
    if not re.fullmatch(
        r"https://fastly-s3\.allmusic\.com/"
        r"(?:release/mr[0-9]+/front/[0-9]+/[^/?#]+|release-covers/[0-9]+(?:/[0-9]+)+\.jpg)",
        image,
    ):
        return []
    return [
        Artwork(kind=ArtworkKind.FRONT, scope=Scope.RELEASE_GROUP, url=image, sources=[provenance])
    ]


def page_partial(content: bytes, url: str) -> Partial:
    """Read the record's AllMusic page."""
    page = parse_html(content)
    artist, title = _record_identity(page, url)
    kind = EntityKind.TRACK if "/song/" in urlsplit(url).path else EntityKind.ALBUM
    scope = Scope.RECORDING if kind is EntityKind.TRACK else Scope.RELEASE_GROUP
    provenance = Provenance(source=SOURCE, url=url)
    review = page.css_first("#review") or page.css_first(
        ".album-review, .song-review, .review",
    )
    paragraphs = review.css("p") if review is not None else []
    body = "\n\n".join(value for node in paragraphs if (value := text_of(node)))
    critic = text_of(
        page.css_first(
            "#review .editorialAuthorLink, .review .author, .review-author, .review-byline",
        ),
    )
    score_node = page.css_first(".allmusicRating, .allmusic-rating, .rating-allmusic")
    score = attribute(score_node, "data-rating") or attribute(score_node, "aria-label")
    if not score and score_node is not None:
        match = re.search(r"\bratingAllmusic(\d+)\b", attribute(score_node, "class") or "")
        if match is not None:
            score = str(int(match[1]) / 2)
    rating = None
    if score:
        with contextlib.suppress(ValueError):
            rating = Rating(value=float(score.split()[0]), scale=5)
    texts = (
        [
            Text(
                kind=TextKind.REVIEW,
                body=body,
                author=critic,
                publication="AllMusic",
                rating=rating,
                scope=scope,
                sources=[provenance],
            ),
        ]
        if body or rating
        else []
    )
    tags: list[Tag] = []
    for selector, tag_kind in (
        (".styles a", TagKind.STYLE),
        ('.moodColumn a[href*="/mood/"], .moods a', TagKind.MOOD),
        ('.themeColumn a[href*="/theme/"], .themes a', TagKind.THEME),
    ):
        tags.extend(
            Tag(name=name, kind=tag_kind, scope=scope, sources=[provenance])
            for node in page.css(selector)
            if (name := text_of(node))
        )
    people = [
        Credit(role=role, name=name, scope=scope, sources=[provenance])
        for row in page.css(".credits .credit, .credits tr")
        if (name := text_of(row.css_first(".name, td.singleCredit .artist a, td:first-child")))
        and (role := text_of(row.css_first(".role, .artistCredits, td:last-child")))
    ]
    relations = [
        Relation(
            kind=RelationKind.SIMILAR,
            target=Entity(type=EntityType.RELEASE, name=name, url=attribute(node, "href")),
            scope=scope,
            sources=[provenance],
        )
        for node in page.css(".similar-albums a.title")
        if (name := text_of(node))
    ]
    return Partial(
        source=SOURCE,
        candidate=RecordCandidate(kind=kind, artist=artist, title=title, url=url),
        texts=texts,
        tags=tags,
        credits=people,
        relations=relations,
        artwork=_artwork(page, provenance) if urlsplit(url).path.startswith("/album/") else [],
        review_links=[ReviewLink(publication="AllMusic", url=url, sources=[provenance])],
    )
