import json

import httpx
import pytest

from uyedig.sources import HttpSettings
from uyedig.sources._http import Request, TransportError
from uyedig.sources._http.flaresolverr import FlareSolverrFetcher
from uyedig.sources._http.trawl import TrawlFetcher


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["trawl", "flaresolverr"])
@pytest.mark.parametrize(("remote", "budget_ms"), [(None, 13000), (120, 118000)])
async def test_a_remote_request_has_its_own_time_limit(
    service: str, remote: float | None, budget_ms: int
) -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise httpx.ConnectError("refused")

    settings = HttpSettings(timeout=15, remote_timeout=remote)
    transport = httpx.MockTransport(handle)
    fetcher = (
        TrawlFetcher(settings, transport, source="boomkat", policy=None)
        if service == "trawl"
        else FlareSolverrFetcher(settings, transport)
    )
    with pytest.raises(TransportError):
        await fetcher.fetch(Request("GET", "https://example.org/"))
    await fetcher.aclose()

    [request] = requests
    assert json.loads(request.content)["maxTimeout"] == budget_ms
    assert request.extensions["timeout"]["read"] == (remote or 15)
