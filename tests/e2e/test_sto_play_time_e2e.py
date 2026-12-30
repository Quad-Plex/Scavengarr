"""E2E tests: s.to resolves a hoster link only when its stream plays.

Real parts: the sto plugin, ``StremioStreamUseCase``, ``StremioLinks`` and the
router. ``respx`` plays the site and the CDNs. Fakes stand only at the borders:
the hoster resolver, the browser that passes the link-out gate, the title
lookup and the stream link store (in memory).

The site redirects a link-out (``/r?t=<token>``) only with the episode page as
``Referer``, with a token of the current page and, while it gates link-outs,
for a session that passed the gate. Every test counts the link-outs.
"""

from __future__ import annotations

import gzip
import importlib.util
import re
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlsplit

import httpx
import pytest
import respx
from fastapi import FastAPI

from scavengarr.application.use_cases.stremio_links import StremioLinks
from scavengarr.application.use_cases.stremio_stream import StremioStreamUseCase
from scavengarr.domain.entities.stremio import (
    CachedStreamLink,
    ResolvedStream,
    TitleMatchInfo,
)
from scavengarr.domain.plugins import base as plugin_base
from scavengarr.domain.plugins.base import SearchResult
from scavengarr.domain.ports.browser_fetcher import ClickThrough
from scavengarr.infrastructure.concurrency import ConcurrencyPool
from scavengarr.infrastructure.config.schema import StremioConfig
from scavengarr.infrastructure.plugins.constants import (
    DEFAULT_USER_AGENT,
    search_max_results,
)
from scavengarr.infrastructure.stremio.episode_filter import filter_by_episode
from scavengarr.infrastructure.stremio.stream_converter import convert_search_results
from scavengarr.infrastructure.stremio.stream_sorter import StreamSorter
from scavengarr.infrastructure.stremio.title_matcher import filter_by_title_match
from scavengarr.interfaces.api.stremio.router import router

_ROOT = Path(__file__).resolve().parents[2]
_PAGES = _ROOT / "tests" / "fixtures" / "html" / "sto"

_ADDON = "http://testserver/api/v1/stremio"
_STREAMS_URL = f"{_ADDON}/stream/series/tt3581920:1:1.json"

_SITE = "https://serienstream.to"
_SERIES_URL = f"{_SITE}/serie/the-last-of-us"
_EPISODE_URL = f"{_SERIES_URL}/staffel-1/episode-1"
_LINK_BOX = "button.link-box[data-play-url]"
_NO_REDIRECT_PAGE = "<script>window.parent.postMessage({type: 'frameBridge'})</script>"

_HLS_URL = "https://cdn-voe.example/hls/master.m3u8"
_FILE_URL = "https://cdn-vidoza.example/v.mp4"
_OTHER_FILE_URL = "https://cdn-streamtape.example/v.mp4"
_OTHER_EMBED_URL = "https://streamtape.com/e/other1"
_PLAYLIST = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\nseg1.ts\n#EXT-X-ENDLIST\n"
_VIDEO = b"vidoza-video-bytes"


def _load_sto() -> ModuleType:
    """Load sto.py as the plugin loader does."""
    spec = importlib.util.spec_from_file_location(
        "sto_play_time_plugin", _ROOT / "plugins" / "sto.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_StoPlugin = _load_sto().StoPlugin


def _saved_page(name: str) -> str:
    return gzip.decompress((_PAGES / f"{name}.html.gz").read_bytes()).decode()


# ---------------------------------------------------------------------------
# The site
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Button:
    link_id: str
    provider: str
    language: str
    target: str


_VOE_DE = _Button("1001", "VOE", "Deutsch", "https://voe.sx/e/voede1")
_VIDOZA_DE = _Button(
    "1002", "Vidoza", "Deutsch", "https://vidoza.net/embed-abcdef123456.html"
)
_VOE_EN = _Button("1003", "VOE", "Englisch", "https://voe.sx/e/voeen1")

# The buttons of the saved page
_SAVED_BUTTONS = (
    _Button("23863989", "VOE", "Deutsch", "https://voe.sx/e/real1"),
    _Button("23977423", "VOE", "Englisch", "https://voe.sx/e/real2"),
)


class _Site:
    """serienstream.to with one episode; keeps the token of each link-out."""

    def __init__(self) -> None:
        self.buttons: tuple[_Button, ...] = (_VOE_DE, _VIDOZA_DE, _VOE_EN)
        self.saved_page = False
        self.gated = False
        self.link_outs: list[str] = []
        self.page_reads = 0
        self._generation = 1

    def token(self, button: _Button) -> str:
        return f"tok{self._generation}x{button.link_id}"

    def expire_tokens(self) -> None:
        """From now on the page has other tokens; the old ones are dead."""
        self._generation += 1

    def use_saved_page(self) -> None:
        self.saved_page = True
        self.buttons = _SAVED_BUTTONS

    def mount(self, mock: respx.MockRouter) -> None:
        mock.head(f"{_SITE}/").respond(200)
        mock.get(f"{_SITE}/suche").respond(
            200, text=_saved_page("search-the-last-of-us")
        )
        mock.get(_SERIES_URL).respond(200, text=_saved_page("detail-the-last-of-us"))
        mock.get(_EPISODE_URL).mock(side_effect=self._episode)
        mock.get(f"{_SITE}/r").mock(side_effect=self._link_out)
        mock.get(_HLS_URL).respond(200, text=_PLAYLIST)
        mock.get(_FILE_URL).respond(200, content=_VIDEO)

    def _episode(self, _request: httpx.Request) -> httpx.Response:
        self.page_reads += 1
        return httpx.Response(200, text=self._episode_html())

    def _episode_html(self) -> str:
        if self.saved_page:
            html = _saved_page("episode-the-last-of-us-s01e01")
            for button in self.buttons:
                # The capture scrubbed the tokens
                html, count = re.subn(
                    rf'(data-link-id="{button.link_id}"\s+data-play-url="/r\?t=)'
                    r"scrubbed",
                    rf"\g<1>{self.token(button)}",
                    html,
                )
                assert count == 1
            return html
        boxes = "".join(
            f'<button class="link-box" data-link-id="{button.link_id}" '
            f'data-play-url="/r?t={self.token(button)}" '
            f'data-provider-name="{button.provider}" '
            f'data-language-label="{button.language}"></button>'
            for button in self.buttons
        )
        return f"<html><body>{boxes}</body></html>"

    def _link_out(self, request: httpx.Request) -> httpx.Response:
        token = request.url.params["t"]
        self.link_outs.append(token)
        target = {self.token(b): b.target for b in self.buttons}.get(token)
        referer = request.headers.get("referer", "").partition("#")[0]
        passed = "laravel_session=passed" in request.headers.get("cookie", "")
        if target is None or referer != _EPISODE_URL or (self.gated and not passed):
            return httpx.Response(200, text=_NO_REDIRECT_PAGE)
        return httpx.Response(302, headers={"location": target})


# ---------------------------------------------------------------------------
# The other borders
# ---------------------------------------------------------------------------


class _HosterResolver:
    """Resolves embed URLs by host; keeps the URLs it was asked for."""

    def __init__(self) -> None:
        self.urls: list[str] = []

    async def resolve(
        self, url: str, hoster: str = "", *, refresh: bool = False
    ) -> ResolvedStream | None:
        self.urls.append(url)
        match urlsplit(url).hostname:
            case "voe.sx":
                return ResolvedStream(video_url=_HLS_URL, is_hls=True)
            case "vidoza.net":
                return ResolvedStream(video_url=_FILE_URL)
            case "streamtape.com":
                return ResolvedStream(video_url=_OTHER_FILE_URL)
        return None

    def bound_headers(self, url: str, hoster: str = "") -> tuple[str, ...]:
        return ()

    async def resolve_for_client(
        self, url: str, hoster: str, headers: object
    ) -> ResolvedStream | None:
        return None


class _MemoryLinks:
    """Stream link repository in memory."""

    def __init__(self) -> None:
        self.links: dict[str, CachedStreamLink] = {}

    async def save(self, link: CachedStreamLink) -> None:
        self.links[link.stream_id] = link

    async def get(self, stream_id: str) -> CachedStreamLink | None:
        return self.links.get(stream_id)


class _OtherPlugin:
    """A second plugin, whose hoster link is checked for the list."""

    name = "other"
    provides = "stream"
    default_language = "de"

    async def search(
        self,
        query: str,
        category: int | None = None,
        season: int | None = None,
        episode: int | None = None,
    ) -> list[SearchResult]:
        return [
            SearchResult(
                title="The Last of Us S01E01",
                download_link=_OTHER_EMBED_URL,
                download_links=[
                    {
                        "hoster": "streamtape",
                        "link": _OTHER_EMBED_URL,
                        "language": "Deutsch",
                    }
                ],
                category=5000,
                metadata={"season": 1, "episode": 1},
            )
        ]


# ---------------------------------------------------------------------------
# The addon
# ---------------------------------------------------------------------------


class _Addon:
    """Scavengarr with the sto plugin and the second one, and its player."""

    def __init__(self, cdn: httpx.AsyncClient) -> None:
        self.sto = _StoPlugin()
        self.sto._client = cdn
        self.resolver = _HosterResolver()
        self.repo = _MemoryLinks()
        self._plugins: dict[str, Any] = {"other": _OtherPlugin(), "sto": self.sto}
        self._links: StremioLinks | None = None

        registry = MagicMock()
        registry.get_by_provides.side_effect = lambda p: (
            sorted(self._plugins) if p == "stream" else []
        )
        registry.get.side_effect = self._plugins.__getitem__
        registry.get_languages.return_value = ["de"]
        registry.get_mode.return_value = "httpx"
        tmdb = AsyncMock()
        tmdb.get_title_and_year.return_value = TitleMatchInfo(
            title="The Last of Us", year=2023, content_type="series"
        )
        tmdb.get_title_by_tmdb_id.return_value = "The Last of Us"
        engine = AsyncMock()
        engine.validate_results.side_effect = lambda results: results

        config = StremioConfig()
        self._app = FastAPI()
        self._app.include_router(router, prefix="/api/v1")
        state = self._app.state
        state.config = SimpleNamespace(
            environment="dev", app_name="Scavengarr", stremio=config
        )
        state.plugins = registry
        state.http_client = cdn
        state.stremio_stream_uc = StremioStreamUseCase(
            tmdb=tmdb,
            plugins=registry,
            search_engine=engine,
            config=config,
            sorter=StreamSorter(config),
            convert_fn=convert_search_results,
            filter_fn=filter_by_title_match,
            episode_filter_fn=filter_by_episode,
            user_agent=DEFAULT_USER_AGENT,
            max_results_var=search_max_results,
            stream_link_repo=self.repo,
            resolve_fn=self.resolver.resolve,
            pool=ConcurrencyPool(),
        )
        self._player = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self._app), follow_redirects=False
        )

    async def streams(self) -> list[dict[str, Any]]:
        """The answer to a stream request for the episode."""
        response = await self._player.get(_STREAMS_URL)
        assert response.status_code == 200
        return response.json()["streams"]

    async def play(self, url: str, method: str = "GET") -> httpx.Response:
        """A player's request for *url* of the answer."""
        if self._links is None:
            self._links = StremioLinks(
                repo=self.repo, resolver=self.resolver, play_resolve=self._play_resolve
            )
            self._app.state.stremio_links = self._links
        return await self._player.request(method, url)

    async def aclose(self) -> None:
        if self._links is not None:
            await self._links.aclose()
        await self._player.aclose()

    async def _play_resolve(self, plugin_name: str, url: str) -> str | None:
        return await self._plugins[plugin_name].resolve_at_play(url)


@pytest.fixture
def site() -> Iterator[_Site]:
    fake = _Site()
    with respx.mock(assert_all_called=False) as mock:
        fake.mount(mock)
        yield fake


@pytest.fixture
async def addon(site: _Site) -> AsyncIterator[_Addon]:
    async with httpx.AsyncClient() as cdn:
        running = _Addon(cdn)
        yield running
        await running.aclose()


@pytest.fixture(autouse=True)
def _no_browser_left() -> Iterator[None]:
    yield
    _StoPlugin.set_browser_fetcher(None)


def _browser(result: ClickThrough | None) -> AsyncMock:
    """The browser at the link-out gate: *result* of its pass, None: failed.
    A mock, since the real one drives Chromium against the live widget."""
    fetcher = AsyncMock()
    fetcher.last_solve = MagicMock(return_value=None)
    fetcher.click_through = AsyncMock(return_value=result)
    _StoPlugin.set_browser_fetcher(fetcher)
    return fetcher


def _urls(streams: list[dict[str, Any]], source: str) -> list[str]:
    """The URLs of the streams whose source line is *source* (hoster, site)."""
    return [s["url"] for s in streams if s["description"].endswith(source)]


def _stream_id(url: str) -> str:
    return urlsplit(url).path.split("/")[5]


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------


class TestList:
    async def test_saved_page_keeps_its_streams_without_a_link_out(
        self, site: _Site, addon: _Addon
    ) -> None:
        site.use_saved_page()

        streams = await addon.streams()

        assert site.link_outs == []
        voe = _urls(streams, "VOE · sto")
        assert len(set(voe)) == 2  # German and English
        assert all(url.endswith("/scavengarr.m3u8") for url in voe)
        assert len(_urls(streams, "STREAMTAPE · other")) == 1
        # The other plugin's link is still checked, sto's is never asked for
        assert addon.resolver.urls == [_OTHER_EMBED_URL]

    async def test_each_hoster_gets_its_url_form(
        self, site: _Site, addon: _Addon
    ) -> None:
        streams = await addon.streams()

        assert site.link_outs == []
        voe = _urls(streams, "VOE · sto")
        vidoza = _urls(streams, "VIDOZA · sto")
        assert len(set(voe)) == 2
        assert voe == [f"{_ADDON}/proxy/{_stream_id(u)}/scavengarr.m3u8" for u in voe]
        assert len(vidoza) == 1
        assert vidoza == [f"{_ADDON}/play/{_stream_id(vidoza[0])}"]
        assert len(_urls(streams, "STREAMTAPE · other")) == 1

    async def test_links_name_the_page_and_stay_the_same(
        self, site: _Site, addon: _Addon
    ) -> None:
        [first] = await addon.sto.search("The Last of Us", season=1, episode=1)
        old_tokens = [site.token(button) for button in site.buttons]
        site.expire_tokens()
        [second] = await addon.sto.search("The Last of Us", season=1, episode=1)

        assert site.link_outs == []
        assert [
            (link["hoster"], link["language"], link["resolve"])
            for link in first.download_links
        ] == [
            ("voe", "Deutsch", "play"),
            ("vidoza", "Deutsch", "play"),
            ("voe", "Englisch", "play"),
        ]
        links = [link["link"] for link in first.download_links]
        assert len(set(links)) == 3
        for link in links:
            page, _, fragment = link.partition("#")
            assert page == _EPISODE_URL
            assert fragment
            assert not any(token in link for token in old_tokens)
        assert first.validated_links == links
        assert second.download_links == first.download_links
        assert isinstance(addon.sto, plugin_base.PlayResolvingPlugin)


# ---------------------------------------------------------------------------
# Play
# ---------------------------------------------------------------------------


class TestPlay:
    async def test_voe_serves_its_playlist_after_one_link_out(
        self, site: _Site, addon: _Addon
    ) -> None:
        streams = await addon.streams()
        assert site.link_outs == []
        voe = next(
            url
            for url in _urls(streams, "VOE · sto")
            if addon.repo.links[_stream_id(url)].play_plugin == "sto"
        )

        answers = [await addon.play(voe, m) for m in ("HEAD", "GET", "GET")]

        assert [answer.status_code for answer in answers] == [200, 200, 200]
        assert answers[1].text.startswith("#EXTM3U")
        assert answers[2].text == answers[1].text
        assert len(site.link_outs) == 1
        assert not any(
            urlsplit(u).hostname == "serienstream.to" for u in addon.resolver.urls
        )

    async def test_vidoza_plays_its_file_after_one_link_out(
        self, site: _Site, addon: _Addon
    ) -> None:
        streams = await addon.streams()
        assert site.link_outs == []
        [vidoza] = _urls(streams, "VIDOZA · sto")

        answers = [await addon.play(vidoza, m) for m in ("HEAD", "GET", "GET")]

        file_url = f"{_ADDON}/proxy/{_stream_id(vidoza)}/file"
        assert [(a.status_code, a.headers["location"]) for a in answers] == [
            (302, file_url)
        ] * 3
        video = await addon.play(file_url)
        assert (video.status_code, video.content) == (200, _VIDEO)
        assert site.link_outs == [site.token(_VIDOZA_DE)]
        assert _VIDOZA_DE.target in addon.resolver.urls


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


class TestGatedPlay:
    async def test_play_passes_the_gate_once(self, site: _Site, addon: _Addon) -> None:
        site.gated = True
        # The browser clicks the page's first button, not the played one
        browser = _browser(
            ClickThrough(url=_VOE_DE.target, cookies={"laravel_session": "passed"})
        )
        streams = await addon.streams()
        assert site.link_outs == []
        browser.click_through.assert_not_awaited()
        [vidoza] = _urls(streams, "VIDOZA · sto")

        first = await addon.play(vidoza)
        used = len(site.link_outs)
        second = await addon.play(vidoza)

        assert [first.status_code, second.status_code] == [302, 302]
        browser.click_through.assert_awaited_once()
        assert browser.click_through.await_args.args == (_EPISODE_URL, _LINK_BOX)
        assert _VIDOZA_DE.target in addon.resolver.urls
        assert 1 <= used <= 2  # the gated one and the one after the pass
        assert len(site.link_outs) == used

    @pytest.mark.parametrize("source", ["VOE · sto", "VIDOZA · sto"])
    async def test_failed_pass_names_another_stream(
        self, site: _Site, addon: _Addon, source: str
    ) -> None:
        site.gated = True
        browser = _browser(None)
        streams = await addon.streams()
        assert site.link_outs == []
        url = _urls(streams, source)[0]
        [other] = _urls(streams, "STREAMTAPE · other")

        first = await addon.play(url)
        used = len(site.link_outs)
        again = await addon.play(url)

        assert [first.status_code, again.status_code] == [502, 502]
        assert "another stream" in first.json()["error"].lower()
        assert "another stream" in again.json()["error"].lower()
        assert used >= 1
        assert len(site.link_outs) == used
        browser.click_through.assert_awaited_once()

        played = await addon.play(other)
        assert played.status_code == 302
        assert played.headers["location"] == _OTHER_FILE_URL
        assert len(site.link_outs) == used


# ---------------------------------------------------------------------------
# Expired tokens
# ---------------------------------------------------------------------------


class TestExpiredToken:
    async def test_play_uses_the_token_of_the_page_at_play_time(
        self, site: _Site, addon: _Addon
    ) -> None:
        streams = await addon.streams()
        assert site.link_outs == []
        [vidoza] = _urls(streams, "VIDOZA · sto")
        old_token = site.token(_VIDOZA_DE)
        site.expire_tokens()
        async with httpx.AsyncClient() as visitor:
            refused = await visitor.get(
                f"{_SITE}/r", params={"t": old_token}, headers={"Referer": _EPISODE_URL}
            )
        assert refused.status_code == 200  # no redirect
        site.link_outs.clear()
        reads = site.page_reads

        answer = await addon.play(vidoza)

        assert answer.status_code == 302
        assert site.page_reads == reads + 1
        assert site.token(_VIDOZA_DE) != old_token
        assert site.link_outs == [site.token(_VIDOZA_DE)]
        assert _VIDOZA_DE.target in addon.resolver.urls
