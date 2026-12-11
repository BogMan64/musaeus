#!/usr/bin/env python3
"""
MUSAEUS — Various Artists Fix Stage (wired into DEFAULT_PIPELINE, end of Act 1)

Resolves the real artist for tracks tagged "Various Artists" and
corrects both archive.artist and the file's physical location/name.
Ported from ORPHEUS's fix_various_artists.py, per tonight's 222-script
ORPHEUS salvage audit.

Initially built standalone (Ghost/Permissions/BPM/TributeQuarantine
precedent). Wired into DEFAULT_PIPELINE 2026-08-19 (Grey's explicit
call), positioned at the end of Act 1 right after ArtistConsolidate --
resolving the real artist before Act 2's dedup runs means CrossDupe/
NearDupe see it instead of a shared "Various Artists" tag on every
candidate row, the same logic that already put ArtistConsolidate ahead
of dedup. Within DEFAULT_PIPELINE, MusicBrainz lookups are forced off
(various_artists_no_mb=True, set by cli.py's `run`/`dry-run` commands)
so a network hiccup here can't stall an otherwise file-safety-critical
automatic run -- bracket/filename-segment resolution still runs.
`musaeus various-artists-fix` invoked standalone still defaults to MB
lookups on.

`fix_various_artist_filenames.py`, the second script the audit initially
flagged alongside this one, turned out to be incomplete when actually
read in full: its main() sets up argument parsing and dry-run/apply
handling but never calls any of its own read_tags/is_various/
title_from_filename helpers -- the scan-and-rename logic is simply
missing, not something to port. Its intended job (rename+route
already-misplaced Various-Artists-prefixed files) is already covered by
this script's own file-relocation behavior anyway (ORPHEUS's --move
flag, ported below), so nothing is actually lost by treating this as one
script, not two.

Design differences from the ORPHEUS original:
  - DB-row-driven (archive table, status='CATALOGUED'), not a directory
    walk.
  - Strategies ported: bracket extraction ("[Real Artist]" in filename),
    filename-segment splitting ("Various Artists - Real Artist -
    Title"), MusicBrainz recording lookup (optional, matching the
    original's --no-mb). Dropped: ORPHEUS's own "track artist tag"
    strategy, which is dead code in the original -- its condition
    (tags["artist"] and not is_various(tags["artist"])) can never be
    true for a row that only became a candidate because
    is_various(tags["artist"]) was already True. Dropped "album artist
    tag" too -- MUSAEUS's archive table has no albumartist column, and
    unlike bracket/filename-segment extraction (which read straight
    from the filename, already available), resolving this one would
    mean a real file-tag read for a strategy the original itself only
    used as a lower-priority fallback.
  - A resolved row is moved into the corrected Artist/Unsorted location
    (same ALAC-Library/<batch-date>/Artist/Album convention
    FinalizeStage itself uses -- reusing the row's own existing
    batch-date folder rather than stamping a new one) and
    archive.file_path is updated to match. Keeps DB and disk in sync
    rather than leaving a corrected archive.artist pointing at a stale
    Various-Artists path -- the same stale-file_path bug class fixed
    elsewhere tonight.
  - Rows nothing can resolve are left CATALOGUED with archive.artist
    still "Various Artists" -- reported for manual review, never
    guessed at.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import time
import urllib.error
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from ..context import RunContext, StageResult
from ..filing import load as filing_load
from ..network_policy import NetworkDenied
from ..network_policy import check as _network_check
from .base import BaseStage
from .normalize import stored_artist, stored_title
from .organize import _is_collision_name_for, library_relpath, unique_path

logger = logging.getLogger(__name__)

_COMMIT_EVERY = 25

VARIOUS_ARTISTS_FORMS = frozenset(
    {
        "various artists",
        "various",
        "va",
        "various artist",
    }
)

# Forms safe to match as a PREFIX of a longer compound credit, e.g.
# "Various Artists - The Eagles Tribute". Deliberately excludes the bare
# "various" and "va" from VARIOUS_ARTISTS_FORMS above -- those remain
# exact-match-only, since prefix-matching them would swallow real artists
# ("Various Production").
_VARIOUS_PREFIX_FORMS = frozenset({"various artists", "various artist"})

# "Artist - Title [Real Artist]" or "Artist - Title [Real Artist-Label]"
_BRACKET_RE = re.compile(r"\[([^\]]+)\]")

_MB_BASE = "https://musicbrainz.org/ws/2"
_USER_AGENT = "Musaeus/1.0 (music-library-manager; contact@musaeus.local)"
_MB_RATE_LIMIT_S = 1.1  # MB requires <= 1 req/s for unauthenticated access
_MB_TIMEOUT_S = 15


def is_various(artist: str) -> bool:
    a = (artist or "").strip().lower()
    if a in VARIOUS_ARTISTS_FORMS:
        return True

    # Compound "Various Artists" credits. Exact matching alone missed every
    # one of these -- confirmed live 2026-08-21 against the real vault:
    #   "Various Artists - The Eagles Tribute"   (11 rows)
    #   "Various Artists Interpreted by A.M.P"   (3 rows)
    # all sailed straight through as if they were real artist names, so the
    # stage never got a chance to resolve them.
    #
    # Only the unambiguous multi-word forms are matched as a PREFIX. The
    # bare "various" and "va" stay exact-match-only on purpose: "Various
    # Production" is a real electronic act, and prefix-matching bare
    # "various" would swallow it (verified -- it did, on the first attempt
    # at this). "va" as a prefix would be far worse still.
    #
    # The trailing boundary check then guards the remaining case: the form
    # must be followed by a separator or end-of-string, never by more
    # letters, so a hypothetical "Various Artistry" is not matched either.
    for form in _VARIOUS_PREFIX_FORMS:
        if a.startswith(form):
            rest = a[len(form) :]
            if not rest or not rest[0].isalnum():
                return True
    return False


# Credits that name no performer at all. "Various Artists" is the familiar
# case; "Soundtrack" is the same failure wearing different clothes -- a
# genre this library already holds, doing duty as an artist name, with the
# real performer sitting in the filename ("Soundtrack - Al Green - Let's
# Stay Together"). Confirmed live 2026-08-23: 6 rows, one Pulp Fiction
# album, and all six performers already in both the library and MasterLaw
# with settled genres.
#
# Exact-match only, and deliberately so -- the opposite of the Various
# prefix handling. Prefix-matching "soundtrack" would swallow The
# Soundtrack of Our Lives, and there is no compound form here worth the
# risk.
_NON_ARTIST_CREDIT_FORMS = frozenset({"soundtrack", "original soundtrack"})


def is_placeholder_credit(artist: str) -> bool:
    """True when the artist field names no performer -- a Various Artists
    credit, or a bare non-artist label like "Soundtrack"."""
    if is_various(artist):
        return True
    return (artist or "").strip().lower() in _NON_ARTIST_CREDIT_FORMS


def strip_leading_credit(title: str, real_artist: str) -> str:
    """ "Al Green - Let's Stay Together" -> "Let's Stay Together".

    When the real artist was recovered from the filename, the title tag
    usually still carries it as a prefix. Left alone it reaches
    _target_path and builds "Al Green - Al Green - Let's Stay Together.m4a"
    -- the doubled name visible on the Eric Carmen row fixed on 2026-08-19.
    Only an exact leading match is removed; anything else is left alone.
    """
    t = (title or "").strip()
    a = (real_artist or "").strip()
    if not t or not a:
        return t
    prefix = f"{a} - "
    if t.lower().startswith(prefix.lower()):
        return t[len(prefix) :].strip() or t
    return t


#: Words that describe a recording, not who made it. A bracket made only of
#: these (and numbers), starting with one of _NOT_AN_ARTIST_FIRST, or ending
#: with one of _DESCRIBES_A_VERSION_LAST, is the title's annotation: "[Live]", "[Remastered 2009]", "[Explicit]",
#: "[2019 Mix]" were each taken as the artist and the master moved under it
#: (review of slice A, finding 3).
_RECORDING_WORDS = frozenset(
    [
        "live",
        "remaster",
        "remastered",
        "remasters",
        "digital",
        "digitally",
        "explicit",
        "clean",
        "mono",
        "stereo",
        "mix",
        "remix",
        "remixed",
        "mixed",
        "edit",
        "edited",
        "version",
        "versions",
        "bonus",
        "track",
        "tracks",
        "demo",
        "acoustic",
        "instrumental",
        "deluxe",
        "edition",
        "expanded",
        "single",
        "album",
        "radio",
        "extended",
        "original",
        "reissue",
        "anniversary",
        "karaoke",
        "unplugged",
        "session",
        "sessions",
        "take",
        "alternate",
        "alt",
        "outtake",
        "rehearsal",
        "cover",
        "b-side",
        "lp",
        "ep",
        "vinyl",
        "hd",
        "hq",
        # Grey's code review, 2026-10-11, finding 7: "[Official Video]" and
        # "[Club Mix]" were read as artists.
        "official",
        "video",
        "audio",
        "lyric",
        "lyrics",
        "visualizer",
        "visualiser",
        "music",
        "club",
        "dub",
        "promo",
        "clip",
        # Pre-merge review of #185.
        "vip",
        "only",
        "mtv",
        "performance",
        "soundtrack",
        "ost",
        "megamix",
        "medley",
    ]
)
#: A first word that says the bracket is not the act: a description, or a
#: guest -- "[feat. Drake]" names who joined, not whose recording it is.
_NOT_AN_ARTIST_FIRST = frozenset(
    {
        "live",
        "remaster",
        "remastered",
        "bonus",
        "from",
        "feat",
        "ft",
        "featuring",
        "prod",
        # "[With The Royal Philharmonic Orchestra]", "[w/ Drake]" (in the
        # live catalogue's own brackets) and "[Sped Up]"/"[Slowed]": a guest
        # or an edit, not the act (pre-merge review of #185). A band named
        # "With ..." falls through to the lookups, never to a wrong artist.
        "with",
        "w",
        "sped",
        "slowed",
    }
)
#: A last word that makes the bracket a note about one version: "[Tiesto
#: Remix]", "[Single Edit]". Not "mix": "[Little Mix]" is a band.
_DESCRIBES_A_VERSION_LAST = frozenset({"remix", "edit", "re-edit", "version", "rework", "bootleg"})
_WORD_RE = re.compile(r"[\w'-]+", re.UNICODE)
#: A year, a number, a decade ("60s", "60's") or an ordinal ("50th") -- not
#: a band whose name starts with digits ("10cc"; review of #161).
_NUMBER_WORD = re.compile(r"\d+|\d+'?s|\d+(?:st|nd|rd|th)|\d+'{1,2}|\d+k")


def _describes_the_recording(content: str) -> bool:
    words = [w.lower() for w in _WORD_RE.findall(content)]
    if not words:
        return True
    if words[0] in _NOT_AN_ARTIST_FIRST or words[-1] in _DESCRIBES_A_VERSION_LAST:
        return True
    return all(w in _RECORDING_WORDS or _NUMBER_WORD.fullmatch(w) for w in words)


def extract_from_brackets(filename: str) -> str:
    """Extract artist from a "[Artist]" or "[Artist-Label]" bracket in the
    filename. "The Ronettes-Phil Spector" -> "The Ronettes" (heuristic:
    if the part before the dash is long enough to plausibly be a full
    name on its own, prefer it over the whole bracket contents)."""
    stem = Path(filename).stem
    m = _BRACKET_RE.search(stem)
    if not m:
        return ""
    content = m.group(1)
    if _describes_the_recording(content):
        return ""
    if "-" in content:
        parts = [p.strip() for p in content.split("-")]
        if len(parts[0]) > 3:
            return parts[0]
    return content.strip()


def extract_from_filename_segments(filename: str) -> str:
    """ "Various Artists - Real Artist - Song Title.ext" -> "Real Artist".
    Splits on " - "; if there are at least 3 segments and the first is a
    Various Artists marker, the second segment is the real artist."""
    stem = Path(filename).stem
    parts = [p.strip() for p in stem.split(" - ")]
    if len(parts) >= 3 and is_placeholder_credit(parts[0]):
        return parts[1]
    return ""


def _lookup_musicbrainz(title: str, album: str = "") -> str:
    """Query MusicBrainz's recording search for the credited artist of a
    track by title (+ album, if known). Returns "" on any failure --
    never raises, matching every other best-effort MB call in this
    project."""
    try:
        query = f'recording:"{title}"'
        if album:
            query += f' AND release:"{album}"'
        url = f"{_MB_BASE}/recording?" + urlencode({"query": query, "fmt": "json", "limit": "1"})
        req = Request(url, headers={"User-Agent": _USER_AGENT})
        # Every lookup asks the gateway first (CLAUDE.md: "may I reach the
        # network -> musaeus.network_policy"); this one called urlopen
        # directly (review of slice A).
        _network_check(_MB_BASE)
        with urlopen(req, timeout=_MB_TIMEOUT_S) as resp:  # nosec B310
            data = json.loads(resp.read().decode("utf-8"))
    except (
        NetworkDenied,
        urllib.error.URLError,
        urllib.error.HTTPError,
        TimeoutError,
        OSError,
    ) as exc:
        logger.debug("[various-artists-fix] MB lookup failed for %r: %s", title, exc)
        return ""

    recordings = data.get("recordings", [])
    if not recordings:
        return ""
    credits = recordings[0].get("artist-credit", [])
    if not credits:
        return ""
    result: str = credits[0].get("artist", {}).get("name", "")
    return result


def _acoustid_artist(source: Path, title: str, key: str) -> str:
    """The artist AcoustID gives for this file's sound, or "" -- never a guess.

    Only when a recording's title agrees with the row's title and every
    agreeing recording in the result names the same artist
    (acousticid.name_from_results). "Be My Baby" listed The Ronettes and
    Sandy Posey together, and is refused (2026-09-26); a title-only
    MusicBrainz lookup answered "Travis" for it.
    """
    from . import acousticid

    try:
        duration, fingerprint = acousticid._fpcalc(str(source))
        results = acousticid._acousticid_query(fingerprint, duration, key)
    except (acousticid.LookupUnavailable, RuntimeError, ValueError, OSError) as exc:
        logger.info("[various-artists-fix] AcoustID unavailable for %s: %s", source.name, exc)
        return ""
    found = acousticid.name_from_results(results, title)
    return found[0] if found else ""


def find_real_artist(
    source: Path, title: str, album: str, use_mb: bool, acoustid_key: str | None = None
) -> tuple[str, str]:
    """Returns (real_artist, strategy). real_artist is "" if unresolved."""
    filename = source.name

    # "Various Artists - Al Green - Let's Stay Together [Live]" names its
    # artist outright, so it is read before any bracket (review of slice A,
    # finding 3: the bracket ran first and answered "Live").
    artist = extract_from_filename_segments(filename)
    if artist and not is_placeholder_credit(artist):
        return artist, "filename_segment"

    artist = extract_from_brackets(filename)
    if artist and not is_placeholder_credit(artist):
        return artist, "bracket"

    if use_mb and title:
        time.sleep(_MB_RATE_LIMIT_S)
        artist = _lookup_musicbrainz(title, album)
        if artist and not is_placeholder_credit(artist):
            return artist, "musicbrainz"

    # Last: the file's sound (Grey, 2026-09-26), for a title with no credit in
    # it or its file name to read.
    if acoustid_key and title:
        artist = _acoustid_artist(source, title, acoustid_key)
        if artist and not is_placeholder_credit(artist):
            return artist, "acoustid"

    return "", "unknown"


class VariousArtistsFixStage(BaseStage):
    """
    Resolve the real artist for CATALOGUED rows tagged "Various Artists",
    correct archive.artist, and relocate the file into the corrected
    Artist/Unsorted location. Standalone -- not part of DEFAULT_PIPELINE.
    Use ctx.set("various_artists_no_mb", True) to skip the MusicBrainz
    lookup strategy (faster, offline-safe, matching the original's
    --no-mb).
    """

    NAME = "various-artists-fix"

    def validate(self, ctx: RunContext) -> None:
        """No external dependency to check -- pure Python pattern
        matching, MusicBrainz lookup is optional and best-effort."""

    def _get_candidates(self, ctx: RunContext) -> list[dict]:
        rows = ctx.conn.execute(
            "SELECT id, file_path, artist, title, album, genre, audio_hash FROM archive "
            "WHERE status='CATALOGUED'"
        ).fetchall()
        return [dict(r) for r in rows if is_placeholder_credit(r["artist"])]

    def _genre_from_library(self, ctx: RunContext, real_artist: str) -> str | None:
        """The genre this artist already carries elsewhere in the library.

        Deliberately NOT read from MasterLaw: sync runs library -> law, never
        law -> library. The placeholder row's own genre came from the
        placeholder ("Soundtrack" -> Rock), not from any owner decision,
        while the artist's other rows do hold one. Returns None when the
        artist is new to the library, leaving the genre untouched for a
        later stage rather than guessing.
        """
        # In the stored form. The suffix form ("Revels, The") never matched a
        # library that has stored "The Revels" since 2026-09-16, so every
        # artist with an article fell back to the placeholder's genre
        # (cloud review of #39).
        norm = stored_artist(real_artist.strip())
        row = ctx.conn.execute(
            """
            SELECT genre, COUNT(*) AS cnt
            FROM archive
            WHERE status = 'CATALOGUED'
              AND LOWER(TRIM(artist)) = LOWER(?)
              AND genre IS NOT NULL AND TRIM(genre) != ''
            GROUP BY genre
            ORDER BY cnt DESC
            LIMIT 1
            """,
            (norm,),
        ).fetchone()
        return row["genre"] if row else None

    def _target_path(
        self, ctx: RunContext, row: dict, source: Path, real_artist: str, genre: str | None
    ) -> Path:
        """Where the corrected row's file belongs -- in the tier it already lives in.

        This used to build `ALAC-Library/<date>/<artist>/<album>/` for EVERY
        row: the layout from before genre folders, a date folder even with
        batch folders off, and the library tier regardless of where the file
        was. On 2026-09-25 that moved a master out of ALAC-Archival (the whole
        masters tier emptied), and a new arrival still in INBOX would have been
        moved into the library before Finalize ever saw it.

        Now: a file already filed (masters tier, or a legacy library row) is
        refiled inside that same tier by organize.library_relpath(), the one
        path rule. A file not yet filed does not move at all -- the row is
        corrected, and Finalize files it from the corrected row, the same
        thing ClassicalComposerStage does.
        """
        cfg = ctx.config
        filing = filing_load(cfg.meta_dir) if getattr(cfg, "meta_dir", None) else {}
        for root in (getattr(cfg, "alac_archive", None), ctx.alac_library):
            if root is None or not source.is_relative_to(root):
                continue
            rel = library_relpath(
                real_artist,
                None,
                genre,
                row.get("album"),
                row.get("title"),
                source.suffix,
                filing,
                row.get("audio_hash"),
            )
            candidate = Path(root) / rel
            if candidate == source or _is_collision_name_for(source, candidate):
                return source
            return unique_path(candidate)
        return source

    def verify_effect(self, ctx: RunContext, result: StageResult) -> list[str]:
        """A row this stage fixed must no longer say "Various Artists",
        and its file must be where the row now points.

        This stage rewrites artist AND moves the file, in that order. A
        DB write that lands while the move fails leaves the row naming a
        path that holds nothing -- and because the artist drives folder
        routing, the file it was supposed to move is still filed under
        Various Artists where nobody will look for it.
        """
        rows = ctx.conn.execute(
            """
            SELECT a.file_path, a.artist FROM archive a
              JOIN events e ON e.file_path = a.file_path
             WHERE e.event_type = 'VARIOUS_ARTISTS_FIXED' AND e.run_id = ?
             ORDER BY e.id DESC LIMIT 8
            """,
            (ctx.run_id,),
        ).fetchall()
        if not rows:
            return []
        problems: list[str] = []
        for r in rows:
            p = Path(r["file_path"])
            if not p.exists():
                problems.append(f"fixed row points at nothing: {p.name}")
            if (r["artist"] or "").strip().lower() in {"various artists", "various"}:
                problems.append(f"{p.name}: still recorded as {r['artist']!r} after a fix")
        return problems

    def run(self, ctx: RunContext) -> StageResult:
        result = self._make_result(dry_run=False)
        use_mb = not ctx.get("various_artists_no_mb", False)
        candidates = self._get_candidates(ctx)

        result.notes.append(f"candidates: {len(candidates)}")
        if not candidates:
            result.notes.append("nothing to do — no Various Artists rows found")
            ctx.record_stage(result)
            return result

        fixed = 0
        unknown = 0
        for row in candidates:
            result.files_processed += 1
            source = Path(row["file_path"])
            if not source.exists():
                result.files_errored += 1
                result.errors.append(f"{source}: file missing on disk")
                continue

            real_artist, strategy = find_real_artist(
                source,
                row.get("title") or "",
                row.get("album") or "",
                use_mb,
                acoustid_key=ctx.config.acousticid_api_key,
            )
            if not real_artist:
                unknown += 1
                result.files_skipped += 1
                continue

            # The leading credit is stripped with the artist AS RECOVERED, before
            # either is converted: "DEAD OR ALIVE - LOVER COME BACK TO ME" no
            # longer starts with "Dead Or Alive". Both are then stored exactly
            # as Normalize stores them (normalize.stored_artist/stored_title),
            # or the next Normalize renames the track (cloud review of #38).
            real_artist = real_artist.strip()
            clean_title = strip_leading_credit(row.get("title") or "", real_artist)
            real_artist = stored_artist(real_artist)
            clean_title = stored_title(clean_title)
            new_genre = self._genre_from_library(ctx, real_artist)
            target = self._target_path(
                ctx,
                {**row, "title": clean_title},
                source,
                real_artist,
                new_genre or row.get("genre"),
            )
            # Database first, then the move, then commit -- so the two cannot
            # disagree. A move is not transactional and cannot be rolled back;
            # a DB write can. Doing it the other way round means a failed
            # UPDATE leaves the file relocated and the row pointing at a path
            # that no longer exists, and with a batched commit that is true
            # for every row back to the last checkpoint.
            #
            # Measured 2026-08-24, in a script that made exactly this mistake:
            # a constraint error rolled the DB back while the filesystem kept
            # all 86 moves. Recovering it needed the destinations re-derived
            # by hand.
            if new_genre:
                ctx.conn.execute(
                    "UPDATE archive SET artist = ?, title = ?, genre = ?, file_path = ? "
                    "WHERE id = ?",
                    (real_artist, clean_title, new_genre, str(target), row["id"]),
                )
            else:
                ctx.conn.execute(
                    "UPDATE archive SET artist = ?, title = ?, file_path = ? WHERE id = ?",
                    (real_artist, clean_title, str(target), row["id"]),
                )
            from ..db import repath_validation_issues

            repath_validation_issues(ctx.conn, source, target)
            try:
                if target != source:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(source), str(target))
            except OSError as exc:
                # Undo the row we just wrote, so neither half lands.
                ctx.conn.rollback()
                result.files_errored += 1
                result.errors.append(f"{source.name}: {exc}")
                continue

            ctx.log_event(
                "VARIOUS_ARTISTS_FIXED",
                file_path=str(target),
                old_value=str(source),
                new_value=str(target),
                stage=self.NAME,
                note=(
                    f"{row.get('artist')} -> {real_artist} (via {strategy})"
                    + (f"; genre -> {new_genre}" if new_genre else "")
                ),
            )
            fixed += 1
            result.files_changed += 1
            logger.info(
                "[various-artists-fix] %s -> %s (%s)", row.get("artist"), real_artist, strategy
            )

            # Committed per row, not per batch: rollback() above discards
            # everything uncommitted, so a batched commit would undo earlier
            # rows whose files had already moved.
            ctx.conn.commit()

        ctx.conn.commit()

        result.notes.append(f"fixed: {fixed}")
        result.notes.append(f"unknown (left as Various Artists): {unknown}")
        if result.files_errored:
            result.success = False

        ctx.record_stage(result)
        return result

    def dry_run(self, ctx: RunContext) -> StageResult:
        result = self._make_result(dry_run=True)
        use_mb = not ctx.get("various_artists_no_mb", False)
        candidates = self._get_candidates(ctx)

        would_fix = 0
        for row in candidates:
            source = Path(row["file_path"])
            if not source.exists():
                continue
            real_artist, strategy = find_real_artist(
                source, row.get("title") or "", row.get("album") or "", use_mb
            )
            if real_artist:
                would_fix += 1
                result.notes.append(f"  {row.get('artist')} -> {real_artist}  (via {strategy})")

        result.files_processed = len(candidates)
        result.notes.insert(0, f"[DRY RUN] {len(candidates)} candidate(s), would fix {would_fix}")
        result.notes.append("  no files moved, no DB changes")

        ctx.record_stage(result)
        return result
