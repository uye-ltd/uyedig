import asyncio
import logging
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

import pytest

from uyedig.core import ConfigurationError
from uyedig.sources import CacheSettings
from uyedig.sources._http import Request, Response, ResponseCache, cache_key, open_cache
from uyedig.sources._http.cache import _DELETE_EXPIRED, _PURGE_INTERVAL, _STALE_WINDOW

REQUEST = Request("GET", "https://ws.audioscrobbler.com/2.0/", (("method", "track.getInfo"),))


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_key_ignores_secret_parameters_and_their_order() -> None:
    with_key = Request("GET", REQUEST.url, (("api_key", "a"), ("method", "track.getInfo")))
    other_key = Request("GET", REQUEST.url, (("method", "track.getInfo"), ("api_key", "b")))

    assert cache_key("lastfm", with_key, {"api_key"}) == cache_key("lastfm", other_key, {"api_key"})
    assert cache_key("lastfm", with_key, set()) != cache_key("lastfm", other_key, set())


def test_key_depends_on_source_method_and_body() -> None:
    post = Request("POST", REQUEST.url, REQUEST.params, body=b"{}")
    other_body = Request("POST", REQUEST.url, REQUEST.params, body=b"[]")

    keys = {
        cache_key("lastfm", REQUEST, ()),
        cache_key("odesli", REQUEST, ()),
        cache_key("lastfm", post, ()),
        cache_key("lastfm", other_body, ()),
    }

    assert len(keys) == 4


@pytest.mark.asyncio
async def test_entries_expire_after_their_ttl(tmp_path: Path) -> None:
    clock = Clock()
    cache = ResponseCache(tmp_path / "nested" / "cache.sqlite", clock=clock)
    response = Response(
        url="https://x/1",
        status=200,
        content=b"\x00body",
        headers={"content-type": "text/html"},
    )

    await cache.put("k", response, ttl=60)
    await cache.put("skipped", response, ttl=0)
    fresh = await cache.get("k")
    skipped = await cache.get("skipped")
    clock.now += 61
    stale = await cache.get("k")
    cache.close()

    assert fresh == response
    assert skipped is None
    assert stale is None


@pytest.mark.asyncio
async def test_broken_cache_counts_as_empty(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cache = ResponseCache(tmp_path / "cache.sqlite")
    cache.close()

    with caplog.at_level(logging.WARNING, logger="uyedig"):
        await cache.put("k", Response(url="u", status=200, content=b""), ttl=60)
        assert await cache.get("k") is None
        await cache.extend_rate_limit("example.org", 1600)
        await cache.clear_rate_limit("example.org", 1600)
        assert await cache.rate_limit_deadline("example.org") is None

    assert "cache write failed" in caplog.text
    assert "cache read failed" in caplog.text
    assert "rate-limit cache write failed" in caplog.text
    assert "rate-limit cache read failed" in caplog.text


@pytest.mark.asyncio
async def test_rate_limits_use_the_latest_deadline_across_connections(tmp_path: Path) -> None:
    path = tmp_path / "cache.sqlite"
    first = ResponseCache(path)
    second = ResponseCache(path)
    host = "example.org"
    try:
        await asyncio.gather(
            first.extend_rate_limit(host, 1600),
            second.extend_rate_limit(host, 1700),
        )
        await first.extend_rate_limit(host, 1650)
        await first.clear_rate_limit(host, 1601)
        assert await first.rate_limit_deadline(host) == 1700
        assert await second.rate_limit_deadline(host) == 1700
    finally:
        first.close()
        second.close()


def test_unusable_path_is_a_configuration_error(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("not a directory")

    with pytest.raises(ConfigurationError, match="cannot open the response cache"):
        ResponseCache(blocker / "cache.sqlite")


def test_open_cache_follows_settings(tmp_path: Path) -> None:
    path = tmp_path / "cache.sqlite"

    opened = open_cache(CacheSettings(path=path))

    assert isinstance(opened, ResponseCache)
    opened.close()
    assert open_cache(CacheSettings()) is None
    assert open_cache(CacheSettings(path=path, enabled=False)) is None


# Status, content, seconds from now to expiry, and whether opening the cache keeps the row.
_CLEANUP_ROWS = {
    "fresh success": (200, b"body", 1, True),
    "fresh error": (404, b"body", 1, True),
    "error expiring now": (404, b"body", 0, True),
    "success just expired": (200, b"body", -1, True),
    "last success status": (299, b"body", -1, True),
    "unknown status": (0, b"body", -1, True),
    "success at the stale boundary": (200, b"body", -86400, True),
    "success past the stale window": (200, b"body", -86401, False),
    "unknown status past the stale window": (0, b"body", -86401, False),
    "expired empty success": (200, b"", -1, False),
    "expired empty unknown status": (0, b"", -1, False),
    "expired below success": (199, b"body", -1, False),
    "expired redirect": (300, b"body", -1, False),
    "expired not modified": (304, b"body", -1, False),
    "expired error": (404, b"body", -1, False),
    "expired server error": (500, b"body", -1, False),
}


def test_opening_an_old_cache_removes_only_unusable_rows(tmp_path: Path) -> None:
    clock = Clock()
    path = tmp_path / "cache.sqlite"
    with closing(sqlite3.connect(path)) as old, old:
        old.execute(
            "create table responses (key text primary key, url text not null,"
            " status integer not null, headers text not null, content blob not null,"
            " expires real not null)"
        )
        old.executemany(
            "insert into responses values (?, 'https://x/', ?, '{}', ?, ?)",
            [
                (key, status, content, clock.now + offset)
                for key, (status, content, offset, _) in _CLEANUP_ROWS.items()
            ],
        )

    ResponseCache(path, clock=clock).close()

    with closing(sqlite3.connect(path)) as opened:
        kept = {key for (key,) in opened.execute("select key from responses")}
        indexed = [name for (_, name, *_) in opened.execute("pragma index_list(responses)")]
    assert kept == {key for key, (*_, survives) in _CLEANUP_ROWS.items() if survives}
    assert "responses_expires" in indexed


def test_cleanup_searches_the_expiry_index(tmp_path: Path) -> None:
    path = tmp_path / "cache.sqlite"
    ResponseCache(path).close()

    with closing(sqlite3.connect(path)) as opened:
        plan = opened.execute(
            f"explain query plan {_DELETE_EXPIRED}",
            {"now": 0, "stale_window": 0},
        ).fetchall()

    assert any("USING INDEX responses_expires" in detail for *_, detail in plan)


def test_closing_waits_for_a_running_query(tmp_path: Path) -> None:
    # Closing SQLite under a query of a cancelled lookup's thread crashes the interpreter.
    cache = ResponseCache(tmp_path / "cache.sqlite")
    closer = threading.Thread(target=cache.close)

    with cache._lock:
        closer.start()
        closer.join(timeout=0.1)
        waited = closer.is_alive()
        cache._connection.execute("select 1")
    closer.join()

    assert waited


@pytest.mark.asyncio
async def test_an_open_cache_removes_expired_rows_once_an_interval(tmp_path: Path) -> None:
    clock = Clock()
    path = tmp_path / "cache.sqlite"
    cache = ResponseCache(path, clock=clock)
    page = Response(url="https://x/1", status=200, content=b"x")
    missing = Response(url="https://x/2", status=404, content=b"")

    async def keys_after(seconds: float, key: str) -> set[str]:
        clock.now += seconds
        await cache.put(key, page, ttl=10 * _STALE_WINDOW)
        with closing(sqlite3.connect(path)) as connection:
            return {row[0] for row in connection.execute("select key from responses")}

    await cache.put("page", page, ttl=60)
    await cache.put("missing", missing, ttl=60)

    assert await keys_after(_PURGE_INTERVAL - 1, "a") == {"page", "missing", "a"}
    assert await keys_after(1, "b") == {"page", "a", "b"}
    assert await cache.get("page", allow_stale=True) is not None
    assert await keys_after(_STALE_WINDOW, "c") == {"a", "b", "c"}
    cache.close()
