import re
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    AnyHttpUrl,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    SecretStr,
    model_validator,
)

DEFAULT_CONTACT = "https://github.com/uye-ltd/uyedig"

# Proxy setting that connects without a proxy, ignoring the environment.
DIRECT = "direct"

_PROXY_SCHEMES = frozenset({"http", "https"})


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


def _check_proxy(value: SecretStr) -> SecretStr:
    proxy = value.get_secret_value()
    if proxy == DIRECT:
        return value
    try:
        parts = urlsplit(proxy)
        valid = parts.scheme in _PROXY_SCHEMES and bool(parts.hostname) and parts.port is not None
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("expected 'direct' or an http:// or https:// proxy URL with a port")
    return value


# Secret because a proxy URL may carry a user name and password.
type Proxy = Annotated[SecretStr, AfterValidator(_check_proxy)]


def _split_names(value: object) -> object:
    """Read a comma-separated string of names as a tuple; other values pass unchanged."""
    if isinstance(value, str):
        return tuple(name.strip() for name in value.split(",") if name.strip())
    return value


# Source and group names, given as a sequence or as one comma-separated string.
type SourceNames = Annotated[tuple[str, ...], BeforeValidator(_split_names)]

# Host of a proxy bypass list: a name or address, with an optional '*.' or '.', or '<local>'.
_BYPASS_HOST = re.compile(r"^(\*\.)?\.?[a-z0-9.\-:\[\]]+$|^<local>$")


def _check_hosts(value: tuple[str, ...]) -> tuple[str, ...]:
    """Keep the separators that split a bypass list out of the host names."""
    hosts = tuple(host.strip().lower() for host in value)
    if any(not _BYPASS_HOST.match(host) for host in hosts):
        raise ValueError("expected host names such as 'musicbrainz.org' or '.example.org'")
    return hosts


# Hosts of a bypass list, given as a sequence or as a JSON array in the environment.
type Hosts = Annotated[tuple[str, ...], AfterValidator(_check_hosts)]


def _check_switches(value: tuple[str, ...]) -> tuple[str, ...]:
    """Reject arguments that Chromium would read as a page to open."""
    if any(not switch.startswith("--") for switch in value):
        raise ValueError("extra Chromium switches start with '--'")
    return value


# Extra Chromium switches, given as a sequence or as a JSON array in the environment.
type Switches = Annotated[tuple[str, ...], AfterValidator(_check_switches)]

# The request headers a TRAWL policy may forward besides the method and body.
type TrawlHeader = Literal[
    "accept-language",
    "content-type",
    "origin",
    "referer",
    "x-requested-with",
]


def _normalize_headers(value: object) -> object:
    """Lowercase header names and drop repeats, ahead of the allowlist check."""
    names = _split_names(value)
    if not isinstance(names, list | tuple):
        return names
    lowered = [name.strip().lower() if isinstance(name, str) else name for name in names]

    # Compared by equality: an item Pydantic is about to reject may be unhashable.
    return tuple(name for index, name in enumerate(lowered) if name not in lowered[:index])


# Header names a source may forward through TRAWL, given as a sequence or comma-separated.
type TrawlHeaders = Annotated[tuple[TrawlHeader, ...], BeforeValidator(_normalize_headers)]

# Host of a TRAWL route; a leading '.' or '*.' adds its subdomains.
_TRAWL_HOST = re.compile(r"^(\*\.)?\.?[a-z0-9.\-:\[\]]+$")


def _check_trawl_hosts(value: tuple[str, ...]) -> tuple[str, ...]:
    """Keep a host allowlist lowercase and free of duplicates."""
    hosts = tuple(dict.fromkeys(host.strip().lower() for host in value))
    if any(not _TRAWL_HOST.match(host) for host in hosts):
        raise ValueError("expected host names such as 'www.example.org' or '.example.org'")
    return hosts


# Hosts a TRAWL route may reach, given as a sequence or as a JSON array in the environment.
type TrawlHosts = Annotated[
    tuple[str, ...],
    BeforeValidator(_split_names),
    AfterValidator(_check_trawl_hosts),
]


class TrawlPolicy(_Model):
    """What one source may send through the native TRAWL API beyond a bare public GET.

    Nothing is global: a source without a policy sends only GET requests without
    headers or a body, and a new POST route cannot inherit another source's grant.

    TRAWL 2.0.0's tiers are 1 plain HTTP, 2 a browser with the cached session,
    3 a fresh browser and 4 residential-proxy escalation
    (`packages/tiers/src/orchestrator.ts`). A headful browser is chosen inside the
    browser tiers when the service meets DataDome, so no tier is a headful cap.
    Sources behind an anti-bot wall may use tier 4, which runs only when the service
    has a fallback proxy. Other policies stop at 3, and so do sources with a session,
    because TRAWL fixes the proxy of a session when it is created.
    """

    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = Field(
        default="GET",
        description="Non-GET method this source may send through TRAWL; GET extends nothing",
    )
    body_encoding: Literal["utf-8", "base64"] = Field(
        default="utf-8",
        description="How a non-GET body is handed to TRAWL: text or canonical base64",
    )
    hosts: TrawlHosts = Field(
        default=(),
        description=(
            "Hosts the non-GET route may reach, given as a JSON array; a leading '.' adds "
            "the host and its subdomains"
        ),
    )
    headers: TrawlHeaders = Field(
        default=(),
        description=(
            "Request headers this source may forward through TRAWL, from accept-language, "
            "content-type, origin, referer and x-requested-with"
        ),
    )
    session: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9._-]{1,64}$",
        description=(
            "Optional session name; its derived TRAWL session keeps clearance cookies "
            "between the search and the detail request"
        ),
    )
    max_tier: Literal[1, 2, 3, 4] = Field(
        default=4,
        description="Highest TRAWL tier this source may use",
    )
    skip_http: bool = Field(
        default=False,
        description="Skip TRAWL Tier 1 and go straight to the browser tiers",
    )
    wait_for_selector: str | None = Field(
        default=None,
        description="CSS selector that ends the settle window of a captured response",
    )
    content_wait_for_selector: str | None = Field(
        default=None,
        description="CSS selector to wait for before reading browser HTML",
    )

    @model_validator(mode="after")
    def usable_route(self) -> Self:
        """Keep a non-GET grant from reaching a host it does not name."""
        if self.method != "GET" and not self.hosts:
            raise ValueError("a non-GET TRAWL route needs at least one host")
        if self.session is not None and self.max_tier not in {3, 4}:
            raise ValueError("a TRAWL session needs max_tier 3 or 4")
        if self.skip_http and self.max_tier == 1:
            raise ValueError("skip_http needs max_tier 2 or higher")
        return self


# Sources selected when a lookup does not specify an explicit list.
DEFAULT_SOURCES: tuple[str, ...] = (
    "musicbrainz",
    "itunes",
    "odesli",
    "bandcamp",
    "wikipedia",
    "discogs",
    "listenbrainz",
    "secondhandsongs",
    "kexp",
    "spotify",
    "youtube",
    "genius",
    "deezer",
    "hardwax",
    "nts",
    "pitchfork",
    "quietus",
    "ra",
    "soundcloud",
    "soundohm",
    "wfmu",
)


class Escalation(StrEnum):
    """Transport available to an HTML adapter."""

    HTTPX = "httpx"
    IMPERSONATE = "impersonate"
    BROWSER = "browser"
    PATCHRIGHT = "patchright"
    NODRIVER = "nodriver"
    FLARESOLVERR = "flaresolverr"
    TRAWL = "trawl"


def _normalize_transports(value: tuple[Escalation, ...]) -> tuple[Escalation, ...]:
    """Read 'patchright' as 'browser' and reject repeated transports."""
    steps = tuple(Escalation.BROWSER if step is Escalation.PATCHRIGHT else step for step in value)
    if len(steps) != len(set(steps)):
        raise ValueError("HTML transports must be distinct ('patchright' is 'browser')")
    return steps


# Ordered HTML transports; 'patchright' is another name of 'browser'.
type Transports = Annotated[tuple[Escalation, ...], AfterValidator(_normalize_transports)]

DEFAULT_HTML_TRANSPORTS: tuple[Escalation, ...] = (
    Escalation.HTTPX,
    Escalation.IMPERSONATE,
    Escalation.BROWSER,
    Escalation.NODRIVER,
)

LOCAL_BROWSER_STEPS = frozenset({Escalation.BROWSER, Escalation.NODRIVER})


REMOTE_HTML_STEPS = frozenset({Escalation.FLARESOLVERR, Escalation.TRAWL})


def _check_remote_url(url: AnyHttpUrl) -> AnyHttpUrl:
    if url.username or url.password or url.query is not None or url.fragment is not None:
        raise ValueError("use a remote HTML API URL without credentials, query, or fragment")
    return url


class HttpSettings(_Model):
    """HTTP behaviour shared by all adapters."""

    timeout: float = Field(default=15.0, gt=0, description="Seconds per HTTP request")
    remote_timeout: float | None = Field(
        default=None,
        gt=0,
        description="Seconds per request through TRAWL or FlareSolverr; timeout when unset",
    )
    contact: str = Field(
        default=DEFAULT_CONTACT,
        description="URL or e-mail address sent in the User-Agent of API requests",
    )
    retries: int = Field(default=3, ge=0, description="Retries after 429, 5xx, or network errors")
    retry_base: float = Field(
        default=1.0,
        gt=0,
        description="Seconds of the first backoff; it doubles on each retry",
    )
    max_retry_wait: float = Field(
        default=60.0,
        ge=0,
        description="Longest Retry-After wait, in seconds, before giving up",
    )
    escalation: Transports = Field(
        default=(Escalation.IMPERSONATE, Escalation.BROWSER, Escalation.NODRIVER),
        description="Additional HTML transports allowed globally; source order is preserved",
    )
    browser_backend: Literal["local", "flaresolverr", "trawl"] = Field(
        default="local",
        description="Replace permitted local HTML browser steps with the selected remote transport",
    )
    flaresolverr_url: Annotated[AnyHttpUrl, AfterValidator(_check_remote_url)] = Field(
        default=AnyHttpUrl("http://127.0.0.1:8191/v1"),
        description="Trusted FlareSolverr API endpoint, including the /v1 path",
    )
    trawl_url: Annotated[AnyHttpUrl, AfterValidator(_check_remote_url)] = Field(
        default=AnyHttpUrl("http://127.0.0.1:8191/scrape"),
        description="Trusted native TRAWL API endpoint, including the /scrape path",
    )
    browser_headless: bool = Field(
        default=True,
        description="Run Patchright and Nodriver without a visible browser window",
    )
    browser_hidden: bool = Field(
        default=False,
        description=(
            "Run Patchright and Nodriver as ordinary browsers out of sight: Nodriver without a "
            "window, Patchright in one minimized window; used when browser_headless is false"
        ),
    )
    browser_window_size: str = Field(
        default="1440x900",
        pattern=r"^[1-9]\d*x[1-9]\d*$",
        description="Window size of Patchright and Nodriver, as WIDTHxHEIGHT",
    )
    browser_mask_headless: bool = Field(
        default=True,
        description=(
            "Give headless Patchright and Nodriver pages the User-Agent and Client Hints of a "
            "windowed browser instead of HeadlessChrome: those a headed or hidden session kept "
            "in the profile, otherwise the browser's own without the headless tokens"
        ),
    )
    browser_args: Switches = Field(
        default=(),
        description="Extra Chromium switches appended by Patchright and Nodriver; a JSON array",
    )
    patchright_channel: str = Field(
        default="chromium",
        pattern="^(chromium|chrome)$",
        description="Patchright browser: bundled Chromium (the tested channel) or installed Chrome",
    )
    patchright_sandbox: bool = Field(
        default=True,
        description="Enable Chrome's sandbox for Patchright; disable only for a trusted browser",
    )
    patchright_profile_dir: Path | None = Field(
        default=None,
        description="Optional dedicated Chrome profile for Patchright, retained between lookups",
    )
    browser_challenge_wait: float = Field(
        default=10.0,
        ge=0,
        description=(
            "Seconds the browser transports of one request wait together for a challenge or "
            "required page state; a Cloudflare challenge that stops changing ends the wait early"
        ),
    )
    browser_auto_solve: bool = Field(
        default=False,
        description=(
            "Click the checkbox of a Cloudflare challenge in a hidden or visible Patchright or "
            "Nodriver page, at most twice per page"
        ),
    )
    browser_solve_wait: float = Field(
        default=20.0,
        ge=0,
        description=(
            "Seconds that replace browser_challenge_wait while browser_auto_solve is on; a click "
            "needs about 18 s from the page's load to its result"
        ),
    )
    headed_fallback: bool = Field(
        default=True,
        description=(
            "Retry a challenged headless Patchright or Nodriver page in a visible browser "
            "and keep the source headed for the rest of the lookup"
        ),
    )
    headed_challenge_wait: float = Field(
        default=60.0,
        ge=0,
        description=(
            "Seconds a visible browser waits, after the automatic wait, for a challenge "
            "completed by hand; not counted in the adapter timeout"
        ),
    )
    nodriver_browser_path: Path | None = Field(
        default=None,
        description="Chrome executable for Nodriver; unset uses its system discovery",
    )
    nodriver_profile_dir: Path | None = Field(
        default=None,
        description=(
            "Optional dedicated Chrome profile for Nodriver, retained between lookups; "
            "hidden mode always uses a temporary profile"
        ),
    )
    nodriver_sandbox: bool = Field(
        default=True,
        description="Enable Chrome's sandbox for Nodriver; disable only for a trusted browser",
    )
    max_response_bytes: int = Field(
        default=10_000_000,
        gt=0,
        description="Responses larger than this are rejected",
    )
    proxy: Proxy | None = Field(
        default=None,
        description=(
            "Proxy of every source: 'direct' for none, or an http(s):// URL; "
            "unset: HTTP(S)_PROXY, ALL_PROXY and NO_PROXY from the environment"
        ),
    )
    proxy_bypass: Hosts = Field(
        default=(),
        description=(
            "Hosts that every transport connects to without an explicit proxy, given as a "
            "JSON array; a leading '.' adds the subdomains"
        ),
    )

    @model_validator(mode="after")
    def distinct_browser_profiles(self) -> Self:
        """Keep the two browser transports from sharing one writable profile."""
        if (
            self.patchright_profile_dir is not None
            and self.nodriver_profile_dir is not None
            and self.patchright_profile_dir.expanduser().resolve()
            == self.nodriver_profile_dir.expanduser().resolve()
        ):
            raise ValueError("Patchright and Nodriver must use separate profile directories")
        return self


class CacheSettings(_Model):
    """On-disk cache of HTTP responses."""

    enabled: bool = Field(default=True, description="Read and write the response cache")
    path: Path | None = Field(
        default=None,
        description="SQLite file of the cache; no cache when unset",
    )
    ttl: float = Field(default=7 * 86400, ge=0, description="Seconds a response stays fresh")
    not_found_ttl: float = Field(
        default=86400,
        ge=0,
        description="Seconds a 'not found' response stays fresh",
    )
    blocked_ttl: float = Field(
        default=86400,
        ge=0,
        description="Seconds a page refused by bot protection is not requested again",
    )


def _rate(default: float, note: str = "") -> Any:  # noqa: ANN401 -- a Pydantic field
    return Field(default=default, gt=0, description=f"Requests per second{note}")


def _timeout(default: float | None = None) -> Any:  # noqa: ANN401 -- a Pydantic field
    return Field(
        default=default,
        gt=0,
        description="Seconds per lookup of this source; adapter_timeout when unset",
    )


def _transports(*default: Escalation) -> Any:  # noqa: ANN401 -- a Pydantic field
    return Field(
        default=default,
        description="Ordered HTML transports, filtered by http.escalation",
    )


def _headless(default: bool | None = None) -> Any:  # noqa: ANN401 -- a Pydantic field
    return Field(
        default=default,
        description="Browser mode of this source; unset uses http.browser_headless",
    )


def _hidden(default: bool | None = None) -> Any:  # noqa: ANN401 -- a Pydantic field
    return Field(
        default=default,
        description="Hidden windowed browser for this source; unset uses http.browser_hidden",
    )


class SourceSettings(_Model):
    """Settings of one source; each source's subclass holds its defaults."""

    enabled: bool = Field(default=True, description="Use this source")
    rate: float = _rate(1.0)
    ttl: float | None = Field(
        default=None,
        ge=0,
        description="Cache lifetime in seconds; cache.ttl when unset",
    )
    timeout: float | None = _timeout()
    user_agent: str | None = Field(
        default=None,
        description="User-Agent of this source's requests; the source default when unset",
    )
    proxy: Proxy | None = Field(
        default=None,
        description="Proxy of this source: 'direct' or an http(s):// URL; http.proxy when unset",
    )
    html_transports: Transports = _transports(*DEFAULT_HTML_TRANSPORTS)
    browser_headless: bool | None = _headless()
    browser_hidden: bool | None = _hidden()
    trawl: TrawlPolicy | None = Field(
        default=None,
        description=(
            "Request policy for the native TRAWL API; without one a source sends only "
            "bare public GET requests"
        ),
    )


# Request rates follow each source's limits: MusicBrainz 1/s, iTunes Search about 20/min,
# Deezer 50 per 5 s, Discogs 60/min with a token, SecondHandSongs 10-20/min without a key;
# YouTube search costs 100 of 10,000 daily quota units; scraped pages are fetched slowly on
# purpose.


class MusicBrainzSettings(SourceSettings):
    """Settings of the MusicBrainz source."""


class ItunesSettings(SourceSettings):
    """Settings of the iTunes Search source."""

    rate: float = _rate(0.3)


class DeezerSettings(SourceSettings):
    """Settings of the Deezer source."""

    rate: float = _rate(2.0)
    # Storefront pages are the API fallback; only their GETs cross TRAWL.
    trawl: TrawlPolicy | None = TrawlPolicy(max_tier=3)


class OdesliSettings(SourceSettings):
    """Settings of the Odesli (song.link) source."""

    rate: float = _rate(0.5)
    # The saved landing page renders its links inside #__next; wait for the visible shell.
    trawl: TrawlPolicy | None = TrawlPolicy(max_tier=3, content_wait_for_selector="#__next")


class DiscogsSettings(SourceSettings):
    """Settings of the Discogs source."""

    rate: float = _rate(1.0, "; without a token and unset, 25 a minute")
    token: SecretStr | None = Field(
        default=None,
        description="Personal access token; needed for search",
    )


class BandcampSettings(SourceSettings):
    """Settings of the Bandcamp source."""

    rate: float = _rate(0.5)

    # Stream URLs on the pages expire about 24 hours after the fetch.
    ttl: float | None = Field(
        default=12 * 3600,
        ge=0,
        description="Cache lifetime in seconds; short, because page stream URLs expire in a day",
    )
    # Only page GETs cross TRAWL: the autocomplete and mobile JSON stay on HTTPX, so no
    # TRAWL POST is granted.
    trawl: TrawlPolicy | None = TrawlPolicy(max_tier=3)


class LastfmSettings(SourceSettings):
    """Settings of the Last.fm source."""

    rate: float = _rate(4.0)
    api_key: SecretStr | None = Field(default=None, description="API key")


class WikipediaSettings(SourceSettings):
    """Settings of the Wikipedia and Wikidata source."""

    rate: float = _rate(5.0)


class ListenBrainzSettings(SourceSettings):
    """Settings of the ListenBrainz source."""

    rate: float = _rate(2.0)
    radio_artists: int = Field(
        default=8,
        ge=1,
        description="Similar artists asked from LB Radio for a track",
    )
    radio_per_artist: int = Field(
        default=2,
        ge=1,
        description="LB Radio recordings asked per similar artist",
    )


class SecondHandSongsSettings(SourceSettings):
    """Settings of the SecondHandSongs source."""

    rate: float = _rate(0.25)
    api_key: SecretStr | None = Field(
        default=None,
        description="API key raising the request limit; lookups work without it",
    )


class KexpSettings(SourceSettings):
    """Settings of the KEXP source."""

    rate: float = _rate(2.0)


class SpotifySettings(SourceSettings):
    """Settings of the Spotify source."""

    rate: float = _rate(2.0)
    client_id: SecretStr | None = Field(
        default=None,
        description="Client ID of a Spotify app; needed with the client secret",
    )
    client_secret: SecretStr | None = Field(
        default=None,
        description="Client secret of a Spotify app; needed with the client ID",
    )


class YouTubeSettings(SourceSettings):
    """Settings of the YouTube source."""

    api_key: SecretStr | None = Field(default=None, description="YouTube Data API key")


class GeniusSettings(SourceSettings):
    """Settings of the Genius source."""

    token: SecretStr | None = Field(default=None, description="Genius API client access token")
    # Only the song HTML crosses TRAWL, through the unauthorized page client; the API token
    # stays on the HTTPX API requests.
    trawl: TrawlPolicy | None = TrawlPolicy(max_tier=3)


class SoundCloudSettings(SourceSettings):
    """Settings of the SoundCloud source."""

    client_id: SecretStr | None = Field(
        default=None,
        description="Client ID of SoundCloud's API; the web client's ID changes now and then",
    )


class BeatportSettings(SourceSettings):
    """Settings of the Beatport source."""

    rate: float = _rate(0.5)
    html_transports: Transports = _transports(
        Escalation.NODRIVER,
        Escalation.BROWSER,
        Escalation.IMPERSONATE,
        Escalation.HTTPX,
    )
    # Cloudflare and DataDome: a plain request meets the wall, so start in the browser tiers.
    trawl: TrawlPolicy | None = TrawlPolicy(max_tier=4, skip_http=True)


class HardWaxSettings(SourceSettings):
    """Settings of the Hard Wax source."""

    rate: float = _rate(0.5)


class SoundohmSettings(SourceSettings):
    """Settings of the Soundohm source."""

    rate: float = _rate(0.5)


class JunoSettings(SourceSettings):
    """Settings of the Juno source."""

    rate: float = _rate(0.5)
    html_transports: Transports = _transports(
        Escalation.IMPERSONATE,
        Escalation.BROWSER,
        Escalation.NODRIVER,
        Escalation.HTTPX,
    )
    # Tier 1 (TLS impersonation) serves the server-rendered pages; the passive
    # Cloudflare badge does not block it (observed live on 2026-12-14), while
    # the browser tiers meet the service's 30-second goto cap.
    trawl: TrawlPolicy | None = TrawlPolicy(max_tier=3)


class BleepSettings(SourceSettings):
    """Settings of the Bleep source."""

    rate: float = _rate(0.5)
    html_transports: Transports = _transports(
        Escalation.BROWSER,
        Escalation.HTTPX,
        Escalation.IMPERSONATE,
        Escalation.NODRIVER,
    )
    # The storefront draws its results after load; the saved pages show either the release
    # panel or the search result list.
    trawl: TrawlPolicy | None = TrawlPolicy(
        max_tier=3,
        skip_http=True,
        content_wait_for_selector=".product-page.release, .track-list .track",
    )


class ForcedExposureSettings(SourceSettings):
    """Settings of the Forced Exposure source."""

    rate: float = _rate(0.5)
    # Impersonation first: it passed every recorded run and masked browsers pass too, while
    # plain httpx always meets the AWS WAF challenge, so it goes last.
    html_transports: Transports = _transports(
        Escalation.IMPERSONATE,
        Escalation.BROWSER,
        Escalation.NODRIVER,
        Escalation.HTTPX,
    )
    # AWS WAF answers a plain request with a challenge or HTTP 403.
    trawl: TrawlPolicy | None = TrawlPolicy(max_tier=4, skip_http=True)


class AllMusicSettings(SourceSettings):
    """Settings of the AllMusic source."""

    rate: float = _rate(0.5)
    # A documented challenge fronts the catalogue; a licensed route is the fallback.
    trawl: TrawlPolicy | None = TrawlPolicy(max_tier=4, skip_http=True)


class AlbumOfTheYearSettings(SourceSettings):
    """Settings of the Album of the Year source."""

    rate: float = _rate(0.5)
    # Nodriver first, with no plain client before it: httpx and impersonation always meet the
    # challenge, and Nodriver's click clears the Turnstile more often than Patchright's. It gets
    # the whole adapter timeout; Patchright runs only when Nodriver is not installed or fails
    # with time left, since a challenge wait leaves too little for a second browser.
    html_transports: Transports = _transports(Escalation.NODRIVER, Escalation.BROWSER)
    # Hidden: a headless page is never clicked, so its Turnstile ends blocked; a hidden window
    # lets auto-solve click it.
    browser_headless: bool | None = _headless(default=False)
    browser_hidden: bool | None = _hidden(default=True)
    # A Turnstile challenge and written authorization gate the catalogue.
    trawl: TrawlPolicy | None = TrawlPolicy(max_tier=4, skip_http=True)


class PhonicaSettings(SourceSettings):
    """Settings of the Phonica source."""

    rate: float = _rate(0.5)
    html_transports: Transports = _transports(Escalation.BROWSER)
    # The search is the site's own form POST; Sucuri refuses it over plain HTTP, so the
    # derived session starts in the browser tiers and then reads the product page.
    trawl: TrawlPolicy | None = TrawlPolicy(
        method="POST",
        hosts=(".phonicarecords.com",),
        headers=("content-type", "x-requested-with"),
        session="search",
        max_tier=3,
        skip_http=True,
    )


class BoomkatSettings(SourceSettings):
    """Settings of the Boomkat source."""

    rate: float = _rate(0.5)
    html_transports: Transports = _transports(Escalation.BROWSER, Escalation.NODRIVER)
    browser_headless: bool | None = _headless(default=False)
    browser_hidden: bool | None = _hidden(default=True)
    # The storefront has a documented Cloudflare challenge.
    trawl: TrawlPolicy | None = TrawlPolicy(max_tier=4, skip_http=True)


class NormanSettings(SourceSettings):
    """Settings of the Norman Records source."""

    rate: float = _rate(0.5)
    html_transports: Transports = _transports(Escalation.NODRIVER, Escalation.BROWSER)
    browser_headless: bool | None = _headless(default=False)
    browser_hidden: bool | None = _hidden(default=True)
    # The storefront has a documented challenge.
    trawl: TrawlPolicy | None = TrawlPolicy(max_tier=4, skip_http=True)


class PitchforkSettings(SourceSettings):
    """Settings of the Pitchfork review source."""

    rate: float = _rate(0.5)
    # Every request this source sends is a plain GET answered on tier 1: Pitchfork's
    # search page and review pages are server-rendered (observed 2026-12-14), so no
    # browser tier, wait selector or POST grant is needed.
    trawl: TrawlPolicy | None = TrawlPolicy(max_tier=3)


class QuietusSettings(SourceSettings):
    """Settings of the The Quietus review source."""

    rate: float = _rate(0.5)
    # The review pages are server-rendered and serve at tier 1; the search rides the
    # publication's own Algolia backend through the plain-HTTP API client, which never
    # touches TRAWL, so no browser tier, wait selector or POST grant is needed.
    trawl: TrawlPolicy | None = TrawlPolicy(max_tier=3)


class ResidentAdvisorSettings(SourceSettings):
    """Settings of the Resident Advisor source."""

    rate: float = _rate(0.5)
    # Search and review both submit GraphQL JSON; a derived browser session carries the
    # Cloudflare clearance from the search to the review.
    trawl: TrawlPolicy | None = TrawlPolicy(
        method="POST",
        hosts=("ra.co",),
        headers=("content-type",),
        session="search",
        max_tier=3,
        skip_http=True,
    )


class NtsSettings(SourceSettings):
    """Settings of the NTS source."""

    rate: float = _rate(0.5)


class WfmuSettings(SourceSettings):
    """Settings of the WFMU source."""

    rate: float = _rate(0.5)
    # The artist search is a form POST that needs no browser; the derived session then
    # carries the playlist reads.
    trawl: TrawlPolicy | None = TrawlPolicy(
        method="POST",
        hosts=("wfmu.org",),
        headers=("content-type",),
        session="search",
        max_tier=3,
    )


class RateYourMusicSettings(SourceSettings):
    """Settings of the Rate Your Music source."""

    rate: float = _rate(0.5)
    html_transports: Transports = _transports(Escalation.BROWSER)
    # The Sonemic challenge fronts both search and release pages.
    trawl: TrawlPolicy | None = TrawlPolicy(max_tier=4, skip_http=True)


class WhoSampledSettings(SourceSettings):
    """Settings of the WhoSampled source."""

    rate: float = _rate(0.5)
    html_transports: Transports = _transports(Escalation.BROWSER)
    browser_headless: bool | None = _headless(default=False)
    browser_hidden: bool | None = _hidden(default=True)
    # Cloudflare fronts the track and sample-detail pages.
    trawl: TrawlPolicy | None = TrawlPolicy(max_tier=4, skip_http=True)


class TracklistsSettings(SourceSettings):
    """Settings of the 1001Tracklists source."""

    rate: float = _rate(0.125)
    # A search, a track page, and five sets, 8 s apart; through TRAWL's browser
    # tiers a challenge-resolving track fetch alone can take 70 seconds.
    timeout: float | None = _timeout(360.0)
    # Patchright first: the search is a POST, which Nodriver cannot send.
    html_transports: Transports = _transports(Escalation.BROWSER, Escalation.NODRIVER)
    browser_headless: bool | None = _headless(default=False)
    browser_hidden: bool | None = _hidden(default=True)
    # The search form POST and the gated detail pages share one browser session.
    # Track pages answer a 206 shell to fresh contexts; inside the session the
    # challenge resolves within about 70 seconds. The wait covers the search
    # results, the track page, and the set pages, and no 206 shell matches it
    # (observed live on 2026-12-14).
    trawl: TrawlPolicy | None = TrawlPolicy(
        method="POST",
        hosts=(".1001tracklists.com",),
        headers=("content-type",),
        session="search",
        max_tier=3,
        skip_http=True,
        content_wait_for_selector='.bItm.oItm, #sDivTracklists, [itemprop="tracks"]',
    )


class PerSourceSettings(_Model):
    """Settings of each source, by source name."""

    musicbrainz: MusicBrainzSettings = MusicBrainzSettings()
    itunes: ItunesSettings = ItunesSettings()
    deezer: DeezerSettings = DeezerSettings()
    odesli: OdesliSettings = OdesliSettings()
    discogs: DiscogsSettings = DiscogsSettings()
    bandcamp: BandcampSettings = BandcampSettings()
    lastfm: LastfmSettings = LastfmSettings()
    wikipedia: WikipediaSettings = WikipediaSettings()
    listenbrainz: ListenBrainzSettings = ListenBrainzSettings()
    secondhandsongs: SecondHandSongsSettings = SecondHandSongsSettings()
    kexp: KexpSettings = KexpSettings()
    spotify: SpotifySettings = SpotifySettings()
    youtube: YouTubeSettings = YouTubeSettings()
    genius: GeniusSettings = GeniusSettings()
    soundcloud: SoundCloudSettings = SoundCloudSettings()
    beatport: BeatportSettings = BeatportSettings()
    hardwax: HardWaxSettings = HardWaxSettings()
    soundohm: SoundohmSettings = SoundohmSettings()
    juno: JunoSettings = JunoSettings()
    bleep: BleepSettings = BleepSettings()
    forcedexposure: ForcedExposureSettings = ForcedExposureSettings()
    allmusic: AllMusicSettings = AllMusicSettings()
    albumoftheyear: AlbumOfTheYearSettings = AlbumOfTheYearSettings()
    phonica: PhonicaSettings = PhonicaSettings()
    boomkat: BoomkatSettings = BoomkatSettings()
    norman: NormanSettings = NormanSettings()
    pitchfork: PitchforkSettings = PitchforkSettings()
    quietus: QuietusSettings = QuietusSettings()
    ra: ResidentAdvisorSettings = ResidentAdvisorSettings()
    nts: NtsSettings = NtsSettings()
    wfmu: WfmuSettings = WfmuSettings()
    rateyourmusic: RateYourMusicSettings = RateYourMusicSettings()
    whosampled: WhoSampledSettings = WhoSampledSettings()
    tracklists: TracklistsSettings = TracklistsSettings()

    def of(self, source: str) -> SourceSettings:
        """Return a source's settings; an unknown name gets the base defaults."""
        settings = getattr(self, source, None)
        return settings if isinstance(settings, SourceSettings) else SourceSettings()


class ClientSettings(_Model):
    """HTTP settings of one source after its own settings override the shared ones."""

    http: HttpSettings
    rate: float = Field(gt=0)
    ttl: float = Field(ge=0)
    not_found_ttl: float = Field(ge=0)
    blocked_ttl: float = Field(ge=0)
    proxy: Proxy | None = None
    html_transports: tuple[Escalation, ...]
    trawl: TrawlPolicy | None = None

    @property
    def proxy_url(self) -> str | None:
        """Return the proxy setting: 'direct', a URL, or None for the environment."""
        return self.proxy.get_secret_value() if self.proxy is not None else None


class LookupConfig(_Model):
    """Configuration of a lookup: sources, the HTTP stack, and the cache."""

    http: HttpSettings = HttpSettings()
    cache: CacheSettings = CacheSettings()
    adapter_timeout: float = Field(default=30.0, gt=0, description="Seconds per source lookup")
    default_sources: SourceNames = Field(
        default=DEFAULT_SOURCES,
        description="Source and group names a lookup runs when no source list is given",
    )
    concurrency: int = Field(default=8, ge=1, description="Sources queried at once in a lookup")
    sources: PerSourceSettings = PerSourceSettings()

    def timeout_for(self, source: str) -> float:
        """Return the seconds one lookup of a source may take."""
        return self.sources.of(source).timeout or self.adapter_timeout

    def client_settings(self, source: str) -> ClientSettings:
        """Resolve the HTTP settings of a source's clients."""
        settings = self.sources.of(source)
        allowed = {Escalation.HTTPX, *self.http.escalation}
        headless = settings.browser_headless
        if headless is None:
            headless = self.http.browser_headless
        hidden = settings.browser_hidden
        if hidden is None:
            hidden = self.http.browser_hidden
        transports = tuple(step for step in settings.html_transports if step in allowed)
        if self.http.browser_backend != "local":
            remote = Escalation(self.http.browser_backend)
            transports = tuple(
                dict.fromkeys(
                    remote if step in LOCAL_BROWSER_STEPS else step for step in transports
                )
            )
        return ClientSettings(
            http=self.http.model_copy(
                update={"browser_headless": headless, "browser_hidden": hidden}
            ),
            rate=settings.rate,
            ttl=self.cache.ttl if settings.ttl is None else settings.ttl,
            not_found_ttl=self.cache.not_found_ttl,
            blocked_ttl=self.cache.blocked_ttl,
            proxy=self.http.proxy if settings.proxy is None else settings.proxy,
            html_transports=transports,
            trawl=settings.trawl,
        )
