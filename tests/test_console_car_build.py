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

from musaeus import edition_bake, edition_build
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


def test_a_limited_build_does_not_claim_the_edition_is_built(cfg, monkeypatch, capsys) -> None:
    """The closing line must not call a partial build finished.

    Found in the second-agent review, 2026-12-09: after "the first 2 of 4"
    the old code still ended with "Car edition built."
    """
    launched, _ = _run(cfg, monkeypatch, ["2", "2", "2", "CAR"])
    assert len(launched) == 1
    out = capsys.readouterr().out
    assert "Built the first 2" in out, out
    assert "Car edition built." not in out, out


def test_a_move_only_build_says_what_it_will_do(cfg, monkeypatch, capsys) -> None:
    """A plan with no bakes still moves files; the warning must say so.

    Found in the second-agent review, 2026-12-09: the typed CAR gate was
    confirming a build whose only work was a move, while the line above it
    said "This will encode 0 track(s)."
    """
    from musaeus.edition_build import Master, Plan
    from musaeus.edition_ledger import Copy

    master = Master(
        path=cfg.alac_archive / "old.m4a",
        audio_hash="h1",
        codec="alac",
        lufs=-18.0,
        lufs_tp=-1.0,
        size_bytes=1000,
        mtime_ns=1,
    )
    copy = Copy(
        edition="car",
        master_hash="h1",
        master_path=str(master.path),
        master_mtime_ns=1,
        output_path=str(cfg.car_library / "old.m4a"),
        built_at="2026-12-09 00:00:00",
        achieved_lufs=-14.0,
        mode="linear",
    )
    plan = Plan(kind_name="car", move=[(master, copy, cfg.car_library / "new.m4a")])
    con = Console()
    con._config = cfg
    monkeypatch.setattr("builtins.input", lambda *a, **k: "1")
    monkeypatch.setattr(edition_build, "pipeline_pids", lambda: [])
    con._car_build(plan, None)
    out = capsys.readouterr().out
    assert "Nothing to encode" in out, out
    assert "move 1 file" in out, out
    assert "This will encode 0 track(s)." not in out, out


def test_the_car_plan_reads_the_click_allow_list(cfg) -> None:
    """A copy taken off the click list is planned away, not counted current.

    Found in the second-agent review, 2026-12-09: _car_plan omitted
    click_allowed, so a revoked copy looked up to date and the screen
    offered no build, while the CLI's own plan would remove and re-make it.
    """
    from musaeus.edition_ledger import Copy, ledger_path, open_ledger, record

    conn = open_db(cfg.db_path)
    row = conn.execute(
        "SELECT file_path, audio_hash FROM archive ORDER BY file_path LIMIT 1"
    ).fetchone()
    master = Path(row["file_path"])
    target = edition_build.CAR_KIND.place(cfg.alac_archive, cfg.car_library, master)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"x")  # the copy exists; the plan only needs that
    ledger = open_ledger(ledger_path(cfg))
    try:
        record(
            ledger,
            Copy(
                edition="car",
                master_hash=row["audio_hash"],
                master_path=str(master),
                master_mtime_ns=master.stat().st_mtime_ns,
                output_path=str(target),
                built_at="2026-12-09 00:00:00",
                achieved_lufs=-14.0,
                mode="linear",
                settings=edition_bake.aac_settings(noise=True) + edition_build.CLICK_ALLOWED_MARK,
            ),
        )
    finally:
        ledger.close()

    con = Console()
    con._config = cfg
    try:
        plan, _sel = con._car_plan(conn)
    finally:
        conn.close()
    assert [c.master_hash for c in plan.remove] == [row["audio_hash"]]
    # The other three masters have no copies yet, so they are baked too: the
    # revoked copy must be among them, not counted as already there.
    assert row["audio_hash"] in [m.audio_hash for m, _ in plan.bake]


def test_a_moved_folder_is_offered_as_a_choice(cfg, monkeypatch, capsys) -> None:
    """A folder that looks moved is a choice, not a dead end.

    Found by the 2026-12-10 review: the screen showed a plan and offered a
    build; the child then printed "Was the folder moved?" and exited 1. Grey
    asked the screen for the choice the command line has, so the menu now
    offers --rebuild-missing.
    """
    monkeypatch.setattr(edition_build, "missing_copies", lambda ledger, kind: (60, 60))
    launched, untouched = _run(cfg, monkeypatch, ["2", "3"])  # Car, then Back
    out = capsys.readouterr().out
    assert launched == []
    assert untouched
    assert "Was the folder moved?" in out, out
    assert "--rebuild-missing" in out, out


def test_a_moved_folder_builds_again_with_the_flag(cfg, monkeypatch, capsys) -> None:
    """Choosing the rebuild runs the CLI with --rebuild-missing.

    Asserted against the command, not printed text: a screen that says it
    rebuilds and launches a plain build would still be refused by the child.
    """
    monkeypatch.setattr(edition_build, "missing_copies", lambda ledger, kind: (60, 60))
    launched, _ = _run(cfg, monkeypatch, ["2", "1", "CAR"], free=10**12)
    assert len(launched) == 1
    cmd = launched[0]
    assert cmd[-2:] == ["car", "--rebuild-missing"]
    assert "edition-build" in cmd
    assert "--limit" not in cmd
    out = capsys.readouterr().out
    # CodeRabbit (#372): a limit bakes only the selected prefix, and a copy
    # whose master is gone cannot be made at all.
    assert "remakes the missing copies it selects" in out, out
    assert "every missing copy" not in out, out


def test_a_limited_rebuild_passes_the_flag_and_the_limit(cfg, monkeypatch) -> None:
    """A first-N rebuild carries both switches, as the CLI takes them."""
    monkeypatch.setattr(edition_build, "missing_copies", lambda ledger, kind: (60, 60))
    launched, _ = _run(cfg, monkeypatch, ["2", "2", "2", "CAR"], free=10**12)
    assert len(launched) == 1
    cmd = launched[0]
    assert "--rebuild-missing" in cmd
    assert cmd[cmd.index("--limit") + 1] == "2"


def test_a_folder_that_is_not_moved_builds_without_the_flag(cfg, monkeypatch) -> None:
    """The flag stays off unless the folder looks moved and the rebuild is chosen."""
    launched, _ = _run(cfg, monkeypatch, ["2", "1", "CAR"], free=10**12)
    assert len(launched) == 1
    assert "--rebuild-missing" not in launched[0]


def test_eof_at_the_moved_menu_builds_nothing(cfg, monkeypatch, capsys) -> None:
    """A pipe that ends at the moved menu picks Back, not a rebuild.

    The safety rule is default="2", and no test asserted it (audit,
    2026-12-10). The four inputs are the edition menu, Car, then EOF at the
    rebuild menu: one answer only, so the menu's own input hits EOF.
    """
    monkeypatch.setattr(edition_build, "missing_copies", lambda ledger, kind: (60, 60))
    con = Console()
    con._config = cfg
    answers = iter(["2"])

    def feed(*a, **k):
        try:
            return next(answers)
        except StopIteration:
            raise EOFError from None

    monkeypatch.setattr("builtins.input", feed)
    monkeypatch.setattr(edition_build, "pipeline_pids", lambda: [])
    launched: list[list[str]] = []

    def fake_run(cmd, *a, **k):
        launched.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    con._edition_menu()
    out = capsys.readouterr().out
    assert "--rebuild-missing" in out, out
    assert launched == []


def test_a_moved_folder_with_no_bake_offers_no_rebuild(cfg, monkeypatch, capsys) -> None:
    """No rebuild is offered when no master can be baked (audit, 2026-12-10).

    In that state the build's only work is moving, removing or forgetting
    copies -- the ledger record of the folder that looks moved. That is the
    state of the vault while the masters are away.
    """
    from musaeus.edition_build import Master, Plan

    master = Master(
        path=cfg.alac_archive / "gone.m4a",
        audio_hash="h1",
        codec="alac",
        lufs=-18.0,
        lufs_tp=-1.0,
        size_bytes=1000,
        mtime_ns=1,
    )
    plan = Plan(kind_name="car", blocked=[(master, "master missing")])
    con = Console()
    con._config = cfg
    monkeypatch.setattr(edition_build, "missing_copies", lambda ledger, kind: (60, 60))
    con._car_build(plan, None)
    out = capsys.readouterr().out
    assert "cannot be made" in out, out
    assert "Build everything again" not in out, out


def test_a_moved_folder_with_only_removals_offers_no_rebuild(cfg, monkeypatch, capsys) -> None:
    """A plan with no bakes is not sold as a rebuild (audit, 2026-12-10)."""
    from musaeus.edition_build import Plan
    from musaeus.edition_ledger import Copy

    gone = Copy(
        edition="car",
        master_hash="gone",
        master_path=str(cfg.alac_archive / "gone.m4a"),
        master_mtime_ns=1,
        output_path=str(cfg.car_library / "gone.m4a"),
        built_at="2026-12-09 00:00:00",
        achieved_lufs=-14.0,
        mode="linear",
    )
    plan = Plan(kind_name="car", remove=[gone])
    con = Console()
    con._config = cfg
    monkeypatch.setattr(edition_build, "missing_copies", lambda ledger, kind: (60, 60))
    con._car_build(plan, None)
    out = capsys.readouterr().out
    assert "no rebuild to offer" in out, out
    assert "Build everything again" not in out, out


def test_a_stopped_move_is_not_planned_as_missing(cfg, monkeypatch, capsys) -> None:
    """Copies a killed move left aside are not counted as bakes.

    Found by the 2026-12-10 review: the build puts them back before it plans,
    so its plan is smaller than the one the screen had just printed.
    """
    monkeypatch.setattr(edition_build, "stepped_aside", lambda root, ledger, kind: 3)
    launched, untouched = _run(cfg, monkeypatch, ["2"])
    out = capsys.readouterr().out
    assert launched == []
    assert untouched
    assert "set aside" in out, out
    assert "edition-build car" in out, out


def test_blocked_tracks_are_not_called_up_to_date(cfg, monkeypatch, capsys) -> None:
    """A plan the build cannot carry out is not "already up to date".

    Found by the 2026-12-10 review: "Not possible : 1" printed directly above
    "The Car edition is already up to date."
    """
    from musaeus.edition_build import Master, Plan

    master = Master(
        path=cfg.alac_archive / "gone.m4a",
        audio_hash="h1",
        codec="alac",
        lufs=-18.0,
        lufs_tp=-1.0,
        size_bytes=1000,
        mtime_ns=1,
    )
    plan = Plan(kind_name="car", blocked=[(master, "master missing")])
    con = Console()
    con._config = cfg
    monkeypatch.setattr(edition_build, "pipeline_pids", lambda: [])
    con._car_build(plan, None)
    out = capsys.readouterr().out
    assert "already up to date" not in out, out
    assert "cannot be made" in out, out


def test_a_limited_build_says_what_it_deletes(cfg, monkeypatch, capsys) -> None:
    """The typed CAR must warn about deletes a limit does not stop.

    Found by the 2026-12-10 review: under --limit the build still deletes
    every ordinary Remove copy, while the screen said only what it encodes.
    """
    from musaeus.edition_build import Master, Plan
    from musaeus.edition_ledger import Copy

    bakes = []
    for i in range(4):
        master = Master(
            path=cfg.alac_archive / f"b{i}.m4a",
            audio_hash=f"b{i}",
            codec="alac",
            lufs=-18.0,
            lufs_tp=-1.0,
            size_bytes=1000,
            mtime_ns=1,
        )
        bakes.append((master, cfg.car_library / f"b{i}.m4a"))
    gone = Copy(
        edition="car",
        master_hash="gone",
        master_path=str(cfg.alac_archive / "gone.m4a"),
        master_mtime_ns=1,
        output_path=str(cfg.car_library / "gone.m4a"),
        built_at="2026-12-09 00:00:00",
        achieved_lufs=-14.0,
        mode="linear",
    )
    plan = Plan(kind_name="car", bake=bakes, remove=[gone])
    con = Console()
    con._config = cfg
    responses = iter(["2", "2", "no"])  # first N, 2 tracks, then stop
    monkeypatch.setattr("builtins.input", lambda *a, **k: next(responses))
    monkeypatch.setattr(edition_build, "pipeline_pids", lambda: [])
    monkeypatch.setattr(edition_build, "free_bytes", lambda path: 10**12)
    con._car_build(plan, None)
    out = capsys.readouterr().out
    assert "This will encode the first 2 of 4 track(s)." in out, out
    assert "This will also delete 1 copy(ies) before it bakes." in out, out


def test_the_car_screen_makes_one_plan(cfg, monkeypatch) -> None:
    """The summary and the build's plan come from one scan, not two.

    Found by the 2026-12-10 review: _car_selection() planned for the summary
    and _car_plan() planned again, so the two could disagree.
    """
    calls = []
    real = edition_build.make_plan

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(edition_build, "make_plan", counting)
    launched, _ = _run(cfg, monkeypatch, ["2", "3"])  # Car, then Back
    assert launched == []
    assert len(calls) == 1
