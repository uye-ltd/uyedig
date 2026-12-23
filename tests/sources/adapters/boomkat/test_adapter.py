from pathlib import Path

import httpx
import pytest

from uyedig import AlbumQuery, LookupConfig, lookup
from uyedig.core import SourceError, TextKind
from uyedig.sources.adapters.boomkat import parse

PAGES = Path(__file__).resolve().parents[3] / "fixtures" / "boomkat" / "pages"


def test_boomkat_search_and_product_facts() -> None:
    hits = parse.search_hits((PAGES / "search_untrue.html").read_bytes())
    partial = parse.page_partial((PAGES / "untrue.html").read_bytes(), "https://boomkat.com/old")

    assert len(hits) == 1
    assert (hits[0].key.artist, hits[0].key.title) == ("Burial", "Untrue")
    assert partial.candidate is not None
    assert partial.candidate.url is not None
    assert partial.candidate.url.endswith("untrue-c8630b")
    assert partial.texts[0].kind is TextKind.SHOP
    assert "Dubstep" in [tag.name for tag in partial.tags]


def test_boomkat_rejects_incomplete_page() -> None:
    with pytest.raises(SourceError, match="names no release"):
        parse.page_partial(b"<title>Just a moment...</title>", "https://boomkat.com/x")


@pytest.mark.asyncio
async def test_boomkat_searches_and_reads_the_matching_release() -> None:
    seen: list[httpx.URL] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        page = "search_untrue" if request.url.path == "/search" else "untrue"
        return httpx.Response(200, content=(PAGES / f"{page}.html").read_bytes())

    config = LookupConfig.model_validate(
        {
            "http": {"retries": 0, "escalation": []},
            "sources": {"boomkat": {"html_transports": ["httpx"], "rate": 1000}},
        }
    )
    dossier = await lookup(
        AlbumQuery(artist="Burial", title="Untrue"),
        config,
        include=("boomkat",),
        transport=httpx.MockTransport(respond),
    )

    search, release = seen
    assert dict(search.params) == {"q": "Burial Untrue"}
    assert release.path.endswith("untrue-c8630b")
    assert dossier.errors == []
    assert [text.kind for text in dossier.texts] == [TextKind.SHOP]
    assert "Dubstep" in {tag.name for tag in dossier.tags}
