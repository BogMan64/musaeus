"""`musaeus start`: preflight, input folder, editions, summary, one confirm.

The three actions are injected, so these tests need no vault, no preflight and
no pipeline: they pin what is asked, what is remembered, and what is refused
before anything is written.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from musaeus import start
from musaeus.setup import wizard


@pytest.fixture(autouse=True)
def _restore_environ():
    """remember() writes os.environ directly; monkeypatch does not track that."""
    before = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(before)


@pytest.fixture()
def settings_file(tmp_path, monkeypatch):
    path = tmp_path / "settings.env"
    monkeypatch.setattr(wizard, "_SETTINGS_FILE", path)
    return path


def _feed(monkeypatch, answers):
    it = iter(answers)
    monkeypatch.setattr("builtins.input", lambda *a, **k: next(it))


def _cfg(tmp_path):
    inbox = tmp_path / "INBOX"
    inbox.mkdir()
    return SimpleNamespace(inbox=inbox, vault_root=tmp_path / "vault")


def _start(cfg, *, preflight=(0, []), run=0, build=0, calls=None):
    calls = calls if calls is not None else []

    def build_edition(name: str) -> int:
        calls.append(f"build:{name}")
        return int(build.get(name, 0)) if isinstance(build, dict) else (build or 0)

    return start.run_start(
        cfg=cfg,
        preflight=lambda: preflight,
        run_pipeline=lambda: calls.append("run") or run,
        build_edition=build_edition,
    )


def test_archival_only_runs_the_pipeline_and_remembers(
    tmp_path, settings_file, monkeypatch, capsys
):
    cfg = _cfg(tmp_path)
    (cfg.inbox / "song.flac").write_text("x", encoding="utf-8")
    settings_file.write_text("MUSAEUS_VAULT_ROOT=/vault\n", encoding="utf-8")
    _feed(monkeypatch, ["", "", "y"])

    calls = []
    code = _start(cfg, calls=calls)

    assert code == 0
    assert calls == ["run"], "archival-only must not build an edition"
    saved = wizard._load_env(settings_file)
    assert saved[start.EDITIONS_KEY] == "none"
    assert saved[start.SCOPE_KEY] == start.ARCHIVE_ONLY
    assert saved["MUSAEUS_INBOX"] == str(cfg.inbox)
    assert saved["MUSAEUS_VAULT_ROOT"] == "/vault", "unrelated settings were dropped"
    out = capsys.readouterr().out
    assert "1 audio file(s)" in out
    assert "archival only" in out


@pytest.mark.parametrize("choice", ["lossless,car,iphone", "iphone, car, lossless"])
def test_chosen_editions_are_built_in_order(tmp_path, settings_file, monkeypatch, choice):
    cfg = _cfg(tmp_path)
    _feed(monkeypatch, ["", choice, "y"])

    calls = []
    code = _start(cfg, calls=calls)

    assert code == 0
    assert calls == ["run", "build:lossless", "build:car", "build:iphone"]
    saved = wizard._load_env(settings_file)
    assert saved[start.EDITIONS_KEY] == "lossless,car,iphone"
    assert saved[start.SCOPE_KEY] == start.ARCHIVE_AND_LIBRARY


def test_saved_editions_are_the_default(tmp_path, settings_file, monkeypatch):
    cfg = _cfg(tmp_path)
    settings_file.write_text(
        f"MUSAEUS_VAULT_ROOT=/vault\n{start.EDITIONS_KEY}=lossless,car\n", encoding="utf-8"
    )
    _feed(monkeypatch, ["", "", "y"])

    calls = []
    code = _start(cfg, calls=calls)

    assert code == 0
    assert calls == ["run", "build:lossless", "build:car"]


def test_a_failed_edition_build_stops_the_rest(tmp_path, settings_file, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    _feed(monkeypatch, ["", "lossless,car,iphone", "y"])

    calls = []
    code = _start(cfg, build={"car": 4}, calls=calls)

    assert code == 4
    assert calls == ["run", "build:lossless", "build:car"]
    assert "Car edition build stopped" in capsys.readouterr().err


def test_a_blocking_preflight_stops_before_any_question(
    tmp_path, settings_file, monkeypatch, capsys
):
    cfg = _cfg(tmp_path)
    _feed(monkeypatch, [])  # any input() here would raise StopIteration

    calls = []
    code = _start(cfg, preflight=(0, ["inbox: not writable (read-only)"]), calls=calls)

    assert code == 1
    assert calls == []
    assert not settings_file.exists(), "a stopped start wrote settings"
    err = capsys.readouterr().err
    assert "inbox: not writable" in err
    assert "No music file was touched" in err


def test_a_failed_preflight_run_stops_too(tmp_path, settings_file, monkeypatch):
    cfg = _cfg(tmp_path)
    _feed(monkeypatch, [])

    calls = []
    code = _start(cfg, preflight=(75, []), calls=calls)

    assert code == 75
    assert calls == []


def test_cancel_at_the_confirm_runs_nothing_and_saves_nothing(tmp_path, settings_file, monkeypatch):
    cfg = _cfg(tmp_path)
    _feed(monkeypatch, ["", "", "n"])

    calls = []
    code = _start(cfg, calls=calls)

    assert code == 1
    assert calls == []
    assert not settings_file.exists()


def test_a_new_inbox_is_created_and_saved(tmp_path, settings_file, monkeypatch):
    cfg = _cfg(tmp_path)
    new = tmp_path / "NEW-INBOX"
    _feed(monkeypatch, [str(new), "y", "", "y"])

    calls = []
    code = _start(cfg, calls=calls)

    assert code == 0
    assert new.is_dir()
    assert wizard._load_env(settings_file)["MUSAEUS_INBOX"] == str(new.resolve())
    assert calls == ["run"]


def test_a_cancelled_start_does_not_create_a_new_inbox(tmp_path, settings_file, monkeypatch):
    cfg = _cfg(tmp_path)
    new = tmp_path / "NEW-INBOX"
    _feed(monkeypatch, [str(new), "y", "", "n"])

    calls = []
    code = _start(cfg, calls=calls)

    assert code == 1
    assert calls == []
    assert not new.exists(), "a cancelled start created the inbox"
    assert not settings_file.exists()


def test_a_new_inbox_that_is_refused_runs_nothing(tmp_path, settings_file, monkeypatch):
    cfg = _cfg(tmp_path)
    new = tmp_path / "NEW-INBOX"
    _feed(monkeypatch, [str(new), "n"])

    calls = []
    code = _start(cfg, calls=calls)

    assert code == 1
    assert calls == []
    assert not new.exists()
    assert not settings_file.exists()


def test_an_unknown_answer_asks_again(tmp_path, settings_file, monkeypatch):
    cfg = _cfg(tmp_path)
    _feed(monkeypatch, ["", "9", "lossless,car", "y"])

    calls = []
    code = _start(cfg, calls=calls)

    assert code == 0
    assert calls == ["run", "build:lossless", "build:car"]


def test_a_pipeline_failure_skips_the_edition_build(tmp_path, settings_file, monkeypatch):
    cfg = _cfg(tmp_path)
    _feed(monkeypatch, ["", "lossless,iphone", "y"])

    calls = []
    code = _start(cfg, run=3, calls=calls)

    assert code == 3
    assert calls == ["run"], "an edition was built after a failed pipeline"


@pytest.mark.parametrize("saved", [None, "", "library", "ARCHIVE+library"])
def test_an_unusable_scope_falls_back_to_archival_only(settings_file, saved):
    if saved is not None:
        settings_file.write_text(f"{start.SCOPE_KEY}={saved}\n", encoding="utf-8")
    expected = start.ARCHIVE_AND_LIBRARY if saved == "archive+library" else start.ARCHIVE_ONLY
    assert start.read_scope() == expected


@pytest.mark.parametrize(
    "saved, expected",
    [
        (None, ()),
        ("", ()),
        ("none", ()),
        ("lossless", ("lossless",)),
        ("car,iphone", ("car", "iphone")),
        ("iphone, lossless", ("lossless", "iphone")),
        ("bogus", ()),
    ],
)
def test_read_editions_parses_the_saved_list(settings_file, saved, expected):
    if saved is not None:
        settings_file.write_text(f"{start.EDITIONS_KEY}={saved}\n", encoding="utf-8")
    assert start.read_editions() == expected


def test_an_old_scope_still_chooses_the_lossless_edition(settings_file):
    settings_file.write_text(f"{start.SCOPE_KEY}={start.ARCHIVE_AND_LIBRARY}\n", encoding="utf-8")
    assert start.read_editions() == ("lossless",)


def test_the_parser_has_a_start_command():
    from musaeus import cli

    assert cli._build_parser().parse_args(["start"]).command == "start"


def test_start_refuses_without_a_terminal(monkeypatch, capsys):
    from musaeus import cli

    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    assert cli._cmd_start() == 2
    assert "needs a terminal" in capsys.readouterr().err


def test_the_pipeline_preflight_does_not_ask_the_start_questions_again(monkeypatch):
    from musaeus.stages import preflight as pf

    stage = pf.PreflightStage()
    asked: list[str] = []
    monkeypatch.setattr(stage, "_run_checks", lambda ctx, dry_run: ([], [], []))
    monkeypatch.setattr(stage, "_offer_installs", lambda ok, warn, fail: asked.append("installs"))
    monkeypatch.setattr(stage, "_offer_api_keys", lambda ok: asked.append("keys"))
    monkeypatch.setattr(pf.sys.stdin, "isatty", lambda: True)
    ctx = SimpleNamespace(dry_run=False, record_stage=lambda result: None)

    stage._report(ctx, dry_run=False)
    assert asked == ["installs", "keys"], "a plain run must still ask"

    asked.clear()
    monkeypatch.setenv("MUSAEUS_START", "1")
    stage._report(ctx, dry_run=False)
    assert asked == [], "the pipeline asked the questions start already asked"


def test_remember_refreshes_the_cached_config(tmp_path, settings_file, monkeypatch):
    """The pipeline reads get_config(); it must see the saved inbox (CodeRabbit, #369)."""
    from musaeus import config

    monkeypatch.setattr(config, "_cached_config", None)
    old = str(tmp_path / "old")
    new = str(tmp_path / "new")
    monkeypatch.setenv("MUSAEUS_VAULT_ROOT", old)
    assert str(config.get_config().vault_root) == old

    start.remember({"MUSAEUS_VAULT_ROOT": new})

    assert str(config.get_config().vault_root) == new


@pytest.mark.parametrize("name", ["lossless", "car", "iphone"])
def test_the_edition_build_runs_as_its_own_command(monkeypatch, name):
    """In-process, the build's re-exec would replay `musaeus start` (CodeRabbit, #369)."""
    import subprocess
    import sys

    from musaeus import cli

    seen = []

    def fake_run(argv, **kwargs):
        seen.append(argv)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert cli._start_build_edition(name) == 0
    assert seen == [[sys.executable, "-m", "musaeus.cli", "edition-build", name]]
