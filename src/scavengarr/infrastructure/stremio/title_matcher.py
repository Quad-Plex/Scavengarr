"""Title-match scoring for Stremio stream results.

Pure transformation logic — no I/O, no framework dependencies.
Compares plugin SearchResult titles against a reference TitleMatchInfo
to filter out wrong titles (sequels, spin-offs, unrelated results), and
decides by identity where a result shows one: an IMDb id in its
metadata, a year outside the tolerance, or a category against the
reference's kind (``TitleMatchInfo.animation``). Every verdict names the
rule that decided it (``TitleScore.reason``). A series result named only by
a shorter form of the request's series titles ("Naruto" for "Naruto:
Shippūden") is a partial match (``TitleMatches.partial``), which counts only
where its plugin gave no other match.

Uses **rapidfuzz** for fast, robust fuzzy matching (C++ backend).
"""

from __future__ import annotations

import html
import re
from collections import Counter
from dataclasses import dataclass
from typing import Literal

import structlog
from rapidfuzz import fuzz

from scavengarr.domain.entities.stremio import (
    TitleMatches,
    TitleMatchInfo,
    is_partial_title,
)
from scavengarr.domain.plugins.base import SearchResult
from scavengarr.infrastructure.plugins.categories import names_anime
from scavengarr.infrastructure.plugins.episode_index import normalize_title
from scavengarr.infrastructure.stremio.release_guess import guess_release

log = structlog.get_logger(__name__)

# Regex: 4-digit year starting with 19xx or 20xx
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")

# Regex: trailing sequel number — 1-2 digits only (e.g. "Iron Man 2", "Taken 3")
# Excludes 4-digit years like "2008".
_SEQUEL_RE = re.compile(r"\s+(\d{1,2})\s*$")

# The German umlaut spellings "ae", "oe", "ue" ("Ueber" for "Über")
_DIGRAPH_RE = re.compile(r"([aou])e")

# An IMDb title id: "tt0388629", or the digits alone (a site's API may store
# the number, which loses the leading zeros)
_IMDB_RE = re.compile(r"(?:tt)?(\d+)")

# The labels the category rule reads: a plain series and an anime
_CATEGORY_SERIES = 5000
_CATEGORY_ANIME = 5070

TitleReason = Literal["score", "year", "imdb", "category"]


@dataclass(frozen=True)
class TitleScore:
    """A result's score and the rule that decided it: ``imdb`` (the ids
    agree, 1.2, or differ, 0.0), ``category`` (the result's label against
    the reference's kind, 0.0), ``year`` (the result's year outside the
    tolerance, 0.0) or ``score`` (the text rules). *partial*: a series
    result whose titles name only a shorter form of the request's series
    titles (``is_partial_title``)."""

    score: float
    reason: TitleReason
    partial: bool = False


def _normalize(text: str) -> str:
    """Lower-case ASCII words, as the episode index normalises a site's
    titles (``normalize_title``: entities decoded, accents transliterated,
    punctuation dropped, so "dune:" is "dune"): both judge a site's name
    alike (code review 2026-10-12, finding 11)."""
    return normalize_title(text)


def _ampersand_spellings(title: str) -> list[str]:
    """*title*, and with "&" also its "und" spelling: German sites list
    "Bibi & Tina" as "Bibi und Tina", where "und" is no added word."""
    text = html.unescape(title)
    return [title, text.replace("&", " und ")] if "&" in text else [title]


def _strip_year(text: str) -> str:
    """Remove 4-digit year tokens from text for cleaner title comparison."""
    text = _YEAR_RE.sub("", text)
    # Clean up empty parentheses left after removing year
    text = re.sub(r"\s*\(\s*\)\s*", " ", text)
    return text.strip()


def _extract_year(text: str) -> int | None:
    """Extract the last 4-digit year from text, or None."""
    matches = _YEAR_RE.findall(text)
    return int(matches[-1]) if matches else None


def _sequel_number(title: str) -> int | None:
    """Extract trailing sequel number from a normalised title, or None."""
    m = _SEQUEL_RE.search(title)
    return int(m.group(1)) if m else None


def _score_single_title(
    norm_ref: str,
    norm_res: str,
    *,
    reference_year: int | None,
    result_year: int | None,
    year_tolerance: int = 1,
    year_bonus: float = 0.2,
    sequel_penalty: float = 0.35,
    extra_words_penalty: float = 0.35,
) -> float:
    """Score one normalised reference title against a normalised result.

    Uses ``rapidfuzz.fuzz.token_sort_ratio`` (handles reordering) and
    ``rapidfuzz.fuzz.token_set_ratio`` (handles subsets like "Dune" vs
    "Dune Part One") — whichever is higher becomes the base score.
    The subset score loses *extra_words_penalty* when the result adds
    words to the reference: token_set_ratio rates "Dark Matter" 100
    against "Dark", while a result that only drops words ("Dune" for
    "Dune: Part One") keeps it. A result year within the tolerance adds
    *year_bonus*; one outside it never gets here (``score_title`` drops
    the result).
    """
    if not norm_ref or not norm_res:
        return 0.0

    # rapidfuzz returns 0–100; normalise to 0.0–1.0.
    # processor=None because we already normalised the strings.
    sort_score = (
        fuzz.token_sort_ratio(
            norm_ref,
            norm_res,
            processor=None,
        )
        / 100.0
    )
    set_score = (
        fuzz.token_set_ratio(
            norm_ref,
            norm_res,
            processor=None,
        )
        / 100.0
    )
    if set(norm_res.split()) - set(norm_ref.split()):
        set_score -= extra_words_penalty
    score = max(sort_score, set_score)

    # --- year bonus ---
    if (
        reference_year is not None
        and result_year is not None
        and abs(reference_year - result_year) <= year_tolerance
    ):
        score += year_bonus

    # --- sequel detection ---
    # Penalise ANY mismatch: "Iron Man" vs "Iron Man 2",
    # "Iron Man 2" vs "Iron Man 3", or "Iron Man 2" vs "Iron Man".
    ref_sequel = _sequel_number(norm_ref)
    res_sequel = _sequel_number(norm_res)
    if ref_sequel != res_sequel:
        score -= sequel_penalty

    return score


def _extract_title_candidates(result: SearchResult) -> list[str]:
    """Build normalised title candidates from title and release_name.

    Uses ``guessit`` to extract clean titles from release-name-style
    strings (e.g. ``"Iron.Man.2008.German.DL.1080p.BluRay.x264"`` →
    ``"iron man"``).  Returns deduplicated, non-empty candidates.
    """
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(text: str | None) -> None:
        if not text:
            return
        norm = _normalize(_strip_year(text))
        if norm and norm not in seen:
            seen.add(norm)
            candidates.append(norm)

    # 1. raw title (normalised)
    _add(result.title)

    # 2. guessit-parsed title from result.title
    if result.title:
        _add(guess_release(result.title).get("title"))

    # 3. guessit-parsed title from release_name
    if result.release_name:
        _add(guess_release(result.release_name).get("title"))

    # 4. raw release_name (normalised) as fallback
    _add(result.release_name)

    return candidates


def _extract_result_year(
    result: SearchResult, *, ignore: frozenset[int] = frozenset()
) -> int | None:
    """The result's year: from its title, its release name, guessit on
    either, or ``metadata["year"]`` (an int, or a string of digits), in
    that order. A year in *ignore* (one the reference title itself carries:
    "Blade Runner 2049" is the 2017 film) is a title word, not a year."""
    for text in (result.title, result.release_name):
        years = [int(y) for y in _YEAR_RE.findall(text or "") if int(y) not in ignore]
        if years:
            return years[-1]

    for text in (result.title, result.release_name):
        if text:
            guess_year = guess_release(text).get("year")
            if guess_year and int(guess_year) not in ignore:
                return int(guess_year)

    return _metadata_year(result.metadata.get("year"), ignore)


def _metadata_year(value: object, ignore: frozenset[int]) -> int | None:
    """``metadata["year"]`` as a year: an int, or a string of digits, in
    the years the title regex accepts; anything else counts as none."""
    if isinstance(value, bool) or not isinstance(value, int | str):
        return None
    text = str(value).strip()
    if not text.isdigit():
        return None
    year = int(text)
    if not 1900 <= year <= 2099 or year in ignore:
        return None
    return year


def _title_years(reference: TitleMatchInfo) -> frozenset[int]:
    """The years that are words of the reference's titles."""
    titles = [reference.title, *reference.alt_titles]
    return frozenset(int(y) for title in titles for y in _YEAR_RE.findall(title))


def _imdb_key(value: object) -> str | None:
    """``tt`` plus the digits of an IMDb title id, the leading zeros dropped
    ("tt0388629", "0388629" and 388629 give "tt388629"); ``None`` for
    anything else."""
    if isinstance(value, bool) or not isinstance(value, int | str):
        return None
    found = _IMDB_RE.fullmatch(str(value).strip().lower())
    return f"tt{int(found.group(1))}" if found else None


def _result_imdb(result: SearchResult) -> str | None:
    """The IMDb id the result's metadata names (``imdb`` or ``imdb_id``)."""
    for key in ("imdb", "imdb_id"):
        found = _imdb_key(result.metadata.get(key))
        if found is not None:
            return found
    return None


def _genre_words(value: object) -> list[str]:
    """The genres of a result: the comma-joined string the plugins store,
    or a list of names."""
    if isinstance(value, str):
        return [g for g in value.split(",") if g.strip()]
    if isinstance(value, (list, tuple)):
        return [str(g) for g in value if str(g).strip()]
    return []


def _result_kind(result: SearchResult) -> bool | None:
    """What the result's label and genres say about its kind: an anime
    label (5070) means animation; a series label (5000) with genres of its
    own means what the genres say (``names_anime``: the words the plugins
    label 5070 by, so a site that lists genres and did not call the title
    anime means another series); a series label without genres, or any
    other label, says nothing (``None``). kinoking labels every series
    5000 and stores the page's genres (TMDB's, "Animation" for an anime):
    its One Piece anime page was dropped for the anime while any genres
    meant another series (title probe 2026-10-09, series/tt0388629:1:1:
    "kinoking: 'One Piece S01E01' 0.00 dropped by category")."""
    if result.category == _CATEGORY_ANIME:
        return True
    if result.category != _CATEGORY_SERIES:
        return None
    genres = _genre_words(result.metadata.get("genres"))
    return names_anime(genres) if genres else None


def _wrong_kind(result: SearchResult, animation: bool | None) -> bool:
    """Whether the result's kind (``_result_kind``) contradicts the
    reference's. Nothing is contradicted while either is unknown."""
    if animation is None:
        return False
    kind = _result_kind(result)
    return kind is not None and kind != animation


def _words(norm: str) -> set[str]:
    """The words of a normalised title, the German umlaut spellings folded
    ("ueber" and "uber", the transliteration of "über", are one word)."""
    return {_DIGRAPH_RE.sub(r"\1", word) for word in norm.split()}


def _names_title(norm_res: str, norm_ref: str) -> bool:
    """Whether the result's words are the reference title's words or a part
    of them ("Dune" for "Dune: Part One"). Without a year on both sides a
    fuzzy score is no proof of the title: a sequel's title one letter
    longer scores 0.909 against the first film's (backlog row 174)."""
    words = _words(norm_res)
    return bool(words) and words <= _words(norm_ref)


def _extends(norm_a: str, norm_b: str) -> bool:
    """Whether one title's words begin the other's longer title: a subtitle
    or a number added ("Film A: Subtitle" for "Film A", "Iron Man 2" for
    "Iron Man")."""
    a, b = norm_a.split(), norm_b.split()
    short, long = (a, b) if len(a) < len(b) else (b, a)
    return bool(short) and len(short) < len(long) and long[: len(short)] == short


def _names_follow_up(candidates: list[str], norm_refs: list[str]) -> bool:
    """Whether the result names a title that extends a reference title, or
    one a reference title extends, and no reference title itself: with
    another year it is the film before or after (backlog row 174)."""
    if any(c.split() == r.split() for c in candidates for r in norm_refs):
        return False
    return any(_extends(c, r) for c in candidates for r in norm_refs)


def _identity_verdict(
    result: SearchResult, reference: TitleMatchInfo
) -> TitleScore | None:
    """The verdict the result's identity gives before any text is compared,
    or ``None`` when the text rules decide: the IMDb id alone when both
    sides name one, else the category against the reference's kind."""
    wanted = _imdb_key(reference.imdb_id)
    found = _result_imdb(result)
    if wanted is not None and found is not None:
        return TitleScore(1.2 if found == wanted else 0.0, "imdb")
    if _wrong_kind(result, reference.animation):
        return TitleScore(0.0, "category")
    return None


def score_title(
    result: SearchResult,
    reference: TitleMatchInfo,
    *,
    year_bonus: float = 0.2,
    sequel_penalty: float = 0.35,
    extra_words_penalty: float = 0.35,
    year_tolerance_movie: int = 1,
    year_tolerance_series: int = 3,
) -> TitleScore:
    """Score how well *result* matches *reference* (0.0–~1.2), with the
    rule that decided it.

    The identity rules come first: a result that names an IMDb id is kept
    (1.2) or dropped by the id alone; a label that contradicts the
    reference's kind drops it; a known year outside the tolerance (by type:
    1 year for a movie, 3 for a series) drops it. Then the text rules:
    multiple title candidates from ``result.title`` and
    ``result.release_name`` (including ``guessit``-parsed clean titles),
    each scored against all reference titles (primary + alt_titles); the
    best score across all combinations is returned.

    Components per title variant:

    - Base: ``max(token_sort_ratio, token_set_ratio)`` via rapidfuzz,
      the set ratio minus *extra_words_penalty* if the result adds words
    - Year bonus: +*year_bonus* if the year matches (tolerance by type)
    - Sequel penalty: −*sequel_penalty* if sequel numbers differ

    A series result whose candidates name only a shorter form of the
    request's series titles (``series_titles``, else the reference's
    titles) is marked ``partial``; a movie's never is, since scene names
    drop subtitles ("Dune.2021" for "Dune: Part One").
    """
    verdict = _identity_verdict(result, reference)
    if verdict is not None:
        return verdict

    year_tolerance = (
        year_tolerance_series
        if reference.content_type == "series"
        else year_tolerance_movie
    )
    result_year = _extract_result_year(result, ignore=_title_years(reference))
    if (
        reference.year is not None
        and result_year is not None
        and abs(reference.year - result_year) > year_tolerance
    ):
        return TitleScore(0.0, "year")

    candidates = _extract_title_candidates(result)
    if not candidates:
        return TitleScore(0.0, "score")

    norm_refs = [
        _normalize(_strip_year(spelling))
        for title in [reference.title, *reference.alt_titles]
        for spelling in _ampersand_spellings(title)
    ]
    year_known = reference.year is not None and result_year is not None
    # A movie's follow-up shares the title's first words; a series result's
    # year may be its season's
    if (
        year_known
        and reference.year != result_year
        and reference.content_type != "series"
        and _names_follow_up(candidates, norm_refs)
    ):
        return TitleScore(0.0, "year")

    best = 0.0
    for norm_res in candidates:
        for norm_ref in norm_refs:
            if not year_known and not _names_title(norm_res, norm_ref):
                continue
            s = _score_single_title(
                norm_ref,
                norm_res,
                reference_year=reference.year,
                result_year=result_year,
                year_tolerance=year_tolerance,
                year_bonus=year_bonus,
                sequel_penalty=sequel_penalty,
                extra_words_penalty=extra_words_penalty,
            )
            if s > best:
                best = s

    series_titles = [_normalize(_strip_year(t)) for t in reference.series_titles]
    partial = reference.content_type == "series" and is_partial_title(
        candidates, series_titles or norm_refs
    )
    return TitleScore(best, "score", partial)


def score_title_match(
    result: SearchResult,
    reference: TitleMatchInfo,
    *,
    year_bonus: float = 0.2,
    sequel_penalty: float = 0.35,
    extra_words_penalty: float = 0.35,
    year_tolerance_movie: int = 1,
    year_tolerance_series: int = 3,
) -> float:
    """The score of ``score_title`` alone."""
    return score_title(
        result,
        reference,
        year_bonus=year_bonus,
        sequel_penalty=sequel_penalty,
        extra_words_penalty=extra_words_penalty,
        year_tolerance_movie=year_tolerance_movie,
        year_tolerance_series=year_tolerance_series,
    ).score


def filter_by_title_match(
    results: list[SearchResult],
    reference: TitleMatchInfo | None,
    threshold: float = 0.7,
    *,
    year_bonus: float = 0.2,
    sequel_penalty: float = 0.35,
    extra_words_penalty: float = 0.35,
    year_tolerance_movie: int = 1,
    year_tolerance_series: int = 3,
) -> TitleMatches:
    """The results whose title score meets *threshold*, the partial
    matches apart (``TitleScore.partial``).

    If *reference* is ``None`` (title lookup failed), all results pass
    through unchanged — better to return unfiltered than nothing. Every
    drop logs ``title_match_filtered`` with its ``reason``, and the
    summary counts the drops per reason and the partial matches.
    """
    if reference is None:
        return TitleMatches(matching=list(results))

    kept: list[SearchResult] = []
    partial: list[SearchResult] = []
    reasons: Counter[str] = Counter()

    for r in results:
        verdict = score_title(
            r,
            reference,
            year_bonus=year_bonus,
            sequel_penalty=sequel_penalty,
            extra_words_penalty=extra_words_penalty,
            year_tolerance_movie=year_tolerance_movie,
            year_tolerance_series=year_tolerance_series,
        )
        if verdict.score >= threshold:
            (partial if verdict.partial else kept).append(r)
        else:
            reasons[verdict.reason] += 1
            log.debug(
                "title_match_filtered",
                result_title=r.title,
                score=round(verdict.score, 3),
                threshold=threshold,
                reason=verdict.reason,
            )

    log.info(
        "title_match_summary",
        reference=reference.title,
        total=len(results),
        kept=len(kept) + len(partial),
        partial=len(partial),
        dropped=sum(reasons.values()),
        reasons=dict(reasons),
        threshold=threshold,
    )
    return TitleMatches(kept, partial)
