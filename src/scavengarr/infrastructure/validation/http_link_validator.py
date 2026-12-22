"""HTTP-based link validator using HEAD requests with GET fallback."""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import structlog
from httpx import ConnectError, ConnectTimeout, HTTPError, TimeoutException

from scavengarr.infrastructure.common.retry_transport import LINK_CHECK
from scavengarr.infrastructure.plugins.constants import DEFAULT_USER_AGENT

if TYPE_CHECKING:
    from httpx import AsyncClient

log = structlog.get_logger(__name__)
# A browser's User-Agent: hosters behind Cloudflare answer the shared
# client's bot UA with a challenge, which would mark a live link dead
_HEADERS = {"User-Agent": DEFAULT_USER_AGENT}
# Link checks: the shared client's transport sends them once, so a site's
# rate limit is never waited out inside a validation
_EXTENSIONS = {LINK_CHECK: True}

# Cache TTLs for validation results
_CACHE_TTL_VALID = 21600  # 6 hours for valid links
_CACHE_TTL_INVALID = 900  # 15 minutes for invalid links

# A host that refused or dropped the connection is not contacted again for
# a while: its other links count as invalid without a request. The skip
# starts short (a local network blip must not hide a hoster for long) and
# doubles with every further failure up to the maximum.
_UNREACHABLE_HOST_MIN_TTL = 60
_UNREACHABLE_HOST_MAX_TTL = 900
# A host that answered 429 is alive and asks for fewer requests: the link
# counts as valid, and so do the host's other links for a while, without a
# request. Nothing was checked, so none of them is cached.
_RATE_LIMITED_HOST_TTL = 60
_TOO_MANY_REQUESTS = 429
# A host that refuses HEAD but answers GET: its later links go straight to
# GET for this long instead of wasting a HEAD each time.
_PREFER_GET_TTL = 300
_HEAD_REFUSED = frozenset({403, 405})
# Parallel validations per host, so one dead hoster with hundreds of links
# cannot open hundreds of connections before it is known to be unreachable;
# 8 lets a large batch's repeated links to one hoster run in parallel, while
# the validator's global semaphore still bounds the total
_MAX_CONCURRENT_PER_HOST = 8
# Expired results are only replaced when the same URL comes again: drop
# them every N validations so the cache does not grow forever
_PRUNE_INTERVAL = 1000


class _Unreachable(Exception):  # noqa: N818
    """HEAD could not even connect (host down, refused, filtered)."""


def _mark_holds(marks: dict[str, float], host: str) -> bool:
    """Whether *host*'s mark in *marks* (its end, monotonic) still holds;
    an expired one is dropped."""
    until = marks.get(host)
    if until is None:
        return False
    if time.monotonic() >= until:
        del marks[host]
        return False
    return True


def _settles(status: int | None) -> bool:
    """Whether HEAD's *status* settles a link without the GET fallback: a
    live link (below 400) or a host asking for fewer requests (429)."""
    return status is not None and (status < 400 or status == _TOO_MANY_REQUESTS)


class _ValidationCacheEntry:
    """Time-bounded cache entry for validation results."""

    __slots__ = ("is_valid", "expires_at")

    def __init__(self, is_valid: bool, ttl: int) -> None:
        self.is_valid = is_valid
        self.expires_at = time.monotonic() + ttl

    @property
    def is_expired(self) -> bool:
        return time.monotonic() >= self.expires_at


class HttpLinkValidator:
    """Validates download links via HTTP HEAD with GET fallback.

    Some streaming hosters (veev.to, savefiles.com) return 403 on HEAD
    but 200 on GET. This validator tries HEAD first, then falls back
    to GET on any failure but a 429 (a busy host, not a dead link).

    Features:
        - URL deduplication: each unique URL is validated once per batch.
        - Result caching: validation outcomes are cached in-memory with TTL.
        - Unreachable hosts: after a connection-level failure (refused,
          connect timeout) a host is skipped for 60 s, doubling with each
          further failure up to 15 min (reset once it answers), and no GET
          retry is sent. Dead hosters with hundreds of links
          otherwise cause connection bursts that home routers treat as a
          port scan (they block the machine: "No route to host").
        - Rate-limited hosts: a 429 counts as valid, without a GET, and the
          host's other links count as valid for 60 s without a request (not
          cached). HEAD and GET are link checks (``LINK_CHECK``), which the
          shared client's transport sends once instead of waiting out the
          site's ``Retry-After``.
        - At most ``_MAX_CONCURRENT_PER_HOST`` validations per host at once.

    Args:
        http_client: Shared httpx.AsyncClient (injected).
        timeout_seconds: Max time per validation (default: 5s).
        max_concurrent: Max parallel validations (default: 20).
    """

    def __init__(
        self,
        http_client: AsyncClient,
        timeout_seconds: float = 5.0,
        max_concurrent: int = 20,
    ) -> None:
        self.http_client = http_client
        self.timeout = timeout_seconds
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._cache: dict[str, _ValidationCacheEntry] = {}
        self._unreachable_until: dict[str, float] = {}
        self._unreachable_ttl: dict[str, int] = {}
        self._rate_limited_until: dict[str, float] = {}
        self._prefer_get_until: dict[str, float] = {}
        self._host_semaphores: defaultdict[str, asyncio.Semaphore] = defaultdict(
            lambda: asyncio.Semaphore(_MAX_CONCURRENT_PER_HOST)
        )
        self._validations = 0

    async def _answer_status(self, url: str, host: str) -> int | None:
        """HEAD, or GET when HEAD is refused or known unreliable, keeping
        the per-host prefer-GET hint."""
        prefer_get = _mark_holds(self._prefer_get_until, host)
        status = None if prefer_get else await self._try_head(url)
        head_refused = status in _HEAD_REFUSED
        if _settles(status):
            self._prefer_get_until.pop(host, None)
            return status
        try:
            status = await self._try_get(url, first_contact=prefer_get)
        except _Unreachable:
            self._prefer_get_until.pop(host, None)
            raise
        if head_refused and status is not None and status < 400:
            # HEAD is refused but GET works: skip HEAD for this host's other
            # links for a while.
            self._prefer_get_until[host] = time.monotonic() + _PREFER_GET_TTL
            log.debug("link_host_prefers_get", host=host, url=url)
        elif prefer_get and (status is None or status >= 400):
            # GET did not work either: let the next link try HEAD again
            # instead of sticking to a dead hint for 5 minutes.
            self._prefer_get_until.pop(host, None)
        return status

    async def validate(self, url: str) -> bool:
        """Validate single URL (HEAD first, GET fallback).

        Returns:
            True if HEAD or GET answers below 400, or the host answers 429
            (busy, not dead), False otherwise.
        """
        self._validations += 1
        if self._validations % _PRUNE_INTERVAL == 0:
            self._prune()

        # Check cache
        cached = self._cache.get(url)
        if cached is not None and not cached.is_expired:
            return cached.is_valid

        host = urlparse(url).hostname or ""
        async with self._host_semaphores[host], self._semaphore:
            # re-check: another task may have found the host dead meanwhile
            if _mark_holds(self._unreachable_until, host):
                log.debug("link_host_unreachable_skipped", url=url, host=host)
                return False
            # or busy: its links count as live, unchecked
            if _mark_holds(self._rate_limited_until, host):
                log.debug("link_host_rate_limited_skipped", url=url, host=host)
                return True
            try:
                status = await self._answer_status(url, host)
            except _Unreachable:
                prev = self._unreachable_ttl.get(host)
                ttl = (
                    min(prev * 2, _UNREACHABLE_HOST_MAX_TTL)
                    if prev
                    else _UNREACHABLE_HOST_MIN_TTL
                )
                self._unreachable_ttl[host] = ttl
                self._unreachable_until[host] = time.monotonic() + ttl
                log.info("link_host_unreachable", host=host, url=url, skip_s=ttl)
                self._cache[url] = _ValidationCacheEntry(False, ttl)
                return False
            # The host answered: a later connection failure starts short again
            self._unreachable_ttl.pop(host, None)
            if status == _TOO_MANY_REQUESTS:
                self._rate_limited_until[host] = (
                    time.monotonic() + _RATE_LIMITED_HOST_TTL
                )
                log.info(
                    "link_host_rate_limited",
                    host=host,
                    url=url,
                    skip_s=_RATE_LIMITED_HOST_TTL,
                )
                return True
            is_valid = status is not None and status < 400
            ttl = _CACHE_TTL_VALID if is_valid else _CACHE_TTL_INVALID
            self._cache[url] = _ValidationCacheEntry(is_valid, ttl)
            return is_valid

    def _prune(self) -> None:
        """Drop expired results and expired host marks."""
        now = time.monotonic()
        for url in [u for u, entry in self._cache.items() if entry.expires_at <= now]:
            del self._cache[url]
        for marks in (
            self._unreachable_until,
            self._rate_limited_until,
            self._prefer_get_until,
        ):
            for host in [h for h, t in marks.items() if t <= now]:
                del marks[host]

    async def _try_head(self, url: str) -> int | None:
        """HEAD's status, ``None`` after a timeout or another error.

        Raises ``_Unreachable`` when no connection could be made at all.
        """
        try:
            response = await self.http_client.head(
                url,
                timeout=self.timeout,
                follow_redirects=True,
                headers=_HEADERS,
                extensions=_EXTENSIONS,
            )
            log.debug("link_head_result", url=url, status_code=response.status_code)
            return response.status_code

        except (ConnectError, ConnectTimeout) as e:
            log.debug("link_head_connect_failed", url=url, error=str(e))
            raise _Unreachable from e
        except TimeoutException:
            log.debug("link_head_timeout", url=url)
            return None
        except HTTPError as e:
            log.debug("link_head_http_error", url=url, error=str(e))
            return None
        except Exception as e:  # noqa: BLE001
            log.debug("link_head_failed", url=url, error=str(e))
            return None

    async def _try_get(self, url: str, *, first_contact: bool) -> int | None:
        """The GET fallback's status, ``None`` after a timeout or an error.

        Streamed: only the status matters, the body (possibly the whole
        file) is never downloaded. As the link's *first_contact* (HEAD was
        skipped) it raises ``_Unreachable`` when no connection could be made.
        """
        try:
            async with self.http_client.stream(
                "GET",
                url,
                timeout=self.timeout,
                follow_redirects=True,
                headers=_HEADERS,
                extensions=_EXTENSIONS,
            ) as response:
                status = response.status_code

            log.debug("link_get_fallback_result", url=url, status_code=status)
            return status

        except TimeoutException as e:
            if first_contact and isinstance(e, ConnectTimeout):
                log.debug("link_get_connect_failed", url=url, error=str(e))
                raise _Unreachable from e
            log.warning("link_validation_timeout", url=url, timeout=self.timeout)
            return None

        except HTTPError as e:
            if first_contact and isinstance(e, ConnectError):
                log.debug("link_get_connect_failed", url=url, error=str(e))
                raise _Unreachable from e
            log.warning("link_validation_http_error", url=url, error=str(e))
            return None

        except Exception as e:  # noqa: BLE001
            log.warning("link_validation_unexpected_error", url=url, error=str(e))
            return None

    async def validate_batch(self, urls: list[str]) -> dict[str, bool]:
        """Validate multiple URLs concurrently with deduplication.

        Each unique URL is validated only once. Duplicate URLs share
        the same validation result.

        Args:
            urls: List of download links (may contain duplicates).

        Returns:
            Dict mapping url -> is_valid.
        """
        if not urls:
            return {}

        # Deduplicate while preserving order; reject non-HTTP strings
        unique_urls = [
            u for u in dict.fromkeys(urls) if u.startswith(("http://", "https://"))
        ]
        dedup_count = len(urls) - len(unique_urls)

        log.info(
            "batch_validation_started",
            total=len(urls),
            unique=len(unique_urls),
            duplicates_skipped=dedup_count,
        )

        # Parallel validation of unique URLs only
        tasks = [self.validate(url) for url in unique_urls]
        results = await asyncio.gather(*tasks)

        # Build result dict from unique results
        unique_map = dict(zip(unique_urls, results))

        # Propagate to all original URLs (including duplicates);
        # non-HTTP strings that were filtered out are marked invalid.
        validation_map = {url: unique_map.get(url, False) for url in urls}

        valid_count = sum(1 for v in unique_map.values() if v)
        log.info(
            "batch_validation_completed",
            total=len(urls),
            unique=len(unique_urls),
            valid=valid_count,
            invalid=len(unique_urls) - valid_count,
        )

        return validation_map
