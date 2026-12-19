from collections.abc import Awaitable, Callable, Mapping
from urllib.parse import quote, urljoin, urlsplit

from pydantic import ValidationError

from uyedig.core import (
    Capability,
    EntityKind,
    IdKind,
    LookupContext,
    Lookups,
    NotFoundError,
    Partial,
    Pass,
    Query,
    RecordCandidate,
    RecordIdentity,
    RecordKey,
    SourceError,
    SourceGroup,
)
from uyedig.sources._adapter import HttpAdapter
from uyedig.sources._html import parse_html
from uyedig.sources._http import HttpClient, Profile
from uyedig.sources._search import search_key
from uyedig.sources.adapters.deezer import models, parse


def _upcs(context: LookupContext) -> list[str]:
    """UPCs of the album identity earlier passes established."""
    identity = context.identity
    if isinstance(identity, RecordIdentity):
        return [upc.value for upc in identity.upcs]
    return []


class DeezerAdapter(HttpAdapter):
    """Deezer identity and listening links from its public API, its pages as a fallback."""

    name = parse.SOURCE
    pass_ = Pass.ENRICH
    group = SourceGroup.CORE
    service = "deezer"
    capabilities = frozenset(
        {
            Capability.IDENTITY,
            Capability.LINKS,
            Capability.PREVIEWS,
            Capability.TAGS,
            Capability.ARTWORK,
        },
    )
    additional_profiles = (Profile.BROWSER,)

    def headers(self) -> Mapping[str, str]:
        """Ask for English names; the API else localizes them by IP ('Verschiedene Interpreten')."""
        return {"accept-language": "en"}

    def resolves(self, query: Query) -> bool:
        """Deezer URLs."""
        return IdKind.DEEZER in query.ids

    @property
    def page_client(self) -> HttpClient:
        """Read Deezer pages with browser headers when the API cannot answer."""
        return self.client_for("page", Profile.BROWSER)

    @property
    def lookups(self) -> Lookups:
        """Tracks and albums; the record a query URL names tells which."""
        return Lookups(track=self.find, album=self.find, unresolved=self.find)

    async def find(self, query: Query, context: LookupContext) -> Partial:
        """Find the record through the Deezer API, its pages when the API fails."""
        key = search_key(query, context)
        kind = (key.kind if key is not None else None) or query.kind or EntityKind.TRACK
        url = self._query_url(query) or self._known_link(context, kind)
        partial = await self._api(key, context, kind, url)
        if partial is not None:
            return partial
        if url is not None:
            return await self._page(url, kind)
        if key is None:
            raise NotFoundError("neither the query nor earlier sources name the record")
        return await self._search(key, kind)

    def _query_url(self, query: Query) -> str | None:
        """The query's URL when it is a Deezer page."""
        return query.url if query.url is not None and self.resolves(query) else None

    def _known_link(self, context: LookupContext, kind: EntityKind) -> str | None:
        """Deezer link of the requested kind that an earlier source found."""
        return next(
            (
                url
                for url in context.urls(parse.SOURCE)
                if (match := parse.PATH.match(urlsplit(url).path)) is not None
                and match.group(1) == kind.value
            ),
            None,
        )

    async def _api(
        self,
        key: RecordKey | None,
        context: LookupContext,
        kind: EntityKind,
        url: str | None,
    ) -> Partial | None:
        """Find the record through the API; None defers the lookup to the pages.

        An honest 'no data' raises `NotFoundError`. A failed step, or a body that does not
        validate, defers to the pages instead.
        """
        size = context.artwork_min_size
        try:
            if url is not None:
                return await self._api_by_url(url, kind, size)
            if (partial := await self._by_code(context, kind)) is not None:
                return partial
            if key is None:
                raise NotFoundError("neither the query nor earlier sources name the record")
            return await self._api_search(key, kind, size)
        except NotFoundError:
            raise
        except SourceError, ValidationError:
            return None

    async def _by_code(self, context: LookupContext, kind: EntityKind) -> Partial | None:
        """Find the record by an ISRC (a track) or a UPC (an album) known so far."""
        if kind is EntityKind.TRACK:
            codes: list[str] = context.isrcs()
            read: Callable[[str, int | None], Awaitable[Partial]] = self._api_track
            prefix = "/track/isrc:"
        else:
            codes = _upcs(context)
            read = self._api_album
            prefix = "/album/upc:"
        for code in codes:
            try:
                return await read(f"{prefix}{code}", context.artwork_min_size)
            except NotFoundError:
                continue
        return None

    async def _api_by_url(self, url: str, kind: EntityKind, size: int | None) -> Partial:
        """Read the record a Deezer link names, through the API."""
        match = parse.PATH.match(urlsplit(url).path)
        if match is None or match.group(1) != kind.value:
            raise NotFoundError("Deezer page has the wrong record kind", url=url)
        return await self._api_object(kind, match.group(2), size)

    async def _api_object(self, kind: EntityKind, item_id: str, size: int | None) -> Partial:
        """Read the canonical answer of a track or an album by its Deezer id."""
        if kind is EntityKind.ALBUM:
            return await self._api_album(f"/album/{item_id}", size)
        return await self._api_track(f"/track/{item_id}", size)

    async def _api_track(self, path: str, size: int | None) -> Partial:
        """Read a track answer, with the album link the answer omits."""
        track = parse.with_album_link(await self._get(models.Track, path))
        return parse.track_partial(track, size)

    async def _api_album(self, path: str, size: int | None) -> Partial:
        """Read an album answer."""
        return parse.album_partial(await self._get(models.Album, path), size)

    async def _api_search(self, key: RecordKey, kind: EntityKind, size: int | None) -> Partial:
        """Search and read the canonical answer of the best matching result."""
        name = "album" if kind is EntityKind.ALBUM else "track"
        query = f"{key.artist} {key.search_title}"
        results: models.TrackSearch | models.AlbumSearch
        if kind is EntityKind.ALBUM:
            results = await self._get(models.AlbumSearch, f"/search/{name}", q=query)
        else:
            results = await self._get(models.TrackSearch, f"/search/{name}", q=query)
        item = parse.pick(key, results.data, kind)
        if item is None:
            raise NotFoundError(f"no matching Deezer {name}")
        return await self._api_object(kind, str(item.id), size)

    async def _get[M: models.ApiModel](self, model: type[M], path: str, **params: str) -> M:
        """Read an API answer as `model`, raising for the error it may report instead."""
        response = await self.client.get(f"{parse.API}{path}", params=params or None)
        parse.api_error(response.content, url=response.url)
        return model.model_validate_json(response.content)

    async def _search(self, key: RecordKey, kind: EntityKind) -> Partial:
        name = "album" if kind is EntityKind.ALBUM else "track"
        response = await self.page_client.get(
            f"{parse.SITE}/search/{quote(f'{key.artist} {key.search_title}')}/{name}",
        )
        document = parse_html(response.content)
        urls = []
        for anchor in document.css("a[href]"):
            url = urljoin(parse.SITE, anchor.attributes["href"])
            match = parse.PATH.match(urlsplit(url).path)
            if match is not None and match.group(1) == name and url not in urls:
                urls.append(url)
        for url in urls[: parse.MAX_CANDIDATES]:
            try:
                partial = await self._page(url, kind)
            except NotFoundError:
                continue
            candidate = partial.candidate
            if isinstance(candidate, RecordCandidate) and parse.matches(
                key,
                candidate.artist,
                candidate.title,
                kind,
            ):
                return partial
        raise NotFoundError(f"no matching Deezer {name}", url=response.url)

    async def _page(self, url: str, kind: EntityKind) -> Partial:
        response = await self.page_client.get(url)
        match = parse.PATH.match(urlsplit(response.url).path)
        if match is None or match.group(1) != kind.value:
            raise NotFoundError("Deezer page has the wrong record kind", url=response.url)
        data = parse.page_data(response.content, kind)
        if data is None:
            raise SourceError("Deezer page has no record data", url=response.url)
        if kind is EntityKind.ALBUM:
            return parse.album_partial(parse.album_from_state(data, match.group(2), response.url))
        return parse.track_partial(parse.track_from_state(data, match.group(2), response.url))
