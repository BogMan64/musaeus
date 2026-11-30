"""Audit 2026-11-30, F1: a cover that could NOT be written is still stamped
checked, and the next run therefore never asks again.

Two sites shared the omission. `_fetch_sidecar` reset the stamp when a lookup
was refused (review of the brief, B-2), but not when the cover arrived and the
local write then failed -- a full disk, a read-only folder, a `cover.jpg`
owned by another user. The row was left `art_checked_at = <now>, has_art = 0`,
and since a normal run selects only `art_checked_at IS NULL`, that song stayed
without art unless someone passed `--force`.

The undersized-upgrade path had the same shape: the cover arrived, the private
sidecar write failed, and the small cover was never retried.
"""

from __future__ import annotations

import shutil
import subprocess

import pytest

from musaeus import art_sources
from musaeus.config import MusicConfig
from musaeus.context import RunContext
from musaeus.db import open_db, upsert_archive
from musaeus.stages import albumart
from musaeus.stages.albumart import AlbumArtStage

pytestmark = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="requires ffmpeg and ffprobe",
)


def _context(tmp_path):
    cfg = MusicConfig(
        vault_root=tmp_path, inbox=tmp_path / "INBOX", staging=tmp_path / "STAGING",
        quarantine=tmp_path / "QUARANTINE", runs_root=tmp_path / "RUNS",
        meta_dir=tmp_path / "MetaData", alac_library=tmp_path / "ALAC-Library",
        db_path=tmp_path / "musaeus.db",
    )  # fmt: skip
    cfg.ensure_dirs()
    return RunContext.new(cfg, open_db(cfg.db_path), dry_run=False)


def _sound(path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=d=1",
                    "-c:a", "alac", str(path)], check=True)  # fmt: skip


def _embed_art(path, edge: int) -> None:
    art = path.with_suffix(".jpg")
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"color=c=red:s={edge}x{edge}:d=1", "-frames:v", "1", str(art)],
                   check=True)  # fmt: skip
    out = path.with_name("withart.m4a")
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(path), "-i", str(art),
                    "-map", "0:a", "-map", "1:v", "-c:a", "copy", "-c:v", "mjpeg",
                    "-disposition:v:0", "attached_pic", str(out)], check=True)  # fmt: skip
    out.replace(path)


def _song(ctx, tmp_path, art_edge: int | None = None):
    path = ctx.config.alac_library / "A" / "Album" / "A - Song.m4a"
    _sound(path)
    if art_edge is not None:
        _embed_art(path, art_edge)
    upsert_archive(ctx.conn, {"file_path": str(path), "status": "CATALOGUED", "artist": "A",
                              "album": "Album", "title": "Song"})  # fmt: skip
    ctx.conn.commit()
    return path


def _checked(ctx, path):
    return ctx.conn.execute(
        "SELECT art_checked_at FROM archive WHERE file_path = ?", (str(path),)
    ).fetchone()[0]


def _jpeg(ctx, tmp_path, edge: int = 600) -> bytes:
    out = tmp_path / f"offer{edge}.jpg"
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"color=c=blue:s={edge}x{edge}:d=1", "-frames:v", "1", str(out)],
                   check=True)  # fmt: skip
    return out.read_bytes()


def test_a_cover_that_could_not_be_written_is_asked_again(tmp_path, monkeypatch):
    ctx = _context(tmp_path)
    path = _song(ctx, tmp_path)
    calls = {"n": 0}
    blob = _jpeg(ctx, tmp_path)

    def fetch(*args, **kwargs):
        calls["n"] += 1
        return blob, "test source"

    monkeypatch.setattr(art_sources, "fetch_album_art", fetch)
    monkeypatch.setattr(art_sources, "fetch_artist_picture", lambda *a, **k: None)

    def no_space(target, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(albumart, "write_new", no_space)

    AlbumArtStage().run(ctx)

    assert _checked(ctx, path) is None, "a cover that could not be written was recorded as checked"

    # The next run has to ask again, not skip the song for good.
    before = calls["n"]
    AlbumArtStage().run(ctx)
    assert calls["n"] > before, "the second run did not ask again"


def test_a_small_cover_that_could_not_be_upgraded_is_asked_again(tmp_path, monkeypatch):
    ctx = _context(tmp_path)
    path = _song(ctx, tmp_path, art_edge=300)
    blob = _jpeg(ctx, tmp_path, edge=600)
    monkeypatch.setattr(art_sources, "fetch_album_art", lambda *a, **k: (blob, "test source"))
    monkeypatch.setattr(art_sources, "fetch_artist_picture", lambda *a, **k: None)

    def no_space(target, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(albumart, "write_new", no_space)

    AlbumArtStage().run(ctx)

    assert _checked(ctx, path) is None, "a failed upgrade was recorded as checked"
