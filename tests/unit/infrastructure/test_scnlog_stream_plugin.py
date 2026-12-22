"""Tests for the Scnlog German stream plugin."""

from __future__ import annotations

import asyncio
import importlib.util
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock

import httpx
import pytest

_PLUGIN_PATH = Path(__file__).resolve().parents[3] / "plugins" / "scnlog_stream.py"


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "scnlog_stream_plugin_test", str(_PLUGIN_PATH)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_mod = _load_module()
has_german_51 = _mod.has_german_51
_Plugin = _mod.ScnlogStreamPlugin


@pytest.mark.parametrize(
    "nfo",
    [
        "Audio........: German E-AC-3 640 kb/s - (Dolby 5.1)\n",
        "audio: E-AC-3 @ 640 kb/s (5.1) / German (DE)\n",
        "Audio: Deutsch AC-3 384 kb/s (5.1)\n",
        "Audio: German DTS 768 kb/s 5.1\n",
        "Audio: German AAC 384 kb/s (6 channels)\n",
        "Audio: German Opus 5.1\n",
        "Audio: German E-AC-3 640 kb/s - (Dolby 5.1) | Korean E-AC-3 768 kb/s (5.1)\n",
        "Audio: French E-AC-3 5.1 | German E-AC-3 5.1\n",
        "Audio #1\nFormat : E-AC-3\nChannels : 6\nLanguage : German\n",
        "Audio\nLanguage : German\nFormat : E-AC-3\nChannel layout : L R C LFE Ls Rs\n",
        "Audio: Deutsch E-AC-3 640 kb/s (6 Kanäle)\n",
        "Audio:\n#1\nLanguage: German\nFormat: E-AC-3\nChannels: 6\n"
        "#2\nLanguage: English\nFormat: E-AC-3\nChannels: 6\n",
    ],
)
def test_has_german_51_accepts_german_51_audio(nfo: str) -> None:
    assert has_german_51(nfo) is True


@pytest.mark.parametrize(
    "nfo",
    [
        "Audio: German AAC 160 kb/s @ 2.0\n",
        "Audio: French E-AC-3 640 kb/s - (Dolby 5.1) | English AAC 2.0\n",
        "Audio: French E-AC-3 5.1 | German AAC 2.0\n",
        "Audio: German AAC 2.0 | French E-AC-3 5.1\n",
        "Audio: English E-AC-3 640 kb/s (5.1) / English\n",
        "Audio: German E-AC-3 128 kb/s @ 2.0\n",
        "Untertitel: German 5.1 forced\n",
        "Audio #1\nFormat : AAC\nChannels : 2\nLanguage : German\n"
        "Audio #2\nFormat : E-AC-3\nChannels : 6\nLanguage : English\n",
        "Audio:\n#1 German AAC 2.0\n#2 English E-AC-3 5.1\n",
        "<!DOCTYPE html><html><title>German 5.1 Audio</title></html>\n",
        "",
    ],
)
def test_has_german_51_rejects_other_audio(nfo: str) -> None:
    assert has_german_51(nfo) is False


def test_plugin_metadata() -> None:
    plugin = _Plugin()
    assert plugin.name == "scnlog_stream"
    assert plugin.provides == "stream"
    assert plugin.languages == ["de", "en"]


@pytest.mark.asyncio()
async def test_search_returns_valid_streams_and_labels_5_1_bonus() -> None:
    plugin = _Plugin()
    plugin._ensure_client = AsyncMock()  # type: ignore[method-assign]
    plugin._verify_domain = AsyncMock()  # type: ignore[method-assign]
    rows = [
        {
            "detail_url": "/foreign/good/",
            "title": "Good.S01E01.German.DL.1080p",
        },
        {
            "detail_url": "/foreign/wrong-episode/",
            "title": "Good.S01E02.German.DL.1080p",
        },
        {
            "detail_url": "/foreign/stereo/",
            "title": "Good.S01E01.Stereo.German.DL.1080p",
        },
        {
            "detail_url": "/foreign/nomirror/",
            "title": "Good.S01E01.NoMirror.German.DL.1080p",
        },
    ]
    plugin._paginate_search = AsyncMock(return_value=rows)  # type: ignore[method-assign]

    good_title = "Good.S01E01.German.DL.1080p.AC3.x264-GRP"
    details = {
        "https://scnlog.me/foreign/good/": (
            good_title,
            [
                {
                    "hoster": "multiup",
                    "link": "https://multiup.io/download/" + "a" * 32 + "/Good.mkv",
                },
                {
                    "hoster": "nitroflare",
                    "link": "https://nitroflare.com/view/x/Good.mkv",
                },
            ],
        ),
        "https://scnlog.me/foreign/stereo/": (
            "Good.S01E01.Stereo.German.DL.1080p.x264-GRP",
            [
                {
                    "hoster": "multiup",
                    "link": "https://multiup.io/download/" + "b" * 32 + "/Stereo.mkv",
                }
            ],
        ),
        "https://scnlog.me/foreign/nomirror/": (
            "Good.S01E01.NoMirror.German.DL.1080p.x264-GRP",
            [
                {
                    "hoster": "nitroflare",
                    "link": "https://nitroflare.com/view/y/NoMirror.mkv",
                }
            ],
        ),
    }
    plugin._scrape_detail = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda url: details[url]
    )
    nfos = {
        good_title: "Audio: German E-AC-3 640 kb/s (Dolby 5.1)\n",
        "Good.S01E01.Stereo.German.DL.1080p.x264-GRP": (
            "Audio: German AAC 160 kb/s @ 2.0\n"
        ),
    }
    plugin._nfo = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda title: nfos.get(title)
    )

    results = await plugin.search("Good", category=5000, season=1, episode=1)

    assert len(results) == 2
    result = results[0]
    assert result.title == good_title
    assert result.release_name == good_title
    assert result.download_link.startswith("https://multiup.io/download/")
    assert result.download_links == [
        {
            "hoster": "multiup",
            "link": result.download_link,
            "audio_layout": "5.1",
        }
    ]
    assert result.metadata["audio_layout"] == "5.1"
    assert result.category == 5020

    stereo = results[1]
    assert stereo.title == "Good.S01E01.Stereo.German.DL.1080p.x264-GRP"
    assert stereo.download_link.startswith("https://multiup.io/download/")
    assert stereo.download_links == [
        {"hoster": "multiup", "link": stereo.download_link}
    ]
    assert stereo.metadata == {}
    assert stereo.category == 5020

    scraped = [call.args[0] for call in plugin._scrape_detail.await_args_list]
    assert "https://scnlog.me/foreign/wrong-episode/" not in scraped
    assert "https://scnlog.me/foreign/good/" in scraped
    assert "https://scnlog.me/foreign/stereo/" in scraped


@pytest.mark.asyncio()
async def test_movie_search_uses_movies_section_and_skips_non_german() -> None:
    plugin = _Plugin()
    plugin._ensure_client = AsyncMock()  # type: ignore[method-assign]
    plugin._verify_domain = AsyncMock()  # type: ignore[method-assign]
    paths: list[str] = []
    queries: list[str] = []

    async def paginate(
        query: str, path: str, category: int | None
    ) -> list[dict[str, str]]:
        paths.append(path)
        queries.append(query)
        if path == "movies/":
            return [
                {
                    "detail_url": "/movies/german-film/",
                    "title": "Good.Film.2024.German.DL.1080p",
                },
                {
                    "detail_url": "/movies/english-film/",
                    "title": "Good.Film.2024.1080p.WEB",
                },
            ]
        return []

    plugin._paginate_search = paginate  # type: ignore[method-assign]
    plugin._scrape_detail = AsyncMock(  # type: ignore[method-assign]
        return_value=(
            "Good.Film.2024.German.DL.1080p",
            [
                {
                    "hoster": "multiup",
                    "link": "https://multiup.io/download/" + "c" * 32 + "/Good.mkv",
                }
            ],
        )
    )
    plugin._nfo = AsyncMock(  # type: ignore[method-assign]
        return_value="Audio: German DTS-HD MA 5.1 @ 1846 kb/s\n"
    )

    results = await plugin.search("Good Film", category=2000)

    assert sorted(paths) == ["foreign/german/", "movies/", "movies/"]
    assert sorted(queries) == [
        "Good Film",
        "Good Film Deutsch",
        "Good Film German",
    ]
    assert len(results) == 1
    assert results[0].category == 2000
    assert results[0].metadata["audio_layout"] == "5.1"
    scraped = [call.args[0] for call in plugin._scrape_detail.await_args_list]
    assert scraped == ["https://scnlog.me/movies/german-film/"]


@pytest.mark.asyncio()
async def test_movie_search_falls_back_to_deutsch_query() -> None:
    plugin = _Plugin()
    plugin._ensure_client = AsyncMock()  # type: ignore[method-assign]
    plugin._verify_domain = AsyncMock()  # type: ignore[method-assign]
    queries: list[str] = []

    async def paginate(
        query: str, path: str, category: int | None
    ) -> list[dict[str, str]]:
        queries.append(query)
        if path == "movies/" and query.endswith("Deutsch"):
            return [
                {
                    "detail_url": "/movies/deutsch-film/",
                    "title": "Good.Film.2024.Deutsch.DL.1080p",
                }
            ]
        return []

    plugin._paginate_search = paginate  # type: ignore[method-assign]
    plugin._scrape_detail = AsyncMock(  # type: ignore[method-assign]
        return_value=(
            "Good.Film.2024.Deutsch.DL.1080p",
            [
                {
                    "hoster": "multiup",
                    "link": "https://multiup.io/download/"
                    + "e" * 32
                    + "/Good.Film.mkv",
                }
            ],
        )
    )
    plugin._nfo = AsyncMock(  # type: ignore[method-assign]
        return_value="Audio: Deutsch DTS 5.1\n"
    )

    results = await plugin.search("Good Film", category=2000)

    assert sorted(queries) == [
        "Good Film",
        "Good Film Deutsch",
        "Good Film German",
    ]
    assert len(results) == 1
    assert results[0].title == "Good.Film.2024.Deutsch.DL.1080p"


@pytest.mark.asyncio()
async def test_series_search_asks_for_episode_and_falls_back() -> None:
    plugin = _Plugin()
    plugin._ensure_client = AsyncMock()  # type: ignore[method-assign]
    plugin._verify_domain = AsyncMock()  # type: ignore[method-assign]
    queries: list[str] = []

    async def paginate(
        query: str, path: str, category: int | None
    ) -> list[dict[str, str]]:
        queries.append(query)
        if query == "Good S01E02":
            return []
        return [
            {
                "detail_url": "/foreign/missing-episode-query/",
                "title": "Good.S01E02.German.DL.1080p",
            }
        ]

    plugin._paginate_search = paginate  # type: ignore[method-assign]
    plugin._scrape_detail = AsyncMock(  # type: ignore[method-assign]
        return_value=(
            "Good.S01E02.German.DL.1080p",
            [
                {
                    "hoster": "multiup",
                    "link": "https://multiup.io/download/" + "f" * 32 + "/Good.mkv",
                }
            ],
        )
    )
    plugin._nfo = AsyncMock(  # type: ignore[method-assign]
        return_value="Audio: German E-AC-3 5.1\n"
    )

    results = await plugin.search("Good", category=5000, season=1, episode=2)

    assert queries == ["Good S01E02", "Good"]
    assert len(results) == 1
    assert results[0].title == "Good.S01E02.German.DL.1080p"


@pytest.mark.asyncio()
async def test_episode_search_uses_padded_episode_in_first_query() -> None:
    plugin = _Plugin()
    plugin._ensure_client = AsyncMock()  # type: ignore[method-assign]
    plugin._verify_domain = AsyncMock()  # type: ignore[method-assign]
    plugin._paginate_search = AsyncMock(return_value=[])  # type: ignore[method-assign]

    assert await plugin.search("Good", category=5000, season=1, episode=2) == []
    assert plugin._paginate_search.await_args_list[0].args[:2] == (
        "Good S01E02",
        "foreign/german/",
    )


@pytest.mark.asyncio()
async def test_multipart_archive_movie_is_skipped() -> None:
    plugin = _Plugin()
    plugin._ensure_client = AsyncMock()  # type: ignore[method-assign]
    plugin._verify_domain = AsyncMock()  # type: ignore[method-assign]
    plugin._paginate_search = AsyncMock(  # type: ignore[method-assign]
        return_value=[
            {
                "detail_url": "/movies/archive-film/",
                "title": "Film.2024.German.DL.1080p.BluRay",
            }
        ]
    )
    plugin._scrape_detail = AsyncMock(  # type: ignore[method-assign]
        return_value=(
            "Film.2024.German.DL.1080p.BluRay",
            [
                {
                    "hoster": "multiup",
                    "link": "https://multiup.io/download/"
                    + "d" * 32
                    + "/Film.German.DL.1080p.BluRay.part01.rar",
                }
            ],
        )
    )
    plugin._nfo = AsyncMock(  # type: ignore[method-assign]
        return_value="Audio: German DTS-HD MA 5.1\n"
    )
    assert await plugin.search("Film", category=2000) == []
    assert plugin._nfo.await_count == 0


@pytest.mark.asyncio()
async def test_movie_picks_playable_multiup_link_after_archive() -> None:
    plugin = _Plugin()
    plugin._ensure_client = AsyncMock()  # type: ignore[method-assign]
    plugin._verify_domain = AsyncMock()  # type: ignore[method-assign]
    plugin._paginate_search = AsyncMock(  # type: ignore[method-assign]
        return_value=[
            {
                "detail_url": "/movies/mixed-mirrors/",
                "title": "Film.2024.German.DL.1080p",
            }
        ]
    )
    plugin._scrape_detail = AsyncMock(  # type: ignore[method-assign]
        return_value=(
            "Film.2024.German.DL.1080p",
            [
                {
                    "hoster": "multiup",
                    "link": "https://multiup.io/download/"
                    + "a" * 32
                    + "/Film.part1.rar",
                },
                {
                    "hoster": "multiup",
                    "link": "https://multiup.io/download/" + "b" * 32 + "/Film.mkv",
                },
            ],
        )
    )
    plugin._nfo = AsyncMock(  # type: ignore[method-assign]
        return_value="Audio: German DTS 5.1\n"
    )

    results = await plugin.search("Film", category=2000)

    assert len(results) == 1
    assert results[0].download_link.endswith("/Film.mkv")
    assert results[0].download_links == [
        {
            "hoster": "multiup",
            "link": results[0].download_link,
            "audio_layout": "5.1",
        }
    ]


@pytest.mark.asyncio()
async def test_multipart_r01_archive_movie_is_skipped() -> None:
    plugin = _Plugin()
    plugin._ensure_client = AsyncMock()  # type: ignore[method-assign]
    plugin._verify_domain = AsyncMock()  # type: ignore[method-assign]
    plugin._paginate_search = AsyncMock(  # type: ignore[method-assign]
        return_value=[
            {
                "detail_url": "/movies/archive-r01/",
                "title": "Film.2024.German.DL.1080p",
            }
        ]
    )
    plugin._scrape_detail = AsyncMock(  # type: ignore[method-assign]
        return_value=(
            "Film.2024.German.DL.1080p",
            [
                {
                    "hoster": "multiup",
                    "link": "https://multiup.io/download/" + "c" * 32 + "/Film.r01",
                }
            ],
        )
    )
    plugin._nfo = AsyncMock(  # type: ignore[method-assign]
        return_value="Audio: German DTS 5.1\n"
    )
    assert await plugin.search("Film", category=2000) == []
    assert plugin._nfo.await_count == 0


@pytest.mark.asyncio()
async def test_download_only_category_returns_empty_without_requests() -> None:
    plugin = _Plugin()
    plugin._ensure_client = AsyncMock()  # type: ignore[method-assign]
    plugin._verify_domain = AsyncMock()  # type: ignore[method-assign]
    plugin._paginate_search = AsyncMock()  # type: ignore[method-assign]

    for category in (3000, 4000, 7020, 8000):
        assert await plugin.search("Anything", category=category) == []

    plugin._ensure_client.assert_not_awaited()
    plugin._verify_domain.assert_not_awaited()
    plugin._paginate_search.assert_not_awaited()


@pytest.mark.asyncio()
async def test_movie_search_does_not_starve_foreign_rows() -> None:
    plugin = _Plugin()
    plugin._ensure_client = AsyncMock()  # type: ignore[method-assign]
    plugin._verify_domain = AsyncMock()  # type: ignore[method-assign]
    movie_rows = [
        {
            "detail_url": f"/movies/bad-{index}/",
            "title": f"Good.Film.2024.Bad{index}.German.DL.1080p",
        }
        for index in range(55)
    ]
    foreign_row = {
        "detail_url": "/foreign/good/",
        "title": "Good.Film.2024.German.DL.1080p",
    }

    async def paginate(
        query: str, path: str, category: int | None
    ) -> list[dict[str, str]]:
        return movie_rows if path == "movies/" else [foreign_row]

    async def scrape(url: str) -> tuple[str, list[dict[str, str]]]:
        if url.endswith("/foreign/good/"):
            return (
                foreign_row["title"],
                [
                    {
                        "hoster": "multiup",
                        "link": "https://multiup.io/download/"
                        + "a" * 32
                        + "/Good.Film.mkv",
                    }
                ],
            )
        return "", []

    plugin._paginate_search = paginate  # type: ignore[method-assign]
    plugin._scrape_detail = AsyncMock(side_effect=scrape)  # type: ignore[method-assign]
    plugin._nfo = AsyncMock(  # type: ignore[method-assign]
        return_value="Audio: German E-AC-3 5.1\n"
    )

    results = await plugin.search("Good Film", category=2000)

    assert len(results) == 1
    assert results[0].title == foreign_row["title"]


@pytest.mark.asyncio()
async def test_series_episode_query_with_only_invalid_rows_falls_back_to_base() -> None:
    plugin = _Plugin()
    plugin._ensure_client = AsyncMock()  # type: ignore[method-assign]
    plugin._verify_domain = AsyncMock()  # type: ignore[method-assign]
    queries: list[str] = []

    async def paginate(
        query: str, path: str, category: int | None
    ) -> list[dict[str, str]]:
        queries.append(query)
        if query == "Good S01E02":
            return [
                {
                    "detail_url": "/foreign/invalid-episode/",
                    "title": "Good.S01E02.German.DL.1080p.INVALID",
                }
            ]
        return [
            {
                "detail_url": "/foreign/valid-fallback/",
                "title": "Good.S01E02.German.DL.1080p.VALID",
            }
        ]

    async def scrape(url: str) -> tuple[str, list[dict[str, str]]]:
        if url.endswith("/foreign/valid-fallback/"):
            return (
                "Good.S01E02.German.DL.1080p.VALID",
                [
                    {
                        "hoster": "multiup",
                        "link": "https://multiup.io/download/" + "b" * 32 + "/Good.mkv",
                    }
                ],
            )
        return ("Good.S01E02.German.DL.1080p.INVALID", [])

    plugin._paginate_search = paginate  # type: ignore[method-assign]
    plugin._scrape_detail = AsyncMock(side_effect=scrape)  # type: ignore[method-assign]
    plugin._nfo = AsyncMock(  # type: ignore[method-assign]
        return_value="Audio: German E-AC-3 5.1\n"
    )

    results = await plugin.search("Good", category=5000, season=1, episode=2)

    assert queries == ["Good S1E02".replace("S1", "S01"), "Good"]
    assert len(results) == 1
    assert results[0].title == "Good.S01E02.German.DL.1080p.VALID"


@pytest.mark.asyncio()
async def test_nfo_is_fetched_once_per_title() -> None:
    plugin = _Plugin()
    plugin._fetch_text = AsyncMock(  # type: ignore[method-assign]
        return_value="Audio: German E-AC-3 5.1\n"
    )

    first = await plugin._nfo("Release.Name")
    second = await plugin._nfo("Release.Name")

    assert first == second == "Audio: German E-AC-3 5.1\n"
    plugin._fetch_text.assert_awaited_once()


@pytest.mark.asyncio()
async def test_nfo_does_not_cache_a_failed_fetch() -> None:
    plugin = _Plugin()
    plugin._fetch_text = AsyncMock(  # type: ignore[method-assign]
        side_effect=[None, "Audio: German E-AC-3 5.1\n"]
    )

    assert await plugin._nfo("Release.Name") is None
    assert await plugin._nfo("Release.Name") == "Audio: German E-AC-3 5.1\n"
    assert plugin._fetch_text.await_count == 2


@pytest.mark.asyncio()
async def test_nfo_cache_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_mod, "_NFO_CACHE_MAX", 2)
    plugin = _Plugin()
    calls: list[str] = []

    async def fetch(url: str, context: str | None = None) -> str:
        calls.append(url)
        return f"nfo:{url.rsplit('=', 1)[-1]}"

    plugin._fetch_text = fetch  # type: ignore[method-assign]

    assert await plugin._nfo("A") == "nfo:A"
    assert await plugin._nfo("B") == "nfo:B"
    assert await plugin._nfo("C") == "nfo:C"  # evicts A
    assert await plugin._nfo("A") == "nfo:A"  # fetched again
    assert len(calls) == 4


class _FakeSite:
    """scnlog.me over HTTP: counts the requests by kind and the open ones."""

    def __init__(
        self,
        titles: Callable[[str, str, int], list[str]],
        *,
        pages: int = 1,
        mirrors: bool = True,
    ) -> None:
        self._titles = titles
        self._pages = pages
        self._mirrors = mirrors
        self.calls: Counter[str] = Counter()
        self.scraped: list[str] = []
        self.max_open: Counter[str] = Counter()
        self._open: Counter[str] = Counter()

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self._handle))

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        path = request.url.path
        kind = "nfo" if path == "/nfo" else "search" if "s" in params else "detail"
        # Detail pages and NFOs share one limit
        group = "search" if kind == "search" else "release"
        self.calls[kind] += 1
        self._open[group] += 1
        self.max_open[group] = max(self.max_open[group], self._open[group])
        for _ in range(20):  # let every request that may start do so
            await asyncio.sleep(0)
        self._open[group] -= 1
        if kind == "nfo":
            return httpx.Response(200, text="Audio: German E-AC-3 5.1\n")
        if kind == "detail":
            return httpx.Response(200, text=self._detail(path))
        page = int(params.get("page", "1"))
        return httpx.Response(200, text=self._listing(path, params["s"], page))

    def _detail(self, path: str) -> str:
        title = path.strip("/").split("/")[-1]
        self.scraped.append(title)
        link = f"https://multiup.io/download/{'a' * 32}/{title}.mkv"
        href = link if self._mirrors else "https://nitroflare.com/view/x"
        return (
            f'<h1 class="single-title">{title}</h1>'
            f'<div class="download"><a href="{href}">{href}</a></div>'
        )

    def _listing(self, path: str, query: str, page: int) -> str:
        rows = "".join(
            f'<div class="title"><a href="{path}{title}/">{title}</a></div>'
            for title in self._titles(path, query, page)
        )
        following = httpx.QueryParams({"s": query, "page": page + 1})
        link = f'<a class="next pg" href="{path}?{following}">Next</a>'
        return rows + (link if page < self._pages else "")


_MOVIE = {"category": 2000}
_SERIES = {"category": 5000, "season": 1, "episode": 1}


def _release(name: str, request: dict[str, int]) -> str:
    episode = ".S01E01" if "season" in request else ""
    return f"{name}{episode}.German.1080p"


@pytest.mark.asyncio()
@pytest.mark.parametrize("request_args", [_MOVIE, _SERIES], ids=["movie", "series"])
async def test_unrelated_rows_get_no_detail_page_and_no_nfo(
    request_args: dict[str, int],
) -> None:
    wanted = _release("Good.Film", request_args)
    unrelated = [_release(f"Other.Title.{n}", request_args) for n in range(30)]
    site = _FakeSite(lambda path, query, page: [*unrelated, wanted])
    plugin = _Plugin()
    async with site.client() as plugin._client:
        results = await plugin.search("Good Film", **request_args)

    assert {result.title for result in results} == {wanted}
    assert set(site.scraped) == {wanted}
    assert site.calls["nfo"] == len(results)


@pytest.mark.asyncio()
@pytest.mark.parametrize("request_args", [_MOVIE, _SERIES], ids=["movie", "series"])
async def test_only_unrelated_rows_cost_a_few_detail_pages(
    request_args: dict[str, int],
) -> None:
    site = _FakeSite(
        lambda path, query, page: [
            _release(f"Other.Title.{page}x{n}", request_args) for n in range(20)
        ],
        pages=10,
    )
    plugin = _Plugin()
    plugin._max_results = 100
    async with site.client() as plugin._client:
        await plugin.search("Good Film", **request_args)

    # relevant_hits() lets the site's first three hits through
    assert site.calls["detail"] <= 3
    assert site.calls["nfo"] <= 3


@pytest.mark.asyncio()
@pytest.mark.parametrize("mirrors", [True, False], ids=["mirrors", "no-mirrors"])
@pytest.mark.parametrize("request_args", [_MOVIE, _SERIES], ids=["movie", "series"])
async def test_one_search_loads_at_most_twenty_detail_pages(
    request_args: dict[str, int], mirrors: bool
) -> None:
    def titles(path: str, query: str, page: int) -> list[str]:
        kind = query.replace(" ", ".")
        return [_release(f"Good.Film.{kind}.{n}", request_args) for n in range(60)]

    site = _FakeSite(titles, mirrors=mirrors)
    plugin = _Plugin()
    async with site.client() as plugin._client:
        results = await plugin.search("Good Film", **request_args)

    assert site.calls["detail"] == 20
    assert site.calls["nfo"] == len(results) == (20 if mirrors else 0)


@pytest.mark.asyncio()
async def test_long_movie_names_of_the_german_section_are_scraped() -> None:
    def titles(path: str, query: str, page: int) -> list[str]:
        if path == "/movies/":
            return [f"Good.Film.{n}.German" for n in range(60)]
        return ["Good.Film.2024.Extended.Cut.German.DL.1080p.BluRay.x264-GRP"]

    site = _FakeSite(titles)
    plugin = _Plugin()
    async with site.client() as plugin._client:
        await plugin.search("Good Film", category=2000)

    assert "Good.Film.2024.Extended.Cut.German.DL.1080p.BluRay.x264-GRP" in site.scraped


@pytest.mark.asyncio()
async def test_nfo_is_read_only_for_kept_rows() -> None:
    site = _FakeSite(
        lambda path, query, page: [f"Good.Film.{n}.German" for n in range(3)],
    )
    plugin = _Plugin()
    plugin._max_results = 2
    async with site.client() as plugin._client:
        results = await plugin.search("Good Film", category=2000)

    assert len(results) == 2
    assert site.calls["nfo"] == 2


@pytest.mark.asyncio()
async def test_apostrophe_in_the_query_keeps_every_release() -> None:
    names = [f"Goods.Film.{n}.German.1080p" for n in range(8)]
    site = _FakeSite(lambda path, query, page: names)
    plugin = _Plugin()
    async with site.client() as plugin._client:
        results = await plugin.search("Good's Film", category=2000)

    assert {result.title for result in results} == set(names)


@pytest.mark.asyncio()
async def test_parallel_searches_share_the_request_limit() -> None:
    def titles(path: str, query: str, page: int) -> list[str]:
        name = query.split(" S01E01")[0].replace(" ", ".")
        return [f"{name}.S01E01.German.{n}" for n in range(20)]

    site = _FakeSite(titles)
    plugin = _Plugin()
    plugin._max_concurrent = 3  # a config override comes after the constructor
    async with site.client() as plugin._client:
        await asyncio.gather(
            *(plugin.search(f"Good Show {n}", **_SERIES) for n in range(4))
        )

    assert site.calls["detail"] == 80
    assert site.max_open["release"] == 3
