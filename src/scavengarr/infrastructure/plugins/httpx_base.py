"""Shared base class for httpx-based Python plugins.

Eliminates boilerplate that is duplicated across 27+ plugins:
client lifecycle, domain verification, cleanup, safe fetch/parse,
and semaphore creation.

This base class lives in the *infrastructure* layer because it depends
on ``httpx`` and ``structlog``.  The *domain* layer only knows
``PluginProtocol``; plugins that inherit from ``HttpxPluginBase``
structurally satisfy that Protocol.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal
from urllib.parse import urljoin, urlparse

import httpx
import structlog

from scavengarr.domain.entities.stremio import EpisodeRef
from scavengarr.domain.plugins.base import PluginUnreachableError, SearchResult
from scavengarr.domain.ports.browser_fetcher import BrowserFetcherPort, BrowserSession
from scavengarr.domain.ports.cache import CachePort
from scavengarr.domain.ports.plugin_history import mark_challenge, settle_challenge
from scavengarr.infrastructure.browser.cloudflare import is_cloudflare_challenge
from scavengarr.infrastructure.captcha.detect import (
    detect_challenge,
    detect_challenge_headers,
)

from .categories import category_matches
from .constants import (
    ANSWERING_DOMAIN_RECHECK_S,
    DEFAULT_CLIENT_TIMEOUT,
    DEFAULT_DOMAIN_CHECK_TIMEOUT,
    DEFAULT_MAX_CONCURRENT,
    DEFAULT_MAX_RESULTS,
    DEFAULT_USER_AGENT,
    search_max_results,
)
from .domain_list import (
    DOMAIN_LIST_FAILED_TTL_S,
    DOMAIN_LIST_TTL_S,
    read_domain_list,
    serves_site,
)

# Browser fallback budget per page: covers a Turnstile click + redirect
_BROWSER_FETCH_TIMEOUT_S = 30.0
# Same-host redirects followed by _resolve_redirect() before giving up
_MAX_REDIRECT_HOPS = 5
# How long a host that showed a Cloudflare challenge skips plain httpx
_CF_BLOCK_MEMO_S = 30 * 60
# A challenge this soon after httpx took over the browser's session means the
# site does not accept that session from httpx: its pages go to the browser
_SESSION_TRUST_S = 5 * 60
# A domain that only answered an error page or a challenge at the domain
# check serves this long, then the check runs again; a transient 429, 403
# or 404 at check time must not pin a domain for the process lifetime


def _forget_solve(solve: asyncio.Task[str | None]) -> None:
    """Drop a finished browser solve; its error was logged by the solve."""
    HttpxPluginBase._background_solves.discard(solve)
    if not solve.cancelled():
        solve.exception()  # retrieved: a cut request never awaits it


def _site_answers(resp: httpx.Response) -> bool:
    """The domain's site is up: an answer below 500 (an error page is still
    the site), or a challenge (up behind Cloudflare: kinoger answers 403
    with ``cf-mitigated: challenge``), read from the HEAD answer's headers
    by the health prober's rule (``detect_challenge_headers``)."""
    return (
        resp.status_code < 500
        or detect_challenge_headers(resp.status_code, resp.headers) is not None
    )


class HttpxPluginBase:
    """Shared base for httpx-based Python plugins.

    Subclasses **must** set:
    - ``name``
    - ``provides`` (``"stream"`` | ``"download"`` | ``"both"``)
    - ``_domains`` (list with at least one domain string)

    Subclasses **must** override:
    - ``search()`` (the abstract stub raises ``NotImplementedError``)

    Subclasses **may** override:
    - ``version``, ``mode``, ``languages``
    - ``_max_concurrent``, ``_max_results``, ``_timeout``
    - ``_user_agent``
    """

    # --- Shared HTTP client (set once, used by all instances) ---
    _shared_http_client: httpx.AsyncClient | None = None
    # --- Browser fallback for Cloudflare challenges (set once, optional) ---
    _browser_fetcher: BrowserFetcherPort | None = None
    # --- The app's cache (set once, optional): what a plugin keeps across
    # requests, e.g. the episode index of a series (episode_index.py) ---
    _cache: CachePort | None = None
    # host -> monotonic deadline: hosts that answered with a challenge go
    # straight to the browser (a doomed httpx request still counts against
    # the site's rate limit)
    _cf_blocked_until: dict[str, float] = {}  # noqa: RUF012  # shared on purpose
    # host -> the browser's User-Agent and when httpx took over the browser's
    # session for that site (its clearance cookie is valid with that UA only)
    _browser_user_agents: dict[str, str] = {}  # noqa: RUF012  # shared on purpose
    _session_adopted_at: dict[str, float] = {}  # noqa: RUF012  # shared on purpose
    # hosts whose last browser solve clicked the challenge checkbox: the
    # next solve of such a host may click at once (fast_click, turnstile.py)
    _click_hosts: set[str] = set()  # noqa: RUF012  # shared on purpose
    # browser solves in flight (kept referenced: they outlive cut requests)
    _background_solves: set[asyncio.Task[str | None]] = set()  # noqa: RUF012

    # --- Must be set by subclass ---
    name: str = ""
    provides: str = "download"

    # --- Overridable defaults ---
    version: str = "1.0.0"
    mode: str = "httpx"
    languages: list[str] = ["de"]  # noqa: RUF012  # subclass overrides
    # Sites that front one database share a group name: a Stremio request
    # asks one of them (the next when its circuit breaker opens)
    mirror_group: str | None = None

    @property
    def default_language(self) -> str:
        """First language — backward-compatible property."""
        return self.languages[0]

    _domains: list[str] = []  # noqa: RUF012  # subclass overrides
    # The site's official list of its addresses (``https://filmo.domains/``)
    # and the CSS selector of an element only the site's own landing page
    # shows (its link to that list): a listed host serves the site only
    # with it, since parked and for-sale domains answer below 400 too
    domain_list_url: str | None = None
    domain_marker: str | None = None
    _max_concurrent: int = DEFAULT_MAX_CONCURRENT
    _max_results: int = DEFAULT_MAX_RESULTS
    _timeout: float = DEFAULT_CLIENT_TIMEOUT
    _user_agent: str = DEFAULT_USER_AGENT
    cache_ttl: int | None = None

    @classmethod
    def set_shared_http_client(cls, client: httpx.AsyncClient) -> None:
        """Inject a shared HTTP client for all httpx plugin instances.

        When set, plugins reuse this client instead of creating their
        own.  Per-plugin timeout and headers are applied per-request
        so each plugin's overrides still work.
        """
        cls._shared_http_client = client

    @staticmethod
    def set_browser_fetcher(fetcher: BrowserFetcherPort | None) -> None:
        """Inject the browser used when a site answers with a CF challenge.

        Set on the base class so every plugin sees it; ``None`` disables
        the fallback (``playwright.browser_fallback: false``).
        """
        HttpxPluginBase._browser_fetcher = fetcher
        HttpxPluginBase._cf_blocked_until.clear()
        HttpxPluginBase._browser_user_agents.clear()
        HttpxPluginBase._session_adopted_at.clear()
        HttpxPluginBase._click_hosts.clear()

    @staticmethod
    def set_cache(cache: CachePort | None) -> None:
        """Inject the app's cache for every httpx plugin.

        A plugin keeps what it reads once for many requests under a key
        of its own (``<plugin>:episodes:<version>:<slug>``); ``None``
        (tests, no cache) makes it read anew every time.
        """
        HttpxPluginBase._cache = cache

    def _cf_fetcher_for(self, url: str) -> BrowserFetcherPort | None:
        """The browser fetcher if *url*'s host recently showed a challenge."""
        fetcher = self._browser_fetcher
        host = urlparse(url).hostname or ""
        if fetcher is None or self._cf_blocked_until.get(host, 0.0) < time.monotonic():
            return None
        return fetcher

    def _mark_cf_blocked(self, url: str) -> None:
        """Remember *url*'s host as challenging (its pages go through the
        browser), and the challenge in the running search's record."""
        host = urlparse(url).hostname or ""
        self._cf_blocked_until[host] = time.monotonic() + _CF_BLOCK_MEMO_S
        mark_challenge()

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._domain_verified: bool = False
        # Until when an answering-only domain (_use_domain, pinned=False)
        # serves without a new check
        self._domain_recheck_at: float = 0.0
        self.base_url: str = f"https://{self._domains[0]}" if self._domains else ""
        # The base URL before the site moved (_follow_site_move)
        self._moved_from: str | None = None
        self._log = structlog.get_logger(self.name or __name__)

    @property
    def effective_max_results(self) -> int:
        """Max results respecting caller context (e.g. Stremio limit)."""
        ctx = search_max_results.get(None)
        if ctx is not None:
            return min(ctx, self._max_results)
        return self._max_results

    # Whether a result labelled *accepted* answers a request for *requested*
    _category_matches = staticmethod(category_matches)

    # ------------------------------------------------------------------
    # Client lifecycle
    # ------------------------------------------------------------------

    async def _ensure_client(self) -> httpx.AsyncClient:
        """Return an HTTP client, preferring the shared instance."""
        if self._client is not None:
            return self._client

        if self._shared_http_client is not None:
            self._client = self._shared_http_client
        else:
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                follow_redirects=True,
                headers={"User-Agent": self._user_agent},
            )
        return self._client

    @property
    def _single_domain(self) -> bool:
        """Whether the site has one domain only and no domain list, so the
        domain check has nothing to choose from."""
        return len(self._domains) <= 1 and not self.domain_list_url

    async def _verify_domain(self) -> None:
        """Find and cache a working domain from the fallback list.

        Uses the *final* URL after redirects so that domains that
        redirect (e.g. ``aniworld.info`` → ``www.aniworld.info``)
        produce a correct ``base_url`` for subsequent requests. The first
        domain answering below 400 wins and stays for the process
        lifetime; without one, the first that answers at all
        (``_site_answers``: an error page, or a Cloudflare challenge the
        plugin's browser fallback solves) serves the searches of the next
        ``ANSWERING_DOMAIN_RECHECK_S`` and is checked again then. When no
        domain answers, a host of the site's domain list that serves the
        site (``_listed_domain``) is pinned like one. Raises
        ``PluginUnreachableError`` when none answers; the next search
        checks again.
        """
        if self._domain_verified or self._single_domain:
            self._domain_verified = True
            return
        if time.monotonic() < self._domain_recheck_at:
            return

        client = await self._ensure_client()
        answering: tuple[str, httpx.Response] | None = None
        for domain in self._domains:
            url = f"https://{domain}/"
            try:
                # The browser's User-Agent, as the plugin's requests send it: a
                # site behind Cloudflare blocks the shared client's bot UA
                resp = await client.head(
                    url,
                    timeout=DEFAULT_DOMAIN_CHECK_TIMEOUT,
                    headers={"User-Agent": self._user_agent},
                )
            except Exception:  # noqa: BLE001
                self._log.debug(f"{self.name}_domain_check_failed", domain=domain)
                continue
            if resp.status_code < 400:
                self._use_domain(domain, resp, pinned=True)
                return
            if answering is None and _site_answers(resp):
                answering = (domain, resp)

        if answering is not None:
            domain, resp = answering
            self._log.info(
                f"{self.name}_domain_answers", domain=domain, status=resp.status_code
            )
            self._use_domain(domain, resp, pinned=False)
            return
        if await self._listed_domain(client):
            return
        self._log.warning(f"{self.name}_no_domain_reachable")
        raise PluginUnreachableError(self.name)

    async def _listed_domain(self, client: httpx.AsyncClient) -> bool:
        """Pin the first host of the site's domain list beyond ``_domains``
        whose landing page shows ``domain_marker``; ``False`` without one."""
        if not self.domain_list_url or not self.domain_marker:
            return False
        own = {d.lower().removeprefix("www.") for d in self._domains}
        for host in await self._domain_list(client):
            if host.removeprefix("www.") in own:
                continue
            try:
                resp = await client.get(
                    f"https://{host}/",
                    timeout=DEFAULT_DOMAIN_CHECK_TIMEOUT,
                    headers={"User-Agent": self._user_agent},
                )
            except httpx.HTTPError:
                self._log.debug(f"{self.name}_domain_check_failed", domain=host)
                continue
            if resp.status_code < 400 and await serves_site(
                resp.text, self.domain_marker
            ):
                self._log.info("plugin_domain_list_host", plugin=self.name, host=host)
                self._use_domain(host, resp, pinned=True)
                return True
        return False

    async def _domain_list(self, client: httpx.AsyncClient) -> list[str]:
        """The hosts of the site's domain list, read at most once a day
        (an hour after a failed read) through the app's cache."""
        cache = self._cache
        if cache is None or not self.domain_list_url:
            self._log.debug("plugin_domain_list_skipped", plugin=self.name)
            return []
        key = f"{self.name}:domain_list:v1"
        cached = await cache.get(key)
        if isinstance(cached, list):
            return [str(h) for h in cached]
        try:
            hosts = await read_domain_list(
                client, self.domain_list_url, self._user_agent
            )
        except (httpx.HTTPError, ValueError) as exc:
            self._log.warning(
                "plugin_domain_list_failed", plugin=self.name, error=str(exc)
            )
            await cache.set(key, [], ttl=DOMAIN_LIST_FAILED_TTL_S)
            return []
        await cache.set(key, hosts, ttl=DOMAIN_LIST_TTL_S)
        return hosts

    def _use_domain(self, domain: str, resp: httpx.Response, *, pinned: bool) -> None:
        """Take the domain's final URL after any redirects (e.g. a ``www.``
        prefix) as ``base_url``: for the process lifetime when *pinned* (the
        domain works), else for ``ANSWERING_DOMAIN_RECHECK_S`` (it only
        answered an error page or a challenge)."""
        self.base_url = str(resp.url).rstrip("/")
        self._domain_verified = pinned
        self._domain_recheck_at = (
            0.0 if pinned else time.monotonic() + ANSWERING_DOMAIN_RECHECK_S
        )
        self._log.info(
            f"{self.name}_domain_found", domain=domain, resolved=resp.url.host
        )

    async def cleanup(self) -> None:
        """Close httpx client (skip if it is the shared instance)."""
        if self._client is not None and self._client is not self._shared_http_client:
            await self._client.aclose()
        self._client = None
        self._domain_verified = False
        self._domain_recheck_at = 0.0

    def _follow_site_move(self, resp: httpx.Response) -> None:
        """Make a permanent move of the site to another host the base URL.

        Only a chain of permanent redirects (301/308) from the base host
        counts. hdfilme answered every search with a 301 from
        hdfilme.cafe to hdfilme.ceo: one more round trip per request.
        """
        history = resp.history
        if not history or any(r.status_code not in (301, 308) for r in history):
            return
        old = httpx.URL(self.base_url).netloc
        if history[0].url.netloc != old or resp.url.netloc == old:
            return
        if self._moved_from is None:
            self._moved_from = self.base_url
        self.base_url = f"{resp.url.scheme}://{resp.url.netloc.decode('ascii')}"
        self._log.info(
            f"{self.name}_site_moved",
            old=old.decode("ascii"),
            new=resp.url.netloc.decode("ascii"),
        )

    def _undo_site_move(self, url: str) -> None:
        """Go back to the base URL the site moved from when *url*, on the
        host it moved to, gets no answer.

        hdfilme moves on every few days, and its old host redirects to the
        newest one; a new host that died kept every search on it until a
        restart.
        """
        moved_from = self._moved_from
        host = httpx.URL(url).netloc
        if moved_from is None or host != httpx.URL(self.base_url).netloc:
            return
        self.base_url, self._moved_from = moved_from, None
        self._log.warning(
            f"{self.name}_site_move_undone",
            host=host.decode("ascii"),
            base_url=moved_from,
        )

    # ------------------------------------------------------------------
    # Convenience helpers
    # ------------------------------------------------------------------

    async def _safe_fetch(
        self,
        url: str,
        *,
        method: str = "GET",
        context: str = "",
        raising: bool = False,
        **kwargs: Any,
    ) -> httpx.Response | None:
        """Fetch *url* with structured error logging.

        Sends the plugin's timeout and User-Agent like ``_fetch_text()``
        (``_request_kwargs()``: the browser's User-Agent to a site whose
        session httpx took over); the caller's *headers* go on top.
        Returns ``None`` on failure instead of raising. A challenge answer
        is told apart from an error page (``detect_challenge``, as in
        ``_fetch_text()``): logged as ``<plugin>_challenge``, the host put
        into the browser memo, so the plugin's ``_fetch_text()`` calls go
        to the browser; the fallback itself stays with ``_fetch_text()``,
        a plugin behind a challenge fetches its pages with it.

        *raising* is the search page's mode, as in ``_fetch_text()``: a
        domain that does not answer (a 5xx without a challenge, a transport
        error, a connect timeout) raises ``PluginUnreachableError``, a later
        timeout ``TimeoutError``; a challenge and a 4xx stay ``None``.
        """
        client = await self._ensure_client()

        defaults = self._request_kwargs(client, url)
        if "timeout" in defaults:
            kwargs.setdefault("timeout", defaults["timeout"])
        if "headers" in defaults:
            kwargs["headers"] = {**defaults["headers"], **(kwargs.get("headers") or {})}

        try:
            handler = getattr(client, method.lower(), client.get)
            resp = await handler(url, **kwargs)
            resp.raise_for_status()
            self._follow_site_move(resp)
            return resp
        except httpx.HTTPStatusError as exc:
            challenge = self._log_http_error(url, exc.response, context)
            if raising and challenge is None and exc.response.status_code >= 500:
                raise PluginUnreachableError(self.name) from exc
        except Exception as exc:  # noqa: BLE001
            failure = self._request_failed(url, exc, context)
            if raising and failure is not None:
                raise failure from exc
        return None

    def _log_http_error(
        self, url: str, resp: httpx.Response, context: str
    ) -> str | None:
        """Log an error answer to ``_safe_fetch()``: a challenge as
        ``<plugin>_challenge`` with the host put into the browser memo, else
        ``<plugin>_http_error``. Returns the challenge, ``None`` for none."""
        challenge = detect_challenge(resp.status_code, resp.text, resp.headers)
        if challenge is not None:
            self._mark_cf_blocked(url)
            # No browser tries this answer: the search did not get past it
            settle_challenge(solved=False)
            self._log.warning(
                f"{self.name}_challenge",
                url=url,
                host=urlparse(url).hostname or "",
                status=resp.status_code,
                challenge=challenge,
                context=context,
            )
            return challenge
        self._log.warning(
            f"{self.name}_http_error",
            url=url,
            status=resp.status_code,
            context=context,
        )
        return None

    async def _fetch_text(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        context: str = "",
        headers: dict[str, str] | None = None,
        raising: bool = False,
    ) -> str | None:
        """GET *url* and return the body text (``None`` on failure).

        When the site answers with a Cloudflare challenge and a browser
        fetcher is injected, the same URL (query string included) is loaded
        through the browser instead, and later requests to the site go on
        with the browser's session (see ``_fetch_via_browser()``).  Without
        a fetcher this behaves like a plain GET with ``_safe_fetch()``-style
        logging.  A host in the browser memo goes straight to the browser.
        *headers* go with the httpx request and, when the page goes to the
        browser, with the browser's requests too (an API that needs a header
        such as ``X-XSRF-TOKEN`` keeps it).

        *raising* is the search page's mode (``_fetch_search_page()``): a
        domain that does not answer (a 5xx without a challenge, a transport
        error, a connect timeout) raises ``PluginUnreachableError``, and a
        later timeout ``TimeoutError``; every other failure stays ``None``.
        """
        memo_fetcher = self._cf_fetcher_for(url)
        if memo_fetcher is not None:
            full_url = str(httpx.URL(url, params=params)) if params else url
            return await memo_fetcher.fetch_text(
                full_url,
                timeout=_BROWSER_FETCH_TIMEOUT_S,
                headers=headers,
                fast_click=(urlparse(url).hostname or "") in self._click_hosts,
            )

        client = await self._ensure_client()
        kwargs = self._request_kwargs(client, url)
        if params:
            kwargs["params"] = params
        if headers:
            kwargs["headers"] = {**kwargs.get("headers", {}), **headers}

        try:
            resp = await client.get(url, **kwargs)
        except Exception as exc:  # noqa: BLE001
            failure = self._request_failed(url, exc, context)
            if raising and failure is not None:
                raise failure from exc
            return None

        if resp.status_code < 400:
            self._follow_site_move(resp)
            return resp.text
        return await self._error_answer(
            url, resp, context=context, raising=raising, headers=headers
        )

    def _request_failed(
        self, url: str, exc: Exception, context: str
    ) -> Exception | None:
        """Log a request of ``_fetch_text()`` or ``_safe_fetch()`` that got no
        answer, and return what their raising mode raises for it.

        A timeout or a transport error sends the base URL back to where the
        site moved from (``_undo_site_move()``). A domain that does not
        answer (a transport error, a connect timeout) is
        ``PluginUnreachableError``, as in the domain check, a later timeout
        ``TimeoutError``; another error (a bad URL) stays lenient (``None``).
        """
        if isinstance(exc, httpx.TransportError):  # a timeout is one too
            self._undo_site_move(url)
        if isinstance(exc, httpx.TimeoutException):
            self._log.warning(f"{self.name}_timeout", url=url, context=context)
            if isinstance(exc, httpx.ConnectTimeout):
                return PluginUnreachableError(self.name)
            return TimeoutError(f"{self.name}: {context or 'page'} timed out")
        self._log.warning(
            f"{self.name}_fetch_error", url=url, error=str(exc), context=context
        )
        if isinstance(exc, httpx.TransportError):
            return PluginUnreachableError(self.name)
        return None

    async def _error_answer(
        self,
        url: str,
        resp: httpx.Response,
        *,
        context: str,
        raising: bool,
        headers: dict[str, str] | None = None,
    ) -> str | None:
        """An answer from 400 up to ``_fetch_text()``: a Cloudflare page goes
        to the browser fetcher; anything else is logged as
        ``<plugin>_http_error`` (a challenge marked unsolved) and is
        ``None``, or ``PluginUnreachableError`` for a 5xx without a
        challenge in the raising mode."""
        challenge = detect_challenge(resp.status_code, resp.text, resp.headers)
        fetcher = self._browser_fetcher
        if fetcher is not None and challenge == "cloudflare_page":
            return await self._fetch_via_browser(
                fetcher,
                str(resp.url),
                context=context,
                challenge=challenge,
                headers=headers,
            )

        if challenge is not None:
            mark_challenge()
            settle_challenge(solved=False)
        self._log.warning(
            f"{self.name}_http_error",
            url=url,
            status=resp.status_code,
            context=context,
            challenge=challenge,
        )
        if raising and challenge is None and resp.status_code >= 500:
            raise PluginUnreachableError(self.name)
        return None

    async def _fetch_search_page(
        self,
        path: str,
        *,
        params: dict[str, str] | None = None,
        context: str = "search",
        method: Literal["GET", "POST"] = "GET",
        data: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> str | None:
        """Fetch the search page *path* below ``base_url`` in the raising
        mode and return its text: a failure of the site stays one, so the
        plugin record counts a timeout or an unreachable site instead of a
        search without results.

        A GET goes through ``_fetch_text()``, a POST (a search form, an API;
        *data* or *json_body* as its body) through ``_safe_fetch()``; *headers*
        go on top of the plugin's own. A domain that does not answer sends
        the page to the domain the domain check finds then
        (``_verify_domain()``), and ``PluginUnreachableError`` follows when
        none answers or the page fails there too. A later timeout raises
        ``TimeoutError``. Every other answer is the lenient one: a challenge
        goes to the browser (a GET) or the challenge record, a 4xx is
        ``None``.
        """

        async def fetch() -> str | None:
            url = f"{self.base_url}{path}"
            if method == "GET":
                return await self._fetch_text(
                    url, params=params, context=context, headers=headers, raising=True
                )
            sent = {
                "params": params,
                "headers": headers,
                "data": data,
                "json": json_body,
            }
            resp = await self._safe_fetch(
                url,
                method=method,
                context=context,
                raising=True,
                **{key: value for key, value in sent.items() if value is not None},
            )
            return None if resp is None else resp.text

        try:
            return await fetch()
        except PluginUnreachableError:
            if self._single_domain:
                raise
        # The domain stopped answering: the check looks at every domain again
        self._domain_verified = False
        self._domain_recheck_at = 0.0
        await self._verify_domain()
        return await fetch()

    async def _fetch_via_browser(
        self,
        fetcher: BrowserFetcherPort,
        url: str,
        *,
        context: str,
        challenge: str,
        headers: dict[str, str] | None = None,
    ) -> str | None:
        """Load *url* in the browser and let httpx go on with its session.

        The browser passes the site's challenge once (seconds; on the production
        host several); every further page through it would cost that again.
        The site's cookies and the browser's User-Agent pass the same check
        through httpx, so later requests carry them. The host stays in the
        browser memo while the browser works (parallel requests do not try
        httpx), and for good when httpx meets a challenge despite a session
        taken over less than ``_SESSION_TRUST_S`` ago: that site binds its
        clearance to the browser. The solve runs on when the Stremio deadline
        cuts the request that started it, so the next request gets the
        session (on the production host under load a solve took 20 s).
        """
        host = urlparse(url).hostname or ""
        self._mark_cf_blocked(url)
        adopted_at = self._session_adopted_at.get(host)
        if adopted_at is not None and time.monotonic() - adopted_at < _SESSION_TRUST_S:
            self._log.info(
                f"{self.name}_browser_session_rejected", url=url, context=context
            )
            body = await fetcher.fetch_text(
                url, timeout=_BROWSER_FETCH_TIMEOUT_S, headers=headers
            )
            settle_challenge(solved=body is not None)
            return body

        self._log.info(
            f"{self.name}_browser_fallback",
            url=url,
            context=context,
            challenge=challenge,
            fast_click=host in self._click_hosts,
        )
        solve = asyncio.create_task(
            self._solve_and_adopt(fetcher, url, headers=headers)
        )
        self._background_solves.add(solve)
        solve.add_done_callback(_forget_solve)
        # A failed solve or a cut request leaves the challenge open: unsolved
        shield_started = time.monotonic()
        body = await asyncio.shield(solve)
        shield_ms = int((time.monotonic() - shield_started) * 1000)
        stats = fetcher.last_solve(host) if body is not None else None
        if stats is not None:
            if stats.clicked:
                self._click_hosts.add(host)
            else:
                self._click_hosts.discard(host)
        # wait_ms is the whole shield wait, duration_ms the solve itself;
        # what is left of the wait was spent queued for the browser
        self._log.info(
            f"{self.name}_cloudflare_solved",
            url=url,
            host=host,
            duration_ms=stats.duration_ms if stats is not None else shield_ms,
            wait_ms=shield_ms,
            queue_wait_ms=(
                max(0, shield_ms - stats.duration_ms) if stats is not None else 0
            ),
            clicked=stats.clicked if stats is not None else None,
        )
        settle_challenge(solved=body is not None)
        return body

    async def _solve_and_adopt(
        self,
        fetcher: BrowserFetcherPort,
        url: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> str | None:
        """Load *url* in the browser, then take over the browser's session.

        A host in ``_click_hosts`` last needed a click: the browser ticks
        its challenge checkbox at once (``fast_click``).
        """
        host = urlparse(url).hostname or ""
        fast_click = host in self._click_hosts
        try:
            body = await fetcher.fetch_text(
                url,
                timeout=_BROWSER_FETCH_TIMEOUT_S,
                headers=headers,
                fast_click=fast_click,
            )
            if body is None:
                return None
            session = await fetcher.session(url)
            if isinstance(session, BrowserSession):
                await self._adopt_browser_session(url, session)
            return body
        except Exception:
            # Nobody may await a solve whose request was cut: log it here
            self._log.warning(
                f"{self.name}_browser_solve_failed",
                url=url,
                host=host,
                fast_click=fast_click,
                exc_info=True,
            )
            raise

    async def _adopt_browser_session(self, url: str, session: BrowserSession) -> None:
        """Send the browser's cookies and User-Agent with requests to *url*'s site."""
        await self._use_browser_session(url, session.cookies)
        host = urlparse(url).hostname or ""
        self._browser_user_agents[host] = session.user_agent
        self._session_adopted_at[host] = time.monotonic()
        self._cf_blocked_until.pop(host, None)
        self._log.info(
            f"{self.name}_browser_session_adopted",
            host=host,
            cookies=sorted(session.cookies),
        )

    def _parse_json_text(self, body: str | None, context: str = "") -> dict | None:
        """Decode a JSON object from ``_fetch_text()`` (``None`` on failure)."""
        if body is None:
            return None
        try:
            data = json.loads(body)
        except (json.JSONDecodeError, ValueError):
            self._log.warning(f"{self.name}_invalid_json", context=context)
            return None
        return data if isinstance(data, dict) else None

    async def _resolve_own_links(
        self,
        links: list[dict[str, str]],
        sem: asyncio.Semaphore | None = None,
        *,
        referer: str = "",
    ) -> list[dict[str, str]]:
        """Replace link-out URLs on the plugin's own host by their targets.

        Sites like filmfans/serienfans hand out ``/external/<hash>`` URLs that
        redirect to the hoster or link container. Behind Cloudflare nobody
        downstream (link validation, JDownloader) can follow them, so they are
        resolved here; links that do not resolve are dropped. Links on other
        hosts are kept as they are. At most ``_max_concurrent`` redirects run
        at once (*sem* shares that bound across calls). *referer* goes with
        each request for a site that redirects a link-out only when it is
        opened from the page that lists it.
        """
        own_host = urlparse(self.base_url).hostname
        bound = sem or self._new_semaphore()

        async def _one(link: dict[str, str]) -> dict[str, str] | None:
            url = link.get("link", "")
            if urlparse(url).hostname != own_host:
                return link
            async with bound:
                target = await self._resolve_redirect(
                    url, context="link", referer=referer
                )
            return {**link, "link": target} if target else None

        resolved = await asyncio.gather(*(_one(link) for link in links))
        return [link for link in resolved if link is not None]

    async def _resolve_link_out(self, url: str) -> list[str]:
        """The download link behind one link-out on the plugin's own host, for
        a grab (``GrabResolvingPlugin.resolve_download``).

        For sites that let only a few link-outs through per second
        (serienfans, filmfans): resolving every result's at search time took
        minutes, a grab resolves one release's. A link on another host is
        kept as it is; a link-out that does not leave its host gives none.
        """
        if urlparse(url).hostname != urlparse(self.base_url).hostname:
            return [url]
        target = await self._resolve_redirect(url, context="grab")
        return [target] if target else []

    def _request_kwargs(
        self, client: httpx.AsyncClient, url: str = ""
    ) -> dict[str, Any]:
        """Per-plugin timeout and User-Agent when using the shared client.

        Requests to a site whose browser session httpx took over send the
        browser's User-Agent instead (*url* names the site).
        """
        browser_ua = self._browser_user_agents.get(urlparse(url).hostname or "")
        if client is not self._shared_http_client:
            return {"headers": {"User-Agent": browser_ua}} if browser_ua else {}
        return {
            "timeout": httpx.Timeout(self._timeout),
            "headers": {"User-Agent": browser_ua or self._user_agent},
        }

    async def _use_browser_session(self, url: str, cookies: dict[str, str]) -> None:
        """Send *cookies* (a browser's session) with later requests to *url*'s site.

        For sites that trust a session once it passed a gate in the browser
        (e.g. a Turnstile widget before link-outs). The site's own cookies in
        the client are dropped first, so no stale session is sent alongside.
        """
        client = await self._ensure_client()
        host = urlparse(url).hostname or ""
        jar = client.cookies.jar
        for cookie in list(jar):
            if cookie.domain.lstrip(".") == host:
                jar.clear(cookie.domain, cookie.path, cookie.name)
        for name, value in cookies.items():
            client.cookies.set(name, value, domain=host)

    async def _resolve_redirect(
        self, url: str, *, context: str = "", referer: str = ""
    ) -> str | None:
        """Return the off-site target of a link-out URL (``/external/<hash>``).

        Follows same-host redirects (up to ``_MAX_REDIRECT_HOPS``) and returns
        the first ``Location`` on another host, without loading it. When the
        site answers with a Cloudflare challenge, the injected browser fetcher
        resolves it instead (directly, if the host showed a challenge within
        ``_CF_BLOCK_MEMO_S``).  ``None`` when *url* does not leave its host.
        *referer* is sent as ``Referer``: some sites redirect a link-out only
        when it is opened from the page that lists it.
        """
        memo_fetcher = self._cf_fetcher_for(url)
        if memo_fetcher is not None:
            redirect = await memo_fetcher.resolve_redirect(
                url, timeout=_BROWSER_FETCH_TIMEOUT_S
            )
            return redirect.target

        client = await self._ensure_client()
        kwargs = self._request_kwargs(client, url)
        if referer:
            base_headers = kwargs.get("headers")
            headers = dict(base_headers) if isinstance(base_headers, dict) else {}
            kwargs["headers"] = {**headers, "Referer": referer}
        current = url
        for _ in range(_MAX_REDIRECT_HOPS):
            try:
                resp = await client.get(current, follow_redirects=False, **kwargs)
            except Exception as exc:  # noqa: BLE001
                self._log.warning(
                    f"{self.name}_redirect_error",
                    url=current,
                    error=str(exc),
                    context=context,
                )
                return None
            location = resp.headers.get("location") if resp.is_redirect else None
            if location:
                target = urljoin(current, location)
                if urlparse(target).hostname != urlparse(url).hostname:
                    return target
                current = target
                continue
            fetcher = self._browser_fetcher
            if fetcher is not None and is_cloudflare_challenge(
                resp.status_code, resp.text
            ):
                self._mark_cf_blocked(current)
                redirect = await fetcher.resolve_redirect(
                    current, timeout=_BROWSER_FETCH_TIMEOUT_S
                )
                # Past the challenge, a link-out without a target is dead, not
                # unsolved (code review 2026-10-12, finding 14)
                settle_challenge(solved=redirect.passed)
                return redirect.target
            self._log.debug(
                f"{self.name}_no_redirect",
                url=current,
                status=resp.status_code,
                context=context,
            )
            return None
        return None

    def _safe_parse_json(
        self,
        response: httpx.Response,
        context: str = "",
    ) -> dict | list | None:
        """Parse JSON response with structured error logging."""
        try:
            return response.json()
        except (json.JSONDecodeError, ValueError):
            self._log.warning(
                f"{self.name}_invalid_json",
                url=str(response.url),
                context=context,
            )
            return None

    def _new_semaphore(self) -> asyncio.Semaphore:
        """Create a bounded semaphore for concurrent detail scraping."""
        return asyncio.Semaphore(self._max_concurrent)

    # ------------------------------------------------------------------
    # Per-request isolation (passthrough for httpx plugins)
    # ------------------------------------------------------------------

    async def isolated_search(
        self,
        query: str,
        category: int | None = None,
        *,
        season: int | None = None,
        episode: int | None = None,
        episode_ref: EpisodeRef | None = None,
    ) -> list[SearchResult]:
        """Run search — httpx plugins need no context isolation.

        *episode_ref* (the runner gives it to a plugin that locates
        episodes only, see ``PluginProtocol``) reaches ``search()`` as a
        keyword; without one ``search()`` is called as before the
        reference existed, so a plugin without the keyword keeps working.
        """
        # A plugin that locates episodes takes the reference as a keyword
        # of its search(); the base signature has none
        search: Callable[..., Awaitable[list[SearchResult]]] = self.search
        extra: dict[str, EpisodeRef] = {}
        if episode_ref is not None:
            extra["episode_ref"] = episode_ref
        return await search(query, category, season=season, episode=episode, **extra)

    # ------------------------------------------------------------------
    # Abstract search (subclass must implement)
    # ------------------------------------------------------------------

    async def search(
        self,
        query: str,
        category: int | None = None,
        season: int | None = None,
        episode: int | None = None,
    ) -> list[SearchResult]:
        """Search the site and return normalised results.

        Subclasses **must** override this method.
        """
        raise NotImplementedError(f"{type(self).__name__}.search() not implemented")
