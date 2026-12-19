import base64
from collections.abc import Mapping

from uyedig.core import (
    BlockedError,
    Capability,
    EntityKind,
    IdKind,
    LookupContext,
    Lookups,
    NotFoundError,
    Partial,
    Pass,
    Query,
    RateLimitedError,
    RecordIdentity,
    RecordKey,
    Requirement,
    SourceError,
    SourceGroup,
    normalize_code,
)
from uyedig.sources._adapter import HttpAdapter
from uyedig.sources._http import HttpClient, HttpResources
from uyedig.sources._search import pick_hit, search_key
from uyedig.sources.adapters.spotify import models
from uyedig.sources.adapters.spotify import parse as p
from uyedig.sources.config import LookupConfig
from uyedig.sources.services import recognize

API = "https://api.spotify.com/v1/"
ACCOUNTS = "https://accounts.spotify.com/api/"

# Development-mode apps may ask for at most 10 search results.
SEARCH_LIMIT = "10"


def _quoted(text: str) -> str:
    return '"' + text.replace('"', " ") + '"'


class SpotifyAdapter(HttpAdapter):
    """Spotify links, codes, label, copyrights, and popularity from the Spotify Web API."""

    name = "spotify"
    pass_ = Pass.ENRICH
    group = SourceGroup.STREAMING
    service = "spotify"
    capabilities = frozenset(
        {
            Capability.IDENTITY,
            Capability.LINKS,
            Capability.PREVIEWS,
            Capability.METRICS,
            Capability.ARTWORK,
        },
    )
    requires = (
        Requirement(setting="sources.spotify.client_id", purpose="every lookup"),
        Requirement(setting="sources.spotify.client_secret", purpose="every lookup"),
    )

    def __init__(self, config: LookupConfig, resources: HttpResources) -> None:
        super().__init__(config, resources)
        self._token: str | None = None

    def missing_credential(self) -> str | None:
        """Every Web API call needs an app's client ID and secret."""
        settings = self.config.sources.spotify
        if settings.client_id is None or settings.client_secret is None:
            return "needs sources.spotify.client_id and sources.spotify.client_secret"
        return None

    def resolves(self, query: Query) -> bool:
        """Spotify track and album URLs."""
        return IdKind.SPOTIFY in query.ids

    @property
    def token_client(self) -> HttpClient:
        """Client of the token endpoint; it shares the rate limits but not the response cache."""
        return self.client_for("token", self.profile, cached=False)

    async def _authorization(self) -> Mapping[str, str]:
        """Bearer header with a token fetched once per adapter and never stored on disk.

        A token lives an hour and the adapter one lookup, so it is not refreshed.
        """
        if self._token is None:
            settings = self.config.sources.spotify
            client_id = settings.client_id.get_secret_value() if settings.client_id else ""
            secret = settings.client_secret.get_secret_value() if settings.client_secret else ""
            basic = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
            try:
                response = await self.token_client.request(
                    "POST",
                    f"{ACCOUNTS}token",
                    headers={
                        "authorization": f"Basic {basic}",
                        "content-type": "application/x-www-form-urlencoded",
                    },
                    body=b"grant_type=client_credentials",
                )
            except BlockedError, NotFoundError, RateLimitedError:
                raise
            except SourceError as error:
                if not error.refused:
                    raise
                message = f"Spotify refused the client credentials ({error})"
                raise SourceError(message, url=error.url) from None
            self._token = models.Token.model_validate_json(response.content).access_token
        return {"authorization": f"Bearer {self._token}"}

    async def _get[M: models.ApiModel](self, model: type[M], url: str, **params: str) -> M:
        response = await self.client.get(url, params=params or None, authorize=self._authorization)
        return model.model_validate_json(response.content)

    @property
    def lookups(self) -> Lookups:
        """Tracks and albums; a Spotify ID tells which."""
        return Lookups(track=self.find, album=self.find, unresolved=self.find)

    async def find(self, query: Query, context: LookupContext) -> Partial:
        """Read the record by Spotify ID, else find it by ISRC or barcode, else by search."""
        key = search_key(query, context)
        kind = query.kind or (key.kind if key is not None else None) or EntityKind.TRACK

        spotify_id = query.ids.get(IdKind.SPOTIFY) or self._known_id(context, kind)
        if spotify_id is not None:
            return await self._read(kind, f"{API}{kind}s/{spotify_id}", context)

        url = await self._find_by_code(kind, key, context)
        if url is None:
            if key is None:
                raise NotFoundError("neither the query nor earlier sources name the record")
            url = await self._search(kind, key)
        return await self._read(kind, url, context)

    def _known_id(self, context: LookupContext, kind: EntityKind) -> str | None:
        """Spotify ID of the record from a link an earlier source found."""
        for url in context.urls(p.SERVICE):
            url_kind, ids = recognize(url)
            if url_kind is kind and IdKind.SPOTIFY in ids:
                return ids[IdKind.SPOTIFY]
        return None

    async def _read(self, kind: EntityKind, url: str, context: LookupContext) -> Partial:
        size = context.artwork_min_size
        if kind is EntityKind.ALBUM:
            return p.album_partial(await self._get(models.Album, url), size)
        track = await self._get(models.Track, url)
        failed: list[Exception] = []
        album = None
        if track.album is not None:
            album = await self.secondary(
                self._get(models.Album, f"{API}albums/{track.album.id}"), None, failed
            )
        partial = p.track_partial(track, album, size)
        return partial.model_copy(update={"errors": self.errors(failed)})

    async def _find_by_code(
        self,
        kind: EntityKind,
        key: RecordKey | None,
        context: LookupContext,
    ) -> str | None:
        """API URL of the record found by an ISRC or barcode from the query or earlier passes."""
        if kind is EntityKind.TRACK:
            codes = context.isrcs()
        else:
            identity = context.identity
            upcs = identity.upcs if isinstance(identity, RecordIdentity) else []
            codes = [upc.value for upc in upcs]

        # A barcode the query states goes first; it may hold a typo, so the other is tried too.
        stated = [normalize_code(code) for code in key.hints.barcodes] if key is not None else []
        for code in dict.fromkeys([*stated, *codes[:1]]):
            url = await self._find_code(kind, key, code)
            if url is not None:
                return url
        return None

    async def _find_code(self, kind: EntityKind, key: RecordKey | None, code: str) -> str | None:
        field = "isrc" if kind is EntityKind.TRACK else "upc"
        results = await self._get(
            models.SearchResults,
            f"{API}search",
            q=f"{field}:{code}",
            type=str(kind),
            limit=SEARCH_LIMIT,
        )
        hits = p.track_hits(results) if kind is EntityKind.TRACK else p.album_hits(results)
        if key is not None:
            hit = pick_hit(key, hits)
            return hit.url if hit is not None else None
        return hits[0].url if hits else None

    async def _search(self, kind: EntityKind, key: RecordKey) -> str:
        field = "track" if kind is EntityKind.TRACK else "album"
        results = await self._get(
            models.SearchResults,
            f"{API}search",
            q=f"{field}:{_quoted(key.search_title)} artist:{_quoted(key.artist)}",
            type=str(kind),
            limit=SEARCH_LIMIT,
        )
        hits = p.track_hits(results) if kind is EntityKind.TRACK else p.album_hits(results)
        hit = pick_hit(key, hits)
        if hit is None:
            raise NotFoundError(f"no matching Spotify {kind}")
        return hit.url
