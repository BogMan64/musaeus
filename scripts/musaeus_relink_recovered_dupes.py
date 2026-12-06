#!/usr/bin/env python3
"""
MUSAEUS — Relink recovered DUPE_REVIEW rows (2026-08-14 incident)

Context: ALAC-Library/2026-08-12 vanished from disk (cause still
unconfirmed) while archive.db kept 14,467 CATALOGUED rows pointing at
it. The 2026-08-14 overnight run re-ingested a large share of the same
music from its original source; CrossDupe correctly flagged those
fresh imports as "already in ALAC-Library" against the (by-then
phantom) 2026-08-12 records, and DupeResolver correctly moved them to
DUPES_MOVED_FOR_REVIEW -- correct behavior IF the original had still
been there. It wasn't.

A hash cross-reference against ALAC-Library/_history/hash_index.db
(Finalize's own independent ledger of every audio_hash ever finalized,
untouched by this incident) plus an exhaustive full-filesystem
audio_hash scan of every file on the music drive confirmed:
  - 10,644 DUPE_REVIEW rows: audio content verified alive on disk,
    misfiled as "duplicate of" a file that no longer exists anywhere.
  - Every one of those 10,644 was individually checked against its own
    DUPE_MOVED_FOR_REVIEW event's kept= reference: in 0/10,644 cases
    does the kept file still exist. None of these are genuine
    duplicates of currently-valid content.
  - 4,608 rows: no matching audio content found anywhere on the
    filesystem. Genuinely gone -- out of scope for this script,
    GhostStage's to mark.

What this script does: for each recovered row, move the file from its
DUPES_MOVED_FOR_REVIEW holding location to where it would have landed
under a normal Finalize (ALAC-Library/<today>/<Artist>/<Album>/<Track>,
same build_track_filename/sanitize_path_component/unique_path
convention Finalize and DupeResolver already use), and flip
archive.status back to CATALOGUED with the new path. duplicates rows
are left untouched -- they're a historical ledger of what DupeResolver
did and why, not something to rewrite.

Safety:
  - Dry run (no --execute) by default -- prints exactly what would
    move where and what the DB update would be, no writes.
  - --limit N caps how many rows are shown/touched, for reviewing a
    sample before running against everything.
  - Every row is re-verified live at run time (status still
    DUPE_REVIEW, file still exists at its current path, target does
    not already exist) -- no reliance on a stale snapshot.
  - unique_path() prevents clobbering anything already at the target.
  - Logs a RELINK_RECOVERED event per row (old_value/new_value) for a
    full audit trail, same shape as DupeResolver's own event logging.
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from musaeus.config import get_config  # noqa: E402  (the vault comes from settings.env)
from musaeus.db import open_db  # noqa: E402
from musaeus.hasher import HasherError, audio_hash  # noqa: E402
from musaeus.stages.hold_expiry import keeper_in_library  # noqa: E402
from musaeus.stages.organize import (  # noqa: E402
    build_track_filename,
    sanitize_path_component,
    unique_path,
)

# Config is the only place these paths are derived. The script used to name
# `ALAC-Library` (hyphen) and `_history/hash_index.db` itself; neither exists
# on the vault, so it died at the ATTACH (audit 2026-12-01, L7).
_CFG = get_config()
VAULT_ROOT = _CFG.vault_root
DB_PATH = _CFG.db_path
HASH_INDEX_PATH = _CFG.hash_index_path
ALAC_LIBRARY = _CFG.alac_library


def _rollback_savepoint(conn: sqlite3.Connection, name: str) -> str | None:
    """Undo a savepoint, or tolerate one a transaction-ending error removed.

    A disk-full or I/O error, and `RAISE(ROLLBACK)`, abandon the whole
    transaction and with it the savepoint; the file still has to be put back.
    Returns a problem when the connection could not be rolled back at all,
    so the caller restores the file and stops before anything commits it.
    """
    try:
        conn.execute(f"ROLLBACK TO {name}")
        conn.execute(f"RELEASE {name}")
        return None
    except sqlite3.Error:
        pass
    try:
        conn.rollback()
        return None
    except sqlite3.Error as exc:
        return f"the catalogue could not be rolled back after the failed write: {exc}"


def _keeper_indeterminate(conn: sqlite3.Connection, source: Path) -> str | None:
    """Why the keeper question cannot be answered for this row, or None.

    `duplicates.audio_hash` was added by a migration and stays NULL on rows
    that predate it. `keeper_in_library` matches by hash, so a NULL member is
    invisible: a keeper the group still holds would look absent and the held
    copy would be relinked beside it (CodeRabbit, #365).
    """
    # The resolver moves a duplicate to the hold but leaves
    # `duplicates.file_path` naming the original place, so the group has to be
    # found through the move event as well (CodeRabbit, #365).
    paths = [str(source)]
    frontier = [str(source)]
    while frontier:
        current = frontier.pop()
        for (old,) in conn.execute(
            "SELECT old_value FROM events "
            "WHERE event_type = 'DUPE_MOVED_FOR_REVIEW' AND new_value = ?",
            (current,),
        ):
            if old and old not in paths:
                paths.append(old)
                frontier.append(old)
    marks = ",".join("?" * len(paths))
    members = conn.execute(
        f"""
        SELECT group_id, audio_hash FROM duplicates
         WHERE file_path IN ({marks})
            OR group_id IN (SELECT group_id FROM duplicates WHERE file_path IN ({marks}))
        """,
        (*paths, *paths),
    ).fetchall()
    for member in members:
        if member["audio_hash"] is None:
            return (
                f"duplicates group {member['group_id']} has a member with no audio_hash, "
                "so the copy this row was kept against cannot be identified"
            )
    return None


def _batch_date() -> str:
    return datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")


def _ledger_hashes() -> set[str]:
    """Every audio hash the ledger says was finalized, read on its own
    connection.

    The ledger is opened `mode=ro` directly: a plain ATTACH would open it for
    writing and create it when missing, and an ATTACH of a `file:` URI only
    stays read-only on SQLite builds that interpret URI filenames for a
    connection opened without them. A separate URI connection asks for what
    this needs and nothing more (CodeRabbit on #367).
    """
    ledger = Path(HASH_INDEX_PATH)
    conn = sqlite3.connect(f"{ledger.as_uri()}?mode=ro", uri=True)
    try:
        return {r[0] for r in conn.execute("SELECT audio_hash FROM finalized_hashes") if r[0]}
    finally:
        conn.close()


def _recovered_rows(conn: sqlite3.Connection) -> list[dict]:
    """Rows whose hash the ledger says was finalized, found through `h`.

    The ledger's hashes are copied into a temp table on the catalogue
    connection rather than attached: no ATTACH, no URI-flag dependence, and
    the catalogue is only ever read.
    """
    hashes = _ledger_hashes()
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS ledger_hashes (audio_hash TEXT PRIMARY KEY)")
    conn.execute("DELETE FROM ledger_hashes")
    conn.executemany("INSERT OR IGNORE INTO ledger_hashes VALUES (?)", [(h,) for h in hashes])
    # Close the transaction the temp-table writes opened. Left open, the
    # archive query below pins its WAL snapshot, and any catalogue write
    # another tool commits in between makes the next UPDATE fail with
    # SQLITE_BUSY_SNAPSHOT ("database is locked"); the savepoint rollback
    # then leaves every later row on the same stale snapshot (CodeRabbit
    # on #367).
    conn.commit()
    rows = conn.execute(
        """
        SELECT a.file_path, a.audio_hash, a.artist, a.album, a.title, a.ext
          FROM main.archive a
          JOIN ledger_hashes h ON h.audio_hash = a.audio_hash
         WHERE a.status = 'DUPE_REVIEW'
         GROUP BY a.file_path
        """
    ).fetchall()
    return [dict(r) for r in rows]


def _target_path(row: dict, source: Path, batch_date: str) -> Path:
    artist = row.get("artist") or "Unknown Artist"
    album = row.get("album") or "Unsorted"
    title = row.get("title") or "Unknown Title"
    filename = build_track_filename(artist, title, source.suffix)
    target_dir = (
        ALAC_LIBRARY / batch_date / sanitize_path_component(artist) / sanitize_path_component(album)
    )
    return unique_path(target_dir / filename)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Relink recovered DUPE_REVIEW rows back into ALAC-Library"
    )
    parser.add_argument(
        "--limit", type=int, default=None, help="Only process the first N matching rows"
    )
    parser.add_argument(
        "--execute", action="store_true", help="Actually move files + update DB (default: dry run)"
    )
    args = parser.parse_args()

    if args.execute:
        # This script writes to the masters. The lock is what makes two
        # jobs on the archive impossible, and a dry run stays lock-free
        # so it can always be asked (gate/lock gap, 2026-11-25).
        from musaeus.masters_lock import hold_for_process

        hold_for_process(exclusive=True, what="scripts/musaeus_relink_recovered_dupes.py")

    # open_db is the only opener that applies the live column migrations, and
    # the keeper check below reads duplicates.audio_hash. A dry run must not
    # write the schema, and open_db migrates on open (CodeRabbit, #365) --
    # so it opens `mode=ro`, which also cannot create a missing catalogue.
    try:
        conn = (
            open_db(Path(DB_PATH))
            if args.execute
            else sqlite3.connect(f"{Path(DB_PATH).as_uri()}?mode=ro", uri=True)
        )
    except sqlite3.Error as exc:
        print(f"cannot open the catalogue at {DB_PATH}: {exc}", file=sys.stderr)
        return 1
    conn.row_factory = sqlite3.Row
    # A catalogue no migration-aware command has opened yet has no
    # duplicates.audio_hash, so the keeper cannot be asked. The dry run says
    # so per row instead of crashing halfway (CodeRabbit, #365).
    keeper_checkable = any(
        r[1] == "audio_hash" for r in conn.execute("PRAGMA table_info(duplicates)")
    )

    try:
        rows = _recovered_rows(conn)
    except sqlite3.Error as exc:
        print(f"cannot read the hash ledger at {HASH_INDEX_PATH}: {exc}", file=sys.stderr)
        return 1
    if args.limit:
        rows = rows[: args.limit]

    batch_date = _batch_date()
    mode = "EXECUTING" if args.execute else "DRY RUN (pass --execute to actually perform this)"
    print(f"{mode} — {len(rows)} row(s) to process, target batch date {batch_date}\n")

    moved = 0
    skipped = 0
    failed = 0
    for row in rows:
        source = Path(row["file_path"])

        # Live re-check -- never trust the snapshot taken above.
        current = conn.execute(
            "SELECT status FROM archive WHERE file_path = ?", (str(source),)
        ).fetchone()
        if not current or current["status"] != "DUPE_REVIEW":
            print(f"  SKIP  {source.name}: no longer DUPE_REVIEW (already handled)")
            skipped += 1
            continue
        if not source.exists():
            print(f"  SKIP  {source.name}: file no longer exists at recorded path")
            skipped += 1
            continue

        target = _target_path(row, source, batch_date)
        if target.exists():
            print(f"  SKIP  {source.name}: target already exists ({target})")
            skipped += 1
            continue

        # The row is only proof of what the file was when it was hashed. A
        # truncated copy, a different take or rot in the hold would be filed
        # and catalogued as a recording it is not (audit 2026-12-01, M18).
        try:
            actual = audio_hash(source, strict=True)
        except HasherError as exc:
            print(f"  SKIP  {source.name}: cannot hash ({exc})")
            skipped += 1
            continue
        if actual != row["audio_hash"]:
            print(
                f"  SKIP  {source.name}: audio_hash mismatch "
                f"(row {row['audio_hash']}, file {actual})"
            )
            skipped += 1
            continue

        # The duplicate decision itself, re-checked live: if the copy this row
        # was kept against is still catalogued on disk, this is a real
        # duplicate and must stay in the hold (hold_expiry's own rule, M17).
        if not keeper_checkable:
            print(
                f"  SKIP  {source.name}: the catalogue has no duplicates.audio_hash "
                "column, so the keeper cannot be checked"
            )
            skipped += 1
            continue
        if keeper_in_library(conn, row["audio_hash"]):
            print(f"  SKIP  {source.name}: the copy kept over it is still in the library")
            skipped += 1
            continue
        # "No keeper found" is not "no keeper": a group whose hashes the
        # migration never filled cannot answer, and an unanswered check must
        # not become a relink (CodeRabbit, #365).
        why_unknown = _keeper_indeterminate(conn, source)
        if why_unknown:
            print(f"  SKIP  {source.name}: {why_unknown}")
            skipped += 1
            continue

        print(f"  [{row.get('artist')} — {row.get('title')}]")
        print(f"    from: {source}")
        print(f"    to:   {target}")
        print("    DB:   archive.status DUPE_REVIEW -> CATALOGUED, file_path -> new path")

        if not args.execute:
            moved += 1
            continue

        # The unit must exist before the bytes leave the hold. A SAVEPOINT
        # that cannot be created -- a closed connection, a disk-full or a
        # corrupt catalogue -- used to raise AFTER the move, stranding the
        # audio at the new path with its row still naming the old one.
        try:
            conn.execute("SAVEPOINT relink_move")
        except sqlite3.Error as exc:
            failed += 1
            print(f"    FAILED (DB): {exc} -- the file was not moved", file=sys.stderr)
            continue

        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(target))
        except OSError as exc:
            # Nothing was written, so this only releases the empty unit. A
            # move that did not happen is a failure, not a skip: the row is
            # still in the hold and the run must not report a clean exit.
            _rollback_savepoint(conn, "relink_move")
            failed += 1
            print(f"    FAILED (MOVE): {exc} -- nothing was changed", file=sys.stderr)
            continue

        # The move and the catalogue writes are one unit: a failed UPDATE must
        # leave the file and the row where they started, not the audio at the
        # new path with a row still naming the old one (audit 2026-12-01, M19).
        try:
            conn.execute(
                "UPDATE archive SET status = 'CATALOGUED', file_path = ? WHERE file_path = ?",
                (str(target), str(source)),
            )
            conn.execute(
                "INSERT INTO events (run_id, event_type, file_path, old_value, new_value, stage, note) "
                "VALUES (?, 'RELINK_RECOVERED', ?, ?, ?, 'relink-recovered-dupes', ?)",
                (
                    f"relink_{datetime.now(tz=timezone.utc).strftime('%Y%m%dT%H%M%SZ')}",
                    str(target),
                    str(source),
                    str(target),
                    f"audio_hash={row['audio_hash']} recovered from phantom-duplicate misclassification",
                ),
            )
            conn.execute("RELEASE relink_move")
            conn.commit()
        except sqlite3.Error as exc:
            stuck = _rollback_savepoint(conn, "relink_move")
            failed += 1
            print(f"    FAILED (DB): {exc} -- reverting the move", file=sys.stderr)
            # Whatever the rollback did, the file goes back first: a connection
            # that could not be rolled back must not keep an audio file out of
            # the hold (CodeRabbit, #365).
            try:
                shutil.move(str(target), str(source))
            except OSError as revert_exc:
                print(
                    f"    ALSO FAILED to revert the move: {revert_exc} -- the file is at "
                    f"{target}, the row still says {source}",
                    file=sys.stderr,
                )
                return 1
            if stuck:
                print(f"    {stuck}; stopping before anything commits it", file=sys.stderr)
                return 1
            skipped += 1
            continue
        moved += 1
        print("    done")

    print(f"\n{moved} {'relinked' if args.execute else 'would relink'}, {skipped} skipped.")
    if failed:
        print(f"{failed} row(s) failed and were left in the hold.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
