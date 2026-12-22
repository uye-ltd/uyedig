import json

from uyedig.core import (
    Capability,
    LookupContext,
    Lookups,
    NotFoundError,
    Partial,
    Pass,
    Query,
    RecordCandidate,
    RecordKey,
    SourceGroup,
    Text,
    Verdict,
    compare,
)
from uyedig.sources._adapter import HttpAdapter
from uyedig.sources._http import Profile
from uyedig.sources._search import search_key
from uyedig.sources.adapters.ra import models, parse


class ResidentAdvisorAdapter(HttpAdapter):
    """Read linked RA reviews and associated artist and label biographies."""

    name = "ra"
    group = SourceGroup.PRESS
    pass_ = Pass.LINKS
    service = None
    profile = Profile.BROWSER
    capabilities = frozenset({Capability.TEXTS})

    async def _graphql(
        self,
        operation: str,
        variables: dict[str, str],
        query: str,
    ) -> models.Data:
        payload = json.dumps(
            {
                "operationName": operation,
                "variables": variables,
                "query": query,
            },
        ).encode()
        response = await self.client.request(
            "POST",
            "https://ra.co/graphql",
            headers={"content-type": "application/json"},
            body=payload,
            page_check=parse.check,
        )
        return models.Response.model_validate_json(response.content).data

    async def _search_url(self, key: RecordKey) -> str | None:
        data = await self._graphql(
            "UYEDIG_SEARCH",
            {"term": f"{key.artist} {key.title}"},
            parse.SEARCH_QUERY,
        )
        for hit in data.search:
            name = hit.value
            path = hit.content_url
            if not name or not path or parse.review_id(f"https://ra.co{path}") is None:
                continue
            artist, separator, title = name.partition(" - ")
            found_key = RecordKey(artist=artist, title=title, kind=key.kind)
            if separator and compare(key, found_key).verdict is Verdict.MATCH:
                return f"https://ra.co{path}"
        return None

    @property
    def lookups(self) -> Lookups:
        """Reviews of tracks and albums."""
        return Lookups(track=self.find, album=self.find)

    async def _review(
        self,
        review_id: str,
        key: RecordKey,
        url: str,
    ) -> tuple[RecordCandidate, list[Text]] | None:
        data = await self._graphql("UYEDIG_REVIEW", {"id": review_id}, parse.QUERY)
        return parse.extract(data.review, key, url)

    async def find(self, query: Query, context: LookupContext) -> Partial:
        """Query RA for a linked review and keep facts matching the record."""
        key = search_key(query, context)
        if key is None:
            raise NotFoundError("no record identity for Resident Advisor")
        links = [link.url for link in context.review_links if parse.review_id(link.url)]
        if not links:
            found = await self._search_url(key)
            if found is None:
                raise NotFoundError("no matching Resident Advisor review")
            links = [found]
        failed: list[Exception] = []
        texts: list[Text] = []
        candidate = None
        for url in dict.fromkeys(links):
            review_id = parse.review_id(url)
            if review_id is None:
                continue
            extracted = await self.secondary(self._review(review_id, key, url), None, failed)
            if extracted is None:
                continue
            candidate, found_texts = extracted
            texts.extend(found_texts)
        if not texts:
            raise failed[0] if failed else NotFoundError("no matching Resident Advisor review")
        return Partial(
            source=self.name, candidate=candidate, texts=texts, errors=self.errors(failed)
        )
