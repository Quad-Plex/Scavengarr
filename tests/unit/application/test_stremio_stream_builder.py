"""Tests for Stremio stream building helpers."""

from __future__ import annotations

from dataclasses import replace

import pytest

from scavengarr.application.stremio.stream_builder import (
    FILE_NAME,
    HLS_MASTER,
    apply_resolution,
    build_cache_link,
    build_stream_from_resolved,
    cap_links_per_hoster,
    deduplicate_by_hoster,
    format_size,
    format_stream,
    is_direct_video_url,
    stream_link_id,
)
from scavengarr.domain.entities.stremio import (
    RankedStream,
    ResolvedStream,
    StreamLanguage,
    StreamQuality,
    StremioStream,
)
from scavengarr.infrastructure.plugins.constants import DEFAULT_USER_AGENT

# ---------------------------------------------------------------------------
# format_stream
# ---------------------------------------------------------------------------


class TestFormatStream:
    """Stremio shows ``name`` in a narrow column and ``description`` beside it."""

    _DE = StreamLanguage(code="de", label="German Dub", is_dubbed=True)

    def test_name_is_addon_and_quality(self) -> None:
        ranked = RankedStream(
            url="https://voe.sx/e/abc", hoster="voe", quality=StreamQuality.HD_1080P
        )
        result = format_stream(ranked, reference_title="Iron Man", year=2008)
        assert result.name == "Scavengarr\n1080p"

    @pytest.mark.parametrize(
        ("quality", "label"),
        [
            (StreamQuality.UHD_4K, "4K"),
            (StreamQuality.HD_1080P, "1080p"),
            (StreamQuality.HD_720P, "720p"),
            (StreamQuality.SD, "SD"),
            (StreamQuality.TS, "TS"),
            (StreamQuality.CAM, "CAM"),
        ],
    )
    def test_quality_labels(self, quality: StreamQuality, label: str) -> None:
        ranked = RankedStream(url="https://voe.sx/e/abc", hoster="voe", quality=quality)
        assert format_stream(ranked).name == f"Scavengarr\n{label}"

    def test_unknown_quality_name_is_addon_only(self) -> None:
        ranked = RankedStream(url="https://voe.sx/e/abc", hoster="voe")
        assert format_stream(ranked).name == "Scavengarr"

    def test_guessed_quality_shows_no_label(self) -> None:
        # "HD" ranks like 720p, but no source said 720p
        ranked = RankedStream(
            url="https://voe.sx/e/abc",
            hoster="voe",
            quality=StreamQuality.HD_720P,
            quality_guessed=True,
            release_name="Movie.2024.German.1080p.WEB",
        )
        stream = format_stream(ranked)
        assert stream.name == "Scavengarr"
        # Nor does a guess rewrite the site's release name
        assert stream.description.split("\n")[0] == "Movie.2024.German.1080p.WEB"

    def test_description_lines(self) -> None:
        ranked = RankedStream(
            url="https://voe.sx/e/abc",
            hoster="voe",
            quality=StreamQuality.HD_1080P,
            language=self._DE,
            size="1.5 GB",
            release_name="Iron.Man.2008.1080p.WEB-DL",
            title="Iron Man",
            source_plugin="hdfilme",
        )
        result = format_stream(ranked, reference_title="Iron Man", year=2008)
        assert result.description == (
            "Iron.Man.2008.1080p.WEB-DL\nGerman Dub · 1.5 GB\nVOE · hdfilme"
        )

    def test_description_with_audio_layout(self) -> None:
        ranked = RankedStream(
            url="https://multiup.io/download/x/movie.mkv",
            hoster="multiup",
            quality=StreamQuality.HD_1080P,
            language=self._DE,
            audio="5.1",
            size="1.5 GB",
            release_name="Movie.2026.German.DL.1080p",
            title="Movie",
            source_plugin="scnlog_stream",
        )
        result = format_stream(ranked)
        assert result.description == (
            "Movie.2026.German.DL.1080p\n"
            "German Dub · 5.1 · 1.5 GB\n"
            "MULTIUP · scnlog_stream"
        )

    def test_source_title_without_release_name(self) -> None:
        # The site's own title shows a wrong match; the reference title hides it
        ranked = RankedStream(
            url="https://voe.sx/e/abc",
            hoster="voe",
            language=self._DE,
            title="Iron Man 2",
            source_plugin="kinoger",
        )
        result = format_stream(ranked, reference_title="Iron Man", year=2008)
        assert result.description == "Iron Man 2\nGerman Dub\nVOE · kinoger"

    def test_reference_title_fallback_for_movie(self) -> None:
        ranked = RankedStream(url="https://voe.sx/e/abc", hoster="voe")
        result = format_stream(ranked, reference_title="Iron Man", year=2008)
        assert result.description == "Iron Man (2008)\nVOE"

    def test_reference_title_fallback_for_episode(self) -> None:
        ranked = RankedStream(url="https://voe.sx/e/abc", hoster="voe")
        result = format_stream(
            ranked, reference_title="Breaking Bad", year=2008, season=1, episode=5
        )
        assert result.description == "Breaking Bad S01E05\nVOE"

    def test_source_title_gets_episode(self) -> None:
        ranked = RankedStream(
            url="https://voe.sx/e/abc", hoster="voe", title="Breaking Bad"
        )
        result = format_stream(
            ranked, reference_title="Breaking Bad", season=2, episode=3
        )
        assert result.description == "Breaking Bad S02E03\nVOE"

    def test_title_with_the_episode_gets_it_once(self) -> None:
        ranked = RankedStream(
            url="https://voe.sx/e/abc", hoster="voe", title="Peaky Blinders s01e01"
        )
        result = format_stream(ranked, season=1, episode=1)
        assert result.description == "Peaky Blinders s01e01\nVOE"

    def test_release_name_keeps_its_own_episode(self) -> None:
        ranked = RankedStream(
            url="https://voe.sx/e/abc",
            hoster="voe",
            release_name="Breaking.Bad.S02E03.German.720p.WEB.x264",
        )
        result = format_stream(ranked, season=2, episode=3)
        assert result.description == "Breaking.Bad.S02E03.German.720p.WEB.x264\nVOE"

    def test_size_without_language(self) -> None:
        ranked = RankedStream(
            url="https://voe.sx/e/abc", hoster="voe", size="700 MB", title="Iron Man"
        )
        assert format_stream(ranked).description == "Iron Man\n700 MB\nVOE"

    def test_bitrate_before_size(self) -> None:
        ranked = RankedStream(
            url="https://voe.sx/e/abc",
            hoster="voe",
            size="700 MB",
            title="Iron Man",
            bitrate_bps=2_244_933,
        )
        assert format_stream(ranked).description == "Iron Man\n2.2 Mbps · 700 MB\nVOE"

    def test_a_bitrate_without_language(self) -> None:
        ranked = RankedStream(
            url="https://dropload.io/e/abc",
            hoster="dropload",
            title="Iron Man",
            bitrate_bps=8_000_000,
        )
        assert format_stream(ranked).description == "Iron Man\n8.0 Mbps\nDROPLOAD"

    def test_without_hoster(self) -> None:
        ranked = RankedStream(
            url="https://example.com/v", hoster="", title="Iron Man", source_plugin="x"
        )
        assert format_stream(ranked).description == "Iron Man\nx"

    def test_binge_group_is_language(self) -> None:
        # Stremio autoplays the next episode's first stream with the same group
        ranked = RankedStream(
            url="https://voe.sx/e/abc",
            hoster="voe",
            quality=StreamQuality.HD_720P,
            language=self._DE,
            source_plugin="aniworld",
        )
        hints = format_stream(ranked).behavior_hints
        assert hints is not None
        assert hints["bingeGroup"] == "scavengarr|de"

    def test_binge_group_without_language(self) -> None:
        ranked = RankedStream(url="https://voe.sx/e/abc", hoster="voe")
        hints = format_stream(ranked).behavior_hints
        assert hints is not None
        assert hints["bingeGroup"] == "scavengarr|unknown"

    def test_filename_from_release_name(self) -> None:
        ranked = RankedStream(
            url="https://voe.sx/e/abc",
            hoster="voe",
            release_name="Iron.Man.2008.German.DL.1080p.BluRay.x264",
        )
        hints = format_stream(ranked).behavior_hints
        assert hints is not None
        assert hints["filename"] == "Iron.Man.2008.German.DL.1080p.BluRay.x264"

    def test_no_filename_without_release_name(self) -> None:
        ranked = RankedStream(url="https://voe.sx/e/abc", hoster="voe", title="X")
        hints = format_stream(ranked).behavior_hints
        assert hints is not None
        assert "filename" not in hints

    @pytest.mark.parametrize(
        ("release_name", "quality", "shown"),
        [
            # The measurement sets the quality, whatever the release name says
            (
                "Movie.2024.German.DL.1080p.WEB-GRP",
                StreamQuality.HD_720P,
                "Movie.2024.German.DL.720p.WEB-GRP",
            ),
            (
                "Movie.2024.German.720p.WEB-GRP",
                StreamQuality.SD,
                "Movie.2024.German.SD.WEB-GRP",
            ),
            (
                "Movie 2024 German 4K WEB",
                StreamQuality.HD_1080P,
                "Movie 2024 German 1080p WEB",
            ),
            (
                "Movie.2024.German.480p.WEB",
                StreamQuality.HD_1080P,
                "Movie.2024.German.1080p.WEB",
            ),
            # A token that agrees stays as the site wrote it
            (
                "Movie.2024.German.1080i.HDTV",
                StreamQuality.HD_1080P,
                "Movie.2024.German.1080i.HDTV",
            ),
            (
                "Movie.2024.German.2160p.WEB",
                StreamQuality.UHD_4K,
                "Movie.2024.German.2160p.WEB",
            ),
            (
                "Movie.2024.German.576p.DVD",
                StreamQuality.SD,
                "Movie.2024.German.576p.DVD",
            ),
            # No resolution token: none is added
            (
                "Movie.2024.German.DL.WEB-GRP",
                StreamQuality.HD_720P,
                "Movie.2024.German.DL.WEB-GRP",
            ),
            # No measured or named resolution class: the name stays
            (
                "Movie.2024.German.1080p.WEB",
                StreamQuality.UNKNOWN,
                "Movie.2024.German.1080p.WEB",
            ),
            (
                "Movie.2024.German.1080p.HDTS",
                StreamQuality.TS,
                "Movie.2024.German.1080p.HDTS",
            ),
            # Digits that are no resolution token
            (
                "Movie.1080.German.720p.WEB",
                StreamQuality.HD_720P,
                "Movie.1080.German.720p.WEB",
            ),
        ],
    )
    def test_release_name_shows_the_ranked_quality(
        self, release_name: str, quality: StreamQuality, shown: str
    ) -> None:
        ranked = RankedStream(
            url="https://voe.sx/e/abc",
            hoster="voe",
            release_name=release_name,
            quality=quality,
        )
        stream = format_stream(ranked)
        assert stream.description.split("\n")[0] == shown
        assert stream.behavior_hints is not None
        # Subtitle addons match the site's release name
        assert stream.behavior_hints["filename"] == release_name

    def test_a_site_title_keeps_its_quality(self) -> None:
        ranked = RankedStream(
            url="https://voe.sx/e/abc",
            hoster="voe",
            title="Movie 2024 1080p",
            quality=StreamQuality.HD_720P,
        )
        assert format_stream(ranked).description.split("\n")[0] == "Movie 2024 1080p"


# ---------------------------------------------------------------------------
# deduplicate_by_hoster
# ---------------------------------------------------------------------------


class TestDeduplicateByHoster:
    def test_keeps_best_per_hoster(self) -> None:
        streams = [
            RankedStream(url="https://voe.sx/e/a", hoster="voe", rank_score=100),
            RankedStream(url="https://voe.sx/e/b", hoster="voe", rank_score=90),
            RankedStream(
                url="https://streamtape.com/v/c", hoster="streamtape", rank_score=80
            ),
        ]
        result = deduplicate_by_hoster(streams)
        assert len(result) == 2
        assert result[0].url == "https://voe.sx/e/a"
        assert result[1].url == "https://streamtape.com/v/c"

    def test_empty_hoster_always_kept(self) -> None:
        streams = [
            RankedStream(url="https://a.com/1", hoster="", rank_score=100),
            RankedStream(url="https://b.com/2", hoster="", rank_score=90),
            RankedStream(url="https://voe.sx/e/c", hoster="voe", rank_score=80),
        ]
        result = deduplicate_by_hoster(streams)
        assert len(result) == 3

    def test_single_stream_unchanged(self) -> None:
        streams = [
            RankedStream(url="https://voe.sx/e/a", hoster="voe", rank_score=100),
        ]
        result = deduplicate_by_hoster(streams)
        assert len(result) == 1
        assert result[0].url == "https://voe.sx/e/a"

    def test_empty_list(self) -> None:
        assert deduplicate_by_hoster([]) == []

    def test_all_unique_hosters(self) -> None:
        streams = [
            RankedStream(url="https://voe.sx/e/a", hoster="voe", rank_score=100),
            RankedStream(
                url="https://streamtape.com/v/b",
                hoster="streamtape",
                rank_score=90,
            ),
            RankedStream(url="https://dood.re/e/c", hoster="doodstream", rank_score=80),
        ]
        result = deduplicate_by_hoster(streams)
        assert len(result) == 3

    def test_preserves_sort_order(self) -> None:
        streams = [
            RankedStream(url="https://voe.sx/e/a", hoster="voe", rank_score=100),
            RankedStream(
                url="https://streamtape.com/v/b",
                hoster="streamtape",
                rank_score=90,
            ),
            RankedStream(url="https://voe.sx/e/c", hoster="voe", rank_score=80),
            RankedStream(url="https://dood.re/e/d", hoster="doodstream", rank_score=70),
            RankedStream(
                url="https://streamtape.com/v/e",
                hoster="streamtape",
                rank_score=60,
            ),
        ]
        result = deduplicate_by_hoster(streams)
        assert len(result) == 3
        assert [s.hoster for s in result] == ["voe", "streamtape", "doodstream"]

    def test_languages_of_one_hoster_are_kept(self) -> None:
        # Anime sites offer dub and sub on the same hoster: both are wanted
        dub = StreamLanguage(code="de", label="German Dub", is_dubbed=True)
        sub = StreamLanguage(code="de-sub", label="German Sub", is_dubbed=False)
        streams = [
            RankedStream(url="https://voe.sx/e/a", hoster="voe", language=dub),
            RankedStream(url="https://voe.sx/e/b", hoster="voe", language=sub),
            RankedStream(url="https://voe.sx/e/c", hoster="voe", language=dub),
        ]
        result = deduplicate_by_hoster(streams)
        assert [s.url for s in result] == ["https://voe.sx/e/a", "https://voe.sx/e/b"]

    def test_many_duplicates(self) -> None:
        streams = [
            RankedStream(url=f"https://voe.sx/e/{i}", hoster="voe", rank_score=100 - i)
            for i in range(10)
        ]
        result = deduplicate_by_hoster(streams)
        assert len(result) == 1
        assert result[0].url == "https://voe.sx/e/0"


# ---------------------------------------------------------------------------
# cap_links_per_hoster
# ---------------------------------------------------------------------------


class TestCapLinksPerHoster:
    def test_keeps_the_best_links_of_each_hoster(self) -> None:
        streams = [
            RankedStream(url="https://voe.sx/e/a", hoster="voe", rank_score=100),
            RankedStream(url="https://voe.sx/e/b", hoster="voe", rank_score=90),
            RankedStream(url="https://voe.sx/e/c", hoster="voe", rank_score=80),
            RankedStream(
                url="https://streamtape.com/v/d", hoster="streamtape", rank_score=70
            ),
        ]
        result = cap_links_per_hoster(streams, 2)
        assert [s.url for s in result] == [
            "https://voe.sx/e/a",
            "https://voe.sx/e/b",
            "https://streamtape.com/v/d",
        ]

    def test_keeps_another_hosters_link_in_the_window(self) -> None:
        """A flood of one hoster must not push the other hoster's link out:
        hdfilme's unlabelled 1080p de-ranked behind movie4k's 720p guesses
        and never resolved (2026-11-17)."""
        flood = [
            RankedStream(url=f"https://voe.sx/e/{i}", hoster="voe", rank_score=100 - i)
            for i in range(40)
        ]
        other = RankedStream(
            url="https://dr0pstream.com/e/1080",
            hoster="dropload",
            rank_score=0,
        )
        result = cap_links_per_hoster([*flood, other], 2)
        assert result.index(other) == 2

    def test_languages_of_one_hoster_have_their_own_cap(self) -> None:
        dub = StreamLanguage(code="de", label="German Dub", is_dubbed=True)
        sub = StreamLanguage(code="de-sub", label="German Sub", is_dubbed=False)
        streams = [
            RankedStream(url="https://voe.sx/e/a", hoster="voe", language=dub),
            RankedStream(url="https://voe.sx/e/b", hoster="voe", language=dub),
            RankedStream(url="https://voe.sx/e/c", hoster="voe", language=sub),
            RankedStream(url="https://voe.sx/e/d", hoster="voe", language=sub),
            RankedStream(url="https://voe.sx/e/e", hoster="voe", language=sub),
        ]
        result = cap_links_per_hoster(streams, 1)
        assert [s.url for s in result] == [
            "https://voe.sx/e/a",
            "https://voe.sx/e/c",
        ]

    def test_each_source_gets_its_own_links_in_the_window(self) -> None:
        """One site's flood of a hoster must not crowd out another site's
        links of the same hoster (every Scnlog release enters as multiup)."""
        streams = [
            RankedStream(
                url="https://multiup.io/1",
                hoster="multiup",
                source_plugin="scnlog_stream",
                rank_score=100,
            ),
            RankedStream(
                url="https://multiup.io/2",
                hoster="multiup",
                source_plugin="scnlog_stream",
                rank_score=99,
            ),
            RankedStream(
                url="https://multiup.io/3",
                hoster="multiup",
                source_plugin="scnlog_stream",
                rank_score=98,
            ),
            RankedStream(
                url="https://multiup.io/4",
                hoster="multiup",
                source_plugin="other",
                rank_score=97,
            ),
        ]
        result = cap_links_per_hoster(streams, 2)
        assert [s.url for s in result] == [
            "https://multiup.io/1",
            "https://multiup.io/2",
            "https://multiup.io/4",
        ]

    def test_a_hoster_stays_bounded_across_sources(self) -> None:
        links = [(source, index) for source in ("a", "b", "c") for index in range(3)]
        streams = [
            RankedStream(
                url=f"https://voe.sx/e/{source}{index}",
                hoster="voe",
                source_plugin=source,
                rank_score=100 - position,
            )
            for position, (source, index) in enumerate(links)
        ]
        result = cap_links_per_hoster(streams, 2)
        assert len([s for s in result if s.hoster == "voe"]) == 4

    def test_zero_keeps_every_link(self) -> None:
        streams = [
            RankedStream(url=f"https://voe.sx/e/{i}", hoster="voe") for i in range(5)
        ]
        assert cap_links_per_hoster(streams, 0) == streams

    def test_empty_hoster_always_kept(self) -> None:
        streams = [
            RankedStream(url="https://a.com/1", hoster=""),
            RankedStream(url="https://b.com/2", hoster=""),
        ]
        assert cap_links_per_hoster(streams, 1) == streams

    def test_empty_list(self) -> None:
        assert cap_links_per_hoster([], 2) == []


# ---------------------------------------------------------------------------
# is_direct_video_url — detect actual video vs embed page URLs
# ---------------------------------------------------------------------------


class TestIsDirectVideoUrl:
    """Ensure only genuine video URLs are sent to Stremio."""

    def test_hls_m3u8_url(self) -> None:
        resolved = ResolvedStream(
            video_url="https://cdn.voe.sx/hls/master.m3u8",
            is_hls=True,
            headers={"Referer": "https://voe.sx/e/abc"},
        )
        assert is_direct_video_url(resolved, "https://voe.sx/e/abc") is True

    def test_mp4_url(self) -> None:
        resolved = ResolvedStream(
            video_url="https://cdn.example.com/video.mp4",
        )
        assert is_direct_video_url(resolved, "https://voe.sx/e/abc") is True

    def test_mkv_url(self) -> None:
        resolved = ResolvedStream(
            video_url="https://cdn.example.com/video.mkv",
        )
        assert is_direct_video_url(resolved, "https://voe.sx/e/abc") is True

    def test_hls_path_pattern(self) -> None:
        resolved = ResolvedStream(
            video_url="https://hfs.serversicuro.cc/hls/,token,.urlset/master.m3u8",
            is_hls=True,
        )
        assert is_direct_video_url(resolved, "https://supervideo.cc/e/abc") is True

    def test_streamtape_get_video(self) -> None:
        resolved = ResolvedStream(
            video_url="https://streamtape.com/get_video?id=abc&stream=1",
            headers={"Referer": "https://streamtape.com/"},
        )
        assert is_direct_video_url(resolved, "https://streamtape.com/e/abc") is True

    def test_xfs_embed_url_echoed_back(self) -> None:
        """XFS resolver returning the embed URL unchanged — NOT a video."""
        embed = "https://veev.to/e/2EwYsJS8frxAbWIzEhmWIJlqeGylzY9utsaUISu"
        resolved = ResolvedStream(video_url=embed)
        assert is_direct_video_url(resolved, embed) is False

    def test_xfs_embed_html_extension(self) -> None:
        embed = "https://vidmoly.to/embed-bvhzy03fsrcx.html"
        resolved = ResolvedStream(video_url=embed)
        assert is_direct_video_url(resolved, embed) is False

    def test_ddl_url_echoed_back(self) -> None:
        """DDL resolver returning the download page URL — NOT a video."""
        page = "https://dropload.tv/n2sostug0kwa"
        resolved = ResolvedStream(video_url=page)
        assert is_direct_video_url(resolved, page) is False

    def test_mixdrop_embed_echoed_back(self) -> None:
        page = "https://mixdrop.co/e/1vlvk1pli1w98k"
        resolved = ResolvedStream(video_url=page)
        assert is_direct_video_url(resolved, page) is False

    def test_different_url_with_headers(self) -> None:
        """Resolver returned a different URL + headers = actual extraction."""
        resolved = ResolvedStream(
            video_url="https://cdn.voe.sx/redirect/abc123",
            headers={"Referer": "https://voe.sx/e/abc"},
        )
        assert is_direct_video_url(resolved, "https://voe.sx/e/abc") is True

    def test_different_url_without_headers_no_extension(self) -> None:
        """Different URL but no headers and no video extension — ambiguous, reject."""
        resolved = ResolvedStream(
            video_url="https://ddownload.com/abc123",
        )
        assert (
            is_direct_video_url(resolved, "https://ddownload.com/abc123/file") is False
        )

    def test_is_hls_flag_overrides_all(self) -> None:
        """is_hls=True always means it's a video, regardless of URL."""
        resolved = ResolvedStream(
            video_url="https://weird-url.com/no-extension",
            is_hls=True,
        )
        assert is_direct_video_url(resolved, "https://embed.com/e/abc") is True

    def test_webm_extension(self) -> None:
        resolved = ResolvedStream(
            video_url="https://cdn.example.com/clip.webm",
        )
        assert is_direct_video_url(resolved, "https://example.com/e/abc") is True

    def test_ts_extension(self) -> None:
        resolved = ResolvedStream(
            video_url="https://cdn.example.com/segment.ts",
        )
        assert is_direct_video_url(resolved, "https://example.com/e/abc") is True


# ---------------------------------------------------------------------------
# build_stream_from_resolved
# ---------------------------------------------------------------------------


class TestBuildStreamFromResolved:
    """Unit tests for proxy URL construction in build_stream_from_resolved."""

    _STREAM = StremioStream(
        name="Scavengarr\n1080p",
        description="Iron Man\nVOE · hdfilme",
        url="placeholder",
        behavior_hints={"bingeGroup": "scavengarr|de"},
    )
    _BASE_URL = "http://localhost:7979"
    _SID = "abc123"
    _UA = DEFAULT_USER_AGENT

    def _build(self, resolved: ResolvedStream) -> StremioStream:
        result = build_stream_from_resolved(
            self._STREAM,
            resolved,
            "https://example.com/e/abc",
            self._SID,
            self._BASE_URL,
            self._UA,
        )
        assert result is not None
        return result

    def test_hls_goes_through_the_proxy(self) -> None:
        """Its playlist name and tokens stay in the stored link: the proxy
        maps the fixed name to the current playlist, which a resolution
        later may change."""
        result = self._build(
            ResolvedStream(
                video_url="https://cdn.dropcdn.io/hls2/video/master.m3u8?t=abc",
                is_hls=True,
                headers={"Referer": "https://dropload.io/"},
            )
        )
        assert result.url == (
            f"{self._BASE_URL}/api/v1/stremio/proxy/{self._SID}/{HLS_MASTER}"
        )
        assert result.behavior_hints == {
            "bingeGroup": "scavengarr|de",
            "notWebReady": True,
        }

    def test_hls_without_headers_goes_through_the_proxy_too(self) -> None:
        """A redirect to an HLS playlist fails on Android (stremio-bugs
        #1574): HLS stays a playlist Scavengarr serves."""
        result = self._build(
            ResolvedStream(
                video_url="https://cdn.example.com/video/master.m3u8", is_hls=True
            )
        )
        assert result.url.endswith(f"/proxy/{self._SID}/{HLS_MASTER}")
        assert "proxyHeaders" not in result.behavior_hints

    def test_a_file_goes_through_play(self) -> None:
        """/play redirects to the current video URL; Stremio's streaming
        server follows the redirect with the proxyHeaders (checked
        2026-10-05)."""
        result = self._build(
            ResolvedStream(
                video_url="https://delivery.voe.sx/video.mp4",
                headers={"Referer": "https://voe.sx/"},
            )
        )
        assert result.url == f"{self._BASE_URL}/api/v1/stremio/play/{self._SID}"
        assert (
            result.behavior_hints["proxyHeaders"]["request"]["Referer"]
            == "https://voe.sx/"
        )
        assert result.behavior_hints["bingeGroup"] == "scavengarr|de"
        assert result.behavior_hints["notWebReady"] is True

    def test_an_address_bound_file_goes_through_the_file_proxy(self) -> None:
        """Its CDN plays the file only for the address that resolved it
        (finding 17): the proxy fetches it, so the player needs no
        headers."""
        result = self._build(
            ResolvedStream(
                video_url="https://cdn.mixdrop.example/v.mp4?s=abc",
                headers={"Referer": "https://mixdrop.ag/"},
                address_bound=True,
            )
        )
        assert result.url == (
            f"{self._BASE_URL}/api/v1/stremio/proxy/{self._SID}/{FILE_NAME}"
        )
        assert result.behavior_hints == {
            "bingeGroup": "scavengarr|de",
            "notWebReady": True,
        }

    def test_an_address_bound_hls_stream_keeps_its_playlist_proxy(self) -> None:
        result = self._build(
            ResolvedStream(
                video_url="https://cdn.example.com/video/master.m3u8",
                is_hls=True,
                address_bound=True,
            )
        )
        assert result.url.endswith(f"/proxy/{self._SID}/{HLS_MASTER}")

    def test_an_idle_reset_file_goes_through_the_file_proxy(self) -> None:
        """VEEV's CDN resets a connection the paused player left idle
        (decision 0017): the proxy fetches the file with its bound headers
        and resumes it, so the player needs no headers."""
        result = self._build(
            ResolvedStream(
                video_url="https://cdn.veev.example/v.mp4",
                headers={
                    "User-Agent": DEFAULT_USER_AGENT,
                    "Referer": "https://veev.to/",
                },
                idle_reset=True,
            )
        )
        assert result.url == (
            f"{self._BASE_URL}/api/v1/stremio/proxy/{self._SID}/{FILE_NAME}"
        )
        assert result.behavior_hints == {
            "bingeGroup": "scavengarr|de",
            "notWebReady": True,
        }

    def test_a_client_bound_file_stays_on_play(self) -> None:
        """A file bound to the player's headers whose CDN keeps idle
        connections: /play resolves it for the player, which then fetches
        the CDN itself."""
        result = self._build(
            ResolvedStream(
                video_url="https://cdn.veev.example/v.mp4",
                headers={"User-Agent": "Stremio/1.0", "Accept-Language": "de"},
            )
        )
        assert result.url == f"{self._BASE_URL}/api/v1/stremio/play/{self._SID}"
        assert "proxyHeaders" in result.behavior_hints

    def test_echo_url_returns_none(self) -> None:
        """When resolver echoes back the embed page URL, skip it."""
        original = "https://voe.sx/e/abc123"
        resolved = ResolvedStream(video_url=original)
        result = build_stream_from_resolved(
            self._STREAM, resolved, original, self._SID, self._BASE_URL, self._UA
        )
        assert result is None

    @pytest.mark.parametrize("status", [200, 206])
    def test_preserves_name_and_description(self, status: int) -> None:
        resolved = ResolvedStream(
            video_url="https://cdn.example.com/hls/master.m3u8",
            is_hls=True,
            headers={"Referer": "https://example.com/"},
        )
        result = build_stream_from_resolved(
            self._STREAM,
            resolved,
            "https://example.com/e/abc",
            self._SID,
            self._BASE_URL,
            self._UA,
        )
        assert result is not None
        assert result.name == self._STREAM.name
        assert result.description == self._STREAM.description


class TestStreamLinks:
    def test_the_id_follows_the_hoster_url(self) -> None:
        """One stored link per stream, the same in every answer."""
        assert stream_link_id("https://voe.sx/e/a") == stream_link_id(
            "https://voe.sx/e/a"
        )
        assert stream_link_id("https://voe.sx/e/a") != stream_link_id(
            "https://voe.sx/e/b"
        )
        assert len(stream_link_id("https://voe.sx/e/a")) == 32

    def test_a_resolved_stream_is_stored_with_its_video(self) -> None:
        ranked = RankedStream(url="https://voe.sx/e/a", hoster="voe", title="Iron Man")
        resolved = ResolvedStream(
            video_url="https://cdn.example/a.mp4",
            headers={"Referer": "https://voe.sx/"},
        )

        link = build_cache_link("sid", ranked, resolved)

        assert link.hoster_url == "https://voe.sx/e/a"
        assert link.video_url == "https://cdn.example/a.mp4"
        assert link.video_headers == '{"Referer": "https://voe.sx/"}'
        assert link.is_hls is False
        assert link.resolved_at > 0

    def test_the_link_carries_the_address_binding(self) -> None:
        ranked = RankedStream(url="https://dood.to/e/a", hoster="doodstream")
        resolved = ResolvedStream(
            video_url="https://cdn.dood.example/a.mp4", address_bound=True
        )

        assert build_cache_link("sid", ranked, resolved).address_bound is True
        assert (
            build_cache_link(
                "sid", ranked, ResolvedStream(video_url="https://cdn.example/a.mp4")
            ).address_bound
            is False
        )

    def test_the_link_carries_the_idle_reset_flag(self) -> None:
        ranked = RankedStream(url="https://veev.to/e/a", hoster="veev")
        resolved = ResolvedStream(
            video_url="https://cdn.veev.example/a.mp4", idle_reset=True
        )

        assert build_cache_link("sid", ranked, resolved).idle_reset is True
        assert (
            build_cache_link(
                "sid", ranked, ResolvedStream(video_url="https://cdn.example/a.mp4")
            ).idle_reset
            is False
        )

    def test_the_link_keeps_the_time_of_the_resolution(self) -> None:
        """A resolution from the registry's cache can be an hour old."""
        ranked = RankedStream(url="https://voe.sx/e/a", hoster="voe")
        resolved = ResolvedStream(
            video_url="https://cdn.example/a.mp4", resolved_at=1_000.0
        )

        assert build_cache_link("sid", ranked, resolved).resolved_at == 1_000.0

    def test_without_a_resolution_only_the_hoster_url(self) -> None:
        ranked = RankedStream(url="https://voe.sx/e/a", hoster="voe")

        link = build_cache_link("sid", ranked, None)

        assert link.video_url == ""
        assert link.resolved_at == 0.0


class TestMeasurements:
    """The quality and size the playback check measured, merged into the
    stream the answer shows."""

    _RANKED = RankedStream(url="https://voe.sx/e/abc", hoster="voe")
    _VIDEO = "https://cdn.example/v.mp4"

    @pytest.mark.parametrize(
        ("size_bytes", "text"),
        [
            (1_500_000_000, "1.4 GB"),
            (700 * 2**20, "700 MB"),
            (2**30, "1.0 GB"),
            (1000, "1 MB"),
        ],
    )
    def test_format_size_like_the_plugins(self, size_bytes: int, text: str) -> None:
        assert format_size(size_bytes) == text

    def test_measured_quality_replaces_the_badge(self) -> None:
        ranked = replace(self._RANKED, quality=StreamQuality.HD_1080P)
        resolved = ResolvedStream(self._VIDEO, quality=StreamQuality.HD_720P)

        assert apply_resolution(ranked, resolved).quality is StreamQuality.HD_720P

    def test_badge_kept_without_a_measurement(self) -> None:
        ranked = replace(self._RANKED, quality=StreamQuality.HD_720P)

        merged = apply_resolution(ranked, ResolvedStream(self._VIDEO))

        assert merged is ranked

    def test_guess_stays_one_without_a_measurement(self) -> None:
        ranked = replace(
            self._RANKED, quality=StreamQuality.HD_720P, quality_guessed=True
        )

        assert apply_resolution(ranked, ResolvedStream(self._VIDEO)).quality_guessed

    @pytest.mark.parametrize(
        "measured", [StreamQuality.HD_720P, StreamQuality.HD_1080P]
    )
    def test_measurement_settles_a_guess(self, measured: StreamQuality) -> None:
        # A measurement that agrees with the guess confirms it
        ranked = replace(
            self._RANKED, quality=StreamQuality.HD_720P, quality_guessed=True
        )
        resolved = ResolvedStream(self._VIDEO, quality=measured)

        merged = apply_resolution(ranked, resolved)

        assert merged.quality is measured
        assert not merged.quality_guessed

    def test_measured_size_fills_a_missing_one(self) -> None:
        resolved = ResolvedStream(self._VIDEO, size_bytes=1_500_000_000)

        assert apply_resolution(self._RANKED, resolved).size == "1.4 GB"

    def test_plugin_size_wins(self) -> None:
        ranked = replace(self._RANKED, size="1.5 GB")
        resolved = ResolvedStream(self._VIDEO, size_bytes=1_400_000_000)

        assert apply_resolution(ranked, resolved).size == "1.5 GB"

    def test_a_measured_bitrate_replaces_nothing_it_has(self) -> None:
        ranked = replace(self._RANKED, bitrate_bps=8_000_000)
        resolved = ResolvedStream(self._VIDEO, bitrate_bps=2_244_933)

        assert apply_resolution(ranked, resolved).bitrate_bps == 2_244_933

    def test_a_bitrate_stays_without_a_measurement(self) -> None:
        ranked = replace(self._RANKED, bitrate_bps=8_000_000)

        assert apply_resolution(ranked, ResolvedStream(self._VIDEO)).bitrate_bps == (
            8_000_000
        )
