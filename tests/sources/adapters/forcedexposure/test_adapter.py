from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest

from uyedig.core import (
    BlockedError,
    EntityKind,
    LookupContext,
    Partial,
    Query,
    RecordCandidate,
    RecordKey,
    SourceError,
    TextKind,
    Verdict,
    compare,
)
from uyedig.sources import Escalation, HttpSettings, LookupConfig, parse_query
from uyedig.sources._http import BrowserMode, Fetcher, HttpResources, Request, Response
from uyedig.sources.adapters.forcedexposure import ForcedExposureAdapter
from uyedig.sources.adapters.forcedexposure.parse import page_partial as forced_page
from uyedig.sources.adapters.forcedexposure.parse import search_hits as forced_hits

FIXTURES = Path(__file__).resolve().parents[3] / "fixtures"
HYPERDUB_54 = "https://www.forcedexposure.com/Catalog/va-hyperdub-5-4-ep-12-/HDB.026EP.html"

# The stock Apache 403 page the load balancer (`Server: awselb/2.0`) in front of Forced
# Exposure answers a browser with (stage 0 journal); it carries no challenge marker, so
# only the adapter's refusal marker names it.
FLAT_403 = (
    b"<html><head><title>403 Forbidden</title></head>\n"
    b"<body><center><h1>403 Forbidden</h1></center></body></html>\n"
)


def test_forced_exposure_saved_pages() -> None:
    search = (FIXTURES / "forcedexposure/pages/artist_burial.html").read_bytes()
    hits = forced_hits(search)
    assert hits[0].key.artist == "BURIAL"
    assert hits[0].key.title == "Street Halo/Kindred"

    page = (FIXTURES / "forcedexposure/pages/hyperdub_54.html").read_bytes()
    partial = forced_page(
        page,
        "https://www.forcedexposure.com/Catalog/va-hyperdub-5-4-ep-12-/HDB.026EP.html",
    )
    assert isinstance(partial.candidate, RecordCandidate)
    assert partial.candidate.title == "Hyperdub 5.4 EP"
    assert partial.candidate.date == "2009-10-19"
    assert partial.texts[0].kind is TextKind.LABEL
    assert partial.tags[0].name == "ELECTRONIC"
    assert partial.relations


def test_forced_exposure_page_with_a_hidden_artist_prefix_in_the_title() -> None:
    # Live page of 2026-12-04: the title is `<h1><span class="fe-vh">ARTIST: </span>Title</h1>`.
    url = "https://www.forcedexposure.com/Catalog/andy-stott-late-loop-lp/LOVE.154LP.html"
    page = (FIXTURES / "forcedexposure/pages/late_loop_lp.html").read_bytes()
    partial = forced_page(page, url)
    assert isinstance(partial.candidate, RecordCandidate)
    assert partial.candidate.title == "Late Loop"
    assert partial.candidate.artist == "STOTT, ANDY"
    assert partial.candidate.date == "2026-11-27"
    label = partial.candidate.labels[0]
    assert (label.name, label.catalog_number) == ("MODERN LOVE", "LOVE 154LP")
    assert partial.texts[0].body.startswith("Repressed; LP version.")
    assert (
        compare(
            RecordKey(artist="Andy Stott", title="Late Loop", kind=EntityKind.ALBUM),
            RecordKey(
                artist=partial.candidate.artist,
                title=partial.candidate.title,
                kind=EntityKind.ALBUM,
            ),
        ).verdict
        is Verdict.MATCH
    )


def test_forced_exposure_search_leaves_out_a_trailing_parenthetical() -> None:
    # The title search is a substring match: the shop prints "Lichtstimme (Soundtrack for a
    # Missing Movie - Part 1)", so a query with its own punctuation found nothing.
    adapter = ForcedExposureAdapter(LookupConfig(), HttpResources())
    key = RecordKey(
        artist="Alva Noto",
        title="Lichtstimme (Soundtrack For A Missing Movie Part 1)",
        kind=EntityKind.ALBUM,
    )
    assert adapter.search_request(key)[1]["search"] == "Lichtstimme"
    plain = RecordKey(artist="Burial", title="Untrue", kind=EntityKind.ALBUM)
    assert adapter.search_request(plain)[1]["search"] == "Untrue"
    bare = RecordKey(artist="X", title="(Untitled)", kind=EntityKind.ALBUM)
    assert adapter.search_request(bare)[1]["search"] == "(Untitled)"


def test_forced_exposure_missing_page_and_other_version() -> None:
    with pytest.raises(SourceError):
        forced_page(b"<html></html>", "https://www.forcedexposure.com/Catalog/missing.html")

    original = RecordKey(artist="Burial", title="Untrue", kind=EntityKind.ALBUM)
    extended = RecordKey(artist="Burial", title="Untrue (Extended Mix)", kind=EntityKind.ALBUM)
    assert compare(original, extended).verdict is Verdict.OTHER_VERSION


@dataclass
class FakeBrowser:
    """Fake browser transport answering with queued responses; the last one repeats."""

    name: str
    answers: list[Response]
    requests: list[Request] = field(default_factory=list)

    async def fetch(self, request: Request) -> Response:
        self.requests.append(request)
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    async def aclose(self) -> None:
        pass


@dataclass
class Ladder:
    """The adapter on a browser-first ladder, its fake browser, and its launch modes."""

    adapter: ForcedExposureAdapter
    browser: FakeBrowser
    modes: list[BrowserMode]
    seen: list[httpx.Request]


def ladder(browser_answers: list[Response], pages: Mapping[str, bytes]) -> Ladder:
    """Build the adapter with the browser first and a mock plain transport serving `pages`."""
    browser = FakeBrowser("browser", browser_answers)
    modes: list[BrowserMode] = []
    seen: list[httpx.Request] = []

    def factory(settings: HttpSettings, proxy: str | None) -> Fetcher:
        modes.append(BrowserMode.of(settings))
        return browser

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if (content := pages.get(str(request.url))) is not None:
            return httpx.Response(200, content=content)
        return httpx.Response(403, content=FLAT_403)

    config = LookupConfig.model_validate(
        {
            "sources": {"forcedexposure": {"rate": 1000, "html_transports": ["browser", "httpx"]}},
            "http": {"retries": 0, "escalation": ["browser"], "headed_fallback": True},
        },
    )
    resources = HttpResources(
        transport=httpx.MockTransport(handler),
        escalations={Escalation.BROWSER: factory},
        installed=lambda package: True,
    )
    return Ladder(ForcedExposureAdapter(config, resources), browser, modes, seen)


async def looked_up(adapter: ForcedExposureAdapter, query: Query) -> Partial:
    try:
        return await adapter.lookup(query, LookupContext(query=query))
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_the_flat_403_of_the_load_balancer_ends_the_ladder_blocked() -> None:
    run = ladder([Response(url=HYPERDUB_54, status=403, content=FLAT_403)], pages={})

    with pytest.raises(BlockedError, match=r"HTTP 403 \(tried browser, httpx\)$"):
        await looked_up(run.adapter, parse_query(HYPERDUB_54))

    assert run.modes == [BrowserMode.HEADLESS]
    assert len(run.browser.requests) == 1


@pytest.mark.asyncio
async def test_a_flat_403_on_the_browser_moves_on_to_the_next_transport() -> None:
    page = (FIXTURES / "forcedexposure/pages/hyperdub_54.html").read_bytes()
    run = ladder(
        [Response(url=HYPERDUB_54, status=403, content=FLAT_403)], pages={HYPERDUB_54: page}
    )

    partial = await looked_up(run.adapter, parse_query(HYPERDUB_54))

    candidate = partial.candidate
    assert isinstance(candidate, RecordCandidate)
    assert candidate.title == "Hyperdub 5.4 EP"
    assert len(run.browser.requests) == 1
    assert [str(request.url) for request in run.seen] == [HYPERDUB_54]


def test_forced_exposure_search_leaves_out_the_written_format_word() -> None:
    adapter = ForcedExposureAdapter(LookupConfig(), HttpResources())
    key = RecordKey(artist="Burial", title="Rival Dealer EP", kind=EntityKind.ALBUM)
    assert adapter.search_request(key)[1]["search"] == "Rival Dealer"
