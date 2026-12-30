"""Convert plugin SearchResults into RankedStreams for Stremio sorting.

Pure transformation logic — no I/O, no framework dependencies.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace
from urllib.parse import urlparse

from scavengarr.domain.entities.stremio import RankedStream, StreamLanguage
from scavengarr.domain.plugins.base import SearchResult, link_url
from scavengarr.infrastructure.stremio.episode_filter import parse_episode_from_label
from scavengarr.infrastructure.stremio.release_parser import (
    UNKNOWN_LANGUAGE_CODE,
    parse_language,
    parse_quality,
)

# Hoster label or second-level domain -> resolver name (None if unknown)
CanonicalHosterFn = Callable[[str], str | None]

# Labels sites use when they do not name the hoster
_PLACEHOLDER_HOSTERS = frozenset({"unknown", "n/a", "-"})

_DOMAIN_LABEL = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+")


def _extract_hoster(url: str) -> str:
    """Extract hoster name from URL domain.

    Examples:
        "https://voe.sx/e/abc" -> "voe"
        "https://filemoon.sx/e/abc" -> "filemoon"
        "https://streamtape.com/v/abc" -> "streamtape"
    """
    try:
        hostname = urlparse(url).hostname
        if not hostname:
            return "unknown"
        # Split hostname into parts, take the second-level domain
        # e.g. "voe.sx" -> "voe", "doodstream.com" -> "doodstream"
        parts = hostname.split(".")
        if len(parts) >= 2:
            return parts[-2]
        return parts[0]
    except Exception:  # noqa: BLE001
        return "unknown"


def _normalize_hoster_name(raw: str) -> str:
    """Normalize hoster label from plugins to a clean hoster name.

    Plugins may provide labels like "VOE (HD)", "Filemoon (720p)",
    "Filemoon: HD", "Streamtape", etc. We strip quality suffixes
    and lowercase.

    Examples:
        "VOE (HD)" -> "voe"
        "Filemoon (720p)" -> "filemoon"
        "Filemoon: HD" -> "filemoon"
        "SuperVideo" -> "supervideo"
        "DoodStream" -> "doodstream"
    """
    # Strip parenthesized quality suffix: "VOE (HD)" -> "VOE"
    name = re.sub(r"\s*\([^)]*\)\s*$", "", raw).strip()
    # Strip colon-separated suffix: "Filemoon: HD" -> "Filemoon"
    name = re.sub(r"\s*:.*$", "", name).strip().lower()
    # A domain as label ("voe.sx", "www.vinovo.to") names the hoster by its
    # second-level part, like a URL does
    if _DOMAIN_LABEL.fullmatch(name):
        name = name.split(".")[-2]
    return name or raw.lower()


def _hoster_name(url: str, label: str, canonical: CanonicalHosterFn | None) -> str:
    """Name of the hoster behind *url*.

    A label naming a known hoster wins (redirect links such as
    ``s.to/redirect/…`` carry the hoster only in the label), then a known
    URL host (``kinoger.pw``; ``kinoger.ru`` is another hoster), then a
    known URL domain, then the label, then the URL domain. Known names are
    resolver names, so mirror domains and aliases share one hoster name
    (one stream per hoster, one ranking bonus).
    """
    name = _normalize_hoster_name(label) if label else ""
    if name in _PLACEHOLDER_HOSTERS:
        name = ""
    host = (urlparse(url).hostname or "").removeprefix("www.")
    domain = _extract_hoster(url)
    if domain == "unknown":
        domain = ""
    if canonical is not None:
        for candidate in (name, host, domain):
            known = canonical(candidate) if candidate else None
            if known:
                return known
    return name or domain or "unknown"


def _play_hoster(label: str, canonical: CanonicalHosterFn | None) -> str:
    """The hoster of a play link, from its label alone (its URL names the
    plugin's site); "" when no resolver handles it: such a link never plays."""
    name = _normalize_hoster_name(label) if label else ""
    if canonical is None or not name:
        return name
    return canonical(name) or ""


def _convert_single_result(
    result: SearchResult,
    plugin_default_language: str | None = None,
    canonical_hoster: CanonicalHosterFn | None = None,
) -> list[RankedStream]:
    """Convert a single SearchResult into one or more RankedStreams."""
    streams: list[RankedStream] = []
    source_plugin = str(result.metadata.get("source_plugin", ""))

    if result.download_links:
        links = result.download_links
        # Validation keeps a result when any link is alive, and stores the
        # alive links in validated_links; the dead alternatives must not
        # reach the resolver (they used to hold probe slots and time out).
        # An empty list is treated as "not validated", like the search engine.
        if result.validated_links:
            validated = set(result.validated_links)
            links = [link for link in links if link_url(link) in validated]
        for link in links:
            url = link_url(link)
            if not url:
                continue

            parsed = parse_quality(
                release_name=result.release_name,
                quality_badge=result.metadata.get("quality"),
                link_quality=link.get("quality"),
            )
            language = parse_language(
                release_name=result.release_name,
                link_language=link.get("language"),
                plugin_default_language=plugin_default_language,
            )
            play = link.get("resolve") == "play"
            if play:
                hoster = _play_hoster(link.get("hoster") or "", canonical_hoster)
                if not hoster:
                    continue
            else:
                hoster = _hoster_name(url, link.get("hoster") or "", canonical_hoster)
            size = link.get("size") or result.size
            label = link.get("label") or ""
            label_season, label_episode = parse_episode_from_label(label)
            audio = link.get("audio_layout") or result.metadata.get("audio_layout")

            streams.append(
                RankedStream(
                    url=url,
                    hoster=hoster,
                    quality=parsed.quality,
                    quality_guessed=parsed.guessed,
                    language=language,
                    size=size,
                    release_name=result.release_name,
                    title=result.title,
                    source_plugin=source_plugin,
                    link_label=label,
                    label_season=label_season,
                    label_episode=label_episode,
                    audio=str(audio) if audio else None,
                    play_plugin=source_plugin if play else "",
                )
            )
    elif result.download_link:
        parsed = parse_quality(
            release_name=result.release_name,
            quality_badge=result.metadata.get("quality"),
            link_quality=None,
        )
        language = parse_language(
            release_name=result.release_name,
            link_language=None,
            plugin_default_language=plugin_default_language,
        )
        hoster = _hoster_name(result.download_link, "", canonical_hoster)
        audio = result.metadata.get("audio_layout")

        streams.append(
            RankedStream(
                url=result.download_link,
                hoster=hoster,
                quality=parsed.quality,
                quality_guessed=parsed.guessed,
                language=language,
                size=result.size,
                release_name=result.release_name,
                title=result.title,
                source_plugin=source_plugin,
                audio=str(audio) if audio else None,
            )
        )

    return streams


def _share_link_languages(streams: list[RankedStream]) -> list[RankedStream]:
    """Fill a link's unnamed language from another link to the same URL.

    The same hoster URL is the same file, whatever site listed it: a
    release name or a site label that names its language describes every
    copy (kinoking's untagged server and filmpalast's ``GERMAN.DL`` release
    pointed at one URL). Only a language every named copy agrees on is
    shared - a dub and a sub of one URL count as one language, conflicting
    languages keep the unnamed copy unnamed - and a named language is never
    replaced. A plugin's default language is a guess: it is neither shared
    nor replaced. A dubbed label names the shared language before a subtitle
    one.
    """
    languages: dict[str, set[str]] = {}
    labels: dict[str, StreamLanguage] = {}
    for stream in streams:
        language = stream.language
        if (
            language is None
            or language.code == UNKNOWN_LANGUAGE_CODE
            or language.is_plugin_default
        ):
            continue
        languages.setdefault(stream.url, set()).add(language.code.split("-")[0])
        current = labels.get(stream.url)
        if current is None or (language.is_dubbed and not current.is_dubbed):
            labels[stream.url] = language
    if not languages:
        return streams

    shared: list[RankedStream] = []
    for stream in streams:
        unnamed = stream.language is None or (
            stream.language.code == UNKNOWN_LANGUAGE_CODE
        )
        if unnamed and len(languages.get(stream.url, ())) == 1:
            stream = replace(stream, language=labels[stream.url])
        shared.append(stream)
    return shared


def convert_search_results(
    results: list[SearchResult],
    plugin_languages: dict[str, str] | None = None,
    *,
    canonical_hoster: CanonicalHosterFn | None = None,
) -> list[RankedStream]:
    """Convert plugin SearchResults into RankedStreams for sorting.

    Args:
        results: Plugin search results to convert.
        plugin_languages: Mapping of plugin name to default language code.
            Used as fallback when language can't be determined from the
            release name or link metadata.
        canonical_hoster: Maps a hoster label or domain to its resolver
            name (``HosterResolverRegistry.canonical_hoster``).

    For each SearchResult:
    - If download_links exists and is non-empty, create one RankedStream per link.
    - Each link dict may have: url, quality, language, hoster, size.
    - If no download_links, create a single RankedStream from download_link.
    - Entries without a valid URL are skipped.
    - Links to the same URL share one agreed language (``_share_link_languages``).
    """
    langs = plugin_languages or {}
    streams: list[RankedStream] = []
    for result in results:
        source = str(result.metadata.get("source_plugin", ""))
        streams.extend(
            _convert_single_result(
                result,
                plugin_default_language=langs.get(source),
                canonical_hoster=canonical_hoster,
            )
        )
    return _share_link_languages(streams)
