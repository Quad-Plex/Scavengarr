"""oha.to Python plugin for Scavengarr.

Oha.to is a German streaming aggregator (mHub addon protocol v2) with a
small read-only JSON API:
- GET /vod/source/video/{imdb:tt...|tmdb:123}.json for films
- GET /vod/source/series/{imdb:tt...|tmdb:123}:{season}:{episode}.json

Each answer lists hoster links (VOE, Vidsonic, DoodStream, SuperVideo,
Filemoon, Vidoza, Streamtape, Mixdrop, LuluStream) with their audio
languages and optional quality. Oha.to's own resolver is a client-fetch
relay; Scavengarr resolves the hoster links with its own resolvers.

The API identifies a title by IMDb or TMDB id only (no text search); the
Stremio title lookup passes those through ``search_external_ids``. Without
them (Torznab and the live smoke test) the IMDb Suggest API resolves the
title to an IMDb id first.
Mirrors: oha.to, oha.cx, oha.online.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any, Literal
from urllib.parse import quote, urlparse

from scavengarr.domain.entities.stremio import ExternalIds
from scavengarr.domain.plugins.base import PluginUnreachableError, SearchResult
from scavengarr.infrastructure.plugins.categories import (
    filter_by_category,
    served_category,
)
from scavengarr.infrastructure.plugins.constants import (
    DEFAULT_DOMAIN_CHECK_TIMEOUT,
    search_external_ids,
)
from scavengarr.infrastructure.plugins.episodes import episode_label
from scavengarr.infrastructure.plugins.httpx_base import HttpxPluginBase

# ---------------------------------------------------------------------------
# Configurable settings
# ---------------------------------------------------------------------------
_DOMAINS = ["oha.to", "oha.cx", "oha.online"]

# Oha.to names its audio tracks by two-letter code; Scavengarr's language
# parser understands the English names ("German", "English"). Rows of
# languages the ranking does not know (fr, ja) are dropped instead of being
# mislabelled as the plugin's default German.
_LANGUAGE_LABELS = {"de": "German", "en": "English"}

# Oha separates films and series only; its API has no anime label, so a
# 5070 request falls back to the 5000 parent.
_SERVED_CATEGORIES = (2000, 5000)

_IMDB_ID_RE = re.compile(r"^tt\d+$")
# Free IMDb Suggest lookup for title-only searches (Torznab/live smoke)
_IMDB_SUGGEST_URL = "https://v2.sg.media-imdb.com/suggestion/{letter}/{query}.json"
_WANTED_QIDS = {
    "movie": frozenset({"movie", "tvMovie"}),
    "series": frozenset({"tvSeries", "tvMiniSeries"}),
}
# A source's quality badge is a short display label; cap untrusted JSON text.
_MAX_QUALITY_CHARS = 32

ContentKind = Literal["movie", "series"]


def _hoster_from_url(url: str) -> str:
    """Second-level domain of a hoster URL (``voe`` for ``voe.sx``)."""
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return ""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").strip(".")
        _ = parsed.port  # raises ValueError on an invalid port
    except ValueError:
        return ""
    if (
        parsed.scheme not in ("http", "https")
        or not host
        or parsed.username is not None
        or parsed.password is not None
    ):
        return ""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return ""
    parts = host.removeprefix("www.").split(".")
    return parts[-2] if len(parts) >= 2 else ""


def _language_label(languages: Any) -> str | None:
    """The link language label of a source row, None when unsupported.

    ``languages`` is Oha.to's list of two-letter audio codes. German wins
    over English when a row lists both; any other language is not offered
    as a stream link.
    """
    if isinstance(languages, str):
        items: list[Any] = [languages]
    elif isinstance(languages, list):
        items = languages
    else:
        return None
    codes = {
        item.strip().lower() for item in items if isinstance(item, str) and item.strip()
    }
    for code, label in _LANGUAGE_LABELS.items():
        if code in codes:
            return label
    return None


def _quality_label(value: Any) -> str:
    """A source's quality badge, "" when absent or not a short clean text."""
    if not isinstance(value, str):
        return ""
    quality = value.strip()
    if (
        not quality
        or len(quality) > _MAX_QUALITY_CHARS
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in quality)
    ):
        return ""
    return quality


def _links_from_sources(
    sources: list[Any],
    *,
    season: int | None = None,
    episode: int | None = None,
) -> list[dict[str, str]]:
    """Hoster links of Oha.to's ``sources`` list.

    Each link keeps the source's quality badge (``1080p``, ``HD``, ...) and
    language; series links are labelled ``<season>x<episode> <hoster>`` so
    the Stremio episode filter keeps them. Duplicate URLs collapse to the
    first row and non-HTTP or malformed entries are skipped.
    """
    links: list[dict[str, str]] = []
    seen: set[str] = set()
    for source in sources:
        if not isinstance(source, dict):
            continue
        raw_url = source.get("url")
        if not isinstance(raw_url, str):
            continue
        url = raw_url.strip()
        if not url or url in seen:
            continue
        hoster = _hoster_from_url(url)
        if not hoster:
            continue
        language = _language_label(source.get("languages"))
        if language is None:
            continue
        link: dict[str, str] = {
            "hoster": hoster,
            "link": url,
            "language": language,
        }
        quality = _quality_label(source.get("quality"))
        if quality:
            link["quality"] = quality
        if season is not None and episode is not None:
            link["label"] = episode_label(season, episode, hoster)
        seen.add(url)
        links.append(link)
    return links


def _imdb_id(external: ExternalIds | None) -> str:
    """The external IMDb id when it is a valid title id, else ""."""
    if external is None or not isinstance(external.imdb_id, str):
        return ""
    imdb_id = external.imdb_id.strip()
    return imdb_id if _IMDB_ID_RE.fullmatch(imdb_id) else ""


def _tmdb_id(external: ExternalIds | None) -> int | None:
    """The external TMDB id when it is a positive integer, else None."""
    if external is None or external.tmdb_id is None:
        return None
    raw = str(external.tmdb_id).strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else None


def _source_id(external: ExternalIds | None) -> str:
    """Oha.to's title id (``imdb:tt...`` or ``tmdb:123``); "" without one."""
    imdb_id = _imdb_id(external)
    if imdb_id:
        return f"imdb:{imdb_id}"
    tmdb_id = _tmdb_id(external)
    if tmdb_id is not None:
        return f"tmdb:{tmdb_id}"
    return ""


def _content_kind(
    category: int | None,
    season: int | None,
    external: ExternalIds | None,
) -> ContentKind:
    """Film or series endpoint for the request."""
    if external is not None and external.content_type in ("movie", "series"):
        return external.content_type
    if (category is not None and category >= 5000) or season is not None:
        return "series"
    return "movie"


def _episode_numbers(
    season: int | None,
    episode: int | None,
) -> tuple[int, int] | None:
    """The non-negative season and episode, or None when either is missing."""
    if season is None or episode is None:
        return None
    if isinstance(season, bool) or isinstance(episode, bool):
        return None
    try:
        season_i, episode_i = int(season), int(episode)
    except (TypeError, ValueError):
        return None
    if season_i < 0 or episode_i < 0:
        return None
    return season_i, episode_i


def _build_result(
    base_url: str,
    query: str,
    links: list[dict[str, str]],
    external: ExternalIds | None,
    kind: ContentKind,
    season: int | None,
    episode: int | None,
) -> SearchResult:
    """The single SearchResult carrying every link Oha.to returned."""
    metadata: dict[str, Any] = {}
    imdb_id = _imdb_id(external)
    if imdb_id:
        metadata["imdb_id"] = imdb_id
    tmdb_id = _tmdb_id(external)
    if tmdb_id is not None:
        metadata["tmdb_id"] = str(tmdb_id)
    if kind == "series":
        metadata["season"] = season
        metadata["episode"] = episode
    return SearchResult(
        title=query,
        download_link=links[0]["link"],
        download_links=links,
        source_url=f"{base_url}/",
        category=5000 if kind == "series" else 2000,
        metadata=metadata,
    )


class OhaPlugin(HttpxPluginBase):
    """Python plugin for oha.to using httpx (JSON source API)."""

    name = "oha"
    provides = "stream"
    _domains = _DOMAINS

    async def _verify_domain(self) -> None:
        """Pick the first answering mirror with ``GET /``.

        Oha.to's nginx answers HEAD on ``/`` with 404 while GET serves the
        app, so probe with GET and require a status below 400; a blocked
        mirror (403/429) or error page is not pinned.
        """
        if self._domain_verified:
            return
        client = await self._ensure_client()
        for domain in self._domains:
            try:
                resp = await client.get(
                    f"https://{domain}/",
                    timeout=DEFAULT_DOMAIN_CHECK_TIMEOUT,
                    headers={"User-Agent": self._user_agent},
                )
            except Exception:  # noqa: BLE001
                self._log.debug(f"{self.name}_domain_check_failed", domain=domain)
                continue
            if resp.status_code < 400:
                self._use_domain(domain, resp, pinned=True)
                return
            self._log.debug(
                f"{self.name}_domain_check_failed",
                domain=domain,
                status=resp.status_code,
            )
        self._log.warning(f"{self.name}_no_domain_reachable")
        raise PluginUnreachableError(self.name)

    async def _get_sources(self, kind: str, id_path: str) -> list[Any]:
        """The ``sources`` list of one title request ([] without an answer).

        The API is the plugin's only site page and runs in the raising mode:
        a 5xx, transport error or timeout counts as a failed search in the
        plugin record, while a missing title (404) or invalid JSON stays an
        empty answer.
        """
        resp = await self._safe_fetch(
            f"{self.base_url}/vod/source/{kind}/{id_path}.json",
            context="source",
            raising=True,
        )
        if resp is None:
            return []
        data = self._safe_parse_json(resp, context="source")
        if not isinstance(data, dict):
            return []
        sources = data.get("sources")
        return sources if isinstance(sources, list) else []

    async def _lookup_imdb(
        self, query: str, kind: ContentKind
    ) -> tuple[str, str] | None:
        """IMDb id and title of *query* from the free IMDb Suggest API."""
        clean = query.strip().lower()
        if not clean:
            return None
        letter = clean[0] if clean[0].isalpha() else "a"
        url = _IMDB_SUGGEST_URL.format(
            letter=letter,
            query=quote(clean, safe=""),
        )
        resp = await self._safe_fetch(url, context="title")
        if resp is None:
            return None
        data = self._safe_parse_json(resp, context="title")
        if not isinstance(data, dict):
            return None
        entries = data.get("d")
        if not isinstance(entries, list):
            return None
        wanted = _WANTED_QIDS[kind]
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            imdb_id = entry.get("id")
            if not isinstance(imdb_id, str) or not _IMDB_ID_RE.fullmatch(imdb_id):
                continue
            qid = entry.get("qid")
            if not isinstance(qid, str) or qid not in wanted:
                continue
            title = entry.get("l")
            title = title.strip() if isinstance(title, str) else ""
            return imdb_id, title or query
        return None

    async def _resolve_request(
        self,
        query: str,
        kind: ContentKind,
        season: int | None,
        episode: int | None,
        external: ExternalIds | None,
    ) -> tuple[int | None, int | None, str, str, ExternalIds | None] | None:
        """Episode numbers, source id, title and external ids of a request."""
        season_i: int | None = None
        episode_i: int | None = None
        if kind == "series":
            numbers = _episode_numbers(season, episode)
            if numbers is None:
                return None
            season_i, episode_i = numbers

        result_title = query
        source_id = _source_id(external)
        if not source_id:
            found = await self._lookup_imdb(result_title, kind)
            if found is None:
                return None
            imdb_id, result_title = found
            external = ExternalIds(imdb_id=imdb_id, content_type=kind)
            source_id = f"imdb:{imdb_id}"
        return season_i, episode_i, source_id, result_title, external

    async def search(
        self,
        query: str,
        category: int | None = None,
        season: int | None = None,
        episode: int | None = None,
    ) -> list[SearchResult]:
        """Return the hoster links Oha.to has for the requested id."""
        result_title = query.strip()
        if not result_title:
            return []
        if category is not None:
            category = served_category(category, _SERVED_CATEGORIES)
            if category is None:
                return []

        external = search_external_ids.get(None)
        kind = _content_kind(category, season, external)
        resolved = await self._resolve_request(
            result_title, kind, season, episode, external
        )
        if resolved is None:
            return []
        season_i, episode_i, source_id, result_title, external = resolved

        await self._ensure_client()
        await self._verify_domain()

        if kind == "series":
            id_path = f"{source_id}:{season_i}:{episode_i}"
            sources = await self._get_sources("series", id_path)
        else:
            id_path = source_id
            sources = await self._get_sources("video", id_path)

        links = _links_from_sources(sources, season=season_i, episode=episode_i)
        if not links:
            return []
        self._log.info("oha_source", kind=kind, id=id_path, links=len(links))

        results = [
            _build_result(
                self.base_url,
                result_title,
                links,
                external,
                kind,
                season_i,
                episode_i,
            )
        ]
        if category is not None:
            results = filter_by_category(results, category)
        return results


plugin = OhaPlugin()
