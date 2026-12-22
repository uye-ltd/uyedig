import json
from urllib.parse import urljoin

from uyedig.core import Capability, Pass, RecordKey, SourceGroup
from uyedig.sources._http import Profile
from uyedig.sources._search import ReviewAdapter, pick_hit
from uyedig.sources.adapters.quietus import parse


class QuietusAdapter(ReviewAdapter):
    """Reviews of records that The Quietus published, linked or searched by name."""

    name = "quietus"
    group = SourceGroup.PRESS
    pass_ = Pass.LINKS
    service = None
    capabilities = frozenset({Capability.TEXTS})
    publication = "Quietus"
    review_page = staticmethod(parse.review_page)
    parse_review = staticmethod(parse.review)

    async def _search(self, key: RecordKey) -> str | None:
        """Query the search backend the Quietus site itself runs."""
        response = await self.client_for("search", Profile.API).request(
            "POST",
            parse.SEARCH,
            headers={
                "content-type": "application/json",
                "x-algolia-application-id": parse.APP_ID,
                "x-algolia-api-key": parse.SEARCH_KEY,
            },
            body=json.dumps(
                {"query": f"{key.artist} {key.title}", "hitsPerPage": parse.HITS_PER_PAGE}
            ).encode(),
        )
        hit = pick_hit(key, parse.search_hits(response.content))
        return None if hit is None else urljoin(response.url, hit.url)
