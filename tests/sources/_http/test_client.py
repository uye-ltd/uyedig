import asyncio
import contextlib
import random
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import httpx
import pytest
from pydantic import SecretStr

from uyedig.core import (
    BlockedError,
    ConfigurationError,
    NotFoundError,
    RateLimitedError,
    SourceError,
    adapter_time_left,
)
from uyedig.core.deadline import adapter_deadline
from uyedig.sources import (
    CacheSettings,
    Escalation,
    HttpSettings,
    LastfmSettings,
    LookupConfig,
    PerSourceSettings,
)
from uyedig.sources._http import (
    BrowserFetcher,
    BrowserMode,
    ClientSpec,
    Fetcher,
    FetcherFactory,
    HostLimiters,
    HttpClient,
    HttpResources,
    NodriverFetcher,
    Profile,
    Request,
    Response,
    ResponseCache,
    TransportError,
    escalation_steps,
    open_cache,
    redact,
    route,
    route_profile,
    solve,
)
from uyedig.sources._http import client as client_module
from uyedig.sources._http import ladder as ladder_module

NOW = datetime(2026, 11, 12, tzinfo=UTC)
URL = "https://api.example.org/record"
CHALLENGE = b"<html><title>Just a moment...</title></html>"


@dataclass
class FakeTime:
    now: float = 1000.0
    sleeps: list[float] = field(default_factory=list)

    def clock(self) -> float:
        return self.now

    def utcnow(self) -> datetime:
        return NOW + timedelta(seconds=self.now - 1000)

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@dataclass
class Server:
    """MockTransport handler answering with queued responses; the last one repeats."""

    answers: list[httpx.Response | Exception]
    requests: list[httpx.Request] = field(default_factory=list)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


@dataclass
class FakeFetcher:
    name: str
    answers: list[Response | SourceError | ConfigurationError]
    requests: list[Request] = field(default_factory=list)
    closed: bool = False

    async def fetch(self, request: Request) -> Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def aclose(self) -> None:
        self.closed = True


def page(status: int = 200, content: bytes = b"<html>ok</html>") -> Response:
    return Response(url=URL, status=status, content=content)


@dataclass
class Setup:
    server: Server
    time: FakeTime = field(default_factory=FakeTime)
    cache: ResponseCache | None = None
    fetchers: dict[Escalation, FakeFetcher | ConfigurationError] = field(default_factory=dict)
    retries: int = 2
    blocked_ttl: float = 86400
    proxy: str | None = None
    created: list[Escalation] = field(default_factory=list)
    proxies: list[str | None] = field(default_factory=list)
    headless: list[bool] = field(default_factory=list)
    modes: list[BrowserMode] = field(default_factory=list)
    profiles: list[Path | None] = field(default_factory=list)
    profile_dir: Path | None = None
    headed_fallback: bool = False
    resources: HttpResources | None = None
    http: dict[str, object] = field(default_factory=dict)
    source: str = "lastfm"

    def client(
        self,
        profile: Profile = Profile.API,
        secret_params: frozenset[str] = frozenset(),
        escalation: Escalation | None = None,
        required_marker: bytes | None = None,
        refusal_markers: tuple[tuple[str, str], ...] = (),
    ) -> HttpClient:
        def factory(step: Escalation) -> Callable[[HttpSettings, str | None], Fetcher]:
            def create(settings: HttpSettings, proxy: str | None) -> Fetcher:
                self.created.append(step)
                self.proxies.append(proxy)
                self.headless.append(settings.browser_headless)
                self.modes.append(BrowserMode.of(settings))
                self.profiles.append(settings.patchright_profile_dir)
                fetcher = self.fetchers[step]
                if isinstance(fetcher, ConfigurationError):
                    raise fetcher
                return fetcher

            return create

        resources = self.resources = self.resources or HttpResources(
            limiters=HostLimiters(clock=self.time.clock, sleep=self.time.sleep),
            cache=self.cache,
            transport=httpx.MockTransport(self.server),
            escalations={
                step: factory(step) for step in Escalation if step is not Escalation.HTTPX
            },
            installed=lambda package: True,
            sleep=self.time.sleep,
            now=self.time.utcnow,
            rng=random.Random(0),  # noqa: S311 -- seeded test jitter
        )
        http = HttpSettings(
            retries=self.retries,
            escalation=(Escalation.IMPERSONATE, Escalation.BROWSER, Escalation.NODRIVER)
            if escalation is None
            else (escalation,),
            contact="https://c",
            headed_fallback=self.headed_fallback,
            headed_challenge_wait=42,
            patchright_profile_dir=self.profile_dir,
        ).model_copy(update=self.http)
        config = LookupConfig(
            http=http,
            cache=CacheSettings(blocked_ttl=self.blocked_ttl),
            sources=PerSourceSettings(
                lastfm=LastfmSettings(proxy=SecretStr(self.proxy) if self.proxy else None),
            ),
        )
        spec = ClientSpec(
            self.source,
            profile,
            {"x-source": "test"},
            secret_params,
            required_marker,
            refusal_markers,
        )
        return HttpClient(spec, config.client_settings(self.source), resources)


@pytest.mark.asyncio
async def test_api_requests_are_honest_and_cached(tmp_path: Path) -> None:
    setup = Setup(Server([httpx.Response(200, json={"ok": True})]))
    setup.cache = ResponseCache(tmp_path / "cache.sqlite")

    async with setup.client() as client:
        first = await client.get(URL, params={"q": "missing"})
        second = await client.get(URL, params={"q": "missing"})
    setup.cache.close()

    [request] = setup.server.requests
    assert request.headers["user-agent"].startswith("uyedig/")
    assert request.headers["user-agent"].endswith("(+https://c)")
    assert request.headers["x-source"] == "test"
    assert first.json() == second.json() == {"ok": True}


@pytest.mark.asyncio
async def test_clients_of_one_lookup_share_a_browser() -> None:
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]))
    browser = FakeFetcher("browser", [page()])
    setup.fetchers = {Escalation.BROWSER: browser}
    clients = [setup.client(Profile.BROWSER, escalation=Escalation.BROWSER) for _ in range(2)]

    await asyncio.gather(*(client.get(URL) for client in clients))
    for client in clients:
        await client.aclose()

    assert setup.created == [Escalation.BROWSER]
    assert not browser.closed
    assert setup.resources is not None
    await setup.resources.sessions.aclose()
    assert browser.closed


@pytest.mark.asyncio
async def test_a_challenged_headless_browser_retries_headed_and_stays_headed() -> None:
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]), headed_fallback=True)
    browser = FakeFetcher("browser", [page(200, CHALLENGE), page(), page()])
    setup.fetchers = {Escalation.BROWSER: browser}

    async with setup.client(Profile.BROWSER, escalation=Escalation.BROWSER) as client:
        first = await client.get(URL)
        second = await client.get(URL)

    assert first.text == second.text == "<html>ok</html>"
    assert setup.headless == [True, False]
    assert len(browser.requests) == 3


@dataclass
class DeadlineFetcher(FakeFetcher):
    """Records the challenge deadline each request sees, then lets loop time pass."""

    deadlines: list[float] = field(default_factory=list)

    async def fetch(self, request: Request) -> Response:
        self.deadlines.append(solve.challenge_deadline(99))
        await asyncio.sleep(0.01)
        return await super().fetch(request)


@pytest.mark.asyncio
async def test_the_browser_steps_of_a_request_share_one_challenge_wait() -> None:
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]))
    setup.http = {"browser_challenge_wait": 7.0}
    browser = DeadlineFetcher("browser", [page(200, CHALLENGE)])
    nodriver = DeadlineFetcher("nodriver", [page(200, CHALLENGE), page()])
    setup.fetchers = {
        Escalation.IMPERSONATE: FakeFetcher("impersonate", [page(403, CHALLENGE)]),
        Escalation.BROWSER: browser,
        Escalation.NODRIVER: nodriver,
    }

    async with setup.client(Profile.BROWSER) as client:
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(BlockedError):
            await client.get(URL)
        await client.get(URL)

    first = browser.deadlines[0]
    assert first == nodriver.deadlines[0]
    assert started + 7 <= first < started + 8
    assert nodriver.deadlines[1] > first


@pytest.mark.asyncio
async def test_no_transport_starts_without_time_for_one_page_load() -> None:
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]))
    setup.http = {"timeout": 15.0}
    impersonate = FakeFetcher("impersonate", [page(403, CHALLENGE)])
    browser = FakeFetcher("browser", [page()])
    setup.fetchers = {Escalation.IMPERSONATE: impersonate, Escalation.BROWSER: browser}

    async with setup.client(Profile.BROWSER) as client, adapter_deadline(10):
        with pytest.raises(BlockedError, match=r"tried httpx, impersonate; browser skipped: 10 s"):
            await client.get(URL)

    assert len(impersonate.requests) == 1
    assert browser.requests == []


@pytest.mark.asyncio
async def test_album_of_the_year_gives_nodriver_the_whole_solve_wait() -> None:
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]), source="albumoftheyear")
    setup.http = {"browser_auto_solve": True, "browser_solve_wait": 20.0}
    nodriver = DeadlineFetcher("nodriver", [page()])
    setup.fetchers = {
        Escalation.IMPERSONATE: FakeFetcher("impersonate", [page(403, CHALLENGE)]),
        Escalation.BROWSER: FakeFetcher("browser", [page()]),
        Escalation.NODRIVER: nodriver,
    }

    async with setup.client(Profile.BROWSER) as client, adapter_deadline(30):
        started = asyncio.get_running_loop().time()
        await client.get(URL)

    assert setup.server.requests == []
    assert setup.created == [Escalation.NODRIVER]
    assert started + 20 <= nodriver.deadlines[0] < started + 21


@pytest.mark.asyncio
async def test_the_first_transport_of_a_request_runs_however_little_time_is_left() -> None:
    setup = Setup(Server([httpx.Response(200, content=b"<html>ok</html>")]))
    setup.http = {"timeout": 15.0}

    async with setup.client(Profile.BROWSER) as client, adapter_deadline(5):
        response = await client.get(URL)

    assert response.text == "<html>ok</html>"


@pytest.mark.asyncio
async def test_a_headed_fallback_gets_the_challenge_wait_anew() -> None:
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]), headed_fallback=True)
    browser = DeadlineFetcher("browser", [page(200, CHALLENGE), page()])
    setup.fetchers = {Escalation.BROWSER: browser}

    async with setup.client(Profile.BROWSER, escalation=Escalation.BROWSER) as client:
        await client.get(URL)

    headless, headed = browser.deadlines
    assert headed > headless


@pytest.mark.parametrize(("auto_solve", "expected"), [(False, 10.0), (True, 20.0)])
def test_auto_solve_replaces_the_challenge_wait(auto_solve: bool, expected: float) -> None:
    settings = HttpSettings(browser_auto_solve=auto_solve)

    assert client_module.challenge_seconds(settings) == expected


@pytest.mark.asyncio
async def test_a_hidden_browser_neither_falls_back_nor_pauses_the_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pauses: list[str] = []

    @asynccontextmanager
    async def pause() -> AsyncIterator[None]:
        pauses.append("paused")
        yield

    monkeypatch.setattr(ladder_module, "pause_adapter_timeout", pause)
    setup = Setup(
        Server([httpx.Response(403, content=CHALLENGE)]),
        headed_fallback=True,
        http={"browser_headless": False, "browser_hidden": True},
    )
    setup.fetchers = {Escalation.BROWSER: FakeFetcher("browser", [page(200, CHALLENGE)])}

    async with setup.client(Profile.BROWSER, escalation=Escalation.BROWSER) as client:
        with pytest.raises(BlockedError, match=r"tried httpx, browser\)$"):
            await client.get(URL)

    assert setup.modes == [BrowserMode.HIDDEN]
    assert pauses == []


@pytest.mark.asyncio
async def test_a_headless_source_served_headed_neither_falls_back_nor_counts_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pauses: list[str] = []

    @asynccontextmanager
    async def pause() -> AsyncIterator[None]:
        pauses.append("paused")
        yield

    monkeypatch.setattr(ladder_module, "pause_adapter_timeout", pause)
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]), headed_fallback=True)
    browser = FakeFetcher("browser", [page(200, CHALLENGE)])
    setup.fetchers = {Escalation.BROWSER: browser}
    client = setup.client(Profile.BROWSER, escalation=Escalation.BROWSER)
    assert setup.resources is not None
    async with setup.resources.sessions.use(
        Escalation.BROWSER,
        setup.resources.escalations[Escalation.BROWSER],
        client._browser_settings,
        None,
        BrowserMode.HEADED,
    ):
        pass

    async with client:
        with pytest.raises(BlockedError, match=r"tried httpx, browser\[headed\]\)$"):
            await client.get(URL)

    assert setup.headless == [False]
    assert len(browser.requests) == 1
    assert pauses == ["paused"]


@pytest.mark.asyncio
async def test_a_refusal_of_the_address_opens_no_headed_browser() -> None:
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]), headed_fallback=True)
    akamai = page(403, b"<a href='https://errors.edgesuite.net/x'>Access Denied</a>")
    setup.fetchers = {Escalation.BROWSER: FakeFetcher("browser", [akamai])}

    async with setup.client(Profile.BROWSER, escalation=Escalation.BROWSER) as client:
        with pytest.raises(BlockedError, match=r"Akamai block \(tried httpx, browser\)$"):
            await client.get(URL)

    assert setup.headless == [True]


@pytest.mark.asyncio
async def test_a_spec_refusal_marker_blocks_a_flat_403_without_a_headed_retry() -> None:
    body = b"<html><head><title>403 Forbidden</title></head></html>"
    markers = (("<title>403 forbidden</title>", "HTTP 403"),)
    setup = Setup(Server([httpx.Response(403, content=body)]), headed_fallback=True)
    setup.fetchers = {Escalation.BROWSER: FakeFetcher("browser", [page(403, body)])}

    async with setup.client(
        Profile.BROWSER,
        escalation=Escalation.BROWSER,
        refusal_markers=markers,
    ) as client:
        with pytest.raises(BlockedError, match=r"HTTP 403 \(tried httpx, browser\)$"):
            await client.get(URL)

    assert setup.headless == [True]


@pytest.mark.asyncio
async def test_a_headed_fallback_that_meets_a_challenge_is_blocked() -> None:
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]), headed_fallback=True)
    setup.fetchers = {Escalation.BROWSER: FakeFetcher("browser", [page(200, CHALLENGE)])}

    async with setup.client(Profile.BROWSER, escalation=Escalation.BROWSER) as client:
        with pytest.raises(BlockedError, match=r"tried httpx, browser, browser\[headed\]\)$"):
            await client.get(URL)


@pytest.mark.asyncio
async def test_a_missing_page_state_does_not_open_a_headed_browser() -> None:
    setup = Setup(Server([httpx.Response(200, content=b"<html>wait</html>")]), headed_fallback=True)
    setup.fetchers = {Escalation.BROWSER: FakeFetcher("browser", [page(200, b"<html>no</html>")])}

    async with setup.client(
        Profile.BROWSER,
        escalation=Escalation.BROWSER,
        required_marker=b"ready",
    ) as client:
        with pytest.raises(
            SourceError,
            match=r"required page state missing \(tried httpx, browser\)",
        ):
            await client.get(URL)

    assert setup.headless == [True]


@pytest.mark.asyncio
async def test_a_request_marker_overrides_the_spec_marker_for_one_request() -> None:
    setup = Setup(
        Server(
            [
                httpx.Response(200, content=b"<html>plain page</html>"),
                httpx.Response(200, content=b"<html>plain and ready</html>"),
            ],
        ),
    )

    async with setup.client(required_marker=b"plain") as client:
        with pytest.raises(SourceError, match="required page state missing"):
            await client.get(URL, required_marker=b"ready")
        assert b"plain and ready" in (await client.get(URL, required_marker=b"ready")).content

    assert len(setup.server.requests) == 2


@pytest.mark.asyncio
async def test_a_cached_page_without_the_request_marker_is_fetched_again(tmp_path: Path) -> None:
    setup = Setup(
        Server(
            [
                httpx.Response(200, content=b"<html>plain page</html>"),
                httpx.Response(200, content=b"<html>plain and ready</html>"),
            ],
        ),
    )
    setup.cache = ResponseCache(tmp_path / "cache.sqlite")

    async with setup.client() as client:
        assert b"plain page" in (await client.get(URL)).content
        assert b"plain and ready" in (await client.get(URL, required_marker=b"ready")).content
    setup.cache.close()

    assert len(setup.server.requests) == 2


@pytest.mark.asyncio
async def test_not_found_is_raised_and_cached(tmp_path: Path) -> None:
    setup = Setup(Server([httpx.Response(404)]))
    setup.cache = ResponseCache(tmp_path / "cache.sqlite")

    async with setup.client() as client:
        for _ in range(2):
            with pytest.raises(NotFoundError) as raised:
                await client.get(URL)
    setup.cache.close()

    assert raised.value.url == URL
    assert len(setup.server.requests) == 1


@pytest.mark.asyncio
async def test_a_required_marker_does_not_hide_a_missing_page(tmp_path: Path) -> None:
    setup = Setup(Server([httpx.Response(404, content=b"<html>no such page</html>")]))
    setup.cache = ResponseCache(tmp_path / "cache.sqlite")

    async with setup.client() as client:
        for _ in range(2):
            with pytest.raises(NotFoundError):
                await client.get(URL, required_marker=b"ready")
    setup.cache.close()

    assert len(setup.server.requests) == 1


@pytest.mark.asyncio
async def test_retry_after_is_honoured(tmp_path: Path) -> None:
    server = Server(
        [httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200, text="ok")],
    )
    setup = Setup(server)
    setup.cache = ResponseCache(tmp_path / "cache.sqlite", clock=setup.time.clock)

    async with setup.client() as client:
        response = await client.get(URL)
        assert await setup.cache.rate_limit_deadline("api.example.org") is None
    setup.cache.close()

    assert response.text == "ok"
    assert 7.0 in setup.time.sleeps
    assert len(server.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("header", ["600", "Thu, 12 Nov 2026 00:10:00 GMT"])
async def test_rate_limit_survives_reopening_the_cache(tmp_path: Path, header: str) -> None:
    path = tmp_path / "cache.sqlite"
    first = Setup(Server([httpx.Response(429, headers={"Retry-After": header})]))
    first.cache = ResponseCache(path)
    async with first.client() as client:
        with pytest.raises(RateLimitedError, match=r"^asked to wait 600 s$"):
            await client.get(URL)
        deadline = await first.cache.rate_limit_deadline("api.example.org")
        assert deadline == NOW.timestamp() + 600
    first.cache.close()

    second = Setup(Server([httpx.Response(200, text="ok")]))
    second.cache = ResponseCache(path)
    second.time.now += 20
    async with second.client() as client:
        with pytest.raises(RateLimitedError, match=r"^asked to wait 580 s$"):
            await client.get(URL)
        assert not second.server.requests
        assert not second.time.sleeps

        assert (await client.get("https://other.example.org/record")).text == "ok"
        assert await second.cache.rate_limit_deadline("api.example.org") == deadline

        second.time.now += 581
        assert (await client.get(URL)).text == "ok"
        assert await second.cache.rate_limit_deadline("api.example.org") is None
        assert (await client.get(f"{URL}/next")).text == "ok"
    second.cache.close()
    assert len(second.server.requests) == 3


@pytest.mark.asyncio
async def test_short_window_is_stored_even_when_retries_are_disabled(tmp_path: Path) -> None:
    setup = Setup(Server([httpx.Response(429, headers={"Retry-After": "7"})]), retries=0)
    setup.cache = ResponseCache(tmp_path / "cache.sqlite")
    async with setup.client() as client:
        with pytest.raises(RateLimitedError, match="too many requests"):
            await client.get(URL)
        assert await setup.cache.rate_limit_deadline("api.example.org") == NOW.timestamp() + 7
        assert not setup.time.sleeps
        with pytest.raises(RateLimitedError, match="too many requests"):
            await client.get(URL)
    setup.cache.close()
    assert setup.time.sleeps == [7.0]
    assert len(setup.server.requests) == 2


@dataclass
class GatedTime(FakeTime):
    """Fake time whose first sleep lasts until the gate opens; it does not advance the clock."""

    asleep: asyncio.Event = field(default_factory=asyncio.Event)
    gate: asyncio.Event = field(default_factory=asyncio.Event)

    async def sleep(self, seconds: float) -> None:
        if self.asleep.is_set():
            await super().sleep(seconds)
            return
        self.asleep.set()
        await self.gate.wait()


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [False, True])
async def test_parallel_requests_wait_out_a_short_window(tmp_path: Path, cached: bool) -> None:
    time = GatedTime()

    def respond(request: httpx.Request) -> httpx.Response:
        if time.now < 1001:
            return httpx.Response(429, headers={"Retry-After": "1"})
        return httpx.Response(200, text="ok")

    cache = ResponseCache(tmp_path / "cache.sqlite") if cached else None
    setup = Setup(Server([]), time=time, cache=cache)
    setup.resources = HttpResources(
        limiters=HostLimiters(clock=time.clock, sleep=time.sleep),
        cache=cache,
        transport=httpx.MockTransport(respond),
        sleep=time.sleep,
        now=time.utcnow,
    )
    async with setup.client() as client:
        first = asyncio.create_task(client.get(URL))
        await time.asleep.wait()
        others = await asyncio.gather(
            *(client.get(f"{URL}/{number}") for number in range(3)), return_exceptions=True
        )
        time.gate.set()
        results = [await first, *others]
    if cache is not None:
        cache.close()

    assert [getattr(result, "text", result) for result in results] == ["ok"] * 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extension", "sleeps"), [(5.0, [5.0, 5.0]), (40.0, [40.0])], ids=["short", "too long"]
)
async def test_an_extended_window_is_waited_out_within_max_retry_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extension: float, sleeps: list[float]
) -> None:
    setup = Setup(Server([httpx.Response(200, text="ok")]))
    cache = setup.cache = ResponseCache(tmp_path / "cache.sqlite")
    fake_sleep = setup.time.sleep

    async def sleep(seconds: float) -> None:
        await fake_sleep(seconds)
        if len(setup.time.sleeps) == 1:
            await cache.extend_rate_limit(
                "api.example.org", setup.time.utcnow().timestamp() + extension
            )

    monkeypatch.setattr(setup.time, "sleep", sleep)
    await cache.extend_rate_limit("api.example.org", NOW.timestamp() + extension)
    async with setup.client() as client:
        if len(sleeps) == 1:
            with pytest.raises(RateLimitedError, match=r"^asked to wait 40 s$") as raised:
                await client.get(URL)
            assert raised.value.retry_at == NOW + timedelta(seconds=80)
        else:
            assert (await client.get(URL)).text == "ok"
    cache.close()

    assert setup.time.sleeps == sleeps


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [False, True])
async def test_a_rate_limit_longer_than_the_adapter_budget_is_reported_at_once(
    tmp_path: Path, cached: bool
) -> None:
    setup = Setup(Server([httpx.Response(429, headers={"Retry-After": "7"})]))
    setup.cache = ResponseCache(tmp_path / "cache.sqlite") if cached else None
    async with setup.client() as client, adapter_deadline(5):
        for _ in range(2):
            with pytest.raises(RateLimitedError, match=r"^asked to wait 7 s$") as raised:
                await client.get(URL)
            assert raised.value.retry_at == setup.time.utcnow() + timedelta(seconds=7)
    if setup.cache is not None:
        setup.cache.close()

    assert 7.0 not in setup.time.sleeps
    assert len(setup.server.requests) == (1 if cached else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "error", "message"),
    [
        (httpx.Response(503, headers={"Retry-After": "7"}), SourceError, "HTTP 503"),
        (httpx.Response(502), SourceError, "HTTP 502"),
        (httpx.Response(429), RateLimitedError, "too many requests"),
        (httpx.ConnectError("refused"), TransportError, "refused"),
    ],
)
async def test_a_retry_that_does_not_fit_the_adapter_budget_reports_the_original_error(
    answer: httpx.Response | Exception, error: type[SourceError], message: str
) -> None:
    setup = Setup(Server([answer]), http={"retry_base": 30.0})
    async with setup.client() as client, adapter_deadline(5):
        with pytest.raises(error, match=message) as raised:
            await client.get(URL)

    assert type(raised.value) is error
    assert not setup.time.sleeps
    assert len(setup.server.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "attempts"),
    [
        (httpx.ReadTimeout("silent"), 1),
        (httpx.ConnectTimeout("silent"), 1),
        (httpx.ReadError("cut"), 3),
    ],
)
async def test_a_timed_out_request_goes_to_the_next_transport_without_retries(
    failure: httpx.TransportError, attempts: int
) -> None:
    setup = Setup(Server([failure]))
    impersonate = FakeFetcher("impersonate", [page()])
    setup.fetchers = {Escalation.IMPERSONATE: impersonate}

    async with setup.client(Profile.BROWSER, escalation=Escalation.IMPERSONATE) as client:
        response = await client.get(URL)

    assert response.status == 200
    assert len(setup.server.requests) == attempts
    assert len(impersonate.requests) == 1


@pytest.mark.asyncio
async def test_a_timed_out_request_is_retried_without_another_transport() -> None:
    setup = Setup(Server([httpx.ReadTimeout("silent"), httpx.Response(200, json={})]))

    async with setup.client() as client:
        assert (await client.get(URL)).status == 200

    assert len(setup.server.requests) == 2


@pytest.mark.asyncio
async def test_a_timed_out_request_is_retried_when_the_remote_step_cannot_carry_it() -> None:
    setup = Setup(
        Server([httpx.ReadTimeout("silent"), httpx.Response(200, content=b"<html>ok</html>")]),
        http={"browser_backend": "trawl"},
    )
    client = setup.client(Profile.BROWSER, frozenset({"token"}), escalation=Escalation.BROWSER)

    async with client:
        assert (await client.get(URL, params={"token": "secret"})).status == 200

    assert len(setup.server.requests) == 2


class Slot(asyncio.Semaphore):
    """One remote HTML slot that reports when a request queues for it."""

    def __init__(self) -> None:
        super().__init__(1)
        self.queued = asyncio.Event()

    async def acquire(self) -> Literal[True]:
        if self.locked():
            self.queued.set()
        return await super().acquire()


def remote_client(
    handle: Callable[[httpx.Request], Coroutine[None, None, httpx.Response]],
    resources: HttpResources,
) -> HttpClient:
    """Return a client that reads pages through FlareSolverr only."""
    resources.transport = httpx.MockTransport(handle)
    config = LookupConfig.model_validate(
        {
            "http": {"browser_backend": "flaresolverr", "flaresolverr_url": "http://solver/v1"},
            "sources": {"bandcamp": {"html_transports": ["browser"]}},
        }
    )
    return HttpClient(
        ClientSpec("bandcamp", Profile.BROWSER), config.client_settings("bandcamp"), resources
    )


def solved() -> httpx.Response:
    solution = {"url": URL, "status": 200, "response": "<html>ok</html>"}
    return httpx.Response(200, json={"status": "ok", "solution": solution})


@pytest.mark.asyncio
async def test_queueing_for_a_remote_slot_does_not_spend_the_adapter_budget() -> None:
    left: list[float | None] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        left.append(adapter_time_left())
        return solved()

    slot = Slot()
    resources = HttpResources(remote_html_slots=slot)
    async with remote_client(handle, resources) as client, adapter_deadline(10):
        async with slot:
            task = asyncio.create_task(client.get(URL))
            await slot.queued.wait()
            assert adapter_time_left() is None
        assert (await task).ok

    [during_fetch] = left
    assert during_fetch is not None
    assert not slot.locked()


@pytest.mark.asyncio
async def test_a_cancelled_request_gives_its_remote_slot_back() -> None:
    fetching = asyncio.Event()

    async def handle(request: httpx.Request) -> httpx.Response:
        fetching.set()
        await asyncio.Event().wait()
        return solved()

    slot = Slot()
    resources = HttpResources(remote_html_slots=slot)
    async with remote_client(handle, resources) as client, adapter_deadline(10):
        async with slot:
            queued = asyncio.create_task(client.get(URL))
            await slot.queued.wait()
            assert adapter_time_left() is None
            queued.cancel()
            with pytest.raises(asyncio.CancelledError):
                await queued
            assert adapter_time_left() is not None
        assert not slot.locked()

        active = asyncio.create_task(client.get(URL))
        await fetching.wait()
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active

    assert not slot.locked()


@pytest.mark.asyncio
async def test_a_window_found_after_queueing_is_waited_out_without_the_slot(tmp_path: Path) -> None:
    time = FakeTime()
    slot = Slot()
    held: list[bool] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        return solved()

    async def sleep(seconds: float) -> None:
        held.append(slot.locked())
        await time.sleep(seconds)

    with contextlib.closing(ResponseCache(tmp_path / "cache.sqlite")) as cache:
        resources = HttpResources(cache=cache, sleep=sleep, now=time.utcnow, remote_html_slots=slot)
        async with remote_client(handle, resources) as client, adapter_deadline(10):
            async with slot:
                task = asyncio.create_task(client.get(URL))
                await slot.queued.wait()
                assert adapter_time_left() is None
                await cache.extend_rate_limit("api.example.org", NOW.timestamp() + 7)
            assert (await task).ok

    assert held == [False]
    assert time.sleeps == [7.0]


@pytest.mark.asyncio
async def test_in_flight_success_does_not_clear_another_clients_new_window(tmp_path: Path) -> None:
    path = tmp_path / "cache.sqlite"
    started = asyncio.Event()
    finish = asyncio.Event()

    async def succeed(request: httpx.Request) -> httpx.Response:
        started.set()
        await finish.wait()
        return httpx.Response(200)

    with (
        contextlib.closing(ResponseCache(path)) as first_cache,
        contextlib.closing(ResponseCache(path)) as second_cache,
    ):
        await first_cache.extend_rate_limit("api.example.org", NOW.timestamp() - 1)
        first = HttpClient(
            ClientSpec("lastfm"),
            LookupConfig().client_settings("lastfm"),
            HttpResources(
                cache=first_cache, transport=httpx.MockTransport(succeed), now=lambda: NOW
            ),
        )
        second = Setup(
            Server([httpx.Response(429, headers={"Retry-After": "600"})]),
            cache=second_cache,
        )
        async with first, second.client() as limited, asyncio.TaskGroup() as tasks:
            success = tasks.create_task(first.get(URL))
            await started.wait()
            with pytest.raises(RateLimitedError, match="asked to wait 600 s"):
                await limited.get(URL)
            finish.set()

        assert success.result().ok
        assert await first_cache.rate_limit_deadline("api.example.org") == NOW.timestamp() + 600


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [{}, {"Retry-After": "invalid"}])
async def test_unusable_retry_after_is_not_stored(tmp_path: Path, headers: dict[str, str]) -> None:
    setup = Setup(Server([httpx.Response(429, headers=headers)]))
    setup.cache = ResponseCache(tmp_path / "cache.sqlite")
    async with setup.client() as client:
        with pytest.raises(RateLimitedError, match="too many requests"):
            await client.get(URL)
        assert await setup.cache.rate_limit_deadline("api.example.org") is None
    setup.cache.close()
    assert len(setup.server.requests) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_rate_limit_without_an_open_cache(tmp_path: Path, enabled: bool) -> None:
    path = tmp_path / "cache.sqlite"
    cache = open_cache(CacheSettings(enabled=enabled, path=None if enabled else path))
    server = Server([httpx.Response(429, headers={"Retry-After": "600"})])
    assert cache is None
    for _ in range(2):
        async with Setup(server, cache=cache).client() as client:
            with pytest.raises(RateLimitedError, match=r"^asked to wait 600 s$"):
                await client.get(URL)
    assert len(server.requests) == 2
    assert not path.exists()


@pytest.mark.asyncio
async def test_redirect_attributes_rate_limit_to_the_response_host(tmp_path: Path) -> None:
    target = "https://target.example.org/record"
    setup = Setup(
        Server(
            [
                httpx.Response(302, headers={"Location": target}),
                httpx.Response(429, headers={"Retry-After": "600"}),
                httpx.Response(302, headers={"Location": target}),
                httpx.Response(200),
            ]
        )
    )
    setup.cache = ResponseCache(tmp_path / "cache.sqlite")
    async with setup.client() as client:
        with pytest.raises(RateLimitedError, match="asked to wait 600 s"):
            await client.get(URL)
        assert await setup.cache.rate_limit_deadline("api.example.org") is None
        assert await setup.cache.rate_limit_deadline("target.example.org") == NOW.timestamp() + 600
        with pytest.raises(RateLimitedError, match="asked to wait 600 s"):
            await client.get(target)
        assert len(setup.server.requests) == 2

        setup.time.now += 601
        assert (await client.get(URL)).ok
        assert await setup.cache.rate_limit_deadline("target.example.org") is None
    setup.cache.close()


@pytest.mark.asyncio
async def test_persistent_rate_limit_is_reported() -> None:
    setup = Setup(Server([httpx.Response(429)]))

    async with setup.client() as client:
        with pytest.raises(RateLimitedError, match="too many requests"):
            await client.get(URL)

    assert len(setup.server.requests) == 3


@pytest.mark.asyncio
async def test_too_long_retry_after_gives_up_at_once() -> None:
    setup = Setup(Server([httpx.Response(503, headers={"Retry-After": "3600"})]))

    async with setup.client() as client:
        with pytest.raises(RateLimitedError, match="asked to wait 3600 s"):
            await client.get(URL)

    assert len(setup.server.requests) == 1


@pytest.mark.asyncio
async def test_server_errors_are_retried_with_backoff() -> None:
    setup = Setup(Server([httpx.Response(502), httpx.Response(200, text="ok")]))

    async with setup.client() as client:
        response = await client.get(URL)

    assert response.text == "ok"
    assert any(0 <= wait <= 1.0 for wait in setup.time.sleeps)


@pytest.mark.asyncio
async def test_other_errors_are_not_retried() -> None:
    setup = Setup(Server([httpx.Response(400)]))

    async with setup.client() as client:
        with pytest.raises(SourceError, match="HTTP 400"):
            await client.get(URL)

    assert len(setup.server.requests) == 1


@pytest.mark.asyncio
async def test_network_errors_are_retried_then_raised_without_secrets() -> None:
    refused = httpx.ConnectError("refused")
    setup = Setup(Server([refused, httpx.Response(200, text="ok")]))
    failing = Setup(Server([refused]))

    async with setup.client() as client:
        recovered = await client.get(URL)
    async with failing.client(secret_params=frozenset({"api_key"})) as client:
        with pytest.raises(TransportError) as raised:
            await client.get(URL, params={"api_key": "s3cret", "q": "x"})

    assert recovered.text == "ok"
    assert len(failing.server.requests) == 3
    assert raised.value.url == f"{URL}?q=x"


@pytest.mark.asyncio
async def test_secret_parameters_are_sent_but_not_exposed() -> None:
    setup = Setup(Server([httpx.Response(200), httpx.Response(500)]))

    async with setup.client(secret_params=frozenset({"api_key"})) as client:
        response = await client.get(URL, params={"q": "x", "api_key": "s3cret"})
        with pytest.raises(SourceError) as raised:
            await client.request("POST", URL, params={"api_key": "s3cret"}, body=b"{}")

    assert setup.server.requests[0].url.params["api_key"] == "s3cret"
    assert response.url == f"{URL}?q=x"
    assert raised.value.url == URL


@pytest.mark.asyncio
async def test_browser_profile_escalates_and_stays_escalated() -> None:
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]))
    impersonate = FakeFetcher("impersonate", [page()])
    setup.fetchers = {Escalation.IMPERSONATE: impersonate}

    client = setup.client(Profile.BROWSER, escalation=Escalation.IMPERSONATE)
    async with client:
        first = await client.get(URL)
        second = await client.get(URL)

    assert first.text == second.text == "<html>ok</html>"
    assert len(setup.server.requests) == 1
    assert len(impersonate.requests) == 2
    assert setup.server.requests[0].headers["user-agent"].startswith("Mozilla/5.0")
    assert impersonate.closed


@pytest.mark.asyncio
async def test_blocked_when_every_transport_meets_a_challenge() -> None:
    setup = Setup(Server([httpx.Response(503, content=CHALLENGE)]))
    setup.fetchers = {
        Escalation.IMPERSONATE: FakeFetcher("impersonate", [page(403, CHALLENGE)]),
        Escalation.BROWSER: FakeFetcher("browser", [page(200, CHALLENGE)]),
        Escalation.NODRIVER: FakeFetcher("nodriver", [page(200, CHALLENGE)]),
    }

    async with setup.client(Profile.BROWSER) as client:
        with pytest.raises(
            BlockedError,
            match=r"tried httpx, impersonate, browser, nodriver",
        ) as raised:
            await client.get(URL)

    assert raised.value.url == URL
    assert len(setup.server.requests) == 1


@pytest.mark.asyncio
async def test_last_transport_failure_preserves_the_observed_challenge() -> None:
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]), retries=0)
    setup.fetchers = {
        Escalation.IMPERSONATE: FakeFetcher("impersonate", [TransportError("no document")]),
    }

    async with setup.client(Profile.BROWSER, escalation=Escalation.IMPERSONATE) as client:
        with pytest.raises(
            BlockedError,
            match=r"Cloudflare challenge .*impersonate failed: no document",
        ) as raised:
            await client.get(URL)

    assert raised.value.url == URL


@pytest.mark.asyncio
async def test_escalated_transport_errors_carry_the_url() -> None:
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]), retries=0)
    setup.fetchers = {Escalation.IMPERSONATE: FakeFetcher("impersonate", [SourceError("boom")])}

    async with setup.client(Profile.BROWSER, escalation=Escalation.IMPERSONATE) as client:
        with pytest.raises(SourceError, match="boom") as raised:
            await client.get(URL)

    assert raised.value.url == URL


@pytest.mark.asyncio
async def test_unavailable_browser_falls_through_to_next_transport() -> None:
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]), retries=0)
    setup.fetchers = {
        Escalation.IMPERSONATE: FakeFetcher("impersonate", [page(403, CHALLENGE)]),
        Escalation.BROWSER: FakeFetcher("browser", [TransportError("no document")]),
        Escalation.NODRIVER: FakeFetcher("nodriver", [page()]),
    }

    async with setup.client(Profile.BROWSER) as client:
        response = await client.get(URL)

    assert response.text == "<html>ok</html>"
    assert setup.created == [Escalation.IMPERSONATE, Escalation.BROWSER, Escalation.NODRIVER]


@pytest.mark.asyncio
async def test_missing_required_page_state_tries_next_transport() -> None:
    setup = Setup(Server([httpx.Response(200, content=b"<html>challenge</html>")]))
    setup.fetchers = {
        Escalation.IMPERSONATE: FakeFetcher("impersonate", [page(200, b"<script>ready</script>")]),
    }

    async with setup.client(
        Profile.BROWSER,
        escalation=Escalation.IMPERSONATE,
        required_marker=b"ready",
    ) as client:
        response = await client.get(URL)

    assert response.text == "<script>ready</script>"


@pytest.mark.asyncio
async def test_api_profile_never_escalates() -> None:
    setup = Setup(Server([httpx.Response(403, headers={"cf-mitigated": "challenge"})]))

    async with setup.client() as client:
        with pytest.raises(BlockedError, match=r"Cloudflare challenge \(tried httpx\)"):
            await client.get(URL)


MISSING = "Chromium for Playwright is not installed: run 'playwright install chromium'"


@pytest.mark.asyncio
async def test_an_unavailable_step_ends_the_ladder_as_blocked() -> None:
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]))
    impersonate = FakeFetcher("impersonate", [page(403, CHALLENGE)])
    setup.fetchers = {
        Escalation.IMPERSONATE: impersonate,
        Escalation.BROWSER: ConfigurationError(MISSING),
        Escalation.NODRIVER: FakeFetcher("nodriver", [page(403, CHALLENGE)]),
    }

    async with setup.client(Profile.BROWSER) as client:
        for _ in range(2):
            with pytest.raises(BlockedError) as raised:
                await client.get(URL)

    assert str(raised.value) == (
        f"Cloudflare challenge (tried httpx, impersonate, nodriver; browser unavailable: {MISSING})"
    )
    assert raised.value.url == URL
    assert setup.created == [Escalation.IMPERSONATE, Escalation.BROWSER, Escalation.NODRIVER]


@pytest.mark.asyncio
async def test_a_step_failing_on_first_use_is_dropped_and_closed() -> None:
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]))
    browser = FakeFetcher("browser", [ConfigurationError(MISSING)])
    setup.fetchers = {
        Escalation.IMPERSONATE: FakeFetcher("impersonate", [page(403, CHALLENGE)]),
        Escalation.BROWSER: browser,
        Escalation.NODRIVER: FakeFetcher("nodriver", [page(403, CHALLENGE)]),
    }

    async with setup.client(Profile.BROWSER) as client:
        with pytest.raises(
            BlockedError,
            match="tried httpx, impersonate, nodriver; browser unavailable",
        ):
            await client.get(URL)
        with pytest.raises(
            BlockedError,
            match="tried httpx, impersonate, nodriver; browser unavailable",
        ):
            await client.get(URL)

    assert browser.closed
    assert len(browser.requests) == 1


@pytest.mark.asyncio
async def test_an_explicitly_chosen_step_that_cannot_run_is_a_configuration_error() -> None:
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]))
    setup.fetchers = {
        Escalation.IMPERSONATE: FakeFetcher("impersonate", [page(403, CHALLENGE)]),
        Escalation.BROWSER: ConfigurationError(MISSING),
    }

    async with setup.client(Profile.BROWSER, escalation=Escalation.BROWSER) as client:
        with pytest.raises(BlockedError, match="browser unavailable"):
            await client.get(URL)


@pytest.mark.asyncio
async def test_blocked_pages_are_cached_for_blocked_ttl(tmp_path: Path) -> None:
    setup = Setup(Server([httpx.Response(403, headers={"cf-mitigated": "challenge"})]))
    setup.cache = ResponseCache(tmp_path / "cache.sqlite", clock=setup.time.clock)

    async with setup.client() as client:
        with pytest.raises(BlockedError, match=r"\(tried httpx\)$"):
            await client.get(URL)
        with pytest.raises(BlockedError, match=r"\(tried httpx\) \(cached\)$") as cached:
            await client.get(URL)
        setup.time.now += 86401
        with pytest.raises(BlockedError, match=r"\(tried httpx\)$"):
            await client.get(URL)
    setup.cache.close()

    assert cached.value.url == URL
    assert len(setup.server.requests) == 2


@pytest.mark.asyncio
async def test_a_block_with_a_step_skipped_for_time_is_not_cached(tmp_path: Path) -> None:
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]))
    setup.http = {"timeout": 15.0}
    setup.cache = ResponseCache(tmp_path / "cache.sqlite", clock=setup.time.clock)
    impersonate = FakeFetcher("impersonate", [page(403, CHALLENGE)])
    setup.fetchers = {
        Escalation.IMPERSONATE: impersonate,
        Escalation.BROWSER: FakeFetcher("browser", [page()]),
    }

    async with setup.client(Profile.BROWSER) as client:
        for _ in range(2):
            async with adapter_deadline(10):
                with pytest.raises(BlockedError, match=r"browser skipped") as raised:
                    await client.get(URL)
            assert "(cached)" not in str(raised.value)
    setup.cache.close()

    assert len(impersonate.requests) == 2


@pytest.mark.asyncio
async def test_a_block_with_a_later_step_failing_is_not_cached(tmp_path: Path) -> None:
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]), retries=0)
    setup.cache = ResponseCache(tmp_path / "cache.sqlite", clock=setup.time.clock)
    impersonate = FakeFetcher("impersonate", [page(403, CHALLENGE)])
    setup.fetchers = {
        Escalation.IMPERSONATE: impersonate,
        Escalation.BROWSER: FakeFetcher("browser", [TransportError("no document")]),
        Escalation.NODRIVER: FakeFetcher("nodriver", [page(200, CHALLENGE)]),
    }

    async with setup.client(Profile.BROWSER) as client:
        for _ in range(2):
            with pytest.raises(BlockedError, match=r"browser failed") as raised:
                await client.get(URL)
            assert "(cached)" not in str(raised.value)
    setup.cache.close()

    assert len(impersonate.requests) == 2


@pytest.mark.asyncio
async def test_failures_of_one_request_do_not_leak_into_the_next() -> None:
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]), retries=0)
    setup.fetchers = {
        Escalation.IMPERSONATE: FakeFetcher("impersonate", [page(403, CHALLENGE)]),
        Escalation.BROWSER: FakeFetcher(
            "browser",
            [TransportError("first"), TransportError("second")],
        ),
        Escalation.NODRIVER: FakeFetcher("nodriver", [page(200, CHALLENGE)]),
    }

    async with setup.client(Profile.BROWSER) as client:
        with pytest.raises(BlockedError, match=r"browser failed: first"):
            await client.get(URL)
        with pytest.raises(BlockedError) as second:
            await client.get(URL)

    assert "second" in str(second.value)
    assert "first" not in str(second.value)


@pytest.mark.asyncio
async def test_a_block_on_another_route_is_not_reused(tmp_path: Path) -> None:
    setup = Setup(Server([httpx.Response(403, headers={"cf-mitigated": "challenge"})]))
    setup.cache = ResponseCache(tmp_path / "cache.sqlite", clock=setup.time.clock)

    async with setup.client() as client:
        with pytest.raises(BlockedError, match=r"\(tried httpx\)$"):
            await client.get(URL)
    setup.proxy = "direct"
    async with setup.client() as client:
        with pytest.raises(BlockedError, match=r"\(tried httpx\)$"):
            await client.get(URL)
        with pytest.raises(BlockedError, match=r"\(cached\)$"):
            await client.get(URL)
    setup.cache.close()

    assert len(setup.server.requests) == 2


@pytest.mark.asyncio
async def test_a_block_cached_under_other_launch_settings_is_not_reused(tmp_path: Path) -> None:
    setup = Setup(Server([httpx.Response(403, headers={"cf-mitigated": "challenge"})]))
    setup.cache = ResponseCache(tmp_path / "cache.sqlite", clock=setup.time.clock)
    setup.fetchers = {Escalation.BROWSER: FakeFetcher("browser", [page(403, CHALLENGE)])}
    setup.http = {"browser_args": ("--disable-features=Translate",)}

    async with setup.client(Profile.BROWSER, escalation=Escalation.BROWSER) as client:
        with pytest.raises(BlockedError, match=r"\(tried httpx, browser\)$"):
            await client.get(URL)
    setup.http["browser_window_size"] = "1280x720"
    async with setup.client(Profile.BROWSER, escalation=Escalation.BROWSER) as client:
        with pytest.raises(BlockedError, match=r"\(tried httpx, browser\)$"):
            await client.get(URL)
    setup.http["browser_mask_headless"] = False
    async with setup.client(Profile.BROWSER, escalation=Escalation.BROWSER) as client:
        with pytest.raises(BlockedError, match=r"\(tried httpx, browser\)$"):
            await client.get(URL)
    setup.cache.close()

    assert len(setup.server.requests) == 3


@pytest.mark.parametrize("build", [client_module._browser, client_module._nodriver])
@pytest.mark.parametrize(
    ("changes", "masked"),
    [
        ({}, True),
        ({"browser_mask_headless": False}, False),
        ({"browser_headless": False}, False),
        ({"browser_headless": False, "browser_hidden": True}, False),
    ],
)
def test_the_mask_setting_reaches_a_headless_browser_only(
    build: FetcherFactory,
    changes: dict[str, object],
    masked: bool,
) -> None:
    fetcher = build(HttpSettings.model_validate(changes), None)

    assert isinstance(fetcher, (BrowserFetcher, NodriverFetcher))
    assert fetcher._mask_headless is masked


@pytest.mark.asyncio
async def test_escalation_steps_use_the_source_proxy() -> None:
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]))
    setup.fetchers = {Escalation.IMPERSONATE: FakeFetcher("impersonate", [page()])}
    setup.proxy = "http://user:secret@proxy.example:8080"

    async with setup.client(Profile.BROWSER, escalation=Escalation.IMPERSONATE) as client:
        await client.get(URL)

    assert setup.proxies == ["http://user:secret@proxy.example:8080"]


@pytest.mark.parametrize(
    ("proxy", "profile"),
    [(None, "browser"), ("direct", "browser-direct")],
)
@pytest.mark.asyncio
async def test_each_route_uses_its_own_persistent_profile(
    tmp_path: Path,
    proxy: str | None,
    profile: str,
) -> None:
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]), proxy=proxy)
    setup.profile_dir = tmp_path / "browser"
    setup.fetchers = {Escalation.BROWSER: FakeFetcher("browser", [page()])}

    async with setup.client(Profile.BROWSER, escalation=Escalation.BROWSER) as client:
        await client.get(URL)

    assert setup.profiles == [tmp_path / profile]


@pytest.mark.parametrize(
    ("directory", "route_name", "expected"),
    [
        (None, "direct", None),
        (Path("p"), "environment", Path("p")),
        (Path("a/p"), "direct", Path("a/p-direct")),
        (Path("p"), "http://proxy.example:8080", Path("p-proxy.example-8080")),
    ],
)
def test_route_profile(directory: Path | None, route_name: str, expected: Path | None) -> None:
    assert route_profile(directory, route_name) == expected


@pytest.mark.parametrize(
    ("proxy", "expected"),
    [
        (None, "environment"),
        ("direct", "direct"),
        ("http://user:secret@proxy.example:8080", "http://proxy.example:8080"),
    ],
)
def test_route_names_the_proxy_without_credentials(proxy: str | None, expected: str) -> None:
    assert route(proxy) == expected


@pytest.mark.asyncio
async def test_blocked_pages_are_not_cached_with_zero_ttl(tmp_path: Path) -> None:
    setup = Setup(Server([httpx.Response(403, headers={"cf-mitigated": "challenge"})]))
    setup.cache = ResponseCache(tmp_path / "cache.sqlite")
    setup.blocked_ttl = 0

    async with setup.client() as client:
        for _ in range(2):
            with pytest.raises(BlockedError, match=r"\(tried httpx\)$"):
                await client.get(URL)
    setup.cache.close()

    assert len(setup.server.requests) == 2


@pytest.mark.parametrize(
    ("selected", "installed", "expected"),
    [
        ((Escalation.HTTPX,), set(), [Escalation.HTTPX]),
        (
            (Escalation.NODRIVER, Escalation.BROWSER, Escalation.HTTPX),
            {"patchright"},
            [Escalation.BROWSER, Escalation.HTTPX],
        ),
        (
            (Escalation.IMPERSONATE, Escalation.BROWSER),
            {"curl_cffi", "patchright"},
            [Escalation.IMPERSONATE, Escalation.BROWSER],
        ),
    ],
)
def test_escalation_steps(
    selected: tuple[Escalation, ...],
    installed: set[str],
    expected: list[Escalation],
) -> None:
    assert escalation_steps(selected, installed.__contains__) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://x/a?q=1", "https://x/a?q=1"),
        ("https://x/a?q=1&token=t", "https://x/a?q=1"),
        ("https://x/a?token=t", "https://x/a"),
    ],
)
def test_redact(url: str, expected: str) -> None:
    assert redact(url, {"token"}) == expected
    assert redact(url, set()) == url


def test_default_resources() -> None:
    resources = HttpResources()

    assert resources.cache is None
    assert set(resources.escalations) == {
        Escalation.IMPERSONATE,
        Escalation.BROWSER,
        Escalation.NODRIVER,
    }
    assert resources.now().tzinfo is UTC
    assert client_module._installed("json")
    assert not client_module._installed("uyedig_missing_package")


type Traced = Callable[[str], list[dict[str, object]]]


@pytest.mark.asyncio
async def test_requests_are_traced_with_cache_state_and_body_digest(
    tmp_path: Path,
    traced: Traced,
) -> None:
    setup = Setup(Server([httpx.Response(200, text="ok")]))
    setup.cache = ResponseCache(tmp_path / "cache.sqlite")

    async with setup.client(secret_params=frozenset({"key"})) as client:
        await client.get(URL, params={"q": "a", "key": "secret"})
        await client.get(URL, params={"q": "a", "key": "secret"})
    setup.cache.close()

    miss, hit = traced("http.request")
    assert miss["url"] == f"{URL}?q=a"
    assert (miss["cache"], miss["status"], miss["attempts"]) == ("miss", 200, 1)
    assert miss["fetchers"] == ["httpx"]
    assert miss["bytes"] == 2
    assert miss["sha256"] == "2689367b205c16ce32ed4200942b8b8b1e262dfc70d9bc9fbc77c49699a4f1df"
    assert (hit["cache"], hit["attempts"], hit["sha256"]) == ("hit", 0, miss["sha256"])


@pytest.mark.asyncio
async def test_failed_requests_and_retries_are_traced(traced: Traced) -> None:
    setup = Setup(Server([httpx.Response(503), httpx.Response(404)]))

    async with setup.client() as client:
        with pytest.raises(NotFoundError):
            await client.get(URL)

    [retry] = traced("http.retry")
    assert retry["status"] == 503
    [request] = traced("http.request")
    assert (request["cache"], request["status"], request["attempts"]) == ("off", 404, 2)


@pytest.mark.asyncio
async def test_transport_failures_are_traced_as_errors(traced: Traced) -> None:
    setup = Setup(Server([httpx.ConnectError("refused")]), retries=0)

    async with setup.client() as client:
        with pytest.raises(TransportError):
            await client.get(URL)

    [request] = traced("http.request")
    assert "status" not in request
    assert request["error"] == {"type": "TransportError", "message": "ConnectError: refused"}


@pytest.mark.asyncio
async def test_a_cancelled_request_is_traced(traced: Traced) -> None:
    fetching = asyncio.Event()

    async def handle(request: httpx.Request) -> httpx.Response:
        fetching.set()
        await asyncio.Event().wait()
        return httpx.Response(200)

    client = HttpClient(
        ClientSpec("lastfm", Profile.API, secret_params=frozenset({"key"})),
        LookupConfig().client_settings("lastfm"),
        HttpResources(transport=httpx.MockTransport(handle)),
    )
    async with client:
        active = asyncio.create_task(client.get(URL, params={"q": "a", "key": "secret"}))
        await fetching.wait()
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active

    [request] = traced("http.request")
    assert request["url"] == f"{URL}?q=a"
    assert "status" not in request
    assert request["error"] == {"type": "CancelledError", "message": "cancelled"}


@pytest.mark.asyncio
async def test_impersonate_adds_only_the_adapter_headers() -> None:
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]))
    impersonate = FakeFetcher("impersonate", [page()])
    setup.fetchers = {Escalation.IMPERSONATE: impersonate}

    async with setup.client(Profile.BROWSER, escalation=Escalation.IMPERSONATE) as client:
        await client.get(URL, headers={"x-source": "call", "accept": "text/html"})

    [request] = impersonate.requests
    assert dict(request.headers) == {"x-source": "call", "accept": "text/html"}
    assert request.headers[0] == ("x-source", "test")
    assert "user-agent" not in dict(request.headers)


@pytest.mark.parametrize(
    ("proxy", "bypass", "expected"),
    [
        (None, ("api.example.org",), "environment"),
        ("direct", (), "direct"),
        ("http://user:secret@proxy.example:8080", (), "http://proxy.example:8080"),
        ("http://proxy.example:8080", ("api.example.org",), "direct"),
        ("http://proxy.example:8080", (".example.org",), "direct"),
    ],
)
@pytest.mark.asyncio
async def test_requests_and_challenges_name_their_route(
    traced: Traced,
    proxy: str | None,
    bypass: tuple[str, ...],
    expected: str,
) -> None:
    setup = Setup(Server([httpx.Response(403, content=CHALLENGE)]), proxy=proxy)
    setup.fetchers = {Escalation.IMPERSONATE: FakeFetcher("impersonate", [page()])}
    setup.http = {"proxy_bypass": bypass}

    async with setup.client(Profile.BROWSER, escalation=Escalation.IMPERSONATE) as client:
        await client.get(URL)

    [challenge] = traced("http.challenge")
    [request] = traced("http.request")
    assert challenge["route"] == request["route"] == expected


@pytest.mark.asyncio
async def test_a_cache_hit_names_no_route(tmp_path: Path, traced: Traced) -> None:
    setup = Setup(Server([httpx.Response(200, text="ok")]))
    setup.cache = ResponseCache(tmp_path / "cache.sqlite")

    async with setup.client() as client:
        await client.get(URL)
        await client.get(URL)
    setup.cache.close()

    miss, hit = traced("http.request")
    assert miss["route"] == "environment"
    assert "route" not in hit


@pytest.mark.asyncio
async def test_a_refusal_without_a_known_marker_is_traced_with_its_start(
    traced: Traced,
) -> None:
    body = b"<html><head><title>403 Forbidden</title></head>\n\n<body>" + b"x" * 300
    setup = Setup(Server([httpx.Response(403, content=body, headers={"Server": "awselb/2.0"})]))

    async with setup.client() as client:
        with pytest.raises(SourceError, match="HTTP 403"):
            await client.get(URL)

    [request] = traced("http.request")
    assert request["server"] == "awselb/2.0"
    snippet = request["snippet"]
    assert isinstance(snippet, str)
    assert snippet.startswith("<html><head><title>403 Forbidden</title></head> <body>xxx")
    assert len(snippet) == 160


@pytest.mark.parametrize(
    ("status", "content"),
    [(200, b"<html>ok</html>"), (404, b"missing"), (503, CHALLENGE)],
)
@pytest.mark.asyncio
async def test_other_answers_carry_no_snippet(
    traced: Traced,
    status: int,
    content: bytes,
) -> None:
    setup = Setup(Server([httpx.Response(status, content=content)]), retries=0)

    async with setup.client() as client:
        with contextlib.suppress(SourceError):
            await client.get(URL)

    [request] = traced("http.request")
    assert request.get("server") is None
    assert "snippet" not in request
