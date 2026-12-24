from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from uyedig.sources import (
    BandcampSettings,
    BeatportSettings,
    BoomkatSettings,
    DiscogsSettings,
    Escalation,
    HttpSettings,
    LastfmSettings,
    LookupConfig,
    MusicBrainzSettings,
    PerSourceSettings,
    SourceSettings,
    TracklistsSettings,
    describe_sources,
)
from uyedig.sources.config import TrawlPolicy


def test_html_transport_defaults_and_overrides() -> None:
    config = LookupConfig()

    assert config.client_settings("beatport").html_transports[0] is Escalation.NODRIVER
    assert config.client_settings("juno").html_transports[0] is Escalation.IMPERSONATE
    assert config.client_settings("soundohm").html_transports[0] is Escalation.HTTPX
    assert config.client_settings("forcedexposure").html_transports == (
        Escalation.IMPERSONATE,
        Escalation.BROWSER,
        Escalation.NODRIVER,
        Escalation.HTTPX,
    )
    assert config.client_settings("albumoftheyear").html_transports == (
        Escalation.NODRIVER,
        Escalation.BROWSER,
    )

    custom = LookupConfig(
        http=HttpSettings(escalation=(Escalation.NODRIVER,)),
        sources=PerSourceSettings(
            beatport=BeatportSettings(
                html_transports=(Escalation.BROWSER, Escalation.NODRIVER, Escalation.HTTPX),
            ),
        ),
    )
    assert custom.client_settings("beatport").html_transports == (
        Escalation.NODRIVER,
        Escalation.HTTPX,
    )

    ladder = LookupConfig.model_validate(
        {"sources": {"albumoftheyear": {"html_transports": ["httpx", "browser", "nodriver"]}}}
    )
    assert ladder.client_settings("albumoftheyear").html_transports == (
        Escalation.HTTPX,
        Escalation.BROWSER,
        Escalation.NODRIVER,
    )

    restricted = LookupConfig(http=HttpSettings(escalation=()))
    assert restricted.client_settings("norman").html_transports == ()


def test_patchright_is_read_as_browser() -> None:
    settings = SourceSettings.model_validate({"html_transports": ["patchright", "httpx"]})
    http = HttpSettings.model_validate({"escalation": ["patchright"]})

    assert settings.html_transports == (Escalation.BROWSER, Escalation.HTTPX)
    assert http.escalation == (Escalation.BROWSER,)


@pytest.mark.parametrize("steps", [["browser", "patchright"], ["httpx", "httpx"]])
def test_repeated_transports_are_rejected(steps: list[str]) -> None:
    with pytest.raises(ValidationError, match="must be distinct"):
        SourceSettings.model_validate({"html_transports": steps})
    with pytest.raises(ValidationError, match="must be distinct"):
        HttpSettings.model_validate({"escalation": steps})


def test_sources_hold_their_defaults() -> None:
    sources = LookupConfig().sources

    assert (sources.musicbrainz.rate, sources.itunes.rate, sources.tracklists.rate) == (
        1.0,
        0.3,
        0.125,
    )
    assert sources.boomkat.html_transports == (Escalation.BROWSER, Escalation.NODRIVER)
    assert sources.norman.html_transports == (Escalation.NODRIVER, Escalation.BROWSER)
    assert sources.whosampled.html_transports == (Escalation.BROWSER,)
    assert sources.tracklists.html_transports == (Escalation.BROWSER, Escalation.NODRIVER)
    assert sources.boomkat.browser_headless is False
    assert sources.bandcamp.browser_headless is None
    assert sources.bandcamp.browser_hidden is None


def test_partial_source_settings_keep_the_other_defaults() -> None:
    config = LookupConfig.model_validate({"sources": {"boomkat": {"enabled": False}}})

    assert config.sources.boomkat == BoomkatSettings(enabled=False)
    assert config.sources.boomkat.rate == 0.5
    assert config.sources.tracklists == TracklistsSettings()


def test_rates_use_source_defaults_and_overrides() -> None:
    config = LookupConfig(sources=PerSourceSettings(musicbrainz=MusicBrainzSettings(rate=0.5)))

    assert config.client_settings("musicbrainz").rate == 0.5
    assert config.client_settings("odesli").rate == 0.5
    assert config.client_settings("lastfm").rate == 4.0
    assert config.client_settings("unknown").rate == 1.0


def test_browser_mode_of_a_source_overrides_the_shared_one() -> None:
    config = LookupConfig(http=HttpSettings(browser_headless=True))

    assert config.client_settings("bandcamp").http.browser_headless
    assert not config.client_settings("boomkat").http.browser_headless


def test_hidden_mode_of_a_source_overrides_the_shared_one() -> None:
    config = LookupConfig.model_validate(
        {"http": {"browser_hidden": True}, "sources": {"phonica": {"browser_hidden": False}}},
    )

    assert config.client_settings("bandcamp").http.browser_hidden
    assert not config.client_settings("phonica").http.browser_hidden


@pytest.mark.parametrize(
    "source",
    ["boomkat", "norman", "whosampled", "tracklists", "albumoftheyear"],
)
def test_challenged_shops_default_to_hidden_mode(source: str) -> None:
    settings = LookupConfig().client_settings(source).http

    assert (settings.browser_headless, settings.browser_hidden) == (False, True)


def test_ttl_uses_cache_default_unless_overridden() -> None:
    config = LookupConfig(sources=PerSourceSettings(bandcamp=BandcampSettings(ttl=60)))

    assert config.client_settings("bandcamp").ttl == 60
    assert config.client_settings("discogs").ttl == config.cache.ttl
    assert config.client_settings("http").ttl == config.cache.ttl
    assert config.client_settings("discogs").not_found_ttl == config.cache.not_found_ttl
    assert config.client_settings("discogs").blocked_ttl == config.cache.blocked_ttl


def test_bandcamp_pages_expire_before_their_stream_urls() -> None:
    assert LookupConfig().client_settings("bandcamp").ttl == 12 * 3600


def test_credentials_are_hidden() -> None:
    config = LookupConfig(
        sources=PerSourceSettings(
            discogs=DiscogsSettings(token=SecretStr("t0ken")),
            lastfm=LastfmSettings(api_key=SecretStr("k3y")),
        ),
    )

    assert "t0ken" not in repr(config)
    assert "k3y" not in config.model_dump_json()
    assert config.sources.discogs.token is not None
    assert config.sources.discogs.token.get_secret_value() == "t0ken"


def test_proxy_of_a_source_overrides_the_shared_one() -> None:
    config = LookupConfig.model_validate(
        {
            "sources": {"deezer": {"proxy": "direct"}},
            "http": {"proxy": "http://proxy.example:8080"},
        },
    )

    assert config.client_settings("deezer").proxy_url == "direct"
    assert config.client_settings("discogs").proxy_url == "http://proxy.example:8080"
    assert LookupConfig().client_settings("deezer").proxy_url is None
    assert "8080" not in repr(config.client_settings("discogs"))


def test_proxy_credentials_are_hidden() -> None:
    config = LookupConfig.model_validate({"http": {"proxy": "http://u:s3cret@proxy:8080"}})

    assert "s3cret" not in repr(config)
    assert "s3cret" not in config.model_dump_json()


@pytest.mark.parametrize(
    "proxy",
    ["none", "socks5://proxy:1080", "http://proxy", "http://:8080", "http://proxy:port"],
)
def test_invalid_proxies_are_rejected(proxy: str) -> None:
    with pytest.raises(ValidationError, match="'direct' or an http"):
        LookupConfig.model_validate({"http": {"proxy": proxy}})


@pytest.mark.parametrize(
    ("value", "expected"),
    [("core, shops,", ("core", "shops")), (["radio"], ("radio",)), ("", ())],
)
def test_default_sources_accept_a_comma_separated_string(
    value: object,
    expected: tuple[str, ...],
) -> None:
    config = LookupConfig.model_validate({"default_sources": value})

    assert config.default_sources == expected


def test_lastfm_is_opt_in_but_selectable() -> None:
    assert "lastfm" not in LookupConfig().default_sources
    assert {info.source: info.default for info in describe_sources()}["lastfm"] is False


def test_default_set_and_concurrency() -> None:
    assert (LookupConfig().default_sources, LookupConfig().concurrency) == (
        (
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
        ),
        8,
    )
    with pytest.raises(ValidationError):
        LookupConfig(concurrency=0)


def test_browser_profiles_must_be_distinct(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="separate profile directories"):
        HttpSettings(
            patchright_profile_dir=tmp_path / "profile",
            nodriver_profile_dir=tmp_path / "profile",
        )


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("browser_window_size", "1440x0"),
        ("browser_args", ["--lang=en-US", "en-US"]),
        ("proxy_bypass", ["musicbrainz.org", "a.example,b.example"]),
        ("proxy_bypass", "musicbrainz.org/"),
    ],
)
def test_launch_settings_reject_what_the_browsers_cannot_read(name: str, value: object) -> None:
    with pytest.raises(ValidationError):
        HttpSettings.model_validate({name: value})


def test_proxy_bypass_keeps_host_names_in_lower_case() -> None:
    hosts = ("musicbrainz.org", "*.Example.ORG", "127.0.0.1", "::1", "<local>")

    assert HttpSettings(proxy_bypass=hosts).proxy_bypass == (
        "musicbrainz.org",
        "*.example.org",
        "127.0.0.1",
        "::1",
        "<local>",
    )


def test_trawl_policy_is_explicit_per_source() -> None:
    config = LookupConfig.model_validate(
        {
            "sources": {
                "ra": {
                    "trawl": {
                        "method": "POST",
                        "body_encoding": "base64",
                        "hosts": [".ra.co"],
                        "headers": "content-type, x-requested-with",
                        "session": "search",
                        "max_tier": 3,
                        "skip_http": True,
                        "wait_for_selector": "#results",
                        "content_wait_for_selector": "main",
                    },
                },
            },
        }
    )

    assert config.client_settings("ra").trawl == TrawlPolicy(
        method="POST",
        body_encoding="base64",
        hosts=(".ra.co",),
        headers=("content-type", "x-requested-with"),
        session="search",
        max_tier=3,
        skip_http=True,
        wait_for_selector="#results",
        content_wait_for_selector="main",
    )
    assert config.client_settings("phonica").trawl == TrawlPolicy(
        method="POST",
        hosts=(".phonicarecords.com",),
        headers=("content-type", "x-requested-with"),
        session="search",
        max_tier=3,
        skip_http=True,
    )
    assert config.client_settings("musicbrainz").trawl is None
    assert config.sources.ra.trawl is config.client_settings("ra").trawl


# The 19 adapters that read HTML pages. Each has an explicit policy; no API-only
# adapter gains one.
HTML_SOURCES = (
    "odesli",
    "deezer",
    "bandcamp",
    "beatport",
    "juno",
    "forcedexposure",
    "bleep",
    "phonica",
    "boomkat",
    "norman",
    "genius",
    "allmusic",
    "albumoftheyear",
    "pitchfork",
    "quietus",
    "ra",
    "wfmu",
    "rateyourmusic",
    "whosampled",
    "tracklists",
)

# Sources whose checked-in route starts in TRAWL's browser tiers.
BROWSER_FIRST = (
    "beatport",
    "forcedexposure",
    "bleep",
    "phonica",
    "boomkat",
    "norman",
    "allmusic",
    "albumoftheyear",
    "ra",
    "rateyourmusic",
    "whosampled",
    "tracklists",
)

POST_ROUTES = ("phonica", "ra", "wfmu", "tracklists")

PROXY_FALLBACK = (
    "beatport",
    "forcedexposure",
    "allmusic",
    "albumoftheyear",
    "boomkat",
    "norman",
    "rateyourmusic",
    "whosampled",
)


def test_every_html_adapter_has_an_explicit_trawl_policy() -> None:
    config = LookupConfig()
    policies = {source: config.sources.of(source).trawl for source in HTML_SOURCES}

    assert all(policy is not None for policy in policies.values())
    assert {
        source: policy.max_tier for source, policy in policies.items() if policy is not None
    } == {source: 4 if source in PROXY_FALLBACK else 3 for source in HTML_SOURCES}
    assert all(config.sources.of(source).trawl is None for source in ("musicbrainz", "itunes"))


@pytest.mark.parametrize(
    ("source", "hosts", "headers", "session"),
    [
        (
            "phonica",
            (".phonicarecords.com",),
            ("content-type", "x-requested-with"),
            "search",
        ),
        ("ra", ("ra.co",), ("content-type",), "search"),
        ("wfmu", ("wfmu.org",), ("content-type",), "search"),
        (
            "tracklists",
            (".1001tracklists.com",),
            ("content-type",),
            "search",
        ),
    ],
)
def test_post_routes_are_exact_grants(
    source: str,
    hosts: tuple[str, ...],
    headers: tuple[str, ...],
    session: str,
) -> None:
    policy = LookupConfig().sources.of(source).trawl

    assert policy is not None
    assert (
        policy.method,
        policy.body_encoding,
        policy.hosts,
        policy.headers,
        policy.session,
        policy.max_tier,
    ) == ("POST", "utf-8", hosts, headers, session, 3)


def test_sessions_do_not_ask_for_a_tier_that_trawl_ignores() -> None:
    config = LookupConfig()
    for source in HTML_SOURCES:
        policy = config.sources.of(source).trawl
        assert policy is not None
        assert policy.session is None or policy.max_tier == 3


def test_get_routes_do_not_grant_a_post_or_a_host() -> None:
    config = LookupConfig()
    for source in set(HTML_SOURCES) - set(POST_ROUTES):
        policy = config.sources.of(source).trawl
        assert policy is not None
        assert (policy.method, policy.hosts, policy.session) == ("GET", (), None)


def test_browser_first_routes_skip_trawl_tier_one() -> None:
    config = LookupConfig()
    for source in HTML_SOURCES:
        policy = config.sources.of(source).trawl
        assert policy is not None
        assert policy.skip_http is (source in BROWSER_FIRST)


def test_selectors_use_the_page_wait_of_the_pinned_service() -> None:
    config = LookupConfig()

    assert config.sources.odesli.trawl == TrawlPolicy(
        max_tier=3, content_wait_for_selector="#__next"
    )
    # Pitchfork's search page and review pages are server-rendered, and the Quietus
    # search rides the publication's own Algolia backend on the API client, so
    # tier 1 answers every request and no browser-tier wait is needed.
    assert config.sources.pitchfork.trawl == TrawlPolicy(max_tier=3)
    assert config.sources.quietus.trawl == TrawlPolicy(max_tier=3)
    assert config.sources.bleep.trawl == TrawlPolicy(
        max_tier=3,
        skip_http=True,
        content_wait_for_selector=".product-page.release, .track-list .track",
    )
    assert config.sources.tracklists.trawl == TrawlPolicy(
        method="POST",
        hosts=(".1001tracklists.com",),
        headers=("content-type",),
        session="search",
        max_tier=3,
        skip_http=True,
        content_wait_for_selector='.bItm.oItm, #sDivTracklists, [itemprop="tracks"]',
    )
    for source in HTML_SOURCES:
        policy = config.sources.of(source).trawl
        assert policy is not None
        assert policy.wait_for_selector is None


def test_bandcamp_keeps_its_post_on_httpx() -> None:
    policy = LookupConfig().sources.bandcamp.trawl

    assert policy == TrawlPolicy(max_tier=3)


def test_deezer_page_is_a_plain_get() -> None:
    assert LookupConfig().sources.deezer.trawl == TrawlPolicy(max_tier=3)


@pytest.mark.parametrize(
    "policy",
    [
        {"method": "POST"},
        {"method": "POST", "hosts": ["example.org"], "headers": ["cookie"]},
        {"method": "POST", "hosts": ["https://example.org"]},
        {"session": "search", "max_tier": 2},
        {"skip_http": True, "max_tier": 1},
    ],
)
def test_trawl_policy_rejects_an_unusable_grant(policy: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SourceSettings.model_validate({"trawl": policy})


@pytest.mark.parametrize(
    "headers",
    ["Content-Type, origin, content-type", [" Content-Type ", "Origin", "content-type"]],
)
def test_trawl_headers_are_normalized(headers: object) -> None:
    policy = TrawlPolicy.model_validate({"headers": headers})

    assert policy.headers == ("content-type", "origin")


@pytest.mark.parametrize("headers", ["Cookie", ["content-type", "cookie"], [1], [["origin"]]])
def test_trawl_headers_outside_the_allowlist_are_rejected(headers: object) -> None:
    with pytest.raises(ValidationError, match="Input should be"):
        TrawlPolicy.model_validate({"headers": headers})
