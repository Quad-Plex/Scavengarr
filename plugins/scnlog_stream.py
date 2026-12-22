"""Scnlog German releases as Stremio streams (Scavengarr plugin).

Scnlog's German section lists German scene releases (movies and series).
This plugin turns every release with a playable MultiUp mirror into a
Stremio stream: the MultiUp resolver selects the free GoFile mirror and
resolves it to the original file. Release NFOs are still checked to label
releases with a confirmed German 5.1 track (``audio_layout=5.1``), which the
stream sorter ranks above otherwise equal stereo streams; releases without
5.1 audio stay in the list. Other Scavengarr stream plugins cover the stereo
German streaming sites.

The Torznab ``scnlog`` download plugin is left unchanged; this one subclasses
it and overrides the search for stream links.
"""

from __future__ import annotations

import asyncio
import importlib.util
import re
import sys
from itertools import zip_longest
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

from scavengarr.domain.plugins.base import SearchResult
from scavengarr.infrastructure.hoster_resolvers import extract_domain
from scavengarr.infrastructure.plugins.categories import served_category
from scavengarr.infrastructure.plugins.relevance import relevant_hits


def _load_base():
    name = "scavengarr_plugin_scnlog_base"
    module = sys.modules.get(name)
    if module is not None:
        return module
    path = Path(__file__).with_name("scnlog.py")
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load scnlog base plugin from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


_base = _load_base()

_GERMAN_RE = re.compile(r"(?i)(?:\bgerman\b|\bdeutsch\b|\bger\b|\bdeu\b|\bde\b|\(de\))")
# 5.1 spelled as the numeric layout, "6 channels/Kanäle", or a 6-channel
# field in MediaInfo-style NFOs.
_FIVE_ONE_RE = re.compile(
    r"(?i)(?:"
    r"\b5\.1\b"
    r"|\b6\s*(?:channels?|ch|kan(?:ä|ae)?l(?:e|en)?)\b"
    r"|\b(?:channels?|kan(?:ä|ae)?l(?:e|en)?)\s*[:=]\s*6\b"
    r"|channel\s+layout\s*[:=]\s*L\s+R\s+C\s+LFE\s+Ls\s+Rs\b"
    r")"
)
_AUDIO_WORDS_RE = re.compile(
    r"(?i)(?:\baudio\b|\bton\b|\bspur\b|\bcodec\b|\bformat\b"
    r"|\bchannel(?:s|layout)?\b|\bkan(?:ä|ae)?l(?:e|en)?\b"
    r"|\bac-?3\b|\be-?ac-?3\b|\bddp\b|\bdolby\b|\bdts\b|\bopus\b"
    r"|\baac\b|\btruehd\b|\blpcm\b)"
)
_SUBTITLE_RE = re.compile(r"(?i)\b(?:untertitel|subtitle|subtitles|subs?|forced)\b")
_AUDIO_HEADING_RE = re.compile(r"(?i)^(?:audio|ton|spur)(?:\s*#?\s*\d+)?\s*:?\s*$")
_SECTION_HEADING_RE = re.compile(
    r"(?i)^(?:video|text|menu|untertitel|subtitle|subtitles|general"
    r"|container|datei|file)\b"
)
_HTTP_PAGE_RE = re.compile(r"(?i)^\s*(?:<!doctype\s+html|<html\b|<title\b)")
_EPISODE_RE = re.compile(r"(?i)(?:^|[._\-\s(])S(\d{1,2})E(\d{1,3})(?=$|[._\-\s)])")
_GERMAN_RELEASE_RE = re.compile(r"(?i)\b(?:german|deutsch)\b")
_ARCHIVE_SUFFIXES = (".rar", ".zip", ".7z", ".iso")
_ARCHIVE_PART_RE = re.compile(r"\.(?:r\d{2}|\d{3})$")
# The movies section mixes all release languages and the foreign/german
# section carries German series (and German-language films). Searching
# episode-coded series queries and German-tagged movie queries cuts out
# unrelated rows before the bounded detail/NFO checks.
_MOVIE_PATHS = ("movies/", "foreign/german/")
_SERIES_PATHS = ("foreign/german/",)
_OFFERED_CATEGORIES = (2000, 2010, 5000, 5020)
_NFO_CACHE_MAX = 256
_VALIDATION_BATCH_SIZE = 8
# Rows of one search() call that get a detail page (and at most one NFO each)
_MAX_DETAIL_ROWS = 20
_APOSTROPHES_RE = re.compile(r"['’`´]")
_TRACK_LINE_RE = re.compile(r"(?i)^\s*(?:#\s*\d+|track\s*#?\s*\d+)\b")


def _segment_is_german_51(segment: str) -> bool:
    if _SUBTITLE_RE.search(segment):
        return False
    return bool(
        _GERMAN_RE.search(segment)
        and _FIVE_ONE_RE.search(segment)
        and _AUDIO_WORDS_RE.search(segment)
    )


def _track_segments(lines: list[str]) -> list[list[str]]:
    """Split a multi-line audio block at ``#1``/``Track 1`` boundaries."""
    if not any(_TRACK_LINE_RE.match(line) for line in lines):
        return [lines]
    segments: list[list[str]] = []
    current: list[str] = []
    for line in lines:
        if _TRACK_LINE_RE.match(line) and current:
            segments.append(current)
            current = []
        current.append(line)
    if current:
        segments.append(current)
    return segments


def _block_is_german_51(lines: list[str]) -> bool:
    return any(
        _segment_is_german_51(" ".join(segment))
        for segment in _track_segments(lines)
        if segment
    )


def _has_single_line_german_51(nfo: str) -> bool:
    return any(
        _segment_is_german_51(segment)
        for line in nfo.splitlines()
        for segment in line.split("|")
    )


def _audio_blocks(nfo: str) -> list[list[str]]:
    blocks: list[list[str]] = []
    current: list[str] | None = None
    for line in nfo.splitlines():
        stripped = line.strip()
        if _AUDIO_HEADING_RE.match(stripped):
            if current is not None:
                blocks.append(current)
            current = []
            continue
        if current is None:
            continue
        if _SECTION_HEADING_RE.match(stripped):
            blocks.append(current)
            current = None
            continue
        if stripped:
            current.append(stripped)
    if current is not None:
        blocks.append(current)
    return blocks


def _has_multiline_german_51(nfo: str) -> bool:
    return any(_block_is_german_51(block) for block in _audio_blocks(nfo))


def has_german_51(nfo: str) -> bool:
    """Whether the NFO confirms a German 5.1 audio track.

    Handles both single-line NFO audio declarations (tracks separated by
    ``|``) and MediaInfo-style blocks where fields sit on separate lines.
    German and 5.1 must belong to the same track, not just the same line.
    """
    if _HTTP_PAGE_RE.search(nfo[:200]):
        return False
    return _has_single_line_german_51(nfo) or _has_multiline_german_51(nfo)


def _is_multiup(url: str) -> bool:
    try:
        return extract_domain(url) == "multiup"
    except Exception:  # noqa: BLE001
        return False


def _is_archive_url(url: str) -> bool:
    """Multipart scene archives are not single-file playable streams."""
    path = urlparse(url).path.lower()
    return path.endswith(_ARCHIVE_SUFFIXES) or bool(_ARCHIVE_PART_RE.search(path))


def _matches_episode(title: str, season: int | None, episode: int | None) -> bool:
    """Drop rows naming another episode; leave non-episode titles to the app."""
    if season is None or episode is None:
        return True
    match = _EPISODE_RE.search(title)
    if match is None:
        return True
    return int(match.group(1)) == season and int(match.group(2)) == episode


def _select_rows(
    groups: list[list[dict[str, str]]],
    query: str,
    season: int | None,
    episode: int | None,
) -> list[dict[str, str]]:
    """The rows worth a detail page: the relevant ones, *groups* taking turns."""
    unique = {
        row["detail_url"]: (index, row)
        for index, rows in enumerate(groups)
        for row in rows
        if _matches_episode(row["title"], season, episode)
    }
    rows = list(unique.values())

    def title(hit: tuple[int, dict[str, str]]) -> str:
        return hit[1]["title"]

    # Release names drop apostrophes ("Grey's" is "Greys"), the word match
    # of relevant_hits() splits at them
    joined = _APOSTROPHES_RE.sub("", query)
    hits = relevant_hits(rows, joined, title, fallback=0) or relevant_hits(
        rows, query, title
    )
    ranked = [[row for group, row in hits if group == i] for i in range(len(groups))]
    return [row for turn in zip_longest(*ranked) for row in turn if row is not None]


class ScnlogStreamPlugin(_base.ScnlogPlugin):
    """Scnlog German movie/series releases with optional 5.1 audio labels."""

    name = "scnlog_stream"
    provides = "stream"
    languages = ["de", "en"]

    # Successful NFOs by release title: NFOs do not change, and the same
    # release is validated again on later requests (the search cache expires).
    _nfo_cache: dict[str, str]

    # Shared by parallel searches; made on first use, after the config
    # override of ``_max_concurrent``
    _request_slots: asyncio.Semaphore | None = None

    def _slots(self) -> asyncio.Semaphore:
        slots = self._request_slots
        if slots is None:
            slots = self._request_slots = self._new_semaphore()
        return slots

    async def cleanup(self) -> None:
        self._request_slots = None
        await super().cleanup()

    async def _nfo(self, title: str) -> str | None:
        """The release NFO, remembered per title after a successful fetch.

        A failed fetch (timeout, error, challenge) is not cached: it says
        nothing about the release and the next request retries it.
        """
        cache = getattr(self, "_nfo_cache", None)
        if cache is None:
            cache = {}
            self._nfo_cache = cache
        if title in cache:
            return cache[title]
        nfo = await self._fetch_text(
            f"{self.base_url}/nfo?dl={quote(title, safe='')}",
            context="nfo",
        )
        if nfo is not None:
            if len(cache) >= _NFO_CACHE_MAX:
                cache.pop(next(iter(cache)))
            cache[title] = nfo
        return nfo

    async def _build_result(self, item: dict[str, str]) -> SearchResult | None:
        detail_url = urljoin(self.base_url, item["detail_url"])
        async with self._slots():
            title, links = await self._scrape_detail(detail_url)
        title = title or item["title"]
        if not title:
            return None
        multiup = next(
            (
                str(link.get("link") or "")
                for link in links
                if _is_multiup(str(link.get("link") or ""))
                and not _is_archive_url(str(link.get("link") or ""))
            ),
            "",
        )
        if not multiup:
            return None
        return SearchResult(
            title=title,
            release_name=title,
            download_link=multiup,
            download_links=[{"hoster": "multiup", "link": multiup}],
            source_url=detail_url,
            category=_base._row_category(item),
            metadata={},
        )

    async def _label_audio(self, result: SearchResult) -> None:
        async with self._slots():
            nfo = await self._nfo(result.title)
        if nfo and has_german_51(nfo):
            result.metadata["audio_layout"] = "5.1"
            for link in result.download_links or []:
                link["audio_layout"] = "5.1"

    async def _movie_path_rows(
        self, query: str, category: int | None
    ) -> list[dict[str, str]]:
        # The movies section carries every language; query German- and
        # Deutsch-tagged releases together instead of paginating unrelated
        # releases or stopping after one query's rows later fail NFO/MultiUp.
        outcomes = await asyncio.gather(
            self._paginate_search(f"{query} German", "movies/", category),
            self._paginate_search(f"{query} Deutsch", "movies/", category),
            return_exceptions=True,
        )
        rows: list[dict[str, str]] = []
        errors: list[Exception] = []
        for outcome in outcomes:
            if isinstance(outcome, Exception):
                errors.append(outcome)
                self._log.warning("scnlog_stream_query_error", error=str(outcome))
                continue
            for row in outcome:
                if _GERMAN_RELEASE_RE.search(row.get("title", "")):
                    rows.append(row)
        if len(errors) == len(outcomes):
            raise errors[0]
        return rows

    def _collect_results(self, raw: list[object]) -> list[SearchResult]:
        results: list[SearchResult] = []
        for result in raw:
            if isinstance(result, SearchResult):
                results.append(result)
            elif isinstance(result, Exception):
                self._log.warning("scnlog_stream_error", error=str(result))
        return results

    async def _validate_rows(self, rows: list[dict[str, str]]) -> list[SearchResult]:
        results: list[SearchResult] = []
        target = self.effective_max_results
        for start in range(0, len(rows), _VALIDATION_BATCH_SIZE):
            raw = await asyncio.gather(
                *map(self._build_result, rows[start : start + _VALIDATION_BATCH_SIZE]),
                return_exceptions=True,
            )
            results.extend(self._collect_results(list(raw)))
            if len(results) >= target:
                break
        results = results[:target]
        labelled = await asyncio.gather(
            *map(self._label_audio, results), return_exceptions=True
        )
        self._collect_results(list(labelled))  # logs a failure, keeps the row
        return results

    async def _search_movies(
        self,
        query: str,
        category: int | None,
        season: int | None,
        episode: int | None,
    ) -> list[SearchResult]:
        outcomes = await asyncio.gather(
            self._movie_path_rows(query, category),
            self._paginate_search(query, "foreign/german/", category),
            return_exceptions=True,
        )
        groups: list[list[dict[str, str]]] = []
        errors: list[Exception] = []
        for outcome in outcomes:
            if isinstance(outcome, Exception):
                errors.append(outcome)
                self._log.warning("scnlog_stream_query_error", error=str(outcome))
            else:
                groups.append(outcome)
        if not groups:
            raise errors[0]
        rows = _select_rows(groups, query, season, episode)
        return await self._validate_rows(rows[:_MAX_DETAIL_ROWS])

    async def _search_series(
        self,
        query: str,
        category: int | None,
        season: int | None,
        episode: int | None,
    ) -> list[SearchResult]:
        path = "foreign/german/"
        tried: list[dict[str, str]] = []
        if season is not None and episode is not None:
            found = await self._paginate_search(
                f"{query} S{season:02d}E{episode:02d}", path, category
            )
            tried = _select_rows([found], query, season, episode)[:_MAX_DETAIL_ROWS]
            results = await self._validate_rows(tried)
            if results or len(tried) == _MAX_DETAIL_ROWS:
                return results
        found = await self._paginate_search(query, path, category)
        seen = {row["detail_url"] for row in tried}
        rows = [
            row
            for row in _select_rows([found], query, season, episode)
            if row["detail_url"] not in seen
        ]
        return await self._validate_rows(rows[: _MAX_DETAIL_ROWS - len(tried)])

    async def search(
        self,
        query: str,
        category: int | None = None,
        season: int | None = None,
        episode: int | None = None,
    ) -> list[SearchResult]:
        if category is not None:
            category = served_category(category, _OFFERED_CATEGORIES)
            if category is None:
                return []
        await self._ensure_client()
        await self._verify_domain()
        if category in (None, 2000, 2010):
            return await self._search_movies(query, category, season, episode)
        return await self._search_series(query, category, season, episode)


plugin = ScnlogStreamPlugin()
