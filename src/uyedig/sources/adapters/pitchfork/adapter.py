from urllib.parse import urljoin

from uyedig.core import Capability, Pass, RecordKey, SourceGroup
from uyedig.sources._search import ReviewAdapter, pick_hit
from uyedig.sources.adapters.pitchfork import parse


class PitchforkAdapter(ReviewAdapter):
    """Reviews of tracks and albums that Pitchfork published, linked or searched by name."""

    name = "pitchfork"
    group = SourceGroup.PRESS
    pass_ = Pass.LINKS
    service = None
    capabilities = frozenset({Capability.TEXTS})
    publication = "Pitchfork"
    review_page = staticmethod(parse.review_page)
    parse_review = staticmethod(parse.review)

    async def _search(self, key: RecordKey) -> str | None:
        """Search the server-rendered Pitchfork page for the record's review."""
        response = await self.client.get(parse.SEARCH, params={"q": f"{key.artist} - {key.title}"})
        hit = pick_hit(key, parse.search_hits(response.content))
        return None if hit is None else urljoin(response.url, hit.url)
