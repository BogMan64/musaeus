"""Read commands never create the vault or its catalogue (audit M3, M4).

`status` and the other read commands used `open_db()`, which creates the
folder, the database and its schema. On a drive that was not mounted they
therefore made an empty vault and hid the real problem. Config values also
had to be absolute: a relative `MUSAEUS_VAULT_ROOT` split the vault and its
masters lock between two places, and a quoted blank made the working
directory the vault.

Every test here fails on 5070166: read commands exit 0 and create the vault,
and relative or blank config paths are accepted.
"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

import musaeus.cli as cli
from musaeus.config import MusicConfig, _expand
from musaeus.db import open_db


def _config_at(root):
    return MusicConfig(
        vault_root=root,
        inbox=root / "INBOX",
        staging=root / "STAGING",
        quarantine=root / "QUARANTINE",
        runs_root=root / "RUNS",
        meta_dir=root / "MetaData",
        alac_library=root / "ALAC-Library",
        db_path=root / "musaeus.db",
    )


# ── M3: configured paths are absolute and not blank ─────────────────────────


def test_a_relative_path_is_refused():
    with pytest.raises(ValueError, match="absolute"):
        _expand("relative-vault")


def test_a_blank_path_is_refused():
    with pytest.raises(ValueError, match="blank"):
        _expand("   ")


def test_relative_and_blank_environment_values_are_refused(monkeypatch, tmp_path):
    monkeypatch.setenv("MUSAEUS_VAULT_ROOT", "relative-vault")
    with pytest.raises(ValueError, match="MUSAEUS_VAULT_ROOT"):
        MusicConfig.from_env()

    monkeypatch.setenv("MUSAEUS_VAULT_ROOT", "   ")
    with pytest.raises(ValueError, match="MUSAEUS_VAULT_ROOT"):
        MusicConfig.from_env()

    monkeypatch.setenv("MUSAEUS_VAULT_ROOT", str(tmp_path))
    monkeypatch.setenv("MUSAEUS_DB_PATH", "relative.db")
    with pytest.raises(ValueError, match="MUSAEUS_DB_PATH"):
        MusicConfig.from_env()

    monkeypatch.delenv("MUSAEUS_DB_PATH")
    monkeypatch.setenv("MUSAEUS_INBOX", "  ")
    with pytest.raises(ValueError, match="MUSAEUS_INBOX"):
        MusicConfig.from_env()


def test_an_absolute_path_is_still_expanded(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("MUSAEUS_VAULT_ROOT", "~/vault")
    assert MusicConfig.from_env().vault_root == (tmp_path / "vault").resolve()


# ── M4: the six read commands create nothing and name the missing path ──────


_COMMANDS = {
    "status": lambda: cli._cmd_status(),
    "runs": lambda: cli._cmd_runs(),
    "health-report": lambda: cli._cmd_health_report(),
    "cover-ocr": lambda: cli._cmd_cover_ocr(
        SimpleNamespace(json=False, limit=0, ids=None, min_score=0.5)
    ),
    "upgrade-check": lambda: cli._cmd_upgrade_check(),
    "spec-scout": lambda: cli._cmd_spec_scout(),
    "report": lambda: cli._cmd_report(SimpleNamespace(json=False, wide=False)),
    "backfill-bit-depth": lambda: cli._cmd_backfill_bit_depth(SimpleNamespace(apply=False)),
}


@pytest.mark.parametrize("command", sorted(_COMMANDS))
def test_a_read_command_refuses_a_missing_vault_and_creates_nothing(
    tmp_path, monkeypatch, capsys, command
):
    cfg = _config_at(tmp_path / "unmounted-drive")
    monkeypatch.setattr(cli, "get_config", lambda: cfg)

    code = _COMMANDS[command]()

    assert code == 2, f"{command} treated a missing vault as success"
    assert not cfg.vault_root.exists(), f"{command} created the vault"
    err = capsys.readouterr().err
    assert "the vault root does not exist" in err
    assert str(cfg.vault_root) in err
    assert "Nothing was created" in err


@pytest.mark.parametrize("command", sorted(_COMMANDS))
def test_a_read_command_refuses_a_missing_catalogue_without_creating_it(
    tmp_path, monkeypatch, capsys, command
):
    root = tmp_path / "vault"
    root.mkdir()
    cfg = _config_at(root)
    monkeypatch.setattr(cli, "get_config", lambda: cfg)

    code = _COMMANDS[command]()

    assert code == 2, f"{command} treated a missing catalogue as success"
    assert not cfg.db_path.exists(), f"{command} created the catalogue"
    assert list(root.iterdir()) == [], f"{command} wrote inside the vault"
    err = capsys.readouterr().err
    assert "no catalogue at" in err
    assert str(cfg.db_path) in err


def test_status_still_works_on_an_existing_catalogue_and_writes_nothing(
    tmp_path, monkeypatch, capsys
):
    root = tmp_path / "vault"
    cfg = _config_at(root)
    cfg.ensure_dirs()
    open_db(cfg.db_path).close()
    # A read-only connection to a WAL database may create -shm/-wal beside it;
    # that is SQLite's lock file, not a new folder or catalogue. Nothing else
    # in the vault may appear.
    before = sorted(p.relative_to(root) for p in root.rglob("*") if p.is_dir())
    db_bytes = cfg.db_path.read_bytes()
    monkeypatch.setattr(cli, "get_config", lambda: cfg)

    assert cli._cmd_status() == 0

    after = sorted(p.relative_to(root) for p in root.rglob("*") if p.is_dir())
    assert after == before, "status created a folder in the vault"
    assert cfg.db_path.read_bytes() == db_bytes, "status changed the catalogue"
    assert "Total       : 0" in capsys.readouterr().out


def test_the_read_only_connection_cannot_write(tmp_path):
    from musaeus.db import open_existing_db

    path = tmp_path / "musaeus.db"
    open_db(path).close()
    conn = open_existing_db(path)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO archive (file_path) VALUES ('/x')")
    finally:
        conn.close()

    # And opening a database that is not there creates nothing.
    missing = tmp_path / "nowhere" / "musaeus.db"
    with pytest.raises(FileNotFoundError):
        open_existing_db(missing)
    assert not missing.parent.exists()
