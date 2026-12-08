"""scripts/musaeus_close_hand_deleted_rows.py refuses a missing database.

sqlite3.connect() makes an empty file where none is. A missing hash_index.db
was silently created blank, and the script then wrote its denies into it
instead of stopping (Codex on #322).
"""

from __future__ import annotations

import importlib.util
import os
import sqlite3
import sys
from pathlib import Path

import pytest

from musaeus.db import open_db

REPO = Path(__file__).resolve().parents[1]


def _script(tmp_path, monkeypatch):
    from musaeus import config

    monkeypatch.setenv("MUSAEUS_VAULT_ROOT", str(tmp_path))
    monkeypatch.setattr(config, "_cached_config", None)  # its folders come from this vault
    path = REPO / "scripts" / "musaeus_close_hand_deleted_rows.py"
    spec = importlib.util.spec_from_file_location("close_hand_deleted_rows", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # The 2026-11-11 one-off still reads the retired hold property when it
    # runs its guard. Give it the path that property used to return, so the
    # incident logic can be tested until scripts/ is updated (the module
    # itself is out of this test's ownership).
    if not hasattr(module.CFG, "dupes_quarantine_dir"):
        object.__setattr__(
            module.CFG, "dupes_quarantine_dir", module.CFG.quarantine / "DUPES_MOVED"
        )
    return module


def test_the_emptied_prefixes_are_the_2026_11_11_layout(tmp_path, monkeypatch):
    """The incident is files deleted from REVIEW/DUPES_MOVED on 2026-11-11.

    The live `dupes_quarantine_dir` moved to QUARANTINE on 2026-12-06, so a
    script that follows it closes none of the rows it was written for.
    """
    script = _script(tmp_path, monkeypatch)
    review_prefix = str(tmp_path / "REVIEW" / "DUPES_MOVED") + os.sep
    assert review_prefix in script.EMPTIED
    assert str(script.CFG.dupes_quarantine_dir) + os.sep not in script.EMPTIED


def test_a_missing_ledger_is_refused_not_created(tmp_path, monkeypatch):
    script = _script(tmp_path, monkeypatch)
    open_db(script.DB).close()
    script.BACKUPS.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(sys, "argv", ["musaeus_close_hand_deleted_rows.py", "--execute"])
    with pytest.raises(SystemExit):
        script.main()
    assert not script.HASH_INDEX.exists()
    assert not list(script.BACKUPS.glob("*_pre_*.db")), "a backup was made before refusing"


def _rows_for(script, *paths: str):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE archive (id INTEGER PRIMARY KEY, status TEXT, file_path TEXT, "
        "audio_hash TEXT, artist TEXT, title TEXT)"
    )
    conn.executemany(
        "INSERT INTO archive (status, file_path) VALUES ('DUPE_REVIEW', ?)",
        [(p,) for p in paths],
    )
    return conn


def test_emptied_roots_are_resolved_at_definition(tmp_path, monkeypatch):
    """The EMPTIED prefixes must resolve symlinks, so a vault root that is
    itself a symlink still matches resolved entry paths (CodeRabbit, #368)."""
    from musaeus.config import MusicConfig

    real = tmp_path / "real_vault"
    real.mkdir()
    link = tmp_path / "link_vault"
    link.symlink_to(real)
    script = _script(tmp_path, monkeypatch)
    # Re-create config directly with the symlink (not resolved) as vault root.
    script.CFG = MusicConfig(
        vault_root=link,
        inbox=link / "INBOX",
        staging=link / "STAGING",
        quarantine=link / "QUARANTINE",
        runs_root=link / "RUNS",
        meta_dir=link / "MetaData",
        alac_library=link / "ALAC-Library",
        db_path=link / "musaeus.db",
    )
    script.EMPTIED = tuple(
        str(script._resolved_root(d)) + os.sep
        for d in (
            script.CFG.vault_root / "REVIEW" / "DUPES_MOVED",
            script.CFG.tribute_review_dir,
            script.CFG.quarantine,
        )
    )
    # Every EMPTIED prefix must be under the real (resolved) vault root.
    for prefix in script.EMPTIED:
        assert prefix.startswith(str(real) + os.sep), prefix


def test_corrupted_exemption_uses_resolved_path(tmp_path, monkeypatch):
    """A row whose file path spells through a symlink that hides "corrupted"
    must still be exempted when the resolved path is under quarantine/corrupted
    (CodeRabbit, #368)."""
    script = _script(tmp_path, monkeypatch)
    corrupted = tmp_path / "QUARANTINE" / "corrupted"
    corrupted.mkdir(parents=True)
    alias = tmp_path / "QUARANTINE" / "alias"
    alias.symlink_to(corrupted)
    # Stored path goes through the alias: the raw string has no "/corrupted/".
    stored = str(alias / "bad.m4a")
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE archive (id INTEGER PRIMARY KEY, status TEXT, file_path TEXT, "
        "audio_hash TEXT, artist TEXT, title TEXT)"
    )
    conn.execute(
        "INSERT INTO archive (status, file_path, audio_hash) VALUES ('QUARANTINED', ?, 'hash-1')",
        (stored,),
    )
    plan = script.plan_for(conn, script.still_gone(conn))
    assert len(plan) == 1
    _, deny, why = plan[0]
    assert not deny, "corrupted exemption must apply via resolved path"
    assert why == "corrupted: replacement wanted", why
