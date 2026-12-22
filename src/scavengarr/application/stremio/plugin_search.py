"""Run plugin searches for Stremio requests.

Fans a set of queries out over a set of plugins within the global
concurrency budget, with per-plugin timeout, circuit breaker, metrics,
episode filtering and result validation. The request's answer budget cuts
no plugin: one that returns after it counts as ``late``. A mirror group's
standby is the exception: it is the extra run for this answer, so it gets
the time left of the answer budget.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import (
    Awaitable,
    Callable,
    Coroutine,
    Generator,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Protocol

import structlog

from scavengarr.domain.entities.scoring import PluginScoreSnapshot
from scavengarr.domain.entities.stremio import EpisodeRef, ExternalIds
from scavengarr.domain.plugins.base import (
    PluginProtocol,
    PluginUnreachableError,
    ResultKey,
    SearchResult,
    locates_episodes,
    result_key,
)
from scavengarr.domain.ports.browser_fetcher import PageClaim, page_claim
from scavengarr.domain.ports.concurrency import ConcurrencyBudgetPort
from scavengarr.domain.ports.plugin_history import (
    NO_PLUGIN_HISTORY,
    ChallengeFlag,
    PluginHistoryPort,
    challenge_flag,
)
from scavengarr.domain.ports.plugin_registry import PluginRegistryPort
from scavengarr.domain.ports.plugin_score_store import PluginScoreStorePort
from scavengarr.domain.ports.search_engine import SearchEnginePort
from scavengarr.domain.ports.telemetry import NO_TELEMETRY, TelemetryPort

log = structlog.get_logger(__name__)

# A mirror member's plugin score counts from this confidence on, as for the
# scored plugin selection; a member without one ranks like a new snapshot
_MIN_CONFIDENCE = 0.1
_NEUTRAL_SCORE = 0.5
# A mirror member with a standby gets this much of the plugin timeout before
# the standby takes over: hdfilme's generic-title searches can spend the whole
# timeout scraping, and the standby must still answer within the request.
_MIRROR_STANDBY_TIMEOUT_S = 12.0


class CircuitBreaker(Protocol):
    """Circuit breaker per key (skip after N consecutive failures)."""

    def allow(self, name: str) -> bool: ...
    def is_closed(self, name: str) -> bool: ...
    def record_success(self, name: str) -> None: ...
    def record_failure(self, name: str) -> None: ...


class PluginHealth(Protocol):
    """Whether a plugin's site answered its last periodic check, and the
    plugins a search found without a reachable domain."""

    def is_reachable(self, name: str) -> bool: ...
    def mark_unreachable(self, name: str) -> None: ...


async def current_snapshots(
    store: PluginScoreStorePort, names: Sequence[str], category: int
) -> dict[str, PluginScoreSnapshot]:
    """The ``current`` score snapshots of the plugins that have one.

    A snapshot the store fails to read counts as none
    (``plugin_scores_unreadable``): scores only rank the plugins, so a
    failing store must not fail the request.
    """
    snapshots = await asyncio.gather(
        *(store.get_snapshot(name, category, "current") for name in names),
        return_exceptions=True,
    )
    found: dict[str, PluginScoreSnapshot] = {}
    failed: list[str] = []
    errors: set[str] = set()
    for name, snapshot in zip(names, snapshots, strict=True):
        if isinstance(snapshot, BaseException):
            failed.append(name)
            errors.add(repr(snapshot))
        elif snapshot is not None:
            found[name] = snapshot
    if failed:
        log.warning("plugin_scores_unreadable", plugins=failed, errors=sorted(errors))
    return found


def _stood_in(results: list[SearchResult], member: str) -> None:
    """Mark a standby's *results* as the answer to *member*'s search
    (``standby_for``): the run ends under the member's name, so the search's
    progress holds and drops their partial matches with the member's (code
    review 2026-10-12, finding 4)."""
    for result in results:
        result.metadata["standby_for"] = member


def _budget_timeout(
    deadline: float | None, timeout: float | None
) -> tuple[float | None, bool]:
    """*deadline*'s time left as a timeout, and whether it has passed.

    Without a *deadline* the caller's *timeout* stays. With one, the time
    left replaces it — computed after the slot is acquired, since the wait
    for the slot consumes the answer budget too. The passed flag tells the
    caller to skip the run.
    """
    if deadline is None:
        return timeout, False
    remaining = deadline - time.monotonic()
    if remaining > 0:
        return remaining, False
    return timeout, True


def _breaker_key(name: str, category: int | None) -> str:
    """Circuit breaker entry of a plugin: one per requested category.

    A site can be too slow for one content type only (kinoking's movie
    pages take 12-17 s, its series pages 1 s): its movies must not cost
    every movie request the search budget while its series keep coming.
    """
    return name if category is None else f"{name}:{category}"


EpisodeFilterFn = Callable[
    [list[SearchResult], int | None, int | None], list[SearchResult]
]

# Callback type for warming up a shared Playwright browser.
# Returns (browser, playwright) tuple — opaque at this layer.
BrowserWarmupFn = Callable[[], Coroutine[Any, Any, tuple[Any, Any]]]

# Receives one plugin's results (of one query) as soon as they are there
OnResultsFn = Callable[[list[SearchResult]], Awaitable[None]]

# Hears that a plugin's search for its last query ended, whether it finished
# (its results are whole: not cut by a timeout, an error or a cancellation;
# a plugin skipped on purpose (breaker, health check, mirror group) counts
# as finished) and how many results the episode filter dropped in its runs
PluginDoneFn = Callable[[str, bool, int], Awaitable[None]]

# One plugin's run for one query: its results, whether it finished and the
# results the episode filter dropped
_PluginRun = tuple[list[SearchResult], bool, int]

# Hears each run of a plugin's end, its standby's results included
_RunDoneFn = Callable[[str, _PluginRun], Awaitable[None]]


@dataclass
class _PluginState:
    """What a plugin's runs gave so far."""

    pending: int
    fallback_left: bool
    finished: bool = True
    found: bool = False
    dropped: int = 0


class _PluginEnds:
    """Reports each plugin's end once, after its last run.

    A plugin whose runs for the usual queries all finished without a result
    (none the episode filter dropped either) searches the fallback queries
    first (*search_fallback*, whose *fallback_runs* runs report here too).

    A plugin skipped on purpose (health check, breaker, mirror group) is
    reported finished before the search: nothing of its is missing.
    """

    def __init__(
        self,
        names: Iterable[str],
        runs: int,
        report: PluginDoneFn | None,
        *,
        fallback_runs: int,
        search_fallback: Callable[[str], Awaitable[None]],
    ) -> None:
        self._states = {name: _PluginState(runs, fallback_runs > 0) for name in names}
        self._report = report
        self._fallback_runs = fallback_runs
        self._search_fallback = search_fallback

    async def skipped(self, names: Iterable[str]) -> None:
        if self._report is None:
            return
        for name in names:
            await self._report(name, True, 0)

    async def __call__(self, name: str, run: _PluginRun) -> None:
        """One query's run of *name* ended; the last one reports the plugin."""
        results, finished, dropped = run
        state = self._states[name]
        state.pending -= 1
        state.finished = state.finished and finished
        state.found = state.found or bool(results)
        state.dropped += dropped
        if state.pending != 0:
            return
        nothing = state.finished and not state.found and not state.dropped
        if state.fallback_left and nothing:
            state.fallback_left = False
            state.pending = self._fallback_runs
            await self._search_fallback(name)
        elif self._report is not None:
            await self._report(name, state.finished, state.dropped)


class PluginSearchRunner:
    """Search plugins in parallel and collect validated results."""

    def __init__(
        self,
        *,
        plugins: PluginRegistryPort,
        search_engine: SearchEnginePort,
        episode_filter_fn: EpisodeFilterFn,
        max_results_var: ContextVar[int | None],
        plugin_timeout: float,
        max_results_per_plugin: int,
        external_ids_var: ContextVar[ExternalIds | None] | None = None,
        mirror_standby_timeout: float = _MIRROR_STANDBY_TIMEOUT_S,
        telemetry: TelemetryPort = NO_TELEMETRY,
        circuit_breaker: CircuitBreaker | None = None,
        browser_warmup_fn: BrowserWarmupFn | None = None,
        mirror_groups: Mapping[str, str] | None = None,
        plugin_health: PluginHealth | None = None,
        score_store: PluginScoreStorePort | None = None,
        history: PluginHistoryPort = NO_PLUGIN_HISTORY,
    ) -> None:
        self._plugins = plugins
        self._search_engine = search_engine
        self._episode_filter_fn = episode_filter_fn
        self._max_results_var = max_results_var
        self._plugin_timeout = plugin_timeout
        self._mirror_standby_timeout = mirror_standby_timeout
        self._max_results_per_plugin = max_results_per_plugin
        self._external_ids_var = external_ids_var
        self._telemetry = telemetry
        self._circuit_breaker = circuit_breaker
        self._browser_warmup_fn = browser_warmup_fn
        # Plugin name -> mirror group: sites serving one database
        self._mirror_groups = mirror_groups or {}
        self._plugin_health = plugin_health
        # Plugin scores pick a mirror group's member
        self._score_store = score_store
        # The plugins' long-term record: searches, results and timeouts per day
        self._history = history
        # Breaker keys of mirror members that gave nothing while their
        # standby delivered: they rank behind the other members until they
        # deliver again
        self._mirror_misses: set[str] = set()

    async def search_with_fallback(
        self,
        plugin_names: list[str],
        queries: list[str],
        category: int | None = None,
        *,
        fallback_queries: Sequence[str] = (),
        season: int | None = None,
        episode: int | None = None,
        episode_ref: EpisodeRef | None = None,
        external_ids: ExternalIds | None = None,
        budget: ConcurrencyBudgetPort,
        budget_ends: float | None = None,
        on_results: OnResultsFn | None = None,
        on_plugin_done: PluginDoneFn | None = None,
    ) -> list[SearchResult]:
        """Search plugins with all query variants, deduplicate results.

        Concurrency is managed by the global *budget* (from
        ConcurrencyPool) which provides fair-share httpx + PW slots.

        When a browser warmup function is configured, a fire-and-forget
        warmup task starts the shared Chromium process in the background
        while httpx plugins search.  Playwright plugins obtain the
        shared browser from their injected pool reference (set at
        composition time).

        Each result goes to *on_results* and into the returned list once
        (``result_key``): the full and the base title find many results
        of a plugin twice, and the title filter scored them twice (code
        review, 2026-10-06).

        No plugin is cut for the request's answer: each gets its full
        timeout from the moment it holds a slot, one waiting for a slot when
        the answer budget passes runs when it gets one, and its results
        reach *on_results* like any other's. The standby of a mirror group is
        the exception: it is the extra run for this answer, so it gets the
        time left of the answer budget and is skipped once that has passed.
        *budget_ends*
        (``time.monotonic()`` value) only labels the plugins that return
        after it (telemetry outcome ``late``). *on_results* gets each
        plugin's new results of each query as soon as they are there;
        *on_plugin_done* hears of each plugin once its last run ended (of a
        skipped one at once).

        *fallback_queries* are a second step per plugin: one whose runs for
        *queries* all finished without a result (its standby's count as its
        own, and so do those the episode filter dropped) searches them right
        then, whatever the other plugins do.

        Plugins whose site failed the periodic health check are skipped
        (before a mirror group picks its member). *episode_ref* (the
        episode's placement) reaches the plugins that locate episodes.
        """
        asked = list(plugin_names)
        plugin_names = self._reachable(plugin_names)
        scores = await self._mirror_scores(plugin_names, category)
        plugin_names, standbys = self._one_per_mirror_group(
            plugin_names, category, scores
        )

        async def _search_fallback(name: str) -> None:
            await _search([name], fallback_queries)

        ends = _PluginEnds(
            plugin_names,
            len(queries),
            on_plugin_done,
            fallback_runs=len(fallback_queries),
            search_fallback=_search_fallback,
        )
        await ends.skipped(name for name in asked if name not in plugin_names)

        # --- Fire-and-forget pre-warm for shared Playwright browser ---
        if self._browser_warmup_fn is not None:
            task = asyncio.create_task(
                self._browser_warmup_fn(),
                name="browser-warmup",
            )
            task.add_done_callback(
                lambda t: t.exception() if not t.cancelled() else None
            )

        found: list[SearchResult] = []
        seen: set[ResultKey] = set()

        async def _hand_on(results: list[SearchResult]) -> None:
            new: list[SearchResult] = []
            for result in results:
                key = result_key(result)
                if key not in seen:
                    seen.add(key)
                    new.append(result)
            found.extend(new)
            if new and on_results is not None:
                await on_results(new)

        async def _search(names: list[str], group: Sequence[str]) -> None:
            await asyncio.gather(
                *(
                    self.search_plugins(
                        names,
                        q,
                        category,
                        season=season,
                        episode=episode,
                        episode_ref=episode_ref,
                        external_ids=external_ids,
                        budget=budget,
                        budget_ends=budget_ends,
                        on_results=_hand_on,
                        standbys=standbys,
                        on_run_done=ends,
                    )
                    for q in group
                )
            )

        await _search(plugin_names, queries)
        return found

    def _reachable(self, plugin_names: list[str]) -> list[str]:
        """The plugins whose site answered its last health check."""
        health = self._plugin_health
        if health is None:
            return plugin_names
        unreachable = [n for n in plugin_names if not health.is_reachable(n)]
        if unreachable:
            log.info("stremio_plugins_unreachable", plugins=unreachable)
        for name in unreachable:
            self._telemetry.count("plugin_search", "unreachable", plugin=name)
        return [n for n in plugin_names if n not in unreachable]

    async def _mirror_scores(
        self, plugin_names: list[str], category: int | None
    ) -> dict[str, float]:
        """The plugin scores of the mirror-group members, where confident.

        A failing score store leaves the members in their given order.
        """
        members = [name for name in plugin_names if name in self._mirror_groups]
        store = self._score_store
        if store is None or category is None or not members:
            return {}
        snapshots = await current_snapshots(store, members, category)
        return {
            name: snapshot.final_score
            for name, snapshot in snapshots.items()
            if snapshot.confidence > _MIN_CONFIDENCE
        }

    def _one_per_mirror_group(
        self,
        plugin_names: list[str],
        category: int | None,
        scores: Mapping[str, float],
    ) -> tuple[list[str], dict[str, str]]:
        """Keep one plugin per mirror group: the best-ranked member with a
        closed breaker; the next one is its standby (member -> standby).

        Mirrors front one database (hdfilme, streamcloud, streamkiste):
        asking all of them triples the work for the same streams. The member
        with the best plugin score (the scoring subsystem's health and search
        probes) is asked, without scores the first one; a member that gave
        nothing while its standby delivered ranks behind the others. When no
        member's breaker is closed, all stay in and their breakers decide,
        so a half-open probe can bring one back.
        """
        if not self._mirror_groups:
            return plugin_names, {}

        def rank(name: str) -> tuple[bool, float]:
            missed = _breaker_key(name, category) in self._mirror_misses
            return missed, -scores.get(name, _NEUTRAL_SCORE)

        chosen: dict[str, str] = {}
        standbys: dict[str, str] = {}
        breaker = self._circuit_breaker
        for name in sorted(plugin_names, key=rank):
            group = self._mirror_groups.get(name)
            if group is None:
                continue
            if breaker is not None and not breaker.is_closed(
                _breaker_key(name, category)
            ):
                continue
            if group not in chosen:
                chosen[group] = name
            elif chosen[group] not in standbys:
                standbys[chosen[group]] = name

        def keep(name: str) -> bool:
            group = self._mirror_groups.get(name)
            return group not in chosen or chosen[group] == name

        skipped = [name for name in plugin_names if not keep(name)]
        if skipped:
            log.info("stremio_mirrors_skipped", chosen=chosen, skipped=skipped)
        return [name for name in plugin_names if keep(name)], standbys

    @contextmanager
    def _external_ids(self, external_ids: ExternalIds | None) -> Iterator[None]:
        """Expose *external_ids* to the plugin called inside the block."""
        var = self._external_ids_var
        token = var.set(external_ids) if var is not None else None
        try:
            yield
        finally:
            if var is not None and token is not None:
                var.reset(token)

    async def search_plugins(
        self,
        plugin_names: list[str],
        query: str,
        category: int | None = None,
        *,
        season: int | None = None,
        episode: int | None = None,
        episode_ref: EpisodeRef | None = None,
        external_ids: ExternalIds | None = None,
        budget: ConcurrencyBudgetPort,
        budget_ends: float | None = None,
        on_results: OnResultsFn | None = None,
        standbys: Mapping[str, str] | None = None,
        on_run_done: _RunDoneFn | None = None,
    ) -> list[SearchResult]:
        """Search all plugins in parallel with bounded concurrency.

        Uses the global concurrency pool's fair-share budget to manage
        httpx and Playwright slot allocation across requests. Each
        plugin's results go to *on_results* once it has given its slot back,
        then *on_run_done* hears its results, whether it finished (a
        standby's own outcome does not count) and how many results the
        episode filter dropped (the standby's included). A plugin that gives
        nothing (no hits, error, timeout) hands the query to its standby in
        *standbys* (a mirror of its database). The standby is the extra run
        for this answer: it gets the time left of *budget_ends* (skipped once
        that has passed) and is not cut for the request's answer otherwise.
        """

        async def _run(
            name: str,
            *,
            timeout: float | None = None,
            count_timeout: bool = True,
            deadline: float | None = None,
        ) -> _PluginRun:
            with self._external_ids(external_ids):
                if self._plugins.get_mode(name) == "playwright":
                    slot = budget.acquire_pw()
                else:
                    slot = budget.acquire_httpx()
                async with slot:
                    timeout, budget_spent = _budget_timeout(deadline, timeout)
                    if budget_spent:
                        log.info(
                            "stremio_mirror_standby_budget_spent",
                            plugin=name,
                        )
                        return [], True, 0
                    return await self._run_plugin_with_timeout(
                        name,
                        query,
                        category,
                        season=season,
                        episode=episode,
                        episode_ref=episode_ref,
                        budget_ends=budget_ends,
                        timeout=timeout,
                        count_timeout=count_timeout,
                    )

        async def _search_one(name: str) -> list[SearchResult]:
            standby = (standbys or {}).get(name)
            results, finished, dropped = await _run(
                name,
                timeout=self._mirror_standby_timeout if standby is not None else None,
            )
            if standby is not None and not results:
                results, standby_dropped = await self._run_standby(
                    name,
                    standby,
                    category=category,
                    budget_ends=budget_ends,
                    run=_run,
                )
                dropped += standby_dropped
            elif results:
                # Delivering, with or without a standby behind it
                self._mirror_misses.discard(_breaker_key(name, category))
            if results and on_results is not None:
                await on_results(results)
            if on_run_done is not None:
                await on_run_done(name, (results, finished, dropped))
            return results

        tasks = [_search_one(name) for name in plugin_names]
        results_per_plugin = await asyncio.gather(*tasks)

        all_results: list[SearchResult] = []
        for results in results_per_plugin:
            all_results.extend(results)
        return all_results

    async def _run_standby(
        self,
        member: str,
        standby: str,
        *,
        category: int | None,
        budget_ends: float | None,
        run: Callable[..., Awaitable[_PluginRun]],
    ) -> tuple[list[SearchResult], int]:
        """Run *standby* for *member* within the request's answer budget.

        The standby is the extra run for this answer: it gets the time left
        of *budget_ends* once its slot is acquired, and is skipped when the
        budget has passed before or during the wait for that slot; its slot
        then belongs to the next request. *run* is the fan-out's own runner,
        so the standby keeps its slot kind, season, episode and external ids.
        A cut standby did not have its whole timeout, so it counts no circuit
        breaker failure. Returns its results and the episode filter's drops.
        """
        remaining = None if budget_ends is None else budget_ends - time.monotonic()
        if remaining is not None and remaining <= 0:
            log.info("stremio_mirror_standby_budget_spent", plugin=standby)
            return [], 0
        deadline = (
            budget_ends if remaining is not None and math.isfinite(remaining) else None
        )
        results, _, dropped = await run(standby, deadline=deadline, count_timeout=False)
        _stood_in(results, member)
        log.info(
            "stremio_mirror_standby",
            plugin=member,
            standby=standby,
            result_count=len(results),
        )
        # Two empty answers agree (the title is not there); a delivering
        # standby outranks the member from now on
        if results:
            self._mirror_misses.add(_breaker_key(member, category))
            self._mirror_misses.discard(_breaker_key(standby, category))
        return results, dropped

    async def _run_plugin_with_timeout(
        self,
        name: str,
        query: str,
        category: int | None,
        *,
        season: int | None = None,
        episode: int | None = None,
        episode_ref: EpisodeRef | None = None,
        budget_ends: float | None = None,
        timeout: float | None = None,
        count_timeout: bool = True,
    ) -> _PluginRun:
        """Run a single plugin search with its timeout, catching errors.

        *timeout* is the mirror member's shorter standby budget; ``None``
        keeps the plugin's normal timeout. *count_timeout* is off for a
        standby cut by the answer budget: it did not have its whole timeout,
        so a timeout is no failure of its site. Returns the results, whether
        the search finished (a timeout or an error leaves the plugin's results
        missing) and the results the episode filter dropped.
        """
        effective_timeout = timeout if timeout is not None else self._plugin_timeout

        # Circuit breaker: skip plugins that have been failing consistently
        breaker_key = _breaker_key(name, category)
        if self._circuit_breaker is not None and not self._circuit_breaker.allow(
            breaker_key
        ):
            log.info("stremio_plugin_circuit_open", plugin=name, category=category)
            self._telemetry.count("plugin_search", "breaker_open", plugin=name)
            return [], True, 0

        # The stealth browser serves the plugin's pages by its end
        claim = page_claim.set(
            PageClaim("plugin", time.monotonic() + effective_timeout)
        )
        try:
            return await asyncio.wait_for(
                self._search_single_plugin(
                    name,
                    query,
                    category,
                    season=season,
                    episode=episode,
                    episode_ref=episode_ref,
                    budget_ends=budget_ends,
                ),
                timeout=effective_timeout,
            )
        except TimeoutError:
            log.warning(
                "stremio_plugin_timeout",
                plugin=name,
                timeout=round(effective_timeout, 2),
            )
            self._history.count(name, "timeouts")
            # The plugin had its whole timeout: a dead host must trip the
            # breaker. A standby cut by the answer budget did not.
            if count_timeout and self._circuit_breaker is not None:
                self._circuit_breaker.record_failure(breaker_key)
            return [], False, 0
        finally:
            page_claim.reset(claim)

    @staticmethod
    async def _dispatch_search(
        plugin: PluginProtocol,
        query: str,
        category: int | None = None,
        *,
        season: int | None = None,
        episode: int | None = None,
        episode_ref: EpisodeRef | None = None,
    ) -> list[SearchResult]:
        """Dispatch to isolated_search() when available, else search().

        *episode_ref* goes to a plugin that locates episodes
        (``locates_episodes``) and only when there is one; every other
        plugin is called as before the reference existed.
        """
        extra: dict[str, EpisodeRef] = {}
        if episode_ref is not None and locates_episodes(plugin):
            extra["episode_ref"] = episode_ref
        isolated_search: Callable[..., Awaitable[list[SearchResult]]] | None = getattr(
            plugin, "isolated_search", None
        )
        if isolated_search is not None:
            return await isolated_search(
                query, category, season=season, episode=episode, **extra
            )
        search: Callable[..., Awaitable[list[SearchResult]]] = plugin.search
        return await search(
            query, category=category, season=season, episode=episode, **extra
        )

    def _record_outcome(self, key: str, *, success: bool, found: bool) -> None:
        """Report a finished search to the circuit breaker.

        An empty answer proves nothing: kinoking answers a search without
        hits at once but needs 12-17 s per movie page, and its empty answers
        kept resetting the breaker.
        """
        if self._circuit_breaker is None:
            return
        if not success:
            self._circuit_breaker.record_failure(key)
        elif found:
            self._circuit_breaker.record_success(key)

    def _count_site_failure(
        self, name: str, failure: PluginUnreachableError | TimeoutError
    ) -> str:
        """Record a search that *name*'s site failed and return the stage's
        outcome, so that the record does not read it as a search without
        results.

        No domain answered (``PluginUnreachableError``): the plugin is
        skipped until the health recheck finds its site answering. A page of
        the site timed out (``TimeoutError``, which the httpx base raises
        for the search page): counted as the plugin timeout is.
        """
        if isinstance(failure, PluginUnreachableError):
            log.warning("stremio_plugin_unreachable", plugin=name)
            if self._plugin_health is not None:
                self._plugin_health.mark_unreachable(name)
            self._history.count(name, "unreachable_searches")
            return "unreachable"
        log.warning("stremio_plugin_page_timeout", plugin=name)
        self._history.count(name, "timeouts")
        return "timeout"

    async def _search_single_plugin(
        self,
        name: str,
        query: str,
        category: int | None = None,
        *,
        season: int | None = None,
        episode: int | None = None,
        episode_ref: EpisodeRef | None = None,
        budget_ends: float | None = None,
    ) -> _PluginRun:
        """Search a single plugin, catching and logging errors.

        The plugin is called directly (with the max_results context so it
        limits pagination), then its results are episode-filtered and
        validated via the SearchEngine. A plugin that returns after
        *budget_ends* (the request's answer budget) is ``late``: its results
        reach the cache and the next request. Returns the results,
        whether the search finished (an error leaves them missing) and the
        results the episode filter dropped.
        """
        try:
            plugin = self._plugins.get(name)
        except Exception:
            log.warning("stremio_plugin_not_found", plugin=name, exc_info=True)
            return [], True, 0

        success = False
        cancelled = False
        late = False
        dropped = 0
        results: list[SearchResult] = []
        self._history.count(name, "searches")
        with (
            self._counting_challenges(name),
            self._telemetry.stage("plugin_search", plugin=name) as stage,
        ):
            try:
                token = self._max_results_var.set(self._max_results_per_plugin)
                try:
                    raw = await self._dispatch_search(
                        plugin,
                        query,
                        category,
                        season=season,
                        episode=episode,
                        episode_ref=episode_ref,
                    )
                finally:
                    self._max_results_var.reset(token)
                raw, dropped = await self._filter_episodes(name, raw, season, episode)
                results = await self._search_engine.validate_results(raw)
                success = True
                late = budget_ends is not None and time.monotonic() > budget_ends
                stage.outcome = "late" if late else "hits" if results else "empty"
            except (PluginUnreachableError, TimeoutError) as exc:
                stage.outcome = self._count_site_failure(name, exc)
                results = []
            except Exception:
                log.warning("stremio_plugin_search_error", plugin=name, exc_info=True)
                stage.outcome = "error"
                results = []
            except BaseException:
                cancelled = True
                log.warning("stremio_plugin_search_cancelled", plugin=name)
                raise
            finally:
                # Record circuit breaker outcome — but NOT on cancellation
                # (BaseException), since the timeout handler in
                # _run_plugin_with_timeout records that case instead.
                if not cancelled:
                    self._record_outcome(
                        _breaker_key(name, category),
                        success=success,
                        found=bool(results),
                    )
        if results:
            self._telemetry.record("plugin_results", len(results), plugin=name)
            self._history.count(name, "results", len(results))

        # Tag results with source plugin for downstream use
        for r in results:
            if isinstance(r, SearchResult) and not r.metadata.get("source_plugin"):
                r.metadata["source_plugin"] = name

        log.debug(
            "stremio_plugin_search_done",
            plugin=name,
            result_count=len(results),
            dropped=dropped,
            late=late,
        )
        return results, success, dropped

    @contextmanager
    def _counting_challenges(self, name: str) -> Generator[None]:
        """A fresh challenge flag for *name*'s search: the plugin bases mark
        it when a page shows a challenge, and ``challenges`` is counted once
        when the search ends, with a timeout or a cancellation too;
        ``challenges_unsolved`` once when one was not got past."""
        flag = ChallengeFlag()
        token = challenge_flag.set(flag)
        try:
            yield
        finally:
            challenge_flag.reset(token)
            if flag.seen:
                self._history.count(name, "challenges")
            if flag.unsolved_search:
                self._history.count(name, "challenges_unsolved")

    async def _filter_episodes(
        self,
        name: str,
        raw: list[SearchResult],
        season: int | None,
        episode: int | None,
    ) -> tuple[list[SearchResult], int]:
        """The results of a series request that match its episode, and the
        number the filter dropped (counted in the plugin's record)."""
        kept = await asyncio.to_thread(self._episode_filter_fn, raw, season, episode)
        dropped = len(raw) - len(kept)
        if dropped:
            self._history.count(name, "dropped", dropped)
        return kept, dropped
