import json
import logging
import re

from uyedig.core import (
    ArtistQuery,
    BlockedError,
    Capability,
    EntityKind,
    LabelQuery,
    LinkTarget,
    LookupContext,
    Lookups,
    NotFoundError,
    Partial,
    Pass,
    Query,
    RecordKey,
    Relation,
    SourceError,
    SourceGroup,
    UnresolvedQuery,
    Verdict,
    compare,
    is_self_released,
)
from uyedig.sources._adapter import HttpAdapter
from uyedig.sources._http import HttpClient, Profile
from uyedig.sources._search import name_key, search_key
from uyedig.sources.adapters.bandcamp import models
from uyedig.sources.adapters.bandcamp import parse as p
from uyedig.sources.services import bandcamp_account, recognize

logger = logging.getLogger(__name__)

SEARCH_API = "https://bandcamp.com/api/bcsearch_public_api/1/autocomplete_elastic"
SEARCH_PAGE = "https://bandcamp.com/search"
MOBILE_API = "https://bandcamp.com/api/mobile/24/tralbum_details"

# Words that join artists in a credit; the band may join them in another way.
_CONNECTOR = re.compile(r"\s+(?:x|&|and)\s+", re.IGNORECASE)


class BandcampAdapter(HttpAdapter):
    """Tags, notes, credits, fan texts, recommendations, and previews from Bandcamp pages."""

    name = "bandcamp"
    pass_ = Pass.ENRICH
    group = SourceGroup.CORE
    service = "bandcamp"
    capabilities = frozenset(
        {
            Capability.IDENTITY,
            Capability.LINKS,
            Capability.PREVIEWS,
            Capability.TAGS,
            Capability.CREDITS,
            Capability.TEXTS,
            Capability.RELATIONS,
            Capability.ARTWORK,
        },
    )
    profile = Profile.BROWSER
    additional_profiles = (Profile.API,)

    @property
    def api_client(self) -> HttpClient:
        """Use plain HTTP for Bandcamp's JSON endpoints."""
        return self.client_for("api", Profile.API)

    @property
    def lookups(self) -> Lookups:
        """Look up releases, artists, and labels, with page-based URL resolution."""
        return Lookups(
            track=self.find,
            album=self.find,
            artist=self.find_account,
            label=self.find_account,
            unresolved=self.find_unresolved,
        )

    async def find_unresolved(self, query: UnresolvedQuery, context: LookupContext) -> Partial:
        """Read an account's type or resolve a release page."""
        if (host := bandcamp_account(query.url)) is not None:
            return await self._account(host, context, None)
        return await self.find(query, context)

    async def find_account(
        self,
        query: ArtistQuery | LabelQuery,
        context: LookupContext,
    ) -> Partial:
        """Follow a known account URL or search Bandcamp for the name."""
        if query.url is not None and (host := bandcamp_account(query.url)) is not None:
            return await self._account(host, context, query.kind)

        target = LinkTarget.ARTIST if query.kind is EntityKind.ARTIST else LinkTarget.LABEL
        for link in context.links:
            if (
                link.service == self.service
                and link.target is target
                and (host := bandcamp_account(link.url)) is not None
            ):
                return await self._account(host, context, query.kind)

        key = name_key(query, context)
        if key is None:
            raise NotFoundError("neither the query nor earlier sources name the account")
        hit = p.pick_account(key, await self._autocomplete(key.name, "b"))
        if hit is None or (host := bandcamp_account(hit.item_url_root or "")) is None:
            raise NotFoundError(f"no matching Bandcamp {query.kind} account")
        return await self._account(host, context, query.kind, hit.id)

    async def _account(
        self,
        host: str,
        context: LookupContext,
        kind: EntityKind | None,
        searched_id: int | None = None,
    ) -> Partial:
        root = f"https://{host}/"
        try:
            response = await self.client.get(f"{root}music")
        except NotFoundError:
            response = await self.client.get(root)
        if bandcamp_account(response.url) != host:
            raise NotFoundError("Bandcamp redirected away from the account", url=response.url)
        partial = p.account_page(
            response.content,
            response.url,
            kind,
            searched_id,
            context,
        )
        if partial is None:
            raise NotFoundError("no matching Bandcamp artist or label account", url=response.url)
        return partial

    async def find(self, query: Query, context: LookupContext) -> Partial:
        """Read the page from the query, an earlier pass, or a search, then its label's page."""
        key = search_key(query, context)
        kind = query.kind or (key.kind if key is not None else None)
        failed: list[Exception] = []
        found = await self._find(query, context, key, kind, failed)
        if found is None:
            raise NotFoundError("no matching Bandcamp release")
        record, details = found
        if details is not None:
            record = p.with_details(record, details)
        record = p.own_facts(p.as_compilation(record, key))
        label_releases = []
        if context.wants(Capability.RELATIONS):
            label_releases = await self._label_releases(record, failed)
        errors = self.errors(failed)
        return p.partial(record, label_releases, context.artwork_min_size, errors)

    async def _find(
        self,
        query: Query,
        context: LookupContext,
        key: RecordKey | None,
        kind: EntityKind | None,
        failed: list[Exception],
    ) -> tuple[p.Record, models.MobileDetails | None] | None:
        if self.resolves(query) and query.url is not None:
            return await self._open(query.url, key, kind, failed)

        pages = _known_pages(context, kind)
        if pages:
            return await self._open(pages[0], key, kind, failed)

        if key is None:
            raise NotFoundError("neither the query nor earlier sources name the record")
        return await self._from_search(key, kind, failed)

    async def _from_search(
        self,
        key: RecordKey,
        kind: EntityKind | None,
        failed: list[Exception],
    ) -> tuple[p.Record, models.MobileDetails | None] | None:
        try:
            result = await self._search(key)
        except SourceError as search_error:
            return await self._direct(key, kind, search_error, failed)
        if result is None or result.item_url_path is None:
            return None
        try:
            return await self._open(result.item_url_path, key, kind, failed)
        except BlockedError:
            if result.band_id is None:
                raise
            logger.debug("bandcamp page blocked; reading the mobile API instead")
            details = await self._details(result.band_id, result.id, result.type, failed)
            if details is None:
                raise
            return p.details_record(details), None

    async def _direct(
        self,
        key: RecordKey,
        kind: EntityKind | None,
        search_error: SourceError,
        failed: list[Exception],
    ) -> tuple[p.Record, models.MobileDetails | None]:
        """Try a verified artist-subdomain page when both search routes fail."""
        direct_url = _direct_url(key)
        if direct_url is not None:
            try:
                record, details = await self._open(direct_url, key, kind, failed)
            except SourceError:
                pass
            else:
                record = p.as_compilation(record, key)
                candidate = RecordKey(record.artist, record.title, record.kind)
                if compare(key, candidate).verdict is Verdict.MATCH:
                    return record, details
        raise search_error

    async def _open(
        self,
        url: str,
        key: RecordKey | None,
        kind: EntityKind | None,
        failed: list[Exception],
    ) -> tuple[p.Record, models.MobileDetails | None]:
        """Read a page, moving between a track's page and its album's page to match the kind."""
        record = await self._page(url)
        if kind is EntityKind.TRACK and record.kind is EntityKind.ALBUM and key is not None:
            track = p.track_url(record, key)
            if track is None:
                raise NotFoundError("the queried track is not on the Bandcamp album", url=url)
            record = await self._page(track)
        elif kind is EntityKind.ALBUM and record.kind is EntityKind.TRACK:
            if record.album is None or record.album.url is None:
                raise NotFoundError("the Bandcamp track page names no album", url=url)
            record = await self._page(record.album.url)

        details = None
        if record.band_id is not None and record.id is not None:
            item_type = "t" if record.kind is EntityKind.TRACK else "a"
            details = await self._details(record.band_id, record.id, item_type, failed)
        return record, details

    async def _page(self, url: str) -> p.Record:
        response = await self.client.get_page(p.page_url(url), p.release_record)
        return p.release_record(response.content, response.url)

    async def _details(
        self,
        band_id: int,
        item_id: int,
        item_type: str,
        failed: list[Exception],
    ) -> models.MobileDetails | None:
        """Ask the mobile API, which names the label; its failure costs only the label."""
        params = {"band_id": str(band_id), "tralbum_id": str(item_id), "tralbum_type": item_type}
        return await self.secondary(self._mobile_details(params), None, failed)

    async def _mobile_details(self, params: dict[str, str]) -> models.MobileDetails:
        response = await self.api_client.get(MOBILE_API, params=params)
        return models.MobileDetails.model_validate_json(response.content)

    async def _search(self, key: RecordKey) -> models.SearchResult | None:
        """Search with the autocomplete endpoint; the HTML search page only when it fails."""
        item_type = "t" if key.kind is EntityKind.TRACK else "a"
        name = _search_text(key)
        try:
            results = await self._autocomplete(name, item_type)
        except SourceError:
            logger.debug("bandcamp search endpoint failed", exc_info=True)
        else:
            return p.pick_result(key, results)

        response = await self.client.get(SEARCH_PAGE, params={"q": name, "item_type": item_type})
        return p.pick_result(key, p.html_search(response.content))

    async def _autocomplete(self, name: str, item_type: str) -> list[models.SearchResult]:
        body = {
            "search_text": name,
            "search_filter": item_type,
            "full_page": False,
            "fan_id": None,
        }

        response = await self.api_client.request(
            "POST",
            SEARCH_API,
            headers={"content-type": "application/json", "accept": "application/json"},
            body=json.dumps(body).encode(),
            page_check=p.autocomplete_results,
        )
        return p.autocomplete_results(response.content, response.url)

    async def _label_releases(self, record: p.Record, failed: list[Exception]) -> list[Relation]:
        """List the label's other releases when the release is sold from the label's account."""
        if not (
            record.label
            and record.seller_url
            and not is_self_released(record.label)
            and p.same_name(record.label, record.seller)
        ):
            return []
        url = f"{record.seller_url.rstrip('/')}/music"
        response = await self.secondary(self.client.get(url), None, failed)
        if response is None:
            return []
        return p.label_releases(response.content, response.url, record.label, record.id)


def _known_pages(context: LookupContext, kind: EntityKind | None) -> list[str]:
    """Bandcamp pages earlier passes found, the queried kind first."""
    pages = [url for url in context.urls("bandcamp") if recognize(url)[0] is not None]
    return sorted(pages, key=lambda url: recognize(url)[0] is not kind)


def _search_text(key: RecordKey) -> str:
    """Words to search for; the autocomplete needs all of them in a result's title or band."""
    if not p.various_album(key):
        artist = _CONNECTOR.sub(" ", key.artist) if key.kind is EntityKind.ALBUM else key.artist
        return f"{artist} {key.search_title}"
    # No band is called 'Various Artists': the compilation sits under its label's account.
    return f"{key.search_title} {key.hints.labels[0]}" if key.hints.labels else key.search_title


def _direct_url(key: RecordKey) -> str | None:
    if p.various_album(key):
        # A label's name is squashed into its subdomain: 'do you have peace?' is doyouhavepeace.
        label = key.hints.labels[0] if key.hints.labels else ""
        artist = "".join(re.findall(r"[a-z0-9]+", label.lower()))
    else:
        artist = "-".join(re.findall(r"[a-z0-9]+", key.artist.lower()))
    title = "-".join(re.findall(r"[a-z0-9]+", key.title.lower()))
    if not artist or not title:
        return None
    kind = "album" if key.kind is EntityKind.ALBUM else "track"
    return f"https://{artist}.bandcamp.com/{kind}/{title}"
