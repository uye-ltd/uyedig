# Sources

`uyedig sources` lists every source with its group, whether it is in the default set, its pass, the record kinds it looks up, what it contributes, and whether it can run. Genius, SecondHandSongs, NTS, WFMU, 1001Tracklists, and WhoSampled look up tracks only and do not run for an album. Soundohm, Boomkat, Forced Exposure, and Norman Records look up albums only and do not run for a track. Each source has the settings `enabled`, `rate` (requests per second), `timeout` (seconds per lookup), `ttl` (cache lifetime), `user_agent`, and `proxy`, and, for sources that read HTML pages, `html_transports`, `browser_headless`, and `browser_hidden`, set as `UYEDIG_SOURCES__<SOURCE>__<SETTING>` or in a `[<source>]` TOML table; see [Configuration](configuration.md).

MusicBrainz, Discogs, Bandcamp, and Wikipedia/Wikidata look up both artists and labels. Last.fm also looks up artists and supplies biographies, similar artists, and listener and scrobble counts.

Its Access column shows the configured retrieval methods: API requests use httpx; HTML pages use the listed transports in order. `impersonate` uses curl_cffi, `patchright` uses Patchright, and `nodriver` uses Nodriver. Browser transports show their configured `headed`, `hidden`, or `headless` mode; `headless → headed` means a challenged headless page is retried in a window (`http.headed_fallback`). If the global allowlist leaves an HTML source with no transport, `sources` shows `HTML (no permitted transports)` and a disabled status; lookups omit that source, including any API work it could do. The list does not check whether optional packages are installed or whether a site will accept a request. Flags on a separate lookup can override its browser mode.

Lookup errors marked `blocked` carry the source's access configuration for that run. The terminal and Markdown error tables show it in an Access column; JSON has a structured `access` field with `api`, `html_transports`, `browser_headless`, `browser_hidden`, and `headed_fallback`; `uyedig sources --format json` nests the same field in each source.

## Groups and the default set

Every source belongs to one group: `core`, `shops`, `press`, `catalogues`, `radio`, `streaming`, or `samples`. `--sources` and `--exclude` take source and group names, comma-separated; `--sources all` selects every source, while `--sources shops --exclude boomkat` runs every shop except Boomkat. Disabled sources are still omitted, and sources missing credentials are reported as skipped. An unknown name is a usage error that lists the known sources and groups.

Without `--sources`, a lookup uses `UYEDIG_DEFAULT_SOURCES`, which accepts source and group names. Its default contains 21 sources.

```text
musicbrainz,itunes,odesli,bandcamp,wikipedia,discogs,listenbrainz,secondhandsongs,kexp,spotify,youtube,genius,deezer,hardwax,nts,pitchfork,quietus,ra,soundcloud,soundohm,wfmu
```

Use `--sources` to opt into Album of the Year, AllMusic, Beatport, Bleep, Boomkat, Forced Exposure, Juno, Last.fm, Norman Records, Phonica, Rate Your Music, WhoSampled, and 1001Tracklists. The automatic headed fallback still applies to eligible challenges in headless browsers. `UYEDIG_SOURCES__<SOURCE>__ENABLED=false` disables an individual source even when selected.

`UYEDIG_CONCURRENCY` (default 8) caps how many sources of one lookup run at once. A source's `adapter_timeout` starts when it begins running, not while it waits for a slot.

## How a lookup runs

1. **URL resolution.** For a URL query, the first ready source that recognises the URL reads it alone. Its record becomes the reference, and for a URL that does not reveal its kind it sets the kind. MusicBrainz and Discogs resolve their artist and label URLs. Last.fm resolves its artist URLs when it is selected, and Bandcamp reads the account page to determine whether it belongs to an artist or a label. Spotify reads its own track and album URLs when it has credentials. MusicBrainz can resolve them without Spotify credentials.
2. **Identity pass.** MusicBrainz finds the recording, release group, artist, or label. For artists and labels, it passes MusicBrainz and Discogs IDs, Wikidata IDs, and links such as Bandcamp account pages to the enrichment sources. For tracks and albums it can also pass ISRCs, barcodes, and streaming links.
3. **Enrichment pass.** All other sources except those of the links pass run concurrently, at most `concurrency` at once. Each one uses the IDs and links from the identity pass first and falls back to its own search.
4. **Links pass.** Odesli opens the song.link page of a streaming URL found by any earlier source, such as the Apple Music link from iTunes. YouTube searches uploads of the record. Pitchfork, The Quietus and Resident Advisor read the review links the earlier sources found, or search for the record by name.

Each source runs under its own `timeout` setting, else under `adapter_timeout` (30 s); only 1001Tracklists has its own by default (360 s). `--timeout` replaces both for every source of that run, while a saved `adapter_timeout` leaves the sources' own in place. When a request other than the one for the record itself fails, or is still running 2 s before the timeout, the source keeps what it has read and reports the failure in `errors`. Browser launches and waiting for the shared browser to be reopened in another mode do not consume that budget, nor does queueing behind other sources for one of the two TRAWL or FlareSolverr fetches that run at once; active fetching and parsing do. A full lookup may therefore take longer than any one timeout. Each request may take `http.timeout` (15 s) per phase, but an httpx request gives up on opening its connection after 5 s and retries it, so a stalled connect does not use up half of a source's budget. Several sources search for an album without a trailing EP, Single, or Mixtape in its title, since they may list it without the word. Every candidate passes the version-aware matching gate described in [Output](output.md).

## Tiers

| Tier | Sources | Role |
|------|---------|------|
| 1, identity and links | MusicBrainz, iTunes Search, Deezer | Identity of the recording, release, artist, or label and links; only MusicBrainz runs in the identity pass, the other two in the enrichment pass |
| 2, enrichment | Discogs, Bandcamp, Last.fm, Wikipedia/Wikidata, ListenBrainz, SecondHandSongs, Genius, Album of the Year, Rate Your Music, KEXP, NTS, WFMU, 1001Tracklists, Spotify, SoundCloud, Beatport, Hard Wax, Soundohm, Juno, Forced Exposure, Bleep, Phonica, Boomkat, Norman Records, AllMusic, WhoSampled | Tags, credits, texts, relations, metrics, artwork |
| 3, links | Odesli, YouTube, Pitchfork, The Quietus, Resident Advisor | Listening links; reviews found through links of earlier passes or by name |

The README lists deferred sources and those uyedig will not use.

## MusicBrainz

- **Access:** WS/2 JSON API, keyless, 1 request a second, with the `uyedig/<version> (+contact)` User-Agent that the API requires.
- **Pass:** identity.
- **Finds the record by:** MusicBrainz IDs in the query; any URL through `ws/2/url`; the query's ISRC (`ws/2/isrc`, ranked through the matching gate); or a search. Track searches look at official album, EP and single releases first, then a plain search, then the base title. DJ-mix excerpts and videos are excluded.
- **Contributes:** artist, title, version, date, ISRCs, labels and catalog numbers, barcode; credits (producer, engineer, instruments, vocals, remixer, writers from the work); tags and genres with vote weights; members and projects of the first credited artist, and its other artist relations (is person, collaboration, supporting musicians, subgroup, founder, rename, tribute, producer) as `associated` with the type in the note; covers, remixes, samples, mixes, appearances on releases and compilations; streaming and shop links; Discogs, Wikidata and Bandcamp IDs; the front and back covers the Cover Art Archive holds for the release it read, as `artwork`.
- **Artwork:** the release lookup says which covers the Cover Art Archive holds (`cover-art-archive`), so no extra request is made and a darkened release gives none. The URL is `https://coverartarchive.org/release/{mbid}/front` (the original upload, which redirects to the Internet Archive) or the smallest of its 250, 500, and 1200 px thumbnails that reaches `artwork_min_size`; the 250 px thumbnail is `thumbnail_url`. Sizes are unknown without fetching the image, so `width` and `height` stay empty.
- **Covers:** a track query ending in `(cover)` can match a base-title recording when its MusicBrainz performance relation marks it as a cover. Uyedig checks up to three base-title candidates. A sourced `cover_of` link comes from the recording response and survives a failed work-detail lookup.
- **Artists and labels:** found by MusicBrainz IDs from the query or an earlier pass, a URL through `ws/2/url`, or a name search ranked through the matching gate. Contributes name, disambiguation, type, country, begin and end dates, Discogs and Wikidata IDs; tags and genres; aliases without search hints as `alias`; for an artist, members, projects and other artist relations, labels with a recording contract as `label`, and up to 25 official albums and EPs without secondary types as `release`; for a label, owners and imprints as `parent_label` and `sublabel`, and founders and signed artists as `associated`; streaming and shop links of the artist or label.
- **Limits:** the public server answers "503 server busy" under load. Retries use `http.retry_base` and usually recover.

## iTunes Search

- **Access:** `itunes.apple.com/search` and `/lookup`, keyless, about 20 requests a minute.
- **Finds the record by:** the Apple Music link that MusicBrainz curates, else a search; it resolves Apple Music URLs.
- **Contributes:** Apple Music track, album and artist links with previews, release date, primary genre, and the album cover. The cover is `artworkUrl100` with its size segment rewritten: `3000x3000bb`, or `artwork_min_size` square when set (Apple renders any size and serves the original when it is smaller), with a `600x600bb` thumbnail; its real size is unknown.
- **Limits:** names are compared as written, so "Kino" does not match "Кино" and gives `no_match`.

## Deezer

- **Access:** the public API at `api.deezer.com`, keyless, with the honest User-Agent; the public pages at `www.deezer.com` are the fallback, read with the browser profile and the escalation ladder.
- **Finds the record by:** a Deezer URL from the query or earlier sources, else an ISRC for a track or a barcode for an album, else a search of `"{artist} {title}"`; a picked search result is read again as the canonical object, which carries what search items omit. Requests send `Accept-Language: en`, as the API otherwise localizes names by IP (`Verschiedene Interpreten`); responses cached earlier keep their language until they expire. It resolves Deezer URLs.
- **Contributes:** Deezer track, album and artist links with a 30-second preview, and ISRC, barcode, label, release date, and genres; the album cover from the API answer at 1000 × 1000 (`cover_xl`), or the smallest of the 250, 500, and 1000 px renditions that reaches `artwork_min_size`. The page fallback gives no cover.
- **Limits:** the API answers an unknown record with HTTP 200 and a `DataException` body, reported as `not_found` without a fallback; a failed API step (a block, a quota, a body that does not validate) falls back to the pages, whose Akamai refusal depends on the network route ([Proxies](#proxies)).

## Odesli (song.link)

- **Access:** the song.link web page of a streaming link, fetched with the browser profile and the escalation ladder. Odesli has had no public API since 2026-07-31.
- **Finds the record by:** the query URL, or a Spotify, Apple Music, Deezer, Tidal or YouTube link found by an earlier source. Without one it reports `not_found`.
- **Contributes:** links on every platform Odesli matches, plus the title, artist, and ISRC or UPC of the record.
- **Limits:** a platform that spells the artist differently gives `no_match`. song.link sometimes links another version on the seed's own platform, such as an instrumental; a link there that does not name the seed's ID is dropped. Links on other platforms are taken as song.link gives them.

## Discogs

- **Access:** API v2 only. Discogs refused every User-Agent naming uyedig on 2026-11-12, so httpx's own User-Agent is sent (`discogs.user_agent` overrides it).
- **Credentials:** `UYEDIG_SOURCES__DISCOGS__TOKEN` (personal access token), needed for search and compilations. Without it, Discogs reads profiles and records by ID from the query or MusicBrainz at 25 requests a minute. A lookup that needs search is `skipped`.
- **Contributes:** genres and styles, credits with roles and tracks, database notes, labels and catalog numbers, barcodes, other versions of the master, compilations, the label's other releases, members, groups and aliases; the release's images as `artwork` with their sizes (the primary one as `front`, the others as `other`), and the images of an artist (primary as `artist`) or label (`other`). The API gives image URLs only to a request with the token; it serves them at most 600 px wide.
- **Artists and labels:** identity, profile text, and links. For artists, Discogs provides real names where listed, members, groups, aliases and name variations, and up to 12 main masters from the first page of the discography sorted by year. For labels, it provides parent labels, sublabels, and up to 12 catalog releases from the first page.
- **Limits:** "Not On Label" and placeholder aliases are not treated as labels or relations.

## Bandcamp

- **Access** uses public HTML for release and account pages and plain HTTP for the autocomplete and mobile `tralbum_details` endpoints. Page GETs may use the configured browser transport, including the native TRAWL policy; the autocomplete POST never does.
- **Finds the record by:** the query URL, a Bandcamp link from MusicBrainz, else a search. The HTML search page is tried when the search endpoint fails. If both search routes fail, a direct artist-subdomain URL is accepted only after its page confirms the requested artist, title, and kind.
- **Search text:** an album is searched for without a trailing `EP`, `Single`, or `Mixtape`, and without the `x`, `&`, or `and` between its artists.
- **Compilations:** for an album credited to various artists, the search is `"{title} {label}"` (the title alone without a `label` hint), because the autocomplete needs every word to match and no band is called `Various Artists`. A result is accepted when its title matches and its band is various artists or the hinted label; a release credited to the hinted label is reported as by `Various Artists` with that label. Without a label hint, a title alone is never enough. The direct URL uses the label's squashed name as subdomain.
- **Contributes:** tags, About and Credits texts, simple credits, fan comments, recommendations as `similar`, the label from the mobile API, and the label's other releases when the label is the selling account; for a track page whose track can be played, the `mp3-128` stream as the track link's `preview_url` (an `https` URL on `bcbits.com`; nothing is downloaded); the cover from the page's `art_id` (or the mobile API's) as `https://f4.bcbits.com/img/a{art_id}_0.jpg`, the original upload, or the smallest of the 350, 700, and 1200 px renditions (`_2`, `_5`, `_10`) that reaches `artwork_min_size`; its real size is unknown.
- **Artists and labels** use a direct Bandcamp account URL, a link from MusicBrainz, or an autocomplete name search. The account's `is_label` field resolves its URL to an artist or label. Account pages contribute a name, profile location, biography when present, Bandcamp link, the account photo as `artwork` (`artist` for an artist, `other` for a label), and up to 12 albums from the visible catalogue as `release` or `label_release` relations.
- **Limits:** a track found on another artist's album (a compilation or third-party upload) contributes only its identity, links, own notes, stream, and a `compilation` relation; the compilation's cover is left out. The stream URL is signed and expires about 24 hours after the page was fetched; pages are cached for 12 hours (`UYEDIG_SOURCES__BANDCAMP__TTL`), so a returned URL stays valid for at least about 12 hours. Fetch a new dossier to play it later. Album pages give no preview.

## Last.fm

- **Access:** API with `UYEDIG_SOURCES__LASTFM__API_KEY`. The source is opt-in because Last.fm's API is now paid: it is not in the default set, and Last.fm artist URLs are resolved only when it is selected (`--sources lastfm`, `core`, or `all`). It is `skipped` without the key.
- **Tracks and albums:** weighted tags, wiki texts, similar tracks (for a track), and up to 10 similar artists. Artist-wide facts have scope `artist`.
- **Artists:** looks up a known MusicBrainz artist ID or searches by name with autocorrection. Accepts Last.fm artist profile URLs. Returns artist identity, biography, up to 10 weighted tags and 10 similar artists, and lifetime listener and scrobble counts.
- **Limits:** errors arrive inside 200 responses: code 6 means not found, 29 means rate limited.

## Wikipedia and Wikidata

- **Access:** MediaWiki and Wikidata APIs, keyless, honest User-Agent.
- **Finds the record by:** the Wikidata ID from MusicBrainz, else a Wikidata search by title, type, and performer.
- **Finds the artist or label by:** a known Wikidata ID, then exact MusicBrainz or Discogs ID statements. Without those IDs it searches by name for items with a MusicBrainz artist or label ID and compares their labels and aliases.
- **Contributes for tracks and albums:** genres, producers, composers, lyricists, labels, release date, the album a song is on, review scores (Wikidata P444 and article ratings templates), and the lead and music-related sections of the English and original-language articles.
- **Contributes for artists and labels:** identity fields and external IDs, genres, artists' labels, members and projects, parent labels and sublabels, plus article leads and sections on career, history, style, and influences when available.
- **Limits:** section headings are recognised in English, Russian, Japanese, German, and French; other languages contribute only the lead. A sitelink that redirects (a song's link to its album) is skipped.

## ListenBrainz

- **Group:** `catalogues`; in the default set.
- **Access:** ListenBrainz API, its labs similarity endpoints, and the CritiqueBrainz API; keyless, honest User-Agent.
- **Finds the record by:** the MusicBrainz recording, release group, and artist IDs from the identity pass; without them the source is `not_found`. It reports no candidate, since the IDs belong to the matched record.
- **Contributes:** listen and listener counts as `metrics`; for a track, up to 20 recordings and 10 artists listened to in the same sessions as `similar`; LB Radio recordings by similar artists of the first credited artist as `similar_artist_recording` (`sources.listenbrainz.radio_artists` artists, 8 by default, × `radio_per_artist` recordings, 2 by default; easy mode, every popularity; the artist's own recordings dropped, titles and artist credits from the metadata endpoint); CritiqueBrainz reviews of the recording and release group, as `user` texts, or as `review` texts naming the publication when CritiqueBrainz republishes one (such as BBC Music).
- **Limits:** the labs endpoints are experimental; an empty answer gives no facts. Its requests run at once (the radio titles after the radio), so one slow endpoint no longer adds to the others; a failed one is reported in `errors`, and the source fails only when nothing was found because requests failed.

## SecondHandSongs

- **Group:** `catalogues`; in the default set. Optional `UYEDIG_SOURCES__SECONDHANDSONGS__API_KEY` raises the request limit.
- **Access:** the JSON API at `api.secondhandsongs.com`, keyless; the website is behind a Cloudflare challenge and is not used.
- **Finds the record by:** a performance search by title and performer, through the matching gate. Songs only: it does not run for an album.
- **Contributes:** the performance's first release date; writers of the work as `writer` credits; for an original, its covers as `covered_by`; for a cover, the work and the dated original as `cover_of`; for a later recording by the original artist, the first performance as `other_version` and that performance's covers; adaptations (translations, new lyrics) as `cover_of` or `covered_by` works with the note `adaptation`.
- **Limits:** without a key the API allows about 10–20 requests a minute; the default rate is 0.25 per second. Covers carry no dates, which would take one request per cover.
- **Covers:** a track query ending in `(cover)` searches the base title and checks up to three matching performances for a documented original by a different credited performer.

## KEXP

- **Group:** `radio`; in the default set.
- **Access:** KEXP API v2, keyless.
- **Finds the record by:** the MusicBrainz recording ID, else artist and title (the API ignores release group IDs, so albums are found by artist and album title); plays of other records or versions are dropped by the matching gate.
- **Contributes:** the latest 25 plays as `broadcast` relations (program, date, hosts, playlist page); host comments as `broadcast` texts, split at dashed separator lines, with a repeated comment merged into one text.

## NTS

- **Group:** `radio`; in the default set.
- **Access:** public NTS JSON track search (`version=2`) and episode endpoints. Search results are checked by artist and title before at most ten matching episodes are read.
- **Contributes:** matching episodes as `broadcast` relations, the immediately preceding and following tracks as `co_played` relations, and episode genres as tags with `context_url` set to the episode URL.

## WFMU

- **Group:** `radio`; in the default set.
- **Access:** the public artist browser and playlist HTML. The basic and advanced search forms report that searches cannot run, but the artist browser still lists plays. Up to ten recent matching playlists are read and checked by artist, title, and version.
- **Contributes:** dated playlists as `broadcast` relations and comments attached to the matching row as `broadcast` texts. A host is named as the text's author only when the program title identifies one.

## Rate Your Music

- **Group:** `catalogues`; opt-in. Automated access requires express permission from RYM.
- **Access:** browser first, using the `browser` extra. Searches releases or songs and reads the matched page.
- **Contributes:** primary and secondary genres, descriptors, average user score and rating count, chart relations with displayed position, and up to ten visible full user reviews.
- **Limits:** live page parsing is unverified. RYM's Cloudflare refuses the development network's address: after a solved check it answers `Cloudflare HTTP 403`, and the site did not open in an ordinary Chrome either. The source stays opt-in and deferred for that reason.

## 1001Tracklists

- **Group:** `radio`; opt-in.
- **Access:** public track search form followed by track and set pages through a hidden browser by default: Patchright, which sends the search POST, then Nodriver for pages Patchright cannot load. The site serves a client its JavaScript has not cleared its home page instead of the page asked for, on HTTP 206, 401, and 503 alike; the client recognises that page as the `1001Tracklists captcha` challenge, so the source reports `blocked`, never a false pass. A profile that has loaded any of the site's pages once in a window (`--headed`) keeps the trust in its cookies and hidden runs pass with no window afterwards. The track and set pages carry a required marker each, so the shells the site serves in between — a title and heading without the sets — are reported as a missing page state. The adapter waits eight seconds between requests by default, so the source's own `timeout` is 360 s, enough for a lookup with up to five sets.
- **Contributes:** up to five verified `mix` relations with set date and supporting DJ, plus immediate neighbours as `co_played` relations. Sets are checked against the track and version before contributing facts.

## WhoSampled

- **Group:** `samples`; opt-in.
- **Access:** direct recording pages through hidden Patchright by default. The site's search path is excluded by `robots.txt`, so the adapter constructs the record URL from artist and title and verifies the page's identity. The recording page must show the site footer, which follows the main content: after a Cloudflare click the real page can arrive late, and the browser keeps waiting while it is still parsing instead of reading its head alone; a page that never finishes is reported as a missing page state.
- **Contributes:** directional sample, cover, and remix relations; sample element and offsets from linked connection pages when shown.

## Spotify

- **Group:** `streaming`; in the default set.
- **Access:** Web API with the client credentials of a Spotify app (`UYEDIG_SOURCES__SPOTIFY__CLIENT_ID`, `UYEDIG_SOURCES__SPOTIFY__CLIENT_SECRET`); without both the source is `skipped`. The access token is fetched once per lookup and never written to the cache.
- **Finds the record by:** a Spotify URL in the query or from an earlier source; the query's ISRC, else an ISRC or barcode from the identity pass; or a search of at most 10 results through the matching gate.
- **Contributes:** artist, title, release date, ISRC or barcode, ℗ and © lines of the album, the Spotify ID; track, album and artist links; the album cover with its size, the largest image Spotify lists (usually 640 × 640) or the smallest whose sides reach `artwork_min_size`. Audio features are never used. Label, popularity (0–100, a metric), and previews are read when Spotify gives them, but it leaves them out for apps in development mode (checked 2026-11-13); such a field stays empty. Search returns at most 10 results.

## YouTube

- **Group:** `streaming`; in the default set.
- **Access:** Data API v3 with a key (`UYEDIG_SOURCES__YOUTUBE__API_KEY`); without it the source is `skipped`. A search costs 100 of the 10,000 daily quota units, about 100 lookups a day; a refused search names the quota or the key.
- **Pass:** links.
- **Finds the record by:** a search of music videos (playlists for an album). An upload counts only when the matching gate says it is the record: a Topic channel ("<artist> - Topic") names the artist, other uploads need an "Artist - Title" title; live takes, covers, and other versions are dropped.
- **Contributes:** links only, at most three: the Topic channel first, then a channel named like the artist (or its VEVO channel), then others. No candidate, tags, texts, or metrics.

## SoundCloud

- **Group:** `streaming`; in the default set.
- **Access:** the `api-v2.soundcloud.com` API with a client ID (`UYEDIG_SOURCES__SOUNDCLOUD__CLIENT_ID`); without it the source is `skipped`. SoundCloud registers no new API apps, and the ID of its web client changes now and then: a refused request reports `failed` and asks whether the ID is stale. uyedig never extracts an ID from the site.
- **Finds the record by:** a SoundCloud URL in the query or from an earlier source, else a track or album search through the matching gate. A set that is a listener's playlist rather than an album or EP is not a record.
- **Contributes:** artist (the distributor's, else an "Artist - Title" title, else the uploader), title, date, ISRC or barcode, ℗ and © lines; the uploader's description as a `label` text; genre and tags; plays, likes, and reposts as metrics; notable reposting accounts as `reposted_by` relations; the upload's link and the uploader's page (`artist` when the uploader is the artist). Edits and bootlegs that only SoundCloud has become `other_version` relations through the matching gate. Of the first 50 reposting accounts, only verified ones or those with at least 1,000 followers become relations; the others are mostly listeners.

## Beatport

- **Group:** `streaming`; opt-in.
- **Access:** scraped pages; the record lives in the Next.js state (`__NEXT_DATA__`) of search, track, and release pages. A rendered page without that state triggers the next HTML transport. Beatport answers plain requests with a Cloudflare challenge; each available transport may still be blocked. The only sanctioned route to Beatport's data is its API with approved partner credentials (API v4 answers 401 without them), and its terms forbid scraping and crawling. uyedig has no such credentials, so the source stays opt-in, reads pages, and reports `blocked` honestly when refused.
- **Finds the record by:** a Beatport track or release URL in the query or from an earlier source, else a track or release search through the matching gate. Each result's mix name is part of its title, so an Extended Mix found for an Original Mix query becomes an `other_version` relation.
- **Contributes:** for a track: artist (remixers apart), title with mix name and the version it denotes, the release's date, tempo, key, ISRC, label and catalog number; genre and sub-genre as `genre` and `style` tags; remixers as credits; the DJ charts that list it as `charted_by` relations; the page's link. For a release: artist, title, date, barcode, label and catalog number, remixers, and the link; release pages list no genres or tempos.

## Hard Wax

- **Group:** `shops`; in the default set.
- **Access:** the shop's JSON search feed (`/feeds/search.json`) and its product pages; plain HTML, no challenge.
- **Finds the record by:** a Hard Wax product URL in the query or from an earlier source, else a feed search through the matching gate. The feed lists each release's tracks, so a track is found on the release that holds it.
- **Contributes:** the release's one-line description as a `shop` text, its store section as a `genre` tag (format and catalogue sections such as "Label Catalog" and "CDs" are left out), label and catalog number, the product link; for a track, the artist of its tracklist entry and an `appears_on` relation to the release. Hard Wax gives no release dates.

## Soundohm

- **Group:** `shops`; in the default set.
- **Access:** scraped search and product pages; plain HTML with JSON-LD, no challenge.
- **Finds the record by:** a Soundohm product URL in the query or from an earlier source, else a product search through the matching gate. Product pages list no tracks, so it does not run for a track query.
- **Contributes:** the full product description as a `shop` text (it often reprints the label's press release, which the merge joins with other copies), the genre, label and catalog number, the year, and the product link. Related products are not used: they are not bought-together lists.

## Juno

- **Group:** `shops`; opt-in.
- **Access:** scraped search and product pages of juno.co.uk. Juno answers plain requests with a Cloudflare challenge, so it needs the escalation ladder (`uyedig[stealth]` or `uyedig[browser]`); otherwise it reports `blocked`. The parser was built on pages saved from a browser.
- **Finds the record by:** a Juno product URL in the query or from an earlier source, else a search through the matching gate. Search results list each release's tracks, so a track is found on the release that holds it; Juno's mix names ("Todd Terry club mix") are part of the track's title.
- **Contributes:** the shop review as a `shop` text, the genre as a `genre` tag and Juno's tags as `tag` tags, label and catalog number ("unknown label" is left out), the release date, the product link; for a track, an `appears_on` relation to the release. Artists are as Juno prints them, in capitals. "People also bought" is loaded by the page's scripts and is not read.

## Forced Exposure and Bleep

Both are opt-in and search release titles through the matching gate. Forced Exposure gives label copy, genre, date, label, catalog number, and related releases. Bleep gives editorial copy, genre sections, date, label, catalog number, and an `appears_on` relation when a track is found on a release. Bleep tries Patchright first; Forced Exposure tries curl_cffi impersonation first, then Patchright, Nodriver, and plain httpx last, because httpx always meets its AWS WAF challenge. A flat `403 Forbidden` page from Forced Exposure is recognised as `blocked` (`HTTP 403`) and the ladder moves on to the next transport. Release pages were verified live on 2026-12-04 through `impersonate`; the title search is a substring match, so a release the shop does not list under that title (for example Burial's *Untrue*) is `not_found`.

## Phonica, Boomkat, and Norman Records

Phonica is opt-in. It uses headless Patchright and sends search POSTs from the browser page with its profile cookies, searching the release title and artist separately. With the native TRAWL backend, the checked-in policy grants that form POST, the exact `www.phonicarecords.com` host, `Content-Type` and `X-Requested-With`, and one derived session for the product read; Sucuri's flat "You don't have permission to access this resource" 403 is recognised as `blocked` (`Sucuri 403`) instead of `failed`, so a refused route reports `blocked`. Boomkat and Norman Records are opt-in. Boomkat searches through the matching gate and reads its editorial description and genres; it uses hidden Patchright by default, then hidden Nodriver. Norman Records uses hidden Nodriver, then hidden Patchright, and reads a direct product URL or one supplied by an earlier source; its text search is unavailable. The verified *Untrue* product has no staff review, so it contributes identity and genres only. Boomkat and Norman Records returned Cloudflare challenges in headless mode during the live probe; Norman Records' challenge often needs `http.browser_auto_solve`. Their TRAWL policies start in the browser tiers because of those challenges.

## Genius

- **Group:** `catalogues`; in the default set.
- **Access:** Genius API with `UYEDIG_SOURCES__GENIUS__TOKEN`; the song page is fetched separately for lyrics. Without a token the source is `skipped`. The token is sent only on the API requests; the song page uses a separate unauthorized client, so a TRAWL request never carries it.
- **Finds the record by:** track search through the matching gate. Album queries contribute no facts.
- **Contributes:** description and annotations as texts, writers and producers as credits, samples, covers, remixes and interpolations as directional relations, a song link, and full lyrics when present in the page HTML. A blocked page leaves API facts available and records an error.

## AllMusic

- **Pass:** enrichment; opt-in; group `press`.
- **Contributes:** review text, score and critic; styles, moods, themes, credits, and similar albums.
- **Limits:** the *OK Computer* search and album page were verified through a persistent Patchright profile. Direct requests may still meet Cloudflare 403; similar-album extraction has not been verified on a live page.

## Album of the Year

- **Pass:** enrichment; opt-in; group `catalogues`.
- **Contributes:** critic scores by publication, user score as a metric, genres, and links to original reviews for the later press pass.
- **Tracks:** a track query searches releases and accepts one, such as the track's single, only when its tracklist lists the track; the track is related to that release, and the release's scores keep the release-group scope.
- **Limits:** Cloudflare refuses direct requests, and its Turnstile check needs a click that a headless page never gets, so the source runs in hidden mode by default; with `http.browser_auto_solve` the hidden window is clicked, though the challenge may still end `blocked`. Plain httpx and impersonation always meet the challenge, so the source goes straight to Nodriver, whose click cleared the Turnstile more often than Patchright's, and Nodriver gets the whole adapter timeout; Patchright runs only when Nodriver is not installed or fails with time left. Hidden Nodriver uses a temporary profile, so each lookup clicks afresh, in about 10–15 s. The parser was checked against saved real pages, and live lookups succeeded through a headed Patchright persistent profile after a manual challenge solve.

## Pitchfork

- **Pass:** links; in the default set; group `press`.
- **Contributes:** full accessible review text, author, and the score when present, with review-page provenance.
- **Limits:** reads a Pitchfork review link found by earlier sources, and without one it searches the site's server-rendered search page by name. Both requests are plain tier-1 GETs; inaccessible pages and pages without a matching record contribute no text.

## The Quietus

- **Pass:** links; in the default set; group `press`.
- **Contributes:** full accessible review text and author, with review-page provenance.
- **Limits:** reads a Quietus review link found by earlier sources, and without one it queries the Algolia search backend the publication's own pages configure, reading the record out of the review headline. The backend is reached through the plain-HTTP API client; review pages are plain tier-1 GETs. The Wire, the third publication the facade once covered, was dropped on 2026-12-14: every page of the site answers an hCaptcha shell to this profile, an open blocker.

## Resident Advisor

- **Pass:** links; in the default set; group `press`.
- **Contributes:** full available review text, author, and artist and label biographies from GraphQL for linked RA reviews.
- **Limits:** finds reviews by GraphQL search or an earlier review link. Both operations submit JSON to `https://ra.co/graphql`; with the native TRAWL backend the checked-in policy grants that POST on the exact host and a derived session for the review. [RA discontinued DJ charts](https://ra.co/news/74703), so no chart relations are extracted.

## Escalation ladder

Bandcamp, Beatport, Hard Wax, Soundohm, Juno, and song.link pages use browser-like headers, HTTP/2, and cookies. When the response is a challenge page (Cloudflare, Akamai, DataDome, PerimeterX, Fastly, Sucuri, AWS WAF, or a captcha on 403/429/503), the client switches to a stronger transport and keeps using it for that source:

| Step | Requires |
|------|----------|
| httpx | base install |
| curl_cffi with Chrome TLS impersonation | `uyedig[stealth]` |
| Patchright Chromium | `uyedig[browser]` or `uyedig[patchright]`, then `patchright install chromium` |
| Nodriver Chrome | `uyedig[nodriver]` and a local Chrome installation |

Each HTML source has an ordered `html_transports` list. The default is `httpx,impersonate,browser,nodriver`, except Beatport (`nodriver,browser,impersonate,httpx`), Juno (`impersonate,browser,nodriver,httpx`), Bleep (`browser,httpx,impersonate,nodriver`), Forced Exposure (`impersonate,browser,nodriver,httpx`), Boomkat and 1001Tracklists (`browser,nodriver`), Phonica, Rate Your Music and WhoSampled (`browser`), and Album of the Year and Norman Records (`nodriver,browser`); each default lives in the source's settings class in `uyedig.sources.config`. `browser` means Patchright. Set a source's list in Python with `LookupConfig.model_validate({"sources": {"beatport": {"html_transports": ["nodriver", "browser"]}}})`, in TOML with `[sources.beatport] html_transports = ["nodriver", "browser"]`, or in the command environment with `UYEDIG_SOURCES__BEATPORT__HTML_TRANSPORTS='["nodriver","browser"]'`. `http.escalation` is a JSON or TOML list of optional transports allowed globally; its default allows all three. A missing or unlaunchable transport is skipped. A source that reads only HTML and has no installed or remote transport is `skipped` with the name of the extra it needs. API requests use httpx only, including Bandcamp's JSON endpoints and the Hard Wax search feed. Browser mode defaults to headless except for Album of the Year, Boomkat, Norman Records, WhoSampled and 1001Tracklists, which default to hidden. `patchright` is accepted as another name of `browser`; a list that repeats a transport is rejected when the settings load. Set `UYEDIG_SOURCES__<SOURCE>__BROWSER_HEADLESS` or `UYEDIG_SOURCES__<SOURCE>__BROWSER_HIDDEN` to override one source; `--headless`, `--hidden`, and `--headed` override all selected sources for one lookup.

A page refused by every transport that could run is remembered in the cache for `cache.blocked_ttl` (default one day) and reported as `blocked … (cached)` without a request. A block reached with a transport skipped for lack of adapter time or failed by a transport error is reported but not remembered. After installing an escalation step, run once with `--no-cache`.

## Browser modes

Patchright and Nodriver run in one of three modes. Headless has no window; by default a headless page presents the identity of a windowed browser (`UYEDIG_HTTP__BROWSER_MASK_HEADLESS`, see Proxies), which Cloudflare needs: without the mask the headless browsers fail it. Hidden is an ordinary browser out of sight, with no manual prompt and, with `UYEDIG_HTTP__BROWSER_AUTO_SOLVE=true`, a click on a Cloudflare checkbox. Headed is a visible window, where a person can solve a challenge.

Browsers run headless unless a source defaults to hidden: Album of the Year, Boomkat, Norman Records, WhoSampled, and 1001Tracklists. A challenged headless page is retried once in a window (`UYEDIG_HTTP__HEADED_FALLBACK`, on by default); hidden pages are not. `--headless`, `--hidden`, and `--headed` override every source for one lookup; `UYEDIG_HTTP__BROWSER_HEADLESS`, `BROWSER_HIDDEN`, and the per-source `BROWSER_HEADLESS` and `BROWSER_HIDDEN` set the saved mode. For a run with no window and nobody solving anything, set `BROWSER_HEADLESS=false`, `BROWSER_HIDDEN=true`, `BROWSER_AUTO_SOLVE=true`, and `HEADED_FALLBACK=false` (see `.env.example`). The details of each mode are below.

## TRAWL in Compose

The Compose stack starts TRAWL and waits for its health check before running
Uyedig. TRAWL listens on port 8191 on the Compose network. The stack
selects `UYEDIG_HTTP__BROWSER_BACKEND=trawl` and sends HTML requests to
`http://trawl:8191/scrape`. [Native API reference](https://github.com/germondai/trawl/blob/dev/apps/docs/api-reference/native-api.md).

### Install the published image

The release workflow publishes `ghcr.io/uye-ltd/uyedig:vX.Y.Z` for each
version tag, built for `linux/amd64` and `linux/arm64` by the verified
Dockerfile: a CLI-only wheel install with the `cli` dependencies locked in
`uv.lock`, without curl_cffi, Patchright or Nodriver, run as UID 10001 with
the cache and journal under writable `/state`. The package is public, so no
GHCR login is needed. Fetch the Compose file of the release and pull both
images anonymously:

```sh
export UYEDIG_IMAGE_TAG=vX.Y.Z  # required; Compose refuses an unset tag
curl -fsSLO https://raw.githubusercontent.com/uye-ltd/uyedig/vX.Y.Z/compose.yaml
docker compose pull
```

`docker compose pull` fetches the Uyedig image and the digest-pinned TRAWL
image. Lookups start the stack on demand: `docker compose run --rm uyedig …`
waits for TRAWL's health check before the CLI runs, so a cold first lookup
spends up to the 210-second start period on the browser pool; later lookups
reuse the warm service. To bring the service up ahead of a batch of lookups,
run `docker compose up -d --wait trawl` once.

```sh
docker compose run --rm uyedig --track "Burial - Archangel" --format json
```

Keys and configuration stay with the operator: set
`UYEDIG_OPERATOR_CONFIG` to a TOML file readable by UID 10001, and Compose
mounts it read-only at the ordinary settings path. The lookup cache and the
run journal live in the project's `state` volume; read the journal through
the same image with `docker compose run --rm uyedig runs` and
`docker compose run --rm uyedig runs <id>`.

Shutdown keeps that state: `docker compose stop trawl` stops the service, and
`docker compose down` removes the stopped containers while keeping the
volume; only `down -v` discards the cache and journal. To upgrade, set
`UYEDIG_IMAGE_TAG` to the new version and run `docker compose pull` again:
the retained volume carries the cache and journal across the upgrade. To
roll back, point `UYEDIG_IMAGE_TAG` at the previous tag and pull — every
published tag stays on GHCR, and the same volume serves both directions.

### TRAWL upgrades

The `trawl` service is pinned by digest. Before changing the pin, rerun the
controlled contract checks: the offline transport tests replay recorded
TRAWL 2.0.0 replies (`uv run poe check`); then start the candidate image in
place of the pinned one and run a controlled GET through the stack on an
internal Compose network — a synthetic origin page must return its fact with
the source's provenance through the native endpoint, and the origin's 404
and refusal must classify as `not_found` and a block. Reuse one recorded
live result from the
[compatibility report](https://github.com/uye-ltd/uyedig/blob/main/docs/flaresolverr-compatibility.md)
rather than repeating the live matrix. Then change the digest, rerun the
same controlled checks against the new pin, and record the new image
digests.

TRAWL discovers its public egress IP during startup. Where automatic
discovery is unavailable, set `BROWSER_GEOIP_IP` on the TRAWL service to
its known public egress IP.

The Compose service runs two regular browsers and one headful browser:
`BROWSER_POOL_SIZE=2`, `BROWSER_HEADFUL_POOL_SIZE=1` and
`BROWSER_VIRTUAL_DISPLAY=true`. `SESSION_CACHE_DRIVER=memory` keeps session
state in the one process, so a restart drops it and no Redis service is
needed. The virtual display makes the regular pool render like a desktop
browser, including WebGL, and serves the shops that reject a headless
browser; the headful sub-pool serves visible-only flows.
`BROWSER_LAUNCH_TIMEOUT_MS=180000` bounds a cold launch on a loaded host or
an emulated architecture. `SCRAPE_MAX_TIMEOUT_MS=120000` is the service
default for callers that send no `maxTimeout`; Uyedig sends its own
shorter `maxTimeout` per request. `BROWSER_RECYCLE_AFTER_CONTEXTS=8` pins the
image's default: after eight temporary challenge contexts a browser is
replaced, which bounds memory growth and stale challenge state without
relaunching during the first requests of a challenge-heavy run. Tier 1 uses
the `wreq` TLS-impersonation transport (`TIER1_TRANSPORT=wreq`), which the
service verifies at startup.

The container gets `shm_size: 1g` for the browsers and `mem_limit: 3g`.
The image recommends `(1 + pool + headful pool) × 512 MiB`, which is 2 GiB
for this pool; 3 GiB leaves room for the virtual displays, the headful
browser and page content. The health check has a 210-second start period:
the 180-second launch deadline plus one 30-second check interval.
Readiness requires one live browser in the regular pool, but the pool
launches its browsers one at a time and the headful sub-pool starts after
the regular pool. A successful first launch can therefore report healthy
later than 90 seconds, and the remaining browsers continue warming after
readiness.

The service's built-in CAPTCHA solvers are enabled and need no setting;
the native request's `solveEmbeddedCaptchas` flag controls embedded solving
for one call. A third-party solver is an operator opt-in through the
service environment: `CAPTCHA_SOLVER=2captcha` with `TWOCAPTCHA_API_KEY` in
an untracked Compose override or the shell that starts the stack. The
checked-in Compose file contains neither setting and no key.

To roll back to TRAWL's compatible API for a run, pass these settings
to the Uyedig container. The same Compose project uses the existing
`/state` volume.

```sh
docker compose run --rm \
  -e UYEDIG_HTTP__BROWSER_BACKEND=flaresolverr \
  -e UYEDIG_HTTP__FLARESOLVERR_URL=http://trawl:8191/v1 \
  uyedig --track "Burial - Archangel"
```

To roll back to FlareSolverr, run these commands from the checkout. Use the
same Compose project name, Uyedig image tag, and operator config as before.
If you use the development override, include `-f compose.dev.yaml` after
the base file in the last command and keep its build arguments set.

```sh
git show b0ff5fd:compose.yaml > compose.rollback.yaml
docker compose stop trawl
docker compose -f compose.rollback.yaml run --rm uyedig --version
```

The rollback file mounts the same project-scoped `state` volume at
`/state`, so the cache and run journal remain available. Keep the volume
when stopping or removing the stack.

## Native TRAWL

Set `UYEDIG_HTTP__BROWSER_BACKEND=trawl` and point
`UYEDIG_HTTP__TRAWL_URL` to a trusted native API endpoint. The URL
defaults to `http://127.0.0.1:8191/scrape`.

The backend replaces permitted local browser steps in the HTML chain.
Use `--html-transport trawl` to select it explicitly for one lookup.
A remote request may take `http.remote_timeout` seconds, or `http.timeout`
when it is unset. Set it higher, and `adapter_timeout` with it, when the
service solves challenges or falls back to a proxy: that takes a minute or
more, while a direct request that hangs for 15 seconds rarely recovers.
A request qualifies for the remote step when it is a public HTTP(S) GET
without credentials, a body, or a URL fragment. A source may also set a
`trawl` policy, which grants its exact non-GET method, the hosts it may reach, a subset of `Content-Type`,
`X-Requested-With`, `Accept-Language`, `Origin` and `Referer` headers, a
tier cap, an optional derived session, and the selectors to wait for.
A source with a proxy URL of its own sends it along, and TRAWL reaches the
site only through that proxy, up to tier 3. The address must work from the
TRAWL service. A source set to `direct`, a host on the bypass list, and a
source with a derived session skip TRAWL when a proxy setting applies.
Nothing is global: a source without a policy still sends only bare GETs,
and API requests continue to use httpx.

TRAWL 2.0.0 runs tier 1 as plain HTTP, tier 2 as a browser with the cached
session, tier 3 as a fresh browser, and tier 4 as residential-proxy
escalation; a headful browser is chosen inside the browser tiers when the
service meets DataDome. Beatport, Forced Exposure, AllMusic, Album of the Year, Boomkat,
Norman Records, Rate Your Music, and WhoSampled may use tier 4, which runs
only when the service has `RESIDENTIAL_PROXY_URL`. Other policies stop at
tier 3. Sources with a session cannot use the fallback: TRAWL fixes the proxy
of a session when it is created.

| Route | Sources | Policy |
| --- | --- | --- |
| Form POST search | Phonica, WFMU, 1001Tracklists | Exact host, `Content-Type`, derived session; Phonica also sends `X-Requested-With` |
| GraphQL POST | Resident Advisor | `https://ra.co/graphql`, `Content-Type: application/json`, derived session |
| Browser-first GET | Beatport, Forced Exposure, Bleep, Phonica, Boomkat, Norman Records, AllMusic, Album of the Year, Rate Your Music, WhoSampled, 1001Tracklists | `skip_http` starts at tier 2 |
| Tier-1 GET | Juno | Tier 1 serves the server-rendered pages; the browser tiers meet the service's 30-second goto cap (observed live on 2026-12-14) |
| Page wait | Odesli (`#__next`), Bleep (`.product-page.release, .track-list .track`) | `contentWaitForSelector` before the browser page is read |
| Plain GET | Deezer, Bandcamp, Genius, Pitchfork, The Quietus | Tier 3, no method or host beyond the GET contract |

Bandcamp's autocomplete and mobile JSON stay on HTTPX and no TRAWL POST
is granted. Genius sends its API token only on HTTPX; its song HTML uses
the unauthorized page client. The policies live in each source's settings
class in `uyedig.sources.config` and can be overridden with the nested
`UYEDIG_SOURCES__<SOURCE>__TRAWL__*` settings or a
`[sources.<source>.trawl]` table.

Uyedig reads the HTML and final URL. It caches eligible responses
with a known origin status using the ordinary TTLs. TRAWL 2.0.0 can
supply HTTP 200 for a browser page whose origin status is unknown,
so Uyedig leaves that status unset. The run journal records the
method, tier, fetch method, known origin status, timings, session and
reuse, challenge and blocked evidence, and redirect chain as
`http.trawl` events, and carries the same diagnostics on `http.request`
as `remote`.
[Native API reference](https://github.com/germondai/trawl/blob/dev/apps/docs/api-reference/native-api.md).

## FlareSolverr

Install Uyedig with the `cli` extra and run a separate FlareSolverr container. For
a CLI on the same host, publish its API only on loopback.

```sh
docker run -d --name flaresolverr --restart unless-stopped \
  -p 127.0.0.1:8191:8191 -e LOG_HTML=false \
  ghcr.io/flaresolverr/flaresolverr:v3.5.2
```

```toml
[http]
browser_backend = "flaresolverr"
flaresolverr_url = "http://127.0.0.1:8191/v1"
```

`UYEDIG_HTTP__BROWSER_BACKEND=flaresolverr` alone selects the mode with the
default loopback URL. For a service on another host, set
`UYEDIG_HTTP__FLARESOLVERR_URL` to its API URL on a private network or VPN.
On a shared container network, use the service name and omit the host port
mapping. Restrict access to trusted clients and restrict the service's browser
egress from reaching private services. The API loads URLs on the server's behalf.

The mode replaces the first permitted local browser in each HTML chain with
FlareSolverr and removes the remaining local browser steps. Ordinary HTTP and
API routes keep their configured behavior. Use `--html-transport httpx,flaresolverr,browser`
to select a local fallback for one lookup, or `--html-transport browser` to select
Patchright alone. With `browser_backend = "local"`, a saved per-source list can
also name `flaresolverr` explicitly when `http.escalation` allows it.

FlareSolverr receives public HTTP GET requests. Requests with credentials, custom
request headers, bodies, or an explicit source proxy route skip the remote step.
The service owns browser egress. The API connection itself is direct, independent
of Uyedig's proxy settings. FlareSolverr returns rendered HTML and a final URL
with unknown origin status. Its pages and blocks involving the remote step skip
the cache. Coverage varies by source. Phonica, Resident Advisor, WFMU and
1001Tracklists search with a POST; the native TRAWL policy carries those
requests, while the FlareSolverr-compatible API accepts only GET. CAPTCHA or
browser checks can still block access. Check the source's supported access
route before enabling it.

## Proxies

By default HTTP transports use proxy variables from the environment; browsers use their own proxy configuration. `.env` does not set proxy variables for other processes. Without the proxy variables, every transport leaves from one address. With an environment proxy on macOS, the browsers connect directly while httpx and curl_cffi use the proxy, so the two groups can meet different answers from the same site.

`UYEDIG_HTTP__PROXY` sets the proxy of every source, and `UYEDIG_SOURCES__<SOURCE>__PROXY` overrides it for one source. The value is `direct` or an `http://` or `https://` proxy URL with a port. Nodriver cannot use a proxy that requires a user name and password; it reports a configuration error in that case. `UYEDIG_HTTP__PROXY_BYPASS` is a JSON array of hosts that every transport connects to without the proxy, such as `["musicbrainz.org", ".musicbrainz.org"]`: a host matches itself, a leading `.` or `*.` adds only its subdomains, and `<local>` matches names without a dot. Loopback hosts never use the proxy. The list applies only to a proxy set in `UYEDIG_HTTP__PROXY` or a source's `PROXY`; with the environment proxy, `NO_PROXY` decides for httpx and curl_cffi, and the browsers connect as the system does. A redirect is routed by its own host, except in curl_cffi, which follows it on the route of the first host.  Bot protection can refuse a proxy's exit address; `UYEDIG_SOURCES__DEEZER__PROXY=direct` bypasses it for Deezer. `UYEDIG_HTTP__NODRIVER_BROWSER_PATH` selects a Chrome executable; `UYEDIG_HTTP__NODRIVER_SANDBOX=false` disables Chrome's sandbox only when explicitly chosen. On this Mac, system Chrome 157 fails external navigation with `ERR_INVALID_HANDLE`; Chrome for Testing 156 works with Nodriver when both settings are supplied.

A page refused on one route does not count as refused on another: changing a source's proxy, the browser window size, the extra Chromium switches, or the proxy bypass list ignores its cached `blocked` entries.

Patchright always uses a persistent profile, the configured directory or otherwise a temporary one: the page keeps the browser's own language, and uyedig sets no viewport; the User-Agent and Client Hints of a headless page are those of a windowed browser (below). Both transports get `UYEDIG_HTTP__BROWSER_WINDOW_SIZE` (default `1440x900`) as their window size; a headless browser also gets a virtual screen of that size, because its window would otherwise be clamped to 800x600. `UYEDIG_HTTP__BROWSER_ARGS` is a JSON array of extra Chromium switches that both transports append, and `UYEDIG_HTTP__PATCHRIGHT_SANDBOX=false` turns off Chrome's sandbox for Patchright. For a local browser check, set `UYEDIG_HTTP__BROWSER_HEADLESS=false` and `UYEDIG_HTTP__PATCHRIGHT_CHANNEL=chrome` after installing Chrome; `chromium`, the bundled Chrome for Testing, is the tested channel. Nodriver can use the same visible mode and its existing executable path setting. Browser transports navigate until the server's response commits and then read the page every quarter second: a page counts as ready once its document has finished parsing and it shows neither a challenge nor a missing required marker, and a document that does not get that far within `UYEDIG_HTTP__TIMEOUT` fails the step. The first document that replaces a challenge gets a fresh `UYEDIG_HTTP__TIMEOUT` of its own, within the adapter timeout, so a page whose challenge cleared late is not read while it is still parsing. A page that is not ready waits while it keeps changing, for at most `UYEDIG_HTTP__BROWSER_CHALLENGE_WAIT` seconds (default 10) shared by all browser steps of one request, so a source blocked in every transport still finishes inside the adapter timeout. A Cloudflare challenge that has not changed for 3 s ends the wait early; other challenges, such as AWS WAF, show the same page while they work and are waited for. Temporary profiles are removed when their browser closes. Use `--no-cache --timeout 60` when comparing browser transports on protected sources.

If Chrome leaves a tab at `about:blank` with `net::ERR_INVALID_HANDLE`, it has failed before loading the site's challenge. On this Mac, system Chrome 157 has that failure; Patchright with its bundled Chrome for Testing 156 (`patchright_channel=chromium`) loaded Bleep in both headed and headless modes. Use a separate profile directory when switching Chrome versions.

A `Uyedig` client keeps one browser per transport, launch settings, and proxy until it closes. All sources of all its lookups share it and open their pages in parallel; `uyedig.lookup()` and the command use one client for one lookup. The browser opens in the mode first requested: headless, hidden, or headed, in that order. When a source needs a later mode, because of its settings or a headed fallback, uyedig waits for the open pages to finish and reopens the browser in that mode. It then serves every source, including those that asked for an earlier mode, until the client closes. A browser that has stopped running is launched again.

When a headless Patchright or Nodriver page shows a challenge a visitor can complete, the source retries it in the headed browser and stays headed for the rest of the lookup. A refusal of the address, such as an Akamai block, is reported without a headed retry; for Deezer it depends on the network route (`UYEDIG_SOURCES__DEEZER__PROXY`). In a headed browser, a page that still shows a challenge a visitor can complete (a Cloudflare challenge or Turnstile, a captcha, or an AWS WAF, Fastly, or Sucuri challenge) after `browser_challenge_wait` is brought to the front; a refusal such as an Akamai or Cloudflare block page is reported at once. For a solvable challenge, the command prints `solve the challenge in the browser window: <url>` to stderr. The page then waits up to `UYEDIG_HTTP__HEADED_CHALLENGE_WAIT` seconds (default 60) for the challenge to be completed by hand. Challenged pages take the front one at a time; the others wait their turn. A page counts as ready only once its document has finished loading, so a page that reloads after a challenge is not read half-loaded. This applies both to sources configured headed and to the fallback. Every request served by a headed browser, browser launches, and any wait for the shared browser do not count toward the adapter timeout; headless and hidden requests do. Within the adapter timeout a challenge wait ends 2 s before it runs out, and no further browser transport is started when less time is left than `http.timeout`, so a source that stays challenged is reported as `blocked`. A headless source whose request was served by the already headed browser counts as headed for the rest of the lookup and is not retried as a fallback. Set `UYEDIG_HTTP__HEADED_FALLBACK=false` to report the source as blocked instead. Without a persistent profile, what the fallback obtains is lost when the client closes.

Hidden mode (`UYEDIG_HTTP__BROWSER_HIDDEN=true` with `UYEDIG_HTTP__BROWSER_HEADLESS=false`, or `--hidden`) runs the ordinary browser, with the same User-Agent and profile as a headed one, out of sight and without asking anyone to solve a challenge. Chrome starts with `--no-startup-window`, so it does not take the focus. Nodriver opens each page as a CDP hidden target, which has no window; the page is given the window size as its viewport, on the real screen at its real scale, and focus emulation keeps it visible with animation frames running. Patchright cannot drive hidden targets: uyedig starts its Chrome for Testing itself, attaches over CDP, opens one window minimized in the background, and loads every page in a background tab of it. That window is on screen for about half a second while it minimizes into the Dock, once per browser launch, and stays in the Dock until the browser closes. Hidden Patchright runs only the bundled `chromium` channel and no authenticated proxy. A challenged hidden page is not retried headed, and its requests count toward the adapter timeout. With `UYEDIG_HTTP__BROWSER_AUTO_SOLVE=true`, a hidden or headed page whose Cloudflare challenge has stopped changing gets a click on its Turnstile checkbox: the widget is found through its closed shadow root (Patchright locators; for Nodriver, `DOM.getDocument` with `pierce` and the widget's own frame target), the mouse approaches it in 20 steps, and it is clicked once with trusted input events, at most twice per page, without bringing the page to the front. While it is on, `UYEDIG_HTTP__BROWSER_SOLVE_WAIT` (default 20) replaces `BROWSER_CHALLENGE_WAIT`, because a click takes about 18 s from the page's load to its result. Headless pages are never clicked. Each click is traced as `http.solve`. A window placed beyond the displays is not an option on macOS: the system moves a titled window back onto a display, and Chrome takes the focus when its first window opens. On Linux, run the command under `xvfb-run -a`.

The command keeps a browser session between runs: its profiles default to `profiles/patchright` and `profiles/nodriver` in the user data directory (on macOS `~/Library/Application Support/uyedig/`), so two lookups that use the same browser transport must not run at the same time. The library default stays a temporary profile. To use another directory, set `UYEDIG_HTTP__PATCHRIGHT_PROFILE_DIR` or `UYEDIG_HTTP__NODRIVER_PROFILE_DIR` to it. Set only the transport you intend to use for that source, for example `UYEDIG_SOURCES__BEATPORT__HTML_TRANSPORTS='["browser"]'`. Run the first lookup with `--no-cache`: a challenged source opens the headed fallback, and the cookies obtained there go into the profile. Later headless runs reuse that transport's cookies and browser storage. A source with its own route, such as `UYEDIG_SOURCES__DEEZER__PROXY=direct`, uses a sibling profile (`<dir>-direct`, or `<dir>-<host>-<port>` for a proxy), because Chrome cannot open one profile twice and challenge cookies are tied to the network address. Without `UYEDIG_HTTP__BROWSER_MASK_HEADLESS`, headless Chrome reports `HeadlessChrome` in its User-Agent, so a site that ties its clearance cookie to the User-Agent may ask again in headless runs. Do not point either setting at your regular Chrome profile, share one directory between transports, open the same directory in two processes, or commit it. When no profile path is configured, the temporary-profile behavior above remains. Nodriver in hidden mode always uses a temporary profile and keeps no cookies between runs: started without a window, Chrome creates hidden targets only while some debuggable target exists, which on a reused profile is never the case. A profile can contain login credentials, and a previously solved challenge may still recur.

By default, with `UYEDIG_HTTP__BROWSER_MASK_HEADLESS=true`, a headless page presents the identity of a windowed browser instead of `HeadlessChrome`; set it to `false` for the browser's own identity as it is. A headed or hidden session of a kept profile writes what its first secure page reports to `uyedig-identity.json` in that profile: the User-Agent, the Client Hint brands and versions, platform, and architecture. A headless session of the same profile and browser gives each of its pages that identity before its first navigation, through `Emulation.setUserAgentOverride`. Without such a file, for example on the first run or with a temporary profile, the browser reads its own identity from a page of its own, `chrome://version/`, and loses the headless tokens: `HeadlessChrome` becomes `Chrome` in the User-Agent and a `HeadlessChromium` brand becomes `Chromium`. The window and the screen are never copied: a headless page keeps its virtual screen of the window size and its scale factor of 1. The User-Agent alone is not enough: an override without the Client Hints sends none, and `--user-agent` leaves the high-entropy ones empty. A kept identity that no longer matches the browser, after an upgrade, is removed and the browser's own is used for that run. Hidden Nodriver keeps the file in `UYEDIG_HTTP__NODRIVER_PROFILE_DIR` although its browser runs on a temporary profile.

All sources share per-host rate limits with jitter, bounded retries with backoff that honours `Retry-After` (a timed-out HTML request goes to the next transport instead, if there is one), a response size cap, and the response cache (`--no-cache` bypasses it).

The Patchright profile path is global: any current or future HTML source that selects the `browser` transport uses the same profile. Concurrent sources do not open that profile twice, because they share one browser and load their pages in parallel; the browser is not closed between requests. Hidden Nodriver is the exception to persistence: it runs on a temporary profile (above). API-only sources do not use a browser profile. A new site's cookies appear in the profile only after that site has been visited. To allow Patchright for every HTML source without selecting a source list, set `UYEDIG_HTTP__ESCALATION='["browser"]'`; each source still keeps its own transport order after this global filter.

For one lookup, `--headless`, `--hidden`, or `--headed` overrides shared and per-source browser modes, and `--html-transport browser,nodriver` sets the exact HTML transport order for every selected HTML source. The listed optional transports are allowed for that run even when `http.escalation` in `.env` is narrower; `httpx` runs only if listed. Omit the flags to use saved settings. For example: `uv run uyedig lookup "Burial - Untrue" --album --sources bleep --no-cache --timeout 180 --headless --html-transport browser,nodriver`. API requests always use httpx.

## Probing access

`scripts/probe_access.py` runs from the checkout. `fingerprint` shows
the identity a page sees from Patchright or Nodriver. `matrix` compares
page retrieval across transports and supports Markdown and JSON output.
Both require `--live` to reach the network. The raw matrix uses an
adapter's request shape and stops that source's series on refusal or
rate limiting. `--ladder` puts compatible transports in one client
under the source timeout. Select `httpx,flaresolverr` with
`--transports` and give the trusted API endpoint with
`--flaresolverr-url` to run with the CLI install. Use
`matrix --help` or `fingerprint --help` for the local browser options.

```bash
uv run python scripts/probe_access.py lookup-matrix --check
```

`lookup-matrix` validates the scenario corpus against the complete
registry offline by default. It checks both search and direct URL
coverage for each supported kind, including opt-in and unconfigured
adapters. Run with `--live` for permitted scenarios. Add `--force-live`
to run scenarios that carry a `live_skip` entry, such as Rate Your Music,
WhoSampled and Beatport. `--force-live` still requires
`--live` and does not bypass missing credentials, an unavailable seed, a
halted source or any other stop rule. Select individual adapters and
scenarios with repeatable `--source` and `--case` options. Use `--config`
for the same operator TOML as the CLI. The matrix loads credentials
through ordinary Uyedig settings.

The four lookup modes disable the response cache and retries. `native-http`
uses httpx. `server` uses the selected remote browser backend and keeps
the configured HTML order. `remote-html` uses that backend as the sole
HTML transport and keeps normal API requests on httpx. `trawl` selects
the native TRAWL backend independently of the configured backend, sends
every HTML request through TRAWL and keeps every API request on httpx; it
does not make TRAWL a transport for API-only adapters. Set
`--trawl-url http://trawl:8191/scrape` or
`--flaresolverr-url http://trawl:8191/v1` to select a protocol and endpoint.
Without an endpoint flag, the matrix uses TRAWL when configured and
FlareSolverr by default. Select modes with repeatable `--mode` options.

One source runs at a time in first-appearance order. A live run leaves at
least two seconds before the next scenario lookup of the same source and
pauses 30 seconds after a refusal, challenge or rate-limit stop before it
continues. Source rate limits still space the individual requests inside
a lookup. A refusal, challenge or rate limit stops the affected source
across scenarios and modes. The matrix treats MusicBrainz HTTP 503 as
throttling. Requests withheld by an access guard appear as
`access_skipped`, with zero network attempts if the guard intervened
before the first send. A failed or halted seed that prevents the target
lookup appears as `seed_unavailable`. The Markdown summary shows fetch,
parse and fact results separately, followed by one Attempts row per
exchange with its method, tier, final URL, origin status, session and
reuse, challenge and responding transport. `--format json` includes the
request sequence, responding transport, timings and provenance
attribution for each case. Request selectors can match public API query
parameters internally. Reports omit those parameters. Unknown origin
statuses are `null`.
`--json PATH` and `--markdown PATH` write either report to disk.

The [FlareSolverr compatibility results](flaresolverr-compatibility.md)
record live API, controlled Compose, and fixture evidence for the
source registry.

`scripts/check_load_window.py` serves a challenge that clears after the fetch timeout and a slowly streamed page on 127.0.0.1, fetches them through Patchright and Nodriver, and prints each read of the page; `--control` drops the fresh load window to show the head-sized page being accepted without it.
