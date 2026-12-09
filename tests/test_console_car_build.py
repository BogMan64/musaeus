"""The console's Car build (Grey, 2026-12-09).

The Car edition was preview-only: the menu counted tracks and told you to run
`musaeus edition-build car` yourself. Grey replaced that with options --
"pants and suspenders" -- because the ledger keeps every song's loudnorm
measurement, so only the first run costs the full ~44 hours. The screen now
shows the build's own plan and hours, offers a whole build or the first N,
and starts nothing without the literal word CAR.

Asserted against the subprocess call itself, not printed text: a screen that
prints "built" and runs nothing would pass a text assertion.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from musaeus import edition_build
from musaeus.config import MusicConfig
from musaeus.console import Console
from musaeus.db import open_db, upsert_archive


@pytest.fixture
def cfg(tmp_path: Path) -> MusicConfig:
    c = MusicConfig(
        vault_root=tmp_path,
        inbox=tmp_path / "INBOX",
        staging=tmp_path / "STAGING",
        quarantine=tmp_path / "QUARANTINE",
        runs_root=tmp_path / "RUNS",
        meta_dir=tmp_path / "MetaData",
        alac_library=tmp_path / "Libraries" / "ALAC_Library",
        db_path=tmp_path / "musaeus.db",
    )
    c.ensure_dirs()
    conn = open_db(c.db_path)
    for i in range(4):
        master = c.alac_archive / "Rock" / "A" / "Al" / f"A - T{i}.m4a"
        master.parent.mkdir(parents=True, exist_ok=True)
        master.write_bytes(b"x")
        upsert_archive(
            conn,
            {
                "file_path": str(master),
                "status": "CATALOGUED",
                "artist": "A",
                "album": "Al",
                "title": f"T{i}",
                "genre": "Rock",
                "audio_hash": f"h{i}",
                "codec": "alac",
                "duration": 240.0,
                "size_bytes": 30_000_000,
            },
        )
    conn.commit()
    conn.close()
    return c


def _files(cfg: MusicConfig) -> list[str]:
    # SQLite's -wal/-shm appear when a catalogue is merely opened.
    return sorted(
        str(p) for p in Path(cfg.vault_root).rglob("*") if not str(p).endswith(("-wal", "-shm"))
    )


def _run(
    cfg: MusicConfig,
    monkeypatch,
    answers: list[str],
    *,
    running: list[int] | None = None,
    free: int | None = None,
):
    """Drive menu 6 -> Car with *answers*; return (commands launched, files same)."""
    con = Console()
    con._config = cfg
    responses = iter(answers)
    monkeypatch.setattr("builtins.input", lambda *a, **k: next(responses))
    monkeypatch.setattr(edition_build, "pipeline_pids", lambda: running or [])
    if free is not None:
        monkeypatch.setattr(edition_build, "free_bytes", lambda path: free)

    launched: list[list[str]] = []

    def _fake_run(cmd, *a, **k):
        launched.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", _fake_run)
    before = _files(cfg)
    con._edition_menu()
    return launched, before == _files(cfg)


def test_the_car_screen_shows_the_build_plan(cfg, monkeypatch, capsys) -> None:
    launched, untouched = _run(cfg, monkeypatch, ["2", "3"])  # Car, then Back
    out = capsys.readouterr().out
    assert "To bake" in out, out
    assert "Measurements kept" in out, out
    assert launched == []
    assert untouched, "showing the plan must not create or remove anything"


@pytest.mark.parametrize("word", ["", "yes", "BUILD", "build", "no", "car"])
def test_a_word_other_than_car_starts_nothing(cfg, monkeypatch, capsys, word) -> None:
    launched, untouched = _run(cfg, monkeypatch, ["2", "1", word])
    # The plan must have been shown first: without that, "nothing started"
    # would also be true of a screen that offers no build at all.
    assert "To bake" in capsys.readouterr().out
    assert launched == [], f"{word!r} must not start a build"
    assert untouched


def test_typing_car_runs_the_car_builder(cfg, monkeypatch) -> None:
    launched, _ = _run(cfg, monkeypatch, ["2", "1", "CAR"])
    assert len(launched) == 1
    assert launched[0][-3:] == ["musaeus.cli", "edition-build", "car"]
    assert "--limit" not in launched[0]
    assert "--execute" not in launched[0]


def test_the_limited_build_passes_only_a_limit(cfg, monkeypatch) -> None:
    launched, _ = _run(cfg, monkeypatch, ["2", "2", "2", "CAR"])
    assert len(launched) == 1
    cmd = launched[0]
    assert "--limit" in cmd
    assert cmd[cmd.index("--limit") + 1] == "2"
    assert "--budget-gb" not in cmd
    assert "--execute" not in cmd


def test_a_limit_that_covers_everything_is_the_whole_build(cfg, monkeypatch) -> None:
    launched, _ = _run(cfg, monkeypatch, ["2", "2", "99", "CAR"])
    assert len(launched) == 1
    assert "--limit" not in launched[0]


def test_a_bad_limit_is_refused_not_guessed(cfg, monkeypatch, capsys) -> None:
    launched, untouched = _run(cfg, monkeypatch, ["2", "2", "loads"])
    assert launched == []
    assert untouched
    assert "Not a number" in capsys.readouterr().out


def test_a_limit_of_zero_is_refused(cfg, monkeypatch, capsys) -> None:
    launched, _ = _run(cfg, monkeypatch, ["2", "2", "0"])
    assert launched == []
    assert "at least 1" in capsys.readouterr().out


def test_no_build_is_offered_while_a_pipeline_run_is_going(cfg, monkeypatch, capsys) -> None:
    launched, _ = _run(cfg, monkeypatch, ["2"], running=[4242])
    assert launched == []
    assert "is running" in capsys.readouterr().out


def test_no_build_when_free_space_is_short(cfg, monkeypatch, capsys) -> None:
    # 4 masters of 30 MB: about 120 MB needed, so 1 MB is not enough.
    # The check runs on the choice, not before it, so a smaller limit can
    # still fit: ask for the whole build first.
    launched, _ = _run(cfg, monkeypatch, ["2", "1"], free=1_000_000)
    assert launched == []
    assert "free space" in capsys.readouterr().out
