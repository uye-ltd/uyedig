import asyncio
import hashlib
import importlib.util
import logging
import random
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from math import isfinite
from pathlib import Path
from types import TracebackType
from typing import Literal, Self
from urllib.parse import urlsplit

import httpx

from uyedig.core import (
    BlockedError,
    NotFoundError,
    RateLimitedError,
    SourceError,
    TraceEvent,
    adapter_time_left,
    pause_adapter_timeout,
    trace,
)
from uyedig.sources._http.browser import BrowserFetcher
from uyedig.sources._http.cache import ResponseCache, cache_key
from uyedig.sources._http.challenge import detect_challenge
from uyedig.sources._http.flaresolverr import FlareSolverrFetcher
from uyedig.sources._http.impersonate import ImpersonateFetcher
from uyedig.sources._http.ladder import ENVIRONMENT_ROUTE, Exchange, Ladder, OpenBlockError
from uyedig.sources._http.messages import (
    BrowserMode,
    Fetcher,
    Request,
    Response,
    TransportError,
    TransportTimeoutError,
    redact,
)
from uyedig.sources._http.nodriver import NodriverFetcher
from uyedig.sources._http.plain import HttpxFetcher
from uyedig.sources._http.profiles import CHROME, Profile, api_headers, browser_headers
from uyedig.sources._http.ratelimit import HostLimiters, Sleep
from uyedig.sources._http.retry import RETRY_STATUSES, RetryPolicy, parse_retry_after
from uyedig.sources._http.sessions import BrowserSessions, FetcherFactory
from uyedig.sources._http.solve import challenge_budget
from uyedig.sources._http.trawl import TrawlFetcher
from uyedig.sources.config import (
    DIRECT,
    REMOTE_HTML_STEPS,
    ClientSettings,
    Escalation,
    HttpSettings,
)

logger = logging.getLogger(__name__)

type Authorization = Callable[[], Awaitable[Mapping[str, str]]]
type PageCheck = Callable[[bytes, str], object]

_request_guard: ContextVar[Callable[[str], None] | None] = ContextVar(
    "uyedig_request_guard", default=None
)


class RequestSkippedError(SourceError):
    """Signal that a diagnostic guard withheld a request before network I/O."""

    OUTSIDE_SCOPE = "request outside the permitted routes"
    AFTER_STOP = "request withheld after the series stopped"

    def __init__(self, *, after_stop: bool = False) -> None:
        super().__init__(self.AFTER_STOP if after_stop else self.OUTSIDE_SCOPE)


@contextmanager
def guard_requests(check: Callable[[str], None]) -> Iterator[None]:
    """Run a diagnostic check before each outbound transport attempt."""
    token = _request_guard.set(check)
    try:
        yield
    finally:
        _request_guard.reset(token)


_NOT_FOUND = 404
_NOT_MODIFIED = 304

# Header of the cache entry that remembers a page refused by bot protection.
_BLOCKED_HEADER = "x-uyedig-blocked"

# Header of that entry naming the route the page was refused on; a block on another
# route, such as before switching a source to 'direct', does not apply.
_ROUTE_HEADER = "x-uyedig-route"
_NOT_FOUND_HEADER = "x-uyedig-not-found"

# Header of the blocked entry naming the transports that were allowed; a changed list retries.
_TRANSPORTS_HEADER = "x-uyedig-transports"
_TOO_MANY_REQUESTS = 429

# Seconds that repeated waits for one rate limit may exceed `max_retry_wait`: the wall clock
# of the window and the loop clock of the sleep can disagree about when it ends.
_CLOCK_SLACK = 1.0

# Pages that TRAWL or FlareSolverr fetch at once for all lookups of a client.
_REMOTE_HTML_SLOTS = 2

# Length of the body excerpt traced for a refusal that names no known protection.
_SNIPPET_CHARS = 160

# Packages that each escalation step imports.
_EXTRA_PACKAGES = {
    Escalation.IMPERSONATE: "curl_cffi",
    Escalation.BROWSER: "patchright",
    Escalation.NODRIVER: "nodriver",
}

# Extras of uyedig that install those packages.
_EXTRAS = {
    Escalation.IMPERSONATE: "stealth",
    Escalation.BROWSER: "browser",
    Escalation.NODRIVER: "nodriver",
}


def _impersonate(settings: HttpSettings, proxy: str | None) -> Fetcher:
    return ImpersonateFetcher(
        timeout=settings.timeout,
        max_bytes=settings.max_response_bytes,
        proxy=proxy,
        bypass=settings.proxy_bypass,
    )


def _nodriver(settings: HttpSettings, proxy: str | None) -> Fetcher:
    return NodriverFetcher(
        timeout=settings.timeout,
        max_bytes=settings.max_response_bytes,
        proxy=proxy,
        mode=BrowserMode.of(settings),
        browser_path=settings.nodriver_browser_path,
        sandbox=settings.nodriver_sandbox,
        challenge_wait=challenge_seconds(settings),
        auto_solve=settings.browser_auto_solve,
        manual_challenge_wait=settings.headed_challenge_wait,
        profile_dir=settings.nodriver_profile_dir,
        mask_headless=settings.browser_mask_headless,
        window_size=settings.browser_window_size,
        args=settings.browser_args,
        bypass=settings.proxy_bypass,
    )


def _browser(settings: HttpSettings, proxy: str | None) -> Fetcher:
    return BrowserFetcher(
        timeout=settings.timeout,
        max_bytes=settings.max_response_bytes,
        proxy=proxy,
        mode=BrowserMode.of(settings),
        channel=settings.patchright_channel,
        challenge_wait=challenge_seconds(settings),
        auto_solve=settings.browser_auto_solve,
        manual_challenge_wait=settings.headed_challenge_wait,
        profile_dir=settings.patchright_profile_dir,
        mask_headless=settings.browser_mask_headless,
        sandbox=settings.patchright_sandbox,
        window_size=settings.browser_window_size,
        args=settings.browser_args,
        bypass=settings.proxy_bypass,
    )


def challenge_seconds(settings: HttpSettings) -> float:
    """Return how long the browser transports of one request may wait for a challenge."""
    if settings.browser_auto_solve:
        return settings.browser_solve_wait
    return settings.browser_challenge_wait


def _installed(package: str) -> bool:
    return importlib.util.find_spec(package) is not None


def _utcnow() -> datetime:
    return datetime.now(UTC)


def escalation_steps(
    selected: tuple[Escalation, ...],
    installed: Callable[[str], bool] = _installed,
) -> list[Escalation]:
    """Return the source's transports in order, omitting missing optional packages."""
    return [
        step for step in selected if step not in _EXTRA_PACKAGES or installed(_EXTRA_PACKAGES[step])
    ]


def missing_extras(
    selected: tuple[Escalation, ...],
    installed: Callable[[str], bool] = _installed,
) -> dict[Escalation, str]:
    """Return the source's transports whose package is missing, with the extra of each."""
    available = escalation_steps(selected, installed)
    return {step: _EXTRAS[step] for step in selected if step not in available}


def route(proxy: str | None) -> str:
    """Name the way requests leave for a proxy setting, without credentials."""
    if proxy is None:
        return ENVIRONMENT_ROUTE
    if proxy == DIRECT:
        return DIRECT
    parts = urlsplit(proxy)
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"


def route_profile(directory: Path | None, route_name: str) -> Path | None:
    """Return the persistent profile of a route; Chrome cannot open one profile twice."""
    if directory is None or route_name == ENVIRONMENT_ROUTE:
        return directory
    suffix = re.sub(r"[^A-Za-z0-9.]+", "-", urlsplit(route_name).netloc or route_name)
    return directory.with_name(f"{directory.name}-{suffix.strip('-')}")


def _refusal_snippet(response: Response) -> str | None:
    """Return the start of a refusal's body, with its whitespace collapsed.

    A challenge never gets here: it ends the request as `BlockedError`, without a response.
    """
    if response.ok or response.status == _NOT_FOUND:
        return None
    return " ".join(response.text.split())[:_SNIPPET_CHARS]


@dataclass(slots=True)
class HttpResources:
    """Objects shared across the lookups of one client; tests replace transports and time."""

    limiters: HostLimiters = field(default_factory=HostLimiters)
    cache: ResponseCache | None = None
    transport: httpx.AsyncBaseTransport | None = None
    escalations: Mapping[Escalation, FetcherFactory] = field(
        default_factory=lambda: {
            Escalation.IMPERSONATE: _impersonate,
            Escalation.BROWSER: _browser,
            Escalation.NODRIVER: _nodriver,
        },
    )
    installed: Callable[[str], bool] = _installed
    sleep: Sleep = asyncio.sleep
    now: Callable[[], datetime] = _utcnow
    rng: random.Random = field(default_factory=random.Random)
    sessions: BrowserSessions = field(default_factory=BrowserSessions)
    remote_html_slots: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(_REMOTE_HTML_SLOTS)
    )


@dataclass(frozen=True, slots=True)
class ClientSpec:
    """How one adapter talks to its source.

    `refusal_markers` pairs the body texts of this source's flat refusal pages with the
    challenge names they report; like the global refusal markers they count only on a
    refusal status. `recover_not_modified` answers an HTTP 304 the client did not ask for
    with a stale cached page, else by repeating a GET without validators.
    """

    source: str
    profile: Profile = Profile.API
    headers: Mapping[str, str] = field(default_factory=dict)
    secret_params: frozenset[str] = frozenset()
    required_marker: bytes | None = None
    refusal_markers: tuple[tuple[str, str], ...] = ()
    retry_after_fallback: float | None = None
    recover_not_modified: bool = False


def _check_page(response: Response, check: PageCheck | None) -> None:
    if check is not None and response.ok:
        check(response.content, response.url)


def _error_details(error: SourceError) -> dict[str, object]:
    details: dict[str, object] = {"type": type(error).__name__, "message": str(error)}
    if error.status is not None:
        details["status"] = error.status
    if isinstance(error, RateLimitedError) and error.retry_at is not None:
        details["retry_at"] = error.retry_at.isoformat()
    return details


def _exceeds_adapter_time(delay: float) -> bool:
    left = adapter_time_left()
    return left is not None and delay > left


class HttpClient:
    """Rate-limited, retrying, caching HTTP client of one adapter.

    Browser-profile clients try their configured transports when a page shows a challenge.
    A headless browser that meets a challenge retries headed, and the source stays headed;
    a hidden browser does not, because it must not show a window.
    """

    def __init__(
        self,
        spec: ClientSpec,
        settings: ClientSettings,
        resources: HttpResources,
        *,
        cache_responses: bool = True,
    ) -> None:
        self.spec = spec
        self.settings = settings
        self._settings = settings.http
        self._resources = resources
        self._response_cache = resources.cache if cache_responses else None
        self._proxy = settings.proxy_url
        self._route = route(self._proxy)
        self._browser_settings = self._settings.model_copy(
            update={
                "patchright_profile_dir": route_profile(
                    self._settings.patchright_profile_dir,
                    self._route,
                ),
                "nodriver_profile_dir": route_profile(
                    self._settings.nodriver_profile_dir,
                    self._route,
                ),
            },
        )

        self._policy = RetryPolicy(
            retries=self._settings.retries,
            base=self._settings.retry_base,
            max_wait=self._settings.max_retry_wait,
        )

        profile_headers = (
            api_headers(self._settings.contact)
            if spec.profile is Profile.API
            else browser_headers(CHROME)
        )
        plain = HttpxFetcher(
            headers={**profile_headers, **spec.headers},
            timeout=self._settings.timeout,
            max_bytes=self._settings.max_response_bytes,
            transport=resources.transport,
            proxy=self._proxy,
            bypass=self._settings.proxy_bypass,
        )

        steps = (
            escalation_steps(settings.html_transports, resources.installed)
            if spec.profile is Profile.BROWSER
            else [Escalation.HTTPX]
        )
        profile_policy = (
            f"{self._settings.patchright_channel}|{BrowserMode.of(self._settings)}|"
            f"{self._settings.patchright_profile_dir}|{self._settings.nodriver_profile_dir}|"
            f"{self._settings.headed_fallback}|{self._settings.headed_challenge_wait}|"
            f"{self._settings.browser_window_size}|{self._settings.browser_args}|"
            f"{self._settings.proxy_bypass}|{self._settings.browser_auto_solve}|"
            f"{self._settings.browser_mask_headless}"
        )
        self._policy_signature = (
            f"{','.join(steps)}:{hashlib.sha256(profile_policy.encode()).hexdigest()}"
        )
        unavailable = (
            [
                f"{step} unavailable: install the '{extra}' extra"
                for step, extra in missing_extras(
                    settings.html_transports,
                    resources.installed,
                ).items()
            ]
            if spec.profile is Profile.BROWSER
            else []
        )
        self._ladder = Ladder(
            settings=self._settings,
            browser_settings=self._browser_settings,
            steps=steps,
            unavailable=unavailable,
            plain=plain,
            escalations={
                Escalation.FLARESOLVERR: lambda settings, _: FlareSolverrFetcher(
                    settings, resources.transport
                ),
                Escalation.TRAWL: lambda _, proxy: TrawlFetcher(
                    self._settings,
                    resources.transport,
                    source=spec.source,
                    policy=settings.trawl,
                    proxy=proxy,
                ),
                **resources.escalations,
            },
            sessions=resources.sessions,
            proxy=self._proxy,
            route=self._route,
            headers=spec.headers,
            secret_params=spec.secret_params,
            refusal_markers=spec.refusal_markers,
            trawl=settings.trawl,
            attempt=self._attempt,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close every transport the client opened."""
        await self._ladder.aclose()

    async def get(
        self,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        required_marker: bytes | None = None,
        authorize: Authorization | None = None,
    ) -> Response:
        """Send a GET request; see `request`."""
        return await self.request(
            "GET",
            url,
            params=params,
            headers=headers,
            required_marker=required_marker,
            authorize=authorize,
        )

    async def get_page(
        self, url: str, check: PageCheck | None, *, params: Mapping[str, str] | None = None
    ) -> Response:
        """Get a whole page or answer and verify its body before it can enter the cache."""
        return await self.request("GET", url, params=params, page_check=check)

    async def request(  # noqa: PLR0913 -- the parts of one HTTP call
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
        body_encoding: Literal["utf-8", "base64"] = "utf-8",
        required_marker: bytes | None = None,
        authorize: Authorization | None = None,
        page_check: PageCheck | None = None,
    ) -> Response:
        """Return a 2xx response from the cache or the source.

        A `required_marker` names bytes a usable 2xx response must contain; it overrides the
        client spec's for this request. `body_encoding` names how the native TRAWL API reads
        a non-GET body. Raises `NotFoundError` on 404, `RateLimitedError` when the source
        keeps refusing, `BlockedError` when every transport meets a challenge, and
        `SourceError` otherwise.

        `authorize` supplies request headers when the cache cannot serve the request.
        `page_check` rejects unusable success responses before they can be reused or saved.
        """
        request = Request(
            method=method,
            url=url,
            params=tuple((params or {}).items()),
            headers=tuple((headers or {}).items()),
            body=body,
            body_encoding=body_encoding,
            required_marker=required_marker
            if required_marker is not None
            else self.spec.required_marker,
        )
        exchange = Exchange(
            cache="off" if self._response_cache is None else "miss",
            page_check=page_check,
        )
        started = time.monotonic()
        try:
            response = await self._request(request, exchange, authorize, page_check)
        except SourceError as error:
            details = _error_details(error)
            self._trace(request, exchange, started, exchange.rejected_response, details)
            raise
        except asyncio.CancelledError as error:
            details = {"type": type(error).__name__, "message": "cancelled"}
            self._trace(request, exchange, started, None, details)
            raise
        self._trace(request, exchange, started, response, None)
        return self._check(response)

    def _trace(
        self,
        request: Request,
        exchange: Exchange,
        started: float,
        response: Response | None,
        error: dict[str, object] | None,
    ) -> None:
        fields: dict[str, object] = {
            "method": request.method,
            "url": redact(request.full_url, self.spec.secret_params),
            "cache": exchange.cache,
            "fetchers": exchange.fetchers,
            "attempts": exchange.attempts,
            "duration_ms": round((time.monotonic() - started) * 1000),
        }
        if exchange.route is not None:
            fields["route"] = exchange.route
        if exchange.origin_not_modified:
            fields["origin_not_modified"] = True
        if response is not None:
            fields |= {
                "status": response.status,
                "final_url": response.url,
                "content_type": response.headers.get("content-type"),
                "server": response.headers.get("server"),
                "bytes": len(response.content),
                "sha256": hashlib.sha256(response.content).hexdigest(),
            }
            if (
                Escalation.TRAWL not in exchange.fetchers
                and (snippet := _refusal_snippet(response)) is not None
            ):
                fields["snippet"] = snippet
        remote = (
            response.remote
            if response is not None and exchange.cache != "stale"
            else exchange.remote
        )
        if remote is not None:
            fields["remote"] = {
                "service": remote.service,
                "method": remote.method,
                "tier": remote.tier,
                "status": remote.status,
                "session": remote.session,
                "session_reused": remote.session_cached,
                "challenge": remote.challenge,
                "reason": remote.reason,
                "blocked_evidence": remote.blocked_evidence,
                "redirect_chain": [
                    redact(url, self.spec.secret_params) for url in remote.redirect_chain
                ],
            }
        if error is not None:
            fields["error"] = error
        trace(logger, TraceEvent.HTTP_REQUEST, **fields)

    async def _cache_hit(
        self,
        cache: ResponseCache,
        request: Request,
        exchange: Exchange,
        page_check: PageCheck | None,
    ) -> Response | None:
        """Return a cached response this request can use, or None to fetch it instead."""
        cached = await cache.get(cache_key(self.spec.source, request, self.spec.secret_params))
        if cached is None or cached.status == _NOT_MODIFIED:
            return None
        exchange.cache = "hit"
        blocked = cached.headers.get(_BLOCKED_HEADER)
        if blocked is None:
            if (
                request.required_marker is not None
                and cached.ok
                and request.required_marker not in cached.content
            ):
                # The cached page passed a weaker check than this request needs.
                exchange.cache = "miss"
            else:
                try:
                    _check_page(cached, page_check)
                except SourceError:
                    exchange.cache = "miss"
                else:
                    return cached
        elif (
            cached.headers.get(_ROUTE_HEADER, ENVIRONMENT_ROUTE) == self._route
            and cached.headers.get(_TRANSPORTS_HEADER) == self._policy_signature
        ):
            exchange.cache = "blocked"
            raise BlockedError(f"{blocked} (cached)", url=cached.url)
        else:
            exchange.cache = "miss"
        return None

    async def _request(
        self,
        request: Request,
        exchange: Exchange,
        authorize: Authorization | None,
        page_check: PageCheck | None,
    ) -> Response:
        """Return the response from the cache or the source, without checking its status."""
        cache = self._response_cache
        if (
            cache is not None
            and (hit := await self._cache_hit(cache, request, exchange, page_check)) is not None
        ):
            return hit
        key = cache_key(self.spec.source, request, self.spec.secret_params)
        if authorize is not None:
            self._check_request_guard()
            await self._wait_for_rate_limit(request, urlsplit(request.url).hostname or "")
            authorization = await authorize()
            request = replace(request, headers=(*request.headers, *authorization.items()))

        try:
            with challenge_budget(challenge_seconds(self._settings)):
                response = await self._ladder.fetch(
                    request, exchange, stop_on_challenge=_request_guard.get() is not None
                )
        except BlockedError as error:
            if (
                cache is not None
                and error.url is not None
                and not isinstance(error, OpenBlockError)
                and REMOTE_HTML_STEPS.isdisjoint(exchange.fetchers)
            ):
                marker = Response(
                    url=error.url,
                    status=403,
                    content=b"",
                    headers={
                        _BLOCKED_HEADER: str(error),
                        _ROUTE_HEADER: self._route,
                        _TRANSPORTS_HEADER: self._policy_signature,
                    },
                )
                await cache.put(key, marker, self.settings.blocked_ttl)
            raise
        response = Response(
            url=redact(response.url, self.spec.secret_params),
            status=response.status,
            content=response.content,
            headers=response.headers,
            challenge=response.challenge,
            remote=response.remote,
        )
        try:
            response = await self._validate_page(request, response, page_check)
        except SourceError:
            exchange.rejected_response = response
            raise
        remote_html = response.content and exchange.fetchers[-1] in REMOTE_HTML_STEPS
        if (
            cache is not None
            and exchange.cache != "stale"
            and response.ok
            and (response.status is not None or remote_html)
        ):
            await cache.put(key, response, self.settings.ttl)
        elif cache is not None and response.status == _NOT_FOUND:
            await cache.put(key, response, self.settings.not_found_ttl)
        return response

    async def _validate_page(
        self, request: Request, response: Response, page_check: PageCheck | None
    ) -> Response:
        try:
            _check_page(response, page_check)
        except NotFoundError as error:
            # Kept with the cached response, so a later hit reports the same reason.
            headers = {**response.headers, _NOT_FOUND_HEADER: str(error)}
            response = replace(response, status=_NOT_FOUND, headers=headers)
        except RateLimitedError as error:
            host = urlsplit(request.url).hostname or ""
            retry_at = await self._store_rate_limit(host, response, share_request_host=True)
            raise RateLimitedError(
                str(error), url=response.url, status=_TOO_MANY_REQUESTS, retry_at=retry_at
            ) from None
        return response

    def _check(self, response: Response) -> Response:
        if response.ok:
            return response
        if response.status == _NOT_FOUND:
            reason = response.headers.get(_NOT_FOUND_HEADER, "not found")
            raise NotFoundError(reason, url=response.url)
        if response.status == _TOO_MANY_REQUESTS:
            raise RateLimitedError(
                "too many requests",
                url=response.url,
                status=response.status,
                retry_at=self._response_retry_at(response),
            )
        raise SourceError(f"HTTP {response.status}", url=response.url, status=response.status)

    def _should_retry(self, response: Response) -> bool:
        if response.status not in RETRY_STATUSES:
            return False
        return detect_challenge(response.status, response.headers, response.content) is None

    def _check_request_guard(self) -> None:
        if (guard := _request_guard.get()) is not None:
            guard(self.spec.source)

    async def _rate_limit(self, host: str) -> tuple[float | None, float]:
        """Return the host's stored deadline, if any, and the seconds until it passes."""
        cache = self._resources.cache
        deadline = None if cache is None else await cache.rate_limit_deadline(host)
        if deadline is None:
            return None, 0.0
        return deadline, max(deadline - self._resources.now().timestamp(), 0.0)

    async def _wait_for_rate_limit(self, request: Request, host: str, waited: float = 0.0) -> float:
        """Wait until the host's rate limit passes and return the total seconds waited.

        `waited` counts earlier waits of the same request. A parallel request may extend the
        window meanwhile, so it is read again after each wait. Raises `RateLimitedError` at
        once when the wait would exceed `max_retry_wait` or the adapter's remaining time.
        """
        max_wait = self._policy.max_wait
        while True:
            deadline, remaining = await self._rate_limit(host)
            if deadline is None or remaining <= 0:
                return waited
            if (
                remaining > max_wait
                or waited + remaining > max_wait + _CLOCK_SLACK
                or _exceeds_adapter_time(remaining)
            ):
                raise RateLimitedError(
                    f"asked to wait {remaining:.0f} s",
                    url=redact(request.full_url, self.spec.secret_params),
                    status=_TOO_MANY_REQUESTS,
                    retry_at=datetime.fromtimestamp(deadline, UTC),
                )
            await self._resources.sleep(remaining)
            waited += remaining

    def _response_retry_at(self, response: Response) -> datetime | None:
        now = self._resources.now()
        delay = parse_retry_after(response.headers.get("retry-after"), now)
        if delay is None or not isfinite(delay):
            delay = self.spec.retry_after_fallback
        if delay is None:
            return None
        try:
            return now + timedelta(seconds=delay)
        except OverflowError:
            return None

    async def _store_rate_limit(
        self, host: str, response: Response, *, share_request_host: bool
    ) -> datetime | None:
        retry_at = self._response_retry_at(response)
        cache = self._resources.cache
        if cache is not None and retry_at is not None:
            response_host = urlsplit(response.url).hostname or host
            await cache.extend_rate_limit(response_host, retry_at.timestamp())
            if share_request_host and host != response_host:
                await cache.extend_rate_limit(host, retry_at.timestamp())
        return retry_at

    async def _remember_rate_limit(
        self, host: str, deadline: float | None, sent_at: float, response: Response
    ) -> None:
        cache = self._resources.cache
        if cache is None:
            return
        response_host = urlsplit(response.url).hostname or host
        if response.status == _TOO_MANY_REQUESTS:
            await self._store_rate_limit(
                host, response, share_request_host=self.spec.retry_after_fallback is not None
            )
        elif response.status is not None and response.ok:
            if response_host != host:
                deadline = await cache.rate_limit_deadline(response_host)
            if deadline is not None and deadline <= sent_at:
                await cache.clear_rate_limit(response_host, sent_at)

    async def _send(
        self,
        step: Escalation,
        request: Request,
        exchange: Exchange,
        deadline: float | None,
    ) -> Response:
        """Send one request; `deadline` is the host's stored rate limit, already passed."""
        host = urlsplit(request.url).hostname or ""
        self._check_request_guard()
        sent_at = self._resources.now().timestamp()
        exchange.attempts += 1
        try:
            response = await self._ladder.send(step, request, exchange)
        except RequestSkippedError:
            exchange.attempts -= 1
            exchange.fetchers.pop()
            raise
        await self._remember_rate_limit(host, deadline, sent_at, response)
        return response

    async def _send_limited(
        self, step: Escalation, request: Request, exchange: Exchange
    ) -> Response:
        self._check_request_guard()
        host = urlsplit(request.url).hostname or ""
        waited = 0.0
        while True:
            waited = await self._wait_for_rate_limit(request, host, waited)
            await self._resources.limiters.get(host, self.settings.rate).acquire()
            async with self._slot(step):
                deadline, remaining = await self._rate_limit(host)
                if remaining <= 0:
                    return await self._send(step, request, exchange, deadline)
            # A window opened in the queue: wait without the slot, then take a new turn.

    @asynccontextmanager
    async def _slot(self, step: Escalation) -> AsyncIterator[None]:
        """Hold a remote HTML slot if the transport needs one; queueing spends no adapter time."""
        if step not in REMOTE_HTML_STEPS:
            yield
            return
        slots = self._resources.remote_html_slots
        async with pause_adapter_timeout():
            await slots.acquire()
        try:
            yield
        finally:
            slots.release()

    async def _recover_not_modified(
        self, step: Escalation, request: Request, safe_url: str, exchange: Exchange
    ) -> Response:
        cache = self._response_cache
        if cache is not None:
            key = cache_key(self.spec.source, request, self.spec.secret_params)
            stale = await cache.get(key, allow_stale=True)
            if stale is not None and (
                request.required_marker is None or request.required_marker in stale.content
            ):
                try:
                    _check_page(stale, exchange.page_check)
                except SourceError:
                    pass
                else:
                    exchange.cache = "stale"
                    return stale
        trace(logger, TraceEvent.HTTP_RETRY, url=safe_url, status=_NOT_MODIFIED, delay_s=0)
        headers = tuple(
            (name, value)
            for name, value in request.headers
            if name.lower() not in {"if-none-match", "if-modified-since"}
        )
        return await self._send_limited(step, replace(request, headers=headers), exchange)

    def _check_retry_wait(self, response: Response, delay: float, safe_url: str) -> None:
        """Raise `RateLimitedError` when the source asks for a longer wait than is allowed."""
        retry_at = self._response_retry_at(response)
        limited = response.status == _TOO_MANY_REQUESTS and retry_at is not None
        if delay > self._policy.max_wait or (limited and _exceeds_adapter_time(delay)):
            raise RateLimitedError(
                f"asked to wait {delay:.0f} s",
                url=safe_url,
                status=response.status,
                retry_at=retry_at,
            )

    async def _attempt(
        self,
        step: Escalation,
        request: Request,
        safe_url: str,
        exchange: Exchange,
    ) -> Response:
        """Send one request through a transport, retrying on 429, 5xx, and network errors.

        A retry that would start after the adapter's timeout is not waited for: a 429 with
        a usable Retry-After raises `RateLimitedError`, anything else ends as it is.
        A timeout is not retried while another transport is left: a host that keeps one
        waiting would use up the time of all the others.
        """
        rng = self._resources.rng
        attempt = 0

        while True:
            try:
                response = await self._send_limited(step, request, exchange)
            except TransportError as error:
                delay = self._policy.backoff(attempt, rng)
                if (
                    step in REMOTE_HTML_STEPS
                    or attempt >= self._policy.retries
                    or _exceeds_adapter_time(delay)
                    or (
                        isinstance(error, TransportTimeoutError)
                        and self._ladder.can_fall_back(step, request, safe_url)
                    )
                ):
                    raise
                trace(logger, TraceEvent.HTTP_RETRY, url=safe_url, error=str(error), delay_s=delay)
            else:
                if (
                    response.status == _NOT_MODIFIED
                    and not exchange.origin_not_modified
                    and self.spec.recover_not_modified
                    and request.method == "GET"
                    and response.challenge is None
                    and detect_challenge(
                        response.status,
                        response.headers,
                        response.content,
                        refusal_markers=self.spec.refusal_markers,
                    )
                    is None
                ):
                    exchange.remote = response.remote
                    exchange.origin_not_modified = True
                    return await self._recover_not_modified(step, request, safe_url, exchange)
                if (
                    step in REMOTE_HTML_STEPS
                    or attempt >= self._policy.retries
                    or not self._should_retry(response)
                    or (
                        response.status == _TOO_MANY_REQUESTS
                        and self.spec.retry_after_fallback is not None
                    )
                ):
                    return response
                retry_after = response.headers.get("retry-after")
                delay = self._policy.delay(attempt, retry_after, rng, self._resources.now())
                self._check_retry_wait(response, delay, safe_url)
                if _exceeds_adapter_time(delay):
                    return response
                trace(
                    logger,
                    TraceEvent.HTTP_RETRY,
                    url=safe_url,
                    status=response.status,
                    delay_s=delay,
                )
            await self._resources.sleep(delay)
            attempt += 1
