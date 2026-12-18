#!/usr/bin/env python3
"""
MUSAEUS — one-off recovery for the 2026-08-17/18 dupe cascade.

WHAT HAPPENED
    hash_index.db is an append-only ledger of "this audio was finalized
    once". It deliberately survives DB resets, and nothing prunes an entry
    when the file it names is later moved. CrossDupeStage read a hit as
    "a copy is already held" without checking that the indexed path still
    existed, so once a file had been relocated into
    DUPES_MOVED_FOR_REVIEW, its stale ledger entry outlived it and the
    next pass flagged it as a cross-batch duplicate -- of itself.

    Net effect: 25,890 files (94.5% of the library) sat in quarantine
    against 1,503 live ones, and 10,597 of them were the ONLY copy of
    their audio anywhere in the database. Duplicates of nothing.

WHY THIS RESTORES IN PLACE RATHER THAN REPROCESSING
    These files are not damaged and were never partially processed --
    they went all the way through Finalize before being quarantined
    (which is exactly why they are in the ledger at all). Of the 10,597:
    8,989 are fully finalized, 7,411 carry loudness, 3,727 carry BPM.

    Moving them back to INBOX for a fresh pipeline run would discard all
    of that and re-derive it: ffprobe, an ffmpeg re-encode in
    Canonicalize, an ffmpeg loudness pass in Forge, and Essentia for BPM
    -- hours to days of compute to reproduce numbers that are already
    correct and already stored. Worse, Canonicalize re-encoding would
    change audio_hash again, which is the very continuity this recovery
    is trying to restore.

    Only two things are actually wrong with each row: file_path points
    into the quarantine folder, and status says DUPE_REVIEW. Both are
    fixed here directly. Verified before writing this: all 10,597 source
    files exist, and ZERO target paths are occupied.

SAFETY
    - Restores ONLY files whose audio_hash appears exactly once in the
      whole archive table. A file with another copy somewhere is a
      plausible genuine duplicate and is left strictly alone.
    - Per SOP 4.12: disk move first, DB update by rowid second, and the
      disk move is reverted if the DB write fails.
    - Never deletes an audio file.
    - Refuses to overwrite: a move whose target already exists is
      skipped and reported, not forced.
    - Clears the stale CROSS_BATCH `duplicates` rows for restored files,
      otherwise the next dedupe run would re-quarantine them.
    - Re-points the ledger at the restored path so it stops lying, then
      prunes entries that name files which no longer exist at all.

USAGE
    python3 scripts/musaeus_restore_dupe_cascade.py --check
    python3 scripts/musaeus_restore_dupe_cascade.py --apply
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from musaeus.config import MusicConfig, get_config  # noqa: E402

QUARANTINE_SEGMENT = "DUPES_MOVED"  # pre-2026-09-20: DUPES_MOVED_FOR_REVIEW


def _target_for(path: Path, library: Path) -> Path | None:
    """The live-library path a quarantined file should return to.

    The quarantine folder mirrors the library layout with one extra
    segment, so the reverse mapping is that segment's removal -- not a
    guess at where the file "should" go.
    """
    try:
        parts = list(path.relative_to(library).parts)
    except ValueError:
        return None
    if QUARANTINE_SEGMENT not in parts:
        return None
    parts.remove(QUARANTINE_SEGMENT)
    return library.joinpath(*parts)


def _sole_copies(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """
        WITH hc AS (
            SELECT audio_hash, COUNT(*) AS n
              FROM archive
             WHERE audio_hash IS NOT NULL
             GROUP BY audio_hash
        )
        SELECT d.rowid AS rid, d.file_path, d.audio_hash
          FROM archive d
          JOIN hc ON hc.audio_hash = d.audio_hash
         WHERE d.status = 'DUPE_REVIEW' AND hc.n = 1
         ORDER BY d.file_path
        """
    ).fetchall()


def _orphan_group_winners(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """One copy per duplicate group that lost EVERY copy to quarantine.

    The sole-copy pass above only rescues files whose audio appears exactly
    once. It cannot see a group of two or three identical copies that were
    ALL quarantined -- there the audio is simply absent from the library,
    which is the same cascade with a different shape. 6,190 such groups
    existed: 6,158 pairs, 31 triples, and one singleton left by a
    status other than DUPE_REVIEW.

    Restores exactly one member and leaves the rest quarantined, because
    the rest genuinely are duplicates -- identical audio_hash means
    identical PCM, so there is no quality question between them (6,160 of
    the 6,190 groups share a single bitrate anyway). Preference order is
    an already-finalized copy, then the largest file, then path order so
    the choice is deterministic rather than dependent on scan order.
    """
    return conn.execute(
        """
        WITH orphaned AS (
            SELECT DISTINCT d.audio_hash
              FROM archive d
             WHERE d.status = 'DUPE_REVIEW' AND d.audio_hash IS NOT NULL
               AND NOT EXISTS (
                     SELECT 1 FROM archive c
                      WHERE c.status = 'CATALOGUED' AND c.audio_hash = d.audio_hash
                   )
        ),
        ranked AS (
            SELECT a.rowid AS rid, a.file_path, a.audio_hash,
                   ROW_NUMBER() OVER (
                       PARTITION BY a.audio_hash
                       ORDER BY (a.finalized_at IS NULL),
                                COALESCE(a.size_bytes, 0) DESC,
                                a.file_path
                   ) AS rank
              FROM archive a
              JOIN orphaned o ON o.audio_hash = a.audio_hash
             WHERE a.status = 'DUPE_REVIEW'
        )
        SELECT rid, file_path, audio_hash FROM ranked WHERE rank = 1
         ORDER BY file_path
        """
    ).fetchall()


def _prune_stale_quarantine_rows(
    conn: sqlite3.Connection, cfg: MusicConfig, *, apply: bool
) -> tuple[int, int]:
    """Drop DUPE_REVIEW rows whose file is gone and whose audio is safe.

    Fallout from the restore itself, found by AuditStage on 2026-08-21.
    Where a track existed both as a library row from an earlier batch and
    as a quarantine row from a later one, restoring the audio left the
    second row behind pointing at a path that no longer exists. Twelve of
    them still carried finalized_at, so the audit correctly failed on
    "DB says finalized but file missing on disk".

    A row is only dropped when the SAME audio_hash is present on a
    CATALOGUED row whose file genuinely exists -- proof the audio is held,
    not an assumption that it is. Anything else is left alone and
    reported, because a stale row is a bookkeeping problem and a missing
    recording is not.
    """
    live: dict[str, str] = {}
    for r in conn.execute(
        "SELECT audio_hash, file_path FROM archive "
        "WHERE status='CATALOGUED' AND audio_hash IS NOT NULL"
    ):
        if Path(r["file_path"]).exists():
            live.setdefault(r["audio_hash"], r["file_path"])

    dropped = kept = 0
    for r in conn.execute(
        "SELECT rowid AS rid, file_path, audio_hash, artist, title FROM archive "
        "WHERE status='DUPE_REVIEW'"
    ).fetchall():
        if Path(r["file_path"]).exists():
            continue
        if r["audio_hash"] not in live:
            kept += 1
            print(f"  KEPT (audio not held anywhere): {r['artist']} - {r['title']}")
            continue
        dropped += 1
        if apply:
            conn.execute("DELETE FROM archive WHERE rowid = ?", (r["rid"],))
            conn.execute("DELETE FROM duplicates WHERE file_path = ?", (r["file_path"],))
            if cfg.hash_index_path.exists():
                idx = sqlite3.connect(cfg.hash_index_path)
                idx.execute("DELETE FROM finalized_hashes WHERE file_path = ?", (r["file_path"],))
                idx.commit()
                idx.close()
    if apply:
        conn.commit()
    return dropped, kept


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--check", action="store_true", help="Report only, change nothing")
    g.add_argument("--apply", action="store_true", help="Perform the restore")
    ap.add_argument("--limit", type=int, default=0, help="Restore at most N files")
    ap.add_argument(
        "--prune-stale-rows",
        action="store_true",
        help="Drop DUPE_REVIEW rows whose file is gone and whose audio is "
        "provably held on a CATALOGUED row. Bookkeeping only, never audio.",
    )
    ap.add_argument(
        "--orphan-groups",
        action="store_true",
        help="Restore one copy per duplicate group that lost EVERY copy to "
        "quarantine, instead of the sole-copy pass. The other copies stay "
        "quarantined -- they really are duplicates.",
    )
    ap.add_argument(
        "--no-ledger",
        action="store_true",
        help="Skip hash-index repair. Use with --limit: pruning the ledger "
        "before the full restore would drop entries still needed to decide.",
    )
    args = ap.parse_args()

    cfg = get_config()
    if args.apply:
        from musaeus.masters_lock import hold_for_process

        hold_for_process(
            exclusive=True,
            what="scripts/musaeus_restore_dupe_cascade.py --apply",
            runs_root=cfg.runs_root,
        )
    library = cfg.alac_library

    conn = sqlite3.connect(cfg.db_path)
    conn.row_factory = sqlite3.Row

    if args.prune_stale_rows:
        dropped, kept = _prune_stale_quarantine_rows(conn, cfg, apply=args.apply)
        verb = "would drop" if args.check else "dropped"
        print(f"stale quarantine rows: {verb} {dropped}, kept {kept} (audio not held)")
        conn.close()
        return 0

    if args.orphan_groups:
        rows = _orphan_group_winners(conn)
        label = "orphaned duplicate groups (restoring one copy each)"
    else:
        rows = _sole_copies(conn)
        label = "sole-copy quarantined files"
    if args.limit:
        rows = rows[: args.limit]

    print(f"{label}: {len(rows)}")

    # No early return on an empty list: the ledger repair below is the other
    # half of this recovery and still needs to run on a re-invocation after
    # every file has already been restored.
    restored = skipped = failed = 0
    now = datetime.now(tz=timezone.utc).isoformat(timespec="seconds")

    for i, row in enumerate(rows, 1):
        src = Path(row["file_path"])
        tgt = _target_for(src, library)

        if tgt is None:
            print(f"  SKIP (not under quarantine): {src}")
            skipped += 1
            continue
        if not src.exists():
            print(f"  SKIP (source gone): {src}")
            skipped += 1
            continue
        if tgt.exists():
            # Occupied by the SAME audio -> a real duplicate; leave it.
            # Occupied by DIFFERENT audio -> two distinct recordings that
            # normalise to one filename (e.g. the Crystals' "Then He Kissed
            # Me" at 158.9s vs the library's 156.2s take). Losing the second
            # one to a name clash would be the cascade's mistake in
            # miniature: discarding real music over bookkeeping. Restore it
            # under the same "(N)" suffix Canonicalize already uses.
            occupant = conn.execute(
                "SELECT audio_hash FROM archive WHERE file_path = ?", (str(tgt),)
            ).fetchone()
            if occupant and occupant["audio_hash"] == row["audio_hash"]:
                print(f"  SKIP (same audio already in library): {tgt.name}")
                skipped += 1
                continue

            stem, suffix = tgt.stem, tgt.suffix
            for n in range(2, 100):
                candidate = tgt.with_name(f"{stem} ({n}){suffix}")
                if not candidate.exists():
                    tgt = candidate
                    break
            else:
                print(f"  SKIP (no free name): {tgt.name}")
                skipped += 1
                continue
            print(f"  RENAMED to avoid clash with a different recording: {tgt.name}")

        if args.check:
            restored += 1
            if i <= 3:
                print(f"  would restore: {src.name}\n              -> {tgt}")
            continue

        # SOP 4.12: disk first, DB second, revert disk if the DB write fails.
        tgt.parent.mkdir(parents=True, exist_ok=True)
        try:
            src.rename(tgt)
        except OSError as exc:
            print(f"  FAIL (move): {src}: {exc}")
            failed += 1
            continue

        try:
            conn.execute(
                """
                UPDATE archive
                   SET file_path = ?, status = 'CATALOGUED', last_seen = ?
                 WHERE rowid = ?
                """,
                (str(tgt), now, row["rid"]),
            )
            # Otherwise the next dedupe run re-quarantines what we just saved.
            conn.execute(
                "DELETE FROM duplicates WHERE file_path = ? AND duplicate_type = 'CROSS_BATCH'",
                (str(src),),
            )
            # Committed per row, inside the try, so the durable DB state and
            # the file's location can never disagree. Batching the commit
            # outside this block left a window where the rename had happened
            # but the UPDATE had not been made durable -- and where a DELETE
            # failing after a successful UPDATE would move the file back
            # while leaving that UPDATE pending, so a later commit could
            # record CATALOGUED at a path the file had already left.
            conn.commit()
        except sqlite3.Error as exc:
            conn.rollback()
            tgt.rename(src)  # disk reverted; DB never saw a half-state
            print(f"  FAIL (db, move reverted): {src}: {exc}")
            failed += 1
            continue

        restored += 1
        if i % 200 == 0:
            print(f"  ... {i}/{len(rows)}")

    print(f"\nrestored: {restored}   skipped: {skipped}   failed: {failed}")

    # ── Ledger repair ────────────────────────────────────────────────────
    # The ledger is what made this happen; leaving it stale would let it
    # happen again the moment CrossDupe's own guard is bypassed.
    if args.no_ledger:
        print("hash index: repair skipped (--no-ledger)")
        return 0

    idx_path = cfg.hash_index_path
    if not idx_path.exists():
        print("no hash index to repair")
        return 0

    idx = sqlite3.connect(idx_path)
    idx.row_factory = sqlite3.Row
    entries = idx.execute("SELECT rowid AS rid, audio_hash, file_path FROM finalized_hashes")

    # Map hash -> where that audio ACTUALLY is right now, across every
    # status. Restricting this to CATALOGUED was wrong and AuditStage
    # caught it: a finalized row sitting in DUPES_MOVED_FOR_REVIEW still
    # exists on disk, so pruning its ledger entry as "dead" stranded 6,537
    # finalized rows with no index entry. Quarantined is not gone.
    # CATALOGUED wins when the same audio is in both places.
    live: dict[str, str] = {}
    for r in conn.execute(
        "SELECT audio_hash, file_path, status FROM archive WHERE audio_hash IS NOT NULL"
    ):
        if not Path(r["file_path"]).exists():
            continue
        if r["audio_hash"] not in live or r["status"] == "CATALOGUED":
            live[r["audio_hash"]] = r["file_path"]

    repoint = prune = 0
    for e in entries.fetchall():
        if Path(e["file_path"]).exists():
            continue
        current = live.get(e["audio_hash"])
        if current:
            # (audio_hash, file_path) is UNIQUE, so a re-point can collide
            # with an entry that already names the live path -- which just
            # means the ledger already records the truth and this row is a
            # redundant stale copy of it. Drop it rather than fail: the
            # goal is a ledger with no dead paths, not a preserved row
            # count.
            if args.apply:
                dup = idx.execute(
                    "SELECT 1 FROM finalized_hashes WHERE audio_hash = ? "
                    "AND file_path = ? AND rowid != ?",
                    (e["audio_hash"], current, e["rid"]),
                ).fetchone()
                if dup:
                    idx.execute("DELETE FROM finalized_hashes WHERE rowid = ?", (e["rid"],))
                else:
                    idx.execute(
                        "UPDATE finalized_hashes SET file_path = ? WHERE rowid = ?",
                        (current, e["rid"]),
                    )
            repoint += 1
        else:
            # Names a file that is simply not there any more. Keeping it
            # would quarantine the next honest copy of that audio.
            prune += 1
            if args.apply:
                idx.execute("DELETE FROM finalized_hashes WHERE rowid = ?", (e["rid"],))

    # A restored file sitting at a canonical library path but carrying a
    # NULL finalized_at was quarantined BEFORE Finalize ever ran on it
    # (1,608 of the 10,597). It is physically where Finalize would have put
    # it, so the move half of finalization is already done and the row just
    # never got stamped -- AuditStage reports these as "file present in
    # ALAC-Library with no matching finalized row".
    #
    # Stamped from the file's own mtime rather than "now", following
    # rebuild_from_disk.py: the real timestamp is not recoverable, and
    # inventing a fresh one would claim the file was finalized during this
    # recovery, which is not what happened.
    stamped_fin = 0
    for r in conn.execute(
        "SELECT rowid AS rid, file_path FROM archive "
        "WHERE status='CATALOGUED' AND finalized_at IS NULL"
    ).fetchall():
        fp = Path(r["file_path"])
        if not fp.exists() or QUARANTINE_SEGMENT in fp.parts:
            continue
        mtime = datetime.fromtimestamp(fp.stat().st_mtime, tz=timezone.utc).isoformat(
            timespec="seconds"
        )
        stamped_fin += 1
        if args.apply:
            conn.execute("UPDATE archive SET finalized_at = ? WHERE rowid = ?", (mtime, r["rid"]))
    if args.apply:
        conn.commit()
    print(
        f"archive: {'would stamp' if args.check else 'stamped'} finalized_at on "
        f"{stamped_fin} row(s) already at a library path"
    )

    # Reconcile the other direction: every finalized row whose audio is on
    # disk must have an index entry, or AuditStage fails it. The prune above
    # can only remove; this restores what belongs.
    readded = 0
    for r in conn.execute(
        "SELECT audio_hash, file_path FROM archive "
        "WHERE finalized_at IS NOT NULL AND audio_hash IS NOT NULL"
    ):
        if not Path(r["file_path"]).exists():
            continue
        hit = idx.execute(
            "SELECT 1 FROM finalized_hashes WHERE audio_hash = ?", (r["audio_hash"],)
        ).fetchone()
        if hit:
            continue
        readded += 1
        if args.apply:
            idx.execute(
                "INSERT OR IGNORE INTO finalized_hashes (audio_hash, file_path) VALUES (?, ?)",
                (r["audio_hash"], r["file_path"]),
            )

    if args.apply:
        idx.commit()
    print(f"hash index: {'would re-add' if args.check else 're-added'} {readded} missing entr(ies)")
    verb = "would re-point" if args.check else "re-pointed"
    verb2 = "would prune" if args.check else "pruned"
    print(f"hash index: {verb} {repoint} stale entr(ies), {verb2} {prune} dead entr(ies)")

    idx.close()
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
