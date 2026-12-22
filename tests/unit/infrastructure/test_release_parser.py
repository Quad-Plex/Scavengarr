"""Tests for release name parser (quality and language extraction)."""

from __future__ import annotations

import pytest

from scavengarr.domain.entities.stremio import StreamLanguage, StreamQuality
from scavengarr.infrastructure.stremio.release_parser import (
    parse_language,
    parse_quality,
)


class TestParseQuality:
    def test_guessit_extracts_1080p_from_release_name(self) -> None:
        result = parse_quality(release_name="Iron.Man.2008.1080p.BluRay.x264-GROUP")
        assert result.quality == StreamQuality.HD_1080P

    def test_guessit_extracts_720p_from_release_name(self) -> None:
        result = parse_quality(release_name="Movie.720p.WEB-DL")
        assert result.quality == StreamQuality.HD_720P

    def test_guessit_extracts_2160p_4k_from_release_name(self) -> None:
        result = parse_quality(release_name="Movie.2160p.UHD")
        assert result.quality == StreamQuality.UHD_4K

    def test_fallback_to_link_quality_when_no_release_name(self) -> None:
        result = parse_quality(link_quality="1080p")
        assert result.quality == StreamQuality.HD_1080P

    def test_fallback_to_quality_badge_when_no_release_name_or_link_quality(
        self,
    ) -> None:
        result = parse_quality(quality_badge="HD")
        assert result.quality == StreamQuality.HD_720P

    def test_returns_unknown_when_no_data_available(self) -> None:
        result = parse_quality()
        assert result.quality == StreamQuality.UNKNOWN

    def test_badge_cam(self) -> None:
        result = parse_quality(quality_badge="CAM")
        assert result.quality == StreamQuality.CAM

    def test_badge_ts(self) -> None:
        result = parse_quality(quality_badge="TS")
        assert result.quality == StreamQuality.TS

    def test_badge_bdrip(self) -> None:
        result = parse_quality(quality_badge="BDRIP")
        assert result.quality == StreamQuality.HD_1080P

    def test_guessit_priority_over_badge(self) -> None:
        result = parse_quality(
            release_name="Movie.720p.WEB-DL",
            quality_badge="HD",
        )
        assert result.quality == StreamQuality.HD_720P
        assert not result.guessed


class TestBadgeQuality:
    """A badge's resolution, also inside a composite badge, and the words
    that name none."""

    @pytest.mark.parametrize(
        ("badge", "expected"),
        [
            ("HD-1080p", StreamQuality.HD_1080P),
            ("HD 720p", StreamQuality.HD_720P),
            ("Full HD", StreamQuality.HD_1080P),
            ("Full-HD", StreamQuality.HD_1080P),
            ("4K/UHD", StreamQuality.UHD_4K),
            ("2160p", StreamQuality.UHD_4K),
            ("800p", StreamQuality.HD_720P),
            ("HD-800p", StreamQuality.HD_720P),
            ("1080p/5.1", StreamQuality.HD_1080P),
            ("SD-480p", StreamQuality.SD),
            ("CAM", StreamQuality.CAM),
            ("SD", StreamQuality.SD),
        ],
    )
    def test_stated_quality(self, badge: str, expected: StreamQuality) -> None:
        result = parse_quality(link_quality=badge)
        assert result.quality == expected
        assert not result.guessed

    @pytest.mark.parametrize(
        ("badge", "expected"),
        [
            ("HD", StreamQuality.HD_720P),
            ("hd", StreamQuality.HD_720P),
            ("WEBRIP", StreamQuality.HD_720P),
            ("WEB-DL", StreamQuality.HD_720P),
            ("BDRIP", StreamQuality.HD_1080P),
            ("BluRay", StreamQuality.HD_1080P),
        ],
    )
    def test_word_without_resolution_is_guessed(
        self, badge: str, expected: StreamQuality
    ) -> None:
        # The class ranks the stream; no source named the resolution
        result = parse_quality(quality_badge=badge)
        assert result.quality == expected
        assert result.guessed

    def test_resolution_token_wins_over_guessed_word(self) -> None:
        result = parse_quality(link_quality="HD-720p", quality_badge="HD")
        assert result.quality == StreamQuality.HD_720P
        assert not result.guessed

    def test_composite_without_resolution_stays_unknown(self) -> None:
        result = parse_quality(link_quality="HD/Deutsch")
        assert result.quality == StreamQuality.UNKNOWN
        assert not result.guessed

    def test_number_without_unit_names_no_resolution(self) -> None:
        result = parse_quality(link_quality="Stream 1080")
        assert result.quality == StreamQuality.UNKNOWN

    def test_release_name_resolution_is_stated(self) -> None:
        result = parse_quality(release_name="Movie.2024.1080p.WEB", quality_badge="HD")
        assert result.quality == StreamQuality.HD_1080P
        assert not result.guessed

    def test_unknown_is_not_guessed(self) -> None:
        assert not parse_quality().guessed


class TestParseLanguage:
    def test_guessit_german_audio_from_release_name(self) -> None:
        result = parse_language(release_name="Movie.German.DL.1080p")
        assert result is not None
        assert result.code == "de"
        assert result.is_dubbed is True

    def test_guessit_english_subtitle_from_release_name(self) -> None:
        result = parse_language(release_name="Movie.1080p.English.Subs")
        assert result is not None
        assert result.code == "en-sub"
        assert result.is_dubbed is False

    @pytest.mark.parametrize(
        ("release_name", "code"),
        [
            # German audio with English subtitles: a German Dub, never an
            # English Sub ranked below every German stream
            ("Movie.2010.German.DL.EngSub.1080p.WEB.x264-GRP", "de"),
            ("Movie.2010.German.DL.ENG.SUB.1080p.WEB.x264-GRP", "de"),
            ("Movie.2010.German.DL.Subbed.1080p.WEB.x264-GRP", "de"),
            ("Show.S01E01.GERMAN.DL.MULTi.SUBS.1080p.WEB.h264-GRP", "de"),
            # German subtitles: a German Sub, whichever audio they translate
            ("Movie.2010.German.Subbed.1080p.WEB.x264-GRP", "de-sub"),
            ("Movie.2010.English.German.Subbed.1080p.WEB.x264-GRP", "de-sub"),
            ("Movie.2010.Japanese.German.Subbed.1080p.WEB.x264-GRP", "de-sub"),
            # ... also behind another subtitle language (guessit: [en, de])
            ("Movie.2010.English.EngSub.GerSub.1080p.WEB.x264-GRP", "de-sub"),
            ("Movie.2010.Japanese.EngSub.GerSub.1080p.WEB-GRP", "de-sub"),
            ("Movie.2010.1080p.WEB.x264.EngSub.GerSub-GRP", "de-sub"),
            # Neither: as before, the subtitle's language first
            ("Movie.2010.English.EngSub.1080p.WEB.x264-GRP", "en-sub"),
        ],
    )
    def test_german_audio_and_german_subtitles_come_first(
        self, release_name: str, code: str
    ) -> None:
        result = parse_language(release_name=release_name)
        assert result is not None
        assert result.code == code
        assert result.is_dubbed is (code == "de")

    def test_forced_subs_without_an_audio_language_keep_the_default(self) -> None:
        # guessit reads no audio language here, only "mul" subtitles
        result = parse_language(
            release_name="Movie.2010.German.Forced.Subs.DL.1080p.WEB.x264-GRP",
            plugin_default_language="de",
        )
        assert result == StreamLanguage(code="de", label="German Dub", is_dubbed=True)

    def test_fallback_to_link_language_german_dub(self) -> None:
        result = parse_language(link_language="German Dub")
        assert result is not None
        assert result.code == "de"
        assert result.is_dubbed is True

    def test_fallback_to_link_language_english_sub(self) -> None:
        result = parse_language(link_language="English Sub")
        assert result is not None
        assert result.code == "en-sub"
        assert result.is_dubbed is False

    def test_fallback_to_plugin_default_language(self) -> None:
        result = parse_language(plugin_default_language="de")
        assert result == StreamLanguage(code="de", label="German Dub", is_dubbed=True)

    def test_returns_none_when_nothing_available(self) -> None:
        result = parse_language()
        assert result is None

    def test_link_language_deutsch(self) -> None:
        result = parse_language(link_language="Deutsch")
        assert result is not None
        assert result.code == "de"
        assert result.is_dubbed is True

    def test_link_language_containing_sub(self) -> None:
        result = parse_language(link_language="German Sub")
        assert result is not None
        assert result.code == "de-sub"
        assert result.is_dubbed is False

    def test_link_language_containing_untertitel(self) -> None:
        result = parse_language(link_language="Deutsch Untertitel")
        assert result is not None
        assert result.code == "de-sub"
        assert result.is_dubbed is False

    @pytest.mark.parametrize(
        ("label", "code"),
        [
            # s.to's labels; "Englisch" fell back to the plugin's German,
            # so English audio was listed (and autoplayed) as German Dub
            ("Englisch", "en"),
            ("Ger-Sub", "de-sub"),
            ("Englisch mit deutschen Untertiteln", "de-sub"),
            ("Japanisch mit deutschen Untertiteln", "de-sub"),
            ("Englisch mit englischen Untertiteln", "en-sub"),
        ],
    )
    def test_german_language_labels(self, label: str, code: str) -> None:
        result = parse_language(link_language=label, plugin_default_language="de")
        assert result is not None
        assert result.code == code

    @pytest.mark.parametrize("label", ["Original", "Originalversion", "OV"])
    def test_an_original_version_keeps_its_own_language(self, label: str) -> None:
        # The mediatheken's "(Originalversion)": the original audio, whichever
        # language it is, not the plugin's German
        result = parse_language(link_language=label, plugin_default_language="de")
        assert result == StreamLanguage(code="ov", label="Original", is_dubbed=False)


class TestUnknownLinkLanguage:
    """A link whose source names no language: shown as unknown, not as the
    plugin's default language."""

    def test_unknown_link_language_wins_over_the_plugin_default(self) -> None:
        lang = parse_language(link_language="unknown", plugin_default_language="de")
        assert lang is not None
        assert lang.code == "unknown"
        assert lang.label == "Sprache unbekannt"
        assert lang.is_dubbed is False

    def test_release_name_still_wins(self) -> None:
        lang = parse_language(
            release_name="Show.S01E01.German.DL.720p.WEB.x264-GRP",
            link_language="unknown",
            plugin_default_language="de",
        )
        assert lang is not None
        assert lang.code == "de"

    def test_no_link_language_keeps_the_plugin_default(self) -> None:
        lang = parse_language(link_language=None, plugin_default_language="de")
        assert lang is not None
        assert lang.code == "de"
        assert lang.label == "German Dub"
