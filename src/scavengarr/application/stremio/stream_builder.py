"""Build Stremio stream objects from ranked and resolved streams.

Pure functions: formatting, hoster deduplication, direct-video detection,
behaviorHints, cache link construction and proxy URL building.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import replace
from typing import Any

from scavengarr.domain.entities.stremio import (
    CachedStreamLink,
    RankedStream,
    ResolvedStream,
    StreamQuality,
    StremioStream,
)

_ADDON_NAME = "Scavengarr"

# The proxy path of an HLS stream's playlist: the proxy serves the current
# playlist under it, whatever the CDN names it (a new resolution may change
# the name and its tokens)
HLS_MASTER = "scavengarr.m3u8"
# The proxy path of an address-bound file (``ResolvedStream.address_bound``)
# and of a file whose CDN resets idle connections (``idle_reset``): a
# byte-range pass-through of the current video URL
FILE_NAME = "file"
# Hosters whose play links get ``/play/`` (a file is likely); the others get
# the playlist path. ``/play/`` and the playlist path redirect a wrong guess
PLAY_FILE_HOSTERS = frozenset({"vidoza", "doodstream", "streamtape", "vinovo"})

_QUALITY_LABELS: dict[StreamQuality, str] = {
    StreamQuality.UHD_4K: "4K",
    StreamQuality.HD_1080P: "1080p",
    StreamQuality.HD_720P: "720p",
    StreamQuality.SD: "SD",
    StreamQuality.TS: "TS",
    StreamQuality.CAM: "CAM",
}

# A release name's resolution token, as guessit reads its screen size
_RESOLUTION_TOKEN_RE = re.compile(
    r"(?i)(?<![a-z0-9])(?:(2160|1080|720|576|480|360)[pi]|4k)(?![a-z0-9])"
)
_TOKEN_QUALITY: dict[str, StreamQuality] = {
    "2160": StreamQuality.UHD_4K,
    "1080": StreamQuality.HD_1080P,
    "720": StreamQuality.HD_720P,
}
_RESOLUTION_CLASSES = frozenset(
    {
        StreamQuality.UHD_4K,
        StreamQuality.HD_1080P,
        StreamQuality.HD_720P,
        StreamQuality.SD,
    }
)


def _with_quality(release_name: str, quality: StreamQuality) -> str:
    """*release_name* with *quality*'s label in place of a resolution token
    that contradicts it: the measurement sets the quality, whatever the
    release name says. A token that agrees stays as written (1080i, 2160p),
    and a name without one gets none."""
    if quality not in _RESOLUTION_CLASSES:
        return release_name

    def replaced(match: re.Match[str]) -> str:
        height = match[1] or "2160"
        if _TOKEN_QUALITY.get(height, StreamQuality.SD) is quality:
            return match[0]
        return _QUALITY_LABELS[quality]

    return _RESOLUTION_TOKEN_RE.sub(replaced, release_name)


def format_stream(
    ranked: RankedStream,
    *,
    reference_title: str = "",
    year: int | None = None,
    season: int | None = None,
    episode: int | None = None,
) -> StremioStream:
    """Convert a scored RankedStream into Stremio protocol format.

    Stremio lists streams with ``name`` in a narrow column (addon and
    quality, like other addons) and ``description`` beside it, one short
    line per fact, since long lines are cut off: the site's own title
    (release name, else title, else the reference title with the year;
    titles get the episode for series), then language, audio layout, bitrate
    and size, then hoster and source site. The site's title shows a wrong
    match that the reference title would hide.

    ``behaviorHints.bingeGroup`` lets Stremio autoplay the next episode: it
    picks the first stream of the next episode with the same group, so the
    group is the language (a German dub continues in German, at the best
    quality and hoster the next episode has). ``filename`` gives subtitle
    addons the release name to match.
    """
    # A guessed quality ranks the stream but claims no resolution
    quality_label = (
        None if ranked.quality_guessed else _QUALITY_LABELS.get(ranked.quality)
    )
    name = f"{_ADDON_NAME}\n{quality_label}" if quality_label else _ADDON_NAME

    title = format_stream_title(
        ranked,
        reference_title=reference_title,
        year=year,
        season=season,
        episode=episode,
    )
    details = _stream_details(ranked)
    source = [part for part in (ranked.hoster.upper(), ranked.source_plugin) if part]
    lines = [title, " · ".join(details), " · ".join(source)]

    return StremioStream(
        name=name,
        description="\n".join(line for line in lines if line),
        url=ranked.url,
        behavior_hints=_stream_behavior_hints(ranked),
    )


def format_stream_title(
    ranked: RankedStream,
    *,
    reference_title: str = "",
    year: int | None = None,
    season: int | None = None,
    episode: int | None = None,
) -> str:
    """The stream's title line: measured release, else the site's title."""
    if ranked.release_name and ranked.quality_guessed:
        return ranked.release_name
    if ranked.release_name:
        return _with_quality(ranked.release_name, ranked.quality)
    title = ranked.title or reference_title
    if title and not ranked.release_name:
        if season is not None and episode is not None:
            # Sites title the series; the stream was filtered to this episode
            code = f"S{season:02d}E{episode:02d}"
            if code.lower() not in title.lower():
                title = f"{title} {code}"
        elif year and not ranked.title:
            title = f"{title} ({year})"
    return title


def _stream_details(ranked: RankedStream) -> list[str]:
    details = [ranked.language.label] if ranked.language else []
    if ranked.audio:
        details.append(ranked.audio)
    if ranked.bitrate_bps and ranked.bitrate_bps >= 100_000:
        details.append(f"{ranked.bitrate_bps / 1_000_000:.1f} Mbps")
    if ranked.size:
        details.append(ranked.size)
    return details


def _stream_behavior_hints(ranked: RankedStream) -> dict[str, Any]:
    language = ranked.language.code if ranked.language else "unknown"
    hints: dict[str, Any] = {"bingeGroup": f"scavengarr|{language}"}
    if ranked.release_name:
        hints["filename"] = ranked.release_name
    return hints


_MIB = 2**20
_GIB = 2**30


def format_size(size_bytes: int) -> str:
    """A file size as the sites write it: ``1.4 GB``, ``700 MB`` (binary
    units, as ``parse_size_to_bytes`` reads them)."""
    if size_bytes >= _GIB:
        return f"{size_bytes / _GIB:.1f} GB"
    return f"{max(1, round(size_bytes / _MIB))} MB"


def apply_resolution(ranked: RankedStream, resolved: ResolvedStream) -> RankedStream:
    """*ranked* with what its resolution measured, *ranked* itself when that
    changes nothing.

    A measured quality replaces the site's badge, a guessed one too: sites
    label a release once, a hoster may serve another copy. A measured size
    shows only where the site gave none; a measured bitrate replaces what
    the stream had.
    """
    quality = ranked.quality
    guessed = ranked.quality_guessed
    if resolved.quality is not StreamQuality.UNKNOWN:
        quality = resolved.quality
        guessed = False
    size = ranked.size
    if not size and resolved.size_bytes:
        size = format_size(resolved.size_bytes)
    bitrate = resolved.bitrate_bps or ranked.bitrate_bps
    hoster = resolved.hoster or ranked.hoster
    if (
        quality is ranked.quality
        and guessed is ranked.quality_guessed
        and size == ranked.size
        and bitrate == ranked.bitrate_bps
        and hoster == ranked.hoster
    ):
        return ranked
    return replace(
        ranked,
        quality=quality,
        quality_guessed=guessed,
        size=size,
        bitrate_bps=bitrate,
        hoster=hoster,
    )


def hoster_key(stream: RankedStream) -> tuple[str, str] | None:
    """Dedup key: one stream per hoster and language.

    Dub and sub on the same hoster are different content (anime sites offer
    both). ``None`` for streams without hoster name (no dedup).
    """
    if not stream.hoster:
        return None
    return stream.hoster, stream.language.code if stream.language else ""


def probe_key(stream: RankedStream) -> tuple[str, str, str] | None:
    """Probe-window key: hoster, language and the source that listed it.

    The window cap exists so one site cannot fill it with its own links.
    Keying only on hoster also let one site's flood crowd out *another*
    site's links of the same hoster: every Scnlog release enters as
    ``multiup`` (and resolves to ``gofile``), so a whole German 5.1 pool
    shared two slots. Adding the source caps each site's links on their own.
    It guarantees no site a slot: the aggregate cap of
    ``cap_links_per_hoster`` goes by rank.
    """
    key = hoster_key(stream)
    if key is None:
        return None
    return (*key, stream.source_plugin or "")


def deduplicate_by_hoster(streams: list[RankedStream]) -> list[RankedStream]:
    """Keep only the first (best-ranked) stream per hoster and language.

    The input must already be sorted by rank (best first). Streams without
    hoster name are always kept (no dedup key).
    """
    seen: set[tuple[str, str]] = set()
    result: list[RankedStream] = []
    for s in streams:
        key = hoster_key(s)
        if key is None:
            result.append(s)
        elif key not in seen:
            seen.add(key)
            result.append(s)
    return result


def cap_links_per_hoster(
    streams: list[RankedStream],
    per_hoster: int,
    *,
    exempt: frozenset[str] = frozenset(),
    dead: frozenset[str] = frozenset(),
) -> list[RankedStream]:
    """Keep each hoster, language and source's best *per_hoster* live
    streams, best first.

    The input must already be sorted by rank (best first). A site that lists
    dozens of links for the same hosters would otherwise fill the probe
    window with its own links and push out another site's link of the same
    title: a site whose unlabelled 1080p stream ranks below a flood of
    ``HD`` (720p) guesses never resolved, so the answer showed only 720p
    (2026-11-17, Harry Potter). The key includes the source plugin
    (``probe_key``) so one site alone cannot take all of a hoster's slots,
    and an aggregate cap of twice *per_hoster* per hoster and language keeps
    one hoster from filling the window through many sources. The aggregate
    cap goes by rank: two better-ranked sources can use it up, and a third
    one's links of that hoster are left out. The capped list stays in rank
    order.

    *exempt* URLs are always kept and do not count against their hoster: a
    link whose stream already resolved (or is cached alive) must not be
    dropped by a better-labelled newcomer. *dead* URLs are left out and do
    not count either: a hoster whose first two links are known dead still
    reaches its next one (code review, 2026-11-18). ``per_hoster <= 0``
    keeps every stream; streams without hoster name are always kept (no cap
    key).
    """
    if per_hoster <= 0:
        return [s for s in streams if s.url not in dead]
    counts: dict[tuple[str, str, str], int] = {}
    result: list[RankedStream] = []
    for s in streams:
        if s.url in dead:
            continue
        key = probe_key(s)
        if key is None or s.url in exempt:
            result.append(s)
        elif counts.get(key, 0) < per_hoster:
            counts[key] = counts.get(key, 0) + 1
            result.append(s)
    # The source-aware key alone would let one hoster fill the window with
    # links from many sources (all of them one resolution group). Keep an
    # aggregate cap across sources as well.
    aggregate: dict[tuple[str, str], int] = {}
    kept: list[RankedStream] = []
    aggregate_cap = per_hoster * 2
    for s in result:
        if s.url in exempt:
            kept.append(s)
            continue
        key = hoster_key(s)
        if key is None:
            kept.append(s)
            continue
        if aggregate.get(key, 0) < aggregate_cap:
            aggregate[key] = aggregate.get(key, 0) + 1
            kept.append(s)
    return kept


# Video file extensions that Stremio can play directly.
_VIDEO_EXTENSIONS = frozenset(
    {
        ".mp4",
        ".mkv",
        ".m3u8",
        ".ts",
        ".webm",
        ".avi",
        ".flv",
        ".mov",
    }
)


# URL path fragments that indicate a direct video/HLS resource.
_VIDEO_PATH_HINTS = ("master.m3u8", "index.m3u8", "/hls/", "/get_video")


def is_direct_video_url(resolved: ResolvedStream, original_url: str) -> bool:
    """Check whether a resolved stream points to an actual video resource.

    Returns ``False`` when the resolver merely validated availability and
    echoed back the original embed/download page URL (which Stremio cannot
    play).  Returns ``True`` when the resolver extracted a genuine video
    URL (``is_hls``, video extension, or a different URL with playback
    headers).
    """
    if resolved.is_hls:
        return True

    video_url_lower = resolved.video_url.lower()

    # Check for video file extensions
    for ext in _VIDEO_EXTENSIONS:
        if ext in video_url_lower:
            return True

    # Check for known video path patterns (CDN paths, HLS paths)
    for hint in _VIDEO_PATH_HINTS:
        if hint in video_url_lower:
            return True

    # If the resolver returned a *different* URL AND set custom headers
    # (e.g. Referer), it likely performed actual extraction.
    if resolved.video_url != original_url and resolved.headers:
        return True

    return False


def build_behavior_hints(
    resolved: ResolvedStream,
    *,
    user_agent: str,
) -> dict[str, Any]:
    """Build Stremio ``behaviorHints`` from a resolved stream.

    Sets ``notWebReady: true`` so Stremio routes the stream through its
    local streaming server, which applies the ``proxyHeaders`` to every
    request (including Range requests for seeking).

    Headers always include a browser User-Agent. If the resolver provided
    additional headers (e.g. Referer), they are merged in.
    """
    request_headers: dict[str, str] = {"User-Agent": user_agent}
    if resolved.headers:
        request_headers.update(resolved.headers)

    return {
        "notWebReady": True,
        "proxyHeaders": {
            "request": request_headers,
        },
    }


def stream_link_id(hoster_url: str) -> str:
    """The stored link's id of a hoster URL: one link per stream, the same in
    every answer, so a stream object Stremio kept stays valid."""
    return hashlib.sha256(hoster_url.encode()).hexdigest()[:32]


def build_cache_link(
    stream_id: str,
    ranked: RankedStream,
    resolved: ResolvedStream | None,
) -> CachedStreamLink:
    """The link ``/play/`` and ``/proxy/`` look up.

    It keeps the hoster URL for a resolution later and the resolved video
    with the time of its resolution.
    """
    link = CachedStreamLink(
        stream_id=stream_id,
        hoster_url=ranked.url,
        title=ranked.title,
        hoster=ranked.hoster,
        play_plugin=ranked.play_plugin,
    )
    return link if resolved is None else with_resolution(link, resolved)


def with_resolution(
    link: CachedStreamLink, resolved: ResolvedStream
) -> CachedStreamLink:
    """*link* with the video of *resolved*, as ``/play/`` and ``/proxy/``
    read it (headers as JSON, the time of the resolution)."""
    return replace(
        link,
        video_url=resolved.video_url,
        video_headers=json.dumps(resolved.headers) if resolved.headers else "",
        is_hls=resolved.is_hls,
        address_bound=resolved.address_bound,
        idle_reset=resolved.idle_reset,
        # A resolution from the registry's cache can be an hour old
        resolved_at=resolved.resolved_at or time.time(),
    )


def build_play_stream(
    stream: StremioStream, hoster: str, sid: str, base_url: str
) -> StremioStream:
    """A play link's stream (``RankedStream.play_plugin``): resolved only when
    it plays, so its URL form is guessed from the *hoster*."""
    if hoster in PLAY_FILE_HOSTERS:
        url = f"{base_url}/api/v1/stremio/play/{sid}"
    else:
        url = f"{base_url}/api/v1/stremio/proxy/{sid}/{HLS_MASTER}"
    return replace(
        stream,
        url=url,
        behavior_hints={**(stream.behavior_hints or {}), "notWebReady": True},
    )


def build_stream_from_resolved(
    stream: StremioStream,
    resolved: ResolvedStream,
    original_url: str,
    sid: str,
    base_url: str,
    user_agent: str,
) -> StremioStream | None:
    """Build a StremioStream for a resolved result, or ``None`` to skip.

    Returns ``None`` when the resolver only echoed back the original URL
    (embed/download page — Stremio cannot play HTML pages). The playback
    hints are added to the stream's own hints (``bingeGroup``, ``filename``).

    Every stream points at Scavengarr, so it can resolve the hoster URL
    again when Stremio plays the kept stream object later (autoplay of the
    next episode, "Continue Watching"): HLS through the proxy (a redirect
    to a playlist fails on Android, stremio-bugs #1574; the proxy also
    sends the CDN's headers on every sub-request), a file through
    ``/play/`` (a redirect to the current video URL), unless its CDN plays
    it only for the address that resolved it (``address_bound``) or resets
    a connection the paused player leaves idle (``idle_reset``, decision
    0017): such a file goes through the proxy's ``FILE_NAME`` path, a
    byte-range pass-through that resumes it, so the player needs no headers
    of its own.
    """
    if not is_direct_video_url(resolved, original_url):
        return None

    playback: dict[str, Any]
    if resolved.is_hls or resolved.address_bound or resolved.idle_reset:
        name = HLS_MASTER if resolved.is_hls else FILE_NAME
        url = f"{base_url}/api/v1/stremio/proxy/{sid}/{name}"
        playback = {"notWebReady": True}
    else:
        url = f"{base_url}/api/v1/stremio/play/{sid}"
        playback = build_behavior_hints(resolved, user_agent=user_agent)
    return replace(
        stream, url=url, behavior_hints={**(stream.behavior_hints or {}), **playback}
    )
