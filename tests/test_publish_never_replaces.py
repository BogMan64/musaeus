"""A publish refuses a file that took the name after the caller checked.

The trash move (#369) learned this: a rename replaces on POSIX, so a name
believed free is not a promise. Four more publishes believed it -- the
possible-dupes sheet, a transcode export, an edition copy and a new review
sheet -- and renamed over whatever appeared there in the meantime. Each
test here fails on f5499e7: the file that took the name was replaced.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from musaeus import approval
from musaeus import edition_build as eb
from musaeus import possible_dupes as pd
from musaeus.edition_ledger import open_ledger
from musaeus.stages import transcode

# ── The possible-dupes sheet ─────────────────────────────────────────────────


def test_the_sheet_does_not_replace_a_file_that_took_its_name(tmp_path: Path):
    sheet = tmp_path / "sheet.csv"
    sheet.write_text("Grey's notes", encoding="utf-8")

    with pytest.raises(OSError, match="appeared"):
        pd.write_sheet([], sheet, [Path("/lib")])

    assert sheet.read_text(encoding="utf-8") == "Grey's notes"
    assert not (tmp_path / "sheet.csv.part").exists()


# ── The transcode export ─────────────────────────────────────────────────────


def _ffmpeg_writes_an_export(monkeypatch, *, then):
    def run(cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b"an export")
        then()
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(transcode.subprocess, "run", run)
    monkeypatch.setattr(transcode, "_probe_streams", lambda p: {"streams": []})
    monkeypatch.setattr(transcode, "decodes_cleanly", lambda p: (True, None))
    monkeypatch.setattr(transcode, "stream_seconds", lambda p: 20.0)


def test_the_export_does_not_replace_a_file_that_took_its_name(tmp_path, monkeypatch):
    dst = tmp_path / "out" / "song.m4a"
    dst.parent.mkdir(parents=True)

    def took_the_name():
        dst.write_bytes(b"not ours")

    _ffmpeg_writes_an_export(monkeypatch, then=took_the_name)
    with pytest.raises(ValueError, match="appeared"):
        transcode._transcode_file(tmp_path / "src.flac", dst, "aac", "A", "B", "T", "", "", "")

    assert dst.read_bytes() == b"not ours"
    assert not list(dst.parent.glob("*.part"))


# ── The edition copy ─────────────────────────────────────────────────────────


def test_an_edition_copy_does_not_replace_a_file_that_took_its_name(tmp_path, monkeypatch):
    root = tmp_path / "Libraries" / "ALAC_Library"
    target = root / "Rock" / "A" / "song.m4a"
    target.parent.mkdir(parents=True)
    # A link that points nowhere: exists() says free, but the name is taken.
    target.symlink_to(tmp_path / "gone.m4a")

    master = eb.Master(tmp_path / "master.m4a", "h1", "alac", None, None, 1, None)

    def baked(m, want, kind, known, allow_click=False):
        tmp = want.with_name(want.name + eb.TMP_SUFFIX)
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(b"a copy")
        return tmp, SimpleNamespace(achieved_lufs=-14.0, mode="linear", recipe=None, measured=None)

    monkeypatch.setattr(eb, "_bake_one", baked)
    ledger = open_ledger(tmp_path / "editions.db")
    try:
        out = eb.execute(
            eb.Plan(bake=[(master, target)]),
            ledger,
            root,
            kind=eb.LOSSLESS_KIND,
            progress=lambda s: None,
        )
    finally:
        ledger.close()

    assert target.is_symlink(), "the file that took the name was replaced"
    assert out.baked == 0 and out.failed
    assert not list(target.parent.glob("*" + eb.TMP_SUFFIX))


# ── The review sheet ─────────────────────────────────────────────────────────


def test_the_review_sheet_does_not_replace_a_file_that_took_its_name(tmp_path, monkeypatch):
    path = tmp_path / "review.tsv"
    real = approval._write_rows

    def writes_then_takes_the_name(part, entries):
        real(part, entries)
        path.write_text("Grey's notes", encoding="utf-8")

    monkeypatch.setattr(approval, "_write_rows", writes_then_takes_the_name)

    with pytest.raises(OSError, match="appeared"):
        approval.write_review_tsv(path, [])

    assert path.read_text(encoding="utf-8") == "Grey's notes"
    assert not (tmp_path / "review.tsv.part").exists()
