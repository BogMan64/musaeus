"""Audit wave 4: migration revert, completed deletes, and the loudness resume record.

L4: musaeus_migrate_to_archive reverted the disk move only on IntegrityError,
so an OperationalError left the master in the ARCHIVE and the row naming
ALAC_Library. L5: musaeus_purge_multichannel purged the row before unlinking
the file, so a failed unlink lost the catalogue row of a live master. L6: a
multichannel row whose file was already gone was purged without the
TuneMyMusic.csv row. L10: a loudness run killed after the rename but before
its event left tags right and no LOUDNESS_TAGS_WRITTEN record. Tag equality
alone must not fabricate that event: an outside edit can leave the same tags,
and must stay visible to doctor.
"""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

from musaeus import doctor
from musaeus.config import MusicConfig
from musaeus.db import open_db, upsert_archive

_ROOT = Path(__file__).resolve().parent.parent / "scripts"


def _load(script: str, name: str, cfg: MusicConfig | None = None):
    if cfg is not None:
        import musaeus.config as mcfg

        original = mcfg.MusicConfig.from_env
        mcfg.MusicConfig.from_env = classmethod(lambda cls: cfg)  # type: ignore[assignment]
    try:
        spec = importlib.util.spec_from_file_location(name, _ROOT / script)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
    finally:
        if cfg is not None:
            mcfg.MusicConfig.from_env = original
    return mod


def _cfg(tmp_path: Path, name: str = "vault") -> MusicConfig:
    root = tmp_path / name
    cfg = MusicConfig(
        vault_root=root,
        inbox=root / "INBOX",
        staging=root / "STAGING",
        quarantine=root / "QUARANTINE",
        runs_root=root / "RUNS",
        meta_dir=root / "MetaData",
        alac_library=root / "Libraries" / "ALAC-Library",
        db_path=root / "musaeus.db",
    )
    cfg.ensure_dirs()
    return cfg


def test_migrate_reverts_the_file_on_any_db_error(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    mod = _load("musaeus_migrate_to_archive.py", "migrate_l4", cfg)
    source = cfg.alac_library / "batch" / "song.m4a"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"audio")

    db = sqlite3.connect(cfg.db_path)
    db.execute(
        "CREATE TABLE archive (id INTEGER PRIMARY KEY, file_path TEXT UNIQUE, "
        "status TEXT, finalized_at TEXT, lufs_baked_at TEXT, artist TEXT, album TEXT)"
    )
    db.execute(
        "INSERT INTO archive (file_path, status, finalized_at, artist, album) "
        "VALUES (?, 'CATALOGUED', '2026-01-01', 'Artist', 'Album')",
        (str(source),),
    )
    db.commit()
    db.close()  # no events table: the event INSERT raises OperationalError

    monkeypatch.setattr(mod, "DB_PATH", cfg.db_path)
    monkeypatch.setattr(mod, "ALAC_LIBRARY", cfg.alac_library)
    monkeypatch.setattr(mod, "ALAC_ARCHIVE", cfg.alac_archive)
    monkeypatch.setattr(mod, "DUPES_HOLDING_DIRS", (cfg.legacy_dupes_review_dir,))
    monkeypatch.setattr("musaeus.masters_lock.hold_for_process", lambda **kw: None)
    monkeypatch.setattr(sys, "argv", ["prog", "--execute"])

    rc = mod.main()

    assert rc == 0
    assert source.exists(), "the file was left in the ARCHIVE after the failed row update"
    target = cfg.alac_archive / "batch" / "song.m4a"
    assert not target.exists()
    db = sqlite3.connect(cfg.db_path)
    try:
        row = db.execute("SELECT file_path FROM archive").fetchone()
    finally:
        db.close()
    assert row[0] == str(source)


def _insert_six_channel(cfg: MusicConfig, path: Path, *, create: bool = True) -> None:
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"six-channel audio")
    conn = open_db(cfg.db_path)
    try:
        upsert_archive(
            conn,
            {
                "file_path": str(path),
                "status": "CATALOGUED",
                "artist": "Artist",
                "title": "Song",
                "codec": "alac",
                "channels": 6,
                "bitrate": 600_000,
                "duration": 2.0,
                "audio_hash": "a" * 64,
                "finalized_at": "2026-01-01 00:00:00",
            },
        )
        conn.commit()
    finally:
        conn.close()


def test_purge_keeps_the_row_when_the_delete_fails(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    mod = _load("musaeus_purge_multichannel.py", "purge_l5")
    song = cfg.alac_library / "batch" / "song.m4a"
    _insert_six_channel(cfg, song)
    monkeypatch.setattr(mod, "get_config", lambda: cfg)
    monkeypatch.setattr(mod, "_probe_channels", lambda path: 6)
    monkeypatch.setattr("musaeus.masters_lock.hold_for_process", lambda **kw: None)
    monkeypatch.setattr(sys, "argv", ["prog", "--apply"])

    real_unlink = Path.unlink

    def fail_trash(self: Path, *args, **kwargs):
        if self.name.startswith(".trash-"):
            raise PermissionError("file is locked")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_trash)

    rc = mod.main()

    assert rc == 0
    assert song.exists(), "the master was not put back after the failed unlink"
    conn = sqlite3.connect(cfg.db_path)
    try:
        row = conn.execute("SELECT file_path FROM archive WHERE file_path = ?", (str(song),))
        assert row.fetchone() is not None, "the row was purged for a file still on disk"
    finally:
        conn.close()
    assert cfg.tunemymusic_csv_path.exists()


def test_purge_logs_the_wanted_row_for_a_missing_file(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    mod = _load("musaeus_purge_multichannel.py", "purge_l6")
    gone = cfg.alac_library / "batch" / "gone.m4a"
    _insert_six_channel(cfg, gone, create=False)
    monkeypatch.setattr(mod, "get_config", lambda: cfg)
    monkeypatch.setattr("musaeus.masters_lock.hold_for_process", lambda **kw: None)
    monkeypatch.setattr(sys, "argv", ["prog", "--apply"])

    rc = mod.main()

    assert rc == 0
    conn = sqlite3.connect(cfg.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM archive").fetchone()[0] == 0
    finally:
        conn.close()
    csv_text = cfg.tunemymusic_csv_path.read_text(encoding="utf-8")
    assert str(gone) in csv_text, "a missing multichannel row was purged with no re-source record"
    assert "physical file deleted" not in csv_text


def test_loudness_does_not_fabricate_a_write_record_for_an_outside_edit(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    mod = _load("write_master_loudness_tags.py", "loudness_l10")
    song = cfg.alac_archive / "batch" / "song.m4a"
    song.parent.mkdir(parents=True, exist_ok=True)
    song.write_bytes(b"tags already right")
    conn = open_db(cfg.db_path)
    try:
        upsert_archive(
            conn,
            {
                "file_path": str(song),
                "status": "CATALOGUED",
                "artist": "Artist",
                "title": "Song",
                "audio_hash": "b" * 64,
            },
        )
        conn.execute(
            "UPDATE archive SET finalized_at = '2026-01-01 00:00:00' WHERE file_path = ?",
            (str(song),),
        )
        conn.commit()
    finally:
        conn.close()

    class FakeMP4:
        tags = None

        def __init__(self, path=None):
            pass

    import mutagen.mp4

    monkeypatch.setattr(mutagen.mp4, "MP4", FakeMP4)
    monkeypatch.setattr(mod, "get_config", lambda: cfg)
    monkeypatch.setattr(mod, "wanted", lambda tags, lufs, measured: {})
    monkeypatch.setattr("musaeus.masters_lock.hold_for_process", lambda **kw: None)
    monkeypatch.setattr(sys, "argv", ["prog", "--execute"])

    assert mod.main() == 0
    conn = sqlite3.connect(cfg.db_path)
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM events WHERE event_type = 'LOUDNESS_TAGS_WRITTEN' "
            "AND file_path = ?",
            (str(song),),
        ).fetchone()[0]
    finally:
        conn.close()
    assert count == 0, "tag equality alone fabricated a LOUDNESS_TAGS_WRITTEN event"

    rep = doctor.Report()
    doctor._changed_outside_musaeus(cfg, rep)
    (finding,) = [f for f in rep.findings if f.check == "changed outside MUSAEUS"]
    assert finding.level == "warn", finding.detail


def test_loudness_limit_caps_stale_copy_cleanup(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    mod = _load("write_master_loudness_tags.py", "loudness_limit")
    open_db(cfg.db_path).close()
    album = cfg.alac_archive / "batch"
    album.mkdir(parents=True)
    for i in range(3):
        (album / f"song{i}.m4a.tagging").write_bytes(b"stale copy")
    monkeypatch.setattr(mod, "get_config", lambda: cfg)
    monkeypatch.setattr("musaeus.masters_lock.hold_for_process", lambda **kw: None)
    monkeypatch.setattr(sys, "argv", ["prog", "--execute", "--limit", "1"])

    assert mod.main() == 0
    left = sorted((cfg.alac_archive).rglob("*.m4a.tagging"))
    assert len(left) == 2, "--limit did not cap stale-copy cleanup"
