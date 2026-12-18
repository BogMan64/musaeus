"""The backup copies the catalogue at MUSAEUS_DB_PATH, not vault/musaeus.db.

`music_backup._databases(vault)` rebuilt the path as vault/musaeus.db. With
the catalogue configured elsewhere, the copy had no catalogue in it and the
backup still wrote BACKUP_VERIFIED_AT (audit M6).
"""

from __future__ import annotations

import shutil
import sqlite3

import pytest

from musaeus import music_backup as mb

pytestmark = pytest.mark.skipif(not shutil.which("rsync"), reason="requires rsync")


def _vault_and_custom_db(tmp_path):
    vault = tmp_path / "VAULT"
    master = vault / "Libraries" / "ALAC-Archival" / "Rock" / "Song.m4a"
    master.parent.mkdir(parents=True)
    master.write_bytes(b"audio" * 100)
    (vault / "MetaData").mkdir()
    (vault / "_db_backups").mkdir()
    custom = tmp_path / "elsewhere" / "catalogue.db"
    custom.parent.mkdir()
    conn = sqlite3.connect(custom)
    conn.execute("CREATE TABLE archive_tier_hashes (path TEXT, sha256 TEXT, audio_hash TEXT)")
    conn.execute("CREATE TABLE marker (v TEXT)")
    conn.execute("INSERT INTO marker VALUES ('custom catalogue')")
    conn.commit()
    conn.close()
    return vault, custom


def test_the_configured_catalogue_is_copied_and_verified(tmp_path):
    vault, custom = _vault_and_custom_db(tmp_path)
    root = tmp_path / "NUC"
    root.mkdir()

    report = mb.run(vault, root, today="20261101", db_path=custom)

    assert report.problems == []
    copied = report.dest / "vault_state" / "musaeus.db"
    assert copied.is_file(), "a backup with no catalogue was called verified"
    conn = sqlite3.connect(f"file:{copied}?mode=ro", uri=True)
    try:
        assert conn.execute("SELECT v FROM marker").fetchone()[0] == "custom catalogue"
    finally:
        conn.close()
    assert not (vault / "musaeus.db").exists()


def test_verify_copy_checks_the_copy_of_the_configured_catalogue(tmp_path):
    vault, custom = _vault_and_custom_db(tmp_path)
    root = tmp_path / "NUC"
    root.mkdir()
    dest, problems = mb.make_copy(vault, root, "20261101", db_path=custom)
    assert problems == []
    # A corrupt copy of the custom catalogue must be reported, not skipped.
    (dest / "vault_state" / "musaeus.db").write_bytes(b"not a sqlite database")
    files, problems = mb.verify_copy(vault, dest, db_path=custom)
    assert files == 1
    assert any("musaeus.db copy failed its integrity check" in p for p in problems)


def test_the_default_is_still_vault_musaeus_db(tmp_path):
    vault, _ = _vault_and_custom_db(tmp_path)
    assert dict(mb._databases(vault))["musaeus.db"] == vault / "musaeus.db"
    assert dict(mb._databases(vault, custom := tmp_path / "custom.db"))["musaeus.db"] == custom
