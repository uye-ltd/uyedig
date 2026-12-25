from collections.abc import Collection
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from uyedig.core import ConfigurationError
from uyedig.sources._http.launch import bypassed
from uyedig.sources._http.messages import (
    Request,
    Response,
    ResponseTooLargeError,
    TransportError,
    TransportTimeoutError,
    install_command,
    lower_headers,
)
from uyedig.sources._http.profiles import CHROME, BrowserIdentity
from uyedig.sources.config import DIRECT

# libcurl's CURLE_OPERATION_TIMEDOUT, for connecting and for reading.
_TIMED_OUT = 28

if TYPE_CHECKING:
    from curl_cffi.requests import AsyncSession
    from curl_cffi.requests import Response as CurlResponse

MISSING_EXTRA = f"TLS impersonation needs the 'stealth' extra: {install_command('stealth')}"


class ImpersonateFetcher:
    """curl_cffi transport whose TLS and HTTP/2 fingerprint matches a real browser."""

    name = "impersonate"

    def __init__(
        self,
        *,
        timeout: float,
        max_bytes: int,
        identity: BrowserIdentity = CHROME,
        proxy: str | None = None,
        bypass: Collection[str] = (),
    ) -> None:
        try:
            from curl_cffi.requests import AsyncSession  # noqa: PLC0415 -- optional extra (R7)
        except ImportError as error:
            raise ConfigurationError(MISSING_EXTRA) from error
        self._max_bytes = max_bytes
        # The bypass list applies to an explicit proxy, as in the browsers.
        self._bypass = tuple(bypass) if proxy not in {None, DIRECT} else ()
        self._session: AsyncSession[CurlResponse] = AsyncSession(
            impersonate=identity.impersonate,
            timeout=timeout,
            allow_redirects=True,
            proxy=proxy if proxy != DIRECT else None,
            trust_env=proxy is None,
        )

    async def fetch(self, request: Request) -> Response:
        """Send the request with the browser's own headers plus the caller's.

        A bypassed host is reached directly; curl follows a redirect on the same route.
        """
        from curl_cffi.requests import RequestsError  # noqa: PLC0415 -- optional extra (R7)

        # An empty proxy map replaces the session's proxy; None keeps it. With the
        # environment ignored, curl then connects directly.
        direct = bypassed(urlsplit(request.url).hostname or "", self._bypass)
        try:
            response = await self._session.request(
                request.method,  # type: ignore[arg-type]  # HttpMethod is a Literal of verbs
                request.url,
                params=list(request.params),
                headers=dict(request.headers),
                content=request.body,
                proxies={} if direct else None,
            )
        except RequestsError as error:
            timed_out = getattr(error, "code", None) == _TIMED_OUT
            kind = TransportTimeoutError if timed_out else TransportError
            raise kind(f"{type(error).__name__}: {error}") from error
        if len(response.content) > self._max_bytes:
            raise ResponseTooLargeError(f"response is larger than {self._max_bytes} bytes")
        return Response(
            url=str(response.url),
            status=response.status_code,
            content=response.content,
            headers=lower_headers({k: v or "" for k, v in response.headers.items()}),
        )

    async def aclose(self) -> None:
        """Close the session."""
        await self._session.close()
