"""Audit M20 and L8: seed_deny_list checks the tier and disk and stays read-only.

M20: audio on disk in the archive tier with no row carrying its hash was
called removed content and written to the deny-list as the owner's decision.
L8: a dry run and --list created and committed the denied_hashes table.
"""

from __future__ import annotations

import importlib.util
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from musaeus.config import MusicConfig
from musaeus.db import ADVISORY_REASONS, open_db, open_hash_index

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "seed_deny_list.py"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _setup(tmp_path: Path, name: str, monkeypatch):
    root = tmp_path / name
    monkeypatch.setenv("MUSAEUS_VAULT_ROOT", str(root))
    monkeypatch.setenv("MUSAEUS_RUNS_ROOT", str(root / "RUNS"))
    cfg = MusicConfig(
        vault_root=root,
        inbox=root / "INBOX",
        staging=root / "STAGING",
        quarantine=root / "QUARANTINE",
        runs_root=root / "RUNS",
        meta_dir=root / "MetaData",
        alac_library=root / "Libraries" / "ALAC-Library",
        db_path=root / "musaeus.db",
    )
    cfg.ensure_dirs()
    open_db(cfg.db_path).close()
    idx = open_hash_index(cfg.hash_index_path)
    idx.execute(
        "CREATE TABLE IF NOT EXISTS finalized_hashes ("
        "audio_hash TEXT PRIMARY KEY, file_path TEXT, finalized_at TEXT)"
    )
    idx.commit()
    idx.close()
    mod = _load("seed_deny_list_test_" + name)
    mod.CFG = cfg
    mod.VAULT = cfg.vault_root
    mod.DB = cfg.db_path
    mod.LEDGER = cfg.hash_index_path
    return mod, cfg


def _add_ledger_entry(cfg: MusicConfig, audio_hash: str, file_path: str) -> None:
    idx = sqlite3.connect(cfg.hash_index_path)
    idx.execute(
        "INSERT INTO finalized_hashes (audio_hash, file_path) VALUES (?, ?)",
        (audio_hash, file_path),
    )
    idx.commit()
    idx.close()


def _make_m4a(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:d=1",
            "-c:a",
            "alac",
            str(path),
        ],
        check=True,
        capture_output=True,
    )


def test_audio_on_disk_in_the_archive_tier_is_skipped(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg needed")
    from musaeus.hasher import audio_hash

    mod, cfg = _setup(tmp_path, "disk", monkeypatch)
    master = cfg.alac_archive / "batch" / "song.m4a"
    _make_m4a(master)
    h = audio_hash(master, strict=True)
    _add_ledger_entry(cfg, h, str(cfg.alac_library / "old" / "gone.m4a"))
    monkeypatch.setattr(sys, "argv", ["prog", "--apply"])

    assert mod.main() == 0

    idx = sqlite3.connect(cfg.hash_index_path)
    try:
        row = idx.execute("SELECT * FROM denied_hashes WHERE audio_hash = ?", (h,)).fetchone()
    finally:
        idx.close()
    assert row is None, "a master sitting in the archive tier was denied"


def test_a_tier_hash_counts_as_held(tmp_path, monkeypatch):
    mod, cfg = _setup(tmp_path, "tier", monkeypatch)
    h = "c" * 64
    conn = sqlite3.connect(cfg.db_path)
    conn.execute(
        "INSERT INTO archive_tier_hashes (path, sha256, audio_hash) VALUES (?, ?, ?)",
        (str(cfg.alac_archive / "x.m4a"), "s", h),
    )
    conn.commit()
    conn.close()
    _add_ledger_entry(cfg, h, str(cfg.alac_library / "old" / "gone.m4a"))
    monkeypatch.setattr(sys, "argv", ["prog", "--apply"])

    assert mod.main() == 0

    idx = sqlite3.connect(cfg.hash_index_path)
    try:
        assert idx.execute("SELECT COUNT(*) FROM denied_hashes").fetchone()[0] == 0
    finally:
        idx.close()


def test_an_uncorroborated_entry_is_advisory_not_the_owners_decision(tmp_path, monkeypatch):
    mod, cfg = _setup(tmp_path, "advisory", monkeypatch)
    h = "d" * 64
    _add_ledger_entry(cfg, h, str(cfg.alac_library / "old" / "gone.m4a"))
    monkeypatch.setattr(sys, "argv", ["prog", "--apply"])

    assert mod.main() == 0

    idx = sqlite3.connect(cfg.hash_index_path)
    try:
        reason = idx.execute(
            "SELECT reason FROM denied_hashes WHERE audio_hash = ?", (h,)
        ).fetchone()[0]
    finally:
        idx.close()
    assert reason in ADVISORY_REASONS
    assert reason != "removed from the library by owner decision"


def test_dry_run_and_list_do_not_create_the_deny_list_table(tmp_path, monkeypatch):
    mod, cfg = _setup(tmp_path, "readonly", monkeypatch)
    h = "e" * 64
    _add_ledger_entry(cfg, h, str(cfg.alac_library / "old" / "gone.m4a"))
    before = cfg.hash_index_path.read_bytes()

    monkeypatch.setattr(sys, "argv", ["prog"])
    assert mod.main() == 0
    assert cfg.hash_index_path.read_bytes() == before

    monkeypatch.setattr(sys, "argv", ["prog", "--list"])
    assert mod.main() == 0
    assert cfg.hash_index_path.read_bytes() == before

    idx = sqlite3.connect(cfg.hash_index_path)
    try:
        table = idx.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='denied_hashes'"
        ).fetchone()
    finally:
        idx.close()
    assert table is None, "a dry run or --list created the denied_hashes table"
