"""MUSAEUS — Album Sync Stage

Write the catalogue's FINAL album into the masters and their edition copies.

Why it exists: AlbumFill settles an album after the tagger has written the
master. It has to -- it reads the fingerprint AcoustID stores, and both run in
the enrichment block, after Act 3's tagger. So a filled album, or an arriving
album the check cleared, reached the catalogue one pass after the tagger had
written the file. The master kept the old album until the NEXT run, and every
edition copy made in between kept it too. Measured 2026-12-11 on the 1,000-song
trial: 158 masters and their copies carried a compilation's name while the
catalogue held the real album, and only a second run plus a copy rebuild put
them right.

The rule is the tagger's own (tagger.album_change): the catalogue's album wins,
a playlist name is removed, and an album the arrival check cleared is removed.
An empty catalogue album never clears a real one. Nothing else is touched --
this stage writes one tag, on the master and on each copy the edition ledger
records for it, and never the audio.

A copy is reconciled even when its master already says the right album: that
is the state the trial ended in, and the copy is what a listener plays. While
an edition build runs, the copies are left to it -- a build retags, moves and
re-bakes them, and a tag write beside a build's own could put an old copy back
where a fresh one was. The masters are safe either way: a build only reads them.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Any

from ..context import RunContext, StageResult
from ..edition_bake import carries_master_tags, read_marker
from ..edition_ledger import ledger_path, open_for_reading, open_ledger, record_master_mtime
from ..file_lock import try_lock, unlock
from ..only_files import scope_sql
from .base import NO_VERIFICATION, BaseStage, StageError, VerifyResult
from .tagger import _read_tags, _write_tags, album_change

logger = logging.getLogger(__name__)

_COMMIT_EVERY = 50


def _edition_build_running(config: Any) -> bool:
    """True while an edition build holds its lock.

    Asked of the lock itself (file_lock.try_lock), not of the pid written in
    it: a build that was killed leaves its file behind, and a recycled pid
    says even less. The lock is taken for the moment it takes to ask.
    """
    locks = Path(str(getattr(config, "runs_root", ""))) / "locks"
    for lock in locks.glob("edition-build-*.lock"):
        try:
            with open(lock, "r+", encoding="utf-8") as fh:
                try:
                    try_lock(fh, exclusive=True)
                except BlockingIOError:
                    return True
                except OSError as exc:  # an unreadable lock says nothing either way
                    logger.warning("[album-sync] cannot ask the build lock: %s", exc)
                    continue
                unlock(fh)
        except OSError:
            continue
    return False


def copies_by_master(config: Any) -> dict[str, list[tuple[str, Path]]]:
    """Every recorded edition copy, by its master's audio hash: (edition, path).

    No ledger, or none we may read: no copies. The masters are still written,
    and the next edition build copies the album from its master as it always
    does -- so a ledger problem costs a build's delay, not a wrong tag.
    """
    if getattr(config, "db_history_dir", None) is None:
        return {}
    try:
        conn = open_for_reading(ledger_path(config))
    except sqlite3.Error as exc:
        logger.warning("[album-sync] cannot read the edition ledger: %s", exc)
        return {}
    try:
        try:
            rows = conn.execute(
                "SELECT edition, master_hash, output_path FROM edition_copies"
            ).fetchall()
        except sqlite3.OperationalError as exc:
            # A record from before edition copies: nothing recorded, nothing to do.
            logger.debug("[album-sync] no edition copies recorded: %s", exc)
            return {}
    finally:
        conn.close()
    found: dict[str, list[tuple[str, Path]]] = {}
    for row in rows:
        if row["master_hash"] and row["output_path"]:
            found.setdefault(row["master_hash"], []).append(
                (row["edition"], Path(row["output_path"]))
            )
    return found


def _targets(row: dict, master_tags: dict[str, str]) -> tuple[str | None, str]:
    """(what the master needs, or None; the album every copy of it must hold).

    A copy follows its master: when the catalogue has no album to give (an
    album it never cleared), the master's own tag is the target, so a copy that
    drifted from it is put back without inventing an album.
    """
    want = album_change(row, master_tags)
    if want is None:
        return None, str(master_tags.get("album") or "").strip()
    return want, want


class AlbumSyncStage(BaseStage):
    """Write the catalogue's final album into the masters and their copies."""

    NAME = "album-sync"

    @classmethod
    def plan_candidates(cls, conn, cfg) -> tuple[int, str]:
        """Rows this stage would act on. Read-only; see planner.py."""
        n = conn.execute(
            f"SELECT COUNT(*) FROM archive WHERE status='CATALOGUED'{scope_sql(conn)}"
        ).fetchone()[0]
        return int(n), "catalogued files whose album tag would be checked"

    def validate(self, ctx: RunContext) -> None:
        try:
            import mutagen  # noqa: F401
        except ImportError:
            raise StageError("mutagen not installed — run: pip install mutagen") from None

    def _rows(self, ctx: RunContext) -> list[dict]:
        # album_verified_at and audio_hash belong to other stages and may not
        # exist yet on a very old catalogue; the album rule and the copy lookup
        # simply see none.
        cols = {r[1] for r in ctx.conn.execute("PRAGMA table_info(archive)")}
        extra = "".join(f", {c}" for c in ("album_verified_at", "audio_hash") if c in cols)
        rows = ctx.conn.execute(
            f"""
            SELECT file_path, album{extra}
              FROM archive
             WHERE status = 'CATALOGUED'{scope_sql(ctx)}
             ORDER BY file_path
            """
        ).fetchall()
        return [dict(r) for r in rows]

    # ── run ───────────────────────────────────────────────────────────────────

    def verify_effect(self, ctx: RunContext, result: StageResult) -> VerifyResult:
        """A file this stage says it wrote must carry that album, read by ffprobe.

        Deliberately a different reader from mutagen, which made the write: a
        save confirmed by its own library proves the library is self-consistent,
        not that anything landed on disk. Samples the files this run wrote.
        """
        from .scholar import ProbeError, _extract_meta, _probe

        rows = ctx.conn.execute(
            "SELECT file_path, new_value FROM events "
            "WHERE event_type = 'ALBUM_SYNC' AND run_id = ? ORDER BY id DESC LIMIT 8",
            (ctx.run_id,),
        ).fetchall()
        problems: list[str] = []
        checked = 0
        for r in rows:
            path = Path(r["file_path"])
            if not path.is_file():
                problems.append(f"written file is gone: {path.name}")
                continue
            try:
                got = _extract_meta(_probe(path)).get("album")
            except (ProbeError, OSError) as exc:
                logger.warning("[album-sync] cannot re-probe %s: %s", path.name, exc)
                continue
            checked += 1
            want = str(r["new_value"] or "").strip()
            if (got or "") != want:
                problems.append(
                    f"{path.name}: album on disk is {got!r}, the catalogue says {want!r}"
                )
        if not checked and not problems:
            return NO_VERIFICATION
        return problems

    def run(self, ctx: RunContext) -> StageResult:
        result = self._make_result(dry_run=False)
        copies = copies_by_master(ctx.config)
        reconcile = bool(copies) and not _edition_build_running(ctx.config)
        ledger: sqlite3.Connection | None = None
        if reconcile:
            try:
                ledger = open_ledger(ledger_path(ctx.config))
            except sqlite3.Error as exc:
                logger.warning("[album-sync] cannot open the edition ledger: %s", exc)
                reconcile = False
        rows = self._rows(ctx)
        result.notes.append(f"catalogued files: {len(rows)}")
        if copies and not reconcile:
            result.notes.append("  an edition build is running: copies left to it")

        masters = copies_written = records = error_count = 0
        try:
            for i, row in enumerate(rows, 1):
                path = Path(str(row.get("file_path") or ""))
                if not path.is_file():
                    result.files_skipped += 1
                    continue
                result.files_processed += 1
                master_tags = _read_tags(path)
                want, target = _targets(row, master_tags)
                touched = False

                if want is not None:
                    if not _write_tags(path, {"album": want}):
                        result.files_errored += 1
                        error_count += 1
                        continue
                    result.files_changed += 1
                    masters += 1
                    touched = True
                    ctx.log_event(
                        "ALBUM_SYNC",
                        file_path=str(path),
                        old_value=str(master_tags.get("album") or ""),
                        new_value=want,
                        stage=self.NAME,
                        note="master",
                    )

                # The copies carry the master's tags, so a correction reaches
                # them in the same run -- not one run later, and not only when
                # the master itself had to change. Read after the master's
                # write: they are brought level with THIS state.
                mtime_ns = path.stat().st_mtime_ns if reconcile else 0
                for edition, copy in (
                    copies.get(str(row.get("audio_hash") or ""), []) if reconcile else []
                ):
                    if not copy.is_file():
                        result.files_skipped += 1
                        continue
                    if str(_read_tags(copy).get("album") or "").strip() != target:
                        if not _write_tags(copy, {"album": target}):
                            result.files_errored += 1
                            error_count += 1
                            continue
                        result.files_changed += 1
                        copies_written += 1
                        touched = True
                        ctx.log_event(
                            "ALBUM_SYNC",
                            file_path=str(copy),
                            new_value=target,
                            stage=self.NAME,
                            note=f"copy of {path.name}",
                        )
                    # A copy that really holds this master's tags is recorded
                    # as current, whether or not its album had to change: the
                    # build's whole-copy retag is the cost this avoids. Only a
                    # copy with its marker counts -- one without is not a copy
                    # the build trusts.
                    if (
                        ledger is not None
                        and read_marker(copy) is not None
                        and carries_master_tags(path, copy)
                    ):
                        try:
                            if record_master_mtime(
                                ledger, edition, row.get("audio_hash") or "", mtime_ns
                            ):
                                records += 1
                        except sqlite3.Error as exc:
                            logger.warning("[album-sync] cannot record %s: %s", copy, exc)

                if not touched:
                    result.files_skipped += 1
                if i % _COMMIT_EVERY == 0:
                    ctx.conn.commit()

            ctx.conn.commit()
        finally:
            if ledger is not None:
                ledger.close()
        result.notes.append(f"  masters written : {masters}")
        result.notes.append(f"  copies written  : {copies_written}")
        result.notes.append(f"  records made current : {records}")
        if error_count:
            result.notes.append(f"  errors          : {error_count}")
            result.success = False
        ctx.record_stage(result)
        return result

    # ── dry_run ───────────────────────────────────────────────────────────────

    def dry_run(self, ctx: RunContext) -> StageResult:
        result = self._make_result(dry_run=True)
        copies = copies_by_master(ctx.config)
        reconcile = bool(copies) and not _edition_build_running(ctx.config)
        rows = self._rows(ctx)

        would_masters = would_copies = 0
        for row in rows:
            path = Path(str(row.get("file_path") or ""))
            if not path.is_file():
                result.files_skipped += 1
                continue
            result.files_processed += 1
            want, target = _targets(row, _read_tags(path))
            would_masters += 1 if want is not None else 0
            if not reconcile:
                continue
            for _edition, copy in copies.get(str(row.get("audio_hash") or ""), []):
                if copy.is_file() and str(_read_tags(copy).get("album") or "").strip() != target:
                    would_copies += 1

        result.files_changed = would_masters + would_copies
        result.notes.append(f"[DRY RUN] would write the album to {would_masters} master(s)")
        result.notes.append(f"[DRY RUN] would write it to {would_copies} copy(ies)")
        ctx.record_stage(result)
        return result
