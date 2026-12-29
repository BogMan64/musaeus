"""M14, audit 2026-12-01: a refused `mv -n` was reported as "restored".

`scripts/musaeus_restore_dupes.py` inferred "the move happened" from "`mv`
exited 0". `mv -n` exits 0 when it refuses by design, so the exit code carried
no information. Its only guard was `src_path.exists()`, and `exists()` follows
the link: a dangling symlink at the restore target answered "nothing here",
so the guard passed, `mv -n` refused to clobber the link, and the tool printed
`✓ restored`, `1 restored, 0 error(s).`, exit 0 -- with the only copy still in
REVIEW, where the 30-day hold then deletes it. Measured end to end as
`RECORDING LOST: True`.

The pipeline's own generated undo already checks `exists() or is_symlink()`;
this standalone script did not.
"""

from __future__ import annotations

import csv
import errno
import importlib.util
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "musaeus_restore_dupes.py"
_spec = importlib.util.spec_from_file_location("musaeus_restore_dupes", _SCRIPT)
restore = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(restore)


def _manifest(tmp_path: Path, moved: Path, target: Path) -> Path:
    path = tmp_path / "moved_manifest_20261201.csv"
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["group_id", "duplicate_type", "source", "destination", "kept_path"])
        writer.writerow(["near_1", "near", str(target), str(moved), ""])
    return path


def _run(monkeypatch, manifest: Path) -> int:
    monkeypatch.setattr(
        sys,
        "argv",
        ["musaeus_restore_dupes.py", "--manifest", str(manifest), "--group", "near_1", "--execute"],
    )
    # The lock is held until process exit, which is the test process here.
    monkeypatch.setattr("musaeus.masters_lock.hold_for_process", lambda **kw: None)
    return restore.main()


def test_a_dangling_symlink_at_the_target_is_not_a_restore(tmp_path, monkeypatch, capsys):
    moved = tmp_path / "REVIEW" / "The Band - Song.m4a"
    moved.parent.mkdir(parents=True)
    moved.write_bytes(b"the only copy")
    target = tmp_path / "ARCHIVE" / "A" / "Song.m4a"
    target.parent.mkdir(parents=True)
    target.symlink_to(tmp_path / "GONE.m4a")
    assert not target.exists() and target.is_symlink()

    rc = _run(monkeypatch, _manifest(tmp_path, moved, target))

    out = capsys.readouterr()
    assert rc == 1, f"a refused restore exited {rc}"
    assert "✓ restored" not in out.out, out.out
    assert "0 restored, 1 error(s)." in out.out, out.out
    assert moved.exists(), "the only copy was left where a 30-day hold deletes it"


def test_a_restore_also_drops_the_trashinfo(tmp_path, monkeypatch, capsys):
    """A leftover .trashinfo names a file that is back and blocks its name."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    moved = tmp_path / "data" / "Trash" / "files" / "Song.m4a"
    moved.parent.mkdir(parents=True)
    moved.write_bytes(b"the only copy")
    info = tmp_path / "data" / "Trash" / "info" / "Song.m4a.trashinfo"
    info.parent.mkdir(parents=True)
    info.write_text("[Trash Info]\n", encoding="utf-8")
    target = tmp_path / "ARCHIVE" / "A" / "Song.m4a"

    rc = _run(monkeypatch, _manifest(tmp_path, moved, target))

    assert rc == 0, capsys.readouterr().err
    assert target.is_file()
    assert not info.exists(), "the restored file left a .trashinfo naming it"


def test_a_legacy_review_manifest_keeps_a_same_named_trash_record(tmp_path, monkeypatch, capsys):
    """An old manifest names a review folder, not the trash.

    Restoring from it must not delete the record of a different file that is
    still in the trash under the same name: that record is what makes its
    Restore work.
    """
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    moved = tmp_path / "REVIEW" / "DUPES_MOVED" / "Song.m4a"
    moved.parent.mkdir(parents=True)
    moved.write_bytes(b"the old loser")
    info = tmp_path / "data" / "Trash" / "info" / "Song.m4a.trashinfo"
    info.parent.mkdir(parents=True)
    info.write_text("[Trash Info]\nPath=/music/Song.m4a\n", encoding="utf-8")
    target = tmp_path / "ARCHIVE" / "A" / "Song.m4a"

    rc = _run(monkeypatch, _manifest(tmp_path, moved, target))

    assert rc == 0, capsys.readouterr().err
    assert target.is_file()
    assert info.exists(), "a legacy restore dropped another file's trash record"


def test_a_real_restore_still_reports_restored(tmp_path, monkeypatch, capsys):
    moved = tmp_path / "REVIEW" / "Song.m4a"
    moved.parent.mkdir(parents=True)
    moved.write_bytes(b"the only copy")
    target = tmp_path / "ARCHIVE" / "A" / "Song.m4a"

    rc = _run(monkeypatch, _manifest(tmp_path, moved, target))

    out = capsys.readouterr()
    assert rc == 0, out.err
    assert "✓ restored" in out.out
    assert target.is_file() and not moved.exists()


def test_the_move_helper_never_replaces_a_file(tmp_path):
    """A target created after the exists() check must not be clobbered."""
    moved = tmp_path / "REVIEW" / "Song.m4a"
    moved.parent.mkdir(parents=True)
    moved.write_bytes(b"the only copy")
    target = tmp_path / "ARCHIVE" / "A" / "Song.m4a"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"newer copy")

    with pytest.raises(FileExistsError):
        restore._move_without_replace(moved, target)
    assert moved.read_bytes() == b"the only copy"
    assert target.read_bytes() == b"newer copy"


def test_the_move_helper_keeps_destination_when_interrupted_after_source_unlink(
    tmp_path, monkeypatch
):
    moved = tmp_path / "REVIEW" / "Song.m4a"
    moved.parent.mkdir(parents=True)
    moved.write_bytes(b"the only copy")
    target = tmp_path / "ARCHIVE" / "A" / "Song.m4a"

    def no_link(*_args, **_kwargs):
        raise OSError(errno.EXDEV, "cross-device")

    real_unlink = Path.unlink

    def interrupting_unlink(self, *args, **kwargs):
        real_unlink(self, *args, **kwargs)
        if self == moved:
            raise KeyboardInterrupt

    monkeypatch.setattr(restore.os, "link", no_link)
    monkeypatch.setattr(Path, "unlink", interrupting_unlink)

    with pytest.raises(KeyboardInterrupt):
        restore._move_without_replace(moved, target)
    assert target.read_bytes() == b"the only copy"
    assert not moved.exists()


def test_a_per_device_restore_drops_the_vault_record(tmp_path, monkeypatch, capsys):
    """The selective tool must find the info in a trash on another disk."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    from musaeus import trash

    vault = (tmp_path / "vault").absolute()
    real_device = trash._device_of

    def device(path):
        p = Path(path).absolute()
        if p == vault or vault in p.parents:
            return 424242
        return real_device(path)

    monkeypatch.setattr(trash, "_device_of", device)
    monkeypatch.setattr(trash, "_topdir", lambda path: vault)

    root = trash.files_dir_for(vault / "Projects" / "low.m4a").parent
    moved = root / "files" / "Song.m4a"
    moved.parent.mkdir(parents=True)
    moved.write_bytes(b"the only copy")
    info = root / "info" / "Song.m4a.trashinfo"
    info.parent.mkdir()
    info.write_text("[Trash Info]\n", encoding="utf-8")
    target = tmp_path / "ARCHIVE" / "A" / "Song.m4a"

    rc = _run(monkeypatch, _manifest(tmp_path, moved, target))

    assert rc == 0, capsys.readouterr().err
    assert target.is_file()
    assert not info.exists(), "the vault record was left behind"
