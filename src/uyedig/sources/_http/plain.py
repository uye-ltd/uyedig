import ssl
from collections.abc import Collection, Mapping
from functools import cache

import httpx

from uyedig.sources._http.launch import bypassed
from uyedig.sources._http.messages import (
    Request,
    Response,
    ResponseTooLargeError,
    TransportError,
    TransportTimeoutError,
    lower_headers,
)
from uyedig.sources.config import DIRECT

# Seconds to open a connection, TLS included. A stalled connect is retried sooner than one
# request timeout: in full lookups the retry of a 15 s connect timeout connected in 1-4 s.
CONNECT_TIMEOUT = 5.0


@cache
def ssl_context(*, trust_env: bool) -> ssl.SSLContext:
    """Return the process-wide default TLS context, built on first use (about 20 ms).

    Sharing is safe here: httpcore sets the same ALPN list on it for every pool, since all
    clients use HTTP/2, and TLS contexts carry no event-loop state. One context per
    ``trust_env`` value keeps ``SSL_CERT_FILE`` and ``SSL_CERT_DIR`` honored only when
    httpx itself would honor them.
    """
    return httpx.create_ssl_context(trust_env=trust_env)


class _BypassTransport(httpx.AsyncBaseTransport):
    """Send each request through the proxy, or directly when its host is bypassed."""

    def __init__(
        self,
        proxied: httpx.AsyncBaseTransport,
        direct: httpx.AsyncBaseTransport,
        bypass: Collection[str],
    ) -> None:
        self._proxied = proxied
        self._direct = direct
        self._bypass = tuple(bypass)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Route one request, so a redirect to another host is routed by that host."""
        transport = self._direct if bypassed(request.url.host, self._bypass) else self._proxied
        return await transport.handle_async_request(request)

    async def aclose(self) -> None:
        """Close both connection pools."""
        await self._proxied.aclose()
        await self._direct.aclose()


def _transport(
    proxy: str | None,
    bypass: Collection[str],
    transport: httpx.AsyncBaseTransport | None,
) -> httpx.AsyncBaseTransport | None:
    """Return the transport of an explicit proxy with a bypass list, else the given one."""
    if transport is not None or proxy is None or proxy == DIRECT or not bypass:
        return transport
    return _BypassTransport(
        httpx.AsyncHTTPTransport(verify=ssl_context(trust_env=True), http2=True, proxy=proxy),
        httpx.AsyncHTTPTransport(verify=ssl_context(trust_env=True), http2=True),
        bypass,
    )


class HttpxFetcher:
    """Plain httpx transport with HTTP/2, cookies, and a response size limit."""

    name = "httpx"

    def __init__(  # noqa: PLR0913 -- independent connection settings, each a keyword
        self,
        *,
        headers: Mapping[str, str],
        timeout: float,
        max_bytes: int,
        transport: httpx.AsyncBaseTransport | None = None,
        proxy: str | None = None,
        bypass: Collection[str] = (),
    ) -> None:
        self._max_bytes = max_bytes
        routed = _transport(proxy, bypass, transport)
        trust_env = proxy is None
        self._client = httpx.AsyncClient(
            headers=dict(headers),
            timeout=httpx.Timeout(timeout, connect=min(timeout, CONNECT_TIMEOUT)),
            follow_redirects=True,
            http2=transport is None,
            transport=routed,
            # A given transport, such as a test's or the bypass one, carries the route.
            proxy=proxy if proxy != DIRECT and routed is None else None,
            trust_env=trust_env,
            verify=ssl_context(trust_env=trust_env),
        )

    async def fetch(self, request: Request) -> Response:
        """Send the request, reading at most the size limit."""
        try:
            async with self._client.stream(
                request.method,
                request.url,
                params=request.params,
                headers=request.headers,
                content=request.body,
            ) as response:
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > self._max_bytes:
                        raise ResponseTooLargeError(
                            f"response is larger than {self._max_bytes} bytes",
                        )
                    chunks.append(chunk)
                return Response(
                    url=str(response.url),
                    status=response.status_code,
                    content=b"".join(chunks),
                    headers=lower_headers(response.headers),
                )
        except httpx.TimeoutException as error:
            raise TransportTimeoutError(f"{type(error).__name__}: {error}") from error
        except (httpx.RequestError, httpx.InvalidURL) as error:
            raise TransportError(f"{type(error).__name__}: {error}") from error

    async def aclose(self) -> None:
        """Close the connection pool."""
        await self._client.aclose()
