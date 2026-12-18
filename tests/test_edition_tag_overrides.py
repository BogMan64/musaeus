"""Edition-only approved artist / album-artist metadata overrides (#330).

Synthetic masters only: the table is keyed by decoded-audio hash, applies to
edition copies, omits comments on edition tag writes, and never changes the
master rewrite path (marker=None).
"""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest
from mutagen.mp4 import MP4

from musaeus import edition_bake
from musaeus import edition_build as eb
from musaeus.config import MusicConfig
from musaeus.db import open_db, upsert_archive
from musaeus.edition_ledger import copies, ledger_path, open_ledger

pytestmark = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe") and shutil.which("fdkaac")),
    reason="ffmpeg/ffprobe/fdkaac not available",
)

H1 = "a" * 64
H2 = "b" * 64
REL1 = Path("Rock") / "A" / "Album" / "A - One.m4a"
REL2 = Path("Rock") / "B" / "Other" / "B - Two.m4a"


@pytest.fixture
def cfg(tmp_path: Path) -> MusicConfig:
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


def _master(cfg, rel: Path, h: str) -> Path:
    path = cfg.alac_archive / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5",
         "-filter_complex", "[0]volume=-4dB[a];[1]volume=-8dB[b];[a][b]concat=n=2:v=0:a=1",
         "-c:a", "alac", "-sample_fmt", "s16p", str(path)],
        check=True,
    )  # fmt: skip
    audio = MP4(path)
    if audio.tags is None:
        audio.add_tags()
    audio.tags["\xa9ART"] = ["Master Artist"]
    audio.tags["aART"] = ["Master Album Artist"]
    audio.tags["\xa9cmt"] = ["Master comment"]
    audio.tags["\xa9nam"] = ["Song"]
    audio.save()
    conn = open_db(cfg.db_path)
    upsert_archive(
        conn,
        {
            "file_path": str(path),
            "status": "CATALOGUED",
            "audio_hash": h,
            "codec": "alac",
            "size_bytes": path.stat().st_size,
        },
    )
    conn.execute("UPDATE archive SET lufs = -12.0 WHERE file_path = ?", (str(path),))
    conn.commit()
    conn.close()
    return path


def _build(cfg, kind, overrides=None, *, workers=2):
    conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    ledger = open_ledger(ledger_path(cfg))
    root = kind.root(cfg)
    try:
        plan = eb.make_plan(
            conn,
            ledger,
            cfg.alac_archive,
            root,
            kind=kind,
            tag_overrides=overrides,
        )
        out = eb.execute(plan, ledger, root, kind=kind, workers=workers, progress=lambda s: None)
        return plan, out, copies(ledger, kind.name)
    finally:
        conn.close()
        ledger.close()


def _write_table(cfg, rows: str) -> Path:
    path = cfg.meta_dir / eb.TAG_OVERRIDES_FILENAME
    path.write_text(rows, encoding="utf-8")
    return path


def _tags(path: Path) -> dict:
    return dict(MP4(path).tags or {})


def test_a_missing_table_is_no_override(cfg):
    assert eb.load_tag_overrides(cfg.meta_dir / eb.TAG_OVERRIDES_FILENAME) == {}


def test_a_valid_table_loads_with_comments_and_optional_note(cfg):
    path = _write_table(
        cfg,
        "# reviewed by owner\n\n"
        f"{H1.upper()}\tApproved Artist\tApproved Album Artist\tnote here\n"
        f"{H2}\tOther Artist\tOther Album Artist\n",
    )
    rows = eb.load_tag_overrides(path)
    assert rows[H1] == eb.TagOverride("Approved Artist", "Approved Album Artist")
    assert rows[H2] == eb.TagOverride("Other Artist", "Other Album Artist")


@pytest.mark.parametrize(
    "row",
    [
        f"{H1}\tOnly Artist\n",  # missing album artist
        f"{H1}\tOnly Artist\tAlbum\tnote\textra\n",  # too many columns
        "not-a-hash\tArtist\tAlbum\n",
        f"{H1}\t\tAlbum\n",
        f"{H1}\tArtist\t\n",
        f"{H1}\tArtist\x01\tAlbum\n",
    ],
)
def test_a_malformed_table_is_refused(cfg, row):
    path = _write_table(cfg, row)
    with pytest.raises(eb.EditionTagError):
        eb.load_tag_overrides(path)


def test_a_duplicate_hash_is_refused_even_in_different_case(cfg):
    path = _write_table(cfg, f"{H1}\tA\tAA\n{H1.upper()}\tB\tBB\n")
    with pytest.raises(eb.EditionTagError, match="duplicate audio_hash"):
        eb.load_tag_overrides(path)


def test_marker_none_keeps_the_master_rewrite_path_unchanged(cfg):
    master = _master(cfg, REL1, H1)
    copy = cfg.vault_root / "rewritten.m4a"
    edition_bake.bake(master, copy)
    edition_bake.copy_tags(
        master, copy, None, artist="Ignored Artist", album_artist="Ignored Album Artist"
    )
    tags = _tags(copy)
    assert tags["\xa9ART"] == ["Master Artist"]
    assert tags["aART"] == ["Master Album Artist"]
    assert tags["\xa9cmt"] == ["Master comment"]
    assert edition_bake.MARKER_KEY not in tags


def test_a_new_edition_copy_omits_the_comment_and_keeps_track_tags(cfg):
    master = _master(cfg, REL1, H1)
    audio = MP4(master)
    audio.tags["trkn"] = [(3, 12)]
    audio.tags["disk"] = [(2, 2)]
    audio.save()
    plan, out, recorded = _build(cfg, eb.LOSSLESS_KIND)
    assert out.baked == 1 and not out.failed, out.failed
    copy = cfg.alac_library / REL1
    tags = _tags(copy)
    assert tags["\xa9ART"] == ["Master Artist"]
    assert tags["aART"] == ["Master Album Artist"]
    assert "\xa9cmt" not in tags
    assert tags["trkn"] == [(3, 12)]
    assert tags["disk"] == [(2, 2)]
    assert edition_bake.read_marker(copy) == eb.marker_for(H1)
    assert recorded[H1].tag_policy  # new records carry the policy fingerprint
    # The master itself is untouched.
    assert _tags(master)["\xa9cmt"] == ["Master comment"]


def test_approved_override_applies_to_all_editions_and_leaves_other_hashes_alone(cfg):
    master1 = _master(cfg, REL1, H1)
    master2 = _master(cfg, REL2, H2)
    overrides = {H1: eb.TagOverride("Approved Artist", "Approved Album Artist")}
    conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    ledger = open_ledger(ledger_path(cfg))
    try:
        plans = {}
        for kind in (eb.LOSSLESS_KIND, eb.CAR_KIND, eb.IPHONE_KIND):
            root = kind.root(cfg)
            plan = eb.make_plan(
                conn, ledger, cfg.alac_archive, root, kind=kind, tag_overrides=overrides
            )
            out = eb.execute(plan, ledger, root, kind=kind, workers=2, progress=lambda s: None)
            assert out.baked == 2 and not out.failed, (kind.name, out.failed)
            plans[kind.name] = plan
        for kind in (eb.LOSSLESS_KIND, eb.CAR_KIND, eb.IPHONE_KIND):
            root = kind.root(cfg)
            target1 = kind.place(cfg.alac_archive, root, master1)
            target2 = kind.place(cfg.alac_archive, root, master2)
            tags1 = _tags(target1)
            assert tags1["\xa9ART"] == ["Approved Artist"], kind.name
            assert tags1["aART"] == ["Approved Album Artist"], kind.name
            assert "\xa9cmt" not in tags1, kind.name
            tags2 = _tags(target2)
            assert tags2["\xa9ART"] == ["Master Artist"], kind.name
            assert tags2["aART"] == ["Master Album Artist"], kind.name
            assert "\xa9cmt" not in tags2, kind.name
        # Re-running with the same table is a no-op, not a mass retag.
        for kind in (eb.LOSSLESS_KIND, eb.CAR_KIND, eb.IPHONE_KIND):
            root = kind.root(cfg)
            plan, out, _ = _build(cfg, kind, overrides)
            assert plan.up_to_date == 2 and not plan.retag and out.retagged == 0
    finally:
        conn.close()
        ledger.close()


def test_a_changed_approval_retags_only_that_copy_without_a_master_mtime_change(cfg):
    master = _master(cfg, REL1, H1)
    copy = cfg.alac_library / REL1
    plan, out, recorded = _build(cfg, eb.LOSSLESS_KIND)
    assert out.baked == 1 and not out.failed, out.failed
    mtime_before = master.stat().st_mtime_ns
    path_before = recorded[H1].master_path
    # Simulate an old copy that still carries a comment; the retag must drop it.
    audio = MP4(copy)
    audio.tags["\xa9cmt"] = ["old comment"]
    audio.save()

    overrides1 = {H1: eb.TagOverride("First Approved", "First Album Artist")}
    plan, out, recorded = _build(cfg, eb.LOSSLESS_KIND, overrides1)
    assert plan.bake == [] and len(plan.retag) == 1 and out.retagged == 1
    assert not out.failed, out.failed
    tags = _tags(copy)
    assert tags["\xa9ART"] == ["First Approved"]
    assert tags["aART"] == ["First Album Artist"]
    assert "\xa9cmt" not in tags
    assert master.stat().st_mtime_ns == mtime_before
    assert recorded[H1].master_path == path_before

    # Dry-run plan sees the approval change as one retag, with accurate counts.
    overrides2 = {H1: eb.TagOverride("Second Approved", "Second Album Artist")}
    conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    ledger = open_ledger(ledger_path(cfg))
    try:
        dry = eb.make_plan(
            conn,
            ledger,
            cfg.alac_archive,
            cfg.alac_library,
            tag_overrides=overrides2,
        )
    finally:
        conn.close()
        ledger.close()
    assert dry.bake == [] and len(dry.retag) == 1 and dry.up_to_date == 0
    lines = eb.plan_lines(dry, workers=2)
    assert any("Re-tag only" in line and ": 1" in line for line in lines), lines
    assert master.stat().st_mtime_ns == mtime_before

    plan, out, recorded = _build(cfg, eb.LOSSLESS_KIND, overrides2)
    assert plan.bake == [] and len(plan.retag) == 1 and out.retagged == 1
    assert _tags(copy)["\xa9ART"] == ["Second Approved"]
    assert _tags(copy)["aART"] == ["Second Album Artist"]
    assert master.stat().st_mtime_ns == mtime_before

    # Removing the row returns to the master's tags; then it is idempotent.
    plan, out, _ = _build(cfg, eb.LOSSLESS_KIND, {})
    assert out.retagged == 1
    assert _tags(copy)["\xa9ART"] == ["Master Artist"]
    assert _tags(copy)["aART"] == ["Master Album Artist"]
    assert "\xa9cmt" not in _tags(copy)
    plan, out, _ = _build(cfg, eb.LOSSLESS_KIND, {})
    assert plan.up_to_date == 1 and not plan.retag and out.retagged == 0


def test_lossless_preview_reads_and_validates_the_override_table(cfg, capsys):
    from musaeus import cli

    (cfg.meta_dir / eb.TAG_OVERRIDES_FILENAME).write_text("not a valid row\n", encoding="utf-8")
    assert cli._print_lossless_plan(cfg) == 2
    err = capsys.readouterr().err
    assert "ERROR:" in err and eb.TAG_OVERRIDES_FILENAME in err


def test_lossless_preview_uses_valid_overrides_for_retag_counts(cfg, capsys):
    from musaeus import cli

    _master(cfg, REL1, H1)
    plan, out, _ = _build(cfg, eb.LOSSLESS_KIND)
    assert out.baked == 1 and not out.failed, out.failed
    _write_table(cfg, f"{H1}\tApproved Artist\tApproved Album Artist\n")
    capsys.readouterr()
    assert cli._print_lossless_plan(cfg) == 0
    captured = capsys.readouterr()
    assert "Re-tag only" in captured.out
    assert captured.err == ""
