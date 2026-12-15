#!/usr/bin/env python3
"""MUSAEUS — one-off: make validation_issues describe the library that exists.

Found 2026-12-08: 99,413 rows, 92,389 of them for paths no longer in the
catalogue, including all 12,860 "errors". The table is keyed by file_path and
only `organize` ever rewrote that key, so every other move or deletion
stranded its rows; `health` also stopped emitting MISSING_TRACK while rows it
had already written stayed behind.

What this does, in one transaction:

  1. DELETE  every row whose path is not in `archive`
  2. DELETE  retired codes (MISSING_TRACK)
  3. DELETE  rows that no longer reproduce when the health rules are run
             against today's archive row

**Why dead rows are deleted rather than repathed.** A first version tried to
repath them by filename: 10,444 dead paths had a filename that still exists
in the library, which looks like a move. It is not. Many are older INBOX
copies whose master exists under the same name, and carrying their issues
across attached 3,969 problems to files that do not have them (live issues
went from 288 to 4,257 in the trial). A filename is not an identity. The rows
are history; a health run recreates a row for any file that still fails.

Dry run by default. `--execute` first copies musaeus.db into _db_backups/
with SQLite's own backup API, then applies.

What it deliberately does not touch:

  * `events`. Old paths there are history and are *supposed* to name where a
    file was; rewriting them would falsify the audit trail.
  * `archive`, `duplicates`, the audio, or any file on disk.

Usage:
    python3 scripts/musaeus_health_cleanup.py             # plan only
    python3 scripts/musaeus_health_cleanup.py --execute   # backup, then apply
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from musaeus.config import get_config  # noqa: E402
from musaeus.db import (  # noqa: E402
    RETIRED_ISSUE_CODES,
    STALE_ISSUES,
    drop_validation_issues,
    open_db,
    purge_retired_issues,
)
from musaeus.health_report import collect  # noqa: E402
from musaeus.stages.health import _check_row  # noqa: E402


def _dead_paths(conn: sqlite3.Connection) -> list[str]:
    return [
        r[0]
        for r in conn.execute(f"SELECT DISTINCT v.file_path FROM {STALE_ISSUES} WHERE a.id IS NULL")
    ]


def _issues_of_live_files(conn: sqlite3.Connection) -> dict[str, set[str]]:
    """Each catalogue path that has issues, and the issues it has."""
    out: dict[str, set[str]] = {}
    for path, issue in conn.execute(
        "SELECT v.file_path, v.issue FROM validation_issues v "
        "JOIN archive a ON a.file_path = v.file_path"
    ):
        out.setdefault(path, set()).add(issue)
    return out


def plan(conn: sqlite3.Connection) -> dict:
    """What would change: (dead paths, retired rows, fixed rows). Writes nothing."""
    gone = _dead_paths(conn)

    marks = ",".join("?" for _ in RETIRED_ISSUE_CODES)
    retired = conn.execute(
        f"SELECT COUNT(*) FROM validation_issues WHERE issue IN ({marks})",
        RETIRED_ISSUE_CODES,
    ).fetchone()[0]

    fixed: list[tuple[str, str]] = []
    for path, stored in _issues_of_live_files(conn).items():
        row = conn.execute("SELECT * FROM archive WHERE file_path = ?", (path,)).fetchone()
        now = {code for code, _sev in _check_row(dict(row))}
        for issue in stored - now - set(RETIRED_ISSUE_CODES):
            fixed.append((path, issue))

    return {"gone": gone, "retired": retired, "fixed": fixed}


def apply(conn: sqlite3.Connection, actions: dict) -> None:
    """Apply a plan. The caller owns the transaction."""
    for path in actions["gone"]:
        drop_validation_issues(conn, path)
    purge_retired_issues(conn)
    for path, issue in actions["fixed"]:
        conn.execute(
            "DELETE FROM validation_issues WHERE file_path = ? AND issue = ?", (path, issue)
        )


def _backup(cfg) -> Path:
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    dest = Path(cfg.db_history_dir) / f"musaeus_pre_health_cleanup_{stamp}.db"
    src = sqlite3.connect(str(cfg.db_path))
    dst = sqlite3.connect(str(dest))
    try:
        with dst:
            src.backup(dst)
    finally:
        dst.close()
        src.close()
    return dest


def _report(actions: dict, before: dict) -> None:
    print("Health cleanup plan")
    print(f"  delete  {len(actions['gone']):>7}  dead path(s) (not in archive)")
    print(f"  delete  {actions['retired']:>7}  retired-code row(s) {RETIRED_ISSUE_CODES}")
    print(f"  delete  {len(actions['fixed']):>7}  row(s) that no longer reproduce")
    print(f"\n  live issues now: {before['live_total']:,} on {before['live_paths']:,} file(s)")
    print(
        f"    active       : {before['active_total']:,} on {before['active_paths']:,} file(s)"
    )
    print(
        f"    accepted     : {before['accepted_total']:,} on "
        f"{before['accepted_paths']:,} file(s)"
    )
    print(f"  stale rows now : {before['stale_total']:,}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "--execute", action="store_true", help="backup, then apply (default: plan only)"
    )
    args = ap.parse_args()

    cfg = get_config()
    conn = open_db(cfg.db_path)
    try:
        actions = plan(conn)
        _report(actions, collect(conn))
        if not args.execute:
            print("\nDry run. Nothing changed. Re-run with --execute to apply.")
            return 0

        backup = _backup(cfg)
        print(f"\nBackup: {backup}")
        try:
            apply(conn, actions)
            conn.commit()
        except sqlite3.Error:
            conn.rollback()
            raise
        after = collect(conn)
        print(
            f"Applied. Active issues: {after['active_total']:,}; "
            f"accepted warnings: {after['accepted_total']:,}; "
            f"stale rows: {after['stale_total']:,}."
        )
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
