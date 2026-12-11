#!/usr/bin/env python3
"""MUSAEUS — Health report that separates today's problems from history.

The 2026-12-08 audit found `validation_issues` held 99,413 rows of which
92,389 pointed at files that no longer existed: 12,860 of them were the
"errors" the report led with, and not one of those files was still on disk.
The old report counted rows and never asked the catalogue whether the file
was still there, so it presented a graveyard as if it were the library.

Two numbers, deliberately:

  live   — an issue whose file_path is still in `archive`. This is the only
           count that describes the library now, and the only one allowed
           to appear as a problem.
  stale  — a row whose path left the catalogue (moved, deleted, purged).
           Kept, shown, and named as history, because silently hiding it
           would be the opposite failure: the table still needs cleaning,
           and the operator should see how much of it there is.

`collect()` returns the numbers; `render()` prints them. Both take a
connection so a test can hand in a temp database.
"""

from __future__ import annotations

from pathlib import Path

from .db import LIVE_ISSUES, RETIRED_ISSUE_CODES, STALE_ISSUES


def _live_rows(conn):
    return conn.execute(
        f"""
        SELECT v.issue, v.severity, COUNT(*) AS n,
               MIN(v.checked_at) AS oldest, MAX(v.checked_at) AS newest,
               CAST(julianday('now') - julianday(MAX(v.checked_at)) AS INTEGER) AS age_days
          FROM {LIVE_ISSUES}
         GROUP BY v.issue, v.severity
         ORDER BY n DESC
        """
    ).fetchall()


def _stale_rows(conn):
    return conn.execute(
        f"""
        SELECT v.issue, COUNT(*) AS n,
               CAST(julianday('now') - julianday(MAX(v.checked_at)) AS INTEGER) AS age_days
          FROM {STALE_ISSUES}
         WHERE a.id IS NULL
         GROUP BY v.issue
         ORDER BY n DESC
        """
    ).fetchall()


def collect(conn) -> dict:
    """The health numbers, split into what is true now and what is history."""
    live = _live_rows(conn)
    stale = _stale_rows(conn)
    worst = conn.execute(
        f"""
        SELECT v.file_path, COUNT(*) AS n
          FROM {LIVE_ISSUES}
         GROUP BY v.file_path
         ORDER BY n DESC
         LIMIT 10
        """
    ).fetchall()
    live_paths = conn.execute(f"SELECT COUNT(DISTINCT v.file_path) FROM {LIVE_ISSUES}").fetchone()[
        0
    ]

    live_total = sum(r["n"] for r in live)
    return {
        "live": live,
        "stale": stale,
        "worst": worst,
        "live_total": live_total,
        "live_paths": live_paths,
        "live_errors": sum(r["n"] for r in live if r["severity"] == "error"),
        "live_warnings": sum(r["n"] for r in live if r["severity"] == "warning"),
        "stale_total": sum(r["n"] for r in stale),
        "live_oldest": min((r["oldest"] for r in live), default=None),
        "live_newest": max((r["newest"] for r in live), default=None),
    }


def render(d: dict) -> str:
    """The report as text. Live issues lead; stale rows are named as stale."""
    out = ["", "Musaeus Health Report"]
    out.append(
        f"  Live issues : {d['live_total']:,} on {d['live_paths']:,} file(s)"
        "   ← what this report counts"
    )
    out.append(f"    Errors    : {d['live_errors']:,}")
    out.append(f"    Warnings  : {d['live_warnings']:,}")
    out.append(
        f"  Stale rows  : {d['stale_total']:,}"
        "   (file no longer in the catalogue — history, not a problem)"
    )
    if d["live_oldest"]:
        out.append(f"  Checked     : {d['live_oldest']} .. {d['live_newest']}")

    if d["live"]:
        out.append("")
        out.append("  Live issue breakdown:")
        for r in d["live"]:
            icon = "✗" if r["severity"] == "error" else "⚠"
            retired = "  (retired check)" if r["issue"] in RETIRED_ISSUE_CODES else ""
            age = "" if r["age_days"] is None else f"  {r['age_days']}d old"
            out.append(f"    {icon} {r['issue']:<24} {r['n']:>6}{age}{retired}")

    if d["worst"]:
        out.append("")
        out.append("  Files with most live issues (top 10):")
        for r in d["worst"]:
            out.append(f"    [{r['n']}] {Path(r['file_path']).name}")

    if d["stale"]:
        out.append("")
        out.append("  Stale rows by issue (kept, not counted above):")
        for r in d["stale"]:
            age = "" if r["age_days"] is None else f"  last seen {r['age_days']}d ago"
            out.append(f"    · {r['issue']:<24} {r['n']:>6}{age}")
        out.append(
            "    Clean them with `python3 scripts/musaeus_health_cleanup.py` "
            "(dry run) — see docs/HEALTH_ISSUES.md"
        )

    out.append("")
    return "\n".join(out)
