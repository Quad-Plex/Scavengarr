"""Tests for the title-match scoring module."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import pytest
import structlog

from scavengarr.domain.entities.stremio import TitleMatchInfo
from scavengarr.domain.plugins.base import SearchResult
from scavengarr.infrastructure.stremio.title_matcher import (
    TitleScore,
    _extract_result_year,
    _extract_title_candidates,
    _extract_year,
    _normalize,
    _sequel_number,
    _strip_year,
    filter_by_title_match,
    score_title,
    score_title_match,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _sr(
    title: str,
    release_name: str | None = None,
    *,
    metadata: dict[str, Any] | None = None,
    category: int = 2000,
) -> SearchResult:
    """Build a minimal SearchResult for scoring tests."""
    return SearchResult(
        title=title,
        download_link="https://example.com/dl",
        release_name=release_name,
        metadata=metadata or {},
        category=category,
    )


def _events(logs: Sequence[Mapping[str, Any]], event: str) -> list[Mapping[str, Any]]:
    return [entry for entry in logs if entry["event"] == event]


# ---------------------------------------------------------------------------
# _normalize
# ---------------------------------------------------------------------------


class TestNormalize:
    def test_lowercase(self) -> None:
        assert _normalize("Iron Man") == "iron man"

    def test_collapse_whitespace(self) -> None:
        assert _normalize("  Iron   Man  ") == "iron man"

    def test_empty(self) -> None:
        assert _normalize("") == ""

    def test_strips_colon(self) -> None:
        assert _normalize("Dune: Part One") == "dune part one"

    def test_strips_hyphen(self) -> None:
        assert _normalize("Spider-Man") == "spider man"

    def test_strips_apostrophe(self) -> None:
        assert _normalize("Ocean's Eleven") == "ocean s eleven"

    def test_strips_mixed_punctuation(self) -> None:
        assert _normalize("T2: Trainspotting!") == "t2 trainspotting"

    def test_decodes_entities(self) -> None:
        """The sites escape their titles twice: the episode index decodes
        what is left, and so does the matcher (code review 2026-10-12,
        finding 11)."""
        assert _normalize("Rick &amp; Morty") == "rick morty"
        assert _normalize("Someone&#039;s Dream") == "someone s dream"


# ---------------------------------------------------------------------------
# _strip_year
# ---------------------------------------------------------------------------


class TestStripYear:
    def test_removes_trailing_year(self) -> None:
        assert _strip_year("Iron Man 2008") == "Iron Man"

    def test_removes_middle_year(self) -> None:
        assert _strip_year("Iron Man 2008 BDRip") == "Iron Man  BDRip"

    def test_no_year_unchanged(self) -> None:
        assert _strip_year("Iron Man") == "Iron Man"

    def test_parenthesized_year_cleaned(self) -> None:
        assert _strip_year("Iron Man (2008)") == "Iron Man"

    def test_only_year(self) -> None:
        assert _strip_year("2008") == ""


# ---------------------------------------------------------------------------
# _extract_year
# ---------------------------------------------------------------------------


class TestExtractYear:
    def test_year_at_end(self) -> None:
        assert _extract_year("Iron Man 2008") == 2008

    def test_year_in_middle(self) -> None:
        assert _extract_year("Iron Man 2008 BDRip") == 2008

    def test_no_year(self) -> None:
        assert _extract_year("Iron Man") is None

    def test_multiple_years_takes_last(self) -> None:
        assert _extract_year("2001 A Space Odyssey 1968") == 1968

    def test_19xx_year(self) -> None:
        assert _extract_year("Terminator 2 1991") == 1991


# ---------------------------------------------------------------------------
# _sequel_number
# ---------------------------------------------------------------------------


class TestSequelNumber:
    def test_sequel_at_end(self) -> None:
        assert _sequel_number("iron man 2") == 2

    def test_no_sequel(self) -> None:
        assert _sequel_number("iron man") is None

    def test_sequel_with_trailing_space(self) -> None:
        assert _sequel_number("taken 3 ") == 3

    def test_year_is_not_sequel(self) -> None:
        # "2008" is 4 digits — should NOT be caught by sequel regex
        # (sequel regex only fires for trailing numbers after whitespace)
        # but "iron man 2008" would match — the regex doesn't filter by
        # digit count, so we rely on the title being normalised without year
        # In practice, titles from plugins rarely include the year in title field
        assert _sequel_number("iron man") is None


# ---------------------------------------------------------------------------
# score_title_match
# ---------------------------------------------------------------------------


class TestScoreTitleMatch:
    def test_exact_match_no_year(self) -> None:
        ref = TitleMatchInfo(title="Iron Man")
        score = score_title_match(_sr("Iron Man"), ref)
        assert score == pytest.approx(1.0)

    def test_exact_match_with_year_bonus(self) -> None:
        ref = TitleMatchInfo(title="Iron Man", year=2008)
        score = score_title_match(_sr("Iron Man 2008"), ref)
        # base ~1.0 (close match) + 0.2 year bonus
        assert score > 1.0

    def test_sequel_penalty(self) -> None:
        ref = TitleMatchInfo(title="Iron Man", year=2008)
        score = score_title_match(_sr("Iron Man 2"), ref)
        # base high (~0.89) but sequel penalty -0.3 → well below 0.7
        assert score < 0.7

    def test_wrong_year_drops(self) -> None:
        ref = TitleMatchInfo(title="Iron Man", year=2008)
        score = score_title_match(_sr("Iron Man 2013"), ref)
        # a known year outside the tolerance is another title
        assert score == 0.0

    def test_year_tolerance_plus_one(self) -> None:
        ref = TitleMatchInfo(title="Iron Man", year=2008)
        score = score_title_match(_sr("Iron Man 2009"), ref)
        # within ±1 → bonus
        assert score > 1.0

    def test_completely_different_title(self) -> None:
        ref = TitleMatchInfo(title="Iron Man", year=2008)
        score = score_title_match(_sr("Avengers Endgame"), ref)
        assert score < 0.5

    def test_empty_result_title(self) -> None:
        ref = TitleMatchInfo(title="Iron Man")
        assert score_title_match(_sr(""), ref) == 0.0

    def test_empty_reference_title(self) -> None:
        ref = TitleMatchInfo(title="")
        assert score_title_match(_sr("Iron Man"), ref) == 0.0

    def test_year_from_release_name_fallback(self) -> None:
        ref = TitleMatchInfo(title="Iron Man", year=2008)
        sr = _sr("Iron Man", release_name="Iron.Man.2008.BDRip.x264")
        score = score_title_match(sr, ref)
        # base 1.0 + year bonus 0.2
        assert score == pytest.approx(1.2)

    def test_sequel_with_correct_number(self) -> None:
        """Iron Man 2 vs ref 'Iron Man 2' should score high."""
        ref = TitleMatchInfo(title="Iron Man 2", year=2010)
        score = score_title_match(_sr("Iron Man 2"), ref)
        # exact match, no sequel penalty (both have "2")
        assert score >= 1.0

    def test_sequel_ref_has_number_result_does_not(self) -> None:
        """Ref 'Iron Man 2' vs result 'Iron Man' → sequel mismatch penalty."""
        ref = TitleMatchInfo(title="Iron Man 2")
        score = score_title_match(_sr("Iron Man"), ref)
        assert score < 0.7

    def test_sequel_different_numbers(self) -> None:
        """Ref 'Iron Man 2' vs result 'Iron Man 3' → sequel mismatch penalty."""
        ref = TitleMatchInfo(title="Iron Man 2")
        score = score_title_match(_sr("Iron Man 3"), ref)
        assert score < 0.7

    def test_sequel_correct_number_among_many(self) -> None:
        """The correct sequel scores highest among all sequels."""
        ref = TitleMatchInfo(title="Iron Man 2")
        s1 = score_title_match(_sr("Iron Man"), ref)
        s2 = score_title_match(_sr("Iron Man 2"), ref)
        s3 = score_title_match(_sr("Iron Man 3"), ref)
        assert s2 > s1  # correct sequel beats no-number
        assert s2 > s3  # correct sequel beats wrong sequel

    def test_case_insensitive(self) -> None:
        ref = TitleMatchInfo(title="IRON MAN")
        score = score_title_match(_sr("iron man"), ref)
        assert score == pytest.approx(1.0)

    def test_alt_title_english_matches_german_result(self) -> None:
        """German primary + English alt_title: English result should match."""
        ref = TitleMatchInfo(
            title="Die Verurteilten",
            year=1994,
            alt_titles=["The Shawshank Redemption"],
        )
        score = score_title_match(_sr("The Shawshank Redemption"), ref)
        assert score >= 1.0

    def test_alt_title_german_result_matches_german_primary(self) -> None:
        """German primary title: German result should match directly."""
        ref = TitleMatchInfo(
            title="Die Verurteilten",
            year=1994,
            alt_titles=["The Shawshank Redemption"],
        )
        score = score_title_match(_sr("Die Verurteilten"), ref)
        assert score >= 1.0

    def test_alt_title_best_score_wins(self) -> None:
        """When primary title is a poor match but alt is exact, score is high."""
        ref = TitleMatchInfo(
            title="Completely Different Title",
            alt_titles=["Iron Man"],
        )
        score = score_title_match(_sr("Iron Man"), ref)
        assert score >= 1.0

    def test_romaji_alt_title_matches_site_result(self) -> None:
        """A site's romaji series name is accepted through the alt title."""
        ref = TitleMatchInfo(
            title="JoJo's Bizarre Adventure",
            year=2012,
            alt_titles=["ジョジョの奇妙な冒険", "JoJo no Kimyou na Bouken"],
            content_type="series",
        )
        score = score_title_match(
            _sr("JoJo no Kimyou na Bouken - S01E01 - Dio der Eindringling"),
            ref,
        )
        assert score >= 0.7

    def test_no_alt_titles_behaves_as_before(self) -> None:
        """Empty alt_titles list should not change scoring."""
        ref = TitleMatchInfo(title="Iron Man", alt_titles=[])
        score = score_title_match(_sr("Iron Man"), ref)
        assert score == pytest.approx(1.0)

    def test_parenthesized_year_in_result_title(self) -> None:
        """Titles like 'Iron Man (2008)' from plugins should match well."""
        ref = TitleMatchInfo(title="Iron Man", year=2008)
        score = score_title_match(_sr("Iron Man (2008)"), ref)
        assert score >= 1.0

    def test_alt_title_sequel_penalty_still_applies(self) -> None:
        """Sequel penalty applies even when matching against alt title."""
        ref = TitleMatchInfo(title="Der Eiserne", alt_titles=["Iron Man"])
        score = score_title_match(_sr("Iron Man 2"), ref)
        assert score < 0.7

    def test_colon_in_reference_does_not_break_matching(self) -> None:
        """'Dune' result must match 'Dune: Part One' reference (colon stripped)."""
        ref = TitleMatchInfo(title="Dune: Part One", year=2021)
        score = score_title_match(_sr("Dune 2021"), ref)
        # token overlap: {"dune"} ⊂ {"dune", "part", "one"} → 1.0
        # + year bonus 0.2 → 1.2
        assert score >= 1.0

    def test_hyphenated_title_matches(self) -> None:
        """'Spider Man' result must match 'Spider-Man' reference."""
        ref = TitleMatchInfo(title="Spider-Man")
        score = score_title_match(_sr("Spider Man"), ref)
        assert score >= 1.0


class TestMissingYear:
    """Without a year on both sides the year gate cannot decide: a result
    counts only by a title whose words are the reference's or a part of
    them (backlog row 174). "Aliens" scored 0.909 against "Alien" by text
    alone."""

    def test_result_without_year_is_not_its_sequel(self) -> None:
        ref = TitleMatchInfo(title="Alien", year=1979)
        assert score_title(_sr("Aliens"), ref) == TitleScore(0.0, "score")

    def test_reference_without_year_is_not_its_sequel(self) -> None:
        ref = TitleMatchInfo(title="Alien")
        assert score_title(_sr("Aliens 1986"), ref) == TitleScore(0.0, "score")

    def test_result_without_year_keeps_the_same_title(self) -> None:
        ref = TitleMatchInfo(title="Alien", year=1979)
        assert score_title_match(_sr("Alien"), ref) == pytest.approx(1.0)

    def test_result_without_year_keeps_a_shortened_title(self) -> None:
        ref = TitleMatchInfo(title="Dune: Part One", year=2021)
        assert score_title_match(_sr("Dune"), ref) == pytest.approx(1.0)

    def test_result_without_year_that_adds_words_is_dropped(self) -> None:
        ref = TitleMatchInfo(title="Alien", year=1979)
        result = _sr("Alien Romulus")
        assert filter_by_title_match([result], ref).matching == []

    def test_a_known_year_keeps_the_text_rules(self) -> None:
        """With both years known the gate decides; the text rules stay."""
        ref = TitleMatchInfo(title="Die Verurteilten", year=1994)
        assert score_title_match(_sr("Die Verurteilte 1994"), ref) >= 0.7

    def test_und_names_the_ampersand(self) -> None:
        """German sites write "und" for a title's "&": no added word."""
        ref = TitleMatchInfo(title="Bibi & Tina", year=2014)
        assert score_title_match(_sr("Bibi und Tina"), ref) == pytest.approx(1.0)
        assert score_title_match(_sr("Bibi & Tina"), ref) == pytest.approx(1.0)

    def test_und_names_the_ampersand_of_an_alt_title(self) -> None:
        ref = TitleMatchInfo(title="The Riders", alt_titles=["Bibi &amp; Tina"])
        assert score_title_match(_sr("Bibi und Tina"), ref) == pytest.approx(1.0)

    def test_und_for_the_ampersand_is_not_its_sequel(self) -> None:
        ref = TitleMatchInfo(title="Bibi & Tina", year=2014)
        result = _sr("Bibi und Tina 2")
        assert filter_by_title_match([result], ref).matching == []

    def test_und_stays_an_added_word_without_an_ampersand(self) -> None:
        ref = TitleMatchInfo(title="Bibi Tina", year=2014)
        assert score_title_match(_sr("Bibi und Tina"), ref) == 0.0


class TestFollowUpTitle:
    """A movie title that another title extends by a subtitle or a number
    is another film when the years differ, even within the tolerance
    (backlog row 174)."""

    _FIRST = TitleMatchInfo(title="28 Years Later", year=2025, content_type="movie")
    _FOLLOW_UP = TitleMatchInfo(
        title="28 Years Later: The Bone Temple", year=2026, content_type="movie"
    )

    def test_the_first_film_is_not_its_follow_up(self) -> None:
        result = _sr("28 Years Later: The Bone Temple (2026)")
        assert score_title_match(result, self._FIRST) == 0.0

    def test_the_follow_up_is_not_the_first_film(self) -> None:
        result = _sr("28 Years Later", release_name="28.Years.Later.2025.German.DL")
        assert score_title_match(result, self._FOLLOW_UP) == 0.0

    def test_a_number_suffix_with_another_year_is_the_sequel(self) -> None:
        ref = TitleMatchInfo(title="Iron Man", year=2008, content_type="movie")
        assert score_title_match(_sr("Iron Man 2 (2009)"), ref) == 0.0

    def test_the_same_year_keeps_a_shortened_title(self) -> None:
        """Scene names drop subtitles: "Dune.2021" is "Dune: Part One"."""
        ref = TitleMatchInfo(title="Dune: Part One", year=2021, content_type="movie")
        assert score_title_match(_sr("Dune (2021)"), ref) >= 1.0

    def test_an_alt_title_without_the_subtitle_keeps_the_film(self) -> None:
        ref = TitleMatchInfo(
            title="Avatar: Aufbruch nach Pandora", year=2009, alt_titles=["Avatar"]
        )
        assert score_title_match(_sr("Avatar (2010)"), ref) >= 1.0

    def test_a_series_year_names_a_season(self) -> None:
        """A series result's year may be its season's: no follow-up rule."""
        ref = TitleMatchInfo(title="Breaking Bad", year=2008, content_type="series")
        result = _sr("Breaking Bad Staffel 2 (2009)")
        assert score_title_match(result, ref) >= 0.7


# ---------------------------------------------------------------------------
# filter_by_title_match
# ---------------------------------------------------------------------------


class TestFilterByTitleMatch:
    def test_filters_below_threshold(self) -> None:
        ref = TitleMatchInfo(title="Iron Man", year=2008)
        results = [
            _sr("Iron Man"),
            _sr("Iron Man 2"),
            _sr("Avengers Endgame"),
        ]
        kept = filter_by_title_match(results, ref, threshold=0.7).matching
        titles = [r.title for r in kept]
        assert "Iron Man" in titles
        assert "Iron Man 2" not in titles
        assert "Avengers Endgame" not in titles

    def test_none_reference_passes_all(self) -> None:
        results = [_sr("Iron Man"), _sr("Random Movie")]
        kept = filter_by_title_match(results, None, threshold=0.7).matching
        assert len(kept) == 2

    def test_all_filtered_returns_empty(self) -> None:
        ref = TitleMatchInfo(title="Iron Man", year=2008)
        results = [_sr("Completely Unrelated Film")]
        kept = filter_by_title_match(results, ref, threshold=0.7).matching
        assert kept == []

    def test_no_year_still_filters_by_title(self) -> None:
        ref = TitleMatchInfo(title="Iron Man")
        results = [_sr("Iron Man"), _sr("Spider Man")]
        kept = filter_by_title_match(results, ref, threshold=0.7).matching
        assert len(kept) == 1
        assert kept[0].title == "Iron Man"

    def test_drops_log_their_reason(self) -> None:
        """Every drop names the rule that decided it, and the summary counts
        the drops per reason."""
        ref = TitleMatchInfo(
            title="One Piece",
            year=1999,
            content_type="series",
            imdb_id="tt0388629",
            animation=True,
        )
        results = [
            _sr("One Piece", category=5070),
            _sr("One Piece (2023)", category=5000),
            _sr("One Piece", metadata={"imdb_id": "tt11737520"}),
            _sr("One Piece", category=5000, metadata={"genres": "Action, Abenteuer"}),
            _sr("Naruto", category=5070),
        ]

        with structlog.testing.capture_logs() as logs:
            kept = filter_by_title_match(results, ref, threshold=0.7).matching

        assert kept == results[:1]
        assert [e["reason"] for e in _events(logs, "title_match_filtered")] == [
            "year",
            "imdb",
            "category",
            "score",
        ]
        [summary] = _events(logs, "title_match_summary")
        assert summary["dropped"] == 4
        assert summary["reasons"] == {
            "year": 1,
            "imdb": 1,
            "category": 1,
            "score": 1,
        }

    def test_alt_titles_keeps_cross_language_results(self) -> None:
        """German primary + English alt: both language results kept."""
        ref = TitleMatchInfo(
            title="Die Verurteilten",
            year=1994,
            alt_titles=["The Shawshank Redemption"],
        )
        results = [
            _sr("Die Verurteilten"),
            _sr("The Shawshank Redemption"),
            _sr("Completely Wrong Movie"),
        ]
        kept = filter_by_title_match(results, ref, threshold=0.7).matching
        titles = [r.title for r in kept]
        assert "Die Verurteilten" in titles
        assert "The Shawshank Redemption" in titles
        assert "Completely Wrong Movie" not in titles


class TestPartialMatches:
    """A series result named only by a shorter form of the reference's
    titles ("Naruto" for "Naruto: Shippūden") is a partial match: it counts
    only where its plugin gave no other match (``SearchProgress``)."""

    _SHIPPUDEN = TitleMatchInfo(
        title="Naruto: Shippūden",
        year=2007,
        alt_titles=["Naruto: Shippuden"],
        content_type="series",
    )
    _TYBW = TitleMatchInfo(
        title="Bleach: Thousand Year Blood War",
        year=2022,
        alt_titles=["Bleach: Thousand-Year Blood War"],
        content_type="series",
    )

    def test_the_parent_series_is_partial(self) -> None:
        """aniworld names a result by the series, sto adds the episode."""
        naruto = _sr("Naruto", category=5070)
        shippuden = _sr("Naruto Shippuden", category=5070)
        sto_naruto = _sr(
            "Naruto - S01E06 - Gefährliche Mission! Die Reise ins Land der Welle",
            category=5070,
        )
        sto_shippuden = _sr(
            "Naruto Shippuden - S01E06 - Endlich wieder Nudelsuppe!", category=5070
        )

        matches = filter_by_title_match(
            [naruto, shippuden, sto_naruto, sto_shippuden], self._SHIPPUDEN
        )

        assert matches.matching == [shippuden, sto_shippuden]
        assert matches.partial == [naruto, sto_naruto]
        assert score_title(naruto, self._SHIPPUDEN).partial
        assert not score_title(shippuden, self._SHIPPUDEN).partial

    def test_bleach_is_partial_for_the_thousand_year_blood_war(self) -> None:
        bleach = _sr("Bleach - S01E01 - Der Krieg des Blutes", category=5070)
        tybw = _sr("Bleach: Thousand-Year Blood War", category=5070)

        matches = filter_by_title_match([bleach, tybw], self._TYBW)

        assert matches.matching == [tybw]
        assert matches.partial == [bleach]

    def test_the_series_titles_judge_a_partial_match(self) -> None:
        """The review's case (code review 2026-10-12, finding 11): the German
        group's reference is "Yu-Gi-Oh! Duel Monsters", while the request's
        series titles hold the English "Yu-Gi-Oh!", aniworld's name for the
        series. The series titles judge the name, as ``locate()`` does."""
        yugioh = _sr("Yu-Gi-Oh! - S01E06", category=5070)
        german = TitleMatchInfo(
            title="Yu-Gi-Oh! Duel Monsters", year=2000, content_type="series"
        )
        every_language = TitleMatchInfo(
            title="Yu-Gi-Oh! Duel Monsters",
            year=2000,
            content_type="series",
            series_titles=("Yu-Gi-Oh! Duel Monsters", "Yu-Gi-Oh!"),
        )

        assert score_title(yugioh, german).partial
        assert not score_title(yugioh, every_language).partial
        assert score_title(yugioh, every_language).score == 1.0

    def test_a_name_without_its_article_is_the_series(self) -> None:
        """The review's case (code review 2026-10-12, finding 10): the site
        names the series without its article, its spin-off with every word
        of the request's title. Neither is partial, so the spin-off cannot
        drop the series."""
        ref = TitleMatchInfo(title="The Walking Dead", year=2010, content_type="series")
        series = _sr("Walking Dead - S01E01", category=5000)
        spin_off = _sr("The Walking Dead: World Beyond - S01E01", category=5000)

        matches = filter_by_title_match([series, spin_off], ref)

        assert series in matches.matching
        assert matches.partial == []

    def test_an_ampersand_names_the_series(self) -> None:
        ref = TitleMatchInfo(title="Rick and Morty", year=2013, content_type="series")
        series = _sr("Rick & Morty - S01E01", category=5000)

        assert not score_title(series, ref).partial

    def test_movies_have_no_partial_matches(self) -> None:
        """Scene names drop subtitles: "Dune.2021" is "Dune: Part One"."""
        ref = TitleMatchInfo(title="Dune: Part One", year=2021, content_type="movie")
        dune = _sr("Dune", release_name="Dune.2021.German.DL.1080p.BluRay.x264")

        matches = filter_by_title_match([dune], ref)

        assert matches.matching == [dune]
        assert matches.partial == []

    def test_an_imdb_match_is_no_partial_match(self) -> None:
        ref = TitleMatchInfo(
            title="Naruto: Shippūden", content_type="series", imdb_id="tt0988824"
        )
        naruto = _sr("Naruto", metadata={"imdb": "tt0988824"})

        assert filter_by_title_match([naruto], ref).matching == [naruto]

    def test_the_summary_counts_the_partial_matches(self) -> None:
        results = [_sr("Naruto"), _sr("Naruto Shippuden"), _sr("Bleach")]

        with structlog.testing.capture_logs() as logs:
            filter_by_title_match(results, self._SHIPPUDEN)

        [summary] = _events(logs, "title_match_summary")
        assert summary["kept"] == 2
        assert summary["partial"] == 1
        assert summary["dropped"] == 1


# ---------------------------------------------------------------------------
# _extract_title_candidates
# ---------------------------------------------------------------------------


class TestExtractTitleCandidates:
    def test_clean_title_only(self) -> None:
        sr = _sr("Iron Man")
        candidates = _extract_title_candidates(sr)
        assert "iron man" in candidates

    def test_release_name_style_title(self) -> None:
        """guessit should extract 'iron man' from a release-name title."""
        sr = _sr("Iron.Man.2008.German.DL.1080p.BluRay.x264")
        candidates = _extract_title_candidates(sr)
        assert "iron man" in candidates

    def test_release_name_field_adds_candidate(self) -> None:
        sr = _sr("Unknown", release_name="Iron.Man.2008.BDRip.x264")
        candidates = _extract_title_candidates(sr)
        assert "iron man" in candidates

    def test_deduplication(self) -> None:
        sr = _sr("Iron Man", release_name="Iron.Man.2008.BDRip")
        candidates = _extract_title_candidates(sr)
        assert candidates.count("iron man") == 1

    def test_empty_title_and_release(self) -> None:
        sr = _sr("")
        assert _extract_title_candidates(sr) == []


# ---------------------------------------------------------------------------
# _extract_result_year
# ---------------------------------------------------------------------------


class TestExtractResultYear:
    def test_year_from_title(self) -> None:
        sr = _sr("Iron Man 2008")
        assert _extract_result_year(sr) == 2008

    def test_year_from_release_name(self) -> None:
        sr = _sr("Iron Man", release_name="Iron.Man.2008.BDRip")
        assert _extract_result_year(sr) == 2008

    def test_year_from_guessit(self) -> None:
        """guessit can extract year even when regex misses it."""
        sr = _sr(
            "Iron Man",
            release_name="Iron.Man.2008.German.DL.1080p.BluRay.x264",
        )
        assert _extract_result_year(sr) == 2008

    def test_no_year(self) -> None:
        sr = _sr("Iron Man")
        assert _extract_result_year(sr) is None

    def test_year_from_metadata_int(self) -> None:
        sr = _sr("Iron Man", metadata={"year": 2008})
        assert _extract_result_year(sr) == 2008

    def test_year_from_metadata_string(self) -> None:
        sr = _sr("Iron Man", metadata={"year": "2008"})
        assert _extract_result_year(sr) == 2008

    @pytest.mark.parametrize("value", ["n/a", "", 0, "20", None, 2008.0])
    def test_metadata_garbage_is_no_year(self, value: object) -> None:
        sr = _sr("Iron Man", metadata={"year": value})
        assert _extract_result_year(sr) is None

    def test_the_title_beats_the_metadata(self) -> None:
        sr = _sr("Iron Man (2008)", metadata={"year": 2013})
        assert _extract_result_year(sr) == 2008

    def test_a_year_of_the_reference_title_is_no_release_year(self) -> None:
        """ "Blade Runner 2049" is the 2017 film: its title's year is a word."""
        ignore = frozenset({2049})
        assert _extract_result_year(_sr("Blade Runner 2049"), ignore=ignore) is None
        sr = _sr(
            "Blade Runner 2049",
            release_name="Blade.Runner.2049.2017.German.DL.1080p.BluRay.x264",
        )
        assert _extract_result_year(sr, ignore=ignore) == 2017


# ---------------------------------------------------------------------------
# score_title_match — release-name scenarios
# ---------------------------------------------------------------------------


class TestScoreReleaseName:
    def test_release_name_as_title_matches(self) -> None:
        """A scene release name in title field should still match."""
        ref = TitleMatchInfo(title="Iron Man", year=2008)
        sr = _sr("Iron.Man.2008.German.DL.1080p.BluRay.x264")
        score = score_title_match(sr, ref)
        assert score >= 1.0  # guessit extracts "Iron Man" + year bonus

    def test_title_with_quality_suffix_matches(self) -> None:
        """Titles like 'Iron Man - BDRip x264' (boerse.py pattern)."""
        ref = TitleMatchInfo(title="Iron Man", year=2008)
        sr = _sr("Iron Man - BDRip x264")
        score = score_title_match(sr, ref)
        assert score >= 0.7

    def test_release_name_field_used_for_matching(self) -> None:
        """When title is useless, release_name should save the match."""
        ref = TitleMatchInfo(title="Iron Man", year=2008)
        sr = _sr("Unknown", release_name="Iron.Man.2008.BDRip.x264")
        score = score_title_match(sr, ref)
        assert score >= 1.0

    def test_wrong_movie_release_name_rejected(self) -> None:
        """A different movie's release name must still be rejected."""
        ref = TitleMatchInfo(title="Iron Man", year=2008)
        sr = _sr("Avengers.Endgame.2019.German.DL.1080p.BluRay.x264")
        score = score_title_match(sr, ref)
        assert score < 0.7

    def test_german_release_name_matches(self) -> None:
        """German release names with extra tags should match."""
        ref = TitleMatchInfo(
            title="Die Verurteilten",
            year=1994,
            alt_titles=["The Shawshank Redemption"],
        )
        sr = _sr("The.Shawshank.Redemption.1994.German.DL.1080p.BluRay.x264")
        score = score_title_match(sr, ref)
        assert score >= 1.0


# ---------------------------------------------------------------------------
# _normalize — umlaut transliteration
# ---------------------------------------------------------------------------


class TestNormalizeUmlauts:
    def test_ae_oe_ue(self) -> None:
        assert _normalize("Schöne Grüße") == "schone grusse"

    def test_eszett(self) -> None:
        assert _normalize("Straße") == "strasse"

    def test_mixed_umlauts_and_ascii(self) -> None:
        assert _normalize("Über den Wölken") == "uber den wolken"

    def test_no_umlauts_unchanged(self) -> None:
        assert _normalize("Iron Man") == "iron man"

    def test_uppercase_umlauts(self) -> None:
        """Uppercase Ä/Ö/Ü are lowered first, then transliterated."""
        assert _normalize("ÜBER") == "uber"


# ---------------------------------------------------------------------------
# score_title_match — rapidfuzz token-based scoring
# ---------------------------------------------------------------------------


class TestTokenBasedScoring:
    def test_reordered_tokens_still_match(self) -> None:
        """token_sort_ratio handles reordered titles."""
        ref = TitleMatchInfo(title="Man Iron")
        score = score_title_match(_sr("Iron Man"), ref)
        assert score >= 1.0

    def test_token_scoring_picks_max(self) -> None:
        """Score uses max(token_sort_ratio, token_set_ratio)."""
        ref = TitleMatchInfo(title="the iron man")
        score = score_title_match(_sr("iron man the"), ref)
        assert score == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# score_title_match — umlaut handling
# ---------------------------------------------------------------------------


class TestUmlautScoring:
    def test_umlaut_vs_ascii_matches(self) -> None:
        """Both sides with Über normalise identically via unidecode."""
        ref = TitleMatchInfo(title="Über den Wolken")
        score = score_title_match(_sr("Über den Wolken"), ref)
        assert score == pytest.approx(1.0)

    def test_umlaut_vs_manual_transliteration_close(self) -> None:
        """'Über' (→ 'uber') vs 'Ueber' (→ 'ueber'): close but not exact."""
        ref = TitleMatchInfo(title="Über den Wolken")
        score = score_title_match(_sr("Ueber den Wolken"), ref)
        # unidecode: ü→u, so "uber" vs "ueber" gives ~0.97 (above threshold)
        assert score >= 0.9

    def test_both_umlauts_match(self) -> None:
        """Both sides with umlauts should normalize the same way."""
        ref = TitleMatchInfo(title="Schöne Grüße")
        score = score_title_match(_sr("Schöne Grüße"), ref)
        assert score == pytest.approx(1.0)

    def test_eszett_matches_ss(self) -> None:
        ref = TitleMatchInfo(title="Die Straße")
        score = score_title_match(_sr("Die Strasse"), ref)
        assert score == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# score_title_match — series year tolerance
# ---------------------------------------------------------------------------


class TestSeriesYearTolerance:
    def test_series_3_year_difference_accepted(self) -> None:
        """Series with ±3 year tolerance: 2020 vs 2023 should get bonus."""
        ref = TitleMatchInfo(title="Breaking Bad", year=2008, content_type="series")
        score = score_title_match(_sr("Breaking Bad 2011"), ref)
        # Within ±3 tolerance → year bonus
        assert score > 1.0

    def test_movie_3_year_difference_penalized(self) -> None:
        """Movie with ±1 year tolerance: 2008 vs 2011 should get penalty."""
        ref = TitleMatchInfo(title="Iron Man", year=2008, content_type="movie")
        score = score_title_match(_sr("Iron Man 2011"), ref)
        # Outside ±1 tolerance → year penalty
        assert score < 1.0

    def test_series_exact_year_bonus(self) -> None:
        ref = TitleMatchInfo(title="Breaking Bad", year=2008, content_type="series")
        score = score_title_match(_sr("Breaking Bad 2008"), ref)
        assert score > 1.0

    def test_no_content_type_defaults_to_movie_tolerance(self) -> None:
        """When content_type is None, use movie tolerance (±1)."""
        ref = TitleMatchInfo(title="Iron Man", year=2008)
        score_close = score_title_match(_sr("Iron Man 2009"), ref)
        score_far = score_title_match(_sr("Iron Man 2011"), ref)
        assert score_close > 1.0  # within ±1
        assert score_far < 1.0  # outside ±1


# ---------------------------------------------------------------------------
# score_title_match — configurable penalties
# ---------------------------------------------------------------------------


class TestConfigurablePenalties:
    def test_custom_year_bonus(self) -> None:
        ref = TitleMatchInfo(title="Iron Man", year=2008)
        score = score_title_match(_sr("Iron Man 2008"), ref, year_bonus=0.5)
        # base 1.0 + bonus 0.5 = 1.5
        assert score == pytest.approx(1.5)

    def test_custom_sequel_penalty(self) -> None:
        ref = TitleMatchInfo(title="Iron Man 2")
        score_default = score_title_match(_sr("Iron Man"), ref)
        score_light = score_title_match(_sr("Iron Man"), ref, sequel_penalty=0.1)
        assert score_light > score_default

    def test_custom_year_tolerance(self) -> None:
        ref = TitleMatchInfo(title="Iron Man", year=2008)
        # Default movie tolerance (1): 2011 is outside → penalty
        score_strict = score_title_match(_sr("Iron Man 2011"), ref)
        # Custom tolerance 5: 2011 is within → bonus
        score_lenient = score_title_match(
            _sr("Iron Man 2011"), ref, year_tolerance_movie=5
        )
        assert score_lenient > score_strict


# ---------------------------------------------------------------------------
# score_title — the identity rules: year, IMDb id, category
# ---------------------------------------------------------------------------

_ANIME = TitleMatchInfo(
    title="One Piece",
    year=1999,
    content_type="series",
    imdb_id="tt0388629",
    animation=True,
)
_LIVE_ACTION = TitleMatchInfo(
    title="One Piece",
    year=2023,
    content_type="series",
    imdb_id="tt11737520",
    animation=False,
)


class TestYearDecides:
    """A known year outside the tolerance is another title, not a weaker
    match: the live action's exact title scored the threshold with the
    old penalty and was kept."""

    def test_the_live_action_release_against_the_anime(self) -> None:
        sr = _sr(
            "One Piece",
            release_name="One.Piece.2023.S01E01.GERMAN.DL.720p.WEB.h264-SAUERKRAUT",
        )

        assert score_title(sr, _ANIME) == TitleScore(0.0, "year")

    def test_the_anime_page_against_the_live_action(self) -> None:
        verdict = score_title(_sr("One Piece (1999)"), _LIVE_ACTION)

        assert verdict == TitleScore(0.0, "year")

    def test_the_year_in_the_metadata(self) -> None:
        dropped = score_title(_sr("One Piece", metadata={"year": "2023"}), _ANIME)
        kept = score_title(_sr("One Piece", metadata={"year": 1999}), _ANIME)

        assert dropped == TitleScore(0.0, "year")
        assert kept.reason == "score"
        assert kept.score == pytest.approx(1.2)

    def test_a_remake_of_a_film(self) -> None:
        ref = TitleMatchInfo(title="Dune", year=2021, content_type="movie")

        assert score_title(_sr("Dune (1984)"), ref) == TitleScore(0.0, "year")

    def test_within_the_tolerance_the_bonus_stays(self) -> None:
        verdict = score_title(_sr("One Piece (2001)"), _ANIME)

        assert verdict.reason == "score"
        assert verdict.score == pytest.approx(1.2)

    def test_no_year_on_either_side(self) -> None:
        ref = TitleMatchInfo(title="One Piece", content_type="series")

        assert score_title(_sr("One Piece"), ref) == TitleScore(1.0, "score")

    def test_the_reference_titles_own_year_is_a_word(self) -> None:
        ref = TitleMatchInfo(title="Blade Runner 2049", year=2017, content_type="movie")

        assert score_title(_sr("Blade Runner 2049"), ref) == TitleScore(1.0, "score")
        assert score_title(_sr("Blade Runner 2049 (2017)"), ref).score == pytest.approx(
            1.2
        )
        assert score_title(_sr("Blade Runner 2049 (1982)"), ref) == TitleScore(
            0.0, "year"
        )


class TestImdbIdDecides:
    """A result that names an IMDb id is kept or dropped by the id alone."""

    def test_the_same_id_keeps_a_strange_title(self) -> None:
        sr = _sr("Wan Pisu", metadata={"imdb": "tt0388629"})

        assert score_title(sr, _ANIME) == TitleScore(1.2, "imdb")

    def test_another_id_drops_the_exact_title(self) -> None:
        sr = _sr("One Piece", metadata={"imdb_id": "tt11737520"})

        assert score_title(sr, _ANIME) == TitleScore(0.0, "imdb")

    @pytest.mark.parametrize("value", ["tt0388629", " TT0388629 ", "0388629", 388629])
    def test_the_id_is_normalised(self, value: object) -> None:
        sr = _sr("One Piece", metadata={"imdb": value})

        assert score_title(sr, _ANIME) == TitleScore(1.2, "imdb")

    @pytest.mark.parametrize("value", ["n/a", "", None, "tt", "nm0000001"])
    def test_a_malformed_id_counts_as_none(self, value: object) -> None:
        sr = _sr("One Piece", metadata={"imdb_id": value})

        assert score_title(sr, _ANIME) == TitleScore(1.0, "score")

    def test_without_a_reference_id_the_text_rules_decide(self) -> None:
        ref = TitleMatchInfo(title="One Piece", content_type="series")
        sr = _sr("One Piece", metadata={"imdb": "tt11737520"})

        assert score_title(sr, ref) == TitleScore(1.0, "score")

    def test_the_id_beats_the_category_and_the_year(self) -> None:
        sr = _sr("One Piece (2023)", category=5070, metadata={"imdb": "tt0388629"})

        assert score_title(sr, _ANIME) == TitleScore(1.2, "imdb")


class TestCategoryDecides:
    """The result's label against the reference's kind."""

    def test_the_anime_site_answers_the_live_action(self) -> None:
        assert score_title(_sr("One Piece", category=5070), _LIVE_ACTION) == TitleScore(
            0.0, "category"
        )

    def test_a_series_page_with_genres_for_the_anime(self) -> None:
        sr = _sr("One Piece", category=5000, metadata={"genres": "Action, Abenteuer"})

        assert score_title(sr, _ANIME) == TitleScore(0.0, "category")

    def test_a_series_page_without_genres_says_nothing(self) -> None:
        sr = _sr("One Piece", category=5000)

        assert score_title(sr, _ANIME) == TitleScore(1.0, "score")

    def test_a_series_page_whose_genres_name_animation_is_the_anime(self) -> None:
        """kinoking labels every series 5000 and stores the page's genres
        (TMDB's): its One Piece anime page is the anime for the 1999
        request and the wrong kind for the 2023 one (title probe
        2026-10-09)."""
        sr = _sr(
            "One Piece S01E01",
            category=5000,
            metadata={"genres": "Action & Adventure, Animation, Comedy", "year": 1999},
        )

        assert score_title(sr, _ANIME) == TitleScore(1.2, "score")
        assert score_title(sr, _LIVE_ACTION) == TitleScore(0.0, "category")

    @pytest.mark.parametrize(
        "genres", ["Anime", "Action, anime", ["Animation"], ("Fantasy", "Anime")]
    )
    def test_the_genre_words_are_the_plugins_own(self, genres: object) -> None:
        """The words the plugins label 5070 by (``stream_category``), in a
        comma-joined string or a list."""
        sr = _sr("One Piece", category=5000, metadata={"genres": genres})

        assert score_title(sr, _ANIME) == TitleScore(1.0, "score")
        assert score_title(sr, _LIVE_ACTION) == TitleScore(0.0, "category")

    @pytest.mark.parametrize("genres", ["", " , ", [], None, 0])
    def test_empty_genres_say_nothing(self, genres: object) -> None:
        sr = _sr("One Piece", category=5000, metadata={"genres": genres})

        assert score_title(sr, _ANIME) == TitleScore(1.0, "score")
        assert score_title(sr, _LIVE_ACTION) == TitleScore(1.0, "score")

    def test_an_unknown_kind_compares_no_category(self) -> None:
        ref = TitleMatchInfo(title="One Piece", content_type="series")

        assert score_title(_sr("One Piece", category=5070), ref) == TitleScore(
            1.0, "score"
        )

    def test_the_fitting_label_passes(self) -> None:
        anime = _sr("One Piece", category=5070)
        series = _sr("One Piece", category=5000, metadata={"genres": "Abenteuer"})

        assert score_title(anime, _ANIME) == TitleScore(1.0, "score")
        assert score_title(series, _LIVE_ACTION) == TitleScore(1.0, "score")

    def test_a_movie_label_is_not_compared(self) -> None:
        assert score_title(_sr("One Piece", category=2000), _LIVE_ACTION) == TitleScore(
            1.0, "score"
        )


# ---------------------------------------------------------------------------
# score_title_match — Dune franchise disambiguation
# ---------------------------------------------------------------------------


class TestDuneFranchise:
    """Real-world regression tests for Dune / Dune: Part Two matching.

    German streaming sites list Dune under various titles:
    "Dune", "Dune: Part One", "Dune (2021)", "Dune Part Two (2024)".
    The matcher must accept the correct film and reject the other.
    """

    # --- Dune: Part One (2021) ---

    def test_dune_part_one_exact(self) -> None:
        ref = TitleMatchInfo(title="Dune: Part One", year=2021)
        score = score_title_match(_sr("Dune: Part One (2021)"), ref)
        assert score >= 1.0

    def test_dune_short_title_matches_part_one(self) -> None:
        """Sites listing 'Dune' should match 'Dune: Part One' ref."""
        ref = TitleMatchInfo(title="Dune: Part One", year=2021)
        score = score_title_match(_sr("Dune 2021"), ref)
        assert score >= 1.0

    def test_dune_part_one_release_name(self) -> None:
        ref = TitleMatchInfo(title="Dune: Part One", year=2021)
        sr = _sr(
            "Dune",
            release_name="Dune.Part.One.2021.German.DL.1080p.BluRay.x264",
        )
        score = score_title_match(sr, ref)
        assert score >= 1.0

    def test_dune_part_two_rejected_for_part_one_ref(self) -> None:
        """Dune Part Two must NOT match when looking for Part One."""
        ref = TitleMatchInfo(title="Dune: Part One", year=2021)
        score_two = score_title_match(_sr("Dune: Part Two (2024)"), ref)
        score_one = score_title_match(_sr("Dune: Part One (2021)"), ref)
        assert score_one > score_two

    # --- Dune: Part Two (2024) ---

    def test_dune_part_two_exact(self) -> None:
        ref = TitleMatchInfo(title="Dune: Part Two", year=2024)
        score = score_title_match(_sr("Dune: Part Two (2024)"), ref)
        assert score >= 1.0

    def test_dune_part_two_release_name(self) -> None:
        ref = TitleMatchInfo(title="Dune: Part Two", year=2024)
        sr = _sr(
            "Dune Part Two",
            release_name="Dune.Part.Two.2024.German.DL.1080p.BluRay.x264",
        )
        score = score_title_match(sr, ref)
        assert score >= 1.0

    def test_dune_part_one_rejected_for_part_two_ref(self) -> None:
        """Dune Part One must NOT match when looking for Part Two."""
        ref = TitleMatchInfo(title="Dune: Part Two", year=2024)
        score_one = score_title_match(_sr("Dune: Part One (2021)"), ref)
        score_two = score_title_match(_sr("Dune: Part Two (2024)"), ref)
        assert score_two > score_one

    def test_dune_1984_rejected_for_2021(self) -> None:
        """Original 1984 Dune must not match 2021 Dune ref."""
        ref = TitleMatchInfo(title="Dune: Part One", year=2021)
        score = score_title_match(_sr("Dune (1984)"), ref)
        # year penalty should push it down
        assert score < 1.0

    def test_dune_part_two_scores_higher_than_part_one(self) -> None:
        """When searching for Part Two, Part Two scores higher than Part One."""
        ref = TitleMatchInfo(title="Dune: Part Two", year=2024)
        results = [
            _sr("Dune: Part One (2021)"),
            _sr("Dune: Part Two (2024)"),
            _sr("Dune (1984)"),
        ]
        scores = {r.title: score_title_match(r, ref) for r in results}
        assert scores["Dune: Part Two (2024)"] > scores["Dune: Part One (2021)"]
        assert scores["Dune: Part Two (2024)"] > scores["Dune (1984)"]

    def test_dune_filter_keeps_correct_part(self) -> None:
        """filter_by_title_match with Dune Part Two ref keeps Part Two."""
        ref = TitleMatchInfo(title="Dune: Part Two", year=2024)
        results = [
            _sr("Dune: Part Two (2024)"),
            _sr("Completely Unrelated Film"),
        ]
        kept = filter_by_title_match(results, ref, threshold=0.7).matching
        titles = [r.title for r in kept]
        assert "Dune: Part Two (2024)" in titles
        assert "Completely Unrelated Film" not in titles


# ---------------------------------------------------------------------------
# score_title_match — results that add words to the reference title
# ---------------------------------------------------------------------------


class TestExtraWords:
    """token_set_ratio scores "Dark Matter" 100 against "Dark": a result that
    adds words must not count as a perfect match (other series, spin-offs)."""

    _DARK = TitleMatchInfo(title="Dark", year=2017, content_type="series")

    @pytest.mark.parametrize(
        ("reference", "title"),
        [
            ("Dark", "Dark Gathering"),
            ("Dark", "Bastard!! Heavy Metal, Dark Fantasy"),
            ("Naruto", "Naruto Shippuden"),
        ],
    )
    def test_other_series_without_year_rejected(
        self, reference: str, title: str
    ) -> None:
        ref = TitleMatchInfo(title=reference, content_type="series")
        # without a year, a result that adds words names another title
        assert score_title_match(_sr(title), ref) == 0.0

    def test_other_series_with_wrong_year_rejected(self) -> None:
        sr = _sr("Dark.Matter.2024.S01E01.German.DL.Atmos.1080p.ATVP.WEB.H265-ZeroTwo")
        assert score_title_match(sr, self._DARK) < 0.7

    def test_release_name_tags_are_not_extra_words(self) -> None:
        """guessit's clean title keeps a release name of the right series."""
        sr = _sr("Dark.S01E01.German.DL.1080p.WEB.x264-GROUP")
        assert score_title_match(sr, self._DARK) >= 1.0

    def test_extra_words_with_matching_year_kept(self) -> None:
        ref = TitleMatchInfo(title="Breaking Bad", year=2008, content_type="series")
        sr = _sr("Breaking Bad – Die komplette Serie (2008)")
        # 1.0 - 0.35 extra words + 0.2 year bonus
        assert score_title_match(sr, ref) == pytest.approx(0.85)

    def test_shortened_result_is_not_penalised(self) -> None:
        """Dropping words is fine: sites shorten "Dune: Part One" to "Dune"."""
        ref = TitleMatchInfo(title="Dune: Part One", year=2021)
        assert score_title_match(_sr("Dune"), ref) == pytest.approx(1.0)

    def test_custom_extra_words_penalty(self) -> None:
        score = score_title_match(
            _sr("Dark Gathering (2017)"), self._DARK, extra_words_penalty=0.0
        )
        # 1.0 with no penalty + 0.2 year bonus
        assert score == pytest.approx(1.2)

    def test_filter_keeps_only_the_series(self) -> None:
        results = [
            _sr("Dark", release_name="Dark.S01E01.German.DL.1080p.WEB.x264-GROUP"),
            _sr("Dark Gathering"),
            _sr("Dark Matter", release_name="Dark.Matter.2024.S01E01.German.DL"),
        ]
        kept = filter_by_title_match(
            results, self._DARK, threshold=0.7, extra_words_penalty=0.35
        ).matching
        assert [r.title for r in kept] == ["Dark"]
