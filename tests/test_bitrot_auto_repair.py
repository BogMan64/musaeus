"""Rot found in a master is repaired from a backup copy on its own (Grey, 2026-10-06).

"If it did find corruption, can it automatically check the USB2 or NUC8TB for a better one and
copy it over on its own, with a notification at the end of the run saying what it did?"
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from musaeus import bitrot_repair
from musaeus.config import MusicConfig
from musaeus.context import RunContext
from musaeus.db import open_db, upsert_archive
from musaeus.hasher import audio_hash
from musaeus.stages import bitrot
from musaeus.stages.bitrot import BitRotStage

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires ffmpeg")
REL = Path("Rock/America/Hearts/America - Sister Golden Hair.m4a")


def _song(path: Path, freq: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                    "-i", f"sine=frequency={freq}:duration=1", "-c:a", "alac", str(path)],
                   check=True, capture_output=True)  # fmt: skip
    return path


@pytest.fixture
def vault(tmp_path, monkeypatch):
    archive = tmp_path / "Libraries" / "ALAC-Archival"
    cfg = MusicConfig(
        vault_root=tmp_path, inbox=tmp_path / "INBOX", staging=tmp_path / "STAGING",
        quarantine=tmp_path / "Q", runs_root=tmp_path / "RUNS", meta_dir=tmp_path / "MetaData",
        alac_library=tmp_path / "ALAC-Library", db_path=tmp_path / "musaeus.db", alac_archive=archive,
    )  # fmt: skip
    ctx = RunContext.new(cfg, open_db(cfg.db_path), dry_run=False)
    master = _song(archive / REL, 440)
    upsert_archive(ctx.conn, {"file_path": str(master), "status": "CATALOGUED", "artist": "America",
                              "title": "Sister Golden Hair", "audio_hash": audio_hash(master)})  # fmt: skip
    ctx.conn.commit()
    backups = tmp_path / "NUC"
    shutil.copytree(archive, backups / "2.-MUSAEUS_ALAC_Archive_20261006" / "ALAC-Archival")
    monkeypatch.setenv("MUSAEUS_BACKUP_ROOTS", str(backups))
    sent: list = []
    monkeypatch.setattr(
        bitrot,
        "_notify",
        lambda repaired, unrepaired: sent.append((repaired, unrepaired)),
        raising=False,
    )
    ctx.set("bitrot_rebaseline", True)
    BitRotStage().execute(ctx)
    ctx.set("bitrot_rebaseline", False)
    return ctx, master, backups, sent


def _rot(master: Path) -> str:
    """The bytes under the song change: different audio, same path."""
    good = audio_hash(master)
    _song(master, 880)
    return good


def test_rot_is_repaired_from_the_backup_and_reported(vault):
    ctx, master, _, sent = vault
    good = _rot(master)
    BitRotStage().execute(ctx)
    assert audio_hash(master) == good
    damaged = list((ctx.config.quarantine / "BITROT_DAMAGED").rglob("*.m4a"))
    assert len(damaged) == 1 and audio_hash(damaged[0]) != good  # set aside, not deleted
    assert len(sent) == 1 and len(sent[0][0]) == 1 and not sent[0][1]
    ev = ctx.conn.execute(
        "SELECT event_type FROM events WHERE event_type LIKE 'BITROT_%REPAIRED'"
    ).fetchall()
    assert [e[0] for e in ev] == ["BITROT_REPAIRED"]


def test_a_repaired_master_then_verifies_clean(vault):
    ctx, master, _, _ = vault
    _rot(master)
    BitRotStage().execute(ctx)
    again = BitRotStage().execute(ctx)
    assert not any("MISMATCH" in n or "REPAIRED" in n for n in again.notes)


def test_a_master_musaeus_replaced_on_purpose_is_not_put_back(vault):
    ctx, master, _, sent = vault
    _rot(master)  # the swap tool put a better copy at this path...
    ctx.conn.execute(
        "UPDATE archive SET audio_hash = ? WHERE file_path = ?", (audio_hash(master), str(master))
    )
    ctx.conn.commit()  # ...and the catalogue knows its audio
    new_audio = audio_hash(master)
    BitRotStage().execute(ctx)
    assert audio_hash(master) == new_audio and sent == []


def test_a_damaged_master_that_cannot_be_set_aside_is_still_restored(vault, monkeypatch):
    """A cross-filesystem copy reads the master; an unreadable one cannot.

    Failing to keep a copy of the damaged file must not block restoring the
    good one -- the backup still holds the audio. The failed copy is cleaned
    up, so no truncated file is left under QUARANTINE/BITROT_DAMAGED
    (CodeRabbit, #368).
    """
    ctx, master, _, _ = vault
    good = _rot(master)
    real_copy = bitrot_repair.copy_to_new

    def link_refused(src, dst):
        raise OSError("cross-device link not permitted")

    def copy_fails_for_the_aside(src, dst):
        if "BITROT_DAMAGED" in str(dst):
            Path(dst).write_bytes(b"partial")
            raise OSError("Input/output error")
        return real_copy(src, dst)

    monkeypatch.setattr(bitrot_repair.os, "link", link_refused)
    monkeypatch.setattr(bitrot_repair, "copy_to_new", copy_fails_for_the_aside)

    result = BitRotStage().execute(ctx)

    assert audio_hash(master) == good, "the good copy was not restored"
    assert result.success is True
    assert not [p for p in (ctx.config.quarantine / "BITROT_DAMAGED").rglob("*") if p.is_file()], (
        "partial file left"
    )
    repaired = ctx.conn.execute(
        "SELECT new_value FROM events WHERE event_type = 'BITROT_REPAIRED'"
    ).fetchone()
    assert repaired and "could not be set aside" in repaired[0]
    assert "unreadable" not in repaired[0], "a cause the code cannot know"


def test_a_partial_aside_that_cannot_be_removed_still_restores_the_master(vault, monkeypatch):
    """QUARANTINE can turn read-only while the copy is being written.

    Then the partial file cannot be removed either. Cleanup is best effort:
    it must not stop the verified backup replacing the damaged master
    (CodeRabbit, #368).
    """
    ctx, master, _, _ = vault
    good = _rot(master)
    real_copy = bitrot_repair.copy_to_new

    def link_refused(src, dst):
        raise OSError("cross-device link not permitted")

    def copy_fails_for_the_aside(src, dst):
        if "BITROT_DAMAGED" in str(dst):
            Path(dst).write_bytes(b"partial")
            raise OSError("Input/output error")
        return real_copy(src, dst)

    real_unlink = Path.unlink

    def unlink_refused(self, *args, **kwargs):
        if "BITROT_DAMAGED" in str(self):
            raise OSError("read-only filesystem")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(bitrot_repair.os, "link", link_refused)
    monkeypatch.setattr(bitrot_repair, "copy_to_new", copy_fails_for_the_aside)
    monkeypatch.setattr(Path, "unlink", unlink_refused)

    result = BitRotStage().execute(ctx)

    assert audio_hash(master) == good, "the good copy was not restored"
    assert result.success is True
    partial = [p for p in (ctx.config.quarantine / "BITROT_DAMAGED").rglob("*") if p.is_file()]
    assert partial, "the test did not reproduce a partial that could not be removed"


def test_a_read_only_aside_folder_does_not_block_the_restore(vault, monkeypatch):
    """The aside used to live in the writable vault's REVIEW tree, so a
    read-only or separately mounted QUARANTINE could never block a repair.

    It can now: `_keep_aside` creates the day's folder under QUARANTINE. If
    that fails, the aside is simply unsuccessful and the verified backup is
    still put in place -- the master must not stay damaged over it
    (CodeRabbit, #368).
    """
    ctx, master, _, _ = vault
    good = _rot(master)
    real_mkdir = Path.mkdir

    def refuse_the_aside_folder(self, *args, **kwargs):
        if "BITROT_DAMAGED" in str(self):
            raise PermissionError("read-only quarantine")
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", refuse_the_aside_folder)

    result = BitRotStage().execute(ctx)

    assert audio_hash(master) == good, "the good copy was not restored"
    assert result.success is True
    repaired = ctx.conn.execute(
        "SELECT new_value FROM events WHERE event_type = 'BITROT_REPAIRED'"
    ).fetchone()
    assert repaired and "could not be set aside" in repaired[0]


def test_a_backup_that_rotted_too_is_never_used(vault):
    ctx, master, backups, sent = vault
    good = _rot(master)
    damaged = audio_hash(master)
    _song(backups / "2.-MUSAEUS_ALAC_Archive_20261006" / "ALAC-Archival" / REL, 660)
    result = BitRotStage().execute(ctx)
    assert audio_hash(master) == damaged != good  # left as it is: no good copy to restore
    assert sent and sent[0][1] and not sent[0][0]
    assert result.success is False


def test_repair_fsyncs_the_copy_before_replacing_and_the_folder_after(vault, monkeypatch):
    ctx, master, backups, _ = vault
    good = _rot(master)
    copies = bitrot_repair.backup_copies([backups])
    calls = []
    real_fsync_file = bitrot_repair.fsync_file
    real_fsync_dir = bitrot_repair.fsync_dir
    real_replace = bitrot_repair.os.replace

    def fsync_file(path):
        calls.append(("fsync_file", Path(path)))
        real_fsync_file(path)

    def fsync_dir(path):
        calls.append(("fsync_dir", Path(path)))
        real_fsync_dir(path)

    def replace(src, dst):
        calls.append(("replace", Path(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(bitrot_repair, "fsync_file", fsync_file)
    monkeypatch.setattr(bitrot_repair, "fsync_dir", fsync_dir)
    monkeypatch.setattr(bitrot_repair.os, "replace", replace)

    result = bitrot_repair.repair(
        master, ctx.config.alac_archive, good, copies, ctx.config.quarantine
    )

    assert result.repaired is True
    assert calls == [
        ("fsync_file", master.with_name(master.name + ".restoring")),
        ("replace", master),
        ("fsync_dir", master.parent),
    ]


def test_a_failed_file_fsync_leaves_the_master_and_removes_the_copy(vault, monkeypatch):
    ctx, master, backups, _ = vault
    good = _rot(master)
    damaged = master.read_bytes()
    copies = bitrot_repair.backup_copies([backups])
    dir_calls = []

    def fsync_file(path):
        raise OSError("fsync failed")

    monkeypatch.setattr(bitrot_repair, "fsync_file", fsync_file)
    monkeypatch.setattr(bitrot_repair, "fsync_dir", dir_calls.append)

    with pytest.raises(OSError, match="fsync failed"):
        bitrot_repair.repair(
            master, ctx.config.alac_archive, good, copies, ctx.config.quarantine
        )

    assert master.read_bytes() == damaged
    assert not master.with_name(master.name + ".restoring").exists()
    assert dir_calls == []


def test_backup_copies_newest_first_and_an_unplugged_drive_is_skipped(tmp_path):
    for name in ("2.-MUSAEUS_ALAC_Archive_20260924", "2.-MUSAEUS_ALAC_Archive_20261006"):
        (tmp_path / "NUC" / name / "ALAC-Archival").mkdir(parents=True)
    (tmp_path / "USB2" / "ALAC-Archival").mkdir(parents=True)
    copies = bitrot_repair.backup_copies(
        [tmp_path / "NUC", tmp_path / "USB2", tmp_path / "unplugged"]
    )
    assert [c.parent.name for c in copies] == [
        "2.-MUSAEUS_ALAC_Archive_20261006", "2.-MUSAEUS_ALAC_Archive_20260924", "USB2"
    ]  # fmt: skip


def test_an_aside_claimed_by_another_writer_is_not_deleted(vault, monkeypatch):
    """A name claimed between the check and the copy is not this repair's
    (CodeRabbit, #369)."""
    ctx, master, _, _ = vault
    _rot(master)
    real_copy = bitrot_repair.copy_to_new

    def link_refused(src, dst):
        raise OSError("cross-device link not permitted")

    def claimed(src, dst):
        if "BITROT_DAMAGED" in str(dst):
            Path(dst).write_bytes(b"another writer's file")
            raise FileExistsError(f"{dst} was claimed")
        return real_copy(src, dst)

    monkeypatch.setattr(bitrot_repair.os, "link", link_refused)
    monkeypatch.setattr(bitrot_repair, "copy_to_new", claimed)

    result = BitRotStage().execute(ctx)

    assert result.success is True
    kept = [p for p in (ctx.config.quarantine / "BITROT_DAMAGED").rglob("*") if p.is_file()]
    assert kept and kept[0].read_bytes() == b"another writer's file", "the aside was deleted"
