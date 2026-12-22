# Link validation

> **Purpose:** Link validation checks the download links of the plugins' results in parallel, because sites often list dead, expired or blocked download URLs.
> **Status:** current
> **As of:** 7904c659

## Purpose

Link validation checks the download links of the plugins' results in parallel, because sites often list dead, expired or blocked download URLs.
It runs before a Torznab page is answered and as each plugin's results arrive in a Stremio search; dead links go, a dead primary link gives way to a live alternative, and a result without a live link is dropped.

## How it works

### Where it runs

Both callers pass a plugin's results through `HttpxSearchEngine.validate_results()`, behind the domain's `SearchEnginePort`; plugins never call it themselves, and the validator, `HttpLinkValidator`, is an infrastructure detail of the engine.

- `TorznabSearchUseCase` validates the results in order, `limit` at a time, until `offset + limit` valid ones exist; an exception becomes `TorznabExternalError` (502 in `dev` and `test`, an empty feed with 200 in `prod`).
- A later Torznab page checks the cached results' links again, and the validator's result cache answers the ones checked before.
- `PluginSearchRunner` validates each plugin's results of a Stremio search after its episode filter.
- In Stremio, `stream_converter.py` keeps only `validated_links` from a result's `download_links` when non-empty, so dead alternatives rejected by validation (or left out by a pre-validated plugin) do not reach the hoster resolvers. A validation rejection, including a timeout or unreachable-host skip, is final for an alternative once another link keeps the result.

### The pipeline

```mermaid
flowchart TD
    IN[a plugin's results] --> PRE{validated_links already set?}
    PRE -- yes --> OUT[validated results]
    PRE -- no --> COL[collect the unique URLs: download_link and download_links]
    COL --> NONE{any URL?}
    NONE -- no --> ALL[no_download_links_to_validate: return them unfiltered]
    NONE -- yes --> URL[each URL, in parallel]
    URL --> HTTP{http or https?}
    HTTP -- no --> BAD[invalid]
    HTTP -- yes --> CACHE{cached outcome?}
    CACHE -- yes --> USE[use it]
    CACHE -- no --> HOST{host marked unreachable?}
    HOST -- yes --> BAD
    HOST -- no --> BUSY{host marked rate-limited?}
    BUSY -- yes --> LIVE[valid, unchecked, not cached]
    BUSY -- no --> HEAD[HEAD, redirects followed]
    HEAD -- connect error --> MARK[mark the host unreachable] --> BAD
    HEAD -- below 400 --> GOOD[valid]
    HEAD -- 429 --> RL[mark the host rate-limited] --> LIVE
    HEAD -- another status of 400 or more, timeout, other error --> GET[streamed GET, body not read]
    GET -- below 400 --> GOOD
    GET -- 429 --> RL
    GET -- otherwise --> BAD
    GOOD --> APPLY[per result: valid links in order, promote an alternative, drop a result without one]
    BAD --> APPLY
    USE --> APPLY
    LIVE --> APPLY
    APPLY --> OUT
```

1. A result whose plugin filled `validated_links` passes unchecked: plugins behind an anti-bot wall (animeloads behind DDoS-Guard) do so, since a check through httpx would fail for them.
1. The other results' URLs (`download_link` and every `download_links` entry, a dict with a `link` key or a plain string) go into one `validate_batch()` call.
1. Without a single URL, `no_download_links_to_validate` is logged and the results are returned unfiltered.
1. `validate_batch()` checks each unique URL once, in order, and marks a string without `http://` or `https://` invalid without a request; all of them run through `asyncio.gather`, bounded by the semaphores.
1. Each result keeps its valid links in a fixed order: the primary `download_link` when valid, then the `download_links` entries in their order, duplicates skipped.
1. A dead primary link gives way to the first valid alternative, so the Torznab `<guid>` names a working link (`alternative_link_promoted`).
1. A result without a valid link, or with an empty `download_link`, is dropped; the answer lists the unchecked results first, then the validated ones.

The valid links become the CrawlJob's links ([Torznab and CrawlJobs](torznab-and-crawljobs.md#the-crawljob)).

### HEAD, then GET

`HEAD` comes first because it downloads no body.
A status of 400 or more other than 429, a read timeout or another error falls back to a `GET` that is streamed: only the status is read and the body, possibly the whole file, never is.
Both follow redirects with the validator's timeout, and a status below 400 counts as valid.
A 429 counts as valid too: the host answered and asks for fewer requests ([Rate-limited hosts](#rate-limited-hosts)).
A host that refuses `HEAD` but answers the `GET` fallback is remembered for five minutes, so its next links go straight to `GET`; a `GET` that then fails clears the hint and the next link tries `HEAD` again.
A `GET` sent without a `HEAD` is the link's first contact with the host, so its connection failure also marks the host unreachable ([Unreachable hosts](#unreachable-hosts)).

| Hoster | HEAD | GET | Outcome |
|---|---|---|---|
| Most hosters | 200 | not sent | Valid, on the fast path. |
| HEAD refused (veev.to, savefiles.com) | 403 | 200 | Valid through the fallback. |
| Dead or expired link | 404 | 404 | Invalid. |
| Slow host | timeout | timeout | Invalid. |
| Host down (refused, connect timeout) | fails | not sent | Invalid, and the host is skipped for a while. |
| Rate-limiting host (filecrypt.cc) | 429 | not sent | Valid, unchecked, and the host's other links count as valid for a while without a request. |

The check reads the status only: a hoster's "file not found" page served with 200 passes.

### Concurrency

- At most `validation_max_concurrent` URLs are checked at once, HEAD and the fallback GET under one slot; per host at most 8 (`_MAX_CONCURRENT_PER_HOST`), because one hoster's repeated links in a large batch otherwise serialize behind each other while the global bound still caps the total.
- HEAD and GET are link checks (the request extension `LINK_CHECK` of `RetryTransport`): the shared HTTP client's transport sends each once and past its per-site rate limit, so a retryable answer (429, 502, 503 or 504) comes back at once instead of being waited out (`Retry-After` up to `http.retry_max_backoff`, 10 s, per retry), and none of their answers is fed back to the rate limit.
- The rate limit's bucket per site is shared with every other request: each 429 or 503 halves its rate down to `http.rate_limit_min_rps` (0.5 per second), and only an answer other than a 429, a 503 or a challenge raises it again, by 10 %.
- So other requests' 429s can hold a site's bucket at its floor for minutes: during one validation they drew 39 retried 429s from its site in 231 s, while its 130 links waited for the bucket's token one by one.
- The validator's own limits bound its checks instead: 8 at a time per host, and none to a host for 60 s after its first 429.
- For N unchecked URLs, concurrency C and timeout T the batch takes from about `ceil(N/C)` HEAD round trips (every HEAD succeeds) to about `ceil(N/C) * 2T` (every URL needs the GET and times out).
- In Torznab, N is the links of one chunk of `limit` results.

### Unreachable hosts

When a HEAD cannot even connect (`ConnectError`, `ConnectTimeout`), no GET follows: the host and the URL are skipped for 60 s (`_UNREACHABLE_HOST_MIN_TTL`), doubling with every further connection failure up to 15 minutes (`_UNREACHABLE_HOST_MAX_TTL`), and the host's first answer resets it.
The same holds for a `GET` sent without a `HEAD` because of the prefer-GET hint (`_prefer_get_until`): when it cannot connect, the host is marked unreachable for the same back-off window and the hint is cleared.
A `GET` that follows a `HEAD` marks nothing when it cannot connect; only its own link counts as invalid.
Search results carry hundreds of links on dead hosters, and one connection attempt per link would send bursts that home routers take for a port scan and answer by blocking the machine, every other request included.
The short start keeps a passing network fault from hiding live hosters for long.

### Rate-limited hosts

A 429 to HEAD or to the GET fallback counts as valid, and no further request follows: the host answered and only asks for fewer requests.
The host is marked for 60 s (`_RATE_LIMITED_HOST_TTL`), and its other links count as valid during that time without a request.
None of these outcomes is cached, since nothing was checked: the first validation after the mark asks the host again.
A search's links often sit on one link-protection host such as filecrypt.cc, which answers a burst with 429s; one serienfans search, whose 130 links all sat there, waited out 25 of its `Retry-After` answers of up to 10 s in its validation, which took 365 s of the 632.7 s answer.

### Result cache

The outcomes are cached in memory per process, not in the cache backend; a cache hit skips the semaphores and the network.

| Outcome | Kept |
|---|---|
| Valid | 6 hours (`_CACHE_TTL_VALID`) |
| Invalid | 15 minutes (`_CACHE_TTL_INVALID`) |

Every 1,000 validations (`_PRUNE_INTERVAL`) the expired outcomes and host marks are dropped; otherwise an expired entry is replaced only when its URL comes again.

## Configuration

`validate_download_links` (`false` returns every result unchanged), `validation_timeout_seconds` and `validation_max_concurrent` are settings of the [configuration reference](../reference/configuration.md), each with its environment variable.
With `stremio.auto_tune_all`, the default, startup overwrites `validation_max_concurrent` from the CPU count ([auto-tune](../reference/configuration.md#auto-tune)).

## Observability

| Event | Level | Fields |
|---|---|---|
| `search_engine_initialized` | INFO | `validate_links`, `validation_timeout`, `validation_concurrency` |
| `batch_validation_started` | INFO | `total`, `unique`, `duplicates_skipped` |
| `batch_validation_completed` | INFO | `total`, `unique`, `valid`, `invalid` |
| `links_filtered` | INFO | `total`, `valid`, `invalid`, `pre_validated`; only when a result was dropped |
| `alternative_link_promoted` | INFO | `title`, `failed`, `promoted` |
| `link_host_unreachable` | INFO | `host`, `url`, `skip_s` |
| `link_host_rate_limited` | INFO | `host`, `url`, `skip_s` |
| `link_validation_timeout`, `link_validation_http_error`, `link_validation_unexpected_error` | WARNING | `url`, `timeout` or `error` |
| `no_download_links_to_validate` | WARNING | none |
| `link_head_result`, `link_get_fallback_result` | DEBUG | `url`, `status_code` |
| `link_head_timeout`, `link_head_http_error`, `link_head_failed`, `link_head_connect_failed` | DEBUG | `url`, `error` |
| `link_get_connect_failed` | DEBUG | `url`, `error`; only for a `GET` sent without a `HEAD` |
| `link_host_prefers_get` | DEBUG | `host`, `url` |
| `link_host_unreachable_skipped`, `link_host_rate_limited_skipped` | DEBUG | `url`, `host` |

Metrics are described in [Metrics](../reference/metrics.md).

## Limits

- A hoster's "file not found" page served with 200 counts as valid.
- A link on a host that answered 429 counts as valid unchecked, so a dead one there reaches the CrawlJob.
- The outcomes live in memory: a restart checks every link again.
- An exception inside the validator never propagates; every failure counts as an invalid link.

## Target

- Validation sends `HEAD` with redirects first, a `GET` only when needed, with short timeouts and bounded parallelism, as `AGENTS.md` (section 3) requires.

## References

- `src/scavengarr/infrastructure/validation/http_link_validator.py` (`HttpLinkValidator`), `src/scavengarr/infrastructure/torznab/search_engine.py` (`HttpxSearchEngine`).
- `src/scavengarr/domain/ports/search_engine.py` (`SearchEnginePort`).
- `src/scavengarr/application/use_cases/torznab_search.py`, `src/scavengarr/application/stremio/plugin_search.py` (the callers), `src/scavengarr/interfaces/composition.py` (the wiring, auto-tune).
- `src/scavengarr/infrastructure/common/retry_transport.py` (`RetryTransport`, `LINK_CHECK`).
- Tests: `tests/unit/infrastructure/test_link_validator.py`, `tests/unit/infrastructure/test_retry_transport.py`, `tests/unit/infrastructure/test_search_engine.py`.
