# Run Journal

Every `uyedig` call (`lookup` and `sources`) leaves a journal entry, so that a wrong match, a rejected candidate, a blocked source, or a crash can be found later and its cause read from the log.

## Files

The journal lives in the user log directory (`UYEDIG_RUNS__DIR` moves it; `UYEDIG_RUNS__ENABLED=false` turns it off):

```
<log dir>/
├── runs.jsonl                         # one summary line per run
├── runs.lock                          # held while the index changes
└── runs/2026-11-13/
    └── 20261113T153012Z-a1b2c3.jsonl  # every event of that run
```

Runs older than `UYEDIG_RUNS__RETENTION_DAYS` (90; 0 keeps them forever) are deleted when a new run starts. Response bodies are not stored: each request records its size and SHA-256, and the bodies stay in the response cache until it expires. Secrets are masked in the recorded settings and removed from URLs.

## Command

```bash
uyedig runs                       # the latest 20 runs, newest first
uyedig runs --failed              # runs that did not end with a match
uyedig runs --no-match            # a source's candidate was rejected, or nothing matched
uyedig runs --source discogs      # discogs answered something other than ok
uyedig runs --kind blocked        # any source was blocked (timeout, not_found, no_match, ...)
uyedig runs -q stronger -n 50     # query or identity contains "stronger"
uyedig runs a1b2c3                # timeline of one run: start of its id or of its random suffix
uyedig runs a1b2c3 --full         # also the merges run between passes
uyedig runs a1b2c3 --format json  # the raw events
```

The timeline shows the query, the selected and skipped sources, then each pass with its context and, per source, its HTTP requests, every comparison with its artist and title scores and the checks that failed, the search hits it kept, and its outcome; then the final merge's verdict per source and the run's errors.

## Summary line

| Field | Meaning |
| --- | --- |
| `run_id`, `started_at`, `duration_ms` | identity and timing |
| `command`, `argv`, `label`, `version` | what ran |
| `outcome`, `exit_code` | `ok`, `nothing_matched`, `usage_error`, `crash`, or `interrupted` |
| `query`, `kind`, `found`, `identity` | what was asked and what was found |
| `sources` | each source's status: `ok` or an error kind (`no_match`, `blocked`, `timeout`, `not_found`, `skipped`, ...) |
| `errors`, `discrepancies`, `warnings` | reasons, disagreeing identity fields, warnings logged |
| `file` | the run's event file, relative to the journal directory |

## Events

Each event line holds `event`, `level`, `logger`, `timestamp`, `run_id`, and the `source`, `pass`, and `stage` it happened in.

| Event | Fields |
| --- | --- |
| `run.start`, `run.settings`, `query.parsed` | arguments, version, platform; settings; the parsed query |
| `lookup.selected`, `lookup.resolver`, `lookup.kind_adopted` | ready, skipped (with reasons), unsupported (no lookup of the query's kind), and unselected sources; the URL resolver; the kind it found |
| `pass.start` | sources of the pass, the record kind it dispatches on, the sources without a lookup of that kind, and the context it starts from |
| `http.request` | method, URL, status, cache `hit`/`miss`/`blocked`/`off`/`stale`, `origin_not_modified` when Beatport recovery starts after a 304, transports, route of the last transport (`environment`, `direct`, the remote transport name, or the proxy without credentials; absent when no transport ran), attempts, duration, size, SHA-256, the `Server` header, error; after a remote HTML step, `remote`: method, tier, origin status, session and reuse, challenge and reason, blocked-evidence flag, and redacted redirect chain; for a refusal other than 404 and not a known challenge, `snippet`: the first 160 characters of the body for transports other than TRAWL; a request cut off by the source's timeout is recorded too, with a `CancelledError` error and no status |
| `http.trawl` | native API method and status, known origin status, winning tier and fetch method, total and per-tier timings in milliseconds with each tier's reason, served session and reported reuse, challenge and its TRAWL reason, whether blocked evidence was returned, and the redirect chain |
| `http.retry`, `http.challenge`, `http.step_dropped`, `http.step_failed`, `http.step_skipped` | retries with their cause and delay; bot challenges with the transport and route; unavailable transports; transports that failed to start; browser transports not tried because less adapter time was left than one page load (`http.timeout`) |
| `http.headed_fallback`, `http.page_incomplete` | a challenge retried in a visible browser; a page without its required state |
| `http.solve` | a click on the checkbox of a Cloudflare challenge (`browser_auto_solve`): page, transport, attempt |
| `match.compare` | reference and candidate (artist, title, kind, version, known details as `hints`; for an artist or label: name, kind, ids), scores (`artist_score` and `title_score`, or `name_score`), verdict, failed checks (`artist`, `title`, `kind`; `name`, `ids`) |
| `search.pick`, `search.ranked` | search hits with their verdicts (and `hint_rank` for a query with hints) and the one picked |
| `parse.unrecognized`, `wfmu.truncated` | URL, title, and a snippet of a page the parser does not recognize; WFMU playlists left unread when time runs out |
| `adapter.end` | outcome, errors, candidate, fact counts, duration, time waited for a slot |
| `merge.reference`, `merge.judge` | the merge's reference; verdict and scores per source |
| `run.crash`, `run.end` | traceback; the summary line and the final dossier (`UYEDIG_RUNS__DOSSIER`) |

The names are the values of `uyedig.TraceEvent`; `trace()` accepts only its members. Other library debug messages and warnings of other libraries, such as httpx, are recorded too.

## Queries

Run these in the journal directory: `~/Library/Logs/uyedig` on macOS, `~/.local/state/uyedig/log` on Linux, `%LOCALAPPDATA%\uyedig\Logs` on Windows.

```bash
# Rejected candidates and their scores, across all runs
cat runs/*/*.jsonl | jq -c 'select(.event == "match.compare" and .verdict == "no_match")
  | {source, candidate, artist_score, title_score, failed}'

# How often each source ends in each status
jq -r '.sources | to_entries[] | "\(.key) \(.value)"' runs.jsonl | sort | uniq -c | sort -rn

# Slowest requests
cat runs/*/*.jsonl | jq -c 'select(.event == "http.request") | [.duration_ms, .source, .url]' | sort -rn | head
```

## In the Library

`lookup()` never writes files. An application journals its own runs with `uyedig.logs.run_journal()`; concurrent runs in one process write separate files:

```python
from pathlib import Path

from uyedig import EntityKind, lookup, parse_query
from uyedig.logs import RunLogSettings, run_journal


async def find(text: str) -> None:
    async with run_journal(RunLogSettings(dir=Path("journal")), label="batch") as run:
        dossier = await lookup(parse_query(text, EntityKind.TRACK))
        run.record(dossier)
```

While a journal is open, the `uyedig` logger is at DEBUG and does not propagate; the application's handlers still receive the records at the level they received before. Without a journal, the same events reach the application's own logging as DEBUG records whose fields are in the `uyedig` attribute of the record (`setup_logging()` renders them).
