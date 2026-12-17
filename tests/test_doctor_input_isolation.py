"""One unreadable input must not erase the whole doctor report (audit M5).

A junk hash-index ledger, edition ledger or unreadable catalogue used to raise
out of `diagnose`, so `musaeus doctor` printed a traceback and nothing at all
and lost nearly every check. Each input now becomes a WARN naming it and the
independent checks still run.
"""

from __future__ import annotations

from musaeus import doctor
from musaeus.config import MusicConfig
from musaeus.db import open_db


def _config_at(root):
    return MusicConfig(
        vault_root=root,
        inbox=root / "INBOX",
        staging=root / "STAGING",
        quarantine=root / "QUARANTINE",
        runs_root=root / "RUNS",
        meta_dir=root / "MetaData",
        alac_library=root / "Libraries" / "ALAC_Library",
        db_path=root / "musaeus.db",
    )


def _finding(rep, check):
    for f in rep.findings:
        if f.check == check:
            return f
    raise AssertionError(f"no finding named {check!r}: {[f.check for f in rep.findings]}")


def test_a_missing_catalogue_is_a_warning_not_a_traceback(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    cfg = _config_at(root)

    rep = doctor.diagnose(cfg)

    warn = _finding(rep, "catalogue")
    assert warn.level == "warn"
    assert str(cfg.db_path) in warn.detail
    assert not cfg.db_path.exists(), "doctor created the catalogue"
    # The checks that do not need the catalogue still ran and are printed.
    assert any(f.check == "external tools" for f in rep.findings)
    assert rep.render().strip()


def test_a_corrupt_catalogue_is_a_warning_not_a_traceback(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    cfg = _config_at(root)
    cfg.db_path.write_bytes(b"this is not a sqlite database")

    rep = doctor.diagnose(cfg)

    warn = _finding(rep, "catalogue")
    assert warn.level == "warn"
    assert str(cfg.db_path) in warn.detail
    assert rep.render().strip()


def test_a_corrupt_hash_ledger_keeps_the_other_checks(tmp_path):
    root = tmp_path / "vault"
    cfg = _config_at(root)
    cfg.ensure_dirs()
    open_db(cfg.db_path).close()
    cfg.hash_index_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.hash_index_path.write_bytes(b"junk that is not sqlite")

    rep = doctor.diagnose(cfg)

    warn = _finding(rep, "hash ledger")
    assert warn.level == "warn"
    assert str(cfg.hash_index_path) in warn.detail
    # Checks after the ledger still produced findings.
    assert any(f.check == "genre coverage" for f in rep.findings)
    assert any(f.check == "rows with a missing file" for f in rep.findings)
    assert any(f.check == "external tools" for f in rep.findings)


def test_a_corrupt_edition_ledger_is_a_warning_not_a_traceback(tmp_path):
    root = tmp_path / "vault"
    cfg = _config_at(root)
    cfg.ensure_dirs()
    open_db(cfg.db_path).close()
    ledger = cfg.db_history_dir / "editions.db"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_bytes(b"junk that is not sqlite")

    rep = doctor.diagnose(cfg)

    warn = _finding(rep, "edition ledger")
    assert warn.level == "warn"
    assert any(f.check == "genre coverage" for f in rep.findings)
    assert any(f.check == "external tools" for f in rep.findings)


def test_one_crashing_check_does_not_hide_the_checks_after_it(tmp_path, monkeypatch):
    root = tmp_path / "vault"
    cfg = _config_at(root)
    cfg.ensure_dirs()
    open_db(cfg.db_path).close()

    def boom(cfg, rep):
        raise RuntimeError("canon file is nonsense")

    monkeypatch.setattr(doctor, "_authority_disagreements", boom)
    rep = doctor.diagnose(cfg)

    warn = _finding(rep, "authorities agree")
    assert warn.level == "warn"
    assert "canon file is nonsense" in warn.detail
    assert any(f.check == "external tools" for f in rep.findings)
