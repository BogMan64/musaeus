#!/usr/bin/env python3
"""MUSAEUS — Health report that separates today's problems from history.

The 2026-12-08 audit found `validation_issues` held 99,413 rows of which
92,389 pointed at files that no longer existed: 12,860 of them were the
"errors" the report led with, and not one of those files was still on disk.
The old report counted rows and never asked the catalogue whether the file
was still there, so it presented a graveyard as if it were the library.

Three numbers, deliberately:

  active — a live issue that still needs action: every error, and every
           warning not marked accepted. This is what the report counts as
           problems.
  accepted — a live warning a person marked accepted, with a reason, in
           `accepted_warnings` keyed by audio hash and issue. Not a problem.
  stale  — a row whose path left the catalogue (moved, deleted, purged).
           Kept, shown, and named as history, because silently hiding it
           would be the opposite failure: the table still needs cleaning,
           and the operator should see how much of it there is.

Errors can never be accepted: the accepted query asks for severity
'warning', so an error stays active even if an accepted row exists.

`collect()` returns the numbers; `render()` prints them. Both take a
connection so a test can hand in a temp database.
"""

from __future__ import annotations

from pathlib import Path

from .db import (
    ACCEPTED_ISSUES,
    ACTIVE_ISSUES,
    LIVE_ISSUES,
    RETIRED_ISSUE_CODES,
    STALE_ISSUES,
)


def _grouped_rows(conn, relation):
    return conn.execute(
        f"""
        SELECT v.issue, v.severity, COUNT(*) AS n,
               MIN(v.checked_at) AS oldest, MAX(v.checked_at) AS newest,
               CAST(julianday('now') - julianday(MAX(v.checked_at)) AS INTEGER) AS age_days
          FROM {relation}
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
    """The health numbers, split into active, accepted and history."""
    active = _grouped_rows(conn, ACTIVE_ISSUES)
    accepted = _grouped_rows(conn, ACCEPTED_ISSUES)
    stale = _stale_rows(conn)
    worst = conn.execute(
        f"""
        SELECT v.file_path, COUNT(*) AS n
          FROM {ACTIVE_ISSUES}
         GROUP BY v.file_path
         ORDER BY n DESC
         LIMIT 10
        """
    ).fetchall()
    live_paths = conn.execute(f"SELECT COUNT(DISTINCT v.file_path) FROM {LIVE_ISSUES}").fetchone()[
        0
    ]
    active_paths = conn.execute(
        f"SELECT COUNT(DISTINCT v.file_path) FROM {ACTIVE_ISSUES}"
    ).fetchone()[0]
    accepted_paths = conn.execute(
        f"SELECT COUNT(DISTINCT v.file_path) FROM {ACCEPTED_ISSUES}"
    ).fetchone()[0]
    checked = conn.execute(
        f"SELECT MIN(v.checked_at), MAX(v.checked_at) FROM {LIVE_ISSUES}"
    ).fetchone()

    active_total = sum(r["n"] for r in active)
    accepted_total = sum(r["n"] for r in accepted)
    active_errors = sum(r["n"] for r in active if r["severity"] == "error")
    active_warnings = sum(r["n"] for r in active if r["severity"] == "warning")
    return {
        "live": active,  # kept name: the rows still needing action
        "active": active,
        "accepted": accepted,
        "stale": stale,
        "worst": worst,
        "live_total": active_total + accepted_total,
        "live_paths": live_paths,
        "live_errors": active_errors,
        "live_warnings": active_warnings + accepted_total,
        "active_total": active_total,
        "active_paths": active_paths,
        "active_errors": active_errors,
        "active_warnings": active_warnings,
        "accepted_total": accepted_total,
        "accepted_paths": accepted_paths,
        "stale_total": sum(r["n"] for r in stale),
        "live_oldest": checked[0],
        "live_newest": checked[1],
    }


def render(d: dict) -> str:
    """The report as text. Active issues lead; accepted and stale are named."""
    out = ["", "Musaeus Health Report"]
    out.append(
        f"  Live issues : {d['live_total']:,} on {d['live_paths']:,} file(s)"
        "   ← still attached to a catalogued file"
    )
    out.append(
        f"    Active    : {d['active_total']:,} on {d['active_paths']:,} file(s)"
        "   ← what this report counts as problems"
    )
    out.append(f"      Errors    : {d['active_errors']:,}")
    out.append(f"      Warnings  : {d['active_warnings']:,}")
    out.append(
        f"    Accepted  : {d['accepted_total']:,} on {d['accepted_paths']:,} file(s)"
        "   (warnings marked accepted with a reason; not a problem)"
    )
    out.append(
        f"  Stale rows  : {d['stale_total']:,}"
        "   (file no longer in the catalogue — history, not a problem)"
    )
    if d["live_oldest"]:
        out.append(f"  Checked     : {d['live_oldest']} .. {d['live_newest']}")

    if d["active"]:
        out.append("")
        out.append("  Active issue breakdown:")
        for r in d["active"]:
            icon = "✗" if r["severity"] == "error" else "⚠"
            retired = "  (retired check)" if r["issue"] in RETIRED_ISSUE_CODES else ""
            age = "" if r["age_days"] is None else f"  {r['age_days']}d old"
            out.append(f"    {icon} {r['issue']:<24} {r['n']:>6}{age}{retired}")

    if d["accepted"]:
        out.append("")
        out.append("  Accepted warnings (not counted as problems):")
        for r in d["accepted"]:
            age = "" if r["age_days"] is None else f"  {r['age_days']}d old"
            out.append(f"    ✓ {r['issue']:<24} {r['n']:>6}{age}")

    if d["worst"]:
        out.append("")
        out.append("  Files with most active issues (top 10):")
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
