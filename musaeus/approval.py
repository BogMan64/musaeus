#!/usr/bin/env python3
"""
MUSAEUS — Album & Artist Review/Approval Workflow

Generates TSV approval sheets from uncertain/changed metadata in the archive,
then applies human-approved fixes to the catalogue; Tagger writes them into
the files' tags at the next Act 3.

Workflow:
  1. `musaeus review generate`  — Scan archive for fixable issues, write TSV sheets
  2. Human edits the TSV        — Mark approve=yes or approve=no per row
  3. `musaeus review apply`     — Read approved rows and update the catalogue
                                  (the tags follow at the next Act 3)

TSV sheets live in: <vault>/MetaData/review/
  - artist_review.tsv    — Artist name corrections (misspellings, variants, canon)
  - album_review.tsv     — Album name / year / genre corrections
"""

from __future__ import annotations

import contextlib
import csv
import logging
import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from .publish import publish_new
from .safe_save import fsync_dir

logger = logging.getLogger(__name__)


@dataclass
class ReviewEntry:
    """One row in a review sheet."""

    file_path: str
    field_name: str
    current_value: str
    suggested_value: str
    source: str  # e.g. "canon_fuzzy", "lastfm", "manual"
    confidence: float = 0.0
    approve: str = ""  # blank = pending, "yes" = approved, "no" = rejected
    notes: str = ""


@dataclass
class ReviewReport:
    """Summary of a generate or apply run."""

    generated: int = 0
    approved: int = 0
    rejected: int = 0
    pending: int = 0
    applied: int = 0
    errors: list[str] = field(default_factory=list)


# ── TSV I/O ───────────────────────────────────────────────────────────────────

_FIELDS = [
    "approve",
    "file_path",
    "field_name",
    "current_value",
    "suggested_value",
    "source",
    "confidence",
    "notes",
]


#: Rows about one file, filled in by hand (year, genre): the file is the key,
#: and the value Grey typed is kept. Other rows are about a name (artist,
#: album) and keyed by the change they propose.
_PER_FILE_FIELDS = frozenset({"year", "genre"})


def _sheet_key(e: ReviewEntry) -> tuple[str, ...]:
    # Never the notes: Grey may type one, and a typed note lost the mark on the
    # next regenerate (pre-merge review of #173). An album variant is per
    # artist, so its sample file (picked in a fixed order) stands for it.
    if e.field_name in _PER_FILE_FIELDS:
        return (e.field_name, e.file_path)
    if e.field_name == "album":
        return (e.field_name, e.file_path, e.current_value, e.suggested_value)
    return (e.field_name, e.current_value, e.suggested_value)


def _keep_marks(path: Path, entries: list[ReviewEntry]) -> None:
    """Carry Grey's marks from the sheet already there onto the new one.

    Review of slice C, finding 7: generate wrote the sheets from scratch with
    approve blank, so running it again before apply wiped every decision.
    """
    old = {_sheet_key(e): e for e in read_review_tsv(path)}
    for e in entries:
        was = old.get(_sheet_key(e))
        if was is None:
            continue
        # Only what the new row leaves empty: a row written WITH a mark (or a
        # value) keeps its own.
        if not e.approve:
            e.approve = was.approve
        if e.field_name in _PER_FILE_FIELDS and was.suggested_value and not e.suggested_value:
            e.suggested_value = was.suggested_value  # typed by hand
        if was.notes and was.notes != e.notes:
            e.notes = was.notes  # a note Grey typed is kept


def write_review_tsv(path: Path, entries: list[ReviewEntry]) -> int:
    """Write review entries to a TSV file, keeping the marks of the sheet
    already there. Returns count written.

    Written beside the sheet, read back, then published under its name: a
    sheet that was not there and appeared meanwhile is refused. The marks are
    read from the old sheet first, so a crash or full disk mid-write used to
    lose the very marks _keep_marks keeps (Grey's code review, 2026-10-11,
    finding 11; CLAUDE.md: write aside, verify, then rename).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    # A sheet that was already there is this sheet, read above for the
    # marks Grey typed: replacing it is the regeneration. A sheet that was
    # not there is new, and a file that took the name is refused.
    existed = path.exists()
    _keep_marks(path, entries)
    part = path.with_name(path.name + ".part")
    try:
        _write_rows(part, entries)
        if len(read_review_tsv(part)) != len(entries):
            raise OSError(f"{part.name} did not read back whole; {path.name} left as it was")
        if existed:
            os.replace(part, path)
        else:
            try:
                publish_new(part, path)
            except FileExistsError:
                raise FileExistsError(
                    f"{path} appeared while the sheet was written; it was not replaced"
                ) from None
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(part)
        raise
    fsync_dir(path.parent)
    return len(entries)


def _write_rows(path: Path, entries: list[ReviewEntry]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=_FIELDS, delimiter="\t")
        writer.writeheader()
        for e in entries:
            writer.writerow(
                {
                    "approve": e.approve,
                    "file_path": e.file_path,
                    "field_name": e.field_name,
                    "current_value": e.current_value,
                    "suggested_value": e.suggested_value,
                    "source": e.source,
                    "confidence": f"{e.confidence:.2f}",
                    "notes": e.notes,
                }
            )
        fh.flush()
        os.fsync(fh.fileno())


def read_review_tsv(path: Path) -> list[ReviewEntry]:
    """Read review entries from a TSV file."""
    if not path.exists():
        return []
    entries: list[ReviewEntry] = []
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        for row in reader:
            entries.append(
                ReviewEntry(
                    file_path=row.get("file_path", ""),
                    field_name=row.get("field_name", ""),
                    current_value=row.get("current_value", ""),
                    suggested_value=row.get("suggested_value", ""),
                    source=row.get("source", ""),
                    confidence=float(row.get("confidence", 0) or 0),
                    approve=row.get("approve", "").strip().lower(),
                    notes=row.get("notes", ""),
                )
            )
    return entries


# ── Generate review sheets ────────────────────────────────────────────────────


def generate_artist_review(
    conn: sqlite3.Connection,
    canon_path: Path,
    output_path: Path,
) -> ReviewReport:
    """
    Generate artist_review.tsv from archive entries whose artist differs
    from the canonical form.

    Sources of suggestions:
      - ArtistCanon fuzzy match (confidence from match score)
      - Duplicate entries with variant spellings
    """
    report = ReviewReport()

    # Load canon
    from .canon.artist import ArtistCanon

    canon = ArtistCanon(canon_path)

    # Find all unique artists in archive
    rows = conn.execute(
        "SELECT DISTINCT artist, file_path FROM archive "
        "WHERE artist IS NOT NULL AND artist != '' AND status != 'GHOST'"
    ).fetchall()

    entries: list[ReviewEntry] = []
    seen: set[str] = set()

    for row in rows:
        raw_artist = row["artist"]
        file_path = row["file_path"]

        # Skip if already reviewed this artist
        norm_key = raw_artist.strip().lower()
        if norm_key in seen:
            continue

        # In the form Normalize stores, or every canon target with a small
        # word is proposed for "correction" back to lower case, and applying
        # that is undone by the next Normalize (cloud review of #38).
        from .stages.normalize import stored_artist

        resolved = stored_artist(canon.resolve(raw_artist))
        # Only flag if canon resolved differently (and it's not just returning raw)
        if resolved != raw_artist and resolved != raw_artist.strip():
            entries.append(
                ReviewEntry(
                    file_path=file_path,
                    field_name="artist",
                    current_value=raw_artist,
                    suggested_value=resolved,
                    source="canon_fuzzy",
                    confidence=0.88,
                )
            )
            seen.add(norm_key)

    report.generated = len(entries)
    if entries:
        write_review_tsv(output_path, entries)
        logger.info("Wrote %d artist review entries to %s", len(entries), output_path)

    return report


def generate_album_review(
    conn: sqlite3.Connection,
    output_path: Path,
) -> ReviewReport:
    """
    Generate album_review.tsv from archive entries with quality issues:
      - Missing year
      - Missing genre
      - Album name inconsistencies within same artist
    """
    report = ReviewReport()
    entries: list[ReviewEntry] = []

    # Find albums with missing year
    rows = conn.execute(
        "SELECT file_path, artist, album, year, genre FROM archive "
        "WHERE status != 'GHOST' AND (year IS NULL OR year = '' OR genre IS NULL OR genre = '')"
    ).fetchall()

    for row in rows:
        if not row["year"]:
            entries.append(
                ReviewEntry(
                    file_path=row["file_path"],
                    field_name="year",
                    current_value="",
                    suggested_value="",
                    source="missing_metadata",
                    confidence=0.0,
                    notes=f"Album: {row['album'] or '?'}, Artist: {row['artist'] or '?'}",
                )
            )
        if not row["genre"]:
            entries.append(
                ReviewEntry(
                    file_path=row["file_path"],
                    field_name="genre",
                    current_value="",
                    suggested_value="",
                    source="missing_metadata",
                    confidence=0.0,
                    notes=f"Album: {row['album'] or '?'}, Artist: {row['artist'] or '?'}",
                )
            )

    # Find album name inconsistencies (same artist, similar album names)
    artist_albums = conn.execute(
        "SELECT DISTINCT artist, album FROM archive "
        "WHERE status != 'GHOST' AND artist IS NOT NULL AND album IS NOT NULL "
        "ORDER BY artist, album"
    ).fetchall()

    # Group by artist and check for near-duplicate album names
    from collections import defaultdict

    by_artist: dict[str, list[str]] = defaultdict(list)
    for row in artist_albums:
        by_artist[row["artist"]].append(row["album"])

    for artist, albums in by_artist.items():
        if len(albums) < 2:
            continue
        # Simple check: same album with different casing or minor diff
        norm_map: dict[str, list[str]] = defaultdict(list)
        for album in albums:
            norm_map[album.strip().lower()].append(album)
        for _norm, variants in norm_map.items():
            if len(variants) > 1:
                canonical = sorted(variants, key=len)[-1]  # longest = most complete
                for v in variants:
                    if v != canonical:
                        # Find a file with this album
                        sample = conn.execute(
                            "SELECT file_path FROM archive WHERE artist=? AND album=? "
                            "ORDER BY file_path LIMIT 1",
                            (artist, v),
                        ).fetchone()
                        if sample:
                            entries.append(
                                ReviewEntry(
                                    file_path=sample["file_path"],
                                    field_name="album",
                                    current_value=v,
                                    suggested_value=canonical,
                                    source="album_variant",
                                    confidence=0.90,
                                    notes=f"Artist: {artist}",
                                )
                            )

    report.generated = len(entries)
    if entries:
        write_review_tsv(output_path, entries)
        logger.info("Wrote %d album review entries to %s", len(entries), output_path)

    return report


# ── Apply approved fixes ──────────────────────────────────────────────────────


def apply_approved_fixes(
    conn: sqlite3.Connection,
    review_path: Path,
    run_id: str,
    *,
    dry_run: bool = False,
    allowed_genres: set[str] | None = None,
) -> ReviewReport:
    """
    Read a review TSV, apply all rows marked approve=yes to the archive DB.
    Returns a summary report.

    *allowed_genres* is Genre_Allowed.txt: an approved genre must be one of
    them (any letter case; the listed spelling is written).
    """
    from .db import ensure_columns, log_event

    report = ReviewReport()
    entries = read_review_tsv(review_path)
    if not dry_run and any(e.approve == "yes" and e.field_name == "genre" for e in entries):
        # Where an approved genre is marked as Grey's (see below).
        ensure_columns(conn, (("genre_ruled_at", "TEXT"),))

    # A column name cannot be a bound parameter, so it is interpolated -- and
    # it arrives from a TSV a human edits by hand. Interpolating it unchecked
    # meant a typo silently created no-op SQL at best, and at worst a crafted
    # value became arbitrary SQL against the library. (P1-H, 2026-09-09.)
    #
    # The allowlist is read from the live schema rather than hard-coded, so a
    # column added by ensure_columns() is accepted without anyone remembering
    # to update a list here -- and a name that is not a column is refused
    # before it can reach the statement.
    allowed_fields = {row[1] for row in conn.execute("PRAGMA table_info(archive)").fetchall()}

    for entry in entries:
        if entry.approve == "yes":
            report.approved += 1
            if entry.field_name not in allowed_fields:
                report.errors.append(
                    f"{entry.file_path}: refused -- {entry.field_name!r} is not a "
                    f"column of archive. Nothing was changed for this row."
                )
                continue
            if not dry_run:
                # Update archive. field_name is interpolated because SQLite
                # cannot bind an identifier; it is checked against the live
                # schema above, and the VALUE is still bound.
                #
                # What the row is about (review of slice C, finding 8): it
                # updated only the one sample file the sheet named, counted it
                # applied whether or not any row changed, and never checked
                # current_value. An artist correction now reaches every row
                # with that artist; an album variant, that artist's rows with
                # that album; anything else -- a year or genre fill, or a row
                # added by hand -- its one file. Each only while the value is
                # still the one the sheet saw.
                #
                # Library-wide is for artist rows ONLY (Grey's code review,
                # 2026-10-11, finding 8): it was every field but year, genre
                # and album, so a hand-added title fix for "Yesterday" would
                # have retitled every song called "Yesterday".
                col = entry.field_name
                if col == "genre":
                    # A ruling freezes the genre against MasterLaw, so it must
                    # be a genre. A row approved with nothing typed, or with a
                    # misspelling, was stamped; GenreValidate then wrote the
                    # law's genre into it and the stamp froze THAT (pre-merge
                    # review of #180). Refused, and said why.
                    typed = entry.suggested_value.strip()
                    listed = {g.lower(): g for g in allowed_genres or ()}
                    if not typed:
                        report.errors.append(
                            f"{entry.file_path}: genre approved but none typed -- "
                            "type the genre in suggested_value, or mark it no"
                        )
                        continue
                    if listed and typed.lower() not in listed:
                        report.errors.append(
                            f"{entry.file_path}: genre {typed!r} is not in "
                            "Genre_Allowed.txt -- check the spelling"
                        )
                        continue
                    entry.suggested_value = listed.get(typed.lower(), typed)
                    # Grey chose it, so it is a ruling: GenreValidate leaves a
                    # ruled genre alone. Without the stamp the next Act 1
                    # "corrected" Grey's choice back to MasterLaw's as a source
                    # tag (Grey's code review, 2026-10-11, finding 3).
                    changed = conn.execute(
                        "UPDATE archive SET genre = ?, genre_ruled_at = datetime('now') "
                        "WHERE file_path = ? AND COALESCE(genre, '') = ?",
                        (entry.suggested_value, entry.file_path, entry.current_value),
                    ).rowcount
                elif col not in ("artist", "album"):
                    changed = conn.execute(
                        f"UPDATE archive SET {col} = ? WHERE file_path = ? "
                        f"AND COALESCE({col}, '') = ?",
                        (entry.suggested_value, entry.file_path, entry.current_value),
                    ).rowcount
                elif col == "album":
                    owner = conn.execute(
                        "SELECT artist FROM archive WHERE file_path = ?", (entry.file_path,)
                    ).fetchone()
                    changed = 0
                    if owner is not None:
                        changed = conn.execute(
                            "UPDATE archive SET album = ? WHERE album = ? AND artist = ?",
                            (entry.suggested_value, entry.current_value, owner[0]),
                        ).rowcount
                else:
                    changed = conn.execute(
                        f"UPDATE archive SET {col} = ? WHERE {col} = ? "
                        "AND status NOT IN ('GHOST', 'DELETED')",
                        (entry.suggested_value, entry.current_value),
                    ).rowcount
                if changed and col == "file_path":
                    # The sheet may name any archive column, file_path included:
                    # approving one moved the row and left its validation rows
                    # at a path that no longer exists (2026-12-08 audit).
                    from .db import repath_validation_issues

                    repath_validation_issues(conn, entry.file_path, entry.suggested_value)
                if not changed:
                    report.errors.append(
                        f"{entry.field_name} {entry.current_value!r} -> "
                        f"{entry.suggested_value!r}: nothing matched (already changed, "
                        "or the file was refiled) -- run `musaeus review generate` again"
                    )
                    continue
                log_event(
                    conn,
                    run_id,
                    "REVIEW_APPLIED",
                    file_path=entry.file_path,
                    old_value=entry.current_value,
                    new_value=entry.suggested_value,
                    stage="approval",
                    note=f"{entry.field_name} ({entry.source}): {changed} row(s)",
                )
                report.applied += 1
        elif entry.approve == "no":
            report.rejected += 1
        else:
            report.pending += 1

    if not dry_run and report.applied > 0:
        conn.commit()

    return report


# ── CLI entry points ──────────────────────────────────────────────────────────


def cmd_review_generate(dry_run: bool = False) -> int:
    """Generate review sheets from current archive state."""
    import sys

    from .config import get_config
    from .db import open_db

    try:
        cfg = get_config()
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    review_dir = cfg.meta_dir / "review"
    review_dir.mkdir(parents=True, exist_ok=True)

    conn = open_db(cfg.db_path)
    try:
        mode = " [DRY RUN]" if dry_run else ""
        print(f"\nMusaeus review generate{mode}")
        print(f"  Output: {review_dir}")
        print()

        # Artist review
        artist_path = review_dir / "artist_review.tsv"
        canon_path = cfg.meta_dir / "artist_canon.tsv"
        artist_report = generate_artist_review(conn, canon_path, artist_path)
        print(f"  Artist review : {artist_report.generated} entries")
        if artist_report.generated > 0:
            print(f"    → {artist_path}")

        # Album review
        album_path = review_dir / "album_review.tsv"
        album_report = generate_album_review(conn, album_path)
        print(f"  Album review  : {album_report.generated} entries")
        if album_report.generated > 0:
            print(f"    → {album_path}")

        total = artist_report.generated + album_report.generated
        if total == 0:
            print("\n  ✓ No review items found — library metadata is clean.")
        else:
            print(f"\n  Total: {total} entries generated for review.")
            print("  Edit the TSV files, set approve=yes or approve=no, then run:")
            print("    musaeus review apply")

        print()
        return 0
    finally:
        conn.close()


def cmd_review_apply(dry_run: bool = False) -> int:
    """Apply approved fixes from review sheets."""
    import sys

    from .config import get_config
    from .context import RunContext
    from .db import open_db

    try:
        cfg = get_config()
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    review_dir = cfg.meta_dir / "review"
    conn = open_db(cfg.db_path)

    try:
        ctx = RunContext.new(cfg, conn, dry_run=dry_run)
        mode = " [DRY RUN]" if dry_run else ""
        print(f"\nMusaeus review apply{mode}")
        print(f"  Source: {review_dir}")
        print()

        total_errors = 0
        from .stages.genre_validate import GenreValidateStage

        vocabulary = GenreValidateStage._allowed_vocabulary(ctx)

        total_applied = 0
        total_approved = 0
        total_rejected = 0
        total_pending = 0

        for tsv_name in ("artist_review.tsv", "album_review.tsv"):
            tsv_path = review_dir / tsv_name
            if not tsv_path.exists():
                print(f"  {tsv_name}: not found (skipped)")
                continue

            report = apply_approved_fixes(
                conn, tsv_path, ctx.run_id, dry_run=dry_run, allowed_genres=vocabulary
            )
            print(f"  {tsv_name}:")
            print(f"    Approved : {report.approved}")
            print(f"    Rejected : {report.rejected}")
            print(f"    Pending  : {report.pending}")
            if not dry_run:
                print(f"    Applied  : {report.applied}")
            # Shown, or "nothing matched" and "not a column" were invisible and
            # the command said "Applied 0" with exit 0 (pre-merge review of #173).
            for err in report.errors:
                print(f"    NOT APPLIED: {err}", file=sys.stderr)
            total_errors += len(report.errors)

            total_applied += report.applied
            total_approved += report.approved
            total_rejected += report.rejected
            total_pending += report.pending

        print()
        if total_approved == 0:
            print("  No approved entries found. Edit the TSV and set approve=yes.")
        elif dry_run:
            print(f"  Would apply {total_approved} fix(es).")
        else:
            print(f"  ✓ Applied {total_applied} fix(es) to archive.")
            if total_pending > 0:
                print(f"    {total_pending} entries still pending review.")

        if total_errors:
            print(f"  {total_errors} approved row(s) were NOT applied (listed above).")
        ctx.finish()
        print()
        return 1 if total_errors else 0
    finally:
        conn.close()


def cmd_review_status() -> int:
    """Show status of pending review sheets."""
    import sys

    from .config import get_config

    try:
        cfg = get_config()
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    review_dir = cfg.meta_dir / "review"
    print("\nMusaeus Review Status")
    print(f"  Review dir: {review_dir}")
    print()

    if not review_dir.exists():
        print("  No review sheets found. Run: musaeus review generate")
        print()
        return 0

    for tsv_name in ("artist_review.tsv", "album_review.tsv"):
        tsv_path = review_dir / tsv_name
        if not tsv_path.exists():
            print(f"  {tsv_name}: not found")
            continue

        entries = read_review_tsv(tsv_path)
        approved = sum(1 for e in entries if e.approve == "yes")
        rejected = sum(1 for e in entries if e.approve == "no")
        pending = sum(1 for e in entries if e.approve not in ("yes", "no"))

        print(f"  {tsv_name}: {len(entries)} entries")
        print(f"    ✓ approved={approved}  ✗ rejected={rejected}  ○ pending={pending}")

    print()
    return 0
