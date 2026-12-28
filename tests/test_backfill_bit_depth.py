"""`musaeus backfill-bit-depth`: fill archive.bit_depth for old rows.

Dry run by default (reads only), `--apply` writes the probed values. Only
lossless CATALOGUED rows with no bit depth are probed; lossy rows are never
Hi-Res, so their bit depth cannot change the Non_HiRes playlist.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

from musaeus import cli
from musaeus.backfill_bit_depth import backfill_bit_depth, rows_missing_bit_depth
from musaeus.db import open_db, open_existing_db

from .disposable_vault import make_disposable_vault


def _add(conn, *, path: Path, codec="alac", rate=44100, depth=None, status="CATALOGUED"):
    conn.execute(
        "INSERT INTO archive (file_path, filename, artist, title, codec, sample_rate, "
        "bit_depth, status) VALUES (?,?,?,?,?,?,?,?)",
        (str(path), path.name, "Artist", path.stem, codec, rate, depth, status),
    )


def _rows(tmp_path):
    dv = make_disposable_vault(tmp_path)
    conn = open_db(dv.cfg.db_path)
    old = tmp_path / "old.m4a"
    old.write_bytes(b"audio")
    _add(conn, path=old)  # lossless, no bit depth
    _add(conn, path=tmp_path / "has.m4a", depth=24)  # already filled
    _add(conn, path=tmp_path / "lossy.m4a", codec="aac")  # lossy is skipped
    _add(conn, path=tmp_path / "pending.m4a", status="HASHED")  # not catalogued
    conn.commit()
    return dv, conn, old


class TestRowsMissingBitDepth:
    def test_only_lossless_catalogued_rows_without_a_depth(self, tmp_path):
        dv, conn, old = _rows(tmp_path)
        rows = rows_missing_bit_depth(conn)
        conn.close()
        assert [r["file_path"] for r in rows] == [str(old)]

    def test_an_old_catalogue_without_the_column_lists_every_lossless_row(self, tmp_path):
        dv = make_disposable_vault(tmp_path)
        conn = open_db(dv.cfg.db_path)
        _add(conn, path=tmp_path / "a.m4a")
        _add(conn, path=tmp_path / "b.m4a", codec="flac")
        _add(conn, path=tmp_path / "c.mp3", codec="mp3")
        conn.commit()
        conn.close()
        raw = sqlite3.connect(dv.cfg.db_path)
        raw.execute("ALTER TABLE archive DROP COLUMN bit_depth")
        raw.commit()
        raw.close()
        ro = open_existing_db(dv.cfg.db_path)
        rows = rows_missing_bit_depth(ro)
        ro.close()
        assert [Path(r["file_path"]).name for r in rows] == ["a.m4a", "b.m4a"]


class TestBackfill:
    def test_dry_run_probes_and_writes_nothing(self, tmp_path):
        dv, conn, old = _rows(tmp_path)
        seen: list[Path] = []

        def probe(path: Path) -> int:
            seen.append(path)
            return 24

        summary = backfill_bit_depth(conn, apply=False, probe=probe)
        got = conn.execute(
            "SELECT bit_depth FROM archive WHERE file_path=?", (str(old),)
        ).fetchone()
        conn.close()
        assert summary == {"rows": 1, "filled": 1, "missing": 0, "errors": 0}
        assert seen == [old]
        assert got[0] is None, "dry run wrote to the archive"

    def test_apply_writes_the_value_and_a_second_run_finds_nothing(self, tmp_path):
        dv, conn, old = _rows(tmp_path)
        summary = backfill_bit_depth(conn, apply=True, probe=lambda path: 24)
        got = conn.execute(
            "SELECT bit_depth FROM archive WHERE file_path=?", (str(old),)
        ).fetchone()
        again = backfill_bit_depth(conn, apply=True, probe=lambda path: 24)
        conn.close()
        assert summary["filled"] == 1
        assert got[0] == 24
        assert again == {"rows": 0, "filled": 0, "missing": 0, "errors": 0}

    def test_missing_file_and_empty_probe_are_counted_not_written(self, tmp_path):
        dv = make_disposable_vault(tmp_path)
        conn = open_db(dv.cfg.db_path)
        present = tmp_path / "present.m4a"
        present.write_bytes(b"audio")
        _add(conn, path=tmp_path / "gone.m4a")
        _add(conn, path=present)
        conn.commit()
        summary = backfill_bit_depth(conn, apply=True, probe=lambda path: None)
        conn.close()
        assert summary == {"rows": 2, "filled": 0, "missing": 1, "errors": 1}


class TestCommand:
    def _cfg(self, tmp_path, monkeypatch):
        dv = make_disposable_vault(tmp_path)
        conn = open_db(dv.cfg.db_path)
        track = tmp_path / "old.m4a"
        track.write_bytes(b"audio")
        _add(conn, path=track)
        conn.commit()
        conn.close()
        monkeypatch.setattr(cli, "get_config", lambda: dv.cfg)
        monkeypatch.setattr("musaeus.backfill_bit_depth.probe_bit_depth", lambda path: 24)
        return dv, track

    def test_dry_run_reports_and_leaves_the_archive_alone(self, tmp_path, monkeypatch, capsys):
        dv, track = self._cfg(tmp_path, monkeypatch)
        before = dv.cfg.db_path.read_bytes()

        code = cli._cmd_backfill_bit_depth(SimpleNamespace(apply=False))

        out = capsys.readouterr().out
        assert code == 0
        assert "dry run" in out and "Would fill: 1" in out
        assert "backfill-bit-depth --apply" in out
        assert dv.cfg.db_path.read_bytes() == before
        conn = open_existing_db(dv.cfg.db_path)
        got = conn.execute(
            "SELECT bit_depth FROM archive WHERE file_path=?", (str(track),)
        ).fetchone()
        conn.close()
        assert got[0] is None

    def test_apply_writes_and_reports(self, tmp_path, monkeypatch, capsys):
        dv, track = self._cfg(tmp_path, monkeypatch)

        code = cli._cmd_backfill_bit_depth(SimpleNamespace(apply=True))

        out = capsys.readouterr().out
        assert code == 0
        assert "apply" in out and "Filled: 1" in out and "Archive updated." in out
        conn = open_existing_db(dv.cfg.db_path)
        got = conn.execute(
            "SELECT bit_depth FROM archive WHERE file_path=?", (str(track),)
        ).fetchone()
        conn.close()
        assert got[0] == 24

    def test_apply_refuses_a_missing_catalogue_and_creates_nothing(
        self, tmp_path, monkeypatch, capsys
    ):
        from musaeus.config import MusicConfig

        root = tmp_path / "unmounted"
        cfg = MusicConfig(
            vault_root=root,
            inbox=root / "INBOX",
            staging=root / "STAGING",
            quarantine=root / "QUARANTINE",
            runs_root=root / "RUNS",
            meta_dir=root / "MetaData",
            alac_library=root / "ALAC-Library",
            db_path=root / "musaeus.db",
        )
        monkeypatch.setattr(cli, "get_config", lambda: cfg)

        code = cli._cmd_backfill_bit_depth(SimpleNamespace(apply=True))

        assert code == 2
        assert not root.exists()
        assert "no catalogue at" in capsys.readouterr().err

    def test_the_parser_has_the_command_and_apply_flag(self):
        args = cli._build_parser().parse_args(["backfill-bit-depth"])
        assert args.apply is False
        args = cli._build_parser().parse_args(["backfill-bit-depth", "--apply"])
        assert args.apply is True
