"""Track and disc numbers: stripped by default, written only when asked.

Grey, 2026-12-22: unless someone answers Yes in setup, the numbers stay out
of the tags (the 2026-11-27 ruling). When they do answer Yes, MusicBrainz
supplies each song's place on its album and the tagger writes it.
"""

from __future__ import annotations

import shutil
import subprocess

import pytest
from mutagen.mp4 import MP4

from musaeus.network_policy import NetworkPolicy, policy
from musaeus.stages import mb_enrich
from musaeus.stages.tagger import TaggerStage, _read_tags, _write_tags
from musaeus.track_numbers import ENV_KEY, keep_track_numbers

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not available")


@pytest.fixture
def m4a(tmp_path):
    p = tmp_path / "song.m4a"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=1", "-c:a", "alac", str(p)],
        check=True,
        capture_output=True,
    )
    return p


def test_default_is_stripped(monkeypatch):
    monkeypatch.delenv(ENV_KEY, raising=False)
    assert keep_track_numbers() is False


def test_the_setting_reads_yes(monkeypatch):
    monkeypatch.setenv(ENV_KEY, "yes")
    assert keep_track_numbers() is True


def test_musicbrainz_numbers_are_not_written_when_off(monkeypatch, m4a):
    monkeypatch.delenv(ENV_KEY, raising=False)
    row = {
        "artist": "Toto",
        "title": "Rosanna",
        "album": "Toto IV",
        "mb_track_number": 3,
        "mb_disc_number": 1,
    }
    assert "track" not in TaggerStage()._compute_changes(row, _read_tags(m4a))
    assert "disc" not in TaggerStage()._compute_changes(row, _read_tags(m4a))


def test_musicbrainz_numbers_are_written_when_on(monkeypatch, m4a):
    monkeypatch.setenv(ENV_KEY, "yes")
    row = {
        "artist": "Toto",
        "title": "Rosanna",
        "album": "Toto IV",
        "track": 361,  # the old export id must never be written
        "mb_track_number": 3,
        "mb_disc_number": 1,
    }
    changes = TaggerStage()._compute_changes(row, _read_tags(m4a))
    assert changes["track"] == "3"
    assert changes["disc"] == "1"
    assert _write_tags(m4a, changes) is True
    tags = MP4(str(m4a)).tags
    assert tags["trkn"] == [(3, 0)]
    assert tags["disk"] == [(1, 0)]
    # A second pass finds nothing: the tag matches the row.
    assert "track" not in TaggerStage()._compute_changes(row, _read_tags(m4a))


def test_the_release_helper_reads_track_and_disc(monkeypatch):
    payload = {
        "media": [
            {
                "position": 1,
                "tracks": [{"number": "3", "title": "Rosanna"}],
            },
            {
                "position": 2,
                "tracks": [
                    {"number": "A1", "title": "Skip Me"},
                    {"number": "1", "title": "Africa"},
                ],
            },
        ]
    }
    monkeypatch.setattr(mb_enrich, "_mb_get", lambda path, params: payload)
    got = mb_enrich._release_track_numbers("REL-1")
    assert got["rosanna"] == (3, 1)
    assert got["africa"] == (1, 2)
    assert "skip me" not in got


def _ctx(tmp_path):
    from musaeus.config import MusicConfig
    from musaeus.context import RunContext
    from musaeus.db import open_db, upsert_archive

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
    cfg.meta_dir.mkdir(parents=True, exist_ok=True)
    ctx = RunContext.new(cfg, open_db(cfg.db_path), dry_run=False)
    p = cfg.alac_library / "Toto - Rosanna.m4a"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"audio")
    upsert_archive(
        ctx.conn,
        {
            "file_path": str(p),
            "status": "CATALOGUED",
            "artist": "Toto",
            "title": "Rosanna",
            "album": "Toto IV",
        },
    )
    ctx.conn.commit()
    return ctx


class _Resp:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return b"{}"


def test_mb_enrich_fills_the_numbers_only_when_wanted(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path)
    monkeypatch.setattr(mb_enrich, "urlopen", lambda *a, **k: _Resp())
    monkeypatch.setenv(ENV_KEY, "yes")

    def fake(path, params):
        if "inc" in params:
            return {"media": [{"position": 1, "tracks": [{"number": "3", "title": "Rosanna"}]}]}
        if path.startswith("release"):
            return {"releases": [{"id": "REL-1", "score": 100}]}
        return {"artists": [{"id": "ART-1", "name": "Toto", "score": 100}]}

    monkeypatch.setattr(mb_enrich, "_mb_get", fake)
    with policy(NetworkPolicy.ALLOWED):
        mb_enrich.MBEnrichStage().run(ctx)

    row = ctx.conn.execute(
        "SELECT mb_release_id, mb_track_number, mb_disc_number FROM archive"
    ).fetchone()
    assert row["mb_release_id"] == "REL-1"
    assert row["mb_track_number"] == 3
    assert row["mb_disc_number"] == 1


def test_mb_enrich_asks_no_track_numbers_when_off(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path)
    monkeypatch.setattr(mb_enrich, "urlopen", lambda *a, **k: _Resp())
    monkeypatch.delenv(ENV_KEY, raising=False)
    asked: list[str] = []

    def fake(path, params):
        asked.append(path)
        if path.startswith("release"):
            return {"releases": [{"id": "REL-1", "score": 100}]}
        return {"artists": [{"id": "ART-1", "name": "Toto", "score": 100}]}

    monkeypatch.setattr(mb_enrich, "_mb_get", fake)
    with policy(NetworkPolicy.ALLOWED):
        mb_enrich.MBEnrichStage().run(ctx)

    row = ctx.conn.execute("SELECT mb_release_id, mb_track_number FROM archive").fetchone()
    assert row["mb_release_id"] == "REL-1"
    assert row["mb_track_number"] is None
    assert "release/REL-1" not in asked
