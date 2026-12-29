"""Findings 1 and 4 of the review of PR #86 (2026-10-07).

1. TributeQuarantine runs in Act 1 and rescanned every CATALOGUED row --
   the filed masters too. On the live library of 2026-10-07 it would have
   moved Dean Martin's "I've Grown Accustomed To Her Face" out, because its
   album is "Sleep Warm", and a master put back by hand was caught again
   on the next Act 1. Act 1 now checks arrivals only; removing a filed
   master is a human decision (scripts/delete_reviewed_tracks.py).
   Separately, the album pattern \\brelax had no closing \\b, so "Relaxin'
   with the Miles Davis Quintet" matched.

4. The restore scripts the quoting-sensitive stages wrote put raw paths
   inside double quotes under `set -u`. "If I Had $1,000,000" stopped the
   script at that line; a path holding $(...) or backticks would have run
   as a command. Only DupeResolverStage writes one now: the tribute stage
   deletes and records the file instead (REVIEW/ removed 2026-12-06).
"""

from __future__ import annotations

import errno
import os
import subprocess
import sys
from pathlib import Path

import pytest

from musaeus.config import MusicConfig
from musaeus.context import RunContext
from musaeus.db import open_db, upsert_archive
from musaeus.stages.dupe_resolver import DupeResolverStage
from musaeus.stages.tribute_quarantine import TributeQuarantineStage, is_junk


@pytest.fixture
def ctx(tmp_path: Path) -> RunContext:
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
    cfg.ensure_dirs()
    c = RunContext.new(cfg, open_db(cfg.db_path), dry_run=False)
    c.set("finalize_batch_date", "2026-01-15")
    return c


@pytest.fixture(autouse=True)
def _identity_is_checkable(monkeypatch):
    from musaeus.stages import _guards, tribute_quarantine

    monkeypatch.setattr(_guards, "audio_hash", lambda path, **kwargs: f"hash-of-{path}")
    # The files are fake and carry no tags, so the tag re-check would keep
    # every match. It is tested in test_tribute_quarantine.py.
    monkeypatch.setattr(
        tribute_quarantine, "_classification_problem", lambda *a, **k: ("", "", None), raising=False
    )


def _row(ctx: RunContext, path: Path, *, filed: bool) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"FAKE AUDIO")
    upsert_archive(
        ctx.conn,
        {
            "file_path": str(path),
            "status": "CATALOGUED",
            "artist": "Dean Martin",
            "title": "I've Grown Accustomed To Her Face",
            "album": "Sleep Warm",
            "audio_hash": f"hash-of-{path}",
        },
    )
    if filed:
        ctx.conn.execute(
            "UPDATE archive SET finalized_at = datetime('now') WHERE file_path = ?", (str(path),)
        )
    ctx.conn.commit()
    return path


# ── 1: a filed master is not rescanned ──────────────────────────────────────


def test_a_filed_master_is_left_alone(ctx):
    master = _row(ctx, ctx.alac_library / "Dean Martin" / "Sleep Warm" / "song.m4a", filed=True)

    TributeQuarantineStage().run(ctx)

    assert master.is_file(), "Act 1 moved a filed master out of the library"
    status = ctx.conn.execute(
        "SELECT status FROM archive WHERE file_path = ?", (str(master),)
    ).fetchone()[0]
    assert status == "CATALOGUED"


def test_an_arrival_is_still_checked(ctx):
    arrival = _row(ctx, ctx.inbox / "Dean Martin" / "song.m4a", filed=False)

    TributeQuarantineStage().run(ctx)

    assert not arrival.exists(), "an arrival matching a pattern must still go to review"


def test_an_unstamped_row_whose_bytes_are_in_the_archive_is_not_an_arrival(ctx):
    """M12 (audit 2026-12-01): the stamp is not the fact. `finalized_at` is
    cleared by other writers, so an unstamped row whose file sits in
    ALAC-Archival is a filed master -- moving it out lets the 30-day hold
    delete the only copy."""
    master = _row(
        ctx, ctx.config.alac_archive / "Dean Martin" / "Sleep Warm" / "song.m4a", filed=False
    )

    TributeQuarantineStage().run(ctx)

    assert master.is_file(), "the stage moved a master out of the ARCHIVE"
    status = ctx.conn.execute(
        "SELECT status FROM archive WHERE file_path = ?", (str(master),)
    ).fetchone()[0]
    assert status == "CATALOGUED"


def test_a_symlink_loop_is_not_an_archive_path_and_does_not_stop_the_batch(ctx, tmp_path):
    """A path that cannot be resolved is outside the archive.

    `Path.resolve()` raises RuntimeError for a symlink loop on Python
    3.10-3.12; uncaught it aborted the whole stage and `musaeus plan` on one
    bad row (CodeRabbit, review of #363).
    """
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    _row(ctx, ctx.inbox / "Dean Martin" / "song.m4a", filed=False)
    ctx.conn.execute("UPDATE archive SET file_path = ?", (str(loop),))
    ctx.conn.commit()

    # The plan and the stage both finish; the loop path is only "missing".
    actions, _ = TributeQuarantineStage.plan_actions(ctx.conn, ctx.config)
    assert all(a["source"] != str(loop) for a in actions)
    result = TributeQuarantineStage().run(ctx)
    assert result is not None


def test_the_plan_leaves_that_row_alone_too(ctx):
    master = _row(
        ctx, ctx.config.alac_archive / "Dean Martin" / "Sleep Warm" / "song.m4a", filed=False
    )

    actions, _ = TributeQuarantineStage.plan_actions(ctx.conn, ctx.config)

    assert all(a["source"] != str(master) for a in actions), "musaeus plan would move a master"


def test_relax_needs_a_word_ending():
    assert is_junk("Miles Davis", "Oleo", "Relaxin' with the Miles Davis Quintet") == (False, "")
    assert is_junk("Sleepy Sounds Co", "Waves", "Relaxing Piano")[0]
    assert is_junk("Sleepy Sounds Co", "Waves", "Relaxation")[0]


# ── 4: restore scripts survive shell characters in paths ────────────────────

_NAMES = [
    "Barenaked Ladies - If I Had $1,000,000.m4a",
    "Ty Dolla $ign - Song.m4a",
    "$(touch PWNED) - Song.m4a",
    "`touch PWNED2` - Song.m4a",
    "Björk - Jóga.m4a",
    "Moon \U0001f319 Song.m4a",  # outside the BMP: JSON writes it as two escapes
    *(['Say "Hello" - Song.m4a'] if os.name != "nt" else ["O'Malley & $ign `Song`.m4a"]),
]


def test_restore_script_puts_back_paths_with_shell_characters(ctx, tmp_path):
    moves = []
    for n, name in enumerate(_NAMES):
        source = ctx.alac_library / "Artist" / f"Album {n}" / name
        destination = tmp_path / "REVIEW_HOLD" / f"{n}" / name
        destination.parent.mkdir(parents=True)
        destination.write_bytes(name.encode())
        moves.append({"source": str(source), "destination": str(destination)})
        # A moved file has a DUPE_REVIEW row at the trash path; the generated
        # restore now moves that row back with the file (audit M11).
        ctx.conn.execute(
            "INSERT INTO archive (file_path, status) VALUES (?, 'DUPE_REVIEW')",
            (str(destination),),
        )
    ctx.conn.commit()

    _, script = DupeResolverStage()._write_manifest_and_restore_script(ctx, "2026-01-15", moves)
    run = subprocess.run(
        [sys.executable, str(script)], cwd=tmp_path, capture_output=True, text=True
    )

    assert run.returncode == 0, run.stderr
    for m in moves:
        assert Path(m["source"]).read_bytes() == Path(m["source"]).name.encode()
    assert not list(tmp_path.rglob("PWNED*")), "a path ran as a command"

    for m in moves:
        Path(m["source"]).replace(Path(m["destination"]))
        # Put the row back where the move left it, as the first run found it.
        ctx.conn.execute(
            "UPDATE archive SET status = 'DUPE_REVIEW', file_path = ? WHERE file_path = ?",
            (m["destination"], m["source"]),
        )
    ctx.conn.commit()
    run = subprocess.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr
    for m in moves:
        assert Path(m["source"]).read_bytes() == Path(m["source"]).name.encode()


def test_python_restore_script_never_overwrites_an_existing_source(ctx, tmp_path):
    source = ctx.alac_library / "Artist" / "Album" / "original.m4a"
    destination = tmp_path / "REVIEW_HOLD" / "replacement.m4a"
    source.parent.mkdir(parents=True)
    destination.parent.mkdir(parents=True)
    source.write_bytes(b"original")
    destination.write_bytes(b"replacement")
    move = {"source": str(source), "destination": str(destination)}

    _, script = DupeResolverStage()._write_manifest_and_restore_script(ctx, "2026-01-15", [move])
    run = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, check=True)

    assert "skipped (source exists):" in run.stdout
    assert source.read_bytes() == b"original"
    assert destination.read_bytes() == b"replacement"


def test_generated_header_move_refuses_an_existing_destination(tmp_path):
    """The move itself must refuse, not trust an earlier exists() check."""
    from musaeus.restore_script import PYTHON_RESTORE_HEADER

    ns: dict = {}
    exec(compile(PYTHON_RESTORE_HEADER, "restore_header", "exec"), ns)
    source = tmp_path / "REVIEW" / "Song.m4a"
    destination = tmp_path / "ARCHIVE" / "Song.m4a"
    source.parent.mkdir(parents=True)
    destination.parent.mkdir(parents=True)
    source.write_bytes(b"trash copy")
    destination.write_bytes(b"newer copy")

    with pytest.raises(FileExistsError):
        ns["move_without_replace"](source, destination)
    assert source.read_bytes() == b"trash copy"
    assert destination.read_bytes() == b"newer copy"

    free = tmp_path / "ARCHIVE" / "free.m4a"
    ns["move_without_replace"](source, free)
    assert free.read_bytes() == b"trash copy"
    assert not source.exists()


def test_generated_header_keeps_destination_when_interrupted_after_source_unlink(
    tmp_path, monkeypatch
):
    """A KeyboardInterrupt after source deletion must not clean up the copy."""
    from musaeus.restore_script import PYTHON_RESTORE_HEADER

    ns: dict = {}
    exec(compile(PYTHON_RESTORE_HEADER, "restore_header", "exec"), ns)
    source = tmp_path / "REVIEW" / "Song.m4a"
    destination = tmp_path / "ARCHIVE" / "Song.m4a"
    source.parent.mkdir(parents=True)
    destination.parent.mkdir(parents=True)
    source.write_bytes(b"trash copy")

    def no_link(*_args, **_kwargs):
        raise OSError(errno.EXDEV, "cross-device")

    real_unlink = Path.unlink

    def interrupting_unlink(self, *args, **kwargs):
        real_unlink(self, *args, **kwargs)
        if self == source:
            raise KeyboardInterrupt

    monkeypatch.setattr(ns["os"], "link", no_link)
    monkeypatch.setattr(Path, "unlink", interrupting_unlink)

    with pytest.raises(KeyboardInterrupt):
        ns["move_without_replace"](source, destination)
    assert destination.read_bytes() == b"trash copy"
    assert not source.exists()
