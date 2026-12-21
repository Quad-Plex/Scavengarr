"""Tests for Stremio addon router endpoints."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import structlog
from fastapi import FastAPI
from fastapi.testclient import TestClient

from scavengarr.application.stremio.answer import AnswerSource, StreamAnswer
from scavengarr.application.use_cases.stremio_links import StremioLinks
from scavengarr.domain.entities.stremio import (
    CachedStreamLink,
    ResolvedStream,
    StremioMetaPreview,
    StremioStream,
)
from scavengarr.infrastructure.stremio import hls_proxy
from scavengarr.interfaces.api.stremio.router import (
    _BodyResponse,
    _parse_stream_id,
    router,
)


def _answer(
    streams: list[StremioStream], source: AnswerSource = "search", complete: bool = True
) -> StreamAnswer:
    """The use case's answer: a fresh, complete search unless said otherwise."""
    return StreamAnswer(streams, source, complete, ())


def _make_app(
    *,
    plugin_names: list[str] | None = None,
    stremio_stream_uc: AsyncMock | None = None,
    stremio_catalog_uc: AsyncMock | None = None,
    stream_link_repo: AsyncMock | None = None,
    hoster_resolver_registry: AsyncMock | MagicMock | None = None,
) -> FastAPI:
    """Create a minimal FastAPI app with the stremio router."""
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")

    plugins = MagicMock()
    names = plugin_names or []
    plugins.get_by_provides.return_value = names
    app.state.plugins = plugins

    app.state.stremio_stream_uc = stremio_stream_uc
    app.state.stremio_catalog_uc = stremio_catalog_uc
    if stream_link_repo is not None:
        app.state.stream_link_repo = stream_link_repo
        resolver = hoster_resolver_registry or AsyncMock()
        if isinstance(getattr(resolver, "bound_headers", None), AsyncMock):
            # bound_headers is synchronous: an AsyncMock attribute would
            # return a coroutine; these hosters bind no player headers
            resolver.bound_headers = MagicMock(return_value=())
        app.state.stremio_links = StremioLinks(repo=stream_link_repo, resolver=resolver)
    if hoster_resolver_registry is not None:
        app.state.hoster_resolver_registry = hoster_resolver_registry

    return app


class TestParseStreamId:
    def test_movie_id(self) -> None:
        result = _parse_stream_id("movie", "tt1234567")
        assert result is not None
        assert result.imdb_id == "tt1234567"
        assert result.content_type == "movie"
        assert result.season is None
        assert result.episode is None

    def test_series_id_with_season_episode(self) -> None:
        result = _parse_stream_id("series", "tt1234567:1:5")
        assert result is not None
        assert result.imdb_id == "tt1234567"
        assert result.content_type == "series"
        assert result.season == 1
        assert result.episode == 5

    def test_invalid_prefix(self) -> None:
        result = _parse_stream_id("movie", "nm1234567")
        assert result is None

    def test_invalid_content_type(self) -> None:
        result = _parse_stream_id("channel", "tt1234567")
        assert result is None

    def test_series_without_season_episode(self) -> None:
        result = _parse_stream_id("series", "tt1234567")
        assert result is not None
        assert result.season is None
        assert result.episode is None

    def test_series_non_numeric_season(self) -> None:
        result = _parse_stream_id("series", "tt1234567:abc:5")
        assert result is None

    def test_tmdb_movie_id(self) -> None:
        result = _parse_stream_id("movie", "tmdb:12345")
        assert result is not None
        assert result.imdb_id == "tmdb:12345"
        assert result.content_type == "movie"
        assert result.season is None
        assert result.episode is None

    def test_tmdb_series_id_with_season_episode(self) -> None:
        result = _parse_stream_id("series", "tmdb:67890:2:10")
        assert result is not None
        assert result.imdb_id == "tmdb:67890"
        assert result.content_type == "series"
        assert result.season == 2
        assert result.episode == 10

    def test_tmdb_series_without_season_episode(self) -> None:
        result = _parse_stream_id("series", "tmdb:67890")
        assert result is not None
        assert result.imdb_id == "tmdb:67890"
        assert result.season is None
        assert result.episode is None

    def test_tmdb_invalid_content_type(self) -> None:
        result = _parse_stream_id("channel", "tmdb:12345")
        assert result is None

    def test_tmdb_series_non_numeric_season(self) -> None:
        result = _parse_stream_id("series", "tmdb:12345:abc:5")
        assert result is None

    def test_kitsu_movie_id(self) -> None:
        result = _parse_stream_id("movie", "kitsu:11614")
        assert result is not None
        assert result.imdb_id == "kitsu:11614"
        assert result.content_type == "movie"
        assert result.season is None
        assert result.episode is None

    def test_kitsu_series_id_with_episode(self) -> None:
        # The anime catalog counts episodes absolutely: no season part
        result = _parse_stream_id("series", "kitsu:41982:3")
        assert result is not None
        assert result.imdb_id == "kitsu:41982"
        assert result.content_type == "series"
        assert result.season is None
        assert result.episode == 3

    def test_kitsu_series_without_episode(self) -> None:
        result = _parse_stream_id("series", "kitsu:41982")
        assert result is not None
        assert result.imdb_id == "kitsu:41982"
        assert result.episode is None

    def test_kitsu_non_numeric_episode(self) -> None:
        assert _parse_stream_id("series", "kitsu:41982:abc") is None

    def test_kitsu_with_season_and_episode(self) -> None:
        assert _parse_stream_id("series", "kitsu:41982:1:3") is None


class TestManifestEndpoint:
    def test_lists_no_catalogs_without_catalog_use_case(self) -> None:
        app = _make_app(plugin_names=["hdfilme"], stremio_catalog_uc=None)
        client = TestClient(app)

        data = client.get("/api/v1/stremio/manifest.json").json()

        assert data["catalogs"] == []
        assert data["resources"] == ["stream"]

    def test_catalogs_are_search_only_without_trending(self) -> None:
        # Without a TMDB key only the search works (IMDB Suggest): trending
        # catalogs showed as empty rows on Stremio's board
        catalog_uc = AsyncMock()
        catalog_uc.has_trending = False
        app = _make_app(plugin_names=["hdfilme"], stremio_catalog_uc=catalog_uc)
        client = TestClient(app)

        data = client.get("/api/v1/stremio/manifest.json").json()

        assert [c["name"] for c in data["catalogs"]] == [
            "Scavengarr Movies",
            "Scavengarr Series",
        ]
        assert all(
            c["extra"] == [{"name": "search", "isRequired": True}]
            for c in data["catalogs"]
        )
        assert "catalog" in data["resources"]

    def test_returns_valid_manifest(self) -> None:
        app = _make_app(
            plugin_names=["hdfilme", "kinox"], stremio_catalog_uc=AsyncMock()
        )
        client = TestClient(app)

        resp = client.get("/api/v1/stremio/manifest.json")

        assert resp.status_code == 200
        data = resp.json()
        assert data["id"] == "community.scavengarr"
        assert "movie" in data["types"]
        assert "series" in data["types"]
        assert "stream" in data["resources"]
        assert "catalog" in data["resources"]
        assert "tt" in data["idPrefixes"]
        assert "tmdb:" in data["idPrefixes"]
        assert "kitsu:" in data["idPrefixes"]

    def test_cors_headers(self) -> None:
        app = _make_app()
        client = TestClient(app)

        resp = client.get("/api/v1/stremio/manifest.json")

        assert resp.headers["access-control-allow-origin"] == "*"


class TestCatalogEndpoint:
    def test_returns_empty_when_no_catalog_uc(self) -> None:
        app = _make_app()
        client = TestClient(app)

        resp = client.get(
            "/api/v1/stremio/catalog/movie/scavengarr-trending-movies.json"
        )

        assert resp.status_code == 200
        assert resp.json() == {"metas": []}

    def test_returns_trending_movies(self) -> None:
        catalog_uc = AsyncMock()
        catalog_uc.trending = AsyncMock(
            return_value=[
                StremioMetaPreview(
                    id="tt1234567",
                    type="movie",
                    name="Test Movie",
                    poster="https://image.tmdb.org/t/p/w500/abc.jpg",
                    description="A test movie",
                    release_info="2024",
                    imdb_rating="7.5",
                ),
            ]
        )
        app = _make_app(stremio_catalog_uc=catalog_uc)
        client = TestClient(app)

        resp = client.get(
            "/api/v1/stremio/catalog/movie/scavengarr-trending-movies.json"
        )

        assert resp.status_code == 200
        metas = resp.json()["metas"]
        assert len(metas) == 1
        assert metas[0]["id"] == "tt1234567"
        assert metas[0]["name"] == "Test Movie"

    def test_returns_trending_series(self) -> None:
        catalog_uc = AsyncMock()
        catalog_uc.trending = AsyncMock(
            return_value=[
                StremioMetaPreview(
                    id="tt7654321",
                    type="series",
                    name="Test Show",
                ),
            ]
        )
        app = _make_app(stremio_catalog_uc=catalog_uc)
        client = TestClient(app)

        resp = client.get(
            "/api/v1/stremio/catalog/series/scavengarr-trending-series.json"
        )

        assert resp.status_code == 200
        metas = resp.json()["metas"]
        assert len(metas) == 1
        assert metas[0]["name"] == "Test Show"

    def test_invalid_content_type_returns_empty(self) -> None:
        catalog_uc = AsyncMock()
        app = _make_app(stremio_catalog_uc=catalog_uc)
        client = TestClient(app)

        resp = client.get("/api/v1/stremio/catalog/channel/foo.json")

        assert resp.status_code == 200
        assert resp.json() == {"metas": []}


class TestCatalogSearchEndpoint:
    def test_search_movies(self) -> None:
        catalog_uc = AsyncMock()
        catalog_uc.search = AsyncMock(
            return_value=[
                StremioMetaPreview(
                    id="tt0137523",
                    type="movie",
                    name="Fight Club",
                    poster="https://image.tmdb.org/t/p/w500/poster.jpg",
                ),
            ]
        )
        app = _make_app(stremio_catalog_uc=catalog_uc)
        client = TestClient(app)

        url = (
            "/api/v1/stremio/catalog/movie"
            "/scavengarr-trending-movies/search=Fight Club.json"
        )
        resp = client.get(url)

        assert resp.status_code == 200
        metas = resp.json()["metas"]
        assert len(metas) == 1
        assert metas[0]["name"] == "Fight Club"

    def test_search_series(self) -> None:
        catalog_uc = AsyncMock()
        catalog_uc.search = AsyncMock(
            return_value=[
                StremioMetaPreview(
                    id="tt0903747",
                    type="series",
                    name="Breaking Bad",
                ),
            ]
        )
        app = _make_app(stremio_catalog_uc=catalog_uc)
        client = TestClient(app)

        url = (
            "/api/v1/stremio/catalog/series"
            "/scavengarr-trending-series/search=Breaking Bad.json"
        )
        resp = client.get(url)

        assert resp.status_code == 200
        metas = resp.json()["metas"]
        assert len(metas) == 1
        assert metas[0]["name"] == "Breaking Bad"

    def test_empty_query_returns_empty(self) -> None:
        catalog_uc = AsyncMock()
        catalog_uc.search = AsyncMock(return_value=[])
        app = _make_app(stremio_catalog_uc=catalog_uc)
        client = TestClient(app)

        resp = client.get(
            "/api/v1/stremio/catalog/movie/scavengarr-trending-movies/search= .json"
        )

        assert resp.status_code == 200
        assert resp.json() == {"metas": []}

    def test_no_catalog_uc_returns_empty(self) -> None:
        app = _make_app()
        client = TestClient(app)

        resp = client.get(
            "/api/v1/stremio/catalog/movie/scavengarr-trending-movies/search=Matrix.json"
        )

        assert resp.status_code == 200
        assert resp.json() == {"metas": []}

    def test_cors_headers(self) -> None:
        catalog_uc = AsyncMock()
        catalog_uc.search = AsyncMock(return_value=[])
        app = _make_app(stremio_catalog_uc=catalog_uc)
        client = TestClient(app)

        resp = client.get(
            "/api/v1/stremio/catalog/movie/scavengarr-trending-movies/search=Test.json"
        )

        assert resp.headers["access-control-allow-origin"] == "*"


class TestStreamEndpoint:
    def test_returns_empty_for_invalid_id(self) -> None:
        app = _make_app()
        client = TestClient(app)

        resp = client.get("/api/v1/stremio/stream/movie/nm1234567.json")

        assert resp.status_code == 200
        assert resp.json() == {"streams": []}

    def test_returns_empty_when_no_stream_uc(self) -> None:
        app = _make_app()
        client = TestClient(app)

        resp = client.get("/api/v1/stremio/stream/movie/tt1234567.json")

        assert resp.status_code == 200
        assert resp.json() == {"streams": []}
        assert resp.headers["server-timing"].startswith("stremio;dur=")

    def test_server_timing_measures_the_answer(self) -> None:
        stream_uc = AsyncMock()

        async def slow_answer(*_args: Any, **_kwargs: Any) -> StreamAnswer:
            await asyncio.sleep(0.05)
            return _answer([])

        stream_uc.answer = slow_answer
        app = _make_app(stremio_stream_uc=stream_uc)
        client = TestClient(app)

        resp = client.get("/api/v1/stremio/stream/movie/tt0371746.json")

        duration = float(resp.headers["server-timing"].split("dur=")[1])
        assert duration >= 40

    def test_returns_streams_for_movie(self) -> None:
        stream_uc = AsyncMock()
        stream_uc.answer = AsyncMock(
            return_value=_answer(
                [
                    StremioStream(
                        name="hdfilme HD 1080P",
                        description="German Dub | VOE | 4.5 GB",
                        url="https://voe.sx/e/abc123",
                    ),
                ]
            )
        )

        app = _make_app(stremio_stream_uc=stream_uc)
        client = TestClient(app)

        resp = client.get("/api/v1/stremio/stream/movie/tt0371746.json")

        assert resp.status_code == 200
        streams = resp.json()["streams"]
        assert len(streams) == 1
        assert streams[0]["url"] == "https://voe.sx/e/abc123"
        assert streams[0]["name"] == "hdfilme HD 1080P"
        assert streams[0]["description"] == "German Dub | VOE | 4.5 GB"
        assert resp.headers["server-timing"].startswith("stremio;dur=")
        assert float(resp.headers["server-timing"].split("dur=")[1]) >= 0

    def test_cors_headers_on_stream(self) -> None:
        app = _make_app()
        client = TestClient(app)

        resp = client.get("/api/v1/stremio/stream/movie/tt1234567.json")

        assert resp.headers["access-control-allow-origin"] == "*"
        assert "Server-Timing" in resp.headers["access-control-expose-headers"]

    @pytest.mark.parametrize(
        ("source", "complete", "x_cache"),
        [
            ("search", False, "MISS"),
            ("cache", True, "HIT"),
            ("stale", True, "STALE"),
            ("joined", False, "JOINED"),
        ],
    )
    def test_cache_and_search_complete_headers(
        self, source: AnswerSource, complete: bool, x_cache: str
    ) -> None:
        """Where the answer came from and whether its search still runs
        (continue-cut-searches): a retry knows what to expect."""
        stream_uc = AsyncMock()
        stream_uc.answer = AsyncMock(return_value=_answer([], source, complete))
        app = _make_app(stremio_stream_uc=stream_uc)
        client = TestClient(app)

        resp = client.get("/api/v1/stremio/stream/movie/tt0371746.json")

        assert resp.headers["x-cache"] == x_cache
        assert resp.headers["x-search-complete"] == ("true" if complete else "false")
        assert resp.headers["access-control-allow-origin"] == "*"

    def test_returns_streams_for_tmdb_movie(self) -> None:
        stream_uc = AsyncMock()
        stream_uc.answer = AsyncMock(
            return_value=_answer(
                [
                    StremioStream(
                        name="hdfilme HD 1080P",
                        description="German Dub | VOE | 5.0 GB",
                        url="https://voe.sx/e/xyz789",
                    ),
                ]
            )
        )

        app = _make_app(stremio_stream_uc=stream_uc)
        client = TestClient(app)

        resp = client.get("/api/v1/stremio/stream/movie/tmdb:238.json")

        assert resp.status_code == 200
        streams = resp.json()["streams"]
        assert len(streams) >= 1
        assert "url" in streams[0]
        # Verify the parsed request was passed to use case
        stream_uc.answer.assert_awaited_once()
        call_arg = stream_uc.answer.call_args[0][0]
        assert call_arg.imdb_id == "tmdb:238"
        assert call_arg.content_type == "movie"

    def test_tmdb_series_resolves_with_season_episode(self) -> None:
        stream_uc = AsyncMock()
        stream_uc.answer = AsyncMock(return_value=_answer([]))

        app = _make_app(stremio_stream_uc=stream_uc)
        client = TestClient(app)

        resp = client.get("/api/v1/stremio/stream/series/tmdb:1396:3:7.json")

        assert resp.status_code == 200
        stream_uc.answer.assert_awaited_once()
        call_arg = stream_uc.answer.call_args[0][0]
        assert call_arg.imdb_id == "tmdb:1396"
        assert call_arg.season == 3
        assert call_arg.episode == 7

    def test_series_search_includes_season_episode(self) -> None:
        stream_uc = AsyncMock()
        stream_uc.answer = AsyncMock(return_value=_answer([]))

        app = _make_app(stremio_stream_uc=stream_uc)
        client = TestClient(app)

        resp = client.get("/api/v1/stremio/stream/series/tt0903747:1:1.json")

        assert resp.status_code == 200
        stream_uc.answer.assert_awaited_once()
        call_arg = stream_uc.answer.call_args[0][0]
        assert call_arg.imdb_id == "tt0903747"
        assert call_arg.season == 1
        assert call_arg.episode == 1

    def test_returns_empty_when_no_plugins(self) -> None:
        stream_uc = AsyncMock()
        stream_uc.answer = AsyncMock(return_value=_answer([]))

        app = _make_app(stremio_stream_uc=stream_uc, plugin_names=[])
        client = TestClient(app)

        resp = client.get("/api/v1/stremio/stream/movie/tt0371746.json")

        assert resp.status_code == 200
        assert resp.json() == {"streams": []}


class TestPlayEndpoint:
    def test_redirects_to_resolved_video_url(self) -> None:
        link = CachedStreamLink(
            stream_id="abc123",
            hoster_url="https://voe.sx/e/test",
            title="Iron Man",
            hoster="voe",
        )
        resolved = ResolvedStream(
            video_url="https://delivery.voe.sx/video/abc123.mp4",
        )
        repo = AsyncMock()
        repo.get = AsyncMock(return_value=link)
        registry = AsyncMock()
        registry.resolve = AsyncMock(return_value=resolved)

        app = _make_app(
            stream_link_repo=repo,
            hoster_resolver_registry=registry,
        )
        client = TestClient(app, follow_redirects=False)

        resp = client.get("/api/v1/stremio/play/abc123")

        assert resp.status_code == 302
        assert resp.headers["location"] == "https://delivery.voe.sx/video/abc123.mp4"
        registry.resolve.assert_called_once_with(
            "https://voe.sx/e/test", "voe", refresh=False
        )

    @pytest.mark.parametrize(
        ("video_url", "is_hls", "media_kind"),
        [
            ("https://cdn.test/hls/master.m3u8?t=x", True, "hls"),
            ("https://cdn.test/video/abc.MP4?t=x", False, "file"),
            ("https://cdn.test/get?id=abc", False, "other"),
        ],
    )
    def test_the_redirect_logs_its_media_kind_and_hoster(
        self, video_url: str, is_hls: bool, media_kind: str
    ) -> None:
        link = CachedStreamLink(
            stream_id="abc123",
            hoster_url="https://voe.sx/e/test",
            title="Iron Man",
            hoster="voe",
        )
        repo = AsyncMock()
        repo.get = AsyncMock(return_value=link)
        registry = AsyncMock()
        # The headers make an extension-less URL a video (is_direct_video_url)
        registry.resolve = AsyncMock(
            return_value=ResolvedStream(
                video_url=video_url, is_hls=is_hls, headers={"Referer": "x"}
            )
        )
        client = TestClient(
            _make_app(stream_link_repo=repo, hoster_resolver_registry=registry),
            follow_redirects=False,
        )

        with structlog.testing.capture_logs() as logs:
            resp = client.get("/api/v1/stremio/play/abc123")

        assert resp.status_code == 302
        resolved = [e for e in logs if e["event"] == "stremio_play_resolved"]
        assert len(resolved) == 1
        assert resolved[0]["media_kind"] == media_kind
        assert resolved[0]["hoster"] == "voe"

    def test_head_redirects_too(self) -> None:
        """A streaming server asks with HEAD first; a 405 ended streams in
        error 83 before."""
        link = CachedStreamLink(
            stream_id="abc123",
            hoster_url="https://voe.sx/e/test",
            hoster="voe",
            video_url="https://delivery.voe.sx/video/abc123.mp4",
            resolved_at=time.time(),
        )
        repo = AsyncMock()
        repo.get = AsyncMock(return_value=link)
        registry = AsyncMock()

        app = _make_app(stream_link_repo=repo, hoster_resolver_registry=registry)
        client = TestClient(app, follow_redirects=False)

        resp = client.head("/api/v1/stremio/play/abc123")

        assert resp.status_code == 302
        assert resp.headers["location"] == "https://delivery.voe.sx/video/abc123.mp4"
        registry.resolve.assert_not_awaited()

    def test_a_stale_link_redirects_to_a_new_resolution(self) -> None:
        """Autoplay plays the next episode an hour after Stremio fetched
        it, Continue Watching days later."""
        link = CachedStreamLink(
            stream_id="abc123",
            hoster_url="https://voe.sx/e/test",
            hoster="voe",
            video_url="https://delivery.voe.sx/old.mp4",
            resolved_at=time.time() - 2 * 3600,
        )
        repo = AsyncMock()
        repo.get = AsyncMock(return_value=link)
        registry = AsyncMock()
        registry.resolve = AsyncMock(
            return_value=ResolvedStream(video_url="https://delivery.voe.sx/new.mp4")
        )

        app = _make_app(stream_link_repo=repo, hoster_resolver_registry=registry)
        client = TestClient(app, follow_redirects=False)

        resp = client.get("/api/v1/stremio/play/abc123")

        assert resp.headers["location"] == "https://delivery.voe.sx/new.mp4"
        saved = repo.save.await_args.args[0]
        assert saved.video_url == "https://delivery.voe.sx/new.mp4"

    def test_returns_502_when_resolution_fails(self) -> None:
        link = CachedStreamLink(
            stream_id="abc123",
            hoster_url="https://voe.sx/e/test",
            title="Iron Man",
            hoster="voe",
        )
        repo = AsyncMock()
        repo.get = AsyncMock(return_value=link)
        registry = AsyncMock()
        registry.resolve = AsyncMock(return_value=None)

        app = _make_app(
            stream_link_repo=repo,
            hoster_resolver_registry=registry,
        )
        client = TestClient(app)

        resp = client.get("/api/v1/stremio/play/abc123")

        assert resp.status_code == 502
        assert "could not extract" in resp.json()["error"]

    def test_returns_404_for_unknown_stream_id(self) -> None:
        repo = AsyncMock()
        repo.get = AsyncMock(return_value=None)
        registry = AsyncMock()

        app = _make_app(
            stream_link_repo=repo,
            hoster_resolver_registry=registry,
        )
        client = TestClient(app)

        resp = client.get("/api/v1/stremio/play/nonexistent")

        assert resp.status_code == 404
        assert "expired" in resp.json()["error"]

    def test_returns_503_when_repo_not_configured(self) -> None:
        # No stream_link_repo set on app state
        app = _make_app()
        client = TestClient(app)

        resp = client.get("/api/v1/stremio/play/abc123")

        assert resp.status_code == 503
        assert "not configured" in resp.json()["error"]

    def test_cors_headers_on_play(self) -> None:
        repo = AsyncMock()
        repo.get = AsyncMock(return_value=None)
        registry = AsyncMock()

        app = _make_app(
            stream_link_repo=repo,
            hoster_resolver_registry=registry,
        )
        client = TestClient(app)

        resp = client.get("/api/v1/stremio/play/abc123")

        assert resp.headers["access-control-allow-origin"] == "*"

    def test_cors_headers_on_502(self) -> None:
        link = CachedStreamLink(
            stream_id="abc123",
            hoster_url="https://voe.sx/e/test",
            title="Iron Man",
            hoster="voe",
        )
        repo = AsyncMock()
        repo.get = AsyncMock(return_value=link)
        registry = AsyncMock()
        registry.resolve = AsyncMock(return_value=None)

        app = _make_app(
            stream_link_repo=repo,
            hoster_resolver_registry=registry,
        )
        client = TestClient(app)

        resp = client.get("/api/v1/stremio/play/abc123")

        assert resp.status_code == 502
        assert resp.headers["access-control-allow-origin"] == "*"


class TestProxyFileLink:
    """The file route serves address-bound and idle-reset files only; the
    other links keep their routes."""

    _FILE = "/api/v1/stremio/proxy/abc123/file"

    @staticmethod
    def _client(link: CachedStreamLink | None) -> TestClient:
        repo = AsyncMock()
        repo.get = AsyncMock(return_value=link)
        return TestClient(_make_app(stream_link_repo=repo))

    @pytest.mark.parametrize(
        ("is_hls", "address_bound", "idle_reset"),
        [
            (True, True, False),
            (True, False, True),
            (True, False, False),
            (False, False, False),
        ],
        ids=["hls", "hls-idle-reset", "hls-without-flag", "file-without-flag"],
    )
    def test_other_links_are_refused(
        self, is_hls: bool, address_bound: bool, idle_reset: bool
    ) -> None:
        link = CachedStreamLink(
            stream_id="abc123",
            hoster_url="https://mixdrop.ag/e/test",
            hoster="mixdrop",
            video_url="https://s-delivery.mxdcontent.example/v/abc.mp4",
            is_hls=is_hls,
            resolved_at=time.time(),
            address_bound=address_bound,
            idle_reset=idle_reset,
        )

        resp = self._client(link).get(self._FILE)

        assert resp.status_code == 400

    def test_without_a_link(self) -> None:
        assert self._client(None).get(self._FILE).status_code == 404

    def test_without_the_repository(self) -> None:
        assert TestClient(_make_app()).get(self._FILE).status_code == 503


class TestProxySegmentLog:
    """The segment route logs the stream's first segment answer once, with
    the link's hoster; HEAD logs nothing."""

    def test_the_first_segment_is_logged_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(hls_proxy, "_first_answers", {})
        link = CachedStreamLink(
            stream_id="abc123",
            hoster_url="https://voe.sx/e/test",
            hoster="voe",
            video_url="https://cdn.test/hls/master.m3u8?t=secret",
            is_hls=True,
            resolved_at=time.time(),
        )
        repo = AsyncMock()
        repo.get = AsyncMock(return_value=link)
        app = _make_app(stream_link_repo=repo)

        def _cdn(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, headers={"Content-Type": "video/mp2t"}, content=b"\x47" * 188
            )

        app.state.http_client = httpx.AsyncClient(transport=httpx.MockTransport(_cdn))
        client = TestClient(app)

        with structlog.testing.capture_logs() as logs:
            client.head("/api/v1/stremio/proxy/abc123/seg-1.ts")
            first = client.get("/api/v1/stremio/proxy/abc123/seg-1.ts")
            second = client.get("/api/v1/stremio/proxy/abc123/seg-2.ts")

        assert (first.status_code, second.status_code) == (200, 200)
        logged = [e for e in logs if e["event"] == "hls_proxy_first_answer"]
        assert len(logged) == 1
        assert logged[0]["hoster"] == "voe"
        assert logged[0]["kind"] == "segment"
        assert logged[0]["cdn_host"] == "cdn.test"
        assert logged[0]["first_bytes_hex"] == "47" * 8
        assert [e for e in logs if e["event"] == "proxy_client_abort"] == []


class TestBodyResponse:
    """A proxied body is closed when its transfer ends, the player's
    disconnect included: Starlette leaves a cancelled body to the garbage
    collector."""

    @pytest.mark.asyncio
    async def test_a_disconnect_mid_body_closes_the_generator(self) -> None:
        closed = asyncio.Event()
        gone = asyncio.Event()

        async def _body() -> Any:
            try:
                yield b"first"
                yield b"second"
            finally:
                closed.set()

        async def receive() -> dict[str, Any]:
            await gone.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.body" and message["body"]:
                gone.set()  # the player goes away after the first piece
                await asyncio.sleep(1)

        response = _BodyResponse(content=_body(), media_type="video/mp2t")
        await response({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send)

        assert closed.is_set()
