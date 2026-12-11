"""A master inside ALAC-Archival that points outside it must not be baked.

2026-12-10 security review, recommendation 2: a plain ``is_relative_to``
passes a symlink that sits under the masters root but points at a file
outside it. The edition planner would then read, and the bake encode, a file
that is not in the library. The planner compares the real paths instead.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

import pytest

from musaeus import edition_build as eb
from musaeus.db import SET_ASIDE_STATUSES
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


def _plan(
    tmp_path: Path,
    masters: Path,
    edition: Path,
    rows: list[tuple[str, str]],
) -> eb.Plan:
    conn = _archive(rows)
    ledger = open_ledger(tmp_path / "editions.db")
    try:
        return eb.make_plan(conn, ledger, masters, edition)
    finally:
        conn.close()
        ledger.close()


def _assert_contained(plan: eb.Plan, edition: Path) -> None:
    """Every bake writes under the edition."""
    real_edition = Path(os.path.realpath(edition))
    for _, target in plan.bake:
        real_target = Path(os.path.realpath(target))
        assert real_target.is_relative_to(real_edition), (
            f"bake target {target} resolves outside the edition: {real_target}"
        )


def test_a_parent_step_in_the_recorded_path_cannot_escape_the_edition(
    tmp_path: Path,
) -> None:
    """``ALAC-Archival/../ALAC-Archival/x`` passes a plain prefix check.

    Its place is ``edition/../ALAC-Archival/x``, which is the master again:
    the bake would overwrite the library file. The planner refuses the place.
    """
    masters = tmp_path / "Libraries" / "ALAC-Archival"
    edition = tmp_path / "Libraries" / "ALAC_Library"
    masters.mkdir(parents=True)
    edition.mkdir(parents=True)

    inside = masters / "A" / "Al" / "T.m4a"
    inside.parent.mkdir(parents=True)
    inside.write_bytes(b"a real master")
    escaped = masters / ".." / "ALAC-Archival" / "A" / "Al" / "T.m4a"

    other = masters / "B" / "Bl" / "U.m4a"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"another master")

    plan = _plan(
        tmp_path,
        masters,
        edition,
        [(str(escaped), "h-escaped"), (str(other), "h-other")],
    )

    assert all(m.path != escaped for m, _ in plan.bake), (
        "a path with a parent step must not be baked at the master"
    )
    assert any(m.path == escaped and "outside the edition" in why for m, why in plan.blocked)
    assert str(escaped) not in plan.makeable, "a refused place must not go to a budget"
    assert any(m.path == other for m, _ in plan.bake), "the real master is still planned"
    _assert_contained(plan, edition)


def test_a_symlinked_directory_inside_the_edition_cannot_escape_it(
    tmp_path: Path,
) -> None:
    """``edition/A`` is a link: the place for ``A/Al/T.m4a`` resolves outside."""
    masters = tmp_path / "Libraries" / "ALAC-Archival"
    edition = tmp_path / "Libraries" / "ALAC_Library"
    elsewhere = tmp_path / "elsewhere"
    masters.mkdir(parents=True)
    edition.mkdir(parents=True)
    (elsewhere / "Al").mkdir(parents=True)

    inside = masters / "A" / "Al" / "T.m4a"
    inside.parent.mkdir(parents=True)
    inside.write_bytes(b"a real master")
    other = masters / "B" / "Bl" / "U.m4a"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"another master")

    (edition / "A").symlink_to(elsewhere, target_is_directory=True)

    plan = _plan(
        tmp_path,
        masters,
        edition,
        [(str(inside), "h-inside"), (str(other), "h-other")],
    )

    escaped_target = edition / "A" / "Al" / "T.m4a"
    assert all(target != escaped_target for _, target in plan.bake), (
        "a bake must not follow a directory link out of the edition"
    )
    assert any(m.path == inside and "outside the edition" in why for m, why in plan.blocked)
    assert any(m.path == other for m, _ in plan.bake), "the other master is still planned"
    _assert_contained(plan, edition)


def test_a_record_outside_the_edition_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record can name a copy outside the edition and still carry this
    master's marker. The build must not move it in, retag it or remove it:
    the copy is not its to touch, so the master is baked into the edition.
    """
    masters = tmp_path / "Libraries" / "ALAC-Archival"
    edition = tmp_path / "Libraries" / "ALAC_Library"
    elsewhere = tmp_path / "elsewhere"
    for d in (masters / "A" / "Al", edition, elsewhere):
        d.mkdir(parents=True)
    master = masters / "A" / "Al" / "T.m4a"
    master.write_bytes(b"a real master")
    stray = elsewhere / "T.m4a"
    stray.write_bytes(b"its copy, outside the edition")

    conn = _archive([(str(master), "h1")])
    ledger = open_ledger(tmp_path / "editions.db")
    record(
        ledger,
        Copy(
            edition="lossless",
            master_hash="h1",
            master_path=str(master),
            master_mtime_ns=None,
            output_path=str(stray),
            built_at="2026-12-10T00:00:00Z",
            achieved_lufs=None,
            mode="alac",
        ),
    )
    # The stray carries this master's marker, so the record reads as trusted.
    monkeypatch.setattr(eb.edition_bake, "read_marker", lambda p: eb.marker_for("h1"))
    try:
        plan = eb.make_plan(conn, ledger, masters, edition)
        assert plan.move == [], "a copy outside the edition must not be moved in"
        assert plan.retag == [] and plan.adopt == []
        assert str(stray) in plan.outside_edition, "the record is reported, not used"
        assert any(t == edition / "A" / "Al" / "T.m4a" for _, t in plan.bake), (
            "the master is baked into the edition again"
        )

        # Set aside, its master's copy would be removed. Not this one.
        conn.execute("UPDATE archive SET status = ?", (SET_ASIDE_STATUSES[0],))
        plan = eb.make_plan(conn, ledger, masters, edition)
        assert plan.remove == [], "a copy outside the edition must not be removed"
        assert str(stray) in plan.outside_edition
    finally:
        conn.close()
        ledger.close()
