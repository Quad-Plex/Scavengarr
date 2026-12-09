"""Solve Cloudflare challenge pages, including the interactive Turnstile.

Managed challenges show a "Verify you are human" checkbox inside a
``challenges.cloudflare.com`` iframe (closed shadow root). It does not clear
on its own; a click is required. Patchright locators reach into the closed
shadow root, and only a headful browser passes the check
(docs/current/browser-and-challenges.md).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar
from urllib.parse import urlparse

import structlog
from patchright.async_api import Locator, Page

from scavengarr.domain.ports.browser_fetcher import SolveStats
from scavengarr.infrastructure.browser.page_gate import (
    mark_resolution_challenge,
    mark_resolution_passed,
)
from scavengarr.infrastructure.captcha.altcha import AltchaError, solve_altcha

T = TypeVar("T")

log = structlog.get_logger(__name__)

_CHALLENGE_TITLES: tuple[str, ...] = (
    "just a moment",
    "attention required",
    "nur einen moment",
    "einen moment",
    # HostAdmin WAF (kinoger behind Cloudflare, 2026-10-03): a proof of work
    # in a web worker (~1 s), then a redirect titled "Loading <url>"
    "verification...",
    "loading http",
)
_CHALLENGE_FRAME = "challenges.cloudflare.com"
# The label wraps the checkbox and comes first in DOM order; clicking it was
# the variant verified live.
_CHECKBOX = "input[type=checkbox], label"

_CLICK_AFTER_S = 3.0  # give non-interactive challenges a chance first
_RECLICK_EVERY_S = 8.0
_POLL_MS = 500
_CLICK_TIMEOUT_MS = 3_000
_SETTLE_TIMEOUT_MS = 10_000


def _now() -> float:
    return time.monotonic()


def _host(page: Page) -> str:
    """The host of *page*'s URL for the solve logs ("" if it has none)."""
    url = page.url
    return urlparse(url).hostname or "" if isinstance(url, str) else ""


async def is_challenge_page(page: Page) -> bool:
    """Return True while *page* shows a challenge title (Cloudflare, WAF)."""
    try:
        title = await page.title()
    except Exception:  # noqa: BLE001  (navigation in progress)
        return False
    if not isinstance(title, str):
        return False
    return any(marker in title.lower() for marker in _CHALLENGE_TITLES)


async def _click_checkbox(page: Page) -> bool:
    for frame in page.frames:
        if _CHALLENGE_FRAME not in frame.url:
            continue
        try:
            await frame.locator(_CHECKBOX).first.click(timeout=_CLICK_TIMEOUT_MS)
            log.debug("turnstile_clicked", url=page.url)
            return True
        except Exception:  # noqa: BLE001  (widget not rendered yet)
            log.debug("turnstile_click_failed", exc_info=True)
    return False


_NAVIGATION_ERRORS = ("execution context was destroyed", "page is navigating")


async def read_when_settled(
    page: Page, read: Callable[[], Awaitable[T]], *, attempts: int = 3
) -> T:
    """Run *read* (e.g. ``page.content``), retrying while *page* navigates.

    Cloudflare can reload the page once more after the challenge cleared,
    without a ``__cf_chl`` marker that ``_settle`` could wait for.
    """
    for attempt in range(1, attempts + 1):
        try:
            return await read()
        except Exception as exc:
            navigating = any(m in str(exc).lower() for m in _NAVIGATION_ERRORS)
            if not navigating or attempt == attempts:
                raise
            log.debug("page_read_retry_navigation", url=page.url, attempt=attempt)
            await page.wait_for_load_state("domcontentloaded")
    raise AssertionError("unreachable")  # pragma: no cover


async def _settle(page: Page) -> None:
    """Wait for the post-challenge redirect that drops ``__cf_chl_tk``.

    The challenge title disappears before that navigation finishes; reading
    the page too early fails with "page is navigating".
    """
    try:
        await page.wait_for_url(
            lambda url: "__cf_chl" not in url,
            timeout=_SETTLE_TIMEOUT_MS,
            wait_until="domcontentloaded",
        )
        await page.wait_for_load_state("domcontentloaded")
    except Exception:  # noqa: BLE001  (no redirect: page is already final)
        log.debug("cloudflare_settle_timeout", url=page.url)


_WIDGET_TOKEN = "[name='cf-turnstile-response']"
# The form around a gate's widget (s.to: a modal after a link-out click)
WIDGET_FORM = f"form:has({_WIDGET_TOKEN})"
# submit(), not requestSubmit(): an ALTCHA widget's checkbox stays required
# and unticked (its proof of work is done here); s.to's submit handlers only
# drive its modal
_SUBMIT_JS = "form => form.submit()"
# ALTCHA next to Turnstile: s.to's gate for a VPN IP (2026-10-04)
_ALTCHA_WIDGET = "altcha-widget[challengeurl]"
_FETCH_JSON_JS = """async (url) => {
    const resp = await fetch(url, {credentials: "include"});
    return resp.ok ? await resp.json() : null;
}"""
_ADD_FIELD_JS = """(form, [name, value]) => {
    for (const input of form.querySelectorAll("input")) {
        if (input.name === name) input.remove();
    }
    const field = document.createElement("input");
    field.type = "hidden";
    field.name = name;
    field.value = value;
    form.appendChild(field);
}"""


async def _solve_altcha_widget(page: Page, form: Locator) -> bool:
    """Put the solution of *form*'s ALTCHA widget into it; False without one.

    The widget does not verify on a click here: its checkbox stayed unticked
    in production. Like the widget, the page fetches the challenge; the
    proof of work is solved in a thread and the payload goes into the form
    under the widget's name. Raises ``AltchaError`` when that fails.
    """
    widget = form.locator(_ALTCHA_WIDGET).first
    if not await widget.count():
        return False
    url = await widget.get_attribute("challengeurl")
    challenge = await page.evaluate(_FETCH_JSON_JS, url)
    if not isinstance(challenge, dict):
        raise AltchaError(f"no challenge from {url}")
    payload = await asyncio.to_thread(solve_altcha, challenge)
    name = await widget.get_attribute("name") or "altcha"
    await form.evaluate(_ADD_FIELD_JS, [name, payload])
    return True


async def pass_turnstile_widget(
    page: Page,
    *,
    timeout_ms: int,
    fast_click: bool = False,
    stats: list[SolveStats] | None = None,
) -> bool:
    """Pass a Turnstile widget embedded in a form, then submit the form.

    Sites that gate link-outs (s.to) show the widget in a modal instead of a
    challenge page. Like a page challenge it may clear by itself; otherwise
    the checkbox is ticked (again every ``_RECLICK_EVERY_S``). The widget's
    token lands in a hidden ``cf-turnstile-response`` input of the form. An
    ALTCHA widget in the same form is solved before the submit
    (``_solve_altcha_widget``; raises ``AltchaError`` when it cannot be).
    Returns False at once when no widget is shown, and when no token
    arrived within *timeout_ms*. A widget shown marks the running hoster
    resolution (``mark_resolution_challenge``), its token passes the mark
    (``mark_resolution_passed``): the submit comes only after it.

    *fast_click* ticks the checkbox at once instead of after
    ``_CLICK_AFTER_S`` (a host known to always need the click). A *stats*
    list gets one ``SolveStats`` when a solve succeeded.
    """
    if not await page.locator(_WIDGET_TOKEN).count():
        return False
    mark_resolution_challenge("turnstile")
    token = page.locator(_WIDGET_TOKEN).first
    start = _now()
    deadline = start + timeout_ms / 1000
    click_after_s = 0.0 if fast_click else _CLICK_AFTER_S
    last_click: float | None = None
    while (now := _now()) < deadline:
        if await token.input_value():
            form = page.locator(WIDGET_FORM).first
            try:
                altcha = await _solve_altcha_widget(page, form)
            except AltchaError as exc:
                log.warning(
                    "altcha_widget_unsolved",
                    url=page.url,
                    host=_host(page),
                    duration_ms=int((_now() - start) * 1000),
                    reason="failed",
                    error=str(exc),
                )
                raise
            await form.evaluate(_SUBMIT_JS)
            mark_resolution_passed()
            duration_ms = int((_now() - start) * 1000)
            if stats is not None:
                stats.append(SolveStats(bool(last_click), duration_ms))
            log.info(
                "turnstile_widget_passed",
                url=page.url,
                host=_host(page),
                duration_ms=duration_ms,
                reason="clicked" if last_click is not None else "no_click_needed",
                clicked=bool(last_click),
                altcha=altcha,
            )
            return True
        due = last_click is None or now - last_click >= _RECLICK_EVERY_S
        if now - start >= click_after_s and due and await _click_checkbox(page):
            last_click = now
        await page.wait_for_timeout(_POLL_MS)
    log.info(
        "turnstile_widget_unsolved",
        url=page.url,
        host=_host(page),
        duration_ms=int((_now() - start) * 1000),
        reason="timeout",
        timeout_ms=timeout_ms,
    )
    return False


async def solve_cloudflare(
    page: Page,
    *,
    timeout_ms: int,
    fast_click: bool = False,
    stats: list[SolveStats] | None = None,
) -> bool:
    """Wait for a Cloudflare challenge to clear, clicking Turnstile if needed.

    Returns True when the page is (or becomes) a normal page, False when the
    challenge is still shown after *timeout_ms*. A challenge shown marks the
    running hoster resolution (``mark_resolution_challenge``), and once it
    cleared passes the mark (``mark_resolution_passed``); a page without one
    passes nothing.

    *fast_click* ticks the checkbox at once instead of after
    ``_CLICK_AFTER_S`` (a host known to always need the click). A *stats*
    list gets one ``SolveStats`` when a solve succeeded.
    """
    if not await is_challenge_page(page):
        return True
    mark_resolution_challenge("cloudflare_page")

    start = _now()
    deadline = start + timeout_ms / 1000
    click_after_s = 0.0 if fast_click else _CLICK_AFTER_S
    last_click: float | None = None
    while True:
        now = _now()
        if now >= deadline:
            log.info(
                "cloudflare_unsolved",
                url=page.url,
                host=_host(page),
                duration_ms=int((now - start) * 1000),
                reason="timeout",
                timeout_ms=timeout_ms,
            )
            return False
        due = last_click is None or now - last_click >= _RECLICK_EVERY_S
        if now - start >= click_after_s and due and await _click_checkbox(page):
            last_click = now
        await page.wait_for_timeout(_POLL_MS)
        if not await is_challenge_page(page):
            await _settle(page)
            mark_resolution_passed()
            duration_ms = int((_now() - start) * 1000)
            if stats is not None:
                stats.append(SolveStats(last_click is not None, duration_ms))
            log.info(
                "cloudflare_solved",
                url=page.url,
                host=_host(page),
                duration_ms=duration_ms,
                reason="clicked" if last_click is not None else "no_click_needed",
                clicked=last_click is not None,
            )
            return True
