"""Plugin parsers against pages captured from the live sites.

The other plugin tests feed hand-written HTML shaped like what the parsers
expect, so a parser that drifted from a site's markup still passes them.
These pages are the sites' own (captured 2026-10-01 unless a class names
another date, the per-visitor ``dle_login_hash`` scrubbed, gzipped); the
``.json.gz`` ones are answers of a site's JSON API. Recapture them from a
live run (``scripts/capture_pages.py``) when a site changes its theme or
API, and update the expected values.
"""

from __future__ import annotations

import gzip
import importlib.util
import inspect
import json
import sys
from functools import cache
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from scavengarr.domain.entities.stremio import EpisodeRef, StreamQuality
from scavengarr.infrastructure.plugins import devideosrc
from scavengarr.infrastructure.plugins.episode_index import (
    EpisodeRow,
    SeasonPageParser,
    locate,
)
from scavengarr.infrastructure.stremio.stream_converter import convert_search_results

_ROOT = Path(__file__).resolve().parents[3]
_PAGES = _ROOT / "tests" / "fixtures" / "html"


def _fixture(site: str, filename: str) -> str:
    return gzip.decompress((_PAGES / site / filename).read_bytes()).decode()


def _page(site: str, name: str) -> str:
    return _fixture(site, f"{name}.html.gz")


def _json(site: str, name: str) -> Any:
    """A captured answer of the site's JSON API."""
    return json.loads(_fixture(site, f"{name}.json.gz"))


# Plugin files named other than the plugin (fixtures go by plugin name)
_PLUGIN_FILES = {"filmpalast": "filmpalast_to"}


@cache
def _plugin_module(site: str) -> ModuleType:
    path = _ROOT / "plugins" / f"{_PLUGIN_FILES.get(site, site)}.py"
    spec = importlib.util.spec_from_file_location(f"{site}_real_pages", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _search_hits(site: str, base_url: str, name: str) -> list[dict[str, Any]]:
    parser = _plugin_module(site)._SearchResultParser(base_url)
    parser.feed(_page(site, name))
    return parser.results


def _detail(site: str, base_url: str, name: str) -> Any:
    parser_cls = _plugin_module(site)._DetailPageParser
    takes_url = bool(inspect.signature(parser_cls).parameters)
    parser = parser_cls(base_url) if takes_url else parser_cls()
    parser.feed(_page(site, name))
    finalize = getattr(parser, "finalize", None)
    if finalize is not None:
        finalize()
    return parser


def _hit(hits: list[dict[str, Any]], title: str) -> dict[str, Any]:
    matching = [h for h in hits if h["title"] == title]
    assert len(matching) == 1, [h["title"] for h in hits]
    return matching[0]


# hdfilme, streamcloud and streamkiste: one DLE database behind three themes,
# hoster links from the devideosrc player of the detail page
_DEVIDEOSRC_SITES = [
    (
        "hdfilme",
        "https://hdfilme.ceo",
        "https://hdfilme.ceo/filme1/23684-oppenheimer-stream.html",
    ),
    (
        "streamcloud",
        "https://streamcloud.download",
        "https://streamcloud.download/23684-oppenheimer-stream-deutsch.html",
    ),
]


@pytest.mark.parametrize(("site", "base_url", "film_url"), _DEVIDEOSRC_SITES)
class TestDevideosrcSites:
    def test_search_lists_the_film(
        self, site: str, base_url: str, film_url: str
    ) -> None:
        hits = _search_hits(site, base_url, "search-oppenheimer")
        assert _hit(hits, "Oppenheimer")["url"] == film_url

    def test_detail_page_embeds_the_movie_player(
        self, site: str, base_url: str, film_url: str
    ) -> None:
        player = devideosrc.find_player(_page(site, "detail-oppenheimer"))
        assert player == devideosrc.DevideosrcPlayer(kind="movie", imdb_id="tt15398776")

    def test_detail_genres(self, site: str, base_url: str, film_url: str) -> None:
        detail = _detail(site, base_url, "detail-oppenheimer")
        assert detail.genres[:4] == ["Drama", "Historie", "Krieg", "Biographie"]
        assert not detail.is_series

    def test_detail_year(self, site: str, base_url: str, film_url: str) -> None:
        """The film's year, not one of the related films listed below it."""
        assert _detail(site, base_url, "detail-oppenheimer").year == "2023"


class TestStreamkiste:
    """The 2026-11 Next.js pages (captured 2026-11-17)."""

    _BASE = "https://streamkiste.onl"

    def test_search_hit(self) -> None:
        hits = _search_hits("streamkiste", self._BASE, "search-inception")
        assert len(hits) == 1
        hit = _hit(hits, "Inception")
        assert hit["url"] == self._BASE + "/movie/27205-inception-stream-kostenlos"
        assert hit["year"] == "2010"
        assert hit["quality"] == "HD"

    def test_movie_detail(self) -> None:
        detail = _detail("streamkiste", self._BASE, "detail-inception")
        assert detail.year == "2010"
        assert not detail.is_series
        assert detail.genres == ["Action", "Krimi", "Science Fiction"]
        assert detail.imdb_rating == "8.8"
        assert detail.description.startswith("Beim Versuch")

    def test_series_detail(self) -> None:
        detail = _detail("streamkiste", self._BASE, "detail-dark")
        assert detail.is_series
        assert detail.year == "2017"
        assert detail.genres == ["Drama", "Krimi", "Mystery", "Sci-Fi & Fantasy"]
        assert detail.imdb_rating == "8.7"

    def test_movie_player(self) -> None:
        player = devideosrc.find_player(_page("streamkiste", "detail-inception"))
        assert player == devideosrc.DevideosrcPlayer(kind="movie", imdb_id="tt1375666")

    def test_series_player(self) -> None:
        player = devideosrc.find_player(_page("streamkiste", "detail-dark"))
        assert player == devideosrc.DevideosrcPlayer(kind="tv", imdb_id="tt5753856")


class TestKinoger:
    _BASE = "https://kinoger.com"

    def test_search_lists_the_film(self) -> None:
        hit = _hit(
            _search_hits("kinoger", self._BASE, "search-oppenheimer"), "Oppenheimer"
        )
        assert hit["url"] == "https://kinoger.com/stream/13171-oppenheimer-stream.html"
        assert hit["genres"] == ["Biography", "Drama", "History", "Thriller"]
        assert hit["is_series"] is False

    def test_search_marks_the_series(self) -> None:
        hits = _search_hits("kinoger", self._BASE, "search-the-last-of-us")
        hit = _hit(hits, "The Last of Us")
        assert hit["badge"] == "S01-02E01-07"
        assert hit["is_series"] is True

    def test_film_stream_tabs(self) -> None:
        detail = _detail("kinoger", self._BASE, "detail-oppenheimer")
        assert detail.title == "Oppenheimer"
        assert [(lk["hoster"], lk["link"]) for lk in detail.stream_links] == [
            ("fsst", "https://fsst.online/embed/973704/"),
            ("veev", "https://veev.pro/e/i3qros8xwd0d"),
            ("kinoger", "https://kinoger.pw/e/5wCjBALU9QDHF"),
        ]

    def test_film_player_is_not_an_episode_list(self) -> None:
        """A film's player tab carries the episode widget too, hidden
        (``<ul id="kinog-serial" style="display: none;">``, one ``1-1``
        entry "1 Часть"): no episode labels, not a series."""
        detail = _detail("kinoger", self._BASE, "detail-oppenheimer")
        assert not detail.is_series
        assert [lk["label"] for lk in detail.stream_links] == [
            "Stream HD+",
            "Stream HD+",
            "Stream HD",
        ]

    def test_film_with_a_single_player(self) -> None:
        """A page with one player has no tabs: the player
        (``<div id="container-video">``) sits outside any ``<section>``."""
        detail = _detail("kinoger", self._BASE, "detail-john-wick-kapitel-4")
        assert not detail.is_series
        assert detail.stream_links == [
            {
                "hoster": "fsst",
                "link": "https://fsst.online/embed/992734/",
                "label": "",
            }
        ]

    def test_series_with_a_single_player(self) -> None:
        detail = _detail("kinoger", self._BASE, "detail-wednesday")
        assert detail.is_series
        assert len(detail.stream_links) == 8 + 8
        assert detail.stream_links[0] == {
            "hoster": "fsst",
            "link": "https://fsst.online/embed/991364/",
            "label": "1x1 ",
        }
        assert detail.stream_links[8]["link"] == "https://fsst.online/embed/991372/"
        assert detail.stream_links[8]["label"] == "2x1 "

    def test_series_episodes_from_the_player_script(self) -> None:
        """The live theme (2026-10-07) lists no ``span[data-id]``: the
        player script holds the episodes, one array per season
        (``pw.show(5,[[S1E1, …], [S2E1, …], …])``). Its first URL alone
        served S01E01 for every request."""
        detail = _detail("kinoger", self._BASE, "detail-stranger-things")
        assert detail.episodes_listed
        # 4 player tabs, 8 + 9 + 8 + 9 + 8 episodes each
        assert len(detail.stream_links) == 4 * 42
        labels = [lk["label"] for lk in detail.stream_links[:42]]
        assert (labels[0], labels[8], labels[-1]) == (
            "1x1 Stream HD+",
            "2x1 Stream HD+",
            "5x8 Stream HD+",
        )
        assert detail.stream_links[0]["link"] == "https://fsst.online/embed/1029126/"

    async def test_series_request_gets_its_episode(self) -> None:
        plugin = _plugin_module("kinoger").KinogerPlugin()
        plugin._domain_verified = True

        async def get(url: str, **kwargs: Any) -> httpx.Response:
            text = _page("kinoger", "detail-stranger-things")
            return httpx.Response(200, text=text, request=httpx.Request("GET", url))

        client = AsyncMock()
        client.get = AsyncMock(side_effect=get)
        plugin._client = client

        result = await plugin._scrape_detail(
            {"url": f"{self._BASE}/stream/4040-stranger-things-staffel-1-2016.html"},
            season=4,
            episode=1,
        )

        assert result is not None
        assert [lk["label"] for lk in result.download_links or ()] == [
            "4x1 Stream HD+",
            "4x1 Stream HD+",
            "4x1 Stream HD",
            "4x1 Stream HD",
        ]

    async def test_film_request_gets_the_film(self) -> None:
        """The search also lists a series ("J. Robert Oppenheimer -
        Atomphysiker"); its detail page loads concurrently and is empty."""
        plugin = _plugin_module("kinoger").KinogerPlugin()
        plugin._domain_verified = True

        async def get(url: str, **kwargs: Any) -> httpx.Response:
            if url.endswith("/index.php"):
                first = "search_start" not in kwargs.get("params", {})
                text = _page("kinoger", "search-oppenheimer") if first else ""
            elif "13171-oppenheimer" in url:
                text = _page("kinoger", "detail-oppenheimer")
            else:
                text = ""
            return httpx.Response(200, text=text, request=httpx.Request("GET", url))

        client = AsyncMock()
        client.get = AsyncMock(side_effect=get)
        plugin._client = client

        results = await plugin.search("Oppenheimer", 2000)

        assert [(r.title, r.category) for r in results] == [("Oppenheimer", 2000)]
        assert results[0].download_link == "https://fsst.online/embed/973704/"

    def test_film_detail_metadata(self) -> None:
        """Year from the title ``Oppenheimer (2023)``, genres from the
        category list (``<li class="category">``)."""
        detail = _detail("kinoger", self._BASE, "detail-oppenheimer")
        assert detail.year == "2023"
        assert detail.genres == ["Biography", "Drama", "History", "Thriller"]

    def test_series_detail_metadata(self) -> None:
        detail = _detail("kinoger", self._BASE, "detail-the-last-of-us")
        assert detail.title == "The Last of Us"
        assert detail.year == "2023"
        assert detail.genres == ["Abenteuer", "Drama", "Horror", "Serie", "Thriller"]

    def test_series_tabs_list_every_episode(self) -> None:
        """Each player tab lists both seasons (9 + 7 episodes) as
        ``<span onclick="pw.player('<url>', this);" data-id="1-1">``."""
        detail = _detail("kinoger", self._BASE, "detail-the-last-of-us")
        assert detail.is_series
        assert len(detail.stream_links) == 4 * (9 + 7)
        assert detail.stream_links[0] == {
            "hoster": "fsst",
            "link": "https://fsst.online/embed/1028225/",
            "label": "1x1 Stream HD+",
        }
        fsst = [lk for lk in detail.stream_links if lk["hoster"] == "fsst"]
        assert [lk["label"] for lk in fsst[8:10]] == [
            "1x9 Stream HD+",
            "2x1 Stream HD+",
        ]
        assert fsst[9]["link"] == "https://fsst.online/embed/1028233/"

    async def test_episode_request_gets_that_episode(self) -> None:
        plugin = _plugin_module("kinoger").KinogerPlugin()
        plugin._domain_verified = True
        pages = [
            _page("kinoger", "search-the-last-of-us"),
            "",  # search page 2: no more hits
            _page("kinoger", "detail-the-last-of-us"),
        ]
        request = httpx.Request("GET", "https://kinoger.com/")
        client = AsyncMock()
        client.get = AsyncMock(
            side_effect=[httpx.Response(200, text=p, request=request) for p in pages]
        )
        plugin._client = client

        results = await plugin.search("The Last of Us", 5000, season=1, episode=5)

        assert len(results) == 1
        assert results[0].category == 5000
        assert [lk["link"] for lk in results[0].download_links or []] == [
            "https://fsst.online/embed/1028220/",
            "https://kinoger.pw/e/a2hA9FVKnoyGU",
            "https://firestream.site/e/D9ExMIOv",
            "https://kinoger.ru/e/v30jzqij3g8w",
        ]
        assert results[0].download_link == "https://fsst.online/embed/1028220/"


class TestMegakino:
    _BASE = "https://megakino21.com"

    def test_search_lists_the_film(self) -> None:
        hit = _hit(
            _search_hits("megakino", self._BASE, "search-oppenheimer"), "Oppenheimer"
        )
        assert hit["url"] == "https://megakino21.com/films/3133-oppenheimer.html"
        assert hit["year"] == "2023"
        assert hit["genres"] == ["Drama", "History"]

    def test_film_detail(self) -> None:
        detail = _detail("megakino", self._BASE, "detail-oppenheimer")
        assert detail.title == "Oppenheimer"
        assert detail.year == "2023"
        # The plot, not the last user comment (also a "full-text" div)
        assert detail.description.startswith("In einer Anhörung über seinen")
        assert not detail.is_series
        assert [lk["link"] for lk in detail.stream_links] == [
            "https://voe.sx/e/qld0n0mjfq3y",
            "https://watch.gxplayer.xyz/watch?v=4QGFS5I1",
        ]

    def test_season_page_labels_its_episodes(self) -> None:
        detail = _detail("megakino", self._BASE, "detail-the-last-of-us-1-staffel")
        assert detail.is_series
        assert [lk["label"] for lk in detail.stream_links] == [
            f"1x{n} Voe" for n in range(1, 10)
        ]


def _mock_client(*pages: str) -> AsyncMock:
    """httpx client answering GETs with *pages* in order."""
    request = httpx.Request("GET", "https://site.example/")
    client = AsyncMock()
    client.get = AsyncMock(
        side_effect=[httpx.Response(200, text=p, request=request) for p in pages]
    )
    return client


class TestAniworld:
    _BASE = "https://aniworld.to"

    def test_series_page_points_to_the_first_episode(self) -> None:
        detail = _detail("aniworld", self._BASE, "detail-attack-on-titan")
        assert detail.first_episode_url == (
            "https://aniworld.to/anime/attack-on-titan/staffel-1/episode-1"
        )
        assert detail.genres[:4] == ["Actiondrama", "Abenteuer", "Action", "Drama"]

    def test_series_page_takes_the_poster_not_the_backdrop(self) -> None:
        """The hero's first img[data-src] is the wide backdrop; the poster
        sits under /media/images/channel/."""
        detail = _detail("aniworld", self._BASE, "detail-attack-on-titan")
        assert "/media/images/channel/" in detail.cover_url
        assert detail.cover_url.endswith("attack-on-titan-lw0pjwa9?format=jpg")

    def test_series_page_full_description(self) -> None:
        """The page names its plot in <p class="series-desc">, its body in
        [data-desc-body] (the former theme kept it in .seri_des)."""
        detail = _detail("aniworld", self._BASE, "detail-attack-on-titan")
        assert detail.description.startswith("Vor mehreren hundert Jahren")
        assert len(detail.description) > 500

    def test_episode_hosters_per_language(self) -> None:
        """The 2026-12 theme lists the hosters as buttons carrying the
        play token (the former theme linked /redirect/NNN)."""
        parser = _plugin_module("aniworld")._EpisodePageParser(self._BASE)
        parser.feed(_page("aniworld", "episode-attack-on-titan-s01e01"))
        links = [(h["hoster"], h["language"]) for h in parser.hoster_links]
        assert links[:5] == [
            ("voe", "German Dub"),
            ("doodstream", "German Dub"),
            ("filemoon", "German Dub"),
            ("vidmoly", "German Dub"),
            ("voe", "German Sub"),
        ]
        assert parser.hoster_links[0]["link"].startswith("https://aniworld.to/r?t=")

    def test_series_page_names_its_seasons(self) -> None:
        """The navigation of One Piece and Demon Slayer (captured 2026-12-08;
        staffel-0, the site's specials, is part of it)."""
        assert _detail("aniworld", self._BASE, "detail-one-piece").seasons == list(
            range(0, 24)
        )
        assert _detail("aniworld", self._BASE, "detail-demon-slayer").seasons == [
            0,
            1,
            2,
            3,
            4,
        ]

    @staticmethod
    def _rows(season: int, name: str) -> list[EpisodeRow]:
        parser = SeasonPageParser(season, _plugin_module("aniworld")._ROW_SELECTORS)
        parser.feed(_page("aniworld", name))
        return parser.rows

    def test_a_long_runners_season_page_numbers_its_rows(self) -> None:
        """One Piece's staffel-2 (captured 2026-12-08): 16 rows numbered 62 to 77."""
        rows = self._rows(2, "season-one-piece-staffel-2")

        assert len(rows) == 16
        assert [row.absolute for row in rows] == list(range(62, 78))
        assert rows[0] == EpisodeRow(
            2,
            1,
            "Ein Bad in Magensäure",
            "The First Line of Defense? The Giant Whale Laboon Appears!",
            62,
        )
        assert rows[-1].episode == 16

    def test_a_season_page_without_numbers(self) -> None:
        """Demon Slayer's staffel-3 (captured 2026-12-08): 11 rows with titles
        only, the apostrophe no longer HTML-escaped."""
        rows = self._rows(3, "season-demon-slayer-staffel-3")

        assert len(rows) == 11
        assert all(row.absolute is None for row in rows)
        assert rows[0].english == "Someone's Dream"
        assert rows[1] == EpisodeRow(3, 2, "Yoriichi Typ 0", "Yoriichi Type Zero", None)

    def test_locates_on_the_captured_pages(self) -> None:
        """The series page lists staffel-1; with staffel-2 the index places
        S5E2 (absolute 62) by number, S1E1 by number despite the catalog's
        other translation, and Demon Slayer S4E1 by title."""
        one_piece = self._rows(1, "detail-one-piece") + self._rows(
            2, "season-one-piece-staffel-2"
        )
        assert len(one_piece) == 77
        laboon = locate(
            one_piece,
            EpisodeRef(
                5,
                2,
                "The First Line of Defense? The Giant Whale Laboon Appears!",
                "2001-03-21",
                absolute=62,
            ),
        )
        assert laboon is not None
        assert (laboon.row.season, laboon.row.episode, laboon.by) == (2, 1, "number")
        luffy = locate(
            one_piece,
            EpisodeRef(
                1,
                1,
                "I'm Luffy! The Man Who's Gonna Be King of the Pirates!",
                "1999-10-20",
                absolute=1,
            ),
        )
        assert luffy is not None
        assert (luffy.row.season, luffy.row.episode, luffy.by) == (1, 1, "number")

        demon_slayer = self._rows(1, "detail-demon-slayer") + self._rows(
            3, "season-demon-slayer-staffel-3"
        )
        dream = locate(
            demon_slayer, EpisodeRef(4, 1, "Someone's Dream", "2023-04-09", absolute=45)
        )
        assert dream is not None
        assert (dream.row.season, dream.row.episode, dream.by) == (3, 1, "title")


class TestSto:
    _BASE = "https://serienstream.to"

    def test_search_finds_the_series(self) -> None:
        parser = _plugin_module("sto")._SearchSeriesParser(self._BASE)
        parser.feed(_page("sto", "search-the-last-of-us"))
        assert parser.results == [
            {
                "title": "The Last of Us",
                "url": "https://serienstream.to/serie/the-last-of-us",
                "slug": "the-last-of-us",
            }
        ]

    def test_search_lists_both_one_piece_series(self) -> None:
        """The anime and the 2023 live action are two series on the site;
        the hit keeps the year suffix, and both are scraped for the one-title
        request (the title matcher decides by the year)."""
        module = _plugin_module("sto")
        parser = module._SearchSeriesParser(self._BASE)
        parser.feed(_page("sto", "search-one-piece"))
        titles = sorted(hit["title"] for hit in parser.results)
        assert titles == [
            "LEGO One Piece",
            "One Piece",
            "One Piece (2023)",
            "One Piece Log: Fish-Man Island Saga",
        ]
        kept = module._relevant_series(parser.results, "One Piece", limit=3)
        assert sorted(hit["title"] for hit in kept) == [
            "One Piece",
            "One Piece (2023)",
        ]

    def test_series_page_lists_seasons_and_episodes(self) -> None:
        parser = _plugin_module("sto")._SeriesDetailParser(self._BASE)
        parser.feed(_page("sto", "detail-the-last-of-us"))
        assert parser.title == "The Last of Us"
        assert parser.seasons == [1, 2]
        assert len(parser.episodes) == 9
        assert (
            parser.episodes[0]["de_title"] == "Wenn Du in der Dunkelheit verloren bist"
        )

    def test_episode_hosters_per_language(self) -> None:
        """The redirect tokens are scrubbed in the fixture (``/r?t=scrubbed``)."""
        parser = _plugin_module("sto")._EpisodeHosterParser()
        parser.feed(_page("sto", "episode-the-last-of-us-s01e01"))
        assert [(h["provider"], h["language"]) for h in parser.hosters] == [
            ("VOE", "Deutsch"),
            ("VOE", "Englisch"),
        ]
        assert parser.hosters[0]["play_url"] == "/r?t=scrubbed"

    @staticmethod
    def _rows(season: int, name: str) -> list[EpisodeRow]:
        parser = SeasonPageParser(season, _plugin_module("sto")._ROW_SELECTORS)
        parser.feed(_page("sto", name))
        return parser.rows

    def test_an_anime_season_page_numbers_its_rows(self) -> None:
        """One Piece's staffel-2 (captured 2026-10-09): the English cell holds
        the absolute number in place of a title."""
        rows = self._rows(2, "season-one-piece-2")

        assert len(rows) == 16
        assert [row.absolute for row in rows] == list(range(62, 78))
        assert rows[0] == EpisodeRow(2, 1, "Ein Bad in Magensäure", "", 62)
        laboon = locate(
            rows,
            EpisodeRef(
                5,
                2,
                "The First Line of Defense? The Giant Whale Laboon Appears!",
                "2001-03-21",
                absolute=62,
            ),
        )
        assert laboon is not None
        assert (laboon.row.episode, laboon.by) == (1, "number")

    def test_a_series_season_page_names_its_episodes(self) -> None:
        """The Last of Us' staffel-2 (captured 2026-10-09): English titles, no
        numbers."""
        rows = self._rows(2, "season-the-last-of-us-2")

        assert len(rows) == 7
        assert all(row.absolute is None for row in rows)
        assert rows[1] == EpisodeRow(2, 2, "Durch das Tal", "Through the Valley", None)
        valley = locate(rows, EpisodeRef(2, 2, "Through the Valley", "2025-04-20"))
        assert valley is not None
        assert (valley.row.episode, valley.by) == (2, "title")


class TestKinoking:
    def test_search_card(self) -> None:
        parser = _plugin_module("kinoking")._SearchCardParser()
        parser.feed(_page("kinoking", "search-oppenheimer"))
        assert parser.results == [
            {
                "id": "13723",
                "type": "movie",
                "title": "Oppenheimer",
                "tmdb": "872585",
                "quality": "HD",
            }
        ]

    def test_movie_servers(self) -> None:
        links = _plugin_module("kinoking")._movie_links(
            _page("kinoking", "movie-oppenheimer")
        )
        # 19 links before the "group_filmo_" servers (title match) were dropped
        assert len(links) == 15
        assert links[0] == {
            "hoster": "filemoon",
            "link": "https://filemoon.to/e/fwzwu9ny19jk",
            "language": "de",
        }

    def test_movie_year_and_genres(self) -> None:
        mod = _plugin_module("kinoking")
        page = _page("kinoking", "movie-oppenheimer")
        assert mod._page_year(page) == 2023
        assert mod._page_genres(page) == ["Drama"]

    def test_series_year_and_genres(self) -> None:
        mod = _plugin_module("kinoking")
        page = _page("kinoking", "series-the-last-of-us")
        assert mod._page_year(page) == 2023
        assert mod._page_genres(page) == ["Drama"]

    def test_series_episodes(self) -> None:
        mod = _plugin_module("kinoking")
        episodes = mod._load_json_array(
            mod._EPISODES_RE, _page("kinoking", "series-the-last-of-us")
        )
        assert len(episodes) == 9 + 7
        picked = mod._pick_episodes(episodes, 1, 5)
        assert [(e["season_number"], e["episode_number"]) for e in picked] == [(1, 5)]
        assert mod._episode_links(episodes[0]) == [
            {
                "hoster": "voe",
                "link": "https://voe.sx/e/jwf9glrkk7sd",
                "language": "unknown",
            }
        ]


class TestFilmpalast:
    _FILM = "//filmpalast.to/stream/oppenheimer"

    def _hits(self, name: str) -> list[dict[str, Any]]:
        parser = _plugin_module("filmpalast")._SearchResultParser()
        parser.feed(_page("filmpalast", name))
        return parser.results

    def test_search_lists_the_film(self) -> None:
        assert _hit(self._hits("search-oppenheimer"), "Oppenheimer") == {
            "title": "Oppenheimer",
            "detail_url": self._FILM,
        }

    async def test_film_request_scrapes_the_relevant_hit_only(self) -> None:
        """The site search also lists "Fireball: Visitors from Darker Worlds"
        and "Into the Inferno"; each detail page is 220 KB."""
        plugin = _plugin_module("filmpalast").FilmpalastPlugin()
        plugin._domain_verified = True
        plugin._client = AsyncMock()
        plugin._search_all = AsyncMock(return_value=self._hits("search-oppenheimer"))
        plugin._scrape_detail = AsyncMock(return_value=None)

        await plugin.search("Oppenheimer", 2000)

        scraped = [c.args[0] for c in plugin._scrape_detail.await_args_list]
        assert scraped == ["https://filmpalast.to/stream/oppenheimer"]

    async def test_episode_request_skips_other_series(self) -> None:
        """Episodes are listed as "<series> S01E01": "Dark" also finds
        "Dark Matter S01E01" and "His Dark Materials S01E01"."""
        plugin = _plugin_module("filmpalast").FilmpalastPlugin()
        plugin._domain_verified = True
        plugin._client = AsyncMock()
        plugin._search_all = AsyncMock(
            return_value=[
                {"title": f"{name} S01E01", "detail_url": f"/stream/{slug}-s01e01"}
                for name, slug in (
                    ("Dark Matter", "dark-matter"),
                    ("Dark", "dark"),
                    ("His Dark Materials", "his-dark-materials"),
                )
            ]
        )
        plugin._scrape_detail = AsyncMock(return_value=None)

        await plugin.search("Dark", 5000, season=1, episode=1)

        scraped = [c.args[0] for c in plugin._scrape_detail.await_args_list]
        assert scraped == ["https://filmpalast.to/stream/dark-s01e01"]

    def test_film_detail(self) -> None:
        detail = _detail("filmpalast", "https://filmpalast.to", "detail-oppenheimer")
        assert detail.title.strip() == "Oppenheimer"
        assert detail.release_name.strip() == (
            "Oppenheimer.2023.German.DL.1080p.BluRay.x264.RERiP-DETAiLS"
        )
        assert [lk["link"] for lk in detail.links] == ["https://voe.sx/xhoyeqr1jx6s"]
        assert detail.year == 2023
        assert detail.genres == ["Drama", "Biographie"]

    def test_episode_detail(self) -> None:
        detail = _detail(
            "filmpalast", "https://filmpalast.to", "detail-the-last-of-us-s01e01"
        )
        assert detail.title.strip() == "The Last of Us S01E01"
        assert detail.year == 2023
        assert detail.genres == ["Horror", "Thriller", "Drama", "Abenteuer"]
        assert [lk["link"] for lk in detail.links] == [
            "https://firestream.to/e/OXIURmQ-",
            "https://vidaraa.cc/e/ezpjajrJ48BF2",
            "https://voe.sx/laxed19ikr7i",
            "https://vidsonic.net/e/r00nm90ihj96",
        ]

    def test_episode_detail_shows_its_seasons_year(self) -> None:
        """Why the plugin stores no year for episodes: the second season's
        page says 2025 for a series that started in 2023 (captured 2026-10-09)."""
        detail = _detail(
            "filmpalast", "https://filmpalast.to", "detail-the-last-of-us-s02e01"
        )
        assert detail.title.strip() == "The Last of Us S02E01"
        assert detail.year == 2025


class TestMovie2k:
    _BASE = "https://movie2k.cx"
    _FILM = "https://movie2k.cx/stream/oppenheimer--cmja7rspz0001kvuydpbyul22"

    def test_search_lists_the_film(self) -> None:
        hits = _search_hits("movie2k", self._BASE, "search-oppenheimer")
        assert _hit(hits, "Oppenheimer")["url"] == self._FILM

    async def test_film_request_scrapes_the_relevant_hit_only(self) -> None:
        """The site search also lists "Fireball" and "Die Schattenmacher"."""
        plugin = _plugin_module("movie2k").Movie2kPlugin()
        plugin._domain_verified = True
        plugin._client = AsyncMock()
        plugin._search_page = AsyncMock(
            return_value=_search_hits("movie2k", self._BASE, "search-oppenheimer")
        )
        plugin._scrape_detail = AsyncMock(return_value=None)

        await plugin.search("Oppenheimer", 2000)

        scraped = [c.args[0]["url"] for c in plugin._scrape_detail.await_args_list]
        assert scraped == [self._FILM]

    def test_film_detail(self) -> None:
        detail = _detail("movie2k", self._BASE, "detail-oppenheimer")
        assert detail.title == "Oppenheimer"
        assert detail.year == "2023"
        assert [lk["link"] for lk in detail.stream_links] == [
            "https://voe.sx/e/j14flkqjrl14",
            "https://vinovo.to/e/jged78v1upyvn5",
        ]
        # The plot, not the page's inline script (the longest text block)
        assert detail.description.startswith("Als dem Physiker Julius Robert")

    def test_series_page_lists_every_episode(self) -> None:
        """Episodes are ``<table data-episode-id="base64(tt…-s1e1-…)">`` with
        ``<a href="#" onclick="return loadMirror('<url>')">`` mirrors, which
        show no quality image."""
        detail = _detail("movie2k", self._BASE, "detail-the-last-of-us")
        assert detail.episodes_listed
        assert detail.stream_links[:2] == [
            {
                "hoster": "vidoza.net",
                "link": "https://vidoza.net/n1318q60i9gh.html",
                "quality": "",
                "label": "1x1 vidoza.net",
            },
            {
                "hoster": "vinovo.to",
                "link": "https://vinovo.to/d/kgv90ek1s821qg",
                "quality": "",
                "label": "1x1 vinovo.to",
            },
        ]
        seasons = {lk["label"].split("x")[0] for lk in detail.stream_links}
        assert seasons == {"1"}

    async def test_episode_request_gets_that_episode(self) -> None:
        plugin = _plugin_module("movie2k").Movie2kPlugin()
        plugin._domain_verified = True
        plugin._client = _mock_client(
            _page("movie2k", "search-the-last-of-us"),
            _page("movie2k", "detail-the-last-of-us"),
        )

        results = await plugin.search("The Last of Us", 5000, season=1, episode=1)

        assert len(results) == 1
        assert results[0].category == 5000
        labels = [lk["label"] for lk in results[0].download_links or []]
        assert labels and all(label.startswith("1x1 ") for label in labels)


class TestWarezomen:
    """Page 2 of a search (captured 2026-10-06): previous and next page."""

    def test_search_page_rows_and_next_page(self) -> None:
        parser = _plugin_module("warezomen")._SearchResultParser()
        parser.feed(_page("warezomen", "search-windows-page-2"))

        assert len(parser.results) == 60
        assert parser.results[0]["title"].startswith("Windows Server 2025 LTSC")
        assert {r["type"] for r in parser.results} == {"Software", "Other"}
        assert parser.next_page_url == "/download/windows/3/"


class TestEinschalten:
    """The site's JSON API (captured 2026-10-06): search, movie and watch."""

    @respx.mock
    async def test_search_answer_without_next_page(self) -> None:
        """``pagination.hasMore`` is false: one request. The site also
        lists "Jud Süß" (1940) for "Oppenheimer"."""
        plugin = _plugin_module("einschalten").EinschaltenPlugin()
        search = respx.post(f"{plugin.base_url}/api/search").respond(
            200, json=_json("einschalten", "search-oppenheimer")
        )
        async with httpx.AsyncClient() as client:
            plugin._client = client
            hits = await plugin._api_search("Oppenheimer")

        assert [(h["id"], h["title"]) for h in hits] == [
            (872585, "Oppenheimer"),
            (8417, "Jud Süß"),
        ]
        assert search.call_count == 1

    @respx.mock
    async def test_film_request_scrapes_the_relevant_hit_only(self) -> None:
        """ "Jud Süß" is no hit for "Oppenheimer": no movie or watch request
        for it."""
        plugin = _plugin_module("einschalten").EinschaltenPlugin()
        base = plugin.base_url
        respx.post(f"{base}/api/search").respond(
            200, json=_json("einschalten", "search-oppenheimer")
        )
        respx.get(f"{base}/api/movies/872585").respond(
            200, json=_json("einschalten", "detail-oppenheimer")
        )
        respx.get(f"{base}/api/movies/872585/watch").respond(
            200, json=_json("einschalten", "watch-oppenheimer")
        )
        other = respx.get(url__startswith=f"{base}/api/movies/").respond(404)
        async with httpx.AsyncClient() as client:
            plugin._client = client
            results = await plugin.search("Oppenheimer", 2000)

        assert [(r.title, r.category) for r in results] == [
            ("Oppenheimer (2023)", 2000)
        ]
        assert results[0].download_link == "https://vide0.net/e/okvy5f1xez95"
        assert not other.called

    def test_film_result(self) -> None:
        """Genres and IMDb id from the movie answer, the stream and the
        release name from the watch answer."""
        plugin = _plugin_module("einschalten").EinschaltenPlugin()
        result = plugin._build_search_result(
            _json("einschalten", "search-oppenheimer")["data"][0],
            _json("einschalten", "detail-oppenheimer"),
            _json("einschalten", "watch-oppenheimer"),
        )

        assert (result.title, result.category) == ("Oppenheimer (2023)", 2000)
        assert result.download_links == [
            {"hoster": "vide0.net", "link": "https://vide0.net/e/okvy5f1xez95"}
        ]
        assert result.release_name == "Oppenheimer.2023.German.BDRip.x264.RERiP-DETAiLS"
        assert result.metadata["imdb_id"] == "tt15398776"
        assert result.metadata["genres"] == "Drama, Historie"


class TestOha:
    """Real API answers for a film and a series episode (captured 2026-12-21)."""

    def test_movie_links_keep_de_en_and_drop_other_languages(self) -> None:
        module = _plugin_module("oha")
        links = module._links_from_sources(_json("oha", "movie-inception")["sources"])

        assert links[0] == {
            "hoster": "voe",
            "link": "https://voe.sx/e/e0criq07cwrk",
            "language": "German",
        }
        assert [link["link"] for link in links] == [
            "https://voe.sx/e/e0criq07cwrk",
            "https://vidsonic.net/e/8zwnbxa44ivc",
            "https://dood.to/e/lyng9y8m1x4j",
            "https://supervideo.cc/e/j6cy8xunhtk6",
            "https://dood.yt/w/CGBKR6qVzL",
            "https://voe.sx/lb7kmulv4yzs",
            "https://dood.to/e/gsoim06ntct5",
            "https://dood.yt/w/QrV94uBqro",
            "https://dood.yt/w/oGyIuYePlL",
            "https://dood.to/d/vkm4wsplshwt",
            "https://dood.yt/w/VLIBBNH3rQ",
            "https://dood.yt/w/LkbnsdGMsH",
            "https://dood.yt/w/nVaSdBHGgj",
            "https://vidoza.net/m54ggdriq6sw.html",
        ]
        assert {link["language"] for link in links} == {"German", "English"}
        assert links[1]["quality"] == "1080p"
        assert "label" not in links[0]

    def test_series_links_carry_their_episode_label(self) -> None:
        module = _plugin_module("oha")
        links = module._links_from_sources(
            _json("oha", "series-breaking-bad-s1e1")["sources"],
            season=1,
            episode=1,
        )

        assert len(links) == 18
        assert {link["label"].split()[0] for link in links} == {"1x1"}
        assert {link["hoster"] for link in links} == {
            "dood",
            "filemoon",
            "streamtape",
            "vidoza",
            "voe",
        }
        assert {link["language"] for link in links} == {"German", "English"}


class TestFireani:
    """The search page (a Nuxt payload) and the answers of the site's
    AnimeService RPC (captured 2026-10-06)."""

    def _search(self) -> tuple[list[dict[str, Any]], int]:
        return _plugin_module("fireani")._parse_search_payload(
            _page("fireani", "search-attack-on-titan")
        )

    def test_search_page(self) -> None:
        items, pages = self._search()
        assert pages == 1
        assert [(i["title"], i["slug"]) for i in items] == [
            ("Attack on Titan", "attack-on-titan"),
            ("Attack on Titan: Junior High", "attack-on-titan-junior-high"),
        ]

    @respx.mock
    async def test_series_result_links_the_first_episode(self) -> None:
        """GetAnime lists the films first (seasons "Filme", "1" … "4"); the
        result links episode 1 of season 1, its ProxyPlayer links dropped."""
        mod = _plugin_module("fireani")
        plugin = mod.FireaniPlugin()
        rpc = f"{plugin.base_url}{mod._RPC_PATH}"
        respx.post(f"{rpc}GetAnime").respond(
            200, json=_json("fireani", "anime-attack-on-titan")
        )
        episode = respx.post(f"{rpc}GetEpisode").respond(
            200, json=_json("fireani", "episode-attack-on-titan-s1e1")
        )
        async with httpx.AsyncClient() as client:
            plugin._client = client
            result = await plugin._scrape_anime(self._search()[0][0])

        assert json.loads(episode.calls.last.request.content) == {
            "slug": "attack-on-titan",
            "season": "1",
            "episode": "1",
        }
        assert result is not None
        assert (result.title, result.category) == ("Attack on Titan", 5070)
        links = result.download_links or []
        assert [(lk["hoster"], lk["language"]) for lk in links] == [
            ("voe", "German Dub"),
            ("voe", "English Sub"),
            ("voe", "German Sub"),
        ]
        assert result.download_link == "https://voe.sx/e/8qronenyk5ks"
        assert result.metadata["imdb"] == "tt2560140"
        assert result.metadata["year"] == "2013"

    @respx.mock
    async def test_episode_request_skips_the_spin_off(self) -> None:
        """ "Attack on Titan: Junior High" is another series: an episode
        request loads the episode of the exact title only."""
        mod = _plugin_module("fireani")
        plugin = mod.FireaniPlugin()
        respx.get(url__startswith=f"{plugin.base_url}/search").respond(
            200, text=_page("fireani", "search-attack-on-titan")
        )
        episode = respx.post(f"{plugin.base_url}{mod._RPC_PATH}GetEpisode").respond(
            200, json=_json("fireani", "episode-attack-on-titan-s1e1")
        )
        async with httpx.AsyncClient() as client:
            plugin._client = client
            results = await plugin.search("Attack on Titan", 5000, season=1, episode=1)

        assert [(r.title, r.category) for r in results] == [("Attack on Titan", 5070)]
        slugs = [json.loads(c.request.content)["slug"] for c in episode.calls]
        assert slugs == ["attack-on-titan"]


class TestHaschcon:
    """The site's WordPress REST answer and a video's player page
    (captured 2026-10-06)."""

    def test_search_answer(self) -> None:
        """Titles come HTML-escaped (``&#8211;``, an en dash)."""
        plugin = _plugin_module("haschcon").HaschconPlugin()
        results = [
            plugin._build_search_result(entry, None)
            for entry in _json("haschcon", "search-dracula")
        ]

        assert [r.title for r in results] == [
            "Dracula – Tot aber glücklich",
            "Dracula",
            "Die Stunde, wenn Dracula kommt",
        ]
        assert {r.category for r in results} == {2000}
        assert results[0].source_url == (
            "https://haschcon.com/video/dracula-tot-aber-gluecklich/"
        )
        assert results[0].metadata["genres"] == "Komödien"
        assert results[0].metadata["actors"].startswith("Amy Yasbeck, Leslie Nielsen")

    @respx.mock
    async def test_player_page_embeds_youtube(self) -> None:
        plugin = _plugin_module("haschcon").HaschconPlugin()
        respx.get(f"{plugin.base_url}/player-embed/id/1690/").respond(
            200, text=_page("haschcon", "player-1690")
        )
        async with httpx.AsyncClient() as client:
            plugin._client = client
            link = await plugin._fetch_player_embed(1690)

        assert link == "https://www.youtube.com/watch?v=ltZBsxkgkv4"


class TestKinox:
    """Captured 2026-10-06. The mirror answers, which carry the hoster
    links, sit behind the site's verification wall: the detail page names
    the hosters only."""

    def test_search_lists_the_film_twice(self) -> None:
        parser = _plugin_module("kinox")._SearchResultParser()
        parser.feed(_page("kinox", "search-oppenheimer"))
        assert [(r["title"], r["url"], r["genre"]) for r in parser.results] == [
            ("Oppenheimer", "/Stream/Oppenheimer.html", "Drama"),
            (
                "Oppenheimer --- Bessere Qualität",
                "/Stream/Oppenheimer-Bessere_Qualitaet.html",
                "Thriller",
            ),
        ]

    def test_film_detail(self) -> None:
        detail = _detail("kinox", "https://www22.kinox.to", "detail-oppenheimer")
        assert (detail.title, detail.year, detail.is_series) == (
            "Oppenheimer",
            "2023",
            False,
        )
        assert detail.hosters == [{"name": "Dood.to", "id": "95"}]
        assert detail.genres == ["Drama"]


class TestMoflix:
    """The site's JSON API (captured 2026-10-06)."""

    @respx.mock
    async def test_film_request_gets_the_film(self) -> None:
        """The search lists 19 people next to the film; only the film's
        title answer is fetched, its four mirrors are the links."""
        plugin = _plugin_module("moflix").MoflixPlugin()
        plugin._domain_verified = True
        base = plugin.base_url
        respx.get(f"{base}/").respond(
            200, headers=[("Set-Cookie", "XSRF-TOKEN=token; Path=/")]
        )
        respx.get(url__startswith=f"{base}/api/v1/search/").respond(
            200, json=_json("moflix", "search-oppenheimer")
        )
        respx.get(url__startswith=f"{base}/api/v1/titles/1992").respond(
            200, json=_json("moflix", "detail-oppenheimer")
        )
        other_titles = respx.get(url__startswith=f"{base}/api/v1/titles/").respond(404)
        async with httpx.AsyncClient() as client:
            plugin._client = client
            results = await plugin.search("Oppenheimer", 2000)

        assert [(r.title, r.category) for r in results] == [
            ("Oppenheimer (2023)", 2000)
        ]
        assert [lk["link"] for lk in results[0].download_links or []] == [
            "https://moflix.rpmplay.xyz/#wqjv9",
            "https://veev.to/e/2766Ds5SInMA2jHn7xNaN8wyXzdPdO61NCwMSbK",
            "https://moflix.upns.xyz/#n8wux6",
            "https://moflix-stream.click/embed/kulz2q4qc0fl",
        ]
        assert results[0].metadata["imdb_id"] == "tt15398776"
        assert not other_titles.called
        # Each mirror's quality is the site's own, kept past the hoster name
        assert {s.quality for s in convert_search_results(results)} == {
            StreamQuality.HD_1080P
        }


class TestFilmo:
    """The search for Interstellar, its page and Byse's interstitial
    (captured 2026-10-11; payloads and tokens scrubbed)."""

    def test_search_keeps_the_film_of_the_loose_matches(self) -> None:
        module = _plugin_module("filmo")
        hits = _search_hits("filmo", "https://filmo.to", "search")

        assert len(hits) == 6
        kept = module.relevant_hits(hits, "Interstellar", lambda h: h["title"])
        assert kept == [
            {
                "title": "Interstellar",
                "detail_url": "https://filmo.to/movies/interstellar",
            }
        ]

    def test_detail_page_lists_both_rows(self) -> None:
        page = _detail("filmo", "https://filmo.to", "detail")

        assert (page.title, page.year) == ("Interstellar", 2014)
        assert page.genres == ["Abenteuer", "Drama", "Science Fiction"]
        assert [(c.language, c.hoster, c.link_id, c.quality) for c in page.chips] == [
            ("English", "VOE", "2723", "720p"),
            ("English", "Byse", "10973", "720p"),
            ("Deutsch", "VOE", "2723", "720p"),
            ("Deutsch", "Byse", "10973", "720p"),
        ]

    def test_interstitial_names_byse(self) -> None:
        link = _plugin_module("filmo").interstitial_link(_page("filmo", "interstitial"))

        assert link is not None
        assert link.startswith("https://bysezejataos.com/d/")
