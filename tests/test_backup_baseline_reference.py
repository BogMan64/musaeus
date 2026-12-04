"""The baseline is the backup's only honest reference.

Two findings from the 2026-12-01 audit, which belong in one pull request
because one falsifies the other's reference: H1 compares the monthly backup
against `archive_tier_hashes`, and M1 is the function that rewrites that table
when it decides a master was "replaced on purpose".
"""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from musaeus import music_backup as mb
from musaeus.bitrot_repair import is_rot
from musaeus.hasher import audio_hash, file_hash

pytestmark = pytest.mark.skipif(
    not (shutil.which("rsync") and shutil.which("ffmpeg")),
    reason="requires rsync and ffmpeg",
)


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE archive ("
        " id INTEGER PRIMARY KEY, file_path TEXT, audio_hash TEXT,"
        " status TEXT, finalized_at TEXT)"
    )
    return conn


def _song(conn, path: str, audio: str, *, finalized: str = "2026-01-01") -> None:
    conn.execute(
        "INSERT INTO archive (file_path, audio_hash, status, finalized_at)"
        " VALUES (?, ?, 'CATALOGUED', ?)",
        (path, audio, finalized),
    )


def test_another_songs_bytes_at_this_path_are_rot_not_a_replacement() -> None:
    """The audit's M1, in one call.

    `b.m4a`'s bytes now sit where `a.m4a` was baselined. `is_rot` asked
    whether ANY catalogued row holds those bytes -- `b.m4a`'s own row does --
    so it answered "replaced on purpose" and the caller rewrote the baseline
    to b's audio. The lost recording became the recorded truth.
    """
    conn = _db()
    _song(conn, "/arch/B/b.m4a", "AUDIO-OF-B")

    assert is_rot(conn, "AUDIO-OF-B", path="/arch/A/a.m4a", baselined_at="2026-06-01") is True


def test_its_own_better_copy_at_its_own_path_is_still_on_purpose() -> None:
    """The case the path-blind test was added for must keep working.

    The swap tool files a better copy of the SAME song at its own path, so the
    row at that path carries the new audio. That is deliberate and must not be
    reverted.
    """
    conn = _db()
    _song(conn, "/arch/A/a.m4a", "AUDIO-OF-BETTER-COPY", finalized="2026-07-01")

    assert (
        is_rot(conn, "AUDIO-OF-BETTER-COPY", path="/arch/A/a.m4a", baselined_at="2026-06-01")
        is False
    )


def _tone(path: Path, freq: int = 440, seconds: int = 2) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq}:duration={seconds}",
            "-c:a",
            "alac",
            str(path),
            "-y",
        ],
        check=True,
        capture_output=True,  # fmt: skip
    )
    return path


def _vault(tmp_path: Path) -> tuple[Path, Path]:
    """A vault with one baselined master, and the master itself."""
    vault = tmp_path / "VAULT"
    master = vault / "Libraries" / "ALAC-Archival" / "A" / "a.m4a"
    _tone(master, 440)
    (vault / "MetaData").mkdir(parents=True)
    (vault / "_db_backups").mkdir()
    conn = sqlite3.connect(vault / "musaeus.db")
    conn.execute(
        "CREATE TABLE archive_tier_hashes ("
        " path TEXT PRIMARY KEY, sha256 TEXT, size_bytes INTEGER,"
        " baselined_at TEXT, audio_hash TEXT)"
    )
    original = audio_hash(master, strict=True)
    conn.execute(
        "CREATE TABLE archive ("
        " id INTEGER PRIMARY KEY, file_path TEXT, audio_hash TEXT,"
        " status TEXT, finalized_at TEXT)"
    )
    conn.execute(
        "INSERT INTO archive (file_path, audio_hash, status, finalized_at)"
        " VALUES (?, ?, 'CATALOGUED', '2026-01-01')",
        (str(master), original),
    )
    conn.execute(
        "INSERT INTO archive_tier_hashes VALUES (?, ?, ?, ?, ?)",
        (str(master), file_hash(master), master.stat().st_size, "2026-01-01", original),
    )
    conn.commit()
    conn.close()
    return vault, master


def test_a_rotted_master_does_not_cost_the_last_good_copy(tmp_path: Path) -> None:
    """The audit's H1, played out over three months with no bitrot check.

    Month 1 and 2 are clean. Between month 2 and 3 the master rots -- same
    shape, different audio. rsync copies the rotted bytes into month 3 (the
    good copy is hardlinked from month 1 and stays), `verify_copy` compares
    month 3 against month 3's master, agrees, and rotation then deletes month
    1: the only byte-exact copy of the recording.

    With the baseline read as the reference, month 3 is refused and every
    copy stays, so the repair has something to repair from.
    """
    vault, master = _vault(tmp_path)
    root = tmp_path / "NUC"
    root.mkdir()
    good = mb.run(vault, root, today="20260101").dest
    mb.run(vault, root, today="20260201")
    original = audio_hash(good / "ALAC-Archival" / "A" / "a.m4a", strict=True)

    _tone(master, 880)  # the rot, with the 15th-of-month check missed
    r = mb.run(vault, root, today="20260301")

    assert good.is_dir(), "the last good copy was deleted"
    assert r.removed == [], "a copy was rotated away while the master disagreed with its baseline"
    assert any("baseline" in p for p in r.problems), r.problems
    kept = audio_hash(good / "ALAC-Archival" / "A" / "a.m4a", strict=True)
    assert kept == original


def _sql(vault: Path, statement: str, params: tuple = ()) -> None:
    conn = sqlite3.connect(vault / "musaeus.db")
    conn.execute(statement, params)
    conn.commit()
    conn.close()


def test_a_copy_whose_bytes_moved_with_no_audio_baseline_is_not_passed(tmp_path: Path) -> None:
    """CodeRabbit, #355: a migrated vault carries rows with no audio_hash.

    db.py adds the column empty and only `bitrot --backfill-pcm` fills it, so
    the backup cannot assume every row has one. Bytes that differ with nothing
    to judge them by is not a pass.
    """
    vault, master = _vault(tmp_path)
    root = tmp_path / "NUC"
    root.mkdir()
    mb.run(vault, root, today="20260101")
    mb.run(vault, root, today="20260201")
    _sql(vault, "UPDATE archive_tier_hashes SET audio_hash = NULL")
    _tone(master, 880)

    r = mb.run(vault, root, today="20260301")

    assert any("baselined" in p for p in r.problems), r.problems
    assert r.removed == []


def test_a_check_that_matched_no_baselined_path_is_reported_not_passed(tmp_path: Path) -> None:
    """CodeRabbit, #355: a relocated archive made every lookup miss.

    Every file was skipped, no problem was recorded, and rotation ran on a
    check that compared nothing. This repository has shipped that shape twice.
    """
    vault, master = _vault(tmp_path)
    root = tmp_path / "NUC"
    root.mkdir()
    mb.run(vault, root, today="20260101")
    mb.run(vault, root, today="20260201")
    _sql(
        vault,
        "UPDATE archive_tier_hashes SET path = ?",
        (str(tmp_path / "ELSEWHERE" / "A" / "a.m4a"),),
    )

    r = mb.run(vault, root, today="20260301")

    assert any("compared nothing" in p for p in r.problems), r.problems
    assert r.removed == []


def test_an_undecodable_copy_is_not_verified(tmp_path: Path) -> None:
    """CodeRabbit, #355: a hash that raised was skipped, and the file counted
    as checked. rsync proves the copy matches the master; it proves nothing
    about either matching the baseline."""
    vault, master = _vault(tmp_path)
    root = tmp_path / "NUC"
    root.mkdir()
    mb.run(vault, root, today="20260101")
    mb.run(vault, root, today="20260201")
    master.write_bytes(b"not audio at all")

    r = mb.run(vault, root, today="20260301")

    assert any("could not be read" in p or "baselined" in p for p in r.problems), r.problems
    assert r.removed == []


def test_a_retag_is_not_a_disagreement(tmp_path: Path) -> None:
    """The tagger rewrites containers every run. Same audio, new bytes: that
    is not rot and must not stop the backup."""
    vault, master = _vault(tmp_path)
    root = tmp_path / "NUC"
    root.mkdir()
    mb.run(vault, root, today="20260101")
    mb.run(vault, root, today="20260201")
    tmp = master.with_suffix(".retag.m4a")
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(master),
            "-c",
            "copy",
            "-metadata",
            "comment=touched by the tagger",
            str(tmp),
            "-y",
        ],
        check=True,
        capture_output=True,  # fmt: skip
    )
    tmp.replace(master)

    r = mb.run(vault, root, today="20260301")

    assert not any("baselined" in p for p in r.problems), r.problems
    assert r.removed, "an unchanged recording should still allow rotation"


def test_a_transcode_blocks_rotation_until_the_baseline_is_refreshed(tmp_path: Path) -> None:
    """CodeRabbit, #355: `is_rot` excused a file whose row was finalized after
    the baseline, which is what a transcode does -- and it kept excusing it.
    Rot that landed on the transcoded master afterwards was then never seen.

    The baseline is the promise: while it is stale, no copy can be certified.
    The remedy is named in the message, and it does not delete anything.
    """
    vault, master = _vault(tmp_path)
    root = tmp_path / "NUC"
    root.mkdir()
    mb.run(vault, root, today="20260101")
    mb.run(vault, root, today="20260201")
    _tone(master, 660)  # a deliberate transcode: new audio, not baselined
    _sql(vault, "UPDATE archive SET finalized_at = '2026-02-15'")

    r = mb.run(vault, root, today="20260301")

    assert any("baselined" in p for p in r.problems), r.problems
    assert r.removed == []


def _legacy_vault(tmp_path: Path) -> tuple[Path, Path]:
    """A vault whose baseline table predates the `audio_hash` column.

    `db.py` adds that column in a migration, and only `open_db()` runs the
    migrations; the backup path never opens the vault's catalogue. A vault
    last touched by an older build still has the four-column table.
    """
    vault = tmp_path / "VAULT"
    master = vault / "Libraries" / "ALAC-Archival" / "A" / "a.m4a"
    _tone(master, 440)
    (vault / "MetaData").mkdir(parents=True)
    (vault / "_db_backups").mkdir()
    conn = sqlite3.connect(vault / "musaeus.db")
    conn.execute(
        "CREATE TABLE archive_tier_hashes ("
        " path TEXT PRIMARY KEY, sha256 TEXT NOT NULL, size_bytes INTEGER,"
        " baselined_at TEXT)"
    )
    conn.execute(
        "INSERT INTO archive_tier_hashes VALUES (?, ?, ?, ?)",
        (str(master), file_hash(master), master.stat().st_size, "2026-01-01"),
    )
    conn.commit()
    conn.close()
    return vault, master


def test_a_baseline_table_the_check_cannot_read_is_not_a_pass(tmp_path: Path) -> None:
    """CodeRabbit, #355: the query needed `audio_hash`, so an older table made
    the whole check raise and report nothing -- the byte baselines in `sha256`
    were never compared and rotation ran anyway."""
    vault, master = _legacy_vault(tmp_path)
    root = tmp_path / "NUC"
    root.mkdir()
    good = mb.run(vault, root, today="20260101").dest
    mb.run(vault, root, today="20260201")
    original = audio_hash(good / "ALAC-Archival" / "A" / "a.m4a", strict=True)

    _tone(master, 880)
    r = mb.run(vault, root, today="20260301")

    assert any("baseline" in p for p in r.problems), r.problems
    assert r.removed == []
    assert good.is_dir()
    assert audio_hash(good / "ALAC-Archival" / "A" / "a.m4a", strict=True) == original
