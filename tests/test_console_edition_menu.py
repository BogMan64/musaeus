"""The console's "Build an Edition" entry.

The selection layer existed only as a CLI flag combination. That is fine
while someone is here to remember the syntax, and useless later -- the
console is how this pipeline is actually driven, and an edition you cannot
reach from it is an edition that does not get built.

Selection. It reports what WOULD be built and what it would cost, because
the expensive half is the encode. Car and iPhone also offer the build from
here; Car asks for the word CAR (Grey, 2026-12-09).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from musaeus.config import MusicConfig
from musaeus.console import Console
from musaeus.db import open_db, upsert_archive
from musaeus.editions import EDITIONS


@pytest.fixture
def cfg(tmp_path: Path) -> MusicConfig:
    return MusicConfig(
        vault_root=tmp_path,
        inbox=tmp_path / "INBOX",
        staging=tmp_path / "STAGING",
        quarantine=tmp_path / "QUARANTINE",
        runs_root=tmp_path / "RUNS",
        meta_dir=tmp_path / "MetaData",
        alac_library=tmp_path / "ALAC-Library",
        db_path=tmp_path / "musaeus.db",
    )


def _console(cfg: MusicConfig) -> Console:
    con = Console()
    con._config = cfg
    return con


def _seed(cfg: MusicConfig) -> None:
    cfg.ensure_dirs()
    conn = open_db(cfg.db_path)
    for i in range(6):
        # Real files under the masters: the iPhone preview is the build's
        # own selection, which counts only masters that are there.
        master = cfg.alac_archive / "Rock" / "A" / "Al" / f"A - T{i}.m4a"
        master.parent.mkdir(parents=True, exist_ok=True)
        master.write_bytes(b"x")
        upsert_archive(
            conn,
            {
                "file_path": str(master),
                "audio_hash": f"h{i}",
                "codec": "alac",
                "status": "CATALOGUED",
                "artist": "A",
                "album": "Al",
                "title": f"T{i}",
                "genre": "Rock",
                "duration": 240.0,
                "size_bytes": 40_000_000,
            },
        )
    conn.commit()
    conn.close()


class TestEditionMenu:
    @pytest.mark.parametrize("idx,name", [(0, "lossless"), (1, "car"), (2, "iphone")])
    def test_each_edition_is_reachable_and_writes_nothing(
        self, cfg, monkeypatch, capsys, idx, name
    ) -> None:
        _seed(cfg)
        con = _console(cfg)
        # iphone additionally prompts for a budget (blank is valid) and then
        # offers to build; car likewise offers a build and then asks for the
        # word CAR. Declining both is what keeps this a preview, so the third
        # answer is deliberately not BUILD and not CAR.
        #
        # idx is the 0-based position _edition_menu indexes EDITIONS by; the
        # menu DISPLAYS it as idx + 1 and converts back. Tests drive the
        # console the way a person does, so they type the displayed number.
        responses = iter([str(idx + 1), "", "no"])
        monkeypatch.setattr("builtins.input", lambda *a, **k: next(responses))

        before = sorted(p.name for p in Path(cfg.vault_root).rglob("*") if p.is_file())
        con._edition_menu()
        after = sorted(p.name for p in Path(cfg.vault_root).rglob("*") if p.is_file())

        out = capsys.readouterr().out
        assert name in out.lower() or EDITIONS[name].codec.upper() in out
        # Lossless and Car preview their build plan; iPhone its selection.
        # Car's summary counts what the car build can make (cloud review of
        # #53), so the plan is what proves the screen is the same one.
        expected = {
            "lossless": "Nothing has been baked or written yet",
            "car": "Car edition — what a build would do",
            "iphone": "Selection only",
        }[name]
        assert expected in out
        assert before == after, "a preview must not create or remove files"

    def test_back_does_nothing(self, cfg, monkeypatch, capsys) -> None:
        _seed(cfg)
        con = _console(cfg)
        # "Back" is the 4th label, displayed as 4.
        monkeypatch.setattr("builtins.input", lambda *a, **k: "4")
        con._edition_menu()
        assert "Selection only" not in capsys.readouterr().out

    def test_iphone_budget_is_applied(self, cfg, monkeypatch, capsys) -> None:
        """The one edition where a budget is not optional -- 81.7 GB of
        library does not go into a 30 GB phone."""
        _seed(cfg)
        con = _console(cfg)
        responses = iter(["3", "0.02", "no"])  # menu 3 = iphone; 20 MB fits some, not all
        monkeypatch.setattr("builtins.input", lambda *a, **k: next(responses))
        con._edition_menu()
        out = capsys.readouterr().out
        assert "do not fit" in out

    def test_a_bad_budget_is_refused_not_guessed(self, cfg, monkeypatch, capsys) -> None:
        _seed(cfg)
        con = _console(cfg)
        responses = iter(["3", "loads"])  # menu 3 = iphone
        monkeypatch.setattr("builtins.input", lambda *a, **k: next(responses))
        con._edition_menu()
        out = capsys.readouterr().out
        assert "Not a number" in out
        assert "Selection only" not in out, "must not proceed on an unparseable budget"


def test_the_car_screen_counts_what_the_car_build_would_make(cfg, monkeypatch, capsys):
    # Cloud review of #53: the console's Car screen counted every catalogued
    # row, pointing at `musaeus edition-build car`, whose plan made fewer.
    _seed(cfg)
    conn = open_db(cfg.db_path)
    upsert_archive(
        conn,
        {"file_path": str(cfg.alac_archive / "Rock" / "A" / "Al" / "A - Gone.m4a"),
         "audio_hash": "hgone", "codec": "alac", "status": "CATALOGUED", "artist": "A",
         "album": "Al", "title": "Gone", "genre": "Rock", "duration": 240.0,
         "size_bytes": 40_000_000},
    )  # fmt: skip
    conn.commit()
    conn.close()
    con = Console()
    con._config = cfg
    answers = iter(["2", "3"])  # Car, then Back
    monkeypatch.setattr("builtins.input", lambda *a, **k: next(answers))
    con._edition_menu()
    out = capsys.readouterr().out
    assert "car: 6 track(s)" in out, out
