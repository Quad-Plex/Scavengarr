"""fast_click through the browser port, solve stats and the failure reason."""

from __future__ import annotations

import time
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import respx
import structlog
from structlog.testing import LogCapture

import scavengarr.infrastructure.plugins.httpx_base as base
from scavengarr.domain.ports.browser_fetcher import SolveStats
from scavengarr.infrastructure.browser.turnstile import solve_cloudflare
from scavengarr.infrastructure.hoster_resolvers.registry import (
    HosterResolverRegistry,
    record_resolver_warning,
)
from scavengarr.infrastructure.plugins.httpx_base import HttpxPluginBase

_CF_CHALLENGE = (
    "<html><head><title>Just a moment...</title></head>"
    "<body><div id='challenge-platform'></div></body></html>"
)
_LOGGER = "scavengarr.infrastructure.hoster_resolvers.fake"


class _Plugin(HttpxPluginBase):
    name = "cf-test"
    provides = "download"
    _domains = ["cf.example"]


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    HttpxPluginBase.set_browser_fetcher(None)
    yield
    HttpxPluginBase.set_browser_fetcher(None)


def _fetcher(stats: SolveStats | None) -> AsyncMock:
    fetcher = AsyncMock()
    fetcher.fetch_text = AsyncMock(return_value="<html>ok</html>")
    fetcher.last_solve = MagicMock(return_value=stats)
    return fetcher


async def _fetch_twice(fetcher: AsyncMock) -> _Plugin:
    HttpxPluginBase.set_browser_fetcher(fetcher)
    async with httpx.AsyncClient() as client:
        plugin = _Plugin()
        plugin._client = client
        await plugin._fetch_text("https://cf.example/a")
        await plugin._fetch_text("https://cf.example/b")
    return plugin


class TestClickHosts:
    @respx.mock
    async def test_clicked_host_gets_fast_click_next_time(self) -> None:
        respx.get(url__startswith="https://cf.example/").respond(
            403, text=_CF_CHALLENGE
        )
        fetcher = _fetcher(SolveStats(clicked=True, duration_ms=5000))
        plugin = await _fetch_twice(fetcher)

        flags = [c.kwargs["fast_click"] for c in fetcher.fetch_text.await_args_list]
        assert flags == [False, True]
        assert "cf.example" in plugin._click_hosts

    @respx.mock
    async def test_unclicked_solve_removes_the_host(self) -> None:
        respx.get(url__startswith="https://cf.example/").respond(
            403, text=_CF_CHALLENGE
        )
        fetcher = _fetcher(SolveStats(clicked=False, duration_ms=900))
        HttpxPluginBase.set_browser_fetcher(fetcher)
        plugin = _Plugin()
        plugin._click_hosts.add("cf.example")
        async with httpx.AsyncClient() as client:
            plugin._client = client
            await plugin._fetch_text("https://cf.example/a")

        assert fetcher.fetch_text.await_args.kwargs["fast_click"] is True
        assert "cf.example" not in plugin._click_hosts

    @respx.mock
    async def test_solved_log_carries_wait_and_queue_time(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        respx.get(url__startswith="https://cf.example/").respond(
            403, text=_CF_CHALLENGE
        )
        fetcher = _fetcher(SolveStats(clicked=True, duration_ms=2000))
        now = [0.0]

        async def _slow(*args: Any, **kwargs: Any) -> str:
            now[0] += 5.0
            return "<html>ok</html>"

        fetcher.fetch_text = AsyncMock(side_effect=_slow)
        monkeypatch.setattr(
            base,
            "time",
            SimpleNamespace(monotonic=lambda: now[0], time=time.time),
        )
        with structlog.testing.capture_logs() as logs:
            await _fetch_twice(fetcher)

        solved = next(e for e in logs if e["event"] == "cf-test_cloudflare_solved")
        assert solved["wait_ms"] == 5000
        assert solved["duration_ms"] == 2000
        assert solved["queue_wait_ms"] == 3000
        assert solved["clicked"] is True


class TestSolveStats:
    async def test_solve_cloudflare_appends_stats(self) -> None:
        page = MagicMock()
        titles = ["Just a moment...", "FilmFans"]

        async def _title() -> str:
            return titles.pop(0) if len(titles) > 1 else titles[0]

        page.title = AsyncMock(side_effect=_title)
        page.frames = []
        page.wait_for_timeout = AsyncMock()
        page.wait_for_url = AsyncMock()
        page.wait_for_load_state = AsyncMock()
        stats: list[SolveStats] = []

        assert await solve_cloudflare(page, timeout_ms=10_000, stats=stats) is True
        assert len(stats) == 1
        assert stats[0].clicked is False
        assert stats[0].duration_ms >= 0


def _tag_logger(logger: Any, method: str, event_dict: Any) -> Any:
    event_dict["logger"] = _LOGGER
    return event_dict


class TestFailureReason:
    async def _failed(self, warn: str | None) -> dict[str, Any]:
        resolver = MagicMock()
        resolver.name = "fake"

        async def _resolve(url: str) -> None:
            if warn is not None:
                structlog.get_logger("x").warning(warn)

        resolver.resolve = AsyncMock(side_effect=_resolve)
        registry = HosterResolverRegistry(resolvers=[resolver])
        capture = LogCapture()
        with structlog.testing.capture_logs(
            processors=[
                structlog.processors.add_log_level,
                _tag_logger,
                record_resolver_warning,
                capture,
            ]
        ):
            assert (
                await registry.resolve("https://fake.example/e/1", hoster="fake")
                is None
            )
        return next(e for e in capture.entries if e["event"] == "hoster_resolve_failed")

    async def test_reason_is_the_resolvers_warning(self) -> None:
        entry = await self._failed("fake_http_error")
        assert entry["reason"] == "fake_http_error"

    async def test_reason_without_a_warning(self) -> None:
        entry = await self._failed(None)
        assert entry["reason"] == "no_result"
