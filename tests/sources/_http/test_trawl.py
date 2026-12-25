import json
import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from uyedig.core import TRACE_ATTRIBUTE, BlockedError, NotFoundError, RateLimitedError, SourceError
from uyedig.sources import Escalation, LookupConfig
from uyedig.sources._http import (
    ClientSpec,
    HttpClient,
    HttpResources,
    Profile,
    Request,
    Response,
    ResponseCache,
    cache_key,
)
from uyedig.sources._http.messages import TransportError

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "trawl"
_URL = "http://smoke.boomkat.com:8080/products/"
_PROXY = "http://proxy.example:3128"
_TRAWL = "http://127.0.0.1:8191/scrape"
_SESSIONS = "http://127.0.0.1:8191/sessions"


def _client(  # noqa: PLR0913 -- the parts of one test client
    mock: httpx.MockTransport,
    *,
    cache: ResponseCache | None = None,
    source: str = "boomkat",
    trawl: Mapping[str, object] | None = None,
    profile: Profile = Profile.BROWSER,
    spec_headers: Mapping[str, str] | None = None,
    no_policy: bool = False,
    proxy: str | None = None,
    bypass: tuple[str, ...] = (),
) -> HttpClient:
    source_settings: dict[str, object] = {"rate": 10000}
    if profile is Profile.BROWSER:
        source_settings["html_transports"] = ["browser"]
    if no_policy:
        source_settings["trawl"] = None
    if trawl is not None:
        source_settings["trawl"] = trawl
    if proxy is not None:
        source_settings["proxy"] = proxy
    config = LookupConfig.model_validate(
        {
            "http": {
                "browser_backend": "trawl",
                "max_response_bytes": 1024,
                "proxy_bypass": bypass,
            },
            "sources": {source: source_settings},
        }
    )
    settings = config.client_settings(source)
    if profile is Profile.BROWSER:
        assert settings.html_transports == (Escalation.TRAWL,)
    headers = {"user-agent": "uyedig-test"} if spec_headers is None else spec_headers
    return HttpClient(
        ClientSpec(
            source,
            profile,
            headers=headers,
            secret_params=frozenset({"token"}),
            recover_not_modified=source == "beatport",
        ),
        settings,
        HttpResources(cache=cache, transport=mock),
    )


def _page(**changes: object) -> httpx.Response:
    page: dict[str, object] = {
        "url": _URL + "html",
        "html": "<p>Rendered page</p>",
        "statusCode": 200,
        "tier": 1,
        "sessionCached": False,
        "redirectChain": [_URL + "html"],
    }
    page.update(changes)
    return httpx.Response(200, json=page)


def _trawl_records(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    return [
        getattr(record, TRACE_ATTRIBUTE) for record in caplog.records if record.msg == "http.trawl"
    ]


def _request_record(caplog: pytest.LogCaptureFixture) -> dict[str, Any]:
    records = [
        getattr(record, TRACE_ATTRIBUTE)
        for record in caplog.records
        if record.msg == "http.request"
    ]
    return next((fields for fields in records if "remote" in fields), records[-1])


@pytest.mark.asyncio
async def test_native_redirect_diagnostics_and_positive_cache(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="uyedig")
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        page = json.loads((_FIXTURES / "redirect.json").read_bytes())
        page["cookies"] = [{"value": "test-cookie-value"}]
        page["timings"][0]["reason"] = "untested service text"
        page["redirectChain"] = [_URL + "redirect", _URL + "html"]
        return httpx.Response(200, json=page)

    cache = ResponseCache(tmp_path / "cache.sqlite")
    try:
        async with _client(httpx.MockTransport(handle), cache=cache, no_policy=True) as client:
            response = await client.get(_URL + "redirect")
            assert await client.get(_URL + "redirect") == response
    finally:
        cache.close()
    assert response.status == 200
    assert response.url == _URL + "html"
    assert "controlled-shop-text" in response.text

    (sent,) = requests
    assert (sent.method, str(sent.url)) == ("POST", _TRAWL)
    assert json.loads(sent.content) == {
        "url": _URL + "redirect",
        "maxTimeout": 13000,
        "solveEmbeddedCaptchas": False,
        "blockedEvidence": True,
        "redirectChain": True,
    }
    (fields,) = _trawl_records(caplog)
    assert fields["method"] == "GET"
    assert fields["tier"] == 1
    assert fields["fetch_method"] == "http"
    assert fields["session"] is None
    assert fields["session_reused"] is False
    assert fields["origin_status"] == 200
    assert fields["total_ms"] >= 0
    assert fields["challenge"] is None
    assert fields["blocked_evidence"] is False
    assert fields["redirect_chain"] == [_URL + "redirect", _URL + "html"]
    assert fields["timings"][0] == {
        "tier": 1,
        "status": "success",
        "duration_ms": 3,
        "reason": "untested service text",
    }
    assert "test-cookie-value" not in repr(fields)
    assert "controlled-shop-text" not in repr(fields)
    remote = _request_record(caplog)["remote"]
    assert isinstance(remote, dict)
    assert (remote["tier"], remote["session_reused"]) == (1, False)


@pytest.mark.asyncio
async def test_native_policy_post_sends_method_body_headers_and_tier(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="uyedig")
    sent: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return _page(tier=2, sessionCached=True)

    trawl = {
        "method": "POST",
        "body_encoding": "utf-8",
        "hosts": [".example.org"],
        "headers": ["content-type", "origin"],
        "max_tier": 3,
        "wait_for_selector": "#results",
        "content_wait_for_selector": "main",
    }
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Origin": "https://www.example.org",
    }
    async with _client(httpx.MockTransport(handle), source="ra", trawl=trawl) as client:
        response = await client.request(
            "POST",
            "https://www.example.org/search",
            headers=headers,
            body=b"q=ambient",
        )

    assert response.text == "<p>Rendered page</p>"
    (request,) = sent
    assert json.loads(request.content) == {
        "url": "https://www.example.org/search",
        "maxTimeout": 13000,
        "solveEmbeddedCaptchas": False,
        "blockedEvidence": True,
        "redirectChain": True,
        "method": "POST",
        "body": "q=ambient",
        "headers": headers,
        "maxTier": 3,
        "waitForSelector": "#results",
        "contentWaitForSelector": "main",
    }
    (fields,) = _trawl_records(caplog)
    assert fields["method"] == "POST"
    assert fields["tier"] == 2
    assert fields["fetch_method"] == "browser"


@pytest.mark.asyncio
async def test_native_policy_accepts_a_base64_body() -> None:
    sent: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return _page()

    trawl = {
        "method": "POST",
        "body_encoding": "base64",
        "hosts": ["www.example.org"],
        "headers": ["content-type"],
    }
    async with _client(httpx.MockTransport(handle), source="ra", trawl=trawl) as client:
        await client.request(
            "POST",
            "https://www.example.org/graphql",
            headers={"content-type": "application/json"},
            body=b"\xff\xfe",
            body_encoding="base64",
        )

    payload = json.loads(sent[0].content)
    assert payload["body"] == "//4="
    assert payload["bodyEncoding"] == "base64"
    assert payload["maxTier"] == 4


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"method": "POST", "body": b"{}"}, "only public HTTP GET requests"),
        (
            {
                "method": "POST",
                "body": b"q=1",
                "headers": {"content-type": "text/plain"},
                "trawl": {
                    "method": "POST",
                    "hosts": ["example.org"],
                    "headers": ["content-type"],
                },
                "url": "https://example.net/search",
            },
            "the host is not in the source's TRAWL policy",
        ),
        (
            {
                "method": "POST",
                "body": b"q=1",
                "headers": {"content-type": "text/plain"},
                "trawl": {"hosts": ["example.org"], "headers": ["content-type"]},
                "url": "https://example.org/search",
            },
            "the request method is not in the source's TRAWL policy",
        ),
        (
            {
                "method": "POST",
                "body": b"q=1",
                "headers": {"x-requested-with": "XMLHttpRequest"},
                "trawl": {
                    "method": "POST",
                    "hosts": ["example.org"],
                    "headers": ["content-type"],
                },
                "url": "https://example.org/search",
            },
            "the request has a body without a content-type header",
        ),
        (
            {
                "method": "POST",
                "body": b"q=1",
                "headers": {"content-type": "text/plain", "x-trace": "yes"},
                "trawl": {
                    "method": "POST",
                    "hosts": ["example.org"],
                    "headers": ["content-type"],
                },
                "url": "https://example.org/search",
            },
            "the request needs custom headers",
        ),
        (
            {
                "method": "POST",
                "body": b"q=1",
                "headers": {"cookie": "session=private", "content-type": "text/plain"},
                "trawl": {
                    "method": "POST",
                    "hosts": ["example.org"],
                    "headers": ["content-type"],
                },
                "url": "https://example.org/search",
            },
            "the request contains credentials",
        ),
    ],
)
@pytest.mark.asyncio
async def test_native_policy_rejects_ineligible_requests(
    changes: dict[str, object], reason: str
) -> None:
    calls: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return _page()

    trawl = changes.get("trawl")
    method = str(changes.get("method", "GET"))
    url = str(changes.get("url", _URL + "html"))
    body = changes.get("body")
    headers = changes.get("headers")
    async with _client(
        httpx.MockTransport(handle),
        source="ra",
        trawl=trawl if isinstance(trawl, dict) else None,
        no_policy=trawl is None,
    ) as client:
        with pytest.raises(TransportError, match=reason):
            await client.request(
                method,
                url,
                headers=headers if isinstance(headers, dict) else None,
                body=body if isinstance(body, bytes) else None,
            )
    assert calls == []


@pytest.mark.asyncio
async def test_native_policy_rejects_a_credential_in_the_source_headers() -> None:
    calls: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return _page()

    async with _client(
        httpx.MockTransport(handle),
        spec_headers={"authorization": "Bearer private"},
    ) as client:
        with pytest.raises(TransportError, match="the request contains credentials"):
            await client.get(_URL + "html")
    assert calls == []


@pytest.mark.asyncio
async def test_native_policy_derives_and_reuses_one_session(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="uyedig")
    sessions: list[httpx.Request] = []
    scrapes: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == _SESSIONS:
            sessions.append(request)
            return httpx.Response(201 if len(sessions) == 1 else 409, json={"id": "uyedig-ra"})
        scrapes.append(request)
        return _page(tier=3, sessionCached=True, statusCode=200)

    trawl = {
        "method": "POST",
        "hosts": ["example.org"],
        "headers": ["content-type"],
        "session": "search",
        "max_tier": 3,
    }
    async with _client(httpx.MockTransport(handle), source="ra", trawl=trawl) as client:
        for _ in range(2):
            await client.request(
                "POST",
                "https://example.org/search",
                headers={"content-type": "text/plain"},
                body=b"q=1",
            )

    (session,) = sessions
    assert json.loads(session.content) == {"id": "uyedig-ra-search"}
    assert [json.loads(scrape.content)["sessionId"] for scrape in scrapes] == [
        "uyedig-ra-search",
        "uyedig-ra-search",
    ]
    records = _trawl_records(caplog)
    assert [record["session"] for record in records] == ["uyedig-ra-search"] * 2
    assert [record["session_reused"] for record in records] == [True, True]
    assert [record["origin_status"] for record in records] == [None, None]


@pytest.mark.asyncio
async def test_native_blocked_reply_is_classified(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="uyedig")

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            500,
            json={
                "error": "All tiers were blocked",
                "timings": [
                    {"tier": 1, "status": "blocked", "durationMs": 5, "reason": "http-403"},
                    {
                        "tier": 3,
                        "status": "blocked",
                        "durationMs": 1200,
                        "reason": "cloudflare-persistent",
                    },
                ],
                "blockedEvidence": {
                    "tier": 3,
                    "status": "blocked",
                    "reason": "cloudflare-persistent",
                    "url": _URL + "html",
                    "statusCode": 403,
                    "html": "<title>Just a moment...</title>",
                },
            },
        )

    async with _client(httpx.MockTransport(handle)) as client:
        with pytest.raises(BlockedError, match="Cloudflare challenge"):
            await client.get(_URL + "html")

    (fields,) = _trawl_records(caplog)
    assert fields["tier"] == 3
    assert fields["origin_status"] == 403
    assert fields["challenge"] == "Cloudflare challenge"
    assert fields["challenge_reason"] == "cloudflare-persistent"
    assert fields["blocked_evidence"] is True
    remote = _request_record(caplog)["remote"]
    assert isinstance(remote, dict)
    assert remote["tier"] == 3
    assert remote["challenge"] == "Cloudflare challenge"
    assert remote["reason"] == "cloudflare-persistent"
    assert remote["blocked_evidence"] is True


@pytest.mark.parametrize(
    ("route", "rpc_status", "error"),
    [("missing", 200, NotFoundError), ("blocked", 500, BlockedError)],
)
@pytest.mark.asyncio
async def test_native_origin_errors(route: str, rpc_status: int, error: type[Exception]) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == _TRAWL
        return httpx.Response(rpc_status, content=(_FIXTURES / f"{route}.json").read_bytes())

    async with _client(httpx.MockTransport(handle)) as client:
        with pytest.raises(error):
            await client.get(_URL + route)


@pytest.mark.parametrize(
    ("body", "rpc_status", "message"),
    [
        (b"{}", 200, "invalid TRAWL response"),
        (b"{" + b"x" * 100_000, 200, "response envelope is too large"),
        (
            b'{"url":"http://smoke.boomkat.com","tier":1,"html":"' + b"x" * 2048 + b'"}',
            200,
            "page is too large",
        ),
        (
            b'{"url":"https://name:secret@example.com","tier":1,"html":"x"}',
            200,
            "invalid TRAWL page URL",
        ),
        (b'{"error":"Scrape deadline exceeded"}', 500, "TRAWL scrape timed out"),
        (b'{"error":"service trouble"}', 403, "TRAWL could not retrieve the page"),
    ],
)
@pytest.mark.asyncio
async def test_native_service_failure(body: bytes, rpc_status: int, message: str) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == _TRAWL
        return httpx.Response(rpc_status, content=body)

    async with _client(httpx.MockTransport(handle)) as client:
        with pytest.raises(TransportError, match=message):
            await client.get(_URL + "html")


@pytest.mark.parametrize(
    ("body", "retry_after", "session"),
    [
        ({"error": "Service is busy"}, "30", False),
        ({"error": {"message": "Service is busy"}}, "30", False),
        ({"error": "Service is busy"}, None, False),
        ({"error": "Service is busy"}, "30", True),
    ],
)
@pytest.mark.asyncio
async def test_trawl_service_rate_limit_does_not_cool_down_origin(
    tmp_path: Path, body: dict[str, object], retry_after: str | None, session: bool
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == (_SESSIONS if session else _TRAWL)
        headers = {"Retry-After": retry_after} if retry_after is not None else {}
        return httpx.Response(429, json=body, headers=headers)

    cache = ResponseCache(tmp_path / "cache.sqlite")
    try:
        started = datetime.now(UTC)
        async with _client(
            httpx.MockTransport(handle),
            cache=cache,
            trawl={"session": "releases"} if session else None,
        ) as client:
            with pytest.raises(RateLimitedError, match="TRAWL service returned HTTP 429") as error:
                await client.get(_URL + "html")

        assert error.value.status == 429
        if retry_after is None:
            assert error.value.retry_at is None
        else:
            assert error.value.retry_at is not None
            delay = timedelta(seconds=int(retry_after))
            assert started + delay <= error.value.retry_at <= datetime.now(UTC) + delay
        assert await cache.rate_limit_deadline("smoke.boomkat.com") is None
    finally:
        cache.close()


@pytest.mark.asyncio
async def test_trawl_origin_rate_limit_retains_its_classification() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == _TRAWL
        return httpx.Response(
            429,
            json={
                "error": "Origin refused the request",
                "timings": [
                    {"tier": 1, "status": "blocked", "durationMs": 1, "reason": "http-429"},
                ],
            },
        )

    async with _client(httpx.MockTransport(handle)) as client:
        with pytest.raises(RateLimitedError, match="too many requests") as error:
            await client.get(_URL + "html")

    assert error.value.status == 429


@pytest.mark.asyncio
async def test_invalid_trawl_envelope_reports_fields_without_input() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == _TRAWL
        return httpx.Response(502, json={"error": {"private": "do not log this"}})

    async with _client(httpx.MockTransport(handle)) as client:
        with pytest.raises(TransportError) as failure:
            await client.get(_URL + "html")

    assert str(failure.value) == "invalid TRAWL response (HTTP 502; error)"


@pytest.mark.asyncio
async def test_native_socket_timeout_and_ineligible_requests() -> None:
    calls: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise httpx.ReadTimeout("transport detail", request=request)

    async with _client(httpx.MockTransport(handle), no_policy=True) as client:
        with pytest.raises(TransportError, match="only public HTTP GET requests"):
            await client.request("POST", _URL + "html", body=b"{}")
        with pytest.raises(TransportError, match="request contains credentials"):
            await client.get(_URL + "html", params={"token": "private"})
        with pytest.raises(TransportError, match=r"TRAWL request failed \(ReadTimeout\)"):
            await client.get(_URL + "html")
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_native_session_that_expired_is_recreated() -> None:
    sessions: list[httpx.Request] = []
    scrapes: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == _SESSIONS:
            sessions.append(request)
            return httpx.Response(201, json={"id": "uyedig-ra-search"})
        scrapes.append(request)
        if len(scrapes) == 1:
            return httpx.Response(404, json={"error": "Session not found"})
        return _page(tier=3)

    trawl = {
        "method": "POST",
        "hosts": ["example.org"],
        "headers": ["content-type"],
        "session": "search",
        "max_tier": 3,
    }
    async with _client(httpx.MockTransport(handle), source="ra", trawl=trawl) as client:
        response = await client.request(
            "POST",
            "https://example.org/search",
            headers={"content-type": "text/plain"},
            body=b"q=1",
        )

    assert response.text == "<p>Rendered page</p>"
    assert len(sessions) == 2
    assert len(scrapes) == 2


@pytest.mark.asyncio
async def test_api_profile_never_selects_remote_html(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="uyedig")
    sent: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"count": 0})

    async with _client(
        httpx.MockTransport(handle), source="musicbrainz", profile=Profile.API
    ) as client:
        response = await client.get("https://musicbrainz.org/ws/2/release", params={"query": "x"})

    assert response.json() == {"count": 0}
    (request,) = sent
    assert str(request.url) == "https://musicbrainz.org/ws/2/release?query=x"
    assert _trawl_records(caplog) == []
    (record,) = (record for record in caplog.records if record.msg == "http.request")
    assert getattr(record, TRACE_ATTRIBUTE)["fetchers"] == ["httpx"]


@pytest.mark.asyncio
async def test_native_browser_status_may_be_synthetic(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="uyedig")

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "url": _URL + "html",
                "html": "<p>Rendered page</p>",
                "statusCode": 200,
                "tier": 2,
                "sessionCached": True,
            },
        )

    async with _client(httpx.MockTransport(handle)) as client:
        response = await client.get(_URL + "html")

    assert response.status is None
    assert response.text == "<p>Rendered page</p>"
    (fields,) = _trawl_records(caplog)
    assert fields["fetch_method"] == "browser"
    assert fields["session_reused"] is True


@pytest.mark.asyncio
async def test_native_browser_page_is_cached_across_client_lifetimes(tmp_path: Path) -> None:
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _page(tier=2)

    path = tmp_path / "cache.sqlite"
    for _ in range(2):
        cache = ResponseCache(path)
        try:
            async with _client(httpx.MockTransport(handle), cache=cache) as client:
                response = await client.get(_URL + "html", required_marker=b"Rendered page")
                assert response.status is None
                assert response.text == "<p>Rendered page</p>"
        finally:
            cache.close()

    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("expired_by", "marker", "second_status"),
    [
        (None, b"Rendered", 200),
        (None, b"Rendered", 304),
        (None, b"Rendered", 404),
        (1, b"Rendered", None),
        (1, b"fresh", 200),
        (86401, b"Rendered", 304),
    ],
)
async def test_beatport_not_modified(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    expired_by: float | None,
    marker: bytes,
    second_status: int | None,
) -> None:
    caplog.set_level(logging.DEBUG, logger="uyedig")
    now = 100.0
    status_codes = iter([304, second_status])
    urls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        urls.append(json.loads(request.content)["url"])
        status = next(status_codes)
        return _page(statusCode=status, tier=2, html="<p>Rendered fresh page</p>")

    url = _URL + "html"
    path = tmp_path / "cache.sqlite"
    key = cache_key("beatport", Request("GET", url), ())
    if expired_by is not None:
        cache = ResponseCache(path, clock=lambda: now)
        await cache.put(key, Response(url, None, b"<p>Rendered stale page</p>"), ttl=10)
        cache.close()
        now += 10 + expired_by

    cache = ResponseCache(path, clock=lambda: now)
    try:
        async with _client(httpx.MockTransport(handle), source="beatport", cache=cache) as client:
            if second_status is None:
                assert (
                    await client.get(url, required_marker=marker)
                ).text == "<p>Rendered stale page</p>"
                assert await cache.get(key) is None
                assert _request_record(caplog)["cache"] == "stale"
            elif second_status == 304:
                with pytest.raises(SourceError, match="HTTP 304"):
                    await client.get(url, required_marker=marker)
            elif second_status == 404:
                with pytest.raises(NotFoundError):
                    await client.get(url, required_marker=marker)
            else:
                assert (
                    await client.get(url, required_marker=marker)
                ).text == "<p>Rendered fresh page</p>"
        assert _request_record(caplog)["origin_not_modified"] is True
    finally:
        cache.close()
    assert urls == [url] * (1 if second_status is None else 2)


@pytest.mark.asyncio
async def test_beatport_retries_without_validators_when_stale_page_fails_check(
    tmp_path: Path,
) -> None:
    now = 100.0
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(304) if len(requests) == 1 else httpx.Response(200, text="valid")

    def check(content: bytes, url: str) -> None:
        if content != b"valid":
            raise SourceError("incomplete page", url=url)

    url = _URL + "html"
    cache = ResponseCache(tmp_path / "cache.sqlite", clock=lambda: now)
    key = cache_key("beatport", Request("GET", url), ())
    try:
        await cache.put(key, Response(url, 200, b"stale page"), ttl=10)
        now += 11
        async with _client(
            httpx.MockTransport(handle), cache=cache, source="beatport", profile=Profile.API
        ) as client:
            response = await client.request(
                "GET",
                url,
                headers={
                    "If-None-Match": '"abc"',
                    "If-Modified-Since": "Fri, 01 Jan 2010 00:00:00 GMT",
                },
                page_check=check,
            )
    finally:
        cache.close()

    assert response.text == "valid"
    first, retry = requests
    assert "if-none-match" in first.headers
    assert "if-modified-since" in first.headers
    assert "if-none-match" not in retry.headers
    assert "if-modified-since" not in retry.headers


@pytest.mark.asyncio
async def test_beatport_does_not_replay_a_cached_not_modified(tmp_path: Path) -> None:
    url = _URL + "html"

    def handle(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["url"] == url
        return _page()

    cache = ResponseCache(tmp_path / "cache.sqlite")
    try:
        await cache.put(
            cache_key("beatport", Request("GET", url), ()), Response(url, 304, b""), 100
        )
        async with _client(httpx.MockTransport(handle), cache=cache, source="beatport") as client:
            assert (await client.get(url)).text == "<p>Rendered page</p>"
    finally:
        cache.close()


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            "odesli",
            {"contentWaitForSelector": "#__next"},
        ),
        (
            "bleep",
            {
                "contentWaitForSelector": ".product-page.release, .track-list .track",
                "skipHttp": True,
            },
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_get_policy_default_sends_its_tier_and_page_wait(
    source: str,
    expected: dict[str, object],
) -> None:
    sent: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return _page(url="https://song.link/s/record")

    async with _client(
        httpx.MockTransport(handle),
        source=source,
        spec_headers={},
    ) as client:
        await client.get("https://song.link/s/record")

    (request,) = sent
    payload = json.loads(request.content)
    assert payload["maxTier"] == 3
    assert "method" not in payload
    assert {name: payload[name] for name in expected} == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trawl", "no_policy", "tier"),
    [(None, True, 3), ({"max_tier": 4}, False, 3), ({"max_tier": 2}, False, 2)],
)
async def test_trawl_takes_the_proxy_of_the_source(
    trawl: Mapping[str, object] | None, no_policy: bool, tier: int
) -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _page()

    transport = httpx.MockTransport(handle)
    async with _client(transport, trawl=trawl, no_policy=no_policy, proxy=_PROXY) as client:
        await client.get(_URL + "html")

    [request] = requests
    sent = json.loads(request.content)
    assert (sent["proxy"], sent["maxTier"]) == (_PROXY, tier)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("proxy", "bypass", "trawl"),
    [
        ("direct", (), None),
        (_PROXY, (httpx.URL(_URL).host,), None),
        (_PROXY, (), {"session": "search", "max_tier": 3}),
    ],
)
async def test_trawl_is_skipped_when_it_cannot_keep_the_route_of_the_source(
    proxy: str, bypass: tuple[str, ...], trawl: Mapping[str, object] | None
) -> None:
    transport = httpx.MockTransport(lambda _: pytest.fail("unexpected I/O"))
    async with _client(transport, proxy=proxy, bypass=bypass, trawl=trawl) as client:
        with pytest.raises(TransportError, match="explicit proxy route"):
            await client.get(_URL + "html")
