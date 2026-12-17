"""Audit M15 (backup manifest integrity) and M16 (close-hand survivor test)."""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# ── M15: verify_backup ────────────────────────────────────────────────────────


def _vb():
    return _load("verify_backup_test", "scripts/coldstore/verify_backup.py")


def test_verify_reads_the_header_count_and_refuses_a_truncated_manifest(tmp_path, capsys):
    vb = _vb()
    (tmp_path / "a.bin").write_bytes(b"one")
    (tmp_path / "b.bin").write_bytes(b"two")
    assert vb.create(tmp_path) == 0
    assert vb.verify(tmp_path) == 0

    man = tmp_path / vb.MANIFEST
    lines = man.read_text(encoding="utf-8").splitlines()
    data = [ln for ln in lines if ln.strip() and not ln.startswith("#")]
    headers = [ln for ln in lines if ln.startswith("#")]
    man.write_text("\n".join(headers + data[:1]) + "\n", encoding="utf-8")

    assert vb.verify(tmp_path) == 1
    text = capsys.readouterr().out
    assert "header says 2 files" in text


def test_verify_refuses_an_empty_or_headerless_manifest(tmp_path):
    vb = _vb()
    man = tmp_path / vb.MANIFEST
    man.write_text("", encoding="utf-8")
    assert vb.verify(tmp_path) == 2
    man.write_text("abc  3  a.bin\n", encoding="utf-8")
    assert vb.verify(tmp_path) == 1


def test_create_refuses_to_overwrite_the_existing_manifest(tmp_path):
    vb = _vb()
    (tmp_path / "a.bin").write_bytes(b"one")
    assert vb.create(tmp_path) == 0
    man = tmp_path / vb.MANIFEST
    original = man.read_text(encoding="utf-8")
    (tmp_path / "a.bin").write_bytes(b"changed")
    assert vb.create(tmp_path) == 2
    assert man.read_text(encoding="utf-8") == original
    assert not (tmp_path / (vb.MANIFEST + ".part")).exists()


def test_the_cli_refuses_to_overwrite_and_accepts_force(tmp_path, monkeypatch):
    vb = _vb()
    (tmp_path / "a.bin").write_bytes(b"one")
    monkeypatch.setattr(sys, "argv", ["verify_backup.py", "create", str(tmp_path)])
    assert vb.main() == 0
    first = (tmp_path / vb.MANIFEST).read_text(encoding="utf-8")
    (tmp_path / "a.bin").write_bytes(b"changed")
    monkeypatch.setattr(sys, "argv", ["verify_backup.py", "create", str(tmp_path)])
    assert vb.main() == 2
    monkeypatch.setattr(sys, "argv", ["verify_backup.py", "create", str(tmp_path), "--force"])
    assert vb.main() == 0
    assert (tmp_path / vb.MANIFEST).read_text(encoding="utf-8") != first
    assert "changed" not in (tmp_path / vb.MANIFEST).read_text(encoding="utf-8") + ""


def test_create_uses_part_and_reports_skipped_files(tmp_path, monkeypatch, capsys):
    vb = _vb()
    (tmp_path / "ok.bin").write_bytes(b"ok")
    (tmp_path / "bad.bin").write_bytes(b"bad")
    real = vb.sha256

    def flaky(p):
        if p.name == "bad.bin":
            raise OSError("unreadable")
        return real(p)

    monkeypatch.setattr(vb, "sha256", flaky)
    assert vb.create(tmp_path) == 1
    assert "could not be read" in capsys.readouterr().out
    assert not (tmp_path / (vb.MANIFEST + ".part")).exists()
    manifest = (tmp_path / vb.MANIFEST).read_text(encoding="utf-8")
    assert "ok.bin" in manifest and "bad.bin" not in manifest


# ── M16: close-hand survivor test ─────────────────────────────────────────────


def _close_script(tmp_path, monkeypatch):
    from musaeus import config

    monkeypatch.setenv("MUSAEUS_VAULT_ROOT", str(tmp_path))
    monkeypatch.setattr(config, "_cached_config", None)
    script = _load("close_hand_m16", "scripts/musaeus_close_hand_deleted_rows.py")
    return script


def _plan_conn(tmp_path):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE archive (id INTEGER PRIMARY KEY, status TEXT, file_path TEXT, "
        "audio_hash TEXT, artist TEXT, title TEXT)"
    )
    conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, file_path TEXT)")
    conn.execute("CREATE TABLE duplicates (group_id TEXT, status TEXT, audio_hash TEXT)")
    missing = str(tmp_path / "REVIEW" / "DUPES_MOVED" / "gone.m4a")
    conn.execute(
        "INSERT INTO archive (id, status, file_path, audio_hash, artist, title) "
        "VALUES (1, 'QUARANTINED', ?, ?, 'A', 'T')",
        (missing, "h" * 64),
    )
    return conn


def test_a_copy_on_disk_keeps_the_row_and_withholds_the_deny(tmp_path, monkeypatch):
    script = _close_script(tmp_path, monkeypatch)
    conn = _plan_conn(tmp_path)
    closing = conn.execute("SELECT * FROM archive").fetchall()
    plan = script.plan_for(conn, closing, {"h" * 64})
    r, close, deny, why = plan[0]
    assert close is False and deny is False
    assert why == "another copy of this audio is still on disk"


def test_a_ghost_row_alone_is_not_a_survivor(tmp_path, monkeypatch):
    script = _close_script(tmp_path, monkeypatch)
    conn = _plan_conn(tmp_path)
    conn.execute(
        "INSERT INTO archive (id, status, file_path, audio_hash) VALUES (2, 'GHOST', ?, ?)",
        (str(tmp_path / "elsewhere.m4a"), "h" * 64),
    )
    closing = conn.execute("SELECT * FROM archive WHERE id = 1").fetchall()
    plan = script.plan_for(conn, closing, set())
    _r, close, deny, why = plan[0]
    assert close is True and deny is True and why == ""


def test_audio_on_disk_finds_a_master_with_no_row(tmp_path, monkeypatch):
    if not __import__("shutil").which("ffmpeg"):
        pytest.skip("ffmpeg needed")
    import subprocess

    from musaeus.hasher import audio_hash

    script = _close_script(tmp_path, monkeypatch)
    master = script.CFG.alac_archive / "A" / "song.m4a"
    master.parent.mkdir(parents=True)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:d=1",
         "-c:a", "alac", str(master)],
        check=True,
        capture_output=True,
    )  # fmt: skip
    h = audio_hash(master, strict=True)
    assert h in script.audio_on_disk()
