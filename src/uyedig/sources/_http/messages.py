import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from uyedig.core import SourceError
from uyedig.sources.config import HttpSettings

REPOSITORY_URL = "https://github.com/uye-ltd/uyedig"


def install_command(extra: str) -> str:
    """Return the pip command that installs an extra from the GitHub repository."""
    return f"pip install 'uyedig[{extra}] @ git+{REPOSITORY_URL}'"


class TransportError(SourceError):
    """The request failed before a response arrived."""


class TransportTimeoutError(TransportError):
    """The host accepted no connection or sent no answer in time."""


class ResponseTooLargeError(SourceError):
    """The response exceeded the configured size limit."""


class BrowserMode(StrEnum):
    """How a browser transport shows its pages, from the least to the most capable."""

    HEADLESS = "headless"
    HIDDEN = "hidden"
    HEADED = "headed"

    @property
    def rank(self) -> int:
        """Position in the order headless, hidden, headed."""
        return list(BrowserMode).index(self)

    @classmethod
    def of(cls, settings: HttpSettings) -> BrowserMode:
        """Resolve the mode from `browser_headless` and `browser_hidden`."""
        if settings.browser_headless:
            return cls.HEADLESS
        return cls.HIDDEN if settings.browser_hidden else cls.HEADED

    def settings(self) -> dict[str, bool]:
        """Return the `HttpSettings` fields that select this mode."""
        return {
            "browser_headless": self is BrowserMode.HEADLESS,
            "browser_hidden": self is BrowserMode.HIDDEN,
        }


@dataclass(frozen=True, slots=True)
class Request:
    """HTTP request as transports see it; headers are the caller's, not the profile's."""

    method: str
    url: str
    params: tuple[tuple[str, str], ...] = ()
    headers: tuple[tuple[str, str], ...] = ()
    body: bytes | None = None
    body_encoding: Literal["utf-8", "base64"] = "utf-8"
    required_marker: bytes | None = None

    @property
    def full_url(self) -> str:
        """URL with the query string."""
        if not self.params:
            return self.url
        separator = "&" if "?" in self.url else "?"
        return f"{self.url}{separator}{urlencode(self.params)}"


@dataclass(frozen=True, slots=True)
class RemoteTrace:
    """What a remote HTML service reported about one request, without its body or cookies."""

    service: str
    method: str
    tier: int | None = None
    status: int | None = None
    session: str | None = None
    session_cached: bool | None = None
    challenge: str | None = None
    reason: str | None = None
    blocked_evidence: bool = False
    redirect_chain: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Response:
    """HTTP response with lowercase header names."""

    url: str
    status: int | None
    content: bytes
    headers: Mapping[str, str] = field(default_factory=dict)
    challenge: str | None = None
    remote: RemoteTrace | None = field(default=None, compare=False, repr=False)

    @property
    def ok(self) -> bool:
        """Whether the HTML can be used or the known status is 2xx."""
        return self.status is None or 200 <= self.status < 300  # noqa: PLR2004 -- 2xx

    @property
    def text(self) -> str:
        """Body decoded with the charset of the Content-Type header, UTF-8 by default."""
        content_type = self.headers.get("content-type", "")
        charset = "utf-8"
        for part in content_type.split(";")[1:]:
            name, _, value = part.strip().partition("=")
            if name.lower() == "charset" and value:
                charset = value.strip("\"'")
        try:
            return self.content.decode(charset, "replace")
        except LookupError:
            return self.content.decode("utf-8", "replace")

    def json(self) -> object:
        """Body parsed as JSON."""
        return json.loads(self.content)


class Fetcher(Protocol):
    """Transport that performs one request without retries, caching, or rate limits."""

    @property
    def name(self) -> str:
        """Transport name used in logs and errors."""
        ...

    async def fetch(self, request: Request) -> Response:
        """Send the request; raise `TransportError` when no response arrives."""
        ...

    async def aclose(self) -> None:
        """Release connections, sessions, or browsers."""
        ...


def lower_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Return headers with lowercase names."""
    return {name.lower(): value for name, value in headers.items()}


def redact(url: str, secret_params: Collection[str]) -> str:
    """Remove secret query parameters from a URL."""
    if not secret_params:
        return url
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    kept = [(k, v) for k, v in query if k not in secret_params]
    if len(kept) == len(query):
        return url
    return urlunsplit(parts._replace(query=urlencode(kept)))
