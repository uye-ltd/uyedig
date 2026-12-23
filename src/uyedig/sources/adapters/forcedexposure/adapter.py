from collections.abc import Mapping

from uyedig.core import Capability, Lookups, Partial, Pass, RecordKey, SourceGroup
from uyedig.sources._search import SearchHit, SearchPageAdapter
from uyedig.sources.adapters.forcedexposure import parse


class ForcedExposureAdapter(SearchPageAdapter):
    """Label copy and release details from Forced Exposure."""

    name = "forcedexposure"
    group = SourceGroup.SHOPS
    pass_ = Pass.ENRICH
    capabilities = frozenset(
        {
            Capability.IDENTITY,
            Capability.TEXTS,
            Capability.TAGS,
            Capability.RELATIONS,
            Capability.LINKS,
        },
    )
    service = "forcedexposure"

    # The stock Apache 403 its load balancer (`Server: awselb/2.0`) serves with no challenge
    # marker on it; the cause of the refusal is unidentified, so the name states the status.
    refusal_markers = (("<title>403 forbidden</title>", "HTTP 403"),)

    @property
    def lookups(self) -> Lookups:
        """Albums only: the shop's releases answer no track query."""
        return Lookups(album=self.find, unresolved=self.find)

    def search_request(self, key: RecordKey) -> tuple[str, Mapping[str, str]]:
        """Search Forced Exposure release titles.

        The search matches a substring of the title, and the shop writes subtitles with its own
        punctuation, so a trailing parenthetical is left out and the matching gate decides.
        """
        title = key.search_title.split(" (", 1)[0].strip() or key.search_title
        return "https://www.forcedexposure.com/SearchResult.html", {
            "Type": "title",
            "search": title,
        }

    def search_hits(self, content: bytes, url: str) -> list[SearchHit]:  # noqa: ARG002 -- results carry links
        """Read releases listed by Forced Exposure."""
        return parse.search_hits(content)

    def read_page(self, content: bytes, url: str, key: RecordKey | None) -> Partial:  # noqa: ARG002 -- product pages are releases
        """Read a Forced Exposure product."""
        return parse.page_partial(content, url)
