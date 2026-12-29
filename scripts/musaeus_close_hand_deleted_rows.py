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

The EMPTIED boundary is the incident, not the calendar: Grey emptied the
whole QUARANTINE and the two REVIEW trees on that day. A missing QUARANTINED
row from a later event also matches, and this script cannot tell them apart
from paths alone. The default dry run is the boundary -- read its list before
--execute.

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
from musaeus.config import AUDIO_EXTENSIONS, get_config  # noqa: E402
from musaeus.db import deny_hash, ensure_deny_list, log_event, open_hash_index  # noqa: E402
from musaeus.hasher import audio_hash  # noqa: E402
from musaeus.stages.hold_expiry import keeper_in_library  # noqa: E402

# The folders come from the MUSAEUS settings (no personal paths in the repository).
CFG = get_config()
DB = CFG.db_path
HASH_INDEX = CFG.hash_index_path
BACKUPS = CFG.db_history_dir
TAG = "hand_delete_close_20261111"
HELD = ("DUPE_REVIEW", "TRIBUTE_REVIEW", "QUARANTINED")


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
# This is the 2026-11-11 layout. The current duplicate hold is gone as well
# (2026-12-08: losers go to the system trash), so these are historical trees
# only. Each prefix is resolved so a vault root that is itself a symlink still
# matches resolved entry paths.
EMPTIED = tuple(
    str(_resolved_root(d)) + os.sep
    for d in (
        CFG.vault_root / "REVIEW" / "DUPES_MOVED",
        CFG.tribute_review_dir,
        CFG.quarantine,
    )
)


def _inside(path: Path, root: Path) -> bool:
    """True when *path* is *root* or sits below it."""
    return path == root or root in path.parents


def backup(src: Path, name: str) -> Path:
    dst = BACKUPS / f"{name}_pre_{TAG}.db"
    if dst.exists():
        sys.exit(f"backup already exists, refusing to overwrite: {dst}")
    with sqlite3.connect(str(src)) as s, sqlite3.connect(str(dst)) as d:
        s.backup(d)
    return dst


def still_gone(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Held rows whose file is missing, read fresh from the live database.

    There is no current duplicate hold any more (2026-12-08: losers go to the
    system trash), so every held row whose file is missing under the three
    folders Grey emptied on 2026-11-11 is a candidate. The default is a dry
    run: read the list before --execute.

    Each row is placed by where it really lives (parent directories resolved,
    final entry kept), so a row filed under another spelling of the same
    folder is still recognised.
    """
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
        if os.path.exists(r["file_path"]):
            continue
        current.append(r)
    return current


def audio_on_disk() -> set[str]:
    """Every audio hash still present in the trees this tool can see (audit M16)."""
    roots = [
        CFG.alac_archive,
        CFG.alac_library,
        CFG.runs_root / "recovery",
        CFG.inbox,
        CFG.staging,
        CFG.quarantine,
        CFG.legacy_dupes_review_dir,
        CFG.tribute_review_dir,
    ]
    present: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        for p in root.rglob("*"):
            if p.suffix.lower() not in AUDIO_EXTENSIONS or not p.is_file():
                continue
            try:
                present.add(audio_hash(p, strict=True))
            except Exception:  # noqa: BLE001
                continue
    return present


def _is_under_corrupted(path: Path) -> bool:
    """True when a folder named ``corrupted`` holds the entry.

    The resolved path uses the platform separator (``\\`` on Windows, ``/``
    elsewhere). Comparing the path parts works for both, so the corrupted
    exemption applies on Windows too.
    """
    return "corrupted" in path.parent.parts


def plan_for(
    conn: sqlite3.Connection, closing: list[sqlite3.Row], present: set[str]
) -> list[tuple]:
    """(row, close, deny, why) for the held rows that are gone.

    A copy is a file on disk, never a row (audit M16). When the audio is still
    present anywhere this tool can see, keep the row and withhold the deny so
    the copy can be re-linked or the deletion confirmed.
    """
    plan = []
    for r in closing:
        h = r["audio_hash"]
        why = ""
        close = True
        if _is_under_corrupted(_resolved_entry(r["file_path"])):
            why = "corrupted: replacement wanted"
        elif not h:
            why = "no audio hash"
        elif h in present:
            why = "another copy of this audio is still on disk"
            close = False
        elif r["status"] == "DUPE_REVIEW" and not keeper_in_library(conn, h):
            why = "keeper has left the library"
        plan.append((r, close, close and not why, why))
    return plan


def report(plan: list[tuple]) -> None:
    closing = [p for p in plan if p[1]]
    n_deny = sum(1 for _, c, d, _ in plan if c and d)
    left = len(plan) - len(closing)
    print(
        f"to close {len(closing)}; deny hash for {n_deny}; not denied {len(closing) - n_deny}; "
        f"left in place {left}"
    )
    for r, close, _d, why in plan:
        if not close:
            print(
                f"  left in place (copy on disk): id={r['id']} "
                f"{r['artist']} - {r['title']}  [{r['file_path']}]"
            )
        elif why == "keeper has left the library":
            print(f"  not denied (keeper gone): id={r['id']} {r['artist']} - {r['title']}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--execute", action="store_true")
    args = ap.parse_args()

    # This run deletes rows and writes the deny ledger. The lock is what makes
    # two jobs on the archive impossible (audit L12); a dry run stays
    # lock-free so it can always be asked.
    if args.execute:
        from musaeus.masters_lock import hold_for_process

        hold_for_process(exclusive=True, what="scripts/musaeus_close_hand_deleted_rows.py")

    # sqlite3.connect() makes an empty database where none is: a missing ledger
    # would be created blank and the denies written into it (Codex on #322).
    for db in (DB, HASH_INDEX):
        if not db.is_file():
            sys.exit(f"not found: {db} -- nothing written")
    conn = sqlite3.connect(str(DB), timeout=30)
    conn.row_factory = sqlite3.Row
    present = audio_on_disk()
    report(plan_for(conn, still_gone(conn), present))
    if not args.execute:
        print("[DRY] nothing written; rerun with --execute")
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
        present = audio_on_disk()
        plan = plan_for(conn, still_gone(conn), present)
        report(plan)
        for r, close, deny, _why in plan:
            if not close:
                continue
            note = (
                f"file missing at {r['file_path']} on "
                f"{datetime.now(timezone.utc):%Y-%m-%d}; row closed on Grey's instruction"
            )
            if deny:
                deny_hash(ledger, r["audio_hash"], note, r["file_path"])
            log_event(
                conn,
                run_id=run_id,
                event_type="DELETED_BY_REVIEW",
                file_path=r["file_path"],
                old_value=r["status"],
                stage="hand-close",
                note=note,
            )
            conn.execute("DELETE FROM archive_tier_hashes WHERE path = ?", (r["file_path"],))
            conn.execute("DELETE FROM archive WHERE id = ?", (r["id"],))
    except (OSError, sqlite3.Error):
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
