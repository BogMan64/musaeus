#!/usr/bin/env python3
"""
MUSAEUS — Bit-Rot Check Stage (standalone, not wired into DEFAULT_PIPELINE)

Detects silent corruption in ALAC_Archive -- the pristine, permanent
tier -- by comparing each file's current SHA-256 against a baseline
recorded in archive_tier_hashes. Ported from ORPHEUS's
orpheus_integrity_check.py (both --generate and --verify modes), per
tonight's 222-script ORPHEUS salvage audit.

Second design, same session (2026-08-19): the first version compared
against archive.full_hash instead. Live-vault testing found that stale
for nearly every finalized file -- full_hash is computed by Sentinel
early in the pipeline, well before Canonicalize/Forge/Tagger legitimately
rewrite file bytes, so it was never actually valid post-Finalize for
this purpose (it's fine for what it was actually built for: Sentinel's
own retag-vs-audio-change detection). Corrected per Grey's own framing:
trust ALAC_Archive's *current* state as the baseline (it's the pristine,
permanent tier -- nothing modifies it after migration) and establish a
*fresh* hash from that state, rather than reconciling against an
already-mismatched value.

Why this checks ALAC_Archive specifically, not ALAC-Library: the archive
tier is the one place in this project that's supposed to stay byte-
identical forever once a file lands there. ALAC-Library gets
legitimately rewritten by Phase 2A LUFS baking, so "did this file
change" isn't a meaningful question to ask about it -- of course it did,
on purpose. If ALAC-Library content is ever suspected corrupted, the
correct move is re-baking from the archive origin, not restoring a
byte-for-byte backup.

Third design (2026-09-08): still keyed by path, but a path is not an
identity. A verify run that day found ALL 1,385 baselined paths gone from
disk and ALL 15,816 files present reported as "new" -- the check compared
nothing and said so only by printing a large number beside a green tick.
The cause is that organize, canonicalize, finalize and the LUFS bake all
move or rename files as a matter of course, and every move orphaned a
baseline row. Same shape as the "library files with no row: 0" incident: a
green result meaning "I looked at nothing".

Two changes, neither of which requires an archive row:

  - the baseline now also records `audio_hash`, the PCM identity, which
    survives a move AND a legitimate re-tag. A file not found at its
    baselined path is looked up by that instead, and reported as MOVED
    rather than as new. The decode this costs is paid only for files that
    actually moved.
  - a byte mismatch is no longer automatically rot. If the PCM identity is
    unchanged the file was re-tagged, which is benign and is counted
    separately. If it differs, that is rot. If no PCM identity was
    baselined, the change is reported as UNCLASSIFIABLE and still fails --
    fail towards the human, never assume benign.

And the check now refuses to look green when it verified almost nothing:
more than half the corpus unbaselined marks the run failed, because a
number printed beside a tick is not a warning anyone reads.

Deliberately NOT tied to archive.id / archive.file_path: ALAC_Archive is
itself deliberately not DB-row-tracked (build_alac_library.py's own
docstring explains why -- avoiding a second path column that could
drift out of sync with real filesystem state, since archive.file_path
already gets repointed at the baked ALAC-Library copy once a row is
baked). Tying bit-rot verification to that same row/path would inherit
the same fragility; confirmed the hard way while investigating this
tonight -- reconstructing "what was in ALAC_Archive for this row" from
current archive.file_path or even the LUFS_BAKE event log's old_value
was unreliable once other stages (dupe-resolver, etc.) had moved things
again since. A plain directory scan of ALAC_Archive, keyed by path in
its own dedicated table, sidesteps all of that.

Two modes:
  --rebaseline: scan ALAC_Archive, record each file's current SHA-256
    into archive_tier_hashes (INSERT OR REPLACE). Deliberate and
    explicit only -- never automatic, since silently re-baselining on
    every run would absorb real corruption into "the new normal"
    instead of ever catching it. Establishes ORPHEUS's --generate.
  (default): scan ALAC_Archive, compare each file's current SHA-256
    against its stored baseline. Mismatch = flagged corrupt, unless the
    PCM identity is unchanged, in which case it was re-tagged. A file
    with no baseline entry AT ITS PATH is looked up by PCM identity
    first and reported as moved if found; only a file that matches
    nothing is reported as new (needs a --rebaseline pass), and none of
    these are treated as corrupt. A baseline entry with no matching
    file on disk is reported as missing, separately. Establishes
    ORPHEUS's --verify (its --deep frame-level scan is dropped for the
    same reason the first design dropped it: CorruptStage's real
    ffprobe decode-test already covers that ground more reliably than
    hand-rolled frame-sync byte scanning).
"""

from __future__ import annotations

import logging
import os
import sqlite3
from pathlib import Path

from ..config import AUDIO_EXTENSIONS
from ..context import RunContext, StageResult, elision
from ..hasher import HasherTimeout, audio_hash, file_hash
from .base import NO_VERIFICATION, BaseStage, VerifyResult

logger = logging.getLogger(__name__)

_COMMIT_EVERY = 25


def _scan_archive_files(alac_archive: Path) -> list[Path]:
    if not alac_archive.exists():
        return []
    return sorted(
        p for p in alac_archive.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS
    )


def _archive_roots(cfg) -> tuple[Path, ...]:
    """Every masters folder to check: the finalize target, then any extra.

    A vault can keep two masters folders (MUSAEUS_ALAC_ARCHIVE_EXTRA): a new
    writable one and the older locked one. Both hold masters, so the check
    reads both (Grey, 2026-12-26).
    """
    roots = getattr(cfg, "archive_roots", None) or (getattr(cfg, "alac_archive", None),)
    return tuple(r for r in roots if r is not None)


def _scan_roots(roots) -> list[Path]:
    files: list[Path] = []
    for root in roots:
        files.extend(_scan_archive_files(root))
    return files


def _lost_masters(conn: sqlite3.Connection, alac_archive) -> list[str]:
    """Catalogued masters in the archive that are not on disk.

    The 10-15 check reported success with every master gone from the vault:
    a missing file was only ever a note (Codex audit 2026-10-16, F6). A
    recording the catalogue no longer holds (archived as a duplicate,
    deleted on purpose) is not asked about.

    Asked of the catalogue, not the baseline. A baseline row goes stale when
    a refile is rebaselined, a --limit run lets only N files claim their
    rows, a moved master whose decode fails reads as new, and a TRANSCODED
    master's baselined PCM is not its row's hash (Finalize keeps the
    source's) -- each made the baseline's answer wrong (review of #196).
    One stat per row, so --limit does not narrow it.

    Real paths on both sides: the configured archive is resolved through
    symlinks, and a row written through a linked path would otherwise be
    skipped -- a loss missed (re-review of #196, point 2).
    Accepts one folder or a group of folders: every masters folder counts."""
    roots = alac_archive if isinstance(alac_archive, (tuple, list)) else (alac_archive,)
    roots = [Path(os.path.realpath(r)) for r in roots]
    lost = []
    for (fp,) in conn.execute(
        "SELECT file_path FROM archive WHERE status = 'CATALOGUED' "
        "AND COALESCE(file_path, '') != '' ORDER BY file_path"
    ):
        parents = Path(os.path.realpath(fp)).parents
        if any(root in parents for root in roots) and not Path(fp).exists():
            lost.append(fp)
    return lost


def _notify(repaired: list, unrepaired: list, lost: list | None = None) -> None:
    """One notification at the end of the run: what was repaired, and what could not be.

    Best effort, through scripts/musaeus_notify.py (ntfy): a failed notice never
    fails the check -- the run report says the same.
    """
    import subprocess
    import sys

    names = lambda rs: ", ".join(Path(r.path).stem for r in rs[:3]) + ("…" if len(rs) > 3 else "")  # noqa: E731
    parts = []
    if lost:
        parts.append(
            f"{len(lost)} master(s) the catalogue expects are not on disk: "
            + ", ".join(Path(p).stem for p in lost[:3])
            + ("…" if len(lost) > 3 else "")
        )
    if repaired:
        parts.append(f"repaired {len(repaired)} damaged song(s) from a backup: {names(repaired)}")
    if unrepaired:
        parts.append(
            f"{len(unrepaired)} damaged song(s) had no good backup copy: {names(unrepaired)}"
        )
    script = Path(__file__).resolve().parents[2] / "scripts" / "musaeus_notify.py"
    try:
        subprocess.run(
            [sys.executable, str(script), "--title", "MUSAEUS bit-rot check", "--message", "; ".join(parts)],
            capture_output=True, timeout=60, check=False,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("[bitrot] notification not sent: %s", exc)


class BitRotStage(BaseStage):
    """
    Detect silent corruption in ALAC_Archive by comparing current
    SHA-256 hashes against a baseline in archive_tier_hashes. Standalone
    -- not part of DEFAULT_PIPELINE, and does not touch archive.* rows
    at all (directory-scan based, keyed by path).

    Use ctx.set("bitrot_rebaseline", True) to (re)establish the baseline
    from the archive's current state instead of verifying against it.
    Use ctx.set("bitrot_limit", N) to cap how many files a single run
    processes (full-archive hashing is I/O heavy).
    Use ctx.set("bitrot_missing", True) with a rebaseline to record only
    files that have no baseline row, leaving every existing row untouched
    (a full rebaseline would absorb any rot since the last one).
    """

    NAME = "bitrot"

    @classmethod
    def plan_candidates(cls, conn, cfg) -> tuple[int, str]:
        """Files this stage would hash. Read-only; see planner.py.

        The count is every audio file in ALAC_Archive, because that is what a
        verify pass reads. The *description* carries the number that actually
        matters, and it is not the total: how many of those files have no
        baseline row.

        A file with no baseline is reported by verify as **new**, not as
        corrupt. So an archive that is mostly unbaselined produces a green
        verify that has compared nothing — the same shape as the
        `library files with no row: 0` incident, and measured here on
        2026-09-08 as a baseline that was 0% valid while reporting clean.
        Anyone previewing this stage is deciding whether to commit hours of
        hashing; the coverage figure is the one that answers them.

        Walks the archive (~16k files, ~1 s). Read-only, and cheap against the
        hours it exists to let you avoid.
        """
        roots = _archive_roots(cfg)
        files = _scan_roots(roots)
        total = len(files)
        if not total:
            return 0, f"no audio files under {' or '.join(str(r) for r in roots)}"

        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "archive_tier_hashes" not in tables:
            return total, (
                f"{total} file(s) to hash — no baseline table exists yet, so a "
                "verify would report every one as new and compare nothing"
            )

        baselined = {r[0] for r in conn.execute("SELECT path FROM archive_tier_hashes")}
        without = sum(1 for p in files if str(p) not in baselined)
        pct = 100.0 * (total - without) / total
        return total, (
            f"{total} file(s) to hash; {without} have no baseline "
            f"({pct:.1f}% covered) — a verify reports those as new, not as corrupt"
        )

    def validate(self, ctx: RunContext) -> None:
        """No external dependency to check -- pure Python hashing via
        the same helper Sentinel itself uses to compute full_hash."""

    def _backfill_pcm(self, ctx: RunContext, dry_run: bool) -> StageResult:
        """Fill in the PCM identity for rows that were baselined without one.

        The migration step for the 2026-09-08 change. A baseline recorded by
        the earlier code has a byte hash and no `audio_hash`, which means
        verify cannot recognise those files after a move and cannot tell a
        re-tag from rot -- the two things the change exists to do. Re-running
        --rebaseline would work but would also recompute every SHA-256, and
        on this vault that is 592 GB of already-done work.

        Touches `audio_hash` only. The byte baseline is never rewritten, so
        this cannot absorb a real change into the new normal -- the hazard
        that makes --rebaseline deliberate and explicit.
        """
        result = self._make_result(dry_run=dry_run)
        rows = ctx.conn.execute(
            "SELECT path FROM archive_tier_hashes "
            "WHERE audio_hash IS NULL OR audio_hash = '' ORDER BY path"
        ).fetchall()

        limit = ctx.get("bitrot_limit", 0)
        if limit:
            rows = rows[:limit]

        result.notes.append(f"rows without a PCM identity: {len(rows)}")
        if not rows:
            result.notes.append("nothing to do — every baseline row has one")
            ctx.record_stage(result)
            return result
        if dry_run:
            result.files_processed = len(rows)
            result.notes.append("[DRY RUN] no decoding, no DB changes")
            ctx.record_stage(result)
            return result

        gone = 0
        for i, row in enumerate(rows, 1):
            result.files_processed += 1
            path = Path(row["path"])
            if not path.exists():
                # Its file moved or was removed. Nothing to decode, and the
                # row keeps its byte hash -- a later verify will match it by
                # path or report it missing, exactly as before.
                gone += 1
                continue
            try:
                ah = audio_hash(path, strict=True)
            except Exception as exc:  # noqa: BLE001 -- hasher raises its own type
                result.files_errored += 1
                result.errors.append(f"{path.name}: {exc}")
                continue
            ctx.conn.execute(
                "UPDATE archive_tier_hashes SET audio_hash = ? WHERE path = ?", (ah, str(path))
            )
            result.files_changed += 1
            if i % _COMMIT_EVERY == 0:
                ctx.conn.commit()
                logger.info("bitrot: pcm backfill %d/%d", i, len(rows))

        ctx.conn.commit()
        result.notes.append(f"PCM identity recorded: {result.files_changed}")
        if gone:
            result.notes.append(f"skipped, file no longer at that path: {gone}")
        if result.files_errored:
            result.success = False
        ctx.record_stage(result)
        return result

    def _rebaseline(self, ctx: RunContext, dry_run: bool) -> StageResult:
        result = self._make_result(dry_run=dry_run)
        scanned = _scan_roots(_archive_roots(ctx.config))
        files = scanned

        missing = ctx.get("bitrot_missing", False)
        if missing:
            # Only paths with no row: a full rebaseline would also rewrite
            # every existing SHA-256, absorbing any rot since the last one
            # (2026-12-04: the 19 cat masters no baseline row covered).
            have = {p for (p,) in ctx.conn.execute("SELECT path FROM archive_tier_hashes")}
            files = [p for p in files if str(p) not in have]

        limit = ctx.get("bitrot_limit", 0)
        if limit:
            files = files[:limit]

        result.notes.append(f"files to baseline: {len(files)}")
        unhashable: list[str] = []
        if not files:
            if missing and scanned:
                result.notes.append("nothing to do — every audio file already has a baseline")
            else:
                result.notes.append("nothing to do — ALAC_Archive is empty or missing")
            ctx.record_stage(result)
            return result

        if dry_run:
            result.files_processed = len(files)
            result.notes.append("[DRY RUN] no hashing, no baseline written")
            ctx.record_stage(result)
            return result

        for i, path in enumerate(files, 1):
            result.files_processed += 1
            try:
                h = file_hash(path)
            except OSError as exc:
                result.files_errored += 1
                result.errors.append(f"{path.name}: could not read file: {exc}")
                continue

            # The PCM identity, recorded alongside the byte hash. It is what
            # lets a later verify recognise this file after a move, and tell
            # a legitimate re-tag from rot. A failure to compute it is NOT
            # fatal -- the byte baseline is still worth having -- but it
            # costs this row its move-resistance, so it is counted.
            try:
                # strict: never record a whole-file hash as the audio identity
                # (review of #87, finding 5)
                ah = audio_hash(path, strict=True)
            except Exception as exc:  # noqa: BLE001 -- hasher raises its own type
                ah = None
                unhashable.append(f"{path.name}: {exc}")

            # An identity that could not be computed this time keeps the one
            # recorded before, rather than erasing it.
            ctx.conn.execute(
                """
                INSERT INTO archive_tier_hashes
                       (path, sha256, audio_hash, size_bytes, baselined_at)
                VALUES (?, ?, ?, ?, datetime('now'))
                ON CONFLICT(path) DO UPDATE SET
                    sha256       = excluded.sha256,
                    audio_hash   = COALESCE(excluded.audio_hash, archive_tier_hashes.audio_hash),
                    size_bytes   = excluded.size_bytes,
                    baselined_at = excluded.baselined_at
                """,
                (str(path), h, ah, path.stat().st_size),
            )
            result.files_changed += 1

            if i % _COMMIT_EVERY == 0:
                ctx.conn.commit()
                logger.info("bitrot: baseline checkpoint %d/%d", i, len(files))

        ctx.conn.commit()
        result.notes.append(f"baselined: {result.files_changed}")
        if not limit and not missing and not result.files_errored:
            # A file that could not be hashed has no new row: an old path
            # pointing at it must not go either (Codex review of #214, round 4).
            self._drop_gone(ctx, result, {str(p) for p in files})
        if unhashable:
            result.notes.append(
                f"no PCM identity recorded for {len(unhashable)} file(s) — these "
                f"will read as new if they are ever moved"
            )
            for line in unhashable[:10]:
                result.notes.append(f"  {line}")
            if len(unhashable) > 10:
                result.notes.append(f"  {elision(len(unhashable) - 10)}")
        if result.files_errored:
            result.success = False

        ctx.record_stage(result)
        return result

    def _drop_gone(self, ctx: RunContext, result: StageResult, scanned: set[str]) -> None:
        """Forget baseline rows whose file is gone -- when the log says where it went.

        A rebaseline records the archive as it is now, but it only ever added
        and updated rows: every refile left its old path behind, and a verify
        reported each as "missing from disk" for ever after (5,476 of them on
        2026-10-19: moved songs, duplicates set aside in REVIEW, deletions).

        A missing row goes only when the event log follows that file from its
        path -- through every later move or rename -- to a file that exists
        now, or to a recorded deletion. Not "the same audio is somewhere": a
        surviving twin says nothing about this copy, and a transcoded master
        keys its audio differently in the catalogue (Codex review of #214,
        three rounds). Anything else keeps its row, so a verify still reports
        a loss nobody recorded. Only after a whole-archive pass, never with
        --limit; an empty scan returns before this -- most likely the drive
        is not there.
        """
        baselined = dict(ctx.conn.execute("SELECT path, baselined_at FROM archive_tier_hashes"))
        missing = {p for p in baselined if p not in scanned and not Path(p).exists()}
        if not missing:
            return
        moved_to: dict[str, str] = {}
        deleted: set[str] = set()
        for event_type, file_path, old, new, ts in ctx.conn.execute(
            "SELECT event_type, file_path, old_value, new_value, ts FROM events ORDER BY id"
        ):
            # Only what happened to the file baselined there: an event from
            # before its baseline was about an earlier file at the same path
            # (round 4). A destination path has no baseline of its own here.
            since = baselined.get(old or file_path or "")
            if since and ts and ts < since:
                continue
            if old and new and old != new and os.path.isabs(old) and os.path.isabs(new):
                moved_to[old] = new  # the latest move from a path wins
            elif file_path and str(event_type).startswith("DELETED"):
                deleted.add(file_path)

        def accounted_for(path: str) -> bool:
            seen: set[str] = set()
            while path not in seen:
                seen.add(path)
                if path in deleted:
                    return True
                if path not in missing and Path(path).exists():
                    return True
                if path not in moved_to:
                    return False
                path = moved_to[path]
            return False  # a loop of moves proves nothing

        gone = [p for p in sorted(missing) if accounted_for(p)]
        kept = len(missing) - len(gone)
        for path in gone:
            ctx.conn.execute("DELETE FROM archive_tier_hashes WHERE path = ?", (path,))
        ctx.conn.commit()
        if gone:
            result.notes.append(f"forgotten, no longer on disk: {len(gone)}")
            for path in gone[:5]:
                result.notes.append(f"  {Path(path).name}")
            if len(gone) > 5:
                result.notes.append(f"  {elision(len(gone) - 5)}")
        if kept:
            result.notes.append(
                f"kept, missing with no record of where the file went: {kept} "
                "(a verify still reports them)"
            )

    def _verify(self, ctx: RunContext, dry_run: bool) -> StageResult:
        result = self._make_result(dry_run=dry_run)
        archive_roots = _archive_roots(ctx.config)
        files = _scan_roots(archive_roots)

        limit = ctx.get("bitrot_limit", 0)
        if limit:
            files = files[:limit]

        result.notes.append(f"files to verify: {len(files)}")

        rows = ctx.conn.execute(
            "SELECT path, sha256, audio_hash, baselined_at FROM archive_tier_hashes"
        ).fetchall()
        baseline = {r["path"]: r["sha256"] for r in rows}
        baseline_audio = {r["path"]: r["audio_hash"] for r in rows}
        baselined_at = {r["path"]: r["baselined_at"] for r in rows}
        # The reverse index is what makes a moved file recognisable. PCM
        # identity survives a move; a path does not.
        by_audio = {r["audio_hash"]: r["path"] for r in rows if r["audio_hash"]}
        lost = _lost_masters(ctx.conn, archive_roots)

        # A baselined file can be missing on disk even when the current
        # scan finds nothing at all (e.g. every baselined file was
        # removed) -- that's still worth reporting, not "nothing to do".
        # So is a catalogued master, baselined or not.
        if not files and not baseline and not lost:
            result.notes.append("nothing to do — ALAC_Archive is empty or missing")
            ctx.record_stage(result)
            return result

        if dry_run:
            result.files_processed = len(files)
            result.notes.append("[DRY RUN] no hashing, no DB changes")
            # One stat per row, no hashing: worth saying even here (re-review
            # of #196, point 3). No events, no alert.
            self._report_lost(ctx, result, lost, baseline, dry_run=True)
            ctx.record_stage(result)
            return result

        ok_count = 0
        new_files = 0
        moved = 0
        retagged = 0
        unclassified = 0
        matched_paths: set[str] = set()
        corrupt: list[tuple[str, str, str]] = []
        # (current path, baseline key, baseline PCM, current PCM): the rot that
        # can be told from a re-tag, and so can be repaired from a backup.
        rotted: list[tuple[str, str, str, str | None]] = []
        # Could not be read, or could not be decoded in time: nothing is known
        # about these, which is not the same as "all clear" (review of #87, 11).
        unreadable: list[str] = []
        unchecked: list[str] = []

        for i, path in enumerate(files, 1):
            result.files_processed += 1
            path_str = str(path)
            key = path_str
            pcm: str | None = None

            if key not in baseline:
                # Not where it was baselined. Before calling it new -- which
                # is what silently emptied this check on 2026-09-08 -- ask
                # whether it is the same recording somewhere else. Costs a
                # decode, and only for files that actually moved.
                try:
                    pcm = audio_hash(path, strict=True)
                except Exception:  # noqa: BLE001 -- undecodable is not rot; CorruptStage owns that
                    pcm = None
                origin = by_audio.get(pcm) if pcm else None
                if origin is None:
                    new_files += 1
                    result.files_skipped += 1
                    continue
                moved += 1
                key = origin

            matched_paths.add(key)

            try:
                current_hash = file_hash(path)
            except OSError as exc:
                result.files_errored += 1
                result.errors.append(f"{path.name}: could not read file: {exc}")
                unreadable.append(path_str)
                continue

            if current_hash == baseline[key]:
                ok_count += 1
            else:
                # The bytes changed. That is a re-tag if the audio underneath
                # is identical, and rot if it is not. Without a recorded PCM
                # identity the two cannot be told apart, and an unclassified
                # change is reported loudly rather than assumed benign.
                stored_pcm = baseline_audio.get(key)
                timed_out = False
                if pcm is None:
                    try:
                        # strict: a whole-file fallback hash would read as
                        # changed audio (review of #87, finding 5)
                        pcm = audio_hash(path, strict=True)
                    except HasherTimeout:
                        pcm, timed_out = None, True
                    except Exception:  # noqa: BLE001
                        pcm = None
                if stored_pcm and pcm and pcm == stored_pcm:
                    retagged += 1
                elif timed_out:
                    unchecked.append(path_str)
                    logger.warning("[bitrot] COULD NOT CHECK (decode timed out): %s", path.name)
                elif not stored_pcm:
                    unclassified += 1
                    corrupt.append((path_str, baseline[key], current_hash))
                    ctx.log_event(
                        "BITROT_DETECTED",
                        file_path=path_str,
                        old_value=baseline[key],
                        new_value=current_hash,
                        stage=self.NAME,
                        note="bytes changed and no PCM identity was baselined, "
                        "so a re-tag cannot be distinguished from rot",
                    )
                    logger.warning("[bitrot] UNCLASSIFIED CHANGE: %s", path.name)
                else:
                    corrupt.append((path_str, baseline[key], current_hash))
                    rotted.append((path_str, key, stored_pcm, pcm))
                    ctx.log_event(
                        "BITROT_DETECTED",
                        file_path=path_str,
                        old_value=baseline[key],
                        new_value=current_hash,
                        stage=self.NAME,
                        note="ALAC_Archive audio changed since baseline "
                        "(PCM identity differs, so this is not a re-tag)",
                    )
                    logger.warning("[bitrot] MISMATCH: %s", path.name)

            if i % _COMMIT_EVERY == 0:
                logger.info("bitrot: verify checkpoint %d/%d", i, len(files))

        replaced, repaired, unrepaired = self._repair(ctx, archive_roots, rotted, baselined_at)
        if replaced:
            corrupt = [c for c in corrupt if c[0] not in replaced]

        # A baselined row is only missing if nothing on disk claimed it --
        # a moved file claims its origin row, so it must not count as gone.
        missing = [p for p in baseline if p not in matched_paths and not Path(p).exists()]

        result.notes.append(f"ok: {ok_count}")
        result.notes.append(
            f"corrupt (audio changed since baseline): {len(corrupt) - unclassified}"
        )
        if unclassified:
            result.notes.append(
                f"changed, unclassifiable: {unclassified}  (baselined before the "
                f"PCM identity was recorded — re-baseline to enable re-tag "
                f"detection, but read these first)"
            )
        if moved:
            result.notes.append(f"moved since baseline (recognised by PCM identity): {moved}")
        if retagged:
            result.notes.append(
                f"re-tagged, audio identical: {retagged}  (benign; re-baseline "
                f"to stop reporting them)"
            )
        result.notes.append(f"new (no baseline yet — run --rebaseline): {new_files}")
        result.notes.append(f"missing from disk (was baselined, gone now): {len(missing)}")
        # Asked again now, and only what was missing both times counts. A
        # script that moves masters without the lock commits its rows at the
        # end; a check that began part-way through would call every master it
        # had moved so far missing (re-review of #196, point 1).
        lost = sorted(set(lost) & set(_lost_masters(ctx.conn, archive_roots)))
        self._report_lost(ctx, result, lost, baseline, dry_run=False)
        # The number that decides whether a clean run means anything. A
        # verify whose corpus is mostly unbaselined compared almost nothing,
        # and used to say so only by printing a large "new" count next to a
        # green tick. Now it refuses to look green.
        if files and new_files > len(files) // 2:
            result.success = False
            result.notes.append(
                f"NOT A CLEAN RESULT: {new_files} of {len(files)} files have no "
                f"baseline, so this run verified almost nothing. Run "
                f"--rebaseline before trusting a pass."
            )
        if replaced:
            result.notes.append(
                f"replaced on purpose by MUSAEUS (catalogued audio; baseline updated): {len(replaced)}"
            )
        if repaired or unrepaired:
            result.notes.append(f"REPAIRED from a backup: {len(repaired)}")
            for r in repaired[:20]:
                result.notes.append(f"  repaired {r.path}  from {r.detail}")
            for r in unrepaired[:20]:
                result.notes.append(f"  NOT repaired {r.path}: {r.detail}")
            corrupt = [c for c in corrupt if c[0] not in {r.path for r in repaired}]
        if unreadable:
            result.success = False
            result.notes.append(f"COULD NOT READ: {len(unreadable)} file(s)")
            for fp in unreadable[:20]:
                result.notes.append(f"  could not read {fp}")
        if unchecked:
            result.success = False
            result.notes.append(
                f"COULD NOT CHECK (decode timed out): {len(unchecked)} file(s) -- bytes "
                f"changed, audio unknown; nothing was repaired"
            )
            for fp in unchecked[:20]:
                result.notes.append(f"  not checked {fp}")
        if corrupt:
            result.success = False
            for fp, stored, current in corrupt[:20]:
                result.notes.append(
                    f"  MISMATCH {fp}  (baseline {stored[:12]}… now {current[:12]}…)"
                )
            if len(corrupt) > 20:
                result.notes.append(f"  {elision(len(corrupt) - 20)}")

        if not dry_run and lost:
            _notify(repaired, unrepaired, lost=lost)
        elif not dry_run and (repaired or unrepaired):
            _notify(repaired, unrepaired)
        ctx.record_stage(result)
        return result

    def _report_lost(
        self, ctx: RunContext, result: StageResult, lost: list, baseline: dict, *, dry_run: bool
    ) -> None:
        if not lost:
            return
        result.success = False
        result.notes.append(
            f"MASTERS MISSING: {len(lost)} recording(s) the catalogue still holds "
            "are not on disk -- moved or deleted outside MUSAEUS?"
        )
        for p in lost[:20]:
            result.notes.append(f"  missing {p}")
        if len(lost) > 20:
            result.notes.append(f"  {elision(len(lost) - 20)}")
        if not dry_run:
            for p in lost:
                ctx.log_event(
                    "BITROT_MISSING",
                    file_path=p,
                    old_value=baseline.get(p),
                    stage=self.NAME,
                    note="a catalogued master is not on disk",
                )

    def _repair(
        self, ctx: RunContext, archive_roots, rotted: list, baselined_at: dict | None = None
    ) -> tuple[set, list, list]:
        """Repair rot from a backup; a deliberate replacement only moves the baseline."""
        if isinstance(archive_roots, (str, Path)):
            archive_roots = (archive_roots,)
        archive_roots = tuple(archive_roots)
        from ..bitrot_repair import Repair, backup_copies, backup_roots, is_rot, repair

        replaced: set[str] = set()
        repaired: list = []
        unrepaired: list = []
        if not rotted or not ctx.get("bitrot_repair", True):
            return replaced, repaired, unrepaired
        copies = backup_copies(backup_roots())
        for path_str, key, stored_pcm, current_pcm in rotted:
            when = (baselined_at or {}).get(key)
            if not is_rot(ctx.conn, current_pcm, path=path_str, baselined_at=when):
                replaced.add(path_str)
                ctx.conn.execute(
                    "UPDATE archive_tier_hashes SET sha256 = ?, audio_hash = ?, "
                    "baselined_at = datetime('now') WHERE path = ?",
                    (file_hash(Path(path_str)), current_pcm, key),
                )
                continue
            archive_root = next(
                (r for r in archive_roots if Path(path_str).is_relative_to(r)), archive_roots[0]
            )
            try:
                r = repair(
                    Path(path_str),
                    archive_root,
                    stored_pcm,
                    copies,
                    ctx.config.quarantine,
                )
            except Exception as exc:  # noqa: BLE001 -- one failed repair must not end the run
                r = Repair(path_str, False, f"repair failed: {exc}")
            if r.repaired:
                repaired.append(r)
                ctx.conn.execute(
                    "UPDATE archive_tier_hashes SET sha256 = ? WHERE path = ?",
                    (file_hash(Path(path_str)), key),
                )
                ctx.log_event("BITROT_REPAIRED", file_path=path_str, new_value=r.detail,
                              stage=self.NAME, note=r.detail)  # fmt: skip
            else:
                unrepaired.append(r)
                ctx.log_event(
                    "BITROT_NOT_REPAIRED", file_path=path_str, stage=self.NAME, note=r.detail
                )
        ctx.conn.commit()
        return replaced, repaired, unrepaired

    def verify_effect(self, ctx: RunContext, result: StageResult) -> VerifyResult:
        """A file this stage baselined must have a hash recorded for it.

        BitRot's value is entirely in the baseline: without a stored
        sha256 there is nothing for a later run to compare against, so a
        write that silently reaches nothing does not fail today -- it
        fails silently for ever, by never detecting the rot it exists to
        detect. That is the worst shape of unverified stage.
        """
        tables = {
            r[0] for r in ctx.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "archive_tier_hashes" not in tables:
            return NO_VERIFICATION
        if ctx.get("bitrot_rebaseline", False):
            return self._verify_rebaseline(ctx, result)
        rows = ctx.conn.execute(
            "SELECT file_path FROM events WHERE run_id = ? "
            " AND event_type = 'BITROT_DETECTED' ORDER BY id DESC LIMIT 10",
            (ctx.run_id,),
        ).fetchall()
        if not rows:
            return []
        unbaselined = [
            Path(r["file_path"]).name
            for r in rows
            if not ctx.conn.execute(
                "SELECT 1 FROM archive_tier_hashes WHERE path = ? LIMIT 1", (r["file_path"],)
            ).fetchone()
        ]
        if not unbaselined:
            return []
        return [
            f"{len(unbaselined)} of {len(rows)} file(s) were checked but have no "
            f"stored hash to compare against later: {', '.join(unbaselined[:3])}"
        ]

    def _verify_rebaseline(self, ctx: RunContext, result: StageResult) -> VerifyResult:
        """A rebaseline claims a row for each file it hashed: look at some.

        Returning [] here without looking said "checked, nothing wrong" about
        a run that checked nothing (review of #87, finding 12).
        """
        if not result.files_changed:
            return NO_VERIFICATION
        files = _scan_roots(_archive_roots(ctx.config))[:: max(1, result.files_changed // 20)]
        missing = [
            p.name
            for p in files[:20]
            if not ctx.conn.execute(
                "SELECT 1 FROM archive_tier_hashes WHERE path = ? AND sha256 IS NOT NULL",
                (str(p),),
            ).fetchone()
        ]
        if not files:
            return NO_VERIFICATION
        if missing:
            return [
                f"{len(missing)} of {min(len(files), 20)} sampled file(s) have no baseline "
                f"after a rebaseline that reported {result.files_changed}: "
                f"{', '.join(missing[:3])}"
            ]
        return []

    def _dispatch(self, ctx: RunContext, dry_run: bool) -> StageResult:
        if ctx.get("bitrot_backfill_pcm", False):
            return self._backfill_pcm(ctx, dry_run=dry_run)
        if ctx.get("bitrot_rebaseline", False):
            return self._rebaseline(ctx, dry_run=dry_run)
        return self._verify(ctx, dry_run=dry_run)

    def run(self, ctx: RunContext) -> StageResult:
        return self._dispatch(ctx, dry_run=False)

    def dry_run(self, ctx: RunContext) -> StageResult:
        return self._dispatch(ctx, dry_run=True)
