"""Tests for the plugin search of a Stremio request's title (``TitleSearch``).

The tests drive the whole use case through ``execute()`` (factories in
``stremio_support.py``).
"""

from __future__ import annotations

import asyncio
import time
import unicodedata
from contextvars import ContextVar
from unittest.mock import AsyncMock, MagicMock

import pytest

from scavengarr.application.stremio.search_cache import STALE_SECONDS, CachedSearch
from scavengarr.application.stremio.title_search import answer_budget_s
from scavengarr.application.use_cases.stremio_stream import StremioStreamUseCase
from scavengarr.domain.entities.stremio import ExternalIds, TitleMatchInfo
from scavengarr.domain.plugins.base import SearchResult
from scavengarr.infrastructure.concurrency import ConcurrencyPool
from scavengarr.infrastructure.plugins.constants import (
    DEFAULT_USER_AGENT,
    search_external_ids,
    search_max_results,
)
from scavengarr.infrastructure.stremio.episode_filter import filter_by_episode
from scavengarr.infrastructure.stremio.stream_converter import convert_search_results
from scavengarr.infrastructure.stremio.stream_sorter import StreamSorter
from scavengarr.infrastructure.stremio.title_matcher import filter_by_title_match

from .stremio_support import (
    SEARCH_KEY,
    SEARCH_TTL,
    cached_links,
    cached_use_case,
    eventually,
    fake_site,
    hit,
    make_config,
    make_request,
    make_search_result,
    make_use_case,
    memory_cache,
    running_links,
)


def _of(plugin: str, link: str) -> SearchResult:
    result = hit(link)
    result.metadata["source_plugin"] = plugin
    return result


class TestAnswerBudget:
    """The answer budget is ``stremio.answer_budget_seconds`` when set, the
    plugin timeout otherwise; a budget above the plugin timeout is the
    plugin timeout (no plugin runs longer)."""

    @pytest.mark.parametrize(
        ("setting", "expected"), [(None, 30.0), (10.0, 10.0), (45.0, 30.0)]
    )
    def test_the_budget_from_the_settings(
        self, setting: float | None, expected: float
    ) -> None:
        assert answer_budget_s(30.0, setting) == expected


class TestSearchCache:
    """Stremio search results are cached per title (stale-while-revalidate,
    single-flight); the search runs on into the cache after the answer went
    out, until the plugin timeout."""

    async def test_miss_stores_the_matching_results(self) -> None:
        cache = memory_cache()
        site = fake_site([hit("https://voe.sx/e/1"), hit("https://x.to/2", "Rugrats")])
        uc = cached_use_case({"a": site}, cache)

        streams = await uc.execute(make_request())

        assert [s.url for s in streams] == ["https://voe.sx/e/1"]
        assert cached_links(cache) == ["https://voe.sx/e/1"]
        assert cache.data[SEARCH_KEY].total == 2
        assert cache.set.await_args.kwargs["ttl"] == SEARCH_TTL + STALE_SECONDS

    async def test_fresh_hit_skips_the_search(self) -> None:
        cache = memory_cache()
        site = fake_site([hit("https://voe.sx/e/1")])
        uc = cached_use_case({"a": site}, cache)

        first = await uc.execute(make_request())
        second = await uc.execute(make_request())

        assert [s.url for s in second] == [s.url for s in first]
        assert site.isolated_search.await_count == 1

    async def test_stale_hit_answers_and_refreshes_in_the_background(self) -> None:
        cache = memory_cache()
        cache.data[SEARCH_KEY] = CachedSearch(
            results=[_of("a", "https://voe.sx/e/old")],
            total=1,
            stored_at=time.time() - SEARCH_TTL - 1,
        )
        site = fake_site([hit("https://voe.sx/e/new")])
        uc = cached_use_case({"a": site}, cache)

        streams = await uc.execute(make_request())

        assert [s.url for s in streams] == ["https://voe.sx/e/old"]
        await eventually(lambda: cached_links(cache) == ["https://voe.sx/e/new"])
        assert time.time() - cache.data[SEARCH_KEY].stored_at < SEARCH_TTL
        assert site.isolated_search.await_count == 1

    async def test_stale_hits_refresh_one_title_at_a_time(self) -> None:
        """Every stale title asked for started its refresh at once: the
        searches split the plugin slots (fair share), and a refresh cut
        short replaced its entry with a thinner one (code review,
        2026-10-06). A refresh that waited keeps its whole plugin time."""
        cache = memory_cache()
        keys = [
            f"stremio:search:v3:movie:{imdb_id}:None:None:-"
            for imdb_id in ("tt1234567", "tt7654321")
        ]
        for key in keys:
            cache.data[key] = CachedSearch(
                results=[_of("a", "https://voe.sx/e/old")],
                total=1,
                stored_at=time.time() - SEARCH_TTL - 1,
            )
        running = peak = 0

        async def _search(*_args: object, **_kwargs: object) -> list[SearchResult]:
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            try:
                await asyncio.sleep(0.3)
            finally:
                running -= 1
            return [hit("https://voe.sx/e/new")]

        site = fake_site([])
        site.isolated_search.side_effect = _search
        # The second refresh starts after 0.3 s and ends after 0.6 s
        uc = cached_use_case({"a": site}, cache, hard=0.5)

        await asyncio.gather(
            uc.execute(make_request()),
            uc.execute(make_request(imdb_id="tt7654321")),
        )

        await eventually(
            lambda: all(
                cache.data[key].results[0].download_link == "https://voe.sx/e/new"
                for key in keys
            )
        )
        assert peak == 1

    async def test_concurrent_requests_share_one_search(self) -> None:
        cache = memory_cache()
        site = fake_site([hit("https://voe.sx/e/1")], delay=0.05)
        uc = cached_use_case({"a": site}, cache)

        first, second = await asyncio.gather(
            uc.execute(make_request()), uc.execute(make_request())
        )

        assert [s.url for s in first] == ["https://voe.sx/e/1"]
        assert [s.url for s in second] == ["https://voe.sx/e/1"]
        assert site.isolated_search.await_count == 1

    async def test_without_a_resolver_the_answer_waits_for_the_search(
        self,
    ) -> None:
        cache = memory_cache()
        sites = {
            "fast": fake_site([hit("https://voe.sx/e/fast")]),
            "slow": fake_site([hit("https://dood.to/e/slow")], delay=0.3),
        }
        uc = cached_use_case(sites, cache)

        streams = await uc.execute(make_request())

        assert sorted(s.url for s in streams) == [
            "https://dood.to/e/slow",
            "https://voe.sx/e/fast",
        ]
        assert cached_links(cache) == [
            "https://dood.to/e/slow",
            "https://voe.sx/e/fast",
        ]

    async def test_the_entry_at_the_budget_names_the_plugins_to_come(self) -> None:
        """One slot: the second plugin starts once the first is done and
        runs past the answer budget, within its own timeout (it ends when
        the test lets it). The entry written at the budget names it
        missing; its end rewrites the entry, and the search's end writes
        nothing new."""
        cache = memory_cache()
        second_may_end = asyncio.Event()
        sites = {
            "first": fake_site([hit("https://voe.sx/e/first")], delay=0.2),
            "second": fake_site([hit("https://dood.to/e/second")], gate=second_may_end),
        }
        pool = ConcurrencyPool(httpx_slots=1, pw_slots=1)
        uc = cached_use_case(sites, cache, hard=0.4, pool=pool)

        await uc.execute(make_request())
        await eventually(lambda: len(cache.set.await_args_list) == 1)
        second_may_end.set()

        await eventually(lambda: len(cache.set.await_args_list) == 2)
        entries = [c.args[1] for c in cache.set.await_args_list]
        assert [e.missing for e in entries] == [("second",), ()]
        assert [len(e.results) for e in entries] == [1, 2]
        assert entries[0].stored_at == entries[1].stored_at

    async def test_the_answer_waits_for_the_budget_only(self) -> None:
        """The request answers at the budget with the results so far; the
        plugin still searching (one slot: it started after the first, so
        its own timeout ends after the budget) is not cancelled and its
        results reach the cache (continue-cut-searches)."""
        cache = memory_cache()
        cancelled = asyncio.Event()
        second_may_end = asyncio.Event()
        sites = {
            "first": fake_site([hit("https://voe.sx/e/first")], delay=0.2),
            "second": fake_site(
                [hit("https://dood.to/e/second")],
                cancelled=cancelled,
                gate=second_may_end,
            ),
        }
        pool = ConcurrencyPool(httpx_slots=1, pw_slots=1)
        uc = cached_use_case(sites, cache, hard=0.4, pool=pool)

        started = time.monotonic()
        streams = await uc.execute(make_request())

        assert 0.3 <= time.monotonic() - started < 0.6
        assert [s.url for s in streams] == ["https://voe.sx/e/first"]
        second_may_end.set()
        await eventually(lambda: len(cached_links(cache)) == 2)
        assert not cancelled.is_set()

    async def test_a_retry_past_the_budget_does_not_wait(self) -> None:
        """A request finding the running search past its budget answers at
        once with what it found (source ``cache``)."""
        cache = memory_cache()
        second_may_end = asyncio.Event()
        sites = {
            "first": fake_site([hit("https://voe.sx/e/first")]),
            "second": fake_site([hit("https://dood.to/e/second")], gate=second_may_end),
        }
        uc = cached_use_case(sites, cache, hard=2.0, answer_budget=0.4)
        await uc.execute(make_request())
        await eventually(lambda: running_links(uc) == ["https://voe.sx/e/first"])

        started = time.monotonic()
        streams = await uc.execute(make_request())

        # At once: well within a budget of its own
        assert time.monotonic() - started < 0.2
        assert [s.url for s in streams] == ["https://voe.sx/e/first"]
        second_may_end.set()
        await eventually(lambda: len(cached_links(cache)) == 2)

    async def test_a_budget_below_the_plugin_timeout_answers_at_the_budget(
        self,
    ) -> None:
        """``stremio.answer_budget_seconds`` below the plugin timeout: the
        request answers at the budget with the fast plugin's result while
        the slow one runs on (until the test lets it end); the entry at the
        budget names it missing, the end entry is complete. (Nothing arrived
        by the budget: nothing is stored then, an empty entry equals a
        miss.)"""
        cache = memory_cache()
        second_may_end = asyncio.Event()
        sites = {
            "first": fake_site([hit("https://voe.sx/e/first")]),
            "second": fake_site([hit("https://dood.to/e/second")], gate=second_may_end),
        }
        uc = cached_use_case(sites, cache, hard=2.0, answer_budget=0.3)

        started = time.monotonic()
        streams = await uc.execute(make_request())

        assert 0.3 <= time.monotonic() - started < 0.9
        assert [s.url for s in streams] == ["https://voe.sx/e/first"]
        second_may_end.set()
        await eventually(lambda: len(cache.set.await_args_list) == 2)
        entries = [c.args[1] for c in cache.set.await_args_list]
        assert [(e.missing, len(e.results)) for e in entries] == [
            (("second",), 1),
            ((), 2),
        ]

    async def test_a_plugin_past_the_timeout_is_cancelled(self) -> None:
        cache = memory_cache()
        cancelled = asyncio.Event()
        sites = {
            "fast": fake_site([hit("https://voe.sx/e/fast")]),
            "stuck": fake_site([], delay=30, cancelled=cancelled),
        }
        uc = cached_use_case(sites, cache, hard=0.2)

        await uc.execute(make_request())

        await asyncio.wait_for(cancelled.wait(), 2.0)
        await eventually(lambda: cached_links(cache) == ["https://voe.sx/e/fast"])

    async def test_aclose_cancels_a_running_search(self) -> None:
        """The request waiting on it answers with what the search found."""
        cancelled = asyncio.Event()
        sites = {
            "fast": fake_site([hit("https://voe.sx/e/fast")]),
            "stuck": fake_site([], delay=30, cancelled=cancelled),
        }
        uc = cached_use_case(sites, memory_cache(), hard=10.0)
        request = asyncio.create_task(uc.execute(make_request()))
        await eventually(lambda: running_links(uc) == ["https://voe.sx/e/fast"])

        await uc.aclose()

        assert cancelled.is_set()
        assert [s.url for s in await request] == ["https://voe.sx/e/fast"]

    async def test_cache_off_answers_with_every_plugin(self) -> None:
        cache = memory_cache()
        sites = {
            "fast": fake_site([hit("https://voe.sx/e/fast")]),
            "slow": fake_site([hit("https://dood.to/e/slow")], delay=0.2),
        }
        uc = cached_use_case(sites, cache, ttl=0)

        streams = await uc.execute(make_request())

        assert sorted(s.url for s in streams) == [
            "https://dood.to/e/slow",
            "https://voe.sx/e/fast",
        ]
        cache.get.assert_not_awaited()
        cache.set.assert_not_awaited()


class TestCompletion:
    """An entry whose search ended with plugins missing is completed once:
    a search for those plugins only, merged per plugin, ``missing`` cleared
    at its end whatever each plugin's outcome (continue-cut-searches)."""

    def _partial(self, cache: AsyncMock, missing: tuple[str, ...] = ("b",)) -> None:
        cache.data[SEARCH_KEY] = CachedSearch(
            results=[_of("a", "https://voe.sx/e/old")],
            total=1,
            stored_at=time.time() - 60,
            missing=missing,
        )

    async def test_the_missing_plugins_are_searched_once(self) -> None:
        cache = memory_cache()
        self._partial(cache)
        sites = {
            "a": fake_site([hit("https://voe.sx/e/new")]),
            "b": fake_site([hit("https://dood.to/e/b")], delay=0.1),
        }
        uc = cached_use_case(sites, cache)

        answers = await asyncio.gather(
            uc.execute(make_request()), uc.execute(make_request())
        )

        assert [[s.url for s in streams] for streams in answers] == [
            ["https://voe.sx/e/old"]
        ] * 2
        await eventually(lambda: cache.data[SEARCH_KEY].missing == ())
        assert cached_links(cache) == ["https://dood.to/e/b", "https://voe.sx/e/old"]
        assert sites["a"].isolated_search.await_count == 0
        assert sites["b"].isolated_search.await_count == 1
        assert cache.data[SEARCH_KEY].stored_at < time.time() - 59

    async def test_a_plugin_failing_again_leaves_a_complete_entry(self) -> None:
        cache = memory_cache()
        self._partial(cache)
        b = fake_site([])
        b.isolated_search.side_effect = RuntimeError("boom")
        uc = cached_use_case({"a": fake_site([]), "b": b}, cache)

        await uc.execute(make_request())
        await eventually(lambda: cache.data[SEARCH_KEY].missing == ())
        await uc.execute(make_request())

        # A second completion would still run, or would have asked b again
        assert not uc._title_search.running(SEARCH_KEY)
        assert cached_links(cache) == ["https://voe.sx/e/old"]
        assert b.isolated_search.await_count == 1

    async def test_a_completion_waits_for_the_background_slot(self) -> None:
        """A stale refresh for another title holds the one background slot."""
        cache = memory_cache()
        self._partial(cache)
        other = "stremio:search:v3:movie:tt7654321:None:None:-"
        cache.data[other] = CachedSearch(
            results=[hit("https://voe.sx/e/other")],
            total=1,
            stored_at=time.time() - SEARCH_TTL - 1,
        )
        running = peak = 0

        async def _search(*_args: object, **_kwargs: object) -> list[SearchResult]:
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            try:
                await asyncio.sleep(0.2)
            finally:
                running -= 1
            return [hit("https://voe.sx/e/new")]

        b = fake_site([])
        b.isolated_search.side_effect = _search
        sites = {"a": fake_site([]), "b": b}
        uc = cached_use_case(sites, cache, hard=0.5)

        await uc.execute(make_request(imdb_id="tt7654321"))
        await uc.execute(make_request())

        await eventually(lambda: cache.data[SEARCH_KEY].missing == ())
        assert peak == 1


class TestRefreshMerges:
    async def test_a_cut_plugin_keeps_its_earlier_results(self) -> None:
        """The refresh ends with a finished with 1 new result and b timed
        out: the entry holds a's new result and b's earlier ones, b missing."""
        cache = memory_cache()
        cache.data[SEARCH_KEY] = CachedSearch(
            results=[
                _of("a", "https://voe.sx/e/a-old"),
                _of("b", "https://dood.to/e/b1"),
                _of("b", "https://dood.to/e/b2"),
            ],
            total=3,
            stored_at=time.time() - SEARCH_TTL - 1,
        )
        sites = {
            "a": fake_site([hit("https://voe.sx/e/a-new")]),
            "b": fake_site([hit("https://dood.to/e/b3")], delay=30),
        }
        uc = cached_use_case(sites, cache, hard=0.2)

        await uc.execute(make_request())

        await eventually(lambda: cache.data[SEARCH_KEY].missing == ("b",))
        assert cached_links(cache) == [
            "https://dood.to/e/b1",
            "https://dood.to/e/b2",
            "https://voe.sx/e/a-new",
        ]
        assert time.time() - cache.data[SEARCH_KEY].stored_at < SEARCH_TTL
        await uc.aclose()


class TestBrowserWarmup:
    """Tests for the fire-and-forget browser pre-warm in PluginSearchRunner."""

    @pytest.mark.asyncio
    async def test_warmup_fn_called_when_configured(self) -> None:
        """Browser warmup fn fires when configured, regardless of plugin mode."""
        tmdb = AsyncMock()
        tmdb.get_title_and_year = AsyncMock(
            return_value=TitleMatchInfo(title="Test", year=2024)
        )

        sr = make_search_result()
        mock_plugin = AsyncMock()
        mock_plugin.search = AsyncMock(return_value=[sr])
        mock_plugin.isolated_search = mock_plugin.search

        engine = AsyncMock()
        engine.validate_results = AsyncMock(side_effect=lambda r: r)

        plugins = MagicMock()
        plugins.get_by_provides.side_effect = lambda p: (
            ["test"] if p == "stream" else []
        )
        plugins.get.return_value = mock_plugin
        plugins.get_languages.return_value = ["de"]
        plugins.get_mode.return_value = "httpx"

        warmup_fn = AsyncMock(return_value=(MagicMock(), MagicMock()))
        uc = StremioStreamUseCase(
            tmdb=tmdb,
            plugins=plugins,
            search_engine=engine,
            config=make_config(),
            sorter=StreamSorter(make_config()),
            convert_fn=convert_search_results,
            filter_fn=filter_by_title_match,
            episode_filter_fn=filter_by_episode,
            user_agent=DEFAULT_USER_AGENT,
            max_results_var=search_max_results,
            browser_warmup_fn=warmup_fn,
            pool=ConcurrencyPool(httpx_slots=100, pw_slots=100),
        )

        await uc.execute(make_request())

        warmup_fn.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_warmup_fn_not_called_when_not_configured(self) -> None:
        """When no warmup fn is provided, no crash occurs."""
        tmdb = AsyncMock()
        tmdb.get_title_and_year = AsyncMock(
            return_value=TitleMatchInfo(title="Test", year=2024)
        )

        sr = make_search_result()
        mock_plugin = AsyncMock()
        mock_plugin.search = AsyncMock(return_value=[sr])
        mock_plugin.isolated_search = mock_plugin.search

        engine = AsyncMock()
        engine.validate_results = AsyncMock(side_effect=lambda r: r)

        plugins = MagicMock()
        plugins.get_by_provides.side_effect = lambda p: (
            ["test"] if p == "stream" else []
        )
        plugins.get.return_value = mock_plugin
        plugins.get_languages.return_value = ["de"]

        uc = make_use_case(tmdb=tmdb, plugins=plugins, search_engine=engine)

        # Should not crash when browser_warmup_fn is None
        result = await uc.execute(make_request())
        assert isinstance(result, list)

    @pytest.mark.asyncio
    async def test_pw_semaphore_dynamic_sizing(self) -> None:
        """PW semaphore is capped at the actual PW plugin count."""
        tmdb = AsyncMock()
        tmdb.get_title_and_year = AsyncMock(
            return_value=TitleMatchInfo(title="Test", year=2024)
        )

        sr = make_search_result()
        mock_plugin = AsyncMock()
        mock_plugin.search = AsyncMock(return_value=[sr])
        mock_plugin.isolated_search = mock_plugin.search

        engine = AsyncMock()
        engine.validate_results = AsyncMock(side_effect=lambda r: r)

        # 2 PW + 1 httpx plugins
        plugins = MagicMock()
        plugins.get_by_provides.side_effect = lambda p: (
            ["pw1", "pw2", "httpx1"] if p == "stream" else []
        )
        plugins.get.return_value = mock_plugin
        plugins.get_languages.return_value = ["de"]
        plugins.get_mode.side_effect = lambda n: (
            "playwright" if n.startswith("pw") else "httpx"
        )

        config = make_config(max_concurrent_playwright=10)
        uc = StremioStreamUseCase(
            tmdb=tmdb,
            plugins=plugins,
            search_engine=engine,
            config=config,
            sorter=StreamSorter(config),
            convert_fn=convert_search_results,
            filter_fn=filter_by_title_match,
            episode_filter_fn=filter_by_episode,
            user_agent=DEFAULT_USER_AGENT,
            max_results_var=search_max_results,
            pool=ConcurrencyPool(httpx_slots=100, pw_slots=100),
        )

        result = await uc.execute(make_request())
        # All 3 plugins searched — dynamic semaphore doesn't block
        assert plugins.get.call_count >= 3
        assert isinstance(result, list)


def _episode(link: str, title: str) -> SearchResult:
    """An episode result as aniworld and sto give it: the site's series
    title, the request's numbers."""
    result = hit(link, title)
    result.metadata.update({"season": 1, "episode": 6})
    return result


def _site_by_query(answers: dict[str, list[SearchResult]]) -> AsyncMock:
    """A plugin answering each query with its own results."""

    async def _search(query: str, *_args: object, **_kwargs: object):
        return answers.get(query, [])

    plugin = AsyncMock()
    plugin.isolated_search = AsyncMock(side_effect=_search)
    return plugin


def _series_use_case(
    sites: dict[str, AsyncMock],
    info: TitleMatchInfo,
    *,
    external_ids_var: ContextVar[ExternalIds | None] | None = None,
) -> StremioStreamUseCase:
    tmdb = AsyncMock()
    tmdb.get_title_and_year = AsyncMock(return_value=info)
    plugins = MagicMock()
    plugins.get_languages.return_value = ["de"]
    plugins.get_by_provides.side_effect = lambda p: (
        sorted(sites) if p == "stream" else []
    )
    plugins.get.side_effect = sites.__getitem__
    config = make_config(plugin_timeout_seconds=1.0, stream_deadline_seconds=2.0)
    return make_use_case(
        tmdb=tmdb,
        plugins=plugins,
        config=config,
        external_ids_var=external_ids_var,
    )


_SHIPPUDEN = TitleMatchInfo(
    title="Naruto: Shippūden", year=2007, alt_titles=["Naruto: Shippuden"]
)
_TYBW = TitleMatchInfo(
    title="Bleach: Thousand Year Blood War",
    year=2022,
    alt_titles=["Bleach: Thousand-Year Blood War"],
)
_EPISODE = make_request(imdb_id="tt0988824", content_type="series", season=1, episode=6)


class TestGermanSpellings:
    """A German title's other spelling (``ae`` for ``ä``, ``und`` for ``&``)
    is a second step: only a site that found nothing is asked for it."""

    @staticmethod
    async def _queries(site: AsyncMock, title: str) -> list[str]:
        uc = _series_use_case({"sto": site}, TitleMatchInfo(title=title, year=2008))
        await uc.execute(make_request())
        return [call.args[0] for call in site.isolated_search.await_args_list]

    async def test_a_site_with_results_gets_the_usual_queries_only(self) -> None:
        site = fake_site([hit("https://voe.sx/e/1", "Käse & Öl: Der Film")])

        queries = await self._queries(site, "Käse & Öl: Der Film")

        assert queries == ["Kase Ol Der Film", "Kase Ol"]

    async def test_umlauts_and_ampersand_make_one_spelling(self) -> None:
        queries = await self._queries(fake_site([]), "Käse & Öl")

        assert queries == ["Kase Ol", "Kaese und Oel"]

    async def test_a_decomposed_umlaut_counts(self) -> None:
        title = unicodedata.normalize("NFD", "Mädchen")
        assert title != "Mädchen"

        assert await self._queries(fake_site([]), title) == ["Madchen", "Maedchen"]


class TestShorterTitles:
    """The base title ("Naruto" of "Naruto: Shippūden") finds the parent
    series on a site that lists both: a plugin's partial match yields to
    its other match, and counts where the site lists only the shorter name
    (row 92)."""

    async def test_naruto_beside_naruto_shippuden_is_dropped(self) -> None:
        site = _site_by_query(
            {
                "Naruto Shippuden": [
                    _episode("https://voe.sx/e/shippuden", "Naruto Shippuden")
                ],
                "Naruto": [_episode("https://dood.to/e/naruto", "Naruto")],
            }
        )
        uc = _series_use_case({"sto": site}, _SHIPPUDEN)

        streams = await uc.execute(_EPISODE)

        assert [s.url for s in streams] == ["https://voe.sx/e/shippuden"]

    async def test_bleach_beside_the_thousand_year_blood_war_is_dropped(
        self,
    ) -> None:
        site = _site_by_query(
            {
                "Bleach Thousand Year Blood War": [
                    _episode(
                        "https://voe.sx/e/tybw",
                        "Bleach: Thousand-Year Blood War - S01E06",
                    )
                ],
                "Bleach": [_episode("https://dood.to/e/bleach", "Bleach - S01E06")],
            }
        )
        uc = _series_use_case({"sto": site}, _TYBW)

        streams = await uc.execute(_EPISODE)

        assert [s.url for s in streams] == ["https://voe.sx/e/tybw"]

    async def test_a_name_another_language_holds_whole_is_no_partial(self) -> None:
        """The review's case (code review 2026-10-12, finding 11): TMDB's
        German title is "Yu-Gi-Oh! Duel Monsters", its English one
        "Yu-Gi-Oh!", and the German aniworld names the series "Yu-Gi-Oh!".
        The request's series titles hold that name whole, so aniworld's
        other match does not drop it."""
        aniworld = AsyncMock()
        aniworld.isolated_search = AsyncMock(
            side_effect=lambda *_args, **_kwargs: [
                _episode("https://voe.sx/e/yugioh", "Yu-Gi-Oh!"),
                _episode("https://dood.to/e/duel", "Yu-Gi-Oh! Duel Monsters"),
            ]
        )
        sites = {"aniworld": aniworld, "english": _site_by_query({})}
        tmdb = AsyncMock()
        tmdb.get_title_and_year = AsyncMock(
            side_effect=lambda imdb_id, *, language: TitleMatchInfo(
                title="Yu-Gi-Oh!" if language == "en" else "Yu-Gi-Oh! Duel Monsters",
                year=2000,
            )
        )
        plugins = MagicMock()
        plugins.get_languages.side_effect = lambda name: (
            ["en"] if name == "english" else ["de"]
        )
        plugins.get_by_provides.side_effect = lambda p: (
            sorted(sites) if p == "stream" else []
        )
        plugins.get.side_effect = sites.__getitem__
        config = make_config(plugin_timeout_seconds=1.0, stream_deadline_seconds=2.0)
        uc = make_use_case(tmdb=tmdb, plugins=plugins, config=config)

        streams = await uc.execute(_EPISODE)

        assert sorted(s.url for s in streams) == [
            "https://dood.to/e/duel",
            "https://voe.sx/e/yugioh",
        ]

    async def test_a_site_that_lists_only_the_shorter_name_keeps_it(self) -> None:
        """Another plugin's full match does not drop it."""
        bleach = _site_by_query(
            {"Bleach": [_episode("https://dood.to/e/bleach", "Bleach - S01E06")]}
        )
        tybw = _site_by_query(
            {
                "Bleach Thousand Year Blood War": [
                    _episode(
                        "https://voe.sx/e/tybw",
                        "Bleach: Thousand-Year Blood War - S01E06",
                    )
                ]
            }
        )
        uc = _series_use_case({"aniworld": bleach, "sto": tybw}, _TYBW)

        streams = await uc.execute(_EPISODE)

        assert sorted(s.url for s in streams) == [
            "https://dood.to/e/bleach",
            "https://voe.sx/e/tybw",
        ]


class TestExternalIds:
    async def test_imdb_id_reaches_plugins_without_a_tmdb_id(self) -> None:
        """TMDB-less deployments still get the IMDb id for direct lookups."""
        seen: list[ExternalIds | None] = []

        async def _search(*_args: object, **_kwargs: object) -> list[SearchResult]:
            seen.append(search_external_ids.get(None))
            return []

        site = AsyncMock()
        site.isolated_search = AsyncMock(side_effect=_search)
        uc = _series_use_case(
            {"hdfilme": site},
            TitleMatchInfo(title="Es", year=2017),
            external_ids_var=search_external_ids,
        )

        await uc.execute(make_request(imdb_id="tt1396484", content_type="movie"))

        assert seen == [
            ExternalIds(imdb_id="tt1396484", tmdb_id=None, content_type="movie")
        ]
