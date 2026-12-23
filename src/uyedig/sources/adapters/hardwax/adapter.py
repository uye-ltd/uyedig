from collections.abc import Mapping

from uyedig.core import Capability, Partial, Pass, RecordKey, SourceGroup
from uyedig.sources._http import HttpClient, Profile
from uyedig.sources._search import SearchHit, SearchPageAdapter
from uyedig.sources.adapters.hardwax import parse as p


class HardWaxAdapter(SearchPageAdapter):
    """Shop text, store sections, and label of the record's Hard Wax release."""

    name = "hardwax"
    additional_profiles = (Profile.API,)
    group = SourceGroup.SHOPS
    pass_ = Pass.ENRICH
    track_on_release_page = True
    capabilities = frozenset(
        {
            Capability.IDENTITY,
            Capability.TEXTS,
            Capability.TAGS,
            Capability.RELATIONS,
            Capability.LINKS,
        },
    )
    service = p.SERVICE

    @property
    def search_client(self) -> HttpClient:
        """Use plain HTTP for the JSON search feed."""
        return self.client_for("feed", Profile.API)

    def search_request(self, key: RecordKey) -> tuple[str, Mapping[str, str]]:
        """Search through the shop's JSON feed, which lists tracklists too."""
        return f"{p.SITE}/feeds/search.json", {"find": f"{key.artist} {key.search_title}"}

    def search_hits(self, content: bytes, url: str) -> list[SearchHit]:
        """Releases and their tracks from the search feed."""
        return p.search_hits(content, url)

    def read_page(self, content: bytes, url: str, key: RecordKey | None) -> Partial:
        """Read a product page."""
        return p.page_partial(content, url, key)
