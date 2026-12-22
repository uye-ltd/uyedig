import asyncio
from collections.abc import AsyncIterator

import httpx
import pytest
import pytest_asyncio
from pydantic import BaseModel

from uyedig.core import (
    BlockedError,
    ErrorKind,
    NotFoundError,
    RateLimitedError,
    SourceError,
    SourceState,
    pause_adapter_timeout,
)
from uyedig.core.deadline import adapter_deadline
from uyedig.sources import LookupConfig, _adapter
from uyedig.sources._adapter import HttpAdapter
from uyedig.sources._http import HttpResources
from uyedig.sources.adapters.bandcamp import BandcampAdapter
from uyedig.sources.adapters.boomkat import BoomkatAdapter
from uyedig.sources.adapters.genius import GeniusAdapter
from uyedig.sources.adapters.kexp import KexpAdapter
from uyedig.sources.adapters.phonica import PhonicaAdapter

pytestmark = pytest.mark.asyncio


class Body(BaseModel):
    number: int


@pytest_asyncio.fixture
async def adapter() -> AsyncIterator[HttpAdapter]:
    resources = HttpResources(transport=httpx.MockTransport(lambda _: httpx.Response(404)))
    adapter = KexpAdapter(LookupConfig(), resources)
    yield adapter
    await adapter.aclose()


@pytest.fixture
def reserve(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_adapter, "SECONDARY_RESERVE", 0.2)


async def failing(error: BaseException) -> str:
    raise error


async def slow(seconds: float = 30) -> str:
    await asyncio.sleep(seconds)
    return "read"


async def parsing() -> Body:
    return Body.model_validate_json(b"<html>")


async def test_an_answered_request_returns_its_value(adapter: HttpAdapter) -> None:
    failed: list[Exception] = []

    assert await adapter.secondary(slow(0), "", failed) == "read"
    assert failed == []


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (SourceError("HTTP 500", url="https://a.example/"), ErrorKind.FAILED),
        (BlockedError("captcha"), ErrorKind.BLOCKED),
        (RateLimitedError("HTTP 429"), ErrorKind.RATE_LIMITED),
        (ValueError("no table"), ErrorKind.FAILED),
    ],
)
async def test_a_failed_request_gives_the_default_and_an_error(
    adapter: HttpAdapter,
    error: Exception,
    kind: ErrorKind,
) -> None:
    failed: list[Exception] = []

    assert await adapter.secondary(failing(error), "default", failed) == "default"

    assert failed == [error]
    [reported] = adapter.errors(failed)
    assert (reported.source, reported.kind) == ("kexp", kind)
    assert str(error) in reported.reason
    assert reported.url == getattr(error, "url", None)


async def test_an_unreadable_body_is_a_failure(adapter: HttpAdapter) -> None:
    failed: list[Exception] = []

    assert await adapter.secondary(parsing(), None, failed) is None

    [error] = adapter.errors(failed)
    assert error.kind is ErrorKind.FAILED
    assert error.reason.startswith("ValidationError")


async def test_a_missing_page_is_no_failure(adapter: HttpAdapter) -> None:
    failed: list[Exception] = []

    assert await adapter.secondary(failing(NotFoundError("HTTP 404")), "", failed) == ""
    assert failed == []


async def test_a_programming_error_propagates(adapter: HttpAdapter) -> None:
    with pytest.raises(KeyError):
        await adapter.secondary(failing(KeyError("x")), "", [])


@pytest.mark.usefixtures("reserve")
async def test_a_slow_request_ends_before_the_adapter_and_later_ones_do_not_start(
    adapter: HttpAdapter,
) -> None:
    failed: list[Exception] = []

    async with adapter_deadline(0.25):
        assert await adapter.secondary(slow(), "", failed) == ""
        assert await adapter.secondary(slow(0), "", failed) == ""

    assert [error.kind for error in adapter.errors(failed)] == [ErrorKind.TIMEOUT]


async def test_a_request_without_time_left_ends_at_its_first_wait(adapter: HttpAdapter) -> None:
    failed: list[Exception] = []

    async with adapter_deadline(1):
        assert await adapter.secondary(slow(), "", failed) == ""

    assert [error.kind for error in adapter.errors(failed)] == [ErrorKind.TIMEOUT]


@pytest.mark.usefixtures("reserve")
async def test_requests_at_once_report_one_timeout(adapter: HttpAdapter) -> None:
    failed: list[Exception] = []

    async with adapter_deadline(0.25):
        first, second, third = await asyncio.gather(
            adapter.secondary(slow(), "", failed),
            adapter.secondary(slow(), "", failed),
            adapter.secondary(slow(0), "", failed),
        )

    assert (first, second, third) == ("", "", "read")
    assert len(failed) == 1


@pytest.mark.usefixtures("reserve")
async def test_a_paused_deadline_does_not_end_the_request(adapter: HttpAdapter) -> None:
    async def solved_by_hand() -> str:
        async with pause_adapter_timeout():
            await asyncio.sleep(0.5)
        return "solved"

    failed: list[Exception] = []

    async with adapter_deadline(0.4):
        assert await adapter.secondary(solved_by_hand(), "", failed) == "solved"
        # The wait moved the deadline, so the next request still has time.
        assert await adapter.secondary(slow(0.01), "", failed) == "read"

    assert failed == []


async def test_cancellation_propagates(adapter: HttpAdapter) -> None:
    failed: list[Exception] = []
    task = asyncio.create_task(adapter.secondary(slow(), "", failed))
    await asyncio.sleep(0)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert failed == []


async def test_aclose_closes_every_client_even_when_one_fails() -> None:
    adapter = KexpAdapter(LookupConfig(), HttpResources())
    closed: list[str] = []

    class Stub:
        def __init__(self, name: str, *, fail: bool) -> None:
            self.name = name
            self.fail = fail

        async def aclose(self) -> None:
            closed.append(self.name)
            if self.fail:
                raise RuntimeError(self.name)

    adapter._client = Stub("main", fail=True)  # type: ignore[assignment]  # stands in for a client
    adapter._extra_clients["other"] = Stub("other", fail=False)  # type: ignore[assignment]  # as above

    with pytest.raises(RuntimeError, match="main"):
        await adapter.aclose()

    assert sorted(closed) == ["main", "other"]
    assert adapter._extra_clients == {}


@pytest.mark.parametrize(
    ("adapter_type", "detail"),
    [
        (PhonicaAdapter, "needs the 'browser' extra"),
        (BoomkatAdapter, "needs the 'browser' or 'nodriver' extra"),
    ],
)
async def test_an_adapter_with_no_installed_transport_misses_an_extra(
    adapter_type: type[HttpAdapter],
    detail: str,
) -> None:
    status = adapter_type(LookupConfig(), HttpResources(installed=lambda _: False)).status()

    assert (status.state, status.detail) == (SourceState.MISSING_EXTRA, detail)


async def test_one_installed_transport_is_enough() -> None:
    resources = HttpResources(installed=lambda package: package == "nodriver")

    assert BoomkatAdapter(LookupConfig(), resources).status().ready


@pytest.mark.parametrize("adapter_type", [KexpAdapter, BandcampAdapter, GeniusAdapter])
async def test_an_adapter_with_an_api_client_needs_no_extra(
    adapter_type: type[HttpAdapter],
) -> None:
    config = LookupConfig.model_validate(
        {
            "sources": {
                "genius": {"token": "t", "html_transports": ["browser"]},
                "bandcamp": {"html_transports": ["browser"]},
            }
        }
    )

    assert adapter_type(config, HttpResources(installed=lambda _: False)).status().ready


@pytest.mark.parametrize(
    "changes",
    [
        {"sources": {"phonica": {"html_transports": ["browser", "httpx"]}}},
        {"http": {"browser_backend": "trawl", "trawl_url": "http://solver.example"}},
    ],
)
async def test_plain_and_remote_transports_need_no_extra(changes: dict[str, object]) -> None:
    config = LookupConfig.model_validate(changes)

    assert PhonicaAdapter(config, HttpResources(installed=lambda _: False)).status().ready
