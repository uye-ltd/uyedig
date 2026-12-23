import contextlib
import json
import re

from uyedig.core import (
    EntityKind,
    Rating,
    RecordCandidate,
    RecordKey,
    Text,
)
from uyedig.sources._html import Document, text_of
from uyedig.sources._search import ReviewSite, SearchHit, meta_rating, on_domain, read_review

MAX_SCORE = 10
PUBLICATION = "The Quietus"
DOMAIN = "thequietus.com"

# The Quietus' search form runs an Algolia instant-search app in the reader's browser;
# every page publishes the backend's application ID and public search-only key
# (the wp-search-with-algolia plugin), and the backend answers the same queries
# directly. Observed 2026-12-14; the key searches, and nothing else.
APP_ID = "5BA25IQHLM"
SEARCH_KEY = "a9c332cde880017f8b705a4ff2556be0"
SEARCH = f"https://{APP_ID.lower()}-dsn.algolia.net/1/indexes/wp_searchable_posts/query"
HITS_PER_PAGE = 15

# The paragraphs of a review, in the site's own layouts.
SELECTOR = ".article-content p, .entry-content p, article p"

# A Quietus headline names its record as "<kicker>: <artist>'s <title>".
_HEADLINE = re.compile(r"([^:]+?)[\u2019']s (.+)$")


def review_page(url: str) -> bool:
    """Whether the URL is a Quietus page this source reads."""
    return on_domain(url, DOMAIN)


def headline(title: str) -> tuple[str | None, str]:
    """Split a Quietus headline into the reviewed artist and the record's title."""
    match = _HEADLINE.search(title)
    if match is None:
        return None, title
    return match[1].strip(), match[2].strip()


def search_hits(feed: bytes) -> list[SearchHit]:
    """Records of the search feed, named the way the review pages name them."""
    hits = []
    with contextlib.suppress(ValueError, TypeError):
        rows = json.loads(feed).get("hits", [])
        for row in rows if isinstance(rows, list) else ():
            permalink, title = row.get("permalink"), row.get("post_title")
            if not (isinstance(permalink, str) and isinstance(title, str) and title):
                continue
            artist, record = headline(title)
            if artist is None:
                continue
            hits.append(
                SearchHit(
                    url=permalink, key=RecordKey(artist=artist, title=record, kind=EntityKind.ALBUM)
                ),
            )
    return hits


def _identity(page: Document) -> tuple[str | None, str | None]:
    title = text_of(page.css_first("[itemprop='name'], h1"))
    artist = text_of(page.css_first("[itemprop='byArtist'], .artist-links, .artist"))
    if title:
        headline_artist, headline_title = headline(title)
        if headline_artist is not None:
            artist, title = headline_artist, headline_title
    return artist, title


def _rating(page: Document) -> Rating | None:
    return meta_rating(page, MAX_SCORE)


SITE = ReviewSite(
    domain=DOMAIN,
    publication=PUBLICATION,
    source="quietus",
    selector=SELECTOR,
    identity=_identity,
    rating=_rating,
)


def review(content: bytes, url: str, key: RecordKey) -> tuple[RecordCandidate, Text] | None:
    """Read the reviewed record and the review text of a Quietus page."""
    return read_review(SITE, content, url, key)
