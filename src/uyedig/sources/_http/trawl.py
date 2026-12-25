import asyncio
import base64
import logging
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Annotated, Literal
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import AnyHttpUrl, BaseModel, Field, StrictBool, StrictInt, ValidationError

from uyedig.core import RateLimitedError, TraceEvent, trace
from uyedig.sources._http.messages import RemoteTrace, Request, Response, TransportError
from uyedig.sources._http.remote import read_envelope, remote_budget
from uyedig.sources._http.retry import parse_retry_after
from uyedig.sources.config import DIRECT, HttpSettings, TrawlPolicy

logger = logging.getLogger(__name__)

type _Tier = Literal[1, 2, 3, 4]
type _Encoding = Literal["utf-8", "base64"]
type _Milliseconds = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]

_ORIGIN_STATUSES = range(200, 600)
_REFUSALS = {"http-401": 401, "http-403": 403, "http-429": 429, "http-451": 451}
_RATE_LIMITED = 429
# TRAWL reports a session that expired or was replaced, and accepts an existing ID as a reuse.
_SESSION_LOST = frozenset({404, 410})
_SESSION_CREATED = frozenset({200, 201, 409})

# TRAWL's reason families, named as the rest of Uyedig names a challenge.
_CHALLENGES = (
    ("anubis", "Anubis challenge"),
    ("amazon-aws-waf", "AWS WAF challenge"),
    ("aws-waf", "AWS WAF challenge"),
    ("cloudflare", "Cloudflare challenge"),
    ("datadome", "DataDome captcha"),
    ("ddos-guard", "DDoS-Guard challenge"),
    ("imperva", "Imperva challenge"),
    ("akamai", "Akamai block"),
    ("perimeterx", "PerimeterX captcha"),
    ("sucuri", "Sucuri challenge"),
)

# TRAWL 2.0.0 serializes the HTTP body again as a byte-indexed object.
_ENVELOPE_EXPANSION = 24


class _Timing(BaseModel):
    tier: _Tier
    status: Literal["success", "blocked", "needs-js", "timeout", "error", "skipped"]
    duration_ms: _Milliseconds = Field(alias="durationMs")
    reason: str | None = None


class _BlockedEvidence(BaseModel):
    tier: _Tier
    status: Literal["blocked", "timeout"]
    reason: str | None = None
    url: AnyHttpUrl
    status_code: StrictInt | None = Field(alias="statusCode", default=None)


class _Diagnostics(BaseModel):
    timings: list[_Timing] = Field(default_factory=list)
    total_ms: _Milliseconds | None = Field(alias="totalMs", default=None)
    redirect_chain: list[AnyHttpUrl] | None = Field(alias="redirectChain", default=None)


class _Page(_Diagnostics):
    url: AnyHttpUrl
    html: str
    status_code: StrictInt | None = Field(alias="statusCode", default=None)
    tier: _Tier
    session_cached: StrictBool | None = Field(alias="sessionCached", default=None)

    @property
    def fetch_method(self) -> str:
        return "http" if self.tier == 1 else "browser"

    @property
    def origin_status(self) -> int | None:
        status = self.status_code
        if status not in _ORIGIN_STATUSES:
            return None
        # The pinned service can synthesize 200 for a browser page without a response.
        if status == HTTPStatus.OK and self.tier != 1:
            return None
        return status


class _Failure(_Diagnostics):
    error: str
    blocked_evidence: _BlockedEvidence | None = Field(alias="blockedEvidence", default=None)

    @property
    def tier(self) -> _Tier | None:
        if self.blocked_evidence is not None:
            return self.blocked_evidence.tier
        return self.timings[-1].tier if self.timings else None

    @property
    def origin_status(self) -> int | None:
        for step in reversed(self.timings):
            if step.status == "blocked" and step.reason is not None and step.reason in _REFUSALS:
                return _REFUSALS[step.reason]
        evidence = self.blocked_evidence
        if evidence is not None and evidence.status_code in _ORIGIN_STATUSES:
            return evidence.status_code
        return None

    @property
    def reason(self) -> str | None:
        evidence = self.blocked_evidence
        if evidence is not None and evidence.status == "blocked" and evidence.reason is not None:
            return evidence.reason
        for step in reversed(self.timings):
            if step.status == "blocked" and step.reason is not None:
                return step.reason
        for step in reversed(self.timings):
            if step.status == "timeout" and step.reason is not None:
                return step.reason
        return evidence.reason if evidence is not None else None

    @property
    def refused(self) -> bool:
        if any(step.status == "blocked" for step in self.timings):
            return True
        return self.blocked_evidence is not None and self.blocked_evidence.status == "blocked"

    @property
    def timed_out(self) -> bool:
        if self.error == "Scrape deadline exceeded":
            return True
        if any(step.status == "timeout" for step in self.timings):
            return True
        return self.blocked_evidence is not None and self.blocked_evidence.status == "timeout"


class _SessionLostError(Exception):
    """Signal that TRAWL no longer knows the session and it must be recreated."""


def _service_rate_limit(retry_after: str | None) -> RateLimitedError:
    now = datetime.now(UTC)
    delay = parse_retry_after(retry_after, now)
    retry_at = None
    if delay is not None:
        with suppress(OverflowError):
            retry_at = now + timedelta(seconds=delay)
    return RateLimitedError(
        "TRAWL service returned HTTP 429", status=_RATE_LIMITED, retry_at=retry_at
    )


def _challenge(reason: str | None) -> str:
    """Name the challenge TRAWL stopped at, from its reason."""
    if reason is None or reason in _REFUSALS:
        return "TRAWL origin refusal"
    for family, name in _CHALLENGES:
        if family in reason:
            return name
    return f"TRAWL {reason}"


def _session_id(source: str, name: str) -> str:
    """Return the derived TRAWL session of a source's policy."""
    return f"uyedig-{source}-{name}"


def _sessions_url(url: str) -> str:
    """Return the session endpoint that belongs to a native `/scrape` endpoint."""
    parts = urlsplit(url)
    path = parts.path.rstrip("/").removesuffix("/scrape")
    return urlunsplit((parts.scheme, parts.netloc, f"{path}/sessions", "", ""))


class TrawlFetcher:
    """Fetch HTML through the native API of a separately operated TRAWL service."""

    name = "trawl"

    def __init__(
        self,
        settings: HttpSettings,
        transport: httpx.AsyncBaseTransport | None,
        *,
        source: str,
        policy: TrawlPolicy | None,
        proxy: str | None = None,
    ) -> None:
        self._url = str(settings.trawl_url)
        self._sessions_url = _sessions_url(self._url)
        self._timeout = settings.remote_timeout or settings.timeout
        self._max_bytes = settings.max_response_bytes
        self._policy = policy
        self._proxy = None if proxy == DIRECT else proxy
        self._session = (
            _session_id(source, policy.session)
            if policy is not None and policy.session is not None
            else None
        )
        self._session_ready = False
        self._client = httpx.AsyncClient(
            timeout=self._timeout, trust_env=False, transport=transport
        )

    async def fetch(self, request: Request) -> Response:
        """Return HTML within the request and adapter time limits."""
        timeout, max_timeout_ms = remote_budget(self._timeout, "TRAWL")
        payload = self._payload(request, max_timeout_ms)
        try:
            async with asyncio.timeout(timeout):
                return await self._scrape_with_session(request, payload)
        except (httpx.RequestError, httpx.InvalidURL, TimeoutError) as error:
            raise TransportError(f"TRAWL request failed ({type(error).__name__})") from None

    async def _scrape_with_session(self, request: Request, payload: dict[str, object]) -> Response:
        """Scrape, recreating a derived session that expired between requests."""
        if self._session is not None and not self._session_ready:
            await self._create_session()
        try:
            return await self._scrape(request, payload)
        except _SessionLostError:
            await self._create_session()
        try:
            return await self._scrape(request, payload)
        except _SessionLostError:
            raise TransportError("TRAWL lost the session again") from None

    def _payload(self, request: Request, max_timeout_ms: int) -> dict[str, object]:
        payload: dict[str, object] = {
            "url": request.full_url,
            "maxTimeout": max_timeout_ms,
            "solveEmbeddedCaptchas": False,
            "blockedEvidence": True,
            "redirectChain": True,
        }
        if request.method != "GET":
            payload["method"] = request.method
        if request.body is not None:
            payload |= _body(request.body, request.body_encoding)
        if request.headers:
            payload["headers"] = dict(request.headers)
        if self._policy is not None:
            payload |= _policy_fields(self._policy)
        if self._proxy is not None:
            # Every tier takes this proxy, so tier 4 would only repeat tier 3.
            payload["proxy"] = self._proxy
            payload["maxTier"] = min(3, self._policy.max_tier if self._policy is not None else 3)
        if self._session is not None:
            payload["sessionId"] = self._session
        return payload

    async def _create_session(self) -> None:
        """Create the derived session; TRAWL reports an already existing one as a conflict."""
        async with self._client.stream(
            "POST", self._sessions_url, json={"id": self._session}
        ) as reply:
            await read_envelope(reply, self._max_bytes, "TRAWL")
            status = reply.status_code
            if status == _RATE_LIMITED:
                raise _service_rate_limit(reply.headers.get("retry-after"))
        if status not in _SESSION_CREATED:
            raise TransportError(f"TRAWL could not create the session (HTTP {status})")
        self._session_ready = True

    async def _scrape(self, request: Request, payload: dict[str, object]) -> Response:
        async with self._client.stream("POST", self._url, json=payload) as reply:
            envelope = await read_envelope(
                reply, self._max_bytes, "TRAWL", expansion=_ENVELOPE_EXPANSION
            )
            if reply.status_code in _SESSION_LOST and self._session is not None:
                self._session_ready = False
                raise _SessionLostError
            service_status = reply.status_code
            try:
                if not reply.is_success:
                    failure = _Failure.model_validate_json(envelope)
                    if service_status == _RATE_LIMITED and failure.origin_status != _RATE_LIMITED:
                        raise _service_rate_limit(reply.headers.get("retry-after"))
                    return self._failure(failure, service_status, request)
                return self._page(_Page.model_validate_json(envelope), service_status, request)
            except ValidationError as error:
                if service_status == _RATE_LIMITED:
                    raise _service_rate_limit(reply.headers.get("retry-after")) from None
                fields = ", ".join(
                    dict.fromkeys(
                        ".".join(map(str, item["loc"])) or item["type"]
                        for item in error.errors(
                            include_url=False, include_input=False, include_context=False
                        )
                    )
                )
                raise TransportError(
                    f"invalid TRAWL response (HTTP {reply.status_code}; {fields})"
                ) from None
            except UnicodeError:
                raise TransportError(
                    f"invalid TRAWL response (HTTP {reply.status_code}; invalid encoding)"
                ) from None

    def _page(self, page: _Page, service_status: int, request: Request) -> Response:
        if page.url.username is not None or page.url.password is not None:
            raise TransportError("invalid TRAWL page URL")
        content = page.html.encode()
        if len(content) > self._max_bytes:
            raise TransportError("TRAWL page is too large")
        status = page.origin_status
        self._emit(page, service_status, status, request, tier=page.tier)
        remote = self._remote(page, request, status, page.tier, page.session_cached)
        return Response(str(page.url), status, content, remote=remote)

    def _failure(self, failure: _Failure, service_status: int, request: Request) -> Response:
        origin_status = failure.origin_status
        challenge = _challenge(failure.reason) if failure.refused else None
        self._emit(
            failure,
            service_status,
            origin_status,
            request,
            tier=failure.tier,
            challenge=challenge,
            reason=failure.reason,
            blocked_evidence=failure.blocked_evidence is not None,
        )
        remote = self._remote(
            failure,
            request,
            origin_status,
            failure.tier,
            None,
            challenge=challenge,
            reason=failure.reason,
            blocked_evidence=failure.blocked_evidence is not None,
        )
        if origin_status == _RATE_LIMITED:
            return Response(request.full_url, origin_status, b"", remote=remote)
        if challenge is not None:
            return Response(
                request.full_url,
                origin_status,
                b"",
                challenge=challenge,
                remote=remote,
            )
        if failure.timed_out:
            raise TransportError("TRAWL scrape timed out")
        raise TransportError("TRAWL could not retrieve the page")

    def _remote(  # noqa: PLR0913 -- the diagnostics of one reply
        self,
        reply: _Page | _Failure,
        request: Request,
        status: int | None,
        tier: int | None,
        session_cached: bool | None,
        *,
        challenge: str | None = None,
        reason: str | None = None,
        blocked_evidence: bool = False,
    ) -> RemoteTrace:
        return RemoteTrace(
            service="TRAWL",
            method=request.method,
            tier=tier,
            status=status,
            session=self._session,
            session_cached=session_cached,
            challenge=challenge,
            reason=reason,
            blocked_evidence=blocked_evidence,
            redirect_chain=tuple(str(url) for url in reply.redirect_chain or ()),
        )

    def _emit(  # noqa: PLR0913 -- the fields of one trace event
        self,
        reply: _Page | _Failure,
        service_status: int,
        origin_status: int | None,
        request: Request,
        *,
        tier: int | None,
        challenge: str | None = None,
        reason: str | None = None,
        blocked_evidence: bool = False,
    ) -> None:
        trace(
            logger,
            TraceEvent.HTTP_TRAWL,
            method=request.method,
            service_status=service_status,
            origin_status=origin_status,
            tier=tier,
            fetch_method="http" if tier == 1 else ("browser" if tier else None),
            total_ms=reply.total_ms,
            session=self._session,
            session_reused=(reply.session_cached if isinstance(reply, _Page) else None),
            challenge=challenge,
            challenge_reason=reason,
            blocked_evidence=blocked_evidence,
            redirect_chain=[str(url) for url in reply.redirect_chain or ()],
            timings=[
                {
                    "tier": step.tier,
                    "status": step.status,
                    "duration_ms": step.duration_ms,
                    "reason": step.reason,
                }
                for step in reply.timings
            ],
        )

    async def aclose(self) -> None:
        """Close the connection to the service."""
        await self._client.aclose()


def _policy_fields(policy: TrawlPolicy) -> dict[str, object]:
    """Return the native API fields of a source's TRAWL policy."""
    fields: dict[str, object] = {"maxTier": policy.max_tier}
    if policy.skip_http:
        fields["skipHttp"] = True
    if policy.wait_for_selector is not None:
        fields["waitForSelector"] = policy.wait_for_selector
    if policy.content_wait_for_selector is not None:
        fields["contentWaitForSelector"] = policy.content_wait_for_selector
    return fields


def _body(body: bytes, encoding: _Encoding) -> dict[str, str]:
    """Return the native API fields of a request body."""
    if encoding == "base64":
        return {"body": base64.b64encode(body).decode("ascii"), "bodyEncoding": "base64"}
    try:
        return {"body": body.decode("utf-8")}
    except UnicodeDecodeError:
        raise TransportError("TRAWL request body is not UTF-8") from None
