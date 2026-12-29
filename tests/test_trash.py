"""The system trash is the duplicate loser's destination (2026-12-08).

Everything here is about recoverability: the file must be reachable by a file
manager's Restore, the .trashinfo must name where it came from, and a failed
move must leave neither an orphan copy nor a .trashinfo pointing at a file
that never moved.
"""

from __future__ import annotations

import errno
import os
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

import pytest

from musaeus import restore_script, trash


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


def _other_device(home: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """A temp directory that pretends to be another device, and a file on it."""
    vault = (home / "forge2tb").absolute()
    source = vault / "Projects" / "low.m4a"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"audio")
    real_device = trash._device_of

    def device(path: Path) -> int:
        p = Path(path).absolute()
        if p == vault or vault in p.parents:
            return 424242
        return real_device(path)

    monkeypatch.setattr(trash, "_device_of", device)
    monkeypatch.setattr(trash, "_topdir", lambda path: vault)
    return vault, source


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
    # The path is URL-quoted: on Windows the drive colon and backslashes are
    # %-encoded (C%3A%5C...), on Linux the slashes stay.
    assert "Path=" + quote(str(source), safe="/") in info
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
    real_link = os.link

    def cross_device(src, dst, **kwargs):
        if Path(src) == source:
            raise OSError(errno.EXDEV, "cross-device link")
        return real_link(src, dst, **kwargs)

    real_fsync_dir = trash._fsync_dir

    def refuses_to_sync(path: Path) -> None:
        if Path(path) == trash.files_dir():
            raise OSError("the directory would not sync")
        real_fsync_dir(path)

    monkeypatch.setattr(trash.os, "link", cross_device)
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


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_the_trash_directories_are_private(home: Path) -> None:
    """0700: another local user must not be able to list the trash."""
    source = _source(home)
    trash.move(source)

    for d in (trash.trash_root(), trash.files_dir(), trash.info_dir()):
        assert stat.S_IMODE(d.stat().st_mode) == 0o700, d


def test_a_cross_device_move_copies_through_a_part_name(home: Path, monkeypatch) -> None:
    """A cross-device copy must not appear under its final name mid-copy."""
    source = _source(home)
    real_link = os.link

    def cross_device(src, dst, **kwargs):
        if Path(src) == source:
            raise OSError(errno.EXDEV, "cross-device link")
        return real_link(src, dst, **kwargs)

    monkeypatch.setattr(trash.os, "link", cross_device)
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
    real_link, real_fsync, real_unlink = os.link, os.fsync, os.unlink
    events: list[tuple[str, bool]] = []

    def cross_device(src, dst, **kwargs):
        if Path(src) == source:
            raise OSError(errno.EXDEV, "cross-device link")
        return real_link(src, dst, **kwargs)

    def spy_fsync(fd: int) -> None:
        events.append(("fsync", stat.S_ISDIR(os.fstat(fd).st_mode)))
        real_fsync(fd)

    def spy_unlink(target) -> None:
        events.append(("unlink", str(target) == str(source)))
        real_unlink(target)

    monkeypatch.setattr(trash.os, "link", cross_device)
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

    def cross_device(src, dst, **kwargs):
        raise OSError(errno.EXDEV, "cross-device link")

    def partial_copy(src, dst):
        Path(dst).write_bytes(b"partial")
        raise OSError("copy failed")

    monkeypatch.setattr(trash.os, "link", cross_device)
    monkeypatch.setattr(trash.os, "rename", cross_device)
    monkeypatch.setattr(trash.shutil, "copy2", partial_copy)
    with pytest.raises(OSError, match="copy failed"):
        plan.execute()

    assert source.read_bytes() == b"audio"
    assert not plan.files_path.exists()
    assert not plan.info_path.exists()
    assert not list(trash.files_dir().glob("*.part"))


@pytest.mark.skipif(os.name == "nt", reason="the topdir trash is Unix-only")
def test_a_file_on_another_device_goes_to_a_trash_on_that_device(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault, source = _other_device(home, monkeypatch)
    uid = os.getuid() if hasattr(os, "getuid") else 0

    plan = trash.plan(source)

    assert plan.root == vault / f".Trash-{uid}"
    assert plan.files_path == plan.root / "files" / "low.m4a"
    destination = plan.execute()
    assert destination.read_bytes() == b"audio"
    assert not source.exists()
    assert trash.is_trashed(destination)
    info = plan.info_path.read_text(encoding="utf-8")
    assert f"Path={source}" in info
    assert "DeletionDate=" in info

    trash.forget(destination)
    assert not plan.info_path.exists()
    # A file on the home device still uses the home trash.
    assert trash.plan(_source(home)).root == trash.trash_root()


@pytest.mark.skipif(os.name == "nt", reason="the topdir trash is Unix-only")
def test_a_sticky_shared_trash_is_used_for_a_file_on_another_device(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault, source = _other_device(home, monkeypatch)
    shared = vault / ".Trash"
    shared.mkdir()
    os.chmod(shared, 0o1777)
    uid = os.getuid() if hasattr(os, "getuid") else 0

    assert trash.plan(source).root == shared / str(uid)


@pytest.mark.skipif(os.name == "nt", reason="the topdir trash is Unix-only")
def test_a_shared_trash_directory_without_the_sticky_bit_is_not_used(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault, source = _other_device(home, monkeypatch)
    shared = vault / ".Trash"
    shared.mkdir()
    os.chmod(shared, 0o777)
    uid = os.getuid() if hasattr(os, "getuid") else 0

    assert trash.plan(source).root == vault / f".Trash-{uid}"


def test_a_stale_record_for_the_same_file_frees_its_name(home: Path) -> None:
    source = _source(home)
    stale = trash.info_dir() / "low.m4a.trashinfo"
    stale.parent.mkdir(parents=True)
    stale.write_text(f"[Trash Info]\nPath={quote(str(source), safe='/')}\n", encoding="utf-8")

    plan = trash.plan(source)

    assert plan.name == "low.m4a"
    destination = plan.execute()
    assert destination.name == "low.m4a"
    assert "Path=" + quote(str(source), safe="/") in plan.info_path.read_text(encoding="utf-8")


def test_a_stale_record_for_another_file_keeps_its_name(home: Path) -> None:
    source = _source(home)
    other = _source(home / "other")
    other_info = trash.info_dir() / "low.m4a.trashinfo"
    other_info.parent.mkdir(parents=True)
    other_info.write_text(f"[Trash Info]\nPath={quote(str(other), safe='/')}\n", encoding="utf-8")

    plan = trash.plan(source)

    assert plan.name == "low.1.m4a"
    plan.execute()
    assert other_info.exists(), "another file's record was removed"


def test_a_stale_part_is_removed_before_the_move(home: Path) -> None:
    source = _source(home)
    part = trash.files_dir() / "low.m4a.part"
    part.parent.mkdir(parents=True)
    part.write_bytes(b"half")

    destination = trash.move(source)

    assert destination.read_bytes() == b"audio"
    assert not part.exists(), "the killed copy's .part stayed in the trash"


def test_a_stale_numbered_record_is_removed_when_the_plain_name_is_free(
    home: Path,
) -> None:
    """The killed name was low.1.m4a; the next run chooses low.m4a."""
    source = _source(home)
    blocker = trash.files_dir() / "low.m4a"
    blocker.parent.mkdir(parents=True)
    blocker.write_bytes(b"another copy")
    stale = trash.info_dir() / "low.1.m4a.trashinfo"
    stale.parent.mkdir(parents=True)
    stale.write_text(f"[Trash Info]\nPath={quote(str(source), safe='/')}\n", encoding="utf-8")
    part = trash.files_dir() / "low.1.m4a.part"
    part.write_bytes(b"half")
    blocker.unlink()

    destination = trash.move(source)

    assert destination.name == "low.m4a"
    assert not stale.exists(), "the killed move's numbered record stayed"
    assert not part.exists(), "the killed move's numbered .part stayed"


@pytest.mark.skipif(os.name == "nt", reason="the topdir trash is Unix-only")
def test_the_generated_python_restore_drops_the_per_device_record(
    home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, source = _other_device(home, monkeypatch)
    destination = trash.move(source)
    db_path = tmp_path / "musaeus.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE archive (file_path TEXT PRIMARY KEY, status TEXT, finalized_at TEXT)"
    )
    conn.execute(
        "INSERT INTO archive (file_path, status) VALUES (?, 'DUPE_REVIEW')",
        (str(destination),),
    )
    conn.commit()
    conn.close()
    script = tmp_path / "restore.py"
    script.write_text(
        restore_script.PYTHON_RESTORE_HEADER
        + restore_script.python_restore_call(str(source), str(destination), str(db_path)),
        encoding="utf-8",
    )

    run = subprocess.run([sys.executable, str(script)], check=True, capture_output=True, text=True)

    assert "restored:" in run.stdout
    assert source.read_bytes() == b"audio"
    assert not destination.exists()
    assert not trash.info_path_for(destination).exists()


def test_a_move_does_not_replace_a_file_that_took_the_name(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file that claims the name after plan() must survive (CodeRabbit, #369)."""
    source = _source(home)
    plan = trash.plan(source)

    def claim_the_name(src: Path, root: Path) -> None:
        plan.files_path.parent.mkdir(parents=True, exist_ok=True)
        plan.files_path.write_bytes(b"another writer")

    monkeypatch.setattr(trash, "_remove_stale_for_source", claim_the_name)

    raised = None
    try:
        plan.execute()
    except FileExistsError as exc:
        raised = exc

    assert plan.files_path.read_bytes() == b"another writer", "the other file was replaced"
    assert source.read_bytes() == b"audio", "the source was touched"
    assert not plan.info_path.exists(), "a record was left for a move that failed"
    assert raised is not None, "the move did not refuse the taken name"


def test_a_live_trash_file_named_like_the_part_is_not_clobbered(home: Path) -> None:
    """`low.m4a.part` can be a real trashed file; its record says so (CodeRabbit, #369)."""
    root = trash.trash_root()
    files, infos = root / "files", root / "info"
    files.mkdir(parents=True)
    infos.mkdir(parents=True)
    part = files / "low.m4a.part"
    part.write_bytes(b"a real trashed file")
    (infos / "low.m4a.part.trashinfo").write_text(
        "[Trash Info]\nPath=/elsewhere/low.m4a.part\nDeletionDate=2026-01-01T00:00:00\n",
        encoding="utf-8",
    )

    plan = trash.plan(_source(home))

    assert plan.files_path.name == "low.1.m4a", "the live .part name was chosen"
    plan.execute()
    assert part.read_bytes() == b"a real trashed file", "the live trash file was deleted"


def test_a_stale_record_does_not_delete_a_live_part_file(home: Path) -> None:
    """A killed move's stale record must not take a real `<name>.part` with it.

    The plain name is free for this source, but `low.m4a.part` is another
    file's live trash entry and its own record says so (CodeRabbit, #369).
    """
    root = trash.trash_root()
    files, infos = root / "files", root / "info"
    files.mkdir(parents=True)
    infos.mkdir(parents=True)
    source = _source(home)
    live = files / "low.m4a.part"
    live.write_bytes(b"a real trashed file")
    live_info = infos / "low.m4a.part.trashinfo"
    live_info.write_text(
        "[Trash Info]\nPath=/elsewhere/low.m4a.part\nDeletionDate=2026-01-01T00:00:00\n",
        encoding="utf-8",
    )
    # A killed move of `source` left a record under the plain name.
    (infos / "low.m4a.trashinfo").write_text(
        f"[Trash Info]\nPath={quote(str(source.absolute()), safe='/')}\n"
        "DeletionDate=2026-01-01T00:00:00\n",
        encoding="utf-8",
    )

    plan = trash.plan(source)

    assert plan.files_path.name == "low.1.m4a", "the live .part name was chosen"
    plan.execute()
    assert live.read_bytes() == b"a real trashed file", "the live trash file was deleted"
    assert live_info.exists(), "the live record was deleted"


def test_a_copy_does_not_replace_a_file_that_took_the_name(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy's publish must be no-replace too (CodeRabbit, #369).

    os.replace(part, destination) would silently take a file that claimed
    the name after plan(); the source would still be here, so the caller
    could not tell.
    """
    source = _source(home)
    plan = trash.plan(source)
    real_link = os.link

    def cross_device(src, dst, **kwargs):
        if Path(src) == source:
            raise OSError(errno.EXDEV, "cross-device link")
        return real_link(src, dst, **kwargs)

    def claim_the_name(src: Path, root: Path) -> None:
        plan.files_path.parent.mkdir(parents=True, exist_ok=True)
        plan.files_path.write_bytes(b"another writer")

    monkeypatch.setattr(trash.os, "link", cross_device)
    monkeypatch.setattr(trash.os, "rename", cross_device)
    monkeypatch.setattr(trash, "_remove_stale_for_source", claim_the_name)

    raised = None
    try:
        plan.execute()
    except FileExistsError as exc:
        raised = exc

    assert plan.files_path.read_bytes() == b"another writer", "the other file was replaced"
    assert source.read_bytes() == b"audio", "the source was touched"
    assert not plan.info_path.exists(), "a record was left for a move that failed"
    assert raised is not None, "the copy did not refuse the taken name"


@pytest.mark.skipif(os.name == "nt", reason="Windows rename already refuses an existing name")
def test_a_filesystem_without_hard_links_refuses_rather_than_replaces(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No hard links means no no-replace publish: the move must refuse.

    A rename here would work, but it can replace a file that took the name
    after plan(). Failing keeps the source and loses nothing
    (CodeRabbit, #369).
    """
    source = _source(home)
    plan = trash.plan(source)
    real_link = os.link

    def no_links(src, dst, **kwargs):
        if Path(src) == source:
            raise OSError(errno.EPERM, "operation not permitted")
        return real_link(src, dst, **kwargs)

    monkeypatch.setattr(trash.os, "link", no_links)

    with pytest.raises(OSError, match="no hard links"):
        plan.execute()

    assert source.read_bytes() == b"audio", "the source was touched"
    assert not plan.files_path.exists(), "a file was published anyway"
    assert not plan.info_path.exists(), "a record was left for a move that failed"
