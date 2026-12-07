#!/usr/bin/env python3
"""
MUSAEUS — the checks shared by every stage that DELETES archive audio.

Two questions must be answered before a file is unlinked, and both were first
written for HoldExpiryStage (a held copy after 30 days). TributeQuarantine now
deletes junk on arrival, so it asks the same two:

  1. Is the file at this row's path still the recording the row records? A
     path is not an identity: a replacement can be filed under it.
  2. Does another row's FILE still hold this audio? A hash that survives
     elsewhere must not go on the deny list, or the survivor is refused when it
     comes back.

They live here rather than in one stage so the two cannot drift apart, and
because `hold_expiry` already imports `tribute_quarantine`, so a direct import
in the other direction would be a cycle.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from ..hasher import HasherTimeout, audio_hash, file_hash

#: `identity_problem`'s answers. Constants so the caller can tell "the decoder
#: refused this file" from "the check never finished" and from "this is another
#: recording". Only the first may be excused in QUARANTINE/corrupted.
UNDECODABLE = "the file could not be decoded, so nothing proves it is the held recording"
UNCHECKED = (
    "the file check did not finish (a timeout or a machine failure), so "
    "nothing proves it is the held recording"
)
#: The path now holds a recording the row does not describe. The row's stored
#: hash belongs to the file that left, so a caller that defers the row must
#: also clear it -- otherwise the row is recatalogued with an identity its file
#: no longer has (CodeRabbit, #368).
DIFFERENT_RECORDING = "the file at that path is now a different recording"


def _optional(row, key: str):
    """A row's field, or None when this query did not select it.

    Rows reach these guards as dicts and as sqlite3.Row, and a missing key
    raises KeyError on one and IndexError on the other.
    """
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


def identity_is_fallback(row) -> bool:
    """True when the stored identity is Sentinel's whole-file timeout fallback.

    `audio_hash == full_hash` means the decode timed out and the hash
    describes the container, not the PCM. A survivor question cannot be
    answered from it, and a retry needs a fresh PCM hash (CodeRabbit, #368).
    """
    stored = _optional(row, "audio_hash")
    full = _optional(row, "full_hash")
    return bool(stored and full and stored == full)


def _physical(path: Path) -> Path:
    """The directory entry, with its parent chain resolved and its name kept.

    For deciding whether two spellings name the same ENTRY. A symlinked
    INBOX and the real folder give one file two spellings; resolving the
    parents makes them equal. The LAST component is kept, so a hard link is
    a different entry and a symlink filed as a duplicate is its own entry.
    """
    try:
        return path.parent.resolve() / path.name
    except (OSError, RuntimeError):
        return path


def _resolved(path: Path) -> Path:
    """The file a path really points at, link and all.

    For a symlink that would dangle when another entry is unlinked: its
    target is what matters, not its own name (CodeRabbit, #368).
    """
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path


def another_row_holds_it(conn: sqlite3.Connection, row) -> bool | None:
    """Does another row's FILE still decode to this audio?

    True when one does. False when a candidate was seen and none decoded to it:
    a GHOST row, or a row whose file now holds another recording, is a
    confirmed absence. None when a candidate exists but could not be decoded,
    so nothing proves either way -- a decode failure is not a mismatch, and
    denying on it could refuse audio that still survives (CodeRabbit, #359).
    The held row's own identity being a container hash is also None: a PCM
    decode of any survivor can never equal it, so the question is unprovable.

    The deny guard asked only whether another ROW carried the hash, so a GHOST
    row -- or a row whose file was downmixed or re-encoded since -- stopped the
    audio being denied and a re-arrival passed the list untouched. That breaks
    the promise that deleted audio is refused if it comes back. A real file is
    required, and it is asked for its audio rather than trusted (audit
    2026-12-01, M2).

    A row whose stored identity is Sentinel's whole-file timeout fallback
    (`audio_hash == full_hash`) can never match a strict PCM hash, so it is
    asked for its PCM hash like any other candidate. Without that, a surviving
    master that once timed out did not count, and the audio it still holds was
    denied (CodeRabbit, #368).
    """
    held = row["audio_hash"]
    if not held:
        return False
    if identity_is_fallback(row):
        # The held row's own identity is a container hash; a strict decode of
        # any survivor can never equal it, so nothing here can prove a copy
        # exists. Keep the file rather than deny on an unprovable question.
        return None
    uncertain = False
    source_entry = Path(row["file_path"])
    source = _physical(source_entry)
    source_target = _resolved(source_entry)
    # Only a symlink whose target IS the entry about to be unlinked dangles.
    # When the entry is itself a symlink (a held duplicate that points at its
    # catalogued master), the unlink removes the link and leaves the target,
    # so a reader of the same target is a survivor and must not be skipped
    # (CodeRabbit, #368).
    entry_is_link = source_entry.is_symlink()
    for other in conn.execute(
        "SELECT file_path FROM archive WHERE id != ? AND ("
        " audio_hash = ? OR (full_hash IS NOT NULL AND trim(full_hash) != ''"
        " AND audio_hash = full_hash))",
        (row["id"], held),
    ).fetchall():
        path = Path(other["file_path"])
        if not path.is_file():
            continue
        # The same directory entry reached through a symlinked parent
        # (INBOX/song.m4a vs /real/song.m4a): one file, not two copies, and
        # it goes with this unlink whatever the entry is (CodeRabbit, #368).
        if _physical(path) == source:
            continue
        # A symlink to the file being removed dangles once the entry goes, so
        # it is not a surviving copy. A hard link keeps its own name and still
        # counts; a symlink entry leaves its target in place (CodeRabbit, #368).
        if not entry_is_link and path.is_symlink() and _resolved(path) == source_target:
            continue
        try:
            if audio_hash(path, strict=True) == held:
                return True
        except Exception:  # noqa: BLE001 -- undecodable proves nothing
            uncertain = True
            continue
    return None if uncertain else False


def identity_problem(row) -> str:
    """Why the file at this row's path is not the recording the row records.

    "" when it is. Grey, 2026-12-04: a file that cannot be decoded is refused
    too -- nothing is deleted on a hash nobody could check -- except in
    QUARANTINE/corrupted, whose files are there for exactly that reason. The
    caller decides that, because it knows which folder the file came from.

    A timeout, a missing ffmpeg or an I/O error is `UNCHECKED`, never
    `UNDECODABLE`: the check did not finish, so it says nothing about the
    file, and the caller keeps it for a later run (CodeRabbit, #360).

    A stored identity that is Sentinel's whole-file timeout fallback
    (`audio_hash == full_hash`) is resolved as a container hash, not compared
    with a PCM digest. Comparing the two reported an unchanged file as a
    different recording, so the junk was kept for ever (CodeRabbit, #368).
    """
    path = Path(row["file_path"])
    if not path.is_file():
        return "the file is not there"
    if identity_is_fallback(row):
        stored = row["audio_hash"]
        try:
            return "" if file_hash(path) == stored else DIFFERENT_RECORDING
        except OSError:
            return UNCHECKED
    try:
        current = audio_hash(path, strict=True)
    except HasherTimeout:
        return UNCHECKED
    except Exception as exc:  # noqa: BLE001 -- a failed check is not a verdict
        from .sentinel import _is_environmental

        if _is_environmental(str(exc)):
            return UNCHECKED
        return UNDECODABLE
    if current != row["audio_hash"]:
        return DIFFERENT_RECORDING
    return ""
