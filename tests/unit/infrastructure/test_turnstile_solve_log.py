"""Measurement fields and the fast click of the Turnstile solver.

The solve logs carry ``duration_ms``, ``host`` and ``reason``;
``fast_click=True`` clicks at once instead of after ``_CLICK_AFTER_S``.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
import structlog.testing

from scavengarr.infrastructure.browser import turnstile
from scavengarr.infrastructure.browser.turnstile import solve_cloudflare


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deterministic clock: every poll advances 0.5 s."""
    now = {"t": 0.0}

    def _clock() -> float:
        now["t"] += 0.5
        return now["t"]

    monkeypatch.setattr(turnstile, "_now", _clock)


def _frame(url: str) -> MagicMock:
    frame = MagicMock()
    frame.url = url
    first = MagicMock()
    first.click = AsyncMock()
    frame.locator = MagicMock(return_value=MagicMock(first=first))
    return frame


def _page(titles: list[str], frames: list[MagicMock] | None = None) -> MagicMock:
    page = MagicMock()
    seq = list(titles)

    async def _title() -> str:
        return seq.pop(0) if len(seq) > 1 else seq[0]

    page.title = AsyncMock(side_effect=_title)
    page.frames = frames or []
    page.url = "https://example.org/search?q=x"
    page.wait_for_timeout = AsyncMock()
    page.wait_for_url = AsyncMock()
    page.wait_for_load_state = AsyncMock()
    return page


async def test_fast_click_clicks_at_once() -> None:
    """With fast_click the checkbox is ticked on the first poll, before
    the title clears; without it the click waits for _CLICK_AFTER_S."""
    challenge = _frame("https://challenges.cloudflare.com/cdn-cgi/x")
    # Clears on the second title read: one loop iteration only. The
    # default 3 s delay needs several polls first, so no click happens;
    # fast_click (delay 0) clicks in that single iteration.
    page = _page(["Just a moment...", "FilmFans"], [challenge])

    with structlog.testing.capture_logs() as logs:
        assert await solve_cloudflare(page, timeout_ms=10_000, fast_click=True)

    challenge.locator.return_value.first.click.assert_awaited()
    solved = [e for e in logs if e["event"] == "cloudflare_solved"]
    assert len(solved) == 1
    assert solved[0]["reason"] == "clicked"
    assert solved[0]["host"] == "example.org"
    assert isinstance(solved[0]["duration_ms"], int)


async def test_solve_log_carries_duration_and_reason() -> None:
    """A challenge that clears by itself logs duration_ms, host and
    reason=no_click_needed, without any click."""
    challenge = _frame("https://challenges.cloudflare.com/cdn-cgi/x")
    page = _page(["Just a moment...", "FilmFans"], [challenge])

    with structlog.testing.capture_logs() as logs:
        assert await solve_cloudflare(page, timeout_ms=10_000)

    challenge.locator.return_value.first.click.assert_not_awaited()
    solved = [e for e in logs if e["event"] == "cloudflare_solved"]
    assert len(solved) == 1
    assert solved[0]["reason"] == "no_click_needed"
    assert solved[0]["host"] == "example.org"
    assert isinstance(solved[0]["duration_ms"], int)
    assert solved[0]["duration_ms"] >= 0
