import logging
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from urllib.parse import urlsplit

from uyedig.core import (
    BlockedError,
    ConfigurationError,
    SourceError,
    TraceEvent,
    adapter_time_left,
    pause_adapter_timeout,
    trace,
)
from uyedig.sources._http.challenge import SOLVABLE_CHALLENGES, detect_challenge
from uyedig.sources._http.closing import close_all
from uyedig.sources._http.launch import bypassed
from uyedig.sources._http.messages import (
    BrowserMode,
    Fetcher,
    RemoteTrace,
    Request,
    Response,
    TransportError,
    redact,
)
from uyedig.sources._http.sessions import BROWSER_STEPS, BrowserSessions, FetcherFactory
from uyedig.sources._http.solve import renew_budget
from uyedig.sources.config import (
    DIRECT,
    REMOTE_HTML_STEPS,
    Escalation,
    HttpSettings,
    TrawlPolicy,
)

logger = logging.getLogger(__name__)

# Route name of requests that leave through the process environment, as in `HttpClient`.
ENVIRONMENT_ROUTE = "environment"

# Headers that carry credentials, whatever a source's TRAWL policy allows.
_SENSITIVE_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})


@dataclass(slots=True)
class Exchange:
    """What happened to one request, for its `http.request` event."""

    cache: str
    fetchers: list[str] = field(default_factory=list)
    attempts: int = 0
    route: str | None = None
    remote: RemoteTrace | None = None
    origin_not_modified: bool = False
    rejected_response: Response | None = None
    page_check: Callable[[bytes, str], object] | None = None


class OpenBlockError(BlockedError):
    """A block that not every transport of the ladder met, so it is never cached."""


def _failure_type(challenged: bool, incomplete: bool) -> type[SourceError]:
    """Pick the error that ends a ladder: only a block every transport met is cached."""
    if not challenged:
        return SourceError
    return OpenBlockError if incomplete else BlockedError


# Sends one request through one transport with the client's rate limit and retries.
type Attempt = Callable[[Escalation, Request, str, Exchange], Awaitable[Response]]


def _host_allowed(host: str, patterns: Collection[str]) -> bool:
    """Whether a host is named by a TRAWL policy, whose leading dot adds the subdomains."""
    for pattern in patterns:
        suffix = pattern.removeprefix("*")
        if suffix.startswith("."):
            if host == suffix[1:] or host.endswith(suffix):
                return True
        elif host == pattern:
            return True
    return False


class Ladder:
    """The transports of one client and the climb through them when a page is refused.

    A request starts at the transport that last worked and moves to the next one when it
    meets a challenge, a missing page state, or a network failure. A headless browser that
    meets a challenge retries headed, and the source stays headed; a hidden browser does
    not, because it must not show a window.
    """

    def __init__(  # noqa: PLR0913 -- the collaborators of one client, each a keyword
        self,
        *,
        settings: HttpSettings,
        browser_settings: HttpSettings,
        steps: list[Escalation],
        unavailable: list[str],
        plain: Fetcher,
        escalations: Mapping[Escalation, FetcherFactory],
        sessions: BrowserSessions,
        proxy: str | None,
        route: str,
        headers: Mapping[str, str],
        secret_params: Collection[str],
        refusal_markers: tuple[tuple[str, str], ...],
        trawl: TrawlPolicy | None,
        attempt: Attempt,
    ) -> None:
        self._settings = settings
        self._browser_settings = browser_settings
        self._steps = steps
        self._unavailable = unavailable
        self._plain = plain
        self._escalations = escalations
        self._sessions = sessions
        self._proxy = proxy
        self._route = route
        self._headers = headers
        self._secret_params = secret_params
        self._refusal_markers = refusal_markers
        self._trawl = trawl
        self._attempt = attempt
        self._escalated: dict[Escalation, Fetcher] = {}
        self._level = 0
        self._configured_mode = BrowserMode.of(settings)
        self._mode = self._configured_mode

    async def aclose(self) -> None:
        """Close every transport the ladder opened, even when closing one fails."""
        fetchers = [self._plain, *self._escalated.values()]
        self._escalated.clear()
        await close_all(*(fetcher.aclose() for fetcher in fetchers))

    def _route_of(self, request: Request) -> str:
        """Name the route of one request: a host on the bypass list skips the proxy."""
        if self._route not in {DIRECT, ENVIRONMENT_ROUTE} and bypassed(
            urlsplit(request.url).hostname or "",
            self._settings.proxy_bypass,
        ):
            return DIRECT
        return self._route

    def _fetcher(self, step: Escalation) -> Fetcher:
        if step is Escalation.HTTPX:
            return self._plain
        if step not in self._escalated:
            self._escalated[step] = self._escalations[step](self._settings, self._proxy)
        return self._escalated[step]

    def _label(self, step: Escalation) -> str:
        if step is Escalation.HTTPX:
            return self._plain.name
        if step in BROWSER_STEPS and self._mode is not self._configured_mode:
            return f"{step}[{self._mode}]"
        return str(step)

    def _next_step(
        self,
        steps: list[Escalation],
        level: int,
        first: int,
        notes: list[str],
    ) -> Escalation | None:
        """Return the transport at `level` of a request's steps, or None when they end there.

        Transports that another request dropped meanwhile leave the steps.

        A browser after the request's first transport is not started when less adapter time
        is left than one page load: it would turn a blocked source into a timeout, so the
        request ends with what it has. Plain clients answer in seconds and always run.
        """
        while level < len(steps) and steps[level] not in self._steps:
            del steps[level]
        if level >= len(steps):
            return None
        step = steps[level]
        if level == first or step not in BROWSER_STEPS:
            return step
        left = adapter_time_left()
        if left is None or left >= self._settings.timeout:
            return step
        notes.append(
            f"{self._label(step)} skipped: {left:.0f} s left of the adapter timeout",
        )
        trace(logger, TraceEvent.HTTP_STEP_SKIPPED, step=step, left_s=round(left, 1))
        return None

    def _falls_back(self, step: Escalation, challenge: str) -> bool:
        """Whether a challenge in this headless browser step is retried headed.

        A refusal of the address, such as an Akamai block, is the same with a window.
        """
        return (
            step in BROWSER_STEPS
            and challenge in SOLVABLE_CHALLENGES
            and self._mode is BrowserMode.HEADLESS
            and self._settings.headed_fallback
        )

    def _has_credentials(self, request: Request, safe_url: str) -> bool:
        """Whether a request carries a credential in its URL or headers."""
        names = {name.lower() for name in self._headers}
        names.update(name.lower() for name, _ in request.headers)
        return (
            safe_url != request.full_url
            or urlsplit(request.url).username is not None
            or bool(names & _SENSITIVE_HEADERS)
        )

    def _bare_skip(self, request: Request, safe_url: str) -> str:
        """Skip a remote step for anything but a bare public GET."""
        parts = urlsplit(request.url)
        if (
            request.method != "GET"
            or request.body is not None
            or parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.fragment
        ):
            return "only public HTTP GET requests are supported"
        if self._has_credentials(request, safe_url):
            return "the request contains credentials"
        if request.headers:
            return "the request needs custom headers"
        return ""

    def _trawl_skip(self, request: Request, safe_url: str) -> str:
        """Skip native TRAWL unless the request fits the source's policy or is a bare GET."""
        policy = self._trawl
        if policy is None:
            return self._bare_skip(request, safe_url)
        if reason := self._trawl_target_skip(policy, request):
            return reason
        if self._has_credentials(request, safe_url):
            return "the request contains credentials"
        if any(name.lower() not in policy.headers for name, _ in request.headers):
            return "the request needs custom headers"
        return ""

    def _trawl_target_skip(self, policy: TrawlPolicy, request: Request) -> str:
        """Skip a TRAWL request whose method, host, or body the policy does not name."""
        parts = urlsplit(request.url)
        body = request.body
        reason = ""
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.fragment:
            reason = "only public HTTP GET requests are supported"
        elif request.method == "GET":
            reason = "" if body is None else "only public HTTP GET requests are supported"
        elif request.method != policy.method:
            reason = "the request method is not in the source's TRAWL policy"
        elif not _host_allowed(parts.hostname, policy.hosts):
            reason = "the host is not in the source's TRAWL policy"
        elif body is not None and not any(
            name.lower() == "content-type" for name, _ in request.headers
        ):
            reason = "the request has a body without a content-type header"
        elif body is not None and request.body_encoding != policy.body_encoding:
            reason = "the request body encoding is not in the source's TRAWL policy"
        return reason

    def _trawl_takes_proxy(self, step: Escalation, request: Request) -> bool:
        """Whether TRAWL can use the source's proxy; it fixes that of a session on creation."""
        return (
            step is Escalation.TRAWL
            and self._proxy != DIRECT
            and not bypassed(urlsplit(request.url).hostname or "", self._settings.proxy_bypass)
            and (self._trawl is None or self._trawl.session is None)
        )

    def _remote_skip(self, step: Escalation, request: Request, safe_url: str) -> str:
        """Return why a remote step cannot carry the request, or an empty string."""
        if self._proxy is not None and not self._trawl_takes_proxy(step, request):
            return "the source has an explicit proxy route"
        if step is Escalation.TRAWL:
            return self._trawl_skip(request, safe_url)
        return self._bare_skip(request, safe_url)

    def can_fall_back(self, step: Escalation, request: Request, safe_url: str) -> bool:
        """Whether a later transport can carry the request when this one fails."""
        if step not in self._steps:
            return False
        return any(
            later not in REMOTE_HTML_STEPS or not self._remote_skip(later, request, safe_url)
            for later in self._steps[self._steps.index(step) + 1 :]
        )

    async def _try_step(
        self,
        step: Escalation,
        request: Request,
        safe_url: str,
        exchange: Exchange,
    ) -> Response:
        if step in REMOTE_HTML_STEPS and (reason := self._remote_skip(step, request, safe_url)):
            trace(logger, TraceEvent.HTTP_STEP_SKIPPED, step=step, reason=reason)
            name = "TRAWL" if step is Escalation.TRAWL else "FlareSolverr"
            raise TransportError(f"{name} skipped: {reason}")
        return await self._attempt(step, request, safe_url, exchange)

    async def fetch(
        self, request: Request, exchange: Exchange, *, stop_on_challenge: bool = False
    ) -> Response:
        """Return the first usable response, trying the transports in order.

        Raises `BlockedError` (`OpenBlockError` when some transport did not meet the
        challenge) or `SourceError` when none gives a usable page.
        """
        safe_url = redact(request.full_url, self._secret_params)
        reason = ""
        tried: list[str] = []
        challenge_reason: str | None = None
        notes: list[str] = []
        incomplete = False
        # The request's own copy: parallel requests may drop transports while it waits.
        steps = list(self._steps)
        level = first = self._start_level(request, safe_url)
        while (
            not (stop_on_challenge and challenge_reason)
            and (step := self._next_step(steps, level, first, notes)) is not None
        ):
            try:
                response = await self._try_step(step, request, safe_url, exchange)
            except TransportError as error:
                error.url = error.url or safe_url
                if level == len(steps) - 1 and challenge_reason is None:
                    raise
                notes.append(f"{self._label(step)} failed: {error}")
                incomplete = True
                trace(logger, TraceEvent.HTTP_STEP_FAILED, step=step, reason=str(error))
                level += 1
                continue
            except SourceError as error:
                error.url = error.url or safe_url
                raise
            except ConfigurationError as error:
                del steps[level]
                await self._drop_step(step, error)
                continue
            self._remember(exchange, response)
            label = self._label(step)
            tried.append(label)
            problem = self._problem(
                response, safe_url, label, exchange.route or "", request.required_marker
            )
            if problem is None:
                self._settle(step)
                return response
            reason, challenge = problem
            challenge_reason = reason if challenge else challenge_reason
            if challenge and not stop_on_challenge and self._falls_back(step, reason):
                self._mode = BrowserMode.HEADED
                renew_budget()
                trace(logger, TraceEvent.HTTP_HEADED_FALLBACK, url=safe_url, fetcher=label)
                continue
            level += 1
        incomplete |= not (stop_on_challenge and challenge_reason) and level < len(steps)
        kind = _failure_type(challenge_reason is not None, incomplete)
        detail = challenge_reason or reason or "no usable transport"
        raise self._failure(kind, detail, tried, notes, safe_url)

    @staticmethod
    def _remember(exchange: Exchange, response: Response) -> None:
        """Keep the remote diagnostics of a step for the request trace."""
        if response.remote is not None:
            exchange.remote = response.remote

    def _settle(self, step: Escalation) -> None:
        """Start later requests at the transport that worked, unless it was dropped meanwhile."""
        if step in self._steps:
            self._level = self._steps.index(step)

    def _start_level(self, request: Request, safe_url: str) -> int:
        if not self._steps:
            return 0
        step = self._steps[self._level]
        if step in REMOTE_HTML_STEPS and self._remote_skip(step, request, safe_url):
            return 0
        return self._level

    def _failure(
        self,
        kind: type[SourceError],
        detail: str,
        tried: list[str],
        notes: list[str],
        url: str,
    ) -> SourceError:
        """Build the error that ends a ladder; a block some transport did not meet is not cached."""
        messages = [*self._unavailable, *notes]
        if tried:
            messages.insert(0, f"tried {', '.join(tried)}")
        return kind(f"{detail} ({'; '.join(messages)})" if messages else detail, url=url)

    def _problem(
        self,
        response: Response,
        safe_url: str,
        label: str,
        route_name: str,
        marker: bytes | None,
    ) -> tuple[str, bool] | None:
        """Return why a page is unusable and whether it is a challenge, or None when usable."""
        challenge = response.challenge or detect_challenge(
            response.status,
            response.headers,
            response.content,
            refusal_markers=self._refusal_markers,
        )
        if challenge:
            trace(
                logger,
                TraceEvent.HTTP_CHALLENGE,
                url=safe_url,
                status=response.status,
                challenge=challenge,
                fetcher=label,
                route=route_name,
            )
            return challenge, True
        # A known error status is classified by its status; other pages must show the marker.
        if marker is not None and response.ok and marker not in response.content:
            trace(logger, TraceEvent.HTTP_PAGE_INCOMPLETE, url=safe_url, fetcher=label)
            return "required page state missing", False
        return None

    async def _drop_step(self, step: Escalation, error: ConfigurationError) -> None:
        """Remove an unavailable transport, unless a parallel request already did."""
        if step in self._steps:
            trace(logger, TraceEvent.HTTP_STEP_DROPPED, step=step, reason=str(error))
            self._unavailable.append(f"{step} unavailable: {error}")
            level = self._steps.index(step)
            del self._steps[level]
            if level < self._level:
                self._level -= 1
            self._level = min(self._level, max(len(self._steps) - 1, 0))
        if (fetcher := self._escalated.pop(step, None)) is not None:
            await fetcher.aclose()

    async def _fetch_once(self, step: Escalation, request: Request) -> Response:
        if step is Escalation.IMPERSONATE:
            # curl_cffi brings the browser headers of its TLS profile; only the adapter's
            # own, such as a source's User-Agent setting, are added to the caller's.
            headers = (*self._headers.items(), *request.headers)
            return await self._fetcher(step).fetch(replace(request, headers=headers))
        if step not in BROWSER_STEPS:
            return await self._fetcher(step).fetch(request)
        factory = self._escalations[step]
        async with self._sessions.use(
            step,
            factory,
            self._browser_settings,
            self._proxy,
            self._mode,
        ) as lease:
            if lease.mode is not BrowserMode.HEADED:
                return await lease.fetcher.fetch(request)

            # A visible browser may wait for a visitor; its requests are not adapter time.
            self._mode = BrowserMode.HEADED
            async with pause_adapter_timeout():
                return await lease.fetcher.fetch(request)

    async def send(self, step: Escalation, request: Request, exchange: Exchange) -> Response:
        """Send one request through one transport, recording it on the exchange."""
        try:
            return await self._fetch_once(step, request)
        finally:
            exchange.fetchers.append(self._label(step))
            exchange.route = str(step) if step in REMOTE_HTML_STEPS else self._route_of(request)
