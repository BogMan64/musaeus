"""Write a standalone Python restore script for a duplicate move.

A generated restore puts the file back, drops the ``.trashinfo`` that named
it, and moves the catalogue row back with it: the row goes from
``DUPE_REVIEW`` at the trash path to ``CATALOGUED`` at the library path, with
``finalized_at`` present (audit M11). A restore that moved only the file left
a master in ALAC-Archival with no catalogue entry naming it. The header cannot
import musaeus: it is copied to RUNS/dupe-moves/ and run on its own, later.
"""

from __future__ import annotations

PYTHON_RESTORE_HEADER = """#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import json
import sqlite3
import sys
from pathlib import Path
import shutil


def display(path):
    return json.dumps(str(path))  # ASCII: an old Windows console cannot fail on it


def forget_trash_info(path):
    # Drop the .trashinfo a restore leaves behind, as the trash spec does.
    # The info directory is next to files in every trash root, so the
    # destination says which trash holds the record: the home trash, or the
    # per-device trash a file from another disk went to.
    path = Path(path)
    if path.parent.name != "files":
        return
    info = path.parent.parent / "info" / (path.name + ".trashinfo")
    try:
        info.unlink()
    except FileNotFoundError:
        pass


def restore(source, destination, db_path):
    source_path = Path(source)
    destination_path = Path(destination)
    source_path.parent.mkdir(parents=True, exist_ok=True)
    if source_path.exists() or source_path.is_symlink():
        print(f"skipped (source exists): {display(source_path)}")
        return
    if not destination_path.exists():
        print(f"skipped (destination missing): {display(destination_path)}")
        return
    try:
        shutil.move(str(destination_path), str(source_path))
    except OSError as exc:
        print(f"ERROR: could not move {display(destination_path)} back: {exc}")
        sys.exit(1)
    forget_trash_info(destination_path)
    if not Path(db_path).is_file():
        print(f"ERROR: restored the file, not the row: catalogue not found at {display(db_path)}")
        sys.exit(1)
    try:
        conn = sqlite3.connect(db_path)
        try:
            cur = conn.execute(
                "UPDATE archive SET status='CATALOGUED', file_path=?, "
                "finalized_at=COALESCE(finalized_at, datetime('now')) "
                "WHERE file_path=? AND status IN ('DUPE_REVIEW','TRIBUTE_REVIEW')",
                (str(source_path), str(destination_path)),
            )
            conn.commit()
            rowcount = cur.rowcount
        finally:
            conn.close()
    except sqlite3.Error as exc:
        print(f"ERROR: restored the file, not the row: {exc}")
        sys.exit(1)
    if rowcount != 1:
        print(f"ERROR: restored the file, not the row ({rowcount} row(s) updated)")
        sys.exit(1)
    print(f"restored: {display(source_path)}")

"""


def python_restore_call(source: str, destination: str, db_path: str) -> str:
    """Return one restore call with its paths as Python string literals (data)."""
    # repr, not json.dumps: JSON writes a character outside the BMP as two
    # escapes, which Python keeps as two lone surrogates (no such file).
    return f"restore({source!r}, {destination!r}, {db_path!r})\n"
