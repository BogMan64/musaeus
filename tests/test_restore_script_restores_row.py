"""A generated restore moves the catalogue row back with the file (audit M11).

The Python restore script moved the file out of the trash and left the row at
the trash path with status DUPE_REVIEW. The restored master then sat in
ALAC-Archival with no catalogue entry naming it and Audit failed until a row
was fixed by hand.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys

from musaeus.db import open_db
from musaeus.restore_script import PYTHON_RESTORE_HEADER, python_restore_call


def _script(tmp_path, source, destination, db_path):
    path = tmp_path / "restore_test.py"
    path.write_text(
        PYTHON_RESTORE_HEADER + python_restore_call(str(source), str(destination), str(db_path)),
        encoding="utf-8",
    )
    return path


def _run(script):
    return subprocess.run([sys.executable, str(script)], capture_output=True, text=True)


def _row(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM archive").fetchone()
    finally:
        conn.close()


def _moved_pair(tmp_path):
    db_path = tmp_path / "musaeus.db"
    open_db(db_path).close()
    source = tmp_path / "Libraries" / "ALAC-Archival" / "Artist" / "Album" / "Song.m4a"
    trash = tmp_path / ".local" / "share" / "Trash"
    destination = trash / "files" / "Song.m4a"
    info = trash / "info" / "Song.m4a.trashinfo"
    destination.parent.mkdir(parents=True)
    info.parent.mkdir(parents=True)
    destination.write_bytes(b"audio")
    info.write_text("[Trash Info]\n", encoding="utf-8")
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO archive (file_path, status, finalized_at) VALUES (?, 'DUPE_REVIEW', NULL)",
        (str(destination),),
    )
    conn.commit()
    conn.close()
    return source, destination, info, db_path


def test_restore_moves_the_file_and_its_row_back(tmp_path):
    source, destination, info, db_path = _moved_pair(tmp_path)

    run = _run(_script(tmp_path, source, destination, db_path))

    assert run.returncode == 0, run.stdout + run.stderr
    assert "restored:" in run.stdout
    assert source.read_bytes() == b"audio"
    assert not destination.exists()
    assert not info.exists(), "the restore left its .trashinfo behind"
    row = _row(db_path)
    assert row["status"] == "CATALOGUED"
    assert row["file_path"] == str(source)
    assert row["finalized_at"] is not None


def test_a_restore_that_cannot_update_the_row_exits_non_zero(tmp_path):
    source, destination, _, db_path = _moved_pair(tmp_path)
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE archive SET status = 'CATALOGUED', finalized_at = '2026-01-01'")
    conn.commit()
    conn.close()

    run = _run(_script(tmp_path, source, destination, db_path))

    assert run.returncode == 1
    assert "restored the file, not the row" in run.stdout
    assert source.exists(), "the file restore itself should still happen"
    row = _row(db_path)
    assert row["status"] == "CATALOGUED"
    assert row["file_path"] == str(destination)


def test_a_missing_catalogue_is_not_created_and_exits_non_zero(tmp_path):
    source, destination, _, db_path = _moved_pair(tmp_path)
    db_path.unlink()

    run = _run(_script(tmp_path, source, destination, db_path))

    assert run.returncode == 1
    assert "catalogue not found" in run.stdout
    assert not db_path.exists(), "the restore script created an empty catalogue"
    assert source.exists()
