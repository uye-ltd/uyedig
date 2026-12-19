import logging
from collections.abc import Mapping

import httpx

from uyedig.core import (
    AdapterError,
    ArtistQuery,
    ArtworkKind,
    Capability,
    CatalogExpansion,
    EntityKind,
    ErrorKind,
    IdKind,
    LabelQuery,
    LinkTarget,
    LookupContext,
    Lookups,
    NameKey,
    NotFoundError,
    Partial,
    Pass,
    Query,
    RecordIdentity,
    RecordKey,
    Relation,
    ReleaseTrack,
    Requirement,
    Scope,
    SourceGroup,
    SourceStatus,
    is_self_released,
)
from uyedig.sources._adapter import HttpAdapter
from uyedig.sources._http import HttpClient, Profile
from uyedig.sources._search import name_key, search_key
from uyedig.sources.adapters.discogs import models
from uyedig.sources.adapters.discogs import parse as p

logger = logging.getLogger(__name__)

API = "https://api.discogs.com/"
PAGE_SIZE = "25"

# Discogs allows 25 requests a minute without a token and 60 with one.
ANONYMOUS_RATE = 25 / 60

# httpx's own User-Agent: on 2026-11-12 Discogs refused every User-Agent naming uyedig.
DEFAULT_USER_AGENT = f"python-httpx/{httpx.__version__}"

SKIPPED_SEARCH = "search needs sources.discogs.token, and earlier sources found no Discogs ID"
_NAME_IDS = {EntityKind.ARTIST: IdKind.DISCOGS_ARTIST, EntityKind.LABEL: IdKind.DISCOGS_LABEL}


class DiscogsAdapter(HttpAdapter):
    """Genres, styles, credits, notes, versions, labels, and members from Discogs."""

    name = "discogs"
    pass_ = Pass.ENRICH
    group = SourceGroup.CORE
    service = "discogs"
    capabilities = frozenset(
        {
            Capability.IDENTITY,
            Capability.LINKS,
            Capability.TAGS,
            Capability.CREDITS,
            Capability.TEXTS,
            Capability.RELATIONS,
            Capability.ARTWORK,
        },
    )
    requires = (Requirement(setting="sources.discogs.token", purpose="search and compilations"),)
    default_user_agent = DEFAULT_USER_AGENT

    @property
    def token(self) -> str | None:
        """Personal access token, if configured."""
        token = self.config.sources.discogs.token
        return token.get_secret_value() if token is not None else None

    def status(self) -> SourceStatus:
        """Ready without a token too, as lookups by ID work; the detail notes what is missing."""
        status = super().status()
        if status.ready and self.token is None:
            return status.model_copy(update={"detail": "no sources.discogs.token: no search"})
        return status

    def headers(self) -> Mapping[str, str]:
        """Authorize with the token when one is set; it is sent as a header, never cached."""
        return {"authorization": f"Discogs token={self.token}"} if self.token else {}

    def resolves(self, query: Query) -> bool:
        """Discogs master, release, artist, and label pages."""
        return any(
            kind in query.ids
            for kind in (IdKind.DISCOGS_MASTER, IdKind.DISCOGS_RELEASE, *_NAME_IDS.values())
        )

    @property
    def client(self) -> HttpClient:
        """API client; slower without a token, as Discogs allows fewer anonymous requests."""
        if self._client is None:
            settings = self.client_settings
            if self.token is None and "rate" not in self.settings.model_fields_set:
                settings = settings.model_copy(update={"rate": ANONYMOUS_RATE})
            self._client = HttpClient(self.client_spec(Profile.API), settings, self.resources)
        return self._client

    async def _get[M: models.ApiModel](self, model: type[M], path: str, **params: str) -> M:
        response = await self.client.get(f"{API}{path}", params=params or None)
        return model.model_validate_json(response.content)

    @property
    def lookups(self) -> Lookups:
        """Tracks, albums, artists, labels, and record URLs of unknown kind."""
        return Lookups(
            track=self.find,
            album=self.find,
            artist=self.find_artist,
            label=self.find_label,
            unresolved=self.find,
        )

    async def release_tracklist(
        self, release_id: str, limit: int
    ) -> CatalogExpansion[ReleaseTrack]:
        """Read the tracklist of the specific Discogs release by ID."""
        release = await self._get(models.Release, f"releases/{release_id}")
        return p.release_tracklist(release, limit)

    async def _name_target(
        self,
        query: ArtistQuery | LabelQuery,
        context: LookupContext,
    ) -> str | None:
        id_kind = _NAME_IDS[query.kind]
        if (discogs_id := context.id(id_kind)) is not None:
            return discogs_id
        key = name_key(query, context)
        if key is None:
            raise NotFoundError("neither the query nor earlier sources name the record")
        if self.token is None:
            return None
        if isinstance(query, ArtistQuery) and query.release is not None:
            artist_id = await self._artist_by_release(key, query.release)
            if artist_id is not None:
                return artist_id
        found = await self._get(
            models.Search,
            "database/search",
            q=key.name,
            type=query.kind.value,
            per_page=PAGE_SIZE,
        )
        result = p.pick_name(key, found.results, id_kind)
        if result is None:
            raise NotFoundError(f"no matching Discogs {query.kind}")
        return str(result.id)

    async def _artist_by_release(self, key: NameKey, title: str) -> str | None:
        """Find the artist by a release of theirs, which tells namesakes apart."""
        found = await self._get(
            models.Search,
            "database/search",
            artist=key.name,
            release_title=title,
            type="release",
            per_page=PAGE_SIZE,
        )
        result = p.pick_titled(key, title, found.results)
        release = await self._existing_release(result)
        return None if release is None else p.credited_artist(key, release.artists)

    async def _existing_release(self, result: models.SearchResult | None) -> models.Release | None:
        """Read the release of a search result, unless Discogs no longer has it."""
        if result is None:
            return None
        try:
            return await self._get(models.Release, f"releases/{result.id}")
        except NotFoundError:
            return None

    def _skipped_search(self) -> Partial:
        error = AdapterError(source=self.name, kind=ErrorKind.SKIPPED, reason=SKIPPED_SEARCH)
        return Partial(source=self.name, errors=[error])

    async def find_artist(self, query: ArtistQuery, context: LookupContext) -> Partial:
        """Read the artist profile and discography."""
        artist_id = await self._name_target(query, context)
        if artist_id is None:
            return self._skipped_search()
        artist = await self._get(models.Artist, f"artists/{artist_id}")
        candidate = p.artist_candidate(artist)
        url = p.page("artist", artist.id)
        failed: list[Exception] = []
        relations = []
        if context.wants(Capability.RELATIONS):
            found = await self.secondary(
                self._get(
                    models.ArtistReleases,
                    f"artists/{artist.id}/releases",
                    sort="year",
                    per_page=PAGE_SIZE,
                ),
                models.ArtistReleases(),
                failed,
            )
            relations = p.artist_relations(artist, aliases_as_aliases=True)
            relations += p.artist_release_relations(found.releases, url)
        return Partial(
            source=self.name,
            candidate=candidate,
            texts=p.notes(artist.profile, "Profile", Scope.ARTIST, url),
            relations=relations,
            links=p.profile_links(artist.urls, LinkTarget.ARTIST, url),
            artwork=p.images(artist.images, ArtworkKind.ARTIST, Scope.ARTIST, url),
            errors=self.errors(failed),
        )

    async def find_label(self, query: LabelQuery, context: LookupContext) -> Partial:
        """Read the label profile and catalog."""
        label_id = await self._name_target(query, context)
        if label_id is None:
            return self._skipped_search()
        label = await self._get(models.Label, f"labels/{label_id}")
        candidate = p.label_candidate(label)
        url = p.page("label", label.id)
        failed: list[Exception] = []
        relations = []
        if context.wants(Capability.RELATIONS):
            found = await self.secondary(
                self._get(
                    models.LabelReleases,
                    f"labels/{label.id}/releases",
                    per_page=PAGE_SIZE,
                ),
                models.LabelReleases(),
                failed,
            )
            relations = p.label_hierarchy(label)
            relations += p.label_release_relations(found.releases, candidate.name, label.id)
        return Partial(
            source=self.name,
            candidate=candidate,
            texts=p.notes(label.profile, "Profile", Scope.LABEL, url),
            relations=relations,
            links=p.profile_links(label.urls, LinkTarget.LABEL, url),
            artwork=p.images(label.images, ArtworkKind.OTHER, Scope.LABEL, url),
            errors=self.errors(failed),
        )

    async def find(self, query: Query, context: LookupContext) -> Partial:
        """Read the release or the master's main release, then versions, artist, and label."""
        key = search_key(query, context)
        kind = query.kind or (key.kind if key is not None else None) or EntityKind.ALBUM
        release = await self._hinted_track_release(query, key)
        if release is not None:
            return await self._with_master(release, None, kind, key, context)

        target = await self._target(query, context, key)
        if target is None:
            return self._skipped_search()

        master_id, release_id = target
        master = None
        if release_id is None:
            master = await self._get(models.Master, f"masters/{master_id}")
            if master.main_release is None:
                raise NotFoundError("the Discogs master names no main release")
            release_id = str(master.main_release)

        release = await self._get(models.Release, f"releases/{release_id}")
        return await self._with_master(release, master, kind, key, context, master_id)

    async def _hinted_track_release(
        self,
        query: Query,
        key: RecordKey | None,
    ) -> models.Release | None:
        """Find a release the hints of a track name; None unless it lists that version."""
        if (
            key is None
            or key.kind is not EntityKind.TRACK
            or self.token is None
            or IdKind.DISCOGS_RELEASE in query.ids
            or (params := p.track_release_params(key)) is None
        ):
            return None
        found = await self._get(
            models.Search,
            "database/search",
            **params,
            type="release",
            per_page=PAGE_SIZE,
        )
        result = p.pick_release(p.track_release_key(key), found.results)
        release = await self._existing_release(result)
        return release if release is not None and p.lists_version(release, key) else None

    async def _with_master(  # noqa: PLR0913, PLR0917 -- one lookup's independent inputs
        self,
        release: models.Release,
        master: models.Master | None,
        kind: EntityKind,
        key: RecordKey | None,
        context: LookupContext,
        master_id: str | None = None,
    ) -> Partial:
        failed: list[Exception] = []
        linked = master_id or release.master_id
        if master is None and linked:
            master = await self.secondary(
                self._get(models.Master, f"masters/{linked}"), None, failed
            )

        return await self._partial(release, master, kind, key, context, failed)

    async def _target(
        self,
        query: Query,
        context: LookupContext,
        key: RecordKey | None,
    ) -> tuple[str | None, str | None] | None:
        """Return master and release IDs from the query, earlier passes, or a search.

        None means a search was needed but no token is set.
        """
        release_id = context.id(IdKind.DISCOGS_RELEASE)
        # A release URL names one version; its master is read only for the group's facts.
        master_id = (
            None if IdKind.DISCOGS_RELEASE in query.ids else context.id(IdKind.DISCOGS_MASTER)
        )

        # A pressing the hints name beats the release an earlier pass linked to its master.
        if (
            key is not None
            and key.kind is EntityKind.ALBUM
            and key.hints
            and self.token is not None
            and IdKind.DISCOGS_RELEASE not in query.ids
            and (hinted := await self._search_release(key, master_id)) is not None
        ):
            return hinted

        if master_id is not None or release_id is not None:
            return master_id, release_id
        if key is None:
            raise NotFoundError("neither the query nor earlier sources name the record")
        if self.token is None:
            return None

        found = await self._search(key, context)
        if found is None:
            raise NotFoundError("no matching Discogs release")
        return found

    async def _search_release(
        self,
        key: RecordKey,
        master_id: str | None,
    ) -> tuple[str | None, str] | None:
        """Find the release the hints name, only among those of a known master."""
        for params in p.release_params(key):
            found = await self._get(
                models.Search,
                "database/search",
                **params,
                type="release",
                per_page=PAGE_SIZE,
            )
            release = p.pick_release(key, found.results, master_id)
            if release is not None:
                return (str(release.master_id) if release.master_id else None), str(release.id)
        return None

    async def _search(
        self, key: RecordKey, context: LookupContext
    ) -> tuple[str | None, str | None] | None:
        """Find a master, or for a track a release containing it; needs the token."""
        params = {"artist": p.discogs_artist(key.artist), "per_page": PAGE_SIZE}
        if key.kind is EntityKind.TRACK:
            params |= {"track": key.title, "type": "release"}
        else:
            params |= {"release_title": key.search_title, "type": "master"}

        identity = context.identity if isinstance(context.identity, RecordIdentity) else None
        results = (await self._get(models.Search, "database/search", **params)).results
        found = p.pick_result(key, results, identity)

        # Discogs makes a master only for several versions, so a lone release has none.
        if found is None and key.kind is not EntityKind.TRACK:
            params["type"] = "release"
            results = (await self._get(models.Search, "database/search", **params)).results
            found = p.pick_result(key, results, identity)

        if found is None:
            return None
        if found.type == "master":
            return str(found.id), None
        return (str(found.master_id) if found.master_id else None), str(found.id)

    async def _partial(  # noqa: PLR0913, PLR0917 -- one lookup's independent inputs
        self,
        release: models.Release,
        master: models.Master | None,
        kind: EntityKind,
        key: RecordKey | None,
        context: LookupContext,
        failed: list[Exception],
    ) -> Partial:
        # The extra requests feed relations only; tags, credits, texts, and links come from
        # the release and master read above.
        related = context.wants(Capability.RELATIONS)
        release_url = p.page("release", release.id)
        group_url = p.page("master", master.id) if master is not None else release_url
        group_scope = Scope.RELEASE_GROUP if master is not None else Scope.RELEASE

        texts = p.notes(release.notes, "Release notes", Scope.RELEASE, release_url)
        if master is not None:
            texts = p.notes(master.notes, "Master notes", Scope.RELEASE_GROUP, group_url) + texts

        tags = p.tags(
            master.genres if master is not None else release.genres,
            master.styles if master is not None else release.styles,
            group_scope,
            group_url,
        )

        relations = p.label_relations(release)
        if kind is EntityKind.TRACK:
            track = p.find_track(release, key) if key is not None else None
            if track is None:
                raise NotFoundError("the track is not on the Discogs release", url=release_url)
            candidate = p.track_candidate(release, master, track)
            people = p.release_credits(release, track)
            if related:
                relations += await self.secondary(
                    self._compilations(track, release, master), [], failed
                )
            relations.append(p.appears_on(release, master))
        else:
            candidate = p.album_candidate(release, master)
            people = p.release_credits(release)
        if related:
            relations += await self.secondary(self._versions(master, release), [], failed)
            relations += await self.secondary(self._artist(release), [], failed)
            relations += await self.secondary(
                self._label_releases(release, candidate.title), [], failed
            )

        return Partial(
            source=self.name,
            candidate=candidate,
            tags=tags,
            credits=people,
            texts=texts,
            relations=relations,
            links=p.links(release, master),
            artwork=p.release_artwork(release, master),
            errors=self.errors(failed),
        )

    async def _versions(
        self,
        master: models.Master | None,
        release: models.Release,
    ) -> list[Relation]:
        if master is None:
            return []
        versions = await self._get(
            models.Versions,
            f"masters/{master.id}/versions",
            per_page=PAGE_SIZE,
        )
        return p.version_relations(versions.versions, release.id)

    async def _artist(self, release: models.Release) -> list[Relation]:
        artist_id = next((a.id for a in release.artists if a.id is not None), None)
        if artist_id is None:
            return []
        return p.artist_relations(await self._get(models.Artist, f"artists/{artist_id}"))

    async def _label_releases(self, release: models.Release, title: str) -> list[Relation]:
        label = next(
            (
                label
                for label in p.real_labels(release)
                if label.id is not None and not is_self_released(p.clean_name(label.name))
            ),
            None,
        )
        if label is None or label.id is None:
            return []
        found = await self._get(
            models.LabelReleases,
            f"labels/{label.id}/releases",
            per_page=PAGE_SIZE,
        )
        return p.label_release_relations(found.releases, p.clean_name(label.name), label.id, title)

    async def _compilations(
        self,
        track: models.Track,
        release: models.Release,
        master: models.Master | None,
    ) -> list[Relation]:
        """Search compilations with the track; the search needs the token."""
        if self.token is None:
            return []

        artist = p.credit_name(track.artists or release.artists)
        found = await self._get(
            models.Search,
            "database/search",
            artist=artist,
            track=track.title,
            format="Compilation",
            type="release",
            per_page=PAGE_SIZE,
        )

        exclude = {release.id, *([master.id] if master is not None else [])}
        return p.compilation_relations(found.results, exclude)
