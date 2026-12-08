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

from musaeus.db import open_db, open_hash_index

REPO = Path(__file__).resolve().parents[1]


def _script(tmp_path, monkeypatch):
    from musaeus import config

    monkeypatch.setenv("MUSAEUS_VAULT_ROOT", str(tmp_path))
    monkeypatch.setattr(config, "_cached_config", None)  # its folders come from this vault
    path = REPO / "scripts" / "musaeus_close_hand_deleted_rows.py"
    spec = importlib.util.spec_from_file_location("close_hand_deleted_rows", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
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


def test_still_gone_ignores_the_current_duplicate_hold(tmp_path, monkeypatch):
    """The 2026-11-11 script must close only that incident's rows.

    QUARANTINE/ is in EMPTIED, and today's duplicate hold is inside it, so a
    missing file there would otherwise be closed with the hand-deletion note
    and its audio denied (CodeRabbit, #368).
    """
    script = _script(tmp_path, monkeypatch)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE archive (id INTEGER PRIMARY KEY, status TEXT, file_path TEXT, "
        "audio_hash TEXT, artist TEXT, title TEXT)"
    )
    historical = str(tmp_path / "REVIEW" / "DUPES_MOVED" / "old" / "a.m4a")
    current = str(tmp_path / "QUARANTINE" / "DUPES_MOVED" / "2026-12-06" / "b.m4a")
    conn.executemany(
        "INSERT INTO archive (status, file_path) VALUES ('DUPE_REVIEW', ?)",
        [(historical,), (current,)],
    )

    found = [r["file_path"] for r in script.still_gone(conn)]

    assert found == [historical]


def test_coincident_current_and_historical_hold_roots_are_refused(tmp_path, monkeypatch):
    """Pointing MUSAEUS_QUARANTINE at REVIEW makes today's hold the incident's.

    Both then have the same prefix. Dropping the exclusion would close today's
    hold with the incident's note; keeping it would close none of the rows this
    script exists for. Neither guess is written: the run refuses and says what
    to change (CodeRabbit, #368).
    """
    monkeypatch.setenv("MUSAEUS_QUARANTINE", str(tmp_path / "REVIEW"))
    script = _script(tmp_path, monkeypatch)
    note = script.coincident_hold_note()
    assert note and "REVIEW" in note
    assert "does not rewrite the paths" in note, "changing the setting alone cannot fix the rows"

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE archive (id INTEGER PRIMARY KEY, status TEXT, file_path TEXT, "
        "audio_hash TEXT, artist TEXT, title TEXT)"
    )
    with pytest.raises(script.AmbiguousHold):
        script.still_gone(conn)

    monkeypatch.setattr(sys, "argv", ["musaeus_close_hand_deleted_rows.py", "--execute"])
    with pytest.raises(SystemExit) as stopped:
        script.main()
    assert "REVIEW" in str(stopped.value)


def test_a_missing_ledger_is_refused_not_created(tmp_path, monkeypatch):
    script = _script(tmp_path, monkeypatch)
    open_db(script.DB).close()
    script.BACKUPS.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(sys, "argv", ["musaeus_close_hand_deleted_rows.py", "--execute"])
    with pytest.raises(SystemExit):
        script.main()
    assert not script.HASH_INDEX.exists()
    assert not list(script.BACKUPS.glob("*_pre_*.db")), "a backup was made before refusing"


def test_a_hold_nested_inside_the_emptied_tree_is_refused(tmp_path, monkeypatch):
    """A current hold inside REVIEW/DUPES_MOVED is still indistinguishable.

    The exclusion in still_gone removes every row under the hold's prefix, so
    an incident row filed below it was silently left open (CodeRabbit, #368).
    """
    nested = tmp_path / "REVIEW" / "DUPES_MOVED" / "2026-11-01"
    monkeypatch.setenv("MUSAEUS_QUARANTINE", str(nested))
    script = _script(tmp_path, monkeypatch)
    assert script.coincident_hold_note() != ""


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


def test_a_row_under_an_alias_of_todays_hold_is_not_closed(tmp_path, monkeypatch):
    """A symlinked parent gives today's hold a second spelling.

    The row's string is not under QUARANTINE/DUPES_MOVED/, but where it lives
    is, so it is today's hold and must not be closed with the incident's note
    (CodeRabbit, #368).
    """
    script = _script(tmp_path, monkeypatch)
    hold = tmp_path / "QUARANTINE" / "DUPES_MOVED"
    hold.mkdir(parents=True)
    (tmp_path / "QUARANTINE" / "alias").symlink_to(hold)
    today = str(tmp_path / "QUARANTINE" / "alias" / "2026-12-06" / "x.m4a")
    historical = str(tmp_path / "REVIEW" / "DUPES_MOVED" / "old" / "a.m4a")

    found = [r["file_path"] for r in script.still_gone(_rows_for(script, today, historical))]

    assert found == [historical]


def test_a_review_symlink_to_quarantine_is_refused(tmp_path, monkeypatch):
    """REVIEW pointing at QUARANTINE is one folder with two spellings.

    A row filed under either reads the same on disk, so the script cannot
    tell today's hold from the incident's. It refuses instead of closing
    (CodeRabbit, #368).
    """
    (tmp_path / "QUARANTINE").mkdir()
    (tmp_path / "REVIEW").symlink_to(tmp_path / "QUARANTINE")
    script = _script(tmp_path, monkeypatch)

    assert script.coincident_hold_note() != ""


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


# ── --dry-run: the preview writes neither database nor backups ──────────────


def _preview_fixture(tmp_path, monkeypatch):
    """A live database with one incident row whose file is gone."""
    script = _script(tmp_path, monkeypatch)
    conn = open_db(script.DB)
    missing = script.CFG.vault_root / "REVIEW" / "DUPES_MOVED" / "2026-11-11" / "a.m4a"
    conn.execute(
        "INSERT INTO archive (status, file_path, audio_hash, artist, title) "
        "VALUES ('DUPE_REVIEW', ?, 'hash-a', 'Artist', 'Title')",
        (str(missing),),
    )
    conn.commit()
    conn.close()
    open_hash_index(script.HASH_INDEX).close()
    return script, missing


def test_dry_run_reports_the_plan_and_writes_nothing(tmp_path, monkeypatch, capsys):
    """The preview exists so the 30-day close can be read before it runs.

    It fails on the parent commit because the option does not exist there
    (argparse: `unrecognized arguments: --dry-run`).
    """
    script, missing = _preview_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "argv", ["musaeus_close_hand_deleted_rows.py", "--dry-run"])

    assert script.main() == 0
    out = capsys.readouterr().out
    assert "would close 1 rows" in out

    conn = sqlite3.connect(str(script.DB))
    left = conn.execute(
        "SELECT COUNT(*) FROM archive WHERE file_path = ?", (str(missing),)
    ).fetchone()[0]
    conn.close()
    assert left == 1, "the preview deleted a row"
    assert not list(script.BACKUPS.glob("*_pre_*.db")), "the preview made a backup"
    assert not missing.exists()
