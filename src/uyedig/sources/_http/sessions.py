import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from uyedig.core import ConfigurationError, pause_adapter_timeout
from uyedig.sources._http.closing import close_all
from uyedig.sources._http.messages import BrowserMode, Fetcher
from uyedig.sources.config import LOCAL_BROWSER_STEPS, Escalation, HttpSettings

type FetcherFactory = Callable[[HttpSettings, str | None], Fetcher]

# Transports that launch a browser shared by the adapters of a client's lookups.
BROWSER_STEPS = LOCAL_BROWSER_STEPS

# Settings that select the browser mode; a session of one key relaunches to change mode.
_MODE_FIELDS = frozenset(BrowserMode.HEADLESS.settings())


@dataclass(frozen=True, slots=True)
class BrowserLease:
    """A shared browser lent for one request, and the mode it runs in."""

    fetcher: Fetcher
    mode: BrowserMode


def _set_event() -> asyncio.Event:
    event = asyncio.Event()
    event.set()
    return event


@dataclass(slots=True)
class _Session:
    """One browser and the requests currently using it.

    Its state changes without awaiting a lock, so that a request cancelled at any await leaves
    the session usable.
    """

    fetcher: Fetcher | None = None
    mode: BrowserMode = BrowserMode.HEADLESS
    users: int = 0
    broken: bool = False

    # Set while no request replaces the browser, and while no request uses it.
    settled: asyncio.Event = field(default_factory=_set_event)
    idle: asyncio.Event = field(default_factory=_set_event)

    async def acquire(
        self,
        factory: FetcherFactory,
        settings: HttpSettings,
        proxy: str | None,
        mode: BrowserMode,
    ) -> Fetcher:
        while not self.settled.is_set():
            await self.settled.wait()
        fetcher = self.fetcher
        if fetcher is None or self.broken or self.mode.rank < mode.rank:
            self.settled.clear()
            try:
                await self.idle.wait()
                await self.close()
                fetcher = factory(settings.model_copy(update=mode.settings()), proxy)
                self.fetcher, self.mode, self.broken = fetcher, mode, False
            finally:
                self.settled.set()
        self.users += 1
        self.idle.clear()
        return fetcher

    async def release(self) -> None:
        self.users -= 1
        if self.users:
            return
        self.idle.set()

        # A request that waits to replace the browser closes a broken one itself.
        if self.broken and self.settled.is_set():
            self.settled.clear()
            try:
                await self.close()
                self.broken = False
            finally:
                self.settled.set()

    async def close(self) -> None:
        """Close the browser; a cancelled close leaves it for the next one."""
        if self.fetcher is not None:
            await self.fetcher.aclose()
            self.fetcher = None


class BrowserSessions:
    """Browsers shared by the HTTP clients of one `Uyedig` client, across its lookups.

    A session opens in the mode first requested: headless, hidden, or headed. A request for
    a later mode in that order relaunches the session once its pages finish; a session also
    serves requests for the earlier modes.
    """

    def __init__(self) -> None:
        self._sessions: dict[tuple[Escalation, str | None, str], _Session] = {}

    @asynccontextmanager
    async def use(
        self,
        step: Escalation,
        factory: FetcherFactory,
        settings: HttpSettings,
        proxy: str | None,
        mode: BrowserMode,
    ) -> AsyncIterator[BrowserLease]:
        """Lend the browser of a transport, launch options, and proxy for one request."""
        key = (step, proxy, settings.model_dump_json(exclude=set(_MODE_FIELDS)))
        session = self._sessions.setdefault(key, _Session())
        async with pause_adapter_timeout():
            fetcher = await session.acquire(factory, settings, proxy, mode)
        try:
            yield BrowserLease(fetcher, session.mode)
        except ConfigurationError:
            session.broken = True
            raise
        finally:
            await session.release()

    async def aclose(self) -> None:
        """Close every browser, even when closing one fails."""
        sessions, self._sessions = list(self._sessions.values()), {}
        await close_all(*(session.close() for session in sessions))
