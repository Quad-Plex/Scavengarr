"""Tests for the aniworld.to Python plugin (httpx-based)."""

from __future__ import annotations

import gzip
import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import respx
from structlog.testing import capture_logs

from scavengarr.domain.entities.stremio import EpisodeRef
from scavengarr.domain.plugins.base import PluginUnreachableError

_PLUGIN_PATH = Path(__file__).resolve().parents[3] / "plugins" / "aniworld.py"


def _load_module() -> ModuleType:
    """Load aniworld.py plugin via importlib."""
    spec = importlib.util.spec_from_file_location("aniworld_plugin", str(_PLUGIN_PATH))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_mod = _load_module()
_AniworldPlugin = _mod.AniworldPlugin
_DetailPageParser = _mod._DetailPageParser
_EpisodePageParser = _mod._EpisodePageParser
_strip_html_tags = _mod._strip_html_tags


def _make_plugin() -> object:
    """Create AniworldPlugin instance."""
    return _AniworldPlugin()


# ---------------------------------------------------------------------------
# Sample HTML fragments
# ---------------------------------------------------------------------------

_DETAIL_HTML = """\
<html><body>
<div class="series-hero">
  <img data-src="/media/images/channel/desktop/naruto.jpg" alt="Naruto">
</div>

<p class="series-desc" data-desc-text="">
  <span data-desc-body="">Naruto is a young ninja who seeks recognition.</span>
  <span class="series-desc__more">mehr</span>
</p>

<a class="series-play-btn" href="/anime/naruto/staffel-1/episode-1">
  Folge 1 ansehen
</a>

<a class="series-genre-tag" href="/genre/action">Action</a>
<a class="series-genre-tag" href="/genre/adventure">Adventure</a>
<a class="series-genre-tag" href="/genre/comedy">Comedy</a>

<a href="/anime/naruto/staffel-1">Staffel 1</a>
<a href="/anime/naruto/staffel-2">Staffel 2</a>
</body></html>
"""

_DETAIL_HTML_NO_DATA_ATTR = """\
<html><body>
<p class="series-desc">
  Inline description text here.
</p>
</body></html>
"""

_EPISODE_HTML = """\
<html><body>
<ul>
  <li class="hb-host-li" data-track-key="de">
    <button type="button" class="hb-item hb-host-item"
            data-play-url="/r?t=100" data-provider-name="VOE"
            data-language-label="Deutsch · Synchron" data-language-id="1"
            data-track-key="de">
      <span class="hb-item__text">VOE</span>
    </button>
  </li>
  <li class="hb-host-li" data-track-key="ja+en">
    <button type="button" class="hb-item hb-host-item"
            data-play-url="/r?t=101" data-provider-name="Filemoon"
            data-language-label="Englisch · Untertitel" data-language-id="1"
            data-track-key="ja+en">
      <span class="hb-item__text">Filemoon</span>
    </button>
  </li>
  <li class="hb-host-li" data-track-key="de">
    <button type="button" class="hb-item hb-host-item"
            data-play-url="/r?t=102" data-provider-name="Vidmoly"
            data-language-label="Deutsch · Synchron" data-language-id="1"
            data-track-key="de">
      <span class="hb-item__text">Vidmoly</span>
    </button>
  </li>
  <li class="hb-host-li" data-track-key="ja+de">
    <button type="button" class="hb-item hb-host-item"
            data-play-url="/r?t=103" data-provider-name="Doodstream"
            data-language-label="Deutsch · Untertitel" data-language-id="3"
            data-track-key="ja+de">
      <span class="hb-item__text">Doodstream</span>
    </button>
  </li>
</ul>
</body></html>
"""

# The former theme's hoster markup, which the parser still reads
_EPISODE_HTML_BEFORE_2026_12 = """\
<html><body>
<ul class="hosterSiteVideo">
  <li data-lang-key="1" data-link-id="100" data-link-target="/redirect/100">
    <div class="watchEpisode">
      <a href="#"><h4>VOE</h4></a>
    </div>
  </li>
</ul>
</body></html>
"""

_AJAX_SEARCH_RESPONSE = [
    {
        "name": "<em>Naruto</em>",
        "url": "/anime/naruto",
        "year": 2002,
    },
    {
        "name": "<em>Naruto</em> Shippuuden",
        "url": "/anime/naruto-shippuuden",
        "year": 2007,
    },
]

# The former /ajax/search answered an empty body for a keyword with an
# apostrophe; the suggest API answers it, and the quote-free fallback stays.
_AJAX_JOJO_RESPONSE = [
    {
        "name": "<em>JoJo</em>&#039;s Bizarre Adventure (2012)",
        "url": "/anime/jojos-bizarre-adventure",
        "year": 2012,
    },
]


# ---------------------------------------------------------------------------
# Plugin attribute tests
# ---------------------------------------------------------------------------


class TestPluginAttributes:
    def test_name(self) -> None:
        plugin = _make_plugin()
        assert plugin.name == "aniworld"

    def test_version(self) -> None:
        plugin = _make_plugin()
        assert plugin.version == "1.0.0"

    def test_mode(self) -> None:
        plugin = _make_plugin()
        assert plugin.mode == "httpx"


# ---------------------------------------------------------------------------
# DetailPageParser tests
# ---------------------------------------------------------------------------


class TestDetailPageParser:
    def test_description_from_data_attr(self) -> None:
        parser = _DetailPageParser("https://aniworld.to")
        parser.feed(_DETAIL_HTML)
        assert parser.description == "Naruto is a young ninja who seeks recognition."

    def test_description_fallback_to_text(self) -> None:
        parser = _DetailPageParser("https://aniworld.to")
        parser.feed(_DETAIL_HTML_NO_DATA_ATTR)
        assert parser.description == "Inline description text here."

    def test_genres_extracted(self) -> None:
        parser = _DetailPageParser("https://aniworld.to")
        parser.feed(_DETAIL_HTML)
        assert parser.genres == ["Action", "Adventure", "Comedy"]

    def test_cover_url(self) -> None:
        parser = _DetailPageParser("https://aniworld.to")
        parser.feed(_DETAIL_HTML)
        assert (
            parser.cover_url
            == "https://aniworld.to/media/images/channel/desktop/naruto.jpg"
        )

    def test_first_episode_url(self) -> None:
        parser = _DetailPageParser("https://aniworld.to")
        parser.feed(_DETAIL_HTML)
        assert (
            parser.first_episode_url
            == "https://aniworld.to/anime/naruto/staffel-1/episode-1"
        )

    def test_no_episode_table(self) -> None:
        parser = _DetailPageParser("https://aniworld.to")
        parser.feed("<html><body><p>No table</p></body></html>")
        assert parser.first_episode_url == ""

    def test_no_genres(self) -> None:
        parser = _DetailPageParser("https://aniworld.to")
        parser.feed("<html><body></body></html>")
        assert parser.genres == []


# ---------------------------------------------------------------------------
# EpisodePageParser tests
# ---------------------------------------------------------------------------


class TestEpisodePageParser:
    def test_hoster_links_extracted(self) -> None:
        parser = _EpisodePageParser("https://aniworld.to")
        parser.feed(_EPISODE_HTML)
        assert len(parser.hoster_links) == 4

    def test_hoster_names(self) -> None:
        parser = _EpisodePageParser("https://aniworld.to")
        parser.feed(_EPISODE_HTML)
        names = [h["hoster"] for h in parser.hoster_links]
        assert names == ["voe", "filemoon", "vidmoly", "doodstream"]

    def test_redirect_urls(self) -> None:
        parser = _EpisodePageParser("https://aniworld.to")
        parser.feed(_EPISODE_HTML)
        links = [h["link"] for h in parser.hoster_links]
        assert links == [
            "https://aniworld.to/r?t=100",
            "https://aniworld.to/r?t=101",
            "https://aniworld.to/r?t=102",
            "https://aniworld.to/r?t=103",
        ]

    def test_language_labels(self) -> None:
        """The track decides; Filemoon's data-language-id says the opposite."""
        parser = _EpisodePageParser("https://aniworld.to")
        parser.feed(_EPISODE_HTML)
        langs = [h["language"] for h in parser.hoster_links]
        assert langs == [
            "German Dub",
            "English Sub",
            "German Dub",
            "German Sub",
        ]

    def test_an_unknown_track_and_id_stays_empty(self) -> None:
        """The site's own label ("Deutsch · Synchron") is not the app's
        vocabulary, so an unknown track gives no language rather than it."""
        html = """
        <ul>
          <li class="hb-host-li">
            <button data-play-url="/r?t=1" data-provider-name="VOE"
                    data-language-label="Deutsch · Synchron"
                    data-language-id="9" data-track-key="xx"></button>
          </li>
        </ul>
        """
        parser = _EpisodePageParser("https://aniworld.to")
        parser.feed(html)
        assert [h["language"] for h in parser.hoster_links] == [""]

    def test_empty_page(self) -> None:
        parser = _EpisodePageParser("https://aniworld.to")
        parser.feed("<html><body></body></html>")
        assert parser.hoster_links == []

    def test_a_button_without_a_play_url_is_skipped(self) -> None:
        html = """
        <ul>
          <li class="hb-host-li">
            <button data-provider-name="NoLink">NoLink</button>
          </li>
        </ul>
        """
        parser = _EpisodePageParser("https://aniworld.to")
        parser.feed(html)
        assert parser.hoster_links == []

    def test_the_former_themes_markup_still_parses(self) -> None:
        """A mirror still on the pre-2026-12 theme keeps working."""
        parser = _EpisodePageParser("https://aniworld.to")
        parser.feed(_EPISODE_HTML_BEFORE_2026_12)
        assert parser.hoster_links == [
            {
                "hoster": "voe",
                "link": "https://aniworld.to/redirect/100",
                "language": "German Dub",
            }
        ]


# ---------------------------------------------------------------------------
# HTML tag stripper tests
# ---------------------------------------------------------------------------


class TestStripHtmlTags:
    def test_strips_em_tags(self) -> None:
        assert _strip_html_tags("<em>Naruto</em>") == "Naruto"

    def test_strips_mixed_tags(self) -> None:
        assert _strip_html_tags("A <b>bold</b> and <em>italic</em> text") == (
            "A bold and italic text"
        )

    def test_plain_text_unchanged(self) -> None:
        assert _strip_html_tags("plain text") == "plain text"

    def test_empty_string(self) -> None:
        assert _strip_html_tags("") == ""


# ---------------------------------------------------------------------------
# Search integration tests (mocked httpx)
# ---------------------------------------------------------------------------


def _captured(name: str) -> str:
    """An answer captured from the live site (``tests/fixtures/html/aniworld``)."""
    path = Path(__file__).resolve().parents[2] / "fixtures" / "html" / "aniworld" / name
    return gzip.decompress(path.read_bytes()).decode()


def _make_mock_response(
    status_code: int = 200,
    json_data: object = None,
    text: str = "",
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    """Create a mock httpx.Response."""
    resp = httpx.Response(
        status_code=status_code,
        request=httpx.Request("GET", "https://aniworld.to"),
        headers=headers or {},
    )
    if json_data is not None:
        import json

        resp._content = json.dumps(json_data).encode()
    elif text:
        resp._content = text.encode()
    else:
        resp._content = b""
    return resp


def _play_token_response(hoster: str | None) -> httpx.Response:
    """What the site answers for a ``/r?t=<token>``: a 302 to *hoster*, or a
    403 when the token is turned away."""
    if hoster is None:
        return _make_mock_response(status_code=403)
    resp = _make_mock_response(status_code=302)
    resp.headers["location"] = hoster
    return resp


def _site_client(
    shows: object = None,
    *,
    detail: str = _DETAIL_HTML,
    episode: str = _EPISODE_HTML,
    hoster: str = "https://voe.sx/e/{token}",
) -> AsyncMock:
    """A mocked client serving the suggest API, detail and episode pages and
    the play tokens (``hoster`` is the target's URL, ``{token}`` its token;
    an empty string makes the site refuse the token)."""
    search_resp = _make_mock_response(json_data={"shows": shows or []})
    detail_resp = _make_mock_response(text=detail)
    episode_resp = _make_mock_response(text=episode)

    def _route_get(url, **_kw):
        target = str(url)
        if "api/search/suggest" in target:
            return search_resp
        if "/r?t=" in target:
            token = target.rsplit("=", 1)[-1]
            host = hoster.format(token=token) if hoster else None
            return _play_token_response(host)
        if "/episode-" in target:
            return episode_resp
        return detail_resp

    client = AsyncMock(spec=httpx.AsyncClient)
    client.get = AsyncMock(side_effect=_route_get)
    return client


class TestSearch:
    async def test_search_returns_results(self) -> None:
        plugin = _make_plugin()
        plugin._domain_verified = True
        mock_client = _site_client(_AJAX_SEARCH_RESPONSE)
        plugin._client = mock_client

        results = await plugin.search("naruto")

        assert len(results) == 2
        assert results[0].title == "Naruto"
        assert results[0].category == 5070
        assert results[0].download_link == "https://voe.sx/e/100"
        assert len(results[0].download_links) == 4
        assert results[0].download_links[0]["hoster"] == "voe"
        expected_desc = "Naruto is a young ninja who seeks recognition."
        assert results[0].description == expected_desc
        # the detail page's first episode: no episode claimed
        assert "season" not in results[0].metadata
        assert "episode" not in results[0].metadata

    async def test_the_captured_suggest_answer_parses(self) -> None:
        """A captured answer of the live API (One Piece, 2026-12-08): the
        episodes, people and genres it also lists stay out."""
        plugin = _make_plugin()
        plugin._fetch_search_page = AsyncMock(
            return_value=_captured("search-one-piece.json.gz")
        )

        hits = await plugin._suggest_search("One Piece")

        assert [hit["link"] for hit in hits] == [
            "/anime/one-piece",
            "/anime/one-piece-2025",
            "/anime/one-piece-log-fish-man-island-saga",
        ]
        assert [hit["description"] for hit in hits] == ["1999", "1999", "2024"]
        assert hits[0]["title"] == "One Piece"

    async def test_the_suggest_api_is_asked_for_the_query(self) -> None:
        """The 2026-12 search is GET /api/search/suggest?term=; the former
        one POSTed a keyword form field to /ajax/search."""
        plugin = _make_plugin()
        plugin._domain_verified = True
        mock_client = _site_client([])
        plugin._client = mock_client

        await plugin.search("naruto")

        call = mock_client.get.call_args_list[0]
        assert str(call.args[0]).endswith("/api/search/suggest")
        assert call.kwargs["params"] == {"term": "naruto"}

    @pytest.mark.parametrize(
        ("season", "episode", "expected"),
        [
            (2, 3, "https://aniworld.to/anime/naruto/staffel-2/episode-3"),
            # a season without episode starts at that season's first episode
            (2, None, "https://aniworld.to/anime/naruto/staffel-2/episode-1"),
        ],
    )
    async def test_episode_url_is_built_from_the_hit(
        self, season: int, episode: int | None, expected: str
    ) -> None:
        """Episode pages live below the series page the hit links."""
        plugin = _make_plugin()
        plugin._domain_verified = True
        mock_client = _site_client(_AJAX_SEARCH_RESPONSE)
        plugin._client = mock_client

        results = await plugin.search("naruto", season=season, episode=episode)

        requested = [str(c.args[0]) for c in mock_client.get.call_args_list]
        assert expected in requested
        # the episode fetched, for the Stremio episode filter
        assert results[0].metadata["season"] == season
        assert results[0].metadata["episode"] == (episode or 1)

    async def test_a_hit_on_the_former_stream_path_is_taken(self) -> None:
        """A mirror still linking /anime/stream/<slug> is the same series."""
        plugin = _make_plugin()
        plugin._domain_verified = True
        legacy = [{"name": "Naruto", "url": "/anime/stream/naruto"}]
        mock_client = _site_client(legacy)
        plugin._client = mock_client

        results = await plugin.search("naruto")

        assert len(results) == 1

    async def test_search_empty_query_returns_empty(self) -> None:
        plugin = _make_plugin()
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        plugin._client = mock_client

        results = await plugin.search("")
        assert results == []

    async def test_search_non_anime_category_returns_empty(self) -> None:
        plugin = _make_plugin()
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        plugin._client = mock_client

        results = await plugin.search("naruto", category=2000)
        assert results == []

    async def test_search_anime_category_allowed(self) -> None:
        plugin = _make_plugin()
        plugin._domain_verified = True
        plugin._client = _site_client(_AJAX_SEARCH_RESPONSE[:1])

        results = await plugin.search("naruto", category=5070)
        assert len(results) == 1

    async def test_search_parent_tv_category_allowed(self) -> None:
        """Parent category 5000 (any TV) must include anime (5070)."""
        plugin = _make_plugin()
        plugin._domain_verified = True
        plugin._client = _site_client(_AJAX_SEARCH_RESPONSE[:1])

        results = await plugin.search("naruto", category=5000)
        assert len(results) == 1

    async def test_search_no_results(self) -> None:
        plugin = _make_plugin()
        plugin._domain_verified = True
        plugin._client = _site_client([])

        results = await plugin.search("nonexistent_anime_xyz")
        assert results == []

    async def test_search_detail_without_hosters_skipped(self) -> None:
        plugin = _make_plugin()
        plugin._domain_verified = True
        # Detail page with no play button → no first_episode_url
        plugin._client = _site_client(
            _AJAX_SEARCH_RESPONSE[:1], detail="<html><body>No table</body></html>"
        )

        results = await plugin.search("naruto")
        assert results == []

    async def test_skips_hits_that_are_no_series(self) -> None:
        # The suggest API also lists episodes and genres; each cost a detail
        # page and a made-up episode page
        answer = [
            *_AJAX_SEARCH_RESPONSE,
            {
                "name": "wieso ist naruto nicht auf ger sub",
                "url": "/support/frage/wieso-ist-naruto-nicht-auf-ger-sub",
            },
        ]
        plugin = _make_plugin()
        plugin._domain_verified = True
        mock_client = _site_client(answer)
        plugin._client = mock_client

        await plugin.search("naruto", season=1, episode=1)

        requested = [
            str(c.args[0])
            for c in mock_client.get.call_args_list
            if "api/search/suggest" not in str(c.args[0])
        ]
        assert requested
        assert not [url for url in requested if "/support/" in url]

    async def test_scrapes_only_matching_series(self) -> None:
        # Loose matches cost pages and link-outs; the sister site s.to gates
        # its link-outs after such bursts
        plugin = _make_plugin()
        plugin._domain_verified = True
        mock_client = _site_client(_AJAX_SEARCH_RESPONSE)
        plugin._client = mock_client

        await plugin.search("Naruto Shippuuden", season=1, episode=1)

        requested = [
            str(c.args[0])
            for c in mock_client.get.call_args_list
            if "api/search/suggest" not in str(c.args[0])
            and "/r?t=" not in str(c.args[0])
        ]
        assert requested
        assert all("naruto-shippuuden" in url for url in requested)

    async def test_no_hits_is_not_invalid_json(self) -> None:
        """``{"shows": []}`` is a search without results."""
        plugin = _make_plugin()
        plugin._domain_verified = True
        plugin._client = _site_client([])

        with capture_logs() as logs:
            results = await plugin.search("Breaking Bad")

        assert results == []
        assert not [e for e in logs if e["event"] == "aniworld_invalid_json"]

    async def test_an_empty_body_is_no_hits(self) -> None:
        """A blank answer (a proxy, a stripped response) is no hits, not a
        crash and not broken JSON."""
        plugin = _make_plugin()
        plugin._domain_verified = True
        plugin._client = _site_client(_AJAX_SEARCH_RESPONSE)
        plugin._client.get.side_effect = None
        plugin._client.get.return_value = _make_mock_response(text="")

        with capture_logs() as logs:
            results = await plugin.search("naruto")

        assert results == []
        assert not [e for e in logs if e["event"] == "aniworld_invalid_json"]

    async def test_a_challenge_page_is_logged_as_invalid_json(self) -> None:
        """An HTML wall where JSON belongs is reported, not parsed away."""
        plugin = _make_plugin()
        plugin._domain_verified = True
        plugin._client = _site_client(_AJAX_SEARCH_RESPONSE)
        plugin._client.get.side_effect = None
        plugin._client.get.return_value = _make_mock_response(
            text="<html>DDoS-Guard</html>"
        )

        with capture_logs() as logs:
            results = await plugin.search("naruto")

        assert results == []
        assert [e for e in logs if e["event"] == "aniworld_invalid_json"]

    async def test_a_refused_search_is_unreachable(self) -> None:
        plugin = _make_plugin()
        plugin._domain_verified = True

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(side_effect=httpx.ConnectError("timeout"))
        mock_client.head = AsyncMock(side_effect=httpx.ConnectError("timeout"))
        plugin._client = mock_client

        with pytest.raises(PluginUnreachableError):
            await plugin.search("naruto")


class TestHosterLinks:
    async def test_a_play_token_becomes_the_hoster_url(self) -> None:
        """The site answers /r?t= with a 302 only to the client that read the
        episode page, so the plugin resolves the token and publishes the
        hoster URL; the link validator only sees that URL."""
        plugin = _make_plugin()
        plugin._domain_verified = True
        plugin._client = _site_client(_AJAX_SEARCH_RESPONSE)

        results = await plugin.search("naruto")

        assert [link["link"] for link in results[0].download_links] == [
            "https://voe.sx/e/100",
            "https://voe.sx/e/101",
            "https://voe.sx/e/102",
            "https://voe.sx/e/103",
        ]

    async def test_a_token_that_does_not_resolve_is_dropped(self) -> None:
        """A token the site turns away cannot be followed downstream either,
        so it must not reach the player as a dead link."""
        plugin = _make_plugin()
        plugin._domain_verified = True
        plugin._client = _site_client(_AJAX_SEARCH_RESPONSE, hoster="")

        results = await plugin.search("naruto")

        assert results == []

    async def test_only_the_resolved_links_survive(self) -> None:
        plugin = _make_plugin()
        plugin._domain_verified = True
        search_resp = _make_mock_response(json_data={"shows": _AJAX_SEARCH_RESPONSE})
        detail_resp = _make_mock_response(text=_DETAIL_HTML)
        episode_resp = _make_mock_response(text=_EPISODE_HTML)

        def _route_get(url, **_kw):
            target = str(url)
            if "api/search/suggest" in target:
                return search_resp
            if "/r?t=" in target:
                token = target.rsplit("=", 1)[-1]
                hoster = f"https://voe.sx/e/{token}" if token == "100" else None
                return _play_token_response(hoster)
            return episode_resp if "/episode-" in target else detail_resp

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(side_effect=_route_get)
        plugin._client = client

        results = await plugin.search("naruto")

        assert [link["link"] for link in results[0].download_links] == [
            "https://voe.sx/e/100"
        ]

    async def test_the_token_is_opened_from_the_episode_page(self) -> None:
        """The site redirects a link-out only from the page that lists it."""
        plugin = _make_plugin()
        plugin._domain_verified = True
        client = _site_client(_AJAX_SEARCH_RESPONSE)
        plugin._client = client

        await plugin.search("naruto")

        token_calls = [
            call for call in client.get.call_args_list if "/r?t=" in str(call.args[0])
        ]
        assert token_calls
        headers = token_calls[0].kwargs["headers"]
        assert headers["Referer"].endswith("/staffel-1/episode-1")


# ---------------------------------------------------------------------------
# Domain verification tests
# ---------------------------------------------------------------------------


class TestDomainVerification:
    async def test_first_domain_works(self) -> None:
        plugin = _make_plugin()
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        resp = MagicMock(spec=httpx.Response, history=[])
        resp.status_code = 200
        resp.url = httpx.URL("https://aniworld.to/")
        mock_client.head = AsyncMock(return_value=resp)
        plugin._client = mock_client

        await plugin._verify_domain()

        assert plugin._domain_verified is True
        assert "aniworld.to" in plugin.base_url

    def test_no_scam_copy(self) -> None:
        # aniworld.info imitates the site with ad pages (JDownloader
        # SerienStreamTo, 2026-09-09)
        assert "aniworld.info" not in _AniworldPlugin._domains

    def test_domains_list(self) -> None:
        # aniworld.cc is on the site's own list, aniworld.domains (row 74)
        assert _AniworldPlugin._domains == ["aniworld.to", "aniworld.cc"]
        assert _AniworldPlugin.domain_list_url == "https://aniworld.domains/"

    async def test_fallback_to_the_second_domain(self) -> None:
        plugin = _make_plugin()
        ok = MagicMock(spec=httpx.Response, history=[])
        ok.status_code = 200
        ok.url = httpx.URL("https://aniworld.cc/")
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.head = AsyncMock(
            side_effect=[httpx.ConnectError("Connection failed"), ok]
        )
        plugin._client = mock_client

        await plugin._verify_domain()

        assert plugin.base_url == "https://aniworld.cc"

    async def test_both_domains_dead_and_no_list_is_unreachable(self) -> None:
        """Without a cache (here) the list is skipped: the search fails."""
        plugin = _make_plugin()
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.head = AsyncMock(
            side_effect=httpx.ConnectError("Connection failed")
        )
        plugin._client = mock_client

        with pytest.raises(PluginUnreachableError):
            await plugin._verify_domain()

        assert mock_client.head.await_count == 2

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
# Cleanup tests
# ---------------------------------------------------------------------------


class TestCleanup:
    async def test_cleanup_closes_client(self) -> None:
        plugin = _make_plugin()
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        plugin._client = mock_client

        await plugin.cleanup()

        mock_client.aclose.assert_awaited_once()
        assert plugin._client is None

    async def test_cleanup_no_client(self) -> None:
        plugin = _make_plugin()
        await plugin.cleanup()
        assert plugin._client is None


# ---------------------------------------------------------------------------
# Episode location (a Stremio request's reference)
# ---------------------------------------------------------------------------


def _season_table(season: int, rows: list[tuple[str, str]]) -> str:
    """A season page's episode rows as the 2026-12 site renders them."""
    body = "".join(
        '<tr class="episode-row">'
        f'<td class="episode-number-cell">{n}</td>'
        '<td class="episode-title-cell">'
        f'<span class="episode-title-ger">{german}</span>'
        f'<span class="episode-title-eng">{english}</span></td>'
        "</tr>"
        for n, (german, english) in enumerate(rows, start=1)
    )
    return f'<table class="episode-table"><tbody>{body}</tbody></table>'


def _series_page(seasons: int) -> str:
    """A series page: the navigation's season links and staffel-1's table."""
    nav = "".join(
        f'<a href="/anime/one-piece/staffel-{n}">Staffel {n}</a>'
        for n in range(1, seasons + 1)
    )
    return (
        "<html><body>"
        '<a class="series-genre-tag" href="/genre/action">Action</a>'
        f'<nav class="season-pills"><a href="/anime/one-piece">Filme</a>{nav}'
        '<a class="series-play-btn" '
        'href="/anime/one-piece/staffel-1/episode-1">Folge 1</a></nav>'
        + _season_table(1, [("Hier kommt Ruffy", f"{_LUFFY} [Episode 001]")])
        + "</body></html>"
    )


_LUFFY = "I'm Luffy! The Man Who Will Become the Pirate King!"
_LABOON = "The First Line of Defense? The Giant Whale Laboon Appears!"
_PROMISE = "A Promise Between Men! Luffy and the Whale Vow to Meet Again!"
_STAFFEL_2 = "<html><body>" + _season_table(
    2,
    [
        ("Ein Bad in Magensäure", f"{_LABOON} [Episode 062]"),
        ("Das Versprechen", "A Promise Between Men! [Episode 063]"),
    ],
)
_ONE_PIECE_HIT = [{"name": "One Piece", "url": "/anime/one-piece"}]


def _locating_plugin(
    cache: AsyncMock | None = None, *, series_page: str | None = None
) -> tuple[Any, list[str]]:
    """A plugin whose site lists One Piece with two seasons, and the paths it
    fetches; a page the site lacks answers 404."""
    plugin: Any = _make_plugin()
    plugin._domain_verified = True
    plugin._cache = cache
    paths: list[str] = []
    pages = {
        "/anime/one-piece": series_page or _series_page(2),
        "/anime/one-piece/staffel-1": _series_page(2),
        "/anime/one-piece/staffel-2": _STAFFEL_2,
    }

    async def _get(url: str, **_kw: Any) -> httpx.Response:
        path = str(url).removeprefix("https://aniworld.to")
        if "api/search/suggest" in path:
            return _make_mock_response(json_data={"shows": _ONE_PIECE_HIT})
        if path.startswith("/r?t="):
            # the play token behind a hoster button, not a page
            return _play_token_response(f"https://voe.sx/e/{path.rsplit('=', 1)[1]}")
        paths.append(path)
        if "/episode-" in path:
            return _make_mock_response(text=_EPISODE_HTML)
        page = pages.get(path)
        return (
            _make_mock_response(text=page)
            if page
            else _make_mock_response(status_code=404)
        )

    client = AsyncMock(spec=httpx.AsyncClient)
    client.get = AsyncMock(side_effect=_get)
    plugin._client = client
    return plugin, paths


class TestLocatesEpisodes:
    _LABOON_REF = EpisodeRef(5, 2, _LABOON, "2001-03-21", absolute=62)

    def test_declares_the_capability(self) -> None:
        assert _make_plugin().locates_episodes is True  # type: ignore[attr-defined]

    def test_the_series_page_names_its_seasons(self) -> None:
        parser = _load_module()._DetailPageParser("https://aniworld.to")
        parser.feed(_series_page(3))

        # the "Filme" link and the episode links are no seasons
        assert parser.seasons == [1, 2, 3]

    async def test_a_located_episode_comes_from_the_sites_page(self) -> None:
        plugin, paths = _locating_plugin()

        with capture_logs() as logs:
            results = await plugin.search(
                "one piece", season=5, episode=2, episode_ref=self._LABOON_REF
            )

        assert len(results) == 1
        assert results[0].metadata == {
            "genres": "Action",
            "cover_url": "",
            "season": 5,
            "episode": 2,
            "site_season": 2,
            "site_episode": 1,
            "episode_located_by": "number",
        }
        assert "/anime/one-piece/staffel-2/episode-1" in paths
        assert not any("/staffel-5/" in path for path in paths)
        located = next(e for e in logs if e["event"] == "aniworld_episode_located")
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

    @pytest.mark.parametrize(
        ("ref", "site_episode", "rule"),
        [
            (EpisodeRef(5, 2, absolute=62), 1, "number"),
            # the site shows no 64, the title confirms its neighbour 63
            (EpisodeRef(5, 3, _PROMISE, absolute=64), 2, "neighbour"),
            (EpisodeRef(5, 2, _LABOON), 1, "title"),
            (EpisodeRef(5, 2, _LABOON.replace("Defense", "Defence")), 1, "fuzzy_title"),
        ],
    )
    async def test_the_located_line_names_the_rule(
        self, ref: EpisodeRef, site_episode: int, rule: str
    ) -> None:
        plugin, _paths = _locating_plugin()

        with capture_logs() as logs:
            results = await plugin.search(
                "one piece", season=ref.season, episode=ref.episode, episode_ref=ref
            )

        assert results[0].metadata["episode_located_by"] == rule
        located = next(e for e in logs if e["event"] == "aniworld_episode_located")
        assert (located["site_episode"], located["located_by"]) == (site_episode, rule)

    async def test_a_partial_series_is_located_by_title_only(self) -> None:
        """The site's "One Piece" is a shorter form of the request's title, as
        Bleach is of the Thousand-Year Blood War: the reference's number
        counts the request's series, the title places the episode."""
        plugin, paths = _locating_plugin()
        ref = EpisodeRef(
            1, 1, _LABOON, absolute=1, titles=("One Piece: Episode of Laboon",)
        )

        with capture_logs() as logs:
            results = await plugin.search(
                "one piece", season=1, episode=1, episode_ref=ref
            )

        assert results[0].metadata["episode_located_by"] == "title"
        assert "/anime/one-piece/staffel-2/episode-1" in paths
        assert "/anime/one-piece/staffel-1/episode-1" not in paths
        located = next(e for e in logs if e["event"] == "aniworld_episode_located")
        assert located["partial"] is True

    async def test_without_a_title_match_a_partial_series_gives_nothing(
        self,
    ) -> None:
        plugin, paths = _locating_plugin()
        ref = EpisodeRef(
            1,
            1,
            "Nothing Like It",
            absolute=1,
            titles=("One Piece: Episode of Laboon",),
        )

        with capture_logs() as logs:
            results = await plugin.search(
                "one piece", season=1, episode=1, episode_ref=ref
            )

        assert results == []
        assert not any("/episode-" in path for path in paths)
        missed = next(e for e in logs if e["event"] == "aniworld_episode_not_located")
        assert missed["partial"] is True

    async def test_the_runners_entry_reaches_the_reference(self) -> None:
        """The runner calls ``isolated_search``: the reference arrives there too
        (the probe of 2026-10-09 found it did not)."""
        plugin, paths = _locating_plugin()

        results = await plugin.isolated_search(
            "one piece", 5000, season=5, episode=2, episode_ref=self._LABOON_REF
        )

        assert len(results) == 1
        assert results[0].metadata["site_episode"] == 1
        assert "/anime/one-piece/staffel-2/episode-1" in paths

    async def test_an_episode_not_located_gives_no_result(self) -> None:
        plugin, paths = _locating_plugin()
        ref = EpisodeRef(9, 9, "Nothing Like It", absolute=999)

        with capture_logs() as logs:
            results = await plugin.search(
                "one piece", season=9, episode=9, episode_ref=ref
            )

        # never the request's numbers on the site's seasons
        assert results == []
        assert not any("/episode-" in path for path in paths)
        missed = next(e for e in logs if e["event"] == "aniworld_episode_not_located")
        assert (
            missed.items()
            >= {
                "slug": "one-piece",
                "season": 9,
                "episode": 9,
                "absolute": 999,
                "rows": 3,
            }.items()
        )

    async def test_without_a_reference_the_page_comes_from_the_numbers(self) -> None:
        plugin, paths = _locating_plugin()

        results = await plugin.search("one piece", season=5, episode=2)

        assert len(results) == 1
        assert results[0].metadata == {
            "genres": "Action",
            "cover_url": "",
            "season": 5,
            "episode": 2,
        }
        assert "/anime/one-piece/staffel-5/episode-2" in paths
        assert not any(path.endswith(("/staffel-1", "/staffel-2")) for path in paths)

    async def test_the_index_is_kept_for_a_week(self) -> None:
        cache = AsyncMock()
        cache.get.return_value = None
        plugin, paths = _locating_plugin(cache)

        await plugin.search(
            "one piece", season=5, episode=2, episode_ref=self._LABOON_REF
        )

        cache.set.assert_awaited_once()
        key, rows = cache.set.await_args.args
        assert key == "aniworld:episodes:v1:one-piece"
        assert cache.set.await_args.kwargs == {"ttl": 7 * 24 * 3600}
        assert rows == [
            [1, 1, "Hier kommt Ruffy", _LUFFY, 1],
            [2, 1, "Ein Bad in Magensäure", _LABOON, 62],
            [2, 2, "Das Versprechen", "A Promise Between Men!", 63],
        ]
        assert paths.count("/anime/one-piece/staffel-2") == 1

        # the next request reads no season page
        cache.get.return_value = rows
        again, paths = _locating_plugin(cache)

        results = await again.search(
            "one piece", season=5, episode=2, episode_ref=self._LABOON_REF
        )

        assert len(results) == 1
        assert paths == [
            "/anime/one-piece",
            "/anime/one-piece/staffel-2/episode-1",
        ]

    async def test_a_series_page_without_season_links_is_one_season(self) -> None:
        plugin, paths = _locating_plugin(series_page=_series_page(0))
        ref = EpisodeRef(
            1, 1, "I'm Luffy! The Man Who's Gonna Be King of the Pirates!", absolute=1
        )

        results = await plugin.search("one piece", season=1, episode=1, episode_ref=ref)

        assert len(results) == 1
        assert results[0].metadata["site_episode"] == 1
        assert "/anime/one-piece/staffel-1" in paths


class TestApostropheQuery:
    """The former /ajax/search answered an empty body for a keyword with an
    apostrophe; the suggest API answers it, the fallback stays."""

    def test_possessive_is_dropped(self) -> None:
        assert (
            _mod._apostrophe_free_query("JoJo's Bizarre Adventure")
            == "Bizarre Adventure"
        )

    def test_curly_apostrophe_is_dropped(self) -> None:
        assert _mod._apostrophe_free_query("Grey\u2019s Anatomy") == "Anatomy"

    def test_query_without_apostrophe_has_no_fallback(self) -> None:
        assert _mod._apostrophe_free_query("Breaking Bad") is None

    def test_every_word_with_apostrophe_has_no_fallback(self) -> None:
        assert _mod._apostrophe_free_query("O'Brien's") is None

    async def test_search_retries_without_apostrophe(self) -> None:
        plugin = _make_plugin()
        plugin._domain_verified = True

        empty_resp = _make_mock_response(json_data={"shows": []})
        jojo_resp = _make_mock_response(json_data={"shows": _AJAX_JOJO_RESPONSE})
        detail_resp = _make_mock_response(text=_DETAIL_HTML)
        episode_resp = _make_mock_response(text=_EPISODE_HTML)

        queue = [empty_resp, jojo_resp]

        def _route_get(url, **_kw):
            target = str(url)
            if "api/search/suggest" in target:
                return queue.pop(0)
            if "/r?t=" in target:
                token = target.rsplit("=", 1)[-1]
                return _play_token_response(f"https://voe.sx/e/{token}")
            return episode_resp if "/episode-" in target else detail_resp

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(side_effect=_route_get)
        plugin._client = mock_client

        results = await plugin.search("JoJo's Bizarre Adventure")

        terms = [
            c.kwargs["params"]["term"]
            for c in mock_client.get.call_args_list
            if "api/search/suggest" in str(c.args[0])
        ]
        assert terms == ["JoJo's Bizarre Adventure", "Bizarre Adventure"]
        assert len(results) == 1
        assert results[0].title == "JoJo's Bizarre Adventure (2012)"


@respx.mock
async def test_a_search_page_that_times_out_is_a_timeout() -> None:
    """A slow site is a timeout in the plugin record, not a search without
    results."""
    respx.get("https://aniworld.to/api/search/suggest").mock(
        side_effect=httpx.ReadTimeout("slow")
    )
    plugin = _make_plugin()
    plugin._client = httpx.AsyncClient()
    plugin._domain_verified = True

    with pytest.raises(TimeoutError):
        await plugin.search("naruto")
