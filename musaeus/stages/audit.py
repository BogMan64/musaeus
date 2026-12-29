#!/usr/bin/env python3
"""
MUSAEUS — Audit Stage (Act 3)

The last check of Act 3. It was written as the gate before a batch's
musaeus.db was snapshotted and wiped (task 8); the catalogue has not been
wiped since 2026-09-30 and cannot be rebuilt, so it is now only the check.
Report-only: never mutates the archive table, never moves or deletes a file. Its only job is to answer one question honestly:
"does ALAC-Library on disk actually contain what the DB thinks it
finalized?" -- the same physical-presence-over-DB-trust principle
Finalize is built on, applied one more time as an explicit checkpoint
rather than assumed.

Two directions are checked, matching the gap identified in ORPHEUS's
own orpheus_ghost_sweep.py (which only checks one direction -- confirmed
via investigation, not assumed):

  1. DB-says-finalized -> does the file actually exist on disk, at the
     path the DB claims, inside ALAC-Library? (This is GhostStage's
     check, but scoped specifically to rows this batch finalized, since
     that's the population Finalize just claimed to have moved.)

  2. Disk-has-a-file-in-ALAC-Library -> does the archive table actually
     have a matching finalized row for it? A file could land in
     ALAC-Library outside Finalize entirely (a manual copy, a partially
     applied fix, a stray leftover from testing) and nothing would
     otherwise notice. This is the direction ORPHEUS's ghost sweep does
     NOT do.

  3. A third, MUSAEUS-specific check not present in ORPHEUS at all:
     every finalized row's audio_hash must actually be present in the
     persistent cross-batch hash index. Finalize writes this in the
     same run, but if that write were ever silently lost (e.g. a crash
     between the archive UPDATE and the hash_conn.commit()), CrossDupe
     in a future batch would have no way to know this file already
     exists -- Audit is the checkpoint that would catch that gap before
     the DB carrying the only other record of it is wiped.

Directories deliberately excluded from the disk-side scan:
  _history/    -- DB snapshots + the hash index database itself, not
                  audio content
  Trash/files/  -- the user's system trash, where a resolved-duplicate
                  loser goes (2026-12-08). It is a legitimate final home
                  for a DUPE_REVIEW row, not a MUSAEUS review queue.

Exit contract: result.success is False if ANY mismatch is found in any
of the three checks above. The caller (the eventual db-snapshot-and-wipe
command, task 8) is expected to refuse to wipe when this stage reports
failure, and leave the DB alone so the mismatch can still be
investigated.
"""

from __future__ import annotations

import logging
from pathlib import Path

from .. import trash
from ..config import AUDIO_EXTENSIONS
from ..context import RunContext, StageResult
from ..db import open_hash_index
from .base import BaseStage

logger = logging.getLogger(__name__)

_EXCLUDED_SUBDIRS = frozenset(
    {
        "_history",
        # Legacy names; the review queues moved outside Libraries/ 2026-09-20.
        "DUPES_MOVED",
        "TRIBUTE_REMOVED",
        # Pre-move names, kept so historical trees still exclude correctly.
        "DUPES_MOVED_FOR_REVIEW",
        "TRIBUTE_REMOVED_FOR_REVIEW",
    }
)


#: Statuses that are no longer live library members. `finalized_at` is history
#: and is never cleared when a row moves on, so the audit asks the status.
_TERMINAL = ("DELETED", "QUARANTINED", "TRIBUTE_REVIEW")
#: Terminal, plus GHOST -- a row whose file the disk no longer has. A ghost is
#: left out of the file checks (a file gone for ever would fail every night,
#: the crying-wolf failure recorded below) but it is counted and named, never
#: dropped in silence (M24, audit 2026-12-01).
_NOT_CHECKED = (*_TERMINAL, "GHOST")


def _status_list(statuses: tuple[str, ...]) -> str:
    """A SQL IN list from code constants (never from input)."""
    return "(" + ", ".join(f"'{s}'" for s in statuses) + ")"


def _population(ctx: RunContext) -> tuple[int, list[str]]:
    """How many rows this run checks, and the ghosted ones it leaves out."""
    checked = ctx.conn.execute(
        "SELECT COUNT(*) FROM archive WHERE finalized_at IS NOT NULL"
        f"   AND status NOT IN {_status_list(_NOT_CHECKED)}"
    ).fetchone()[0]
    ghosts = [
        row[0]
        for row in ctx.conn.execute(
            "SELECT file_path FROM archive WHERE finalized_at IS NOT NULL"
            "   AND status = 'GHOST' ORDER BY file_path"
        )
    ]
    return int(checked), ghosts


def _scan_alac_library_files(alac_library: Path) -> set[Path]:
    """Every real audio file physically present in ALAC-Library, excluding
    the special-purpose subdirectories that aren't normal archive content."""
    if not alac_library.exists():
        return set()
    found: set[Path] = set()
    for p in alac_library.rglob("*"):
        if not p.is_file():
            continue
        if p.suffix.lower() not in AUDIO_EXTENSIONS:
            continue
        try:
            rel_parts = p.relative_to(alac_library).parts
        except ValueError:
            continue
        if rel_parts and rel_parts[0] in _EXCLUDED_SUBDIRS:
            continue
        found.add(p.resolve())
    return found


def _is_within(path: Path, root: Path) -> bool:
    """True when *path* is *root* or lives under it. Both must be resolved."""
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


class AuditStage(BaseStage):
    """
    Audit — physical-presence verification. Report-only, gates the
    DB-snapshot-and-wipe step. Never mutates anything.
    """

    @classmethod
    def plan_candidates(cls, conn, cfg) -> tuple[int, str]:
        """Rows this stage would act on. Read-only; see planner.py."""
        n = conn.execute("SELECT COUNT(*) FROM archive WHERE finalized_at IS NOT NULL").fetchone()[
            0
        ]
        return int(n), "finalized rows to verify on disk"

    NAME = "audit"
    # Report-only: audit READS the library and reports; it never writes a
    # row or a file. A verification hook on a verifier would only ask
    # whether the report was written.
    CLAIMS_EFFECT = False

    def validate(self, ctx: RunContext) -> None:
        count = ctx.conn.execute(
            "SELECT COUNT(*) FROM archive WHERE finalized_at IS NOT NULL"
        ).fetchone()[0]
        logger.info("[audit] %d finalized row(s) to verify", count)

    def _run_checks(self, ctx: RunContext) -> tuple[list[str], list[str]]:
        """Returns (ok_notes, problem_notes)."""
        ok: list[str] = []
        problems: list[str] = []

        # finalized_at is a HISTORICAL fact: it records that a row was once
        # finalized, and it is never cleared when the row moves on. So it
        # cannot on its own mean "this row claims to be a live library
        # member". A quarantined file and a deleted one both keep it.
        #
        # Checked 2026-09-05 against the live library: every one of the 7
        # rows flagged as "finalized but outside a final root" was
        # QUARANTINED, sitting correctly in QUARANTINE/corrupted after
        # CorruptStage moved it -- the row described reality accurately and
        # the audit called it a problem. Two more, DELETED by hand, were
        # flagged as "finalized but missing on disk" for the same reason.
        #
        # Terminal statuses are excluded here rather than by clearing
        # finalized_at on deletion: the history is worth keeping, and a
        # status is the right place to ask "is this row live?".
        finalized_rows = ctx.conn.execute(
            "SELECT id, file_path, audio_hash FROM archive "
            " WHERE finalized_at IS NOT NULL"
            f"   AND status NOT IN {_status_list(_NOT_CHECKED)}"
        ).fetchall()

        # ── Check 1: DB says finalized -> file must exist, under a FINAL root
        #
        # There are two final homes, not one. The 2026-08-31 vocabulary made
        # ALAC_Archive the MASTERS tier -- "Masters are never physically
        # altered after finalize" -- while ALAC-Library holds the current
        # batch. Checking only ALAC-Library reported every master as a
        # problem: 10,423 of this run's 10,428 audit failures were finalized
        # masters sitting exactly where the design says they belong, and the
        # 5 real ones were buried under them.
        #
        # (Organize now tidies the archive too: since 2026-09-25 the row points
        # at its master, so a genre correction must be able to refile it.) A gate
        # that fails 10,423 times for correct state is the crying-wolf half
        # of SOP 4.27, and it blocks the DB-wipe workflow it exists to guard.
        # The system trash is a legitimate final home too: a resolved
        # duplicate's losing copy goes there (Grey, 2026-12-08), and its row
        # keeps pointing at it until the person empties the trash. Listed
        # explicitly so it follows if the XDG location changes.
        # Not ALAC_Library. It holds the Lossless edition -- copies no row
        # may point at (Grey, 2026-09-25). A row there is the retired
        # bake's drift, a copy posing as a master, and it must fail here.
        final_roots = [
            r.resolve()
            for r in (
                *ctx.config.archive_roots,
                trash.files_dir(),
                # A vault file goes to a trash on the vault's disk: the row
                # points there, so that trash is a final home too.
                *(trash.files_dir_for(root) for root in ctx.config.archive_roots),
                # Holds from before 2026-12-06 still on disk: their rows are
                # legitimately placed until those trees are emptied.
                ctx.config.legacy_dupes_review_dir,
                ctx.config.tribute_review_dir,
            )
            if r.exists()
        ]
        db_side_paths: set[Path] = set()

        for row in finalized_rows:
            db_path = Path(row["file_path"])
            db_side_paths.add(db_path.resolve() if db_path.exists() else db_path)

            if not db_path.exists():
                problems.append(f"DB says finalized but file missing on disk: {row['file_path']}")
                continue

            if final_roots:
                resolved = db_path.resolve()
                # Any device's trash, not only the archive's: a loser from a
                # file on another disk went to a trash on that disk.
                if not any(
                    _is_within(resolved, root) for root in final_roots
                ) and not trash.is_trashed(db_path):
                    problems.append(
                        f"DB says finalized but file is under no final root "
                        f"(not ALAC-Archival, not the trash): {row['file_path']}"
                    )

        if finalized_rows and not any(
            "missing on disk" in p or "no final root" in p for p in problems
        ):
            ok.append(f"all {len(finalized_rows)} finalized row(s) verified present on disk")

        # ── Check 2: a file in either final tier -> DB must know about it
        #
        # Both tiers since 2026-09-25: finalize files MASTERS into ALAC-Archival
        # and the row points there. Scanning ALAC-Library alone left an
        # orphaned master invisible to the gate that guards the DB wipe.
        # Both masters folders when a second one is configured (Grey,
        # 2026-12-26): the locked archive and the new finalize target.
        disk_files: set[Path] = set()
        for masters_root in ctx.config.archive_roots:
            disk_files |= _scan_alac_library_files(masters_root)
        orphans = disk_files - db_side_paths
        for orphan in sorted(orphans):
            problems.append(
                f"file present in ALAC-Archival with no matching finalized row: {orphan}"
            )

        if disk_files and not orphans:
            ok.append(
                f"all {len(disk_files)} file(s) in the library tiers have a matching finalized row"
            )

        # ── Check 2b: the edition folders hold recorded copies, nothing else
        #
        # Edition copies have no row by design; the edition ledger is what
        # knows them. A file there that the ledger does not know is not a
        # copy MUSAEUS made -- reported, never guessed at. Lossless since
        # 2026-09-27; car and iPhone since 2026-09-28.
        from ..edition_build import KINDS
        from ..edition_ledger import recorded_outputs

        for kind in KINDS.values():  # which folder is each edition's: Kind.root_attr
            label, edition = kind.label, kind.name
            root = getattr(ctx.config, kind.root_attr, None)
            if root is None:
                continue
            edition_files = _scan_alac_library_files(Path(root))
            if not edition_files:
                continue
            recorded = {Path(p).resolve() for p in (recorded_outputs(ctx.config, edition) or ())}
            strays = sorted(edition_files - recorded)
            for stray in strays:
                problems.append(
                    f"file in the {label} edition ({Path(root).name}) with no record of "
                    f"being a copy: {stray}"
                )
            if not strays:
                ok.append(
                    f"all {len(edition_files)} file(s) in the {label} edition are recorded copies"
                )

        # ── Check 3: every finalized row's hash must be in the persistent index
        #
        # Matches on audio_hash alone, not (audio_hash, file_path) -- mirroring
        # db.lookup_finalized_hash(), the actual production cross-batch dedup
        # lookup, which only ever keys on audio_hash. finalized_hashes.file_path
        # is documented (db.py) as "final ALAC-Library path at time of
        # finalize" -- an immutable historical snapshot, not something kept in
        # sync with archive.file_path afterward. A row finalized once and later
        # moved by DupeResolverStage (into the system trash, updating
        # archive.file_path) is expected to no longer match its finalize-time
        # snapshot; audio_hash is the stable identity across any such move
        # (dupe_resolver.py's own stated design), so that's what this check
        # must key on too.
        if finalized_rows:
            hashed_rows = [r for r in finalized_rows if r["audio_hash"]]
            # A finalized row with no hash has no identity for the cross-batch
            # index to look up: a dedup gap, not a silent skip (audit L14).
            for row in finalized_rows:
                if not row["audio_hash"]:
                    problems.append(
                        "finalized row has no audio_hash, so cross-batch dedup "
                        f"cannot see it: {row['file_path']}"
                    )
            # The absent-index alarm must fire even when no row has a hash:
            # that is the vault that most needs it, and the count is the
            # finalized population, not the hashed subset (audit L14).
            if not ctx.config.hash_index_path.exists():
                problems.append(
                    f"{len(finalized_rows)} finalized row(s) exist but no persistent "
                    f"hash index file was ever created -- cross-batch dedup will not "
                    f"see them"
                )
            elif hashed_rows:
                hash_conn = open_hash_index(ctx.config.hash_index_path)
                try:
                    missing_from_index = []
                    for row in hashed_rows:
                        found = hash_conn.execute(
                            "SELECT 1 FROM finalized_hashes WHERE audio_hash = ?",
                            (row["audio_hash"],),
                        ).fetchone()
                        if not found:
                            missing_from_index.append(row["file_path"])
                    # The other direction: entries with no finalized row and
                    # no file are deliberate history (doctor.py, 2026-08-24),
                    # reported but never fatal (audit L13).
                    held = {
                        h
                        for (h,) in ctx.conn.execute(
                            "SELECT DISTINCT audio_hash FROM archive "
                            "WHERE finalized_at IS NOT NULL AND audio_hash IS NOT NULL "
                            "AND trim(audio_hash) != ''"
                        )
                    }
                    unbacked = [
                        r["file_path"]
                        for r in hash_conn.execute(
                            "SELECT file_path, audio_hash FROM finalized_hashes"
                        )
                        if r["audio_hash"] not in held and not Path(r["file_path"]).exists()
                    ]
                finally:
                    hash_conn.close()

                for fp in missing_from_index:
                    problems.append(
                        f"finalized row's hash missing from persistent cross-batch index: {fp}"
                    )
                if not missing_from_index:
                    ok.append(
                        f"all {len(hashed_rows)} finalized row(s) confirmed in the "
                        f"persistent cross-batch hash index"
                    )
                if unbacked:
                    ok.append(
                        f"{len(unbacked)} hash-index entry(ies) name no finalized row "
                        f"and no file on disk (deliberate history, not drift)"
                    )

        return ok, problems

    def _report(self, ctx: RunContext, dry_run: bool) -> StageResult:
        result = self._make_result(dry_run=dry_run)
        ok_notes, problems = self._run_checks(ctx)
        checked, ghosts = _population(ctx)

        result.files_processed = len(ok_notes) + len(problems)
        result.files_changed = len(ok_notes)
        result.files_errored = len(problems)

        for n in ok_notes:
            result.notes.append(f"  OK    {n}")
        for p in problems:
            result.notes.append(f"  FAIL  {p}")
            result.errors.append(p)
            logger.error("[audit] %s", p)

        if ghosts:
            shown = ", ".join(ghosts[:3])
            more = "" if len(ghosts) <= 3 else f" and {len(ghosts) - 3} more"
            result.notes.append(
                f"  NOTE  {len(ghosts)} GHOST row(s) were not checked, because the "
                f"disk no longer has the file: {shown}{more}"
            )

        if problems:
            result.success = False
            result.notes.append(
                f"AUDIT FAILED: {len(problems)} problem(s) found. "
                f"The catalogue and the disk disagree: look at these before the next run."
            )
        else:
            # Not "safe to wipe the DB": the catalogue is never wiped (Grey,
            # 2026-09-30) and cannot be rebuilt from the event log.
            if checked:
                result.notes.append(
                    f"AUDIT PASSED: the {checked} finalized row(s) this run checked "
                    "agree with the disk, and every finalized row's hash is in "
                    "the hash index."
                )
            else:
                result.notes.append("AUDIT PASSED over an empty population: it checked nothing.")
            if ghosts:
                result.notes.append(
                    f"That pass does not cover the {len(ghosts)} GHOST row(s) above: "
                    "a ghost is a master the disk no longer has, not one this run "
                    "verified."
                )

        ctx.record_stage(result)
        return result

    def dry_run(self, ctx: RunContext) -> StageResult:
        # Audit is inherently read-only -- dry_run and run are identical.
        return self._report(ctx, dry_run=True)

    def run(self, ctx: RunContext) -> StageResult:
        return self._report(ctx, dry_run=False)
