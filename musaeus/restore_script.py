"""Write a standalone Python restore script for a duplicate move.

A generated restore puts the file back and drops the ``.trashinfo`` that
named it, as the trash spec's Restore does. The header cannot import
musaeus: it is copied to RUNS/dupe-moves/ and run on its own, later.
"""

from __future__ import annotations

PYTHON_RESTORE_HEADER = """#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import json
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


def restore(source, destination):
    source_path = Path(source)
    destination_path = Path(destination)
    source_path.parent.mkdir(parents=True, exist_ok=True)
    if source_path.exists() or source_path.is_symlink():
        print(f\"skipped (source exists): {display(source_path)}\")
        return
    if not destination_path.exists():
        print(f\"skipped (destination missing): {display(destination_path)}\")
        return
    shutil.move(str(destination_path), str(source_path))
    forget_trash_info(destination_path)
    print(f\"restored: {display(source_path)}\")

"""


def python_restore_call(source: str, destination: str) -> str:
    """Return one restore call with its paths as Python string literals (data)."""
    # repr, not json.dumps: JSON writes a character outside the BMP as two
    # escapes, which Python keeps as two lone surrogates (no such file).
    return f"restore({source!r}, {destination!r})\n"
