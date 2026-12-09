"""A preflight FAIL must stop a real run before the next stage changes a file.

On 6cad046 only a failed ffmpeg self-test stopped the pipeline. Every other
FAIL -- the archive not writable, a critically full disk, a corrupt catalogue,
a command that could not be installed -- was printed and the run went on to
mutate files anyway (Grey, 2026-11-25).

The first test fails on 6cad046 for the right reason: the stage after preflight
runs, so `ran` is not empty and the exit code is 0.
"""

from __future__ import annotations

import pytest

from musaeus.stages.base import BaseStage
from musaeus.stages.deny_list import DenyListStage
from musaeus.stages.preflight import PreflightStage, stops_the_run

FORCED = "disk free on the vault: 1.0 GB (< 50 GB -- critically low)"


def _forced_fail(self, _ctx, _ok, _warn, fail):
    self._block(fail, FORCED)


class WouldChangeFiles(BaseStage):
    NAME = "would_change_files"
    ran: list[bool] = []

    def validate(self, ctx):
        pass

    def run(self, ctx):
        type(self).ran.append(True)
        return self._make_result()

    def dry_run(self, ctx):
        type(self).ran.append(True)
        return self._make_result(dry_run=True)


@pytest.fixture
def ran(monkeypatch):
    """A fresh marker, and one deterministic FAIL in preflight.

    The ffmpeg self-test is stubbed as `tests/test_preflight.py` does: it makes
    a canary and runs a real decoder, so a test that left it live would depend
    on the installed ffmpeg and could report *its* FAIL first, changing which
    line the stop message names (CodeRabbit, #333).
    """
    WouldChangeFiles.ran = []
    monkeypatch.setattr(PreflightStage, "_check_disk_space", _forced_fail)
    monkeypatch.setattr(
        PreflightStage,
        "_check_ffmpeg_selftest",
        lambda self, ctx, ok, warn, fail: ok.append("ffmpeg self-test: stubbed"),
    )
    return WouldChangeFiles.ran


def _cli(disposable_vault, monkeypatch):
    import musaeus.cli as cli

    # A real run happens inside a vault that already exists; the guard that
    # refuses a missing one has its own test file.
    disposable_vault.cfg.ensure_dirs()
    monkeypatch.setattr(cli, "get_config", lambda: disposable_vault.cfg)
    monkeypatch.setattr(cli, "_RESUME_FILE", disposable_vault.config_home / "resume.json")
    return cli


def test_a_failed_preflight_stops_a_real_run(disposable_vault, monkeypatch, ran, capsys):
    cli = _cli(disposable_vault, monkeypatch)

    code = cli._run_pipeline_inner([PreflightStage, WouldChangeFiles], dry_run=False)

    assert code == 1
    assert ran == [], "a stage ran after preflight had failed"
    err = capsys.readouterr().err
    assert "STOPPED: preflight reported FAIL" in err
    assert FORCED in err


def test_a_preview_is_never_stopped_by_a_fail():
    from musaeus.stages.preflight import stops_the_run

    """A preview changes nothing, so a FAIL is reported, not fatal.

    Both runners send a dry run to their preview path, which runs no stage;
    the rule is kept here so a future runner that does execute stages in
    preview mode cannot stop halfway through a preview.
    """
    stage = PreflightStage()
    stage.blocking_failures = [FORCED]

    assert stops_the_run(stage, dry_run=True) is False
    assert stops_the_run(stage, dry_run=False) is True


def test_a_lone_preflight_is_still_only_a_report(disposable_vault, monkeypatch, ran, capsys):
    """`musaeus preflight` has nothing after it to protect: it reports, and
    keeps the exit code contract it had (0 with FAILs printed)."""
    cli = _cli(disposable_vault, monkeypatch)

    code = cli._run_pipeline_inner([PreflightStage], dry_run=False)

    assert code == 0
    assert "Preflight: " in capsys.readouterr().out


def test_the_console_stops_too(disposable_vault, monkeypatch, ran):
    from musaeus.console import Console

    disposable_vault.cfg.ensure_dirs()
    con = Console()
    con._config = disposable_vault.cfg
    con._run_pipeline_inner(False, [PreflightStage, WouldChangeFiles], "Pipeline")
    assert ran == [], "the console ran a stage after preflight had failed"

    conn = disposable_vault.open_db()
    row = conn.execute(
        "SELECT note FROM events WHERE event_type='RUN_END' ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    conn.close()
    assert row is not None and "interrupted=True" in row[0], row and row[0]


def test_a_warning_alone_does_not_stop_the_run(disposable_vault, monkeypatch):
    """Only FAIL stops; a WARN (the archive's lock, say) is a note, not a stop."""
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    disposable_vault.cfg.ensure_dirs()
    conn = disposable_vault.open_db()
    ctx = disposable_vault.new_context(conn, dry_run=False)
    stage = PreflightStage()

    monkeypatch.setattr(
        PreflightStage,
        "_check_directories",
        lambda self, ctx, ok, warn, fail: (
            ok.append("inbox: exists"),
            warn.append("archive is locked: 7,975 master file(s) carry the immutable flag"),
        ),
    )
    for name in (
        "_check_ffmpeg_selftest",
        "_check_packages",
        "_check_disk_space",
        "_check_db_integrity",
        "_check_stale_wal",
        "_check_edit_guard_hook",
    ):
        monkeypatch.setattr(PreflightStage, name, lambda self, *a: None)
    monkeypatch.setattr(PreflightStage, "_check_commands", lambda self, ok, warn, fail: None)
    monkeypatch.setattr(
        PreflightStage, "_check_windows_long_paths", lambda self, ok, warn, fail: None
    )
    stage.run(ctx)
    conn.close()

    assert stage.blocking_failures == []
    assert stops_the_run(stage, dry_run=False) is False


def test_the_stop_message_names_the_first_failure():
    from musaeus.stages.preflight import stop_message

    stage = PreflightStage()
    stage.blocking_failures = [FORCED, "db integrity_check FAILED: boom"]

    assert stops_the_run(stage, dry_run=False) is True
    message = stop_message(stage)
    assert FORCED in message
    assert "1 more" in message
    assert "nothing was changed" in message


# ── What a stopped run must not leave behind ─────────────────────────────────


def test_a_stopped_preflight_is_not_saved_as_done(disposable_vault, monkeypatch, ran):
    """Otherwise the next run resumes PAST preflight, onto the same FAIL.

    Preflight still reports `success=True` (it is a report), so the resume
    save used to catch it before the stop decision and record it as finished
    (CodeRabbit, #333).
    """
    import json

    cli = _cli(disposable_vault, monkeypatch)

    assert cli._run_pipeline_inner([PreflightStage, WouldChangeFiles], dry_run=False) == 1

    if cli._RESUME_FILE.exists():
        done = json.loads(cli._RESUME_FILE.read_text(encoding="utf-8"))["completed"]
        assert "PreflightStage" not in done, f"resume would skip preflight: {done}"


def test_a_stopped_run_records_that_it_was_cut_short(disposable_vault, monkeypatch, ran):
    """RUN_END must not say success=True when later stages never ran."""
    cli = _cli(disposable_vault, monkeypatch)

    assert cli._run_pipeline_inner([PreflightStage, WouldChangeFiles], dry_run=False) == 1

    conn = disposable_vault.open_db()
    row = conn.execute(
        "SELECT note FROM events WHERE event_type='RUN_END' ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    conn.close()
    assert row is not None, "the run logged no RUN_END at all"
    assert "interrupted=True" in row[0], row[0]


def test_a_repair_that_works_leaves_no_stale_fail(disposable_vault, monkeypatch):
    """The install re-checks the dependency; the pre-install FAIL must go with it.

    `_offer_installs` re-ran `_check_commands` and `_check_packages`, but the
    first pass's FAIL line stayed in the report, so the run stopped on a
    dependency it had just installed (CodeRabbit, #333).
    """
    from types import SimpleNamespace

    import musaeus.stages.preflight as preflight

    state = {"ffmpeg": False}
    real_which = preflight.shutil.which

    def which(cmd):
        if cmd == "ffmpeg" and state["ffmpeg"]:
            return "/usr/bin/ffmpeg"
        if cmd == "ffmpeg":
            return None
        return real_which(cmd)

    def fake_run(cmd, *a, **k):
        state["ffmpeg"] = True
        return SimpleNamespace(returncode=0)

    for name in (
        "_check_directories",
        "_check_ffmpeg_selftest",
        "_check_disk_space",
        "_check_db_integrity",
        "_check_stale_wal",
        "_check_edit_guard_hook",
        "_check_windows_long_paths",
    ):
        monkeypatch.setattr(PreflightStage, name, lambda self, *a: None)
    monkeypatch.setattr(preflight.shutil, "which", which)
    monkeypatch.setattr(preflight.subprocess, "run", fake_run)
    monkeypatch.setattr(PreflightStage, "_confirm", lambda self, q, default=True: True)
    monkeypatch.setattr(PreflightStage, "_offer_api_keys", lambda self, ok: None)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    disposable_vault.cfg.ensure_dirs()
    conn = disposable_vault.open_db()
    ctx = disposable_vault.new_context(conn, dry_run=False)
    stage = PreflightStage()

    stage.run(ctx)
    conn.close()

    assert state["ffmpeg"] is True, "the install was never offered"
    stale = [line for line in stage.failures if line.startswith("ffmpeg: not found")]
    assert stale == [], stale


# ── A missing tool is not a reason to refuse the whole run (Grey, 2026-11-26) ──

TOOL_FAIL = (
    "fpcalc: not found on PATH -- required by acousticid. "
    "Fix: sudo apt install libchromaprint-tools"
)


def test_a_missing_tool_does_not_stop_the_rule():
    """fpcalc is used by acousticid alone, a stage this run does not include.

    Reported as a FAIL with its install line, and the run goes on: the stage
    that needs the tool fails and names it.
    """
    stage = PreflightStage()
    stage.failures = [TOOL_FAIL]
    stage.blocking_failures = []

    assert stops_the_run(stage, dry_run=False) is False


def test_a_missing_tool_does_not_stop_the_pipeline(disposable_vault, monkeypatch, ran, capsys):
    cli = _cli(disposable_vault, monkeypatch)
    monkeypatch.setattr(
        PreflightStage, "_run_checks", lambda self, ctx, dry_run: ([], [], [TOOL_FAIL])
    )

    code = cli._run_pipeline_inner([PreflightStage, WouldChangeFiles], dry_run=False)

    assert ran == [True], "the later stage should still have run"
    assert code == 0, "a missing on-demand tool must not fail the run"
    assert "STOPPED" not in capsys.readouterr().err


def test_a_write_unsafe_fail_stops_even_beside_a_missing_tool():
    """The stop names the real reason, not the tool that was listed first."""
    from musaeus.stages.preflight import stop_message

    stage = PreflightStage()
    stage.failures = [TOOL_FAIL, FORCED]
    stage.blocking_failures = [FORCED]

    assert stops_the_run(stage, dry_run=False) is True
    message = stop_message(stage)
    assert FORCED in message
    assert "fpcalc" not in message


# ── DenyListStage.check_failed must stop the run before Scholar ──


def test_a_deny_list_check_failed_stops_a_real_run():
    """DenyListStage cannot read its index: Scholar would catalogue an
    arrival the list might refuse, so the run stops before Scholar."""

    stage = DenyListStage()
    stage.check_failed = True

    assert stops_the_run(stage, dry_run=False, more_stages=True) is True


def test_a_deny_list_check_failed_does_not_stop_a_preview():
    """A preview changes nothing, so a failed deny-list check is reported,
    not fatal."""

    stage = DenyListStage()
    stage.check_failed = True

    assert stops_the_run(stage, dry_run=True, more_stages=True) is False


def test_a_deny_list_check_failed_does_not_stop_when_last():
    """DenyListStage is the last stage: nothing after it to protect."""

    stage = DenyListStage()
    stage.check_failed = True

    assert stops_the_run(stage, dry_run=False, more_stages=False) is False


def test_a_deny_list_check_false_does_not_stop():
    """A healthy deny-list check does not stop anything."""

    stage = DenyListStage()
    stage.check_failed = False

    assert stops_the_run(stage, dry_run=False, more_stages=True) is False
