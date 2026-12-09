"""The system trash is the duplicate loser's destination (2026-12-08).

Everything here is about recoverability: the file must be reachable by a file
manager's Restore, the .trashinfo must name where it came from, and a failed
move must leave neither an orphan copy nor a .trashinfo pointing at a file
that never moved.
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path
from urllib.parse import quote

import pytest

from musaeus import trash


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A throwaway XDG_DATA_HOME: never the user's real trash."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("HOME", raising=False)
    return tmp_path


def _source(home: Path, name: str = "low.m4a") -> Path:
    path = home / "vault" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"audio")
    return path


def test_plan_names_the_original_and_creates_nothing(home: Path) -> None:
    source = _source(home)
    plan = trash.plan(source)

    assert plan.files_path == trash.files_dir() / "low.m4a"
    assert plan.info_path == trash.info_dir() / "low.m4a.trashinfo"
    assert source.exists()
    assert not trash.files_dir().exists()
    assert not trash.info_dir().exists()


def test_execute_moves_the_file_and_records_where_it_came_from(home: Path) -> None:
    source = _source(home)
    destination = trash.move(source)

    assert destination == trash.files_dir() / "low.m4a"
    assert destination.read_bytes() == b"audio"
    assert not source.exists()
    info = (trash.info_dir() / "low.m4a.trashinfo").read_text(encoding="utf-8")
    assert info.startswith("[Trash Info]\n")
    assert f"Path={source}" in info
    assert "DeletionDate=" in info


def test_the_recorded_path_is_url_encoded(home: Path) -> None:
    source = _source(home, "Artist & Title (1).m4a")
    trash.move(source)

    info = (trash.info_dir() / "Artist & Title (1).m4a.trashinfo").read_text(encoding="utf-8")
    # The spec: the path is URL-quoted but "/" stays a separator, so Restore
    # gets the original path back, spaces and ampersands included.
    assert "Path=" + quote(str(source), safe="/") in info
    assert "Artist & Title (1).m4a" not in info.split("Path=", 1)[1].splitlines()[0]


def test_is_trashed_only_for_files_in_the_trash(home: Path) -> None:
    source = _source(home)
    assert not trash.is_trashed(source)
    destination = trash.move(source)
    assert trash.is_trashed(destination)
    assert not trash.is_trashed(trash.files_dir().parent / "elsewhere.m4a")


def test_a_name_already_in_the_trash_gets_a_number(home: Path) -> None:
    first = _source(home / "a")
    second = _source(home / "b")
    assert trash.move(first).name == "low.m4a"

    destination = trash.move(second)
    assert destination.name == "low.1.m4a"
    assert destination.read_bytes() == b"audio"
    assert (trash.info_dir() / "low.1.m4a.trashinfo").exists()


def test_reserved_names_let_a_dry_run_plan_several_copies(home: Path) -> None:
    first = _source(home / "a")
    second = _source(home / "b")
    reserved: set[Path] = set()

    one = trash.plan(first, reserved=reserved)
    reserved.add(one.files_path)
    two = trash.plan(second, reserved=reserved)

    assert one.name == "low.m4a"
    assert two.name == "low.1.m4a"
    # Planning only: neither file moved and the trash was not created.
    assert first.exists() and second.exists()
    assert not trash.files_dir().exists()


def test_a_failed_move_keeps_the_file_and_removes_its_record(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _source(home)
    plan = trash.plan(source)

    def refuse(src: str, dst: str) -> None:
        raise OSError("disk gone")

    monkeypatch.setattr(trash, "_move", refuse)
    with pytest.raises(OSError, match="disk gone"):
        plan.execute()

    assert source.exists()
    assert not plan.files_path.exists()
    # A .trashinfo naming a file that never moved would point Restore at a
    # path that is still occupied.
    assert not plan.info_path.exists()
    assert os.listdir(trash.info_dir()) == []


def test_a_copy_that_cannot_finish_is_removed_from_the_trash(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A half-copied file must not sit in the trash as if it were complete."""
    source = _source(home)
    plan = trash.plan(source)
    real_rename = os.rename

    def cross_device(src, dst):
        if Path(src) == source:
            raise OSError(errno.EXDEV, "cross-device link")
        return real_rename(src, dst)

    real_fsync_dir = trash._fsync_dir

    def refuses_to_sync(path: Path) -> None:
        if Path(path) == trash.files_dir():
            raise OSError("the directory would not sync")
        real_fsync_dir(path)

    monkeypatch.setattr(trash.os, "rename", cross_device)
    monkeypatch.setattr(trash, "_fsync_dir", refuses_to_sync)
    with pytest.raises(OSError, match="would not sync"):
        plan.execute()

    assert source.read_bytes() == b"audio", "the live original was touched"
    assert not plan.files_path.exists(), "the copy was left in the trash"
    assert not plan.info_path.exists(), "a .trashinfo was left for a file still in place"


def test_the_record_is_made_durable_before_the_file_moves(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A trashed file with no record has no Restore and no original path."""
    source = _source(home)
    plan = trash.plan(source)
    calls: list[tuple[str, Path]] = []
    real_fsync_dir = trash._fsync_dir

    def spy_sync(path: Path) -> None:
        calls.append(("sync", Path(path)))
        real_fsync_dir(path)

    def spy_move(src: Path, dst: Path) -> None:
        calls.append(("move", Path(dst)))

    monkeypatch.setattr(trash, "_fsync_dir", spy_sync)
    monkeypatch.setattr(trash, "_move", spy_move)
    plan.execute()

    moved_at = next(i for i, (kind, _) in enumerate(calls) if kind == "move")
    synced = [
        i for i, (kind, path) in enumerate(calls) if kind == "sync" and path == trash.info_dir()
    ]
    assert synced, "the record's directory was never fsynced"
    assert synced[-1] < moved_at, "the file moved before its record was durable"


def test_a_record_that_cannot_be_made_durable_is_removed(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record whose directory entry may be lost must not be left behind."""
    source = _source(home)
    plan = trash.plan(source)

    def refuses(path: Path) -> None:
        raise OSError("the record's directory would not sync")

    monkeypatch.setattr(trash, "_fsync_dir", refuses)
    with pytest.raises(OSError, match="would not sync"):
        plan.execute()

    assert source.exists()
    assert not plan.files_path.exists()
    assert not plan.info_path.exists(), "a stale record would name a file still in place"


def test_a_file_that_took_the_planned_name_is_never_deleted(home: Path) -> None:
    """The name can be taken between plan() and execute().

    The .trashinfo open refuses then, and the file under that name belongs to
    another run or to a file manager. Deleting it would lose the only copy of
    a file MUSAEUS never touched.
    """
    source = _source(home)
    plan = trash.plan(source)
    trash.files_dir().mkdir(parents=True)
    trash.info_dir().mkdir(parents=True)
    plan.files_path.write_bytes(b"someone else's copy")
    plan.info_path.write_text("[Trash Info]\n", encoding="utf-8")

    with pytest.raises(FileExistsError):
        plan.execute()

    assert plan.files_path.read_bytes() == b"someone else's copy", "another file was deleted"
    assert plan.info_path.exists(), "another file's record was deleted"
    assert source.exists()


def test_the_trash_directories_are_private(home: Path) -> None:
    """0700: another local user must not be able to list the trash."""
    source = _source(home)
    trash.move(source)

    for d in (trash.trash_root(), trash.files_dir(), trash.info_dir()):
        assert stat.S_IMODE(d.stat().st_mode) == 0o700, d


def test_a_cross_device_move_copies_through_a_part_name(home: Path, monkeypatch) -> None:
    """A cross-device copy must not appear under its final name mid-copy."""
    source = _source(home)
    real_rename = os.rename

    def cross_device(src, dst):
        if Path(src) == source:
            raise OSError(errno.EXDEV, "cross-device link")
        return real_rename(src, dst)

    monkeypatch.setattr(trash.os, "rename", cross_device)
    destination = trash.move(source)

    assert destination.read_bytes() == b"audio"
    assert not source.exists()
    assert not list(trash.files_dir().glob("*.part")), "a .part file stayed in the trash"


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot fsync a directory")
def test_a_cross_device_copy_makes_the_entry_durable_before_dropping_the_source(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A power loss must not leave neither a source nor a durable trash entry."""
    source = _source(home)
    real_rename, real_fsync, real_unlink = os.rename, os.fsync, os.unlink
    events: list[tuple[str, bool]] = []

    def cross_device(src, dst):
        if Path(src) == source:
            raise OSError(errno.EXDEV, "cross-device link")
        return real_rename(src, dst)

    def spy_fsync(fd: int) -> None:
        events.append(("fsync", stat.S_ISDIR(os.fstat(fd).st_mode)))
        real_fsync(fd)

    def spy_unlink(target) -> None:
        events.append(("unlink", str(target) == str(source)))
        real_unlink(target)

    monkeypatch.setattr(trash.os, "rename", cross_device)
    monkeypatch.setattr(trash.os, "fsync", spy_fsync)
    monkeypatch.setattr(trash.os, "unlink", spy_unlink)
    trash.move(source)

    # The rename of the .part name is durable only once the directory that
    # holds it is on disk, and the source goes after that.
    directory_syncs = [i for i, (what, is_dir) in enumerate(events) if what == "fsync" and is_dir]
    dropped = [i for i, (what, is_source) in enumerate(events) if what == "unlink" and is_source]
    assert directory_syncs, "the trash directory was never fsynced"
    assert dropped, "the source was never unlinked, so the move did not finish"
    assert directory_syncs[-1] < dropped[-1], "the source went before its trash entry was durable"


def test_forget_removes_the_record_so_the_name_is_free_again(home: Path) -> None:
    source = _source(home)
    destination = trash.move(source)

    # What a restore does: put the file back, then drop its record.
    destination.replace(source)
    trash.forget(destination)

    assert not trash.info_path_for(destination).exists()
    # _unique_name counts a leftover .trashinfo as taken, so without this the
    # next same-named move would become low.1.m4a for no reason.
    assert trash.plan(_source(home)).files_path.name == "low.m4a"


def test_a_copied_trash_file_that_never_lands_leaves_no_partial(home: Path, monkeypatch) -> None:
    """The source survives; the trash gets neither a partial nor an info file."""
    source = _source(home)
    plan = trash.plan(source)

    def cross_device(src, dst):
        raise OSError(errno.EXDEV, "cross-device link")

    def partial_copy(src, dst):
        Path(dst).write_bytes(b"partial")
        raise OSError("copy failed")

    monkeypatch.setattr(trash.os, "rename", cross_device)
    monkeypatch.setattr(trash.shutil, "copy2", partial_copy)
    with pytest.raises(OSError, match="copy failed"):
        plan.execute()

    assert source.read_bytes() == b"audio"
    assert not plan.files_path.exists()
    assert not plan.info_path.exists()
    assert not list(trash.files_dir().glob("*.part"))
