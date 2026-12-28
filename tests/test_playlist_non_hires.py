"""PlaylistStage writes Non_HiRes.m3u8 for non-Hi-Res masters.

Grey's cutoff (2026-12-23): Hi-Res is above CD. A track is Hi-Res when it
is lossless and either more than 48 kHz or more than 16-bit, so 24-bit at
44.1/48 kHz is Hi-Res. Lossy tracks, 44.1/48 kHz 16-bit or lower, and
tracks with neither value on record are listed.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from musaeus.context import RunContext
from musaeus.db import open_db, upsert_archive
from musaeus.stages.playlist import PlaylistStage, _is_hi_res

from .disposable_vault import make_disposable_vault


class TestIsHiRes:
    @pytest.mark.parametrize(
        ("codec", "sample_rate", "bit_depth", "expected"),
        [
            ("alac", 96000, 24, True),
            ("flac", 192000, 24, True),
            ("flac", 88200, None, True),
            ("alac", 44100, 24, True),
            ("alac", 48000, 24, True),
            ("alac", "44100", 24, True),
            ("flac", 44100, 32, True),
            ("alac", 48000, 16, False),
            ("alac", 44100, 16, False),
            ("alac", 44100, None, False),
            ("alac", 48000, None, False),
            ("alac", 48000, 0, False),
            ("alac", 44100, -24, False),
            ("flac", 22050, 24, False),
            ("aac", 96000, 24, False),
            ("mp3", 44100, 16, False),
            ("alac", None, None, False),
            ("alac", "bad", 24, False),
            ("alac", 0, 0, False),
            (None, 96000, 24, False),
        ],
    )
    def test_above_cd_and_lossless(self, codec, sample_rate, bit_depth, expected):
        assert _is_hi_res(codec, sample_rate, bit_depth) is expected


def _entries(playlist: Path) -> list[str]:
    return [
        ln.strip()
        for ln in playlist.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.startswith("#")
    ]


@pytest.fixture
def vault_with_mixed_qualities(tmp_path):
    dv = make_disposable_vault(tmp_path)
    lib = dv.cfg.alac_archive / "Rock" / "Artist" / "Album"
    lib.mkdir(parents=True, exist_ok=True)
    tracks = {
        "hi.m4a": ("alac", 96000, 24),
        "hires44.m4a": ("alac", 44100, 24),
        "cd.m4a": ("alac", 44100, 16),
        "lossy.m4a": ("aac", 44100, None),
        "unknown.m4a": (None, None, None),
    }
    for name in tracks:
        (lib / name).write_bytes(b"not really audio")
    conn = open_db(dv.cfg.db_path)
    for name, (codec, rate, depth) in tracks.items():
        path = lib / name
        conn.execute(
            "INSERT INTO archive (file_path, filename, artist, title, genre, year, status, "
            "codec, sample_rate, bit_depth) VALUES (?,?,?,?,?,?,'CATALOGUED',?,?,?)",
            (str(path), name, "Artist", name.split(".")[0], "Rock", "1970", codec, rate, depth),
        )
    conn.commit()
    yield dv, conn, dv.cfg.playlists
    conn.close()


def test_non_hires_playlist_lists_the_non_hires_tracks_only(vault_with_mixed_qualities):
    dv, conn, playlists = vault_with_mixed_qualities
    ctx = RunContext.new(dv.cfg, conn)
    result = PlaylistStage().run(ctx)
    ctx.finish()

    out = playlists / "Non_HiRes.m3u8"
    assert out.is_file()
    text = out.read_text(encoding="utf-8")
    assert text.startswith("#EXTM3U\n") and text.count("#EXTM3U") == 1
    entries = _entries(out)
    names = sorted(Path(e).name for e in entries)
    # The 24-bit 44.1 kHz track and the 96 kHz track are Hi-Res; the rest are not.
    assert names == ["cd.m4a", "lossy.m4a", "unknown.m4a"]
    assert all(e.startswith("../") for e in entries), entries
    assert all((out.parent / e).resolve().is_file() for e in entries), entries
    assert any("non-Hi-Res tracks: 3" in n for n in result.notes), result.notes


class TestBitDepthInArchive:
    def test_new_database_has_the_bit_depth_column(self, tmp_path):
        conn = open_db(tmp_path / "musaeus.db")
        cols = {r[1] for r in conn.execute("PRAGMA table_info(archive)")}
        cache_cols = {r[1] for r in conn.execute("PRAGMA table_info(metadata_cache)")}
        conn.close()
        assert "bit_depth" in cols
        assert "bit_depth" in cache_cols

    def test_upsert_archive_stores_bit_depth(self, tmp_path):
        conn = open_db(tmp_path / "musaeus.db")
        upsert_archive(
            conn,
            {"file_path": "/x/a.m4a", "status": "CATALOGUED", "codec": "alac", "bit_depth": 24},
        )
        got = conn.execute("SELECT bit_depth FROM archive WHERE file_path='/x/a.m4a'").fetchone()
        # An update that does not mention bit_depth leaves the stored value alone.
        upsert_archive(conn, {"file_path": "/x/a.m4a", "status": "CATALOGUED", "title": "Song"})
        row = conn.execute(
            "SELECT bit_depth, title FROM archive WHERE file_path='/x/a.m4a'"
        ).fetchone()
        conn.close()
        assert got[0] == 24
        assert row["bit_depth"] == 24 and row["title"] == "Song"

    def test_an_older_database_gets_the_column_on_open(self, tmp_path):
        db = tmp_path / "old.db"
        conn = open_db(db)
        conn.execute("INSERT INTO archive (file_path, title) VALUES ('/x/a.m4a', 'Song')")
        conn.commit()
        conn.close()
        # An archive from before bit_depth existed.
        old = sqlite3.connect(db)
        old.execute("ALTER TABLE archive DROP COLUMN bit_depth")
        old.execute("ALTER TABLE metadata_cache DROP COLUMN bit_depth")
        old.commit()
        old.close()
        conn = open_db(db)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(archive)")}
        cache_cols = {r[1] for r in conn.execute("PRAGMA table_info(metadata_cache)")}
        row = conn.execute(
            "SELECT bit_depth, title FROM archive WHERE file_path='/x/a.m4a'"
        ).fetchone()
        conn.close()
        assert "bit_depth" in cols
        assert "bit_depth" in cache_cols
        assert row["bit_depth"] is None and row["title"] == "Song"


def test_all_hi_res_library_writes_no_non_hires_playlist(tmp_path):
    dv = make_disposable_vault(tmp_path)
    lib = dv.cfg.alac_archive / "Rock" / "Artist" / "Album"
    lib.mkdir(parents=True, exist_ok=True)
    path = lib / "hi.m4a"
    path.write_bytes(b"not really audio")
    conn = open_db(dv.cfg.db_path)
    conn.execute(
        "INSERT INTO archive (file_path, filename, artist, title, genre, year, status, "
        "codec, sample_rate) VALUES (?,?,?,?,?,?,'CATALOGUED','alac',192000)",
        (str(path), "hi.m4a", "Artist", "Song", "Rock", "1970"),
    )
    conn.commit()
    ctx = RunContext.new(dv.cfg, conn)
    PlaylistStage().run(ctx)
    ctx.finish()
    assert not (dv.cfg.playlists / "Non_HiRes.m3u8").exists()
    conn.close()


def test_dry_run_names_the_playlist_and_writes_nothing(vault_with_mixed_qualities):
    dv, conn, playlists = vault_with_mixed_qualities
    ctx = RunContext.new(dv.cfg, conn)
    result = PlaylistStage().dry_run(ctx)
    ctx.finish()
    assert any("[DRY] Non_HiRes.m3u8  (3 tracks)" in n for n in result.notes), result.notes
    assert not (playlists / "Non_HiRes.m3u8").exists()
