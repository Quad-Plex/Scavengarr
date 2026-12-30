"""Domain entities for Stremio addon support.

Pure value objects and the rules on them — no framework dependencies, no I/O.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Literal

from scavengarr.domain.plugins.base import SearchResult

StremioContentType = Literal["movie", "series"]


class StreamQuality(IntEnum):
    """Ranked quality levels (higher value = better quality)."""

    UNKNOWN = 0
    CAM = 10
    TS = 20
    SD = 30
    HD_720P = 40
    HD_1080P = 50
    UHD_4K = 60


# The lowest width and height of each class, best first
_RESOLUTION_CLASSES = (
    (3840, 2160, StreamQuality.UHD_4K),
    (1920, 1080, StreamQuality.HD_1080P),
    (1280, 720, StreamQuality.HD_720P),
)


# A cropped frame keeps its class when its width falls this short of the
# class's: an encoder cuts the width to a multiple of 16, so a 2.40:1 crop of
# 1280x720 is 1248x520
_WIDTH_TOLERANCE = 0.95


def quality_from_resolution(width: int | None, height: int | None) -> StreamQuality:
    """The quality class of a video resolution, ``UNKNOWN`` without one.

    By width or by height, whichever gives the higher class: a letterboxed
    1080p encode (1920x800) is 720p by its height alone. The width counts
    with a small tolerance for crops (1248x520 is 720p).
    """
    if width is None or height is None:
        return StreamQuality.UNKNOWN
    for min_width, min_height, quality in _RESOLUTION_CLASSES:
        if width >= min_width * _WIDTH_TOLERANCE or height >= min_height:
            return quality
    return StreamQuality.SD


@dataclass(frozen=True)
class StreamLanguage:
    """Language metadata for a stream link.

    ``is_plugin_default``: the plugin's default language, a guess that
    neither the release name nor the link names.
    """

    code: str  # "de", "en", "de-sub", "en-sub"
    label: str  # "German Dub", "English Sub", etc.
    is_dubbed: bool  # True for dubs, False for subs
    is_plugin_default: bool = field(default=False, compare=False)


@dataclass(frozen=True)
class RankedStream:
    """A single stream link with quality and language metadata for ranking.

    ``quality_guessed``: a word that names no resolution ("HD", "WEBRIP")
    gave the quality, which ranks the stream but shows no label.
    ``link_label``, ``label_season`` and ``label_episode``: the download
    link's label and the season and episode it names, for the log.
    """

    url: str
    hoster: str
    quality: StreamQuality = StreamQuality.UNKNOWN
    quality_guessed: bool = False
    language: StreamLanguage | None = None
    size: str | None = None
    release_name: str | None = None
    title: str = ""
    source_plugin: str = ""
    rank_score: int = 0
    link_label: str = ""
    label_season: int | None = None
    label_episode: int | None = None
    # The measured video bitrate (bits per second), from the playback check.
    # It breaks a quality and language tie.
    bitrate_bps: int | None = None
    # Known audio layout (e.g. "5.1"), shown in the stream's details and set
    # by plugins whose release data confirms it.
    audio: str | None = None
    # The plugin that names the hoster URL only at play time
    # (``PlayResolvingPlugin``); "" for a hoster URL
    play_plugin: str = ""


@dataclass(frozen=True)
class StremioStream:
    """Stremio protocol Stream object (JSON-serializable)."""

    name: str  # Bold title in Stremio UI, e.g. "HDFilme 1080p"
    description: str  # Below name, e.g. "German Dub | VOE | 1.2 GB"
    url: str  # Direct stream URL
    behavior_hints: dict[str, Any] | None = None  # Stremio behaviorHints


@dataclass(frozen=True)
class StremioMetaPreview:
    """Stremio catalog item (MetaPreview object)."""

    id: str  # IMDb ID, e.g. "tt1234567"
    type: StremioContentType
    name: str
    poster: str = ""
    description: str = ""
    release_info: str = ""  # Year, e.g. "2024"
    imdb_rating: str = ""
    genres: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class TitleMatchInfo:
    """Reference title and year for filtering search results.

    *alt_titles* holds additional language variants (e.g. the original
    English title when the primary title is German).  The scorer picks
    the best match across all titles.

    *content_type* controls year tolerance: series span multiple years
    so a wider tolerance (±3) is used versus movies (±1).

    *imdb_id* is the request's IMDb id: a result whose metadata names
    one is kept or dropped by the id alone.

    *animation* says whether the catalog's genres name "Animation";
    ``None`` without a catalog meta, and then a result's category is
    not compared.

    *series_titles* are the request's titles in every language the stream
    plugins search in (``EpisodeRef.titles``): a series result named only
    by a shorter form of them is partial (``is_partial_title``), whichever
    language group's reference scores it; without them the reference's
    own titles judge it.

    *search_titles* are additional titles worth searching with, besides
    the localized ``title``: the original-language title in Latin script
    (an anime's romaji title, e.g. ``"JoJo no Kimyou na Bouken"``), which
    German sites often index instead of the English name. Every title is
    also in ``alt_titles``, so the matcher accepts either form.
    """

    title: str
    year: int | None = None
    alt_titles: list[str] = field(default_factory=list)
    content_type: StremioContentType | None = None
    imdb_id: str | None = None
    tmdb_id: int | None = None
    animation: bool | None = None
    series_titles: tuple[str, ...] = ()
    search_titles: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ExternalIds:
    """The request's external ids, for plugins that can use them directly.

    A site whose own search misses a short or localized title (hdfilme and
    streamcloud do for ``Es``/``It``) can open the title's page by its TMDB
    id instead. *content_type* names the page kind when the caller knows it;
    a plugin falls back to its own category/season when it is ``None``.
    """

    imdb_id: str | None = None
    tmdb_id: int | None = None
    content_type: StremioContentType | None = None


@dataclass(frozen=True)
class EpisodeMeta:
    """One episode as the catalog (Cinemeta) lists it: IMDb's season and
    episode, the English name and the release date (``YYYY-MM-DD``)."""

    season: int
    episode: int
    name: str
    released: str | None = None


@dataclass(frozen=True)
class SeriesMeta:
    """A title as the catalog (Cinemeta) knows it: name, start year, genres
    and, for a series, its episodes in the catalog's order (a movie has
    none)."""

    name: str
    year: int | None
    genres: tuple[str, ...]
    episodes: tuple[EpisodeMeta, ...]


# Where an episode reference's absolute number comes from (``EpisodeRef``)
AbsoluteSource = Literal["kitsu", "position", "unchecked"]


@dataclass(frozen=True)
class EpisodeRef:
    """Which episode a series request means, for a plugin that locates
    episodes on the site's own numbering (``locates_episodes``).

    *season* and *episode* are the request's: IMDb's numbering, which
    Cinemeta counts in. *title* is the episode's English name and *aired*
    its release date (``YYYY-MM-DD``), both from the Cinemeta list's entry
    for that season and episode (``None`` when the list lacks it).
    *absolute* is the episode's number in the series' own count: the
    entry's position among the list's regular seasons (season 1 and up)
    ordered by season and episode, or the Kitsu number (a ``kitsu:``
    request's episode, or the one the anime ids give an IMDb request's)
    when it lies near that position or the list lacks the episode.
    *source* names where *absolute* comes from: ``"kitsu"`` for the Kitsu
    number; ``"position"`` for the position of a series no Kitsu entry
    counts whole (the anime ids know none, or none are wired in), which
    the sites count by as far as anything knows; ``"unchecked"`` for the
    position of any other series (the id list not in memory, or a series a
    Kitsu entry counts whole whose number did not come out), which may lie
    one off the sites' count (One Piece), so a titled row's own title has
    to confirm it (``locate``).
    *titles* are the request's series titles (the title and alternatives
    of each language the stream plugins search in, as the title matcher's
    ``TitleMatchInfo.series_titles``): a site's series named only by a
    shorter form of them is the request's parent, whose rows count another
    series (``is_partial_title``).
    """

    season: int
    episode: int
    title: str | None = None
    aired: str | None = None
    absolute: int | None = None
    source: AbsoluteSource = "position"
    titles: tuple[str, ...] = ()


@dataclass(frozen=True)
class TitleMatches:
    """The results that match a reference title (``TitleMatchInfo``).

    *partial* are the series results named only by a shorter form of its
    titles (``is_partial_title``): "Naruto" for "Naruto: Shippūden". Such a
    match counts only where its plugin gave no other match: beside "Naruto
    Shippuden" it is the parent series, alone it may be the site's name for
    the series. *matching* are the others.
    """

    matching: list[SearchResult] = field(default_factory=list)
    partial: list[SearchResult] = field(default_factory=list)


# A year names a title's edition ("One Piece (2023)"), no word of it
_YEAR_WORD_RE = re.compile(r"(?:19|20)\d{2}")

# Sites drop a title's article ("Walking Dead") and write "&" for "and",
# which the normalising drops: neither shortens the title (code review
# 2026-10-12, finding 10)
_FILLER_WORDS = frozenset(
    {"the", "a", "an", "and", "der", "die", "das", "ein", "eine", "und"}
)


def _title_words(title: str) -> frozenset[str]:
    return frozenset(
        w
        for w in title.split()
        if w not in _FILLER_WORDS and not _YEAR_WORD_RE.fullmatch(w)
    )


def is_partial_title(titles: Iterable[str], request_titles: Iterable[str]) -> bool:
    """Whether a series named *titles* matches the request only as a shorter
    form of its series titles (*request_titles*): none of *titles* holds
    every word of a request title, and one holds part of a request title's
    words and no other word. "Naruto" and "Bleach" are partial for "Naruto:
    Shippūden" and "Bleach: Thousand Year Blood War"; "Naruto Shippuden" is
    not, nor is aniworld's "Yu-Gi-Oh!" where "Yu-Gi-Oh!" is a request title.
    One request title suffices, so an original title the site's name shares
    no word with changes nothing.

    The titles come normalised (lower-case ASCII words separated by spaces,
    as the title matcher and the episode index normalise them); a year, an
    article and "and" are no words: "Walking Dead" and "Rick & Morty" name
    "The Walking Dead" and "Rick and Morty" whole.
    """
    wanted = [words for words in map(_title_words, request_titles) if words]
    named = [words for words in map(_title_words, titles) if words]
    if any(want <= name for want in wanted for name in named):
        return False
    return any(name < want for want in wanted for name in named)


@dataclass(frozen=True)
class CachedStreamLink:
    """A stream of an answer behind ``/play`` or the HLS proxy.

    The hoster URL stays so the stream can be resolved again: ``/play``
    redirects to ``video_url`` and the HLS proxy fetches it (with
    ``video_headers``) while it is fresh (``resolved_at``), else they
    resolve the hoster URL again. An address-bound file (``address_bound``)
    and a file whose CDN resets idle connections (``idle_reset``) are
    fetched by the proxy as well.
    """

    stream_id: str
    hoster_url: str
    title: str = ""
    hoster: str = ""
    video_url: str = ""  # resolved CDN URL
    video_headers: str = ""  # JSON-encoded headers dict for the CDN
    is_hls: bool = False  # whether the stream is HLS
    resolved_at: float = 0.0  # time.time() of video_url's resolution; 0: none
    address_bound: bool = False  # the file plays through /proxy/<id>/file
    idle_reset: bool = False  # the file plays through /proxy/<id>/file
    # A play link's plugin (``PlayResolvingPlugin``), and the hoster URL it
    # gave at play time; "" for a hoster URL
    play_plugin: str = ""
    target_url: str = ""


@dataclass(frozen=True)
class ResolvedStream:
    """Result of resolving a hoster embed URL to an actual video URL.

    Returned by HosterResolverPort implementations.
    """

    video_url: str  # Actual playable URL (.mp4, .m3u8, etc.)
    headers: dict[str, str] = field(default_factory=dict)  # Required request headers
    is_hls: bool = False  # True for .m3u8 playlists
    quality: StreamQuality = StreamQuality.UNKNOWN
    # time.time() of the resolution, stamped by the resolver registry (its
    # cache answers for an hour); 0.0: unknown
    resolved_at: float = 0.0
    # The file's total size, as the playback check read it (Content-Range)
    size_bytes: int | None = None
    # The CDN binds the URL to the address that resolved it (the resolver's
    # ``address_bound``): a player fetches the file through Scavengarr
    address_bound: bool = False
    # The CDN resets a connection that stops reading (the resolver's
    # ``idle_reset``): the file goes through Scavengarr, which resumes it
    idle_reset: bool = False
    # The stream's bitrate in bits per second, measured by the playback
    # check (an HLS master's variant, or an MP4's size over its duration)
    bitrate_bps: int | None = None
    # The hoster the resolution ended at (the resolver's canonical name):
    # a shortener that redirects to voe is voe, whatever the site labelled it
    hoster: str = ""


@dataclass(frozen=True)
class StremioStreamRequest:
    """Parsed Stremio stream request.

    Created from URL path: ``tt1234567`` (movie) or
    ``tt1234567:1:5`` (series, season 1, episode 5).
    """

    imdb_id: str
    content_type: StremioContentType
    season: int | None = None
    episode: int | None = None
