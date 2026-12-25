# Changelog

All notable changes to this project will be documented in this file.

## v0.13.0 (2026-12-25)

### Feat

- **http**: send a source's own proxy along to TRAWL (#29)
- **http**: give remote HTML requests their own time limit (#27)

## v0.12.0 (2026-12-24)

### Feat

- **sources**: let sources behind an anti-bot wall use TRAWL's proxy tier

## v0.11.2 (2026-12-23)

### Fix

- **sources**: correct AllMusic song scope and TRAWL header names
- **sources**: skip track lookups in shops that list only albums
- **sources**: search albums without a trailing format word
- **http**: journal requests cancelled by a source timeout
- **sources**: read Discogs index tracks and keep leading zeros of barcodes
- **cli**: print bracketed text literally in terminal output
- **sources**: bound Nodriver commands and close tabs that fail to open
- **logs**: keep journal records with Unicode separators and concurrent pruning
- **cache**: wait for running queries on close and purge expired rows while open

### Refactor

- **sources**: share the review page reader

## v0.11.1 (2026-12-22)

### Fix

- **sources**: keep found facts when an optional request or a close fails
- **http**: wait out short rate limits and keep queueing off the adapter budget
- **sources**: keep error bodies out of the response cache
- **http**: report missing transports instead of failing on an empty ladder

### Refactor

- **sources**: share the review lookup and drop a source name from the HTTP client

### Perf

- **cache**: clean expired responses through an index

## v0.11.0 (2026-12-19)

### Feat

- **matching**: treat a trailing EP, single, or mixtape as optional and search Discogs releases without a master

## v0.10.0 (2026-12-19)

### BREAKING CHANGE

- the distribution, import package, and command are `uyedig`;
`Deadwax` and `DeadwaxError` are `Uyedig` and `UyedigError`; environment
variables use the `UYEDIG_` prefix; the config, cache, data, and log
directories are named `uyedig`; the image is `ghcr.io/uye-ltd/uyedig`.

### Feat

- **artwork**: collect confirmed album covers from catalogues

### Fix

- **http**: classify TRAWL throttling and validate Beatport recovery

### Refactor

- rename deadwax to uyedig and move to uye-ltd

## v0.9.3 (2026-12-18)

### Feat

- **matching**: expose numbered album title comparison

### Fix

- **trawl**: report invalid response fields and status
- **allmusic**: read unlinked compilation credits
- **albumoftheyear**: parse complete album artist credits

## v0.9.2 (2026-12-17)

### Fix

- preserve archive lookup identity and retry Wikidata overloads

## v0.9.1 (2026-12-15)

### Fix

- **http**: reject incomplete archive source responses

## v0.9.0 (2026-12-15)

### Feat

- **lookup**: resume lookups from adapter checkpoints

### Fix

- canonicalize self-released release labels
- **http**: persist source rate-limit windows across clients
- **spotify**: authorize only on response cache misses
- **http**: cache browser responses and recover from Beatport 304s

## v0.8.0 (2026-12-14)

### ⚠ BREAKING CHANGES

- **sources**: the pressreviews source is removed together with its
  settings section and The Wire coverage; name the pitchfork and quietus
  sources instead. Both keep the press group and the default selection,
  which now numbers 21 sources.

### Feat

- **sources**: split press reviews into pitchfork and quietus sources

### Fix

- **deps**: raise the httpx and pydantic floors

## v0.7.0 (2026-12-14)

### Feat

- **sources**: search publication reviews by name
- **sources**: wait out the 1001Tracklists track-page challenge
- **sources**: add explicit TRAWL route policies for HTML sources
- **deploy**: configure TRAWL browser pools and service limits
- **sources**: extend the native TRAWL transport contract
- **sources**: add the native TRAWL HTML transport
- **deploy**: run TRAWL through the compatible API
- **sources**: add request-boundary guards for the lookup matrix
- **deploy**: add Docker image and Compose for FlareSolverr
- add optional FlareSolverr HTML transport

### Fix

- **sources**: use song.link's canonical page URLs
- **sources**: read Beatport's live release payload
- **sources**: let TRAWL tier 1 serve Juno product pages

### Perf

- **sources**: benchmark TRAWL fetch latency

## v0.6.0 (2026-12-11)

### Feat

- **sources**: find various-artists compilations on Discogs and Bandcamp
- **core**: treat VA spellings as one Various Artists credit

### Fix

- **deezer**: request English names with Accept-Language

## v0.5.0 (2026-12-11)

### Feat

- **sources**: keep a source's facts when a secondary request fails and add per-source timeouts
- **cli**: add options for lookup hints
- narrow track and artist lookups with optional hints
- rank album matches by optional release details

### Fix

- report malformed input and source failures instead of crashing or misnaming them
- **http**: keep browser sessions usable after cancellations and crashes
- **http**: cache a block only when every transport met a challenge
- **sources**: search when a known link opens another kind of record
- **musicbrainz**: look up Spotify share links by their canonical URL
- **core**: match collaborators in any credit style and symbol-only names
- install deadwax from GitHub because the PyPI name is taken
- **logs**: keep credentials out of logs and settings errors

### Refactor

- split the transport ladder and the run rendering into modules
- **sources**: move page parsing from adapters to their parse modules
- **sources**: create and close extra HTTP clients in the base adapter

### Perf

- **sources**: skip requests for unwanted facets and share one TLS context

## v0.4.2 (2026-12-10)

### Fix

- **deps**: raise the filelock security floor

## v0.4.1 (2026-12-10)

### Fix

- **discogs**: rank album matches using release metadata

## v0.4.0 (2026-12-08)

### Feat

- **sources**: add a hidden browser mode (`http.browser_hidden`, `lookup --hidden`) that runs Patchright and Nodriver out of sight with no manual challenge prompt
- **sources**: add `http.browser_auto_solve` and `http.browser_solve_wait`: a hidden or headed browser clicks the checkbox of a Cloudflare challenge, at most twice per page; each click is traced as `http.solve`
- **sources**: add browser launch settings for both browsers (`http.browser_window_size`, `http.browser_args`) and `http.proxy_bypass`, a list of hosts every transport reaches without the proxy; httpx and curl_cffi apply it too
- **sources**: request traces record the route each request took and the body of a refusal
- **sources**: add `http.browser_mask_headless`: headless Patchright and Nodriver pages present the identity of a windowed session of the same profile, or their own without the headless tokens, instead of `HeadlessChrome`
- **sources**: a request can pass `required_marker` to `HttpClient.request`/`get`, bytes a usable response must contain, overriding the client spec's marker for that one request; a cached page that lacks the request's marker is fetched again
- **core**: add the `artwork` facet (`Capability.ARTWORK`): `Dossier.artwork` lists `Artwork` images (`kind` `front`, `back`, `artist`, or `other`; `url`; `width` and `height` when known; `thumbnail_url`) from every source that gives one, merged by URL with every source and ordered by kind, scope, and known size
- **core**: add `Request.artwork_min_size` (`lookup --artwork-min-size`): sources with several renditions pick the smallest that reaches it, and the dossier drops images of a known smaller size
- **sources**: MusicBrainz gives the release's front and back covers from the Cover Art Archive (no extra request), iTunes and Deezer the album cover, Bandcamp the release cover and the account photo, Spotify the album cover, and Discogs the release, artist, and label images
- **sources**: Deezer asks its public API first (`api.deezer.com`, keyless, with the honest User-Agent): a Deezer URL or a known link, an ISRC, a barcode, or a plain `"{artist} {title}"` search each read the canonical object by id, and a track answer carries its 30-second preview, filling the declared previews capability

### Fix

- **core**: a label a source names without a catalog number is folded into the entry of the same name that has one, so Proibito is no longer listed twice; with several catalog numbers under one name it stays separate
- **sources**: 1001Tracklists answers a client its JavaScript has not cleared with its home page, on HTTP 206, 401, and 503 alike; the client now recognises that page as the `1001Tracklists captcha` challenge instead of accepting it, and the source reports `blocked` instead of a false pass. The track and set pages also carry a required marker each, so the shells the site serves in between are reported as a missing page state instead of a track with no sets
- **sources**: WhoSampled no longer reports `failed: WhoSampled page names no recording` when a hidden browser's click let the real page arrive after the load wait: the recording page now requires the site footer, so the browser waits while the page is still parsing, and a page that never finishes is a missing page state
- **sources**: a browser no longer reads the page behind a challenge while its document is still parsing when the challenge, or a click on it, used up the load wait: the first document that replaces a challenge gets a fresh `http.timeout` load window, within the adapter timeout. This covers sources without a required marker, such as Album of the Year, AllMusic, Juno, and Genius
- **sources**: a required marker applies only to 2xx responses; a 404 with a marker is `not_found` again instead of a missing page state, and a cached 404 is not fetched again
- **sources**: Forced Exposure release pages parse again: the live title heading carries a hidden `ARTIST: ` prefix that made every release fail the matching gate, and the title search leaves out a trailing parenthetical so a subtitle printed with other punctuation still finds the release
- **sources**: Forced Exposure's and Phonica's flat 403 pages are recognised as `blocked` (`HTTP 403`, `Sucuri 403`) through a per-source refusal marker and escalate to the next transport instead of ending the source as `failed`; they get no headed fallback
- **sources**: ListenBrainz and Hard Wax no longer end a lookup as `timeout` after one stalled connection or one slow endpoint: an httpx request gives up on opening its connection after 5 s instead of the full `http.timeout` (15 s) and retries it, and ListenBrainz sends its independent requests (popularity, similar recordings and artists, LB Radio, CritiqueBrainz reviews) at once instead of one after another
- **sources**: Album of the Year no longer ends `blocked` because its budget ran out before Nodriver: its pages go to hidden Nodriver first, which now gets the whole adapter timeout, then Patchright, instead of httpx, impersonation, Patchright, and Nodriver (`sources.albumoftheyear.html_transports`, now `nodriver,browser`); httpx and impersonation always met its Cloudflare challenge

### Behaviour changes

- **sources**: Last.fm left the default source set because its API is now paid; select it with `--sources lastfm` (or `core` or `all`), and it is `skipped` without an API key
- **sources**: browser transports wait while a challenged page keeps changing, and a static Cloudflare challenge ends the wait early; `http.browser_challenge_wait` defaults to 10 s instead of 5 and is shared by the browser steps of one request. Patchright navigates until the response commits instead of `DOMContentLoaded`, so a page whose parser waits on slow scripts no longer fails the 15 s navigation timeout.
- **sources**: inside a lookup, a browser's challenge wait ends 2 s before the adapter timeout, and a request starts no further browser transport when less adapter time is left than `http.timeout`; a source that stays challenged now ends as `blocked` rather than `timeout`. Skipped transports are traced as `http.step_skipped`.
- **cli**: Patchright and Nodriver profiles now default to `profiles/patchright` and `profiles/nodriver` in the user data directory, so cookies and challenge clearances persist between runs; the library default stays a temporary profile. Two lookups that use the same browser transport can no longer run at the same time. Hidden Nodriver always uses a temporary profile: Chrome refuses hidden targets on a reused profile.
- **sources**: Boomkat, Norman Records, WhoSampled, and 1001Tracklists run their browsers hidden by default instead of in a visible window, so they no longer open a window or ask for a manual solve. Boomkat and 1001Tracklists fall back from Patchright to Nodriver, Norman Records from Nodriver to Patchright.
- **sources**: a headed or hidden browser of a kept profile writes `deadwax-identity.json` into it, the identity that `http.browser_mask_headless` gives to headless pages.
- **sources**: headless Patchright and Nodriver pages present the identity of a windowed browser by default (`http.browser_mask_headless`, on): that of a headed or hidden session of the same profile, otherwise their own without the `HeadlessChrome` token. Set it to `false` for the browser's own identity as before.
- **sources**: Deezer requests go to `api.deezer.com` with the honest User-Agent instead of reading `www.deezer.com` pages with browser headers; a failed API step (a block, a quota, a body that does not validate) falls back to the HTML pages, and an honest API "no data" or an unmatched search reports `not_found` without a fallback
- **sources**: Forced Exposure tries curl_cffi impersonation first, then Patchright, Nodriver, and httpx last, instead of Patchright first; Album of the Year runs its browser hidden by default instead of headless, so a Turnstile check can be clicked

## v0.3.0 (2026-11-25)

### Feat

- **sources**: enumerate release tracks and work performances

### Fix

- **sources**: preserve catalog facts on blocked review pages
- **sources**: resolve covers from documented performance relations

### Refactor

- **sources**: use only the Discogs API

## v0.2.0 (2026-11-23)

### Feat

- preserve source similarity scores and ranks
- **sources**: expand the default source set
- **sources**: add Bandcamp artist and label lookups
- **sources**: add Wikipedia artist and label lookups
- **sources**: add Last.fm artist lookups
- **sources**: look up artists and labels in Discogs
- **sources**: look up artists and labels in MusicBrainz
- add typed queries and a model for artists and labels

### Fix

- **sources**: narrow the default source set

### Refactor

- dispatch adapter lookups by record kind

## v0.1.0 (2026-11-20)

### Feat

- expose Bandcamp stream previews and accept ISRC in queries
- **sources**: add LB Radio, Last.fm similar artists for tracks, and MusicBrainz associated artists
- request dossiers by facets through a long-lived Deadwax client
- **sources**: drop Deezer from the default source set
- **albumoftheyear**: find a track through a release that lists it
- **sources**: share browser sessions per lookup and retry blocked headless pages headed
- **output**: show configured access for blocked sources
- **cli**: support all as a source selector
- **cli**: show configured source access methods and browser modes
- **sources**: add 1001Tracklists DJ set relations
- **sources**: add WhoSampled recording relations and sample offsets
- **sources**: add preliminary Rate Your Music adapter
- **sources**: add NTS and WFMU radio adapters
- **sources**: complete press and Resident Advisor reviews
- **sources**: add Resident Advisor reviews and verify press parsing
- **sources**: add linked press review adapter
- **sources**: add profile-based Phonica, Boomkat and Norman adapters
- **cli**: add per-lookup browser and HTML transport flags
- **sources**: share persistent Patchright profile across HTML sources
- **sources**: add optional persistent browser profiles
- **sources**: improve Patchright and Nodriver page readiness
- **sources**: add initial AllMusic and Album of the Year support
- **sources**: add Genius adapter
- **sources**: add Bleep and Forced Exposure and repair Nodriver
- **deezer**: read public record pages instead of the API
- add Patchright and Nodriver browser transports
- **sources**: add Phonica adapter on saved pages
- **sources**: add Juno adapter on saved pages and detect Sucuri challenges
- **sources**: add Hard Wax and Soundohm adapters and merge repeated shop texts
- **sources**: fit Beatport to its real page state, add DJ charts, drop Juno Download
- **sources**: add Beatport and Juno Download adapters with BPM and key
- **sources**: add Spotify, YouTube and SoundCloud adapters
- **cli**: journal every command run and add the runs command
- **logs**: add an opt-in run journal with per-run event files and an index
- **core**: emit structured trace events for matching, passes, merge and HTTP requests
- **sources**: add ListenBrainz, SecondHandSongs and KEXP adapters
- **sources**: add source groups and a source concurrency cap
- **sources**: add a proxy setting per source, with "direct" to bypass the environment proxy
- **core**: run Odesli in a links pass after enrichment so it can start from iTunes and Deezer URLs
- **sources**: add Last.fm and Wikipedia adapters and read Odesli from song.link pages
- **sources**: add bandcamp and discogs adapters
- **cli**: add lookup and sources commands
- **sources**: add MusicBrainz, iTunes, Deezer and Odesli adapters with lookup()
- **sources**: add adapter orchestration and resilient HTTP stack
- **core**: add dossier model, query parsing and version-aware matching

### Fix

- **matching**: match alternative titles in brackets, skip headed fallback on refusals, and keep partial WFMU results
- **sources**: read browser pages only once loaded and ask for help only with solvable challenges
- **sources**: keep headed browser work out of adapter timeouts and report refused pages accurately
- **sources**: give each proxy route its own browser profile and bring headed challenges to the front
- **sources**: exclude browser profile queue waits from adapter timeout
- **sources**: disable sources without permitted HTML transports
- **sources**: restore NTS and WFMU radio discovery
- **sources**: parse live NTS and WFMU episode fields
- **sources**: recognize Cloudflare precursor on normal pages
- **sources**: parse Album of the Year reviews from real pages
- **sources**: verify AllMusic parsing on real album pages
- **sources**: load Patchright pages with working Chrome and detect AWS WAF
- **bandcamp**: verify direct release pages when search fails
- **cli**: keep normal output quiet and await Nodriver shutdown
- **sources**: retry Beatport pages missing required state
- **core**: treat explicit versions as the original recording
- **sources**: drop Odesli links that name another record on the seed's own platform
- **sources**: treat a missing browser as an unavailable escalation step and cache blocked pages

### Refactor

- name trace events with an enum, archive completed planning stages, and rewrite the architecture docs
- **core**: add a Facts base and a deadline module, and render Markdown and access labels in the CLI
- **sources**: move source defaults into per-source settings and share LookupConfig with the CLI
- **sources**: move service hosts and URL rules into a service catalogue
- **sources**: share prose(), read NTS, RA and Genius JSON through models, and describe access on adapters
- **sources**: move adapters into per-source packages and rename residentadvisor to ra
- **sources**: defer Phonica adapter to blocked-sources work
