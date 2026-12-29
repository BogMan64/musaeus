"""Bit-rot check and doctor's archive lock check read both masters folders.

Grey, 2026-12-26: a vault can have a new writable masters folder
(ALAC-Archival_new) beside the older locked one (ALAC-Archival, 7,670
masters). The monthly bit-rot check must still check the locked masters,
and doctor must still see their lock flag.
"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import pytest

from musaeus import bitrot_repair, doctor
from musaeus import music_backup as mb
from musaeus.config import MusicConfig
from musaeus.context import RunContext
from musaeus.db import open_db
from musaeus.stages.bitrot import BitRotStage


def _two_root_cfg(tmp_path: Path) -> MusicConfig:
    libs = tmp_path / "Libraries"
    cfg = MusicConfig(
        vault_root=tmp_path,
        inbox=tmp_path / "INBOX",
        staging=tmp_path / "STAGING",
        quarantine=tmp_path / "QUARANTINE",
        runs_root=tmp_path / "RUNS",
        meta_dir=tmp_path / "MetaData",
        alac_library=libs / "ALAC_Library",
        db_path=tmp_path / "musaeus.db",
        alac_archive=libs / "ALAC-Archival_new",
        alac_archive_extra=libs / "ALAC-Archival",
    )
    cfg.ensure_dirs()
    return cfg


def _write(root: Path, rel: str, content: bytes) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def test_bitrot_verifies_files_in_both_masters_folders(tmp_path: Path, monkeypatch):
    from musaeus.stages import bitrot as bitrot_mod

    monkeypatch.setattr(bitrot_mod, "_notify", lambda *a, **k: None)
    cfg = _two_root_cfg(tmp_path)
    new_file = _write(cfg.alac_archive, "New/Album/new.m4a", b"NEW MASTER")
    old_file = _write(cfg.alac_archive_extra, "Old/Album/old.m4a", b"LOCKED MASTER")
    conn = open_db(cfg.db_path)
    ctx = RunContext.new(cfg, conn, dry_run=False)

    ctx.set("bitrot_rebaseline", True)
    first = BitRotStage().run(ctx)
    assert first.files_changed == 2, first.notes
    ctx.set("bitrot_rebaseline", False)
    result = BitRotStage().run(ctx)

    assert result.files_processed == 2
    assert any("ok: 2" in n for n in result.notes), result.notes
    rows = {r[0] for r in ctx.conn.execute("SELECT path FROM archive_tier_hashes")}
    assert rows == {str(new_file), str(old_file)}


def test_doctor_sees_the_lock_in_the_extra_masters_folder(tmp_path: Path, monkeypatch):
    cfg = _two_root_cfg(tmp_path)
    cfg.alac_archive.mkdir(parents=True, exist_ok=True)
    cfg.alac_archive_extra.mkdir(parents=True, exist_ok=True)
    seen = []

    def fake_locked_in(root):
        seen.append(Path(root))
        if Path(root) == cfg.alac_archive_extra:
            return 3, [Path("/m/ALAC-Archival/Artist/Album/Song.m4a")]
        return 0, []

    monkeypatch.setattr("musaeus.immutability.locked_in", fake_locked_in)
    rep = doctor.Report()
    doctor._archive_lock_state(cfg, rep)

    assert set(seen) == {cfg.alac_archive, cfg.alac_archive_extra}
    (finding,) = [f for f in rep.findings if f.check == "archive lock flag"]
    assert finding.level == "warn"
    assert finding.count == 3
    assert "3 master file(s) are immutable" in finding.detail


def test_repair_finds_the_copy_in_each_masters_folder_of_the_new_layout(tmp_path, monkeypatch):
    """New layout: <dated>/ALAC-Archival_new and <dated>/ALAC-Archival beside it."""
    monkeypatch.setattr(
        bitrot_repair, "audio_hash",
        lambda p, **k: hashlib.sha256(Path(p).read_bytes()).hexdigest(),
    )  # fmt: skip
    cfg = _two_root_cfg(tmp_path)
    nuc = tmp_path / "NUC"
    dated = nuc / f"{mb.PREFIX}20261201"
    for root in (cfg.alac_archive, cfg.alac_archive_extra):
        # The same relative path in both folders, with different audio.
        master = _write(root, "Rock/A/Album/song.m4a", b"good " + root.name.encode())
        copy = _write(dated / root.name, "Rock/A/Album/song.m4a", master.read_bytes())
        baseline = bitrot_repair.audio_hash(copy)
        master.write_bytes(b"ROT")
        copies = bitrot_repair.backup_copies([nuc])

        result = bitrot_repair.repair(master, root, baseline, copies, cfg.quarantine)

        assert result.repaired, result.detail
        assert master.read_bytes() == copy.read_bytes()
        assert Path(result.detail.split(" (")[0]) == copy


@pytest.mark.skipif(not shutil.which("rsync"), reason="requires rsync")
def test_backup_run_writes_both_masters_folders_into_the_dated_copy(tmp_path):
    cfg = _two_root_cfg(tmp_path)
    _write(cfg.alac_archive, "New/Album/new.m4a", b"NEW")
    _write(cfg.alac_archive_extra, "Old/Album/old.m4a", b"OLD")
    nuc = tmp_path / "NUC"
    nuc.mkdir()

    report = mb.run(
        cfg.vault_root, nuc, today="20261201",
        masters_roots=list(cfg.archive_roots),
    )  # fmt: skip

    assert report.problems == [] and report.files == 2
    assert (report.dest / "ALAC-Archival_new" / "New/Album/new.m4a").is_file()
    assert (report.dest / "ALAC-Archival" / "Old/Album/old.m4a").is_file()
    copies = bitrot_repair.backup_copies([nuc])
    assert {c.parent.name for c in copies} == {report.dest.name}
    assert {c.name for c in copies} == {"ALAC-Archival_new", "ALAC-Archival"}


def test_backup_refuses_two_masters_folders_with_the_same_name(tmp_path):
    """Two different roots named ALAC-Archival would overwrite each other."""
    cfg = _two_root_cfg(tmp_path)
    other = tmp_path / "Old" / "ALAC-Archival"
    other.mkdir(parents=True)
    nuc = tmp_path / "NUC"
    nuc.mkdir()
    roots = [cfg.alac_archive_extra, other]

    with pytest.raises(ValueError, match="share the folder name"):
        mb._masters_roots(cfg.vault_root, roots)
    with pytest.raises(ValueError, match="share the folder name"):
        mb.make_copy(cfg.vault_root, nuc, "20261201", masters_roots=roots)
    assert not list(nuc.iterdir()), "a refused backup left something in the backup root"


def test_backup_refuses_a_masters_folder_named_vault_state(tmp_path):
    """vault_state is reserved for the catalogue and metadata copy."""
    cfg = _two_root_cfg(tmp_path)
    reserved = cfg.vault_root / "Libraries" / "vault_state"
    reserved.mkdir(parents=True)
    nuc = tmp_path / "NUC"
    nuc.mkdir()

    with pytest.raises(ValueError, match="vault_state"):
        mb._masters_roots(cfg.vault_root, [reserved])
    with pytest.raises(ValueError, match="vault_state"):
        mb.make_copy(cfg.vault_root, nuc, "20261201", masters_roots=[reserved])
    assert not list(nuc.iterdir())


@pytest.mark.skipif(not shutil.which("rsync"), reason="requires rsync")
def test_custom_masters_folder_name_is_discovered_and_counted(tmp_path):
    cfg = _two_root_cfg(tmp_path)
    custom = cfg.vault_root / "Libraries" / "LockedMasters"
    _write(custom, "Artist/Album/one.m4a", b"ONE")
    _write(cfg.alac_archive, "Artist/Album/two.m4a", b"TWO")
    nuc = tmp_path / "NUC"
    nuc.mkdir()
    report = mb.run(cfg.vault_root, nuc, today="20261201", masters_roots=[custom, cfg.alac_archive])
    assert report.problems == [] and report.files == 2
    assert (report.dest / "LockedMasters" / "Artist/Album/one.m4a").is_file()
    assert mb._files(report.dest) == 2
    assert mb.dated_copies(nuc) == [report.dest]
    copies = bitrot_repair.backup_copies([nuc])
    assert {c.parent.name for c in copies} == {report.dest.name}
    assert {c.name for c in copies} == {"LockedMasters", "ALAC-Archival_new"}


@pytest.mark.skipif(not shutil.which("rsync"), reason="requires rsync")
def test_custom_named_masters_shrink_is_still_caught(tmp_path):
    cfg = _two_root_cfg(tmp_path)
    custom = cfg.vault_root / "Libraries" / "LockedMasters"
    _write(custom, "Artist/Album/one.m4a", b"ONE")
    _write(custom, "Artist/Album/two.m4a", b"TWO")
    nuc = tmp_path / "NUC"
    nuc.mkdir()
    first = mb.run(cfg.vault_root, nuc, today="20261201", masters_roots=[custom]).dest
    (custom / "Artist/Album/one.m4a").unlink()
    report = mb.run(cfg.vault_root, nuc, today="20261202", masters_roots=[custom])
    assert report.problems and "allow-shrink" in report.problems[-1]
    assert mb.dated_copies(nuc) == [first]


def test_repair_prefers_same_folder_then_falls_back_to_other_copies(tmp_path, monkeypatch):
    monkeypatch.setattr(
        bitrot_repair, "audio_hash",
        lambda p, **k: hashlib.sha256(Path(p).read_bytes()).hexdigest(),
    )  # fmt: skip
    cfg = _two_root_cfg(tmp_path)
    nuc = tmp_path / "NUC"
    dated = nuc / f"{mb.PREFIX}20261201"
    master = _write(cfg.alac_archive, "Rock/A/Album/song.m4a", b"good")
    baseline = bitrot_repair.audio_hash(master)
    # The matching folder exists but lacks the file; an older folder has a good copy.
    (dated / cfg.alac_archive.name).mkdir(parents=True)
    _write(dated / cfg.alac_archive_extra.name, "Rock/A/Album/song.m4a", b"good")
    master.write_bytes(b"ROT")
    copies = bitrot_repair.backup_copies([nuc])

    result = bitrot_repair.repair(master, cfg.alac_archive, baseline, copies, cfg.quarantine)

    assert result.repaired, result.detail
    assert master.read_bytes() == b"good"
