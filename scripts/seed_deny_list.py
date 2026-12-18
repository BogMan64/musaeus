#!/usr/bin/env python3
"""
Seed the deny-list from content that was deliberately removed.

The finalized-hash ledger already records every file ever finalized into
ALAC-Library. An entry whose path no longer exists, and whose audio_hash
is not held anywhere in the library, is content that was removed — the
purges of 2026-08-21..24: knock-offs, non-music, taste calls, and the two
lossy duplicates.

"That set is exactly what the deny-list wants. Note what is deliberately
excluded: an entry whose hash IS still held is a file that was merely
renamed or moved, and denying it would quarantine the owner's own music
on the next ingest."

Absence from archive.audio_hash is not proof the audio is gone (audit M20):
the hash is also looked for in archive_tier_hashes and in the actual audio
files of the archive tier. And absence is not proof of the owner's intent:
entries written here are advisory (DenyList reports them and lets the
arrival through). This script reads no removal log, so it never writes the
binding owner-decision reason itself; an existing binding entry is untouched.

Reads the vault DB and hash_index.db read-only. Creates denied_hashes only
with --apply (audit L8).

Usage:
    python3 scripts/seed_deny_list.py                 # dry run
    python3 scripts/seed_deny_list.py --apply
    python3 scripts/seed_deny_list.py --list
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from musaeus.config import AUDIO_EXTENSIONS, get_config  # noqa: E402
from musaeus.db import ADVISORY_REASONS, deny_hash, ensure_deny_list  # noqa: E402
from musaeus.hasher import HasherError, audio_hash  # noqa: E402

CFG = get_config()
VAULT = CFG.vault_root
DB = CFG.db_path
LEDGER = CFG.hash_index_path


def _open_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def _held_hashes(db_path: Path) -> set[str]:
    """Every audio hash named by the catalogue or its archive-tier baseline."""
    db = _open_ro(db_path)
    try:
        held = {
            h
            for (h,) in db.execute(
                "SELECT audio_hash FROM archive "
                "WHERE audio_hash IS NOT NULL AND trim(audio_hash) != ''"
            )
        }
        if _has_table(db, "archive_tier_hashes"):
            held.update(
                h
                for (h,) in db.execute(
                    "SELECT audio_hash FROM archive_tier_hashes "
                    "WHERE audio_hash IS NOT NULL AND trim(audio_hash) != ''"
                )
            )
        return held
    finally:
        db.close()


def _audio_on_disk(root: Path) -> set[str]:
    """Audio hashes actually present in the archive tier (no row needed)."""
    present: set[str] = set()
    if not root.is_dir():
        return present
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in AUDIO_EXTENSIONS:
            continue
        try:
            present.add(audio_hash(path, strict=True))
        except (HasherError, OSError):
            continue
    return present


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="write; default is a dry run")
    ap.add_argument("--list", action="store_true", help="show the current deny-list and exit")
    args = ap.parse_args()

    if args.apply and not args.list:
        from musaeus.masters_lock import hold_for_process

        hold_for_process(
            exclusive=True,
            what="scripts/seed_deny_list.py --apply",
            runs_root=CFG.runs_root,
        )

    if not LEDGER.exists():
        print(f"no ledger at {LEDGER}")
        return 1

    if args.list:
        led = _open_ro(LEDGER)
        try:
            if _has_table(led, "denied_hashes"):
                rows = led.execute(
                    "SELECT audio_hash, reason, source_path, denied_at FROM denied_hashes "
                    "ORDER BY denied_at, source_path"
                ).fetchall()
            else:
                rows = []
        finally:
            led.close()
        print(f"deny-list: {len(rows)} recording(s)\n")
        for r in rows:
            print(
                f"  {r['audio_hash'][:12]}  {Path(r['source_path'] or '?').name[:58]:<60} {r['reason']}"
            )
        return 0

    led = _open_ro(LEDGER)
    try:
        if _has_table(led, "denied_hashes"):
            already = {h for (h,) in led.execute("SELECT audio_hash FROM denied_hashes")}
        else:
            already = set()
    finally:
        led.close()

    held = _held_hashes(DB)

    removed, moved, seen = [], 0, set()
    candidates: list[sqlite3.Row] = []
    idx = _open_ro(LEDGER)
    try:
        if not _has_table(idx, "finalized_hashes"):
            print(f"no finalized_hashes table in {LEDGER}")
            return 1
        for r in idx.execute("SELECT audio_hash, file_path FROM finalized_hashes"):
            if Path(r["file_path"]).exists():
                continue
            if r["audio_hash"] in held:
                moved += 1  # renamed/moved: the owner still has this audio
                continue
            if r["audio_hash"] in already or r["audio_hash"] in seen:
                continue
            seen.add(r["audio_hash"])
            candidates.append(r)
    finally:
        idx.close()

    if candidates:
        on_disk = _audio_on_disk(CFG.alac_archive)
        still_present = [r for r in candidates if r["audio_hash"] in on_disk]
        moved += len(still_present)
        removed = [r for r in candidates if r["audio_hash"] not in on_disk]

    print("ledger entries naming a file not on disk, whose audio is:")
    print(f"  still held (renamed/moved or on disk) — SKIPPED: {moved}")
    print(f"  gone (cause unrecorded; advisory)     — to deny: {len(removed)}")
    print(f"already on the deny-list: {len(already)}\n")

    for r in removed[:10]:
        print(f"    {Path(r['file_path']).name[:70]}")
    if len(removed) > 10:
        print(f"    ... and {len(removed) - 10} more")

    if args.apply:
        led = sqlite3.connect(str(LEDGER))
        try:
            ensure_deny_list(led)
            for r in removed:
                deny_hash(led, r["audio_hash"], ADVISORY_REASONS[0], r["file_path"])
            led.commit()
            total = led.execute("SELECT COUNT(*) FROM denied_hashes").fetchone()[0]
        finally:
            led.close()
        print(f"\napplied. deny-list now holds {total} recording(s).")
    else:
        print("\nDRY RUN — nothing written. Re-run with --apply.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
