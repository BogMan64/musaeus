"""Audit L2 and L3: failed edition ledger writes and half-finished quarantines."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from musaeus import edition_build as eb
from musaeus import edition_ledger as el
from musaeus.config import MusicConfig
from musaeus.context import RunContext
from musaeus.db import deny_hash, ensure_deny_list, open_db, open_hash_index, upsert_archive
from musaeus.stages import deny_list
from musaeus.stages.deny_list import DenyListStage

H = "abcdef0123456789" * 4


# ── L2: edition copy published but ledger record failed ─────────────────────


def _bake_returns_a_copy(root: Path):
    def baked(m, want, kind, known, allow_click=False):
        tmp = want.with_name(want.name + eb.TMP_SUFFIX)
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(b"a copy")
        return tmp, SimpleNamespace(achieved_lufs=-14.0, mode="linear", recipe=None, measured=None)

    return baked


def test_record_failure_forgets_the_row_and_keeps_the_copy_for_adoption(tmp_path, monkeypatch):
    root = tmp_path / "Libraries" / "ALAC_Library"
    target = root / "Rock" / "A" / "song.m4a"
    master = eb.Master(tmp_path / "master.m4a", "h1", "alac", None, None, 1, None)
    monkeypatch.setattr(eb, "_bake_one", _bake_returns_a_copy(root))

    def broken_record(ledger, copy):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(eb, "record", broken_record)
    ledger = el.open_ledger(tmp_path / "editions.db")
    try:
        out = eb.execute(
            eb.Plan(bake=[(master, target)]),
            ledger,
            root,
            kind=eb.LOSSLESS_KIND,
            progress=lambda s: None,
        )
        assert target.exists(), (
            "the copy was carved out even though the ledger row could be forgotten"
        )
        assert out.failed and out.baked == 0
        assert el.copies(ledger, "lossless") == {}
    finally:
        ledger.close()


def test_when_the_ledger_also_cannot_forget_the_copy_is_removed(tmp_path, monkeypatch):
    root = tmp_path / "Libraries" / "ALAC_Library"
    target = root / "Rock" / "A" / "song.m4a"
    master = eb.Master(tmp_path / "master.m4a", "h1", "alac", None, None, 1, None)
    monkeypatch.setattr(eb, "_bake_one", _bake_returns_a_copy(root))

    def broken_record(ledger, copy):
        raise sqlite3.OperationalError("disk full")

    def broken_forget(ledger, edition, master_hash):
        raise sqlite3.OperationalError("read only")

    monkeypatch.setattr(eb, "record", broken_record)
    monkeypatch.setattr(eb, "forget", broken_forget)
    ledger = el.open_ledger(tmp_path / "editions.db")
    try:
        out = eb.execute(
            eb.Plan(bake=[(master, target)]),
            ledger,
            root,
            kind=eb.LOSSLESS_KIND,
            progress=lambda s: None,
        )
        assert out.failed and out.baked == 0
        assert not target.exists(), "a copy the ledger cannot know about was left in the edition"
        assert not list(target.parent.glob("*" + eb.TMP_SUFFIX))
    finally:
        ledger.close()


# ── L3: deny-list quarantine crash recovery ─────────────────────────────────


@pytest.fixture
def vault(tmp_path: Path) -> MusicConfig:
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
    for d in (cfg.inbox, cfg.quarantine, cfg.alac_library, cfg.hash_index_path.parent):
        d.mkdir(parents=True, exist_ok=True)
    return cfg


@pytest.fixture
def ctx(vault) -> RunContext:
    return RunContext.new(vault, open_db(vault.db_path), dry_run=False)


def _deny(ctx):
    conn = open_hash_index(ctx.config.hash_index_path)
    ensure_deny_list(conn)
    deny_hash(conn, "h" * 64, "removed by owner decision", "old.m4a")
    conn.commit()
    conn.close()


def test_a_stranded_quarantine_copy_with_matching_audio_is_adopted(ctx, monkeypatch):
    _deny(ctx)
    src = ctx.config.inbox / "returning.m4a"
    stranded = ctx.config.quarantine / "denied" / "returning.m4a"
    stranded.parent.mkdir(parents=True, exist_ok=True)
    stranded.write_bytes(b"the held audio")
    upsert_archive(
        ctx.conn,
        {
            "file_path": str(src),
            "status": "HASHED",
            "audio_hash": "h" * 64,
            "artist": "X",
            "title": "Y",
        },
    )
    ctx.conn.commit()
    monkeypatch.setattr(deny_list, "audio_hash_safe", lambda p: ("h" * 64, None))

    result = DenyListStage().run(ctx)

    row = ctx.conn.execute("SELECT status, file_path, finalized_at FROM archive").fetchone()
    assert row["status"] == "QUARANTINED"
    assert Path(row["file_path"]) == stranded
    assert row["finalized_at"] is None
    assert result.files_errored == 0
    assert any("adopted from quarantine" in n for n in result.notes)


def test_a_missing_source_with_no_held_copy_is_an_error_not_a_phantom_row(ctx):
    _deny(ctx)
    src = ctx.config.inbox / "gone.m4a"
    upsert_archive(
        ctx.conn,
        {
            "file_path": str(src),
            "status": "HASHED",
            "audio_hash": "h" * 64,
            "artist": "X",
            "title": "Y",
        },
    )
    ctx.conn.commit()

    result = DenyListStage().run(ctx)

    row = ctx.conn.execute("SELECT status, file_path FROM archive").fetchone()
    assert row["status"] == "HASHED", "the row was pointed at a quarantine file that does not exist"
    assert result.files_errored == 1
    assert any("recorded file is gone" in e for e in result.errors)


def test_a_target_name_owned_by_a_row_is_not_chosen(ctx, monkeypatch):
    _deny(ctx)
    src = ctx.config.inbox / "returning.m4a"
    src.write_bytes(b"audio")
    upsert_archive(
        ctx.conn,
        {
            "file_path": str(src),
            "status": "HASHED",
            "audio_hash": "h" * 64,
            "artist": "X",
            "title": "Y",
        },
    )
    # Another row already owns the plain quarantine path, though no file is there.
    upsert_archive(
        ctx.conn,
        {
            "file_path": str(ctx.config.quarantine / "denied" / "returning.m4a"),
            "status": "GHOST",
            "audio_hash": "g" * 64,
        },
    )
    ctx.conn.commit()
    monkeypatch.setattr(deny_list, "audio_hash_safe", lambda p: (None, "bad"))

    result = DenyListStage().run(ctx)

    row = ctx.conn.execute("SELECT file_path FROM archive WHERE status = 'QUARANTINED'").fetchone()
    moved = Path(row["file_path"])
    assert moved.name == "returning (2).m4a", f"clobbered another row's path: {moved}"
    assert moved.exists()
    assert result.files_errored == 0


def test_a_wrong_audio_file_in_quarantine_is_not_adopted(ctx, monkeypatch):
    _deny(ctx)
    src = ctx.config.inbox / "returning.m4a"
    wrong = ctx.config.quarantine / "denied" / "unrelated.m4a"
    wrong.parent.mkdir(parents=True, exist_ok=True)
    wrong.write_bytes(b"different audio")
    upsert_archive(
        ctx.conn,
        {"file_path": str(src), "status": "HASHED", "audio_hash": "h" * 64},
    )
    ctx.conn.commit()
    monkeypatch.setattr(deny_list, "audio_hash_safe", lambda p: ("x" * 64, None))

    result = DenyListStage().run(ctx)

    row = ctx.conn.execute("SELECT status, file_path FROM archive").fetchone()
    assert row["status"] == "HASHED" and row["file_path"] == str(src)
    assert wrong.exists() and result.files_errored == 1
    assert any("recorded file is gone" in e for e in result.errors)
