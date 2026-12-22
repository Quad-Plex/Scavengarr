"""Tests for stream converter (SearchResult -> RankedStream)."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from scavengarr.domain.entities.stremio import (
    RankedStream,
    StreamLanguage,
    StreamQuality,
)
from scavengarr.domain.plugins.base import SearchResult
from scavengarr.infrastructure.stremio.release_parser import ParsedQuality
from scavengarr.infrastructure.stremio.stream_converter import (
    _extract_hoster,
    _normalize_hoster_name,
    _share_link_languages,
    convert_search_results,
)

_MOCK_QUALITY = StreamQuality.HD_1080P
_MOCK_LANGUAGE = StreamLanguage(code="de", label="German Dub", is_dubbed=True)


def _make_result(
    *,
    title: str = "Test Movie",
    download_link: str = "https://example.com/dl",
    download_links: list[dict[str, str]] | None = None,
    release_name: str | None = None,
    size: str | None = None,
    validated_links: list[str] | None = None,
    metadata: dict | None = None,
) -> SearchResult:
    return SearchResult(
        title=title,
        download_link=download_link,
        download_links=download_links,
        release_name=release_name,
        size=size,
        validated_links=validated_links,
        metadata=metadata or {},
    )


@pytest.fixture(autouse=True)
def _mock_parsers():
    """Mock release_parser functions to isolate converter logic."""
    with (
        patch(
            "scavengarr.infrastructure.stremio.stream_converter.parse_quality",
            return_value=ParsedQuality(_MOCK_QUALITY),
        ) as mock_q,
        patch(
            "scavengarr.infrastructure.stremio.stream_converter.parse_language",
            return_value=_MOCK_LANGUAGE,
        ) as mock_l,
    ):
        yield mock_q, mock_l


class TestConvertSearchResults:
    def test_single_result_with_download_links(self) -> None:
        result = _make_result(
            download_links=[
                {"url": "https://voe.sx/e/abc", "quality": "1080p", "language": "de"},
                {"url": "https://filemoon.sx/e/xyz", "quality": "720p"},
            ],
        )
        streams = convert_search_results([result])
        assert len(streams) == 2
        assert streams[0].url == "https://voe.sx/e/abc"
        assert streams[1].url == "https://filemoon.sx/e/xyz"

    def test_result_without_download_links_uses_download_link(self) -> None:
        result = _make_result(
            download_link="https://streamtape.com/v/abc",
            download_links=None,
        )
        streams = convert_search_results([result])
        assert len(streams) == 1
        assert streams[0].url == "https://streamtape.com/v/abc"

    def test_validated_links_filter_dead_alternatives(self) -> None:
        result = _make_result(
            download_links=[
                {"url": "https://voe.sx/e/dead", "quality": "1080p"},
                {"url": "https://voe.sx/e/live", "quality": "720p"},
            ],
            validated_links=["https://voe.sx/e/live"],
        )
        streams = convert_search_results([result])
        assert [s.url for s in streams] == ["https://voe.sx/e/live"]

    def test_unvalidated_links_are_all_kept(self) -> None:
        result = _make_result(
            download_links=[
                {"url": "https://voe.sx/e/one"},
                {"url": "https://voe.sx/e/two"},
            ],
            validated_links=None,
        )
        streams = convert_search_results([result])
        assert [s.url for s in streams] == [
            "https://voe.sx/e/one",
            "https://voe.sx/e/two",
        ]

    def test_empty_validated_links_are_treated_as_unvalidated(self) -> None:
        result = _make_result(
            download_links=[{"url": "https://voe.sx/e/one"}],
            validated_links=[],
        )
        streams = convert_search_results([result])
        assert [s.url for s in streams] == ["https://voe.sx/e/one"]

    def test_multiple_results_concatenated(self) -> None:
        r1 = _make_result(
            download_links=[{"url": "https://voe.sx/e/1"}],
        )
        r2 = _make_result(
            download_links=[
                {"url": "https://voe.sx/e/2"},
                {"url": "https://voe.sx/e/3"},
            ],
        )
        streams = convert_search_results([r1, r2])
        assert len(streams) == 3

    def test_empty_results_list(self) -> None:
        streams = convert_search_results([])
        assert streams == []

    def test_link_without_url_skipped(self) -> None:
        result = _make_result(
            download_links=[
                {"quality": "1080p"},  # No url key
                {"url": "", "quality": "720p"},  # Empty url
                {"url": "https://voe.sx/e/valid"},
            ],
        )
        streams = convert_search_results([result])
        assert len(streams) == 1
        assert streams[0].url == "https://voe.sx/e/valid"

    def test_hoster_from_link_dict(self) -> None:
        result = _make_result(
            download_links=[
                {"url": "https://voe.sx/e/abc", "hoster": "MyHoster"},
            ],
        )
        streams = convert_search_results([result])
        assert streams[0].hoster == "myhoster"  # normalized to lowercase

    def test_hoster_extracted_from_url_when_not_in_link(self) -> None:
        result = _make_result(
            download_links=[
                {"url": "https://filemoon.sx/e/abc"},
            ],
        )
        streams = convert_search_results([result])
        assert streams[0].hoster == "filemoon"

    def test_source_plugin_from_metadata(self) -> None:
        result = _make_result(
            metadata={"source_plugin": "hdfilme"},
            download_links=[{"url": "https://voe.sx/e/abc"}],
        )
        streams = convert_search_results([result])
        assert streams[0].source_plugin == "hdfilme"

    def test_source_plugin_empty_when_missing(self) -> None:
        result = _make_result(
            download_links=[{"url": "https://voe.sx/e/abc"}],
        )
        streams = convert_search_results([result])
        assert streams[0].source_plugin == ""

    def test_release_name_passed_through(self) -> None:
        result = _make_result(
            release_name="Movie.2024.1080p.WEB-DL",
            download_links=[{"url": "https://voe.sx/e/abc"}],
        )
        streams = convert_search_results([result])
        assert streams[0].release_name == "Movie.2024.1080p.WEB-DL"

    def test_title_propagated_from_search_result(self) -> None:
        result = _make_result(
            title="Iron Man",
            download_links=[{"url": "https://voe.sx/e/abc"}],
        )
        streams = convert_search_results([result])
        assert streams[0].title == "Iron Man"

    def test_title_propagated_for_single_download_link(self) -> None:
        result = _make_result(
            title="Iron Man",
            download_link="https://voe.sx/e/abc",
            download_links=None,
        )
        streams = convert_search_results([result])
        assert streams[0].title == "Iron Man"

    def test_size_from_link_dict(self) -> None:
        result = _make_result(
            download_links=[{"url": "https://voe.sx/e/abc", "size": "1.5 GB"}],
        )
        streams = convert_search_results([result])
        assert streams[0].size == "1.5 GB"

    def test_size_fallback_to_result_size(self) -> None:
        result = _make_result(
            size="2.3 GB",
            download_links=[{"url": "https://voe.sx/e/abc"}],
        )
        streams = convert_search_results([result])
        assert streams[0].size == "2.3 GB"

    def test_quality_and_language_set(self) -> None:
        result = _make_result(
            download_links=[{"url": "https://voe.sx/e/abc"}],
        )
        streams = convert_search_results([result])
        assert streams[0].quality == _MOCK_QUALITY
        assert not streams[0].quality_guessed
        assert streams[0].language == _MOCK_LANGUAGE

    @pytest.mark.parametrize(
        "links", [[{"url": "https://voe.sx/e/abc", "quality": "HD"}], None]
    )
    def test_guessed_quality_marked(
        self, _mock_parsers: tuple, links: list[dict[str, str]] | None
    ) -> None:
        mock_q, _mock_l = _mock_parsers
        mock_q.return_value = ParsedQuality(StreamQuality.HD_720P, guessed=True)
        result = _make_result(download_links=links)
        streams = convert_search_results([result])
        assert streams[0].quality == StreamQuality.HD_720P
        assert streams[0].quality_guessed

    def test_parse_quality_called_with_correct_args(
        self,
        _mock_parsers: tuple,
    ) -> None:
        mock_q, _mock_l = _mock_parsers
        result = _make_result(
            release_name="Movie.720p",
            metadata={"quality": "HD"},
            download_links=[{"url": "https://voe.sx/e/abc", "quality": "720p"}],
        )
        convert_search_results([result])
        mock_q.assert_called_once_with(
            release_name="Movie.720p",
            quality_badge="HD",
            link_quality="720p",
        )

    def test_parse_language_called_with_correct_args(
        self,
        _mock_parsers: tuple,
    ) -> None:
        _mock_q, mock_l = _mock_parsers
        result = _make_result(
            release_name="Movie.German",
            download_links=[{"url": "https://voe.sx/e/abc", "language": "de"}],
        )
        convert_search_results([result])
        mock_l.assert_called_once_with(
            release_name="Movie.German",
            link_language="de",
            plugin_default_language=None,
        )

    def test_result_with_empty_download_links_falls_back(self) -> None:
        result = _make_result(
            download_link="https://fallback.com/dl",
            download_links=[],
        )
        streams = convert_search_results([result])
        # Empty list is falsy, so falls back to download_link
        assert len(streams) == 1
        assert streams[0].url == "https://fallback.com/dl"

    def test_ranked_stream_is_frozen(self) -> None:
        result = _make_result(
            download_links=[{"url": "https://voe.sx/e/abc"}],
        )
        streams = convert_search_results([result])
        with pytest.raises(AttributeError):
            streams[0].url = "other"  # type: ignore[misc]

    def test_plugin_default_language_passed_from_mapping(
        self,
        _mock_parsers: tuple,
    ) -> None:
        _mock_q, mock_l = _mock_parsers
        result = _make_result(
            metadata={"source_plugin": "hdfilme"},
            download_links=[{"url": "https://voe.sx/e/abc"}],
        )
        convert_search_results([result], plugin_languages={"hdfilme": "de"})
        mock_l.assert_called_once_with(
            release_name=None,
            link_language=None,
            plugin_default_language="de",
        )

    def test_plugin_not_in_languages_map_gets_none(
        self,
        _mock_parsers: tuple,
    ) -> None:
        _mock_q, mock_l = _mock_parsers
        result = _make_result(
            metadata={"source_plugin": "unknown_plugin"},
            download_links=[{"url": "https://voe.sx/e/abc"}],
        )
        convert_search_results([result], plugin_languages={"hdfilme": "de"})
        mock_l.assert_called_once_with(
            release_name=None,
            link_language=None,
            plugin_default_language=None,
        )

    def test_plugin_default_language_for_single_download_link(
        self,
        _mock_parsers: tuple,
    ) -> None:
        _mock_q, mock_l = _mock_parsers
        result = _make_result(
            download_link="https://streamtape.com/v/abc",
            download_links=None,
            metadata={"source_plugin": "kinoger"},
        )
        convert_search_results([result], plugin_languages={"kinoger": "de"})
        mock_l.assert_called_once_with(
            release_name=None,
            link_language=None,
            plugin_default_language="de",
        )


class TestExtractHoster:
    def test_voe(self) -> None:
        assert _extract_hoster("https://voe.sx/e/abc") == "voe"

    def test_filemoon(self) -> None:
        assert _extract_hoster("https://filemoon.sx/e/abc") == "filemoon"

    def test_streamtape(self) -> None:
        assert _extract_hoster("https://streamtape.com/v/abc") == "streamtape"

    def test_doodstream(self) -> None:
        assert _extract_hoster("https://doodstream.com/d/abc") == "doodstream"

    def test_empty_url(self) -> None:
        assert _extract_hoster("") == "unknown"

    def test_invalid_url(self) -> None:
        assert _extract_hoster("not-a-url") == "unknown"

    def test_url_without_scheme(self) -> None:
        # urlparse without scheme puts everything in path
        assert _extract_hoster("voe.sx/e/abc") == "unknown"


class TestNormalizeHosterName:
    def test_simple_lowercase(self) -> None:
        assert _normalize_hoster_name("VOE") == "voe"

    def test_strips_quality_suffix(self) -> None:
        assert _normalize_hoster_name("VOE (HD)") == "voe"

    def test_strips_resolution_suffix(self) -> None:
        assert _normalize_hoster_name("Filemoon (720p)") == "filemoon"

    def test_already_lowercase(self) -> None:
        assert _normalize_hoster_name("streamtape") == "streamtape"

    def test_supervideo(self) -> None:
        assert _normalize_hoster_name("SuperVideo") == "supervideo"

    def test_doodstream(self) -> None:
        assert _normalize_hoster_name("DoodStream") == "doodstream"

    def test_strips_colon_suffix(self) -> None:
        assert _normalize_hoster_name("Filemoon: HD") == "filemoon"

    def test_strips_colon_suffix_with_quality(self) -> None:
        assert _normalize_hoster_name("VOE: 720p") == "voe"

    def test_strips_colon_suffix_with_release_name(self) -> None:
        assert (
            _normalize_hoster_name("Streamtape: MOVIE.2024.GERMAN.720P") == "streamtape"
        )

    def test_empty_string(self) -> None:
        assert _normalize_hoster_name("") == ""

    @pytest.mark.parametrize(
        ("label", "expected"),
        [
            ("voe.sx", "voe"),
            ("www.Vinovo.to", "vinovo"),
            ("Streamtape.com", "streamtape"),
        ],
    )
    def test_domain_label_becomes_second_level_name(
        self, label: str, expected: str
    ) -> None:
        assert _normalize_hoster_name(label) == expected


class TestHosterNaming:
    """The hoster name is the dedup key, the ranking key and the label."""

    def test_placeholder_label_falls_back_to_url_domain(self) -> None:
        result = _make_result(
            download_links=[{"hoster": "unknown", "link": "https://voe.sx/e/abc"}],
        )
        assert convert_search_results([result])[0].hoster == "voe"

    def test_canonical_name_for_label_alias(self) -> None:
        result = _make_result(
            download_links=[{"hoster": "Dood", "link": "https://d0000d.com/e/abc"}],
        )
        streams = convert_search_results(
            [result], canonical_hoster={"dood": "doodstream"}.get
        )
        assert streams[0].hoster == "doodstream"

    def test_canonical_name_for_url_domain(self) -> None:
        result = _make_result(
            download_links=[{"hoster": "Mirror 2", "link": "https://d0000d.com/e/a"}],
        )
        streams = convert_search_results(
            [result], canonical_hoster={"d0000d": "doodstream"}.get
        )
        assert streams[0].hoster == "doodstream"

    def test_canonical_name_for_url_host(self) -> None:
        """kinoger.pw is a Vidara player; kinoger.ru shares its name only."""
        result = _make_result(
            download_links=[
                {"hoster": "kinoger", "link": "https://kinoger.pw/e/5wCjBALU9QDHF"}
            ],
        )
        streams = convert_search_results(
            [result], canonical_hoster={"kinoger.pw": "strmup"}.get
        )
        assert streams[0].hoster == "strmup"

    def test_known_label_wins_over_redirector_domain(self) -> None:
        # s.to links are redirects: the label names the hoster behind them
        result = _make_result(
            download_links=[{"hoster": "VOE", "link": "https://s.to/redirect/123"}],
        )
        streams = convert_search_results(
            [result], canonical_hoster={"voe": "voe", "s": "serienstream"}.get
        )
        assert streams[0].hoster == "voe"

    def test_label_kept_when_nothing_is_known(self) -> None:
        result = _make_result(
            download_links=[
                {"hoster": "Vidoza (HD)", "link": "https://mirror.example/e/abc"}
            ],
        )
        streams = convert_search_results([result], canonical_hoster={}.get)
        assert streams[0].hoster == "vidoza"

    def test_single_download_link_uses_canonical_domain(self) -> None:
        result = _make_result(download_link="https://d0000d.com/e/abc")
        streams = convert_search_results(
            [result], canonical_hoster={"d0000d": "doodstream"}.get
        )
        assert streams[0].hoster == "doodstream"


class TestLinkKeyCompatibility:
    """Test that download_links with 'link' key (plugin convention) are read."""

    def test_link_key_used(self) -> None:
        result = _make_result(
            download_links=[
                {"hoster": "VOE", "link": "https://voe.sx/e/abc123"},
            ],
        )
        streams = convert_search_results([result])
        assert len(streams) == 1
        assert streams[0].url == "https://voe.sx/e/abc123"
        assert streams[0].hoster == "voe"

    def test_url_key_still_works(self) -> None:
        result = _make_result(
            download_links=[
                {"hoster": "voe", "url": "https://voe.sx/e/abc123"},
            ],
        )
        streams = convert_search_results([result])
        assert len(streams) == 1
        assert streams[0].url == "https://voe.sx/e/abc123"

    def test_link_key_takes_precedence_over_url(self) -> None:
        result = _make_result(
            download_links=[
                {
                    "link": "https://voe.sx/e/correct",
                    "url": "https://voe.sx/e/wrong",
                },
            ],
        )
        streams = convert_search_results([result])
        assert streams[0].url == "https://voe.sx/e/correct"

    def test_multiple_links_with_link_key(self) -> None:
        result = _make_result(
            download_links=[
                {"hoster": "VOE (HD)", "link": "https://voe.sx/e/abc"},
                {"hoster": "Filemoon (720p)", "link": "https://filemoon.sx/e/def"},
            ],
        )
        streams = convert_search_results([result])
        assert len(streams) == 2
        assert streams[0].hoster == "voe"
        assert streams[1].hoster == "filemoon"

    def test_url_whitespace_stripped(self) -> None:
        result = _make_result(
            download_links=[
                {"hoster": "Streamtape", "link": "https://streamtape.com/v/abc\n"},
            ],
        )
        streams = convert_search_results([result])
        assert len(streams) == 1
        assert streams[0].url == "https://streamtape.com/v/abc"

    def test_empty_link_skipped(self) -> None:
        result = _make_result(
            download_links=[
                {"hoster": "VOE", "link": ""},
                {"hoster": "Filemoon", "link": "https://filemoon.sx/e/abc"},
            ],
        )
        streams = convert_search_results([result])
        assert len(streams) == 1
        assert streams[0].hoster == "filemoon"


class TestAudioLayout:
    """The 5.1 label uses the distinct ``audio_layout`` key."""

    def test_link_audio_layout_is_kept(self) -> None:
        result = _make_result(
            download_links=[
                {
                    "hoster": "multiup",
                    "link": "https://multiup.io/download/x/movie.mkv",
                    "audio_layout": "5.1",
                }
            ]
        )
        streams = convert_search_results([result])
        assert streams[0].audio == "5.1"

    def test_metadata_audio_layout_is_kept(self) -> None:
        result = _make_result(
            download_link="https://multiup.io/download/x/movie.mkv",
            download_links=None,
            metadata={"audio_layout": "5.1"},
        )
        streams = convert_search_results([result])
        assert streams[0].audio == "5.1"

    def test_existing_audio_metadata_is_not_a_layout(self) -> None:
        result = _make_result(
            download_links=[
                {
                    "hoster": "multiup",
                    "link": "https://multiup.io/download/x/movie.mkv",
                }
            ],
            metadata={"audio": "AC3"},
        )
        streams = convert_search_results([result])
        assert streams[0].audio is None


_GERMAN = StreamLanguage(code="de", label="German Dub", is_dubbed=True)
_GERMAN_SUB = StreamLanguage(code="de-sub", label="German Sub", is_dubbed=False)
_ENGLISH = StreamLanguage(code="en", label="English Dub", is_dubbed=True)
_UNKNOWN_LANGUAGE = StreamLanguage(
    code="unknown", label="Sprache unbekannt", is_dubbed=False
)


def _ranked(
    url: str = "https://strmup.to/abc", language: StreamLanguage | None = None
) -> RankedStream:
    return RankedStream(url=url, hoster="strmup", language=language)


class TestShareLinkLanguages:
    """One URL is one file: its named language fills the unnamed copies."""

    def test_unnamed_links_take_the_named_language_of_their_url(self) -> None:
        streams = [
            _ranked(language=_GERMAN),
            _ranked(language=_UNKNOWN_LANGUAGE),
            _ranked(),
        ]
        shared = _share_link_languages(streams)
        assert [s.language for s in shared] == [_GERMAN, _GERMAN, _GERMAN]

    def test_named_language_is_never_replaced(self) -> None:
        streams = [_ranked(language=_GERMAN), _ranked(language=_ENGLISH)]
        shared = _share_link_languages(streams)
        assert [s.language for s in shared] == [_GERMAN, _ENGLISH]

    def test_conflicting_languages_keep_the_unnamed_copy_unnamed(self) -> None:
        streams = [
            _ranked(language=_GERMAN),
            _ranked(language=_ENGLISH),
            _ranked(language=_UNKNOWN_LANGUAGE),
        ]
        shared = _share_link_languages(streams)
        assert shared[2].language == _UNKNOWN_LANGUAGE

    def test_dub_names_the_shared_language_before_a_sub(self) -> None:
        streams = [
            _ranked(language=_GERMAN_SUB),
            _ranked(language=_GERMAN),
            _ranked(language=_UNKNOWN_LANGUAGE),
        ]
        shared = _share_link_languages(streams)
        assert shared[2].language == _GERMAN

    def test_another_url_is_untouched(self) -> None:
        streams = [
            _ranked("https://strmup.to/abc", _GERMAN),
            _ranked("https://strmup.to/xyz", _UNKNOWN_LANGUAGE),
        ]
        shared = _share_link_languages(streams)
        assert shared[1].language == _UNKNOWN_LANGUAGE

    def test_conversion_shares_languages_between_links(self, _mock_parsers) -> None:
        _, mock_language = _mock_parsers
        mock_language.side_effect = lambda *, link_language, **_: (
            _GERMAN if link_language == "German Dub" else _UNKNOWN_LANGUAGE
        )
        result = _make_result(
            download_links=[
                {"url": "https://strmup.to/abc", "language": "German Dub"},
                {"url": "https://strmup.to/abc", "language": "unknown"},
            ]
        )
        streams = convert_search_results([result])
        assert [s.language for s in streams] == [_GERMAN, _GERMAN]
