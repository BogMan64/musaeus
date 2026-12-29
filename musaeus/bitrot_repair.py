"""Repair a rotted master from a backup copy, on its own (Grey, 2026-10-06).

Grey: "If it did find corruption, can it automatically check the USB2 or NUC8TB
for a better one and copy it over on its own, with a notification at the end of
the run saying what I did?"

A master is repaired only when it really rotted: its audio (PCM identity) no
longer matches its baseline, and MUSAEUS did not replace it on purpose. A master
MUSAEUS replaced -- the swap tool putting a better copy in place -- either has
audio the catalogue knows, or was filed after its baseline was taken; it is
never "repaired" back.

The good copy is the first backup copy (newest first) holding the same relative
path whose audio matches the baseline -- a backup that rotted too is never used.
The damaged file is set aside, not deleted, in QUARANTINE/BITROT_DAMAGED/<date>/.
When the two are on different filesystems the aside is a copy; a master too
damaged to read leaves nothing to set aside, and the good copy is restored
anyway.
The restored file gets the damaged file's tags when they can still be read (a
backup can be older than this week's tags), and its byte hash becomes the new
baseline.

The master's path is never empty: the backup copy is made and verified beside
it first, the damaged file is kept by a hard link, and one atomic rename puts
the good copy in place (review of #87, finding 7).
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .hasher import audio_hash
from .safe_save import copy_to_new

logger = logging.getLogger(__name__)

#: Backup locations must be chosen by each user. An unset variable means
#: automatic repair has no backup source and cannot replace a master.
DEFAULT_BACKUP_ROOTS: tuple[str, ...] = ()


@dataclass
class Repair:
    path: str
    repaired: bool
    detail: str  # the backup copy used, or why none could be


def backup_roots() -> list[Path]:
    raw = os.environ.get("MUSAEUS_BACKUP_ROOTS")
    # os.pathsep: ";" on Windows, where ":" is part of a drive letter.
    return [Path(p) for p in (raw.split(os.pathsep) if raw else DEFAULT_BACKUP_ROOTS) if p]


def _masters_folders(parent: Path) -> list[Path]:
    """The masters folders inside one dated copy: every folder but vault_state."""
    return sorted(
        d for d in parent.iterdir()
        if d.is_dir() and d.name != "vault_state"
    )  # fmt: skip


def backup_copies(roots: list[Path]) -> list[Path]:
    """Every backed-up masters folder on a mounted root, newest first.

    Dated copies (…MUSAEUS_ALAC_Archive_YYYYMMDD/<folder>) by their date, each
    masters folder the copy holds (named after the configured masters folder,
    whatever its name); a plain ALAC-Archival folder at a root (USB2's first
    copy) after them. A vault with two masters folders backs each into its own
    folder of the same name inside the dated copy.
    """
    dated: list[tuple[str, Path]] = []
    plain: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue  # unplugged: normal
        for d in sorted(root.glob("*MUSAEUS_ALAC_Archive_*")):
            stamp = d.name.rsplit("_", 1)[-1]
            # Exactly a date: a copy that failed its check is left as
            # <name>.partial and is never a repair source (review of #87, 3).
            if d.is_dir() and len(stamp) == 8 and stamp.isdigit():
                dated.extend((stamp, folder) for folder in _masters_folders(d))
        legacy_plain = root / "ALAC-Archival"
        if legacy_plain.is_dir():
            plain.append(legacy_plain)
    # Stable sort: newest date first; within a date, folder name order.
    return [d for _, d in sorted(dated, key=lambda x: x[0], reverse=True)] + plain


def good_copy(rel: Path, want_audio: str, copies: list[Path]) -> Path | None:
    """The first copy of *rel* whose audio is still *want_audio*."""
    for copy_root in copies:
        candidate = copy_root / rel
        if not candidate.is_file():
            continue
        try:
            if audio_hash(candidate, strict=True) == want_audio:
                return candidate
        except Exception:  # noqa: BLE001 -- an unreadable backup copy is just not a good one
            continue
    return None


def is_rot(
    conn, current_audio: str | None, *, path: str | None = None, baselined_at: str | None = None
) -> bool:
    """Rot unless MUSAEUS replaced the file on purpose.

    On purpose means either of two things. The file's current audio is a
    catalogued song's AT THIS PATH (the swap tool's better copy). Or a
    catalogued song was filed at this path after the baseline was taken: the
    catalogue's audio_hash is the audio as it ARRIVED, which a transcoded
    master never matches, so the first test alone reverted a deliberate
    replacement of one (review of #87, finding 4). Rot changes the bytes,
    never finalized_at.
    """
    if current_audio:
        # Scoped to this path. Asking whether ANY catalogued row holds these
        # bytes answers a different question: a master overwritten by another
        # song's file is then called deliberate, and the caller rewrites the
        # baseline to the wrong audio (audit 2026-12-01, M1). Without a path
        # there is nothing to relate the bytes to, so nothing is proven and
        # the file is treated as rot rather than as intent.
        known = (
            conn.execute(
                "SELECT 1 FROM archive WHERE audio_hash = ? AND file_path = ? "
                "AND status = 'CATALOGUED' LIMIT 1",
                (current_audio, path),
            ).fetchone()
            if path
            else None
        )
        if known is not None:
            return False
    if path and baselined_at:
        refiled = conn.execute(
            "SELECT 1 FROM archive WHERE file_path = ? AND status = 'CATALOGUED' "
            "AND julianday(finalized_at) > julianday(?) LIMIT 1",
            (path, baselined_at),
        ).fetchone()
        if refiled is not None:
            return False
    return True


def _copy_tags(src: Path, dst: Path) -> bool:
    from mutagen.mp4 import MP4

    try:
        tags = MP4(src).tags
    except Exception:  # noqa: BLE001 -- unreadable: the backup's own tags stay
        return False
    if not tags:
        return False
    restored = MP4(dst)
    if restored.tags is None:
        restored.add_tags()
    assert restored.tags is not None
    restored.tags.clear()
    restored.tags.update(dict(tags))
    restored.save()
    return True


def _keep_aside(path: Path, aside: Path) -> Path | None:
    """Keep the damaged file at *aside* without moving it off *path*.

    A hard link first: it reads none of the data, so a file too damaged to read
    can still be kept. A copy if the link is refused (another filesystem).

    Returns None when neither works -- the master could not be read, so there
    is nothing to set aside. That must not stop the good copy being restored:
    the backup still holds the audio, and leaving the damaged file in place
    for ever is worse than losing a copy of it (CodeRabbit, #368). A failed
    copy cleans up its partial file so QUARANTINE/BITROT_DAMAGED cannot fill
    with truncated ghosts. An aside folder that cannot even be created (a
    read-only or separately mounted QUARANTINE) is the same answer: no aside,
    and the verified backup is still restored -- the aside used to live in the
    writable vault's REVIEW tree, so that failure must not block a repair now
    that it does not (CodeRabbit, #368).
    """
    try:
        aside.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    n = 1
    while os.path.lexists(aside):  # a second repair the same day (a dangling link counts)
        aside = aside.with_name(f"{aside.stem}.{n}{aside.suffix}")
        n += 1
    try:
        os.link(path, aside)
        return aside
    except FileExistsError:
        # Another writer claimed the name after the check above. The file
        # there is not this repair's to remove (CodeRabbit, #369).
        return None
    except OSError:
        pass
    try:
        copy_to_new(path, aside)
    except FileExistsError:
        return None
    except OSError:
        try:
            aside.unlink(missing_ok=True)  # a copy that stopped part way
        except OSError as cleanup_exc:
            # Cleanup is best effort. If QUARANTINE turned read-only during
            # the copy, its partial file cannot be removed either -- and
            # that must not stop the verified backup replacing the damaged
            # master (CodeRabbit, #368).
            logger.warning("[bitrot] could not remove the partial aside %s: %s", aside, cleanup_exc)
        return None
    return aside


def repair(path: Path, archive_root: Path, baseline_audio: str, copies: list[Path],
           aside_root: Path) -> Repair:  # fmt: skip
    """Put a good backup copy in place of the rotted master at *path*.

    Order is the contract: copy and verify beside the master, keep the damaged
    file, then one atomic rename. A kill at any point leaves a master at *path*.
    """
    rel = path.relative_to(archive_root)
    # Prefer the copy of the same folder (ALAC-Archival_new vs ALAC-Archival),
    # then any other copy: a matching folder that lacks this file, or holds a
    # damaged one, must not hide a good copy in the other folder.
    same = [c for c in copies if c.name == archive_root.name]
    rest = [c for c in copies if c.name != archive_root.name]
    source = good_copy(rel, baseline_audio, same + rest)
    if source is None:
        where = ", ".join(str(c) for c in copies) or "no backup drive mounted"
        return Repair(str(path), False, f"no backup copy with the original audio ({where})")
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    tmp = path.with_name(path.name + ".restoring")
    try:
        copy_to_new(source, tmp)  # never through a link at the temp name (F1)
        tags = _copy_tags(path, tmp)  # the damaged file's tags, while it is still in place
        if audio_hash(tmp, strict=True) != baseline_audio:  # never put a wrong file in place
            tmp.unlink(missing_ok=True)
            return Repair(
                str(path), False, f"the copy from {source} did not verify; master left as it was"
            )
        kept = _keep_aside(path, aside_root / "BITROT_DAMAGED" / day / rel)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)  # gone already after a successful rename
    detail = f"{source}" + ("" if tags else " (its own, older tags)")
    if kept is None:
        # No diagnosis: an unreadable master and a quarantine folder that
        # could not be created are different causes, and this code cannot
        # tell which happened (CodeRabbit, #368).
        detail += "; the damaged file could not be set aside"
    return Repair(str(path), True, detail)
