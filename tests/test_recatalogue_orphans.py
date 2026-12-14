"""scripts/musaeus_recatalogue_orphans.py adds the rows the catalogue lacks.

The script must use the rebuild's one row builder, write only on --execute,
and close a ghost row only when its audio is in no other row.
"""

from __future__ import annotations

import ast
import inspect
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from musaeus.config import MusicConfig
from musaeus.db import ALBUM_BEFORE_THE_CHECK, open_db, upsert_archive

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not available")

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "musaeus_recatalogue_orphans.py"


def _audio(
    path: Path,
    *,
    artist: str = "The 5th Dimension",
    title: str = "Aquarius",
    album: str = "The Age of Aquarius",
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
         "-i", "sine=frequency=440:duration=2", "-c:a", "alac", str(path)],
        check=True,
    )  # fmt: skip
    from mutagen.mp4 import MP4

    tags = MP4(path)
    tags["\xa9ART"], tags["\xa9nam"], tags["\xa9alb"] = artist, title, album
    tags.save()


def _cfg(tmp_path: Path) -> MusicConfig:
    cfg = MusicConfig(
        vault_root=tmp_path,
        inbox=tmp_path / "INBOX",
        staging=tmp_path / "STAGING",
        quarantine=tmp_path / "QUARANTINE",
        runs_root=tmp_path / "RUNS",
        meta_dir=tmp_path / "MetaData",
        alac_library=tmp_path / "Libraries" / "ALAC_Library",
        db_path=tmp_path / "musaeus.db",
    )
    cfg.ensure_dirs()
    return cfg


def _script():
    import scripts.musaeus_recatalogue_orphans as mod

    return mod


def _vault_with_orphan_and_ghost(tmp_path: Path):
    cfg = _cfg(tmp_path)
    song = cfg.alac_archive / "Pop" / "Artist" / "Album" / "Artist - Song.m4a"
    _audio(song, artist="Artist", title="Song", album="Album")
    orphan = cfg.alac_archive / "Pop" / "Artist" / "Album" / "Artist - Lost.m4a"
    _audio(orphan, title="Lost")
    ghost_path = cfg.alac_archive / "Pop" / "Gone" / "Gone - Missing.m4a"

    conn = open_db(cfg.db_path)
    upsert_archive(
        conn,
        {"file_path": str(song), "status": "CATALOGUED", "artist": "Artist", "title": "Song"},
    )
    upsert_archive(
        conn,
        {
            "file_path": str(ghost_path),
            "status": "CATALOGUED",
            "artist": "Gone",
            "title": "Missing",
            "audio_hash": "a" * 64,
        },
    )
    conn.commit()
    conn.close()
    return cfg, orphan, ghost_path


def test_dry_run_writes_nothing(tmp_path, capsys):
    cfg, orphan, ghost_path = _vault_with_orphan_and_ghost(tmp_path)

    assert _script().main([], cfg=cfg) == 0
    out = capsys.readouterr().out
    assert "files with no row   : 1" in out
    assert "rows with no file   : 1" in out
    assert "[DRY RUN]" in out

    conn = open_db(cfg.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM archive").fetchone()[0] == 2
        assert (
            conn.execute("SELECT 1 FROM archive WHERE file_path=?", (str(orphan),)).fetchone()
            is None
        )
        assert (
            conn.execute("SELECT 1 FROM archive WHERE file_path=?", (str(ghost_path),)).fetchone()
            is not None
        )
    finally:
        conn.close()


def test_execute_adds_the_file_and_closes_the_ghost(tmp_path, capsys):
    cfg, orphan, ghost_path = _vault_with_orphan_and_ghost(tmp_path)

    conn = open_db(cfg.db_path)
    conn.execute(
        "INSERT INTO archive_tier_hashes (path, sha256) VALUES (?, ?)",
        (str(ghost_path), "c" * 64),
    )
    conn.execute(
        "INSERT INTO validation_issues (file_path, issue) VALUES (?, ?)",
        (str(ghost_path), "test issue"),
    )
    conn.commit()
    conn.close()

    assert _script().main(["--execute"], cfg=cfg) == 0
    capsys.readouterr()

    conn = open_db(cfg.db_path)
    try:
        row = conn.execute("SELECT * FROM archive WHERE file_path=?", (str(orphan),)).fetchone()
        assert row is not None
        assert row["status"] == "CATALOGUED"
        assert row["artist"] == "The 5th Dimension"
        assert row["title"] == "Lost"
        assert row["album"] == "The Age of Aquarius"
        assert row["audio_hash"] and len(row["audio_hash"]) == 64
        assert row["finalized_at"] == row["last_modified"]
        assert row["album_verified_at"] == ALBUM_BEFORE_THE_CHECK
        assert (
            conn.execute("SELECT 1 FROM archive WHERE file_path=?", (str(ghost_path),)).fetchone()
            is None
        )
        assert (
            conn.execute(
                "SELECT 1 FROM archive_tier_hashes WHERE path=?", (str(ghost_path),)
            ).fetchone()
            is None
        )
        assert (
            conn.execute(
                "SELECT 1 FROM validation_issues WHERE file_path=?", (str(ghost_path),)
            ).fetchone()
            is None
        )
        assert conn.execute(
            "SELECT 1 FROM events WHERE event_type='RECATALOGUED' AND file_path=?",
            (str(orphan),),
        ).fetchone()
        assert conn.execute(
            "SELECT 1 FROM events WHERE event_type='GHOST_ROW_CLOSED' AND file_path=?",
            (str(ghost_path),),
        ).fetchone()
    finally:
        conn.close()

    assert list((cfg.runs_root / "reports").glob("recatalogue_orphans_*.jsonl"))
    backups = list(cfg.db_history_dir.glob("musaeus_pre_recatalogue-orphans_*.db"))
    assert len(backups) == 1
    bconn = sqlite3.connect(backups[0])
    try:
        assert bconn.execute("SELECT COUNT(*) FROM archive").fetchone()[0] == 2
        assert bconn.execute(
            "SELECT 1 FROM archive WHERE file_path=?", (str(ghost_path),)
        ).fetchone()
    finally:
        bconn.close()


def test_a_ghost_whose_audio_is_still_catalogued_is_kept(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    live = cfg.alac_archive / "Pop" / "Artist" / "Album" / "Artist - Song.m4a"
    _audio(live, artist="Artist", title="Song", album="Album")
    ghost_path = cfg.alac_archive / "Pop" / "Gone" / "Gone - Missing.m4a"

    conn = open_db(cfg.db_path)
    upsert_archive(
        conn,
        {
            "file_path": str(live),
            "status": "CATALOGUED",
            "artist": "Artist",
            "title": "Song",
            "audio_hash": "d" * 64,
        },
    )
    upsert_archive(
        conn,
        {
            "file_path": str(ghost_path),
            "status": "CATALOGUED",
            "artist": "Gone",
            "title": "Missing",
            "audio_hash": "d" * 64,
        },
    )
    conn.commit()
    conn.close()

    assert _script().main(["--execute"], cfg=cfg) == 0
    out = capsys.readouterr().out
    assert "kept: its audio is still catalogued at" in out

    conn = open_db(cfg.db_path)
    try:
        assert conn.execute(
            "SELECT 1 FROM archive WHERE file_path=?", (str(ghost_path),)
        ).fetchone()
    finally:
        conn.close()


def test_the_script_reuses_the_rebuild_row_builder():
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "musaeus.rebuild_from_disk":
            imported |= {alias.name for alias in node.names}
    assert {"row_for_file", "insert_row"} <= imported

    forbidden = {"_probe", "_extract_meta", "_read_all_tags", "audio_hash_safe", "file_hash"}
    called = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert not (called & forbidden), called & forbidden


def test_a_ghost_without_an_audio_hash_is_kept(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    live = cfg.alac_archive / "Pop" / "Artist" / "Album" / "Artist - Song.m4a"
    _audio(live, artist="Artist", title="Song", album="Album")
    ghost_path = cfg.alac_archive / "Pop" / "Gone" / "Gone - Missing.m4a"

    conn = open_db(cfg.db_path)
    upsert_archive(
        conn,
        {"file_path": str(live), "status": "CATALOGUED", "artist": "Artist", "title": "Song"},
    )
    upsert_archive(
        conn,
        {
            "file_path": str(ghost_path),
            "status": "CATALOGUED",
            "artist": "Gone",
            "title": "Missing",
        },
    )
    conn.commit()
    conn.close()

    assert _script().main(["--execute"], cfg=cfg) == 0
    assert "kept: no audio hash" in capsys.readouterr().out

    conn = open_db(cfg.db_path)
    try:
        assert conn.execute(
            "SELECT 1 FROM archive WHERE file_path=?", (str(ghost_path),)
        ).fetchone()
    finally:
        conn.close()


def test_a_plan_that_changed_is_refused(tmp_path, capsys):
    cfg, orphan, ghost_path = _vault_with_orphan_and_ghost(tmp_path)
    script = _script()
    ro = script._read_only(cfg.db_path)
    try:
        plan = script.build_plan(cfg, ro)
    finally:
        ro.close()

    _audio(cfg.alac_archive / "Pop" / "Artist" / "Album" / "Artist - Late.m4a", title="Late")

    assert script.apply_plan(cfg, plan) == 1
    assert "changed since the plan was made" in capsys.readouterr().err

    conn = open_db(cfg.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM archive").fetchone()[0] == 2
        assert (
            conn.execute("SELECT 1 FROM archive WHERE file_path=?", (str(orphan),)).fetchone()
            is None
        )
        assert (
            conn.execute("SELECT 1 FROM archive WHERE file_path=?", (str(ghost_path),)).fetchone()
            is not None
        )
    finally:
        conn.close()


def test_a_rebuild_uses_the_same_row_builder():
    from musaeus import rebuild_from_disk

    assert "row_for_file(" in inspect.getsource(rebuild_from_disk.scan_and_rebuild)
