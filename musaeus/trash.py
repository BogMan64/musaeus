"""Move a file to the freedesktop.org trash — never delete it.

Grey, 2026-12-08: duplicate losers no longer wait in QUARANTINE/DUPES_MOVED.
They go to the system trash, where a file manager offers Restore and the
trash can be emptied by the person, not by a stage.

The layout is the one the spec defines. A file on the home device goes to:

    ${XDG_DATA_HOME:-~/.local/share}/Trash/files/<name>
    ${XDG_DATA_HOME:-~/.local/share}/Trash/info/<name>.trashinfo

A file on another device goes to a trash on that device, so its file manager
lists it and can restore it (Grey, 2026-12-09: the FORGE2TB vault):

    $topdir/.Trash/$uid/files/<name>       when $topdir/.Trash is sticky
    $topdir/.Trash-$uid/files/<name>       otherwise

``$topdir`` is the mount point that holds the file. The ``.trashinfo`` names
the original path (URL-encoded) and the deletion time, which is what makes
Restore work. A move is a rename where the vault and the trash share a
filesystem and a copy-then-unlink otherwise; nothing here ever unlinks the
only copy.

One file per call, by name, because a caller needs the destination *before*
the move: the duplicate resolver writes its restore script and manifest
first, so a killed run still says where every file went.
"""

from __future__ import annotations

import errno
import os
import shutil
import stat
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from glob import escape as glob_escape
from pathlib import Path
from urllib.parse import quote, unquote

#: The uid names the per-device trash. Windows has no topdir trash; the
#: value only has to keep the module importable there.
_UID = getattr(os, "getuid", lambda: 0)()


def data_home() -> Path:
    """The XDG data directory, as the desktop actually uses it."""
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")


def trash_root() -> Path:
    """The home trash. Files on other devices use ``trash_root_for``."""
    return data_home() / "Trash"


def files_dir() -> Path:
    """Where home-trash files live (not created until something is trashed)."""
    return trash_root() / "files"


def info_dir() -> Path:
    return trash_root() / "info"


def _device_of(path: Path) -> int:
    """The device that holds *path*, or its nearest existing parent."""
    path = Path(path)
    for candidate in (path, *path.parents):
        try:
            # lstat: a symlink is trashed on the device that holds the link,
            # not on the device of its target.
            return candidate.lstat().st_dev
        except OSError:
            continue
    raise OSError(errno.ENOENT, "no existing parent", str(path))


def _topdir(path: Path) -> Path:
    """The mount point that holds *path*: the highest parent on its device."""
    path = Path(path).absolute()
    top = path if path.is_dir() else path.parent
    device = _device_of(top)
    while top.parent != top and _device_of(top.parent) == device:
        top = top.parent
    return top


def trash_root_for(path: Path) -> Path:
    """The trash that the spec gives a file at *path*.

    The home trash is for the home device only. A file on another device
    goes to ``$topdir/.Trash/$uid`` when the topdir has a sticky ``.Trash``
    directory, and to ``$topdir/.Trash-$uid`` otherwise. A file manager
    lists that trash with the files on that device, so Restore works.
    """
    path = Path(path)
    if os.name == "nt":  # Windows has no topdir trash; keep the home trash.
        return trash_root()
    if _device_of(path) == _device_of(data_home()):
        return trash_root()
    top = _topdir(path)
    shared = top / ".Trash"
    try:
        mode = shared.stat().st_mode
    except OSError:
        mode = 0
    # The spec's order: the shared directory only when it is sticky, so no
    # other user can rename another's trash; otherwise a private directory.
    if stat.S_ISDIR(mode) and mode & stat.S_ISVTX:
        return shared / str(_UID)
    return top / f".Trash-{_UID}"


def files_dir_for(path: Path) -> Path:
    """Where a file at *path* would live in the trash."""
    return trash_root_for(path) / "files"


def info_path_for(trashed: Path) -> Path:
    """The .trashinfo that describes a file already in the trash.

    The info directory is next to ``files`` in every trash root, so the
    path itself says which trash holds the record -- the home trash or the
    per-device trash a vault file went to.
    """
    trashed = Path(trashed)
    if trashed.parent.name == "files":
        return trashed.parent.parent / "info" / f"{trashed.name}.trashinfo"
    return trash_root_for(trashed) / "info" / f"{trashed.name}.trashinfo"


def forget(trashed: Path) -> None:
    """Drop the .trashinfo after a restore put the file back.

    The trash spec's Restore does this. A leftover names a file that is no
    longer in the trash, and ``_unique_name`` counts it, so the next move of
    a same-named file becomes ``<name>.1`` for no reason.
    """
    info_path_for(trashed).unlink(missing_ok=True)


def is_trashed(path: Path) -> bool:
    """True when *path* is inside the trash that its device uses."""
    try:
        Path(path).resolve().relative_to(files_dir_for(path).resolve())
    except (OSError, ValueError):
        return False
    return True


def _info_names_source(info: Path, source: Path) -> bool:
    """True when *info* is the record of *source* itself.

    A record whose file is gone is stale: a killed move writes the record
    before the copy. Only a record of this same source may be ignored, then
    removed. Another file's record is what makes its Restore work.
    """
    try:
        text = Path(info).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    wanted = str(Path(source).absolute())
    for line in text.splitlines():
        if line.startswith("Path="):
            return unquote(line[len("Path=") :].strip()) == wanted
    return False


def _part_is_live(infos: Path, name: str, source: Path) -> bool:
    """True when <name>.part is itself a live trash file.

    A .part is one move's partial copy, and the copy's cleanup removes it.
    A real trashed file named <name>.part has its own record,
    <name>.part.trashinfo, and must never be chosen or unlinked
    (CodeRabbit, #369). A record that names *source* is that source's own
    killed copy, which is safe to remove.
    """
    info = infos / f"{name}.part.trashinfo"
    return info.exists() and not _info_names_source(info, source)


def _remove_stale_for_source(source: Path, root: Path) -> None:
    """Drop records of *source* whose files never landed.

    A killed move writes the .trashinfo first and the .part next. The next
    run may choose a different name than the killed one -- a file at the
    plain name may have gone since -- so the record is not necessarily the
    name this plan chose. A record of this source uses its name, or that
    name with ``.N``; find every one, and remove the record and its .part.
    A record for another file, or one whose file is there, stays.
    """
    files, infos = root / "files", root / "info"
    name = Path(source).name
    candidates = [infos / f"{name}.trashinfo"]
    stem, suffix = Path(name).stem, Path(name).suffix
    if infos.is_dir():
        candidates += list(infos.glob(f"{glob_escape(stem)}.*{glob_escape(suffix)}.trashinfo"))
    for info in candidates:
        if not info.exists():
            continue
        trashed_name = info.name[: -len(".trashinfo")]
        file = files / trashed_name
        if file.exists() or file.is_symlink():
            continue
        if _info_names_source(info, source):
            with suppress(OSError):
                info.unlink()
            if not _part_is_live(infos, trashed_name, source):
                with suppress(OSError):
                    (files / f"{trashed_name}.part").unlink()


def _unique_name(source: Path, root: Path, reserved: set[Path] | None = None) -> str:
    """A name no file or live .trashinfo in *root* already uses.

    Same stem, ``.1``, ``.2`` … as the spec's collision rule; *reserved* lets
    a dry-run plan several files with one name without touching the disk.
    A record for *source* with no file is stale: ignore it here, and
    ``execute`` removes it.
    """
    files, infos = root / "files", root / "info"
    reserved = reserved or set()

    def taken(candidate: str) -> bool:
        file = files / candidate
        if file.exists() or file.is_symlink() or file in reserved:
            return True
        info = infos / f"{candidate}.trashinfo"
        if info.exists() and not _info_names_source(info, source):
            return True
        # Checked even when the record above is this source's own stale one:
        # the plain name can be free while <candidate>.part is a real trash
        # file (CodeRabbit, #369).
        return _part_is_live(infos, candidate, source)

    name = source.name
    if not taken(name):
        return name
    stem, suffix = Path(name).stem, Path(name).suffix
    index = 1
    while taken(f"{stem}.{index}{suffix}"):
        index += 1
    return f"{stem}.{index}{suffix}"


def _fsync_dir(path: Path) -> None:
    """Make a completed rename or link in *path* durable.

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


#: Errnos a filesystem without hard links gives. A rename would publish,
#: but it can replace, so the move refuses instead (CodeRabbit, #369).
_NO_LINK_ERRNOS = (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS, errno.EMLINK)


def _no_hard_links(destination: Path) -> OSError:
    """The error for a filesystem that cannot publish without replacing."""
    return OSError(
        errno.EOPNOTSUPP,
        f"cannot publish {destination.name} without replacing a file: "
        "this filesystem has no hard links",
    )


def _publish_without_replace(part: Path, destination: Path) -> None:
    """Give *part* the name *destination* without replacing a file there.

    A rename replaces on POSIX: a file that took the planned name after
    plan() would be lost with no record. link() refuses an existing name,
    and the caller then drops the part's own name. Windows rename already
    refuses an existing destination (CodeRabbit, #369).

    A filesystem without hard links has no no-replace primitive here, so the
    move refuses rather than rename over a file.
    """
    if os.name == "nt":
        os.rename(part, destination)
        return
    try:
        os.link(part, destination, follow_symlinks=False)
    except NotImplementedError:
        raise _no_hard_links(destination) from None
    except OSError as exc:
        if exc.errno in _NO_LINK_ERRNOS:
            raise _no_hard_links(destination) from None
        raise


def _move(source: Path, destination: Path) -> None:
    """Rename when possible; copy via a .part name when crossing filesystems.

    ``shutil.move`` copies straight to the final name, so a kill mid-copy
    leaves a truncated file with a valid .trashinfo. The .part name means the
    trash never contains a file that looks complete but is not; the source
    stays until the copy is durable. Both publishes refuse an existing
    destination, so a name taken since plan() is never replaced.

    Cleanup lives here because only this function knows whether the
    destination is its own: a failed rename never made one. A caller that
    unlinked "the destination" after an error would take a file that took
    the name after plan().
    """
    try:
        if os.name == "nt":
            # Windows rename refuses an existing destination: already
            # no-replace.
            os.rename(source, destination)
        else:
            # A rename would replace a file that took the name after plan().
            # link() refuses an existing name; the unlink then drops the
            # source. A crash between the two leaves both copies, never none
            # (CodeRabbit, #369).
            os.link(source, destination, follow_symlinks=False)
            try:
                os.unlink(source)
            except OSError:
                with suppress(OSError):
                    destination.unlink()
                raise
        # No fsync here, unlike the copy below: both files and their contents
        # are already on disk. A lost link or rename puts the file back where
        # it was, so the next scan sees it in the library again -- nothing is
        # lost.
        return
    except FileExistsError:
        raise
    except NotImplementedError:
        # A platform without link(follow_symlinks=False): no no-replace move.
        raise _no_hard_links(destination) from None
    except OSError as exc:
        if exc.errno == errno.EXDEV:
            pass
        elif exc.errno in _NO_LINK_ERRNOS:
            # A filesystem without hard links. A rename would publish, but it
            # can replace, so this one refuses (CodeRabbit, #369).
            raise _no_hard_links(destination) from None
        else:
            raise
    part = destination.with_name(destination.name + ".part")
    # execute() has already removed a stale part it owns. A .part that is a
    # live trash file was never chosen (see _part_is_live), so the name is
    # free here.
    landed = False
    try:
        shutil.copy2(source, part)
        fd = os.open(part, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        _publish_without_replace(part, destination)
        # Windows publish renamed the part away; elsewhere the part is a
        # second name for the published copy and goes now. If it cannot go,
        # the move fails and the cleanup removes the copy, so no stray name
        # and no record survive (CodeRabbit, #369).
        if part.exists():
            part.unlink()
        landed = True
        # The publish is durable only once the directory that holds it is. The
        # source is unlinked in this block, so without this a power loss can
        # leave neither a source nor a durable trash entry.
        _fsync_dir(destination.parent)
        os.unlink(source)
    except OSError:
        with suppress(OSError):
            part.unlink()
        if landed:
            # The publish made this copy, and the source is still here, so the
            # trash must not hold a second copy of a file that never left.
            with suppress(OSError):
                destination.unlink()
        raise


@dataclass(frozen=True)
class TrashPlan:
    """A named destination in the trash, before anything has moved."""

    original: Path
    name: str
    #: The trash that the spec gives this source's device. The default keeps
    #: a hand-built plan (a test, a tool) on the home trash.
    root: Path = field(default_factory=trash_root)

    @property
    def files_path(self) -> Path:
        return self.root / "files" / self.name

    @property
    def info_path(self) -> Path:
        return self.root / "info" / f"{self.name}.trashinfo"

    @property
    def part_path(self) -> Path:
        return self.files_path.with_name(self.files_path.name + ".part")

    def execute(self) -> Path:
        """Record the original, then move the file. Returns its trash path."""
        # The spec asks for 0700: another local user must not be able to list
        # what this user threw away. Do not chmod a directory that already
        # exists -- that is the person's, and its mode may be deliberate.
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.root / "files").mkdir(mode=0o700, exist_ok=True)
        (self.root / "info").mkdir(mode=0o700, exist_ok=True)
        # A name can be taken since plan(). The "x" open below catches another
        # run's record, but a plain file (a file manager's, or a race) has no
        # record; a rename over it would lose its only copy.
        if self.files_path.exists() or self.files_path.is_symlink():
            raise FileExistsError(f"already in the trash: {self.files_path}")
        # A record this source's killed move left: its file never landed, so
        # the name is free and this move may use it. Another file's record
        # stays; the "x" open below then fails rather than overwrite it. The
        # record may sit under a numbered name (a blocker at the plain name
        # has gone since), so find every record of this source.
        _remove_stale_for_source(self.original, self.root)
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
            _fsync_dir(self.root / "info")
        except OSError:
            # Only a record this call made: the "x" open also fails when
            # another file took the name, and that file's record is not ours.
            if created:
                self.info_path.unlink(missing_ok=True)
            raise
        # A killed copy's .part is not a trash file. A live one has its own
        # record: a hand-built plan must not truncate it either
        # (CodeRabbit, #369).
        if _part_is_live(self.root / "info", self.name, self.original):
            raise FileExistsError(f"a trashed file owns {self.part_path}")
        with suppress(OSError):
            self.part_path.unlink()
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
    source = Path(path)
    root = trash_root_for(source)
    return TrashPlan(original=source, name=_unique_name(source, root, reserved), root=root)


def move(path: Path) -> Path:
    """Put one file in the trash and return where it went."""
    return plan(path).execute()
