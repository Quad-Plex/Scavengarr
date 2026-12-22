"""Build plugin search queries and title references for Stremio requests.

Pure functions: query normalisation (Unicode transliteration, punctuation
stripping), base-title fallback queries, and per-language-group query and
reference-title construction from TMDB title info.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import replace

from unidecode import unidecode as _unidecode

from scavengarr.domain.entities.stremio import TitleMatchInfo


def build_search_query(title: str) -> str:
    """Build a search query string from title.

    Returns the plain title without SxxExx suffix — season and episode
    are passed as separate parameters to each plugin so they can
    navigate directly to the correct content.

    Uses ``unidecode`` for universal Unicode→ASCII transliteration
    (130+ scripts), then strips punctuation and normalizes whitespace.
    """
    # 1) Universal Unicode → ASCII transliteration
    text = _unidecode(title)
    # 2) Remove punctuation that breaks site searches (keep hyphens and apostrophes)
    cleaned = re.sub(r"[^\w\s\-']", " ", text)
    # 3) Collapse whitespace
    return " ".join(cleaned.split())


def _german_transliteration(title: str) -> str:
    """*title* with every umlaut spelled out, case kept (Über -> Ueber)."""
    mapping = {"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"}
    return re.sub(
        r"[äöüßÄÖÜẞ]",
        lambda match: (
            mapping[match.group(0).lower()].capitalize()
            if match.group(0).isupper()
            else mapping[match.group(0).lower()]
        ),
        title,
    )


def _spelling_variants(title: str) -> list[str]:
    """The queries of *title* in the spelling a German site may index
    instead: the full title's and, before a colon, the base title's.

    One spelling with every umlaut written out and ``&`` as ``und`` (a site
    indexing ``Kaese und Oel`` needs the combined form), empty when the title
    has neither. The reverse ``und`` -> ``&`` is not generated: the query
    cleaner strips ``&``, so it would only drop a word.
    """
    text = unicodedata.normalize("NFC", title)
    spelled = _german_transliteration(text).replace("&", " und ")
    if spelled == text or not build_search_query(title):
        return []
    return build_search_queries(spelled)


def build_search_queries(title: str) -> list[str]:
    """Build search query variants from a title.

    Returns a deduplicated list of queries in priority order:

    1. Full title (e.g. ``"Dune Part One"``)
    2. Base title before the first colon, if any (e.g. ``"Dune"``)

    Many German streaming sites list subtitled movies without the
    subtitle (``"Dune"`` instead of ``"Dune: Part One"``), so
    searching with only the full title misses results.  The title
    matcher filters out false positives from the shorter query.
    """
    full_query = build_search_query(title)
    queries = [full_query]

    if ":" in title:
        base = title.split(":", maxsplit=1)[0].strip()
        if base:
            base_query = build_search_query(base)
            if base_query and base_query not in queries:
                queries.append(base_query)

    return queries


def build_multi_lang_reference(
    title_infos: dict[str, TitleMatchInfo | None],
    languages: list[str],
) -> TitleMatchInfo | None:
    """Build a TitleMatchInfo combining titles from multiple languages.

    The first available language becomes the primary title; additional
    language titles are merged into ``alt_titles``.  This lets the title
    matcher accept results in any of the plugin's configured languages.
    ``search_titles`` are merged the same way, so a reference built from
    several languages carries every fallback query its title infos found.
    """
    primary: TitleMatchInfo | None = None
    extra_titles: list[str] = []
    extra_search_titles: list[str] = []
    for lang in languages:
        info = title_infos.get(lang)
        if not info:
            continue
        if primary is None:
            primary = info
        else:
            if (
                info.title
                and info.title != primary.title
                and info.title not in extra_titles
            ):
                extra_titles.append(info.title)
            for alt in info.alt_titles:
                if alt and alt != primary.title and alt not in extra_titles:
                    extra_titles.append(alt)
            for search_title in info.search_titles:
                if (
                    search_title
                    and search_title != primary.title
                    and search_title not in extra_search_titles
                ):
                    extra_search_titles.append(search_title)
    if primary is None:
        return None
    # Merge, filtering out any that already appear in primary.alt_titles.
    existing = set(primary.alt_titles)
    merged = list(primary.alt_titles) + [t for t in extra_titles if t not in existing]
    existing_search = set(primary.search_titles)
    merged_search = list(primary.search_titles) + [
        t for t in extra_search_titles if t not in existing_search
    ]
    return replace(primary, alt_titles=merged, search_titles=merged_search)


def first_available_title(
    title_infos: dict[str, TitleMatchInfo | None],
    languages: list[str],
) -> TitleMatchInfo | None:
    """Return the first non-None TitleMatchInfo from the language list."""
    for lang in languages:
        info = title_infos.get(lang)
        if info is not None:
            return info
    return None


def build_lang_group_queries(
    title_infos: dict[str, TitleMatchInfo | None],
    languages: list[str],
) -> tuple[list[str], list[str]]:
    """Search queries of a language group: the titles of its languages, and
    apart from them the fallback queries for a plugin that finds nothing
    with those (a German title's other spelling, ``_spelling_variants``).

    Original titles (``alt_titles``) otherwise only serve the title
    matching: as queries they cost 23% of the search requests and added
    2 of 58 streams on a 12-title set (production, 2026-10-04).

    ``search_titles`` is the exception: the original-language name in
    Latin script (an anime's romaji title) that sites often index in
    place of the localized name, chosen by the TMDB client. Only the
    full cleaned title is queried — the base-before-colon fallback is
    for the localized title; a shorter original name would be too wide.
    """
    queries: list[str] = []
    variants: list[str] = []
    for lang in languages:
        info = title_infos.get(lang)
        if not info:
            continue
        if lang.lower().startswith("de"):
            variants.extend(_spelling_variants(info.title))
        for q in build_search_queries(info.title):
            if q not in queries:
                queries.append(q)
        for search_title in info.search_titles:
            q = build_search_query(search_title)
            if q and q not in queries:
                queries.append(q)
    return queries, [q for q in dict.fromkeys(variants) if q not in queries]
