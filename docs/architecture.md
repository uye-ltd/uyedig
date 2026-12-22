# Architecture

The core models a query and its dossier, matches and merges facts, and runs adapters; it knows nothing about HTTP, web services, settings loading, logging setup, or the command line. `sources` implements one adapter package per source, the service catalogue, per-source settings, and the HTTP stack on top of the core. Each outer layer adds one application concern, and its third-party packages come from an optional extra.

## Layers

Layers are listed from top to bottom. A layer may import any layer below it and never one above it. `logs` and `sources` are independent siblings.

| Layer | Location | Responsibility | Third-party packages | Install |
| --- | --- | --- | --- | --- |
| Entry point | `uyedig/main.py` | `uyedig` console script; reports a missing `cli` extra | — | base |
| CLI | `uyedig/cli/` | Composition root: loads `UYEDIG_*` settings, sets up logging, calls the library, renders output, maps errors to exit codes | Pydantic Settings, Typer, rich, platformdirs | `uyedig[cli]` |
| Logging setup | `uyedig/logs/` | `LogSettings`, the opt-in `setup_logging()`, and the run journal (`run_journal()`) for applications | structlog | `uyedig[logs]` |
| Sources | `uyedig/sources/` | Adapter packages and their registry, per-source settings (`LookupConfig`), service catalogue and URL queries (`parse_query`), HTTP stack (rate limits, retries, cache, escalation), the `Uyedig` client and `lookup()` | httpx, selectolax; curl_cffi, Patchright, Nodriver | base; `uyedig[stealth]`, `uyedig[browser]`, `uyedig[nodriver]` |
| Core | `uyedig/core/` | Models, text queries and generic URL rules, normalization, matching, merge, adapter protocol, orchestrator, requests and trimming to them, adapter deadline, trace events, `UyedigError` hierarchy | Pydantic | base |

`uyedig/__init__.py` re-exports the supported names with `__all__` and attaches a `NullHandler` to the `uyedig` logger. `uyedig.logs` raises a `ModuleNotFoundError` that names the `logs` extra when structlog is missing.

## Import rules

import-linter enforces the rules marked *contract* with `uv run poe lint-imports`; the contracts are in `pyproject.toml` and named after the rule. Other rules are checked by Ruff or in review.

### R1. Layer order (contract)

`main → cli → (logs | sources) → core`. A layer imports only layers below it; `logs` and `sources` never import each other.

### R2. API surfaces

- `uyedig` (`uyedig/__init__.py`, `__all__`) is the public API covered by semantic versioning.
- The `uyedig.core` package (`core/__init__.py`, `__all__`) is the core's surface for the library's own outer code. It is a superset of what `uyedig` re-exports.
- All other modules are internal.

### R3. Who imports what (contract)

| Importer | May import | Must not import |
| --- | --- | --- |
| `main` | `uyedig.cli.app`, lazily inside `main()`; stdlib | other `uyedig` modules |
| `cli` | `uyedig` public names, `uyedig.logs`, `uyedig.cli.*` | `uyedig.core`, `uyedig.sources` |
| `logs` | `uyedig` public names, `uyedig.logs.*` | `uyedig.core`, `uyedig.sources` |
| `sources` | the `uyedig.core` package, `uyedig.sources.*` within R4 | `uyedig.core.<module>` |
| `core` | `uyedig.core.*` within R5 | any other `uyedig` layer |

### R4. Inside `sources` (contract)

From top to bottom:

```
uyedig.sources.lookup                  `lookup()` with a client for one call; `describe_sources()`
uyedig.sources.client                  `Uyedig`: shared HTTP resources, adapters built and run per lookup
uyedig.sources.registry                `ADAPTERS` in resolver order and `build_adapters`
uyedig.sources.adapters                one package per source
uyedig.sources._search                 search keys, search hits, `SearchPageAdapter`, `ReviewAdapter`, `track_on_release`
uyedig.sources._adapter | _html        `HttpAdapter` and its default `resolves()` | HTML and JSON-LD helpers
uyedig.sources.services                service catalogue: hosts and URL rules; URL queries and `parse_query`
uyedig.sources._http                   `HttpClient`, built from the resolved `ClientSettings` of its source
uyedig.sources.config                  `LookupConfig`; one settings class per source holding its defaults
```

Each source has one settings class in `config` (rate, timeout, HTML transports, browser mode, credentials) and one field in `PerSourceSettings`; `tests/sources/test_registry.py` checks that the fields and `ADAPTERS` name the same sources. `LookupConfig.client_settings(name)` resolves a source's settings over the shared `http` and `cache` sections for its `HttpClient`.

Every adapter is a package `uyedig.sources.adapters.<name>`, named after its source, with the modules `adapter` (the adapter class and its requests), `parse` (pure functions from responses to facts), and optionally `models` (Pydantic models of JSON responses), layered in that order (contract "R4: adapter package modules"). Its tests live in `tests/sources/adapters/<name>/` and its recorded responses in `tests/fixtures/<name>/`.

Every adapter declares `service`: the name of the catalogue service whose pages it reads, or `None`. The default `resolves()` takes a query URL of that service; adapters that resolve by recognized identifiers override it. The core knows no services: it matches a URL against rules it is given (`recognize_url`) and parses text queries (`text_query`).

Adapters are independent (contract "R4: adapters are independent"): they never import each other, and data found by one adapter reaches another only through `LookupContext`. A helper needed by two adapters moves down into `_search`, `_adapter`, `services`, `_html`, or `_http`.

Inside `uyedig.sources._http` (contract "R4: HTTP stack modules"), from top to bottom:

```
client
ladder
sessions
impersonate | browser | nodriver | flaresolverr | trawl | plain | cache
remote
challenge | closing | launch | profiles | ratelimit | retry | messages | solve | identity
```

`client` builds requests and owns the cache, tracing, status checks, and the per-transport retries and rate limit; `ladder` owns the transports and the climb to the next one when a page is refused.

### R5. Inside `core` (contract)

From top to bottom:

```
orchestrator | select
request
adapter | merge
matching
versions
normalize
models
query
errors | events | deadline
```

`events` holds `TraceEvent`, `trace()`, and `trace_scope()`, which every other core module may use. An event name is a `TraceEvent` member; a new event is added to the enum and to the table in `docs/runs.md`. `deadline` holds the adapter time budget that the orchestrator sets and adapters read or pause. `request` defines what an application asks for; `select` trims a merged dossier to it.

Document changes to this order here and record the rationale in the handoff for the change.

### R6. Third-party packages (contract)

| Package | Allowed only in |
| --- | --- |
| pydantic | every layer |
| httpx, selectolax | `uyedig.sources` |
| curl_cffi | `uyedig.sources._http.impersonate` |
| patchright | `uyedig.sources._http.browser` |
| nodriver | `uyedig.sources._http.nodriver` |
| structlog | `uyedig.logs` |
| pydantic_settings, platformdirs | `uyedig.cli.settings` |
| typer | `uyedig.cli` |
| rich | `uyedig.cli.render`, `uyedig.cli.render_runs` |

Transitive dependencies (anyio, h2, httpcore, click, and others) are never imported directly; add a package as a direct dependency before importing it.

### R7. Lazy optional imports

curl_cffi, Patchright, and Nodriver are imported inside the function that needs them; a missing package raises `ConfigurationError` naming the extra. Type-only references go under `if TYPE_CHECKING:`. `import uyedig` does not load structlog, Pydantic Settings, Typer, rich, platformdirs, curl_cffi, Patchright, or Nodriver; `tests/test_package.py` checks this in a fresh interpreter. `uyedig` imports `uyedig.sources` on first use of one of its names (`lookup`, `LookupConfig`, …), because httpx loads rich and click at import time whenever they are installed.

### R8. Style (Ruff and review)

- Absolute `uyedig.` imports. Relative imports only in `__init__.py` re-exports of sibling modules (`from .module import Name`, never `..`).
- Every re-exporting `__init__.py` defines `__all__`; no `import *`.
- Import names (`from uyedig.core import Dossier`), except stdlib and third-party packages conventionally used as namespaces (`import asyncio`, `import httpx`).
- A module or package whose name starts with `_` is imported only from its parent package and that package's subpackages.
- Import order: stdlib, third-party, first-party.
- Every package with more than one module has a layers contract, so imports cannot form cycles. The contract is exhaustive: a new module is added to its layers.

### R9. Code outside the package

Tests may import internal modules to test them. CLI tests go through
`uyedig.cli.app`. Scripts in `docs/` import only `uyedig` and
`uyedig.cli.settings`. Development scripts in `scripts/` use
`uyedig` and `uyedig.sources`. The lookup matrix also uses
`uyedig.cli.settings.load_settings()` to load operator credentials and
settings the same way as the CLI.

## Lookup flow

1. A `Uyedig` client (`sources/client.py`) opens the cache, the per-host rate limiters, and the shared browser sessions for its whole life; `uyedig.lookup(request, config)` opens one for a single call. For each lookup, `registry.build_adapters` constructs every adapter of `ADAPTERS` with its settings section; each builds its `HttpClient` from `LookupConfig.client_settings(name)` on first use.
2. A query is one of `TrackQuery`, `AlbumQuery`, `ArtistQuery`, `LabelQuery`, or `UnresolvedQuery` (a URL whose kind only a resolver finds), told apart by `kind`. The orchestrator (`core/orchestrator.py`) selects adapters from `include`, `exclude`, the default set, the record kind of the query, and the request's facets (see [Requests](requests.md)); disabled ones and those that do not look up the query's kind produce no error, adapters without a key or extra are `skipped`, and when no selected adapter looks up the query's kind the dossier has one `unsupported` error.
3. For a URL query, the first adapter whose `resolves()` accepts it and that has a lookup for the query's kind (`unresolved` when the URL does not reveal it) runs alone and its candidate becomes the reference; a URL whose kind only a request reveals becomes the typed query of the kind it found (`with_kind`).
4. The remaining adapters run pass by pass (`identity`, `enrich`, `links`), concurrently within a pass up to `concurrency`, each under its time budget (`core/deadline.py`): the source's `timeout`, else `adapter_timeout`. An adapter's main requests find and read the record; the rest run through `HttpAdapter.secondary()`, whose failures go to the partial's `errors` and which ends shortly before the budget, so the adapter still returns what it found. Each pass receives a `LookupContext` with the identity, links, and review links of a merge of the earlier passes. The context's query is promoted to the kind known so far (the query's, else the merged identity's), and `Lookups.bind` picks the slot typed by that query; an adapter without that slot sits the pass out.
5. `merge` passes every partial through the matching gate: tracks and albums compare by `RecordKey` (a candidate of another version becomes an `other_version` relation and a `version` discrepancy), artists and labels by `NameKey` (shared identifiers, else the name); an unrelated candidate, or one of another family, is a `no_match` error. The `Hints` of a track or album query travel in the `RecordKey` a source searches for; `hint_rank` orders the search results that match and never changes a verdict. An album title matches with or without a trailing `EP`, `Single`, or `Mixtape`; `match_rank` prefers the same wording after the hints. The identity is a `RecordIdentity`, `ArtistIdentity`, or `LabelIdentity` by the kind found. The result is the `Dossier`; a `blocked` error gets the adapter's access description, and `select.trim` keeps only the requested facts.

Each step emits `TraceEvent` events through `trace()`; the run journal (`uyedig.logs.run_journal`) records them.

## Adding a source

1. A settings class in `sources/config.py` with the source's defaults (rate, HTML transports, browser mode, credentials) and a field in `PerSourceSettings`.
2. A package `sources/adapters/<name>/` with `adapter`, `parse`, and optionally `models`; the adapter declares `name`, `group`, `pass_`, `service`, and `requires`, and returns from `lookups` one lookup per record kind it supports (`track`, `album`, `artist`, `label`, and `unresolved` for a query whose kind it can find itself), each typed by its query; an unset slot means the source does not look that kind up. Requests the record can do without go through `secondary()`; when nothing was found because they failed, raise the first failure instead of `NotFoundError`. An HTML source that searches and reads one page builds on `SearchPageAdapter`, whose default slots share one search; a publication whose reviews are linked or searched by name builds on `ReviewAdapter`.
3. The service's hosts and URL rules in `sources/services.py` when the adapter reads its own pages.
4. An entry in `ADAPTERS` (`sources/registry.py`), in resolver order.
5. Recorded responses in `tests/fixtures/<name>/`, tests in `tests/sources/adapters/<name>/`, a line per setting in `.env.example`, a credentials section in README when it needs one, and the source in `docs/sources.md` and the README tables.

## Public API

Everything listed in `uyedig.__all__` is public and follows semantic versioning. Other modules can be imported but are not covered by compatibility guarantees, except `uyedig.logs`, which applications use for setup. The `uyedig` command and its `UYEDIG_*` variables are a separate interface for end users. A removal or incompatible change to the public API is a breaking change (`feat!:` or a `BREAKING CHANGE:` footer).

## Import-time behaviour

`import uyedig` does not read the environment or `.env`, configure logging or structlog, add handlers outside the `uyedig` logger, import optional dependencies, create HTTP clients, or perform I/O.

## Configuration

The library never reads the environment or `.env`. Only the CLI does, in `uyedig.cli.settings`; another application builds the library's settings objects itself and passes them as arguments.

`uyedig.cli.settings.Settings` is a Pydantic `BaseSettings` with prefix `UYEDIG_` and nested delimiter `__`, built from library models: `log` is `LogSettings` (`UYEDIG_LOG__*`). Only `load_settings()` reads the environment and `.env`; empty values use defaults. The configuration page is generated from `Settings` by `docs/gen_config_page.py`.

## Logging

Library modules log through `logging.getLogger(__name__)`. The `NullHandler` on `uyedig` keeps records silent until the application configures logging, and records then follow the application's levels and handlers.

`uyedig.logs.setup_logging()` is a helper for applications that do not have their own setup:

1. Without arguments it uses the `LogSettings` defaults; it never reads the environment.
2. It creates all handlers first; if one fails, the previous configuration stays in place.
3. It replaces the handlers it created before and keeps all others.
4. It adds a stderr handler (console or JSON) and, when a log directory is set, a rotating JSON file handler.
5. It configures structlog to render through the same stdlib handlers, so structlog and stdlib records share one format.
6. It holds the `httpx`, `httpcore`, `hpack`, and `websockets` loggers at WARNING at every level, because they log request URLs and headers that carry API keys and tokens.

The `uyedig` command calls it with `LogSettings` loaded from `UYEDIG_LOG__*`.

## Errors

| Error | Base classes | Raised when |
| --- | --- | --- |
| `UyedigError` | `Exception` | Base for every expected library failure |
| `InvalidQueryError` | `UyedigError`, `ValueError` | The query cannot be parsed or is inconsistent |
| `InvalidHintError` | `InvalidQueryError` | A hint has a wrong value or does not fit the query's kind; names the hint |
| `ConfigurationError` | `UyedigError` | A setting, credential, or optional dependency required for an operation is missing |
| `SourceError` | `UyedigError` | A source could not answer a request; carries the request URL without secrets |
| `BlockedError` | `SourceError` | Every allowed transport met an anti-bot challenge |
| `RateLimitedError` | `SourceError` | The source kept answering 429 or asked to wait too long |
| `NotFoundError` | `SourceError` | The source has no page for the request (HTTP 404) |

Callers can catch `UyedigError` for all library failures or the built-in base for a specific one. Add a subclass for each new kind of expected failure, also subclassing a built-in exception when callers would reasonably catch it. Unexpected exceptions are not wrapped. A failing adapter does not raise out of a lookup; its failure is recorded in the dossier. An `AdapterError` includes `status` when the source reports one and `retry_at` when a rate limit names or implies a UTC deadline. A failed secondary request (a `SourceError` other than `NotFoundError`, an unreadable body, or no time left) is recorded the same way, and the adapter's other facts are kept.
