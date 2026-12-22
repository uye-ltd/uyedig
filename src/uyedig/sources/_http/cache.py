import asyncio
import hashlib
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Collection
from pathlib import Path

from uyedig.core import ConfigurationError
from uyedig.sources._http.messages import Request, Response
from uyedig.sources.config import CacheSettings

logger = logging.getLogger(__name__)

_SELECT = "select url, status, headers, content from responses where key = ? and expires >= ?"
_UNKNOWN_STATUS = 0
_STALE_WINDOW = 86400

# Seconds between removals of expired rows while a cache is open.
_PURGE_INTERVAL = 3600
_SELECT_USABLE = _SELECT + " and (status = 0 or status between 200 and 299) and length(content) > 0"
_SCHEMA = """
create table if not exists responses (
    key text primary key,
    url text not null,
    status integer not null,
    headers text not null,
    content blob not null,
    expires real not null
)
"""
_EXPIRES_INDEX = "create index if not exists responses_expires on responses (expires)"
# Expired rows go, except successful bodies still inside the stale window. The leading
# `expires < :now` lets SQLite search the index instead of scanning every body.
_DELETE_EXPIRED = """
delete from responses
where expires < :now and (
    expires < :now - :stale_window
    or ((status = 0 or status between 200 and 299) and length(content) > 0) is not true
)
"""
_RATE_LIMIT_SCHEMA = """
create table if not exists rate_limits (
    host text primary key,
    deadline real not null
)
"""
_EXTEND_RATE_LIMIT = """
insert into rate_limits (host, deadline) values (?, ?)
on conflict(host) do update set deadline = excluded.deadline
where excluded.deadline > rate_limits.deadline
"""


def cache_key(source: str, request: Request, secret_params: Collection[str]) -> str:
    """Return the cache key of a request, leaving out the values of secret parameters."""
    params = sorted((name, value) for name, value in request.params if name not in secret_params)
    body = hashlib.sha256(request.body).hexdigest() if request.body is not None else None
    material = json.dumps([source, request.method, request.url, params, body])
    return hashlib.sha256(material.encode()).hexdigest()


class ResponseCache:
    """SQLite store of responses with a lifetime per entry."""

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._connection = sqlite3.connect(path, check_same_thread=False)
            with self._connection:
                self._connection.execute(_SCHEMA)
                self._connection.execute(_RATE_LIMIT_SCHEMA)
                self._connection.execute(_EXPIRES_INDEX)
                self._purge()
        except (OSError, sqlite3.Error) as error:
            message = f"cannot open the response cache at {path}: {error}"
            raise ConfigurationError(message) from error

    def _purge(self) -> None:
        """Delete the expired rows within the caller's transaction."""
        now = self._clock()
        self._connection.execute(_DELETE_EXPIRED, {"now": now, "stale_window": _STALE_WINDOW})
        self._purge_at = now + _PURGE_INTERVAL

    def _get(self, key: str, allow_stale: bool) -> Response | None:
        cutoff = self._clock()
        query = _SELECT
        if allow_stale:
            cutoff -= _STALE_WINDOW
            query = _SELECT_USABLE
        with self._lock:
            row = self._connection.execute(query, (key, cutoff)).fetchone()
        if row is None:
            return None
        url, status, headers, content = row
        return Response(
            url=url,
            status=None if status == _UNKNOWN_STATUS else status,
            content=content,
            headers=json.loads(headers),
        )

    def _put(self, key: str, response: Response, ttl: float) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "insert or replace into responses values (?, ?, ?, ?, ?, ?)",
                (
                    key,
                    response.url,
                    _UNKNOWN_STATUS if response.status is None else response.status,
                    json.dumps(dict(response.headers)),
                    response.content,
                    self._clock() + ttl,
                ),
            )
            if self._clock() >= self._purge_at:
                self._purge()

    async def get(self, key: str, *, allow_stale: bool = False) -> Response | None:
        """Return a fresh response, or allow a successful body up to one day past expiry."""
        try:
            return await asyncio.to_thread(self._get, key, allow_stale)
        except sqlite3.Error:
            logger.warning("response cache read failed", exc_info=True)
            return None

    async def put(self, key: str, response: Response, ttl: float) -> None:
        """Store a response for `ttl` seconds; a broken cache is skipped."""
        if ttl <= 0:
            return
        try:
            await asyncio.to_thread(self._put, key, response, ttl)
        except sqlite3.Error:
            logger.warning("response cache write failed", exc_info=True)

    def _rate_limit_deadline(self, host: str) -> float | None:
        with self._lock:
            row = self._connection.execute(
                "select deadline from rate_limits where host = ?", (host,)
            ).fetchone()
        return None if row is None else float(row[0])

    def _write_rate_limit(self, query: str, host: str, deadline: float) -> None:
        with self._lock, self._connection:
            self._connection.execute(query, (host, deadline))

    async def rate_limit_deadline(self, host: str) -> float | None:
        """Return the host's stored deadline, including an expired one."""
        try:
            return await asyncio.to_thread(self._rate_limit_deadline, host)
        except sqlite3.Error:
            logger.warning("rate-limit cache read failed", exc_info=True)
            return None

    async def extend_rate_limit(self, host: str, deadline: float) -> None:
        """Store the deadline if it is later than the current one."""
        await self._update_rate_limit(_EXTEND_RATE_LIMIT, host, deadline)

    async def clear_rate_limit(self, host: str, sent_at: float) -> None:
        """Clear a rate limit that had already expired when the request was sent."""
        await self._update_rate_limit(
            "delete from rate_limits where host = ? and deadline <= ?", host, sent_at
        )

    async def _update_rate_limit(self, query: str, host: str, deadline: float) -> None:
        try:
            await asyncio.to_thread(self._write_rate_limit, query, host, deadline)
        except sqlite3.Error:
            logger.warning("rate-limit cache write failed", exc_info=True)

    def close(self) -> None:
        """Close the database once no thread uses it.

        A cancelled lookup leaves its query running, and closing SQLite under it crashes the
        interpreter.
        """
        with self._lock:
            self._connection.close()


def open_cache(
    settings: CacheSettings,
    *,
    clock: Callable[[], float] = time.time,
) -> ResponseCache | None:
    """Open the cache the settings describe, or return None when caching is off."""
    if not settings.enabled or settings.path is None:
        return None
    return ResponseCache(settings.path, clock=clock)
