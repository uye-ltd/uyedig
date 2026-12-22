import asyncio
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from uyedig import (
    AdapterCheckpoint,
    ArtworkKind,
    CacheSettings,
    Capability,
    EntityKind,
    ErrorKind,
    InvalidQueryError,
    LinkTarget,
    LookupConfig,
    RecordIdentity,
    Request,
    Uyedig,
    lookup,
    parse_query,
)
from uyedig.core import AdapterError, Dossier, LookupOptions, Query
from uyedig.core import run as core_run
from uyedig.sources import client as client_module
from uyedig.sources import registry
from uyedig.sources._adapter import HttpAdapter
from uyedig.sources._http import BrowserSessions, HttpResources, ResponseCache

Replay = Callable[..., httpx.MockTransport]

pytestmark = pytest.mark.asyncio

PARANOID_ANDROID = parse_query("Radiohead - Paranoid Android", EntityKind.TRACK)


async def test_lookups_share_resources_and_build_adapters_each_time(
    monkeypatch: pytest.MonkeyPatch,
    replay: Replay,
    config: LookupConfig,
) -> None:
    built: list[tuple[int, HttpResources]] = []
    build = registry.build_adapters

    def recording(config: LookupConfig, resources: HttpResources) -> list[HttpAdapter]:
        adapters = build(config, resources)
        built.append((id(adapters[0]), resources))
        return adapters

    monkeypatch.setattr(client_module, "build_adapters", recording)

    async with Uyedig(config, transport=replay("paranoid_android")) as client:
        await asyncio.gather(
            client.lookup(PARANOID_ANDROID, include=["musicbrainz"]),
            client.lookup(PARANOID_ANDROID, include=["musicbrainz"]),
        )

    [(first, shared), (second, again)] = built
    assert shared is again
    assert first != second


async def test_cache_lives_as_long_as_the_client(
    replay: Replay,
    config: LookupConfig,
    tmp_path: Path,
) -> None:
    config = config.model_copy(update={"cache": CacheSettings(path=tmp_path / "cache.sqlite")})
    first: list[str] = []
    second: list[str] = []
    seen = first

    recorded = replay("paranoid_android")

    async def handle(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return await recorded.handle_async_request(request)

    async with Uyedig(config, transport=httpx.MockTransport(handle)) as client:
        await client.lookup(PARANOID_ANDROID, include=["musicbrainz"])
        seen = second
        await client.lookup(PARANOID_ANDROID, include=["musicbrainz"])

    assert first
    assert second == []


async def test_lookup_needs_an_open_client(config: LookupConfig) -> None:
    client = Uyedig(config)

    with pytest.raises(RuntimeError, match="not open"):
        await client.lookup(PARANOID_ANDROID)


async def test_lookup_resumes_a_failed_adapter_from_serialized_checkpoints(
    replay: Replay, config: LookupConfig
) -> None:
    source_names = ("musicbrainz", "itunes")
    recorded = replay("paranoid_android")
    requests: set[str] = set()
    fail = True
    checkpoints: list[AdapterCheckpoint] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        requests.add(request.url.host)
        if fail and request.url.host == "itunes.apple.com":
            return httpx.Response(400)
        return await recorded.handle_async_request(request)

    async with Uyedig(config, transport=httpx.MockTransport(handle)) as client:
        result = await client.lookup(
            PARANOID_ANDROID, include=source_names, on_checkpoint=checkpoints.append
        )
        assert [(error.source, error.kind) for error in result.errors] == [
            ("itunes", ErrorKind.FAILED),
        ]
        assert {entry.source: entry.outcome for entry in checkpoints} == {
            "itunes": "failed",
            "musicbrainz": "ok",
        }
        saved = [
            AdapterCheckpoint.model_validate_json(entry.model_dump_json()) for entry in checkpoints
        ]
        fail = False
        requests.clear()
        resumed = await client.lookup(PARANOID_ANDROID, include=source_names, resume=saved)
        assert requests == {"itunes.apple.com"}
        fresh = await client.lookup(PARANOID_ANDROID, include=source_names)
        assert resumed.model_copy(
            update={"generated_at": fresh.generated_at}
        ).model_dump_json() == (fresh.model_dump_json())

        requests.clear()
        for invalid in (
            [saved[0].model_copy(update={"uyedig_version": "0.0.0"})],
            [saved[0].model_copy(update={"schema_version": 2})],
            [saved[0].model_copy(update={"outcome": "invalid"})],
            [saved[0].model_copy(update={"source": "another-source"})],
            [saved[0], saved[0]],
        ):
            with pytest.raises(InvalidQueryError, match="checkpoint"):
                await client.lookup(PARANOID_ANDROID, include=source_names, resume=invalid)
        with pytest.raises(InvalidQueryError, match="checkpoint"):
            await client.lookup(PARANOID_ANDROID, include=["itunes"], resume=saved)
        with pytest.raises(InvalidQueryError, match="checkpoint"):
            await client.lookup(
                Request(query=PARANOID_ANDROID, facets=frozenset({Capability.LINKS})),
                include=source_names,
                resume=saved,
            )
        assert not requests


async def test_closing_twice_is_harmless(config: LookupConfig) -> None:
    async with Uyedig(config) as client:
        pass

    await client.aclose()


async def test_request_trims_the_dossier_to_its_facets(
    replay: Replay,
    config: LookupConfig,
) -> None:
    request = Request(query=PARANOID_ANDROID, facets=frozenset({Capability.TAGS}))

    dossier = await lookup(request, config, transport=replay("paranoid_android"))

    assert dossier.found
    assert dossier.tags
    assert (dossier.links, dossier.relations, dossier.texts) == ([], [], [])
    assert isinstance(dossier.identity, RecordIdentity)
    assert dossier.identity.title is not None
    contributors = {source.source for source in dossier.identity.title.sources}
    assert "odesli" not in contributors
    assert {"musicbrainz", "lastfm"} <= contributors


async def test_previews_keep_the_bandcamp_stream(replay: Replay, config: LookupConfig) -> None:
    query = parse_query("Everything but the Girl - Missing (Todd Terry Remix)", EntityKind.TRACK)
    request = Request(query=query, facets=frozenset({Capability.PREVIEWS}))

    dossier = await lookup(request, config, transport=replay("missing_remix"))

    bandcamp = [link for link in dossier.links if link.service == "bandcamp"]
    assert [link.target for link in bandcamp] == [LinkTarget.TRACK]
    assert bandcamp[0].preview_url is not None
    assert bandcamp[0].preview_url.startswith("https://t4.bcbits.com/stream/")
    assert all(link.preview_url for link in dossier.links)


async def test_artwork_min_size_picks_renditions_and_drops_smaller_images(
    replay: Replay,
    config: LookupConfig,
) -> None:
    query = parse_query(
        "Huerco S. - For Those of You Who Have Never (And Also Those Who Have)",
        EntityKind.ALBUM,
    )
    request = Request(query=query, facets=frozenset({Capability.ARTWORK}), artwork_min_size=620)

    dossier = await lookup(request, config, transport=replay("huerco_s"))

    fronts = {
        image.sources[0].source: image.url
        for image in dossier.artwork
        if image.kind is ArtworkKind.FRONT
    }
    assert set(fronts) == {"deezer", "spotify", "musicbrainz", "itunes", "bandcamp"}
    assert fronts["musicbrainz"].endswith("/front-1200")
    assert fronts["itunes"].endswith("/620x620bb.jpg")
    assert fronts["bandcamp"].endswith("_5.jpg")
    assert all(image.width is None or image.width >= 620 for image in dossier.artwork)
    assert (dossier.tags, dossier.links) == ([], [])


async def test_a_source_may_have_its_own_timeout(
    monkeypatch: pytest.MonkeyPatch,
    replay: Replay,
) -> None:
    config = LookupConfig.model_validate(
        {"adapter_timeout": 9, "sources": {"musicbrainz": {"timeout": 50}}}
    )
    limits: list[float] = []

    async def run(query: Query, adapters: object, options: LookupOptions) -> Dossier:
        sources = ("musicbrainz", "kexp", "tracklists")
        limits.extend(options.timeout_for(source) for source in sources)
        return await core_run(query, (), options)

    async def run_source(source: str, call: object, seconds: float) -> AdapterError:
        limits.append(seconds)
        return AdapterError(source=source, kind=ErrorKind.FAILED, reason="stopped")

    monkeypatch.setattr(client_module, "run", run)
    monkeypatch.setattr(client_module, "run_source", run_source)

    async with Uyedig(config, transport=replay("paranoid_android")) as client:
        await client.lookup(PARANOID_ANDROID, include=())
        await client.work_performances("2be60b42-e477-3d91-b31f-a61a00780158")

    assert limits == [50, 9, 360, 50]


@pytest.fixture
def broken_close(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Make every adapter fail to close; return the names of those asked to."""
    closed: list[str] = []
    aclose = HttpAdapter.aclose

    async def failing(adapter: HttpAdapter) -> None:
        closed.append(adapter.name)
        await aclose(adapter)
        raise OSError("close failed")

    monkeypatch.setattr(HttpAdapter, "aclose", failing)
    return closed


async def test_a_failing_close_keeps_the_dossier(
    replay: Replay,
    config: LookupConfig,
    broken_close: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    dossier = await lookup(
        PARANOID_ANDROID,
        config,
        include=["musicbrainz", "itunes"],
        transport=replay("paranoid_android"),
    )

    assert dossier.found
    assert len(broken_close) > 1
    assert caplog.text.count("close failed") >= len(broken_close)


async def test_a_failing_close_does_not_replace_the_lookup_error(
    monkeypatch: pytest.MonkeyPatch,
    config: LookupConfig,
    broken_close: list[str],
) -> None:
    async def failing_run(*args: object, **kwargs: object) -> Dossier:
        raise asyncio.CancelledError

    monkeypatch.setattr(client_module, "run", failing_run)

    async with Uyedig(config) as client:
        with pytest.raises(asyncio.CancelledError):
            await client.lookup(PARANOID_ANDROID)

    assert broken_close


async def test_a_failing_close_keeps_the_catalog_expansion(
    config: LookupConfig,
    broken_close: list[str],
) -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(404))

    async with Uyedig(config, transport=transport) as client:
        result = await client.work_performances("2be60b42-e477-3d91-b31f-a61a00780158")

    assert [error.source for error in result.errors] == ["musicbrainz"]
    assert broken_close == ["musicbrainz"]


async def test_the_cache_closes_when_a_browser_does_not(
    monkeypatch: pytest.MonkeyPatch,
    config: LookupConfig,
) -> None:
    closed: list[bool] = []

    async def failing(sessions: BrowserSessions) -> None:
        raise OSError("browser is gone")

    close = ResponseCache.close

    def closing(cache: ResponseCache) -> None:
        closed.append(True)
        close(cache)

    monkeypatch.setattr(BrowserSessions, "aclose", failing)
    monkeypatch.setattr(ResponseCache, "close", closing)
    cached = config.model_copy(update={"cache": CacheSettings(path=Path("cache.sqlite"))})

    with pytest.raises(OSError, match="browser is gone"):
        async with Uyedig(cached):
            pass

    assert closed == [True]
