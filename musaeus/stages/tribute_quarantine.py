#!/usr/bin/env python3
"""
MUSAEUS — Junk Stage (in Act 1 since 2026-09-01; arrivals only)

Detects tribute-band/karaoke/meditation/ASMR-type content and deletes it.
Ported from ORPHEUS's orpheus_junk_quarantine.py, per tonight's ORPHEUS
salvage audit. Standalone, matching the Ghost/Permissions/BPM precedent.

What changed on 2026-12-06 (Grey): the REVIEW/ folder is gone. The stage
used to move junk into REVIEW/TRIBUTE_REMOVED and keep a manifest and a
restore script. It now deletes the file, because the folder was a check
Grey no longer needs. Two records replace the restore script:

  - RUNS/LOGS/junk_deleted_<stamp>_<run id>.csv names every file, its
    reason, and the original it named, written before the first unlink.
  - MetaData/TuneMyMusic.csv gains the original a knock-off imitates --
    the wanted list, so the real recording can be found again. Sleep and
    meditation noise names no original and adds nothing.

The row keeps a DELETED tombstone and the audio hash goes on the deny
list, so the same junk is refused if it is ingested again -- unless no
hash was recorded, or another file still holds that audio (the mechanics
live in stages/_guards.py, shared with HoldExpiryStage).

Design notes kept from the original:
  - DB-row-driven (archive table, status='CATALOGUED'), not a directory
    walk -- matches every other MUSAEUS stage's convention.
  - Detection reads archive.artist/title/album directly (already
    populated by Scholar), not re-parsed from folder names or re-read
    from file tags on every scan -- MUSAEUS already has this data.
  - Resumability is automatic via the status transition -- once a row
    leaves 'CATALOGUED' it stops matching future scans, same as
    DupeResolverStage. No extra timestamp column needed.
  - Detection patterns (JUNK_*_PATTERNS / KNOWN_JUNK_ARTISTS /
    PROTECTED_ARTISTS) ported verbatim, including ORPHEUS's own inline
    commentary on why specific protected-artist entries exist -- these
    are hand-tuned against real false positives from actual ORPHEUS test
    runs, not something to second-guess or "clean up" while porting.
"""

from __future__ import annotations

import contextlib
import csv
import logging
import os
import re
import sqlite3
import unicodedata
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

from ..artist_form import comparison_key
from ..brackets import strip_bracketed
from ..context import RunContext, StageResult, elision
from ..db import deny_hash, ensure_deny_list, open_hash_index
from ..wanted_list import strip_label_suffix, wanted_pairs
from ._guards import (
    DIFFERENT_RECORDING,
    another_row_holds_it,
    identity_is_fallback,
    identity_problem,
)
from .base import BaseStage

logger = logging.getLogger(__name__)

# ── Junk detection patterns (ported verbatim from orpheus_junk_quarantine.py) ──

JUNK_ARTIST_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\bkaraoke\b", re.IGNORECASE),
    re.compile(r"\btribute\b", re.IGNORECASE),
    re.compile(r"\bsleep\b", re.IGNORECASE),
    re.compile(r"\bmeditation\b", re.IGNORECASE),
    re.compile(r"\bhypnos[ie]s\b", re.IGNORECASE),
    re.compile(r"\brelaxation\b", re.IGNORECASE),
    re.compile(r"\bhealing\b", re.IGNORECASE),
    re.compile(r"\bsound bath\b", re.IGNORECASE),
    re.compile(r"\bwhite noise\b", re.IGNORECASE),
    re.compile(r"\bbrown noise\b", re.IGNORECASE),
    re.compile(r"\bpink noise\b", re.IGNORECASE),
    re.compile(r"\basmr\b", re.IGNORECASE),
    re.compile(r"\bre-?record", re.IGNORECASE),
    re.compile(r"\bpiano covers?\b", re.IGNORECASE),
    # A piano-cover product credited beside the real artists: "Uptown Funk
    # (Piano Version)" by "Mark Ronson, Bruno Mars, Jeff Bhasker, Piano Music
    # Masters" was catalogued (batch 3, 2026-10-25).
    re.compile(r"\bpiano (music )?masters\b", re.IGNORECASE),
]

JUNK_TITLE_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"karaoke version", re.IGNORECASE),
    re.compile(r"in the style of", re.IGNORECASE),
    re.compile(r"originally performed", re.IGNORECASE),
    re.compile(r"made famous by", re.IGNORECASE),
    # Two more product phrasings that reached the hold on 2026-11-07: Party
    # Tyme "Shop Around (Made Popular By Smokey Robinson)" (caught only by
    # its artist name) and "Backing Version" tracks.
    re.compile(r"made popular by", re.IGNORECASE),
    re.compile(r"backing version", re.IGNORECASE),
    re.compile(r"instrumental version", re.IGNORECASE),
    re.compile(r"backing track", re.IGNORECASE),
    # "tribute" was in the ARTIST and ALBUM lists but not this one, so a
    # knock-off that named itself only in the title walked straight in.
    # Measured 2026-09-06: "Bad To The Bone - George Thorogood and The
    # Destroyers Tribute" (artist "Classic Blues Tones"), "In the End
    # (Piano Tribute to Linkin Park)" (artist "Scott D. Davis") and
    # "Whole Lotta Love - a Tribute to Led Zeppelin" (artist "Led
    # Zepagain") were all CATALOGUED. None of their artist names contains
    # a trigger word, and Grey had to find them by eye.
    re.compile(r"\btribute\b", re.IGNORECASE),
    # "Piano Covers" style products. Deliberately NOT a bare "cover":
    # measured on the same pass, "cover version" alone would have
    # quarantined Bruce Springsteen and Morse/Portnoy/George performing
    # covers of their own choosing. A cover BY A REAL ARTIST is music;
    # a cover-product is not, and "piano cover" is the form the products
    # in this library actually use.
    re.compile(r"\bpiano cover\b", re.IGNORECASE),
]

# Grey, 2026-10-31: "No medley in my library moving forward ... all". A title
# saying "Medley", or songs joined by "/" outside a label ("Kodachrome /
# Maybellene"); never "(Live/Edit)", "24/7", or an opera act ("Dido And Aeneas /
# Act 3"). The medleys already filed stay: this stage reads arrivals only.
_MEDLEY_RE = re.compile(r"\bmedley\b", re.IGNORECASE)
_WORD_RE = re.compile(r"[^\W\d_]{2,}")
_CLASSICAL_RE = re.compile(
    r"\b(?:act|scene|op\.|bwv|hwv|rv|k\.|z\.?)\s*(?:\d|[ivx]+\b)", re.IGNORECASE
)
#: A score cue is not a song. "Main Title / (I) Get Lost" (Eric Clapton, The
#: Story of Us) is one soundtrack track, not a medley: trial t1000b set it
#: aside on 2026-12-13. "Main Title", "End Credits" and "Opening Theme"
#: name a cue; a slash joining one to a song does not join two songs.
_CUE_LABEL_RE = re.compile(
    r"^(?:main|end|opening|closing|title|credit|credits)\s+"
    r"(?:title|titles|theme|themes|credit|credits|music|score)\b"
    r"|^(?:prologue|epilogue|overture|prelude|interlude|finale|suite)\b",
    re.IGNORECASE,
)
# One song each (Grey's test vault, 2026-11-04): "Jesus in 3/4 Time" (a time
# signature) and "What Goes Around.../...Comes Around" (one line carried on).
_NOT_A_JOIN_RE = re.compile(
    r"(?<=\d)/(?=\d)|(?:(?<=\.\.\.)|(?<=\u2026))\s*/|/(?=\s*(?:\.\.\.|\u2026))"
)


def is_medley(title: str) -> bool:
    """True for a medley title (see _MEDLEY_RE above)."""
    t = title or ""
    # "Song - Live/Edit" is a label, not two songs (CodeRabbit, review of #271).
    parts = _NOT_A_JOIN_RE.sub(" ", strip_label_suffix(strip_bracketed(t))).split("/")
    score_cue = any(_CUE_LABEL_RE.search(p.strip()) for p in parts)
    joined = len(parts) > 1 and all(_WORD_RE.search(p) for p in parts) and not score_cue
    return bool(_MEDLEY_RE.search(t) or (joined and not _CLASSICAL_RE.search(t)))


JUNK_ALBUM_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\bkaraoke\b", re.IGNORECASE),
    re.compile(r"\btribute\b", re.IGNORECASE),
    re.compile(r"\bmeditation\b", re.IGNORECASE),
    re.compile(r"\bsleep\b", re.IGNORECASE),
    re.compile(r"\bhypnos", re.IGNORECASE),
    # Word-ended: a bare \brelax matched "Relaxin' with the Miles Davis
    # Quintet" (review of #86, 2026-10-07).
    re.compile(r"\brelax(es|ed|ing|ation)?\b", re.IGNORECASE),
]

KNOWN_JUNK_ARTISTS: frozenset[str] = frozenset(
    {
        "karaoke channel",
        "hit tunes karaoke",
        "monster karaoke",
        "michael sealey",
        "lauren ostrowski fenton",
        "guided meditation guru",
        "healing vibrations",
        "michelle's sanctuary",
    }
)

# Protected REAL artists -- never quarantine even if title/album matches a
# pattern. Checked first, always wins. Ported verbatim, including
# ORPHEUS's own reasoning per entry (real false positives caught in
# actual ORPHEUS test runs, not hypothetical).
PROTECTED_ARTISTS: frozenset[str] = frozenset(
    {
        # Artists on tribute COMPILATION albums (they didn't make the tribute)
        "louis armstrong",
        "neil young",
        "garth brooks",
        "merle haggard",
        "spirit",
        "blondie",
        "led zeppelin",
        # Was a bare "jan", which protected every artist with those three
        # letters anywhere in the name. The canonical form is what the
        # artist canon settles on, so protect that instead (Grey,
        # 2026-09-01) -- "Dean" -> "Jan & Dean" is an open canon item.
        "jan & dean",
        "mary wells",
        "refreshments",
        "monks",
        "thomas d'arcy",
        "big blues corp city",
        # Real artists who performed AT a tribute, which the title records.
        # Both were CATALOGUED and correct on 2026-09-06 when `tribute` was
        # added to the title patterns above; this list is what keeps a
        # broader rule from costing real music. Springsteen's is
        # "(Your Love Keeps Lifting Me) Higher and Higher [With Darlene
        # Love, John Fogerty, Sam Moore, Billy Joel And Tom Morello]
        # [A Tribute To Jackie Wilson]" -- a genuine performance by six
        # named artists, not a knock-off of one.
        "bruce springsteen",
        "three tenors, los angeles music center opera chorus, the",
        # Real artists whose SONG TITLES contain trigger words
        "sleep",  # Sleep is a legitimate doom metal band
        "sleep token",  # Sleep Token is a legitimate rock band
        "the healing",  # Could be a real band
        "big sleep",  # Irish band
    }
)


#: PROTECTED_ARTISTS keyed the same way the incoming artist will be.
#:
#: The 2026-09-01 version article-stripped only the ARTIST and compared it
#: against the raw list, so a band called "Healing, The" reduced to
#: "healing", missed the protected entry "the healing", and was
#: quarantined as junk. Both sides must go through the same transform;
#: deriving the set here is what makes forgetting impossible.
_PROTECTED_KEYS = frozenset(comparison_key(p) for p in PROTECTED_ARTISTS)


#: Patterns that also fit a real artist's own release, so they judge only an
#: artist the library does not hold yet (Grey, 2026-10-23): Randy Crawford's
#: "Street Life" on a "Relaxing ..." compilation, John Lee Hooker's own
#: "(Instrumental Version)". Karaoke and tribute names still count for anyone.
_WEAK_TITLE = {"instrumental version"}
_STRONG_ALBUM = {r"\bkaraoke\b", r"\btribute\b"}


def is_junk(artist: str, title: str, album: str, *, known_artist: bool = False) -> tuple[bool, str]:
    """Check whether a row's metadata matches any junk pattern. Returns
    (is_junk, reason). Protected artists are checked first and always win,
    even against a matching title/album pattern. *known_artist*: the library
    already holds this artist, so the weak patterns are not asked."""
    artist_lower = (artist or "").lower().strip()
    # Match the WHOLE artist name, not a fragment of it.
    #
    # This was `if protected in artist_lower` -- a substring test -- which
    # inverted the list's purpose in both directions. It protected junk:
    # "neil young" shielded "The Neil Young Tribute Band" (4 tracks in the
    # library on 2026-09-01), and "sleep" shielded "Deep Sleep Music
    # Collective". And it made two junk patterns unreachable, since
    # \bsleep\b and \bhealing\b can never fire for an artist the words
    # "sleep" or "the healing" already protect.
    #
    # The entries mean the ARTIST NAMED "Sleep", not everyone with the
    # word in their name. Article forms are normalised because the library
    # stores "Pretenders, The" and MusicBrainz says "The Pretenders".
    #
    # Measured before changing: catches 5 more knock-offs across the 10,446
    # catalogued rows and loses nothing. Real records with a trigger word
    # in the name -- Asleep at the Wheel, Sleeping at Last, ZZ Top's
    # "Sleeping Bag", the Beatles' "I'm Only Sleeping" -- are untouched,
    # because the junk patterns are word-bounded and none of them match.
    if comparison_key(artist) in _PROTECTED_KEYS:
        return False, ""

    for known in KNOWN_JUNK_ARTISTS:
        if known in artist_lower:
            return True, f"known_junk_artist: {artist_lower}"

    for pat in JUNK_ARTIST_PATTERNS:
        if pat.search(artist or ""):
            return True, f"artist_pattern: {pat.pattern}"

    for pat in JUNK_TITLE_PATTERNS:
        if known_artist and pat.pattern in _WEAK_TITLE:
            continue
        if pat.search(title or ""):
            return True, f"title_pattern: {pat.pattern}"

    if is_medley(title):
        return True, "medley"

    for pat in JUNK_ALBUM_PATTERNS:
        if known_artist and pat.pattern not in _STRONG_ALBUM:
            continue
        if pat.search(album or ""):
            return True, f"album_pattern: {pat.pattern}"

    return False, ""


#: Songs Grey put back from REVIEW/TRIBUTE_REMOVED (artist TAB title): never
#: set aside again. "Scarborough Fair / Canticle", hand-kept on 2026-10-31,
#: was caught again as a medley when its Streamrip copy arrived (2026-11-04).
KEEP_FILENAME = "tribute_keep.tsv"


def _keep_key(text: str) -> str:
    """act_key that keeps non-Latin letters: act_key keys "坂本龍一" to ""
    (CodeRabbit, review of #285), and two such songs would share a key."""
    n = unicodedata.normalize("NFKD", comparison_key(text or ""))
    n = re.sub(r"\s*[&+]\s*", " and ", "".join(c for c in n if not unicodedata.combining(c)))
    return re.sub(r"[\W_]", "", n.casefold())


def _song_key(artist: str, title: str) -> tuple[str, str]:
    """One song across spellings: "Scarborough Fair / Canticle" is "...Fair/Canticle"."""
    return _keep_key(artist), _keep_key(strip_bracketed(title or ""))


def _kept_songs(meta_dir: Path | None) -> set[tuple[str, str]]:
    """MetaData/tribute_keep.tsv by _song_key; empty when there is no list.

    A list that exists but cannot be read raises: treating it as empty would
    delete the songs it keeps (CodeRabbit, #369).
    """
    if meta_dir is None or not (path := Path(meta_dir) / KEEP_FILENAME).is_file():
        return set()
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        # An existing list that cannot be read is not an empty list: treating
        # it as empty deletes the songs it keeps (CodeRabbit, #369).
        raise OSError(f"{KEEP_FILENAME} exists but could not be read: {exc}") from exc
    kept = set()
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) < 2 or not fields[0].strip() or not fields[1].strip():
            logger.warning("%s line %d: want artist TAB title, skipped: %r", KEEP_FILENAME, n, line)
            continue
        kept.add(_song_key(fields[0], fields[1]))
    return kept


def _current_tags(path: Path) -> dict[str, str] | None:
    """The file's own artist, title and album, or None when unreadable.

    None is not "no tags": it means the junk rule cannot be re-checked
    against what is really in the file, and the caller keeps it. The row's
    tags are a snapshot taken when the arrival was catalogued, and a title
    Grey corrected afterwards must not be deleted on the old one
    (CodeRabbit, #368).
    """
    try:
        from mutagen import File as MutagenFile  # type: ignore[import-untyped]

        mf = MutagenFile(str(path), easy=True)
    except Exception:  # noqa: BLE001 -- an unreadable tag is not "not junk"
        return None
    if mf is None:
        return None
    tags = mf.tags or {}

    def _t(key: str) -> str:
        value = tags.get(key)
        if isinstance(value, (list, tuple)):
            return str(value[0]).strip() if value else ""
        return str(value).strip() if value else ""

    return {"artist": _t("artist"), "title": _t("title"), "album": _t("album")}


def _classification_problem(  # type: ignore[no-untyped-def]
    conn, meta_dir: Path | None, row: dict
) -> tuple[str, str, dict[str, str] | None]:
    """Why the file's CURRENT tags no longer justify deleting it, or "".

    The junk rule was applied to the row's tags, so a corrected title is
    still matched as the old one. The audio hash proves the file is the one
    checked, and the stat check sees the already-retagged file, so only the
    tags can tell: re-apply the rule to what the file says now. An unchanged
    file that still matches stays eligible (CodeRabbit, #368).

    Returns (problem, reason, tags). *reason* is the rule the current tags
    match, and *tags* is the snapshot that matched, so the wanted line is
    planned from the tags that authorize the delete (CodeRabbit, #369).
    """
    source = Path(row["file_path"])
    tags = _current_tags(source)
    if tags is None:
        return (
            f"the tags in {source.name} could not be read, so the junk rule "
            "cannot be checked against the file",
            "",
            None,
        )
    if _song_key(tags["artist"], tags["title"]) in _kept_songs(meta_dir):
        return ("the file's own tags put it on tribute_keep.tsv", "", tags)
    known = comparison_key(tags["artist"]) in _library_artists(conn)
    matched, reason = is_junk(tags["artist"], tags["title"], tags["album"], known_artist=known)
    if not matched:
        return (
            "the file's own tags no longer match a junk rule; kept so it is "
            "catalogued with what it now says",
            "",
            tags,
        )
    return ("", reason, tags)


def _library_artists(conn) -> set[str]:  # type: ignore[no-untyped-def]
    """Artists the library already holds (filed masters), by comparison key."""
    rows = conn.execute(
        "SELECT DISTINCT artist FROM archive WHERE status='CATALOGUED' "
        "AND finalized_at IS NOT NULL AND artist IS NOT NULL"
    ).fetchall()
    return {comparison_key(r[0]) for r in rows}


def _is_in_archive(path: str | None, root: Path) -> bool:
    """True when the file already sits in the ARCHIVE (ALAC-Archival).

    `finalized_at` is the pipeline's progress mark, and other writers clear it
    (deny_list, restore), so an unstamped row whose bytes are in the ARCHIVE
    was read as an arrival: the stage moved a master out and the 30-day hold
    deleted the only copy (audit 2026-12-01, M12). Where the bytes are is the
    fact this stage needs, and it cannot be cleared by another writer.
    """
    if not path:
        return False
    try:
        Path(path).resolve().relative_to(root.resolve())
    except (OSError, RuntimeError, ValueError):
        # RuntimeError is a symlink loop on Python 3.10-3.12 (3.13 raises
        # OSError): a path that cannot be resolved is outside the archive,
        # and one bad row must not abort the batch.
        return False
    return True


def _find_hold(source: Path, row_id: int) -> Path | None:
    """The hold a crashed delete left next to *source*, if any.

    The isolate rename happens before the unlink; a hard kill in between
    leaves the verified file at .<run>.<id>.deleting and the row's path
    empty. Putting it back lets the next run ask its questions again
    (CodeRabbit, #369).
    """
    try:
        for candidate in source.parent.glob(f".*.{row_id}.deleting"):
            return candidate
    except OSError:
        return None
    return None


def _restore_hold(hold: Path, source: Path) -> bool:
    """Put an isolated file back at the path its row names.

    A delete isolates the entry with a rename so the unlink cannot remove a
    replacement. Any failure after that puts the file back (CodeRabbit,
    #369). Returns False when the path is occupied: the isolated file stays
    at the hold name -- hidden from the library, and not lost -- and the
    caller records that.
    """
    if not hold.exists():
        return True
    if source.exists():
        return False
    try:
        os.rename(hold, source)
    except OSError:
        return False
    return True


def _stat_key(path: Path) -> tuple[int, int, int, int] | None:
    """The identity of the file at *path* right now, or None if it is gone.

    Device and inode catch a replacement (a `cp` writes a new file); size and
    modification time catch an in-place rewrite. A delete must only remove
    the file these were read from (CodeRabbit, #368).
    """
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


class TributeQuarantineStage(BaseStage):
    """
    Detect tribute-band/karaoke/meditation-type content and delete it.

    Wired into Act 1 on 2026-09-01, after VariousArtistsFix and before
    GenreValidate -- see stages/__init__.py for the ordering reasoning.

    Arrivals only. A filed master has been through intake already; removing
    one is a human decision, made with scripts/delete_reviewed_tracks.py.

    Grey, 2026-12-06: the REVIEW/ folder is gone and junk is deleted, not
    set aside. Two things happen before the first unlink. The exact list of
    files goes to RUNS/LOGS/, and a knock-off whose title credits the
    original it imitates puts that original on MetaData/TuneMyMusic.csv (the
    wanted list), so the real recording can be found again. Sleep and
    meditation noise names no original and adds nothing -- it is deleted.

    Each deleted row keeps a DELETED tombstone, and its audio hash goes on
    the deny list, so the same junk cannot be re-ingested by a later batch.
    """

    NAME = "tribute-quarantine"

    #: plan_actions checks each matched file's identity by hashing it: only
    #: `musaeus plan --deep` asks for that. The cheap count is plan_candidates.
    PLAN_ACTIONS_DEEP = True

    #: The list run() wrote for this run. verify_effect checks this exact
    #: path, so another run's list in the same window cannot stand in for a
    #: missing one (CodeRabbit, #368).
    _delete_list_path: Path | None = None

    @classmethod
    def _plan_matches(cls, conn, cfg) -> tuple[list[tuple], int, int]:
        """(row, source, reason) for arrivals the stage would remove.

        The stage's own rules, including the known-artist test (#231). Also
        returns the counts it skips for reasons the caller reports: a matched
        file that is missing on disk, and a matched row with no audio hash
        (the run keeps those until Sentinel records an identity).

        Identity -- does the file still hold the recording the row records --
        is a separate question, because it reads the file.
        """
        rows = [
            r
            for r in conn.execute(
                "SELECT id, file_path, artist, title, album, audio_hash, full_hash FROM archive "
                "WHERE status='CATALOGUED' AND finalized_at IS NULL"
            ).fetchall()
            if not _is_in_archive(r["file_path"], cfg.alac_archive)
        ]
        matches: list[tuple] = []
        missing = 0
        unhashed = 0
        known = _library_artists(conn)
        kept = _kept_songs(cfg.meta_dir)
        for row in rows:
            if _song_key(row["artist"], row["title"]) in kept:
                continue
            matched, reason = is_junk(
                row["artist"] or "",
                row["title"] or "",
                row["album"] or "",
                known_artist=comparison_key(row["artist"] or "") in known,
            )
            if not matched:
                continue
            source = Path(row["file_path"])
            if not source.exists():
                missing += 1
                continue
            if not row["audio_hash"]:
                # The run keeps this one until Sentinel records an identity;
                # a preview must not promise a deletion the run refuses.
                unhashed += 1
                continue
            matches.append((row, source, reason))
        return matches, missing, unhashed

    @classmethod
    def plan_actions(cls, conn, cfg) -> tuple[list[dict[str, str]], str]:
        """List the arrivals this run would delete, with the reason.

        The same checks as the run: a matched row whose path now holds
        another recording is kept, and so is one whose own tags no longer
        match a junk rule, so the preview must not call either a deletion
        (CodeRabbit, #368). It reads every matched file, hence
        `PLAN_ACTIONS_DEEP`.
        """
        matches, missing, unhashed = cls._plan_matches(conn, cfg)
        actions: list[dict[str, str]] = []
        different = 0
        retagged = 0
        unproven = 0
        for row, source, reason in matches:
            if identity_problem(row):
                different += 1
                continue
            # The row's tags are a snapshot: a file whose tags were corrected
            # since the scan no longer matches by what it says now, and the
            # run keeps it for recataloguing (CodeRabbit, #368).
            problem, _reason, _tags = _classification_problem(conn, cfg.meta_dir, row)
            if problem:
                retagged += 1
                continue
            # The run also keeps a match when another row records its audio
            # but that row's file could not be decoded: nothing proves a copy
            # survives, so denying the hash could refuse the survivor
            # (CodeRabbit, #368).
            if another_row_holds_it(conn, row) is None:
                unproven += 1
                continue
            actions.append(
                {
                    "action": "delete",
                    "source": str(source),
                    "destination": "",
                    "reason": reason,
                }
            )
        desc = f"{len(actions)} current arrival(s) matching tribute/junk rules"
        if missing:
            desc += f"; {missing} matching file(s) missing on disk"
        if unhashed:
            desc += f"; {unhashed} matching file(s) have no audio hash yet"
        if different:
            desc += f"; {different} matching file(s) no longer hold the recording their row records"
        if retagged:
            desc += f"; {retagged} matching file(s) no longer match a junk rule by their own tags"
        if unproven:
            desc += (
                f"; {unproven} matching file(s) kept because another row records "
                "their audio but could not be decoded"
            )
        return actions, desc

    @classmethod
    def plan_candidates(cls, conn, cfg) -> tuple[int, str]:
        """Count the arrivals without reading one; `plan --deep` checks them.

        Whether a file still holds its row's recording needs a hash per
        matched file, which is why that check is behind the deep gate. This
        cheaper count must not claim those files would be deleted.
        """
        matches, missing, unhashed = cls._plan_matches(conn, cfg)
        desc = (
            f"{len(matches)} current arrival(s) matching tribute/junk rules; "
            "identity not checked (plan --deep checks it)"
        )
        if missing:
            desc += f"; {missing} matching file(s) missing on disk"
        if unhashed:
            desc += f"; {unhashed} matching file(s) have no audio hash yet"
        return len(matches), desc

    def validate(self, ctx: RunContext) -> None:
        """No external dependency to check -- pure Python regex matching
        against already-populated archive columns."""

    def _get_candidates(self, ctx: RunContext) -> list[dict]:
        """Arrivals only: rows not yet filed as masters.

        This stage runs in Act 1, and it rescanned every CATALOGUED row --
        the filed masters too. On the library of 2026-10-07 that would have
        moved Dean Martin's "I've Grown Accustomed To Her Face" out (album
        "Sleep Warm"), and a master put back by hand was caught again on
        the next Act 1 (review of #86, finding 1). A filed master has been
        through intake already; removing one is a human decision, made
        with scripts/delete_reviewed_tracks.py.

        "Filed" is decided by the file's real path as well: an unstamped row
        whose bytes sit in the ARCHIVE is a master whose progress mark was
        cleared, not an arrival (audit 2026-12-01, M12).
        """
        rows = ctx.conn.execute(
            "SELECT id, file_path, artist, title, album, audio_hash, full_hash FROM archive "
            "WHERE status='CATALOGUED' AND finalized_at IS NULL"
        ).fetchall()
        return [
            dict(r) for r in rows if not _is_in_archive(r["file_path"], ctx.config.alac_archive)
        ]

    def _matches(self, ctx: RunContext) -> tuple[list[dict], list[tuple[dict, str]]]:
        """The arrivals, and those among them that match a junk rule."""
        candidates = self._get_candidates(ctx)
        known = _library_artists(ctx.conn)
        kept = _kept_songs(ctx.config.meta_dir)
        matches: list[tuple[dict, str]] = []
        for row in candidates:
            if _song_key(row.get("artist") or "", row.get("title") or "") in kept:
                continue
            matched, reason = is_junk(
                row.get("artist") or "",
                row.get("title") or "",
                row.get("album") or "",
                known_artist=comparison_key(row.get("artist") or "") in known,
            )
            if matched:
                matches.append((row, reason))
        return candidates, matches

    def _wanted_pairs(
        self,
        ctx: RunContext,
        row: dict,
        reason: str,
        exclude_paths: set[str],
        tags: dict[str, str] | None = None,
    ) -> list[tuple[str, str]]:
        """The originals this knock-off names, as (artist, title) pairs.

        Grey may have retagged the arrival after the scan: the wanted line
        must name the original the file now credits, not the stale row tags
        (CodeRabbit, #368). *tags* is the snapshot that authorized the delete,
        when the caller has one (CodeRabbit, #369).
        """
        source = Path(row.get("file_path") or "")
        if tags is None:
            tags = _current_tags(source)
        artist = tags["artist"] if tags else row.get("artist") or ""
        title = tags["title"] if tags else row.get("title") or ""
        if reason == "medley":
            # Sleep/meditation noise is often titled "Rain / Brown Noise" and
            # matches the medley rule before its album does. Its parts are
            # sounds, not songs; asking TuneMyMusic for "Rain" by a noise
            # artist is noise, so the delete stands and nothing is wanted
            # (CodeRabbit, #368). An empty title keeps the medley rule out of
            # this second look. The known-artist flag is passed exactly as
            # the first look passed it: without it, a real artist's medley on
            # a "Relaxing ..." compilation was called noise and its songs were
            # dropped (CodeRabbit, #368).
            known = comparison_key(artist) in _library_artists(ctx.conn)
            noise, _ = is_junk(artist, "", row.get("album") or "", known_artist=known)
            if noise:
                return []
        return wanted_pairs(
            ctx.conn,
            [
                {
                    "artist": artist,
                    "title": title,
                    "reason": reason,
                }
            ],
            exclude_paths=exclude_paths,
        )

    def _plan_wanted(
        self,
        ctx: RunContext,
        matches: list[tuple[dict, str]],
        exclude_paths: set[str],
    ) -> tuple[dict[int, list[tuple[str, str]]], int]:
        """Work out the originals each knock-off names, without writing them.

        The lines are published only after a file is really unlinked
        (CodeRabbit, #368), but the list is still READ here: an unreadable
        TuneMyMusic.csv must stop the run before the first delete, exactly as
        it did when the lines were written here. The delete-list CSV records
        the planned lines even for a file the loop later keeps.

        Returns ({row id: [(artist, title), ...]}, planned line count).
        """
        # One strict read before anything is planned. The membership helper
        # swallows OSError, so asking it would let the run delete before it
        # knew the list could be read; a missing list is fine, an existing
        # list that cannot be read stops the run like an undecodable one
        # (CodeRabbit, #368).
        csv_path = ctx.config.tunemymusic_csv_path
        if csv_path.exists():
            csv_path.read_text(encoding="utf-8")

        by_row: dict[int, list[tuple[str, str]]] = {}
        named = 0
        for row, reason in matches:
            pairs = self._wanted_pairs(ctx, row, reason, exclude_paths)
            if not pairs:
                continue
            by_row[row["id"]] = pairs
            named += len(pairs)
        return by_row, named

    def _publish_wanted(self, ctx: RunContext, pairs: list[tuple[str, str]], reason: str) -> int:
        """Put a deleted knock-off's originals on the wanted list; count new lines."""
        # Local import: canonicalize pulls in safety/recovery and duration,
        # which this stage does not otherwise need.
        from .canonicalize import want_track

        added = 0
        for artist, title in pairs:
            if want_track(
                ctx.config.tunemymusic_csv_path,
                {"title": title, "artist": artist, "album": "", "file_path": ""},
                f"junk: {reason}",
            ):
                added += 1
        return added

    def _queue_wanted_retry(
        self,
        ctx: RunContext,
        pairs: list[tuple[str, str]],
        reason: str,
        exc: Exception,
    ) -> Path | None:
        """Keep wanted lines that could not be published, for the next run.

        The file was already unlinked, so the delete stands; losing the
        original it named would be a silent gap. The retry file is replayed
        at the start of the next run (CodeRabbit, #368).
        """
        if not pairs:
            return None
        log_dir = ctx.runs_root / "LOGS"
        path = log_dir / f"wanted_retry_{ctx.run_id}.csv"
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            new = not path.exists()
            with open(path, "a", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                if new:
                    writer.writerow(["artist", "title", "reason"])
                for artist, title in pairs:
                    writer.writerow([artist, title, reason])
        except OSError as write_exc:
            logger.warning(
                "[tribute-quarantine] could not queue wanted lines after %s: %s",
                exc,
                write_exc,
            )
            return None
        return path

    def _replay_wanted(self, ctx: RunContext) -> None:
        """Publish wanted lines a previous run could not write.

        Best effort: the list may be Grey's own file and may still be
        unreadable or busy. A retry file that cannot be finished is left in
        place for the next run (CodeRabbit, #368).
        """
        from .canonicalize import want_track

        log_dir = ctx.runs_root / "LOGS"
        if not log_dir.is_dir():
            return
        for path in sorted(log_dir.glob("wanted_retry_*.csv")):
            try:
                with open(path, newline="", encoding="utf-8") as fh:
                    rows = list(csv.DictReader(fh))
                for row in rows:
                    want_track(
                        ctx.config.tunemymusic_csv_path,
                        {
                            "title": row.get("title") or "",
                            "artist": row.get("artist") or "",
                            "album": "",
                            "file_path": "",
                        },
                        row.get("reason") or "junk: retry",
                    )
            except (OSError, UnicodeDecodeError) as exc:
                logger.warning(
                    "[tribute-quarantine] wanted retry left for next run: %s: %s", path, exc
                )
                continue
            try:
                path.unlink()
            except OSError as exc:
                logger.warning("[tribute-quarantine] could not remove %s: %s", path, exc)

    def _defer(self, ctx: RunContext, row: dict, why: str, *, clear_hash: bool = False) -> None:
        """Keep a matched file and send its row back through intake.

        Leaving the row CATALOGUED let Canonicalize and Finalize file a file
        this stage could not check, and the next tribute scan then skipped it
        for ever because it was no longer an arrival (CodeRabbit, #368).
        HASHED is the status Scholar turns back into CATALOGUED: nothing
        downstream files it, and the next run asks the same questions. The
        file itself is not touched.

        When *why* is a different recording at the path, the stored hash
        describes the file that left, not the one there now. It is cleared so
        Sentinel rehashes the replacement and Scholar recatalogues the row with
        its own identity; kept, the next run would compare the same stale hash
        and defer the row for ever, and other stages could see a CATALOGUED row
        whose hash is wrong (CodeRabbit, #368). *clear_hash* says the same
        when the call site knows the file changed but not which recording it
        holds now -- and when a delete failed after the denial was committed,
        so a retry asks the file for its own identity before DenyList acts
        (CodeRabbit, #368).

        The deferral is committed here, not left for the caller. The deletion
        loop rolls back on a failed unlink; an uncommitted deferral would be
        undone with it and a later stage could file a file this one kept
        (CodeRabbit, #368).
        """
        source = Path(row.get("file_path") or "")
        if not source.is_file():
            # It went between the checks; the next run reports it missing.
            return
        if why == DIFFERENT_RECORDING or clear_hash:
            ctx.conn.execute(
                "UPDATE archive SET status = 'HASHED', audio_hash = NULL, "
                "canonicalized_at = NULL, finalized_at = NULL WHERE id = ?",
                (row["id"],),
            )
        else:
            ctx.conn.execute(
                "UPDATE archive SET status = 'HASHED', canonicalized_at = NULL, "
                "finalized_at = NULL WHERE id = ?",
                (row["id"],),
            )
        ctx.log_event(
            "TRIBUTE_DEFERRED",
            file_path=str(source),
            old_value="CATALOGUED",
            new_value="HASHED",
            stage=self.NAME,
            note=why,
        )
        ctx.conn.commit()

    def _deletion_problem(self, ctx: RunContext, row: dict) -> str:
        """Why this file must not go yet -- an empty string means delete.

        Three checks, the same pair HoldExpiryStage uses before it unlinks
        (stages/_guards.py) plus the arrival's own tags:

        The path must still hold the recording the row records. A retry can
        find another file filed under an old row's path; deleting on the old
        tags would delete a stranger.

        The junk rule must still match what the FILE says now. A title Grey
        corrected after the scan is stale in the row, and the audio hash would
        happily confirm it (CodeRabbit, #368).

        The audio must not be denied while another row's FILE still holds it.
        A mislabelled arrival can carry the same audio as a filed master, and
        the master would then be refused on its next rebuild.

        The survival question is asked AGAIN in the delete loop before the
        audio is denied: an earlier unlink in the batch can remove the copy
        that made this answer True (CodeRabbit, #368).
        """
        if not row.get("audio_hash"):
            # Tag matching alone cannot tell the row's recording from a
            # stranger filed at the same path, and there is no hash to check
            # or deny. Defer the delete until Sentinel has recorded one
            # (CodeRabbit, #368).
            return (
                "no audio hash is recorded, so the file cannot be checked; "
                "kept until its identity is known"
            )
        problem = identity_problem(row)
        if problem:
            return problem
        problem, _reason, _tags = _classification_problem(ctx.conn, ctx.config.meta_dir, row)
        if problem:
            return problem
        if another_row_holds_it(ctx.conn, row) is None:
            return (
                "another row records this audio but its file could not be "
                "decoded, so nothing proves a copy survives"
            )
        return ""

    def _write_delete_list(
        self,
        ctx: RunContext,
        matches: list[tuple[dict, str]],
        wanted: dict[int, list[tuple[str, str]]],
    ) -> Path:
        """Write the exact list before anything is deleted.

        Grey's condition on deleting at once rather than holding for 30
        days: the list comes first, so there is always a record of what the
        run set out to delete even though the file itself cannot be
        restored. The delete loop asks the identity question again and keeps
        a file that changed under it; the event log names what actually went.
        """
        log_dir = ctx.runs_root / "LOGS"
        log_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        # The run id makes two runs in the same second distinct; "x" refuses
        # to replace a list that is already on disk. The list is the only
        # record of what went, so a silent overwrite is the one thing it must
        # never do. The numeric suffix covers a caller with no run id.
        base = f"junk_deleted_{stamp}_{ctx.run_id}"
        with ExitStack() as stack:
            for n in range(1000):
                path = log_dir / (f"{base}.csv" if n == 0 else f"{base}_{n}.csv")
                try:
                    fh = stack.enter_context(open(path, "x", newline="", encoding="utf-8"))
                    break
                except FileExistsError:
                    continue
            else:  # pragma: no cover -- 1000 runs in one second is not a real state
                raise RuntimeError(f"could not write a unique delete list in {log_dir}")
            writer = csv.writer(fh)
            writer.writerow(["source", "artist", "title", "album", "reason", "wanted"])
            for row, reason in matches:
                writer.writerow(
                    [
                        row.get("file_path") or "",
                        row.get("artist") or "",
                        row.get("title") or "",
                        row.get("album") or "",
                        reason,
                        "; ".join(
                            f"{artist} - {title}" for artist, title in wanted.get(row["id"], [])
                        ),
                    ]
                )
        return path

    def _reconcile_after_unlink(
        self, ctx: RunContext, row: dict, reason: str, log_path: Path, exc: Exception
    ) -> None:
        """Record a deletion whose commit failed, in a transaction of its own.

        The file is already gone and its denial is durable. The row update
        rolled back with the failed commit, so without this the row would
        read CATALOGUED with no file. GhostStage would eventually find it,
        but the event log and the DELETED tombstone belong to this run
        (CodeRabbit, #368).
        """
        try:
            ctx.log_event(
                "FILE_DELETED",
                file_path=str(row["file_path"]),
                old_value="CATALOGUED",
                new_value="DELETED",
                stage=self.NAME,
                note=(
                    f"{reason}; junk deleted, list {log_path.name}; the first commit failed: {exc}"
                ),
            )
            ctx.conn.execute("UPDATE archive SET status = 'DELETED' WHERE id = ?", (row["id"],))
            ctx.conn.commit()
        except sqlite3.Error as second:
            # GhostStage finds a row whose file is gone; nothing more can be
            # done from here.
            with contextlib.suppress(sqlite3.Error):
                ctx.conn.rollback()
            logger.warning(
                "[tribute-quarantine] could not record the deletion of %s: %s",
                row["file_path"],
                second,
            )

    @staticmethod
    def _list_has_data_rows(path: Path) -> bool:
        """True when *path* holds more than just its header line.

        A header-only delete list names nothing -- it is not a record of
        what went, and `verify_effect` must refuse to seal on it
        (CodeRabbit, #368).
        """
        try:
            with open(path, encoding="utf-8", newline="") as fh:
                reader = csv.reader(fh)
                rows = list(reader)
        except (OSError, UnicodeDecodeError):
            return False
        return len(rows) > 1  # header plus at least one data row

    def _delete_list_for_run(self, ctx: RunContext) -> list[Path]:
        """The delete list this run wrote -- named for this run, not the clock.

        Matching on modification time let another run's list satisfy the
        check in the same window (CodeRabbit, #368). run() records the exact
        path it created; a direct verification (a recovery, or a test) falls
        back to a name that carries this run's id, including the `_<n>`
        collision suffix.

        A header-only list is not returned: it names nothing.
        """
        recorded = self._delete_list_path
        if recorded is not None:
            return [recorded] if recorded.is_file() and self._list_has_data_rows(recorded) else []
        log_dir = ctx.runs_root / "LOGS"
        if not log_dir.is_dir():
            return []
        suffix = f"_{ctx.run_id}"
        out: list[Path] = []
        for p in log_dir.glob("junk_deleted_*.csv"):
            stem = p.stem
            if not (stem.endswith(suffix) or re.fullmatch(rf".*{re.escape(suffix)}_\d+", stem)):
                continue
            if p.is_file() and self._list_has_data_rows(p):
                out.append(p)
        return sorted(out)

    def verify_effect(self, ctx: RunContext, result: StageResult) -> list[str]:
        """Confirm each file went, each row went with it, and a list exists.

        This stage now deletes real music on a regex match, inside Act 1.
        Three things must be true afterwards:

        The file is gone. A delete reported as a success that did not
        happen leaves a CATALOGUED row pointing at junk, and the next run
        tries again for ever.

        The row no longer reads CATALOGUED. Otherwise the library still
        counts a file that is not there.

        The delete list exists for this run. Without it there is no record
        of what went, which is the only safety this stage has now that the
        file itself cannot be got back.
        """
        rows = ctx.conn.execute(
            """
            SELECT file_path FROM events
             WHERE stage = ? AND event_type = 'FILE_DELETED' AND run_id = ?
             ORDER BY id DESC LIMIT 12
            """,
            (self.NAME, ctx.run_id),
        ).fetchall()
        if result.files_changed and not rows:
            return [
                f"stage reported {result.files_changed} deleted file(s) but the "
                f"event log has no FILE_DELETED for this run"
            ]

        problems: list[str] = []
        for r in rows:
            path = Path(r["file_path"])
            if path.exists():
                problems.append(f"file logged as deleted is still on disk: {path.name}")
            # A DELETED tombstone, not merely "no longer CATALOGUED": a ghost
            # row or no row at all loses the record of what was deleted, and
            # a file can be gone with its row still live somewhere else
            # (CodeRabbit, #368).
            row_status = ctx.conn.execute(
                "SELECT status FROM archive WHERE file_path = ? ORDER BY rowid DESC LIMIT 1",
                (str(path),),
            ).fetchone()
            if row_status is None or row_status[0] != "DELETED":
                problems.append(f"{path.name} is gone from disk but has no DELETED row")

        if result.files_changed and not self._delete_list_for_run(ctx):
            problems.append(
                "no delete list in RUNS/LOGS for this run -- files went with no "
                "record of what they were"
            )
        return problems

    def run(self, ctx: RunContext) -> StageResult:
        result = self._make_result(dry_run=False)
        self._delete_list_path = None
        # Lines a previous run could not publish: the file it deleted is
        # already gone, so this is the only chance to record what it named
        # (CodeRabbit, #368).
        self._replay_wanted(ctx)
        try:
            candidates, matches = self._matches(ctx)
        except (OSError, UnicodeDecodeError) as exc:
            # An existing keep list that cannot be read is not an empty one:
            # nothing may be deleted on a guess. Send every arrival back
            # through intake so a later stage cannot file it
            # (CodeRabbit, #369).
            for row in self._get_candidates(ctx):
                self._defer(ctx, row, f"{KEEP_FILENAME} could not be read: {exc}")
            raise

        result.notes.append(f"scanned: {len(candidates)}")
        result.notes.append(f"matched: {len(matches)}")
        if not matches:
            result.notes.append("nothing to do — no junk patterns matched")
            ctx.record_stage(result)
            return result

        # Ask every question before the first unlink, so the list is not
        # written for files this pass already refuses.
        to_delete: list[tuple[dict, str]] = []
        deferred: set[int] = set()
        try:
            for row, reason in matches:
                result.files_processed += 1
                source = Path(row["file_path"])
                if not source.exists():
                    # A hold is a delete a hard kill stopped between the
                    # isolate and the unlink; put it back and ask again
                    # (CodeRabbit, #369).
                    held = _find_hold(source, row["id"])
                    if held is None or not _restore_hold(held, source):
                        result.files_errored += 1
                        result.errors.append(f"{source}: file missing on disk")
                        continue
                problem = self._deletion_problem(ctx, row)
                if problem:
                    result.files_skipped += 1
                    result.notes.append(f"kept: {source.name} -- {problem}")
                    # A whole-file fallback identity cannot answer the
                    # survivor question, and Sentinel skips a non-NULL hash:
                    # without clearing it the same file is kept on every run
                    # even after it decodes (CodeRabbit, #368).
                    self._defer(ctx, row, problem, clear_hash=identity_is_fallback(row))
                    deferred.add(row["id"])
                    continue
                to_delete.append((row, reason))
        except (sqlite3.Error, OSError, UnicodeDecodeError) as exc:
            # The check itself can fail on a transient database error, an
            # unreadable keep list, or bad bytes in Grey's files, before the
            # delete-list and ledger handlers exist. Nothing has been
            # unlinked; defer every match not already deferred, or the
            # pipeline could file them and a later scan would skip them
            # (CodeRabbit, #368).
            for row, _reason in matches:
                if row["id"] not in deferred:
                    self._defer(ctx, row, f"the preflight check failed: {exc}")
            raise

        if not to_delete:
            result.notes.append("nothing to delete — every match was kept")
            if result.files_errored:
                result.success = False
            ctx.record_stage(result)
            return result

        # Before the first unlink: the planned list, and the originals the
        # knock-offs name. Both are the only record once the file is gone.
        # Originals are added only for rows deleted in this run -- the same
        # rule whether or not the batch deletes anything (CodeRabbit, #368).
        every_match_path = [str(row["file_path"]) for row, _ in matches if row.get("file_path")]
        # A kept knock-off is still junk: its tags must not make the original
        # look owned for another row in this batch.
        exclude = set(every_match_path)
        try:
            wanted, named = self._plan_wanted(ctx, to_delete, exclude)
            log_path = self._write_delete_list(ctx, to_delete, wanted)
        except UnicodeDecodeError as exc:
            # TuneMyMusic.csv is not valid UTF-8. Leave it untouched: it is
            # Grey's list, and a partial rewrite would lose lines. Defer so
            # the junk cannot be filed while the list is unreadable
            # (CodeRabbit, #368).
            for row, _reason in to_delete:
                self._defer(
                    ctx,
                    row,
                    f"could not read {ctx.config.tunemymusic_csv_path.name}: {exc}",
                )
            raise
        except (OSError, sqlite3.Error) as exc:
            # Nothing has been unlinked. The pipeline continues after a failed
            # stage, so leaving these rows CATALOGUED let Canonicalize and
            # Finalize file the junk, after which this stage never sees it
            # again. Send every pending match back through intake instead
            # (CodeRabbit, #368).
            for row, _reason in to_delete:
                self._defer(ctx, row, f"could not prepare the delete list: {exc}")
            raise
        self._delete_list_path = log_path
        result.notes.append(f"delete list: {log_path}")
        published = 0

        try:
            ledger = open_hash_index(ctx.config.hash_index_path)
            ensure_deny_list(ledger)
        except (OSError, sqlite3.Error) as exc:
            # A temporary ledger failure must not leave the matches
            # CATALOGUED: the pipeline continues, Canonicalize and Finalize
            # could file them, and a later tribute scan skips a filed row for
            # ever. Nothing has been unlinked, so every pending match goes
            # back through intake (CodeRabbit, #368).
            for row, _reason in to_delete:
                self._defer(ctx, row, f"could not open the deny list: {exc}")
            raise
        try:
            for index, (row, reason) in enumerate(to_delete):
                source = Path(row["file_path"])
                if not source.exists():
                    # A hold next to the path is a delete this stage began
                    # and a hard kill stopped between the isolate and the
                    # unlink. Put the file back and ask the questions again;
                    # only a path with no hold is really missing
                    # (CodeRabbit, #369).
                    held = _find_hold(source, row["id"])
                    if held is None or not _restore_hold(held, source):
                        result.files_errored += 1
                        result.errors.append(f"{source}: file missing on disk")
                        continue
                # The identity the checks below verify. A replacement at the
                # path keeps one of these different; the unlink must remove
                # the file that was checked, not whatever is there now
                # (CodeRabbit, #368).
                before = _stat_key(source)
                unlinked = False
                hold: Path | None = None
                try:
                    # The path was checked in preflight, but a path is not an
                    # identity: a new recording can be filed there between
                    # then and now. Ask again immediately before the event,
                    # the denial and the unlink (CodeRabbit, #368).
                    problem = identity_problem(row)
                    # The row's tags are a snapshot; the rule is asked again
                    # of what the file says now, so a title Grey corrected
                    # after the scan is not deleted on the old one
                    # (CodeRabbit, #368).
                    current_reason = reason
                    verified_tags = None
                    if not problem:
                        problem, verified_reason, verified_tags = _classification_problem(
                            ctx.conn, ctx.config.meta_dir, row
                        )
                        if verified_reason:
                            current_reason = verified_reason
                    holds: bool | None = False
                    if not problem:
                        # Asked again: an earlier unlink in this batch may
                        # have removed the copy that made the preflight
                        # answer True. Deny only on a confirmed absence;
                        # "could not check" is not proof (CodeRabbit, #368).
                        holds = another_row_holds_it(ctx.conn, row)
                        if holds is None:
                            problem = (
                                "another row records this audio but its file "
                                "could not be decoded, so nothing proves a copy "
                                "survives"
                            )
                    if problem:
                        result.files_skipped += 1
                        result.notes.append(f"kept: {source.name} -- {problem}")
                        # A container-hash identity cannot answer the survivor
                        # question, so the row is kept with a hash Sentinel
                        # skips. Clear it to ask for a PCM hash on the retry,
                        # or the same file is kept on every run even after it
                        # decodes (CodeRabbit, #368). A verified PCM hash is
                        # kept: only the survivor check failed.
                        self._defer(ctx, row, problem, clear_hash=identity_is_fallback(row))
                        continue
                    # The file checks take a while (hashing another row's
                    # file), and the documented `cp` intake does not take
                    # masters_lock. Ask BEFORE anything is written: a
                    # transient stat failure or a replaced file must not
                    # leave a denial for audio this stage goes on to keep
                    # (CodeRabbit, #368).
                    if before is None or _stat_key(source) != before:
                        why = (
                            "the file changed while its identity was being "
                            "checked, so the recording verified is not the "
                            "one now at that path"
                        )
                        result.files_skipped += 1
                        result.notes.append(f"kept: {source.name} -- {why}")
                        self._defer(ctx, row, why, clear_hash=True)
                        continue
                    # The stat check proves the path held the verified
                    # recording a moment ago, but a path is not a handle: a
                    # `cp` can replace the file between that check and the
                    # unlink, and source.unlink() would then remove the
                    # replacement (CodeRabbit, #369). Isolate the entry with
                    # a rename -- atomic in the same directory -- and ask
                    # the hold for the verified identity. Every failure
                    # after this point puts it back.
                    hold = source.with_name(f".{ctx.run_id}.{row['id']}.deleting")
                    try:
                        os.rename(source, hold)
                    except OSError as exc:
                        why = f"could not isolate the file before deleting it: {exc}"
                        result.files_skipped += 1
                        result.notes.append(f"kept: {source.name} -- {why}")
                        self._defer(ctx, row, why, clear_hash=True)
                        continue
                    if _stat_key(hold) != before:
                        if not _restore_hold(hold, source):
                            result.errors.append(f"{source}: the isolated file is at {hold}")
                        why = (
                            "the file changed while its identity was being "
                            "checked, so the recording verified is not the "
                            "one now at that path"
                        )
                        result.files_skipped += 1
                        result.notes.append(f"kept: {source.name} -- {why}")
                        self._defer(ctx, row, why, clear_hash=True)
                        continue
                    # The tags that just authorized the delete are the ones
                    # the wanted line must name: a retag between planning and
                    # here would otherwise publish the old title
                    # (CodeRabbit, #369).
                    pairs = self._wanted_pairs(
                        ctx, row, current_reason, exclude, tags=verified_tags
                    )
                    ctx.log_event(
                        "FILE_DELETED",
                        file_path=str(source),
                        old_value="CATALOGUED",
                        new_value="DELETED",
                        stage=self.NAME,
                        note=f"{current_reason}; junk deleted, list {log_path.name}",
                    )
                    ctx.conn.execute(
                        "UPDATE archive SET status = 'DELETED' WHERE id = ?", (row["id"],)
                    )
                    # Publish the wanted line before unlinking, so an
                    # interrupt between the two cannot lose the original
                    # the knock-off named (CodeRabbit, #368). If publication
                    # fails, the file is kept and retried on the next run.
                    try:
                        published += self._publish_wanted(ctx, pairs, current_reason)
                    except Exception as exc:  # noqa: BLE001 -- file already gone
                        retry_path = self._queue_wanted_retry(ctx, pairs, current_reason, exc)
                        if retry_path is None:
                            # The retry file could not be saved: the original
                            # the knock-off named is lost unless Grey acts.
                            result.notes.append(
                                f"wanted list could not be queued for retry: {source.name}: {exc}"
                            )
                            result.errors.append(f"wanted list retry failed: {source.name}: {exc}")
                        else:
                            result.notes.append(f"wanted list left for retry: {source.name}: {exc}")
                        # The file stays: without the wanted line, deleting
                        # it would lose the original it named. The pending
                        # FILE_DELETED event and DELETED status describe a
                        # file that is still here, so roll them back before
                        # the deferral commits (CodeRabbit, #369).
                        if not _restore_hold(hold, source):
                            result.errors.append(f"{source}: the isolated file is at {hold}")
                        ledger.rollback()
                        ctx.conn.rollback()
                        self._defer(ctx, row, "wanted line not published", clear_hash=True)
                        result.files_skipped += 1
                        continue
                    if holds is False:
                        # After publication, before the unlink: a file kept
                        # for a retry must not carry a committed denial, or
                        # DenyList would quarantine it before Tribute can
                        # retry the delete (CodeRabbit, #369). Durable before
                        # the file can go: a crash after the unlink must not
                        # lose the refusal while the row update rolls back.
                        deny_hash(
                            ledger,
                            row["audio_hash"],
                            f"junk deleted ({current_reason})",
                            str(source),
                            replace_advisory=True,
                        )
                        ledger.commit()
                    # Records, then the file, then one commit, as
                    # HoldExpiryStage moves: a crash before the commit leaves
                    # a row whose file is gone, which Ghost finds. The other
                    # order can lose a file with nothing recorded as gone.
                    hold.unlink()
                    unlinked = True
                except (OSError, sqlite3.Error) as exc:
                    if hold is not None and not unlinked and not _restore_hold(hold, source):
                        result.errors.append(f"{source}: the isolated file is at {hold}")
                    ledger.rollback()
                    ctx.conn.rollback()
                    # The file is still here and its denial may already be
                    # committed. Leaving the row CATALOGUED let Finalize file
                    # it without ever checking the deny list, and the next
                    # tribute scan then skipped the filed row for ever. HASHED
                    # is what DenyListStage processes (CodeRabbit, #368).
                    #
                    # The stored identity is cleared too. Sentinel would skip
                    # a HASHED row that still carries a hash, and DenyList
                    # would then apply this file's denial to whatever is at
                    # that path on the retry -- including a different
                    # recording filed there meanwhile (CodeRabbit, #368).
                    self._defer(ctx, row, f"could not delete: {exc}", clear_hash=True)
                    result.files_errored += 1
                    result.errors.append(f"{source.name}: {exc}")
                    continue
                except BaseException:
                    # Ctrl-C (or SystemExit) after the row update but before
                    # the unlink: the pending commit in finish(interrupted)
                    # would leave a DELETED tombstone for a file still on
                    # disk. A denial committed before the unlink stays
                    # durable; one not yet made is rolled back with the row.
                    #
                    # After the unlink the tombstone must be committed here:
                    # cli.py catches the interrupt and returns without calling
                    # ctx.finish(), so a deferred commit would lose the DELETED
                    # row and leave a live row pointing at a missing file
                    # (CodeRabbit, #368).
                    ledger.rollback()
                    if not unlinked:
                        if hold is not None:
                            _restore_hold(hold, source)
                        ctx.conn.rollback()
                    else:
                        ctx.conn.commit()
                    raise
                try:
                    ledger.commit()
                    ctx.conn.commit()
                except sqlite3.Error as exc:
                    # The file is gone but its row update did not land. The
                    # denial is durable. Record the deletion in a transaction
                    # of its own and send every match the loop has not
                    # reached back through intake: leaving them CATALOGUED
                    # lets Canonicalize and Finalize file junk this stage
                    # never sees again (CodeRabbit, #368).
                    with contextlib.suppress(sqlite3.Error):
                        ledger.rollback()
                    with contextlib.suppress(sqlite3.Error):
                        ctx.conn.rollback()
                    result.files_changed += 1
                    self._reconcile_after_unlink(ctx, row, current_reason, log_path, exc)
                    for later_row, _later_reason in to_delete[index + 1 :]:
                        with contextlib.suppress(sqlite3.Error):
                            self._defer(
                                ctx,
                                later_row,
                                f"an earlier delete could not be recorded: {exc}",
                            )
                    result.files_errored += 1
                    result.errors.append(f"{source.name}: {exc}")
                    break
                result.files_changed += 1
                logger.info("[tribute-quarantine] deleted %s (%s)", source, reason)
        finally:
            ledger.close()

        if named:
            result.notes.append(
                f"wanted list: {named} original(s) named, {published} new "
                f"line(s) in {ctx.config.tunemymusic_csv_path.name}"
            )
        if result.files_errored:
            result.success = False

        ctx.record_stage(result)
        return result

    def dry_run(self, ctx: RunContext) -> StageResult:
        result = self._make_result(dry_run=True)
        candidates, matches = self._matches(ctx)
        # The run keeps a match with no audio hash until Sentinel records an
        # identity; the preview must not list it as a deletion (CodeRabbit,
        # #368).
        hashed = [(row, reason) for row, reason in matches if row.get("audio_hash")]
        unhashed = len(matches) - len(hashed)
        # The same two gates the run asks: a path holding another recording,
        # and audio another row records but whose file cannot be decoded.
        # A preview that skipped them listed files the run keeps
        # (CodeRabbit, #368).
        would_delete = []
        kept = 0
        for row, reason in hashed:
            if self._deletion_problem(ctx, row):
                kept += 1
                continue
            would_delete.append((row, reason))

        result.files_processed = len(matches)
        result.notes.append(
            f"[DRY RUN] scanned {len(candidates)}, would delete {len(would_delete)}"
        )
        if unhashed:
            result.notes.append(
                f"  kept: {unhashed} match(es) with no audio hash, until Sentinel records one"
            )
        if kept:
            result.notes.append(
                f"  kept: {kept} match(es) whose identity or surviving copy could not be confirmed"
            )
        result.notes.append("  no files deleted, no DB changes")
        for row, reason in would_delete[:20]:
            result.notes.append(f"  {row.get('artist')} — {row.get('title')}  ({reason})")
        if len(would_delete) > 20:
            result.notes.append(f"  {elision(len(would_delete) - 20)}")

        ctx.record_stage(result)
        return result
