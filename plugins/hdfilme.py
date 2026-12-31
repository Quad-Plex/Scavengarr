"""hdfilme Python plugin for Scavengarr.

Scrapes the German streaming site of the hdfilme network (currently
hd-filme.today) with:
- httpx for all requests (server-rendered HTML search + detail pages)
- GET /suche?q={query} for keyword search (2026-11 layout; the old DLE
  ``/?story={query}&do=search&subaction=search`` URL is kept as a fallback)
- Detail page scraping for metadata (genres, year, duration, description)
- Stream links from the embedded devideosrc.co player (movies and series,
  see ``scavengarr.infrastructure.plugins.devideosrc``)
- Category detection from the detail page's /serien/ genre link, ``og:type``
  or the devideosrc player kind → TV (5000)
- Bounded concurrency for detail page scraping

Domains: hd-filme.today is the current host (2026-11); hdfilme.cafe,
hdfilme.ceo and hd-filme.one redirect to it. The site moved from a
Tailwind card layout to ``div.grid > a.cv`` cards; the parser accepts both.

No authentication required.
"""

from __future__ import annotations

import asyncio
import re
from urllib.parse import urljoin

from selectolax.lexbor import LexborHTMLParser, LexborNode

from scavengarr.domain.plugins.base import SearchResult
from scavengarr.infrastructure.plugins import devideosrc
from scavengarr.infrastructure.plugins.categories import (
    STREAM_CATEGORIES,
    filter_by_category,
    served_category,
    stream_category,
)
from scavengarr.infrastructure.plugins.constants import search_external_ids
from scavengarr.infrastructure.plugins.dom import classes, outermost, parse_page
from scavengarr.infrastructure.plugins.episodes import filter_episodes
from scavengarr.infrastructure.plugins.httpx_base import HttpxPluginBase
from scavengarr.infrastructure.plugins.relevance import (
    SINGLE_TITLE_HITS,
    hit_title,
    relevant_hits,
)

# ---------------------------------------------------------------------------
# Configurable settings
# ---------------------------------------------------------------------------
# Current host first; the older domains redirect here (followed at the first
# request by HttpxPluginBase._follow_site_move).
_DOMAINS = ["hd-filme.today", "hd-filme.one", "hdfilme.cafe", "hdfilme.ceo"]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
# Torznab category → site category path for browsing.
_CATEGORY_PATH_MAP: dict[int, str] = {
    2000: "filme1",
    5000: "serien",
}

# A title search scrapes the closest hits only: a generic title can match
# dozens of site titles ("Dark" matches 60), and each detail costs a player.
_TITLE_SCRAPE_HITS = 5


class _SearchResultParser:
    """Parse hdfilme search result cards (selectolax).

    Each result card has this structure::

        <div class="item relative mt-3">
          <div class="flex flex-col h-full">
            <a class="block relative" href="/filme1/{id}-{slug}-stream.html"
               title="Title" data-tooltip-id="...">
              <figure>...</figure>
            </a>
            <a class="movie-title" title="Title"
               href="/filme1/{id}-{slug}-stream.html">
              <h3 class="..."> Title </h3>
            </a>
            <p class="..."> Title </p>
            <div class="...">
              <div class="meta ...">
                <span>2004</span>
                <i class="dot ..."></i>
                <span>20 min</span>
                <span class="... right-0 ..."> HD </span>
              </div>
            </div>
          </div>
        </div>

    A card's title is the text of its last ``movie-title`` link, its URL
    the last such link with an ``href``.

    The 2026-11 layout uses one anchor per result in a ``div.grid``::

        <a class="cv" href="/filme1/{id}-{slug}-stream" title="Title">
          <div class="cv-art">...</div>
          <div class="cv-t">Title</div>
          <div class="cv-m">1995</div>
        </a>
    """

    def __init__(self, base_url: str) -> None:
        self.results: list[dict[str, str]] = []
        self._base_url = base_url

    def feed(self, html: str) -> None:
        tree = LexborHTMLParser(html)
        cards = tree.css("div.grid a.cv")
        if cards:
            for card in cards:
                self._add_cv_card(card)
            return
        for item in outermost(tree.css("div.item")):
            self._add_item(item)

    def _add_cv_card(self, card: LexborNode) -> None:
        """Add a 2026-11 ``a.cv`` result card."""
        href = (card.attributes.get("href") or "").strip()
        if not href:
            return
        title_node = card.css_first("div.cv-t")
        title = title_node.text().strip() if title_node else ""
        if not title:
            title = (card.attributes.get("title") or "").strip()
        if not title:
            image = card.css_first("img[alt]")
            title = (image.attributes.get("alt") or "").strip() if image else ""
        if not title:
            return

        year = ""
        year_node = card.css_first("div.cv-m")
        if year_node:
            match = re.search(r"\b(?:19|20)\d{2}\b", year_node.text())
            year = match.group(0) if match else ""

        url = urljoin(self._base_url, href)
        if any(result["url"] == url for result in self.results):
            return
        self.results.append(
            {
                "title": title,
                "url": url,
                "year": year,
                "duration": "",
                "quality": "",
            }
        )

    def _add_item(self, item: LexborNode) -> None:
        title = url = ""
        for link in item.css("a.movie-title"):
            href = link.attributes.get("href") or ""
            if href:
                url = urljoin(self._base_url, href)
            title = link.text().strip()
        if not title or not url:
            return

        year = ""
        duration = ""
        quality = ""
        for span in item.css("div.meta span"):
            text = span.text().strip()
            if re.match(r"^\d{4}$", text):
                year = text
            elif "min" in text.lower():
                duration = text
            elif text.upper() in ("HD", "CAM", "TS", "SD", "4K"):
                quality = text

        self.results.append(
            {
                "title": title,
                "url": url,
                "year": year,
                "duration": duration,
                "quality": quality,
            }
        )


class _DetailPageParser:
    """Parse hdfilme film/series detail page (selectolax).

    Stream links are not on the page; they come from the embedded
    devideosrc player.

    The info section's meta line::

        <div class="info md:pl-5 md:flex-grow">
          <h1 class="font-bold ...">Title</h1>
          <div class="border-b border-gray-700 ...">
            <span><a href="/drama/">Drama</a>&nbsp;<a href="/krieg/">Krieg</a></span>
            <span class="align-text-bottom divider ...">|</span>
            <span><a href="/xfsearch/country/usa/">USA</a></span>
            <span class="align-text-bottom divider ...">|</span>
            <span>2023</span>
            ...
          </div>
        </div>

    Extracts:
    - Genres from ``<a href="/{genre}/">GenreName</a>`` in info section
    - Year, duration, quality from metadata spans
    - TMDB URL from ``<a href="themoviedb.org/...">``
    - IMDb URL from ``<a href="imdb.com/title/...">``
    - Description from the ``prose`` div, without its links' text
    - Series detection from ``Staffel/Episode:`` in metadata, a /serien/
      genre, a TMDB ``/tv/`` link, the h2 heading or ``og:type=video.tv_show``
      (the 2026-11 page adds ``p.dmeta`` / ``p.dsyn`` and ``og:type``)
    """

    def __init__(self, base_url: str) -> None:
        self._base_url = base_url
        self.imdb_id = ""
        self.tmdb_url = ""
        self.imdb_url = ""
        self.genres: list[str] = []
        self.year = ""
        self.duration = ""
        self.quality = ""
        self.is_series = False
        self.title = ""
        self.description = ""

    def feed(self, html: str) -> None:
        tree = LexborHTMLParser(html)
        self._read_headings(tree)
        self._read_og_type(tree)
        self._read_new_meta(tree)
        for line in tree.css("div.info div.border-b"):
            self._read_meta_line(line)
        self._read_links(tree)
        # The last description wins
        for prose in tree.css("div.prose"):
            self.description = _text_outside_links(prose).strip()
        synopsis = tree.css_first("div.trama-dx p.dsyn") or tree.css_first("p.dsyn")
        if synopsis is not None:
            text = " ".join(synopsis.text().split())
            if text:
                self.description = text

    def _read_headings(self, tree: LexborHTMLParser) -> None:
        # The last h1 names the title
        for h1 in tree.css("h1"):
            self.title = h1.text().strip()
            # Remove " hdfilme" suffix
            if self.title.lower().endswith(" hdfilme"):
                self.title = self.title[: -len(" hdfilme")].strip()
        for h2 in tree.css("h2"):
            heading = h2.text().strip().lower()
            if "stream serien" in heading or "serien kostenlos" in heading:
                self.is_series = True
        # 2026-11: the document title carries the release year
        title_tag = tree.css_first("title")
        if title_tag is not None and not self.year:
            match = re.search(r"\((\d{4})\)", title_tag.text())
            if match:
                self.year = match.group(1)

    def _read_og_type(self, tree: LexborHTMLParser) -> None:
        """The new pages mark a series with ``og:type=video.tv_show``."""
        meta = tree.css_first("meta[property='og:type']")
        if meta is None:
            return
        content = (meta.attributes.get("content") or "").lower()
        if "video.tv" in content or "video.episode" in content:
            self.is_series = True

    def _read_new_meta(self, tree: LexborHTMLParser) -> None:
        """Read the 2026-11 ``p.dmeta`` line: genres, year, duration."""
        meta = tree.css_first("p.dmeta")
        if meta is None:
            return
        for link in meta.css("a[href*='/genre/']"):
            self._add_genre(link)
        text = " ".join(meta.text().split())
        if not self.year:
            match = re.search(r"\b(?:19|20)\d{2}\b", text)
            if match:
                self.year = match.group(0)
        if not self.duration:
            match = re.search(r"(?:(\d+)\s*Std\.?\s*)?(\d+)\s*Min", text, re.I)
            if match:
                minutes = int(match.group(1) or 0) * 60 + int(match.group(2))
                self.duration = f"{minutes} min"

    def _read_links(self, tree: LexborHTMLParser) -> None:
        """TMDB and IMDb links: the last URL wins, the first IMDb id."""
        for link in tree.css("a[href*='themoviedb.org']"):
            self.tmdb_url = link.attributes.get("href") or ""
            if "/tv/" in self.tmdb_url:
                self.is_series = True
        for link in tree.css("a[href*='imdb.com/title/']"):
            self.imdb_url = link.attributes.get("href") or ""
            m = re.search(r"title/(tt\d+)", self.imdb_url)
            if m and not self.imdb_id:
                self.imdb_id = m.group(1)

    def _read_meta_line(self, line: LexborNode) -> None:
        """Genres, year, duration and quality from a meta line's spans.

        Every link from the first non-divider span on is a genre (the
        country links too), unless an earlier meta line had genres.
        """
        in_genres = False
        for node in line.css("span, a"):
            if node.tag == "a":
                if in_genres:
                    self._add_genre(node)
                continue
            if not in_genres and not self.genres and not _is_divider(node):
                in_genres = True
            self._read_meta_span(node.text().strip())

    def _add_genre(self, link: LexborNode) -> None:
        genre = link.text().strip()
        if not genre:
            return
        if genre not in self.genres:
            self.genres.append(genre)
        href = link.attributes.get("href") or ""
        if re.search(r"/serien(?:/|$)", href):
            self.is_series = True

    def _read_meta_span(self, text: str) -> None:
        if not text:
            return
        if re.match(r"^\d{4}$", text):
            self.year = text
        elif "min" in text.lower():
            self.duration = text
        elif "Staffel" in text:  # "Staffel/Episode: 5x08"
            self.is_series = True
        elif text.upper() in ("HD", "CAM", "TS", "SD", "4K", "HD/DEUTSCH"):
            self.quality = text


def _is_divider(span: LexborNode) -> bool:
    """Whether *span* is a ``|`` divider of the meta line."""
    names = classes(span)
    return "divider" in names or "align-text-bottom" in names


def _text_outside_links(node: LexborNode) -> str:
    """The text of *node* without the text of its links."""
    parts: list[str] = []
    for child in node.iter(include_text=True):
        if child.is_text_node:
            parts.append(child.text_content or "")
        elif child.is_element_node and child.tag != "a":
            parts.append(_text_outside_links(child))
    return "".join(parts)


class HdfilmePlugin(HttpxPluginBase):
    """Python plugin for the hdfilme network using httpx."""

    name = "hdfilme"
    provides = "stream"
    _domains = _DOMAINS
    # One database behind hdfilme, streamcloud and streamkiste (same news ids)
    mirror_group = "hdfilme"

    async def _search_page(self, query: str) -> list[dict[str, str]]:
        """Fetch search results page.

        The 2026-11 site uses ``GET /suche?q={query}``. The legacy DLE search
        ``/?story={query}&do=search&subaction=search`` is tried when the new
        URL does not answer (old mirrors, a temporary regression).

        Pagination is JS-based (only the first page is fetchable via httpx).
        A failure of the site raises (a timeout, the site not answering), so
        the plugin record counts it.
        """
        html = await self._fetch_search_page("/suche", params={"q": query})
        if html is None:
            html = await self._fetch_search_page(
                "/", params={"story": query, "do": "search", "subaction": "search"}
            )
        if html is None:
            return []

        parser = await parse_page(_SearchResultParser(self.base_url), html)

        self._log.info(
            "hdfilme_search_results",
            query=query,
            results=len(parser.results),
        )
        return parser.results

    async def _browse_page(
        self,
        path: str,
        page_num: int = 1,
    ) -> list[dict[str, str]]:
        """Fetch a browse/category listing page.

        Pages use ``/{path}/page/{n}/`` URL pattern.
        """
        if page_num > 1:
            url = f"{self.base_url}/{path}/page/{page_num}/"
        else:
            url = f"{self.base_url}/{path}/"

        html = await self._fetch_text(url, context="browse")
        if html is None:
            return []

        parser = await parse_page(_SearchResultParser(self.base_url), html)

        self._log.info(
            "hdfilme_browse_page",
            path=path,
            page=page_num,
            count=len(parser.results),
        )
        return parser.results

    async def _browse_category(
        self,
        path: str,
    ) -> list[dict[str, str]]:
        """Browse a category with pagination up to max_results items.

        Pages contain ~24 items each. 1000/24 ≈ 42 pages max.
        """
        max_pages = 42
        all_results: list[dict[str, str]] = []

        for page_num in range(1, max_pages + 1):
            results = await self._browse_page(path, page_num)
            if not results:
                break
            all_results.extend(results)
            if len(all_results) >= self.effective_max_results:
                break

        return all_results[: self.effective_max_results]

    async def _scrape_detail(
        self,
        result: dict[str, str],
        season: int | None = None,
        episode: int | None = None,
    ) -> list[SearchResult]:
        """Scrape a film/series detail page and load its devideosrc links.

        Series links are filtered to the requested *season* / *episode*.
        """
        detail_url = result["url"]
        html = await self._fetch_text(detail_url, context="detail")
        if html is None:
            return []

        parser = await parse_page(_DetailPageParser(self.base_url), html)

        player = devideosrc.find_player(html)
        if player is None:
            self._log.debug("hdfilme_no_player", url=detail_url)
            return []

        client = await self._ensure_client()
        found = await devideosrc.fetch_links(
            client, player, **self._request_kwargs(client)
        )
        links = found.links
        is_series = found.kind == "tv" or parser.is_series

        if season is not None:
            if not is_series:
                return []  # films are skipped when season/episode are requested
            links = filter_episodes(links, season, episode)

        if not links:
            self._log.debug("hdfilme_no_streams", url=detail_url)
            return []

        title = parser.title or result.get("title", "")
        year = parser.year or result.get("year", "")
        genres = ", ".join(parser.genres) if parser.genres else ""

        category = stream_category(parser.genres, is_series=is_series)

        metadata = {
            "year": year,
            "genres": genres,
            "quality": parser.quality or result.get("quality", ""),
            "duration": parser.duration or result.get("duration", ""),
            "imdb_id": parser.imdb_id or player.imdb_id,
            "imdb_url": parser.imdb_url,
            "tmdb_url": parser.tmdb_url,
        }
        description = f"{genres} ({year})" if genres and year else genres or year

        return [
            SearchResult(
                title=title,
                download_link=links[0]["link"],
                download_links=links,
                source_url=detail_url,
                category=category,
                description=description,
                metadata=metadata,
            )
        ]

    async def _scrape_all_details(
        self,
        items: list[dict[str, str]],
        season: int | None = None,
        episode: int | None = None,
    ) -> list[SearchResult]:
        """Scrape detail pages with bounded concurrency."""
        sem = self._new_semaphore()

        async def _bounded(r: dict[str, str]) -> list[SearchResult]:
            async with sem:
                return await self._scrape_detail(r, season=season, episode=episode)

        gathered = await asyncio.gather(
            *[_bounded(r) for r in items],
            return_exceptions=True,
        )

        results: list[SearchResult] = []
        for item in gathered:
            if isinstance(item, list):
                for sr in item:
                    if isinstance(sr, SearchResult):
                        results.append(sr)
        return results

    async def _devideosrc_lookup(
        self,
        query: str,
        category: int | None,
        season: int | None,
        episode: int | None,
    ) -> list[SearchResult]:
        """Links from the shared devideosrc player via the IMDb id.

        Stremio requests carry the IMDb id, so the player answers directly
        without the Cloudflare-gated site search.
        """
        external = search_external_ids.get(None)
        if external is None or not external.imdb_id:
            return []
        client = await self._ensure_client()
        try:
            lookup = await devideosrc.lookup_request(
                client,
                title=query,
                imdb_id=external.imdb_id,
                content_type=external.content_type,
                category=category,
                season=season,
                episode=episode,
                **self._request_kwargs(client),
            )
        except Exception as exc:  # noqa: BLE001
            self._log.warning(
                "hdfilme_devideosrc_error",
                imdb_id=external.imdb_id,
                error=str(exc),
            )
            return []
        results = [lookup.result] if lookup.result is not None else []
        if lookup.kind is not None:
            self._log.info(
                "hdfilme_devideosrc_lookup",
                imdb_id=external.imdb_id,
                kind=lookup.kind,
                result_count=len(results),
            )
        return results

    async def _direct_lookup(
        self,
        query: str,
        category: int | None,
        season: int | None,
        episode: int | None,
    ) -> list[SearchResult]:
        """Open the title's page by TMDB id when the site search misses it.

        A short or localized title (``Es``/``It``) can be absent from the
        site's search results although its page exists; the page accepts the
        TMDB id without a slug. An empty result leaves the caller to run the
        normal text search.
        """
        external = search_external_ids.get(None)
        if external is None or external.tmdb_id is None:
            return []
        kind = external.content_type
        if kind is None:
            kind = "series" if category == 5000 or season is not None else "movie"
        path = (
            f"/serie/{external.tmdb_id}"
            if kind == "series"
            else f"/filme1/{external.tmdb_id}"
        )
        hit = {
            "title": query,
            "url": f"{self.base_url}{path}",
            "year": "",
            "duration": "",
            "quality": "",
        }
        found = await self._scrape_detail(hit, season=season, episode=episode)
        if category is not None:
            found = filter_by_category(found, category)
        self._log.info(
            "hdfilme_direct_lookup",
            tmdb_id=external.tmdb_id,
            kind=kind,
            result_count=len(found),
        )
        return found

    async def search(
        self,
        query: str,
        category: int | None = None,
        season: int | None = None,
        episode: int | None = None,
    ) -> list[SearchResult]:
        """Search the hdfilme network and return results with stream links."""
        if category is None and season is not None:
            category = 5000  # a season request is a series request
        if category is not None:
            category = served_category(category, STREAM_CATEGORIES)
            if category is None:
                return []  # the site has films and series only
        await self._ensure_client()

        if query:
            direct = await self._devideosrc_lookup(query, category, season, episode)
            if direct:
                return direct
            direct = await self._direct_lookup(query, category, season, episode)
            if direct:
                return direct
            # Each hit costs a detail page and its player: scrape real matches only
            all_items = relevant_hits(
                await self._search_page(query),
                query,
                hit_title,
                limit=SINGLE_TITLE_HITS if season is not None else None,
            )[:_TITLE_SCRAPE_HITS]
        elif category is not None:
            path = _CATEGORY_PATH_MAP[category - category % 1000]
            all_items = await self._browse_category(path)
        else:
            return []

        if not all_items:
            return []

        all_items = all_items[: self.effective_max_results]
        results = await self._scrape_all_details(
            all_items, season=season, episode=episode
        )

        if category is not None:
            results = filter_by_category(results, category)

        return results


plugin = HdfilmePlugin()
