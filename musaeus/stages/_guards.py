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

from ..hasher import HasherTimeout, audio_hash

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


def _physical(path: Path) -> Path:
    """The resolved path, or the spelling given when it cannot be resolved."""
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

    The deny guard asked only whether another ROW carried the hash, so a GHOST
    row -- or a row whose file was downmixed or re-encoded since -- stopped the
    audio being denied and a re-arrival passed the list untouched. That breaks
    the promise that deleted audio is refused if it comes back. A real file is
    required, and it is asked for its audio rather than trusted (audit
    2026-12-01, M2).
    """
    held = row["audio_hash"]
    if not held:
        return False
    uncertain = False
    source = _physical(Path(row["file_path"]))
    for other in conn.execute(
        "SELECT file_path FROM archive WHERE audio_hash = ? AND id != ?",
        (held, row["id"]),
    ).fetchall():
        path = Path(other["file_path"])
        if not path.is_file():
            continue
        # A symlink to the file being removed is not a surviving copy: once
        # the source goes, the link dangles and the same audio can arrive
        # again. Hard links keep their own path, so they still count
        # (CodeRabbit, #368).
        if _physical(path) == source:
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
    """
    path = Path(row["file_path"])
    if not path.is_file():
        return "the file is not there"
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
