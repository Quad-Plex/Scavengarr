"""Tests for the s.to (SerienStream) Python plugin (httpx-based)."""

from __future__ import annotations

import asyncio
import importlib.util
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import respx
import structlog.testing

from scavengarr.domain.entities.stremio import EpisodeRef
from scavengarr.domain.plugins.base import PluginUnreachableError
from scavengarr.domain.ports.browser_fetcher import ClickThrough

_PLUGIN_PATH = Path(__file__).resolve().parents[3] / "plugins" / "sto.py"


def _load_module() -> ModuleType:
    """Load sto.py plugin via importlib (same as plugin loader)."""
    spec = importlib.util.spec_from_file_location("sto_plugin", str(_PLUGIN_PATH))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Load once at module level for parser tests
_mod = _load_module()
_StoPlugin = _mod.StoPlugin
_SearchSeriesParser = _mod._SearchSeriesParser
_SeriesDetailParser = _mod._SeriesDetailParser
_EpisodeHosterParser = _mod._EpisodeHosterParser
_DOMAINS = _StoPlugin._domains
_GENRE_CATEGORY_MAP = _mod._GENRE_CATEGORY_MAP
_genre_to_torznab = _mod._genre_to_torznab
_determine_category = _mod._determine_category
_relevant_series = _mod._relevant_series
_GATE_RETRY_S = _mod._GATE_RETRY_S


def _make_plugin() -> object:
    """Create StoPlugin instance."""
    return _StoPlugin()


def _mock_response(
    text: str = "",
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> MagicMock:
    """Create a mock httpx.Response."""
    resp = MagicMock(spec=httpx.Response, history=[])
    resp.status_code = status_code
    resp.text = text
    resp.headers = headers or {}
    resp.is_redirect = status_code in (301, 302, 303, 307, 308)
    resp.raise_for_status = MagicMock()
    if status_code >= 400:
        resp.raise_for_status.side_effect = httpx.HTTPStatusError(
            "error", request=MagicMock(), response=resp
        )
    return resp


# ---------------------------------------------------------------------------
# Sample HTML fixtures
# ---------------------------------------------------------------------------

_SERIES_CARD_2026 = """\
<div class="col-6 col-md-4 col-lg-2">
  <a href="/serie/{slug}" class="text-decoration-none">
    <div class="card cover-card h-100 border-0 shadow-sm">
      <a href="/serie/{slug}" class="d-block show-cover">
        <picture><img src="/media/images/channel/desktop/{slug}.jpg"
             alt="{title}" class="img-fluid w-100"></picture>
      </a>
      <div class="card-body py-2 p-1">
        <h6 class="show-title mb-0 small" title="{title}">{title}</h6>
      </div>
    </div>
  </a>
</div>
"""

_EPISODE_HITS_2026 = """\
<h2 class="search-section__title fw-bold">Episoden</h2>
<div class="search-section search-section--episodes">
<ul class="p-0 list-unstyled">
<li class="mb-4">
  <a href="/serie/it-s-always-sunny-in-philadelphia">
    <h6 class="small">
      It&#039;s Always Sunny in Philadelphia
      <span class="text-primary float-end">S18 · E9</span>
    </h6>
    <p class="title underline-styled mb-1">A Dark Day for Baseball</p>
  </a>
</li>
</ul>
</div>
"""


def _search_page(*cards: tuple[str, str]) -> str:
    """Search page in the live layout: series cards, then episode hits,
    the whole results block rendered twice (two layouts)."""
    results = (
        '<div class="results-group" data-group="all">\n'
        '<h2 class="h4 text-white mb-3 fw-bold">Serien</h2>\n'
        '<div class="row g-3">\n'
        + "".join(_SERIES_CARD_2026.format(slug=s, title=t) for s, t in cards)
        + "</div>\n"
        + _EPISODE_HITS_2026
        + "</div>\n"
    )
    return f"<html><body>{results}{results}</body></html>"


_SEARCH_HTML = _search_page(("stranger-things", "Stranger Things"), ("dark", "Dark"))
_SEARCH_HTML_2026 = _search_page(("dark-greece", "Dark Greece"), ("dark", "Dark"))

_SERIES_DETAIL_HTML = """\
<html><body>
<h1>Stranger Things</h1>
<div class="info">
  <strong>Genre:</strong>
  <a href="/genre/drama">Drama</a>,
  <a href="/genre/science-fiction">Science Fiction</a>,
  <a href="/genre/horror">Horror</a>
</div>
<ul class="nav">
  <a href="/serie/stranger-things/staffel-1">Staffel 1</a>
  <a href="/serie/stranger-things/staffel-2">Staffel 2</a>
  <a href="/serie/stranger-things/staffel-3">Staffel 3</a>
  <a href="/serie/stranger-things/staffel-4">Staffel 4</a>
</ul>
<table>
  <tr>
    <th>1</th>
    <td>
      <strong>Die Verschwundene</strong>
      <div>The Vanishing of Will Byers</div>
    </td>
    <td><img alt="VOE"><img alt="Vidoza"></td>
    <td><img src="/flag-de.png" alt="flag"></td>
  </tr>
  <tr>
    <th>2</th>
    <td>
      <strong>Die Verrückte auf der Maple Street</strong>
    </td>
    <td><img alt="VOE"></td>
    <td><img src="/flag-de.png" alt="flag"></td>
  </tr>
</table>
</body></html>
"""

_EPISODE_HTML = """\
<html><body>
<h2>Stranger Things - Staffel 1 Episode 1</h2>
<h5>Deutsch</h5>
<button class="link-box btn btn-dark w-100 text-start gap-2"
        data-play-url="/r?t=abc123"
        data-provider-name="VOE"
        data-language-label="Deutsch"
        data-language-id="1"
        data-link-id="1001">
  <span>VOE</span>
</button>
<button class="link-box btn btn-dark w-100 text-start gap-2"
        data-play-url="/r?t=def456"
        data-provider-name="Vidoza"
        data-language-label="Deutsch"
        data-language-id="1"
        data-link-id="1002">
  <span>Vidoza</span>
</button>
<h5>Englisch</h5>
<button class="link-box btn btn-dark w-100 text-start gap-2"
        data-play-url="/r?t=ghi789"
        data-provider-name="VOE"
        data-language-label="Englisch"
        data-language-id="2"
        data-link-id="1003">
  <span>VOE</span>
</button>
</body></html>
"""

_EMPTY_SEARCH_HTML = """\
<html><body>
<h2>Serien</h2>
<div class="row g-3">
  <p>Keine Ergebnisse gefunden.</p>
</div>
</body></html>
"""


# ---------------------------------------------------------------------------
# Plugin attributes
# ---------------------------------------------------------------------------


class TestPluginAttributes:
    def test_name_attribute(self) -> None:
        plugin = _make_plugin()
        assert plugin.name == "sto"

    def test_version_attribute(self) -> None:
        plugin = _make_plugin()
        assert plugin.version == "1.0.0"

    def test_mode_attribute(self) -> None:
        plugin = _make_plugin()
        assert plugin.mode == "httpx"

    def test_domains_list(self) -> None:
        # s.to is gone (NXDOMAIN, dead in JDownloader's SerienStreamTo);
        # serienstream.cx is on the site's own list, serien.domains (row 74)
        assert _DOMAINS == ["serienstream.to", "serienstream.cx", "186.2.175.5"]


# ---------------------------------------------------------------------------
# Domain verification
# ---------------------------------------------------------------------------


class TestDomainVerification:
    @pytest.mark.asyncio
    async def test_first_domain_reachable(self) -> None:
        plugin = _make_plugin()

        head_resp = MagicMock()
        head_resp.status_code = 200
        head_resp.url = httpx.URL("https://serienstream.to/")

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.head = AsyncMock(return_value=head_resp)
        plugin._client = mock_client

        await plugin._verify_domain()

        assert plugin._domain_verified is True
        assert "serienstream.to" in plugin.base_url

    @pytest.mark.asyncio
    async def test_fallback_to_second_domain(self) -> None:
        plugin = _make_plugin()

        fail_resp = MagicMock()
        fail_resp.status_code = 503

        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.url = httpx.URL("https://serienstream.cx/")

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.head = AsyncMock(side_effect=[fail_resp, ok_resp])
        plugin._client = mock_client

        await plugin._verify_domain()

        assert plugin._domain_verified is True
        assert "serienstream.cx" in plugin.base_url

    @pytest.mark.asyncio
    async def test_the_address_comes_after_the_names(self) -> None:
        plugin = _make_plugin()

        fail_resp = MagicMock()
        fail_resp.status_code = 503

        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.url = httpx.URL("https://186.2.175.5/")

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.head = AsyncMock(side_effect=[fail_resp, fail_resp, ok_resp])
        plugin._client = mock_client

        await plugin._verify_domain()

        assert "186.2.175.5" in plugin.base_url

    @pytest.mark.asyncio
    async def test_all_domains_fail(self) -> None:
        plugin = _make_plugin()

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.head = AsyncMock(side_effect=httpx.ConnectError("timeout"))
        plugin._client = mock_client

        with pytest.raises(PluginUnreachableError):
            await plugin._verify_domain()

        assert plugin._domain_verified is False

    @pytest.mark.asyncio
    async def test_skips_if_already_verified(self) -> None:
        plugin = _make_plugin()
        plugin._domain_verified = True
        plugin.base_url = "https://custom.domain"

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        plugin._client = mock_client

        await plugin._verify_domain()

        mock_client.head.assert_not_called()
        assert plugin.base_url == "https://custom.domain"


# ---------------------------------------------------------------------------
# _SearchSeriesParser
# ---------------------------------------------------------------------------


class TestSearchSeriesParser:
    def test_parses_the_current_series_cards(self) -> None:
        # Live markup (2026-10-01): a card nests one /serie/ anchor in
        # another, the title follows the inner one; the page renders its
        # results twice (two layouts). The parser found no card at all and
        # took the episode hits below ("Dark" -> It's Always Sunny ...)
        parser = _SearchSeriesParser("https://serienstream.to")
        parser.feed(_SEARCH_HTML_2026)

        assert [(r["title"], r["slug"]) for r in parser.results] == [
            ("Dark Greece", "dark-greece"),
            ("Dark", "dark"),
        ]
        assert parser.results[1]["url"] == "https://serienstream.to/serie/dark"

    def test_parses_series_results(self) -> None:
        parser = _SearchSeriesParser("https://s.to")
        parser.feed(_SEARCH_HTML)

        series = parser.results
        assert len(series) == 2

        assert series[0]["title"] == "Stranger Things"
        assert series[0]["slug"] == "stranger-things"
        assert "s.to/serie/stranger-things" in series[0]["url"]

        assert series[1]["title"] == "Dark"
        assert series[1]["slug"] == "dark"

    def test_empty_search(self) -> None:
        parser = _SearchSeriesParser("https://s.to")
        parser.feed(_EMPTY_SEARCH_HTML)

        assert len(parser.results) == 0

    def test_no_html(self) -> None:
        parser = _SearchSeriesParser("https://s.to")
        parser.feed("")

        assert len(parser.results) == 0

    def test_base_url_in_results(self) -> None:
        parser = _SearchSeriesParser("https://serienstream.to")
        parser.feed(_SEARCH_HTML)

        for r in parser.results:
            assert r["url"].startswith("https://serienstream.to/")


# ---------------------------------------------------------------------------
# _SeriesDetailParser
# ---------------------------------------------------------------------------


class TestSeriesDetailParser:
    def test_parses_title(self) -> None:
        parser = _SeriesDetailParser("https://s.to")
        parser.feed(_SERIES_DETAIL_HTML)

        assert parser.title == "Stranger Things"

    def test_parses_genres(self) -> None:
        parser = _SeriesDetailParser("https://s.to")
        parser.feed(_SERIES_DETAIL_HTML)

        assert "Drama" in parser.genres
        assert "Science Fiction" in parser.genres
        assert "Horror" in parser.genres

    def test_parses_seasons(self) -> None:
        parser = _SeriesDetailParser("https://s.to")
        parser.feed(_SERIES_DETAIL_HTML)

        assert parser.seasons == [1, 2, 3, 4]

    def test_parses_episodes(self) -> None:
        parser = _SeriesDetailParser("https://s.to")
        parser.feed(_SERIES_DETAIL_HTML)

        assert len(parser.episodes) == 2

        ep1 = parser.episodes[0]
        assert ep1["number"] == "1"
        assert ep1["de_title"] == "Die Verschwundene"
        assert "VOE" in ep1["hosters"]
        assert "Vidoza" in ep1["hosters"]

        ep2 = parser.episodes[1]
        assert ep2["number"] == "2"
        assert "Die Verrückte" in ep2["de_title"]

    def test_empty_html(self) -> None:
        parser = _SeriesDetailParser("https://s.to")
        parser.feed("<html><body></body></html>")

        assert parser.title == ""
        assert parser.genres == []
        assert parser.seasons == []
        assert parser.episodes == []


# ---------------------------------------------------------------------------
# _EpisodeHosterParser
# ---------------------------------------------------------------------------


class TestEpisodeHosterParser:
    def test_parses_hoster_buttons(self) -> None:
        parser = _EpisodeHosterParser()
        parser.feed(_EPISODE_HTML)

        assert len(parser.hosters) == 3

        voe_de = parser.hosters[0]
        assert voe_de["play_url"] == "/r?t=abc123"
        assert voe_de["provider"] == "VOE"
        assert voe_de["language"] == "Deutsch"

        vidoza = parser.hosters[1]
        assert vidoza["play_url"] == "/r?t=def456"
        assert vidoza["provider"] == "Vidoza"
        assert vidoza["language"] == "Deutsch"

        voe_en = parser.hosters[2]
        assert voe_en["play_url"] == "/r?t=ghi789"
        assert voe_en["provider"] == "VOE"
        assert voe_en["language"] == "Englisch"

    def test_skips_the_link_to_the_official_provider(self) -> None:
        # "Anbieter" links to the streaming service that owns the series
        # (no embed; its link-out answered 410 for Breaking Bad), no hoster
        html = """\
<button class="link-box" data-link-id="1" data-play-url="/r?t=voe"
        data-auto-embed="1" data-provider-name="VOE"
        data-language-label="Englisch" data-language-id="2">VOE</button>
<button class="link-box" data-link-id="2" data-play-url="/r?t=official"
        data-auto-embed="0" data-provider-name="Provider"
        data-language-label="Englisch" data-language-id="2">
  <span class="text-white ms-1">Anbieter</span>
</button>
"""
        parser = _EpisodeHosterParser()
        parser.feed(html)

        assert [h["provider"] for h in parser.hosters] == ["VOE"]

    def test_empty_html(self) -> None:
        parser = _EpisodeHosterParser()
        parser.feed("<html><body></body></html>")

        assert len(parser.hosters) == 0

    def test_buttons_without_data_attrs(self) -> None:
        html = '<button class="btn">Click me</button>'
        parser = _EpisodeHosterParser()
        parser.feed(html)

        assert len(parser.hosters) == 0


# ---------------------------------------------------------------------------
# Genre → Torznab category mapping
# ---------------------------------------------------------------------------


class TestCategoryMapping:
    """Genres only tell anime and documentaries apart; they used to be mapped
    to quality subcategories (drama 5030 TV/SD, horror 5040 TV/HD)."""

    def test_anime_mapping(self) -> None:
        assert _genre_to_torznab("Anime") == 5070
        assert _genre_to_torznab("anime") == 5070

    def test_documentary_mapping(self) -> None:
        assert _genre_to_torznab("Dokumentation") == 5080

    def test_other_genres_are_tv(self) -> None:
        for genre in ("Drama", "Horror", "Science Fiction", "Fantasy", "Krimi"):
            assert _genre_to_torznab(genre) == 5000, genre


# ---------------------------------------------------------------------------
# _determine_category
# ---------------------------------------------------------------------------


class TestDetermineCategory:
    def test_from_genres(self) -> None:
        assert _determine_category(["Drama", "Anime"]) == 5070
        assert _determine_category(["Dokumentation"]) == 5080
        assert _determine_category(["Horror", "Drama"]) == 5000
        assert _determine_category([]) == 5000


# ---------------------------------------------------------------------------
# Hoster URL resolution
# ---------------------------------------------------------------------------


class TestHosterResolution:
    @pytest.mark.asyncio
    async def test_resolves_redirect(self) -> None:
        plugin = _make_plugin()

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(
            return_value=_mock_response(
                status_code=302, headers={"location": "https://voe.sx/e/abc123"}
            )
        )
        plugin._client = mock_client
        plugin.base_url = "https://s.to"

        result = await plugin._resolve_hoster_url(
            "/r?t=token123", referer="https://s.to/serie/x/staffel-1/episode-2"
        )

        assert result == "https://voe.sx/e/abc123"
        assert mock_client.get.await_args.kwargs["follow_redirects"] is False

    @pytest.mark.asyncio
    async def test_sends_episode_page_as_referer(self) -> None:
        # Without Referer (or session cookie) s.to answers /r?t= with a page
        # that only works inside its player iframe, not with the redirect
        plugin = _make_plugin()
        episode = "https://s.to/serie/x/staffel-1/episode-2"

        async def _get(url: str, **kw: object) -> object:
            headers = kw.get("headers") or {}
            if headers.get("Referer") == episode:  # type: ignore[union-attr]
                return _mock_response(
                    status_code=302, headers={"location": "https://voe.sx/e/abc"}
                )
            return _mock_response(text="<script>window.parent.postMessage</script>")

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(side_effect=_get)
        plugin._client = mock_client
        plugin.base_url = "https://s.to"

        result = await plugin._resolve_hoster_url("/r?t=token123", referer=episode)

        assert result == "https://voe.sx/e/abc"

    @pytest.mark.asyncio
    async def test_returns_original_on_failure(self) -> None:
        plugin = _make_plugin()

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(side_effect=httpx.ConnectError("fail"))
        plugin._client = mock_client
        plugin.base_url = "https://s.to"

        result = await plugin._resolve_hoster_url("/r?t=token123", referer="")

        assert result == "https://s.to/r?t=token123"

    @pytest.mark.asyncio
    async def test_returns_original_when_no_location(self) -> None:
        plugin = _make_plugin()

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(return_value=_mock_response(text="<html></html>"))
        plugin._client = mock_client
        plugin.base_url = "https://s.to"

        result = await plugin._resolve_hoster_url("/r?t=token123", referer="")

        assert result == "https://s.to/r?t=token123"


# ---------------------------------------------------------------------------
# search() integration
# ---------------------------------------------------------------------------


def _routed_client(active: dict[str, int] | None = None) -> AsyncMock:
    """Mock client answering by URL (the plugin fetches in parallel)."""

    async def _get(url: str, **kw: object) -> object:
        url = str(url)
        if "/r?t=" in url:
            referer = (kw.get("headers") or {}).get("Referer", "")  # type: ignore[union-attr]
            if "/episode-" not in referer:
                # s.to only redirects link-outs opened from their episode page
                return _mock_response(text="<script>window.parent</script>")
            if active is not None:
                active["now"] += 1
                active["peak"] = max(active["peak"], active["now"])
                await asyncio.sleep(0.01)
                active["now"] -= 1
            return _mock_response(
                status_code=302, headers={"location": "https://voe.sx/e/resolved"}
            )
        if "/suche" in url:
            params = kw.get("params") or {}
            first = int(params.get("page", 1)) == 1  # type: ignore[union-attr]
            return _mock_response(text=_SEARCH_HTML if first else _EMPTY_SEARCH_HTML)
        if "/episode-" in url:
            return _mock_response(text=_EPISODE_HTML)
        if url.rstrip("/").endswith("/serie/stranger-things") or "/staffel-" in url:
            return _mock_response(text=_SERIES_DETAIL_HTML)
        return _mock_response(text="<html><body></body></html>")

    client = AsyncMock(spec=httpx.AsyncClient)
    client.get = AsyncMock(side_effect=_get)
    return client


class TestSeasonsAndParallelism:
    @pytest.mark.asyncio
    async def test_no_season_covers_all_seasons(self) -> None:
        """A full-series search must not stop after the first season."""
        plugin = _make_plugin()
        plugin._domain_verified = True
        plugin.base_url = "https://s.to"
        plugin._client = _routed_client()

        results = await plugin.search("stranger things")

        # ints, as the Stremio episode filter reads them
        seasons = {r.metadata["season"] for r in results}
        assert seasons == {1, 2, 3, 4}
        assert all(isinstance(r.metadata["episode"], int) for r in results)

    @pytest.mark.asyncio
    async def test_season_scrape_resolves_hosters_in_parallel(self) -> None:
        """The hosters of one episode resolve together, not one by one."""
        plugin = _make_plugin()
        plugin.base_url = "https://s.to"
        active = {"now": 0, "peak": 0}
        plugin._client = _routed_client(active)
        detail = _SeriesDetailParser("https://s.to")
        detail.feed(_SERIES_DETAIL_HTML)
        detail.episodes = detail.episodes[:1]

        episodes = await plugin._scrape_season_episodes("stranger-things", 1, detail)

        assert len(episodes[0]["links"]) > 1
        assert active["peak"] > 1

    @pytest.mark.asyncio
    async def test_series_are_processed_in_parallel(self) -> None:
        plugin = _make_plugin()
        active = {"now": 0, "peak": 0}

        async def _process(*_args: object, **_kw: object) -> list:
            active["now"] += 1
            active["peak"] = max(active["peak"], active["now"])
            await asyncio.sleep(0.01)
            active["now"] -= 1
            return []

        plugin._ensure_client = AsyncMock()
        plugin._verify_domain = AsyncMock()
        plugin._paginate_search = AsyncMock(return_value=[{"slug": "a"}] * 3)
        plugin._fetch_all_details = AsyncMock(
            return_value=[({"slug": s}, MagicMock()) for s in "abc"]
        )
        plugin._process_series = _process

        await plugin.search("x", season=1, episode=1)

        assert active["peak"] > 1


_EPISODE_URL = "https://s.to/serie/stranger-things/staffel-1/episode-1"
_LINK_BOX = "button.link-box[data-play-url]"
_GATE_PAGE = "<script>window.parent.postMessage({type: 'frameBridge'})</script>"


def _gated_site(router: respx.MockRouter, *, trusted: str | None) -> None:
    """Episode page whose link-outs redirect only for a trusted session.

    *trusted* is the cookie that marks a session past the gate; None makes
    every link-out redirect (no gate).
    """

    def _link_out(request: httpx.Request) -> httpx.Response:
        if trusted is None or trusted in request.headers.get("cookie", ""):
            target = "https://voe.sx/e/" + request.url.params["t"]
            return httpx.Response(302, headers={"location": target})
        return httpx.Response(200, text=_GATE_PAGE)

    router.get(_EPISODE_URL).respond(200, text=_EPISODE_HTML)
    router.get(url__startswith="https://s.to/r").mock(side_effect=_link_out)


def _gate_fetcher(result: ClickThrough | None) -> AsyncMock:
    fetcher = AsyncMock()
    fetcher.last_solve = MagicMock(return_value=None)
    fetcher.click_through = AsyncMock(return_value=result)
    return fetcher


# The play links of _EPISODE_HTML's buttons (StoPlugin._play_link)
_PLAY_LINKS = tuple(
    _StoPlugin._play_link(
        _EPISODE_URL, {"link_id": link_id, "provider": provider, "language": lang}
    )
    for link_id, provider, lang in (
        ("1001", "VOE", "Deutsch"),
        ("1002", "Vidoza", "Deutsch"),
        ("1003", "VOE", "Englisch"),
    )
)


def _play_plugin(client: httpx.AsyncClient) -> Any:
    plugin: Any = _make_plugin()
    plugin._client = client
    plugin.base_url = "https://s.to"
    plugin._domain_verified = True
    return plugin


_PASSED = ClickThrough(
    url="https://voe.sx/e/abc123", cookies={"laravel_session": "passed"}
)


class TestLinkOutGate:
    """After bursts of link-outs s.to asks every new session for Turnstile;
    a session that passed it once in the browser gets redirects again."""

    @pytest.fixture(autouse=True)
    def _reset_fetcher(self) -> Iterator[None]:
        yield
        _StoPlugin.set_browser_fetcher(None)

    async def _plugin(self, client: httpx.AsyncClient) -> object:
        return _play_plugin(client)

    @respx.mock
    async def test_passes_gate_once_and_reads_the_page_again(self) -> None:
        _gated_site(respx.mock, trusted="laravel_session=passed")
        fetcher = _gate_fetcher(_PASSED)
        _StoPlugin.set_browser_fetcher(fetcher)

        async with httpx.AsyncClient() as client:
            plugin = await self._plugin(client)
            links = [{"link": await plugin.resolve_at_play(url)} for url in _PLAY_LINKS]

        assert [link["link"] for link in links] == [
            "https://voe.sx/e/abc123",
            "https://voe.sx/e/def456",
            "https://voe.sx/e/ghi789",
        ]
        fetcher.click_through.assert_awaited_once()
        assert fetcher.click_through.await_args.args == (_EPISODE_URL, _LINK_BOX)

    @respx.mock
    async def test_no_browser_when_link_outs_redirect(self) -> None:
        _gated_site(respx.mock, trusted=None)
        fetcher = _gate_fetcher(_PASSED)
        _StoPlugin.set_browser_fetcher(fetcher)

        async with httpx.AsyncClient() as client:
            plugin = await self._plugin(client)
            links = [{"link": await plugin.resolve_at_play(_PLAY_LINKS[0])}]

        assert links[0]["link"] == "https://voe.sx/e/abc123"
        fetcher.click_through.assert_not_awaited()

    @respx.mock
    async def test_failed_pass_is_not_retried_at_once(self) -> None:
        _gated_site(respx.mock, trusted="laravel_session=passed")
        fetcher = _gate_fetcher(None)
        _StoPlugin.set_browser_fetcher(fetcher)

        async with httpx.AsyncClient() as client:
            plugin = await self._plugin(client)
            first = await plugin.resolve_at_play(_PLAY_LINKS[0])
            await plugin.resolve_at_play(_PLAY_LINKS[0])

        # A gated link-out gives no hoster URL
        assert first is None
        fetcher.click_through.assert_awaited_once()

    @respx.mock
    async def test_pass_outlives_a_cancelled_search(self) -> None:
        # Stremio cuts the search at its deadline; the next request profits
        _gated_site(respx.mock, trusted="laravel_session=passed")
        release = asyncio.Event()
        started = asyncio.Event()

        async def _slow_pass(*_args: object, **_kw: object) -> ClickThrough:
            started.set()
            await release.wait()
            return _PASSED

        fetcher = AsyncMock()
        fetcher.last_solve = MagicMock(return_value=None)
        fetcher.click_through = AsyncMock(side_effect=_slow_pass)
        _StoPlugin.set_browser_fetcher(fetcher)

        async with httpx.AsyncClient() as client:
            plugin = await self._plugin(client)
            search = asyncio.create_task(plugin.resolve_at_play(_PLAY_LINKS[0]))
            await started.wait()
            search.cancel()
            release.set()
            assert await plugin._gate_task is True

            links = [{"link": await plugin.resolve_at_play(_PLAY_LINKS[0])}]

        assert links[0]["link"] == "https://voe.sx/e/abc123"
        fetcher.click_through.assert_awaited_once()


class TestRelevantSeries:
    """The site's search also lists unrelated series ("Breaking Bad" finds
    "Better Call Saul"); scraping all of them cost seconds and dozens of
    link-out requests, which made the site gate every link-out."""

    def test_keeps_series_containing_every_query_word(self) -> None:
        series = [
            {"title": "Better Call Saul"},
            {"title": "Breaking Bad"},
            {"title": "El Camino: Ein Breaking Bad Film"},
        ]
        titles = [s["title"] for s in _relevant_series(series, "Breaking Bad")]
        assert titles == ["Breaking Bad", "El Camino: Ein Breaking Bad Film"]

    def test_each_series_once(self) -> None:
        # The search page links a series from its card and its episode hits
        series = [
            {"title": "Breaking Bad", "slug": "breaking-bad"},
            {"title": "Breaking Bad", "slug": "breaking-bad"},
        ]
        assert _relevant_series(series, "Breaking Bad") == series[:1]

    def test_folds_case_accents_and_punctuation(self) -> None:
        series = [{"title": "Pokémon: Die Serie"}]
        assert _relevant_series(series, "pokemon die serie") == series

    def test_falls_back_to_the_sites_top_hits(self) -> None:
        # Other-language titles: "Money Heist" is "Haus des Geldes" there
        series = [{"title": f"Serie {i}"} for i in range(6)]
        assert _relevant_series(series, "Money Heist") == series[:3]

    def test_episode_requests_take_the_exact_series(self) -> None:
        series = [{"title": f"Dark {i}", "slug": f"d{i}"} for i in range(5)]
        series.append({"title": "Dark", "slug": "dark"})
        result = _relevant_series(series, "Dark", limit=3)
        assert [s["slug"] for s in result] == ["dark"]

    def test_episode_requests_without_exact_series(self) -> None:
        series = [{"title": f"Dark {i}", "slug": f"d{i}"} for i in range(5)]
        result = _relevant_series(series, "Dark", limit=3)
        assert [s["slug"] for s in result] == ["d0", "d1", "d2"]

    @pytest.mark.asyncio
    async def test_search_skips_unrelated_series(self) -> None:
        plugin = _make_plugin()
        plugin._domain_verified = True
        plugin.base_url = "https://s.to"
        plugin._client = _routed_client()

        await plugin.search("stranger things", season=1, episode=1)

        fetched = [str(c.args[0]) for c in plugin._client.get.await_args_list]
        assert any("/serie/stranger-things" in url for url in fetched)
        assert not any("/serie/dark" in url for url in fetched)


class TestSearch:
    @pytest.mark.asyncio
    async def test_search_returns_results(self) -> None:
        plugin = _make_plugin()
        plugin._domain_verified = True
        plugin.base_url = "https://s.to"

        # Search returns 3 links (2 series + 1 episode link with /serie/ prefix)
        # Each triggers a detail fetch; only "stranger-things" has season data.
        plugin._client = _routed_client()

        results = await plugin.search("stranger things")

        assert len(results) > 0
        for r in results:
            assert "Stranger Things" in r.title
            assert r.category >= 5000
            assert r.download_link
            assert r.download_links

    @pytest.mark.asyncio
    async def test_search_empty_results(self) -> None:
        plugin = _make_plugin()
        plugin._domain_verified = True
        plugin.base_url = "https://s.to"

        search_resp = _mock_response(text=_EMPTY_SEARCH_HTML)

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(return_value=search_resp)
        plugin._client = mock_client

        results = await plugin.search("nonexistent_show_xyz")

        assert results == []

    @pytest.mark.asyncio
    async def test_search_with_category(self) -> None:
        plugin = _make_plugin()
        plugin._domain_verified = True
        plugin.base_url = "https://s.to"

        plugin._client = _routed_client()

        # Stranger Things is no anime (it used to come back labelled 5070)
        assert await plugin.search("stranger things", category=5070) == []

        # TV/HD is not told apart: all series, labelled by their genres
        results = await plugin.search("stranger things", category=5040)
        assert results
        assert {r.category for r in results} == {5000}

    @pytest.mark.asyncio
    async def test_search_rejects_movie_category(self) -> None:
        """s.to is TV-only: movie category (2000) should return empty."""
        plugin = _make_plugin()
        plugin._domain_verified = True
        plugin.base_url = "https://s.to"

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        plugin._client = mock_client

        results = await plugin.search("batman", category=2000)

        assert results == []
        # Should never even perform a search request
        mock_client.get.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_search_no_domain_serves_is_unreachable(self) -> None:
        """The search page and the domain check both get no answer: a
        failure in the plugin record, not a search without results."""
        plugin = _make_plugin()
        plugin._domain_verified = True
        plugin.base_url = "https://s.to"

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        refused = httpx.ConnectError("refused")
        mock_client.get = AsyncMock(side_effect=refused)
        mock_client.head = AsyncMock(side_effect=refused)
        plugin._client = mock_client

        with pytest.raises(PluginUnreachableError):
            await plugin.search("test")


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------


class TestCleanup:
    @pytest.mark.asyncio
    async def test_cleanup_closes_client(self) -> None:
        plugin = _make_plugin()

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        plugin._client = mock_client

        await plugin.cleanup()

        mock_client.aclose.assert_awaited_once()
        assert plugin._client is None

    @pytest.mark.asyncio
    async def test_cleanup_noop_when_no_client(self) -> None:
        plugin = _make_plugin()
        assert plugin._client is None

        await plugin.cleanup()  # Should not raise


# ---------------------------------------------------------------------------
# Cloudflare fallback
# ---------------------------------------------------------------------------


class TestCloudflareFallback:
    """Pages go through the base helpers (plugin timeout, UA, browser)."""

    @pytest.mark.asyncio
    async def test_challenged_search_is_loaded_through_the_browser(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from scavengarr.infrastructure.plugins.httpx_base import HttpxPluginBase

        challenge = _mock_response(
            text="<title>Just a moment...</title>", status_code=403
        )
        challenge.url = httpx.URL("https://s.to/suche?term=stranger")
        fetcher = AsyncMock()
        fetcher.last_solve = MagicMock(return_value=None)
        fetcher.fetch_text = AsyncMock(return_value=_SEARCH_HTML)
        monkeypatch.setattr(HttpxPluginBase, "_browser_fetcher", fetcher)
        monkeypatch.setattr(HttpxPluginBase, "_cf_blocked_until", {})
        plugin = _make_plugin()
        plugin.base_url = "https://s.to"
        plugin._client = AsyncMock(spec=httpx.AsyncClient)
        plugin._client.get = AsyncMock(return_value=challenge)

        results = await plugin._search_series("stranger")

        assert results
        fetcher.fetch_text.assert_awaited_once()


class TestGatedStreamRequest:
    """A played stream gives a hoster URL only: a link-out that stayed on the
    site reaches the serienstream resolver, which cannot follow it
    (``serienstream_invalid_url``, the production host's VPN address,
    2026-10-07). Torznab never asks for one episode."""

    @pytest.fixture(autouse=True)
    def _reset_fetcher(self) -> Iterator[None]:
        yield
        _StoPlugin.set_browser_fetcher(None)

    async def _scrape(self, client: httpx.AsyncClient) -> list[dict[str, object]]:
        plugin = _play_plugin(client)
        links = [await plugin.resolve_at_play(url) for url in _PLAY_LINKS]
        resolved = [{"link": link} for link in links if link is not None]
        return [{"links": resolved}] if resolved else []

    @respx.mock
    async def test_all_gated_drops_the_result(self) -> None:
        _gated_site(respx.mock, trusted="laravel_session=passed")
        _StoPlugin.set_browser_fetcher(_gate_fetcher(None))

        async with httpx.AsyncClient() as client:
            with structlog.testing.capture_logs() as logs:
                episodes = await self._scrape(client)

        assert episodes == []
        dropped = [e for e in logs if e["event"] == "sto_play_link_gated"]
        assert len(dropped) == 3
        assert [e["hoster"] for e in dropped] == ["voe", "vidoza", "voe"]
        assert dropped[0]["log_level"] == "info"
        assert "url" not in dropped[0]

    @respx.mock
    async def test_mixed_keeps_the_resolved_links(self) -> None:
        def _link_out(request: httpx.Request) -> httpx.Response:
            token = request.url.params["t"]
            if token == "def456":
                return httpx.Response(302, headers={"location": "https://vidoza.net/x"})
            return httpx.Response(200, text=_GATE_PAGE)

        respx.mock.get(_EPISODE_URL).respond(200, text=_EPISODE_HTML)
        respx.mock.get(url__startswith="https://s.to/r").mock(side_effect=_link_out)

        async with httpx.AsyncClient() as client:
            with structlog.testing.capture_logs() as logs:
                episodes = await self._scrape(client)

        assert len(episodes) == 1
        links = episodes[0]["links"]
        assert isinstance(links, list)
        assert [link["link"] for link in links] == ["https://vidoza.net/x"]
        dropped = [e for e in logs if e["event"] == "sto_play_link_gated"]
        assert [e["hoster"] for e in dropped] == ["voe", "voe"]

    @respx.mock
    async def test_a_missing_button_is_no_gate(self) -> None:
        _gated_site(respx.mock, trusted="laravel_session=passed")
        link_outs = respx.mock.routes[1]
        fetcher = _gate_fetcher(_PASSED)
        _StoPlugin.set_browser_fetcher(fetcher)
        missing = _StoPlugin._play_link(
            _EPISODE_URL,
            {"link_id": "9999", "provider": "Doodstream", "language": "Deutsch"},
        )

        async with httpx.AsyncClient() as client:
            plugin = _play_plugin(client)
            gated_at = plugin._gated_at
            with structlog.testing.capture_logs() as logs:
                target = await plugin.resolve_at_play(missing)

        assert target is None
        assert link_outs.call_count == 0
        fetcher.click_through.assert_not_awaited()
        assert plugin._gated_at == gated_at
        events = [e["event"] for e in logs]
        assert "sto_play_link_missing" in events
        assert "sto_play_link_gated" not in events

    @respx.mock
    async def test_a_new_link_id_falls_back_to_hoster_and_language(self) -> None:
        _gated_site(respx.mock, trusted=None)
        changed = _StoPlugin._play_link(
            _EPISODE_URL,
            {"link_id": "9999", "provider": "Vidoza", "language": "Deutsch"},
        )

        async with httpx.AsyncClient() as client:
            target = await _play_plugin(client).resolve_at_play(changed)

        assert target == "https://voe.sx/e/def456"

    @respx.mock
    async def test_a_foreign_link_is_not_requested(self) -> None:
        link_outs = respx.mock.get(url__startswith="https://evil.example").respond(200)

        async with httpx.AsyncClient() as client:
            target = await _play_plugin(client).resolve_at_play(
                "https://evil.example/serie/x/staffel-1/episode-1#link=1001"
            )

        assert target is None
        assert link_outs.call_count == 0

    @respx.mock
    async def test_the_play_link_reads_the_current_domain(self) -> None:
        _gated_site(respx.mock, trusted=None)
        old = _PLAY_LINKS[1].replace("https://s.to", "https://serienstream.to")

        async with httpx.AsyncClient() as client:
            target = await _play_plugin(client).resolve_at_play(old)

        assert target == "https://voe.sx/e/def456"

    @respx.mock
    async def test_episode_buttons_become_play_links_without_link_outs(
        self,
    ) -> None:
        _gated_site(respx.mock, trusted=None)
        link_outs = respx.mock.routes[1]

        async with httpx.AsyncClient() as client:
            plugin = _play_plugin(client)
            detail = _SeriesDetailParser("https://s.to")
            [episode] = await plugin._scrape_single_episode(
                "stranger-things", 1, 1, detail
            )

        links = episode["links"]
        assert isinstance(links, list)
        assert [link["link"] for link in links] == list(_PLAY_LINKS)
        assert {link["resolve"] for link in links} == {"play"}
        assert link_outs.call_count == 0


class TestGatedSeasons:
    """Torznab scrapes whole seasons: about 950 link-outs for "Dark", of which
    the gate let 3 through per pass (VPN IP, 2026-10-04), in 83 s. Seasons
    return gated link-outs unresolved and stop requesting them."""

    @pytest.fixture(autouse=True)
    def _reset_fetcher(self) -> Iterator[None]:
        yield
        _StoPlugin.set_browser_fetcher(None)

    async def _plugin(self, client: httpx.AsyncClient) -> object:
        return _play_plugin(client)

    @respx.mock
    async def test_seasons_do_not_pass_the_gate(self) -> None:
        _gated_site(respx.mock, trusted="laravel_session=passed")
        fetcher = _gate_fetcher(_PASSED)
        _StoPlugin.set_browser_fetcher(fetcher)

        async with httpx.AsyncClient() as client:
            plugin = await self._plugin(client)
            links = await plugin._episode_links(_EPISODE_URL)

        assert links[0]["link"].startswith("https://s.to/r?t=")
        fetcher.click_through.assert_not_awaited()

    @respx.mock
    async def test_after_a_gated_page_link_outs_are_not_requested(self) -> None:
        _gated_site(respx.mock, trusted="laravel_session=passed")
        link_outs = respx.mock.routes[1]

        async with httpx.AsyncClient() as client:
            plugin = await self._plugin(client)
            await plugin._episode_links(_EPISODE_URL)
            requested = link_outs.call_count
            links = await plugin._episode_links(_EPISODE_URL)

        assert requested == 3
        assert link_outs.call_count == requested
        assert [link["link"] for link in links] == [
            "https://s.to/r?t=abc123",
            "https://s.to/r?t=def456",
            "https://s.to/r?t=ghi789",
        ]
        assert [link["hoster"] for link in links] == ["voe", "vidoza", "voe"]

    @respx.mock
    async def test_link_outs_are_requested_again_after_the_retry_time(
        self,
    ) -> None:
        _gated_site(respx.mock, trusted="laravel_session=passed")
        link_outs = respx.mock.routes[1]

        async with httpx.AsyncClient() as client:
            plugin = await self._plugin(client)
            await plugin._episode_links(_EPISODE_URL)
            plugin._gated_at -= _GATE_RETRY_S
            await plugin._episode_links(_EPISODE_URL)

        assert link_outs.call_count == 6

    @respx.mock
    async def test_a_stream_request_still_passes_the_gate(self) -> None:
        _gated_site(respx.mock, trusted="laravel_session=passed")
        fetcher = _gate_fetcher(_PASSED)
        _StoPlugin.set_browser_fetcher(fetcher)

        async with httpx.AsyncClient() as client:
            plugin = await self._plugin(client)
            await plugin._episode_links(_EPISODE_URL)
            links = [{"link": await plugin.resolve_at_play(_PLAY_LINKS[0])}]

        assert links[0]["link"] == "https://voe.sx/e/abc123"
        fetcher.click_through.assert_awaited_once()

    @respx.mock
    async def test_a_failed_pass_stops_season_link_outs(self) -> None:
        _gated_site(respx.mock, trusted="laravel_session=passed")
        _StoPlugin.set_browser_fetcher(_gate_fetcher(None))
        link_outs = respx.mock.routes[1]

        async with httpx.AsyncClient() as client:
            plugin = await self._plugin(client)
            await plugin.resolve_at_play(_PLAY_LINKS[0])
            requested = link_outs.call_count
            await plugin._episode_links(_EPISODE_URL)

        assert link_outs.call_count == requested


# ---------------------------------------------------------------------------
# Episode location (a Stremio request's reference) for anime
# ---------------------------------------------------------------------------


def _anime_rows(season: int, rows: list[tuple[str, str]]) -> str:
    """A season page's episode table in the live layout."""
    body = "".join(
        f'<tr class="episode-row" onclick="window.location=\'/serie/one-piece/'
        f"staffel-{season}/episode-{n}'\">"
        f'<th scope="row" class="text-center episode-number-cell">{n}</th>'
        f'<td class="episode-title-cell">'
        f'<strong class="episode-title-ger">{german}</strong>'
        f'<span class="episode-title-eng"> {english} </span></td>'
        f'<td class="episode-watch-cell"><img alt="VOE"></td></tr>'
        for n, (german, english) in enumerate(rows, start=1)
    )
    return (
        '<table><tbody><tr class="text-uppercase"><th>Nr.</th><td>Titel</td></tr>'
        f"{body}</tbody></table>"
    )


_ANIME_SERIES_HTML = (
    "<html><body><h1>One Piece</h1>"
    '<a href="/genre/anime">Anime</a><a href="/genre/action">Action</a>'
    '<a href="/serie/one-piece/staffel-0">Specials</a>'
    '<a href="/serie/one-piece/staffel-1">Staffel 1</a>'
    '<a href="/serie/one-piece/staffel-2">Staffel 2</a>'
    + _anime_rows(1, [("Hier kommt Ruffy", "Episode 001")])
    + "</body></html>"
)
_ANIME_SEASON_2_HTML = "<html><body>" + _anime_rows(
    2, [("Ein Bad in Magensäure", "Episode 062"), ("Das Versprechen", "Episode 063")]
)
_LABOON = "The First Line of Defense? The Giant Whale Laboon Appears!"
_LABOON_REF = EpisodeRef(5, 2, _LABOON, "2001-03-21", absolute=62)


def _anime_client() -> tuple[AsyncMock, list[str]]:
    """A site listing One Piece (anime, two seasons and specials) and Stranger
    Things (a series); the paths fetched."""
    paths: list[str] = []

    async def _get(url: str, **kw: object) -> object:
        url = str(url)
        path = url.removeprefix("https://s.to")
        paths.append(path.split("?")[0])
        if "/r?t=" in url:
            return _mock_response(
                status_code=302, headers={"location": "https://voe.sx/e/resolved"}
            )
        if "/suche" in url:
            params = kw.get("params") or {}
            first = int(params.get("page", 1)) == 1  # type: ignore[union-attr]
            page = _search_page(
                ("one-piece", "One Piece"), ("stranger-things", "Stranger Things")
            )
            return _mock_response(text=page if first else _EMPTY_SEARCH_HTML)
        if "/episode-" in url:
            return _mock_response(text=_EPISODE_HTML)
        if path == "/serie/one-piece" or path == "/serie/one-piece/staffel-1":
            return _mock_response(text=_ANIME_SERIES_HTML)
        if path == "/serie/one-piece/staffel-2":
            return _mock_response(text=_ANIME_SEASON_2_HTML)
        if path.startswith("/serie/stranger-things"):
            return _mock_response(text=_SERIES_DETAIL_HTML)
        return _mock_response(status_code=404)

    client = AsyncMock(spec=httpx.AsyncClient)
    client.get = AsyncMock(side_effect=_get)
    return client, paths


def _anime_plugin(cache: AsyncMock | None = None) -> tuple[Any, list[str]]:
    plugin: Any = _make_plugin()
    plugin._domain_verified = True
    plugin.base_url = "https://s.to"
    plugin._cache = cache
    plugin._client, paths = _anime_client()
    return plugin, paths


class TestLocatesEpisodes:
    def test_declares_the_capability(self) -> None:
        assert _StoPlugin.locates_episodes is True

    async def test_an_anime_episode_comes_from_the_located_page(self) -> None:
        plugin, paths = _anime_plugin()

        with structlog.testing.capture_logs() as logs:
            results = await plugin.search(
                "one piece", season=5, episode=2, episode_ref=_LABOON_REF
            )

        anime = [r for r in results if r.category == 5070]
        assert len(anime) == 1
        assert anime[0].title == "One Piece - S05E02 - Ein Bad in Magensäure"
        assert anime[0].source_url == "https://s.to/serie/one-piece/staffel-2/episode-1"
        assert anime[0].metadata == {
            "series": "One Piece",
            "genres": "Anime, Action",
            "season": 5,
            "episode": 2,
            "site_season": 2,
            "site_episode": 1,
            "episode_located_by": "number",
        }
        assert "/serie/one-piece/staffel-2/episode-1" in paths
        assert not any("/staffel-5/" in path for path in paths)
        # the specials (staffel-0) are no regular season
        assert "/serie/one-piece/staffel-0" not in paths
        located = next(e for e in logs if e["event"] == "sto_episode_located")
        assert (
            located.items()
            >= {
                "slug": "one-piece",
                "season": 5,
                "episode": 2,
                "absolute": 62,
                "absolute_source": "position",
                "site_season": 2,
                "site_episode": 1,
                "located_by": "number",
            }.items()
        )

    async def test_the_runners_entry_reaches_the_reference(self) -> None:
        plugin, paths = _anime_plugin()

        results = await plugin.isolated_search(
            "one piece", 5000, season=5, episode=2, episode_ref=_LABOON_REF
        )

        assert [r.source_url for r in results if r.category == 5070] == [
            "https://s.to/serie/one-piece/staffel-2/episode-1"
        ]

    async def test_a_series_keeps_the_requests_numbers(self) -> None:
        # Stranger Things is no anime: the reference does not apply
        plugin, paths = _anime_plugin()
        ref = EpisodeRef(1, 1, "Chapter One: The Vanishing of Will Byers", absolute=1)

        results = await plugin.search(
            "stranger things", season=1, episode=1, episode_ref=ref
        )

        series = [r for r in results if r.category == 5000]
        assert len(series) == 1
        assert series[0].metadata["season"] == 1
        assert series[0].metadata["episode"] == 1
        assert "site_season" not in series[0].metadata
        assert "/serie/stranger-things/staffel-1/episode-1" in paths

    async def test_an_episode_not_located_gives_no_anime_result(self) -> None:
        plugin, paths = _anime_plugin()
        ref = EpisodeRef(9, 9, "Nothing Like It", absolute=999)

        with structlog.testing.capture_logs() as logs:
            results = await plugin.search(
                "one piece", season=9, episode=9, episode_ref=ref
            )

        assert [r for r in results if r.category == 5070] == []
        assert not any(
            "/serie/one-piece/" in path and "/episode-" in path for path in paths
        )
        missed = next(e for e in logs if e["event"] == "sto_episode_not_located")
        assert (
            missed.items() >= {"slug": "one-piece", "absolute": 999, "rows": 3}.items()
        )

    async def test_a_partial_series_without_titles_gives_no_anime_result(
        self,
    ) -> None:
        """s.to's anime rows show the number alone, and on a series that is a
        shorter form of the request's title the number counts another
        series: nothing is located."""
        plugin, paths = _anime_plugin()
        ref = EpisodeRef(
            5, 2, _LABOON, absolute=62, titles=("One Piece: Episode of Laboon",)
        )

        with structlog.testing.capture_logs() as logs:
            results = await plugin.search(
                "one piece", season=5, episode=2, episode_ref=ref
            )

        assert [r for r in results if r.category == 5070] == []
        assert not any(
            "/serie/one-piece/" in path and "/episode-" in path for path in paths
        )
        missed = next(e for e in logs if e["event"] == "sto_episode_not_located")
        assert missed["partial"] is True

    async def test_without_a_reference_the_page_comes_from_the_numbers(self) -> None:
        plugin, paths = _anime_plugin()

        results = await plugin.search("one piece", season=2, episode=1)

        anime = [r for r in results if r.category == 5070]
        assert len(anime) == 1
        assert anime[0].metadata["season"] == 2
        assert anime[0].metadata["episode"] == 1
        assert "site_season" not in anime[0].metadata
        assert "/serie/one-piece/staffel-2/episode-1" in paths

    async def test_the_index_is_kept_for_a_week(self) -> None:
        cache = AsyncMock()
        cache.get.return_value = None
        plugin, _ = _anime_plugin(cache)

        await plugin.search("one piece", season=5, episode=2, episode_ref=_LABOON_REF)

        key, rows = cache.set.await_args.args
        assert key == "sto:episodes:v1:one-piece"
        assert cache.set.await_args.kwargs == {"ttl": 7 * 24 * 3600}
        assert rows == [
            [1, 1, "Hier kommt Ruffy", "", 1],
            [2, 1, "Ein Bad in Magensäure", "", 62],
            [2, 2, "Das Versprechen", "", 63],
        ]

        cache.get.return_value = rows
        again, paths = _anime_plugin(cache)

        results = await again.search(
            "one piece", season=5, episode=2, episode_ref=_LABOON_REF
        )

        assert len([r for r in results if r.category == 5070]) == 1
        assert not any(path.endswith(("/staffel-1", "/staffel-2")) for path in paths)


@respx.mock
async def test_a_search_page_that_times_out_is_a_timeout() -> None:
    """A slow site is a timeout in the plugin record, not a search without
    results."""
    respx.get("https://serienstream.to/suche").mock(
        side_effect=httpx.ReadTimeout("slow")
    )
    plugin = _make_plugin()
    plugin._client = httpx.AsyncClient()
    plugin._domain_verified = True

    with pytest.raises(TimeoutError):
        await plugin.search("batman")
