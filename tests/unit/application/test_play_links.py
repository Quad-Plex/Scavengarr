"""Tests for play links: streams whose plugin names the hoster URL only when
they play (``PlayResolvingPlugin``, ``CachedStreamLink.play_plugin``)."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Mapping
from types import SimpleNamespace

import httpx
import pytest
import structlog.testing
from fastapi import FastAPI

from scavengarr.application.stremio.answer import cache_and_proxy
from scavengarr.application.stremio.resolution import ResolveFlow
from scavengarr.application.stremio.search_progress import SearchProgress
from scavengarr.application.stremio.stream_builder import stream_link_id
from scavengarr.application.use_cases.stremio_links import StremioLinks
from scavengarr.domain.entities.stremio import (
    CachedStreamLink,
    RankedStream,
    ResolvedStream,
    StremioStream,
)
from scavengarr.domain.plugins.base import SearchResult
from scavengarr.domain.ports.telemetry import NO_TELEMETRY
from scavengarr.infrastructure.config.schema import StremioConfig
from scavengarr.infrastructure.persistence.stream_link_cache import (
    _deserialize_link,
    _serialize_link,
)
from scavengarr.infrastructure.stremio.stream_converter import convert_search_results
from scavengarr.interfaces.api.stremio.router import router

_PLAY_URL = "https://site.example/serie/x/staffel-1/episode-1#link=1"
_EMBED = "https://voe.sx/e/abc"
_HLS = "https://cdn.example/hls/master.m3u8"
_FILE = "https://cdn.example/v.mp4"
_ADDON = "http://testserver/api/v1/stremio"


def _play_link(**fields: object) -> CachedStreamLink:
    link = CachedStreamLink(
        stream_id=stream_link_id(_PLAY_URL),
        hoster_url=_PLAY_URL,
        hoster="voe",
        play_plugin="sto",
    )
    return CachedStreamLink(**{**link.__dict__, **fields})


class _Repo:
    def __init__(self, *links: CachedStreamLink) -> None:
        self.links = {link.stream_id: link for link in links}

    async def save(self, link: CachedStreamLink) -> None:
        self.links[link.stream_id] = link

    async def get(self, stream_id: str) -> CachedStreamLink | None:
        return self.links.get(stream_id)


class _Resolver:
    def __init__(self, result: ResolvedStream | None) -> None:
        self.result = result
        self.calls: list[tuple[str, bool]] = []
        self.player_calls = 0

    async def resolve(
        self, url: str, hoster: str = "", *, refresh: bool = False
    ) -> ResolvedStream | None:
        self.calls.append((url, refresh))
        return self.result

    def bound_headers(self, url: str, hoster: str = "") -> tuple[str, ...]:
        return ("user-agent",)

    async def resolve_for_client(
        self, url: str, hoster: str, headers: Mapping[str, str]
    ) -> ResolvedStream | None:
        self.player_calls += 1
        return self.result


class _Site:
    """The plugin's play resolution; counts its link-outs."""

    def __init__(self, target: str | None = _EMBED, *, error: bool = False) -> None:
        self.target = target
        self.error = error
        self.link_outs: list[tuple[str, str]] = []

    async def __call__(self, plugin: str, url: str) -> str | None:
        self.link_outs.append((plugin, url))
        if self.error:
            raise RuntimeError("site broke")
        return self.target


class TestStremioLinks:
    async def test_play_resolves_the_hoster_url_and_keeps_it(self) -> None:
        repo = _Repo(_play_link())
        resolver = _Resolver(ResolvedStream(video_url=_FILE))
        site = _Site()
        links = StremioLinks(repo=repo, resolver=resolver, play_resolve=site)

        current = await links.current(_play_link(), {"user-agent": "player"})

        assert current is not None and current.video_url == _FILE
        assert site.link_outs == [("sto", _PLAY_URL)]
        assert resolver.calls == [(_EMBED, False)]
        assert resolver.player_calls == 0
        assert repo.links[current.stream_id].target_url == _EMBED

    async def test_the_hoster_url_is_kept_when_the_hoster_fails(self) -> None:
        repo = _Repo(_play_link())
        links = StremioLinks(repo=repo, resolver=_Resolver(None), play_resolve=_Site())

        assert await links.current(_play_link()) is None

        assert repo.links[_play_link().stream_id].target_url == _EMBED

    async def test_a_refresh_after_403_does_no_link_out(self) -> None:
        stored = _play_link(target_url=_EMBED, video_url=_FILE, resolved_at=1.0)
        resolver = _Resolver(ResolvedStream(video_url=_FILE))
        site = _Site()
        links = StremioLinks(repo=_Repo(stored), resolver=resolver, play_resolve=site)

        fresh = await links.after_refusal(stored, 403)

        assert fresh is not None
        assert site.link_outs == []
        assert resolver.calls == [(_EMBED, True)]

    async def test_a_failed_play_resolution_is_remembered(self) -> None:
        site = _Site(None)
        resolver = _Resolver(ResolvedStream(video_url=_FILE))
        links = StremioLinks(repo=_Repo(), resolver=resolver, play_resolve=site)

        first = await links.current(_play_link())
        again = await links.current(_play_link())

        assert (first, again) == (None, None)
        assert len(site.link_outs) == 1
        assert resolver.calls == []

    async def test_an_error_of_the_plugin_is_a_logged_failure(self) -> None:
        links = StremioLinks(
            repo=_Repo(),
            resolver=_Resolver(ResolvedStream(video_url=_FILE)),
            play_resolve=_Site(error=True),
        )

        with structlog.testing.capture_logs() as logs:
            assert await links.current(_play_link()) is None

        assert "stremio_link_play_resolve_error" in [e["event"] for e in logs]


class TestAnswer:
    async def test_a_new_list_keeps_the_stored_hoster_url_and_video(self) -> None:
        stored = _play_link(target_url=_EMBED, video_url=_FILE, resolved_at=5.0)
        repo = _Repo(stored)
        ranked = RankedStream(url=_PLAY_URL, hoster="voe", play_plugin="sto")

        await cache_and_proxy(
            [StremioStream(name="n", description="d", url=_PLAY_URL)],
            [ranked],
            {},
            "http://localhost",
            stream_link_repo=repo,
            has_resolver=True,
            user_agent="ua",
        )

        kept = repo.links[stored.stream_id]
        assert (kept.target_url, kept.video_url) == (_EMBED, _FILE)


class TestStorage:
    def test_an_old_record_loads(self) -> None:
        old = json.loads(_serialize_link(CachedStreamLink("sid", _EMBED)))
        del old["play_plugin"], old["target_url"]

        link = _deserialize_link(json.dumps(old))

        assert (link.play_plugin, link.target_url) == ("", "")

    def test_both_fields_are_stored(self) -> None:
        link = _play_link(target_url=_EMBED)

        assert _deserialize_link(_serialize_link(link)) == link


class TestConverter:
    def test_a_play_link_of_a_hoster_without_resolver_is_dropped(self) -> None:
        result = SearchResult(
            title="X",
            download_link=_PLAY_URL,
            download_links=[
                {"hoster": "voe", "link": _PLAY_URL, "resolve": "play"},
                {"hoster": "unknownhost", "link": _PLAY_URL + "2", "resolve": "play"},
            ],
            metadata={"source_plugin": "sto"},
        )

        streams = convert_search_results([result], canonical_hoster={"voe": "voe"}.get)

        assert [(s.hoster, s.play_plugin) for s in streams] == [("voe", "sto")]


class TestBackground:
    async def test_a_play_stream_starts_no_background_run(self) -> None:
        spawned: list[object] = []

        def spawn(coro: object) -> asyncio.Task[None]:
            spawned.append(coro)
            coro.close()  # type: ignore[attr-defined]
            raise AssertionError("no background run expected")

        async def rank(
            results: list[SearchResult], languages: dict[str, str]
        ) -> list[RankedStream]:
            return convert_search_results(results)

        flow = ResolveFlow(
            rank=rank,
            cached_resolution_fn=None,
            telemetry=NO_TELEMETRY,
            config=StremioConfig(),
            spawn=spawn,  # type: ignore[arg-type]
        )
        progress = SearchProgress()
        result = SearchResult(
            title="X",
            download_link=_PLAY_URL,
            download_links=[{"hoster": "voe", "link": _PLAY_URL, "resolve": "play"}],
            metadata={"source_plugin": "sto"},
        )
        progress.add([result], [result])
        progress.finish()

        async def resolve(url: str, hoster: str) -> ResolvedStream | None:
            raise AssertionError("play links are not resolved")

        started = flow.resolve_in_background("key", progress, {}, resolve)

        assert started is False
        assert spawned == []

    async def test_a_result_without_links_still_starts_a_run(self) -> None:
        spawned: list[object] = []

        def spawn(coro: object) -> asyncio.Task[None]:
            spawned.append(coro)
            coro.close()  # type: ignore[attr-defined]
            return asyncio.ensure_future(asyncio.sleep(0))

        async def rank(
            results: list[SearchResult], languages: dict[str, str]
        ) -> list[RankedStream]:
            return convert_search_results(results)

        flow = ResolveFlow(
            rank=rank,
            cached_resolution_fn=None,
            telemetry=NO_TELEMETRY,
            config=StremioConfig(),
            spawn=spawn,  # type: ignore[arg-type]
        )
        progress = SearchProgress()
        result = SearchResult(title="X", download_link="", download_links=[])
        progress.add([result], [result])
        progress.finish()

        async def resolve(url: str, hoster: str) -> ResolvedStream | None:
            return None

        started = flow.resolve_in_background("key", progress, {}, resolve)

        assert started is True
        assert len(spawned) == 1


@pytest.fixture
async def player() -> AsyncIterator[tuple[httpx.AsyncClient, _Repo, _Resolver]]:
    repo = _Repo(_play_link())
    resolver = _Resolver(None)
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.state.config = SimpleNamespace(stremio=StremioConfig())
    app.state.stremio_links = StremioLinks(
        repo=repo, resolver=resolver, play_resolve=_Site()
    )
    async with httpx.AsyncClient() as cdn:
        app.state.http_client = cdn
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), follow_redirects=False
        ) as client:
            yield client, repo, resolver
    await app.state.stremio_links.aclose()


class TestWrongGuess:
    async def test_play_sends_an_hls_result_to_the_playlist(
        self, player: tuple[httpx.AsyncClient, _Repo, _Resolver]
    ) -> None:
        client, _, resolver = player
        resolver.result = ResolvedStream(video_url=_HLS, is_hls=True)
        sid = _play_link().stream_id

        answer = await client.get(f"{_ADDON}/play/{sid}")

        assert answer.status_code == 302
        assert answer.headers["location"] == f"{_ADDON}/proxy/{sid}/scavengarr.m3u8"

    async def test_the_playlist_sends_a_file_to_the_file_proxy(
        self, player: tuple[httpx.AsyncClient, _Repo, _Resolver]
    ) -> None:
        client, _, resolver = player
        resolver.result = ResolvedStream(video_url=_FILE)
        sid = _play_link().stream_id

        answer = await client.get(f"{_ADDON}/proxy/{sid}/scavengarr.m3u8")

        assert answer.status_code == 302
        assert answer.headers["location"] == f"{_ADDON}/proxy/{sid}/file"

    async def test_the_playlist_refuses_a_bound_file_of_another_plugin(
        self, player: tuple[httpx.AsyncClient, _Repo, _Resolver]
    ) -> None:
        client, repo, _ = player
        link = CachedStreamLink(
            stream_id="bound",
            hoster_url=_EMBED,
            hoster="voe",
            video_url=_FILE,
            resolved_at=time.time(),
            address_bound=True,
        )
        await repo.save(link)

        answer = await client.get(f"{_ADDON}/proxy/bound/scavengarr.m3u8")

        assert answer.status_code == 400
        assert answer.json()["error"] == "stream is not an HLS proxy stream"

    async def test_a_failed_play_link_names_another_stream(
        self, player: tuple[httpx.AsyncClient, _Repo, _Resolver]
    ) -> None:
        client, _, _ = player

        answer = await client.get(f"{_ADDON}/play/{_play_link().stream_id}")

        assert answer.status_code == 502
        assert "another stream" in answer.json()["error"]
