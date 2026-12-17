"""Audit L13 and L14: the hash-index check reports both directions and alarms on NULL rows."""

from __future__ import annotations

from pathlib import Path

from musaeus.config import MusicConfig
from musaeus.context import RunContext
from musaeus.db import open_db, open_hash_index, record_finalized_hash, upsert_archive
from musaeus.stages.audit import AuditStage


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
    cfg.ensure_dirs()
    return RunContext.new(cfg, open_db(cfg.db_path), dry_run=False)


def _add_row(ctx: RunContext, name: str, audio_hash: str | None) -> Path:
    path = ctx.config.alac_archive / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"not decoded by audit")
    upsert_archive(
        ctx.conn,
        {"file_path": str(path), "status": "CATALOGUED", "audio_hash": audio_hash},
    )
    ctx.conn.execute(
        "UPDATE archive SET finalized_at = datetime('now') WHERE file_path = ?",
        (str(path),),
    )
    ctx.conn.commit()
    return path


def test_hash_index_entries_with_no_row_and_no_file_are_reported(tmp_path):
    ctx = _ctx(tmp_path)
    path = _add_row(ctx, "a/master.m4a", "a" * 64)
    idx = open_hash_index(ctx.config.hash_index_path)
    record_finalized_hash(idx, "a" * 64, str(path))
    for n in range(2):
        record_finalized_hash(
            idx, f"{n}" * 64, str(tmp_path / "ALAC-Archive" / "gone" / f"{n}.m4a")
        )
    idx.commit()
    idx.close()

    result = AuditStage().run(ctx)

    text = "\n".join(result.notes)
    assert result.success, text
    assert "2 hash-index entry(ies) name no finalized row and no file on disk" in text
    assert "every finalized row's hash is in the hash index" in text


def test_null_hash_finalized_row_fails_and_missing_index_is_reported(tmp_path):
    ctx = _ctx(tmp_path)
    path = _add_row(ctx, "a/master.m4a", None)
    assert not ctx.config.hash_index_path.exists()

    result = AuditStage().run(ctx)

    text = "\n".join(result.notes)
    assert not result.success, text
    assert f"finalized row has no audio_hash, so cross-batch dedup cannot see it: {path}" in text
    assert "no persistent hash index file was ever created" in text
