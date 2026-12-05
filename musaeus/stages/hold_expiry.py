#!/usr/bin/env python3
"""
MUSAEUS — Stage: HoldExpiry
Delete what has been set aside for 30 days.

Why this exists
---------------
Grey, 2026-11-05: REVIEW and QUARANTINE were checked by hand while MUSAEUS
matured, and that stops. MUSAEUS makes the call. The hold is what is left of
the check: a wrong call stays one move from undone for 30 days. Deleting at
once was weighed and refused the same day -- the run of 2026-11-04 wrongly set
aside 6 of 112 tribute songs, and a dupe rule once took Synchronicity I (#270).

What it deletes
---------------
Audio older than HOLD_DAYS in REVIEW/DUPES_MOVED, REVIEW/TRIBUTE_REMOVED,
QUARANTINE/denied and QUARANTINE/corrupted, with its row. Manifests and
restore scripts stay: they are small, and they are the record of what went.

QUARANTINE/corrupted is the one folder whose normal content cannot decode:
CorruptStage moved each file there because its decode failed. Such a file
still expires. Nothing is denied on that path, and refusing it stranded the
folder for ever (review of #358). Only a decoder that RAN and refused the
file counts: a timeout or a machine failure keeps it for a later run
(CodeRabbit, #360). A file there that DOES decode, to an audio its row does
not record, is a replacement and is refused.

What it refuses, however old
----------------------------
A file no held row points at: nothing says what it is. A dupe loser whose
keeper has left the library: it may be the last copy. A tribute song on
tribute_keep.tsv: Grey said keep, and only the file has yet to move back. A
file named in MetaData/hold_keep.txt: Grey said stay (2026-11-05, the 34 denied
files with no proof of another copy).
"""

from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path

from ..config import AUDIO_EXTENSIONS
from ..context import RunContext, StageResult
from ..db import deny_hash, ensure_deny_list, open_hash_index
from ..hasher import HasherTimeout, audio_hash
from .base import BaseStage
from .organize import _remove_emptied_dirs
from .tribute_quarantine import _kept_songs, _song_key

logger = logging.getLogger(__name__)

HOLD_DAYS = 30

KEEP_FILENAME = "hold_keep.txt"

_HELD_STATUSES = ("DUPE_REVIEW", "TRIBUTE_REVIEW", "QUARANTINED")

#: `_identity_problem`'s answers. Constants so the caller can tell "the
#: decoder refused this file" from "the check never finished" and from "this is
#: another recording". Only the first may be excused in QUARANTINE/corrupted.
_UNDECODABLE = "the file could not be decoded, so nothing proves it is the held recording"
_UNCHECKED = (
    "the file check did not finish (a timeout or a machine failure), so "
    "nothing proves it is the held recording"
)


def _kept_files(meta_dir: Path) -> set[str]:
    """File names that stay, one per line, as they are on disk.

    utf-8-sig and rstrip: a byte-order mark hid the first name and a trailing
    space any other, and a name that does not match is deleted after the hold.
    """
    path = meta_dir / KEEP_FILENAME
    if not path.is_file():
        return set()
    return {line.rstrip() for line in path.read_text(encoding="utf-8-sig").splitlines()}


def _expired(root: Path, cutoff: float) -> list[Path]:
    """Audio under *root* that came to rest before *cutoff*.

    ctime, because a move keeps mtime and sets ctime, so it dates the arrival
    in the hold. Anything else that touches a file only lengthens its hold.
    """
    return sorted(
        p
        for p in root.rglob("*")
        if p.suffix.lower() in AUDIO_EXTENSIONS and p.is_file() and p.stat().st_ctime < cutoff
    )


def keeper_in_library(conn, held_hash: str | None) -> bool:
    """True when this audio, or the copy kept over it, is still in the library.

    By audio, not path: `duplicates` keeps the path a keeper had when its group
    was decided, and Canonicalize and Finalize have moved it since. The file is
    looked for as well: Audit only reports a row whose file has gone, so a
    CATALOGUED row alone does not prove a copy survives (CodeRabbit, #286).
    """
    rows = conn.execute(
        """
        SELECT file_path, audio_hash FROM archive
         WHERE status = 'CATALOGUED'
           AND audio_hash IN (
               SELECT ?
               UNION
               SELECT keeper.audio_hash
                 FROM duplicates loser
                 JOIN duplicates keeper
                   ON keeper.group_id = loser.group_id AND keeper.status = 'keep'
                WHERE loser.audio_hash = ?
           )
        """,
        (held_hash, held_hash),
    ).fetchall()
    # A row and a file are not a recording. The keeper's path can be refilled
    # by another file after a rename, and the row still carries the keeper's
    # hash; believing it deleted the last copy of the held song (audit
    # 2026-12-01, H2). The file is asked for its audio, and a file that cannot
    # be decoded proves nothing.
    for row in rows:
        path = Path(row["file_path"])
        if not path.is_file():
            continue
        try:
            if audio_hash(path, strict=True) == row["audio_hash"]:
                return True
        except Exception:  # noqa: BLE001 -- undecodable: not proof of a keeper
            continue
    # A keeper whose row is marked `audio_hash_is_arrival` -- downmixed or
    # transcoded in place -- is deliberately not counted: its file no longer
    # holds the arrival audio, so the held copy is that audio's last copy and
    # stays (Grey, 2026-12-04).
    return False


def _another_row_holds_it(conn, row) -> bool | None:
    """Does another row's FILE still decode to this audio?

    True when one does. False when a candidate was seen and none decoded to it:
    a GHOST row, or a row whose file now holds another recording, is a
    confirmed absence. None when a candidate exists but could not be decoded,
    so nothing proves either way -- a decode failure is not a mismatch, and
    deleting on it could deny audio that still survives (CodeRabbit, #359).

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
    for other in conn.execute(
        "SELECT file_path FROM archive WHERE audio_hash = ? AND id != ?",
        (held, row["id"]),
    ).fetchall():
        path = Path(other["file_path"])
        if not path.is_file():
            continue
        try:
            if audio_hash(path, strict=True) == held:
                return True
        except Exception:  # noqa: BLE001 -- undecodable proves nothing
            uncertain = True
            continue
    return None if uncertain else False


def _identity_problem(row) -> str:
    """Why the file at this row's path is not the recording the row records.

    "" when it is. Grey, 2026-12-04: a file that cannot be decoded is refused
    too -- nothing is deleted on a hash nobody could check -- except in
    QUARANTINE/corrupted, whose files are there for exactly that reason. The
    caller decides that, because it knows which folder the file came from.

    A timeout, a missing ffmpeg or an I/O error is `_UNCHECKED`, never
    `_UNDECODABLE`: the check did not finish, so it says nothing about the
    file, and the caller keeps it for a later run (CodeRabbit, #360).
    """
    path = Path(row["file_path"])
    if not path.is_file():
        return "the file is not there"
    try:
        current = audio_hash(path, strict=True)
    except HasherTimeout:
        return _UNCHECKED
    except Exception as exc:  # noqa: BLE001 -- a failed check is not a verdict
        from .sentinel import _is_environmental

        if _is_environmental(str(exc)):
            return _UNCHECKED
        return _UNDECODABLE
    if current != row["audio_hash"]:
        return "the file at that path is now a different recording"
    return ""


class HoldExpiryStage(BaseStage):
    """Delete audio held in REVIEW and QUARANTINE past HOLD_DAYS."""

    NAME = "hold-expiry"

    def validate(self, ctx: RunContext) -> None:
        """Nothing to check: a folder that is absent simply holds nothing."""

    def dry_run(self, ctx: RunContext) -> StageResult:
        return self._process(ctx, dry_run=True)

    def run(self, ctx: RunContext) -> StageResult:
        return self._process(ctx, dry_run=False)

    def verify_effect(self, ctx: RunContext, result: StageResult) -> list[str]:
        """A file logged as deleted must really be gone."""
        rows = ctx.conn.execute(
            "SELECT file_path FROM events WHERE event_type = 'HOLD_EXPIRED' AND run_id = ?",
            (ctx.run_id,),
        ).fetchall()
        alive = [Path(r["file_path"]).name for r in rows if Path(r["file_path"]).exists()]
        if alive:
            return [f"{len(alive)} file(s) logged as deleted are on disk: {', '.join(alive[:3])}"]
        return []

    def _refusal(
        self, ctx: RunContext, row, kept: set[tuple[str, str]], *, damaged: bool = False
    ) -> str:
        """Why this held file must stay, or "" when it may go.

        `damaged` is QUARANTINE/corrupted. A file a decoder RAN and refused
        is that folder's normal content -- CorruptStage moved it there
        because its decode failed -- so it expires. A check that did not
        finish (`_UNCHECKED`) and a file that decodes to an audio the row
        does not record are both still refused.
        """
        if row is None or row["status"] not in _HELD_STATUSES:
            return "no held record points at it"
        problem = _identity_problem(row)
        if problem:
            if damaged and problem == _UNDECODABLE:
                return ""
            return problem
        if row["status"] == "DUPE_REVIEW" and not keeper_in_library(ctx.conn, row["audio_hash"]):
            return "the copy kept over it has left the library"
        if row["status"] == "TRIBUTE_REVIEW" and _song_key(row["artist"], row["title"]) in kept:
            return "it is on tribute_keep.tsv"
        return ""

    def _delete(self, ctx: RunContext, ledger, row, path: Path, deny: bool) -> str:
        """delete the file and its row; return "" or why it was kept.

        Records first, then the file, then commit, as DenyListStage moves: a
        delete cannot be rolled back and a DB write can (CodeRabbit, #286). A
        crash before the commit leaves a row whose file is gone, which Ghost finds.

        A candidate survivor that cannot be decoded defers the delete: denying
        audio that may still exist would refuse the survivor's next rebuild,
        and deleting the held copy would leave nobody holding it (CodeRabbit,
        #359).
        """
        reason = f"held {HOLD_DAYS} days after {row['status']}"
        h = row["audio_hash"]
        if deny and h:
            # Audio another FILE still holds is not denied: that would refuse
            # the survivor. A row is not a file (audit 2026-12-01, M2).
            holds = _another_row_holds_it(ctx.conn, row)
            if holds is None:
                return (
                    "another row records this audio but its file could not be "
                    "decoded, so nothing proves a copy survives"
                )
            if not holds:
                deny_hash(ledger, h, reason, str(path))
        try:
            ctx.log_event("HOLD_EXPIRED", file_path=str(path), stage=self.NAME, note=reason)
            ctx.conn.execute("DELETE FROM archive_tier_hashes WHERE path = ?", (str(path),))
            ctx.conn.execute("DELETE FROM archive WHERE id = ?", (row["id"],))
            path.unlink()
        except (OSError, sqlite3.Error):
            ledger.rollback()
            ctx.conn.rollback()
            raise
        ledger.commit()
        ctx.conn.commit()
        return ""

    def _process(self, ctx: RunContext, dry_run: bool) -> StageResult:
        result = self._make_result(dry_run=dry_run)
        cfg = ctx.config
        corrupted = cfg.quarantine / "corrupted"
        roots = (
            cfg.dupes_review_dir,
            cfg.tribute_review_dir,
            cfg.quarantine / "denied",
            corrupted,
        )
        cutoff = time.time() - HOLD_DAYS * 86400
        expired = [(p, root) for root in roots if root.is_dir() for p in _expired(root, cutoff)]
        if not expired:
            result.notes.append(f"nothing held past {HOLD_DAYS} days")
            ctx.record_stage(result)
            return result

        kept = _kept_songs(cfg.meta_dir)
        kept_files = _kept_files(cfg.meta_dir)
        # Not in a preview: opening the ledger can create it (CodeRabbit, #286).
        ledger = None if dry_run else open_hash_index(cfg.hash_index_path)
        if ledger is not None:
            ensure_deny_list(ledger)
        try:
            for path, root in expired:
                result.files_processed += 1
                row = ctx.conn.execute(
                    "SELECT id, status, artist, title, audio_hash, file_path FROM archive WHERE file_path = ?",
                    (str(path),),
                ).fetchone()
                why = (
                    f"it is on {KEEP_FILENAME}"
                    if path.name in kept_files
                    else self._refusal(ctx, row, kept, damaged=root == corrupted)
                )
                if why:
                    result.files_skipped += 1
                    result.notes.append(f"kept past the hold: {path.name} -- {why}")
                    continue
                result.files_changed += 1
                if ledger is None:
                    # The preview asks the same survivor question the run does,
                    # so it does not promise a delete the run will defer. It
                    # opens no ledger and writes nothing (CodeRabbit, #359).
                    holds = (
                        _another_row_holds_it(ctx.conn, row)
                        if root != corrupted and row["audio_hash"]
                        else False
                    )
                    if holds is None:
                        result.files_changed -= 1
                        result.files_skipped += 1
                        result.notes.append(
                            f"[DRY] would keep {path.name} -- another row records "
                            f"this audio but its file could not be decoded"
                        )
                        continue
                    result.notes.append(f"[DRY] would delete {path.name}")
                    continue
                try:
                    # A damaged file is not denied: its replacement is wanted.
                    deferred = self._delete(ctx, ledger, row, path, deny=root != corrupted)
                except OSError as exc:
                    result.success = False
                    result.files_changed -= 1
                    result.files_errored += 1
                    result.errors.append(f"could not delete {path}: {exc}")
                    continue
                if deferred:
                    # The delete was deferred because a possible survivor could
                    # not be checked. It did not happen, and a run that left a
                    # file must not report success (CodeRabbit, #359).
                    result.success = False
                    result.files_changed -= 1
                    result.files_errored += 1
                    result.errors.append(f"kept past the hold: {path.name} -- {deferred}")
                    continue
                _remove_emptied_dirs(path.parent, root)
                logger.info("[hold-expiry] deleted %s", path)
                result.notes.append(f"deleted {path.name}")
        finally:
            if ledger is not None:
                ledger.close()

        ctx.record_stage(result)
        return result
