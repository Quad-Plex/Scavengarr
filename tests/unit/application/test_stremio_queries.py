"""Tests for Stremio search query building helpers."""

from __future__ import annotations

from scavengarr.application.stremio.queries import (
    build_lang_group_queries,
    build_multi_lang_reference,
    build_search_queries,
    build_search_query,
)
from scavengarr.domain.entities.stremio import TitleMatchInfo

# ---------------------------------------------------------------------------
# build_search_query
# ---------------------------------------------------------------------------


class TestBuildSearchQuery:
    def test_movie_query(self) -> None:
        assert build_search_query("Iron Man") == "Iron Man"

    def test_series_returns_plain_title(self) -> None:
        """Season/episode are passed separately, not appended to the query."""
        assert build_search_query("Breaking Bad") == "Breaking Bad"

    def test_series_season_only_returns_plain_title(self) -> None:
        assert build_search_query("Breaking Bad") == "Breaking Bad"

    def test_series_no_season_returns_plain_title(self) -> None:
        assert build_search_query("Show") == "Show"

    def test_strips_colons(self) -> None:
        """Colons break site searches (e.g. s.to)."""
        assert build_search_query("Naruto: Shippuden") == "Naruto Shippuden"

    def test_normalizes_unicode_diacritics(self) -> None:
        """Unicode diacritics like ū must become plain ASCII."""
        assert build_search_query("Naruto: Shippūden") == "Naruto Shippuden"

    def test_preserves_hyphens(self) -> None:
        """Hyphens should survive sanitization."""
        assert build_search_query("Spider-Man") == "Spider-Man"

    def test_collapses_whitespace(self) -> None:
        assert build_search_query("  Breaking   Bad  ") == "Breaking Bad"

    def test_german_umlauts_pass_through(self) -> None:
        """German umlauts (ä/ö/ü) decompose to ae/oe/ue-like forms via NFKD."""
        # NFKD decomposes ü → u + combining diaeresis, then combining mark is stripped
        assert build_search_query("Türkisch für Anfänger") == "Turkisch fur Anfanger"

    def test_german_eszett(self) -> None:
        """ß must transliterate to 'ss' (NFKD cannot decompose it)."""
        assert build_search_query("Die Straße") == "Die Strasse"

    def test_ligature_ae(self) -> None:
        """Æ must transliterate to 'AE' (unidecode preserves case)."""
        assert build_search_query("Ælfred") == "AElfred"

    def test_scandinavian_oe(self) -> None:
        """œ must transliterate to 'oe'."""
        assert build_search_query("Cœur") == "Coeur"

    def test_scandinavian_oslash(self) -> None:
        """ø must transliterate to 'o'."""
        assert build_search_query("Ødegaard") == "Odegaard"

    def test_polish_l_stroke(self) -> None:
        """Ł must transliterate to 'L'."""
        assert build_search_query("Łódź") == "Lodz"

    def test_full_pipeline_naruto(self) -> None:
        """End-to-end: Wikidata title with colon + macron → clean query."""
        assert build_search_query("Naruto: Shippūden") == "Naruto Shippuden"

    def test_ampersand_removed(self) -> None:
        assert build_search_query("Hänsel & Gretel") == "Hansel Gretel"

    def test_preserves_apostrophe(self) -> None:
        assert build_search_query("Ocean's Eleven") == "Ocean's Eleven"


# ---------------------------------------------------------------------------
# build_search_queries (subtitle fallback)
# ---------------------------------------------------------------------------


class TestBuildSearchQueries:
    def test_no_colon_single_query(self) -> None:
        assert build_search_queries("Iron Man") == ["Iron Man"]

    def test_colon_adds_base_title_fallback(self) -> None:
        assert build_search_queries("Dune: Part One") == [
            "Dune Part One",
            "Dune",
        ]

    def test_colon_spider_man(self) -> None:
        queries = build_search_queries("Spider-Man: No Way Home")
        assert queries == ["Spider-Man No Way Home", "Spider-Man"]

    def test_colon_same_as_full_no_duplicate(self) -> None:
        """If base == full after cleaning, don't add a duplicate."""
        assert build_search_queries("Dune:") == ["Dune"]

    def test_multiple_colons_uses_first(self) -> None:
        queries = build_search_queries("Star Wars: Episode IV: A New Hope")
        assert queries[0] == "Star Wars Episode IV A New Hope"
        assert queries[1] == "Star Wars"

    def test_german_spelling_variants(self) -> None:
        assert build_search_queries("Mädchen", spelling_variants=True) == [
            "Madchen",
            "Maedchen",
        ]
        assert build_search_queries("Der & Die", spelling_variants=True) == [
            "Der Die",
            "Der und Die",
        ]
        # The ampersand form is not generated from "und": the cleaner strips
        # "&" and would only drop a word.
        assert build_search_queries("Tod und Teufel", spelling_variants=True) == [
            "Tod und Teufel"
        ]
        # One combined, case-preserving variant for several umlauts.
        assert build_search_queries("Käse, Öl und Übermut", spelling_variants=True) == [
            "Kase Ol und Ubermut",
            "Kaese Oel und Uebermut",
        ]
        # Off by default.
        assert build_search_queries("Mädchen") == ["Madchen"]


# ---------------------------------------------------------------------------
# build_multi_lang_reference
# ---------------------------------------------------------------------------


class TestBuildMultiLangReference:
    """Tests for build_multi_lang_reference()."""

    def test_single_language(self) -> None:
        infos = {"de": TitleMatchInfo(title="Der Pate", year=1972)}
        ref = build_multi_lang_reference(infos, ["de"])
        assert ref is not None
        assert ref.title == "Der Pate"
        assert ref.year == 1972
        assert ref.alt_titles == []

    def test_two_languages_merge(self) -> None:
        infos = {
            "de": TitleMatchInfo(title="Der Pate", year=1972),
            "en": TitleMatchInfo(title="The Godfather", year=1972),
        }
        ref = build_multi_lang_reference(infos, ["de", "en"])
        assert ref is not None
        assert ref.title == "Der Pate"
        assert "The Godfather" in ref.alt_titles

    def test_first_lang_missing_falls_through(self) -> None:
        infos: dict[str, TitleMatchInfo | None] = {
            "de": None,
            "en": TitleMatchInfo(title="The Godfather", year=1972),
        }
        ref = build_multi_lang_reference(infos, ["de", "en"])
        assert ref is not None
        assert ref.title == "The Godfather"

    def test_all_langs_missing_returns_none(self) -> None:
        infos: dict[str, TitleMatchInfo | None] = {"de": None, "en": None}
        ref = build_multi_lang_reference(infos, ["de", "en"])
        assert ref is None

    def test_alt_titles_from_secondary_included(self) -> None:
        infos = {
            "de": TitleMatchInfo(title="Der Pate", year=1972),
            "en": TitleMatchInfo(
                title="The Godfather",
                year=1972,
                alt_titles=["Il Padrino"],
            ),
        }
        ref = build_multi_lang_reference(infos, ["de", "en"])
        assert ref is not None
        assert "The Godfather" in ref.alt_titles
        assert "Il Padrino" in ref.alt_titles

    def test_search_titles_from_secondary_included(self) -> None:
        infos = {
            "de": TitleMatchInfo(title="Der Titel", year=2012),
            "en": TitleMatchInfo(
                title="The Title",
                year=2012,
                search_titles=["Original Title"],
            ),
        }
        ref = build_multi_lang_reference(infos, ["de", "en"])
        assert ref is not None
        assert ref.search_titles == ["Original Title"]

    def test_duplicate_titles_not_repeated(self) -> None:
        infos = {
            "de": TitleMatchInfo(title="Dune", year=2021),
            "en": TitleMatchInfo(title="Dune", year=2021),
        }
        ref = build_multi_lang_reference(infos, ["de", "en"])
        assert ref is not None
        assert ref.title == "Dune"
        # Same title shouldn't appear in alt_titles
        assert "Dune" not in ref.alt_titles

    def test_content_type_preserved(self) -> None:
        infos = {
            "de": TitleMatchInfo(title="Der Pate", year=1972, content_type="movie"),
        }
        ref = build_multi_lang_reference(infos, ["de"])
        assert ref is not None
        assert ref.content_type == "movie"


# ---------------------------------------------------------------------------
# build_lang_group_queries
# ---------------------------------------------------------------------------


class TestBuildLangGroupQueries:
    """A plugin is searched with the titles of its languages. Original titles
    (``alt_titles``) only serve the title matching: as queries they cost
    23% of the search requests and added 2 of 58 streams on a 12-title set
    (production, 2026-10-04)."""

    _GODFATHER = {
        "de": TitleMatchInfo(title="Der Pate", year=1972, alt_titles=["The Godfather"]),
        "en": TitleMatchInfo(title="The Godfather", year=1972),
    }

    def test_original_title_is_no_query(self) -> None:
        assert build_lang_group_queries(self._GODFATHER, ["de"]) == ["Der Pate"]

    def test_bilingual_group_gets_both_titles(self) -> None:
        queries = build_lang_group_queries(self._GODFATHER, ["de", "en"])

        assert queries == ["Der Pate", "The Godfather"]

    def test_german_spelling_variants_only_for_german(self) -> None:
        infos = {"de": TitleMatchInfo(title="Mädchen", year=2020)}
        assert build_lang_group_queries(infos, ["de"]) == [
            "Madchen",
            "Maedchen",
        ]
        english = {"en": TitleMatchInfo(title="Girl", year=2020)}
        assert build_lang_group_queries(english, ["en"]) == ["Girl"]
        mixed = {
            "de": TitleMatchInfo(title="Mädchen", year=2020),
            "en": TitleMatchInfo(title="Fast & Furious", year=2001),
        }
        assert build_lang_group_queries(mixed, ["de", "en"]) == [
            "Madchen",
            "Maedchen",
            "Fast Furious",
        ]

    def test_base_title_of_a_colon_title_stays(self) -> None:
        infos = {"de": TitleMatchInfo(title="Avengers: Endgame", year=2019)}

        assert build_lang_group_queries(infos, ["de"]) == [
            "Avengers Endgame",
            "Avengers",
        ]

    def test_language_without_title_adds_nothing(self) -> None:
        infos = {"de": None, "en": TitleMatchInfo(title="Severance", year=2022)}

        assert build_lang_group_queries(infos, ["de", "en"]) == ["Severance"]

    def test_search_titles_are_queries(self) -> None:
        """An anime's romaji title is searched besides the localized one."""
        infos = {
            "de": TitleMatchInfo(
                title="JoJo's Bizarre Adventure",
                year=2012,
                alt_titles=["ジョジョの奇妙な冒険", "JoJo no Kimyou na Bouken"],
                search_titles=["JoJo no Kimyou na Bouken"],
            )
        }

        assert build_lang_group_queries(infos, ["de"]) == [
            "JoJo's Bizarre Adventure",
            "JoJo no Kimyou na Bouken",
        ]

    def test_search_title_equal_to_localized_not_repeated(self) -> None:
        infos = {
            "de": TitleMatchInfo(
                title="Naruto",
                alt_titles=["Naruto"],
                search_titles=["Naruto"],
            ),
        }

        assert build_lang_group_queries(infos, ["de"]) == ["Naruto"]

    def test_search_title_with_colon_has_no_base_fallback(self) -> None:
        """The colon fallback belongs to the localized title query."""
        infos = {
            "de": TitleMatchInfo(title="Title", search_titles=["Foo: Bar"]),
        }

        assert build_lang_group_queries(infos, ["de"]) == ["Title", "Foo Bar"]
