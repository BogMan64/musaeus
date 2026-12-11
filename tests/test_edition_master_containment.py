"""A master inside ALAC-Archival that points outside it must not be baked.

2026-12-10 security review, recommendation 2: a plain ``is_relative_to``
passes a symlink that sits under the masters root but points at a file
outside it. The edition planner would then read, and the bake encode, a file
that is not in the library. The planner compares the real paths instead.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

from musaeus import edition_build as eb
from musaeus.edition_ledger import Copy, open_ledger, record

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="creating a symlink on Windows needs a privilege the test cannot assume",
)


def _archive(rows: list[tuple[str, str]]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE archive (
            file_path TEXT PRIMARY KEY, audio_hash TEXT, codec TEXT,
            lufs REAL, lufs_tp REAL, size_bytes INTEGER, status TEXT,
            decode_ok INTEGER, duration REAL, sample_rate INTEGER,
            title TEXT, artist TEXT, album TEXT)"""
    )
    for path, audio_hash in rows:
        conn.execute(
            "INSERT INTO archive VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (path, audio_hash, "alac", None, None, 1, "CATALOGUED", 1,
             240.0, 44_100, "T", "A", "Al"),
        )  # fmt: skip
    return conn


def test_a_symlink_that_points_outside_the_masters_tree_is_skipped(tmp_path: Path) -> None:
    masters = tmp_path / "Libraries" / "ALAC-Archival"
    edition = tmp_path / "Libraries" / "ALAC_Library"
    masters.mkdir(parents=True)
    edition.mkdir(parents=True)

    outside = tmp_path / "outside.m4a"
    outside.write_bytes(b"not in the library")
    link = masters / "link.m4a"
    link.symlink_to(outside)

    inside = masters / "inside.m4a"
    inside.write_bytes(b"a real master")

    conn = _archive([(str(link), "h-link"), (str(inside), "h-inside")])
    ledger = open_ledger(tmp_path / "editions.db")
    record(
        ledger,
        Copy(
            edition="lossless",
            master_hash="h-link",
            master_path=str(link),
            master_mtime_ns=None,
            output_path=str(edition / "link.m4a"),
            built_at="2026-12-10T00:00:00Z",
            achieved_lufs=None,
            mode="alac",
        ),
    )
    try:
        plan = eb.make_plan(conn, ledger, masters, edition)
    finally:
        conn.close()
        ledger.close()

    assert str(link) in plan.outside_masters, (
        "a symlink under the masters root pointing outside must be reported, not baked"
    )
    assert all(m.path != link for m, _ in plan.bake), "the outside file must not be baked"
    assert any(m.path == inside for m, _ in plan.bake), "the real master must still be planned"
    assert any(c.master_hash == "h-link" for c in plan.kept), (
        "a skipped master still counts as live, so its existing copy is kept"
    )
