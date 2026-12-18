"""Audit M21 and L9: strip_track records its writes and undo checks identity.

M21: the strip rewrote masters with no catalogue update and no write event, so
doctor reported MUSAEUS's own write as an outside edit and archive.track kept
the removed number. L9: --undo restored a recorded track number onto whatever
recording now sat at the path, because the journal identified the file by path
only.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import strip_track as st  # noqa: E402

from musaeus import doctor  # noqa: E402
from musaeus.config import MusicConfig  # noqa: E402
from musaeus.db import open_db, upsert_archive  # noqa: E402
from musaeus.hasher import audio_hash  # noqa: E402

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not available")


def _make_m4a(path: Path, *, track: int | None = None, freq: int = 440) -> None:
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency={freq}:d=1",
        "-c:a",
        "alac",
        "-metadata",
        "title=Song",
    ]
    if track is not None:
        cmd += ["-metadata", f"track={track}"]
    cmd += [str(path)]
    subprocess.run(cmd, check=True, capture_output=True)


def _vault_cfg(tmp_path: Path, monkeypatch) -> MusicConfig:
    root = tmp_path / "vault"
    runs = tmp_path / "RUNS"
    monkeypatch.setenv("MUSAEUS_VAULT_ROOT", str(root))
    monkeypatch.setenv("MUSAEUS_RUNS_ROOT", str(runs))
    cfg = MusicConfig.from_env()
    cfg.ensure_dirs()
    open_db(cfg.db_path).close()
    return cfg


def test_apply_clears_archive_track_and_records_a_strip_event(tmp_path, monkeypatch):
    cfg = _vault_cfg(tmp_path, monkeypatch)
    root = tmp_path / "archive"
    root.mkdir()
    song = root / "song.m4a"
    _make_m4a(song, track=11)
    conn = open_db(cfg.db_path)
    try:
        upsert_archive(
            conn,
            {
                "file_path": str(song),
                "status": "CATALOGUED",
                "artist": "Artist",
                "title": "Song",
                "track": 11,
                "audio_hash": audio_hash(song, strict=True),
            },
        )
        conn.commit()
    finally:
        conn.close()
    journal = tmp_path / "journal.jsonl"
    monkeypatch.setattr(
        sys,
        "argv",
        ["strip_track.py", "--root", str(root), "--apply", "--journal", str(journal)],
    )

    assert st.main() == 0

    conn = sqlite3.connect(cfg.db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT track FROM archive WHERE file_path = ?", (str(song),)).fetchone()
        assert row["track"] is None, "archive.track still names the stripped number"
        events = conn.execute(
            "SELECT event_type, file_path FROM events WHERE event_type = 'STRIP_TRACK'"
        ).fetchall()
        assert [(e["event_type"], e["file_path"]) for e in events] == [("STRIP_TRACK", str(song))]
    finally:
        conn.close()
    record = json.loads(journal.read_text(encoding="utf-8").splitlines()[0])
    assert record["audio_hash"] == audio_hash(song, strict=True)


def test_apply_then_undo_restores_archive_track_and_records_a_write(tmp_path, monkeypatch):
    cfg = _vault_cfg(tmp_path, monkeypatch)
    root = tmp_path / "archive"
    root.mkdir()
    song = root / "song.m4a"
    _make_m4a(song, track=11)
    conn = open_db(cfg.db_path)
    try:
        upsert_archive(
            conn,
            {
                "file_path": str(song),
                "status": "CATALOGUED",
                "artist": "Artist",
                "title": "Song",
                "track": 11,
                "audio_hash": audio_hash(song, strict=True),
            },
        )
        conn.commit()
    finally:
        conn.close()
    journal = tmp_path / "journal.jsonl"
    monkeypatch.setattr(
        sys,
        "argv",
        ["strip_track.py", "--root", str(root), "--apply", "--journal", str(journal)],
    )
    assert st.main() == 0

    # Make only a fresh undo write able to satisfy doctor's write check.
    conn = sqlite3.connect(cfg.db_path)
    conn.execute("UPDATE events SET ts = datetime('now', '-2 days') WHERE event_type = 'STRIP_TRACK'")
    conn.commit()
    track = conn.execute("SELECT track FROM archive WHERE file_path = ?", (str(song),)).fetchone()[0]
    conn.close()
    assert track is None

    monkeypatch.setattr(sys, "argv", ["strip_track.py", "--undo", str(journal)])
    assert st.main() == 0

    conn = sqlite3.connect(cfg.db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT track FROM archive WHERE file_path = ?", (str(song),)).fetchone()
        assert row["track"] == 11, "undo did not restore archive.track"
        events = conn.execute(
            "SELECT event_type, new_value, note FROM events WHERE file_path = ? ORDER BY id",
            (str(song),),
        ).fetchall()
        assert len(events) == 2
        undo_event = events[1]
        assert undo_event["event_type"] == "STRIP_TRACK"
        assert undo_event["event_type"] in doctor._WRITE_EVENTS
        assert undo_event["new_value"] == "11"
        assert "restored" in undo_event["note"]
    finally:
        conn.close()

    rep = doctor.Report()
    doctor._changed_outside_musaeus(cfg, rep)
    (finding,) = [f for f in rep.findings if f.check == "changed outside MUSAEUS"]
    assert finding.level == "ok", finding.detail


def test_undo_refuses_a_file_replaced_since_the_strip(tmp_path, monkeypatch):
    cfg = _vault_cfg(tmp_path, monkeypatch)
    monkeypatch.setenv("MUSAEUS_RUNS_ROOT", str(cfg.runs_root))
    song = tmp_path / "song.m4a"
    other = tmp_path / "other.m4a"
    _make_m4a(song, track=11, freq=440)
    _make_m4a(other, track=None, freq=880)
    original_hash = audio_hash(song, strict=True)
    journal = tmp_path / "journal.jsonl"
    with journal.open("w", encoding="utf-8") as fh:
        st.journal_values(fh, song, {"track": [11]}, tmp_path, audio_hash=original_hash)

    # A different recording now sits at the recorded path.
    song.write_bytes(other.read_bytes())

    counts = st.undo(journal)

    assert counts["restored"] == 0
    assert counts["file replaced since the strip -- refused"] == 1
    from mutagen.mp4 import MP4

    assert "trkn" not in (MP4(str(song)).tags or {}), "undo wrote onto a different recording"
