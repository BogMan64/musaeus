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

import errno
import os
import shutil
from contextlib import suppress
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


def info_path_for(trashed: Path) -> Path:
    """The .trashinfo that describes a file already in the trash."""
    return info_dir() / f"{Path(trashed).name}.trashinfo"


def forget(trashed: Path) -> None:
    """Drop the .trashinfo after a restore put the file back.

    The trash spec's Restore does this. A leftover names a file that is no
    longer in the trash, and ``_unique_name`` counts it, so the next move of
    a same-named file becomes ``<name>.1`` for no reason.
    """
    info_path_for(trashed).unlink(missing_ok=True)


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


def _fsync_dir(path: Path) -> None:
    """Make a completed rename in *path* durable.

    Windows cannot open a directory for this (os.open on one raises
    Permission denied), so the call is skipped there; the copy is still
    fsynced before the rename.
    """
    if os.name == "nt":
        return
    dir_fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _move(source: Path, destination: Path) -> None:
    """Rename when possible; copy via a .part name when crossing filesystems.

    ``shutil.move`` copies straight to the final name, so a kill mid-copy
    leaves a truncated file with a valid .trashinfo. The .part name means the
    trash never contains a file that looks complete but is not; the source
    stays until the copy is durable.

    Cleanup lives here because only this function knows whether the
    destination is its own: a failed rename never made one. A caller that
    unlinked "the destination" after an error would take a file that took
    the name after plan().
    """
    try:
        os.rename(source, destination)
        # No fsync here, unlike the copy below: both files and their contents
        # are already on disk. A lost rename puts the file back where it was,
        # so the next scan sees it in the library again -- nothing is lost.
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    part = destination.with_name(destination.name + ".part")
    with suppress(OSError):
        part.unlink()
    landed = False
    try:
        shutil.copy2(source, part)
        fd = os.open(part, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(part, destination)
        landed = True
        # The rename is durable only once the directory that holds it is. The
        # source is unlinked in this block, so without this a power loss can
        # leave neither a source nor a durable trash entry.
        _fsync_dir(destination.parent)
        os.unlink(source)
    except OSError:
        with suppress(OSError):
            part.unlink()
        if landed:
            # os.replace made this copy, and the source is still here, so the
            # trash must not hold a second copy of a file that never left.
            with suppress(OSError):
                destination.unlink()
        raise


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
        return info_path_for(self.files_path)

    def execute(self) -> Path:
        """Record the original, then move the file. Returns its trash path."""
        # The spec asks for 0700: another local user must not be able to list
        # what this user threw away. Do not chmod a directory that already
        # exists -- that is the person's, and its mode may be deliberate.
        trash_root().mkdir(mode=0o700, parents=True, exist_ok=True)
        files_dir().mkdir(mode=0o700, exist_ok=True)
        info_dir().mkdir(mode=0o700, exist_ok=True)
        # "x": another run may have taken this name since plan(). Failing is
        # right; overwriting a .trashinfo would point a restore at the wrong
        # original.
        created = False
        try:
            with open(self.info_path, "x", encoding="utf-8") as fh:
                created = True
                fh.write(
                    "[Trash Info]\n"
                    f"Path={quote(str(self.original.absolute()), safe='/')}\n"
                    f"DeletionDate={datetime.now().strftime('%Y-%m-%dT%H:%M:%S')}\n"
                )
                fh.flush()
                os.fsync(fh.fileno())
            # The content is on disk; its directory entry is not, and the file
            # moves next. Without this a power loss can leave a file in the
            # trash with no record of where it came from -- no Restore, no
            # original path. Windows cannot fsync a directory.
            _fsync_dir(info_dir())
        except OSError:
            # Only a record this call made: the "x" open also fails when
            # another file took the name, and that file's record is not ours.
            if created:
                self.info_path.unlink(missing_ok=True)
            raise
        try:
            _move(self.original, self.files_path)
        except OSError:
            # The info file names a file that is still where it was: remove
            # it rather than leave the trash describing a move that failed.
            # _move has taken back any copy it made, so nothing of this file
            # is left in the trash.
            self.info_path.unlink(missing_ok=True)
            raise
        return self.files_path


def plan(path: Path, reserved: set[Path] | None = None) -> TrashPlan:
    """Name the trash destination for *path* without touching the disk."""
    return TrashPlan(original=Path(path), name=_unique_name(Path(path).name, reserved))


def move(path: Path) -> Path:
    """Put one file in the trash and return where it went."""
    return plan(path).execute()
