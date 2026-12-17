#!/usr/bin/env python3
"""
MUSAEUS — Stage 1: Ingest
Scan the inbox for audio files and register them in the archive.

What it does:
  - Walks MUSAEUS_INBOX recursively
  - Accepts only files with recognised AUDIO_EXTENSIONS
  - Skips files already in the archive (by file_path) — idempotent
  - Registers new files with status='PENDING' and basic fs metadata
  - Logs an INGEST event for every new file
  - dry_run() lists what WOULD be ingested, zero DB changes

What it does NOT do:
  - Hash files (that's Sentinel)
  - Read tags (that's Scholar)
  - Move / rename files
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from pathlib import Path

from ..config import AUDIO_EXTENSIONS
from ..context import RunContext, StageResult, elision
from ..db import drop_validation_issues, upsert_archive
from .base import BaseStage, StageError

logger = logging.getLogger(__name__)


def _utc_mtime(path: Path) -> str:
    ts = os.path.getmtime(path)
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def _scan_inbox(inbox: Path) -> list[Path]:
    """Walk inbox, return all audio files sorted by path."""
    found: list[Path] = []
    if not inbox.exists():
        return found
    for root, _dirs, files in os.walk(inbox):
        for fname in files:
            p = Path(root) / fname
            if p.suffix.lower() in AUDIO_EXTENSIONS:
                found.append(p)
    return sorted(found)


def _known_paths(conn) -> set[str]:  # type: ignore[type-arg]
    """Return the set of file_path strings already in the archive.

    A DELETED row is history, not a claim on its old path. The tribute stage
    now unlinks junk in place and keeps the row, so a later download at the
    same path must be judged as new -- by the deny list, if it is the same
    audio, or on its own merits if it is a different recording
    (CodeRabbit, #368).

    `status` is nullable: the column has a DEFAULT, not NOT NULL, and an upsert
    that omits it writes NULL. A NULL row is not DELETED, so its path is still
    taken; spelling only `status <> 'DELETED'` drops it and intake would treat
    a second file at the same path as new (CodeRabbit, #368).
    """
    rows = conn.execute(
        "SELECT file_path FROM archive WHERE status IS NULL OR status <> 'DELETED'"
    ).fetchall()
    return {row["file_path"] for row in rows}


class IngestStage(BaseStage):
    """
    Stage 1 — Ingest inbox audio files into the archive.
    """

    @classmethod
    def plan_candidates(cls, conn, cfg) -> tuple[int, str]:
        """INBOX files with no archive row — the ones ingest would add.

        Counted from the filesystem, not from archive rows: a file that has
        never been scanned has no row yet, so a row count reports 0 while
        the inbox is full. That is exactly what the first version did.

        The SECOND version over-corrected into `waiting + pending`, which
        breaks the planner's contract -- "items this stage would act on" --
        in both directions at once. run() skips every path already in the
        archive, so the PENDING rows are not work; and on 2026-09-01 all
        10,489 of them were files still sitting in INBOX, so they were
        already inside `waiting` and were added to themselves. The preview
        offered 30,257 for a run that ingested 9,279.

        Nothing it said was false -- there really were 19,768 files in
        INBOX and 10,489 PENDING rows. Only the sum meant nothing, and the
        sum is the number a person reads.

        So: ask the same question run() asks, with the same definition of
        "known", and report the overlap rather than folding it in.
        """
        inbox = getattr(cfg, "inbox", None)
        if inbox is None or not Path(inbox).exists():
            return 0, "INBOX does not exist — nothing to ingest"

        found = _scan_inbox(Path(inbox))
        known = _known_paths(conn)
        new_files = sum(1 for p in found if str(p) not in known)
        already = len(found) - new_files

        if already:
            return new_files, (
                f"new files in INBOX ({new_files}); "
                f"{already} already have rows and would be skipped"
            )
        return new_files, "new files in INBOX"

    NAME = "ingest"

    # ── Validate ──────────────────────────────────────────────────────────────

    def validate(self, ctx: RunContext) -> None:
        if not ctx.inbox.exists():
            raise StageError(
                f"Inbox directory does not exist: {ctx.inbox}\n"
                f"Create it or set MUSAEUS_INBOX to an existing path."
            )

    # ── Dry run ───────────────────────────────────────────────────────────────

    def dry_run(self, ctx: RunContext) -> StageResult:
        result = self._make_result(dry_run=True)
        known = _known_paths(ctx.conn)
        candidates = _scan_inbox(ctx.inbox)

        new_files: list[Path] = []
        for p in candidates:
            result.files_processed += 1
            if str(p) in known:
                result.files_skipped += 1
                continue
            new_files.append(p)
            result.files_changed += 1

        if new_files:
            result.notes.append(f"Would ingest {len(new_files)} new file(s):")
            for p in new_files[:20]:
                result.notes.append(f"  + {p.relative_to(ctx.inbox)}")
            if len(new_files) > 20:
                result.notes.append(f"  {elision(len(new_files) - 20)}")
        else:
            result.notes.append("No new audio files found in inbox.")

        ctx.record_stage(result)
        return result

    # ── Run ───────────────────────────────────────────────────────────────────

    def verify_effect(self, ctx: RunContext, result: StageResult) -> list[str]:
        """A file ingest says it took in must have a row AND still be there.

        Ingest is the front door: it creates the row every later stage
        works from. A row whose file is already gone means the rest of the
        run is operating on a path that will fail at the first read, and
        the failure surfaces stages later wearing someone else's name.
        """
        rows = ctx.conn.execute(
            """
            SELECT a.file_path FROM archive a
              JOIN events e ON e.file_path = a.file_path
             WHERE e.run_id = ? AND e.event_type IN ('INGEST')
             ORDER BY e.id DESC LIMIT 10
            """,
            (ctx.run_id,),
        ).fetchall()
        if not rows:
            return []
        missing = [Path(r["file_path"]).name for r in rows if not Path(r["file_path"]).exists()]
        if not missing:
            return []
        return [
            f"{len(missing)} of {len(rows)} ingested file(s) are already gone: "
            f"{', '.join(missing[:3])}"
        ]

    def run(self, ctx: RunContext) -> StageResult:
        result = self._make_result(dry_run=False)
        known = _known_paths(ctx.conn)
        candidates = _scan_inbox(ctx.inbox)

        _COMMIT_EVERY = 100

        for path in candidates:
            result.files_processed += 1
            path_str = str(path)

            if path_str in known:
                result.files_skipped += 1
                logger.debug("skip (known): %s", path.name)
                continue

            try:
                stat = path.stat()
                # Build the complete replacement row BEFORE touching the
                # tombstone: _utc_mtime() reads the file again, and a file
                # that vanished in between would otherwise leave the DELETED
                # row deleted with nothing put back (CodeRabbit, #368).
                row = {
                    "file_path": path_str,
                    "filename": path.name,
                    "ext": path.suffix.lower(),
                    "size_bytes": stat.st_size,
                    "last_modified": _utc_mtime(path),
                    "status": "PENDING",
                }
                # A DELETED row is history, not a claim on the path. Drop it
                # before re-ingesting: upsert_archive preserves omitted
                # columns, so the tombstone's audio_hash, duration and tags
                # would otherwise describe the NEW recording and Sentinel
                # would preload the old identity (CodeRabbit, #368). Its
                # validation rows describe the old file too, so they go with it.
                drop_validation_issues(ctx.conn, path_str)
                ctx.conn.execute(
                    "DELETE FROM archive WHERE file_path = ? AND status = 'DELETED'",
                    (path_str,),
                )
                upsert_archive(ctx.conn, row)
                ctx.log_event(
                    "INGEST",
                    file_path=path_str,
                    stage=self.NAME,
                    note=f"size={stat.st_size}",
                )
                result.files_changed += 1
                logger.info("ingested: %s", path.name)

            except OSError as exc:
                result.files_errored += 1
                result.errors.append(f"{path.name}: {exc}")
                logger.warning("ingest error: %s — %s", path.name, exc)

            if result.files_processed % _COMMIT_EVERY == 0:
                ctx.conn.commit()
                logger.info("[ingest] checkpoint %d files", result.files_processed)

        if result.files_errored > 0:
            result.success = False

        ctx.record_stage(result)
        return result
