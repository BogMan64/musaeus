"""
Tests for AuditStage — physical-presence verification gate before a
batch's musaeus.db can be snapshotted and wiped.

Uses real files on disk and a real persistent hash index (not mocked):
this stage's entire purpose is comparing real disk state against real
DB state and a real separate index file, so a mock would hide exactly
the kind of drift it exists to catch.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from musaeus.config import MusicConfig
from musaeus.context import RunContext
from musaeus.db import open_db, open_hash_index, record_finalized_hash, upsert_archive
from musaeus.stages.audit import AuditStage

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not available")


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


@pytest.fixture
def ctx(cfg: MusicConfig) -> RunContext:
    cfg.ensure_dirs()
    conn = open_db(cfg.db_path)
    return RunContext.new(cfg, conn, dry_run=False)


def _gen_audio(path: Path, freq: int = 440) -> None:
    import subprocess

    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq}:duration=1",
            "-c:a",
            "alac",
            str(path),
        ],
        capture_output=True,
        check=True,
    )


def _make_finalized_row(ctx: RunContext, relpath: str, audio_hash_val: str = "hash123") -> Path:
    """Create a real file directly at its master location, with a
    matching finalized archive row AND a matching persistent hash-index
    entry -- the fully-consistent state Audit should approve.

    Masters are filed in ALAC-Archival since 2026-09-25; ALAC_Library holds
    the Lossless edition, copies that no row points at."""
    path = ctx.config.alac_archive / relpath
    _gen_audio(path)
    upsert_archive(
        ctx.conn,
        {
            "file_path": str(path),
            "status": "CATALOGUED",
            "audio_hash": audio_hash_val,
        },
    )
    ctx.conn.execute(
        "UPDATE archive SET finalized_at = datetime('now') WHERE file_path = ?",
        (str(path),),
    )
    ctx.conn.commit()

    hash_conn = open_hash_index(ctx.config.hash_index_path)
    record_finalized_hash(hash_conn, audio_hash_val, str(path))
    hash_conn.commit()
    hash_conn.close()

    return path


class TestAuditCleanState:
    def test_fully_consistent_state_passes(self, ctx):
        _make_finalized_row(ctx, "Artist/Album/Track.m4a")

        result = AuditStage().execute(ctx)

        assert result.success is True
        assert result.files_errored == 0
        assert any("AUDIT PASSED" in n for n in result.notes)

    def test_no_finalized_rows_is_a_clean_pass(self, ctx):
        result = AuditStage().execute(ctx)
        assert result.success is True


class TestAuditMissingFile:
    def test_finalized_row_but_file_deleted(self, ctx):
        path = _make_finalized_row(ctx, "Artist/Album/Track.m4a")
        path.unlink()

        result = AuditStage().execute(ctx)

        assert result.success is False
        assert any("missing on disk" in e for e in result.errors)


class TestAuditOrphanFile:
    def test_file_in_library_with_no_finalized_row(self, ctx):
        # A master with no row. Masters live in ALAC-Archival since
        # 2026-09-25; a stray in ALAC_Library is TestTheLosslessEditionFolder.
        orphan = ctx.config.alac_archive / "Sneaky" / "Sneaky.m4a"
        _gen_audio(orphan)
        # Deliberately no archive row, no finalized_at, no hash-index entry.

        result = AuditStage().execute(ctx)

        assert result.success is False
        assert any("no matching finalized row" in e for e in result.errors)

    def test_a_set_aside_tree_is_excluded_from_the_orphan_scan(self, ctx):
        """Files in a legacy hold are a separate mechanism, not expected to
        have a normal finalized archive row -- they must not be orphans."""
        held = ctx.config.legacy_dupes_review_dir / "EXACT" / "group1" / "loser.m4a"
        _gen_audio(held)

        result = AuditStage().execute(ctx)

        assert result.success is True

    def test_legacy_tribute_tree_is_not_an_orphan(self, ctx):
        """A REVIEW/TRIBUTE_REMOVED tree from an old run may still exist on
        disk. The stage no longer writes there (REVIEW/ removed
        2026-12-06), but a leftover must not fail the audit either."""
        held = ctx.config.tribute_review_dir / "2026-01-15" / "Karaoke Channel" / "song.m4a"
        _gen_audio(held)

        result = AuditStage().execute(ctx)

        assert result.success is True


class TestAuditHashIndexMismatch:
    def test_finalized_row_missing_from_hash_index(self, ctx):
        path = ctx.alac_library / "Artist" / "Album" / "Track.m4a"
        _gen_audio(path)
        upsert_archive(
            ctx.conn,
            {
                "file_path": str(path),
                "status": "CATALOGUED",
                "audio_hash": "hash999",
            },
        )
        ctx.conn.execute(
            "UPDATE archive SET finalized_at = datetime('now') WHERE file_path = ?",
            (str(path),),
        )
        ctx.conn.commit()
        # Deliberately never write to the hash index at all.

        result = AuditStage().execute(ctx)

        assert result.success is False
        assert any(
            "hash index file was ever created" in e or "hash missing from persistent" in e
            for e in result.errors
        )

    def test_hash_index_exists_but_missing_this_specific_entry(self, ctx):
        # One row correctly indexed...
        _make_finalized_row(ctx, "Artist A/Album/Track.m4a", audio_hash_val="hash_a")

        # ...a second row finalized but its hash never made it into the index.
        path_b = ctx.alac_library / "Artist B" / "Album" / "Track.m4a"
        _gen_audio(path_b, freq=880)
        upsert_archive(
            ctx.conn,
            {
                "file_path": str(path_b),
                "status": "CATALOGUED",
                "audio_hash": "hash_b",
            },
        )
        ctx.conn.execute(
            "UPDATE archive SET finalized_at = datetime('now') WHERE file_path = ?",
            (str(path_b),),
        )
        ctx.conn.commit()

        result = AuditStage().execute(ctx)

        assert result.success is False
        assert any("hash missing from persistent" in e for e in result.errors)


class TestAuditHashIndexSurvivesPostFinalizeMove:
    def test_row_moved_after_finalize_still_matches_via_audio_hash(self, ctx):
        """Regression test for the 2026-08-18 overnight run's 10,415 false
        positives: DupeResolverStage finalizes a row, records its hash-index
        entry at the finalize-time path, then later quarantines the row into
        DUPES_MOVED_FOR_REVIEW and updates archive.file_path -- exactly like
        dupe_resolver.py's own UPDATE at line ~389. The hash-index entry is
        never touched (by design -- finalized_hashes.file_path is a
        point-in-time snapshot, not kept in sync). Audit must still find the
        hash via audio_hash alone, not require the stale path to match."""
        original_path = ctx.alac_library / "Artist" / "Album" / "Track.m4a"
        _gen_audio(original_path)
        upsert_archive(
            ctx.conn,
            {
                "file_path": str(original_path),
                "status": "CATALOGUED",
                "audio_hash": "hash_moved",
            },
        )
        ctx.conn.execute(
            "UPDATE archive SET finalized_at = datetime('now') WHERE file_path = ?",
            (str(original_path),),
        )
        ctx.conn.commit()

        hash_conn = open_hash_index(ctx.config.hash_index_path)
        record_finalized_hash(hash_conn, "hash_moved", str(original_path))
        hash_conn.commit()
        hash_conn.close()

        # Simulate DupeResolverStage quarantining this row: file physically
        # moved, archive.file_path updated, hash index left untouched.
        from musaeus import trash

        quarantined_path = trash.files_dir() / "Track.m4a"
        quarantined_path.parent.mkdir(parents=True, exist_ok=True)
        original_path.rename(quarantined_path)
        ctx.conn.execute(
            "UPDATE archive SET status = 'DUPE_REVIEW', file_path = ? WHERE file_path = ?",
            (str(quarantined_path), str(original_path)),
        )
        ctx.conn.commit()

        result = AuditStage().execute(ctx)

        assert not any("hash missing from persistent" in e for e in result.errors)


class TestAuditReadOnly:
    def test_never_mutates_archive_or_disk(self, ctx):
        path = _make_finalized_row(ctx, "Artist/Album/Track.m4a")
        before_mtime = path.stat().st_mtime
        before_row = dict(ctx.conn.execute("SELECT * FROM archive").fetchone())

        AuditStage().execute(ctx)

        assert path.stat().st_mtime == before_mtime
        after_row = dict(ctx.conn.execute("SELECT * FROM archive").fetchone())
        assert after_row == before_row

    def test_dry_run_identical_to_run(self, ctx):
        """Audit is inherently read-only -- dry_run and run must report
        the same thing."""
        _make_finalized_row(ctx, "Artist/Album/Track.m4a")

        stage = AuditStage()
        dry_result = stage.dry_run(ctx)
        run_result = stage.run(ctx)

        assert dry_result.success == run_result.success
        assert dry_result.files_errored == run_result.files_errored


class TestTheLosslessEditionFolder:
    """ALAC_Library holds the Lossless edition: -18 LUFS copies of the
    masters, recorded in the edition ledger, never pointed at by a row
    (Grey, 2026-09-25/27)."""

    def _copy(self, ctx, rel, *, recorded):
        from musaeus.edition_ledger import Copy, ledger_path, open_ledger, record

        out = ctx.alac_library / rel
        _gen_audio(out)
        if recorded:
            conn = open_ledger(ledger_path(ctx.config))
            record(
                conn,
                Copy("lossless", "hash123", "m", 1, str(out.resolve()), "now", -18.0, "linear"),
            )
            conn.close()
        return out

    def test_a_recorded_copy_is_not_a_file_without_a_row(self, ctx):
        _make_finalized_row(ctx, "Rock/Artist/Album/Track.m4a")
        self._copy(ctx, "Rock/Artist/Album/Track.m4a", recorded=True)
        result = AuditStage().execute(ctx)
        assert result.success is True, result.errors

    def test_a_file_in_the_edition_with_no_record_is_reported(self, ctx):
        _make_finalized_row(ctx, "Rock/Artist/Album/Track.m4a")
        stray = self._copy(ctx, "Rock/Artist/Album/Stray.m4a", recorded=False)
        result = AuditStage().execute(ctx)
        assert result.success is False
        assert any("no record" in e and stray.name in e for e in result.errors), result.errors

    def test_a_row_pointing_into_the_edition_is_reported(self, ctx):
        # The retired bake's drift: a row repointed at its -18 copy.
        # A final root must exist or audit has nothing to compare against.
        ctx.config.alac_archive.mkdir(parents=True, exist_ok=True)
        path = ctx.alac_library / "Rock/Artist/Album/Track.m4a"
        _gen_audio(path)
        upsert_archive(
            ctx.conn, {"file_path": str(path), "status": "CATALOGUED", "audio_hash": "h"}
        )
        ctx.conn.execute("UPDATE archive SET finalized_at = datetime('now')")
        ctx.conn.commit()
        hc = open_hash_index(ctx.config.hash_index_path)
        record_finalized_hash(hc, "h", str(path))
        hc.commit()
        hc.close()
        result = AuditStage().execute(ctx)
        assert result.success is False
        assert any("no final root" in e for e in result.errors), result.errors


class TestTheCarAndIphoneFolders:
    """CAR_Library and iPHONE_Library hold edition copies too (2026-09-28):
    known to the edition ledger, never to a row."""

    def test_a_recorded_car_copy_passes_and_a_stray_is_reported(self, ctx):
        from musaeus.edition_ledger import Copy, ledger_path, open_ledger, record

        _make_finalized_row(ctx, "Rock/Artist/Album/Track.m4a")
        copy = ctx.config.car_library / "Artist/Album/Track.m4a"
        _gen_audio(copy)
        led = open_ledger(ledger_path(ctx.config))
        record(led, Copy("car", "hash123", "m", 1, str(copy.resolve()), "now", -14.0, "linear"))
        led.close()
        assert AuditStage().execute(ctx).success is True
        stray = ctx.config.iphone_library / "Artist/Album/Stray.m4a"
        _gen_audio(stray)
        result = AuditStage().execute(ctx)
        assert result.success is False
        assert any("iPhone" in e and stray.name in e for e in result.errors), result.errors


class TestGhostRowsAreNamedNotSilentlyDropped:
    """M24, audit 2026-12-01.

    `GHOST` was excluded from the audited population beside `DELETED`, so a
    vanished master was checked by nothing and named nowhere. Measured end to
    end: delete a master, `FAIL ... file missing on disk`; run a GhostStage
    pass, which only changes the status; run the audit again and it prints
    `AUDIT PASSED`, exit 0, while `validate()` logged one more row than the
    audit checked.

    A ghost is not put back in the failure set -- a file gone for ever would
    fail every night, which is the crying-wolf failure this file already
    records (10,423 false failures burying 5 real ones). It is named, counted,
    and the pass sentence says what it did not check.
    """

    def test_a_ghost_row_is_named_and_the_pass_is_qualified(self, ctx):
        _make_finalized_row(ctx, "A/Album/One.m4a", "h1")
        _make_finalized_row(ctx, "A/Album/Two.m4a", "h2")
        gone = _make_finalized_row(ctx, "A/Album/Three.m4a", "h3")
        gone.unlink()
        ctx.conn.execute("UPDATE archive SET status = 'GHOST' WHERE file_path = ?", (str(gone),))
        ctx.conn.commit()

        result = AuditStage().execute(ctx)

        text = "\n".join(result.notes)
        assert "Three.m4a" in text, text
        assert "GHOST" in text, text
        assert result.success is True, result.errors

    def test_a_population_of_only_ghosts_says_it_checked_nothing(self, ctx):
        only = _make_finalized_row(ctx, "A/Album/Only.m4a", "h1")
        only.unlink()
        ctx.conn.execute("UPDATE archive SET status = 'GHOST' WHERE file_path = ?", (str(only),))
        ctx.conn.commit()

        result = AuditStage().execute(ctx)

        assert any("checked nothing" in n for n in result.notes), result.notes
