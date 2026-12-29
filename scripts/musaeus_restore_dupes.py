#!/usr/bin/env python3
"""
MUSAEUS — Selective Duplicate-Move Restore

DupeResolver's own restore_<timestamp>.py (written alongside every
moved_manifest_<timestamp>.csv in RUNS/dupe-moves/<date>/) is
all-or-nothing: running it reverses every move in that batch. This tool
works off the SAME manifest CSV but restores only the rows matching a
specific --group (or --file substring), for when you disagree with one
grouping and want to revert just that, not the whole night's batch.

Usage:
    # List every group_id in a manifest, with counts
    python3 scripts/musaeus_restore_dupes.py --manifest <path.csv> --list

    # Preview what a specific group's restore would do (default: dry run)
    python3 scripts/musaeus_restore_dupes.py --manifest <path.csv> --group near_00069729

    # Actually perform it
    python3 scripts/musaeus_restore_dupes.py --manifest <path.csv> --group near_00069729 --execute

    # Filter by a filename substring instead, if you don't have the group_id handy
    python3 scripts/musaeus_restore_dupes.py --manifest <path.csv> --file "Shake It Up" --execute

Safety:
  - Dry run (no --execute) by default -- prints exactly what would run.
  - Uses the same non-destructive pattern as DupeResolver's own Python
    restore script: the file is moved back only when nothing exists at the
    original path, so a since-recreated file there is never clobbered.
  - Never touches the DB. This only reverses the physical file move;
    the corresponding archive/duplicates rows are left as DupeResolver
    set them. Re-run DupeResolver (or fix the rows by hand) if you also
    need the DB state to reflect the reverted grouping.
"""

from __future__ import annotations

import argparse
import csv
import os
import shutil
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from musaeus import trash  # noqa: E402


def _move_without_replace(source: Path, destination: Path) -> None:
    """Move *source* to *destination* without ever replacing a file there.

    ``os.link`` is atomic and refuses an existing destination. Where a hard
    link is not possible (another filesystem, or no link support), an
    exclusive-create copy refuses too; that copy is removed if it fails.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not source.exists():
        raise FileNotFoundError(f"source missing: {source}")
    try:
        os.link(source, destination)
    except FileExistsError:
        raise
    except OSError:
        pass
    else:
        source.unlink()
        return
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as out, source.open("rb") as inp:
            shutil.copyfileobj(inp, out)
            out.flush()
            os.fsync(out.fileno())
        shutil.copystat(source, destination)
        source.unlink()
    except BaseException:
        try:
            destination.unlink()
        except OSError:
            pass
        raise


def _load_manifest(manifest_path: Path) -> list[dict]:
    with open(manifest_path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def _matching_rows(rows: list[dict], group: str | None, file_substr: str | None) -> list[dict]:
    if group:
        return [r for r in rows if r.get("group_id") == group]
    if file_substr:
        needle = file_substr.lower()
        return [
            r
            for r in rows
            if needle in r.get("source", "").lower() or needle in r.get("destination", "").lower()
        ]
    return []


def _list_groups(rows: list[dict]) -> int:
    counts = Counter(r.get("group_id", "") for r in rows)
    print(f"{len(counts)} group(s) in this manifest:\n")
    for group_id, n in sorted(counts.items()):
        sample = next(r for r in rows if r.get("group_id") == group_id)
        dtype = sample.get("duplicate_type", "?")
        print(f"  {group_id}  ({dtype}, {n} row(s))")
        print(f"    moved:  {Path(sample.get('source', '')).name}")
        kept = sample.get("kept_path", "")
        if kept:
            print(f"    kept:   {Path(kept).name}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Selectively restore DupeResolver moves by group")
    parser.add_argument("--manifest", required=True, type=Path, help="Path to moved_manifest_*.csv")
    parser.add_argument("--group", help="Restore only this group_id")
    parser.add_argument(
        "--file", help="Restore only rows whose source/destination contains this substring"
    )
    parser.add_argument(
        "--list", action="store_true", help="List every group_id in the manifest and exit"
    )
    parser.add_argument(
        "--execute", action="store_true", help="Actually perform the restore (default: dry run)"
    )
    args = parser.parse_args()

    # Writing moves library files back: never beside another job on the
    # archive (audit M10). A dry run stays lock-free and always askable.
    if args.execute:
        from musaeus.masters_lock import hold_for_process

        hold_for_process(exclusive=True, what="scripts/musaeus_restore_dupes.py")

    if not args.manifest.exists():
        print(f"ERROR: manifest not found: {args.manifest}", file=sys.stderr)
        return 1

    rows = _load_manifest(args.manifest)

    if args.list:
        return _list_groups(rows)

    if not args.group and not args.file:
        print("ERROR: specify --group <id>, --file <substring>, or --list", file=sys.stderr)
        return 1

    matches = _matching_rows(rows, args.group, args.file)
    if not matches:
        print("No matching rows found.", file=sys.stderr)
        return 1

    mode = "EXECUTING" if args.execute else "DRY RUN (pass --execute to actually perform this)"
    print(f"{mode} — {len(matches)} row(s) matched:\n")

    errors = 0
    for row in matches:
        src, dst = row["source"], row["destination"]
        kept = row.get("kept_path", "")
        print(f"  [{row.get('duplicate_type', '?')}] {Path(dst).name}")
        print(f"    restore to: {src}")
        if kept:
            print(f"    (was kept over: {Path(kept).name})")

        if not args.execute:
            continue

        dst_path = Path(dst)
        if not dst_path.exists():
            print(f"    ⚠ SKIPPED — moved file no longer exists at {dst}", file=sys.stderr)
            errors += 1
            continue

        src_path = Path(src)
        # exists() follows the link: a dangling symlink at the target answers
        # "nothing here", and a move would replace it (M14).
        if src_path.exists() or src_path.is_symlink():
            print(
                f"    ⚠ SKIPPED — something already exists at the restore target {src}",
                file=sys.stderr,
            )
            errors += 1
            continue

        try:
            src_path.parent.mkdir(parents=True, exist_ok=True)
            _move_without_replace(dst_path, src_path)
        except FileExistsError:
            print(
                f"    ⚠ SKIPPED — something already exists at the restore target {src}",
                file=sys.stderr,
            )
            errors += 1
            continue
        except OSError as exc:
            print(f"    ✗ FAILED: {exc}", file=sys.stderr)
            errors += 1
            continue

        # A restore is reported only when the file is at the restore path and
        # gone from the review path (audit 2026-12-01, M14).
        if not src_path.is_file() or dst_path.is_file() or dst_path.is_symlink():
            print(
                f"    ✗ NOT RESTORED — {dst} is still in place or {src} is not a "
                "file; refusing to report this as restored",
                file=sys.stderr,
            )
            errors += 1
            continue
        # The trash spec makes Restore remove its .trashinfo; a leftover would
        # keep naming a file that is back and push the next same-named move to
        # "<name>.1". Only for a file that came FROM the trash: a manifest from
        # before 2026-12-08 names a review folder, and a same-named file in the
        # trash must keep the record that makes its Restore work.
        if trash.is_trashed(dst_path):
            trash.forget(dst_path)
        print("    ✓ restored")

    if args.execute:
        print(f"\n{len(matches) - errors} restored, {errors} error(s).")
        print("Note: DB rows (archive.status, duplicates.status) were NOT changed by this tool.")

    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
