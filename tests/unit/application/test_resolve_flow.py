"""Tests for when a Stremio request's streams resolve and its answer is due
(``ResolveFlow``).

The tests drive the whole use case through ``execute()`` (factories in
``stremio_support.py``).
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

from scavengarr.application.stremio.search_cache import CachedSearch
from scavengarr.application.use_cases.stremio_stream import StremioStreamUseCase
from scavengarr.domain.entities.stremio import (
    ResolvedStream,
    StreamQuality,
    TitleMatchInfo,
)
from scavengarr.domain.plugins.base import SearchResult
from scavengarr.infrastructure.concurrency import ConcurrencyPool

from .stremio_support import (
    DOOD,
    SEARCH_KEY,
    SEARCH_TTL,
    VOE,
    ClaimSeeing,
    Resolutions,
    answering_use_case,
    cached_links,
    cached_titles,
    eventually,
    fake_site,
    hit,
    hoster_link,
    make_config,
    make_request,
    make_search_result,
    make_use_case,
    memory_cache,
    resolved,
    resolving_use_case,
    video,
)

_BEST = {
    "url": "https://voe.sx/e/best",
    "hoster": "VOE",
    "release": "Iron.Man.2008.German.1080p.BluRay",
}
_SECOND = {
    "url": "https://voe.sx/e/second",
    "hoster": "VOE",
    "release": "Iron.Man.2008.German.720p.WEB",
}
_SLOW = {
    "url": "https://streamtape.com/e/slow",
    "hoster": "Streamtape",
    "release": "Iron.Man.2008.German.1080p.BluRay",
}
_FAST = dict(_SECOND, url="https://voe.sx/e/fast")
_VOE_B = "https://voe.sx/e/other"
_DOOD_B = "https://dood.to/e/other"
_OTHER_TITLE = "tt7654321"

# The one-slot budget scenario (three tests): the first plugin answers well
# before the request's budget, the second starts after it (one slot) and
# ends after the budget but before its own timeout, which starts with its
# slot. 0.3 and 0.2 s delays against a 0.4 s budget left 0.1 s at each
# edge, and a loaded machine (CI running the suite on every core) moved the
# first answer past the budget. These windows leave 0.4 s or more at every
# edge: first done at 0.8 s (0.8 s before the budget), second runs 0.8 to
# 2.0 s (0.4 s after the budget, 0.4 s before its timeout at 2.4 s).
_BUDGET = 1.6
_FIRST_DELAY = 0.8
_SECOND_DELAY = 1.2
# An answer from the cache does not wait for a budget: well below it
_AT_ONCE = _BUDGET / 2
# A deadline the fast plugin's resolved stream meets on a loaded runner too
# (0.3 s did not: the answer went out empty)
_DEADLINE = 1.5


class TestResolverEchoFiltering:
    """Streams whose resolver only validates (echoes the URL) must be skipped."""

    async def test_echo_url_streams_skipped(self) -> None:
        """XFS-style resolver returns same URL → stream excluded from output."""
        tmdb = AsyncMock()
        tmdb.get_title_and_year = AsyncMock(
            return_value=TitleMatchInfo(title="Iron Man", year=2008)
        )

        # One stream with an XFS embed URL (veev)
        sr = make_search_result(
            title="Iron Man",
            download_links=[
                {"url": "https://veev.to/e/abc123456789", "hoster": "VEEV"},
            ],
        )

        mock_plugin = AsyncMock()
        mock_plugin.search = AsyncMock(return_value=[sr])
        mock_plugin.isolated_search = mock_plugin.search

        engine = AsyncMock()
        engine.validate_results = AsyncMock(side_effect=lambda r: r)

        plugins = MagicMock()
        plugins.get_languages.return_value = ["de"]
        plugins.get_by_provides.side_effect = lambda p: (
            ["hdfilme"] if p == "stream" else []
        )
        plugins.get.return_value = mock_plugin

        # Resolver echoes the URL back (XFS behaviour)
        async def _echo_resolve(url: str, hoster: str = "") -> ResolvedStream:
            return ResolvedStream(video_url=url, quality=StreamQuality.UNKNOWN)

        repo = AsyncMock()
        uc = make_use_case(
            tmdb=tmdb,
            plugins=plugins,
            search_engine=engine,
            stream_link_repo=repo,
            resolve_fn=AsyncMock(side_effect=_echo_resolve),
        )

        result = await uc.execute(make_request(), base_url="http://localhost:8080")

        # Stream should be skipped — not included in output
        assert len(result) == 0

    async def test_direct_video_url_streams_kept(self) -> None:
        """Resolver extracting a real video URL → stream included."""
        tmdb = AsyncMock()
        tmdb.get_title_and_year = AsyncMock(
            return_value=TitleMatchInfo(title="Iron Man", year=2008)
        )

        sr = make_search_result(
            title="Iron Man",
            download_links=[
                {"url": "https://voe.sx/e/abc123", "hoster": "VOE"},
            ],
        )

        mock_plugin = AsyncMock()
        mock_plugin.search = AsyncMock(return_value=[sr])
        mock_plugin.isolated_search = mock_plugin.search

        engine = AsyncMock()
        engine.validate_results = AsyncMock(side_effect=lambda r: r)

        plugins = MagicMock()
        plugins.get_languages.return_value = ["de"]
        plugins.get_by_provides.side_effect = lambda p: (
            ["hdfilme"] if p == "stream" else []
        )
        plugins.get.return_value = mock_plugin

        # Resolver extracts a real HLS video URL
        async def _real_resolve(url: str, hoster: str = "") -> ResolvedStream:
            return ResolvedStream(
                video_url="https://cdn.voe.sx/hls/master.m3u8",
                is_hls=True,
                headers={"Referer": "https://voe.sx/"},
            )

        repo = AsyncMock()
        uc = make_use_case(
            tmdb=tmdb,
            plugins=plugins,
            search_engine=engine,
            stream_link_repo=repo,
            resolve_fn=AsyncMock(side_effect=_real_resolve),
        )

        result = await uc.execute(make_request(), base_url="http://localhost:8080")

        assert len(result) >= 1
        assert video(uc, result[0]) == "https://cdn.voe.sx/hls/master.m3u8"

    async def test_mixed_streams_only_playable_kept(self) -> None:
        """Mix of echo and real resolvers → only playable streams in output."""
        tmdb = AsyncMock()
        tmdb.get_title_and_year = AsyncMock(
            return_value=TitleMatchInfo(title="Iron Man", year=2008)
        )

        sr = make_search_result(
            title="Iron Man",
            download_links=[
                {"url": "https://veev.to/e/abc123456789", "hoster": "VEEV"},
                {"url": "https://voe.sx/e/def456", "hoster": "VOE"},
            ],
        )

        mock_plugin = AsyncMock()
        mock_plugin.search = AsyncMock(return_value=[sr])
        mock_plugin.isolated_search = mock_plugin.search

        engine = AsyncMock()
        engine.validate_results = AsyncMock(side_effect=lambda r: r)

        plugins = MagicMock()
        plugins.get_languages.return_value = ["de"]
        plugins.get_by_provides.side_effect = lambda p: (
            ["hdfilme"] if p == "stream" else []
        )
        plugins.get.return_value = mock_plugin

        # VOE extracts real URL, Veev echoes
        async def _mixed_resolve(url: str, hoster: str = "") -> ResolvedStream:
            if "voe.sx" in url:
                return ResolvedStream(
                    video_url="https://cdn.voe.sx/hls/master.m3u8",
                    is_hls=True,
                    headers={"Referer": "https://voe.sx/"},
                )
            return ResolvedStream(video_url=url, quality=StreamQuality.UNKNOWN)

        repo = AsyncMock()
        uc = make_use_case(
            tmdb=tmdb,
            plugins=plugins,
            search_engine=engine,
            stream_link_repo=repo,
            resolve_fn=AsyncMock(side_effect=_mixed_resolve),
        )

        result = await uc.execute(make_request(), base_url="http://localhost:8080")

        # Only the VOE stream should remain
        assert len(result) == 1
        assert video(uc, result[0]).endswith("master.m3u8")

    async def test_unresolved_streams_dropped_when_resolver_configured(self) -> None:
        """Streams that fail resolution (None) are dropped to avoid 502 proxy."""
        tmdb = AsyncMock()
        tmdb.get_title_and_year = AsyncMock(
            return_value=TitleMatchInfo(title="Iron Man", year=2008)
        )

        sr = make_search_result(
            title="Iron Man",
            download_links=[
                {"url": "https://unknown-hoster.com/v/abc", "hoster": "UNKNOWN"},
            ],
        )

        mock_plugin = AsyncMock()
        mock_plugin.search = AsyncMock(return_value=[sr])
        mock_plugin.isolated_search = mock_plugin.search

        engine = AsyncMock()
        engine.validate_results = AsyncMock(side_effect=lambda r: r)

        plugins = MagicMock()
        plugins.get_languages.return_value = ["de"]
        plugins.get_by_provides.side_effect = lambda p: (
            ["hdfilme"] if p == "stream" else []
        )
        plugins.get.return_value = mock_plugin

        # Resolver returns None (no resolver found for hoster)
        repo = AsyncMock()
        uc = make_use_case(
            tmdb=tmdb,
            plugins=plugins,
            search_engine=engine,
            stream_link_repo=repo,
            resolve_fn=AsyncMock(return_value=None),
        )

        result = await uc.execute(make_request(), base_url="http://localhost:8080")

        # Unresolvable streams are dropped — the /play/ proxy would always 502
        assert len(result) == 0


class TestResolvePhase:
    async def test_next_stream_of_a_hoster_replaces_a_failed_one(self) -> None:
        """Dedup happens after resolution: a failing best VOE stream must not
        take the working second VOE stream with it."""

        async def _resolve(url: str, hoster: str = "") -> ResolvedStream | None:
            return None if url.endswith("/best") else resolved(url)

        uc = resolving_use_case([dict(_BEST), dict(_SECOND)], _resolve)

        result = await uc.execute(make_request(), base_url="http://localhost:8080")

        assert [video(uc, s) for s in result] == ["https://cdn.example/second.mp4"]

    async def test_one_stream_per_hoster(self) -> None:
        async def _resolve(url: str, hoster: str = "") -> ResolvedStream:
            return resolved(url)

        uc = resolving_use_case([dict(_BEST), dict(_SECOND)], _resolve)

        result = await uc.execute(make_request(), base_url="http://localhost:8080")

        assert [video(uc, s) for s in result] == ["https://cdn.example/best.mp4"]

    async def test_one_stream_per_hoster_and_language(self) -> None:
        """Dub and sub on the same hoster are different content (anime)."""

        async def _resolve(url: str, hoster: str = "") -> ResolvedStream:
            return resolved(url)

        sub = {
            "url": "https://voe.sx/e/sub",
            "hoster": "VOE",
            "release": "Iron.Man.2008.GERMAN.SUBBED.720p.WEB",
        }
        uc = resolving_use_case([dict(_BEST), dict(_SECOND), sub], _resolve)

        result = await uc.execute(make_request(), base_url="http://localhost:8080")

        assert [video(uc, s) for s in result] == [
            "https://cdn.example/best.mp4",
            "https://cdn.example/sub.mp4",
        ]

    async def test_further_streams_of_a_resolved_hoster_are_not_resolved(
        self,
    ) -> None:
        """Resolving every candidate at once opens dozens of connections to
        distinct CDNs within a second, which home routers block as a port
        scan; a hoster's next stream is only tried after its best failed."""
        calls: list[str] = []

        async def _resolve(url: str, hoster: str = "") -> ResolvedStream:
            calls.append(url)
            return resolved(url)

        uc = resolving_use_case([dict(_BEST), dict(_SECOND)], _resolve)

        await uc.execute(make_request(), base_url="http://localhost:8080")

        assert calls == [_BEST["url"]]

    async def test_deadline_returns_what_is_resolved(self) -> None:
        async def _resolve(url: str, hoster: str = "") -> ResolvedStream | None:
            if "slow" in url:
                await asyncio.sleep(10)
            return resolved(url)

        # 1 s, not less: as a worker's first test under xdist the search alone
        # took longer than 0.2 s while the other workers collected
        uc = resolving_use_case(
            [dict(_SLOW), dict(_FAST)],
            _resolve,
            config=make_config(stream_deadline_seconds=1.0),
        )

        loop = asyncio.get_running_loop()
        start = loop.time()
        result = await uc.execute(make_request(), base_url="http://localhost:8080")

        assert loop.time() - start < 2
        assert [video(uc, s) for s in result] == ["https://cdn.example/fast.mp4"]

    def test_answer_policy_defaults(self) -> None:
        """5 streams or everything done, at most 60 s, plugins 30 s
        (maintainer's decision after the fifth round)."""
        config = make_config()
        assert config.resolve_target_count == 5
        assert config.stream_deadline_seconds == 60.0
        assert config.plugin_timeout_seconds == 30.0

    async def test_the_answer_goes_out_at_the_target(self) -> None:
        """Titles with many streams waited for the soft deadline and the
        grace (11 s) although 5 streams were there after about 5 s."""

        async def _resolve(url: str, hoster: str = "") -> ResolvedStream:
            if "slow" in url:
                await asyncio.sleep(10)
            return resolved(url)

        uc = resolving_use_case(
            [dict(_SLOW), dict(_FAST)],
            _resolve,
            config=make_config(resolve_target_count=1),
        )

        loop = asyncio.get_running_loop()
        start = loop.time()
        result = await uc.execute(make_request(), base_url="http://localhost:8080")

        assert loop.time() - start < 2
        assert [video(uc, s) for s in result] == ["https://cdn.example/fast.mp4"]

    async def test_below_the_target_the_answer_waits_for_every_resolution(
        self,
    ) -> None:
        """A title whose only other hoster is slow keeps it."""

        async def _resolve(url: str, hoster: str = "") -> ResolvedStream:
            if "slow" in url:
                await asyncio.sleep(0.3)
            return resolved(url)

        uc = resolving_use_case([dict(_SLOW), dict(_FAST)], _resolve)

        result = await uc.execute(make_request(), base_url="http://localhost:8080")

        assert sorted(video(uc, s) for s in result) == [
            "https://cdn.example/fast.mp4",
            "https://cdn.example/slow.mp4",
        ]


class TestBackgroundResolutions:
    """Cached answers resolve their other links in the background, one title
    at a time: 17 cached titles asked within seconds started 17 runs at once,
    and 12 Filemoon resolutions queued for the stealth browser's 2 pages
    until their 10 s timeout, which opened its breaker (dev-server
    end-to-end run, 2026-10-05)."""

    _TITLES = {
        "tt1234567": (VOE, DOOD),
        _OTHER_TITLE: (_VOE_B, _DOOD_B),
    }

    def _use_case(
        self, resolutions: Resolutions, **config: object
    ) -> StremioStreamUseCase:
        titles = {
            imdb_id: [hoster_link(url) for url in urls]
            for imdb_id, urls in self._TITLES.items()
        }
        return cached_titles(titles, resolutions, **config)

    async def _ask_both(self, uc: StremioStreamUseCase) -> None:
        for imdb_id in self._TITLES:
            await uc.execute(
                make_request(imdb_id=imdb_id), base_url="http://localhost:8080"
            )

    async def test_one_title_resolves_in_the_background_at_a_time(self) -> None:
        resolutions = Resolutions(alive=(VOE, _VOE_B), delay=0.2)
        uc = self._use_case(resolutions)

        await self._ask_both(uc)

        await eventually(lambda: {DOOD, _DOOD_B} <= resolutions.store.keys())
        assert resolutions.most_at_once == 1

    async def test_a_waiting_title_gets_its_whole_deadline(self) -> None:
        """Counted from its request, the second title's 0.5 s would end 0.2 s
        after the first title's resolution, before its own (0.3 s)."""
        resolutions = Resolutions(alive=(VOE, _VOE_B), delay=0.3)
        uc = self._use_case(resolutions, stream_deadline_seconds=0.5)

        await self._ask_both(uc)

        await eventually(lambda: _DOOD_B in resolutions.store)

    async def test_they_claim_browser_pages_as_background_work(self) -> None:
        resolutions = ClaimSeeing(alive=(VOE, _VOE_B))
        uc = self._use_case(resolutions)

        await self._ask_both(uc)

        await eventually(lambda: DOOD in resolutions.store)
        claim = resolutions.claims[DOOD]
        assert claim is not None
        assert claim.kind == "background"


class TestProbeWindow:
    """A site listing dozens of links for the same hosters must not fill the
    probe window: hdfilme's unlabelled 1080p dropload link ranked 47th behind
    movie4k's 720p guesses, so a cached answer dropped it and only 720p
    remained (2026-11-17, Harry Potter)."""

    _FLOOD = 40
    _FLOOD_URLS = tuple(f"https://voe.sx/e/{i}" for i in range(_FLOOD))
    _LATE = "https://dr0pstream.com/e/1080"

    def _use_case(self, resolutions: Resolutions) -> StremioStreamUseCase:
        links = [
            hoster_link(url, release="Iron.Man.2008.German.720p.WEB")
            for url in self._FLOOD_URLS
        ]
        # No release name: no quality label, so it ranks below the flood
        links.append(hoster_link(self._LATE, release=""))
        return cached_titles(
            {"tt1234567": links},
            resolutions,
            max_probe_count=10,
            max_links_per_hoster=2,
            resolve_target_count=0,
        )

    async def test_a_fresh_search_resolves_the_other_hosters_link(self) -> None:
        resolutions = Resolutions()
        uc = self._use_case(resolutions)

        await uc.execute(make_request(), base_url="http://localhost:8080")

        assert self._LATE in resolutions.calls

    async def test_a_cached_answer_finds_the_other_hosters_resolution(self) -> None:
        resolutions = Resolutions(dead=self._FLOOD_URLS, alive=(self._LATE,))
        uc = self._use_case(resolutions)

        streams = await uc.execute(make_request(), base_url="http://localhost:8080")

        assert [video(uc, s) for s in streams] == ["https://cdn.example/1080.mp4"]
        assert resolutions.calls == []


class TestProbeWindowKeepsKnownStreams:
    """The per-hoster cap must not drop a link the resolver already knows
    works (2026-11-18 code review): a cached-live third link, and a stream
    that resolved before a better-labelled newcomer arrived."""

    async def test_a_cached_live_third_link_survives_the_cap(self) -> None:
        links = [hoster_link(f"https://voe.sx/e/{i}") for i in range(4)]
        third = "https://voe.sx/e/2"
        resolutions = Resolutions(alive=(third,))
        uc = cached_titles(
            {"tt1234567": links},
            resolutions,
            max_probe_count=10,
            max_links_per_hoster=2,
            resolve_target_count=0,
        )

        streams = await uc.execute(make_request(), base_url="http://localhost:8080")

        assert [video(uc, s) for s in streams] == ["https://cdn.example/2.mp4"]

    async def test_a_dead_first_two_do_not_hide_the_third(self) -> None:
        """The cap must not discard a hoster's fallback for good: two dead
        links free the slots for its third (2026-11-18 PR review)."""
        dead = ("https://voe.sx/e/d0", "https://voe.sx/e/d1")
        alive = "https://voe.sx/e/d2"
        resolutions = Resolutions(dead=dead, alive=(alive,))
        uc = resolving_use_case(
            [hoster_link(u) for u in (*dead, alive)],
            resolutions.resolve,
            config=make_config(
                max_probe_count=10,
                max_links_per_hoster=2,
                resolve_target_count=0,
            ),
        )

        streams = await uc.execute(make_request(), base_url="http://localhost:8080")

        assert [video(uc, s) for s in streams] == ["https://cdn.example/d2.mp4"]

    async def test_a_resolved_link_survives_a_late_better_result(self) -> None:
        first = "https://voe.sx/e/first"
        better = [f"https://voe.sx/e/b{i}" for i in range(3)]
        resolutions = Resolutions(alive=(first,), dead=tuple(better))
        cache = memory_cache()
        sites = {
            "first": fake_site(
                [
                    make_search_result(
                        title="Iron Man",
                        release_name="Iron.Man.2008.German.720p.WEB",
                        download_links=[{"url": first, "quality": "720p"}],
                    )
                ]
            ),
            "second": fake_site(
                [
                    make_search_result(
                        title="Iron Man",
                        release_name="Iron.Man.2008.German.1080p.BluRay",
                        download_links=[{"url": u, "quality": "1080p"}],
                    )
                    for u in better
                ],
                delay=0.3,
            ),
        }
        uc = answering_use_case(
            sites,
            cache,
            resolutions,
            max_probe_count=2,
            max_links_per_hoster=2,
            resolve_target_count=0,
            plugin_timeout_seconds=2.0,
            stream_deadline_seconds=3.0,
        )

        streams = await uc.execute(make_request(), base_url="http://localhost:8080")

        assert [video(uc, s) for s in streams] == ["https://cdn.example/first.mp4"]


def _of(plugin: str, link: str) -> SearchResult:
    result = hit(link)
    result.metadata["source_plugin"] = plugin
    return result


class TestLateResults:
    """Results arriving after the answer resolve in the background, so the
    next request finds their outcomes cached (continue-cut-searches)."""

    async def test_the_continuing_searchs_results(self) -> None:
        """One slot: the second plugin answers after the budget. Its link
        resolves in the background; the next request answers at once with
        both streams, resolving nothing again."""
        cache = memory_cache()
        resolutions = Resolutions()
        sites = {
            "first": fake_site([hit("https://voe.sx/e/first")], delay=_FIRST_DELAY),
            "second": fake_site([hit("https://dood.to/e/second")], delay=_SECOND_DELAY),
        }
        uc = answering_use_case(
            sites,
            cache,
            resolutions,
            plugin_timeout_seconds=_BUDGET,
            stream_deadline_seconds=2 * _BUDGET,
            pool=ConcurrencyPool(httpx_slots=1, pw_slots=1),
        )

        first = await uc.execute(make_request(), base_url="http://localhost:8080")
        await eventually(lambda: "https://dood.to/e/second" in resolutions.store)
        await eventually(lambda: len(cached_links(cache)) == 2)
        started = time.monotonic()
        streams = await uc.execute(make_request(), base_url="http://localhost:8080")

        assert [video(uc, s) for s in first] == ["https://cdn.example/first.mp4"]
        assert time.monotonic() - started < _AT_ONCE
        assert sorted(video(uc, s) for s in streams) == [
            "https://cdn.example/first.mp4",
            "https://cdn.example/second.mp4",
        ]
        assert resolutions.calls.count("https://dood.to/e/second") == 1

    async def test_a_refreshs_results(self) -> None:
        cache = memory_cache()
        cache.data[SEARCH_KEY] = CachedSearch(
            results=[_of("a", "https://voe.sx/e/old")],
            total=1,
            stored_at=time.time() - SEARCH_TTL - 1,
        )
        resolutions = Resolutions(alive=("https://voe.sx/e/old",))
        site = fake_site([hit("https://voe.sx/e/new")])
        uc = answering_use_case({"a": site}, cache, resolutions)

        await uc.execute(make_request(), base_url="http://localhost:8080")

        await eventually(lambda: "https://voe.sx/e/new" in resolutions.store)

    async def test_a_hand_over_during_the_keys_run_starts_after_it(self) -> None:
        """The stale answer's background run resolves its other link while
        the refresh runs; the refresh's new link resolves once it ends."""
        cache = memory_cache()
        cache.data[SEARCH_KEY] = CachedSearch(
            results=[
                _of("a", "https://voe.sx/e/old"),
                _of("a", "https://dood.to/e/other"),
            ],
            total=2,
            stored_at=time.time() - SEARCH_TTL - 1,
        )
        resolutions = Resolutions(alive=("https://voe.sx/e/old",), delay=0.3)
        site = fake_site([hit("https://voe.sx/e/new")])
        uc = answering_use_case({"a": site}, cache, resolutions)

        await uc.execute(make_request(), base_url="http://localhost:8080")

        await eventually(lambda: "https://voe.sx/e/new" in resolutions.store)
        await eventually(lambda: "https://dood.to/e/other" in resolutions.store)
        assert sorted(resolutions.calls) == [
            "https://dood.to/e/other",
            "https://voe.sx/e/new",
        ]


class TestResolutionsCutAtTheGrace:
    """The grace cancels the resolutions that still run; those of a search
    that is done resolve again in the background."""

    _FAST = "https://voe.sx/e/fast"
    _CUT = "https://dood.to/e/cut"
    _LATE = "https://streamtape.com/v/late"
    _CONFIG = {"plugin_timeout_seconds": 1.0, "post_budget_grace_seconds": 0.3}

    @staticmethod
    def _hand_overs(uc: StremioStreamUseCase) -> MagicMock:
        """Count the hand-overs to the background, which still run."""
        flow = uc._resolve_flow
        spy = MagicMock(wraps=flow.resolve_in_background)
        flow.resolve_in_background = spy
        return spy

    async def test_a_cut_resolution_reaches_the_cache_without_a_second_request(
        self,
    ) -> None:
        resolver_may_end = asyncio.Event()
        resolutions = Resolutions(alive=(self._FAST,), gate=resolver_may_end)
        site = fake_site([hit(self._FAST), hit(self._CUT)])
        uc = answering_use_case(
            {"a": site}, memory_cache(), resolutions, **self._CONFIG
        )

        streams = await uc.execute(make_request(), base_url="http://localhost:8080")

        assert [video(uc, s) for s in streams] == ["https://cdn.example/fast.mp4"]
        assert resolutions.cancelled.is_set()
        assert self._CUT not in resolutions.store
        resolver_may_end.set()
        await eventually(lambda: self._CUT in resolutions.store)
        assert site.isolated_search.await_count == 1
        await uc.aclose()

    async def test_cut_resolutions_are_handed_over_once(self) -> None:
        resolver_may_end = asyncio.Event()
        resolutions = Resolutions(gate=resolver_may_end)
        site = fake_site([hit(self._FAST), hit(self._CUT)])
        uc = answering_use_case(
            {"a": site}, memory_cache(), resolutions, **self._CONFIG
        )
        hand_overs = self._hand_overs(uc)

        await uc.execute(make_request(), base_url="http://localhost:8080")

        assert hand_overs.call_count == 1
        resolver_may_end.set()
        await eventually(lambda: {self._FAST, self._CUT} <= resolutions.store.keys())
        assert hand_overs.call_count == 1
        await uc.aclose()

    async def test_resolutions_that_end_in_the_grace_are_not_handed_over(
        self,
    ) -> None:
        resolutions = Resolutions(delay=1.2)
        uc = answering_use_case(
            {"a": fake_site([hit(self._FAST)])},
            memory_cache(),
            resolutions,
            plugin_timeout_seconds=1.0,
            post_budget_grace_seconds=3.0,
        )
        hand_overs = self._hand_overs(uc)

        started = time.monotonic()
        streams = await uc.execute(make_request(), base_url="http://localhost:8080")

        assert time.monotonic() - started > 1.0
        assert [video(uc, s) for s in streams] == ["https://cdn.example/fast.mp4"]
        hand_overs.assert_not_called()
        await uc.aclose()

    async def test_a_search_running_past_the_grace_hands_over_at_the_budget_only(
        self,
    ) -> None:
        site_may_answer = asyncio.Event()
        resolver_may_end = asyncio.Event()
        resolutions = Resolutions(gate=resolver_may_end)
        sites = {
            "first": fake_site([hit(self._CUT)]),
            "second": fake_site([hit(self._LATE)], gate=site_may_answer),
        }
        uc = answering_use_case(
            sites,
            memory_cache(),
            resolutions,
            plugin_timeout_seconds=10.0,
            answer_budget_seconds=1.0,
            post_budget_grace_seconds=0.3,
        )
        hand_overs = self._hand_overs(uc)

        await uc.execute(make_request(), base_url="http://localhost:8080")

        assert hand_overs.call_count == 1
        site_may_answer.set()
        resolver_may_end.set()
        await eventually(lambda: {self._CUT, self._LATE} <= resolutions.store.keys())
        assert hand_overs.call_count == 1
        await uc.aclose()


class TestAnswerPolicy:
    """The answer goes out at 5 streams, when the search and every
    resolution are done, at the latest at the deadline; it no longer waits
    for the soft deadline (7 s) and the grace (4 s)."""

    async def test_the_answers_resolutions_claim_captures_due_at_the_deadline(
        self,
    ) -> None:
        resolutions = ClaimSeeing()
        sites = {"a": fake_site([hit("https://voe.sx/e/1")])}
        uc = answering_use_case(
            sites, memory_cache(), resolutions, stream_deadline_seconds=7.0
        )
        before = time.monotonic()

        await uc.execute(make_request(), base_url="http://localhost:8080")

        claim = resolutions.claims["https://voe.sx/e/1"]
        assert claim is not None
        assert claim.kind == "capture"
        assert before + 7.0 <= claim.due <= time.monotonic() + 7.0

    async def test_at_the_target_while_a_slow_plugin_still_searches(
        self,
    ) -> None:
        cache = memory_cache()
        slow_may_answer = asyncio.Event()
        sites = {
            "fast": fake_site([hit("https://voe.sx/e/fast")]),
            "slow": fake_site([hit("https://dood.to/e/slow")], gate=slow_may_answer),
        }
        uc = answering_use_case(sites, cache, Resolutions(), resolve_target_count=1)

        streams = await uc.execute(make_request(), base_url="http://localhost:8080")

        # The answer went out while the slow plugin still searched
        assert not slow_may_answer.is_set()
        assert [video(uc, s) for s in streams] == ["https://cdn.example/fast.mp4"]
        # The slow plugin goes on and its results reach the cache
        slow_may_answer.set()
        await eventually(lambda: len(cached_links(cache)) == 2)

    async def test_links_resolve_while_the_search_runs(self) -> None:
        """The fast plugin's link is resolved before the slow one answers."""
        resolutions = Resolutions(delay=0.05)
        # The slow plugin answers once the fast link resolved, not after a
        # fixed 0.3 s: on a busy machine (a full parallel run) the fast
        # resolution took longer than that
        slow_may_answer = asyncio.Event()
        sites = {
            "fast": fake_site([hit("https://voe.sx/e/fast")]),
            "slow": fake_site([hit("https://dood.to/e/slow")], gate=slow_may_answer),
        }
        uc = answering_use_case(sites, memory_cache(), resolutions)
        request = asyncio.create_task(
            uc.execute(make_request(), base_url="http://localhost:8080")
        )

        await eventually(lambda: "https://voe.sx/e/fast" in resolutions.store)
        slow_may_answer.set()
        streams = await request

        assert sorted(video(uc, s) for s in streams) == [
            "https://cdn.example/fast.mp4",
            "https://cdn.example/slow.mp4",
        ]

    async def test_when_everything_is_done_below_the_target(self) -> None:
        sites = {
            "a": fake_site([hit("https://voe.sx/e/1")]),
            "b": fake_site([hit("https://dood.to/e/2")], delay=0.2),
        }
        uc = answering_use_case(sites, memory_cache(), Resolutions())

        streams = await uc.execute(make_request(), base_url="http://localhost:8080")

        assert sorted(video(uc, s) for s in streams) == [
            "https://cdn.example/1.mp4",
            "https://cdn.example/2.mp4",
        ]

    async def test_at_the_deadline_with_what_is_resolved(self) -> None:
        sites = {
            "fast": fake_site([hit("https://voe.sx/e/fast")]),
            "stuck": fake_site([], delay=30),
        }
        uc = answering_use_case(
            sites,
            memory_cache(),
            Resolutions(),
            plugin_timeout_seconds=10.0,
            stream_deadline_seconds=_DEADLINE,
        )

        started = time.monotonic()
        streams = await uc.execute(make_request(), base_url="http://localhost:8080")

        # At the deadline, long before the stuck plugin's timeout
        assert _DEADLINE - 0.05 < time.monotonic() - started < 5
        assert [video(uc, s) for s in streams] == ["https://cdn.example/fast.mp4"]
        await uc.aclose()

    async def test_at_the_budget_with_the_results_so_far(self) -> None:
        """One slot: the second plugin starts after the budget. The answer
        goes out at the budget with the first plugin's stream, the second
        plugin runs on into the cache (continue-cut-searches)."""
        cache = memory_cache()
        sites = {
            "first": fake_site([hit("https://voe.sx/e/first")], delay=_FIRST_DELAY),
            "second": fake_site([hit("https://dood.to/e/second")], delay=_SECOND_DELAY),
        }
        uc = answering_use_case(
            sites,
            cache,
            Resolutions(),
            plugin_timeout_seconds=_BUDGET,
            stream_deadline_seconds=2 * _BUDGET,
            post_budget_grace_seconds=0,
            pool=ConcurrencyPool(httpx_slots=1, pw_slots=1),
        )

        started = time.monotonic()
        streams = await uc.execute(make_request(), base_url="http://localhost:8080")

        # At the budget: after the first plugin, before the second ends
        assert _FIRST_DELAY <= time.monotonic() - started < _FIRST_DELAY + _SECOND_DELAY
        assert [video(uc, s) for s in streams] == ["https://cdn.example/first.mp4"]
        await eventually(lambda: len(cached_links(cache)) == 2)

    async def test_a_short_grace_waits_for_a_resolution_due_after_the_budget(
        self,
    ) -> None:
        """The budget stops new results, but a resolution that started just
        before it may still deliver the stream the user asked for."""

        async def _resolve(url: str, hoster: str = "") -> ResolvedStream:
            if "slow" in url:
                await asyncio.sleep(5)
            return resolved(url)

        uc = resolving_use_case(
            [dict(_SLOW), dict(_FAST)],
            _resolve,
            config=make_config(
                plugin_timeout_seconds=1.0,
                answer_budget_seconds=1.0,
                post_budget_grace_seconds=0.3,
                stream_deadline_seconds=10.0,
            ),
        )

        started = time.monotonic()
        result = await uc.execute(make_request(), base_url="http://localhost:8080")
        elapsed = time.monotonic() - started

        # Without the grace cap this waits for the 5 s resolution.
        assert [video(uc, s) for s in result] == ["https://cdn.example/fast.mp4"]
        assert elapsed >= 1.0
        assert elapsed < 3

    async def test_a_retry_past_the_budget_answers_at_once(self) -> None:
        cache = memory_cache()
        sites = {
            "first": fake_site([hit("https://voe.sx/e/first")], delay=_FIRST_DELAY),
            "second": fake_site([hit("https://dood.to/e/second")], delay=_SECOND_DELAY),
        }
        uc = answering_use_case(
            sites,
            cache,
            Resolutions(),
            plugin_timeout_seconds=_BUDGET,
            stream_deadline_seconds=2 * _BUDGET,
            pool=ConcurrencyPool(httpx_slots=1, pw_slots=1),
        )
        await uc.execute(make_request(), base_url="http://localhost:8080")

        started = time.monotonic()
        streams = await uc.execute(make_request(), base_url="http://localhost:8080")

        assert time.monotonic() - started < _AT_ONCE
        assert [video(uc, s) for s in streams] == ["https://cdn.example/first.mp4"]
        await eventually(lambda: len(cached_links(cache)) == 2)

    async def test_requests_on_one_search_both_answer_at_the_target(self) -> None:
        """The slow site answers only when the test lets it: both requests
        answer at the target while it still runs, not after it."""
        cache = memory_cache()
        fast = fake_site([hit("https://voe.sx/e/fast")])
        slow_may_answer = asyncio.Event()
        slow = fake_site([], gate=slow_may_answer)
        sites = {"fast": fast, "slow": slow}
        uc = answering_use_case(sites, cache, Resolutions(), resolve_target_count=1)

        first, second = await asyncio.gather(
            uc.execute(make_request(), base_url="http://localhost:8080"),
            uc.execute(make_request(), base_url="http://localhost:8080"),
        )

        assert not slow_may_answer.is_set()
        assert slow.isolated_search.await_count == 1
        slow_may_answer.set()
        assert [video(uc, s) for s in first] == ["https://cdn.example/fast.mp4"]
        assert [video(uc, s) for s in second] == ["https://cdn.example/fast.mp4"]
        assert fast.isolated_search.await_count == 1
        await uc.aclose()
