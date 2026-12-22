"""VOE hoster resolver — extracts playable video URLs from voe.sx embed pages.

Extraction methods (tried in order, matching JD2 VoeSx.java + voe-dl):
1. MKGMa/application-json deobfuscation chain (ROT13 → token replace →
   base64 → char shift → reverse → base64 → JSON)
2. Direct mp4/hls regex in page source
3. Base64-encoded hls value
4. Base64-encoded variables (wc0, ey*, hex-named vars)
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import re
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
import structlog

from scavengarr.domain.entities.stremio import ResolvedStream, StreamQuality
from scavengarr.domain.ports.cache import CachePort
from scavengarr.infrastructure.hoster_resolvers._errors import ResolutionUnavailable
from scavengarr.infrastructure.hoster_resolvers._verify import verify_video_url
from scavengarr.infrastructure.hoster_resolvers._voe_domains import VOE_DOMAINS
from scavengarr.infrastructure.telemetry.background import stop_task

log = structlog.get_logger(__name__)

# Bait/ad URL patterns to filter out
_BAIT_PATTERNS = re.compile(
    r"(banner|track|metric|pixel|adserv|analytics)", re.IGNORECASE
)

# JS redirect pattern: voe.sx now returns a redirect page instead of the embed
_JS_REDIRECT_RE = re.compile(
    r"window\.location\.href\s*=\s*['\"]"
    r"(https?://(?!.*voe\.sx)[^'\"]+)['\"]"
)

# Token array pattern — 5-8 short separator tokens (e.g. ['@$','^^','~@',...])
_TOKEN_ARRAY_RE = re.compile(r"=\s*(\[\s*(?:['\"][^'\"]{2,}['\"]\s*,?){5,8}\])\s*,")

# Official VOE mirror frontends served from Cloudflare instead of the
# DDoS-Guard edge. voe.sx answers datacenter/VPN exits with 403; the same
# video ID on these domains still resolves. They rotate, so the resolver
# learns the current canonical domain from every live player page and keeps
# the learned hosts in the app cache. This tuple only bootstraps a cold cache.
_SEED_MIRRORS = (
    "goofy-banana.com",
    "juliaeachsomeone.com",
    "jeremyparticipantanything.com",
)
_MIRRORS_CACHE_KEY = "voe:mirrors:v1"
# The app cache's default TTL (cache.ttl_seconds, 3600 s) would drop a learned
# pool an hour after it was written; persist it for 30 days, refreshed on use.
_MIRRORS_CACHE_TTL_S = 30 * 24 * 60 * 60
_MAX_MIRRORS = 16

# The registry's resolve bound is 10 s. The primary edge answers a refusal
# in under a second; a mirror that hangs must not eat the whole budget.
_PRIMARY_TIMEOUT_S = 3.0
_MIRROR_TIMEOUT_S = 2.0
# Leave time for the loader/HEAD/playback checks inside the registry's 10 s.
_DEADLINE_S = 5.0

# When every known mirror is gone, a request probes this many candidates
# from the domain list synchronously; the rest runs in the background.
_DISCOVERY_BATCH = 2
_DISCOVERY_WINDOW = 12
_DISCOVERY_CONCURRENCY = 3
_DISCOVERY_DEADLINE_S = 30.0
_FAILURES_BEFORE_COOLDOWN = 2
_FAILURE_COOLDOWN_S = 3600.0

# The "unblock" labels in VOE_DOMAINS are ad redirects, not frontends.
_AD_LABELS = ("unblock", "un-block", "unbl0ck", "unblck", "unblk", "v-o-e", "voe")

# A live mirror page names its canonical domain in the player bootstrap:
# var base = 'https://juliaeachsomeone.com'; var base_domain = ...
# base_domain wins: a generic `domain = '...'` can belong to an ad script.
_BASE_DOMAIN_RE = re.compile(
    r"\bbase_domain\s*=\s*['\"]([a-z0-9][a-z0-9.-]{2,})['\"]",
    re.IGNORECASE,
)
_BASE_URL_RE = re.compile(
    r"\bbase\s*=\s*['\"]https?://([a-z0-9][a-z0-9.-]{2,})['\"]",
    re.IGNORECASE,
)
_DOMAIN_RE = re.compile(
    r"\bdomain\s*=\s*['\"]([a-z0-9][a-z0-9.-]{2,})['\"]",
    re.IGNORECASE,
)

# A host is a DNS name, never an IP literal, userinfo or port. The pool is
# persisted and used for every later voe link, so a page must not be able to
# name a private address or a non-mirror host.
_HOST_RE = re.compile(
    r"^(?=.{1,253}$)(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))+$"
)
_CHALLENGE_MARKERS = (
    "ddos-guard",
    "cf-chl",
    "challenge-platform",
    "just a moment",
    "checking your browser",
    "cf-turnstile",
    "g-recaptcha",
    "h-captcha",
)
_PLAYER_RE = re.compile(
    r"MKGMa\s*=|loader\.[a-z0-9]+\.js|"
    r"[\"'](?:hls|mp4)[\"']\s*:\s*[\"']https?://",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class VoePoolConfig:
    """The resolver's tunables; the app maps ``config.voe`` onto these.

    Defaults are the values the local patch shipped with. Only the three
    operational knobs in ``VoeConfig`` are wired from YAML; the rest stay
    here so a caller (or a test) can override them explicitly.
    """

    max_mirrors: int = _MAX_MIRRORS
    primary_timeout_seconds: float = _PRIMARY_TIMEOUT_S
    mirror_timeout_seconds: float = _MIRROR_TIMEOUT_S
    embed_deadline_seconds: float = _DEADLINE_S
    discovery_batch: int = _DISCOVERY_BATCH
    discovery_window: int = _DISCOVERY_WINDOW
    discovery_concurrency: int = _DISCOVERY_CONCURRENCY
    discovery_deadline_seconds: float = _DISCOVERY_DEADLINE_S
    failures_before_cooldown: int = _FAILURES_BEFORE_COOLDOWN
    failure_cooldown_seconds: float = _FAILURE_COOLDOWN_S
    dead_failures_before_cooldown: int = 3
    discovery_enabled: bool = True


@dataclass(frozen=True)
class _Page:
    """A fetched embed page and its final URL."""

    html: str
    embed_url: str


@dataclass(frozen=True)
class _Failure:
    """A candidate that did not yield a page.

    *dead* is a verdict on the link (404/410); *blocked* may be the exit or
    the mirror (403, 5xx, transport error); *retry* is a page that is not a
    voe player, so the mirror is suspect but the link is not; *skipped* got no
    request because the deadline was used up, so it says nothing about the
    mirror and is never recorded against it. *host* is the responder (a
    redirect target included), not necessarily the requested one.
    """

    kind: Literal["dead", "blocked", "retry", "skipped"]
    host: str | None = None


def _host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _valid_host(host: str) -> bool:
    """A public DNS name, never an IP literal, userinfo or port."""
    host = str(host).strip().lower().strip(".")
    if not host or len(host) > 253 or not _HOST_RE.match(host):
        return False
    if not re.fullmatch(r"[a-z]{2,63}", host.rsplit(".", 1)[-1]):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return False
    return not host.endswith((".local", ".internal", ".home", ".arpa"))


def _allowed_host(host: str) -> bool:
    """A host the pool may use: a seed or a bundled voe domain label.

    The pool is closed-world. A page cannot inject an arbitrary public host;
    a new official domain must arrive through `_voe_domains.py` (or the seed).
    """
    host = str(host).strip().lower().strip(".")
    if not _valid_host(host):
        return False
    if host in _SEED_MIRRORS:
        return True
    return host in _discovery_candidates()


def _mirror_urls(
    url: str,
    hosts: Sequence[str] = _SEED_MIRRORS,
    source_hosts: Sequence[str] = (),
) -> list[str]:
    """The same voe link on the given mirror frontends.

    A link on a known voe host (the primary or a mirror) is rewritten to the
    others, so a plugin that hands out a mirror domain still gets a fallback.
    The source host itself is excluded, which prevents a loop.
    """
    parts = urlsplit(url)
    source = _host_of(url)
    label = source.split(".", 1)[0]
    known_source = (
        source in {"voe.sx", "www.voe.sx"}
        or label in VOE_DOMAINS
        or source in hosts
        or source in source_hosts
    )
    if not known_source:
        return []
    seen = {source}
    urls: list[str] = []
    for host in hosts:
        host = str(host).strip().lower().strip(".")
        if not _valid_host(host) or host in seen:
            continue
        seen.add(host)
        urls.append(
            urlunsplit((parts.scheme or "https", host, parts.path, parts.query, ""))
        )
    return urls


def _valid_ordered(hosts: Iterable[str]) -> list[str]:
    """Valid hosts in order, deduplicated, uncapped."""
    seen: set[str] = set()
    ordered: list[str] = []
    for host in hosts:
        host = str(host).strip().lower().strip(".")
        if (
            not host
            or host in seen
            or host in {"voe.sx", "www.voe.sx"}
            or not _valid_host(host)
        ):
            continue
        seen.add(host)
        ordered.append(host)
    return ordered


def _merge_hosts(*groups: Iterable[str]) -> list[str]:
    """Hosts in order, deduplicated, capped; only a valid domain."""
    ordered: list[str] = []
    for group in groups:
        ordered.extend(group)
    return _valid_ordered(ordered)[:_MAX_MIRRORS]


def _merge_pool(hosts: Iterable[str], max_mirrors: int = _MAX_MIRRORS) -> list[str]:
    """The mirror pool, always keeping every seed.

    Learned hosts fill the slots above the seeds from the front; the order is
    otherwise preserved, so a promoted canonical stays first. A full pool can
    never evict a seed.
    """
    ordered = _valid_ordered(hosts)
    max_mirrors = max(max_mirrors, len(_SEED_MIRRORS))
    learned = [host for host in ordered if host not in _SEED_MIRRORS]
    learned = learned[: max(0, max_mirrors - len(_SEED_MIRRORS))]
    keep = set(learned) | set(_SEED_MIRRORS)
    result = [host for host in ordered if host in keep]
    result.extend(seed for seed in _SEED_MIRRORS if seed not in result)
    return result[:max_mirrors]


def _canonical_domain(html: str) -> str | None:
    """The mirror's canonical domain from its player bootstrap, if named."""
    for pattern in (_BASE_DOMAIN_RE, _BASE_URL_RE, _DOMAIN_RE):
        match = pattern.search(html)
        if match:
            host = match.group(1).lower().strip(".")
            if _valid_host(host) and host not in {"voe.sx", "www.voe.sx"}:
                return host
    return None


def _looks_like_challenge(html: str) -> bool:
    lower = html.lower()
    return any(marker in lower for marker in _CHALLENGE_MARKERS)


def _discovery_candidates() -> list[str]:
    """Candidate mirror hosts from the known VOE domain labels.

    The list is maintained with Scavengarr (JDownloader's crawler list); the
    current canonical domain is learned at runtime, this is the fallback
    when every seed is gone.
    """
    hosts: list[str] = []
    for label in sorted(VOE_DOMAINS):
        label = label.lower()
        if any(marker in label for marker in _AD_LABELS):
            continue
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", label):
            continue
        hosts.append(f"{label}.com")
    return hosts


def _remaining_timeout(deadline: float, base: float) -> float | None:
    remaining = deadline - time.monotonic()
    if remaining <= 0.3:
        return None
    return min(base, remaining)


def _looks_like_player(html: str) -> bool:
    """A voe player page: the real markers, not a bare 'hls' substring."""
    return bool(_PLAYER_RE.search(html))


def _rot13(text: str) -> str:
    """Apply ROT13 transformation."""
    result: list[str] = []
    for ch in text:
        code = ord(ch)
        if 0x41 <= code <= 0x5A:  # A-Z
            code = (code - 0x41 + 13) % 26 + 0x41
        elif 0x61 <= code <= 0x7A:  # a-z
            code = (code - 0x61 + 13) % 26 + 0x61
        result.append(chr(code))
    return "".join(result)


def _replace_tokens(text: str, tokens: list[str]) -> str:
    """Replace token strings with underscores (JD2 _0x2e9c5e)."""
    for token in tokens:
        escaped = re.escape(token)
        text = re.sub(escaped, "_", text)
    return text


def _char_shift(text: str, shift: int) -> str:
    """Shift each character code by -shift (JD2 _0x533e0a)."""
    return "".join(chr(ord(ch) - shift) for ch in text)


def _b64decode(data: str) -> str:
    """Decode base64 with padding fix."""
    padding = 4 - len(data) % 4
    if padding != 4:
        data += "=" * padding
    return base64.b64decode(data).decode("utf-8", errors="replace")


def _deobfuscate_mkgma(encoded: str, tokens: list[str]) -> dict | None:
    """Full MKGMa deobfuscation chain (JD2 _0x43551c).

    Chain: ROT13 → token replace → remove underscores → base64 →
           char shift(-3) → reverse → base64 → JSON parse.
    """
    try:
        step1 = _rot13(encoded)
        step2 = _replace_tokens(step1, tokens)
        step3 = step2.replace("_", "")
        step4 = _b64decode(step3)
        step5 = _char_shift(step4, 3)
        step6 = step5[::-1]
        step7 = _b64decode(step6)
        return json.loads(step7)
    except Exception:
        log.debug("voe_mkgma_deobfuscation_failed")
        return None


def _extract_tokens(text: str) -> list[str] | None:
    """Extract replacement token array from page HTML or script content."""
    match = _TOKEN_ARRAY_RE.search(text)
    if match:
        try:
            raw = match.group(1).replace("'", '"')
            return json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            pass
    return None


def _parse_video_json(data: dict) -> str | None:
    """Extract video URL from VOE JSON structure.

    Prefers HLS master, falls back to mp4 from fallbacks array.
    """
    # HLS master playlist
    hls = data.get("file") or data.get("source")
    if hls and isinstance(hls, str) and hls.startswith("http"):
        return hls

    # MP4 fallback
    fallbacks = data.get("fallbacks")
    if isinstance(fallbacks, list) and fallbacks:
        mp4 = fallbacks[0].get("file") if isinstance(fallbacks[0], dict) else None
        if mp4 and isinstance(mp4, str) and mp4.startswith("http"):
            return mp4

    return None


def _is_valid_video_url(url: str) -> bool:
    """Check if URL looks like a real video URL (not bait/ad)."""
    if not url.startswith("http"):
        return False
    return not _BAIT_PATTERNS.search(url)


class VoeResolver:
    """Resolves VOE embed pages to playable video URLs.

    Supports voe.sx and domain variants.
    """

    def __init__(
        self,
        http_client: httpx.AsyncClient,
        cache: CachePort | None = None,
        *,
        cdn_precheck: bool = True,
        discovery: bool | None = None,
        config: VoePoolConfig | None = None,
    ) -> None:
        self._http = http_client
        self._cache = cache
        self.cdn_precheck = cdn_precheck
        self._settings = config or VoePoolConfig()
        self._mirrors: list[str] = list(_SEED_MIRRORS)
        self._mirrors_loaded = False
        self._mirrors_lock = asyncio.Lock()
        self._failures: dict[str, int] = {}
        self._dead_failures: dict[str, int] = {}
        self._cooldown: dict[str, float] = {}
        self._cursor = 0
        self._discovery_enabled = (
            self._settings.discovery_enabled if discovery is None else discovery
        )
        self._discovery_task: asyncio.Task[None] | None = None

    @property
    def name(self) -> str:
        return "voe"

    @property
    def supported_domains(self) -> frozenset[str]:
        """Rotating mirror domains dispatched to this resolver by the registry."""
        return VOE_DOMAINS

    async def _ensure_mirrors(self) -> None:
        """Load the learned list once; the seed bootstraps a cold cache."""
        if self._mirrors_loaded:
            return
        async with self._mirrors_lock:
            if self._mirrors_loaded:
                return
            if self._cache is None:
                self._mirrors_loaded = True
                return
            try:
                stored = await self._cache.get(_MIRRORS_CACHE_KEY)
            except Exception:  # noqa: BLE001 - a cache fault must not break voe
                log.warning("voe_mirror_load_failed")
                return  # retry on the next request
            if isinstance(stored, dict):
                stored = stored.get("hosts", [])
            if isinstance(stored, list):
                hosts = [
                    host
                    for host in stored
                    if isinstance(host, str) and _allowed_host(host)
                ]
                self._mirrors = _merge_pool(
                    [*hosts, *_SEED_MIRRORS], self._settings.max_mirrors
                )
                log.info("voe_mirrors_restored", count=len(self._mirrors))
            self._mirrors_loaded = True

    def _clear_host(self, host: str) -> None:
        self._failures.pop(host, None)
        self._dead_failures.pop(host, None)
        self._cooldown.pop(host, None)

    async def _remember(self, host: str, *, promote: bool = True) -> None:
        """Remember a proven mirror, optionally promoting it to the front.

        The pool is closed-world (`_allowed_host`), so a page cannot inject an
        arbitrary host. A candidate alias is added without displacing the
        canonical; the canonical is promoted. This keeps the order stable
        under concurrent resolves.
        """
        host = host.strip().lower().strip(".")
        if not _allowed_host(host):
            return
        if promote:
            if self._mirrors and self._mirrors[0] == host:
                self._clear_host(host)
                return
            new = _merge_pool([host, *self._mirrors], self._settings.max_mirrors)
        else:
            if host in self._mirrors:
                self._clear_host(host)
                return
            new = _merge_pool([*self._mirrors, host], self._settings.max_mirrors)
        if new == self._mirrors:
            return
        self._mirrors = new
        self._clear_host(host)
        log.info(
            "voe_mirror_learned",
            host=host,
            count=len(self._mirrors),
            promoted=promote,
        )
        if self._cache is None:
            return
        try:
            await self._cache.set(
                _MIRRORS_CACHE_KEY,
                self._mirrors,
                ttl=_MIRRORS_CACHE_TTL_S,
            )
        except Exception:  # noqa: BLE001 - persistence is best effort
            log.warning("voe_mirror_save_failed", host=host)

    def _active_mirrors(self) -> list[str]:
        now = time.monotonic()
        active: list[str] = []
        for host in self._mirrors:
            if self._cooldown.get(host, 0.0) > now:
                continue
            if host in self._cooldown:
                self._clear_host(host)
            active.append(host)
        # A request without a mirror is worse than one extra attempt, but do
        # not serially hit the whole cooled pool.
        return active or list(self._mirrors[:2])

    def _note_failure(self, host: str) -> None:
        """Demote a mirror for a transport/blocked/non-player answer.

        A 404/410 is not a failure of the mirror: the video is gone there.
        """
        if not host or host in {"voe.sx", "www.voe.sx"}:
            return
        self._failures[host] = self._failures.get(host, 0) + 1
        if self._failures[host] >= self._settings.failures_before_cooldown:
            self._cooldown[host] = (
                time.monotonic() + self._settings.failure_cooldown_seconds
            )
            log.info(
                "voe_mirror_cooling_down",
                host=host,
                failures=self._failures[host],
            )

    def _note_dead(self, host: str) -> None:
        """A mirror that keeps 404ing every id leaves the pool for a while."""
        if not host or host in {"voe.sx", "www.voe.sx"}:
            return
        self._dead_failures[host] = self._dead_failures.get(host, 0) + 1
        if self._dead_failures[host] >= self._settings.dead_failures_before_cooldown:
            self._cooldown[host] = (
                time.monotonic() + self._settings.failure_cooldown_seconds
            )
            log.info(
                "voe_mirror_dead_cooling_down",
                host=host,
                failures=self._dead_failures[host],
            )

    def _next_candidates(self, limit: int) -> list[str]:
        """A rotating window of mirror candidates not already known."""
        pool = [host for host in _discovery_candidates() if host not in self._mirrors]
        if not pool:
            return []
        start = self._cursor % len(pool)
        self._cursor = (start + limit) % len(pool)
        return pool[start : start + limit]

    async def cleanup(self) -> None:
        """Stop a discovery probe before the shared client/cache close."""
        task = self._discovery_task
        self._discovery_task = None
        if task is not None:
            await stop_task(task)

    async def resolve(self, url: str) -> ResolvedStream | None:
        """Fetch VOE embed page and extract video URL."""
        html, embed_url = await self._fetch_embed_page(url)
        if html is None or embed_url is None:
            return None

        # Headers that the video CDN requires for playback
        playback_headers = {"Referer": embed_url}

        # Try extraction methods in priority order
        methods: list[tuple[str, ResolvedStream | None]] = [
            ("mkgma", await self._try_mkgma(html, embed_url)),
            ("direct_regex", self._try_direct_regex(html)),
            ("b64_hls", self._try_b64_hls(html)),
            ("b64_vars", self._try_b64_vars(html)),
        ]

        for method_name, result in methods:
            if result is None:
                continue
            stream = ResolvedStream(
                video_url=result.video_url,
                is_hls=result.is_hls,
                quality=result.quality,
                headers=playback_headers,
            )
            if self.cdn_precheck and not await self._verify_video_url(
                stream.video_url, playback_headers
            ):
                log.warning(
                    "voe_video_unreachable",
                    method=method_name,
                    url=stream.video_url[:120],
                )
                return None
            return stream

        log.warning("voe_all_methods_failed", url=url)
        return None

    async def _verify_video_url(self, url: str, headers: dict[str, str]) -> bool:
        """HEAD-check the CDN URL, bounded so it cannot eat the resolve bound."""
        try:
            async with asyncio.timeout(4.0):
                return await verify_video_url(self._http, url, headers, "voe")
        except TimeoutError:
            log.debug("voe_video_check_timeout", url=url[:120])
            return False

    @staticmethod
    def _headers() -> dict[str, str]:
        return {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            ),
        }

    async def _get(
        self,
        url: str,
        headers: dict[str, str],
        deadline: float,
        base_timeout: float,
    ) -> httpx.Response | Literal["blocked", "skipped"]:
        """One GET bounded by the candidate budget, retries included.

        Without a response, the ``_Failure`` kind: *blocked* for a request
        that failed or timed out, *skipped* when no budget was left to send it.
        """
        timeout = _remaining_timeout(deadline, base_timeout)
        if timeout is None:
            return "skipped"
        try:
            async with asyncio.timeout(timeout):
                return await self._http.get(
                    url,
                    follow_redirects=True,
                    timeout=timeout,
                    headers=headers,
                )
        except (httpx.HTTPError, TimeoutError) as exc:
            log.debug("voe_request_failed", url=url, error=type(exc).__name__)
            return "blocked"

    async def _try_embed(
        self,
        candidate: str,
        headers: dict[str, str],
        deadline: float,
        *,
        is_primary: bool,
    ) -> _Page | _Failure:
        """Fetch one candidate and follow its JS redirect, if any."""
        timeout = (
            self._settings.primary_timeout_seconds
            if is_primary
            else self._settings.mirror_timeout_seconds
        )
        resp = await self._get(candidate, headers, deadline, timeout)
        if isinstance(resp, str):
            return _Failure(resp, host=_host_of(candidate))
        log.debug("voe_page_status", url=candidate, status=resp.status_code)
        if resp.status_code != 200:
            log.debug("voe_http_error", status=resp.status_code, url=candidate)
            return _Failure(
                "dead" if resp.status_code in (404, 410) else "blocked",
                host=_host_of(candidate),
            )

        html = resp.text
        embed_url = str(resp.url)

        # VOE now returns a JS redirect page (window.location.href = '...')
        # instead of the actual embed. Detect and follow it.
        js_match = _JS_REDIRECT_RE.search(html)
        if js_match and "<title>Redirecting" in html:
            redirect_url = js_match.group(1)
            log.debug("voe_js_redirect", target=redirect_url)
            resp = await self._get(redirect_url, headers, deadline, timeout)
            if isinstance(resp, str):
                return _Failure(resp, host=_host_of(redirect_url))
            if resp.status_code != 200:
                log.debug(
                    "voe_redirect_error",
                    status=resp.status_code,
                    url=redirect_url,
                )
                return _Failure(
                    "dead" if resp.status_code in (404, 410) else "blocked",
                    host=_host_of(redirect_url),
                )
            html = resp.text
            embed_url = str(resp.url)

        host = _host_of(embed_url)
        if is_primary:
            # A 200 challenge/interstitial is not a verdict on the link.
            if _looks_like_challenge(html) and not _looks_like_player(html):
                log.debug("voe_primary_challenge", url=embed_url)
                return _Failure("blocked", host=host)
            return _Page(html, embed_url)
        if not _looks_like_player(html):
            log.debug("voe_mirror_no_player", url=candidate)
            return _Failure("retry", host=host)
        return _Page(html, embed_url)

    async def _learn_page(
        self, candidate: str, page: _Page, *, is_primary: bool
    ) -> None:
        """Remember the responder and the canonical domain, if allowed."""
        final = _host_of(page.embed_url)
        canonical = _canonical_domain(page.html)
        if canonical:
            if not is_primary:
                await self._remember(final, promote=False)
            await self._remember(canonical, promote=True)
        elif not is_primary:
            await self._remember(final, promote=True)
        if not is_primary:
            log.info("voe_mirror_used", url=candidate, mirror=page.embed_url)

    def _note_outcome(self, candidate: str, outcome: _Failure) -> None:
        host = outcome.host or _host_of(candidate)
        if outcome.kind == "dead":
            self._note_dead(host)
        else:
            self._note_failure(host)

    async def _fetch_embed_page(self, url: str) -> tuple[str | None, str | None]:
        """Fetch the embed page, following JS redirects and healing the pool.

        voe.sx sits behind DDoS-Guard, which answers VPN/datacenter exits
        with 403. The same video ID on the official Cloudflare mirror
        frontends still serves the player. A live mirror page names the
        current canonical domain; the resolver learns it and persists the
        list. When every known mirror fails, it probes the domain list for a
        replacement (two now, the rest in the background).

        A link is declared dead only when no candidate was blocked and at
        least one reachable mirror said 404/410. Otherwise the answer is
        ``ResolutionUnavailable``: not a verdict on the link, so the
        registry retries instead of caching it dead.
        """
        await self._ensure_mirrors()
        headers = self._headers()
        deadline = time.monotonic() + self._settings.embed_deadline_seconds
        source = _host_of(url)
        source_primary = source in {"voe.sx", "www.voe.sx"}
        known = [url, *_mirror_urls(url, self._active_mirrors(), self._mirrors)]
        blocked_any = False

        for candidate in known:
            is_primary = candidate == url and source_primary
            outcome = await self._try_embed(
                candidate, headers, deadline, is_primary=is_primary
            )
            if isinstance(outcome, _Page):
                await self._learn_page(candidate, outcome, is_primary=is_primary)
                return outcome.html, outcome.embed_url
            if outcome.kind == "dead" and is_primary:
                # The voe.sx primary itself says the video is gone.
                return None, None
            if outcome.kind == "skipped":
                blocked_any = True
                break
            self._note_outcome(candidate, outcome)
            if outcome.kind != "dead":
                blocked_any = True

        if not blocked_any:
            return None, None
        return await self._discover_and_fail(url, headers, deadline)

    async def _discover_and_fail(
        self, url: str, headers: dict[str, str], deadline: float
    ) -> tuple[str | None, str | None]:
        """Probe two fresh candidates now; background the rest, then raise."""
        if not self._discovery_enabled:
            raise ResolutionUnavailable(f"voe mirrors unavailable for {url}")
        for candidate in _mirror_urls(
            url,
            self._next_candidates(self._settings.discovery_batch),
            self._mirrors,
        ):
            outcome = await self._try_embed(
                candidate, headers, deadline, is_primary=False
            )
            if isinstance(outcome, _Page):
                await self._learn_page(candidate, outcome, is_primary=False)
                return outcome.html, outcome.embed_url
            if outcome.kind == "skipped":
                break
            self._note_outcome(candidate, outcome)
        self._start_discovery(url)
        raise ResolutionUnavailable(f"voe mirrors unavailable for {url}")

    def _start_discovery(self, url: str) -> None:
        """Probe the rest of the domain list in the background."""
        if not self._discovery_enabled:
            return
        if self._discovery_task is not None and not self._discovery_task.done():
            return
        task = asyncio.create_task(self._discover(url))
        task.add_done_callback(self._discovery_done)
        self._discovery_task = task

    def _discovery_done(self, task: asyncio.Task[None]) -> None:
        if self._discovery_task is task:
            self._discovery_task = None
        if not task.cancelled() and task.exception() is not None:
            log.error("voe_mirror_discovery_died", error=str(task.exception()))

    async def _discover(self, url: str) -> None:
        """Probe a window of domain-list candidates for a live mirror."""
        headers = self._headers()
        deadline = time.monotonic() + self._settings.discovery_deadline_seconds
        hosts = self._next_candidates(self._settings.discovery_window)
        if not hosts:
            return
        log.info("voe_mirror_discovery_started", url=url, candidates=len(hosts))
        sem = asyncio.Semaphore(self._settings.discovery_concurrency)

        async def probe(host: str) -> bool:
            async with sem:
                candidates = _mirror_urls(url, [host], self._mirrors)
                if not candidates:
                    return False
                outcome = await self._try_embed(
                    candidates[0], headers, deadline, is_primary=False
                )
                if isinstance(outcome, _Page):
                    await self._learn_page(candidates[0], outcome, is_primary=False)
                    log.info("voe_mirror_discovered", host=host)
                    return True
                if outcome.kind != "skipped":
                    self._note_outcome(candidates[0], outcome)
                return False

        try:
            found = await asyncio.gather(*(probe(host) for host in hosts))
        except Exception:  # noqa: BLE001 - a background probe must not escape
            log.exception("voe_mirror_discovery_error")
            return
        if not any(found):
            log.info("voe_mirror_discovery_failed", tried=len(hosts))

    async def _try_mkgma(self, html: str, embed_url: str) -> ResolvedStream | None:
        """Method 1: MKGMa or application/json deobfuscation."""
        encoded = None

        # Try MKGMa variable
        match = re.search(r"MKGMa\s*=\s*[\"'](.*?)[\"']", html)
        if match:
            encoded = match.group(1)

        # Try application/json script tag
        if encoded is None:
            match = re.search(
                r'<script[^>]*type\s*=\s*"application/json\s*"[^>]*>\s*\[\s*"(.*?)"',
                html,
            )
            if match:
                encoded = match.group(1)

        if encoded is None:
            return None

        # Try extracting tokens from the HTML first
        tokens = _extract_tokens(html)

        # If not found, try the external loader script
        if tokens is None:
            tokens = await self._fetch_loader_tokens(html, embed_url)

        if tokens is None:
            log.debug("voe_mkgma_no_tokens")
            return None

        data = _deobfuscate_mkgma(encoded, tokens)
        if data is None:
            return None

        video_url = _parse_video_json(data)
        if video_url and _is_valid_video_url(video_url):
            is_hls = ".m3u8" in video_url or "/hls" in video_url
            log.debug("voe_mkgma_success", is_hls=is_hls)
            return ResolvedStream(
                video_url=video_url,
                is_hls=is_hls,
                quality=StreamQuality.UNKNOWN,
            )
        return None

    async def _fetch_loader_tokens(self, html: str, embed_url: str) -> list[str] | None:
        """Fetch the external loader.js script to extract token array.

        VOE moved the MKGMa replacement tokens from inline HTML to an
        external ``/js/loader.*.js`` script.
        """
        match = re.search(r'src="(/js/loader\.[^"]+)"', html)
        if not match:
            return None

        # Build absolute URL from embed page origin
        loader_url = urljoin(embed_url, match.group(1))
        log.debug("voe_fetching_loader", url=loader_url)

        try:
            resp = await self._http.get(
                loader_url,
                follow_redirects=True,
                timeout=3.0,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                    ),
                    "Referer": embed_url,
                },
            )
            if resp.status_code != 200:
                return None
            return _extract_tokens(resp.text)
        except httpx.HTTPError:
            log.debug("voe_loader_fetch_failed", url=loader_url)
            return None

    def _try_direct_regex(self, html: str) -> ResolvedStream | None:
        """Method 2: Direct mp4/hls key in page source."""
        # Try mp4 key
        match = re.search(r"""['"]mp4['"]\s*:\s*['"]?(https?://[^"'\s]+)""", html)
        if match and _is_valid_video_url(match.group(1)):
            return ResolvedStream(video_url=match.group(1))

        # Try hls key
        match = re.search(r"""['"]hls['"]\s*:\s*['"]?(https?://[^"'\s]+)""", html)
        if match and _is_valid_video_url(match.group(1)):
            return ResolvedStream(video_url=match.group(1), is_hls=True)

        # Try /engine/hls URL
        match = re.search(r'"(https?://[^/]+/engine/hls[^"]+)"', html)
        if match and _is_valid_video_url(match.group(1)):
            return ResolvedStream(video_url=match.group(1), is_hls=True)

        return None

    def _try_b64_hls(self, html: str) -> ResolvedStream | None:
        """Method 3: Base64-encoded hls value."""
        match = re.search(r"'hls'\s*:\s*'(aHR0[^']+)", html)
        if match:
            try:
                decoded = _b64decode(match.group(1))
                if _is_valid_video_url(decoded):
                    return ResolvedStream(video_url=decoded, is_hls=True)
            except Exception:
                pass
        return None

    def _try_b64_vars(self, html: str) -> ResolvedStream | None:
        """Method 4: Base64-encoded variables (wc0, ey*, hex-named)."""
        patterns = [
            r"(?:var|let|const)\s*wc0\s*=\s*'([^']+)",
            r"(?:var|let|const)\s*[^=]+\s*=\s*'(ey[^']+)",
            r"(?:var|let|const)\s*[a-f0-9]+\s*=\s*'([^']+)",
            r"""['"]hls['"]\s*:\s*['"]([^"']+)""",
        ]

        for pattern in patterns:
            match = re.search(pattern, html)
            if not match:
                continue

            raw = match.group(1)
            try:
                decoded = _b64decode(raw)
            except Exception:
                continue

            # If starts with "}", reverse it first
            if decoded.startswith("}"):
                decoded = decoded[::-1]

            if decoded.startswith("http") and _is_valid_video_url(decoded):
                is_hls = ".m3u8" in decoded or "/hls" in decoded
                return ResolvedStream(video_url=decoded, is_hls=is_hls)

            # Try as JSON
            try:
                data = json.loads(decoded)
                if isinstance(data, dict):
                    video_url = _parse_video_json(data)
                    if video_url and _is_valid_video_url(video_url):
                        is_hls = ".m3u8" in video_url or "/hls" in video_url
                        return ResolvedStream(
                            video_url=video_url,
                            is_hls=is_hls,
                        )
            except (json.JSONDecodeError, ValueError):
                continue

        return None
