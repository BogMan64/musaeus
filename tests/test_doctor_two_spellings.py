"""`musaeus doctor`: one act filed under two spellings (Grey, 2026-10-11)."""

from __future__ import annotations

from pathlib import Path

import pytest

from musaeus import doctor
from musaeus.config import MusicConfig
from musaeus.db import open_db, upsert_archive


def _cfg(tmp_path: Path) -> MusicConfig:
    c = MusicConfig(
        vault_root=tmp_path,
        inbox=tmp_path / "INBOX",
        staging=tmp_path / "STAGING",
        quarantine=tmp_path / "QUARANTINE",
        runs_root=tmp_path / "RUNS",
        meta_dir=tmp_path / "MetaData",
        alac_library=tmp_path / "Libraries" / "ALAC_Library",
        db_path=tmp_path / "musaeus.db",
    )
    c.ensure_dirs()
    return c


def _finding(cfg, artists):
    conn = open_db(cfg.db_path)
    for i, a in enumerate(artists):
        upsert_archive(conn, {"file_path": f"/m/{i}.m4a", "status": "CATALOGUED", "artist": a})
    conn.commit()
    conn.close()
    rep = doctor.Report()
    doctor._one_act_two_spellings(cfg, rep)
    (f,) = [x for x in rep.findings if x.check == "one act, two spellings"]
    return f


def test_and_versus_ampersand_is_one_folder_now(tmp_path):
    """Folders spell "and" as "&" since 2026-10-12 (Grey), so "Jan And Dean"
    and "Jan & Dean" file in one folder: not two spellings (pre-merge review
    of #192). Their tags are artist_canon.tsv's to settle."""
    f = _finding(_cfg(tmp_path), ["Jan & Dean", "Jan And Dean", "Blondie"])
    assert f.level == "ok"


def test_punctuation_accents_and_the(tmp_path):
    f = _finding(
        _cfg(tmp_path),
        ["Run-DMC", "Run-D.M.C.", "José Feliciano", "Jose Feliciano", "The Who", "Who, The"],
    )
    assert f.count == 2  # Run-DMC and Feliciano; "The Who"/"Who, The" file as one


def test_distinct_acts_are_fine(tmp_path):
    """A member and a separately named group are not one act (Grey,
    2026-10-21). Steve Miller and Steve Miller Band are an act family now,
    covered below."""
    f = _finding(_cfg(tmp_path), ["Paul Simon", "Simon & Garfunkel", "Sonny & Cher"])
    assert f.level == "ok"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("Henry Mancini", "Henry Mancini & His Orchestra"),
        ("Isham Jones & His Orchestra", "Isham Jones Orchestra"),
        ("Junior Wells", "Junior Wells' Chicago Blues Band"),
        ("Royal Philharmonic Concert Orchestra", "Royal Philharmonic Orchestra"),
        ("The West End Orchestra & Singers", "The West End Orchestra"),
        ("Steve Miller", "Steve Miller Band"),
    ],
)
def test_act_family_folders_are_one_act(tmp_path, first, second):
    """The Desktop "Dublicate groupings" folders: one act under two names."""
    f = _finding(_cfg(tmp_path), [first, second])
    assert f.level == "warn"
    assert f.count == 1
