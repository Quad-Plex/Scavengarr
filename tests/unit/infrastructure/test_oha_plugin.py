"""Unit tests for the oha.to plugin."""

from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock

import httpx
import pytest

from scavengarr.domain.entities.stremio import ExternalIds
from scavengarr.domain.plugins.base import PluginUnreachableError
from scavengarr.infrastructure.plugins.constants import search_external_ids

_PLUGIN_PATH = Path(__file__).resolve().parents[3] / "plugins" / "oha.py"


@pytest.fixture()
def oha_mod() -> Iterator[ModuleType]:
    spec = importlib.util.spec_from_file_location("oha_plugin", _PLUGIN_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["oha_plugin"] = mod
    spec.loader.exec_module(mod)
    yield mod
    sys.modules.pop("oha_plugin", None)


def _make_plugin(mod: ModuleType) -> object:
    plug = mod.OhaPlugin()
    plug._domain_verified = True
    return plug


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _json_response(request: httpx.Request, payload: object) -> httpx.Response:
    return httpx.Response(200, content=json.dumps(payload).encode(), request=request)


MOVIE_SOURCES = {
    "sources": [
        {"url": "https://voe.sx/e/abc123", "name": "Server C1", "languages": ["de"]},
        {
            "url": "https://vidsonic.net/e/def456",
            "name": "Server R2",
            "quality": "1080p",
            "languages": ["de"],
        },
        {
            "url": "https://dood.to/e/ghi789",
            "name": "Server A1",
            "quality": "HD",
            "languages": ["en"],
        },
        {"url": "https://vidoza.net/xyz.html", "languages": ["fr"]},
        {"url": "https://voe.sx/e/abc123", "languages": ["de"]},
        {"url": "not-a-url", "languages": ["de"]},
        {"url": "https://supervideo.cc/e/jkl012", "languages": ["de", "en"]},
        {"url": "https://filemoon.to/d/mno345", "languages": ["ja"]},
    ]
}

SERIES_SOURCES = {
    "sources": [
        {"url": "https://voe.sx/e/ep1", "languages": ["de"]},
        {
            "url": "https://dood.yt/w/ep1",
            "quality": "1080p",
            "languages": ["de"],
        },
    ]
}


class TestOhaHelpers:
    def test_hoster_from_url(self, oha_mod: ModuleType) -> None:
        assert oha_mod._hoster_from_url("https://voe.sx/e/abc") == "voe"
        assert oha_mod._hoster_from_url("https://www.dood.yt/w/abc") == "dood"
        assert oha_mod._hoster_from_url("https://watch.gxplayer.xyz/x") == "gxplayer"
        assert oha_mod._hoster_from_url("https://voe.sx./e/abc") == "voe"
        assert oha_mod._hoster_from_url("not a url") == ""
        assert oha_mod._hoster_from_url("ftp://voe.sx/e/abc") == ""
        assert oha_mod._hoster_from_url("https://user@voe.sx/e/abc") == ""
        assert oha_mod._hoster_from_url("http://127.0.0.1/e/abc") == ""

    @pytest.mark.parametrize(
        ("languages", "expected"),
        [
            (["de"], "German"),
            (["de", "en"], "German"),
            (["en"], "English"),
            (["fr"], None),
            (["ja"], None),
            ([], None),
            (None, None),
            ("de", "German"),
            (["EN"], "English"),
            (["de", 7, None], "German"),
            ([7, None], None),
        ],
    )
    def test_language_label(
        self, oha_mod: ModuleType, languages: object, expected: str | None
    ) -> None:
        assert oha_mod._language_label(languages) == expected

    def test_source_id_validates_ids(self, oha_mod: ModuleType) -> None:
        assert oha_mod._source_id(None) == ""
        assert oha_mod._source_id(ExternalIds()) == ""
        assert oha_mod._source_id(ExternalIds(imdb_id="nm0000001")) == ""
        assert oha_mod._source_id(ExternalIds(tmdb_id=0)) == ""
        assert oha_mod._source_id(ExternalIds(tmdb_id=27205)) == "tmdb:27205"
        assert (
            oha_mod._source_id(ExternalIds(imdb_id="tt1375666", tmdb_id=27205))
            == "imdb:tt1375666"
        )

    def test_links_from_sources_filters_and_dedupes(self, oha_mod: ModuleType) -> None:
        links = oha_mod._links_from_sources(MOVIE_SOURCES["sources"])

        assert [link["link"] for link in links] == [
            "https://voe.sx/e/abc123",
            "https://vidsonic.net/e/def456",
            "https://dood.to/e/ghi789",
            "https://supervideo.cc/e/jkl012",
        ]
        assert links[0] == {
            "hoster": "voe",
            "link": "https://voe.sx/e/abc123",
            "language": "German",
        }
        assert links[1]["quality"] == "1080p"
        assert links[2]["quality"] == "HD"
        assert links[2]["language"] == "English"
        assert links[3]["language"] == "German"
        assert "label" not in links[0]

    def test_links_from_sources_rejects_malformed_entries(
        self, oha_mod: ModuleType
    ) -> None:
        links = oha_mod._links_from_sources(
            [
                None,
                "bad",
                {"url": 123, "languages": ["de"]},
                {"url": "https://user@voe.sx/e/userinfo", "languages": ["de"]},
                {"url": "https://voe.sx/e/space here", "languages": ["de"]},
                {"url": "https://voe.sx/e/new\nline", "languages": ["de"]},
                {"url": "http://192.168.1.2/e/private", "languages": ["de"]},
                {
                    "url": " https://voe.sx/e/ok ",
                    "languages": ["de"],
                    "quality": " 1080p ",
                },
                {
                    "url": "https://voe.sx/e/too-big",
                    "languages": ["de"],
                    "quality": "x" * 100,
                },
            ]
        )

        assert links == [
            {
                "hoster": "voe",
                "link": "https://voe.sx/e/ok",
                "language": "German",
                "quality": "1080p",
            },
            {
                "hoster": "voe",
                "link": "https://voe.sx/e/too-big",
                "language": "German",
            },
        ]

    def test_links_from_sources_labels_series_episode(
        self, oha_mod: ModuleType
    ) -> None:
        links = oha_mod._links_from_sources(
            SERIES_SOURCES["sources"], season=2, episode=5
        )

        assert [link["label"] for link in links] == ["2x5 voe", "2x5 dood"]
        assert links[1]["quality"] == "1080p"


class TestOhaPluginAttributes:
    def test_plugin_attributes(self, oha_mod: ModuleType) -> None:
        plug = oha_mod.OhaPlugin()
        assert plug.name == "oha"
        assert plug.provides == "stream"
        assert plug.mode == "httpx"
        assert plug.languages == ["de"]


class TestOhaSearch:
    @pytest.mark.asyncio
    async def test_movie_by_imdb_id(self, oha_mod: ModuleType) -> None:
        plug = _make_plugin(oha_mod)
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return _json_response(request, MOVIE_SOURCES)

        plug._client = _client(handler)
        token = search_external_ids.set(
            ExternalIds(imdb_id="tt1375666", tmdb_id=27205, content_type="movie")
        )
        try:
            results = await plug.search("Inception", category=2000)
        finally:
            search_external_ids.reset(token)
            await plug.cleanup()

        assert seen == ["https://oha.to/vod/source/video/imdb:tt1375666.json"]
        assert len(results) == 1
        result = results[0]
        assert result.title == "Inception"
        assert result.category == 2000
        assert result.source_url == "https://oha.to/"
        assert result.metadata["imdb_id"] == "tt1375666"
        assert result.metadata["tmdb_id"] == "27205"
        assert "season" not in result.metadata
        assert len(result.download_links) == 4
        assert result.download_link == "https://voe.sx/e/abc123"
        assert result.download_links[1] == {
            "hoster": "vidsonic",
            "link": "https://vidsonic.net/e/def456",
            "language": "German",
            "quality": "1080p",
        }

    @pytest.mark.asyncio
    async def test_series_by_imdb_id_filters_episode(self, oha_mod: ModuleType) -> None:
        plug = _make_plugin(oha_mod)
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return _json_response(request, SERIES_SOURCES)

        plug._client = _client(handler)
        token = search_external_ids.set(
            ExternalIds(imdb_id="tt0903747", tmdb_id=1396, content_type="series")
        )
        try:
            results = await plug.search(
                "Breaking Bad", category=5000, season=1, episode=1
            )
        finally:
            search_external_ids.reset(token)
            await plug.cleanup()

        assert seen == ["https://oha.to/vod/source/series/imdb:tt0903747:1:1.json"]
        assert len(results) == 1
        result = results[0]
        assert result.category == 5000
        assert result.metadata["season"] == 1
        assert result.metadata["episode"] == 1
        assert [link["label"] for link in result.download_links] == [
            "1x1 voe",
            "1x1 dood",
        ]

    @pytest.mark.asyncio
    async def test_anime_category_falls_back_to_series(
        self, oha_mod: ModuleType
    ) -> None:
        plug = _make_plugin(oha_mod)

        def handler(request: httpx.Request) -> httpx.Response:
            return _json_response(request, SERIES_SOURCES)

        plug._client = _client(handler)
        token = search_external_ids.set(
            ExternalIds(imdb_id="tt0903747", content_type="series")
        )
        try:
            results = await plug.search(
                "Breaking Bad", category=5070, season=1, episode=1
            )
        finally:
            search_external_ids.reset(token)
            await plug.cleanup()

        assert [r.category for r in results] == [5000]
        assert results[0].metadata["imdb_id"] == "tt0903747"

    @pytest.mark.asyncio
    async def test_tmdb_fallback_for_movie_and_series(
        self, oha_mod: ModuleType
    ) -> None:
        plug = _make_plugin(oha_mod)
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return _json_response(request, MOVIE_SOURCES)

        plug._client = _client(handler)
        token = search_external_ids.set(
            ExternalIds(tmdb_id=27205, content_type="movie")
        )
        try:
            results = await plug.search("Inception", category=2000)
        finally:
            search_external_ids.reset(token)

        assert results[0].metadata["tmdb_id"] == "27205"
        assert "imdb_id" not in results[0].metadata

        token = search_external_ids.set(
            ExternalIds(tmdb_id=1396, content_type="series")
        )
        try:
            await plug.search("Breaking Bad", category=5000, season=1, episode=2)
        finally:
            search_external_ids.reset(token)
            await plug.cleanup()

        assert seen == [
            "https://oha.to/vod/source/video/tmdb:27205.json",
            "https://oha.to/vod/source/series/tmdb:1396:1:2.json",
        ]

    @pytest.mark.asyncio
    async def test_without_external_ids_uses_imdb_suggest(
        self, oha_mod: ModuleType
    ) -> None:
        plug = _make_plugin(oha_mod)
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            seen.append(url)
            if "media-imdb.com" in url:
                return _json_response(
                    request,
                    {
                        "d": [
                            {"id": "nm0000001", "l": "Iron Man"},
                            {"id": "tt0371746", "l": "Iron Man", "qid": "movie"},
                        ]
                    },
                )
            return _json_response(request, MOVIE_SOURCES)

        plug._client = _client(handler)
        token = search_external_ids.set(None)
        try:
            results = await plug.search("Iron Man", category=2000)
        finally:
            search_external_ids.reset(token)
            await plug.cleanup()

        assert seen == [
            "https://v2.sg.media-imdb.com/suggestion/i/iron%20man.json",
            "https://oha.to/vod/source/video/imdb:tt0371746.json",
        ]
        assert len(results) == 1
        assert results[0].title == "Iron Man"
        assert results[0].metadata["imdb_id"] == "tt0371746"

    @pytest.mark.asyncio
    async def test_title_only_series_uses_imdb_suggest(
        self, oha_mod: ModuleType
    ) -> None:
        plug = _make_plugin(oha_mod)
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            seen.append(url)
            if "media-imdb.com" in url:
                return _json_response(
                    request,
                    {
                        "d": [
                            {
                                "id": "tt0903747",
                                "l": "Breaking Bad",
                                "qid": "tvSeries",
                            }
                        ]
                    },
                )
            return _json_response(request, SERIES_SOURCES)

        plug._client = _client(handler)
        token = search_external_ids.set(None)
        try:
            results = await plug.search(
                "Breaking Bad", category=5000, season=1, episode=2
            )
        finally:
            search_external_ids.reset(token)
            await plug.cleanup()

        assert seen == [
            "https://v2.sg.media-imdb.com/suggestion/b/breaking%20bad.json",
            "https://oha.to/vod/source/series/imdb:tt0903747:1:2.json",
        ]
        assert [r.metadata["imdb_id"] for r in results] == ["tt0903747"]

    @pytest.mark.asyncio
    async def test_external_ids_without_a_usable_id_use_imdb_suggest(
        self, oha_mod: ModuleType
    ) -> None:
        plug = _make_plugin(oha_mod)
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            seen.append(url)
            if "media-imdb.com" in url:
                return _json_response(
                    request,
                    {"d": [{"id": "tt0133093", "l": "The Matrix", "qid": "movie"}]},
                )
            return _json_response(request, MOVIE_SOURCES)

        plug._client = _client(handler)
        token = search_external_ids.set(ExternalIds(content_type="movie"))
        try:
            results = await plug.search("The Matrix", category=2000)
        finally:
            search_external_ids.reset(token)
            await plug.cleanup()

        assert seen[0] == (
            "https://v2.sg.media-imdb.com/suggestion/t/the%20matrix.json"
        )
        assert len(results) == 1
        assert results[0].metadata["imdb_id"] == "tt0133093"

    @pytest.mark.asyncio
    async def test_without_external_ids_returns_empty_when_suggest_misses(
        self, oha_mod: ModuleType
    ) -> None:
        plug = _make_plugin(oha_mod)
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return _json_response(request, {"d": [{"id": "nm0000001"}]})

        plug._client = _client(handler)
        token = search_external_ids.set(None)
        try:
            results = await plug.search("Unknown", category=2000)
        finally:
            search_external_ids.reset(token)
            await plug.cleanup()

        assert results == []
        assert len(seen) == 1

    @pytest.mark.asyncio
    async def test_empty_query_returns_empty(self, oha_mod: ModuleType) -> None:
        plug = _make_plugin(oha_mod)
        plug._client = AsyncMock()
        token = search_external_ids.set(
            ExternalIds(imdb_id="tt1375666", content_type="movie")
        )
        try:
            assert await plug.search("") == []
            assert await plug.search("   ") == []
        finally:
            search_external_ids.reset(token)
        plug._client.get.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_series_without_season_episode_returns_empty(
        self, oha_mod: ModuleType
    ) -> None:
        plug = _make_plugin(oha_mod)
        plug._client = AsyncMock()
        token = search_external_ids.set(
            ExternalIds(imdb_id="tt0903747", content_type="series")
        )
        try:
            assert await plug.search("Breaking Bad", category=5000) == []
            assert await plug.search("Breaking Bad", category=5000, season=1) == []
            assert (
                await plug.search("Breaking Bad", category=5000, season=-1, episode=1)
                == []
            )
        finally:
            search_external_ids.reset(token)
        plug._client.get.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_series_without_episode_skips_imdb_suggest(
        self, oha_mod: ModuleType
    ) -> None:
        plug = _make_plugin(oha_mod)
        plug._client = AsyncMock()
        token = search_external_ids.set(None)
        try:
            assert await plug.search("Breaking Bad", category=5000) == []
            assert await plug.search("Breaking Bad", category=5000, season=1) == []
        finally:
            search_external_ids.reset(token)
        plug._client.get.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_movie_category_does_not_return_series(
        self, oha_mod: ModuleType
    ) -> None:
        plug = _make_plugin(oha_mod)

        def handler(request: httpx.Request) -> httpx.Response:
            return _json_response(request, SERIES_SOURCES)

        plug._client = _client(handler)
        token = search_external_ids.set(
            ExternalIds(imdb_id="tt0944947", content_type="series")
        )
        try:
            results = await plug.search(
                "Game of Thrones", category=2000, season=1, episode=1
            )
        finally:
            search_external_ids.reset(token)
            await plug.cleanup()

        assert results == []

    @pytest.mark.asyncio
    async def test_404_returns_empty(self, oha_mod: ModuleType) -> None:
        plug = _make_plugin(oha_mod)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, content=b"", request=request)

        plug._client = _client(handler)
        token = search_external_ids.set(
            ExternalIds(imdb_id="tt9999999", content_type="movie")
        )
        try:
            results = await plug.search("Unknown", category=2000)
        finally:
            search_external_ids.reset(token)
            await plug.cleanup()

        assert results == []

    @pytest.mark.asyncio
    async def test_invalid_json_returns_empty(self, oha_mod: ModuleType) -> None:
        plug = _make_plugin(oha_mod)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"not json", request=request)

        plug._client = _client(handler)
        token = search_external_ids.set(
            ExternalIds(imdb_id="tt1375666", content_type="movie")
        )
        try:
            results = await plug.search("Inception", category=2000)
        finally:
            search_external_ids.reset(token)
            await plug.cleanup()

        assert results == []

    @pytest.mark.asyncio
    async def test_malformed_sources_answer_returns_empty(
        self, oha_mod: ModuleType
    ) -> None:
        plug = _make_plugin(oha_mod)

        def handler(request: httpx.Request) -> httpx.Response:
            return _json_response(request, {"sources": {"url": "https://voe.sx/e/x"}})

        plug._client = _client(handler)
        token = search_external_ids.set(
            ExternalIds(imdb_id="tt1375666", content_type="movie")
        )
        try:
            results = await plug.search("Inception", category=2000)
        finally:
            search_external_ids.reset(token)
            await plug.cleanup()

        assert results == []

    @pytest.mark.asyncio
    async def test_source_server_error_is_unreachable(
        self, oha_mod: ModuleType
    ) -> None:
        plug = _make_plugin(oha_mod)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, request=request)

        plug._client = _client(handler)
        token = search_external_ids.set(
            ExternalIds(imdb_id="tt1375666", content_type="movie")
        )
        try:
            with pytest.raises(PluginUnreachableError):
                await plug.search("Inception", category=2000)
        finally:
            search_external_ids.reset(token)
            await plug.cleanup()

    @pytest.mark.asyncio
    async def test_source_timeout_raises_timeout(self, oha_mod: ModuleType) -> None:
        plug = _make_plugin(oha_mod)

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("slow", request=request)

        plug._client = _client(handler)
        token = search_external_ids.set(
            ExternalIds(imdb_id="tt1375666", content_type="movie")
        )
        try:
            with pytest.raises(TimeoutError):
                await plug.search("Inception", category=2000)
        finally:
            search_external_ids.reset(token)
            await plug.cleanup()


class TestOhaDomainVerification:
    @pytest.mark.asyncio
    async def test_get_root_answer_pins_the_mirror(self, oha_mod: ModuleType) -> None:
        plug = oha_mod.OhaPlugin()
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(
            return_value=httpx.Response(
                200, request=httpx.Request("GET", "https://oha.to/")
            )
        )
        plug._client = mock_client

        await plug._verify_domain()

        assert plug.base_url == "https://oha.to"
        assert plug._domain_verified is True
        mock_client.head.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_falls_back_to_next_mirror(self, oha_mod: ModuleType) -> None:
        plug = oha_mod.OhaPlugin()
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(
            side_effect=[
                httpx.ConnectError("down"),
                httpx.Response(200, request=httpx.Request("GET", "https://oha.cx/")),
            ]
        )
        plug._client = mock_client

        await plug._verify_domain()

        assert plug.base_url == "https://oha.cx"
        assert plug._domain_verified is True

    @pytest.mark.parametrize("status", [403, 404, 429, 500])
    @pytest.mark.asyncio
    async def test_rejected_status_is_not_pinned(
        self, oha_mod: ModuleType, status: int
    ) -> None:
        plug = oha_mod.OhaPlugin()
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(
            return_value=httpx.Response(
                status, request=httpx.Request("GET", "https://oha.to/")
            )
        )
        plug._client = mock_client

        with pytest.raises(PluginUnreachableError):
            await plug._verify_domain()

        assert plug._domain_verified is False
        assert mock_client.get.await_count == len(oha_mod._DOMAINS)

    @pytest.mark.asyncio
    async def test_no_mirror_reachable_raises(self, oha_mod: ModuleType) -> None:
        plug = oha_mod.OhaPlugin()
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(
            side_effect=[httpx.ConnectError("down")] * len(oha_mod._DOMAINS)
        )
        plug._client = mock_client

        with pytest.raises(PluginUnreachableError):
            await plug._verify_domain()

        assert plug._domain_verified is False
