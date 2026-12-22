from pathlib import Path

import httpx
import pytest

from uyedig import AlbumQuery, Dossier, ErrorKind, LookupConfig, Query, lookup, parse_query
from uyedig.core import RecordCandidate, SourceError
from uyedig.sources.adapters.norman import parse

PRODUCT = Path(__file__).resolve().parents[3] / "fixtures" / "norman" / "pages" / "untrue.html"


def test_norman_product_facts_without_invented_review() -> None:
    partial = parse.page_partial(
        PRODUCT.read_bytes(),
        "https://www.normanrecords.com/records/94267-burial-untrue",
    )

    assert isinstance(partial.candidate, RecordCandidate)
    assert (partial.candidate.artist, partial.candidate.title) == ("Burial", "Untrue")
    assert any("Dubstep" in tag.name for tag in partial.tags)
    assert partial.texts == []


def test_norman_rejects_incomplete_page() -> None:
    with pytest.raises(SourceError, match="names no release"):
        parse.page_partial(b"<title>Just a moment...</title>", "https://www.normanrecords.com/x")


PRODUCT_URL = "https://www.normanrecords.com/records/94267-burial-untrue"


async def find(query: Query) -> tuple[Dossier, list[str]]:
    seen: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, content=PRODUCT.read_bytes())

    config = LookupConfig.model_validate(
        {
            "http": {"retries": 0, "escalation": []},
            "sources": {"norman": {"html_transports": ["httpx"]}},
        }
    )
    transport = httpx.MockTransport(respond)
    return await lookup(query, config, include=("norman",), transport=transport), seen


@pytest.mark.asyncio
async def test_norman_reads_a_product_url() -> None:
    dossier, seen = await find(parse_query(PRODUCT_URL))

    assert seen == [PRODUCT_URL]
    assert dossier.found
    assert [link.url for link in dossier.links] == [PRODUCT_URL]
    assert dossier.errors == []


@pytest.mark.asyncio
async def test_norman_does_not_search_by_name() -> None:
    dossier, seen = await find(AlbumQuery(artist="Burial", title="Untrue"))

    assert seen == []
    assert [error.kind for error in dossier.errors] == [ErrorKind.NOT_FOUND]
