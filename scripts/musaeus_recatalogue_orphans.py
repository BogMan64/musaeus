#!/usr/bin/env python3
"""
MUSAEUS -- re-catalogue the master files that have no archive row.

On 2026-12-14 the masters held 8,094 audio files and `archive` held 7,974
rows: 121 files had no row, and 1 CATALOGUED row pointed at a file that was
gone. Each of the 121 is unique audio (none is an exact copy of a catalogued
file), so the clean outcome is one row per file: add the 121, close the ghost.

This script does exactly that, and nothing else:

  * a file under the masters (Libraries/ALAC-Archival) with no row is built
    with musaeus.rebuild_from_disk.row_for_file -- the same row builder a
    full rebuild uses, tags, ffprobe data and decoded-audio hash included;
  * a CATALOGUED row under the masters whose file is gone is closed only
    when its audio is in no other row, no `duplicates` row refers to it, and
    every check is made again inside the write transaction. Its tier baseline
    and validation rows go with it, as the hand-close script does.

It never moves, renames or deletes an audio file. It writes the catalogue
only.

Dry run by default: it builds every row (hashes included) and prints the
plan. Nothing is written. --execute backs up the database, holds the masters
lock, re-checks the plan, and writes it in one transaction; it also writes a
JSONL journal under RUNS/reports.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from musaeus.config import AUDIO_EXTENSIONS, MusicConfig, get_config  # noqa: E402
from musaeus.db import drop_validation_issues, log_event, open_db  # noqa: E402
from musaeus.masters_lock import EXIT_BUSY, MastersBusy, masters_lock  # noqa: E402
from musaeus.rebuild_from_disk import insert_row, row_for_file  # noqa: E402

TAG = "recatalogue-orphans"


class PlanChanged(RuntimeError):
    """The disk or the catalogue no longer matches the plan that was shown."""


def _read_only(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def master_files(cfg: MusicConfig) -> list[Path]:
    """Every audio file under the masters, in the same order a rebuild uses."""
    return sorted(
        p
        for p in cfg.alac_archive.rglob("*")
        if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS and "_history" not in p.parts
    )


def missing_file_rows(conn: sqlite3.Connection, cfg: MusicConfig) -> list[sqlite3.Row]:
    """CATALOGUED rows under the masters whose file is gone."""
    rows = conn.execute(
        "SELECT id, file_path, audio_hash, artist, title, size_bytes "
        "FROM archive WHERE status = 'CATALOGUED' ORDER BY file_path"
    ).fetchall()
    return [
        r
        for r in rows
        if Path(r["file_path"]).is_relative_to(cfg.alac_archive)
        and not Path(r["file_path"]).exists()
    ]


def close_blocker(conn: sqlite3.Connection, ghost: sqlite3.Row) -> str:
    """Why this missing-file row must stay, or "" when it is safe to close.

    Safe means: nothing else in the catalogue refers to it, and its audio is
    in no other row. If a file in this plan brings the audio back, closing
    the old row still leaves one row for that audio.
    """
    if conn.execute("SELECT 1 FROM duplicates WHERE archive_id = ?", (ghost["id"],)).fetchone():
        return "a duplicates row refers to it"
    h = ghost["audio_hash"] or ""
    if not h:
        return "no audio hash, so its safety cannot be proved"
    other = conn.execute(
        "SELECT file_path FROM archive WHERE audio_hash = ? AND id <> ? LIMIT 1",
        (h, ghost["id"]),
    ).fetchone()
    if other:
        return f"its audio is still catalogued at {other[0]}"
    return ""


def build_plan(cfg: MusicConfig, conn: sqlite3.Connection) -> dict[str, Any]:
    """Work out every row to add and every ghost to close. Writes nothing."""
    files = master_files(cfg)
    known = {r[0] for r in conn.execute("SELECT file_path FROM archive")}
    orphan_paths = {str(p) for p in files if str(p) not in known}
    now = datetime.now(tz=timezone.utc).isoformat(timespec="seconds")

    rows: list[dict[str, Any]] = []
    errors: list[str] = []
    for path in sorted(Path(p) for p in orphan_paths):
        try:
            row, read_errors = row_for_file(path, cfg, now=now)
        except Exception as exc:
            errors.append(f"{path}: {exc}")
            continue
        rows.append(row)
        errors.extend(read_errors)

    existing = {
        r[0]
        for r in conn.execute("SELECT audio_hash FROM archive WHERE audio_hash IS NOT NULL")
        if r[0]
    }
    already = [r for r in rows if r.get("audio_hash") in existing]

    by_hash: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        h = r.get("audio_hash")
        if h:
            by_hash.setdefault(h, []).append(r)
    shared = {h: group for h, group in by_hash.items() if len(group) > 1}

    missing = missing_file_rows(conn, cfg)
    to_close: list[sqlite3.Row] = []
    kept: list[tuple[sqlite3.Row, str]] = []
    for ghost in missing:
        why = close_blocker(conn, ghost)
        if why:
            kept.append((ghost, why))
        else:
            to_close.append(ghost)

    return {
        "files": files,
        "row_count": len(known),
        "orphan_paths": orphan_paths,
        "rows": rows,
        "errors": errors,
        "already": already,
        "shared": shared,
        "missing": missing,
        "to_close": to_close,
        "kept": kept,
    }


def _relative(path: str, root: Path) -> str:
    try:
        return str(Path(path).relative_to(root))
    except ValueError:
        return path


def _mmss(seconds: Any) -> str:
    if not seconds:
        return "?"
    s = int(round(float(seconds)))
    return f"{s // 60}:{s % 60:02d}"


def _mb(size: Any) -> str:
    return f"{(size or 0) / (1024 * 1024):.1f} MB"


def report(plan: dict[str, Any], cfg: MusicConfig) -> None:
    print()
    print("  MUSAEUS -- re-catalogue the files that have no catalogue row")
    print(f"  catalogue : {cfg.db_path}")
    print(f"  masters   : {cfg.alac_archive}")
    print()
    print(f"  audio files on disk : {len(plan['files']):,}")
    print(f"  catalogue rows      : {plan['row_count']:,}")
    print(f"  files with no row   : {len(plan['orphan_paths']):,}")
    print(f"  rows with no file   : {len(plan['missing']):,}")
    print()

    if plan["rows"]:
        print(f"  Files to add ({len(plan['rows'])}):")
        for i, row in enumerate(plan["rows"], 1):
            print(f"  {i:>3}. {_relative(row['file_path'], cfg.alac_archive)}")
            print(
                f"       {row.get('artist') or '?'} - {row.get('title') or '?'}"
                f" | {_mmss(row.get('duration'))} | {_mb(row.get('size_bytes'))}"
                f" | {row.get('status')} | audio {str(row.get('audio_hash') or 'none')[:12]}"
            )
        print()

    if plan["already"]:
        print(
            f"  WARNING -- {len(plan['already'])} file(s) carry audio a catalogue row already has:"
        )
        for row in plan["already"]:
            print(f"    {_relative(row['file_path'], cfg.alac_archive)}")
    else:
        print("  Audio already in the catalogue: none.")

    if plan["shared"]:
        n = sum(len(group) for group in plan["shared"].values())
        print(f"  WARNING -- {n} file(s) in this plan share audio with each other:")
        for group in plan["shared"].values():
            for row in group:
                print(f"    {_relative(row['file_path'], cfg.alac_archive)}")
    else:
        print("  Audio shared between files in this plan: none.")

    if plan["to_close"]:
        print()
        print(f"  Rows to close ({len(plan['to_close'])}):")
        for ghost in plan["to_close"]:
            print(
                f"  id {ghost['id']} | {_relative(ghost['file_path'], cfg.alac_archive)}"
                f"\n       {ghost['artist'] or '?'} - {ghost['title'] or '?'}"
                f" | {_mb(ghost['size_bytes'])} | the file is gone"
            )
            print(
                "       Its audio is in no other row. Its tier baseline and validation rows go too."
            )
    else:
        print()
        print("  Rows to close: none.")

    if plan["kept"]:
        print()
        print(f"  Rows kept ({len(plan['kept'])}):")
        for ghost, why in plan["kept"]:
            print(
                f"  id {ghost['id']} | {_relative(ghost['file_path'], cfg.alac_archive)}"
                f" | kept: {why}"
            )

    if plan["errors"]:
        print()
        print(f"  Read warnings ({len(plan['errors'])}):")
        for error in plan["errors"]:
            print(f"    {error}")


def recheck(cfg: MusicConfig, conn: sqlite3.Connection, plan: dict[str, Any]) -> None:
    """Refuse to write a plan the disk or the catalogue has moved on from."""
    known = {r[0] for r in conn.execute("SELECT file_path FROM archive")}
    current = {str(p) for p in master_files(cfg) if str(p) not in known}
    if current != plan["orphan_paths"]:
        raise PlanChanged(
            "the files with no row changed since the plan was made "
            f"({len(plan['orphan_paths'])} planned, {len(current)} now); run the dry run again"
        )
    if len(plan["rows"]) != len(plan["orphan_paths"]):
        raise PlanChanged("a file could not be read, so no row was built for it")

    now_missing = {r["id"]: r for r in missing_file_rows(conn, cfg)}
    for ghost in plan["to_close"]:
        current = now_missing.get(ghost["id"])
        if current is None:
            raise PlanChanged(f"row {ghost['id']} no longer points at a missing file")
        why = close_blocker(conn, current)
        if why:
            raise PlanChanged(f"row {ghost['id']} now has a reason to keep: {why}")


def close_ghost(conn: sqlite3.Connection, ghost: sqlite3.Row, run_id: str) -> None:
    log_event(
        conn,
        run_id=run_id,
        event_type="GHOST_ROW_CLOSED",
        file_path=ghost["file_path"],
        old_value="CATALOGUED",
        stage=TAG,
        note="CATALOGUED row whose file is gone; its audio is in no other row",
    )
    conn.execute("DELETE FROM archive_tier_hashes WHERE path = ?", (ghost["file_path"],))
    drop_validation_issues(conn, ghost["file_path"])
    conn.execute("DELETE FROM archive WHERE id = ?", (ghost["id"],))


def write_journal(cfg: MusicConfig, plan: dict[str, Any], run_id: str) -> Path:
    path = cfg.runs_root / "reports" / f"recatalogue_orphans_{run_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {
                    "run_id": run_id,
                    "action": "summary",
                    "rows_added": len(plan["rows"]),
                    "rows_closed": len(plan["to_close"]),
                }
            )
            + "\n"
        )
        for row in plan["rows"]:
            f.write(
                json.dumps(
                    {
                        "run_id": run_id,
                        "action": "add_row",
                        "file_path": row["file_path"],
                        "audio_hash": row.get("audio_hash"),
                    }
                )
                + "\n"
            )
        for ghost in plan["to_close"]:
            f.write(
                json.dumps(
                    {
                        "run_id": run_id,
                        "action": "close_row",
                        "id": ghost["id"],
                        "file_path": ghost["file_path"],
                        "audio_hash": ghost["audio_hash"],
                    }
                )
                + "\n"
            )
    return path


def apply_plan(cfg: MusicConfig, plan: dict[str, Any]) -> int:
    """Write the plan. The caller holds the masters lock exclusively."""
    stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_id = f"{TAG}_{stamp}_{uuid.uuid4().hex[:6]}"
    conn = open_db(cfg.db_path)
    try:
        backup = cfg.db_history_dir / f"musaeus_pre_{run_id}.db"
        if backup.exists():
            print(f"  NOT RUN: backup already exists: {backup}", file=sys.stderr)
            return 1
        with sqlite3.connect(str(cfg.db_path)) as src, sqlite3.connect(str(backup)) as dst:
            src.backup(dst)

        try:
            conn.execute("BEGIN IMMEDIATE")
            recheck(cfg, conn, plan)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(archive)")}
            for row in plan["rows"]:
                insert_row(conn, "archive", row, cols)
                log_event(
                    conn,
                    run_id=run_id,
                    event_type="RECATALOGUED",
                    file_path=row["file_path"],
                    new_value="CATALOGUED",
                    stage=TAG,
                    note="file was on disk with no catalogue row",
                )
            for ghost in plan["to_close"]:
                close_ghost(conn, ghost, run_id)
            conn.commit()
        except PlanChanged as exc:
            conn.rollback()
            print(f"  NOT RUN: {exc}", file=sys.stderr)
            return 1
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.close()

    journal = write_journal(cfg, plan, run_id)
    print()
    print(f"  added rows  : {len(plan['rows'])}")
    print(f"  closed rows : {len(plan['to_close'])}")
    print(f"  backup      : {backup}")
    print(f"  journal     : {journal}")
    print("  No audio file was moved, renamed or deleted.")
    return 0


def _run(cfg: MusicConfig, *, execute: bool) -> int:
    conn = _read_only(cfg.db_path)
    try:
        plan = build_plan(cfg, conn)
    finally:
        conn.close()

    report(plan, cfg)
    print()
    print("  No audio file is moved, renamed or deleted.")
    if not execute:
        print("  [DRY RUN] nothing written; rerun with --execute to apply this plan.")
        return 0
    return apply_plan(cfg, plan)


def main(argv: list[str] | None = None, *, cfg: MusicConfig | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Add catalogue rows for master files that have none, and close ghost rows."
    )
    ap.add_argument("--execute", action="store_true", help="write the plan (default: dry run)")
    args = ap.parse_args(argv)
    cfg = cfg or get_config()

    if not cfg.db_path.is_file():
        print(f"  NOT RUN: database not found: {cfg.db_path}", file=sys.stderr)
        return 1
    if not cfg.alac_archive.is_dir():
        print(f"  NOT RUN: masters folder not found: {cfg.alac_archive}", file=sys.stderr)
        return 1

    what = "musaeus recatalogue-orphans" + (" --execute" if args.execute else "")
    try:
        with masters_lock(cfg.runs_root, exclusive=args.execute, what=what):
            return _run(cfg, execute=args.execute)
    except MastersBusy as exc:
        print(f"  NOT RUN: {exc}", file=sys.stderr)
        return EXIT_BUSY


if __name__ == "__main__":
    raise SystemExit(main())
