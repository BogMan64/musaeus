"""Audit M25-M28 and L15: empty PCM, timeout fallback, re-encoded GHOSTs, decided groups."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import pytest

from musaeus import hasher
from musaeus.config import MusicConfig
from musaeus.context import RunContext
from musaeus.db import add_duplicate_member, open_db, upsert_archive
from musaeus.stages import corrupt, sentinel
from musaeus.stages.sentinel import SentinelStage, _get_pending


class _Pipe:
    def __init__(self, data: bytes = b""):
        self._data = data
        self._pos = 0

    def read(self, n: int = -1) -> bytes:
        if n < 0:
            n = len(self._data) - self._pos
        chunk = self._data[self._pos : self._pos + n]
        self._pos += len(chunk)
        return chunk

    def close(self) -> None:
        pass


class _Proc:
    def __init__(self, out: bytes = b""):
        self.stdout = _Pipe(out)
        self.stderr = _Pipe()
        self.returncode = 0

    def wait(self, timeout=None) -> int:
        self.returncode = 0
        return 0

    def poll(self) -> int:
        return 0

    def kill(self) -> None:
        pass


def test_hasher_rejects_a_clean_exit_with_no_pcm(monkeypatch):
    monkeypatch.setattr(hasher.subprocess, "Popen", lambda *a, **k: _Proc(b""))
    monkeypatch.setattr(hasher, "_probe_audio_meta", lambda p: (44100, 1.0))
    with pytest.raises(hasher.HasherError, match="decoded to no audio"):
        hasher.audio_hash(Path("/nonexistent/zero.flac"))


def test_corrupt_gate_rejects_a_zero_sample_stream(monkeypatch):
    def fake_run(cmd, **kwargs):
        return CompletedProcess(cmd, 0, stdout="out_time_us=0\nprogress=end\n", stderr="")

    monkeypatch.setattr(corrupt.subprocess, "run", fake_run)
    ok, reason = corrupt.ffmpeg_decode_check(Path("/nonexistent/zero.flac"))
    assert ok is False
    assert "decoded to no audio" in reason


def test_audio_hash_checked_never_accepts_the_timeout_fallback(monkeypatch):
    seen = {}

    def fake(path, *, allow_fallback=True):
        seen["allow_fallback"] = allow_fallback
        return "a" * 64, ""

    monkeypatch.setattr(hasher, "_audio_hash_and_stderr", fake)
    h, err, _said = hasher.audio_hash_checked(Path("/x.flac"))
    assert h == "a" * 64 and err is None
    assert seen["allow_fallback"] is False


def test_timeout_is_environmental_not_a_wanted_replacement():
    assert sentinel._is_environmental("audio decode timed out (>30s) for /x.flac")


def test_add_duplicate_member_keeps_a_decided_keeper_single_and_untouched():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE duplicates (group_id TEXT, file_path TEXT, duplicate_type TEXT, "
        "confidence REAL, run_id TEXT, audio_hash TEXT, status TEXT DEFAULT 'pending')"
    )
    conn.execute("CREATE TABLE archive (file_path TEXT PRIMARY KEY, audio_hash TEXT)")
    conn.execute("INSERT INTO archive VALUES ('/keep.flac', 'h')")
    conn.execute(
        "INSERT INTO duplicates VALUES ('g', '/keep.flac', 'EXACT', 1.0, 'old', 'h', 'keep')"
    )
    add_duplicate_member(conn, "g", "/keep.flac", "EXACT", "new")
    rows = conn.execute("SELECT file_path, status, run_id FROM duplicates").fetchall()
    assert len(rows) == 1
    assert rows[0]["status"] == "keep" and rows[0]["run_id"] == "old"

    add_duplicate_member(conn, "g", "/arrival.flac", "EXACT", "new")
    rows = conn.execute("SELECT file_path, status FROM duplicates ORDER BY file_path").fetchall()
    assert [(r["file_path"], r["status"]) for r in rows] == [
        ("/arrival.flac", "pending"),
        ("/keep.flac", "keep"),
    ]

    # A fresh group still records both members.
    calloc = sqlite3.connect(":memory:")
    calloc.execute(
        "CREATE TABLE duplicates (group_id TEXT, file_path TEXT, duplicate_type TEXT, "
        "confidence REAL, run_id TEXT, audio_hash TEXT, status TEXT DEFAULT 'pending')"
    )
    calloc.execute("CREATE TABLE archive (file_path TEXT PRIMARY KEY, audio_hash TEXT)")
    add_duplicate_member(calloc, "new", "/a.flac", "EXACT", "r")
    add_duplicate_member(calloc, "new", "/b.flac", "EXACT", "r")
    assert calloc.execute("SELECT COUNT(*) FROM duplicates").fetchone()[0] == 2


@pytest.fixture
def ctx(tmp_path: Path) -> RunContext:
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
    return RunContext.new(cfg, open_db(cfg.db_path), dry_run=False)


def test_returning_reencoded_ghost_keeps_the_arrival_hash_and_status(ctx, tmp_path):
    back = tmp_path / "downmixed.flac"
    back.write_bytes(b"AUDIO")
    arrival = "a" * 64
    upsert_archive(
        ctx.conn,
        {
            "file_path": str(back),
            "status": "GHOST",
            "audio_hash": arrival,
            "canon_action": "CONVERTED",
        },
    )
    ctx.conn.execute(
        "UPDATE archive SET canon_action = 'CONVERTED' WHERE file_path = ?", (str(back),)
    )
    ctx.conn.commit()

    with (
        patch("musaeus.stages.sentinel.file_hash", return_value="f" * 64),
        patch("musaeus.stages.sentinel.audio_hash_checked", return_value=("b" * 64, None, "")),
    ):
        result = SentinelStage().execute(ctx)

    assert result.success, result.errors
    row = ctx.conn.execute(
        "SELECT status, audio_hash FROM archive WHERE file_path = ?", (str(back),)
    ).fetchone()
    assert row["audio_hash"] == arrival, "the arrival hash was overwritten by the re-encode"
    assert row["status"] == "HASHED"


def test_returning_downmixed_ghost_keeps_the_arrival_hash_and_prior_status(ctx, tmp_path):
    back = tmp_path / "downmixed.flac"
    back.write_bytes(b"AUDIO")
    arrival = "a" * 64
    upsert_archive(
        ctx.conn,
        {
            "file_path": str(back),
            "status": "GHOST",
            "audio_hash": arrival,
        },
    )
    ctx.conn.execute(
        "UPDATE archive SET canon_action = 'PASSTHROUGH', audio_hash_is_arrival = 1 "
        "WHERE file_path = ?",
        (str(back),),
    )
    ctx.conn.execute(
        "INSERT INTO events (run_id, event_type, file_path, old_value, new_value, stage) "
        "VALUES (?, 'GHOST_FOUND', ?, 'CATALOGUED', 'GHOST', 'sentinel')",
        (ctx.run_id, str(back)),
    )
    ctx.conn.commit()

    with (
        patch("musaeus.stages.sentinel.file_hash", return_value="f" * 64),
        patch("musaeus.stages.sentinel.audio_hash_checked", return_value=("b" * 64, None, "")),
    ):
        result = SentinelStage().execute(ctx)

    assert result.success, result.errors
    row = ctx.conn.execute(
        "SELECT status, audio_hash, audio_hash_is_arrival FROM archive WHERE file_path = ?",
        (str(back),),
    ).fetchone()
    assert row["audio_hash"] == arrival, "the arrival hash was overwritten by the downmix"
    assert row["status"] == "CATALOGUED", "the row lost the status it had before going GHOST"
    assert row["audio_hash_is_arrival"] == 1


def test_a_ghost_that_vanishes_after_selection_is_not_reported_again(ctx, tmp_path):
    gone = tmp_path / "gone.flac"
    upsert_archive(ctx.conn, {"file_path": str(gone), "status": "GHOST", "audio_hash": None})
    ctx.conn.commit()
    assert _get_pending(ctx.conn) == []

    # Even if a GHOST reaches run() with its file gone, it is skipped quietly.
    fake = [{"file_path": str(gone), "status": "GHOST", "audio_hash": None}]
    with patch("musaeus.stages.sentinel._get_pending", return_value=fake):
        result = SentinelStage().execute(ctx)
    assert result.files_errored == 0
    events = ctx.conn.execute(
        "SELECT COUNT(*) FROM events WHERE event_type='GHOST_FOUND'"
    ).fetchone()[0]
    assert events == 0
