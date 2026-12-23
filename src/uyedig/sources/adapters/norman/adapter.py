from uyedig.core import (
    Capability,
    LookupContext,
    Lookups,
    NotFoundError,
    Partial,
    Pass,
    Query,
    SourceGroup,
)
from uyedig.sources._adapter import HttpAdapter
from uyedig.sources._http import Profile
from uyedig.sources.adapters.norman import parse


class NormanAdapter(HttpAdapter):
    """Read Norman Records products reached by a direct or known URL."""

    name = "norman"
    group = SourceGroup.SHOPS
    pass_ = Pass.ENRICH
    service = "norman"
    profile = Profile.BROWSER
    capabilities = frozenset(
        {Capability.IDENTITY, Capability.TAGS, Capability.LINKS},
    )
    required_marker = b"<h1"

    @property
    def lookups(self) -> Lookups:
        """Albums only: products named by a URL."""
        return Lookups(album=self.find, unresolved=self.find)

    async def find(self, query: Query, context: LookupContext) -> Partial:
        """Read a named Norman Records product without searching the site."""
        url = query.url if self.resolves(query) else next(iter(context.urls(self.name)), None)
        if url is None:
            raise NotFoundError("Norman Records needs a product URL")
        response = await self.client.get(url)
        return parse.page_partial(response.content, response.url)
