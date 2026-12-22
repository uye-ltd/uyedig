import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx
import pytest

from uyedig.core import BlockedError, ConfigurationError, SourceError
from uyedig.sources import LookupConfig
from uyedig.sources._http import (
    ClientSpec,
    Fetcher,
    HttpClient,
    HttpResources,
    HttpxFetcher,
    Profile,
    Request,
    Response,
    TransportError,
)
from uyedig.sources.config import Escalation, HttpSettings

pytestmark = pytest.mark.asyncio

URL = "https://shop.example/item"
MISSING = "Chromium is not installed"
PAGE = Response(url=URL, status=200, content=b"<html>ok</html>")
CHALLENGED = Response(url=URL, status=403, content=b"", headers={"cf-mitigated": "challenge"})


@dataclass
class FakeFetcher:
    """Gives its answers in order, the last one repeatedly, each after a turn of the loop."""

    name: str
    answers: list[Response | Exception]
    requests: list[Request] = field(default_factory=list)
    closed: bool = False

    async def fetch(self, request: Request) -> Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        await asyncio.sleep(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def aclose(self) -> None:
        self.closed = True


def client(
    source: str,
    *fetchers: FakeFetcher,
    transports: tuple[str, ...] | None = None,
    installed: bool = True,
) -> HttpClient:
    def factory(fetcher: FakeFetcher) -> Callable[[HttpSettings, str | None], Fetcher]:
        return lambda settings, proxy: fetcher

    settings: dict[str, object] = {"rate": 1000}
    if transports is not None:
        settings["html_transports"] = transports
    config = LookupConfig.model_validate({"sources": {source: settings}, "http": {"retries": 0}})
    resources = HttpResources(
        transport=httpx.MockTransport(lambda _: httpx.Response(403, headers=CHALLENGED.headers)),
        escalations={Escalation(fetcher.name): factory(fetcher) for fetcher in fetchers},
        installed=lambda _: installed,
    )
    return HttpClient(
        ClientSpec(source, Profile.BROWSER), config.client_settings(source), resources
    )


async def test_a_ladder_without_installed_transports_names_them() -> None:
    async with client("phonica", installed=False) as http:
        for _ in range(2):
            with pytest.raises(SourceError) as raised:
                await http.get(URL)

    assert str(raised.value) == (
        "no usable transport (browser unavailable: install the 'browser' extra)"
    )
    assert raised.value.url == URL


async def test_every_missing_transport_is_named_with_its_extra() -> None:
    transports = ("impersonate", "browser", "nodriver")
    async with client("phonica", transports=transports, installed=False) as http:
        with pytest.raises(SourceError) as raised:
            await http.get(URL)

    for step, extra in (
        ("impersonate", "stealth"),
        ("browser", "browser"),
        ("nodriver", "nodriver"),
    ):
        assert f"{step} unavailable: install the '{extra}' extra" in str(raised.value)


async def test_requests_after_the_only_transport_is_dropped_fail_alike() -> None:
    browser = FakeFetcher("browser", [ConfigurationError(MISSING)])

    async with client("phonica", browser) as http:
        for _ in range(2):
            with pytest.raises(SourceError) as raised:
                await http.get(URL)
            assert str(raised.value) == f"no usable transport (browser unavailable: {MISSING})"

    assert len(browser.requests) == 1


async def test_parallel_requests_drop_a_transport_once() -> None:
    browser = FakeFetcher("browser", [ConfigurationError(MISSING)])
    nodriver = FakeFetcher("nodriver", [PAGE, PAGE, PAGE, CHALLENGED])

    async with client("boomkat", browser, nodriver) as http:
        responses = await asyncio.gather(*(http.get(URL) for _ in range(3)))
        with pytest.raises(BlockedError) as raised:
            await http.get(URL)

    assert [response.content for response in responses] == [PAGE.content] * 3
    assert len(browser.requests) == 3
    assert str(raised.value).endswith(f"(tried nodriver; browser unavailable: {MISSING})")


async def test_a_transport_dropped_by_another_request_is_not_started() -> None:
    release = asyncio.Event()

    @dataclass
    class Slow(FakeFetcher):
        async def fetch(self, request: Request) -> Response:
            if request.url.endswith("slow"):
                await release.wait()
                raise TransportError("connection lost")
            return await super().fetch(request)

    impersonate = Slow("impersonate", [CHALLENGED])
    browser = FakeFetcher("browser", [ConfigurationError(MISSING)])
    nodriver = FakeFetcher("nodriver", [PAGE])

    async with client(
        "boomkat",
        impersonate,
        browser,
        nodriver,
        transports=("impersonate", "browser", "nodriver"),
    ) as http:
        slow = asyncio.create_task(http.get(f"{URL}/slow"))
        await http.get(URL)
        release.set()
        response = await slow

    assert response.content == PAGE.content
    assert len(browser.requests) == 1


async def test_dropping_a_transport_keeps_the_remembered_one() -> None:
    # The slow request drops the browser after the other one settled on impersonate.
    started = asyncio.Event()
    release = asyncio.Event()

    @dataclass
    class Slow(FakeFetcher):
        async def fetch(self, request: Request) -> Response:
            if not self.requests:
                self.requests.append(request)
                started.set()
                await release.wait()
                raise ConfigurationError(MISSING)
            return await super().fetch(request)

    browser = Slow("browser", [CHALLENGED])
    impersonate = FakeFetcher("impersonate", [PAGE, SourceError("too large"), PAGE])
    nodriver = FakeFetcher("nodriver", [PAGE])

    async with client(
        "boomkat",
        browser,
        impersonate,
        nodriver,
        transports=("browser", "impersonate", "nodriver"),
    ) as http:
        slow = asyncio.create_task(http.get(f"{URL}/slow"))
        await started.wait()
        await http.get(URL)
        release.set()
        with pytest.raises(SourceError, match="too large"):
            await slow
        await http.get(URL)

    assert len(impersonate.requests) == 3
    assert nodriver.requests == []


async def test_a_failing_close_does_not_keep_the_other_transports_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def failing(fetcher: HttpxFetcher) -> None:
        raise OSError("httpx is gone")

    monkeypatch.setattr(HttpxFetcher, "aclose", failing)
    impersonate = FakeFetcher("impersonate", [PAGE])
    http = client("boomkat", impersonate, transports=("impersonate",))
    await http.get(URL)

    with pytest.raises(OSError, match="httpx is gone"):
        await http.aclose()

    assert impersonate.closed
