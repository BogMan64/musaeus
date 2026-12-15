#!/usr/bin/env python3
"""MUSAEUS — Accepted health warnings.

A health warning that will never be fixed -- an old recording at a low
bitrate, a single with no album -- can be marked accepted once, with a
reason. The ruling lives in `accepted_warnings`, keyed by
(audio_hash, issue): a path is not an identity, so the ruling follows the
audio when the file moves or is renamed.

Rules:
  * a reason is required;
  * errors can never be accepted, only warnings;
  * the warning must be a current live warning for that audio when accepted.

Health still records the warning in validation_issues. Acceptance does not
hide the fact; it records that a person looked at it and ruled. Reports count
active issues separately from accepted warnings.
"""

from __future__ import annotations

import contextlib
import csv
import os
import sqlite3
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path

from .db import ACTIVE_ISSUES, log_event
from .safe_save import fsync_dir

#: Columns of the review sheet, in order. `accept` and `reason` are for the
#: person; the rest identify the warning.
SHEET_COLUMNS = (
    "accept",
    "reason",
    "audio_hash",
    "issue",
    "severity",
    "artist",
    "title",
    "album",
    "file_path",
    "checked_at",
)

#: What counts as a mark in the `accept` column (case-insensitive).
ACCEPT_MARKS = frozenset({"yes", "y", "x", "true", "1"})


def current_severity(conn: sqlite3.Connection, audio_hash: str, issue: str) -> str | None:
    """The live severity for this audio and issue: 'error', 'warning', or None.

    'error' wins if both ever appear, because an error must never be accepted.
    """
    rows = conn.execute(
        """
        SELECT DISTINCT v.severity
          FROM validation_issues v
          JOIN archive a ON a.file_path = v.file_path
         WHERE a.audio_hash = ? AND v.issue = ?
        """,
        (audio_hash, issue),
    ).fetchall()
    severities = {r[0] for r in rows}
    if "error" in severities:
        return "error"
    if "warning" in severities:
        return "warning"
    return None


def _store_accepted(
    conn: sqlite3.Connection,
    audio_hash: str,
    issue: str,
    reason: str,
    *,
    file_path: str | None,
    run_id: str | None,
) -> str:
    """Write the accepted row and its event. The caller has checked the row."""
    existing = conn.execute(
        "SELECT 1 FROM accepted_warnings WHERE audio_hash = ? AND issue = ?",
        (audio_hash, issue),
    ).fetchone()
    conn.execute(
        """
        INSERT INTO accepted_warnings (audio_hash, issue, reason, file_path, accepted_at)
        VALUES (?, ?, ?, ?, datetime('now'))
        ON CONFLICT(audio_hash, issue) DO UPDATE SET
            reason      = excluded.reason,
            file_path   = COALESCE(excluded.file_path, file_path),
            accepted_at = excluded.accepted_at
        """,
        (audio_hash, issue, reason, file_path),
    )
    if run_id:
        log_event(
            conn,
            run_id,
            "WARNING_ACCEPTED",
            file_path=file_path,
            new_value=issue,
            stage="accepted_warnings",
            note=reason,
        )
    return "updated" if existing is not None else "added"


def accept_warning(
    conn: sqlite3.Connection,
    audio_hash: str,
    issue: str,
    reason: str,
    *,
    file_path: str | None = None,
    run_id: str | None = None,
) -> str:
    """Store one accepted warning. Returns 'added' or 'updated'."""
    audio_hash = (audio_hash or "").strip()
    issue = (issue or "").strip()
    reason = (reason or "").strip()
    if not audio_hash:
        raise ValueError("audio_hash is required")
    if not issue:
        raise ValueError("issue is required")
    if not reason:
        raise ValueError("a reason is required to accept a warning")
    severity = current_severity(conn, audio_hash, issue)
    if severity == "error":
        raise ValueError(f"{issue} is an error; errors cannot be accepted")
    if severity != "warning":
        raise ValueError(f"{issue} is not a current warning for this audio")
    return _store_accepted(
        conn, audio_hash, issue, reason, file_path=file_path, run_id=run_id
    )


def review_rows(conn: sqlite3.Connection) -> tuple[list[dict[str, str]], int]:
    """Active warnings for a review sheet, and how many have no audio hash.

    One row per (audio_hash, issue) -- the key the acceptance is stored by.
    A warning on a file with no audio hash cannot be accepted and is counted
    separately rather than left to look like a broken sheet row.
    """
    rows = conn.execute(
        f"""
        SELECT a.audio_hash AS audio_hash,
               v.issue AS issue,
               v.severity AS severity,
               MIN(a.artist) AS artist,
               MIN(a.title) AS title,
               MIN(a.album) AS album,
               MIN(v.file_path) AS file_path,
               MAX(v.checked_at) AS checked_at
          FROM {ACTIVE_ISSUES}
         WHERE a.audio_hash IS NOT NULL AND TRIM(a.audio_hash) <> ''
         GROUP BY a.audio_hash, v.issue
         ORDER BY LOWER(COALESCE(MIN(a.artist), '')),
                  LOWER(COALESCE(MIN(a.title), '')),
                  v.issue
        """
    ).fetchall()
    out: list[dict[str, str]] = []
    for r in rows:
        item = dict.fromkeys(SHEET_COLUMNS, "")
        for col in SHEET_COLUMNS[2:]:
            value = r[col]
            item[col] = "" if value is None else str(value)
        out.append(item)
    without_hash = conn.execute(
        f"SELECT COUNT(*) FROM {ACTIVE_ISSUES} "
        "WHERE (a.audio_hash IS NULL OR TRIM(a.audio_hash) = '')"
    ).fetchone()[0]
    return out, int(without_hash)


def write_review_sheet(conn: sqlite3.Connection, path: Path) -> tuple[int, int]:
    """Write the review sheet as CSV. Returns (rows written, warnings with no hash)."""
    rows, without_hash = review_rows(conn)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    try:
        with open(part, "w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=SHEET_COLUMNS)
            writer.writeheader()
            writer.writerows(rows)
            fh.flush()
            os.fsync(fh.fileno())
        with open(part, newline="", encoding="utf-8") as fh:
            if len(list(csv.DictReader(fh))) != len(rows):
                raise OSError(f"{part.name} did not read back whole")
        os.replace(part, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(part)
        raise
    fsync_dir(path.parent)
    return len(rows), without_hash


def apply_sheet(
    conn: sqlite3.Connection,
    rows: Iterable[Mapping[str, object]],
    *,
    live: bool,
    run_id: str | None = None,
) -> dict:
    """Apply the marked rows of a review sheet. Returns a tally.

    Dry run unless live=True. Only rows marked in `accept` with a reason are
    considered. Errors are refused (never accepted). A warning that is no
    longer active is refused, not silently stored.
    """
    rows = list(rows)
    if run_id is None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        run_id = f"warning_accept_{stamp}"
    tally: dict = {
        "rows": len(rows),
        "marked": 0,
        "accepted": 0,
        "already_accepted": 0,
        "not_marked": 0,
        "skipped_no_reason": 0,
        "skipped_no_key": 0,
        "duplicates": 0,
        "refused_error": 0,
        "refused_not_current": 0,
        "problems": [],
    }
    seen: set[tuple[str, str]] = set()
    for index, row in enumerate(rows, start=2):
        mark = str(row.get("accept") or "").strip().lower()
        if mark not in ACCEPT_MARKS:
            tally["not_marked"] += 1
            continue
        tally["marked"] += 1
        audio_hash = str(row.get("audio_hash") or "").strip()
        issue = str(row.get("issue") or "").strip()
        reason = str(row.get("reason") or "").strip()
        if not audio_hash or not issue:
            tally["skipped_no_key"] += 1
            tally["problems"].append(
                f"row {index}: marked accepted, but audio_hash or issue is blank"
            )
            continue
        key = (audio_hash, issue)
        if key in seen:
            tally["duplicates"] += 1
            continue
        seen.add(key)
        if not reason:
            tally["skipped_no_reason"] += 1
            tally["problems"].append(f"row {index}: {issue} is marked accepted but has no reason")
            continue
        severity = current_severity(conn, audio_hash, issue)
        if severity == "error":
            tally["refused_error"] += 1
            tally["problems"].append(f"row {index}: {issue} is an error; errors cannot be accepted")
            continue
        if severity != "warning":
            tally["refused_not_current"] += 1
            tally["problems"].append(
                f"row {index}: {issue} is not a current warning for that audio"
            )
            continue
        existing = conn.execute(
            "SELECT reason FROM accepted_warnings WHERE audio_hash = ? AND issue = ?",
            key,
        ).fetchone()
        if existing is not None and str(existing[0] or "").strip() == reason:
            tally["already_accepted"] += 1
            continue
        if live:
            file_path = str(row.get("file_path") or "").strip() or None
            _store_accepted(
                conn, audio_hash, issue, reason, file_path=file_path, run_id=run_id
            )
        tally["accepted"] += 1
    if live:
        conn.commit()
    return tally
