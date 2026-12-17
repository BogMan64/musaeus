"""The tribute-removal script must prove identity before it moves a master.

Audit 2026-12-01, M22, M23 and M38, all in
`scripts/musaeus_remove_tribute_tracks.py`:

- M23: the only gate was `Path(row["file_path"]).exists()`, so a genuine
  studio master sitting at one of the 28 recorded paths was moved out and
  stamped TRIBUTE_REVIEW -- into the 30-day delete queue.
- M22: the file was moved before the (unguarded) catalogue writes, so a DB
  failure left the row CATALOGUED at a path with no file, with no event.
- M38: `archive_tier_hashes`, `duplicates`, `validation_issues` and
  `metadata_cache` kept naming the vacated path.
"""

from __future__ import annotations

import csv
import importlib.util
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from musaeus.config import MusicConfig
from musaeus.db import open_db
from musaeus.hasher import audio_hash

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "musaeus_remove_tribute_tracks.py"

REAL_ARTIST = "Garth Brooks"
CLEAN_TITLE = "Friends in Low Places"
TRIBUTE_ACT = "Garth Brooks Tribute"


def _load_module():
    spec = importlib.util.spec_from_file_location("tribute_removal_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _alac(path: Path, frequency: int) -> Path:
    """A real (tiny) ALAC file, so audio_hash can decode it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={frequency}:duration=1",
            "-c:a",
            "alac",
            str(path),
        ],
        check=True,
        stdin=subprocess.DEVNULL,
    )
    return path


@pytest.fixture
def script(tmp_path, monkeypatch):
    # The script reads its real paths at import time; give it a vault to find.
    monkeypatch.setenv("MUSAEUS_VAULT_ROOT", str(tmp_path))
    cfg = MusicConfig(
        vault_root=tmp_path,
        inbox=tmp_path / "INBOX",
        staging=tmp_path / "STAGING",
        quarantine=tmp_path / "QUARANTINE",
        runs_root=tmp_path / "RUNS",
        meta_dir=tmp_path / "MetaData",
        alac_library=tmp_path / "Libraries" / "ALAC_Library",
        alac_archive=tmp_path / "Libraries" / "ALAC-Archival",
        db_path=tmp_path / "musaeus.db",
    )
    cfg.ensure_dirs()
    open_db(cfg.db_path).close()  # the real catalogue always has its tables

    mod = _load_module()
    monkeypatch.setattr(mod, "DB_PATH", str(cfg.db_path))
    monkeypatch.setattr(mod, "ALAC_LIBRARY", cfg.alac_library)
    monkeypatch.setattr(mod, "REVIEW_ROOT", cfg.tribute_review_dir)
    monkeypatch.setattr(
        mod, "TUNEMYMUSIC_CSV", cfg.alac_library / "TuneMyMusic_Tribute_Replacements.csv"
    )
    monkeypatch.setattr(
        mod,
        "ROWS",
        {101: (REAL_ARTIST, CLEAN_TITLE, TRIBUTE_ACT)},
    )
    mod.cfg = cfg  # type: ignore[attr-defined]
    return mod


def _row(mod, path: Path, *, rowid: int = 101, status: str = "CATALOGUED", recorded: str | None):
    conn = open_db(mod.cfg.db_path)
    conn.execute(
        "INSERT INTO archive (id, file_path, status, artist, title, album, audio_hash) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (rowid, str(path), status, "Garth Brooks Tribute", CLEAN_TITLE, "Tribute", recorded),
    )
    conn.commit()
    conn.close()


def _run(mod, monkeypatch, *argv) -> int:
    monkeypatch.setattr(sys, "argv", ["musaeus_remove_tribute_tracks.py", *argv])
    # The lock is held until process exit, which is the test process here.
    monkeypatch.setattr("musaeus.masters_lock.hold_for_process", lambda **kw: None)
    return mod.main()


def _connect(mod):
    conn = sqlite3.connect(mod.cfg.db_path)
    conn.row_factory = sqlite3.Row
    return conn


# ── M23: a path is not an identity ──────────────────────────────────────────


def test_a_file_that_is_not_the_recorded_audio_is_refused(script, monkeypatch, tmp_path):
    """The audit's repro: a genuine studio master at a recorded tribute path."""
    genuine = _alac(script.cfg.alac_archive / "Garth Brooks" / "Friends in Low Places.m4a", 550)
    # The row records the tribute recording that used to sit here.
    elsewhere = _alac(tmp_path / "tribute.m4a", 440)
    _row(script, genuine, recorded=audio_hash(elsewhere, strict=True))

    assert _run(script, monkeypatch, "--execute") == 1

    assert genuine.is_file(), "a genuine master was moved out of the ARCHIVE"
    conn = _connect(script)
    row = conn.execute("SELECT status, file_path FROM archive").fetchone()
    assert row["status"] == "CATALOGUED"
    assert row["file_path"] == str(genuine)
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    conn.close()


def test_a_row_with_no_recorded_audio_is_refused(script, monkeypatch):
    master = _alac(script.cfg.alac_archive / "Garth Brooks" / "Friends in Low Places.m4a", 440)
    _row(script, master, recorded=None)

    assert _run(script, monkeypatch, "--execute") == 1
    assert master.is_file()


# ── M23: a row the pipeline already holds needs a flag ──────────────────────


def test_a_held_row_needs_include_held(script, monkeypatch):
    held = _alac(script.cfg.alac_archive / "Garth Brooks" / "Friends in Low Places.m4a", 440)
    _row(script, held, status="DUPE_REVIEW", recorded=audio_hash(held, strict=True))

    assert _run(script, monkeypatch, "--execute") == 1
    assert held.is_file(), "a held row was moved without --include-held"

    assert _run(script, monkeypatch, "--execute", "--include-held") == 0
    assert not held.exists()
    conn = _connect(script)
    row = conn.execute("SELECT status, file_path FROM archive").fetchone()
    assert row["status"] == "TRIBUTE_REVIEW"
    assert row["file_path"] != str(held)
    conn.close()


# ── M22: the move and the writes are one unit ───────────────────────────────


def test_a_failed_catalogue_write_puts_the_file_back(script, monkeypatch):
    master = _alac(script.cfg.alac_archive / "Garth Brooks" / "Friends in Low Places.m4a", 440)
    _row(script, master, recorded=audio_hash(master, strict=True))

    conn = _connect(script)
    conn.execute(
        "CREATE TRIGGER fail_update BEFORE UPDATE ON archive "
        "BEGIN SELECT RAISE(ABORT, 'database or disk is full'); END"
    )
    conn.commit()
    conn.close()

    assert _run(script, monkeypatch, "--execute") == 1

    assert master.is_file(), "the master was left in the review queue with no revert"
    conn = _connect(script)
    row = conn.execute("SELECT status, file_path FROM archive").fetchone()
    assert row["status"] == "CATALOGUED"
    assert row["file_path"] == str(master)
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    conn.close()
    assert not any(script.cfg.tribute_review_dir.rglob("*.m4a"))


def test_a_transaction_ending_error_still_moves_the_file_back(script, monkeypatch):
    """RAISE(ROLLBACK) discards the savepoint with the transaction.

    The rollback in the handler must not raise and skip the move-back
    (CodeRabbit, review of #364).
    """
    master = script.cfg.alac_archive / "Garth Brooks" / "Friends in Low Places.m4a"
    master.parent.mkdir(parents=True)
    master.write_bytes(b"PLACEHOLDER")
    master_hash = "a" * 64
    monkeypatch.setattr(script, "audio_hash", lambda path, strict=True: master_hash)
    _row(script, master, recorded=master_hash)

    conn = _connect(script)
    conn.execute(
        "CREATE TRIGGER fail_update BEFORE UPDATE ON archive "
        "BEGIN SELECT RAISE(ROLLBACK, 'database or disk is full'); END"
    )
    conn.commit()
    conn.close()

    assert _run(script, monkeypatch, "--execute") == 1

    assert master.is_file(), "the master was stranded when the savepoint vanished"
    conn = _connect(script)
    row = conn.execute("SELECT status, file_path FROM archive").fetchone()
    assert row["status"] == "CATALOGUED"
    assert row["file_path"] == str(master)
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    conn.close()


# ── M38: every path-keyed table follows the move ────────────────────────────


def test_a_move_leaves_no_row_naming_the_vacated_path(script, monkeypatch):
    master = _alac(script.cfg.alac_archive / "Garth Brooks" / "Friends in Low Places.m4a", 440)
    _row(script, master, recorded=audio_hash(master, strict=True))

    conn = _connect(script)
    conn.execute(
        "INSERT INTO archive_tier_hashes (path, sha256, size_bytes) VALUES (?, 'x', 1)",
        (str(master),),
    )
    conn.execute(
        "INSERT INTO duplicates (group_id, file_path, duplicate_type) VALUES ('g', ?, 'EXACT')",
        (str(master),),
    )
    conn.execute("INSERT INTO validation_issues (file_path, issue) VALUES (?, 'x')", (str(master),))
    conn.execute("INSERT INTO metadata_cache (file_path, title) VALUES (?, 'x')", (str(master),))
    conn.commit()
    conn.close()

    assert _run(script, monkeypatch, "--execute") == 0

    conn = _connect(script)
    row = conn.execute("SELECT status, file_path FROM archive").fetchone()
    moved_to = row["file_path"]
    assert row["status"] == "TRIBUTE_REVIEW"
    assert moved_to != str(master)
    assert Path(moved_to).is_file()
    for table, column in script.PATH_COLUMNS:
        stale = conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE {column} = ?", (str(master),)
        ).fetchone()[0]
        assert stale == 0, f"{table} still names the vacated path"
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
    conn.close()

    with open(script.TUNEMYMUSIC_CSV, newline="", encoding="utf-8") as fh:
        assert list(csv.DictReader(fh))[0]["title"] == CLEAN_TITLE


# ── A one-off list that matches nothing is not a success ────────────────────


def test_no_expected_row_found_exits_nonzero(script, monkeypatch):
    """0 of 28 on today's catalogue must not read as a clean run."""
    assert _run(script, monkeypatch) == 1


def test_a_dry_run_moves_nothing(script, monkeypatch):
    master = _alac(script.cfg.alac_archive / "Garth Brooks" / "Friends in Low Places.m4a", 440)
    _row(script, master, recorded=audio_hash(master, strict=True))

    assert _run(script, monkeypatch) == 0
    assert master.is_file()
    assert not any(script.cfg.tribute_review_dir.rglob("*.m4a"))
