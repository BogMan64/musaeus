#!/usr/bin/env python3
"""
One-off, real-data removal of tribute-band/cover recordings from the live
ALAC-Library, per Grey's 2026-08-12 request: these 28 archive rows (14
unique songs) are cover versions credited to a tribute act rather than the
genuine performing artist. They get physically moved out of ALAC-Library
into TRIBUTE_REMOVED_FOR_REVIEW/<date>/ (never deleted -- same reversible
convention as DupeResolver's DUPES_MOVED_FOR_REVIEW), archive.status is set
to 'TRIBUTE_REVIEW' (a new, distinct status -- not CATALOGUED, not
DUPE_REVIEW), an event is logged per move, and one row per unique song is
appended to TuneMyMusic_Tribute_Replacements.csv so Grey can find/buy the
genuine recording later.

Two rows (Neil Young Tribute Band "Cinnamon Girl" id 11098, Piano Tribute
Players "Seven Nation Army" id 11547) were already relocated into
DUPES_MOVED_FOR_REVIEW by the DupeResolver EXACT-cluster fix earlier today
-- they are moved again from there into TRIBUTE_REMOVED_FOR_REVIEW so their
status/location correctly reflects "tribute recording pending replacement"
rather than "flagged as a duplicate".

Deliberately NOT a generic reusable tool: this is a hardcoded, one-time
list of specific rowids identified by hand (Tribute Stars' two tracks have
no source-artist tag at all -- Bob Dylan was identified by song knowledge,
per Grey's explicit confirmation), not something to re-run against future
data automatically.

Usage:
    python3 scripts/musaeus_remove_tribute_tracks.py            # dry run (default)
    python3 scripts/musaeus_remove_tribute_tracks.py --execute  # actually move files + write DB
"""

import argparse
import csv
import shutil
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from musaeus.config import MusicConfig
from musaeus.db import SET_ASIDE_STATUSES
from musaeus.hasher import HasherError, audio_hash
from musaeus.stages.organize import build_track_filename, sanitize_path_component, unique_path

CFG = MusicConfig.from_env()
DB_PATH = str(CFG.db_path)
ALAC_LIBRARY = CFG.alac_library
# REVIEW/ lives outside Libraries/ since 2026-09-20 -- take it from config,
# never from a literal folder name, so it follows if it moves again.
REVIEW_ROOT = CFG.tribute_review_dir
TUNEMYMUSIC_CSV = ALAC_LIBRARY / "TuneMyMusic_Tribute_Replacements.csv"
BATCH_DATE = "2026-08-12"

#: Tables that name a master by path -- the same list organize._apply_rename
#: keeps. Every one of them follows a move; a baseline left naming the vacated
#: path makes a later arrival there look like rot (audit 2026-12-01, M38).
PATH_COLUMNS = (
    ("archive_tier_hashes", "path"),
    ("duplicates", "file_path"),
    ("validation_issues", "file_path"),
    ("metadata_cache", "file_path"),
)

# rowid -> (real_artist, clean_title, tribute_act_tag)
ROWS = {
    # Neil Young Tribute Band, The -> Neil Young
    11097: ("Neil Young", "After the Gold Rush", "Neil Young Tribute Band, The"),
    12877: ("Neil Young", "After the Gold Rush", "Neil Young Tribute Band, The"),
    11098: ("Neil Young", "Cinnamon Girl", "Neil Young Tribute Band, The"),
    12876: ("Neil Young", "Cinnamon Girl", "Neil Young Tribute Band, The"),
    11099: ("Neil Young", "Like A Hurricane", "Neil Young Tribute Band, The"),
    12878: ("Neil Young", "Like A Hurricane", "Neil Young Tribute Band, The"),
    11100: ("Neil Young", "Old Man", "Neil Young Tribute Band, The"),
    12879: ("Neil Young", "Old Man", "Neil Young Tribute Band, The"),
    11101: ("Neil Young", "Southern Man", "Neil Young Tribute Band, The"),
    12880: ("Neil Young", "Southern Man", "Neil Young Tribute Band, The"),
    # Various Artists - The Eagles Tribute -> Eagles
    15916: ("Eagles", "Hotel California", "Various Artists - The Eagles Tribute"),
    16838: ("Eagles", "Hotel California", "Various Artists - The Eagles Tribute"),
    15917: ("Eagles", "Life In The Fast Lane", "Various Artists - The Eagles Tribute"),
    16839: ("Eagles", "Life In The Fast Lane", "Various Artists - The Eagles Tribute"),
    15918: ("Eagles", "Lyin' Eyes", "Various Artists - The Eagles Tribute"),
    16840: ("Eagles", "Lyin' Eyes", "Various Artists - The Eagles Tribute"),
    15919: ("Eagles", "One Of These Nights", "Various Artists - The Eagles Tribute"),
    16841: ("Eagles", "One Of These Nights", "Various Artists - The Eagles Tribute"),
    15920: ("Eagles", "Take It To The Limit", "Various Artists - The Eagles Tribute"),
    16842: ("Eagles", "Take It To The Limit", "Various Artists - The Eagles Tribute"),
    # Tribute Stars -> Bob Dylan (no source-artist tag in file; identified by song)
    15740: ("Bob Dylan", "All Along The Watchtower", "Tribute Stars"),
    16717: ("Bob Dylan", "All Along The Watchtower", "Tribute Stars"),
    15741: ("Bob Dylan", "Knockin' On Heaven's Door", "Tribute Stars"),
    16718: ("Bob Dylan", "Knockin' On Heaven's Door", "Tribute Stars"),
    # Piano Tribute Players -> The White Stripes
    11547: ("The White Stripes", "Seven Nation Army", "Piano Tribute Players"),
    13453: ("The White Stripes", "Seven Nation Army", "Piano Tribute Players"),
    # Garth Brooks Tribute -> Garth Brooks
    6285: ("Garth Brooks", "Friends in Low Places", "Garth Brooks Tribute"),
    6286: ("Garth Brooks", "Friends in Low Places", "Garth Brooks Tribute"),
}


def make_run_id() -> str:
    stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"run_{stamp}_{uuid.uuid4().hex[:6]}"


def target_path(tribute_act: str, album: str, title: str, source: Path) -> Path:
    filename = build_track_filename(tribute_act, title, source.suffix)
    dest_dir = (
        REVIEW_ROOT
        / BATCH_DATE
        / sanitize_path_component(tribute_act)
        / sanitize_path_component(album or "Unsorted")
    )
    return unique_path(dest_dir / filename)


def _rollback_savepoint(conn: sqlite3.Connection, name: str) -> None:
    """Undo a savepoint, or tolerate one a transaction-ending error removed.

    A disk-full or I/O error, and `RAISE(ROLLBACK)`, abandon the whole
    transaction and with it the savepoint; the file still has to be put back
    (CodeRabbit, review of #364).
    """
    try:
        conn.execute(f"ROLLBACK TO {name}")
        conn.execute(f"RELEASE {name}")
    except sqlite3.Error:
        conn.rollback()


def refusal(row: sqlite3.Row, source: Path, *, include_held: bool) -> str | None:
    """Why this row must not be moved, or None when it may be.

    A recorded path is not an identity (audit 2026-12-01, M23): the file at
    the path may have been replaced since the row was written, and this script
    would move it and stamp it TRIBUTE_REVIEW, which puts it in the 30-day
    delete queue. The row carries the audio_hash of the recording it describes,
    so the file is decoded and compared first.
    """
    if row["status"] in SET_ASIDE_STATUSES and not include_held:
        return f"already held as {row['status']}; --include-held moves it again"
    recorded = row["audio_hash"]
    if not recorded:
        return "the row records no audio_hash, so the file cannot be proved to be it"
    try:
        actual = audio_hash(source, strict=True)
    except HasherError as exc:
        return f"could not decode {source} ({exc}); refusing to move it"
    if actual != recorded:
        return (
            f"the file at {source} is not the recorded audio "
            f"(recorded {recorded}, file {actual}); refusing to move it"
        )
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--execute",
        action="store_true",
        help="Actually move files and write DB changes (default: dry run)",
    )
    ap.add_argument(
        "--include-held",
        action="store_true",
        help="move a row the pipeline already holds (DUPE_REVIEW, TRIBUTE_REVIEW, ...)",
    )
    args = ap.parse_args()

    # Writing moves masters and their rows: never beside another job on the
    # archive (audit M10). A dry run stays lock-free and always askable.
    if args.execute:
        from musaeus.masters_lock import hold_for_process

        hold_for_process(exclusive=True, what="scripts/musaeus_remove_tribute_tracks.py")

    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    run_id = make_run_id()

    ids = list(ROWS.keys())
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        "SELECT id, artist, album, title, file_path, status, audio_hash "
        f"FROM archive WHERE id IN ({placeholders})",
        ids,
    ).fetchall()
    found = {r["id"]: r for r in rows}

    missing = set(ids) - set(found)
    errors: list[str] = []
    if missing:
        # A one-off list that finds nothing must not report success: 0 of 28
        # on today's catalogue would otherwise look like a clean run (audit
        # 2026-12-01, M23).
        message = (
            f"{len(missing)} of {len(ids)} expected rowid(s) not found in archive: "
            f"{sorted(missing)}"
        )
        print(f"ERROR: {message}")
        errors.append(message)

    print(f"{'EXECUTING' if args.execute else 'DRY RUN'} -- {len(found)} row(s), run_id={run_id}\n")

    moved_for_csv: dict[tuple[str, str], dict] = {}  # (real_artist, clean_title) -> info
    moved_count = 0

    for rowid, row in sorted(found.items()):
        real_artist, clean_title, tribute_act = ROWS[rowid]
        source = Path(row["file_path"])
        if not source.is_file():
            errors.append(f"id={rowid}: file missing on disk: {source}")
            print(f"  [ERROR] id={rowid} missing on disk: {source}")
            continue
        problem = refusal(row, source, include_held=args.include_held)
        if problem:
            errors.append(f"id={rowid}: {problem}")
            print(f"  [ERROR] id={rowid}: {problem}")
            continue

        dest = target_path(tribute_act, row["album"], row["title"], source)
        print(f"  id={rowid:<6} [{row['status']:<11}] {source.name}")
        print(f"           -> {dest}")
        print(f"           real artist: {real_artist}")

        if args.execute:
            # The move and the catalogue writes are one unit, as
            # organize._apply_rename does it: a failure must leave the file and
            # the row where they started, never a file in REVIEW and a row
            # still naming the ARCHIVE path (audit 2026-12-01, M22).
            conn.execute("SAVEPOINT tribute_move")
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(source), str(dest))
            except OSError as exc:
                _rollback_savepoint(conn, "tribute_move")
                errors.append(f"id={rowid}: move failed: {exc}")
                print(f"           [ERROR] move failed: {exc}")
                continue
            try:
                conn.execute(
                    "UPDATE archive SET status = 'TRIBUTE_REVIEW', file_path = ? WHERE rowid = ?",
                    (str(dest), rowid),
                )
                conn.execute(
                    """
                    INSERT INTO events (run_id, event_type, file_path, old_value, new_value, stage, note)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        "TRIBUTE_MOVED_FOR_REVIEW",
                        str(dest),
                        str(source),
                        str(dest),
                        "tribute-removal-manual",
                        f"tribute_act={tribute_act} real_artist={real_artist} title={clean_title}",
                    ),
                )
                # Every row that names the master by path follows it, or a
                # later arrival at the vacated path is judged against a stale
                # baseline (audit 2026-12-01, M38). Deleting, not repointing:
                # the file is in REVIEW and has no baseline there.
                for table, column in PATH_COLUMNS:
                    if conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (table,),
                    ).fetchone():
                        conn.execute(f"DELETE FROM {table} WHERE {column} = ?", (str(source),))
                conn.execute("RELEASE tribute_move")
                conn.commit()
            except sqlite3.Error as exc:
                _rollback_savepoint(conn, "tribute_move")
                print(
                    f"           [ERROR] DB write failed: {exc} -- moving the file back",
                    file=sys.stderr,
                )
                try:
                    shutil.move(str(dest), str(source))
                except OSError as revert_exc:
                    print(
                        f"           [ERROR] could not move it back: {revert_exc} -- the "
                        f"file is at {dest}, the row still says {source}",
                        file=sys.stderr,
                    )
                    errors.append(
                        f"id={rowid}: DB write failed and the file could not be moved "
                        f"back ({revert_exc}); it is at {dest}"
                    )
                    continue
                errors.append(f"id={rowid}: DB write failed, file moved back: {exc}")
                continue

        key = (real_artist, clean_title)
        moved_for_csv.setdefault(
            key,
            {
                "artist": real_artist,
                "title": clean_title,
                "tribute_act": tribute_act,
                "example_tribute_title": row["title"],
                "example_original_path": str(source),
            },
        )
        moved_count += 1

    if args.execute and moved_for_csv:
        is_new = not TUNEMYMUSIC_CSV.exists()
        TUNEMYMUSIC_CSV.parent.mkdir(parents=True, exist_ok=True)
        with open(TUNEMYMUSIC_CSV, "a", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            if is_new:
                writer.writerow(
                    [
                        "artist",
                        "title",
                        "tribute_act",
                        "example_tribute_title",
                        "example_original_path",
                    ]
                )
            for key in sorted(moved_for_csv):
                info = moved_for_csv[key]
                writer.writerow(
                    [
                        info["artist"],
                        info["title"],
                        info["tribute_act"],
                        info["example_tribute_title"],
                        info["example_original_path"],
                    ]
                )
        print(f"\nWrote {len(moved_for_csv)} unique-song row(s) to {TUNEMYMUSIC_CSV}")

    conn.close()

    print(f"\n{'Moved' if args.execute else 'Would move'}: {moved_count}/{len(found)} row(s)")
    print(f"Unique songs: {len(moved_for_csv)}")
    if errors:
        print(f"\nErrors ({len(errors)}):")
        for e in errors:
            print(f"  {e}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
