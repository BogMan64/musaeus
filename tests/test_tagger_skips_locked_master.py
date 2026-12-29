"""Tagger skips a master in a locked archive and keeps going.

On 2026-12-26 a run stopped the tagger at file 5,150 of 15,108: the first
master in the locked `chattr +i` archive raised safe_save.MastersLocked,
which nothing caught, so the whole stage crashed. A locked master is the
archive's protection, not a fault: skip it, say how many were skipped, and
tag the rest.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from musaeus import safe_save
from musaeus.config import MusicConfig
from musaeus.context import RunContext
from musaeus.db import open_db, upsert_archive
from musaeus.stages.tagger import TaggerStage


def _ctx(tmp_path: Path) -> RunContext:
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


def _insert(ctx: RunContext, path: Path) -> None:
    upsert_archive(
        ctx.conn,
        {
            "file_path": str(path),
            "status": "CATALOGUED",
            "artist": "Canonical Artist",
            "album": "Canonical Album",
            "title": "Canonical Title",
            "genre": "Rock",
            "year": "2023",
            "track": 5,
        },
    )
    ctx.conn.commit()


def _old_tags(_path) -> dict[str, str]:
    return {
        "artist": "Old",
        "album": "Old",
        "title": "Old",
        "genre": "Old",
        "year": "2020",
        "track": "1",
        "albumartist": "",
    }


def test_locked_master_is_skipped_and_reported_and_the_rest_still_written(tmp_path):
    ctx = _ctx(tmp_path)
    locked = tmp_path / "locked.m4a"
    writable = tmp_path / "writable.m4a"
    locked.write_bytes(b"AUDIO")
    writable.write_bytes(b"AUDIO")
    _insert(ctx, locked)
    _insert(ctx, writable)

    def write(path, _changes):
        if path == locked:
            raise safe_save.MastersLocked("the file is immutable (chattr +i)")
        return True

    with (
        patch("musaeus.stages.tagger._read_tags", side_effect=_old_tags),
        patch("musaeus.stages.tagger._write_tags", side_effect=write),
    ):
        result = TaggerStage().run(ctx)

    assert result.files_changed == 1
    assert result.files_skipped == 1
    assert result.files_errored == 0
    assert result.success is True
    assert any("locked (+i)" in n and "1" in n for n in result.notes)
    assert any("immutable" in n for n in result.notes)
    writes = ctx.conn.execute(
        "SELECT file_path FROM events WHERE event_type = 'TAGGER_WRITE'"
    ).fetchall()
    assert [r[0] for r in writes] == [str(writable)]


def test_only_locked_masters_do_not_fail_the_stage(tmp_path):
    ctx = _ctx(tmp_path)
    locked = tmp_path / "locked.m4a"
    locked.write_bytes(b"AUDIO")
    _insert(ctx, locked)

    with (
        patch("musaeus.stages.tagger._read_tags", side_effect=_old_tags),
        patch(
            "musaeus.stages.tagger._write_tags",
            side_effect=safe_save.MastersLocked("the file is immutable (chattr +i)"),
        ),
    ):
        result = TaggerStage().run(ctx)

    assert result.success is True
    assert result.files_changed == 0
    assert result.files_errored == 0
    assert result.files_skipped == 1
    assert any("locked (+i)" in n for n in result.notes)
