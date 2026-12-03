"""The baseline is the backup's only honest reference.

Two findings from the 2026-12-01 audit, which belong in one pull request
because one falsifies the other's reference: H1 compares the monthly backup
against `archive_tier_hashes`, and M1 is the function that rewrites that table
when it decides a master was "replaced on purpose".
"""

from __future__ import annotations

import sqlite3

from musaeus.bitrot_repair import is_rot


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
