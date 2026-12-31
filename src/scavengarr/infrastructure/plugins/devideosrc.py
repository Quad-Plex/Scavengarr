"""devideosrc.co embed API, the stream source of several DLE streaming sites.

Sites like streamcloud and hdfilme embed a devideosrc player instead of
listing hoster links themselves: ``https://devideosrc.co/movie/<imdb>`` for
movies (the newer ``/custom/movie/<imdb>`` still works through the classic
page) and ``https://devideosrc.co/serial/<imdb>`` for series (the newer
``/custom/serial/<imdb>/<season>/<episode>`` names the episode). hdfilme's
Next.js series page carries the id in its RSC payload instead of the first
HTML. The player page carries a signed token and loads the hoster embeds with::

    POST https://devideosrc.co/api/embed-links
    {"type": "movie" | "tv", "id": "<imdb>", "token": "<token>"}

Movies answer with ``sources`` (one entry per hoster), series with
``tv.seasons[].episodes[].sources``. No captcha is involved; only the separate
download embed (``/embed/download/<imdb>``) sits behind Turnstile.

Pacing and 429/503 backoff come from the shared HTTP client's
``RetryTransport``. The player page is always loaded past Cloudflare's
cache: cached copies live for hours, carry expired tokens (403 from
embed-links) and even cache 429 answers, which the transport would retry
in vain. A 429 on the player page is therefore retried here, each time
with a fresh URL.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from typing import Any, Literal

import httpx
import structlog

from scavengarr.domain.plugins.base import SearchResult
from scavengarr.infrastructure.plugins.categories import filter_by_category
from scavengarr.infrastructure.plugins.episodes import (
    episode_label,
    filter_episodes,
)

log = structlog.get_logger(__name__)

BASE_URL = "https://devideosrc.co"

PlayerKind = Literal["movie", "tv"]
RequestKind = Literal["movie", "series"]

_PAGE_ATTEMPTS = 3
_PAGE_RETRY_DELAY_S = 2.0  # x attempt number
_IMDB_ID_RE = re.compile(r"tt\d+")
_EPISODE_LABEL_RE = re.compile(r"(\d+)x(\d+) ")

# hdfilme.ceo embeds /custom/movie/<imdb> (lazily, from data-src); the
# classic page /movie/<imdb> still carries the token
_MOVIE_PLAYER_RE = re.compile(r"devideosrc\.co/(?:custom/)?movie/(tt\d+)")
_SERIAL_PLAYER_RE = re.compile(r"devideosrc\.co/(?:custom/)?serial/(tt\d+)")
_SERIAL_PLAYER_NO_ID_RE = re.compile(r"devideosrc\.co/(?:custom/)?serial/")
_IMDB_RE = re.compile(r"devideosrc\.co/(?:embed/download|serial)/(tt\d+)")
_IMDB_VAR_RE = re.compile(r"""var\s+imdb\s*=\s*['"](tt\d+)['"]""")
# hdfilme's Next.js series page carries the id in its RSC payload; the quotes
# are escaped there (\"imdb\":\"tt...\", \"base\":\"/serie/...\").
_IMDB_JSON_RE = re.compile(r'imdb\\?":\\?"(tt\d+)')
_SERIES_BASE_RE = re.compile(r'\\?"base\\?"\s*:\s*\\?"/serie/')
_TOKEN_RE = re.compile(r"""token:\s*["']([A-Za-z0-9_.=-]+)["']""")


@dataclass(frozen=True)
class DevideosrcPlayer:
    """A devideosrc player embedded on a site's detail page."""

    kind: PlayerKind
    imdb_id: str


def find_player(html: str) -> DevideosrcPlayer | None:
    """Detect the devideosrc player (movie or series) on a detail page."""
    movie = _MOVIE_PLAYER_RE.search(html)
    if movie:
        return DevideosrcPlayer(kind="movie", imdb_id=movie.group(1))
    serial = _SERIAL_PLAYER_RE.search(html)
    if serial:
        return DevideosrcPlayer(kind="tv", imdb_id=serial.group(1))
    if _SERIAL_PLAYER_NO_ID_RE.search(html):
        imdb = _IMDB_VAR_RE.search(html) or _IMDB_RE.search(html)
        if imdb:
            return DevideosrcPlayer(kind="tv", imdb_id=imdb.group(1))
    # hdfilme's Next.js series page has no iframe in the first HTML: the
    # player component gets mediaId/imdb from the RSC payload. The ``base``
    # field is the series path; a bare /serie/ nav link is not enough.
    if _SERIES_BASE_RE.search(html):
        imdb = _IMDB_JSON_RE.search(html)
        if imdb:
            return DevideosrcPlayer(kind="tv", imdb_id=imdb.group(1))
    return None


def is_valid_imdb_id(imdb_id: str) -> bool:
    """Whether *imdb_id* is a plain IMDb title id (``tt`` and digits)."""
    return _IMDB_ID_RE.fullmatch(imdb_id) is not None


def player_url(player: DevideosrcPlayer) -> str:
    path = "movie" if player.kind == "movie" else "serial"
    return f"{BASE_URL}/{path}/{player.imdb_id}"


def _hoster_name(source: dict[str, Any]) -> str:
    """``doodstream.com`` -> ``doodstream`` (falls back to the URL host)."""
    name = str(source.get("name") or "")
    if "." not in name:
        name = httpx.URL(str(source.get("url", ""))).host
    parts = name.removeprefix("www.").split(".")
    return parts[-2] if len(parts) >= 2 else name


def _source_rank(source: dict[str, Any]) -> int:
    """The site's rank of a source; unranked ones last."""
    rank = source.get("rank")
    return rank if isinstance(rank, int) else 99


def _source_links(sources: object, label_prefix: str = "") -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    if not isinstance(sources, list):
        return links
    ranked = sorted(
        (s for s in sources if isinstance(s, dict)),
        key=_source_rank,
    )
    for source in ranked:
        url = str(source.get("url") or "")
        if not url.startswith("http"):
            continue
        hoster = _hoster_name(source)
        links.append(
            {
                "hoster": hoster,
                "link": url,
                "label": f"{label_prefix}{hoster}",
            }
        )
    return links


def movie_links(payload: dict[str, Any]) -> list[dict[str, str]]:
    """Hoster links of a movie ``embed-links`` answer (best rank first)."""
    return _source_links(payload.get("sources"))


def tv_links(payload: dict[str, Any]) -> list[dict[str, str]]:
    """Hoster links of all episodes of a series ``embed-links`` answer.

    Labels start with ``<season>x<episode>`` (e.g. ``1x5 doodstream``).
    """
    tv = payload.get("tv")
    seasons = tv.get("seasons") if isinstance(tv, dict) else None
    links: list[dict[str, str]] = []
    if not isinstance(seasons, list):
        return links
    for season in seasons:
        if not isinstance(season, dict):
            continue
        s_num = _number(season.get("season_number"))
        episodes = season.get("episodes")
        if s_num is None or not isinstance(episodes, list):
            continue
        for ep in episodes:
            e_num = _number(ep.get("episode_number")) if isinstance(ep, dict) else None
            if e_num is None:
                continue
            prefix = episode_label(s_num, e_num, "")
            links.extend(_source_links(ep.get("sources"), prefix))
    return links


def _number(value: object) -> int | None:
    """A season/episode number of the API (an int, possibly sent as text)."""
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def _uncached(url: str) -> str:
    """*url* with a unique query string, past Cloudflare's page cache."""
    return f"{url}?r={time.monotonic_ns()}"


async def _get_page(
    client: httpx.AsyncClient, page_url: str, **request_kwargs: Any
) -> httpx.Response:
    """GET the player page past the cache, retrying 429 with a fresh URL."""
    resp = await client.get(_uncached(page_url), **request_kwargs)
    for attempt in range(1, _PAGE_ATTEMPTS):
        if resp.status_code != 429:
            break
        log.debug("devideosrc_page_429", url=page_url, attempt=attempt)
        await asyncio.sleep(_PAGE_RETRY_DELAY_S * attempt)
        resp = await client.get(_uncached(page_url), **request_kwargs)
    resp.raise_for_status()
    return resp


@dataclass(frozen=True)
class PlayerLinks:
    """Hoster links of a player; *kind* is the player that answered."""

    kind: PlayerKind
    links: list[dict[str, str]]


async def _embed_links(
    client: httpx.AsyncClient, player: DevideosrcPlayer, **request_kwargs: Any
) -> dict[str, Any] | None:
    """Read the player page's token and POST it to ``/api/embed-links``.

    ``None`` when the page carries no token (devideosrc has no such title).
    """
    page_url = player_url(player)
    page = await _get_page(client, page_url, **request_kwargs)
    token = _TOKEN_RE.search(page.text)
    if token is None:
        log.debug("devideosrc_no_token", url=page_url)
        return None
    resp = await client.post(
        f"{BASE_URL}/api/embed-links",
        json={"type": player.kind, "id": player.imdb_id, "token": token.group(1)},
        **request_kwargs,
    )
    resp.raise_for_status()
    payload = resp.json()
    return payload if isinstance(payload, dict) else None


# Fetches in flight per player: hdfilme, streamcloud and streamkiste front one
# database and ask for the same player within the same request
_inflight: dict[DevideosrcPlayer, asyncio.Task[PlayerLinks]] = {}


async def fetch_links(
    client: httpx.AsyncClient,
    player: DevideosrcPlayer,
    **request_kwargs: Any,
) -> PlayerLinks:
    """Load *player*'s hoster links (empty ``links`` when unavailable).

    Some sites (streamkiste) embed the series player for movies too; when the
    series page has no token, the movie player is tried instead.
    *request_kwargs* (timeout, headers) are passed to every request.
    Concurrent calls for one player share one fetch (the first caller's
    client and *request_kwargs*).
    """
    if not is_valid_imdb_id(player.imdb_id):
        log.warning("devideosrc_invalid_imdb_id")
        return PlayerLinks(kind=player.kind, links=[])
    task = _inflight.get(player)
    if task is None:
        task = asyncio.ensure_future(_fetch_links(client, player, **request_kwargs))
        _inflight[player] = task
        task.add_done_callback(lambda _: _inflight.pop(player, None))
    # A caller cut by its deadline must not cancel the fetch the others await
    return await asyncio.shield(task)


async def _fetch_links(
    client: httpx.AsyncClient,
    player: DevideosrcPlayer,
    **request_kwargs: Any,
) -> PlayerLinks:
    try:
        payload = await _embed_links(client, player, **request_kwargs)
        if payload is None and player.kind == "tv":
            player = DevideosrcPlayer(kind="movie", imdb_id=player.imdb_id)
            payload = await _embed_links(client, player, **request_kwargs)
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("devideosrc_fetch_failed", url=player_url(player), error=str(exc))
        return PlayerLinks(kind=player.kind, links=[])

    if payload is None or not payload.get("ok"):
        return PlayerLinks(kind=player.kind, links=[])
    links = movie_links(payload) if player.kind == "movie" else tv_links(payload)
    return PlayerLinks(kind=player.kind, links=links)


@dataclass(frozen=True)
class RequestLinks:
    """Links of a Stremio request player, filtered to its episode."""

    player: DevideosrcPlayer
    links: list[dict[str, str]]
    is_series: bool


@dataclass(frozen=True)
class RequestLookup:
    """A direct lookup's inferred kind and its search result, if any."""

    kind: RequestKind | None
    result: SearchResult | None


def _request_kind(
    content_type: str | None, category: int | None, season: int | None
) -> RequestKind | None:
    if content_type == "movie":
        return "movie"
    if content_type == "series":
        return "series"
    if content_type is not None:
        return None
    is_series = (category or 0) >= 5000 or season is not None
    return "series" if is_series else "movie"


def _filter_request_links(
    links: list[dict[str, str]], season: int | None, episode: int | None
) -> list[dict[str, str]]:
    if season is not None:
        return filter_episodes(links, season, episode)
    if episode is None:
        return links
    matched: list[dict[str, str]] = []
    for link in links:
        match = _EPISODE_LABEL_RE.match(link.get("label", ""))
        if match and int(match.group(2)) == episode:
            matched.append(link)
    return matched


async def fetch_request_links(
    client: httpx.AsyncClient,
    *,
    imdb_id: str,
    is_series: bool,
    season: int | None,
    episode: int | None,
    **request_kwargs: Any,
) -> RequestLinks:
    """Fetch the player links for a Stremio request by its IMDb id.

    The returned player is the one that actually answered (a series request
    can fall back to the movie player); links of a series request are
    filtered to *season*/*episode* when either is given.
    """
    player = DevideosrcPlayer(kind="tv" if is_series else "movie", imdb_id=imdb_id)
    if not is_valid_imdb_id(imdb_id):
        return RequestLinks(player=player, links=[], is_series=is_series)
    found = await fetch_links(client, player, **request_kwargs)
    links = found.links
    actual_series = found.kind == "tv" or is_series
    if actual_series and (season is not None or episode is not None) and links:
        links = _filter_request_links(links, season, episode)
    return RequestLinks(
        player=DevideosrcPlayer(kind=found.kind, imdb_id=imdb_id),
        links=links,
        is_series=actual_series,
    )


async def lookup_request(
    client: httpx.AsyncClient,
    *,
    title: str,
    imdb_id: str | None,
    content_type: str | None,
    category: int | None,
    season: int | None,
    episode: int | None,
    **request_kwargs: Any,
) -> RequestLookup:
    """Build a plugin's direct stream result from a Stremio request's IMDb id.

    A missing or malformed IMDb id, or an unknown content type, returns no
    result without an HTTP request. The result is labelled 5070 for an anime
    series request (5070), otherwise 5000 for series and 2000 for movies.
    """
    if not imdb_id or not is_valid_imdb_id(imdb_id):
        return RequestLookup(kind=None, result=None)
    kind = _request_kind(content_type, category, season)
    if kind is None:
        return RequestLookup(kind=None, result=None)
    found = await fetch_request_links(
        client,
        imdb_id=imdb_id,
        is_series=kind == "series",
        season=season,
        episode=episode,
        **request_kwargs,
    )
    if not found.links:
        return RequestLookup(kind=kind, result=None)
    result_category = 2000
    if found.is_series:
        result_category = 5070 if category == 5070 else 5000
    result = SearchResult(
        title=title,
        download_link=found.links[0]["link"],
        download_links=found.links,
        source_url=player_url(found.player),
        category=result_category,
        metadata={"imdb_id": imdb_id},
    )
    if category is not None and not filter_by_category([result], category):
        return RequestLookup(kind=kind, result=None)
    return RequestLookup(kind=kind, result=result)
