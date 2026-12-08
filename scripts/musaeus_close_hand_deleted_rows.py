#!/usr/bin/env python3
"""
MUSAEUS -- close the held rows whose files Grey deleted by hand on 2026-11-11.

Grey emptied REVIEW/DUPES_MOVED, REVIEW/TRIBUTE_REMOVED and QUARANTINE in the
file manager at about 10:58 on 2026-11-11 and asked for the rows to be closed.
1,955 archive rows (247 DUPE_REVIEW, 1,708 QUARANTINED) point at files that
are no longer on disk.

This does what HoldExpiryStage._delete does for a held file that has passed
its 30-day hold, minus the unlink (the file is already gone), with the same
record shape and order:

  1. deny the audio hash in hash_index.db, unless the file sat under
     QUARANTINE/corrupted (a damaged file's replacement is wanted), another
     archive row that this run does not close carries the same audio, or
     the row is a DUPE_REVIEW loser
     whose keeper has left the library (hold-expiry would keep that one; we
     close it but do not deny the audio, and list it);
  2. log one event per row: DELETED_BY_REVIEW (the type the earlier
     delete_reviewed_tracks.py used for files Grey chose to delete), stage
     "hand-close", note saying why;
  3. delete the archive_tier_hashes rows for the path;
  4. delete the archive row.

Kept as the record of that run; changed after it only to take its folders
from the settings and to refuse a missing database (review of #322).

The first run (2026-11-11 18:17) counted a sibling row that the same run
closed as a survivor, so two hashes (three copies each, all held) were not
denied; they were denied by hand straight after and the check is fixed here.

Both databases are backed up first to _db_backups with the usual
*_pre_<name>_<date>.db names. The row set and the deny decisions are worked out again after the
backups, inside the write transaction, from the live database. Dry run by
default; --execute writes.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from musaeus.config import get_config  # noqa: E402
from musaeus.db import deny_hash, ensure_deny_list, log_event, open_hash_index  # noqa: E402
from musaeus.stages.hold_expiry import keeper_in_library  # noqa: E402

# The folders come from the MUSAEUS settings (no personal paths in the repository).
CFG = get_config()
DB = CFG.db_path
HASH_INDEX = CFG.hash_index_path
BACKUPS = CFG.db_history_dir
TAG = "hand_delete_close_20261111"
HELD = ("DUPE_REVIEW", "TRIBUTE_REVIEW", "QUARANTINED")
NOTE = "file removed by hand by Grey on 2026-11-11; row closed on Grey's instruction"


def _resolved_entry(path: str | Path) -> Path:
    """Where a stored path really lives: parent directories resolved, name kept.

    A symlinked parent (`REVIEW` -> `QUARANTINE`, or an alias inside either)
    gives one folder two spellings, and a row keeps the spelling it was filed
    under. The final name is kept so an entry is never confused with the file
    its own link points at (CodeRabbit, #368).
    """
    p = Path(path)
    try:
        return p.parent.resolve() / p.name
    except (OSError, RuntimeError):  # a link loop: compare the stored path
        return p


def _resolved_root(path: Path) -> Path:
    """A hold root, fully resolved so it matches resolved entry paths."""
    return _resolved_entry(path)


# Only files under the three folders Grey emptied; a held file missing from
# anywhere else is not this incident and stays (CodeRabbit).
#
# This is the 2026-11-11 layout, not today's: the duplicate hold sat in
# REVIEW/DUPES_MOVED then. CFG.dupes_quarantine_dir now points at
# QUARANTINE/DUPES_MOVED (2026-12-06), so using it here would match none of
# the rows this incident is about (CodeRabbit, #368). Each prefix is resolved
# so a vault root that is itself a symlink still matches resolved entry paths.
EMPTIED = tuple(
    str(_resolved_root(d)) + os.sep
    for d in (
        CFG.vault_root / "REVIEW" / "DUPES_MOVED",
        CFG.tribute_review_dir,
        CFG.quarantine,
    )
)


class AmbiguousHold(Exception):
    """The current duplicate hold is the folder the 2026-11-11 incident emptied."""


def _inside(path: Path, root: Path) -> bool:
    """True when *path* is *root* or sits below it."""
    return path == root or root in path.parents


def coincident_hold_note() -> str:
    """Why this run cannot tell the incident's rows from today's, or "".

    `MUSAEUS_QUARANTINE` may point at REVIEW. Then `dupes_quarantine_dir` is
    `REVIEW/DUPES_MOVED` -- exactly the historical prefix -- and the exclusion
    in `still_gone` would remove every row this script exists to close, while
    dropping the exclusion would close today's hold with the incident's note.
    There is no record that separates them, so refuse and say what to change
    instead of guessing (CodeRabbit, #368).

    Both sides are compared where they really live, so a symlink between the
    two spellings is caught as the same folder rather than read as two
    (CodeRabbit, #368).
    """
    current_hold = _resolved_entry(CFG.dupes_quarantine_dir)
    # Not merely equal: a hold nested inside a historical root (for example
    # MUSAEUS_QUARANTINE=vault/REVIEW/DUPES_MOVED/2026-11-01) is still
    # indistinguishable, because the exclusion in still_gone removes rows
    # under the nested prefix -- including incident rows that happen to sit
    # there (CodeRabbit, #368). Only disjoint roots are safe.
    historical = [_resolved_entry(e.rstrip(os.sep)) for e in EMPTIED[:2]]
    overlapping = [h for h in historical if _inside(current_hold, h) or _inside(h, current_hold)]
    if not overlapping:
        return ""
    return (
        f"MUSAEUS_QUARANTINE puts today's duplicate hold at {CFG.dupes_quarantine_dir}, "
        "inside the tree Grey emptied on 2026-11-11. An incident row and a "
        "current hold row then share a path prefix, and changing the setting "
        "does not rewrite the paths already recorded: the rows stay under the "
        "historical prefix and would be closed with the incident's note. "
        "Nothing was written. Identify or move the current hold's rows out of "
        "that folder first, or close the incident's rows by hand after "
        "listing them; then rerun."
    )


def backup(src: Path, name: str) -> Path:
    dst = BACKUPS / f"{name}_pre_{TAG}.db"
    if dst.exists():
        sys.exit(f"backup already exists, refusing to overwrite: {dst}")
    with sqlite3.connect(str(src)) as s, sqlite3.connect(str(dst)) as d:
        s.backup(d)
    return dst


def still_gone(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Held rows whose file is missing, read fresh from the live database.

    The CURRENT duplicate hold is also under QUARANTINE, which EMPTIED covers
    for the 2026-11-11 folders. Its rows are not part of that hand deletion:
    a missing file there is a real loss or an unfinished move, not something
    this script may close with the incident's note (CodeRabbit, #368).

    Each row is placed by where it really lives (parent directories resolved,
    final entry kept), so a row filed under another spelling of today's hold
    is recognised as today's and left alone (CodeRabbit, #368).

    When the two roots coincide there is no way to tell the rows apart, so
    this refuses rather than silently closing either set.
    """
    note = coincident_hold_note()
    if note:
        raise AmbiguousHold(note)
    current_hold = _resolved_entry(CFG.dupes_quarantine_dir)
    emptied = [_resolved_entry(e.rstrip(os.sep)) for e in EMPTIED]
    rows = conn.execute(
        "SELECT id, status, file_path, audio_hash, artist, title FROM archive "
        "WHERE status IN (?,?,?) ORDER BY id",
        HELD,
    ).fetchall()
    current: list[sqlite3.Row] = []
    for r in rows:
        entry = _resolved_entry(r["file_path"])
        if not any(_inside(entry, root) for root in emptied):
            continue
        # Today's hold may be reached through another spelling of the same
        # folder, so compare where the row really lives, not its string
        # (CodeRabbit, #368).
        if _inside(entry, current_hold):
            continue
        if os.path.exists(r["file_path"]):
            continue
        current.append(r)
    return current


def plan_for(conn: sqlite3.Connection, closing: list[sqlite3.Row]) -> list[tuple]:
    """(row, deny, why_not_denied) for exactly the rows that will close now."""
    closing_ids = {r["id"] for r in closing}
    plan = []
    for r in closing:
        h = r["audio_hash"]
        why = ""
        if "/corrupted/" in str(_resolved_entry(r["file_path"])):
            why = "corrupted: replacement wanted"
        elif not h:
            why = "no audio hash"
        elif any(
            # A row this batch closes is not a survivor (CodeRabbit).
            x[0] not in closing_ids
            for x in conn.execute("SELECT id FROM archive WHERE audio_hash = ?", (h,))
        ):
            why = "another row carries this audio"
        elif r["status"] == "DUPE_REVIEW" and not keeper_in_library(conn, h):
            why = "keeper has left the library"
        plan.append((r, not why, why))
    return plan


def report(plan: list[tuple]) -> None:
    n_deny = sum(1 for _, d, _ in plan if d)
    print(f"to close {len(plan)}; deny hash for {n_deny}; not denied {len(plan) - n_deny}")
    for r, _d, why in plan:
        if why == "keeper has left the library":
            print(f"  not denied (keeper gone): id={r['id']} {r['artist']} - {r['title']}")


def _plan_summary(plan: list[tuple]) -> str:
    """Return a human-readable summary of the close plan, for dry-run mode."""
    n_deny = sum(1 for _, d, _ in plan if d)
    n_keep = sum(1 for _, d, _ in plan if not d)
    lines = [f"would close {len(plan)} rows:"]
    lines.append(f"  deny hash for {n_deny}; keep {n_keep} without deny")
    for r, _d, why in plan:
        if why:
            lines.append(f"  not denied: id={r['id']} {r['artist']} - {r['title']} — {why}")
        else:
            lines.append(f"  denied: id={r['id']} {r['artist']} - {r['title']}")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    how = ap.add_mutually_exclusive_group()
    how.add_argument("--execute", action="store_true", help="apply the plan")
    how.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="print the plan in full and write nothing",
    )
    args = ap.parse_args()

    # The ambiguity is in the settings, not the database: refuse before any
    # connection can create a file.
    note = coincident_hold_note()
    if note:
        sys.exit(note)

    # sqlite3.connect() makes an empty database where none is: a missing ledger
    # would be created blank and the denies written into it (Codex on #322).
    for db in (DB, HASH_INDEX):
        if not db.is_file():
            sys.exit(f"not found: {db} -- nothing written")
    conn = sqlite3.connect(str(DB), timeout=30)
    conn.row_factory = sqlite3.Row
    plan = plan_for(conn, still_gone(conn))
    report(plan)

    if args.dry_run:
        print("[DRY RUN] — no database or filesystem changes:")
        print(_plan_summary(plan))
        print("\nRerun without --dry-run to apply these changes.")
        return 0

    if not args.execute:
        print("[DRY] nothing written; rerun with --execute or --dry-run")
        return 0

    print("backups:", backup(DB, "musaeus"), backup(HASH_INDEX, "hash_index"), sep="\n  ")
    run_id = f"{TAG}_{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}_{uuid.uuid4().hex[:6]}"
    ledger = open_hash_index(HASH_INDEX)
    ensure_deny_list(ledger)
    try:
        # Planned again after the backups, inside the write transaction, so a
        # file that came back meanwhile is neither closed nor counted as closed
        # when its siblings' deny is decided (CodeRabbit).
        conn.execute("BEGIN IMMEDIATE")
        plan = plan_for(conn, still_gone(conn))
        report(plan)
        for r, deny, _ in plan:
            if deny:
                deny_hash(ledger, r["audio_hash"], NOTE, r["file_path"])
            log_event(
                conn,
                run_id=run_id,
                event_type="DELETED_BY_REVIEW",
                file_path=r["file_path"],
                old_value=r["status"],
                stage="hand-close",
                note=NOTE,
            )
            conn.execute("DELETE FROM archive_tier_hashes WHERE path = ?", (r["file_path"],))
            conn.execute("DELETE FROM archive WHERE id = ?", (r["id"],))
    except (OSError, sqlite3.Error, AmbiguousHold):
        ledger.rollback()
        conn.rollback()
        raise
    # shortcut: two databases, two commits, ledger first as HoldExpiryStage._delete
    # does. A crash between them leaves denies without the row deletes, which is
    # the safe side: the rows stay held and a rerun (after moving the backups
    # aside) closes them. Upgrade only if MUSAEUS ever gets a shared ledger.
    ledger.commit()
    conn.commit()
    ledger.close()

    left = conn.execute(
        "SELECT status, COUNT(*) FROM archive GROUP BY status ORDER BY status"
    ).fetchall()
    n_ev = conn.execute("SELECT COUNT(*) FROM events WHERE run_id = ?", (run_id,)).fetchone()[0]
    print(f"done. run_id={run_id} events={n_ev}")
    print("archive now:", ", ".join(f"{s}={n}" for s, n in left))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
