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
import shutil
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

# ffmpeg renders the two tones the mismatch tests need. Without it those tests
# cannot build their fixture, so they skip rather than fail (CodeRabbit, #365).
ffmpeg_only = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="requires ffmpeg")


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


@ffmpeg_only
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


@ffmpeg_only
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


def test_a_group_whose_hashes_were_never_filled_is_not_relinked(script, monkeypatch, tmp_path):
    """A NULL member makes the keeper invisible, not absent.

    `duplicates.audio_hash` is nullable and old rows keep NULL. The group
    branch of keeper_in_library matches by hash, so the keeper cannot be
    found; without this guard the held copy is filed beside it
    (CodeRabbit, #365).
    """
    source = tmp_path / "hold" / "Orphan - Song.m4a"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"PLACEHOLDER")
    digest = "a" * 64
    monkeypatch.setattr(script, "audio_hash", lambda path, strict=True: digest)
    _held_row(script, source, recorded=digest)

    keeper = script.cfg.alac_library / "Garth Brooks" / "Friends in Low Places.m4a"
    keeper.parent.mkdir(parents=True)
    keeper.write_bytes(b"OTHER AUDIO")

    conn = _connect(script)
    conn.execute(
        "INSERT INTO archive (file_path, status, artist, title, audio_hash) "
        "VALUES (?, 'CATALOGUED', 'Garth Brooks', 'Friends in Low Places', ?)",
        (str(keeper), "b" * 64),
    )
    # Both rows predate the column, so both carry a NULL audio_hash.
    for path, status in ((source, "archive"), (keeper, "keep")):
        conn.execute(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, status) "
            "VALUES ('g1', ?, 'EXACT', ?)",
            (str(path), status),
        )
    conn.commit()
    conn.close()

    assert _run(script, monkeypatch, "--execute") == 0

    assert source.is_file(), "the held copy was filed beside an unidentifiable keeper"
    conn = _connect(script)
    row = conn.execute(
        "SELECT status, file_path FROM archive WHERE file_path = ?", (str(source),)
    ).fetchone()
    assert row["status"] == "DUPE_REVIEW"
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    conn.close()


def test_a_group_named_only_by_the_original_path_is_still_found(script, monkeypatch, tmp_path):
    """The resolver moves the file but leaves duplicates.file_path behind.

    Looking only at the hold path misses the group, its NULL hashes and its
    keeper, and the copy is relinked beside it (CodeRabbit, #365).
    """
    source = tmp_path / "hold" / "Orphan - Song.m4a"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"PLACEHOLDER")
    digest = "a" * 64
    monkeypatch.setattr(script, "audio_hash", lambda path, strict=True: digest)
    _held_row(script, source, recorded=digest)

    original = script.cfg.alac_library / "Garth Brooks" / "Friends in Low Places.m4a"
    keeper = script.cfg.alac_library / "Garth Brooks" / "Friends in Low Places (2).m4a"
    keeper.parent.mkdir(parents=True)
    keeper.write_bytes(b"OTHER AUDIO")

    conn = _connect(script)
    conn.execute(
        "INSERT INTO archive (file_path, status, artist, title, audio_hash) "
        "VALUES (?, 'CATALOGUED', 'Garth Brooks', 'Friends in Low Places', ?)",
        (str(keeper), "b" * 64),
    )
    # Both group rows still name the original path and carry a NULL hash.
    for path, status in ((original, "archive"), (keeper, "keep")):
        conn.execute(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, status) "
            "VALUES ('g1', ?, 'EXACT', ?)",
            (str(path), status),
        )
    conn.execute(
        "INSERT INTO events (run_id, event_type, file_path, old_value, new_value, stage) "
        "VALUES ('r1', 'DUPE_MOVED_FOR_REVIEW', ?, ?, ?, 'dupe-resolver')",
        (str(source), str(original), str(source)),
    )
    conn.commit()
    conn.close()

    assert _run(script, monkeypatch, "--execute") == 0

    assert source.is_file(), "the held copy was filed beside a keeper the group names"
    conn = _connect(script)
    assert (
        conn.execute("SELECT status FROM archive WHERE file_path = ?", (str(source),)).fetchone()[0]
        == "DUPE_REVIEW"
    )
    assert (
        conn.execute("SELECT COUNT(*) FROM events WHERE event_type='RELINK_RECOVERED'").fetchone()[
            0
        ]
        == 0
    )
    conn.close()


# ── M19: a failed database write puts the file back ────────────────────────


@ffmpeg_only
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


class _StuckConnection:
    """A connection whose savepoint is gone and whose rollback also fails."""

    def __init__(self, real) -> None:
        self._real = real

    def execute(self, *args, **kwargs):
        return self._real.execute(*args, **kwargs)

    def rollback(self) -> None:
        raise sqlite3.OperationalError("disk I/O error")


def test_a_stuck_rollback_is_reported_not_raised(script, monkeypatch, tmp_path):
    """The helper must return a problem, not raise past the caller."""
    conn = _connect(script)
    conn.execute("SAVEPOINT gone")
    conn.execute("RELEASE gone")
    conn.commit()

    problem = script._rollback_savepoint(_StuckConnection(conn), "gone")

    assert problem and "rolled back" in problem, problem
    conn.close()


def test_a_failed_rollback_still_moves_the_file_back(script, monkeypatch, tmp_path):
    """A rollback that itself fails must not skip the move-back.

    RAISE(ROLLBACK) discards the savepoint, so the helper falls back to
    conn.rollback(). The file still goes back and the run stops before a
    later commit could keep the failed UPDATE (CodeRabbit, #365).
    """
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

    real_helper = script._rollback_savepoint

    def stuck(conn, name):
        return real_helper(_StuckConnection(conn), name)

    monkeypatch.setattr(script, "_rollback_savepoint", stuck)

    assert _run(script, monkeypatch, "--execute") == 1

    assert source.is_file(), "the audio was left at the new path"
    assert not any(script.cfg.alac_library.rglob("*.m4a"))
    conn = _connect(script)
    row = conn.execute("SELECT status, file_path FROM archive").fetchone()
    assert row["status"] == "DUPE_REVIEW"
    assert row["file_path"] == str(source)
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    conn.close()


def test_a_dry_run_on_an_unmigrated_catalogue_writes_nothing(script, monkeypatch, tmp_path):
    """duplicates.audio_hash was added later; a raw opener has no migration.

    The dry run must not add it, must say the keeper cannot be checked, and
    the execute run must let open_db add it (CodeRabbit, #365).
    """
    source = tmp_path / "hold" / "Orphan - Song.m4a"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"PLACEHOLDER")
    digest = "a" * 64
    monkeypatch.setattr(script, "audio_hash", lambda path, strict=True: digest)
    _held_row(script, source, recorded=digest)

    conn = _connect(script)
    assert any(r[1] == "audio_hash" for r in conn.execute("PRAGMA table_info(duplicates)"))
    conn.execute("ALTER TABLE duplicates DROP COLUMN audio_hash")
    conn.commit()
    conn.close()

    assert _run(script, monkeypatch) == 0

    conn = _connect(script)
    assert not any(r[1] == "audio_hash" for r in conn.execute("PRAGMA table_info(duplicates)")), (
        "the dry run migrated the schema"
    )
    assert conn.execute("SELECT COUNT(*) FROM archive WHERE status='DUPE_REVIEW'").fetchone()[0]
    conn.close()
    assert source.is_file()

    assert _run(script, monkeypatch, "--execute") == 0

    assert not source.exists()
    conn = _connect(script)
    assert any(r[1] == "audio_hash" for r in conn.execute("PRAGMA table_info(duplicates)"))
    assert conn.execute("SELECT status FROM archive").fetchone()[0] == "CATALOGUED"
    conn.close()


# ── The happy path still relinks ───────────────────────────────────────────


@ffmpeg_only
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


# ── A dry run writes nothing, and a failure is never a skip ────────────────


def test_a_dry_run_creates_no_database_files(script, monkeypatch, tmp_path):
    """The dry-run opener was a plain `sqlite3.connect`, and the ledger was
    ATTACHed by path: both create the file when it is missing. A dry run on a
    mis-set path left two 0-byte databases behind (audit 2026-12-01, L7)."""
    absent = tmp_path / "absent" / "musaeus.db"
    absent_index = tmp_path / "absent" / "hash_index.db"
    monkeypatch.setattr(script, "DB_PATH", str(absent))
    monkeypatch.setattr(script, "HASH_INDEX_PATH", absent_index)

    rc = _run(script, monkeypatch)

    assert rc == 1, "a dry run that cannot read the catalogue must say so"
    assert not absent.exists(), "the dry run created a catalogue"
    assert not absent_index.exists(), "the dry run created a ledger"


def test_a_savepoint_that_cannot_be_opened_never_moves_the_file(script, monkeypatch, tmp_path):
    """SAVEPOINT ran after the move: a failing one raised uncaught and left the
    audio at the new path with the row still naming the old one."""
    source = tmp_path / "hold" / "Orphan - Song.m4a"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"PLACEHOLDER")
    digest = "c" * 64
    monkeypatch.setattr(script, "audio_hash", lambda path, strict=True: digest)
    _held_row(script, source, recorded=digest)

    real_open_db = script.open_db

    class _NoSavepoint:
        def __init__(self, real):
            object.__setattr__(self, "_real", real)

        def __getattr__(self, name):
            return getattr(object.__getattribute__(self, "_real"), name)

        def __setattr__(self, name, value):
            setattr(object.__getattribute__(self, "_real"), name, value)

        def execute(self, sql, *args, **kwargs):
            if str(sql).lstrip().upper().startswith("SAVEPOINT"):
                raise sqlite3.OperationalError("disk I/O error")
            return object.__getattribute__(self, "_real").execute(sql, *args, **kwargs)

    monkeypatch.setattr(script, "open_db", lambda path: _NoSavepoint(real_open_db(path)))

    assert _run(script, monkeypatch, "--execute") == 1

    assert source.is_file(), "the audio was moved without a savepoint to undo it"
    conn = _connect(script)
    row = conn.execute("SELECT status, file_path FROM archive").fetchone()
    assert row["status"] == "DUPE_REVIEW"
    assert row["file_path"] == str(source)
    conn.close()
    assert not any(script.cfg.alac_library.rglob("*.m4a"))


def test_a_failed_move_is_a_failure_not_a_skip(script, monkeypatch, tmp_path):
    """An OSError from the move counted as `skipped`, so the run reported a
    clean exit with the row still in the hold."""
    source = tmp_path / "hold" / "Orphan - Song.m4a"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"PLACEHOLDER")
    digest = "d" * 64
    monkeypatch.setattr(script, "audio_hash", lambda path, strict=True: digest)
    _held_row(script, source, recorded=digest)

    def refuse(*args, **kwargs):
        raise OSError("No space left on device")

    monkeypatch.setattr(script.shutil, "move", refuse)

    assert _run(script, monkeypatch, "--execute") == 1

    assert source.is_file()
    conn = _connect(script)
    row = conn.execute("SELECT status, file_path FROM archive").fetchone()
    assert row["status"] == "DUPE_REVIEW"
    assert row["file_path"] == str(source)
    conn.close()


def test_the_ledger_and_library_come_from_the_settings(tmp_path, monkeypatch):
    """L7: the script named `ALAC-Library` (hyphen) and `_history/hash_index.db`
    itself; config derives `Libraries/ALAC_Library` and `_db_backups`."""
    monkeypatch.setenv("MUSAEUS_VAULT_ROOT", str(tmp_path))
    monkeypatch.setattr(config_module, "_cached_config", None)
    cfg = config_module.get_config()

    mod = _load_module()

    assert cfg.alac_library == mod.ALAC_LIBRARY
    assert cfg.hash_index_path == mod.HASH_INDEX_PATH
    assert mod.HASH_INDEX_PATH.name == "hash_index.db"
    assert "_db_backups" in mod.HASH_INDEX_PATH.parts


def test_execute_mode_never_attaches_the_ledger_by_uri(script, monkeypatch, tmp_path):
    """`open_db` does not pass uri=True, so an ATTACH of a `file:` URI is only
    read-only on builds that interpret URI filenames for that connection; on a
    build that does not, the ATTACH treats the string as a path and the run
    stops at row zero (CodeRabbit on #367)."""
    source = tmp_path / "hold" / "Orphan - Song.m4a"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"PLACEHOLDER")
    digest = "e" * 64
    monkeypatch.setattr(script, "audio_hash", lambda path, strict=True: digest)
    _held_row(script, source, recorded=digest)

    real_open_db = script.open_db

    class _LiteralAttach:
        """A connection on a build where ATTACH does not read a file: URI."""

        def __init__(self, real):
            object.__setattr__(self, "_real", real)

        def __getattr__(self, name):
            return getattr(object.__getattribute__(self, "_real"), name)

        def __setattr__(self, name, value):
            setattr(object.__getattribute__(self, "_real"), name, value)

        def execute(self, sql, *args, **kwargs):
            text = str(sql).lstrip().upper()
            if text.startswith("ATTACH") and any("file:" in str(a) for a in args):
                raise sqlite3.OperationalError("unable to open database file")
            return object.__getattribute__(self, "_real").execute(sql, *args, **kwargs)

    monkeypatch.setattr(script, "open_db", lambda path: _LiteralAttach(real_open_db(path)))

    assert _run(script, monkeypatch, "--execute") == 0

    assert not source.exists()
    conn = _connect(script)
    row = conn.execute("SELECT status FROM archive").fetchone()
    assert row["status"] == "CATALOGUED"
    conn.close()


def test_temp_table_fill_does_not_pin_the_read_snapshot(script, monkeypatch, tmp_path):
    """The temp-table fill opens an implicit transaction; the archive query
    then pins that transaction's WAL snapshot. A catalogue write committed by
    another tool (`scripts/decode_audit.py` writes metadata without the
    masters lock) makes the relink's first UPDATE fail with
    SQLITE_BUSY_SNAPSHOT, and the savepoint rollback keeps every later row on
    the same stale snapshot (CodeRabbit on #367)."""
    source = tmp_path / "hold" / "Orphan - Song.m4a"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"PLACEHOLDER")
    _held_row(script, source, recorded="d" * 64)
    monkeypatch.setenv("MUSAEUS_BUSY_TIMEOUT_MS", "50")

    conn = script.open_db(script.cfg.db_path)
    try:
        rows = script._recovered_rows(conn)
        assert [r["file_path"] for r in rows] == [str(source)]

        other = sqlite3.connect(str(script.cfg.db_path))
        other.execute("UPDATE archive SET artist = 'Someone Else'")
        other.commit()
        other.close()

        conn.execute("UPDATE archive SET status = 'CATALOGUED'")
        conn.commit()
    finally:
        conn.close()
