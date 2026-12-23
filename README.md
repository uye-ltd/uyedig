# uyedig

Collect what open sources know about one track, album, artist, or label. For tracks and albums, uyedig gathers four kinds of information.

1. texts that describe how this exact release sounds: tags, credits, reviews, label and shop copy;
2. relations for further digging: members and their projects, label and neighbouring releases, compilations, mixes and broadcasts, covers, remixes, samples, similar recordings;
3. identity of the exact recording and version — original, remix, demo, live, remaster, or cover are never mixed, and disagreements between sources are shown, not smoothed over;
4. listening links on streaming services.

Artist and label dossiers can include profiles, aliases, catalogues, and relationships between artists and labels.

Every fact carries the source and URL where it was found. Nothing is invented: missing data leaves a field empty. The result is equally usable in a terminal and as JSON for other programs.

## Usage

```bash
uyedig --track "Burial - Archangel"
uyedig https://open.spotify.com/track/6LgJvl0Xdtc73RJ1mmpotq
uyedig --album "Burial - Untrue" --sources musicbrainz,itunes --format json
uyedig --album "Burial - Untrue" --sources core --exclude bandcamp
uyedig --artist "Burial"
uyedig --label Warp
uyedig sources
uyedig runs --failed
```

A text query must state `--track`, `--album`, `--artist`, or `--label`; a track or album is written `Artist - Title`, an artist or label by its name; a URL implies its kind. Artists and labels are looked up by the sources that support them (`uyedig sources` lists each source's kinds); a query of a kind no selected source supports ends with an `unsupported` error and exit code 3. `--sources` and `--exclude` take source and group names (`core`, `shops`, `press`, `catalogues`, `radio`, `streaming`, `samples`), or `all` for every source. Without `--sources`, a lookup uses `UYEDIG_DEFAULT_SOURCES`, which defaults to 21 sources. `uyedig sources` shows configured API or HTML access, including ordered HTML transports and the headed, hidden, or headless mode of Patchright and Nodriver (`headless → headed` when a challenged headless page is retried in a window). `--isrc CODE` gives the track's ISRC, which MusicBrainz and Spotify use to find it. Hints tell same-named records and artists apart without excluding any match: `--year` and `--label-name` for an album or track; `--catno`, `--barcode`, `--release-type album|ep|single|compilation`, `--country`, and `--medium` (such as `Vinyl`) for an album; `--on-album` and `--duration` (seconds, `M:SS`, or `H:MM:SS`) for a track; `--release` (a release of theirs) for an artist. A URL that does not show its kind needs the kind option as well. `--facets` limits the lookup to kinds of facts (`identity`, `links`, `previews`, `tags`, `credits`, `texts`, `relations`, `metrics`, `artwork`): only sources that contribute them run, and the dossier keeps only them. `--artwork-min-size PIXELS` asks each source for the smallest image rendition at least that large and drops images of a known smaller size. Other options: `--exclude`, `--format pretty|json|markdown`, `--no-cache`, `--timeout`, `--config`, `--verbose` (or `--debug`) for diagnostic stderr logs. Normal runs print the dossier and its error summary without logs, except the prompt to solve a challenge in a visible browser window. Exit codes: 0 found, 1 unexpected error, 2 usage or configuration error, 3 nothing matched.

`blocked` errors show the source's access configuration for that lookup in terminal and Markdown tables, and as structured data in JSON.

Every `lookup` and `sources` call is journaled in the user log directory: one JSON Lines file of trace events per run (HTTP requests, every comparison with its scores and failed checks, search picks, each source's outcome, the merge's verdicts) and a summary line per run. `uyedig runs` lists runs (`--failed`, `--no-match`, `--source`, `--kind`, `--query`), and `uyedig runs ID` shows one run's timeline; see [the run journal](https://uye-ltd.github.io/uyedig/runs/). `UYEDIG_RUNS__ENABLED=false` turns it off.

```python
import asyncio

from uyedig import EntityKind, LookupConfig, lookup, parse_query

dossier = asyncio.run(
    lookup(parse_query("Burial - Archangel", kind=EntityKind.TRACK), LookupConfig())
)
print(dossier.model_dump_json(indent=2))
```

An application that looks up many records keeps one `Uyedig` client, which shares the cache, rate limits, and browsers across concurrent lookups, and asks for facets with a `Request`. A query can also carry hints, such as the year, label, or album, that tell same-named records and artists apart. See [Requests](https://uye-ltd.github.io/uyedig/requests/). Source errors can include the response status and a UTC retry deadline when the client has that information.

Use `same_numbered_album_title()` to compare numbered album titles such as
`Vol. 1` and `Vol. I`. It checks the series, number, and version.

Batch applications can save each finished adapter result and resume work with
`Uyedig.lookup(resume=..., on_checkpoint=...)`. See [Resuming a lookup](https://uye-ltd.github.io/uyedig/requests/#resuming-a-lookup).

Use `Uyedig.release_tracklist()` to list tracks on a specific MusicBrainz or
Discogs release, and `Uyedig.work_performances()` to list performances by
MusicBrainz Work ID. Both calls accept a result limit and return provenance and
source diagnostics. [Catalog transitions](https://uye-ltd.github.io/uyedig/requests/#catalog-transitions)

## Installation

uyedig is installed from GitHub, for example `pip install 'uyedig[cli] @ git+https://github.com/uye-ltd/uyedig'`.

| Install | Adds |
|---------|------|
| `uyedig` | The library: Pydantic, httpx, selectolax |
| `uyedig[logs]` | `uyedig.logs`: `LogSettings`, `setup_logging()`, and the run journal (structlog) |
| `uyedig[cli]` | The `uyedig` command (Typer, Pydantic Settings, rich, platformdirs) and `logs` |
| `uyedig[stealth]` | curl_cffi browser TLS impersonation for pages behind bot protection |
| `uyedig[browser]` or `uyedig[patchright]` | Patchright Chromium HTML transport (`patchright install chromium`) |
| `uyedig[nodriver]` | Nodriver Chrome HTML transport (install Chrome separately) |

For server-side HTML browsing, install `uyedig[cli]` and select
`UYEDIG_HTTP__BROWSER_BACKEND=trawl` for native TRAWL or
`UYEDIG_HTTP__BROWSER_BACKEND=flaresolverr` for the compatible API.
See the [server setup](https://uye-ltd.github.io/uyedig/sources/#trawl-in-compose).
Each version tag is also published as a public CLI-only container image,
`ghcr.io/uye-ltd/uyedig:vX.Y.Z`, for `linux/amd64` and `linux/arm64`; the
Compose stack installs, upgrades, and rolls it back by image tag without a
GHCR login.

## Sources

The Kinds column shows which queries each adapter accepts. Some shop adapters contribute album-level facts to a track query. See the [sources guide](https://uye-ltd.github.io/uyedig/sources/) and the [output guide](https://uye-ltd.github.io/uyedig/output/).

The JSON dossier includes [source scores and ranks](https://uye-ltd.github.io/uyedig/output/#facts) for ListenBrainz
and Last.fm similarity relations.

### Tier 1: identity and links

| Source | Kinds | Status | Contributes | Caveats |
|--------|-------|--------|-------------|---------|
| MusicBrainz | track, album, artist, label | implemented | identity, ISRCs, labels, credits, tags and genres, members and associated artists, covers, remixes, samples, appearances on releases and compilations, streaming links, Discogs and Wikidata IDs; for artists and labels: identity, tags, aliases, labels, releases, owners and imprints, related artists, links; resolves MusicBrainz URLs, and Spotify URLs when Spotify has no credentials | the only identity-pass source; the public server is often busy (retried) |
| iTunes Search | track, album | implemented | Apple Music links and previews, release date, genre; resolves Apple Music URLs | about 20 requests a minute |
| Deezer | track, album | implemented, default | Deezer links with a 30-second preview, plus ISRC, barcode, label, release date, and genres from the API; resolves Deezer URLs | the API is asked first with the honest User-Agent; a failed step falls back to the HTML pages, which Akamai can block on some networks |
| Odesli (song.link) | track, album | implemented | links on every platform Odesli matches, with the title and ISRC or UPC; resolves streaming URLs | no public API since 2026-07-31: reads the song.link page of a streaming link from the query or an earlier source (MusicBrainz, iTunes, Deezer), else `not_found` |

### Tier 2: enrichment

| Source | Kinds | Status | Contributes | Caveats |
|--------|-------|--------|-------------|---------|
| Discogs | track, album, artist, label | implemented; search needs `sources.discogs.token` | tracks and albums: genres, styles, credits, notes, labels, barcodes, versions, compilations; artists and labels: profiles, links, aliases, members, groups, label hierarchy, and discographies; resolves Discogs URLs | without a token reads by ID from the query or MusicBrainz (25 requests a minute); sends httpx's User-Agent because Discogs refuses uyedig's |
| Bandcamp | track, album, artist, label | implemented | tracks and albums have tags, notes, credits, fan comments, recommendations, label, label releases, and track previews. Artists and labels have profiles, locations, account links, and catalogues. Resolves Bandcamp release and account URLs | scraped pages; a track found on another artist's album contributes only its identity, links and own notes; the stream URL expires about 24 hours after the fetch (pages are cached 12 hours) |
| Last.fm | track, album, artist | implemented, opt-in, needs `sources.lastfm.api_key` | tracks, albums, and artists: weighted tags, wiki texts, similar tracks and artists, listener and scrobble counts for artists, and resolution of Last.fm artist URLs | `skipped` without the key |
| Wikipedia/Wikidata | track, album, artist, label | implemented | tracks and albums: genres, credits, labels, date, album relations, and review scores; artists and labels: genres, artist memberships and record labels, and label hierarchy; all kinds: article leads and selected sections | section headings recognised in en, ru, ja, de, fr; other languages give the lead |
| ListenBrainz | track, album | implemented | listen and listener counts, similar recordings and artists, LB Radio recordings by similar artists, CritiqueBrainz reviews | needs MusicBrainz IDs from the identity pass |
| SecondHandSongs | track | implemented | first release date, writers, covers, the original of a cover, adaptations | songs only; about 10–20 requests a minute without `sources.secondhandsongs.api_key` |
| KEXP | track, album | implemented | the latest 25 plays as broadcasts with programs and hosts, host comments | |
| NTS | track | implemented, default | episode broadcasts, neighbouring tracks, episode genres marked as context | searches the current JSON track index; at most 10 matching episodes |
| WFMU | track | implemented, default | playlist broadcasts and DJ comments | searches the artist browser because the basic and advanced searches are unavailable; at most 10 recent matching playlists |
| Spotify | track, album | implemented, needs `sources.spotify.client_id` and `sources.spotify.client_secret` | links, ISRC or barcode, ℗ and © lines; label, popularity, and previews when Spotify gives them; resolves Spotify URLs | `skipped` without credentials; development-mode apps get no label, popularity, or previews; no audio features |
| YouTube | track, album | implemented, needs `sources.youtube.api_key` | links to uploads of the record only, official channels first | about 100 lookups a day on the free quota |
| Beatport | track, album | implemented, opt-in | tempo, key, genre and sub-genre, mix name as the version, ISRC, label and catalog number, remixers, DJ charts that list the track; resolves Beatport URLs | Cloudflare: passes in masked headless Nodriver or Patchright, else `blocked`; the only sanctioned route is the API with approved partner credentials, which uyedig lacks, and its terms forbid scraping |
| Hard Wax | track, album | implemented, default | one-line shop text, store section as genre, label and catalog number, the release a track is on; resolves Hard Wax product pages | searched through the shop's JSON feed |
| Soundohm | album | implemented, default | full shop text (often the label's press release), genre, label, catalog number, year; resolves Soundohm product pages | product pages list no tracks |
| Juno | track, album | implemented, opt-in | shop review, genre and Juno tags, label and catalog number, release date, the release a track is on; resolves Juno product pages | Cloudflare: passes through curl_cffi impersonation (`stealth` extra) or a masked headless browser, else `blocked`; built on pages saved from a browser |
| Forced Exposure | album | implemented, opt-in | label copy, genre, release date, label, catalog number, related releases | curl_cffi impersonation first, then Patchright and Nodriver; release parsing through impersonation is checked on a live release page |
| Bleep | track, album | implemented, opt-in | editorial description, genres, release date, label, catalog number, tracklist | AWS WAF: needs a masked headless Patchright or Nodriver; httpx and curl_cffi are challenged |
| Phonica | track, album | implemented, opt-in | shop description, genres, release details | masked headless Patchright only (Nodriver cannot send POST); search title and artist separately through a browser session |
| Boomkat | album | implemented, opt-in | editorial description and genres | Patchright, then Nodriver, hidden by default; curl_cffi impersonation and masked headless browsers also pass |
| Norman Records | album | implemented, opt-in | release identity and genres from a product URL | Nodriver, then Patchright, hidden by default; curl_cffi impersonation and masked headless browsers also pass; text search is unavailable |
| SoundCloud | track, album | implemented, default, needs `sources.soundcloud.client_id` | uploader descriptions, genre and tags, plays, likes and reposts, notable reposting accounts, uploads absent elsewhere (edits, bootlegs) as other versions; resolves SoundCloud URLs | no new API apps: the web client's ID changes now and then and must be replaced by hand |
| Genius | track | implemented, default, needs `sources.genius.token` | song description, annotations, credits, song relations, full lyrics when available | API facts remain when the HTML page is blocked; the page passes through curl_cffi impersonation |
| AllMusic | track, album | experimental, opt-in | review, rating, critic, styles, moods, themes, credits; similar albums when available | The *OK Computer* search and album page were live-verified through a persistent Patchright profile; curl_cffi impersonation and masked headless browsers pass; plain httpx is blocked |
| Rate Your Music | track, album | experimental, opt-in | primary and secondary genres, descriptors, user rating and vote count, chart positions, up to ten visible full user reviews | requires express permission for automated access and the `browser` extra; live page parsing is unverified because RYM's Cloudflare refuses this network (`Cloudflare HTTP 403` after a solved check) |
| WhoSampled | track | implemented, opt-in | samples, covers and remixes; sample element and positions where shown | direct recording pages through hidden Patchright (`browser` extra); the site's search path is excluded by robots.txt; passes only hidden with `http.browser_auto_solve` and intermittently, blocked after repeated lookups |
| 1001Tracklists | track | implemented, opt-in | DJ sets containing a track, supporting DJs, adjacent tracks | public track search; hidden Patchright (`browser` extra), then hidden Nodriver for pages; the site serves its pages only to a profile that has run its JavaScript check once in a window (`--headed`); until then the source reports the site's captcha page as `blocked`; at most five verified sets; its own timeout is 360 s for the default request rate |
| Album of the Year | track, album | implemented, opt-in | critic scores, user score, genres, links to critic reviews; for a track, the single or release whose tracklist lists it | Cloudflare: hidden Nodriver, then Patchright, by default, which `http.browser_auto_solve` can click; passes intermittently; direct requests are `blocked` |
| Pitchfork | track, album | implemented, default | full accessible review text, author, and score when present | reads review links from earlier sources, else searches the site's server-rendered search page by name |
| The Quietus | track, album | implemented, default | full accessible review text and author | reads review links from earlier sources, else queries the Algolia search backend the publication's pages configure |
| Resident Advisor | track, album | implemented, default | full review text and associated artist and label biographies | finds reviews by GraphQL search or earlier review links; RA discontinued DJ charts |

Names written in a non-Latin script are compared as written: a store that lists "Кино" as "Kino" is reported as `no_match`.

### Deferred

Rate Your Music: the adapter exists but its parser has been checked only on synthetic pages, because RYM's Cloudflare refuses this network on every transport, hidden and auto-solved included. 1001Tracklists still ends `blocked` on a fresh profile (a captcha page) and passes hidden once a profile has visited the site in a window (`--headed`). Without a proxy, an unattended run with no window and nobody solving anything reaches Deezer, AllMusic, Boomkat, Genius, Juno, Norman Records, Forced Exposure, Bleep, Phonica, and Beatport; Album of the Year and WhoSampled pass only hidden with `http.browser_auto_solve`, and not on every lookup. Headless Patchright and Nodriver present the identity of a windowed session instead of `HeadlessChrome` by default (`UYEDIG_HTTP__BROWSER_MASK_HEADLESS`); without that mask they fail Cloudflare. See the Proxies section of `docs/sources.md`.

Never used: Juno Download (shut down), Every Noise at Once, direct Metacritic scraping (Metacritic scores come from Wikipedia), Spotify audio features.

## Configuration

The library takes settings as arguments and never reads the environment. The `uyedig` command loads `uyedig.cli.settings.Settings` from flags, `UYEDIG_*` environment variables, `.env`, and a TOML file (`--config`, `UYEDIG_CONFIG_FILE`, or `config.toml` in the user configuration directory), in that order of precedence; sections are nested with `__` (for example `UYEDIG_SOURCES__LASTFM__API_KEY=…`) or TOML tables (`[sources.lastfm]`). The command caches responses in the user cache directory. Requests use the proxy from the environment (`HTTPS_PROXY`, `NO_PROXY`); `UYEDIG_HTTP__PROXY` or `UYEDIG_SOURCES__<SOURCE>__PROXY` set `direct` or another proxy, for example `UYEDIG_SOURCES__DEEZER__PROXY=direct` when a site refuses the proxy's address. For HTML requests, each source has an ordered `html_transports` list in code, overridable by a TOML array or `UYEDIG_SOURCES__<SOURCE>__HTML_TRANSPORTS` JSON array. `UYEDIG_HTTP__BROWSER_HEADLESS=false` shows the browser globally, and with `UYEDIG_HTTP__BROWSER_HIDDEN=true` runs it out of sight without asking for a manual solve; `UYEDIG_SOURCES__<SOURCE>__BROWSER_HEADLESS` and `__BROWSER_HIDDEN` set a source's mode. `UYEDIG_HTTP__PATCHRIGHT_CHANNEL=chrome` selects installed Chrome instead of the bundled Chromium, the tested channel. `UYEDIG_HTTP__BROWSER_WINDOW_SIZE` and `UYEDIG_HTTP__BROWSER_ARGS` set the window size and the extra Chromium switches of both browsers. The command keeps each browser's profile in `profiles/<transport>` in the user data directory; `UYEDIG_HTTP__PATCHRIGHT_PROFILE_DIR` or `UYEDIG_HTTP__NODRIVER_PROFILE_DIR` names another directory; never use your regular Chrome profile. Hidden Nodriver always uses a temporary profile, because Chrome refuses hidden targets on a reused one. `UYEDIG_HTTP__BROWSER_CHALLENGE_WAIT` (default 10) is how long the browser transports of one request wait together for a challenge or required page state; a static Cloudflare challenge ends the wait early. `UYEDIG_HTTP__BROWSER_AUTO_SOLVE=true` clicks the checkbox of a Cloudflare challenge in a hidden or headed browser, with `UYEDIG_HTTP__BROWSER_SOLVE_WAIT` (default 20) as the wait. A client shares one browser per transport among the sources of its lookups; the command runs one lookup per client. A challenged headless page is retried once in a visible browser, which then serves until the client closes. In a visible browser, a challenged page is brought to the front, one at a time, and waits `UYEDIG_HTTP__HEADED_CHALLENGE_WAIT` seconds (default 60) for a manual solve. A source with its own proxy route gets a sibling persistent profile such as `<dir>-direct`. `UYEDIG_HTTP__HEADED_FALLBACK=false` turns this off. On one lookup, `--headless`, `--hidden`, or `--headed` overrides all source modes, and `--html-transport browser,nodriver` sets the exact HTML transport order without changing saved settings. See `.env.example` and the generated configuration page in the documentation.

### Credentials

Sources without their credential are `skipped` (or, where noted, work with less); `uyedig sources` shows which are missing. Put the values in `.env` or the environment; never commit them.

| Setting | Source | Needed |
|---------|--------|--------|
| `UYEDIG_SOURCES__DISCOGS__TOKEN` | Discogs | for search and compilations; direct URLs and IDs from MusicBrainz work without a token |
| `UYEDIG_SOURCES__LASTFM__API_KEY` | Last.fm | when Last.fm is selected |
| `UYEDIG_SOURCES__SECONDHANDSONGS__API_KEY` | SecondHandSongs | optional; raises the request limit |
| `UYEDIG_SOURCES__SPOTIFY__CLIENT_ID`, `UYEDIG_SOURCES__SPOTIFY__CLIENT_SECRET` | Spotify | for every lookup |
| `UYEDIG_SOURCES__YOUTUBE__API_KEY` | YouTube | for every lookup |
| `UYEDIG_SOURCES__SOUNDCLOUD__CLIENT_ID` | SoundCloud | for every lookup |
| `UYEDIG_SOURCES__GENIUS__TOKEN` | Genius | for every lookup |

**Discogs token.** Sign in at discogs.com, open [Settings → Developers](https://www.discogs.com/settings/developers), and press **Generate new token**. Copy the personal access token into `UYEDIG_SOURCES__DISCOGS__TOKEN`.

**Last.fm API key.** Sign in at last.fm and fill in [Create API account](https://www.last.fm/api/account/create) (application name and description; the callback URL may stay empty). Copy the **API key** into `UYEDIG_SOURCES__LASTFM__API_KEY`; the shared secret is not used.

**SecondHandSongs API key.** Optional. Request one as described on the [SecondHandSongs API page](https://secondhandsongs.com/page/API) and put it into `UYEDIG_SOURCES__SECONDHANDSONGS__API_KEY`.

**Spotify client ID and secret.** Sign in at the [Spotify developer dashboard](https://developer.spotify.com/dashboard) and press **Create app**: any name and description, any redirect URI (for example `http://127.0.0.1:8888/callback`), and **Web API** checked. In the app's **Settings**, copy **Client ID** and **Client secret** into `UYEDIG_SOURCES__SPOTIFY__CLIENT_ID` and `UYEDIG_SOURCES__SPOTIFY__CLIENT_SECRET`.

**YouTube Data API key.** In the [Google Cloud console](https://console.cloud.google.com/), create a project, open **APIs & Services → Library**, and enable **YouTube Data API v3**. Then **APIs & Services → Credentials → Create credentials → API key**; restricting the key to YouTube Data API v3 is advised. Put it into `UYEDIG_SOURCES__YOUTUBE__API_KEY`. The free quota of 10,000 units a day allows about 100 lookups (100 units a search).

**SoundCloud client ID.** SoundCloud registers no new API apps. The client ID of an app registered earlier (soundcloud.com/you/apps) works and does not change. Otherwise copy the ID of SoundCloud's web client by hand: open soundcloud.com with the browser's developer tools on the **Network** tab, filter for `api-v2`, and copy the `client_id` parameter (32 characters) of any request to `api-v2.soundcloud.com` into `UYEDIG_SOURCES__SOUNDCLOUD__CLIENT_ID`. Using the web client's ID is unofficial, and SoundCloud changes it now and then: when uyedig reports "is sources.soundcloud.client_id stale?", copy it again.

**Genius token.** Sign in at [Genius API Clients](https://genius.com/api-clients), create an API client, open its details, and copy the client access token into `UYEDIG_SOURCES__GENIUS__TOKEN`.

## Development

Requires Python 3.14+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --all-groups --locked
uv run pre-commit install

uv run poe check       # format check, lint, import contracts, type check, tests with coverage
uv run poe fmt
uv run poe quick       # lint, import contracts, type check
uv run poe test-fast
uv run poe test-live   # opt-in lookups of real tracks against the live sources (tests/integration), keys from .env
uv run poe docs
uv run poe audit
uv build
uv run --group docs properdocs build --strict
```

Contribution rules (checks, dependencies, settings, docstrings, commits and versioning) are in [`CONTRIBUTING.md`](https://github.com/uye-ltd/uyedig/blob/main/CONTRIBUTING.md); instructions for coding agents in [`AGENTS.md`](https://github.com/uye-ltd/uyedig/blob/main/AGENTS.md); layers and import rules in [the architecture guide](https://uye-ltd.github.io/uyedig/architecture/).

## Project Structure

```
src/
└── uyedig/
    ├── __init__.py          # public API (__all__), NullHandler
    ├── py.typed             # PEP 561 marker
    ├── main.py              # uyedig console script; reports a missing cli extra
    ├── cli/                 # uyedig[cli]: Typer app, UYEDIG_* settings, rendering
    ├── logs/                # uyedig[logs]: LogSettings, setup_logging(), run_journal()
    ├── sources/             # adapters, HTTP stack, lookup()
    │   ├── adapters/        # one package per source: models, parsers, adapter
    │   └── _http/           # rate limits, retries, cache, escalation transports
    └── core/                # models, matching, orchestrator, errors (Pydantic only)
tests/                       # mirrors the package; network is disabled
├── fixtures/<source>/       # recorded responses, one file per source and scenario
├── integration/             # live lookups, collected only with --live (poe test-live)
scripts/record_fixtures.py   # re-records the fixtures from the live sources
scripts/probe_access.py      # what pages see of each transport, and which protected sources it passes
```

## CI/CD

`.github/workflows/ci.yml` runs format, lint, import contracts and strict mypy; tests on Ubuntu with a 95% branch coverage gate; tests against the lowest allowed direct dependencies with the `cli`, `stealth`, `browser`, and development-group dependencies (Nodriver included); a package build with a wheel smoke test, a strict docs build, and `pip-audit` over the dependencies the package installs (`poe audit`). `.github/workflows/release.yml` builds on version tags, publishes the `ghcr.io/uye-ltd/uyedig:vX.Y.Z` container image for `linux/amd64` and `linux/arm64` after verifying the CLI on both platforms, and deploys the docs to GitHub Pages; a manual `workflow_dispatch` run builds and verifies the image without publishing. `.github/workflows/audit.yml` runs weekly and on demand: `pip-audit` over all dependency groups (`poe audit-all`) and trivy on the repository, so an advisory in a development dependency does not block a release. `.github/workflows/macos.yml` runs the tests on macOS on pushes to `main`, weekly, and on demand; it does not block pull requests or releases.

## Author

Igor Lashkov — rwrotson@yandex.ru
