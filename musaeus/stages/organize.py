#!/usr/bin/env python3
r"""
MUSAEUS — Organize Stage

File organization and renaming stage for CATALOGUED archive rows.

The hazard this used to carry, and how it is now closed
-------------------------------------------------------
Every target path used to be built under ``ctx.inbox``, while the query
selects ``status='CATALOGUED'`` -- and catalogued rows have not lived in
the INBOX since FinalizeStage moved them into ALAC-Library.

Measured 2026-08-24 against the live vault: running it would have moved
**10,660 of 10,660 catalogued files out of ALAC-Library and into the
INBOX**, where the pipeline would then treat the entire finalized library
as new arrivals awaiting ingest. Its absence from DEFAULT_PIPELINE was the
only thing protecting the library.

Fixed 2026-08-29. A file is now organized **within the root it already
lives in** -- see `destination_root`. Organize tidies; it does not
relocate between roots, and it never invents a root for a file that is
under none, because that is how three tracks were flung outside the vault
entirely (finding #14: `classical-composer` built its destination from the
source's grandparent, which for a flat INBOX file is the vault itself).

The lesson from #14 is the shape of the assertion. "Did it move" passes
for a file moved somewhere nothing can reach. The question worth asking is
**"is it still somewhere this run can find it"**, and that is what the
tests for this module now check.

Still absent from DEFAULT_PIPELINE. Wiring it is a separate decision from
fixing it, and this change does not make it.

What it does:
  - Strips track number prefixes from filenames:
      "171. Artist - Title.m4a" → "Artist - Title.m4a"
      "01 - Title.mp3"          → "Title.mp3"
      "Disc 2 - 05 - Title.flac" → "Title.flac"
  - Renames files to standard format:
      "random_name.m4a"         → "Artist - Title.m4a"
  - Organizes into Artist/Album/ folder structure:
      INBOX/flat/file.m4a       → INBOX/Artist/Album/Artist - Title.m4a
  - Sanitizes for Windows/ExFAT compatibility:
      Removes forbidden chars: \ / : * ? " < > |
      Handles reserved names: CON, PRN, AUX, NUL
      Normalizes quotes/dashes
  - Updates database with new file paths
  - Logs ORGANIZE_RENAME / ORGANIZE_MOVE events

Track Number Patterns (ORPHEUS-compatible):
  - "Disc 2 - 05 - Title"
  - "01-05 Title"
  - "171. Title"
  - "01 Title"
  - "171.Title"

Filename Format (ORPHEUS-compatible):
  - Standard: "Artist - Title.ext"
  - Protected artists preserved: "AC/DC", "ABBA", "98°"
  - Article suffix form used: "Beatles, The"

Rules:
  - Only processes CATALOGUED files with complete metadata
  - dry_run() shows all proposed changes without touching files
  - Re-run safe: already-organized files are skipped
  - Handles artist canon lookup from ArtistCanon
  - Creates target directories as needed
  - Atomic moves with unique_path() collision handling

ORPHEUS equivalents:
  - SCRIPTS/cleanup_library_names.py  (renaming)
  - SCRIPTS/organize_only.py          (folder organization)
  - SCRIPTS/lib/orpheus_naming.py     (naming logic)
"""

from __future__ import annotations

import contextlib
import functools
import logging
import os
import re
import sqlite3
import sys
import unicodedata
from collections.abc import Callable, Iterable
from pathlib import Path

from ..artist_form import ampersand, folder_artist, sort_form
from ..canon.protected_artists import PROTECTED_ARTIST_NAMES
from ..context import RunContext, StageResult
from ..filing import load as filing_load
from ..filing import ruling_for
from ..only_files import scope_sql
from ..windows_paths import MAX_PATH_CHARS
from .base import BaseStage
from .normalize import stored_artist
from .sanitize import SMART_QUOTE_MAP

logger = logging.getLogger(__name__)

_COMMIT_EVERY = 50

# ── Track Number Stripping Patterns (ORPHEUS-compatible) ─────────────────────

_TRACK_NUMBER_PATTERNS = [
    # "Disc 2 - 05 - Title" or "CD 1 - 03 - Title"
    re.compile(r"^\s*(?:disc|cd)\s*\d+\s*[-_. ]+\s*\d{1,3}\s*[-_. ]+", re.IGNORECASE),
    # "01-05 Title" or "1-3 Title"
    re.compile(r"^\s*\d{1,2}\s*[-_.]\s*\d{1,3}\s+"),
    # "171. Title" or "05. Title"
    re.compile(r"^\s*\d{2,3}\s*[-_.]\s+"),
    # "01 Title" (space after number)
    re.compile(r"^\s*0\d\s+"),
    # "171.Title" or "05.Title" (no space)
    re.compile(r"^\s*\d{2,3}[._]\s*"),
]

# FinalizeStage's batch folder: a YYYY-MM-DD stamp, optionally suffixed when
# more than one batch lands in a day ("2026-08-27A", "2026-08-27B"). Matched
# by shape so that DUPES_MOVED_FOR_REVIEW and TRIBUTE_REMOVED_FOR_REVIEW --
# which sit beside the batches -- are not mistaken for one.
_BATCH_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[A-Za-z0-9_-]*$")

# Folders that sit beside the batches under ALAC-Library but are NOT library
# content: files were deliberately moved OUT of the library into them.
#
# These must never be organized. Because they are not batches,
# `destination_root` used to fall through to ALAC-Library itself, and Organize
# then "tidied" a quarantined file into ALAC-Library/<Artist>/<Album>/ --
# re-merging a duplicate that dupe_resolver had deliberately set aside.
# Reproduced 2026-08-31: one file in DUPES_MOVED_FOR_REVIEW, one move into the
# live library. A console soft reset (which resets every row to PENDING) is
# all it takes to walk the whole review folder back in.
_NON_LIBRARY_DIRS: frozenset[str] = frozenset(
    {
        # Current names; the review queues moved outside Libraries/ 2026-09-20.
        "DUPES_MOVED",
        "TRIBUTE_REMOVED",
        # Pre-move names, kept so historical trees still exclude correctly.
        "DUPES_MOVED_FOR_REVIEW",
        "TRIBUTE_REMOVED_FOR_REVIEW",
        "QUARANTINE",
    }
)


def in_non_library_area(path: Path, alac_library: Path) -> bool:
    """True when *path* sits inside a deliberate set-aside folder."""
    try:
        rel = path.resolve().relative_to(alac_library.resolve())
    except (ValueError, OSError):
        return False
    return bool(rel.parts) and rel.parts[0] in _NON_LIBRARY_DIRS


# ── Windows/ExFAT Forbidden Characters ────────────────────────────────────────

_FORBIDDEN_CHARS = r'\/:*?"<>|'
_FORBIDDEN_RE = re.compile(f"[{re.escape(_FORBIDDEN_CHARS)}]")

_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "COM1",
        "COM2",
        "COM3",
        "COM4",
        "COM5",
        "COM6",
        "COM7",
        "COM8",
        "COM9",
        "LPT1",
        "LPT2",
        "LPT3",
        "LPT4",
        "LPT5",
        "LPT6",
        "LPT7",
        "LPT8",
        "LPT9",
    }
)

# ── Protected Artist Tokens (preserve special formatting) ─────────────────────

_PROTECTED_TOKENS = frozenset(
    {
        "ABBA",
        "AC-DC",
        "AC/DC",
        "BTO",
        "CCR",
        "CSNY",
        "INXS",
        "R.E.M.",
        "REM",
        "U2",
        "TLC",
        "SWV",
        "UB40",
        "DMX",
    }
)

# Re-exported from the single home. Three copies of this list had
# diverged by 2026-09-05 -- organize.py, which names folders, held
# only 6 of the 13 -- so it lives in one place now.
_PROTECTED_ARTIST_NAMES: frozenset[str] = PROTECTED_ARTIST_NAMES

# ── Helper Functions ───────────────────────────────────────────────────────────


def strip_track_number_prefix(text: str) -> str:
    """
    Remove track number prefix from filename/title using ORPHEUS patterns.

    Examples:
      "171. Afrika Bambaataa - Planet Rock.m4a" → "Afrika Bambaataa - Planet Rock.m4a"
      "01 - Title.mp3"                          → "Title.mp3"
      "Disc 2 - 05 - Song.flac"                 → "Song.flac"
    """
    original = text.strip()

    for pattern in _TRACK_NUMBER_PATTERNS:
        stripped = pattern.sub("", original, count=1).strip()
        if stripped and stripped != original:
            return stripped

    return original


def sanitize_path_component(text: str) -> str:
    r"""
    Sanitize a single path component for Windows/ExFAT compatibility.

    - Removes forbidden characters: \ / : * ? " < > |
    - Handles Windows reserved names (CON, PRN, etc.)
    - Normalizes quotes and dashes
    - Strips control characters
    - Strips leading/trailing dots and spaces
    """
    if not text:
        return "Unknown"

    # Normalize unicode
    s = unicodedata.normalize("NFC", str(text))

    # Normalize quotes and dashes
    # Smart quotes and dashes -> ASCII, via sanitize.py's map.
    #
    # These three lines used to be written out by hand and were silently
    # broken. Confirmed by AST on 2026-08-29, the file having lost its
    # non-ASCII characters at some point:
    #
    #     .replace("'", "'")                   ASCII -> ASCII. A no-op. Twice.
    #     .replace(', \'"\').replace(', '"')    a stray `"""` opened a
    #                                          triple-quoted string, so this
    #                                          line replaced the literal text
    #                                          `, '"').replace(` with `"`
    #
    # So no curly quote was ever normalised, and one line was nonsense. Only
    # the dash line survived intact -- it still had its real U+2013/2014/2212.
    #
    # Reusing SMART_QUOTE_MAP instead of rewriting the literals: it is
    # already correct, already tested, and written with \u escapes, which is
    # what makes it survive an encoding round-trip that ate these.
    for _smart, _plain in SMART_QUOTE_MAP.items():
        s = s.replace(_smart, _plain)
    s = s.replace("`", "'")

    # Remove control characters
    s = "".join(c for c in s if unicodedata.category(c)[0] != "C")

    # Replace forbidden characters with safe alternatives
    # "-" not "_", matching what the library already holds on disk: the
    # AC/DC folders are "AC-DC" and the 2026-08-22 metadata split kept the
    # hyphen at Grey's call ("whatever is easiest for Linux"). Switching to
    # "_" here would rename ~90 folders for no gain and break every stored
    # file_path that points at them.
    s = _FORBIDDEN_RE.sub("-", s)

    # Collapse multiple spaces
    s = re.sub(r"\s+", " ", s).strip()

    # Strip leading/trailing dots and spaces (Windows doesn't like them)
    s = s.strip(". ")

    if not s:
        return "Unknown"

    # Check for Windows reserved names
    name_upper = s.split(".")[0].upper()
    if name_upper in _WINDOWS_RESERVED_NAMES:
        s = f"_{s}"

    return truncate_to_bytes(s)


# Linux caps each PATH COMPONENT at 255 bytes (NAME_MAX), independently of
# how long the whole path is. Nothing here enforced that, so a long enough
# artist string raised OSError 36 from the os.stat() inside unique_path()
# and took the whole stage down: dupe-resolver died on 2026-09-03 building
# a directory out of a 388-byte 24-artist credit, and Finalize, Organize,
# VariousArtistsFix, ClassicalComposer, DenyList and TributeQuarantine all
# build paths through these same two helpers.
#
# Truncation is on ENCODED BYTES, not characters: s[:255] counts codepoints,
# so any non-ASCII name would still overflow. encode/truncate/decode with
# errors="ignore" drops a partial trailing character rather than emitting
# invalid UTF-8.
_MAX_COMPONENT_BYTES = 255

#: Headroom left free by build_track_filename so unique_path can append its
#: collision counter without breaching NAME_MAX. Capping at exactly 255 put
#: the crash straight back: unique_path adds " (2)" and the resulting
#: os.stat() raises ENAMETOOLONG, which pathlib does NOT swallow --
#: _IGNORED_ERRNOS is (ENOENT, ENOTDIR, EBADF, ELOOP).
#:
#: And truncation MANUFACTURES the collisions that take that branch: every
#: over-long credit truncates to the same prefix, so for exactly the inputs
#: that need the cap, colliding is the normal case rather than the rare one.
#: " (999)" is 6 bytes; 10 is cheap insurance.
_UNIQUE_SUFFIX_RESERVE = 10


def truncate_to_bytes(text: str, limit: int = _MAX_COMPONENT_BYTES) -> str:
    """*text* shortened so it encodes to at most *limit* UTF-8 bytes."""
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode("utf-8", errors="ignore").rstrip(". ")


def build_track_filename(artist: str, title: str, ext: str) -> str:
    """
    Build standard filename: "Artist - Title.ext"

    ORPHEUS-compatible format with sanitization.
    """
    artist_safe = sanitize_path_component(artist or "Unknown Artist")
    title_safe = sanitize_path_component(strip_track_number_prefix(title or "Unknown Title"))

    # Ensure extension starts with dot and is lowercase
    if not ext.startswith("."):
        ext = f".{ext}"
    ext = ext.lower()

    # Both halves are already capped, but "artist - title.ext" is the
    # component the filesystem sees, so the join needs its own budget --
    # two 255-byte halves make a 513-byte filename. The extension is kept
    # whole; only the stem gives ground.
    budget = _MAX_COMPONENT_BYTES - len(ext.encode("utf-8")) - _UNIQUE_SUFFIX_RESERVE
    stem = truncate_to_bytes(f"{artist_safe} - {title_safe}", budget)
    return f"{stem}{ext}"


def _remove_emptied_dirs(start: Path, stop: Path) -> None:
    """Remove *start* and each parent while it is empty, never *stop* or above.

    A file moved to a folder whose name differs only in capitals ("Dead or
    Alive" -> "Dead Or Alive") leaves the old folder empty, and an empty
    artist folder in a folder-browsed library is a phantom artist. rmdir()
    is the emptiness check: it refuses a folder that still holds anything.
    """
    # Resolved, as destination_root compares: a symlinked or relative root
    # would otherwise match nothing and the cleanup silently do nothing.
    d, stop = start.resolve(), stop.resolve()
    while d != stop and d.is_relative_to(stop):
        try:
            d.rmdir()
        except OSError:
            return
        d = d.parent


def library_artist(
    artist: str | None,
    mb_artist_name: str | None,
    filing: dict[str, str] | None = None,
    audio_hash: str | None = None,
) -> str:
    """The artist folder a track files under: Grey's per-song folder first
    (MetaData/folder_names.tsv), then Grey's ruling in artist_filing.tsv, then
    folder_artist (MusicBrainz agreement, feat./with, "& The ...", a
    personal-name tail). One function, used by library_relpath and by
    Curator's export (review of #163).

    In the sort form, "Alan Parsons Project, The": a folder view sorts by the
    literal name, and Grey wants "The" bands under the main word (2026-10-18;
    tags keep the natural form, which is what MusicBrainz reads).
    """
    from ..filing import song_folder

    chosen = song_folder(filing, audio_hash)
    if chosen:
        return sort_form(stored_artist(chosen))
    ruled = ruling_for(filing, artist)
    if ruled:
        # The ruled folder in the stored form, so it and the artist's other
        # tracks land in ONE folder (cloud review of #38: "Hootie & the
        # Blowfish" beside "Hootie & The Blowfish").
        return sort_form(stored_artist(ruled))
    return sort_form(folder_artist(artist or "Unknown Artist", mb_artist_name))


def library_relpath(
    artist: str | None,
    mb_artist_name: str | None,
    genre: str | None,
    album: str | None,
    title: str | None,
    ext: str,
    filing: dict[str, str] | None = None,
    audio_hash: str | None = None,
) -> Path:
    """Where a track belongs, relative to a library root: Genre/Artist/Album/file.

    The one rule for it. OrganizeStage files by this, and so does
    scripts/consolidate_artist_folders.py -- a merge that filed by anything
    else would be moved straight back out by the next organize pass, the
    same two-owners shape as the 2026-09-18 genre-folder disagreement below.

    Measured 2026-09-24 against the live vault: reproduces 8,968 of 8,998
    catalogued paths. The 30 that differ are unique_path " (2)" bumps and
    comma credits filed before folder_artist learned the comma rule.

    FinalizeStage files by it too (it had its own rule until 2026-09-25 --
    see the filing note below), so a track is placed once, where organize
    would put it, and organize has nothing left to move.
    """
    from .finalize import genre_folder

    # Paths use the SORT form, always, whichever form the tag holds.
    #
    # The `artist` tag is moving to the natural form ("The Stooges")
    # because that is what MusicBrainz and every player expect. The
    # filesystem wants the other one: "Stooges, The" sorts under S,
    # which is the whole reason the convention exists.
    #
    # Deriving the path from sort_form rather than from the tag keeps
    # the two decisions independent -- the on-disk layout is byte
    # identical before and after the tag migration, so no file moves
    # because of it. Both directions are idempotent, so this is also
    # correct for a library holding a mix of the two forms.
    # A duet files under its PRIMARY artist while the tag keeps the
    # full credit -- "Johnny Mathis & Deniece Williams" made a
    # one-track folder of its own. folder_artist() refuses to take a
    # band apart: MusicBrainz agreement, then feat./with, then
    # "& The ...", then a two-word personal-name tail. Simon &
    # Garfunkel stays whole.
    #
    # MetaData/artist_filing.tsv comes first: it is Grey's explicit ruling on
    # which folder a credit files under ("Benny Goodman & His Orchestra" ->
    # "Benny Goodman"), and a ruling beats a heuristic. It used to be read by
    # FinalizeStage alone, so finalize and organize filed the same credit in
    # different folders and organize moved every such file straight back out
    # -- R2, measured 2026-09-24: all 389 files of the first fresh batch.
    path_artist = library_artist(artist, mb_artist_name, filing, audio_hash)
    from ..filing import person_for, song_genre

    genre = song_genre(filing, audio_hash) or genre
    # Grey, 2026-10-18: a person with two or more act folders holds them in a
    # person folder, under the person's one genre (MetaData/person_folders.tsv).
    person = person_for(filing, path_artist)
    if person:
        genre = person[1] or genre

    # The genre level MUST match FinalizeStage. On 2026-09-18 it did
    # not: finalize was changed to file under Genre/Artist/Album and
    # organize was left alone, so every file finalize placed correctly was
    # moved straight back out by organize on the same run --
    #
    #     [organize] move  Unsorted/38 Special/Rock & Roll Strategy/...
    #
    # Two stages owning one decision and disagreeing is the same shape
    # as the car encoder filing by album-artist while the catalogue
    # filed by artist. Both call genre_folder() now, so there is one
    # rule rather than two that happen to agree.
    top = Path(genre_folder(genre))
    if person:
        top = top / sanitize_path_component(folder_spelling(sort_form(stored_artist(person[0]))))
    return (
        top
        / sanitize_path_component(folder_spelling(path_artist))
        / sanitize_path_component(folder_spelling(album or "Unsorted"))
        / build_track_filename(path_artist, title or "Unknown Title", ext)
    )


#: Tables whose rows are keyed by the path alone: a row already naming a free
#: destination describes a file that is not there, and would block the move.
_PATH_KEYED = frozenset({"archive_tier_hashes", "metadata_cache"})

#: Tables that name a master by path (scripts/consolidate_artist_folders.py
#: keeps the same list).
_PATH_COLUMNS = (
    ("archive_tier_hashes", "path"),
    ("duplicates", "file_path"),
    ("validation_issues", "file_path"),
    ("metadata_cache", "file_path"),
)

#: How close a listed act must come to an act that HAS songs to be read as its
#: typo. "Bob Segre & The Silver Bullet Band" scores 97 against the real band;
#: two real acts score lower ("Miles Davis Quintet" vs the Quartet: 88).
_TYPO_SCORE = 92.0


def unmatched_person_acts(
    conn: sqlite3.Connection, filing: dict[str, str] | None
) -> dict[str, str]:
    """Acts in MetaData/person_folders.tsv that no catalogued song files under,
    each with the act it nearly spells that has songs ("" when none).

    A name with no songs misfiles nothing: its songs have not arrived (a
    test vault of one Streamrip batch named 18, 2026-11-04). A name that
    nearly spells an act with songs is a typo: those songs would stay flat
    while the person's other acts nest. Organize and Finalize both ask before
    moving anything (Codex review of #208): Finalize runs first and files by
    the same rule.
    """
    person_acts = getattr(filing, "person_acts", {})
    if not person_acts:
        return {}
    from ..artist_form import act_key
    from ..fuzzy import similarity

    has_mb = "mb_artist_name" in {r[1] for r in conn.execute("PRAGMA table_info(archive)")}
    mb = "mb_artist_name" if has_mb else "NULL"
    seen: dict[str, str] = {}
    for artist, mb_name, genre, album, title, path, audio_hash in conn.execute(
        f"SELECT artist, {mb}, genre, album, title, file_path, audio_hash FROM archive "
        "WHERE status = 'CATALOGUED' AND artist IS NOT NULL AND title IS NOT NULL"
    ):
        if not Path(path).exists():  # moves nothing (CodeRabbit, review of #284)
            continue
        rel = library_relpath(
            artist, mb_name, genre, album, title, Path(path).suffix, filing, audio_hash
        )
        if len(rel.parts) >= 3:
            seen.setdefault(act_key(rel.parts[-3]), rel.parts[-3])  # .../Act/Album/file
    # A listed act with songs is meant as written, so it is no one's typo.
    others = {key: act for key, act in seen.items() if key not in person_acts}
    unmatched = {}
    for key, act in sorted(person_acts.items(), key=lambda kv: kv[1]):
        if key not in seen:
            near = max(others, key=lambda k: similarity(key, k), default="")
            unmatched[act] = others[near] if near and similarity(key, near) >= _TYPO_SCORE else ""
    return unmatched


def refuse_unmatched_person_acts(
    conn: sqlite3.Connection, filing: dict[str, str] | None, result: StageResult, stage: str
) -> bool:
    """Name every unmatched listed act in *result*; True when a real run must
    stop because one is a typo of an act that has songs."""
    unmatched = unmatched_person_acts(conn, filing)
    for act in unmatched:
        note = f"person_folders.tsv: {act!r} matches no song yet"
        logger.warning("[%s] %s", stage, note)
        result.notes.append(note)
    typos = {act: near for act, near in unmatched.items() if near}
    if not typos:
        return False
    # The dry run fails too: it must not look ready for a run that will
    # refuse (Codex review of #208).
    result.success = False
    result.errors.append(
        "person_folders.tsv: "
        + "; ".join(f"{act!r} looks like a typo of {near!r}" for act, near in typos.items())
        + (
            " -- a real run would refuse; correct the list first"
            if result.dry_run
            else " -- nothing was moved; correct the list and run again"
        )
    )
    return not result.dry_run


def folder_spelling(name: str) -> str:
    """A name as an artist or album FOLDER spells it: the word "and" is "&".

    Grey, 2026-10-12: "&" across the board in folders ("Peter, Paul & Mary",
    "Rock & Roll Music"); tags keep the spelling MusicBrainz writes, and song
    titles stay as released. Outside services read tags, never folder names,
    so nothing they match on changes. Only "and" standing as a word between
    two others: "Band", "Sandman" and a name that starts "And ..." are left.
    The file name keeps the tag's spelling.
    """
    return ampersand(name)


def destination_root(current_path: Path, roots: Iterable[Path]) -> Path | None:
    """The root *current_path* already lives under, or None if it lives under none.

    Organize renames and tidies within a root; it must never carry a file
    across one. Returning None is the whole point of the function -- a file
    outside every known root has no safe destination, and the caller refuses
    it rather than picking a root for it.

    The MOST SPECIFIC match wins, so a root nested inside another (a library
    under the vault root, say) is preferred over its parent. Comparing on
    resolved paths, because a symlinked or relative root would otherwise
    silently match nothing.
    """
    try:
        here = current_path.resolve()
    except OSError:
        return None

    best: Path | None = None
    best_len = -1
    for root in roots:
        try:
            resolved = root.resolve()
            here.relative_to(resolved)
        except (ValueError, OSError):
            continue
        depth = len(resolved.parts)
        if depth > best_len:
            best, best_len = root, depth
    return best


#: Room kept free for the temporary name a stage writes beside the target
#: before the swap: ".finalize_tmp" and ".mutation_tmp" are 13 characters
#: (CodeRabbit on #326). 16 leaves a little over.
_WINDOWS_TEMP_RESERVE = 16


def fit_path(target: Path) -> Path:
    """*target* with its song name cut to fit a Windows path; unchanged off
    Windows. Callers that compare a wanted path with where a file already is
    must fit it first, or a file stored under its fitted name never matches
    (CodeRabbit on #326: --force bumped it to " (2)")."""
    if sys.platform != "win32":
        return target
    name = _fit_windows_path(target.parent, target.stem, target.suffix)
    return target.parent / f"{name}{target.suffix}"


def _fit_windows_path(parent: Path, stem: str, tail: str) -> str:
    """*stem* cut so that parent/stem+tail fits in a Windows path. Windows
    counts UTF-16 units. A folder too long to leave room for any name is left
    alone: no name can mend it, and preflight warns about it."""

    def units(text: str) -> int:
        return len(text.encode("utf-16-le")) // 2

    # abspath: Windows counts the whole path, so a relative one is measured
    # from the folder the program runs in.
    room = MAX_PATH_CHARS - _WINDOWS_TEMP_RESERVE - units(os.path.abspath(parent)) - 1 - units(tail)
    if room < 1:
        return stem
    while units(stem) > room:
        stem = stem[:-1]
    return stem.rstrip(". ") or stem


def unique_path(target: Path, *, exists: Callable[[Path], bool] | None = None) -> Path:
    """
    Return a unique path by appending (N) if target already exists.

    Example:
      "Beatles, The/Abbey Road/Beatles, The - Come Together.m4a"
      → "Beatles, The/Abbey Road/Beatles, The - Come Together (2).m4a"
    """
    exists = exists or Path.exists
    # Windows also caps the WHOLE path (Grey's work PC, 2026-11-12). The
    # folders follow Grey's naming rules, so only the song name gives way.
    target = fit_path(target)
    if not exists(target):
        return target

    counter = 2
    while True:
        new_path = _numbered_path(target, counter)
        if not exists(new_path):
            return new_path
        counter += 1


def _numbered_path(target: Path, counter: int) -> Path:
    """The name unique_path gives *target*'s Nth holder: "stem (N).ext"."""
    # Re-truncate per attempt rather than trusting the caller. The counter
    # grows ("(9)" -> "(10)"), so the budget shrinks as it does, and
    # unique_path is reached from seven stages -- it must be unable to emit an
    # over-long name regardless of what it was handed.
    tag = f" ({counter})"
    suffix = target.suffix
    budget = _MAX_COMPONENT_BYTES - len((tag + suffix).encode("utf-8"))
    short = truncate_to_bytes(target.stem, budget)
    if sys.platform == "win32":
        short = _fit_windows_path(target.parent, short, tag + suffix)
    return target.parent / f"{short}{tag}{suffix}"


def _taken_by_another(path: Path, current: Path) -> bool:
    """True when *path* holds a file that is not *current* itself.

    A case-blind disk (Windows) finds "Dead Or Alive - Song.m4a" while the
    file is still "Dead or Alive - Song.m4a", and a symlinked root names one
    file twice. Either way the song's own file is not a collision.
    """
    if not path.exists():
        return False
    try:
        return not os.path.samefile(path, current)
    except OSError:
        return True


def _match_folder_capitals(conn: sqlite3.Connection, folder: Path, root: Path) -> None:
    """Give each existing folder under *root* the capitals *folder* asks for.

    Only a case-blind disk (Windows) needs this: there mkdir() finds "Dead or
    Alive" for "Dead Or Alive" and the old capitals stay. On Linux mkdir()
    has just made the exact name, so nothing here renames anything. Every
    file in a renamed folder goes with it, so every row naming one follows
    (CodeRabbit on #308: a PENDING file in INBOX would be scanned in again).

    A `--only-file` run does not do it at all (CodeRabbit on #350). The
    rename is a directory operation: one selected song in a folder of forty
    would move the other thirty-nine files and refile their rows, so a
    10-row batch would touch the library. The row of the file this batch
    did move keeps the capitals the rule asks for, and on a case-blind disk
    that spelling resolves to the same directory, so nothing is left at a
    path its row does not name. The capitals wait for an unscoped run.
    """
    if scope_sql(conn):
        return
    here = root
    for part in folder.relative_to(root).parts:
        try:
            names = os.listdir(here)
        except OSError:
            return
        if part not in names:
            same = [n for n in names if n.casefold() == part.casefold()]
            if len(same) != 1:
                return  # missing, or two spellings side by side: leave both alone
            old, new = here / same[0], here / part
            try:
                old.rename(new)
            except OSError:
                return
            if not _refile_folder_rows(conn, old, new):
                with contextlib.suppress(OSError):
                    new.rename(old)
                return
        here = here / part


def _refile_folder_rows(conn: sqlite3.Connection, old: Path, new: Path) -> bool:
    """Every row under *old* now names *new*; on any database error, none does."""
    o, n = str(old) + os.sep, str(new) + os.sep
    conn.execute("SAVEPOINT organize_folder")
    try:
        for table, col in (("archive", "file_path"), *_PATH_COLUMNS):
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone():
                conn.execute(
                    f"UPDATE {table} SET {col} = ? || substr({col}, ?) "
                    f"WHERE substr({col}, 1, ?) = ?",
                    (n, len(o) + 1, len(o), o),
                )
    except sqlite3.Error as exc:
        conn.execute("ROLLBACK TO organize_folder")
        conn.execute("RELEASE organize_folder")
        logger.error("[organize] could not refile rows under %s (%s); folder kept", old, exc)
        return False
    conn.execute("RELEASE organize_folder")
    return True


def _is_collision_name_for(
    current: Path, candidate: Path, *, exists: Callable[[Path], bool] | None = None
) -> bool:
    """True when `current` is the name unique_path() would have given a second
    file for `candidate`: "<candidate stem> (N)<ext>" beside it, `candidate`
    taken, AND every lower slot " (2)" ... " (N-1)" taken too -- unique_path
    hands out the lowest free N, so a genuine collision name always sits on
    top of a full run of lower ones.

    Without this, organize asked unique_path again, which saw both the taken
    name AND the file's own " (2)" as taken and answered " (3)"; next run
    " (2)" was free again. Every collision-named file flipped on every run
    (R2). The run-of-lower-slots test keeps a REAL number in a title --
    "Song (1999)", once the title is corrected to "Song" -- from passing for
    a collision name and never being renamed.

    FinalizeStage uses this too, so the two stages share one collision rule.
    Plain string checks: bracket regexes belong to musaeus.brackets only.
    """
    exists = exists or Path.exists
    if current.parent != candidate.parent or current.suffix != candidate.suffix:
        return False
    # Built as unique_path builds it, not by "starts with the wanted stem":
    # a long stem is cut again to make room for " (N)" (CodeRabbit on #326).
    stem = current.stem
    digits = stem[stem.rfind(" (") + 2 : -1] if " (" in stem and stem.endswith(")") else ""
    # isascii: "²".isdigit() is true and int("²") raises (CodeRabbit on #326).
    if not (digits.isascii() and digits.isdigit()) or int(digits) < 2:
        return False
    if current != _numbered_path(candidate, int(digits)) or not exists(candidate):
        return False
    return all(exists(_numbered_path(candidate, k)) for k in range(2, int(digits)))


# ── Stage ──────────────────────────────────────────────────────────────────────


class OrganizeStage(BaseStage):
    """
    Organize — rename and reorganize files into Artist/Album/ structure.
    """

    def verify_effect(self, ctx: RunContext, result: StageResult) -> list[str]:
        """A file this stage says it moved must be at the new path.

        Moves are the costliest thing to get quietly wrong, and this stage
        has the worst near-miss on record: it would have flattened the
        library, and after that fix would have re-merged
        DUPES_MOVED_FOR_REVIEW back into it (both caught 2026-08-31,
        before either ran).

        The check is against DISK, using the new_value this run recorded in
        its own events. A row whose file_path was updated to a path that
        does not exist is the exact shape of a move that reported success
        and did not happen — and it leaves the DB pointing at nothing,
        which is how a file ended up treated as its own duplicate (scope
        doc section 4.17).

        The OLD path mattering too is deliberate: a "move" that copied
        rather than moved leaves both, which looks fine per-row and
        silently doubles the library.
        """
        rows = ctx.conn.execute(
            """
            SELECT old_value, new_value FROM events
             WHERE run_id = ? AND stage = ?
               AND event_type IN ('ORGANIZE_MOVE', 'ORGANIZE_RENAME')
               AND new_value IS NOT NULL
             ORDER BY id DESC LIMIT 8
            """,
            (ctx.run_id, self.NAME),
        ).fetchall()
        if not rows:
            return []

        problems: list[str] = []
        absent = [r["new_value"] for r in rows if not Path(r["new_value"]).exists()]
        if absent:
            problems.append(
                f"{len(absent)} of {len(rows)} file(s) this run reports moving are "
                f"not at the new path, e.g. {Path(absent[0]).name}"
            )
        # An old path a later move of this run filled again is not a copy
        # left behind: renaming "(2)" -> plain and then "(3)" -> "(2)" puts
        # the second file where the first one was (Copacabana, 2026-09-27).
        refilled = {
            r["new_value"]
            for r in ctx.conn.execute(
                """
                SELECT new_value FROM events
                 WHERE run_id = ? AND stage = ?
                   AND event_type IN ('ORGANIZE_MOVE', 'ORGANIZE_RENAME')
                   AND new_value IS NOT NULL
                """,
                (ctx.run_id, self.NAME),
            ).fetchall()
        }
        left_behind = [
            r["old_value"]
            for r in rows
            if r["old_value"]
            and r["old_value"] not in refilled
            and Path(r["old_value"]).exists()
            and Path(r["new_value"]).exists()
        ]
        if left_behind:
            problems.append(
                f"{len(left_behind)} file(s) exist at BOTH the old and new path — "
                f"copied rather than moved, e.g. {Path(left_behind[0]).name}"
            )
        return problems

    NAME = "organize"

    @classmethod
    def plan_actions(cls, conn, cfg) -> tuple[list[dict[str, str]], str]:
        """Show the exact current-path moves using the same filing rule as run().

        Model earlier moves in file-path order so collision suffixes agree
        with the real stage. The plan describes today's database and disk;
        later pipeline stages may change either before Organize runs.

        A `--only-file` run is previewed as that run: the planner installs the
        selection on this connection, so the candidates are the batch's, not
        the library's. Without it the preview listed moves the real run would
        not make -- a preview that disagrees with the run is worse than none.
        The `owned` set below stays the whole catalogue on purpose: collision
        detection needs every path, including rows this batch will not move.
        """
        mb_column = "mb_artist_name" in {
            r[1] for r in conn.execute("PRAGMA table_info(archive)").fetchall()
        }
        mb_sql = "mb_artist_name" if mb_column else "NULL AS mb_artist_name"
        scope = scope_sql(conn)
        rows = conn.execute(
            f"""SELECT file_path, artist, album, title, genre, {mb_sql}, audio_hash
                  FROM archive
                 WHERE status = 'CATALOGUED' AND artist IS NOT NULL
                   AND title IS NOT NULL{scope} ORDER BY file_path"""
        ).fetchall()
        filing = filing_load(cfg.meta_dir) if getattr(cfg, "meta_dir", None) else {}
        typos = [a for a, near in unmatched_person_acts(conn, filing).items() if near]
        if typos:
            raise ValueError("person_folders.tsv has misspelt acts: " + ", ".join(typos[:5]))
        roots = cls._roots_for_config(cfg)
        vacated: set[Path] = set()
        reserved: set[Path] = set()

        def exists(path: Path, current: Path | None = None) -> bool:
            if path in reserved:
                return True
            if path in vacated:
                return False
            return _taken_by_another(path, current) if current else path.exists()

        # A path another catalogue row owns: the real move hits the unique
        # file_path and is undone, so it is shown as blocked (Codex review of #230).
        owned = {r[0] for r in conn.execute("SELECT file_path FROM archive")}
        actions: list[dict[str, str]] = []
        missing = outside = set_aside = blocked = 0
        for row in rows:
            current = Path(row["file_path"])
            if not exists(current):
                missing += 1
                continue
            if in_non_library_area(current, cfg.alac_library):
                set_aside += 1
                continue
            root = destination_root(current, roots)
            if root is None:
                outside += 1
                continue
            candidate = fit_path(
                root
                / library_relpath(
                    row["artist"],
                    row["mb_artist_name"],
                    row["genre"],
                    row["album"],
                    row["title"],
                    current.suffix,
                    filing,
                    row["audio_hash"],
                )
            )
            if str(candidate) == str(current) or _is_collision_name_for(
                current, candidate, exists=exists
            ):
                continue
            target = unique_path(candidate, exists=functools.partial(exists, current=current))
            if str(target) == str(current):
                continue
            if str(target) in owned:
                blocked += 1
                actions.append(
                    {
                        "action": "blocked",
                        "source": str(current),
                        "destination": str(target),
                        "reason": "another catalogue row owns this path; the move would be undone",
                    }
                )
                continue
            actions.append(
                {
                    "action": "rename" if current.parent == target.parent else "move",
                    "source": str(current),
                    "destination": str(target),
                }
            )
            vacated.add(current)
            reserved.add(target)
            # The real stage updates the row as it moves the file: a later move
            # into the path just left is not blocked (Codex review of #230, r2).
            owned.discard(str(current))
            owned.add(str(target))
        moves = sum(a["action"] == "move" for a in actions)
        renames = sum(a["action"] == "rename" for a in actions)
        where = "in the --only-file batch, on current disk/DB" if scope else "on current disk/DB"
        desc = f"{moves} move(s), {renames} rename(s) {where}"
        if blocked:
            desc += f", {blocked} blocked by a catalogue row at the destination"
        if missing or outside or set_aside:
            desc += (
                f"; skipped: {missing} missing, {outside} outside managed roots, "
                f"{set_aside} set aside"
            )
        return actions, desc

    @staticmethod
    def _roots_for_config(cfg) -> list[Path]:
        archive = getattr(cfg, "alac_archive", None)
        tiers = [cfg.alac_library] + ([Path(archive)] if archive is not None else [])
        roots = [*tiers, cfg.inbox, cfg.staging]
        for tier in tiers:
            with contextlib.suppress(OSError):
                roots.extend(
                    d for d in tier.iterdir() if d.is_dir() and _BATCH_DIR_RE.match(d.name)
                )
        return roots

    @staticmethod
    def _roots(ctx: RunContext) -> list[Path]:
        """Every root a managed file may legitimately live under.

        Order is for readability only -- `destination_root` picks by path
        depth, so reordering cannot change the answer.

        The batch tier matters. FinalizeStage writes
        `ALAC-Library/<batch>/<artist>/<album>/`, so treating ALAC-Library
        itself as the root makes Organize want to rebuild every path as
        `ALAC-Library/<artist>/<album>/` -- flattening the batch directory
        and moving the entire finalized library. Measured on the real layout
        2026-08-30: one file in, one move out.

        So a BATCH directory is a root in its own right -- matched on
        FinalizeStage's own YYYY-MM-DD[suffix] naming, not on "any child".
        Enumerating every child would break a library shaped
        ALAC-Library/<artist>/<album>/: the artist directory would become
        the root and Organize would nest artist inside artist.
        `destination_root` prefers the most specific, so a finalized file
        organizes inside its own batch and stays there.
        """
        # ALAC-Archival too, since 2026-09-25: a run ends with the MASTER and
        # the catalogue row points at it (the -18 LUFS library is an edition,
        # built from the masters and disposable). A genre correction must be
        # able to refile a master; excluding the archive, as this used to,
        # would leave every master where it was first filed.
        return OrganizeStage._roots_for_config(ctx.config)

    def _apply_rename(
        self,
        ctx: RunContext,
        current_path: Path,
        target_path: Path,
        row_id: int,
        event_type: str,
    ) -> bool:
        """
        Rename on disk, then update the DB by rowid. If the DB write fails
        (e.g. a stale row already holds the target path), the filesystem
        rename is reverted so disk and DB never drift out of sync. Returns
        False so the caller can skip this row and keep processing the rest.
        """
        current_path.rename(target_path)
        # One savepoint: a failure part-way undoes the archive row as well as
        # the file, so the row never names a place the file is not.
        ctx.conn.execute("SAVEPOINT organize_move")
        try:
            ctx.conn.execute(
                "UPDATE archive SET file_path = ? WHERE rowid = ?",
                (str(target_path), row_id),
            )
            # The tables that name a master by path follow it, as the
            # consolidate script does (review of #208: a large move left them
            # naming the old place, and a possible-duplicate pair waiting on
            # AcoustID was offered again as new).
            for table, col in _PATH_COLUMNS:
                if ctx.conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                ).fetchone():
                    # The target was a free name (unique_path), so a baseline or
                    # cache row that already names it describes a file that is
                    # not there. Left in place it would win over the moved
                    # file's own row -- bitrot would check the master against a
                    # stale baseline (Codex review of #208). Review records
                    # (duplicates, validation_issues) are not the file's
                    # identity and are kept; only an issue the moved file
                    # already carries is not written twice.
                    if table in _PATH_KEYED:
                        stale = ctx.conn.execute(
                            f"DELETE FROM {table} WHERE {col} = ?", (str(target_path),)
                        ).rowcount
                    elif table == "validation_issues":
                        # The moved file's own row wins over a stale twin at the
                        # destination: it carries the current severity and
                        # details (Codex review of #208).
                        stale = ctx.conn.execute(
                            "DELETE FROM validation_issues WHERE file_path = ? AND issue IN "
                            "(SELECT issue FROM validation_issues WHERE file_path = ?)",
                            (str(target_path), str(current_path)),
                        ).rowcount
                    else:
                        stale = 0
                    if stale:
                        logger.warning(
                            "[organize] %s: dropped %d row(s) at %s already covered",
                            table,
                            stale,
                            target_path,
                        )
                    ctx.conn.execute(
                        f"UPDATE {table} SET {col} = ? WHERE {col} = ?",
                        (str(target_path), str(current_path)),
                    )
            ctx.conn.execute("RELEASE organize_move")
        except sqlite3.Error as exc:
            # Any database error, not only a collision: "database is locked"
            # left the file moved, the row at the old place and the savepoint
            # open for the next commit to keep (review of #208).
            ctx.conn.execute("ROLLBACK TO organize_move")
            ctx.conn.execute("RELEASE organize_move")
            logger.error(
                "[organize] DB %s for %s -> %s (%s); reverting move",
                "collision" if isinstance(exc, sqlite3.IntegrityError) else "error",
                current_path,
                target_path,
                exc,
            )
            try:
                target_path.rename(current_path)
            except OSError as revert_exc:
                logger.error(
                    "[organize] COULD NOT REVERT %s -- disk/DB now out of "
                    "sync, needs manual fix: %s",
                    current_path,
                    revert_exc,
                )
            if not isinstance(exc, sqlite3.IntegrityError):
                raise  # not this file's problem: stop rather than carry on
            return False

        ctx.log_event(
            event_type,
            file_path=str(current_path),
            old_value=str(current_path),
            new_value=str(target_path),
            stage=self.NAME,
        )
        # Committed as each rename completes. Every 50 files left a killed run
        # with up to 49 renamed masters whose rows named the old paths (review
        # of #86, finding 12); now at most the one in flight.
        ctx.conn.commit()
        return True

    def validate(self, ctx: RunContext) -> None:
        """Check how many files need organization."""
        count = ctx.conn.execute(
            """
            SELECT COUNT(*) FROM archive
            WHERE status = 'CATALOGUED'
              AND artist IS NOT NULL
              AND title IS NOT NULL
            """
        ).fetchone()[0]
        logger.info("[organize] %d CATALOGUED file(s) with metadata", count)

    def _organize(self, ctx: RunContext, dry_run: bool) -> StageResult:
        """Organize files: strip track numbers, rename, move to Artist/Album/."""
        result = self._make_result(dry_run=dry_run)

        # mb_artist_name is owned by mb_enrich and added lazily, so on a
        # database where that stage has never run the column does not exist.
        # Selecting it unconditionally raises "no such column" and takes the
        # whole stage down. Same guard CorruptStage uses for its decode
        # columns; NULL stands in, which is exactly what "not enriched" means.
        _has_mb = "mb_artist_name" in {
            r[1] for r in ctx.conn.execute("PRAGMA table_info(archive)").fetchall()
        }
        _mb_sql = "mb_artist_name" if _has_mb else "NULL AS mb_artist_name"

        # --only-file: move the rows the batch named, not the library.
        scope = scope_sql(ctx)
        rows = ctx.conn.execute(
            f"""
            SELECT id, file_path, artist, album, title, genre, {_mb_sql}, audio_hash
            FROM archive
            WHERE status = 'CATALOGUED'
              AND artist IS NOT NULL
              AND title IS NOT NULL{scope}
            ORDER BY file_path
            """
        ).fetchall()

        # Hoisted out of the loop: _roots() lists ALAC-Library and stats every
        # child, and destination_root resolve()s each result. Called per row
        # that was 10,660 directory listings plus thousands of syscalls per
        # file, on the disk this project already measures as the bottleneck.
        # The only roots created during a run are batch directories Finalize
        # makes before Organize starts, so one snapshot is equivalent.
        roots = self._roots(ctx)
        # The planner has always refused a destination another row owns; the
        # executor asked only the disk, so a catalogue row whose file was gone
        # looked free. A kill between its rename and the commit then handed
        # the master's bytes to that other song (audit 2026-12-01, M7).
        owned = {r[0] for r in ctx.conn.execute("SELECT file_path FROM archive")}
        # A path freed by an earlier move in this run is free for a later one.
        vacated: set[str] = set()
        # Grey's filing rulings, read once -- the same map FinalizeStage files
        # by, so the two stages cannot place one credit in two folders.
        cfg = getattr(ctx, "config", None)
        filing = (
            filing_load(cfg.meta_dir) if cfg is not None and getattr(cfg, "meta_dir", None) else {}
        )

        # Checked before anything moves: the dry run names a listed act no
        # song files under, and a real run refuses (Codex review of #208).
        if refuse_unmatched_person_acts(ctx.conn, filing, result, "organize"):
            ctx.record_stage(result)
            return result

        renamed = 0
        moved = 0
        skipped = 0

        for row in rows:
            result.files_processed += 1

            current_path = Path(row["file_path"])
            if not current_path.exists():
                logger.warning("[organize] file missing: %s", current_path)
                result.files_errored += 1
                result.errors.append(f"{current_path}: file missing on disk")
                continue

            # Organize WITHIN the root this file already lives in. Building
            # every target under ctx.inbox is what would have moved 10,660 of
            # 10,660 catalogued files out of ALAC-Library; a catalogued row
            # lives under alac_library, an un-finalized one under inbox, and
            # the stage has no business carrying either across to the other.
            # A file someone deliberately moved OUT of the library is not
            # content to tidy back in.
            if in_non_library_area(current_path, ctx.alac_library):
                logger.debug("[organize] set-aside area, leaving alone: %s", current_path)
                result.files_skipped += 1
                continue

            dest_root = destination_root(current_path, roots)
            if dest_root is None:
                # No safe destination. Refusing is the correct answer -- the
                # alternative is picking a root and putting the file where
                # nothing in this run can find it again (finding #14).
                logger.error(
                    "[organize] %s is under no known root; refusing to move it",
                    current_path,
                )
                result.files_errored += 1
                result.errors.append(f"{current_path}: outside every known root, skipped")
                continue

            # Genre/Artist/Album/"Artist - Title" -- one rule, shared with
            # scripts/consolidate_artist_folders.py; see library_relpath().
            rel = library_relpath(
                row["artist"],
                row["mb_artist_name"],
                row["genre"],
                row["album"],
                row["title"],
                current_path.suffix,
                filing,
                row["audio_hash"] if "audio_hash" in set(row.keys()) else None,
            )
            candidate_path = fit_path(dest_root / rel)
            target_dir = candidate_path.parent

            # unique_path() checks disk existence to avoid collisions, but
            # the file being organized right now already exists at its
            # OWN current path -- if that happens to be the candidate
            # path (i.e. it's already correctly organized), unique_path()
            # would wrongly see that as "taken" and bump to " (2)".  Only
            # run collision-avoidance when the file is actually moving
            # somewhere new.
            # Compared as text: a Windows path == ignores capitals, so a
            # capitals-only change read as already done.
            if str(candidate_path) == str(current_path) or _is_collision_name_for(
                current_path, candidate_path
            ):
                target_path = current_path
            else:
                target_path = unique_path(
                    candidate_path,
                    exists=functools.partial(_taken_by_another, current=current_path),
                )

            # Check if already organized
            if str(current_path) == str(target_path):
                skipped += 1
                continue

            # Another catalogue row owns the path this move is about to take:
            # the DB's unique file_path would undo the rename, but only after
            # the bytes had moved. Checked on the RESOLVED target, not the
            # ideal path -- a song already sitting at its collision name is a
            # no-op above, and a flat third copy gets the next free " (N)"
            # from unique_path() first (CodeRabbit on #366).
            if str(target_path) in owned and str(target_path) not in vacated:
                logger.error(
                    "[organize] %s: another catalogue row owns %s; skipped",
                    current_path.name,
                    target_path,
                )
                result.files_errored += 1
                result.errors.append(
                    f"{current_path.name}: another catalogue row owns {target_path}; skipped"
                )
                continue

            # Check if only needs rename (same directory)
            # Text differs (checked above), so equal parents mean a rename. On
            # Windows that includes an album-capitals-only change, where the
            # parents compare equal and the file name does not change.
            if current_path.parent == target_path.parent:
                # Just rename
                logger.info(
                    "[organize] rename  %s → %s",
                    current_path.name,
                    target_path.name,
                )

                if not dry_run and not self._apply_rename(
                    ctx, current_path, target_path, row["id"], "ORGANIZE_RENAME"
                ):
                    result.files_errored += 1
                    result.errors.append(f"{current_path.name}: DB collision, skipped")
                    continue
                if not dry_run:
                    _match_folder_capitals(ctx.conn, target_path.parent, dest_root)

                renamed += 1
                result.files_changed += 1
                vacated.add(str(current_path))

            # Needs move (different directory)
            elif current_path.parent != target_path.parent:
                # Relative to the file's OWN root. `relative_to(ctx.inbox)`
                # raises ValueError for anything outside the INBOX -- which is
                # every catalogued file -- and logger arguments are evaluated
                # eagerly, so this crashed before the move rather than after.
                root_r = dest_root.resolve()
                logger.info(
                    "[organize] move    %s\n                    → %s",
                    current_path.resolve().relative_to(root_r),
                    target_path.resolve().relative_to(root_r),
                )

                if not dry_run:
                    target_dir.mkdir(parents=True, exist_ok=True)
                    if not self._apply_rename(
                        ctx, current_path, target_path, row["id"], "ORGANIZE_MOVE"
                    ):
                        result.files_errored += 1
                        result.errors.append(f"{current_path.name}: DB collision, skipped")
                        continue
                    _remove_emptied_dirs(current_path.parent, dest_root)
                    _match_folder_capitals(ctx.conn, target_path.parent, dest_root)

                moved += 1
                result.files_changed += 1
                vacated.add(str(current_path))

            # Commit periodically
            if result.files_processed % _COMMIT_EVERY == 0 and not dry_run:
                ctx.conn.commit()
                logger.info("[organize] checkpoint %d", result.files_processed)

        # A file that could not be filed is not a run without problems: the
        # collision used to leave success=True while the row stayed put.
        if result.files_errored:
            result.success = False

        prefix = "Would" if dry_run else "Done"
        result.notes.append(f"{prefix}: renamed={renamed}, moved={moved}, skipped={skipped}")

        ctx.record_stage(result)
        return result

    def dry_run(self, ctx: RunContext) -> StageResult:
        return self._organize(ctx, dry_run=True)

    def run(self, ctx: RunContext) -> StageResult:
        return self._organize(ctx, dry_run=False)
