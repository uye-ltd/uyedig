import asyncio
import logging
from abc import ABC, abstractmethod
from collections.abc import Coroutine, Mapping, Sequence
from typing import Any

from uyedig.core import (
    AdapterError,
    Capability,
    LookupContext,
    Lookups,
    NotFoundError,
    Partial,
    Pass,
    Query,
    Requirement,
    SourceAccess,
    SourceError,
    SourceGroup,
    SourceState,
    SourceStatus,
    adapter_error,
    adapter_reserve,
    with_kind,
)
from uyedig.sources._http import (
    ClientSpec,
    HttpClient,
    HttpResources,
    Profile,
    escalation_steps,
    missing_extras,
)
from uyedig.sources.config import ClientSettings, LookupConfig, SourceSettings
from uyedig.sources.services import service_of

logger = logging.getLogger(__name__)

# Seconds kept, after the last secondary request, for the adapter to return what it found.
SECONDARY_RESERVE = 2.0


class HttpAdapter(ABC):
    """Base for adapters that talk to one source through an `HttpClient`."""

    name: str
    group: SourceGroup
    pass_: Pass
    capabilities: frozenset[Capability]

    # Name in `services.SERVICES` of the service whose pages the adapter reads, or None.
    service: str | None

    requires: tuple[Requirement, ...] = ()
    profile: Profile = Profile.API
    additional_profiles: tuple[Profile, ...] = ()
    # User-Agent replacing the profile's one unless the source's settings name another.
    default_user_agent: str | None = None
    secret_params: frozenset[str] = frozenset()
    required_marker: bytes | None = None
    retry_after_fallback: float | None = None

    # Body texts of this source's flat refusal pages with the challenge names they report;
    # matched against the lowercased body, and only on a refusal status (403, 429, 503).
    refusal_markers: tuple[tuple[str, str], ...] = ()

    def __init__(self, config: LookupConfig, resources: HttpResources) -> None:
        self.config = config
        self.resources = resources
        self._client: HttpClient | None = None
        self._extra_clients: dict[str, HttpClient] = {}

    @property
    def settings(self) -> SourceSettings:
        """Settings of this source."""
        return self.config.sources.of(self.name)

    @property
    def client_settings(self) -> ClientSettings:
        """HTTP settings of this source's clients."""
        return self.config.client_settings(self.name)

    @property
    def _reads_html(self) -> bool:
        return Profile.BROWSER in (self.profile, *self.additional_profiles)

    def access(self) -> SourceAccess:
        """Describe the configured routes to this source in their attempt order."""
        html = self._reads_html
        settings = self.client_settings
        return SourceAccess(
            api=Profile.API in (self.profile, *self.additional_profiles),
            html_transports=(
                [
                    "patchright" if step.value == "browser" else step.value
                    for step in settings.html_transports
                ]
                if html
                else []
            ),
            browser_headless=settings.http.browser_headless if html else None,
            browser_hidden=html and settings.http.browser_hidden,
            headed_fallback=html and settings.http.headed_fallback,
        )

    def missing_credential(self) -> str | None:
        """Describe a missing credential the adapter cannot run without, if any."""
        return None

    def _missing_extras(self) -> list[str]:
        """Return the extras of which the adapter needs one to run; none when it can run."""
        if {self.profile, *self.additional_profiles} != {Profile.BROWSER}:
            return []
        transports = self.client_settings.html_transports
        if escalation_steps(transports, self.resources.installed):
            return []
        return list(missing_extras(transports, self.resources.installed).values())

    def status(self) -> SourceStatus:
        """Report whether the adapter is enabled and has what it needs."""
        if not self.settings.enabled:
            return SourceStatus(source=self.name, state=SourceState.DISABLED)
        if self._reads_html and not self.client_settings.html_transports:
            return SourceStatus(
                source=self.name,
                state=SourceState.DISABLED,
                detail="no permitted HTML transports",
            )
        extras = self._missing_extras()
        if extras:
            names = " or ".join(f"'{extra}'" for extra in extras)
            return SourceStatus(
                source=self.name,
                state=SourceState.MISSING_EXTRA,
                detail=f"needs the {names} extra",
            )
        missing = self.missing_credential()
        if missing is not None:
            return SourceStatus(
                source=self.name,
                state=SourceState.MISSING_CREDENTIAL,
                detail=missing,
            )
        return SourceStatus(source=self.name, state=SourceState.READY)

    def resolves(self, query: Query) -> bool:
        """Whether the query URL is a page of the adapter's service."""
        if self.service is None or query.url is None:
            return False
        service = service_of(query.url)
        return service is not None and service.name == self.service

    def headers(self) -> Mapping[str, str]:
        """Extra headers for every request, such as authorization."""
        return {}

    def user_agent(self) -> str | None:
        """User-Agent replacing the profile's one, if any."""
        return self.settings.user_agent or self.default_user_agent

    def client_spec(self, profile: Profile, *, authorized: bool = True) -> ClientSpec:
        """Describe a client of this adapter with the given profile.

        With `authorized` false the client does not send `headers()`, such as an API token.
        """
        headers = dict(self.headers()) if authorized else {}
        if (user_agent := self.user_agent()) is not None:
            headers["user-agent"] = user_agent
        return ClientSpec(
            self.name,
            profile,
            headers,
            self.secret_params,
            self.required_marker,
            self.refusal_markers,
            self.retry_after_fallback,
        )

    @property
    def client(self) -> HttpClient:
        """HTTP client of this adapter, created on first use."""
        if self._client is None:
            self._client = HttpClient(
                self.client_spec(self.profile),
                self.client_settings,
                self.resources,
            )
        return self._client

    def client_for(
        self,
        key: str,
        profile: Profile,
        *,
        authorized: bool = True,
        cached: bool = True,
    ) -> HttpClient:
        """Return the extra client named `key`, created on first use and closed by `aclose()`.

        `authorized` and `cached` false leave out `headers()` and the response cache.
        """
        if (client := self._extra_clients.get(key)) is None:
            client = HttpClient(
                self.client_spec(profile, authorized=authorized),
                self.client_settings,
                self.resources,
                cache_responses=cached,
            )
            self._extra_clients[key] = client
        return client

    @property
    @abstractmethod
    def lookups(self) -> Lookups:
        """Lookups the adapter runs, one per record kind it supports."""

    async def lookup(self, query: Query, context: LookupContext) -> Partial:
        """Run the lookup of the record kind the query or earlier passes established."""
        lookup = self.lookups.bind(with_kind(query, context.kind))
        if lookup is None:
            raise NotFoundError(f"{self.name} does not look up a record of kind {context.kind}")
        return await lookup(context)

    async def secondary[T](
        self,
        request: Coroutine[Any, Any, T],
        default: T,
        failed: list[Exception],
    ) -> T:
        """Run a request the lookup can do without; return `default` when it fails.

        A failed source, an unreadable body, or a request still running `SECONDARY_RESERVE`
        seconds before the adapter times out is added to `failed`; a missing page is no failure.
        Once a request ran out of time, later ones sharing `failed` do not start. The reserve
        moves with a paused timeout; see `adapter_reserve`. Pass `failed` to `errors()`.
        """
        if any(isinstance(error, TimeoutError) for error in failed):
            request.close()
            return default
        try:
            async with adapter_reserve(SECONDARY_RESERVE):
                return await request
        except NotFoundError:
            pass
        except TimeoutError:
            # Of several requests running at once, only the first reports the timeout.
            if not any(isinstance(error, TimeoutError) for error in failed):
                failed.append(TimeoutError("out of time before every request was answered"))
        except SourceError as error:
            failed.append(error)
        except ValueError as error:
            logger.warning("%s: unreadable answer", self.name, exc_info=True)
            failed.append(error)
        return default

    def errors(self, failed: Sequence[Exception]) -> list[AdapterError]:
        """Describe the failures of secondary requests for the partial's `errors`."""
        return [adapter_error(self.name, error) for error in failed]

    async def aclose(self) -> None:
        """Close every HTTP client that was opened, even when closing one fails."""
        clients = [*self._extra_clients.values()]
        if self._client is not None:
            clients.insert(0, self._client)
        self._client = None
        self._extra_clients.clear()
        results = await asyncio.gather(
            *(client.aclose() for client in clients), return_exceptions=True
        )
        failures = [result for result in results if isinstance(result, BaseException)]
        if failures:
            raise failures[0]
