"""aniworld.to Python plugin for Scavengarr.

Scrapes aniworld.to (German anime streaming site) with:
- httpx for all requests (server-rendered HTML, JSON search API)
- GET /api/search/suggest?term={query} -> JSON {shows, episodes, ...}
  (the site's 2026-12 rebuild replaced the former POST /ajax/search)
- Detail page scraping for metadata (description, genres, cover image)
- Episode page scraping for hoster redirect links (VOE, Filemoon, etc.)
- A Stremio request's episode located on the site's own season pages
  (``locates_episodes``: the index of ``episode_index.py``, cached 7 days)
- Category: always 5070 (Anime) since site is anime-only
- Bounded concurrency for detail page scraping

Domains: aniworld.to, aniworld.cc (both on aniworld.domains; aniworld.info is a
scam copy with ad pages).
No authentication required.
"""

from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import urljoin

from selectolax.lexbor import LexborHTMLParser

from scavengarr.domain.entities.stremio import EpisodeRef
from scavengarr.domain.plugins.base import SearchResult
from scavengarr.infrastructure.plugins.dom import parse_page
from scavengarr.infrastructure.plugins.episode_index import (
    Located,
    RowSelectors,
    episode_index,
    is_partial_series,
    locate,
)
from scavengarr.infrastructure.plugins.httpx_base import HttpxPluginBase
from scavengarr.infrastructure.plugins.relevance import (
    SINGLE_TITLE_HITS,
    hit_title,
    relevant_hits,
)

# ---------------------------------------------------------------------------
# Configurable settings
# ---------------------------------------------------------------------------
# aniworld.info is a scam copy with ad pages (JDownloader SerienStreamTo)
_DOMAINS = ["aniworld.to", "aniworld.cc"]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# A series' page. The search lists ``/anime/<slug>`` (the 2026-12 rebuild;
# ``/anime/stream/<slug>`` still redirects there), so both forms match while
# FAQ pages and episode pages do not.
_SERIES_LINK_RE = re.compile(r"^/anime/(?:stream/)?[^/]+/?$")

# A season's page in the series page's navigation (the episode links of
# the navigation end in /episode-M)
_SEASON_HREF_RE = re.compile(r"/staffel-(\d+)/?$")

# A season page's episode rows (2026-12 rebuild): the number in its own
# cell, the German title beside the English one (One Piece's end in
# "[Episode 062]", the absolute number)
_ROW_SELECTORS = RowSelectors(
    row="tr.episode-row",
    number=".episode-number-cell",
    german=".episode-title-ger",
    english=".episode-title-eng",
)

# Language key mapping from aniworld.to data-lang-key (before the rebuild)
# and data-language-id (after it) attributes.
_LANG_MAP: dict[str, str] = {
    "1": "German Dub",
    "2": "English Sub",
    "3": "German Sub",
}

# Language key mapping from the episode page's data-track-key attribute:
# the dub track, the German-subtitled original, the English-subtitled
# original and the original audio. It is what the labels resolve to anyway,
# but survives a label rewording.
_LANG_BY_TRACK: dict[str, str] = {
    "de": "German Dub",
    "ja+de": "German Sub",
    "ja+en": "English Sub",
    "ja": "Original",
}


def _apostrophe_free_query(query: str) -> str | None:
    """The longest run of words in *query* that has no apostrophe.

    The former ``/ajax/search`` answered an empty body for any keyword that
    contains an apostrophe ("JoJo's Bizarre Adventure", "Grey's Anatomy"),
    so the plugin searched nothing; the 2026-12 ``/api/search/suggest``
    answers such terms ("JoJo's Bizarre Adventure (2012)"), and the variant
    stays as a fallback for the old domain or a regression. The site matches
    a contiguous part of the title, so "Bizarre Adventure" finds the same
    series. ``None`` when the query has no apostrophe or every word of
    it has one.
    """
    if not any(mark in query for mark in ("'", "\u2019")):
        return None
    runs: list[list[str]] = []
    current: list[str] = []
    for word in query.split():
        if any(mark in word for mark in ("'", "\u2019")):
            if current:
                runs.append(current)
                current = []
        else:
            current.append(word)
    if current:
        runs.append(current)
    if not runs:
        return None
    longest = max(runs, key=lambda run: (len(run), sum(len(word) for word in run)))
    variant = " ".join(longest)
    return variant if variant != query else None


class _DetailPageParser:
    """Parse aniworld.to anime detail page (selectolax).

    Extracts:
    - Description from ``[data-desc-body]`` in ``p.series-desc`` (the
      text the page shows; a ``p.series-desc`` without one carries it)
    - Genres from ``a.series-genre-tag`` elements
    - Cover image URL from the hero's first ``img[data-src]`` under
      ``/media/images/channel/`` (the poster; the backdrop is ``og:image``)
    - First episode URL from ``a.series-play-btn``
    - The season numbers from the navigation's ``/staffel-N`` links

    The 2026-12 rebuild replaced the former theme's ``.seri_des``,
    ``div.genres ul li a``, ``.seriesCoverBox`` and ``table.seasonEpisodesList``.
    """

    def __init__(self, base_url: str) -> None:
        self._base_url = base_url

        self.description = ""
        self.genres: list[str] = []
        self.cover_url = ""
        self.first_episode_url = ""
        self.seasons: list[int] = []

    def feed(self, html: str) -> None:
        tree = LexborHTMLParser(html)
        self.description = _description(tree)
        self.genres = [
            link.text().strip()
            for link in tree.css("a.series-genre-tag")
            if link.text().strip()
        ]
        self.cover_url = _first_attr(
            tree, "img[data-src]", "data-src", self._base_url, "/media/images/channel/"
        )
        self.first_episode_url = _first_attr(
            tree,
            "a.series-play-btn",
            "href",
            self._base_url,
            ("/staffel-", "/episode-"),
        )
        self.seasons = _season_numbers(tree)


def _description(tree: LexborHTMLParser) -> str:
    """The series description: the text of ``[data-desc-body]`` inside
    ``p.series-desc``, which excludes the "mehr" toggle and the trailing
    credits; a paragraph without the body span (the former theme's
    ``.seri_des``, or the new one before its script fills the span) carries
    its own text, toggle included."""
    for node in tree.css("[data-desc-body]"):
        text = node.text().strip()
        if text:
            return text
    for node in tree.css("p.series-desc"):
        text = node.text().strip()
        if text:
            return text
    return ""


def _first_attr(
    tree: LexborHTMLParser,
    selector: str,
    attribute: str,
    base_url: str,
    contains: str | tuple[str, ...],
) -> str:
    """The absolute URL in the *attribute* of the first *selector* element
    whose value has every part of *contains* (the cover under the channel
    path, the first episode of a ``/staffel-N/episode-M`` link)."""
    parts = (contains,) if isinstance(contains, str) else contains
    for node in tree.css(selector):
        value = node.attributes.get(attribute) or ""
        if all(part in value for part in parts):
            return urljoin(base_url, value)
    return ""


def _season_numbers(tree: LexborHTMLParser) -> list[int]:
    """The seasons the page's navigation links (``/staffel-N``), sorted."""
    seasons: set[int] = set()
    for link in tree.css("a[href*='/staffel-']"):
        found = _SEASON_HREF_RE.search(link.attributes.get("href") or "")
        if found:
            seasons.add(int(found.group(1)))
    return sorted(seasons)


class _EpisodePageParser:
    """Parse aniworld.to episode page for hoster links (selectolax).

    Extracts hoster links from the 2026-12 theme's hoster buttons::

        <li class="hb-host-li" data-track-key="de" data-hb-link-id="123">
          <button class="hb-item hb-host-item"
                  data-play-url="/r?t=..."
                  data-provider-name="VOE"
                  data-language-label="Deutsch · Synchron"
                  data-language-id="1"
                  data-track-key="de">
            <span class="hb-item__text">VOE</span>
          </button>
        </li>

    The former theme's ``li[data-lang-key][data-link-target]`` (a
    ``/redirect/NNN`` link named by an ``<h4>``) is kept as a fallback for
    a domain that still serves the old markup.
    """

    def __init__(self, base_url: str) -> None:
        self._base_url = base_url
        self.hoster_links: list[dict[str, str]] = []

    def feed(self, html: str) -> None:
        tree = LexborHTMLParser(html)
        for button in tree.css("button[data-play-url]"):
            play_url = button.attributes.get("data-play-url") or ""
            hoster_name = button.attributes.get("data-provider-name") or ""
            if not hoster_name:
                label = button.css_first(".hb-item__text")
                hoster_name = label.text().strip() if label is not None else ""
            if not play_url or not hoster_name:
                continue
            track = button.attributes.get("data-track-key") or ""
            lang_key = button.attributes.get("data-language-id") or ""
            # An unknown track stays unknown rather than leaking the site's
            # own label ("Deutsch · Synchron") into the app's vocabulary
            language = _LANG_BY_TRACK.get(track) or _LANG_MAP.get(lang_key) or ""
            self.hoster_links.append(
                {
                    "hoster": hoster_name.lower(),
                    "link": urljoin(self._base_url, play_url),
                    "language": language,
                }
            )
        if self.hoster_links:
            return
        for li in tree.css("li[data-lang-key][data-link-target]"):
            lang_key = li.attributes.get("data-lang-key") or ""
            redirect = li.attributes.get("data-link-target") or ""
            if not lang_key or not redirect:
                continue
            # The <h4> names the hoster
            for h4 in li.css("h4"):
                hoster_name = h4.text().strip()
                if hoster_name:
                    self.hoster_links.append(
                        {
                            "hoster": hoster_name.lower(),
                            "link": urljoin(self._base_url, redirect),
                            "language": _LANG_MAP.get(lang_key, lang_key),
                        }
                    )


class AniworldPlugin(HttpxPluginBase):
    """Python plugin for aniworld.to using httpx."""

    name = "aniworld"
    version = "1.0.0"
    mode = "httpx"
    provides = "stream"

    _domains = _DOMAINS
    # The official list of the site's addresses; the site links it
    domain_list_url = "https://aniworld.domains/"
    domain_marker = 'a[href*="aniworld.domains"]'

    # A Stremio request's episode is located on the site's season pages
    # (the Staffeln are the site's own, not IMDb's seasons)
    locates_episodes = True

    async def _suggest_search(self, query: str) -> list[dict[str, str]]:
        """Search via the site's JSON suggest API.

        ``GET /api/search/suggest?term=`` answers
        ``{"shows": [{"name", "url", "year", "poster"}], "episodes": [...]}``;
        the plugin keeps the shows as {title, description, link} dicts. A
        failure of the site raises (a timeout, no domain answering), so the
        plugin record counts it.
        """
        body = await self._fetch_search_page(
            "/api/search/suggest",
            params={"term": query},
            context="search_api",
        )
        if body is None or not body.strip():
            return []

        try:
            data = json.loads(body)
        except ValueError:
            self._log.warning("aniworld_invalid_json", context="search_api")
            return []
        shows = data.get("shows") if isinstance(data, dict) else None
        if not isinstance(shows, list):
            return []

        results: list[dict[str, str]] = []
        for item in shows:
            if not isinstance(item, dict):
                continue
            # "name"/"url" now; "title"/"link" were the old search's keys
            title = item.get("name") or item.get("title") or ""
            link = item.get("url") or item.get("link") or ""
            year = item.get("year")
            if title and _SERIES_LINK_RE.match(link):
                results.append(
                    {
                        "title": _strip_html_tags(title),
                        "link": link,
                        "description": str(year) if year else "",
                    }
                )

        self._log.info(
            "aniworld_search_results",
            query=query,
            results=len(results),
        )
        return results[: self.effective_max_results]

    async def _scrape_detail(
        self,
        item: dict[str, str],
        season: int | None = None,
        episode: int | None = None,
        episode_ref: EpisodeRef | None = None,
        *,
        sem: asyncio.Semaphore | None = None,
    ) -> SearchResult | None:
        """Scrape anime detail page and episode for hoster links.

        With *episode_ref* the episode page is the row the reference
        locates on the site's season pages (none located: no result).
        When *season* alone is given the plugin navigates directly to
        ``{series}/staffel-{season}/episode-{episode or 1}``
        instead of scraping the first episode on the detail page.
        *sem* bounds the link-out resolution as well as the page fetches.
        """
        detail_url = item["link"]
        if not detail_url.startswith("http"):
            detail_url = urljoin(self.base_url, detail_url)

        # Fetch detail page
        resp = await self._safe_fetch(detail_url, context="detail_page")
        if resp is None:
            return None

        detail_parser = await parse_page(_DetailPageParser(self.base_url), resp.text)

        page = await self._episode_page(
            detail_url,
            detail_parser,
            season,
            episode,
            episode_ref,
            name=item.get("title", ""),
        )
        if page is None:
            return None
        ep_url, placement = page
        hoster_links = await self._scrape_episode(ep_url, sem=sem)
        if not hoster_links:
            self._log.debug("aniworld_no_hosters", url=detail_url)
            return None

        title = item.get("title", "")
        genres = ", ".join(detail_parser.genres) if detail_parser.genres else ""
        description = detail_parser.description or item.get("description", "")

        metadata: dict[str, str | int] = {
            "genres": genres,
            "cover_url": detail_parser.cover_url,
            **placement,
        }

        return SearchResult(
            title=title,
            download_link=hoster_links[0]["link"],
            download_links=hoster_links,
            source_url=detail_url,
            category=5070,
            description=description,
            metadata=metadata,
        )

    async def _episode_page(
        self,
        detail_url: str,
        detail: _DetailPageParser,
        season: int | None,
        episode: int | None,
        episode_ref: EpisodeRef | None,
        *,
        name: str,
    ) -> tuple[str, dict[str, str | int]] | None:
        """The episode page to scrape and the placement its result claims
        (``season`` and ``episode`` for the Stremio episode filter).

        A reference: the row it locates on the series named *name*, the
        located row's page, the request's season and
        episode, the site's as ``site_season`` and ``site_episode`` and the
        evidence as ``episode_located_by``. A season: the page built from
        the numbers (a season without episode starts at its first episode).
        Else the series page's first episode, no placement claimed.
        """
        series = detail_url.rstrip("/")
        if episode_ref is not None:
            located = await self._locate_episode(
                series, detail.seasons, episode_ref, name
            )
            if located is None:
                return None
            return (
                f"{series}/staffel-{located.row.season}/episode-{located.row.episode}",
                {
                    "season": episode_ref.season,
                    "episode": episode_ref.episode,
                    "site_season": located.row.season,
                    "site_episode": located.row.episode,
                    "episode_located_by": located.by,
                },
            )
        if season is not None:
            # Episode pages live below the series page
            # ({series}/staffel-N/episode-M)
            return (
                f"{series}/staffel-{season}/episode-{episode or 1}",
                {"season": season, "episode": episode or 1},
            )
        if detail.first_episode_url:
            return detail.first_episode_url, {}
        self._log.debug("aniworld_no_hosters", url=detail_url)
        return None

    async def _locate_episode(
        self, series_url: str, seasons: list[int], ref: EpisodeRef, name: str
    ) -> Located | None:
        """The row of the series' season pages *ref* means (the index is
        cached per series); ``None``, logged, when no row matches. On a
        series whose *name* is only a shorter form of the request's titles
        (``is_partial_series``) the title alone places it.

        A series page without season links is a single season: its
        episode table is ``/staffel-1``.
        """
        slug = series_url.rsplit("/", 1)[-1]
        index = await episode_index(
            cache=self._cache,
            key=f"aniworld:episodes:v1:{slug}",
            # staffel-0 is the site's specials; a nav that lists only that
            # is a single-season series whose table is staffel-1
            seasons=[number for number in seasons if number >= 1] or [1],
            season_url=lambda number: f"{series_url}/staffel-{number}",
            fetch_html=self._season_html,
            selectors=_ROW_SELECTORS,
            semaphore=self._new_semaphore(),
        )
        partial = is_partial_series([name], ref)
        located = locate(index, ref, partial=partial)
        reference = {
            "slug": slug,
            "season": ref.season,
            "episode": ref.episode,
            "absolute": ref.absolute,
            "absolute_source": ref.source,
            "partial": partial,
        }
        if located is None:
            self._log.info("aniworld_episode_not_located", rows=len(index), **reference)
            return None
        self._log.info(
            "aniworld_episode_located",
            site_season=located.row.season,
            site_episode=located.row.episode,
            located_by=located.by,
            **reference,
        )
        return located

    async def _season_html(self, url: str) -> str | None:
        resp = await self._safe_fetch(url, context="season_page")
        return resp.text if resp is not None else None

    async def _scrape_episode(
        self, url: str, *, sem: asyncio.Semaphore | None = None
    ) -> list[dict[str, str]]:
        """Scrape an episode page for hoster links.

        Each link is the site's own ``/r?t=`` token, which answers a 302 to
        the hoster. The site redirects a token only to a client that holds
        the session and opens it from the episode page, so the base's
        ``_resolve_own_links()`` follows them here, with the client that just
        read that page, and the hoster URL is what the result carries. A token
        that does not resolve is dropped: a link the resolvers and the
        validator cannot follow would only reach the player as a dead one.
        """
        resp = await self._safe_fetch(url, context="episode_page")
        if resp is None:
            return []

        parser = await parse_page(_EpisodePageParser(self.base_url), resp.text)
        return await self._resolve_own_links(parser.hoster_links, sem=sem, referer=url)

    async def _scrape_all_details(
        self,
        items: list[dict[str, str]],
        season: int | None = None,
        episode: int | None = None,
        episode_ref: EpisodeRef | None = None,
        *,
        sem: asyncio.Semaphore | None = None,
    ) -> list[SearchResult]:
        """Scrape detail pages with bounded concurrency."""
        bound = sem or self._new_semaphore()

        async def _bounded(item: dict[str, str]) -> SearchResult | None:
            async with bound:
                return await self._scrape_detail(
                    item,
                    season=season,
                    episode=episode,
                    episode_ref=episode_ref,
                    sem=bound,
                )

        gathered = await asyncio.gather(
            *[_bounded(item) for item in items],
            return_exceptions=True,
        )

        results: list[SearchResult] = []
        for result in gathered:
            if isinstance(result, SearchResult):
                results.append(result)
        return results

    async def search(
        self,
        query: str,
        category: int | None = None,
        season: int | None = None,
        episode: int | None = None,
        *,
        episode_ref: EpisodeRef | None = None,
    ) -> list[SearchResult]:
        """Search aniworld.to and return results with hoster links.

        With *episode_ref* (a Stremio request whose catalog entry is known)
        each series' episode is located on its season pages; without it
        the page is built from *season* and *episode* as the site counts.
        """
        if not query:
            return []

        # Category filter: site is anime-only (5070).
        # Accept parent category 5000 (any TV) as well as exact 5070.
        if not self._category_matches(category, 5070):
            return []

        await self._ensure_client()
        await self._verify_domain()

        items = await self._suggest_search(query)
        if not items:
            # A search that finds nothing may still be the apostrophe the
            # old endpoint refused; a quote-free part of the title finds
            # the same series
            variant = _apostrophe_free_query(query)
            if variant is not None:
                items = await self._suggest_search(variant)
        all_items = relevant_hits(
            items,
            query,
            hit_title,
            limit=SINGLE_TITLE_HITS if season is not None else None,
        )
        if not all_items:
            return []

        sem = self._new_semaphore()
        return await self._scrape_all_details(
            all_items,
            season=season,
            episode=episode,
            episode_ref=episode_ref,
            sem=sem,
        )


def _strip_html_tags(text: str) -> str:
    """Remove HTML tags from a string (e.g. <em> from search results)."""
    return LexborHTMLParser(text).text().strip()


plugin = AniworldPlugin()
