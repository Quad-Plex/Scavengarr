"""Tests for HttpxPluginBase._fetch_text() and its browser fallback."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import respx
import structlog.testing

from scavengarr.domain.ports.browser_fetcher import BrowserSession, Redirect
from scavengarr.infrastructure.plugins.httpx_base import HttpxPluginBase

_CF_CHALLENGE = (
    "<html><head><title>Just a moment...</title></head>"
    "<body><div id='challenge-platform'></div></body></html>"
)


class _Plugin(HttpxPluginBase):
    name = "cf-test"
    provides = "download"
    _domains = ["cf.example"]


@pytest.fixture(autouse=True)
def _reset_fetcher() -> Iterator[None]:
    HttpxPluginBase.set_browser_fetcher(None)
    yield
    HttpxPluginBase.set_browser_fetcher(None)


async def _plugin_with_client(client: httpx.AsyncClient) -> _Plugin:
    plugin = _Plugin()
    plugin._client = client
    return plugin


class TestResolveRedirect:
    @respx.mock
    async def test_returns_offsite_location(self) -> None:
        respx.get("https://cf.example/external/abc").respond(
            302, headers={"Location": "https://filecrypt.cc/Container/x.html"}
        )

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            target = await plugin._resolve_redirect("https://cf.example/external/abc")

        assert target == "https://filecrypt.cc/Container/x.html"

    @respx.mock
    async def test_follows_same_host_hops(self) -> None:
        respx.get("https://cf.example/external/abc").respond(
            302, headers={"Location": "/go/abc"}
        )
        respx.get("https://cf.example/go/abc").respond(
            301, headers={"Location": "https://rapidgator.net/file/1"}
        )

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            target = await plugin._resolve_redirect("https://cf.example/external/abc")

        assert target == "https://rapidgator.net/file/1"

    @respx.mock
    async def test_challenge_uses_browser(self) -> None:
        respx.get("https://cf.example/external/abc").respond(403, text=_CF_CHALLENGE)
        fetcher = AsyncMock()
        fetcher.last_solve = MagicMock(return_value=None)
        fetcher.resolve_redirect = AsyncMock(
            return_value=Redirect("https://filecrypt.cc/Container/y.html", passed=True)
        )
        HttpxPluginBase.set_browser_fetcher(fetcher)

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            target = await plugin._resolve_redirect("https://cf.example/external/abc")

        assert target == "https://filecrypt.cc/Container/y.html"
        fetcher.resolve_redirect.assert_awaited_once()
        assert fetcher.resolve_redirect.await_args.args[0] == (
            "https://cf.example/external/abc"
        )

    @respx.mock
    async def test_no_redirect_returns_none(self) -> None:
        respx.get("https://cf.example/external/abc").respond(200, text="page")

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            assert (
                await plugin._resolve_redirect("https://cf.example/external/abc")
                is None
            )


class TestCloudflareHostMemo:
    """After one challenge, the host goes straight to the browser.

    The doomed httpx request would otherwise count against the site's rate
    limit (filmfans answers bursts with 429).
    """

    @respx.mock
    async def test_second_request_skips_httpx(self) -> None:
        route = respx.get(url__startswith="https://cf.example/").respond(
            403, text=_CF_CHALLENGE
        )
        fetcher = AsyncMock()
        fetcher.last_solve = MagicMock(return_value=None)
        fetcher.fetch_text = AsyncMock(return_value="<html>ok</html>")
        HttpxPluginBase.set_browser_fetcher(fetcher)

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            await plugin._fetch_text("https://cf.example/a")
            await plugin._fetch_text("https://cf.example/b", params={"q": "x"})

        assert route.call_count == 1
        urls = [c.args[0] for c in fetcher.fetch_text.await_args_list]
        assert urls == ["https://cf.example/a", "https://cf.example/b?q=x"]

    @respx.mock
    async def test_memo_also_covers_redirects(self) -> None:
        route = respx.get(url__startswith="https://cf.example/").respond(
            403, text=_CF_CHALLENGE
        )
        fetcher = AsyncMock()
        fetcher.last_solve = MagicMock(return_value=None)
        fetcher.fetch_text = AsyncMock(return_value="<html>ok</html>")
        fetcher.resolve_redirect = AsyncMock(
            return_value=Redirect("https://filecrypt.cc/c", passed=True)
        )
        HttpxPluginBase.set_browser_fetcher(fetcher)

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            await plugin._fetch_text("https://cf.example/a")
            target = await plugin._resolve_redirect("https://cf.example/external/x")

        assert target == "https://filecrypt.cc/c"
        assert route.call_count == 1

    @respx.mock
    async def test_memo_expires(self, monkeypatch: pytest.MonkeyPatch) -> None:
        route = respx.get(url__startswith="https://cf.example/").respond(
            403, text=_CF_CHALLENGE
        )
        fetcher = AsyncMock()
        fetcher.last_solve = MagicMock(return_value=None)
        fetcher.fetch_text = AsyncMock(return_value="<html>ok</html>")
        HttpxPluginBase.set_browser_fetcher(fetcher)
        clock = {"now": 1000.0}
        monkeypatch.setattr(
            "scavengarr.infrastructure.plugins.httpx_base.time.monotonic",
            lambda: clock["now"],
        )

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            await plugin._fetch_text("https://cf.example/a")
            clock["now"] += 31 * 60
            await plugin._fetch_text("https://cf.example/b")

        assert route.call_count == 2


class TestResolveOwnLinks:
    async def test_resolves_own_host_and_keeps_others(self) -> None:
        plugin = _Plugin()

        async def _resolve(
            url: str, *, context: str = "", referer: str = ""
        ) -> str | None:
            return {
                "https://cf.example/external/a": "https://filecrypt.cc/Container/a",
            }.get(url)

        plugin._resolve_redirect = _resolve  # type: ignore[method-assign]
        links = [
            {"hoster": "rapidgator", "link": "https://cf.example/external/a"},
            {"hoster": "ddownload", "link": "https://cf.example/external/dead"},
            {"hoster": "nitroflare", "link": "https://nitroflare.com/view/x"},
        ]

        resolved = await plugin._resolve_own_links(links)

        assert resolved == [
            {"hoster": "rapidgator", "link": "https://filecrypt.cc/Container/a"},
            {"hoster": "nitroflare", "link": "https://nitroflare.com/view/x"},
        ]


class TestParseJsonText:
    def test_valid_object(self) -> None:
        assert _Plugin()._parse_json_text('{"a": 1}') == {"a": 1}

    @pytest.mark.parametrize("body", [None, "not json", "[1, 2]"])
    def test_invalid_returns_none(self, body: str | None) -> None:
        assert _Plugin()._parse_json_text(body) is None


class TestFetchText:
    @respx.mock
    async def test_returns_body_on_success(self) -> None:
        respx.get("https://cf.example/page").respond(200, text="<html>ok</html>")
        fetcher = AsyncMock()
        fetcher.last_solve = MagicMock(return_value=None)
        HttpxPluginBase.set_browser_fetcher(fetcher)

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            text = await plugin._fetch_text("https://cf.example/page")

        assert text == "<html>ok</html>"
        fetcher.fetch_text.assert_not_awaited()

    @respx.mock
    async def test_passes_query_params(self) -> None:
        route = respx.get("https://cf.example/api", params={"q": "iron man"}).respond(
            200, text="{}"
        )

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            text = await plugin._fetch_text(
                "https://cf.example/api", params={"q": "iron man"}
            )

        assert text == "{}"
        assert route.called

    @respx.mock
    async def test_sends_extra_headers(self) -> None:
        """An API that wants e.g. JSON and a CSRF token gets them."""
        route = respx.get("https://cf.example/api").respond(200, text="{}")

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            await plugin._fetch_text(
                "https://cf.example/api", headers={"Accept": "application/json"}
            )

        assert route.calls.last.request.headers["accept"] == "application/json"

    @respx.mock
    async def test_cloudflare_challenge_falls_back_to_browser(self) -> None:
        respx.get("https://cf.example/api").respond(403, text=_CF_CHALLENGE)
        fetcher = AsyncMock()
        fetcher.last_solve = MagicMock(return_value=None)
        fetcher.fetch_text = AsyncMock(return_value='{"result": [1]}')
        HttpxPluginBase.set_browser_fetcher(fetcher)

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            text = await plugin._fetch_text("https://cf.example/api", params={"q": "x"})

        assert text == '{"result": [1]}'
        url = fetcher.fetch_text.await_args.args[0]
        assert url == "https://cf.example/api?q=x"  # query string preserved

    @respx.mock
    async def test_browser_fallback_gets_the_extra_headers(self) -> None:
        """An API that needs a header (moflix: X-XSRF-TOKEN) gets it in the
        browser too, not only in the httpx request."""
        respx.get("https://cf.example/api").respond(403, text=_CF_CHALLENGE)
        fetcher = AsyncMock()
        fetcher.last_solve = MagicMock(return_value=None)
        fetcher.fetch_text = AsyncMock(return_value="{}")
        HttpxPluginBase.set_browser_fetcher(fetcher)

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            await plugin._fetch_text(
                "https://cf.example/api",
                headers={"X-XSRF-TOKEN": "abc", "Referer": "https://cf.example/"},
            )

        headers = fetcher.fetch_text.await_args.kwargs["headers"]
        assert headers == {
            "X-XSRF-TOKEN": "abc",
            "Referer": "https://cf.example/",
        }

    @respx.mock
    async def test_challenge_without_fetcher_returns_none(self) -> None:
        respx.get("https://cf.example/page").respond(403, text=_CF_CHALLENGE)

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            assert await plugin._fetch_text("https://cf.example/page") is None

    @respx.mock
    async def test_error_logs_the_challenge_kind(self) -> None:
        respx.get("https://cf.example/page").respond(
            403, text="<title>DDoS-Guard</title>", headers={"server": "ddos-guard"}
        )

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            with structlog.testing.capture_logs() as logs:
                assert await plugin._fetch_text("https://cf.example/page") is None

        errors = [e for e in logs if e["event"] == "cf-test_http_error"]
        assert errors[0]["challenge"] == "ddos_guard"

    @respx.mock
    async def test_plain_error_does_not_use_browser(self) -> None:
        respx.get("https://cf.example/missing").respond(404, text="not found")
        fetcher = AsyncMock()
        fetcher.last_solve = MagicMock(return_value=None)
        HttpxPluginBase.set_browser_fetcher(fetcher)

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            assert await plugin._fetch_text("https://cf.example/missing") is None

        fetcher.fetch_text.assert_not_awaited()

    @respx.mock
    async def test_network_error_returns_none(self) -> None:
        respx.get("https://cf.example/page").mock(side_effect=httpx.ConnectError("x"))

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            assert await plugin._fetch_text("https://cf.example/page") is None

    @respx.mock
    async def test_browser_failure_returns_none(self) -> None:
        respx.get("https://cf.example/page").respond(403, text=_CF_CHALLENGE)
        fetcher = AsyncMock()
        fetcher.last_solve = MagicMock(return_value=None)
        fetcher.fetch_text = AsyncMock(return_value=None)
        HttpxPluginBase.set_browser_fetcher(fetcher)

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            assert await plugin._fetch_text("https://cf.example/page") is None


_SESSION = BrowserSession(cookies={"cf_clearance": "abc"}, user_agent="BrowserUA/1.0")


def _solving_fetcher(session: BrowserSession | None = _SESSION) -> AsyncMock:
    fetcher = AsyncMock()
    fetcher.last_solve = MagicMock(return_value=None)
    fetcher.fetch_text = AsyncMock(return_value="<html>solved</html>")
    fetcher.session = AsyncMock(return_value=session)
    return fetcher


class TestBrowserSessionReuse:
    """After the browser passed a challenge, httpx goes on with its session.

    Every page through the browser costs seconds (on the production host too many
    for a Stremio request); the site's cookies and the browser's User-Agent
    pass the same check through httpx (measured 2026-10-04 from a VPN IP).
    """

    @respx.mock
    async def test_next_request_uses_the_browser_session(self) -> None:
        respx.get("https://cf.example/a").respond(403, text=_CF_CHALLENGE)
        route_b = respx.get("https://cf.example/b").respond(200, text="<html>b</html>")
        fetcher = _solving_fetcher()
        HttpxPluginBase.set_browser_fetcher(fetcher)

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            first = await plugin._fetch_text("https://cf.example/a")
            second = await plugin._fetch_text("https://cf.example/b")

        assert (first, second) == ("<html>solved</html>", "<html>b</html>")
        sent = route_b.calls.last.request
        assert sent.headers["cookie"] == "cf_clearance=abc"
        assert sent.headers["user-agent"] == "BrowserUA/1.0"
        fetcher.fetch_text.assert_awaited_once()
        fetcher.session.assert_awaited_once_with("https://cf.example/a")

    @respx.mock
    async def test_redirects_use_the_browser_session(self) -> None:
        respx.get("https://cf.example/a").respond(403, text=_CF_CHALLENGE)
        route = respx.get("https://cf.example/external/x").respond(
            302, headers={"Location": "https://filecrypt.cc/c"}
        )
        HttpxPluginBase.set_browser_fetcher(_solving_fetcher())

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            await plugin._fetch_text("https://cf.example/a")
            target = await plugin._resolve_redirect("https://cf.example/external/x")

        assert target == "https://filecrypt.cc/c"
        assert route.calls.last.request.headers["user-agent"] == "BrowserUA/1.0"

    @respx.mock
    async def test_posts_use_the_browser_session(self) -> None:
        """megakino, streamcloud and streamkiste POST their searches to the
        host whose pages they load: the clearance cookie needs the browser's
        User-Agent there too."""
        respx.get("https://cf.example/a").respond(403, text=_CF_CHALLENGE)
        route = respx.post("https://cf.example/search").respond(200, text="ok")
        HttpxPluginBase.set_browser_fetcher(_solving_fetcher())

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            await plugin._fetch_text("https://cf.example/a")
            resp = await plugin._safe_fetch(
                "https://cf.example/search", method="POST", data={"story": "x"}
            )

        assert resp is not None
        sent = route.calls.last.request
        assert sent.headers["user-agent"] == "BrowserUA/1.0"
        assert sent.headers["cookie"] == "cf_clearance=abc"

    @respx.mock
    async def test_rejected_session_sends_the_host_to_the_browser(self) -> None:
        """A challenge despite a fresh session: the site binds it to the browser."""
        route = respx.get(url__startswith="https://cf.example/").respond(
            403, text=_CF_CHALLENGE
        )
        fetcher = _solving_fetcher()
        HttpxPluginBase.set_browser_fetcher(fetcher)

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            with structlog.testing.capture_logs() as logs:
                await plugin._fetch_text("https://cf.example/a")
                await plugin._fetch_text("https://cf.example/b")
                await plugin._fetch_text("https://cf.example/c")

        assert route.call_count == 2  # /c went straight to the browser
        assert fetcher.fetch_text.await_count == 3
        assert any(e["event"] == "cf-test_browser_session_rejected" for e in logs)

    @respx.mock
    async def test_expired_session_is_solved_again(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        route = respx.get(url__startswith="https://cf.example/").respond(
            403, text=_CF_CHALLENGE
        )
        fetcher = _solving_fetcher()
        HttpxPluginBase.set_browser_fetcher(fetcher)
        clock = {"now": 1000.0}
        monkeypatch.setattr(
            "scavengarr.infrastructure.plugins.httpx_base.time.monotonic",
            lambda: clock["now"],
        )

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            await plugin._fetch_text("https://cf.example/a")
            clock["now"] += 20 * 60  # the clearance ran out meanwhile
            await plugin._fetch_text("https://cf.example/b")

        assert route.call_count == 2
        assert fetcher.session.await_count == 2  # solved and adopted again

    @respx.mock
    async def test_solve_outlives_a_cut_request(self) -> None:
        """A request cut by its Stremio deadline does not abort the browser's
        solve: the next request gets the session (a solve takes seconds, on
        the production host up to 20 s under load)."""
        respx.get("https://cf.example/a").respond(403, text=_CF_CHALLENGE)
        route_b = respx.get("https://cf.example/b").respond(200, text="<html>b</html>")
        started, release = asyncio.Event(), asyncio.Event()

        async def _slow_solve(
            url: str,
            *,
            timeout: float,
            headers: object = None,
            fast_click: bool = False,
        ) -> str:
            started.set()
            await release.wait()
            return "<html>solved</html>"

        fetcher = _solving_fetcher()
        fetcher.fetch_text = AsyncMock(side_effect=_slow_solve)
        HttpxPluginBase.set_browser_fetcher(fetcher)

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            cut = asyncio.create_task(plugin._fetch_text("https://cf.example/a"))
            await started.wait()
            cut.cancel()
            release.set()
            await asyncio.gather(*HttpxPluginBase._background_solves)
            second = await plugin._fetch_text("https://cf.example/b")

        assert cut.cancelled()
        assert second == "<html>b</html>"
        assert route_b.calls.last.request.headers["cookie"] == "cf_clearance=abc"

    @respx.mock
    async def test_failed_background_solve_is_logged(self) -> None:
        respx.get("https://cf.example/a").respond(403, text=_CF_CHALLENGE)
        started, release = asyncio.Event(), asyncio.Event()

        async def _broken_solve(
            url: str,
            *,
            timeout: float,
            headers: object = None,
            fast_click: bool = False,
        ) -> str:
            started.set()
            await release.wait()
            raise RuntimeError("browser gone")

        fetcher = _solving_fetcher()
        fetcher.fetch_text = AsyncMock(side_effect=_broken_solve)
        HttpxPluginBase.set_browser_fetcher(fetcher)

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            cut = asyncio.create_task(plugin._fetch_text("https://cf.example/a"))
            await started.wait()
            cut.cancel()
            with structlog.testing.capture_logs() as logs:
                release.set()
                await asyncio.gather(
                    *HttpxPluginBase._background_solves, return_exceptions=True
                )

        assert any(e["event"] == "cf-test_browser_solve_failed" for e in logs)

    @respx.mock
    async def test_without_a_session_the_host_stays_in_the_browser(self) -> None:
        route = respx.get(url__startswith="https://cf.example/").respond(
            403, text=_CF_CHALLENGE
        )
        HttpxPluginBase.set_browser_fetcher(_solving_fetcher(session=None))

        async with httpx.AsyncClient() as client:
            plugin = await _plugin_with_client(client)
            await plugin._fetch_text("https://cf.example/a")
            await plugin._fetch_text("https://cf.example/b")

        assert route.call_count == 1


class TestUseBrowserSession:
    """A browser session that passed a site's gate is reused by httpx."""

    async def test_replaces_the_sites_cookies(self) -> None:
        async with httpx.AsyncClient() as client:
            client.cookies.set("laravel_session", "httpx", domain="cf.example")
            client.cookies.set("__ddg1_", "old", domain=".cf.example")
            client.cookies.set("other", "keep", domain="other.example")
            plugin = await _plugin_with_client(client)

            await plugin._use_browser_session(
                "https://cf.example/serie/x", {"laravel_session": "browser"}
            )

            sent = client.build_request("GET", "https://cf.example/r?t=1")
            assert sent.headers["cookie"] == "laravel_session=browser"
            other = client.build_request("GET", "https://other.example/")
            assert other.headers["cookie"] == "other=keep"
