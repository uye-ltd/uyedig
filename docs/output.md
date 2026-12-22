# Output

A lookup returns a `Dossier`. `uyedig --format json` prints it as JSON (`Dossier.model_dump_json()`), `--format markdown` as Markdown, and `--format pretty` as rich sections in the terminal. The JSON Schema is on the [Schema](schema.md) page.

## Provenance

Every fact has `sources`: a list of `Provenance(source, url)`, where `source` is the adapter name (`musicbrainz`, `discogs`, …) and `url` the page or API resource the fact was read from. When several sources give the same fact, it appears once with all of them. Nothing is inferred: a field no source filled stays empty (`null` or `[]`).

## Identity

`identity` describes the exact record that was found. Its fields depend on `kind`: a track or album (or a URL whose kind no source found) has a `RecordIdentity`, an artist an `ArtistIdentity`, a label a `LabelIdentity`. All three have `kind`, `external_ids`, and `discrepancies`.

| Field | Content |
|-------|---------|
| `kind` | `track` or `album`, or `null` when no source told |
| `artist`, `title`, `date` | Sourced values: `{"value": …, "sources": […]}`; `date` is an ISO date, possibly partial (`1997`, `1997-05`) |
| `version` | `kind` (`original`, `remix`, `live`, `demo`, `cover`, `instrumental`, `acoustic`, `edit`, `extended`, `dub`, `alternate`, `reissue`, `remaster`) and `detail`, the marker it came from (`Todd Terry Remix`) |
| `bpm`, `key` | Sourced tempo in beats per minute and musical key as a source gives it (`A Minor`, `8A`) |
| `labels` | Label name and catalog number, with sources |
| `isrcs`, `upcs` | Sourced codes |
| `copyrights` | Sourced ℗ (phonographic) and © lines; the same line written with `(P)`, `℗`, or `Copyright` merges into one |
| `external_ids` | IDs in other namespaces: MusicBrainz, Discogs, Wikidata, Bandcamp, Spotify, Apple Music, Deezer, SoundCloud, Beatport |
| `discrepancies` | Fields on which sources disagree, each with every value and its sources |

The release labels list uses `self-released` for `Not On Label`, `self-released`, and `self-published` spellings. The entry carries its sources and any reported catalog number. Distinct catalog numbers have separate entries. Self-releases have no label relation for this category.

An artist or label identity can have a sourced `name`, `disambiguation` to tell namesakes apart, `country`, `location`, and `begin` and `end` dates. Dates use ISO format and may be partial. The `location` field preserves the profile's wording, such as `London, UK` on Bandcamp. An artist can also have a sourced `type` (`person`, `group`, `orchestra`, `choir`, `character`, `other`). `found` is true when a source gave the title or name.

The `bandcamp_account` external ID is the account hostname, such as `warprecords.bandcamp.com`. It links an artist or label identified by MusicBrainz to its Bandcamp account when both sources give the same account address.

Candidates are compared with the query text, or for a URL query with the URL's own page. Among accepted candidates, the value given by the most sources becomes the identity, and every disagreement on artist, title, version, date, tempo, key, or an ID is kept in `discrepancies` instead of being resolved silently.

### Versions are never mixed

Each source's candidate is compared with the query by artist and base title, and its version separately. A candidate for the same work in another version (the original of a remix, a live take, a remaster) contributes none of its facts. It becomes a relation of kind `other_version`, with the version in `note`, and a `version` discrepancy. A candidate that matches neither becomes an error of kind `no_match`. Album and track never match each other, and a title alone never matches. An artist or label candidate matches by identifier when it shares a namespace with the reference (two MusicBrainz artist IDs that differ are two namesakes), otherwise by name; records, artists, and labels never match each other, and name disagreements on country, dates, type, or disambiguation are kept in `discrepancies`.

Mix names are versions: `Original Mix` is the original, `Extended Mix`, `Club Mix`, and `12" Version` are `extended`, a plain `Dub` is `dub`, and `Radio Edit` or `Single Edit` is `edit`. A remixer's cut (`Todd Terry Remix`) or a named edit (`Kode9 Edit`) is a `remix` with its name as `detail`; remixes by different people, and an extended, radio, dub, instrumental, or intro cut of one remix, are different versions. Tempos agree when they round to the same whole beat; keys agree across notations (`A Minor`, `Am`, Camelot `8A`, Open Key `1m`) and enharmonic spellings.

## Facts

Facts have a `scope`: `recording`, `work`, `release`, `release_group`, `artist`, or `label`. Lists are ordered with the narrowest scope for the queried kind first, so facts about this recording or release come before artist-wide ones, and for an artist or label query the artist's or label's own facts come first.

| List | Item fields |
|------|-------------|
| `tags` | `name`, `kind` (`genre`, `style`, `mood`, `theme`, `descriptor`, `tag`, `secondary_genre`), `weight` (0–1, the source's own weighting, when it has one) |
| `credits` | `role`, `name`, `detail` (instruments or tracks the credit covers) |
| `texts` | `kind` (`review`, `editorial`, `label`, `shop`, `wiki`, `user`, `broadcast`, `lyrics`), `body`, `title`, `author`, `publication`, `date`, `rating` (`value`, `scale`, `text`), `language` |
| `relations` | `kind`, `target` (`type`, `name`, `artist`, `date`, `url`, `ids`), `note` |
| `metrics` | `kind` (`listens`, `listeners`, `likes`, `reposts`, `popularity`, `user_score`, `rating_votes`), `value`, `scale` (highest possible value, when bounded) |
| `links` | `service`, `url`, `target` (`track`, `album`, `artist`, `label`, `other`), `preview_url` |
| `review_links` | `publication`, `url`, `sources`; review pages passed to later press lookups |
| `artwork` | `kind` (`front`, `back`, `artist`, `other`), `url`, `width` and `height` in pixels when known, `thumbnail_url` |

An episode genre tag has `context_url` set to the episode URL. It describes the episode, not the recording, and does not merge with the recording's own genre tag.

A `broadcast` text is a radio host's note on a play, with the host as `author` and the station and program as `publication`. Metrics are counts or scores one source reports, such as Spotify's `popularity` on a scale of 100; they are never combined across sources. A `label` text is also what the uploader of a SoundCloud upload wrote about it, with the uploader as `author`.

Relations to the same target from several sources merge into one, with every source, and the merged target keeps the artist, date, URL, and IDs any of them gave. Broadcasts and mixes are also told apart by date.

Shop and label texts that reprint one press release are merged into one text with every source: copies equal after normalization, a copy cut short with an ellipsis, or two copies of at least 20 words whose five-word sequences overlap by 80% or more. The longer body is kept, and the text is a `label` text when any copy is one. Shorter copies merge only when they are equal.

A score without review text (a ratings template on Wikipedia, a Wikidata review score) is a `review` text with an empty `body`, a `publication`, and a `rating`.

Relation kinds are directional:

| Kind | Target |
|------|--------|
| `member`, `project` | Band members; other projects of the artist or its members |
| `associated` | Other related artists from MusicBrainz; `note` holds the relation type and its attributes, such as `supporting musician: guitar`, `subgroup`, `tribute`, or, for a label, `label founder` and `recording contract` |
| `alias` | Another name for the queried artist or label. The `note` can give the alias type, such as `Legal name` |
| `label` | A record's label or an artist's record label |
| `label_release` | An entry in the queried label's catalogue, or another release on a track or album's label |
| `parent_label` | The parent or owner of the queried label |
| `sublabel` | A subsidiary or imprint of the queried label |
| `release` | An entry in the source's selection of main releases by the queried artist, such as an official MusicBrainz album or an album on the artist's Bandcamp account |
| `appears_on`, `compilation` | Releases and compilations containing the record |
| `mix`, `broadcast` | DJ mixes and broadcasts containing it |
| `co_played` | Recordings directly before or after it in a radio episode or DJ set |
| `cover_of`, `covered_by` | The original it covers; covers of it |
| `remix_of`, `remixed_by` | The original it remixes; remixes of it |
| `samples`, `sampled_by` | What it samples; what samples it |
| `interpolates`, `interpolated_by` | What it replays or borrows from without sampling; what does so with it |
| `reposted_by` | Accounts that reposted the upload (SoundCloud) |
| `charted_by` | DJ charts that list the track, with the DJ as the target's artist (Beatport) |
| `charted_in` | Charts that rank the record; `note` holds the position (Rate Your Music) |
| `similar` | Similar records or artists according to a source |
| `similar_artist_recording` | Recordings by artists similar to the record's artist (ListenBrainz LB Radio), with `artist` scope |
| `other_version` | Another version of the same work, kept apart from the identity |

ListenBrainz and Last.fm similarity relations carry a `similarity_observations` list. Each entry
has `provenance`, the source's unrounded `score` (or `null` when absent), and the one-based
`rank` within its response list. LB Radio uses the order of all recordings across the response
groups before filtering and title resolution. A merged relation retains each source's observations,
including their original ranks after request limits are applied. Last.fm's display `note` still
rounds the match score to two decimal places.

Sample relations can carry `recording_offset` and `target_offset` in seconds, plus an `element` label. An absent value is left empty.

### Artwork

`artwork` lists cover images, and photos or other images of artists and labels, from every source that gives one, so a consumer can offer several to choose from. `url` is a publicly fetchable image at the largest size the source offers, or at the size `artwork_min_size` asked for ([Requests](requests.md)); `thumbnail_url` is a smaller rendition. The Cover Art Archive URL redirects to the Internet Archive. `width` and `height` are set only when the source states them (Deezer, Spotify, Discogs); a URL that names a rendition (Cover Art Archive, iTunes, Bandcamp) does not tell the image's real size. Images with the same URL merge into one with every source, keeping the first known size and thumbnail; the same cover from different sources stays separate, as each source serves its own file.

Images are ordered by `kind` (`front`, `back`, `artist`, `other`), then by scope as other facts are, then images with a known size before those without, largest area first, then in source order: the source that read the query URL, MusicBrainz, then the enrichment sources in registry order (Spotify, iTunes, Deezer, Discogs, Bandcamp).

Genius song lyrics appear as a full `lyrics` text with `work` scope when the page contains them. JSON, Markdown, and terminal output retain the complete text.

## Errors


`errors` lists sources that contributed nothing or only part of what they could. Each has `source`, `kind`, `reason`, and sometimes `url` and `status`, the HTTP status of the failed response. A `blocked` error also has `access` with the API flag, configured HTML transport order, and browser mode of that lookup. Terminal and Markdown errors show this in an Access column.

| Kind | Meaning |
|------|---------|
| `skipped` | A required setting or extra is missing, or nothing earlier in the lookup gave the source a way in |
| `failed` | Unexpected response or exception (logged with its traceback) |
| `timeout` | The source, or one of its requests, ran out of the source's `timeout` or `adapter_timeout` (`--timeout`) |
| `blocked` | Bot protection refused the page after the escalation ladder; `(cached)` when the refusal is remembered from an earlier run |
| `rate_limited` | The source kept answering 429, or asked to wait longer than `http.max_retry_wait` or the time it had left; `retry_at` says when to try again, if known |
| `not_found` | The source has no such record |
| `no_match` | The source found something, but not this record |
| `unsupported` | No selected source looks up records of the query's kind; its `source` is `uyedig` |

Sources excluded with `--exclude`, left out of `--sources` or of the default set, or disabled in settings produce no error. A failing source never stops the others and never raises out of `lookup()`.

## Exit codes

| Code | Meaning |
|------|---------|
| 0 | A source identified the record (`identity.title`, or `identity.name` for an artist or label, is set) |
| 1 | Unexpected error |
| 2 | Usage or configuration error |
| 3 | Nothing matched the query |
