"""Accepted health warnings: a reason, keyed by audio hash and issue.

A warning that will never be fixed can be marked accepted. The ruling is
stored by (audio_hash, issue) so it follows the audio across a move, and a
reason is required. Errors can never be accepted. Reports count active
issues separately from accepted warnings. The review-sheet scripts generate
the sheet and apply only the rows a person marked.
"""

from __future__ import annotations

import csv
import importlib.util
import re
import sqlite3
import sys
from pathlib import Path

import pytest

from musaeus.accepted_warnings import (
    SHEET_COLUMNS,
    accept_warning,
    apply_sheet,
    write_review_sheet,
)
from musaeus.config import MusicConfig
from musaeus.console import Console
from musaeus.context import RunContext
from musaeus.db import (
    drop_validation_issues,
    open_db,
    repath_validation_issues,
    upsert_archive,
)
from musaeus.health_report import collect, render
from musaeus.stages.health import HealthStage

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "health_review"))

import apply_warning_sheet  # noqa: E402
import write_warning_sheet  # noqa: E402

_REPORT_SPEC = importlib.util.spec_from_file_location(
    "musaeus_report_accepted_warnings", REPO / "scripts" / "musaeus_report.py"
)
report = importlib.util.module_from_spec(_REPORT_SPEC)
_REPORT_SPEC.loader.exec_module(report)

H1 = "a" * 64
H2 = "b" * 64
H3 = "c" * 64


def _add_audio(conn, path: str, audio_hash: str | None, **over: object) -> None:
    row = {
        "file_path": path,
        "audio_hash": audio_hash,
        "status": "CATALOGUED",
        "title": "Test Song",
        "artist": "Test Artist",
        "album": "Test Album",
        "genre": "Rock",
        "year": "2023",
        "duration": 200.0,
        "bitrate": 320000,
        "codec": "mp3",
        "ext": ".mp3",
    }
    row.update(over)
    upsert_archive(conn, row)


def _add_issue(conn, path: str, issue: str, severity: str = "warning") -> None:
    conn.execute(
        "INSERT INTO validation_issues (file_path, issue, severity) VALUES (?,?,?)",
        (path, issue, severity),
    )


class _FakeConfig:
    def __init__(self, root: Path) -> None:
        self.vault_root = root
        self.inbox = root / "INBOX"
        self.alac_library = root / "ALAC-Library"
        self.db_path = root / "musaeus.db"


# ── the table and the helper ──────────────────────────────────────────────────


def test_the_table_is_keyed_by_audio_hash_and_issue(tmp_path) -> None:
    conn = open_db(tmp_path / "musaeus.db")
    info = sorted(conn.execute("PRAGMA table_info(accepted_warnings)"), key=lambda r: r[5])
    assert [r[1] for r in info if r[5]] == ["audio_hash", "issue"]


def test_accept_stores_hash_issue_and_reason(tmp_path) -> None:
    conn = open_db(tmp_path / "musaeus.db")
    _add_audio(conn, "/vault/a.m4a", H1)
    _add_issue(conn, "/vault/a.m4a", "MISSING_ALBUM")

    assert accept_warning(conn, H1, "MISSING_ALBUM", "single, no album") == "added"

    stored = conn.execute(
        "SELECT audio_hash, issue, reason FROM accepted_warnings"
    ).fetchone()
    assert tuple(stored) == (H1, "MISSING_ALBUM", "single, no album")
    # The warning row itself is still there: acceptance does not hide it.
    assert conn.execute("SELECT COUNT(*) FROM validation_issues").fetchone()[0] == 1

    assert accept_warning(conn, H1, "MISSING_ALBUM", "still a single") == "updated"
    rows = conn.execute("SELECT audio_hash, issue, reason FROM accepted_warnings").fetchall()
    assert [tuple(r) for r in rows] == [(H1, "MISSING_ALBUM", "still a single")]


def test_a_reason_is_required(tmp_path) -> None:
    conn = open_db(tmp_path / "musaeus.db")
    _add_audio(conn, "/vault/a.m4a", H1)
    _add_issue(conn, "/vault/a.m4a", "MISSING_ALBUM")

    with pytest.raises(ValueError, match="reason"):
        accept_warning(conn, H1, "MISSING_ALBUM", "   ")
    assert conn.execute("SELECT COUNT(*) FROM accepted_warnings").fetchone()[0] == 0

    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO accepted_warnings (audio_hash, issue, reason) VALUES (?,?,?)",
            (H1, "MISSING_ALBUM", "  "),
        )


def test_an_error_cannot_be_accepted(tmp_path) -> None:
    conn = open_db(tmp_path / "musaeus.db")
    _add_audio(conn, "/vault/bad.m4a", H1)
    _add_issue(conn, "/vault/bad.m4a", "ZERO_DURATION", "error")

    with pytest.raises(ValueError, match="errors cannot be accepted"):
        accept_warning(conn, H1, "ZERO_DURATION", "wanted to")
    assert conn.execute("SELECT COUNT(*) FROM accepted_warnings").fetchone()[0] == 0


def test_only_a_current_warning_can_be_accepted(tmp_path) -> None:
    conn = open_db(tmp_path / "musaeus.db")
    _add_audio(conn, "/vault/a.m4a", H1)

    with pytest.raises(ValueError, match="not a current warning"):
        accept_warning(conn, H1, "MISSING_ALBUM", "no such warning")


# ── keyed by audio, not path ──────────────────────────────────────────────────


def test_acceptance_follows_the_audio_across_a_move(tmp_path) -> None:
    conn = open_db(tmp_path / "musaeus.db")
    _add_audio(conn, "/vault/old/a.m4a", H1)
    _add_issue(conn, "/vault/old/a.m4a", "MISSING_ALBUM")
    accept_warning(conn, H1, "MISSING_ALBUM", "single")

    conn.execute(
        "UPDATE archive SET file_path = ? WHERE file_path = ?",
        ("/vault/new/a.m4a", "/vault/old/a.m4a"),
    )
    repath_validation_issues(conn, "/vault/old/a.m4a", "/vault/new/a.m4a")
    conn.commit()

    d = collect(conn)
    assert d["active_total"] == 0
    assert d["accepted_total"] == 1
    assert d["live_total"] == 1
    text = render(d)
    assert "Active    : 0" in text
    assert "Accepted  : 1 on 1 file(s)" in text

    # A second copy with the same audio and warning is covered by one ruling.
    _add_audio(conn, "/vault/copy/a.m4a", H1)
    _add_issue(conn, "/vault/copy/a.m4a", "MISSING_ALBUM")
    d = collect(conn)
    assert d["active_total"] == 0
    assert d["accepted_total"] == 2


def test_a_different_audio_with_the_same_issue_stays_active(tmp_path) -> None:
    conn = open_db(tmp_path / "musaeus.db")
    _add_audio(conn, "/vault/a.m4a", H1)
    _add_issue(conn, "/vault/a.m4a", "MISSING_ALBUM")
    _add_audio(conn, "/vault/b.m4a", H2)
    _add_issue(conn, "/vault/b.m4a", "MISSING_ALBUM")
    accept_warning(conn, H1, "MISSING_ALBUM", "single")

    d = collect(conn)
    assert d["active_total"] == 1
    assert d["accepted_total"] == 1
    assert d["live_total"] == 2
    assert [r["file_path"] for r in d["worst"]] == ["/vault/b.m4a"]
    text = render(d)
    assert "Active    : 1 on 1 file(s)" in text
    assert "Accepted  : 1 on 1 file(s)" in text
    assert "Files with most active issues" in text


def test_an_error_stays_active_even_if_an_accepted_row_exists(tmp_path) -> None:
    conn = open_db(tmp_path / "musaeus.db")
    _add_audio(conn, "/vault/bad.m4a", H1)
    _add_issue(conn, "/vault/bad.m4a", "ZERO_DURATION", "error")
    # Bypass the helper: the report itself must never call an error accepted.
    conn.execute(
        "INSERT INTO accepted_warnings (audio_hash, issue, reason) VALUES (?,?,?)",
        (H1, "ZERO_DURATION", "forced"),
    )

    d = collect(conn)
    assert d["active_total"] == 1
    assert d["active_errors"] == 1
    assert d["accepted_total"] == 0
    text = render(d)
    assert "Active    : 1" in text
    assert "Accepted  : 0" in text


def test_a_warning_that_leaves_the_catalogue_is_not_counted(tmp_path) -> None:
    conn = open_db(tmp_path / "musaeus.db")
    _add_audio(conn, "/vault/a.m4a", H1)
    _add_issue(conn, "/vault/a.m4a", "MISSING_ALBUM")
    accept_warning(conn, H1, "MISSING_ALBUM", "single")

    drop_validation_issues(conn, "/vault/a.m4a")
    conn.execute("DELETE FROM archive WHERE file_path = ?", ("/vault/a.m4a",))
    conn.commit()

    d = collect(conn)
    assert d["active_total"] == 0
    assert d["accepted_total"] == 0
    assert conn.execute("SELECT COUNT(*) FROM accepted_warnings").fetchone()[0] == 1


# ── the review sheet ──────────────────────────────────────────────────────────


def test_review_sheet_lists_active_warnings_once_per_hash_and_issue(tmp_path) -> None:
    conn = open_db(tmp_path / "musaeus.db")
    _add_audio(conn, "/vault/a.m4a", H1, album=None, title="A")
    _add_issue(conn, "/vault/a.m4a", "MISSING_ALBUM")
    accept_warning(conn, H1, "MISSING_ALBUM", "single")

    _add_audio(conn, "/vault/b.m4a", H2, year=None, title="B")
    _add_issue(conn, "/vault/b.m4a", "MISSING_YEAR")
    _add_audio(conn, "/vault/b-copy.m4a", H2, year=None, title="B")
    _add_issue(conn, "/vault/b-copy.m4a", "MISSING_YEAR")

    _add_audio(conn, "/vault/c.m4a", None, genre=None, title="C")
    _add_issue(conn, "/vault/c.m4a", "MISSING_GENRE")
    conn.commit()

    out = tmp_path / "sheet.csv"
    written, without_hash = write_review_sheet(conn, out)

    assert written == 1
    assert without_hash == 1
    with out.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        rows = list(reader)
        assert reader.fieldnames == list(SHEET_COLUMNS)
    assert len(rows) == 1
    assert rows[0]["audio_hash"] == H2
    assert rows[0]["issue"] == "MISSING_YEAR"
    assert rows[0]["accept"] == ""
    assert rows[0]["reason"] == ""


def test_apply_is_a_dry_run_until_live(tmp_path) -> None:
    conn = open_db(tmp_path / "musaeus.db")
    _add_audio(conn, "/vault/a.m4a", H1)
    _add_issue(conn, "/vault/a.m4a", "LOW_QUALITY")
    rows = [
        {
            "accept": "yes",
            "reason": "old 96k rip",
            "audio_hash": H1,
            "issue": "LOW_QUALITY",
            "file_path": "/vault/a.m4a",
        }
    ]

    tally = apply_sheet(conn, rows, live=False)
    assert tally["marked"] == 1
    assert tally["accepted"] == 1
    assert conn.execute("SELECT COUNT(*) FROM accepted_warnings").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0

    tally = apply_sheet(conn, rows, live=True)
    assert tally["accepted"] == 1
    stored = conn.execute(
        "SELECT audio_hash, issue, reason, file_path FROM accepted_warnings"
    ).fetchone()
    assert tuple(stored) == (H1, "LOW_QUALITY", "old 96k rip", "/vault/a.m4a")
    ev = conn.execute(
        "SELECT run_id, event_type, file_path, new_value, note FROM events "
        "WHERE event_type = 'WARNING_ACCEPTED'"
    ).fetchone()
    assert ev["event_type"] == "WARNING_ACCEPTED"
    assert ev["file_path"] == "/vault/a.m4a"
    assert ev["new_value"] == "LOW_QUALITY"
    assert ev["note"] == "old 96k rip"
    assert ev["run_id"].startswith("warning_accept_")

    # Applying the same sheet again changes nothing.
    tally = apply_sheet(conn, rows, live=True)
    assert tally["already_accepted"] == 1
    assert tally["accepted"] == 0
    assert conn.execute("SELECT COUNT(*) FROM accepted_warnings").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1


def test_apply_refuses_errors_reasonless_and_unknown_rows(tmp_path) -> None:
    conn = open_db(tmp_path / "musaeus.db")
    _add_audio(conn, "/vault/a.m4a", H1)
    _add_issue(conn, "/vault/a.m4a", "MISSING_ALBUM")
    _add_audio(conn, "/vault/bad.m4a", H2)
    _add_issue(conn, "/vault/bad.m4a", "ZERO_DURATION", "error")
    _add_audio(conn, "/vault/c.m4a", H3, genre=None)
    _add_issue(conn, "/vault/c.m4a", "MISSING_GENRE")

    rows = [
        {"accept": "yes", "reason": "single", "audio_hash": H1, "issue": "MISSING_ALBUM"},
        {"accept": "yes", "reason": "wanted to", "audio_hash": H2, "issue": "ZERO_DURATION"},
        {"accept": "yes", "reason": "   ", "audio_hash": H3, "issue": "MISSING_GENRE"},
        {"accept": "yes", "reason": "x", "audio_hash": H1, "issue": "MISSING_GENRE"},
        {"accept": "", "reason": "x", "audio_hash": H3, "issue": "MISSING_GENRE"},
        {"accept": "yes", "reason": "other", "audio_hash": H1, "issue": "MISSING_ALBUM"},
        {"accept": "yes", "reason": "x", "audio_hash": "", "issue": "MISSING_ALBUM"},
    ]
    tally = apply_sheet(conn, rows, live=True)

    assert tally["marked"] == 6
    assert tally["accepted"] == 1
    assert tally["refused_error"] == 1
    assert tally["skipped_no_reason"] == 1
    assert tally["refused_not_current"] == 1
    assert tally["not_marked"] == 1
    assert tally["duplicates"] == 1
    assert tally["skipped_no_key"] == 1
    assert len(tally["problems"]) == 4
    stored = conn.execute("SELECT audio_hash, issue, reason FROM accepted_warnings").fetchall()
    assert [tuple(r) for r in stored] == [(H1, "MISSING_ALBUM", "single")]


def test_review_scripts_dry_run_then_live(tmp_path, capsys) -> None:
    db = tmp_path / "musaeus.db"
    conn = open_db(db)
    _add_audio(conn, "/vault/a.m4a", H1)
    _add_issue(conn, "/vault/a.m4a", "MISSING_ALBUM")
    conn.commit()
    conn.close()

    sheet = tmp_path / "sheet.csv"
    assert write_warning_sheet.main(["--db", str(db), "--out", str(sheet)]) == 0
    assert "active warnings on the sheet : 1" in capsys.readouterr().out

    with sheet.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    rows[0]["accept"] = "yes"
    rows[0]["reason"] = "single"
    with sheet.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(SHEET_COLUMNS))
        writer.writeheader()
        writer.writerows(rows)

    assert apply_warning_sheet.main([str(sheet), "--db", str(db)]) == 0
    conn = open_db(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM accepted_warnings").fetchone()[0] == 0
    finally:
        conn.close()

    assert apply_warning_sheet.main([str(sheet), "--db", str(db), "--live"]) == 0
    conn = open_db(db)
    try:
        assert (
            conn.execute("SELECT COUNT(*) FROM accepted_warnings").fetchone()[0] == 1
        )
    finally:
        conn.close()


def test_apply_script_refuses_a_marked_error(tmp_path, capsys) -> None:
    db = tmp_path / "musaeus.db"
    conn = open_db(db)
    _add_audio(conn, "/vault/bad.m4a", H1)
    _add_issue(conn, "/vault/bad.m4a", "ZERO_DURATION", "error")
    conn.commit()
    conn.close()

    sheet = tmp_path / "sheet.csv"
    with sheet.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(SHEET_COLUMNS))
        writer.writeheader()
        writer.writerow(
            {
                "accept": "yes",
                "reason": "trying",
                "audio_hash": H1,
                "issue": "ZERO_DURATION",
            }
        )

    assert apply_warning_sheet.main([str(sheet), "--db", str(db), "--live"]) == 1
    assert "errors cannot be accepted" in capsys.readouterr().out
    conn = open_db(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM accepted_warnings").fetchone()[0] == 0
    finally:
        conn.close()


def test_apply_reads_a_spreadsheet_saved_sheet_with_a_bom(tmp_path) -> None:
    """Excel writes a UTF-8 BOM; the first column must still read as accept."""
    db = tmp_path / "musaeus.db"
    conn = open_db(db)
    _add_audio(conn, "/vault/a.m4a", H1)
    _add_issue(conn, "/vault/a.m4a", "MISSING_ALBUM")
    conn.commit()
    conn.close()

    sheet = tmp_path / "sheet.csv"
    with sheet.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(SHEET_COLUMNS))
        writer.writeheader()
        writer.writerow(
            {
                "accept": "yes",
                "reason": "single",
                "audio_hash": H1,
                "issue": "MISSING_ALBUM",
            }
        )

    assert apply_warning_sheet.main([str(sheet), "--db", str(db), "--live"]) == 0
    conn = open_db(db)
    try:
        row = conn.execute(
            "SELECT audio_hash, issue, reason FROM accepted_warnings"
        ).fetchone()
        assert tuple(row) == (H1, "MISSING_ALBUM", "single")
    finally:
        conn.close()


# ── the other reports ─────────────────────────────────────────────────────────


def test_the_health_scan_notes_accepted_warnings_separately(tmp_path) -> None:
    cfg = MusicConfig(
        vault_root=tmp_path,
        inbox=tmp_path / "INBOX",
        staging=tmp_path / "STAGING",
        quarantine=tmp_path / "QUARANTINE",
        runs_root=tmp_path / "RUNS",
        meta_dir=tmp_path / "MetaData",
        alac_library=tmp_path / "ALAC-Library",
        db_path=tmp_path / "musaeus.db",
    )
    conn = open_db(cfg.db_path)
    ctx = RunContext.new(cfg, conn, dry_run=False)
    _add_audio(conn, "/vault/a.m4a", H1)
    _add_issue(conn, "/vault/a.m4a", "MISSING_ALBUM")
    accept_warning(conn, H1, "MISSING_ALBUM", "single")
    conn.commit()

    result = HealthStage().execute(ctx)
    notes = "\n".join(result.notes)
    assert "1 warning(s) are marked accepted" in notes
    d = collect(conn)
    assert d["active_total"] == 0
    assert d["accepted_total"] == 1
    conn.close()


def test_the_status_screen_counts_active_and_shows_accepted(disposable_vault, capsys) -> None:
    vault = disposable_vault
    vault.make_root()
    conn = vault.open_db()
    conn.execute(
        "INSERT INTO archive (file_path, audio_hash, status) VALUES (?,?,?)",
        ("/vault/a.m4a", H1, "CATALOGUED"),
    )
    _add_issue(conn, "/vault/a.m4a", "MISSING_ALBUM")
    accept_warning(conn, H1, "MISSING_ALBUM", "single")
    conn.commit()
    conn.close()

    con = Console()
    con._config = vault.cfg  # bypass the interactive boot check
    con._show_status()
    out = capsys.readouterr().out
    match = re.search(r"Issues\s*:\s*(\d+)", out)
    assert match is not None
    assert int(match.group(1)) == 0
    assert re.search(r"Accepted\s*:\s*1", out)


def test_the_dashboard_splits_active_and_accepted(tmp_path, capsys) -> None:
    conn = open_db(tmp_path / "musaeus.db")
    _add_audio(conn, "/vault/a.m4a", H1)
    _add_issue(conn, "/vault/a.m4a", "MISSING_ALBUM")
    accept_warning(conn, H1, "MISSING_ALBUM", "single")
    _add_audio(conn, "/vault/b.m4a", H2, genre=None)
    _add_issue(conn, "/vault/b.m4a", "MISSING_GENRE")

    cfg = _FakeConfig(tmp_path)
    d = report._gather(conn, cfg)
    assert d["health_errors"] == 0
    assert d["health_warnings"] == 1
    assert d["health_accepted"] == 1

    report._print_report(d, cfg)
    out = capsys.readouterr().out
    assert "1 health warning(s)" in out
    assert "1 health warning(s) accepted" in out


def test_the_dashboard_reports_unknown_when_the_table_is_missing(tmp_path) -> None:
    conn = open_db(tmp_path / "musaeus.db")
    conn.execute("DROP TABLE validation_issues")
    conn.commit()

    d = report._gather(conn, _FakeConfig(tmp_path))
    assert d["health_errors"] is None
    assert d["health_warnings"] is None
    assert d["health_accepted"] is None
    assert d["health_stale"] is None
