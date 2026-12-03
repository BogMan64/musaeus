#!/usr/bin/env python3
"""
MUSAEUS — Stage: Normalize
Metadata normalisation for CATALOGUED archive rows.

What it does:
  - Moves leading articles to suffix (ORPHEUS-style canonical storage):
      "The Beatles"         → "Beatles, The"
      "The Band"            → "Band, The"
      "A Tribe Called Quest" → "Tribe Called Quest, A"
  - This enables proper alphabetical sorting (B not T)
  - Repairs ALL-CAPS fields with MusicBrainz-style title case:
      "FLEETWOOD MAC"        → "Fleetwood Mac"
      "DREAMS"               → "Dreams"
      "ROCK 'N' ROLL"        → "Rock 'n' Roll"
      "DON'T STOP BELIEVIN'" → "Don't Stop Believin'"
  - Preserves acronyms and special terms:
      "AC/DC"                → "AC/DC" (not "Ac/dc")
      "R&B"                  → "R&B" (not "R&b")
      "USA"                  → "USA" (not "Usa")
  - Applies title-case rules to title/album fields that are fully uppercase
  - Writes normalised values back to the archive table
  - Logs NORMALIZE_ARTIST / NORMALIZE_TITLE / NORMALIZE_ALBUM per change
  - dry_run() reports all proposed changes without touching the DB
  - Re-run safe: unchanged rows are skipped (no spurious events)

Title Case Rules (MusicBrainz standard):
  - First word always capitalized
  - Last word always capitalized
  - Short prepositions/articles stay lowercase (unless first/last)
  - Acronyms preserved (AC/DC, USA, REM, etc.)
  - Special patterns: Rock 'n' Roll, R&B, feat.
  - Roman numerals stay uppercase (II, III, IV, etc.)

Article Storage Philosophy (ORPHEUS-compatible):
  - Database stores: "Beatles, The" (sorts under B)
  - Tagger can optionally write: "The Beatles" (display form)
  - This matches ORPHEUS canonical storage format

Rules:
  - Only modifies fields that ARE wrong — never touches already-correct data
  - Does NOT rename files on disk (that's Tagger's job after human approval)
  - Does NOT enforce ArtistCanon lookup (that's Scholar/Enrich)
  - Periodic DB commits every _COMMIT_EVERY files

ORPHEUS equivalents:
  - SCRIPTS/cleanup_embedded_article_names.py  (article fix)
  - SCRIPTS/find_all_caps_metadata.py          (caps detection)
  - SCRIPTS/audit_mb_title_case.py             (MusicBrainz title case)
  - SCRIPTS/orpheus_metadata_normalizer.py     (combined pass)
"""

from __future__ import annotations

import logging
import re
import unicodedata

from ..context import RunContext, StageResult
from ..only_files import scope_sql
from ..title_case import album_title_case, every_word_capitalised
from .base import BaseStage

logger = logging.getLogger(__name__)

_COMMIT_EVERY = 100

# ── Article-suffix regex (mirrors enrich.py _ARTICLE_SUFFIX_RE) ───────────────

_ARTICLE_SUFFIX_RE = re.compile(
    r"""
    ,?\s*
    \(\s*
    (the|a|an|le|la|les|el|los|las|de|het|een|die|das|ein|eine)
    \s*\)
    \s*$
    """,
    re.IGNORECASE | re.VERBOSE,
)
_ARTICLE_COMMA_RE = re.compile(
    r",\s*(the|a|an|le|la|les|el|los|las|de|het|een|die|das|ein|eine)\s*$",
    re.IGNORECASE,
)

# Strict Roman numeral (1-4999). _KEEP_CAPS previously hardcoded only I-X,
# so anything past X was title-cased into nonsense: "PART XIV" -> "Part Xiv",
# "CHAPTER XII" -> "Chapter Xii". A regex covers the real range instead --
# it matters for real music metadata (Chicago numbered albums run to XXXVIII;
# classical movements and acts routinely pass X).
_ROMAN_NUMERAL_RE = re.compile(r"^M{0,4}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})$")

# Strings that are structurally valid Roman numerals but are really words or
# common music terms -- these must stay title-cased, not forced uppercase.
# "MIX" is the dangerous one (M+IX = 1009) and is everywhere in this library
# ("Radio MIX", "Extended MIX"); "CD"/"XL"/"MD"/"DIV" are the same trap.
_ROMAN_FALSE_FRIENDS: frozenset[str] = frozenset({"MIX", "CD", "MD", "XL", "DIV", "DIM"})

# Dotted abbreviation: "U.S.A.", "R.E.M.", "D.O.A." -- two or more
# letter-then-period pairs. _smart_title_case strips surrounding punctuation
# before its _KEEP_CAPS lookup, so "U.S.A." became "U.S.A" (not in the set),
# fell through to .capitalize(), and came out "U.s.a.".
# The trailing period is OPTIONAL. Requiring it meant "R.E.M." was
# protected while "R.E.M" -- 26 tracks in the live library, and the
# far commoner way the tag is actually written -- fell through to
# .capitalize() and came out "R.e.m". Same for "O.S.T" and "M.I.A".
# Found 2026-09-05 by normalize's own verify_effect.
_DOTTED_ABBREV_RE = re.compile(r"^(?:[A-Za-z]\.){2,}[A-Za-z]?$")

# Real stylized band names whose leading word matches an entry in
# _move_article_to_suffix()'s article list but is actually part of the
# name, not a leading article -- must never be split. Confirmed live
# corruption (2026-08-16): "De La Soul" was mis-normalized to "La Soul,
# De" by a real Normalize run (2 real files affected, before this guard
# existed). The others below are documented, well-known real-world cases
# of the same failure shape (La Roux, Los Lobos, Los Lonely Boys, Die
# Ärzte, Das EFX) -- not present in this library today, but added
# defensively since the failure mode is identical and would otherwise
# silently corrupt them the moment they're ingested.
# Named for what it protects them FROM, not for "protected" in general.
# Until 2026-09-08 this was also called PROTECTED_ARTIST_NAMES -- the same
# identifier as canon/protected_artists.py, two frozensets with the same
# name, **disjoint contents** and different jobs. The canon list stops
# ampersand bands being split ("Hall & Oates"); this one stops a foreign
# article being moved to the suffix ("De La Soul" -> "La Soul, De").
# Nothing was broken by the collision, but a reader who imported the wrong
# one would have got a silently empty guard, and the existing one-home test
# could not see it: that test looks for duplicated CONTENTS, and these two
# share no entries at all. (M-10.)
ARTICLE_LOOKALIKE_ARTISTS: frozenset[str] = frozenset(
    {
        "de la soul",
        "la roux",
        "los lobos",
        "los lonely boys",
        "die ärzte",
        "die toten hosen",
        "das efx",
        # A first name, not French "les": the library filed him as "Paul,
        # Les" until 2026-10-19 (found by a ChatGPT review of the folders).
        "les paul",
    }
)

# Artist names whose CASING is canonical and must survive normalisation.
#
# `_normalise_artist` title-cases anything `_is_all_caps` matches, which
# turns 'TLC' into 'Tlc', 'SZA' into 'Sza' and 'N.W.A' into 'N.w.a'. Those
# are the names the library files under, and the damage was invisible until
# a 2026-08-29 repair found albumartist holding the correct spelling on 181
# files while artist held the corruption.
#
# Seeded from MusicBrainz rather than from judgement: every entry below is a
# canonical `mb_name` that MusicBrainz returned for an artist in this
# library, filtered to those `_normalise_artist` would otherwise re-damage.
# 'SOUL ARCHIVE ROOM' and 'WALK THE MOON' show why no heuristic can replace
# the list -- they are stylized all-caps band names, structurally identical
# to a shouted tag value.
#
# This is a seed, not a solution. It cannot know about an artist nobody has
# ingested yet. The durable fix is to consult `mb_cache.db` at normalise
# time; that needs the cache plumbed into this stage and is not built.
# "ACE" was removed 2026-08-30: the library's "Ace" is the 1974 British band
# ("How Long"), and MusicBrainz's "ACE" (16563fb9) is a different act. The
# identity fold that makes "same name, different spelling" work also makes
# "different artist, same letters" indistinguishable, so a SHORT name is not
# safe evidence for a case-only rename. 31 more entries are in that class and
# await a ruling; see MUSAEUS_TODO.md.
PROTECTED_ARTIST_CASING: frozenset[str] = frozenset(
    {
        "ABC",
        "ALA.NI",
        "B2K",
        "BLACKPINK",
        "BTS",
        "CMAT",
        "DEV",
        "DEVO",
        "DNCE",
        "EMF",
        "EXILE",
        "GBX",
        "JAŸ-Z",
        "KATO",
        "KISS",
        "LEN",
        "LFO",
        "LMFAO",
        "MARUV",
        "MC5",
        "MGMT",
        "MUTO",
        "N.W.A",
        "NF",
        "OMC",
        "OMI",
        "PARTYNEXTDOOR",
        "PSY",
        "R A Y",
        "SCANDAL",
        "SOUL ARCHIVE ROOM",
        "SZA",
        "UGK",
        "WALK THE MOON",
        "XXXTENTACION",
        "YUNGBLUD",
        "ZAYN",
    }
)

# Lowercased for lookup, since a tag arrives in whatever case it likes.
_PROTECTED_CASING_LOOKUP: dict[str, str] = {name.lower(): name for name in PROTECTED_ARTIST_CASING}


# Short words that stay lowercase in title-case (MusicBrainz standard)
_LOWERCASE_WORDS: frozenset[str] = frozenset(
    {
        # Articles
        "a",
        "an",
        "the",
        # Conjunctions
        "and",
        "but",
        "or",
        "nor",
        "for",
        "so",
        "yet",
        # Prepositions
        "at",
        "by",
        "in",
        "of",
        "on",
        "to",
        "up",
        "as",
        "if",
        "vs",
        # Common in music titles
        "feat",
        "ft",
        "with",
        "from",
        "into",
        "onto",
        "upon",
        "n",
        "n'",  # Rock 'n' Roll
    }
)

# Words that should stay ALL CAPS (acronyms, special terms)
_KEEP_CAPS: frozenset[str] = frozenset(
    {
        # Acronym band names that flattening exposed on 2026-09-05.
        # normalize's own verify_effect reported nine stored artist names
        # that "would still change if normalized again"; ABBA was one, and
        # it had been sitting in the library correct-but-unprotected. A
        # wholly-uppercase token cannot be told from a shouted word by any
        # rule -- LIVE, CREW and BAND are just as short and just as
        # uppercase -- so single-word acronyms belong on this list, decided
        # one at a time, and not in a heuristic.
        "ABBA",
        "ZZ",
        "KLF",
        "MF",
        "AC",
        "DC",
        "AC/DC",
        # Hyphenated forms added 2026-08-21. The slash forms alone were not
        # enough, because Sanitize rewrites "/" to "-" for filesystem safety
        # BEFORE Normalize runs -- so by the time the name reached this
        # lookup it was "AC-DC", which was not in the set, and it got
        # title-cased to "Ac-dc" on 92 files. The two stages were each
        # behaving correctly in isolation; the bug lived in the handoff.
        # Grey's call on the separator: hyphen, whatever is easiest on Linux.
        "AC-DC",
        "JAY-Z",
        "RUN-DMC",
        "D-A-D",
        "XL",  # XL Recordings -- also a Roman-numeral false friend (see below)
        "ACDC",
        "USA",
        "UK",
        "NYC",
        "LA",
        "DJ",
        "MC",
        "DMX",
        "REM",
        "INXS",
        "ELO",
        "OMD",
        "UB40",
        "TLC",
        "SWV",
        "II",
        "III",
        "IV",
        "V",
        "VI",
        "VII",
        "VIII",
        "IX",
        "X",  # Roman numerals
        "BMW",
        "UFO",
        "TV",
        "FM",
        "AM",
        "LP",
        "EP",
        "CD",
    }
)

# Special patterns to preserve
_SPECIAL_PATTERNS = [
    # 'n' combinations
    (re.compile(r"\b([Rr])ock\s*[''`]?\s*[Nn]\s*[''`]?\s*[Rr]oll\b"), r"\1ock 'n' Roll"),
    (re.compile(r"\bR\s*[''`&]\s*B\b", re.IGNORECASE), "R&B"),
    # Common abbreviations
    # A bare "feat" is Little Feat: only "feat." is the credit word.
    (re.compile(r"\bFt\b\.?", re.IGNORECASE), "feat."),
    (re.compile(r"\bFeat\.", re.IGNORECASE), "feat."),
]


# ── Normalisation helpers ──────────────────────────────────────────────────────


def _move_article_to_suffix(name: str) -> str:
    """
    Move leading article to suffix for canonical storage (ORPHEUS-style).

    Examples:
      "The Beatles"     → "Beatles, The"
      "the Beatles"     → "Beatles, The" (case-insensitive match; the
                           suffix article is always emitted in its
                           canonical capitalized form regardless of input
                           casing, per the uniform-capitalization
                           convention -- matches artist_consolidate.py's
                           _smart_title() fix for the same ", The" vs
                           "(the)" convention)
      "A Tribe Called Quest" → "Tribe Called Quest, A"
      "An American Band" → "American Band, An"
      "Beatles, The"    → "Beatles, The" (already correct, unchanged)
      "Refused"         → "Refused" (no article, unchanged)

    This enables proper alphabetical sorting: "Beatles, The" sorts under B, not T.
    """
    s = name.strip()

    # Real stylized band name (De La Soul, Los Lobos, etc.) -- the
    # leading word looks like an article but isn't. Must be checked
    # before the suffix-format check below, since a protected name could
    # coincidentally also match _ARTICLE_SUFFIX_RE/_ARTICLE_COMMA_RE.
    if s.lower() in ARTICLE_LOOKALIKE_ARTISTS:
        return s

    # Canonical ", The" suffix -- already correct, leave alone.
    if _ARTICLE_COMMA_RE.search(s):
        return s

    # Parenthetical "(the)" suffix. This is a real but WRONG form -- scope
    # doc §5 confirms ", The" is the convention and "(the)" was the source
    # of a three-times-regressed bug. Previously both regexes were OR'd
    # into a single "already has suffix format, return as-is" check, so a
    # "(the)" artist was classified as already-correct and passed through
    # untouched forever: Normalize could never fix it, because Normalize
    # believed there was nothing to fix. Confirmed live 2026-08-21 --
    # 1,262 archive rows across 203 distinct artists ("Archies (the)",
    # "5th Dimension (the)", "Animals (the)", ...) sitting in the wrong
    # form, versus 4,498 rows correctly in ", The". Convert instead of
    # accepting.
    m = _ARTICLE_SUFFIX_RE.search(s)
    if m:
        base = _ARTICLE_SUFFIX_RE.sub("", s).strip()
        # The base may already carry the canonical suffix -- the documented
        # double form "Beatles, The (the)". Strip the redundant parenthetical
        # and stop, rather than stacking a second article onto it.
        if _ARTICLE_COMMA_RE.search(base):
            return base
        base = base.rstrip(",").strip()
        if not base:
            return s
        return f"{base}, {m.group(1).capitalize()}"

    # Check for leading article, case-insensitively. Confirmed live-data
    # bug (2026-08-16): the original `s.startswith(f"{article} ")` check
    # is case-sensitive, so it silently skipped every lowercase-leading-
    # article artist -- "the Chieftains", "the Band", "the Bangles", and
    # 15 others found completely unfixed after a live Normalize run
    # (`Fixed: 0 artist(s)` despite 18 distinct affected artists in the
    # data).
    articles = [
        "The",
        "A",
        "An",
        "Le",
        "La",
        "Les",
        "El",
        "Los",
        "Las",
        "De",
        "Het",
        "Een",
        "Die",
        "Das",
        "Ein",
        "Eine",
    ]

    for article in articles:
        prefix = f"{article} "
        if s[: len(prefix)].lower() == prefix.lower() and len(s) > len(article) + 1:
            # Found leading article - move to suffix, canonical casing
            rest = s[len(article) :].strip()
            return f"{rest}, {article}"

    return s


def _is_all_caps(s: str) -> bool:
    """
    Return True if the string contains letters and they are ALL uppercase.
    Ignores numbers, punctuation, and strings with no letters.
    """
    letters = [c for c in s if unicodedata.category(c).startswith("L")]
    return bool(letters) and all(c.isupper() for c in letters)


def _smart_title_case(s: str) -> str:
    """
    Convert a string to MusicBrainz-style title case.

    Rules:
    - First word always capitalized
    - Last word always capitalized
    - Short prepositions/articles stay lowercase (unless first/last)
    - Preserve ALL-CAPS acronyms (AC/DC, USA, etc.)
    - Special patterns (Rock 'n' Roll, R&B, feat.)
    - Roman numerals stay uppercase
    """
    # Apply special patterns first
    result = s
    for pattern, replacement in _SPECIAL_PATTERNS:
        result = pattern.sub(replacement, result)

    words = result.split()
    if not words:
        return s

    processed = []
    for i, word in enumerate(words):
        # Clean word (remove surrounding punctuation for checking)
        clean = word.strip("\"'()[]{}.,!?;:-")
        upper_clean = clean.upper()

        # Dotted abbreviation ("U.S.A.", "R.E.M.") -- checked on the raw word,
        # before the punctuation-stripped lookups below, since stripping the
        # trailing period is exactly what used to break these.
        if _DOTTED_ABBREV_RE.match(word):
            processed.append(word.upper())
            continue

        # Check if it's an acronym/special term that should stay caps
        if upper_clean in _KEEP_CAPS:
            processed.append(word.replace(clean, upper_clean))
            continue

        # Capitalisation the source already carries is a spelling decision,
        # not sloppiness -- keep it rather than requiring an allowlist entry.
        #
        # _KEEP_CAPS is 40 hand-written entries, so every acronym nobody
        # thought of was silently flattened: ABBA -> Abba, ZZ -> Zz,
        # KLF -> Klf. Found 2026-09-05 by normalize's own verify_effect,
        # which reported nine stored artist names that "would still change
        # if normalized again" -- ABBA among them. The same flaw in
        # artist_consolidate._smart_title would have rewritten 202 artists
        # across 477 tracks the same day.
        #
        # MIXED-CASE only. An interior capital in a word that is not wholly
        # uppercase is unambiguous: McKennitt, DeBarge, T-Bone, iZombie.
        #
        # A wholly-uppercase word is NOT decidable by rule, and the first
        # version of this fix got that wrong: "short and all-caps means
        # acronym" preserved ABBA and ZZ correctly but also left "2 LIVE
        # CREW" and "SHOUTING BAND NAME" untouched, because LIVE, CREW,
        # BAND and NAME are equally short and equally uppercase. Nothing in
        # the token separates an acronym from a shouted word, so those stay
        # with _KEEP_CAPS, where a human decides one at a time -- and the
        # acronyms that flattening exposed are added to it below.
        if clean and not clean.isupper() and any(ch.isupper() for ch in clean[1:]):
            processed.append(word)
            continue

        # Roman numeral of any magnitude, excluding the real-word collisions
        # in _ROMAN_FALSE_FRIENDS. Only applied when the source token is
        # already all-caps -- a lowercase "mix"/"did" must never be promoted
        # to uppercase just because it happens to parse as a numeral.
        if (
            clean
            and clean.isupper()
            and upper_clean not in _ROMAN_FALSE_FRIENDS
            and _ROMAN_NUMERAL_RE.match(upper_clean)
        ):
            processed.append(word.replace(clean, upper_clean))
            continue

        # First or last word always capitalized
        if i == 0 or i == len(words) - 1:
            processed.append(word.capitalize())
            continue

        # Check if it's a lowercase word; a bare "Feat" is Little Feat, only
        # "feat." is the credit word.
        if clean.lower() in _LOWERCASE_WORDS and not (clean.lower() == "feat" and "." not in word):
            processed.append(word.lower())
            continue

        # Default: capitalize
        processed.append(word.capitalize())

    return " ".join(processed)


def _normalise_artist(artist: str) -> str | None:
    """
    Return corrected artist string, or None if no change needed.
    Order: caps fix first, then article move to suffix.
    """
    fixed = artist

    # A name whose casing MusicBrainz confirms is canonical is returned in
    # THAT casing and never title-cased. Checked before the all-caps fix,
    # which is the step that produced 'Tlc', 'Sza' and 'N.w.a' -- and those
    # are what the library is filed under. See PROTECTED_ARTIST_CASING.
    protected = _PROTECTED_CASING_LOOKUP.get(fixed.lower())
    if protected is not None:
        return protected if protected != artist else None

    # Fix ALL-CAPS first
    if _is_all_caps(fixed):
        fixed = _smart_title_case(fixed)

    # Canonicalise the article, then put it back in FRONT.
    #
    # The suffix pass still runs, and has to: it is the step that cleans the
    # junk spellings -- "Archies (the)", "Beatles, The (the)" -- into one
    # shape, and the step that honours PROTECTED_ARTIST_NAMES, so "De La
    # Soul" and "Los Lobos" come through it untouched rather than being
    # split. Only the landing place changed.
    #
    # Before 2026-09-16 the suffix form was the result, and archive.artist
    # held "Beatles, The". That is right for a folder and wrong for the one
    # field every external service reads: 376 of 839 cached lookup misses
    # were in `X, The` form and 0 of 2,158 hits were. The sort form still
    # exists in the two places that want it -- the folder path
    # (organize.py) and the `soar` tag (tagger.py) -- both of which derive
    # it themselves and are unaffected by this.
    #
    # Leaving this line as it was would have undone the 1,914-row migration
    # of 2026-09-16 on the next normalize run, one row at a time, which is
    # the quiet kind of regression: doctor goes green, then drifts red with
    # nobody having changed anything.
    from ..artist_form import natural_form

    fixed = natural_form(_move_article_to_suffix(fixed))

    # Every word capitalised, LAST, so nothing above can undo it (Grey,
    # 2026-09-25; see title_case.every_word_capitalised).
    fixed = every_word_capitalised(fixed)

    return fixed if fixed != artist else None


def _normalise_title(value: str) -> str | None:
    """A song title: the ALL-CAPS repair, then every word capitalised."""
    fixed = _smart_title_case(value) if _is_all_caps(value) else value
    fixed = every_word_capitalised(fixed)
    return fixed if fixed != value else None


def stored_artist(name: str) -> str:
    """An artist name exactly as Normalize stores it.

    The ONE final form. Every step that writes archive.artist -- the canon
    pass, consolidation, the Various Artists fix, the composer step -- writes
    this, or Normalize changes it on the next run and that step changes it
    back. A partial copy of the rule is not enough: each one that applied
    only the every-word capitals still fought Normalize over protected
    spellings ("WALK THE MOON") and the ALL-CAPS repair (cloud review of #38).
    """
    return (_normalise_artist(name) or name) if name else name


def stored_title(title: str) -> str:
    """A song title exactly as Normalize stores it. See stored_artist."""
    return (_normalise_title(title) or title) if title else title


def _normalise_album(value: str) -> str | None:
    """An album: the house title case -- "Back in Black", not "Back In Black".

    Grey, 2026-12-01, reversing his 2026-10-11 every-word ruling: albums take
    title case again, in tags and folders, so the two spellings of one album
    cannot sit side by side as two folders in a car list. The rule and its
    guards live in title_case.album_title_case; this is the only place an
    album is spelled, so the stage, `stored_album` (album_fill) and the
    idempotence check cannot disagree.

    Not the ALL-CAPS repair titles get: an album written in capitals is
    nearly always written so on purpose -- RAM, OU812, CSN, X&Y, BEYONCÉ,
    SOUR, DAMN. -- and the repair turned all 23 live ones into "Ram",
    "Ou812", "Csn", undoing Grey's 2026-10-06 fixes (pre-merge review of
    #190). album_title_case only ever raises a first letter or lowers a
    minor word, and leaves an all-caps word alone.

    One exception, and it is a file rather than a rule: an album listed in
    MetaData/album_case.tsv is stored with the spelling the file gives
    (Grey, 2026-12-01: "Never a Dull Moment" is lower-case on the record
    and stays that way). Applied last, because it overrides the line above.
    """
    fixed = album_title_case(value)

    from ..album_case import pinned_album

    pinned = pinned_album(value)
    if pinned is not None:
        fixed = pinned

    return fixed if fixed != value else None


def stored_album(album: str) -> str:
    """An album exactly as Normalize stores it. See stored_artist."""
    return (_normalise_album(album) or album) if album else album


# ── Stage ─────────────────────────────────────────────────────────────────────


class NormalizeStage(BaseStage):
    """
    Normalize — article-suffix fix + ALL-CAPS repair for archive metadata.
    """

    @classmethod
    def plan_candidates(cls, conn, cfg) -> tuple[int, str]:
        """Rows this stage would act on. Read-only; see planner.py."""
        scope = scope_sql(conn)
        n = conn.execute(
            f"SELECT COUNT(*) FROM archive WHERE status='CATALOGUED'{scope}"
        ).fetchone()[0]
        what = "rows whose artist, title or album would be normalised"
        if scope:
            what = "rows in the --only-file batch whose artist, title or album would be normalised"
        return int(n), what

    NAME = "normalize"

    # ── Effect verification ───────────────────────────────────────────────────

    def verify_effect(self, ctx: RunContext, result: StageResult) -> list[str]:
        """Assert idempotence: re-normalising a stored name must not change it.

        This is the strongest post-condition available here and the cheapest
        to check -- no file I/O, just the pure functions over DISTINCT
        artists. If normalising a stored value would still change it, the
        stage left work undone, whatever its change count claims.

        It also pins the guards. "AC/DC" and the other protected names
        must survive untouched; when sanitize was applying path rules to
        metadata, "AC/DC" became "Ac-dc" on 92 files precisely because a
        normalisation ran over a name it no longer recognised. A check that
        the output is a fixed point catches that on the next pass instead of
        letting it compound.
        A batch is checked as a batch. `--only-file` limits this post-condition
        to the rows the run was scoped to: otherwise the first 10-row batch
        would be failed by the 1,313 albums the rule has not reached yet, and
        the check would say "the stage left work undone" about work the batch
        was never asked to do.
        """
        scope = scope_sql(ctx)
        rows = ctx.conn.execute(
            "SELECT DISTINCT artist FROM archive "
            f"WHERE status='CATALOGUED' AND artist IS NOT NULL AND trim(artist)!=''{scope}"
        ).fetchall()
        unstable = []
        for r in rows:
            again = _normalise_artist(r["artist"])
            if again is not None and again != r["artist"]:
                unstable.append((r["artist"], again))
        problems = []
        if unstable:
            shown = ", ".join(f"{a!r}→{b!r}" for a, b in unstable[:3])
            problems.append(
                f"{len(unstable)} stored artist name(s) would still change if normalized "
                f"again, after normalize claimed {result.files_changed} change(s): {shown}"
            )
        # Titles too, since this stage rewrites them (2026-09-25).
        titles = ctx.conn.execute(
            "SELECT DISTINCT title FROM archive "
            f"WHERE status='CATALOGUED' AND title IS NOT NULL AND trim(title)!=''{scope}"
        ).fetchall()
        loose = [(r["title"], t) for r in titles if (t := _normalise_title(r["title"])) is not None]
        if loose:
            shown = ", ".join(f"{a!r}→{b!r}" for a, b in loose[:3])
            problems.append(
                f"{len(loose)} stored title(s) would still change if normalized again: {shown}"
            )
        # And albums, since 2026-10-11.
        albums = ctx.conn.execute(
            "SELECT DISTINCT album FROM archive "
            f"WHERE status='CATALOGUED' AND album IS NOT NULL AND trim(album)!=''{scope}"
        ).fetchall()
        loose_albums = [
            (r["album"], a) for r in albums if (a := _normalise_album(r["album"])) is not None
        ]
        if loose_albums:
            shown = ", ".join(f"{a!r}→{b!r}" for a, b in loose_albums[:3])
            problems.append(
                f"{len(loose_albums)} stored album(s) would still change if normalized again: "
                f"{shown}"
            )
        return problems

    # ── Validate ──────────────────────────────────────────────────────────────

    def validate(self, ctx: RunContext) -> None:
        count = ctx.conn.execute(
            "SELECT COUNT(*) FROM archive WHERE status='CATALOGUED'"
        ).fetchone()[0]
        logger.info("[normalize] %d CATALOGUED row(s) to inspect", count)

    # ── Shared logic ──────────────────────────────────────────────────────────

    def _normalize(self, ctx: RunContext, dry_run: bool) -> StageResult:
        result = self._make_result(dry_run=dry_run)

        # --only-file: one batch, not the library. See only_files.py for why
        # the scope is a temp table rather than an IN list.
        scope = scope_sql(ctx)
        rows = ctx.conn.execute(
            f"""
            SELECT file_path, artist, title, album
            FROM archive
            WHERE status = 'CATALOGUED'
              AND (artist IS NOT NULL OR title IS NOT NULL OR album IS NOT NULL){scope}
            ORDER BY file_path
            """
        ).fetchall()

        artist_fixed = 0
        title_fixed = 0
        album_fixed = 0

        for row in rows:
            result.files_processed += 1
            fp = row["file_path"]
            changed = False

            artist = row["artist"] or ""
            title = row["title"] or ""
            album = row["album"] or ""

            new_artist = _normalise_artist(artist) if artist else None
            new_title = _normalise_title(title) if title else None
            new_album = _normalise_album(album) if album else None

            if new_artist:
                logger.info("[normalize] artist  %r → %r  (%s)", artist, new_artist, fp)
                if not dry_run:
                    ctx.conn.execute(
                        "UPDATE archive SET artist=? WHERE file_path=?",
                        (new_artist, fp),
                    )
                    ctx.log_event(
                        "NORMALIZE_ARTIST",
                        file_path=fp,
                        old_value=artist,
                        new_value=new_artist,
                        stage=self.NAME,
                    )
                artist_fixed += 1
                changed = True

            if new_title:
                logger.info("[normalize] title   %r → %r  (%s)", title, new_title, fp)
                if not dry_run:
                    ctx.conn.execute(
                        "UPDATE archive SET title=? WHERE file_path=?",
                        (new_title, fp),
                    )
                    ctx.log_event(
                        "NORMALIZE_TITLE",
                        file_path=fp,
                        old_value=title,
                        new_value=new_title,
                        stage=self.NAME,
                    )
                title_fixed += 1
                changed = True

            if new_album:
                logger.info("[normalize] album   %r → %r  (%s)", album, new_album, fp)
                if not dry_run:
                    ctx.conn.execute(
                        "UPDATE archive SET album=? WHERE file_path=?",
                        (new_album, fp),
                    )
                    ctx.log_event(
                        "NORMALIZE_ALBUM",
                        file_path=fp,
                        old_value=album,
                        new_value=new_album,
                        stage=self.NAME,
                    )
                album_fixed += 1
                changed = True

            if changed:
                result.files_changed += 1

            if result.files_processed % _COMMIT_EVERY == 0 and not dry_run:
                ctx.conn.commit()
                logger.info("[normalize] checkpoint %d", result.files_processed)

        prefix = "Would fix" if dry_run else "Fixed"
        result.notes.append(
            f"{prefix}: {artist_fixed} artist(s), {title_fixed} title(s), {album_fixed} album(s)."
        )

        ctx.record_stage(result)
        return result

    # ── Dry run / Run ─────────────────────────────────────────────────────────

    def dry_run(self, ctx: RunContext) -> StageResult:
        return self._normalize(ctx, dry_run=True)

    def run(self, ctx: RunContext) -> StageResult:
        return self._normalize(ctx, dry_run=False)
