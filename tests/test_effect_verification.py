"""
Tests for BaseStage effect verification.

The fault class this exists to catch: in two days, five separate
components were found reporting success while doing nothing at all.
rebuild-db dispatched on event names that did not exist. Forge wrote to
a tag key mutagen accepts but cannot serialise. GenreCanon parsed a
separator its file never used. PermissionsStage swept a directory that
is always empty. A shell helper dropped its arguments.

Every one passed its tests, because the tests asserted that the call was
made rather than that anything changed. Verification runs AFTER run()
and asks the only question that matters: did the claimed effect happen?
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from musaeus.context import StageResult
from musaeus.stages.base import BaseStage


class _Stage(BaseStage):
    NAME = "test-stage"

    def __init__(self, changed: int, problems: list[str] | None = None):
        self._changed = changed
        self._problems = problems or []

    def validate(self, ctx): ...

    def dry_run(self, ctx):
        return self._make_result(dry_run=True)

    def run(self, ctx):
        r = self._make_result(dry_run=False)
        r.files_changed = self._changed
        return r

    def verify_effect(self, ctx, result):
        return list(self._problems)


@pytest.fixture
def ctx():
    return SimpleNamespace(dry_run=False, record_stage=lambda _r: None, conn=None)


def test_a_stage_that_did_what_it_claimed_is_marked_verified(ctx):
    r = _Stage(changed=5).execute(ctx)
    assert r.verified is True
    assert r.success is True
    assert "✓verified" in r.summarise()


def test_a_stage_that_changed_nothing_on_disk_is_flagged(ctx):
    """The whole point: 'changed=12279' with nothing on disk must fail."""
    r = _Stage(changed=12279, problems=["no sampled file has the tag"]).execute(ctx)
    assert r.verified is False
    assert "✗UNVERIFIED" in r.summarise()
    assert any("could not be confirmed" in e for e in r.errors)
    assert r.verify_notes == ["no sampled file has the tag"]


def test_no_changes_means_nothing_to_verify(ctx):
    """A stage with nothing to do is not 'unverified' -- it made no claim."""
    r = _Stage(changed=0).execute(ctx)
    assert r.verified is None
    assert "verified" not in r.summarise()


def test_stages_that_only_report_are_never_marked_unverified(ctx):
    class Reporter(_Stage):
        CLAIMS_EFFECT = False

    r = Reporter(changed=5, problems=["would fail if checked"]).execute(ctx)
    assert r.verified is None


def test_a_broken_verifier_means_the_stage_is_not_done(ctx):
    """Reversed 2026-10-17 (Codex audit, F13). It was "a safety net, not a new
    way to break the pipeline", so a crashed check left the stage a success:
    exit 0, and a resume skipped it with its effect unknown. A crashed check
    proves nothing, so the stage is not done."""

    class Exploding(_Stage):
        def verify_effect(self, ctx, result):
            raise RuntimeError("verifier bug")

    r = Exploding(changed=5).execute(ctx)
    assert r.success is False
    assert r.verified is False
    assert any("verification errored" in n for n in r.verify_notes)


def test_dry_run_is_never_verified(ctx):
    ctx.dry_run = True
    r = _Stage(changed=5, problems=["should not run"]).execute(ctx)
    assert r.verified is None


def test_default_verify_effect_claims_nothing():
    """Stages that have not opted in must not report a hollow 'verified'.

    This test's name and docstring were right from the start; its
    assertion was not. It asserted `== []`, and an empty problem list is
    exactly what made `verified = not problems` come out True -- so the
    test that existed to prevent hollow verification was pinning the
    behaviour that caused it. 25 of 39 stages inherited a ✓verified seal
    for looking at nothing, AlbumArt among them: the run in which every
    embed failed still printed "OK ✓verified".

    Corrected 2026-09-01 to assert the sentinel, which is what "claims
    nothing" actually looks like.
    """

    class Bare(BaseStage):
        NAME = "bare"

        def validate(self, ctx): ...
        def dry_run(self, ctx):
            return self._make_result(dry_run=True)

        def run(self, ctx):
            return self._make_result(dry_run=False)

    from musaeus.stages.base import NO_VERIFICATION

    result = Bare().verify_effect(None, StageResult("bare", True))
    assert result is NO_VERIFICATION, "the default must make no claim at all"
    assert result != [], "an empty list would mean 'checked, found nothing'"


class TestStageHooksAreCorrectlyBound:
    """Guards a mistake I made on 2026-08-23 and want caught next time.

    Inserting verify_effect() at the top of two stage classes landed it
    BETWEEN an existing @classmethod decorator and its function. The
    decorator attached to verify_effect (which takes self) and
    plan_candidates silently lost it, so the planner called it with the
    wrong arity.

    It surfaced only because the planner reports "preview failed: ..."
    instead of substituting a zero -- had it defaulted to 0, the plan would
    have quietly under-reported 1,735 pending duplicate groups.
    """

    def test_plan_candidates_is_a_classmethod_everywhere_it_exists(self):
        from musaeus.stages import DEFAULT_PIPELINE, FULL_PIPELINE

        for stage in {*DEFAULT_PIPELINE, *FULL_PIPELINE}:
            fn = stage.__dict__.get("plan_candidates")
            if fn is None:
                continue
            assert isinstance(fn, classmethod), (
                f"{stage.__name__}.plan_candidates must be a @classmethod; "
                "the planner calls it on the class and never instantiates a stage"
            )

    def test_every_ingesting_pipeline_runs_the_deny_list(self):
        """Intake re-admits a path whose row was DELETED.

        Only then does its audio reach Sentinel's hash, so every pipeline
        that ingests must run DenyListStage right after Sentinel. The legacy
        --full and --archive pipelines did not, so deleted junk could be
        catalogued again (CodeRabbit, #368).
        """
        from musaeus.stages import ARCHIVE_PIPELINE, DEFAULT_PIPELINE, FULL_PIPELINE

        for pipeline in (DEFAULT_PIPELINE, FULL_PIPELINE, ARCHIVE_PIPELINE):
            names = [stage.__name__ for stage in pipeline]
            assert "IngestStage" in names
            assert names.index("DenyListStage") == names.index("SentinelStage") + 1, names

    def test_verify_effect_is_an_instance_method_everywhere_it_exists(self):
        from musaeus.stages import DEFAULT_PIPELINE, FULL_PIPELINE

        for stage in {*DEFAULT_PIPELINE, *FULL_PIPELINE}:
            fn = stage.__dict__.get("verify_effect")
            if fn is None:
                continue
            assert not isinstance(fn, classmethod | staticmethod), (
                f"{stage.__name__}.verify_effect takes self and is called on an instance"
            )

    def test_every_plan_candidates_is_callable_with_conn_and_cfg(self, tmp_path):
        """Arity check: the exact failure that slipped through once.

        Signature widened 2026-08-23 from (conn) to (conn, cfg) because
        Ingest's real work is "files waiting in INBOX", a filesystem
        question a DB handle cannot answer. This test caught the change
        immediately, which is what it is for.

        The stub schema and cfg carry what a preview reads: a stage whose
        preview needs a column or a setting this stub lacks would fail here
        for the stub's reason, not the stage's (CodeRabbit, #368).
        """
        import sqlite3

        from musaeus.stages import DEFAULT_PIPELINE

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE archive (id INTEGER, file_path TEXT, artist TEXT, title TEXT, "
            "album TEXT, audio_hash TEXT, full_hash TEXT, genre TEXT, status TEXT, "
            "bpm REAL, rg_tagged_at TEXT, finalized_at TEXT)"
        )
        conn.execute("CREATE TABLE duplicates (group_id TEXT, status TEXT)")
        conn.commit()
        cfg = SimpleNamespace(
            inbox=None,
            vault_root=tmp_path,
            meta_dir=None,
            alac_library=tmp_path / "lib",
            alac_archive=tmp_path / "ALAC_Archive",
        )
        for stage in DEFAULT_PIPELINE:
            if "plan_candidates" not in stage.__dict__:
                continue
            count, desc = stage.plan_candidates(conn, cfg)
            assert isinstance(count, int)
            assert desc

    def test_every_plan_candidates_anywhere_is_callable(self, tmp_path):
        """The same arity check, over every stage rather than one pipeline.

        The test above walks DEFAULT_PIPELINE, so a stage outside it is
        unguarded — and `bitrot` is deliberately outside it (standalone, not
        part of any pipeline). Its preview is reached by `musaeus bitrot
        --dry-run`, which is a real CLI path, so "the arity test does not
        cover it" is a guard that cannot fire for exactly the stage most
        likely to need one.
        """
        import sqlite3

        from musaeus import stages as stages_mod
        from musaeus.stages.base import BaseStage

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE archive (id INTEGER, file_path TEXT, artist TEXT, title TEXT, "
            "album TEXT, audio_hash TEXT, full_hash TEXT, genre TEXT, status TEXT, "
            "bpm REAL, rg_tagged_at TEXT, finalized_at TEXT)"
        )
        conn.execute("CREATE TABLE duplicates (group_id TEXT, status TEXT)")
        conn.commit()
        cfg = SimpleNamespace(
            inbox=None,
            vault_root=tmp_path,
            meta_dir=None,
            alac_library=tmp_path / "lib",
            alac_archive=tmp_path / "ALAC_Archive",
        )

        checked = []
        for name in dir(stages_mod):
            stage = getattr(stages_mod, name)
            if not isinstance(stage, type) or not issubclass(stage, BaseStage):
                continue
            if "plan_candidates" not in stage.__dict__:
                continue
            count, desc = stage.plan_candidates(conn, cfg)
            assert isinstance(count, int), f"{name} returned a non-int count"
            assert desc, f"{name} returned an empty description"
            checked.append(name)

        # Coverage: a loop that matched nothing would pass silently.
        assert len(checked) >= 10, f"only checked {checked} — is the walk reaching the stages?"
