# Requests and the client

An application that looks up many records asks for the data it needs, not for sources, and keeps one client for its whole life. `uyedig.lookup()` remains the one-call form.

## Request

```python
from uyedig import Capability, EntityType, RelationKind, RelationLimit, Request

request = Request(
    query=query,
    facets=frozenset({Capability.TAGS, Capability.RELATIONS, Capability.PREVIEWS}),
    tags_per_source=8,
    relations=(
        RelationLimit(kind=RelationKind.SIMILAR, target=EntityType.RECORDING, per_source=15),
        RelationLimit(kind=RelationKind.SIMILAR, target=EntityType.ARTIST, per_source=8),
        RelationLimit(kind=RelationKind.SIMILAR_ARTIST_RECORDING, per_source=16),
        RelationLimit(kind=RelationKind.MEMBER, per_source=6),
        RelationLimit(kind=RelationKind.ASSOCIATED, per_source=6),
    ),
)
```

| Field | Meaning |
|-------|---------|
| `query` | The record, as for `lookup()`: a `TrackQuery`, `AlbumQuery`, `ArtistQuery`, `LabelQuery`, or `UnresolvedQuery`; `parse_query(text, kind, isrc=...)` builds one and adds a known ISRC to its `ids` |
| `facets` | Kinds of facts wanted (`Capability`); unset means all of them |
| `tags_per_source` | At most this many tags from each source, in merge order; unset means no cap |
| `relations` | Relation kinds wanted, each with an optional target type and a cap per source; unset means every kind without a cap, an empty tuple means none |
| `artwork_min_size` | Smallest width and height of an image, in pixels; needs the `artwork` facet; unset means no minimum |

Facets are the adapter capabilities: `identity`, `links`, `previews`, `tags`, `credits`, `texts`, `relations`, `metrics`, `artwork`. For artists and labels, texts include biographies and profiles, tags include genres, and links can point to service pages. Artist metrics include Last.fm listener and scrobble counts. Artist relations include members, labels, similar artists, aliases, and main releases (`release`). Label relations include aliases, parent labels, sublabels, and catalogue releases (`label_release`). The `credits` and `previews` facets apply to tracks and albums. Previews are links with a `preview_url` (iTunes, Spotify, Deezer, Bandcamp). Bandcamp's preview is a signed stream URL that expires about a day after the page was fetched. Artwork is cover images (MusicBrainz through the Cover Art Archive, iTunes, Deezer, Bandcamp, Spotify, Discogs) and photos of artists and labels (Discogs, Bandcamp). On the command line, `--facets tags,previews` sets `Request.facets` and `--artwork-min-size 1000` sets `Request.artwork_min_size`.

### Which sources run

The configuration (`default_sources`, `include`, `exclude`) decides which sources *may* run; the request decides which of them are *needed*:

- The identity pass (MusicBrainz) always runs, because later passes rely on its identifiers, and so does the adapter that reads a query URL.
- Other adapters run only when one of their capabilities is among the requested facets other than `identity`. Every adapter that runs still offers a candidate, so the identity is confirmed by all of them through the usual matching gate.
- An adapter may skip requests for facts nobody asked for: `LookupContext.wants(capability)` tells it which facets were requested.

### What the dossier keeps

After the merge the dossier is trimmed to the request. `identity`, `errors`, and `query` are always kept. A facet that was not requested leaves its list empty. With `previews` but not `links`, only links that have a `preview_url` stay. Relations not listed in `relations` are dropped; a listed kind keeps at most `per_source` relations per source, target type, and kind, in merge order. A relation confirmed by several sources counts against the cap of its first source. Links that several sources give are merged by URL; a `preview_url` from any of them is kept.

With `artwork_min_size`, each source that offers several renditions of an image (the Cover Art Archive, iTunes, Deezer, Bandcamp, Spotify) picks the smallest that reaches the minimum. When none reaches it, it gives its original upload when it has one (Cover Art Archive, Bandcamp), whose size is unknown, else its largest rendition. The trimmed dossier then drops every image with a known width or height below the minimum; an image of unknown size is kept, and comes after the sized ones in its group (see [Output](output.md#artwork)).

### Hints

A query may state what else is known about the record or artist meant, so a lookup can tell same-named ones apart. All hints are optional, and blank text counts as absent. An `AlbumQuery` takes details of the release:

```python
from uyedig import AlbumQuery, ReleaseType

query = AlbumQuery(
    artist="Autechre", title="Amber", year=1994, label="Warp", release_type=ReleaseType.ALBUM
)
```

The hints are `barcode`, `catalog_number`, `label`, `year`, `release_type` (`album`, `ep`, `single`, `compilation`), `country` (a name or ISO code), and `format` (such as `Vinyl`).

A compilation's artist may be written `VA`, `V.A.`, `V/A`, `Various`, `Various Artist`, or `Various Artists`; all compare equal. For an album, sources are searched as `Various Artists`, Discogs as `Various`, and Bandcamp, which credits a compilation to its label's account, by title and `label`. Without a `label` hint, Bandcamp accepts only a release credited to various artists.

A `TrackQuery` takes `album` (the title of a release with the track), `label`, `year`, and `duration` in seconds; a difference of up to 3 seconds agrees and one over 10 differs. A known [ISRC](#isrc) is stronger than any of them.

Hints only rank the records that already match the artist and title. They are compared in the order above, so a barcode outweighs all the others; for each, a record that agrees goes before one that does not state it, and that one before a record that differs. A record that contradicts every hint is still found when it is the only match. Without hints, nothing changes.

Each source ranks by what its search results list:

| Source | Album | Track |
|--------|-------|-------|
| MusicBrainz | all | album, year, duration |
| Discogs | all | album, label, year |
| Beatport | barcode, catalog number, label, year | all |
| SoundCloud | barcode, year, type | all |
| Spotify | year, type | album, year, duration |
| iTunes | year | album, year, duration |
| Deezer | type | album, duration |
| Juno, Hard Wax, Phonica, Bandcamp | none | album |

Other sources ignore them.

MusicBrainz, Discogs (with a token), and Spotify also search by the hints before their ordinary search, which costs a few more requests. For an album that is at most two for MusicBrainz, three for Discogs, and one for Spotify (a barcode); Discogs then reads the release that fits rather than the main release of its master. For a track it is one for MusicBrainz, and for Discogs one search and one release, which counts only when it lists the track. MusicBrainz describes the track by its release that agrees with the hints, if there is one.

`parse_query(text, kind, hints={"year": 1994})` adds hints to the query it builds; a hint that is wrong or does not fit the kind is an `InvalidHintError`. On the command line each hint has an option; see [Getting started](getting_started.md).

An `ArtistQuery` takes `release`, the title of a release of theirs. MusicBrainz and Discogs then look for that release by that artist first and take the artist it credits, which tells namesakes apart; it costs one request more on MusicBrainz and two on Discogs. Nothing is searched when the artist's identifier is already known, and without such a release the name is searched for as usual.

### ISRC

A track query may carry the ISRC the caller knows (`IdKind.ISRC` in the query's `ids`, normalized to 12 uppercase characters; a malformed one, or one on an album, artist, or label query, is rejected). MusicBrainz looks it up before searching, and Spotify searches by it. It is input, not a fact: the dossier's `identity.isrcs` lists only ISRCs that sources report.

## Client

```python
from uyedig import Uyedig, LookupConfig

async with Uyedig(LookupConfig(...)) as client:
    dossier = await client.lookup(request)
    other = await client.lookup(query, include=["core"])
```

`Uyedig` opens the response cache, the per-host rate limiters, and the shared browsers once, and closes them on exit. Lookups may run concurrently: they share the rate limiters, so MusicBrainz is asked at most once a second across all of them. Adapters and their HTTP clients are built for each lookup, so state that belongs to one lookup (access tokens, escalation level, headed browser fallback of a source) does not leak into the next; a shared browser reopened headed stays headed until the client closes. `client.lookup()` accepts a `Request` or a bare `Query` (all facets), and `include`/`exclude` like `uyedig.lookup()`.

`uyedig.lookup(query_or_request, config, include=..., exclude=..., transport=...)` opens a client for one call.


### Resuming a lookup

`Uyedig.lookup` accepts a synchronous `on_checkpoint` callback. It receives
an `AdapterCheckpoint` after each newly finished adapter releases its slot.
Save each entry with `model_dump_json()` and load it with
`AdapterCheckpoint.model_validate_json()`. Keep one entry per pass, source,
and context key for the lookup, replacing the older entry if the key repeats.
Keep saved entries when resuming because the callback only emits new work.

Pass the saved entries as `resume` with the original request and equivalent
source selection. Uyedig checks the schema, request, effective source set,
and package version before any adapter makes a request. It reuses terminal
outputs, reruns unsuccessful or missing work, and rebuilds the input to each
later pass. When that input changes, the affected adapters run again. Merge
and request trimming then produce the ordinary dossier.

### Rate-limit windows

When a host returns HTTP 429 with a valid `Retry-After`, Uyedig saves the
deadline in the response cache's SQLite file. Clients using the same file
share that deadline, including across batch runs and resumed lookups. Cache
hits still work. Requests for an affected host wait until the deadline passes
when the wait is at most `http.max_retry_wait` (60 s) and fits in the time the
source has left. If another request extends the window meanwhile, they wait
again, up to about `http.max_retry_wait` in total. Otherwise they fail at once,
before sending, with `RateLimitedError`, the message `asked to wait N s`, and
the deadline in `retry_at`. The dossier reports this as a `rate_limited` error.

The request that receives the 429 retries under its usual retry policy, within
the same two limits. When the wait before a retry after a 5xx or network error
does not fit in the source's remaining time, the source reports that error at
once instead of a timeout. After a deadline passes, requests can
proceed and the first HTTP success clears the expired window. Windows are
per hostname, so Spotify's API and token endpoint have separate windows.
The check applies to URLs requested by Uyedig. Transports handle their own
redirects.

With `cache.enabled = false` or no `cache.path`, Uyedig uses its in-process
pacing and retries without saving rate-limit windows.

## Catalog transitions

Call these methods explicitly to follow a catalog lead from a known identifier.
Each call uses one source and the existing cache, rate limits and diagnostics.

```python
from uyedig import Uyedig, IdKind

async with Uyedig() as client:
    tracks = await client.release_tracklist(IdKind.MUSICBRAINZ_RELEASE, release_id, limit=20)
    discogs_tracks = await client.release_tracklist(IdKind.DISCOGS_RELEASE, discogs_release_id)
    performances = await client.work_performances(work_id, limit=20)
```

`release_tracklist()` takes the ID of a specific edition. MusicBrainz returns
medium and printed track positions, track titles and credits, separate release
track and recording IDs, and ISRCs when provided. Discogs returns positions and
credited names, including the parts of index tracks. When Discogs gives no
track-specific credit, the enclosing credit applies. Discogs entries carry the
release URL as provenance. [MusicBrainz API](https://musicbrainz.org/doc/MusicBrainz_API) and [Discogs tracklist guidelines](https://support.discogs.com/hc/en-us/articles/360005055373-Database-Guidelines-12-Tracklisting).

`work_performances()` takes a MusicBrainz Work ID. The result has a work identity
and entries with their own recording IDs, titles, artists, version details, and
relationship attributes such as `cover` and `live`. A blank attribute list
reflects the source relationship.

Both methods return a `CatalogExpansion` with the looked-up `entity`, the ordered
`items`, a `truncated` flag for the requested limit, and source `errors`.
The limit defaults to 50 and accepts values from 1 through 100. If coverage is
missing, inspect `errors` even when the release or work identity is present.
