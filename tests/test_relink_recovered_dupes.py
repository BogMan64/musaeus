"""The relink tool must confirm the bytes and the duplicate decision before it files.

Audit 2026-12-01, M17, M18 and M19, all in
`scripts/musaeus_relink_recovered_dupes.py`:

- M18: the row's stored `audio_hash` was trusted and the held bytes never
  re-hashed, so a file could be moved and marked CATALOGUED as a recording it
  is not.
- M17: the tool never asked whether the copy it was kept against is still in
  the library, so it could create a second CATALOGUED copy of audio the
  library already holds.
- M19: a failed `UPDATE` after the move stranded the audio at the new path
  with no row, and a rerun reported "file no longer exists", exit 0.
"""

from __future__ import annotations

import importlib.util
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from musaeus import config as config_module
from musaeus.config import MusicConfig
from musaeus.db import open_db, open_hash_index
from musaeus.hasher import audio_hash

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "musaeus_relink_recovered_dupes.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("relink_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _alac(path: Path, frequency: int) -> Path:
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
    monkeypatch.setenv("MUSAEUS_VAULT_ROOT", str(tmp_path))
    # get_config() caches the first vault it sees; each test has its own.
    monkeypatch.setattr(config_module, "_cached_config", None)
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
    open_db(cfg.db_path).close()
    open_hash_index(tmp_path / "hash_index.db").close()

    mod = _load_module()
    monkeypatch.setattr(mod, "DB_PATH", str(cfg.db_path))
    monkeypatch.setattr(mod, "HASH_INDEX_PATH", tmp_path / "hash_index.db")
    monkeypatch.setattr(mod, "ALAC_LIBRARY", cfg.alac_library)
    mod.cfg = cfg  # type: ignore[attr-defined]
    return mod


def _held_row(mod, source: Path, *, recorded: str, status: str = "DUPE_REVIEW") -> None:
    conn = open_db(mod.cfg.db_path)
    conn.execute(
        "INSERT INTO archive (file_path, status, artist, title, album, ext, audio_hash) "
        "VALUES (?, ?, 'Garth Brooks', 'Friends in Low Places', 'Tribute', '.m4a', ?)",
        (str(source), status, recorded),
    )
    conn.commit()
    idx = open_hash_index(mod.cfg.db_path.parent / "hash_index.db")
    idx.execute(
        "INSERT INTO finalized_hashes (audio_hash, file_path) VALUES (?, ?)",
        (recorded, str(source)),
    )
    idx.commit()
    idx.close()
    conn.close()


def _run(mod, monkeypatch, *argv) -> int:
    monkeypatch.setattr(sys, "argv", ["musaeus_relink_recovered_dupes.py", *argv])
    return mod.main()


def _connect(mod):
    conn = sqlite3.connect(mod.cfg.db_path)
    conn.row_factory = sqlite3.Row
    return conn


# ── M18: the bytes are checked against the hash the row names ───────────────


def test_a_file_that_is_not_the_recorded_audio_is_skipped(script, monkeypatch, tmp_path):
    source = _alac(tmp_path / "hold" / "Orphan - Song.m4a", 440)
    other = _alac(tmp_path / "other.m4a", 880)
    _held_row(script, source, recorded=audio_hash(other, strict=True))

    assert _run(script, monkeypatch, "--execute") == 0

    assert source.is_file(), "a file was filed under a hash it does not carry"
    conn = _connect(script)
    row = conn.execute("SELECT status, file_path FROM archive").fetchone()
    assert row["status"] == "DUPE_REVIEW"
    assert row["file_path"] == str(source)
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    conn.close()


def test_an_undecodable_file_is_skipped(script, monkeypatch, tmp_path):
    source = tmp_path / "hold" / "Orphan - Song.m4a"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"NOT AUDIO")
    _held_row(script, source, recorded="0" * 64)

    assert _run(script, monkeypatch, "--execute") == 0

    assert source.is_file()
    conn = _connect(script)
    assert conn.execute("SELECT status FROM archive").fetchone()[0] == "DUPE_REVIEW"
    conn.close()


# ── M17: the duplicate decision is re-checked live ──────────────────────────


def test_a_copy_still_in_the_library_stops_the_relink(script, monkeypatch, tmp_path):
    source = _alac(tmp_path / "hold" / "Orphan - Song.m4a", 440)
    digest = audio_hash(source, strict=True)
    _held_row(script, source, recorded=digest)
    keeper = _alac(script.cfg.alac_library / "Garth Brooks" / "Friends in Low Places.m4a", 440)
    conn = open_db(script.cfg.db_path)
    conn.execute(
        "INSERT INTO archive (file_path, status, artist, title, audio_hash) "
        "VALUES (?, 'CATALOGUED', 'Garth Brooks', 'Friends in Low Places', ?)",
        (str(keeper), digest),
    )
    conn.commit()
    conn.close()

    assert _run(script, monkeypatch, "--execute") == 0

    assert source.is_file(), "a second CATALOGUED copy was created"
    conn = _connect(script)
    assert conn.execute("SELECT COUNT(*) FROM archive WHERE status='CATALOGUED'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    conn.close()


# ── M19: a failed database write puts the file back ────────────────────────


def test_a_failed_update_moves_the_file_back(script, monkeypatch, tmp_path):
    source = _alac(tmp_path / "hold" / "Orphan - Song.m4a", 440)
    _held_row(script, source, recorded=audio_hash(source, strict=True))

    conn = _connect(script)
    conn.execute(
        "CREATE TRIGGER fail_update BEFORE UPDATE ON archive "
        "BEGIN SELECT RAISE(ABORT, 'database or disk is full'); END"
    )
    conn.commit()
    conn.close()

    assert _run(script, monkeypatch, "--execute") == 1

    assert source.is_file(), "the audio was stranded at the new path"
    conn = _connect(script)
    row = conn.execute("SELECT status, file_path FROM archive").fetchone()
    assert row["status"] == "DUPE_REVIEW"
    assert row["file_path"] == str(source)
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    conn.close()
    assert not any(script.cfg.alac_library.rglob("*.m4a"))


def test_a_transaction_ending_error_still_moves_the_file_back(script, monkeypatch, tmp_path):
    """RAISE(ROLLBACK) discards the savepoint with the transaction."""
    source = tmp_path / "hold" / "Orphan - Song.m4a"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"PLACEHOLDER")
    digest = "a" * 64
    monkeypatch.setattr(script, "audio_hash", lambda path, strict=True: digest)
    _held_row(script, source, recorded=digest)

    conn = _connect(script)
    conn.execute(
        "CREATE TRIGGER fail_update BEFORE UPDATE ON archive "
        "BEGIN SELECT RAISE(ROLLBACK, 'database or disk is full'); END"
    )
    conn.commit()
    conn.close()

    assert _run(script, monkeypatch, "--execute") == 1

    assert source.is_file(), "the audio was stranded when the savepoint vanished"
    conn = _connect(script)
    row = conn.execute("SELECT status, file_path FROM archive").fetchone()
    assert row["status"] == "DUPE_REVIEW"
    assert row["file_path"] == str(source)
    conn.close()


# ── The happy path still relinks ───────────────────────────────────────────


def test_a_verified_orphan_is_relinked(script, monkeypatch, tmp_path):
    source = _alac(tmp_path / "hold" / "Orphan - Song.m4a", 440)
    _held_row(script, source, recorded=audio_hash(source, strict=True))

    assert _run(script, monkeypatch, "--execute") == 0

    assert not source.exists()
    conn = _connect(script)
    row = conn.execute("SELECT status, file_path FROM archive").fetchone()
    assert row["status"] == "CATALOGUED"
    assert Path(row["file_path"]).is_file()
    assert row["file_path"].startswith(str(script.cfg.alac_library))
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
    conn.close()
