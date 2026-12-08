"""The system trash is the duplicate loser's destination (2026-12-08).

Everything here is about recoverability: the file must be reachable by a file
manager's Restore, the .trashinfo must name where it came from, and a failed
move must leave neither an orphan copy nor a .trashinfo pointing at a file
that never moved.
"""

from __future__ import annotations

import os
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

    monkeypatch.setattr(trash.shutil, "move", refuse)
    with pytest.raises(OSError, match="disk gone"):
        plan.execute()

    assert source.exists()
    assert not plan.files_path.exists()
    # A .trashinfo naming a file that never moved would point Restore at a
    # path that is still occupied.
    assert not plan.info_path.exists()
    assert os.listdir(trash.info_dir()) == []
