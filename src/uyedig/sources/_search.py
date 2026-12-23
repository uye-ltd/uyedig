import contextlib
import logging
from abc import abstractmethod
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from uyedig.core import (
    VARIOUS_ARTISTS,
    AlbumQuery,
    ArtistIdentity,
    ArtistQuery,
    Entity,
    EntityKind,
    EntityType,
    HintRank,
    IdKind,
    LabelIdentity,
    LabelQuery,
    LookupContext,
    Lookups,
    NameKey,
    NotFoundError,
    Partial,
    Provenance,
    Query,
    Rating,
    RecordCandidate,
    RecordIdentity,
    RecordKey,
    Relation,
    RelationKind,
    Scope,
    Text,
    TextKind,
    TraceEvent,
    TrackQuery,
    Verdict,
    best_hint_rank,
    compare,
    is_various,
    match_rank,
    query_hints,
    trace,
)
from uyedig.sources._adapter import HttpAdapter
from uyedig.sources._html import Document, attribute, parse_html, text_of
from uyedig.sources._http import HttpClient, Profile
from uyedig.sources.services import recognize

# Search results listed in a `search.pick` or `search.ranked` event.
TRACED_HITS = 25

logger = logging.getLogger(__name__)


def search_key(query: Query, context: LookupContext) -> RecordKey | None:
    """Return what to search for: the query text, or what an earlier pass found for a URL query.

    The key carries the hints of an album query either way.
    """
    kind = query.kind or context.identity.kind
    if isinstance(query, TrackQuery | AlbumQuery) and query.artist and query.title:
        return RecordKey(
            artist=_artist_to_search(query.artist, kind),
            title=query.title,
            kind=kind,
            hints=query_hints(query),
        )
    identity = context.identity
    if (
        not isinstance(identity, RecordIdentity)
        or identity.artist is None
        or identity.title is None
    ):
        return None
    return RecordKey(
        artist=_artist_to_search(identity.artist.value, kind),
        title=identity.title.value,
        kind=kind,
        version=identity.version,
        hints=query_hints(query),
    )


def _artist_to_search(artist: str, kind: EntityKind | None) -> str:
    """Name an album's various-artists credit the way sources do; a track keeps its artist."""
    return VARIOUS_ARTISTS if kind is EntityKind.ALBUM and is_various(artist) else artist


def name_key(query: Query, context: LookupContext) -> NameKey | None:
    """Return the artist or label to look for, with the identifiers known so far.

    The name is the query's, else the one an earlier pass found for a URL query.
    """
    if not isinstance(query, ArtistQuery | LabelQuery):
        return None
    ids: dict[IdKind, str] = {}
    name = query.name
    identity = context.identity
    if isinstance(identity, ArtistIdentity | LabelIdentity) and identity.kind is query.kind:
        for external in identity.external_ids:
            ids.setdefault(external.kind, external.value)
        if name is None and identity.name is not None:
            name = identity.name.value
    ids |= query.ids
    return None if name is None else NameKey(name=name, kind=query.kind, ids=ids)


@dataclass(frozen=True, slots=True)
class SearchHit:
    """One search result: its page and the record it lists."""

    url: str
    key: RecordKey


def pick_hit(reference: RecordKey, hits: Iterable[SearchHit]) -> SearchHit | None:
    """Return the hit of the record, else of another version of it, that fits the hints best.

    Among equally fitting hits the first one wins. The merge turns another version
    into a relation and a version discrepancy.
    """
    seen: list[dict[str, object]] = []
    best: dict[Verdict, tuple[HintRank, SearchHit]] = {}
    highest = (*best_hint_rank(reference.hints), 1)
    for hit in hits:
        verdict = compare(reference, hit.key).verdict
        rank = match_rank(reference, hit.key)
        entry: dict[str, object] = {
            "url": hit.url,
            "artist": hit.key.artist,
            "title": hit.key.title,
            "verdict": verdict,
        }
        seen.append(entry | ({"hint_rank": list(rank)} if reference.hints else {}))
        if verdict not in best or rank > best[verdict][0]:
            best[verdict] = rank, hit
        if verdict is Verdict.MATCH and rank == highest:
            break
    found = best.get(Verdict.MATCH) or best.get(Verdict.OTHER_VERSION)
    picked = None if found is None else found[1]

    trace(
        logger,
        TraceEvent.SEARCH_PICK,
        reference=reference.describe(),
        hits=seen[:TRACED_HITS],
        compared=len(seen),
        picked=None if picked is None else picked.url,
    )
    return picked


def track_on_release(
    release: RecordCandidate,
    tracks: Iterable[tuple[str, str]],
    reference: RecordKey,
    provenance: Provenance,
) -> tuple[RecordCandidate, Relation]:
    """Describe the queried track by its entry on a release page and relate it to the release."""
    for artist, title in tracks:
        listed = RecordKey(artist=artist, title=title, kind=EntityKind.TRACK)
        if compare(reference, listed).verdict is not Verdict.NO_MATCH:
            break
    else:
        raise NotFoundError("the release does not list the track", url=provenance.url)
    track = release.model_copy(update={"kind": EntityKind.TRACK, "artist": artist, "title": title})
    relation = Relation(
        kind=RelationKind.APPEARS_ON,
        scope=Scope.RELEASE,
        target=Entity(
            type=EntityType.RELEASE,
            name=release.title,
            artist=release.artist,
            date=release.date,
            url=release.url,
        ),
        sources=[provenance],
    )
    return track, relation


class SearchPageAdapter(HttpAdapter):
    """Base for HTML sources that search, pick a result through the matching gate, read its page.

    The page comes from the query URL, a link an earlier pass found, or a search, in that order.
    """

    profile = Profile.BROWSER

    # Whether a release page serves a track query, because its listing holds the track.
    track_on_release_page = False
    record_page_check: Callable[[bytes, str], None] | None = None

    @property
    def search_client(self) -> HttpClient:
        """Client used for search; sources with JSON feeds may override it."""
        return self.client

    @property
    def lookups(self) -> Lookups:
        """Track, album, and unresolved queries share one search, told apart by the search key."""
        return Lookups(track=self.find, album=self.find, unresolved=self.find)

    async def find(self, query: Query, context: LookupContext) -> Partial:
        """Find the record's page and read it."""
        key = search_key(query, context)
        url = await self._page_url(query, context, key)
        response = await self.client.get_page(url, self.record_page_check)
        return self.read_page(response.content, response.url, key)

    async def _page_url(self, query: Query, context: LookupContext, key: RecordKey | None) -> str:
        if query.url is not None and self.resolves(query):
            return query.url
        if self.service is not None and (known := self._openable(query, context)):
            return known[0]
        if key is None:
            raise NotFoundError("neither the query nor earlier sources name the record")
        url = await self.search(key)
        if url is None:
            raise NotFoundError(f"no matching {self.name} record")
        return url

    def _openable(self, query: Query, context: LookupContext) -> list[str]:
        """Return the known links of the service that open the kind of record asked for."""
        wanted = query.kind or context.identity.kind
        urls = context.urls(self.service or "")
        if wanted is None:
            return urls
        opens = {wanted}
        if wanted is EntityKind.TRACK and self.track_on_release_page:
            opens.add(EntityKind.ALBUM)
        return [url for url in urls if (kind := recognize(url)[0]) is None or kind in opens]

    async def search(self, key: RecordKey) -> str | None:
        """Search the source and return the page of the record, if a result matches."""
        url, params = self.search_request(key)
        response = await self.search_client.get(url, params=params)
        hit = pick_hit(key, self.search_hits(response.content, response.url))
        return None if hit is None else urljoin(response.url, hit.url)

    @abstractmethod
    def search_request(self, key: RecordKey) -> tuple[str, Mapping[str, str]]:
        """URL and query parameters of the search for a record."""

    @abstractmethod
    def search_hits(self, content: bytes, url: str) -> list[SearchHit]:
        """Read the results of a search page; their URLs may be relative to it."""

    @abstractmethod
    def read_page(self, content: bytes, url: str, key: RecordKey | None) -> Partial:
        """Read the facts of the record's page."""


def on_domain(url: str, domain: str) -> bool:
    """Whether the URL's host is the domain or one of its subdomains."""
    host = (urlsplit(url).hostname or "").lower()
    return host == domain or host.endswith(f".{domain}")


def meta_rating(page: Document, scale: int) -> Rating | None:
    """Read the score a review page states in its `ratingValue` metadata."""
    score = attribute(page.css_first("[itemprop='ratingValue']"), "content")
    if score:
        with contextlib.suppress(ValueError):
            return Rating(value=float(score), scale=scale)
    return None


@dataclass(frozen=True, slots=True)
class ReviewSite:
    """What tells one publication's review pages from another's."""

    domain: str
    publication: str
    source: str
    # The paragraphs of a review.
    selector: str
    # The reviewed artist and title, and the score.
    identity: Callable[[Document], tuple[str | None, str | None]]
    rating: Callable[[Document], Rating | None]


def read_review(
    site: ReviewSite,
    content: bytes,
    url: str,
    key: RecordKey,
) -> tuple[RecordCandidate, Text] | None:
    """Read the review on a page; None unless it reviews the record and has a text."""
    if not on_domain(url, site.domain):
        return None
    page = parse_html(content)
    artist, title = site.identity(page)
    if not title or not artist:
        return None
    found = RecordCandidate(kind=key.kind, artist=artist, title=title, url=url)
    found_key = RecordKey(artist=artist, title=title, kind=key.kind)
    if compare(key, found_key).verdict is not Verdict.MATCH:
        return None
    body = "\n\n".join(value for node in page.css(site.selector) if (value := text_of(node)))
    if not body:
        return None
    author = text_of(
        page.css_first(
            "[rel='author'], [itemprop='author'], .byline a, "
            "[class*='author'], .contributor-bylines a",
        ),
    )
    return found, Text(
        kind=TextKind.REVIEW,
        body=body,
        author=author,
        publication=site.publication,
        rating=site.rating(page),
        scope=Scope.RELEASE_GROUP if key.kind is EntityKind.ALBUM else Scope.RECORDING,
        sources=[Provenance(source=site.source, url=url)],
    )


class ReviewAdapter(HttpAdapter):
    """Base for publications whose reviews an earlier pass linked or a search by name finds."""

    profile = Profile.BROWSER

    # Name of the publication in error messages.
    publication: str
    # Whether a URL is one of the publication's review pages.
    review_page: Callable[[str], bool]
    # Read a review page; None when it does not review the record.
    parse_review: Callable[[bytes, str, RecordKey], tuple[RecordCandidate, Text] | None]

    @property
    def lookups(self) -> Lookups:
        """Reviews of tracks and albums."""
        return Lookups(track=self.find, album=self.find)

    async def find(self, query: Query, context: LookupContext) -> Partial:
        """Read the reviews an earlier pass linked, else search the publication."""
        key = search_key(query, context)
        if key is None:
            raise NotFoundError(f"no record identity for {self.publication} reviews")
        links = [link.url for link in context.review_links if self.review_page(link.url)]
        failed: list[Exception] = []
        texts: list[Text] = []
        candidate = None
        if not links:
            url = await self.secondary(self._search(key), None, failed)
            links = [url] if url is not None else []
        for url in dict.fromkeys(links):
            review = await self.secondary(self._review(url, key), None, failed)
            if review is None:
                continue
            candidate, text = review
            texts.append(text)
        if not texts:
            message = f"no matching accessible {self.publication} reviews"
            raise failed[0] if failed else NotFoundError(message)
        return Partial(
            source=self.name, candidate=candidate, texts=texts, errors=self.errors(failed)
        )

    async def _review(self, url: str, key: RecordKey) -> tuple[RecordCandidate, Text] | None:
        response = await self.client.get(url)
        return self.parse_review(response.content, response.url, key)

    @abstractmethod
    async def _search(self, key: RecordKey) -> str | None:
        """Return the review page a search for the record finds, if any."""
