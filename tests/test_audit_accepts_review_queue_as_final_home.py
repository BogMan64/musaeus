"""A held duplicate is finalized and legitimately placed -- not misplaced.

DUPE_REVIEW rows carry finalized_at, so audit's "must live under a final
root" check applies to them. The hold has moved three times: out of
Libraries/ to vault_root/REVIEW (2026-09-20), to QUARANTINE/DUPES_MOVED
(2026-12-06), and now to the system trash (2026-12-08). A row keeps
pointing at its trashed copy until the person empties the trash, so the
trash is the current final root.
"""

from pathlib import Path

from musaeus.config import MusicConfig
from musaeus.context import RunContext
from musaeus.db import open_db, open_hash_index, record_finalized_hash, upsert_archive
from musaeus.stages.audit import AuditStage


def test_audit_counts_the_review_queues_among_its_final_roots():
    src = (Path(__file__).resolve().parent.parent / "musaeus" / "stages" / "audit.py").read_text(
        encoding="utf-8"
    )
    block = src.split("final_roots = [", 1)[1].split("]", 1)[0]
    assert "trash.files_dir()" in block, "trashed dupes would be reported misplaced"
    assert "trash.files_dir_for(" in block, "the vault trash would be reported misplaced"
    # A legacy REVIEW/TRIBUTE_REMOVED tree may still hold finalized rows
    # while it empties; they are legitimately placed until then.
    assert "tribute_review_dir" in block
    # A hold left in REVIEW/DUPES_MOVED by an older version is still a
    # legitimate final home until that tree is emptied.
    assert "legacy_dupes_review_dir" in block
    # Every masters folder: the finalize target (alac_archive) first, then
    # any extra folder from MUSAEUS_ALAC_ARCHIVE_EXTRA.
    assert "archive_roots" in block
    # Not ALAC_Library since 2026-09-27: it holds the Lossless edition, and a
    # row pointing there is a copy posing as a master (the retired bake's
    # drift), which the audit must fail -- see test_audit.py,
    # test_a_row_pointing_into_the_edition_is_reported.
    assert "alac_library" not in block


def test_the_roots_are_config_derived_not_folder_names():
    src = (Path(__file__).resolve().parent.parent / "musaeus" / "stages" / "audit.py").read_text(
        encoding="utf-8"
    )
    block = src.split("final_roots = [", 1)[1].split("]", 1)[0]
    assert "DUPES_MOVED" not in block, "name-based root reintroduced"


def test_a_finalized_row_in_the_trash_is_accepted(tmp_path: Path, monkeypatch):
    """The trash is the current final home for a duplicate's losing copy."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    from musaeus import trash

    cfg = MusicConfig(
        vault_root=tmp_path / "vault",
        inbox=tmp_path / "vault" / "INBOX",
        staging=tmp_path / "vault" / "STAGING",
        quarantine=tmp_path / "vault" / "QUARANTINE",
        runs_root=tmp_path / "vault" / "RUNS",
        meta_dir=tmp_path / "vault" / "MetaData",
        alac_library=tmp_path / "vault" / "ALAC-Library",
        db_path=tmp_path / "vault" / "musaeus.db",
    )
    cfg.ensure_dirs()
    # The final-root check only runs when at least one root exists (a fresh
    # vault has none). Create one, so a missing trash root is a failure here
    # and not a check that never ran.
    cfg.alac_archive.mkdir(parents=True)
    ctx = RunContext.new(cfg, open_db(cfg.db_path), dry_run=False)

    trashed = trash.files_dir() / "Song.m4a"
    trashed.parent.mkdir(parents=True)
    trashed.write_bytes(b"x")
    audio_hash_val = "trashed-hash"
    upsert_archive(
        ctx.conn,
        {"file_path": str(trashed), "status": "DUPE_REVIEW", "audio_hash": audio_hash_val},
    )
    ctx.conn.execute(
        "UPDATE archive SET finalized_at = datetime('now') WHERE file_path = ?",
        (str(trashed),),
    )
    ctx.conn.commit()
    index = open_hash_index(cfg.hash_index_path)
    try:
        record_finalized_hash(index, audio_hash_val, str(trashed))
        index.commit()
    finally:
        index.close()

    result = AuditStage().execute(ctx)

    assert not any("no final root" in e for e in result.errors), result.errors
    assert result.success is True, result.errors


def test_a_finalized_row_in_the_legacy_hold_is_accepted(tmp_path: Path):
    """A behavioural case, not a source grep.

    A row finalized while it waited in REVIEW/DUPES_MOVED keeps finalized_at
    when it moves, so audit checks it like any other live row. While that
    tree still exists it is a legitimate final home (CodeRabbit, #368).
    """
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
    ctx = RunContext.new(cfg, open_db(cfg.db_path), dry_run=False)

    legacy = cfg.legacy_dupes_review_dir
    legacy.mkdir(parents=True)
    held = legacy / "Artist" / "Album" / "Song.m4a"
    held.parent.mkdir(parents=True)
    # Placeholder bytes: audit compares paths and the index, never decodes.
    held.write_bytes(b"x")
    audio_hash_val = "held-hash"
    upsert_archive(
        ctx.conn,
        {
            "file_path": str(held),
            "status": "DUPE_REVIEW",
            "audio_hash": audio_hash_val,
        },
    )
    ctx.conn.execute(
        "UPDATE archive SET finalized_at = datetime('now') WHERE file_path = ?",
        (str(held),),
    )
    ctx.conn.commit()
    index = open_hash_index(cfg.hash_index_path)
    try:
        record_finalized_hash(index, audio_hash_val, str(held))
        index.commit()
    finally:
        index.close()

    result = AuditStage().execute(ctx)

    assert not any("no final root" in e for e in result.errors), result.errors
    assert result.success is True, result.errors


def test_a_finalized_row_in_the_vault_trash_is_accepted(tmp_path: Path, monkeypatch):
    """A vault file's trash is on the vault disk, not under the home."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    from musaeus import trash

    vault = tmp_path / "vault"
    cfg = MusicConfig(
        vault_root=vault,
        inbox=vault / "INBOX",
        staging=vault / "STAGING",
        quarantine=vault / "QUARANTINE",
        runs_root=vault / "RUNS",
        meta_dir=vault / "MetaData",
        alac_library=vault / "ALAC-Library",
        db_path=vault / "musaeus.db",
    )
    cfg.ensure_dirs()
    cfg.alac_archive.mkdir(parents=True, exist_ok=True)

    real_device = trash._device_of
    vault_at = vault.absolute()

    def device(path: Path) -> int:
        p = Path(path).absolute()
        if p == vault_at or vault_at in p.parents:
            return 424242
        return real_device(path)

    monkeypatch.setattr(trash, "_device_of", device)
    monkeypatch.setattr(trash, "_topdir", lambda path: vault_at)

    trashed = trash.files_dir_for(cfg.alac_archive) / "Song.m4a"
    trashed.parent.mkdir(parents=True)
    trashed.write_bytes(b"x")
    audio_hash_val = "vault-trashed-hash"
    ctx = RunContext.new(cfg, open_db(cfg.db_path), dry_run=False)
    upsert_archive(
        ctx.conn,
        {"file_path": str(trashed), "status": "DUPE_REVIEW", "audio_hash": audio_hash_val},
    )
    ctx.conn.execute(
        "UPDATE archive SET finalized_at = datetime('now') WHERE file_path = ?",
        (str(trashed),),
    )
    ctx.conn.commit()
    index = open_hash_index(cfg.hash_index_path)
    try:
        record_finalized_hash(index, audio_hash_val, str(trashed))
        index.commit()
    finally:
        index.close()

    result = AuditStage().execute(ctx)

    assert not any("no final root" in e for e in result.errors), result.errors
    assert result.success is True, result.errors
