"""Move a file to the freedesktop.org trash — never delete it.

Grey, 2026-12-08: duplicate losers no longer wait in QUARANTINE/DUPES_MOVED.
They go to the system trash, where a file manager offers Restore and the
trash can be emptied by the person, not by a stage.

The layout is the one the spec defines:

    ${XDG_DATA_HOME:-~/.local/share}/Trash/files/<name>
    ${XDG_DATA_HOME:-~/.local/share}/Trash/info/<name>.trashinfo

The ``.trashinfo`` names the original path (URL-encoded) and the deletion
time, which is what makes Restore work. A move is a rename where the vault
and the trash share a filesystem and a copy-then-unlink otherwise; nothing
here ever unlinks the only copy.

One file per call, by name, because a caller needs the destination *before*
the move: the duplicate resolver writes its restore script and manifest
first, so a killed run still says where every file went.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import quote


def data_home() -> Path:
    """The XDG data directory, as the desktop actually uses it."""
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")


def trash_root() -> Path:
    return data_home() / "Trash"


def files_dir() -> Path:
    """Where trashed files live (not created until something is trashed)."""
    return trash_root() / "files"


def info_dir() -> Path:
    return trash_root() / "info"


def is_trashed(path: Path) -> bool:
    """True when *path* is already inside this user's trash."""
    try:
        path.resolve().relative_to(files_dir().resolve())
    except ValueError:
        return False
    return True


def _unique_name(name: str, reserved: set[Path] | None = None) -> str:
    """A name no file or .trashinfo in the trash already uses.

    Same stem, ``.1``, ``.2`` … as the spec's collision rule; *reserved* lets
    a dry-run plan several files with one name without touching the disk.
    """
    files, infos = files_dir(), info_dir()
    reserved = reserved or set()

    def taken(candidate: str) -> bool:
        return (
            (files / candidate).exists()
            or (infos / f"{candidate}.trashinfo").exists()
            or (files / candidate) in reserved
        )

    if not taken(name):
        return name
    stem, suffix = Path(name).stem, Path(name).suffix
    index = 1
    while taken(f"{stem}.{index}{suffix}"):
        index += 1
    return f"{stem}.{index}{suffix}"


@dataclass(frozen=True)
class TrashPlan:
    """A named destination in the trash, before anything has moved."""

    original: Path
    name: str

    @property
    def files_path(self) -> Path:
        return files_dir() / self.name

    @property
    def info_path(self) -> Path:
        return info_dir() / f"{self.name}.trashinfo"

    def execute(self) -> Path:
        """Record the original, then move the file. Returns its trash path."""
        files_dir().mkdir(parents=True, exist_ok=True)
        info_dir().mkdir(parents=True, exist_ok=True)
        # "x": another run may have taken this name since plan(). Failing is
        # right; overwriting a .trashinfo would point a restore at the wrong
        # original.
        with open(self.info_path, "x", encoding="utf-8") as fh:
            fh.write(
                "[Trash Info]\n"
                f"Path={quote(str(self.original.absolute()), safe='/')}\n"
                f"DeletionDate={datetime.now().strftime('%Y-%m-%dT%H:%M:%S')}\n"
            )
            fh.flush()
            os.fsync(fh.fileno())
        try:
            shutil.move(str(self.original), str(self.files_path))
        except OSError:
            # The info file names a file that is still where it was: remove
            # it rather than leave the trash describing a move that failed.
            self.info_path.unlink(missing_ok=True)
            raise
        return self.files_path


def plan(path: Path, reserved: set[Path] | None = None) -> TrashPlan:
    """Name the trash destination for *path* without touching the disk."""
    return TrashPlan(original=Path(path), name=_unique_name(Path(path).name, reserved))


def move(path: Path) -> Path:
    """Put one file in the trash and return where it went."""
    return plan(path).execute()
