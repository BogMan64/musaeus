#!/usr/bin/env python3
"""
MUSAEUS — Deny List Stage

Refuses re-ingest of audio that was deliberately removed.

Why this exists
---------------
Removing a file does not stop it coming back. Established 2026-08-24 by
tracing every consumer of the finalized-hash ledger: a ledger hit is only
acted on when a **live file** backs it, because `CrossDupeStage` verifies
the path exists before believing it — which is the fix for the section
4.17 cascade and must stay. So a purged knock-off dropped back into the
INBOX is ingested exactly as if it had never been seen.

That surprised the owner, and reasonably: 96 ledger entries name removed
content, and keeping them reads like protection. It isn't. This stage is
the mechanism that actually was missing.

What it matches
---------------
`audio_hash` — the PCM hash — so a match survives re-tagging and container
rewriting, the same property that makes it the stable identity everywhere
else in the project.

**It does not catch a different rip or a different master of the same
song.** Those are different audio and hash differently. This is a "do not
re-add THIS recording" list, not a "never acquire this song" list. Saying
so plainly matters: the failure mode of a deny-list is someone trusting it
for a guarantee it never offered, then concluding it is broken when a
different rip of the same track arrives.

What it does on a match
-----------------------
Quarantines and reports. It never deletes: a deny-list acting on a false
positive would destroy the only copy of something the owner had chosen to
re-add on purpose, and there is no way to tell those two cases apart from
inside the pipeline. Quarantine is reversible; deletion is not. HoldExpiryStage
deletes it 30 days later (Grey, 2026-11-05): that is the window to undo.
"""

from __future__ import annotations

import logging
import shutil
import sqlite3
from pathlib import Path

from ..context import RunContext, StageResult
from ..db import ADVISORY_REASONS, ensure_deny_list, lookup_denied_hash, open_hash_index
from ..hasher import audio_hash_safe
from .base import BaseStage
from .organize import unique_path

logger = logging.getLogger(__name__)


# Reasons that are NOT evidence of an owner decision, and so must never
# quarantine on their own.
#
# The 82 entries reading "removed from the library by owner decision" were
# all written in the SAME SECOND -- 2026-08-24 18:25:31 -- by a bulk
# backfill seeded from "ledger entries with no live file". A file can be
# absent for reasons that are not a decision: the corroborating case is
# The Communards, whose sibling track in the same batch is GHOST carrying
# the pipeline's own note "file absent from the vault after an interrupted
# run". Cross-referenced against every removal log (DupeGuru, PerfectTunes,
# KnockOffs, Unwanted_Artists, Knockoff_Removal_List): 15 of the 82 were
# real removals, 67 were not.
#
# A deny-list entry is permanent and its message asserts the owner's
# intent. Those 67 asserted an intent the data could not support and
# silently refused genuine records. Re-labelled on Grey's instruction
# 2026-08-31; kept on the list, because the observation is still true and
# worth surfacing, but downgraded to advisory. The tuple itself lives in
# `db` beside `deny_hash`, so a real deletion can promote an advisory entry
# to a binding one (CodeRabbit, #368).
def _is_advisory(reason: str | None) -> bool:
    return (reason or "").strip() in ADVISORY_REASONS


def _adopt_unclaimed_copy(ctx: RunContext, src: Path, quarantine_dir: Path) -> bool:
    """Finish the quarantining a kill cut in half (audit L3).

    The row is written before the move, so a death between the two rolls the
    write back and leaves the file under its quarantine name with no row
    naming it. If the recorded source is gone and an unclaimed file in the
    quarantine directory carries the recording's identity, point the row at
    that file and mark it held, so HoldExpiry can still see it.
    """
    if src.exists() or not quarantine_dir.is_dir():
        return False
    row = ctx.conn.execute(
        "SELECT id, audio_hash FROM archive WHERE file_path = ?", (str(src),)
    ).fetchone()
    if row is None or not row["audio_hash"]:
        return False
    for candidate in sorted(quarantine_dir.iterdir()):
        if not candidate.is_file():
            continue
        if ctx.conn.execute(
            "SELECT 1 FROM archive WHERE file_path = ? AND id != ?",
            (str(candidate), row["id"]),
        ).fetchone():
            continue
        digest, _error = audio_hash_safe(candidate)
        if digest is None or digest != row["audio_hash"]:
            continue
        ctx.conn.execute(
            "UPDATE archive SET status='QUARANTINED', file_path=?, finalized_at=NULL WHERE id = ?",
            (str(candidate), row["id"]),
        )
        ctx.conn.commit()
        return True
    return False


_COMMIT_EVERY = 25


class DenyListStage(BaseStage):
    """Quarantine freshly hashed files whose audio was deliberately removed."""

    NAME = "deny-list"

    #: True when the deny list could not be read, so no arrival's refusal was
    #: checked. The runner stops after a failed check: Scholar would otherwise
    #: catalogue an arrival the list might refuse, and a later DenyList run
    #: only looks at HASHED rows (CodeRabbit, #368).
    check_failed = False

    @classmethod
    def plan_actions(cls, conn, cfg) -> tuple[list[dict[str, str]], str]:
        """List already-hashed arrivals that the current deny list would hold."""
        rows = conn.execute(
            "SELECT file_path, audio_hash FROM archive WHERE status='HASHED' "
            "AND audio_hash IS NOT NULL AND trim(audio_hash) != ''"
        ).fetchall()
        if not cfg.hash_index_path.exists():
            return [], "no hash index; newly ingested files need hashing before this can decide"
        # SQLite may need to create WAL sidecars even for mode=ro. A
        # checkpointed index on a read-only mount has no sidecars and cannot
        # be opened that way; immutable reads that stable file without writes.
        # Never ignore a live WAL: doing so would miss fresh deny decisions.
        wal = Path(str(cfg.hash_index_path) + "-wal")
        stable_file = cfg.hash_index_path.stat()
        immutable = not wal.exists()
        suffix = "?mode=ro&immutable=1" if immutable else "?mode=ro"
        index = sqlite3.connect(f"file:{cfg.hash_index_path}{suffix}", uri=True)
        index.row_factory = sqlite3.Row
        try:
            if not index.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='denied_hashes'"
            ).fetchone():
                return [], "no deny-list table; newly ingested files need hashing first"
            reserved: set[Path] = set()
            actions: list[dict[str, str]] = []
            # A catalogue row at the destination stops the real move (unique
            # file_path): shown as blocked (Codex review of #230, round 3).
            owned = {r[0] for r in conn.execute("SELECT file_path FROM archive")}
            for row in rows:
                entry = lookup_denied_hash(index, row["audio_hash"])
                if entry is None or _is_advisory(entry["reason"]):
                    continue
                source = Path(row["file_path"])
                if not source.exists():
                    continue
                candidate = cfg.quarantine / "denied" / source.name
                target = unique_path(candidate, exists=lambda p: p.exists() or p in reserved)
                reserved.add(target)
                actions.append(
                    {
                        "action": "blocked" if str(target) in owned else "quarantine",
                        "source": str(source),
                        "destination": str(target),
                        "reason": entry["reason"],
                    }
                )
        finally:
            index.close()
        if immutable:
            after = cfg.hash_index_path.stat()
            if (after.st_size, after.st_mtime_ns) != (
                stable_file.st_size,
                stable_file.st_mtime_ns,
            ) or wal.exists():
                raise RuntimeError("deny-list index changed during preview; retry")
        return actions, (
            f"{len(actions)} currently hashed arrival(s) on deny list; "
            "unhashed arrivals cannot be decided yet"
        )

    def validate(self, ctx: RunContext) -> None:
        if not ctx.config.hash_index_path.exists():
            logger.info("[deny-list] no hash index yet — nothing to check against")
            return
        try:
            conn = open_hash_index(ctx.config.hash_index_path)
            ensure_deny_list(conn)
        except (OSError, sqlite3.Error):
            # Recorded so the runner can stop after this stage: nothing has
            # been checked, and a failed check is not "nothing to refuse".
            self.check_failed = True
            raise
        try:
            n = conn.execute("SELECT COUNT(*) FROM denied_hashes").fetchone()[0]
        finally:
            conn.close()
        logger.info("[deny-list] %d denied recording(s) on the list", n)

    def _candidates(self, ctx: RunContext) -> list[dict]:
        # Anything hashed but not yet catalogued. Sentinel sets HASHED; a row
        # that already reached CATALOGUED is the owner's library and is not
        # this stage's business -- retroactively quarantining held music
        # because of a list entry would be a far worse failure than a
        # re-ingest slipping through.
        rows = ctx.conn.execute(
            "SELECT file_path, audio_hash, artist, title FROM archive "
            "WHERE status = 'HASHED' AND audio_hash IS NOT NULL AND trim(audio_hash) != ''"
        ).fetchall()
        return [dict(r) for r in rows]

    def _process(self, ctx: RunContext, dry_run: bool) -> StageResult:
        result = self._make_result(dry_run=dry_run)

        if not ctx.config.hash_index_path.exists():
            result.notes.append("no hash index — nothing to check against")
            ctx.record_stage(result)
            return result

        rows = self._candidates(ctx)
        result.notes.append(f"newly hashed files to check: {len(rows)}")
        if not rows:
            ctx.record_stage(result)
            return result

        try:
            conn = open_hash_index(ctx.config.hash_index_path)
            ensure_deny_list(conn)
        except (OSError, sqlite3.Error):
            # The refusal check did not run, which is not the same as "nothing
            # to refuse": Scholar would catalogue an arrival the repaired list
            # might hold, and a later run only looks at HASHED rows
            # (CodeRabbit, #368).
            self.check_failed = True
            raise
        quarantine_dir = ctx.config.quarantine / "denied"

        blocked = 0
        advisory = 0
        # Names the archive already owns, so a quarantine target can never be
        # chosen over an existing row's path (audit L3).
        claimed = {r[0] for r in ctx.conn.execute("SELECT file_path FROM archive")}
        try:
            for row in rows:
                result.files_processed += 1
                try:
                    entry = lookup_denied_hash(conn, row["audio_hash"])
                except (OSError, sqlite3.Error):
                    # The lookup did not run, which is not "not on the list":
                    # Scholar would catalogue an arrival the list may hold,
                    # and a later run only looks at HASHED rows
                    # (CodeRabbit, #369).
                    self.check_failed = True
                    raise
                if entry is None:
                    continue

                src = Path(row["file_path"])
                # This stage runs before Scholar, so artist/title are still
                # empty on a freshly ingested row -- the filename is the only
                # thing that identifies it to a human at this point. Verified
                # on a live run 2026-08-24, which logged "refusing ? — ...".
                artist, title = row.get("artist"), row.get("title")
                label = f"{artist} — {title}" if artist and title else src.name

                if _is_advisory(entry["reason"]):
                    # Report and let it through. Quarantining on this reason
                    # is what put a genuine 1986 record in QUARANTINE/denied
                    # with a message claiming the owner had chosen it.
                    logger.info(
                        "[deny-list] noting %s (%s) — advisory, not blocked",
                        label,
                        entry["reason"],
                    )
                    advisory += 1
                    result.notes.append(f"  [advisory] previously absent: {label}")
                    continue

                logger.info(
                    "[deny-list] refusing %s (removed previously: %s)", label, entry["reason"]
                )
                blocked += 1
                result.files_changed += 1

                if dry_run:
                    result.notes.append(f"  [DRY] would quarantine {label}")
                    continue

                if _adopt_unclaimed_copy(ctx, src, quarantine_dir):
                    result.notes.append(f"  repaired: {src.name} adopted from quarantine")
                    continue

                if not src.exists():
                    # Never write a QUARANTINED row for a source that is gone:
                    # that row names a file nothing ever created (audit L3).
                    result.files_errored += 1
                    result.errors.append(
                        f"{src.name}: recorded file is gone; nothing to quarantine"
                    )
                    continue

                target = unique_path(
                    quarantine_dir / src.name,
                    exists=lambda p: p.exists() or str(p) in claimed,
                )

                # Row first, then the move, then commit. A move cannot be
                # rolled back and a DB write can, so this ordering leaves
                # neither half applied on failure. Written the other way
                # round originally -- the same mistake that, in a script the
                # same week, left 86 files relocated with the database rolled
                # back behind them. See scope §4.25.
                # finalized_at is cleared, not just status. It means "this
                # row is filed in ALAC-Library"; once the file is in
                # quarantine that is no longer true, and a marker left
                # behind is a lie the next stage reads as fact. Audit
                # checks exactly this pair -- finalized_at set, file not
                # under ALAC-Library -- and reported 5 such rows on
                # 2026-08-26: files finalized in an earlier batch, then
                # re-ingested, denied, and quarantined here while keeping
                # the old marker. Every batch that denies a
                # previously-finalized file added one more, permanently,
                # and a permanently failing audit is what hides the next
                # real one.
                try:
                    ctx.conn.execute(
                        "UPDATE archive SET status='QUARANTINED', file_path=?, "
                        "finalized_at=NULL WHERE file_path=?",
                        (str(target), str(src)),
                    )
                except sqlite3.IntegrityError as exc:
                    # One row's collision, not a stage that fails on every batch.
                    ctx.conn.rollback()
                    result.files_errored += 1
                    result.errors.append(f"{src.name}: {exc}")
                    continue
                try:
                    quarantine_dir.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src), str(target))
                except OSError as exc:
                    ctx.conn.rollback()
                    result.files_errored += 1
                    result.errors.append(f"{src.name}: {exc}")
                    continue

                ctx.log_event(
                    "DENIED_REINGEST",
                    file_path=str(target),
                    old_value=str(src),
                    new_value=entry["reason"],
                    stage=self.NAME,
                    note=f"previously removed as {entry['source_path'] or 'unknown'}",
                )

                # Per row, not per batch: rollback() above discards
                # everything uncommitted, so a batched commit would undo
                # earlier rows whose files had already moved.
                ctx.conn.commit()
        finally:
            conn.close()

        if not dry_run:
            ctx.conn.commit()

        verb = "would refuse" if dry_run else "refused"
        result.notes.append(f"{verb}: {blocked}")
        if advisory:
            result.notes.append(f"noted but allowed through (advisory reason): {advisory}")
        if blocked:
            result.notes.append("quarantined, not deleted — reversible if any was wanted")
        ctx.record_stage(result)
        return result

    def verify_effect(self, ctx: RunContext, result: StageResult) -> list[str]:
        """No catalogued track may carry a denied hash.

        Asserted against the library rather than by re-reading what this
        stage wrote, so a stage that quarantined nothing cannot satisfy it.
        """
        problems: list[str] = []
        if not ctx.config.hash_index_path.exists():
            return problems

        conn = open_hash_index(ctx.config.hash_index_path)
        try:
            ensure_deny_list(conn)
            # BINDING entries only. run() has honoured _is_advisory since
            # 2026-08-31 -- the 67 entries a bulk backfill wrote in a single
            # second from "ledger rows with no live file", which asserted an
            # owner decision the data could not support and silently refused
            # genuine records like the Communards' 1986 "Don't Leave Me This
            # Way". They stay listed because the observation is still true,
            # and are reported, never acted on.
            #
            # This check did not learn that, so it was stricter than the
            # policy it verifies: on 2026-09-05 it reported 12 catalogued
            # tracks as leaked denied audio, and every one of them carried
            # an advisory reason and had been legitimately re-ingested. A
            # verification that contradicts its own stage teaches you to
            # ignore the verification.
            denied = {
                r["audio_hash"]
                for r in conn.execute("SELECT audio_hash, reason FROM denied_hashes")
                if not _is_advisory(r["reason"])
            }
        finally:
            conn.close()
        if not denied:
            return problems

        live = ctx.conn.execute(
            "SELECT file_path, audio_hash FROM archive WHERE status='CATALOGUED' "
            "AND audio_hash IS NOT NULL"
        ).fetchall()
        leaked = [r["file_path"] for r in live if r["audio_hash"] in denied]
        if leaked:
            problems.append(
                f"{len(leaked)} catalogued track(s) carry a denied audio hash: "
                + ", ".join(Path(p).name for p in leaked[:3])
            )
        return problems

    def dry_run(self, ctx: RunContext) -> StageResult:
        return self._process(ctx, dry_run=True)

    def run(self, ctx: RunContext) -> StageResult:
        return self._process(ctx, dry_run=False)
