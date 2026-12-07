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
