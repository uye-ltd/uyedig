import asyncio

import httpx
from pydantic import AnyHttpUrl, BaseModel, ValidationError

from uyedig.sources._http.messages import Request, Response, TransportError
from uyedig.sources._http.remote import read_envelope, remote_budget
from uyedig.sources.config import HttpSettings

_REFUSALS = {
    "Cloudflare has blocked this request.": "Cloudflare block page",
    "Captcha detected but no automatic solver is configured.": "CAPTCHA",
}


class _Page(BaseModel):
    url: AnyHttpUrl
    response: str


class _Result(BaseModel):
    status: str
    message: str = ""
    solution: _Page | None = None


class FlareSolverrFetcher:
    """Fetch HTML through a separately operated FlareSolverr service."""

    name = "flaresolverr"

    def __init__(self, settings: HttpSettings, transport: httpx.AsyncBaseTransport | None) -> None:
        self._url = str(settings.flaresolverr_url)
        self._timeout = settings.remote_timeout or settings.timeout
        self._max_bytes = settings.max_response_bytes
        # The wall-clock deadline in fetch also covers waiting for the browser to start.
        self._client = httpx.AsyncClient(
            timeout=self._timeout, trust_env=False, transport=transport
        )

    async def fetch(self, request: Request) -> Response:
        """Return the rendered HTML within the request and adapter time limits."""
        timeout, max_timeout_ms = remote_budget(self._timeout, "FlareSolverr")
        payload: dict[str, str | int] = {
            "cmd": "request.get",
            "url": request.full_url,
            "maxTimeout": max_timeout_ms,
        }
        try:
            async with asyncio.timeout(timeout):
                return await self._fetch_page(request, payload)
        except (httpx.RequestError, httpx.InvalidURL, TimeoutError) as error:
            raise TransportError(f"FlareSolverr request failed ({type(error).__name__})") from None
        except ValidationError, UnicodeError:
            raise TransportError("invalid FlareSolverr response") from None

    async def _fetch_page(self, request: Request, payload: dict[str, str | int]) -> Response:
        async with self._client.stream("POST", self._url, json=payload) as reply:
            envelope = await read_envelope(reply, self._max_bytes, "FlareSolverr")
            result = _Result.model_validate_json(envelope)
            if result.status == "error":
                reason = result.message.removeprefix("Error: ").removeprefix(
                    "Error solving the challenge. "
                )
                for prefix, challenge in _REFUSALS.items():
                    if reason.startswith(prefix):
                        return Response(request.full_url, None, b"", challenge=challenge)
                raise TransportError("FlareSolverr could not retrieve the page")
            page = result.solution
            if not reply.is_success or result.status != "ok" or page is None:
                raise TransportError("invalid FlareSolverr response")
            if page.url.username is not None or page.url.password is not None:
                raise TransportError("invalid FlareSolverr page URL")
            content = page.response.encode()
            if len(content) > self._max_bytes:
                raise TransportError("FlareSolverr page is too large")
            return Response(str(page.url), None, content)

    async def aclose(self) -> None:
        """Close the connection to the service."""
        await self._client.aclose()
