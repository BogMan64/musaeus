"""
Tests for DupeResolverStage — physically move duplicate-group losers to the
system trash (``musaeus/trash.py``), with a manifest and restore script under
RUNS/dupe-moves/, per Grey's instruction of 2026-12-08.

Uses real files on disk (not mocked): this stage's whole purpose is a
real filesystem move, a real manifest, and a real restore script -- a
mock would hide exactly the kind of bug a real move can produce.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from musaeus.config import MusicConfig
from musaeus.context import RunContext
from musaeus.db import open_db
from musaeus.hasher import audio_hash
from musaeus.stages.dupe_resolver import (
    DupeResolverStage,
    _connected_groups,
    _keeper_sort_key,
)

_TEST_BATCH_DATE = "2026-01-15"


def _trash() -> Path:
    """Where a loser goes now: the XDG trash, under the redirected HOME."""
    from musaeus import trash

    return trash.files_dir()


def _moved(ctx: RunContext, original: Path) -> Path:
    """The path a loser was actually moved to, from its own move event."""
    row = ctx.conn.execute(
        "SELECT new_value FROM events WHERE old_value = ? "
        "AND event_type = 'DUPE_MOVED_FOR_REVIEW' ORDER BY id DESC LIMIT 1",
        (str(original),),
    ).fetchone()
    assert row is not None, f"no move event recorded for {original}"
    target = Path(row["new_value"])
    assert target.parent == _trash(), f"moved outside the trash: {target}"
    return target


def _move_log_dir(ctx: RunContext) -> Path:
    """The manifest and restore script live beside the run records, not a hold."""
    return ctx.config.runs_root / "dupe-moves" / _TEST_BATCH_DATE


pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires ffmpeg")


def _tone(path: Path, name: str = "tone") -> str:
    """Real audio, so the resolver can verify a row against its file (H3)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    codec = {".flac": "flac", ".mp3": "libmp3lame"}.get(path.suffix.lower(), "alac")
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={300 + sum(name.encode()) % 200}:duration=1",
            "-c:a",
            codec,
            str(path),
        ],
        check=True,
        capture_output=True,  # fmt: skip
    )
    return audio_hash(path, strict=True)


_TONE_HASHES: dict[str, str] = {}


def _h(name: str) -> str:
    """The audio hash `_tone(path, name)` writes, without keeping the file.

    Fixtures name recordings ("h51", "hk"); H3/Source 1 decode a file, so a row
    that means to hold one recording must carry the real digest, not the name.
    """
    if name not in _TONE_HASHES:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            _TONE_HASHES[name] = _tone(Path(tmp) / "tone.m4a", name)
    return _TONE_HASHES[name]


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
    c = RunContext.new(cfg, conn, dry_run=False)
    c.set("finalize_batch_date", _TEST_BATCH_DATE)
    return c


@pytest.fixture
def ctx_dry(cfg: MusicConfig) -> RunContext:
    cfg.ensure_dirs()
    conn = open_db(cfg.db_path)
    c = RunContext.new(cfg, conn, dry_run=True)
    c.set("finalize_batch_date", _TEST_BATCH_DATE)
    return c


def _make_archive_row(
    ctx: RunContext,
    relpath: str,
    artist: str,
    album: str,
    title: str,
    bitrate: int,
    size_bytes: int,
    audio_hash: str | None = None,
) -> Path:
    path = ctx.inbox / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    # H2/H3/Source-1 verify a row against its file, so the fixture writes real
    # audio. The hash it passes is the recording's NAME: same name, same tone,
    # same audio; two names are two recordings, as the tests meant.
    name = audio_hash or f"pcm:{relpath}"
    real = _tone(path, name)
    from musaeus.db import upsert_archive

    upsert_archive(
        ctx.conn,
        {
            "file_path": str(path),
            "status": "CATALOGUED",
            "artist": artist,
            "album": album,
            "title": title,
            "bitrate": bitrate,
            "size_bytes": size_bytes,
            # Every catalogued row carries its PCM identity (Sentinel sets it
            # before any duplicate is recorded); the resolver now checks it.
            "audio_hash": real,
        },
    )
    ctx.conn.commit()
    return path


def _stage_duplicate_pair(
    ctx: RunContext, group_id: str, path_high: Path, path_low: Path, dtype: str = "EXACT"
) -> None:
    for fp in (str(path_high), str(path_low)):
        ctx.conn.execute(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, audio_hash) "
            "VALUES (?, ?, ?, 1.0, ?, (SELECT audio_hash FROM archive WHERE file_path = ?))",
            (group_id, fp, dtype, ctx.run_id, fp),
        )
    ctx.conn.commit()


class TestDupeResolverSameBatchGroup:
    def test_plan_names_loser_without_moving_it(self, ctx):
        from musaeus.planner import build_plan

        high = _make_archive_row(
            ctx, "high.flac", "Artist", "Album", "Title", bitrate=900_000, size_bytes=500
        )
        low = _make_archive_row(
            ctx, "low.m4a", "Artist", "Album", "Title", bitrate=128_000, size_bytes=200
        )
        _stage_duplicate_pair(ctx, "preview_pair", high, low)

        plan = build_plan(ctx.config, [DupeResolverStage]).stages[0]

        assert plan.candidates == 1
        assert plan.actions[0]["source"] == str(low)
        destination = Path(plan.actions[0]["destination"])
        assert destination.parent == _trash(), "the plan names a place outside the trash"
        assert destination.name.endswith("low.m4a")
        assert str(high) in plan.actions[0]["reason"]
        assert high.exists() and low.exists()

    def test_keeps_highest_bitrate_moves_the_rest(self, ctx):
        high = _make_archive_row(
            ctx, "high.flac", "Artist", "Album", "Title", bitrate=900_000, size_bytes=500
        )
        low = _make_archive_row(
            ctx, "low.m4a", "Artist", "Album", "Title", bitrate=128_000, size_bytes=200
        )
        _stage_duplicate_pair(ctx, "dup_test1", high, low)

        result = DupeResolverStage().execute(ctx)

        assert result.success is True
        assert result.files_changed == 1
        assert high.exists()  # keeper stays put
        assert not low.exists()  # loser moved out

        target = _moved(ctx, low)
        assert target.exists()

        keep_status = ctx.conn.execute(
            "SELECT status FROM duplicates WHERE file_path = ?", (str(high),)
        ).fetchone()["status"]
        archive_status = ctx.conn.execute(
            "SELECT status FROM duplicates WHERE file_path = ?", (str(low),)
        ).fetchone()["status"]
        assert keep_status == "keep"
        assert archive_status == "archive"

    def test_one_unbuildable_target_path_costs_one_file_not_the_stage(self, ctx, monkeypatch):
        """_target_path sat one line ABOVE the try/except that already
        isolated per-item OSErrors from the move. It does filesystem work
        (unique_path's exists() check), so it raises the same class of
        error -- and on 2026-09-03 a 388-byte artist name raised OSError 36
        there and aborted every remaining move, leaving the dedupe half
        done. A path that cannot be built should cost its own file only."""
        from musaeus.stages import dupe_resolver as dr

        good_hi = _make_archive_row(
            ctx, "g_hi.flac", "Good", "Album", "Keeper", bitrate=900_000, size_bytes=500
        )
        good_lo = _make_archive_row(
            ctx, "g_lo.m4a", "Good", "Album", "Keeper", bitrate=128_000, size_bytes=200
        )
        bad_hi = _make_archive_row(
            ctx, "b_hi.flac", "Bad", "Album", "Doomed", bitrate=900_000, size_bytes=500
        )
        bad_lo = _make_archive_row(
            ctx, "b_lo.m4a", "Bad", "Album", "Doomed", bitrate=128_000, size_bytes=200
        )
        _stage_duplicate_pair(ctx, "dup_bad", bad_hi, bad_lo)
        _stage_duplicate_pair(ctx, "dup_good", good_hi, good_lo)

        real = dr.trash.plan

        def explode(source, reserved=None):
            if Path(source).name == "b_lo.m4a":
                raise OSError(36, "File name too long")
            return real(source, reserved=reserved)

        monkeypatch.setattr(dr.trash, "plan", explode)

        result = DupeResolverStage().execute(ctx)

        # the poisoned file is counted and named, and nothing crashed
        assert result.files_errored == 1
        assert any("File name too long" in e for e in result.errors)
        assert bad_lo.exists(), "the file it could not place must be left alone"

        # and the unrelated group still got resolved -- the point of the fix
        assert not good_lo.exists(), "a later group must still be processed"
        assert good_hi.exists()

    def test_one_failed_move_does_not_revert_the_moves_that_worked(self, ctx, monkeypatch):
        """There is one commit, after every group. The per-item error handler
        called conn.rollback(), which is not scoped to the item -- it discards
        the whole uncommitted transaction.

        So a failure on file 41 reverted all 40 earlier archive updates while
        their files stayed physically moved: rows CATALOGUED, file_path
        pointing at sources that no longer exist, and a manifest on disk
        claiming all 40 moved. That is exactly the divergence the "row first,
        then the move" ordering (scope 4.25) exists to prevent."""

        pairs = []
        for tag in ("a", "b", "c"):
            hi = _make_archive_row(
                ctx, f"{tag}_hi.flac", f"Art{tag}", "Alb", "Ttl", bitrate=900_000, size_bytes=500
            )
            lo = _make_archive_row(
                ctx, f"{tag}_lo.m4a", f"Art{tag}", "Alb", "Ttl", bitrate=128_000, size_bytes=200
            )
            _stage_duplicate_pair(ctx, f"dup_{tag}", hi, lo)
            pairs.append((hi, lo))

        from musaeus import trash

        real_move = trash._move
        calls = {"n": 0}

        def flaky(src, dst):
            calls["n"] += 1
            if calls["n"] == 3:
                raise OSError(28, "No space left on device")
            return real_move(src, dst)

        # The move is trash.py's now: patch it there, not in the resolver.
        monkeypatch.setattr("musaeus.trash._move", flaky)
        result = DupeResolverStage().execute(ctx)

        assert result.files_errored == 1
        moved_rows = ctx.conn.execute(
            "SELECT COUNT(*) FROM archive WHERE status='DUPE_REVIEW'"
        ).fetchone()[0]
        assert moved_rows == 2, (
            f"{moved_rows} rows kept DUPE_REVIEW; the two successful moves must "
            "not be reverted by the third one failing"
        )

        # and the failed one is untouched on both sides
        still = ctx.conn.execute(
            "SELECT status FROM archive WHERE file_path = ?", (str(pairs[2][1]),)
        ).fetchone()
        assert still is not None and still["status"] == "CATALOGUED"
        assert pairs[2][1].exists(), "the file that could not move must stay put"

    def test_a_failed_move_does_not_delete_a_file_that_took_the_name(
        self, ctx, monkeypatch, tmp_path
    ):
        """plan() names a free path; another run can take it before execute().

        The old cleanup unlinked `target` whenever the source had not moved.
        With the name taken, that file belongs to another run or to a file
        manager, and the trash holds its only copy -- so the cleanup deleted
        a file this stage never moved. Only trash.py knows whether a copy is
        its own, and it takes that copy back itself.
        """
        from musaeus import trash
        from musaeus.stages import dupe_resolver as dr

        # Its own trash: the suite shares one XDG home, and a leftover would
        # make this test depend on what ran before it.
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
        keep = _make_archive_row(
            ctx, "name_hi.flac", "Art", "Alb", "Ttl", bitrate=900_000, size_bytes=500
        )
        lose = _make_archive_row(
            ctx, "name_lo.m4a", "Art", "Alb", "Ttl", bitrate=128_000, size_bytes=200
        )
        _stage_duplicate_pair(ctx, "dup_name", keep, lose)

        taken = trash.files_dir() / "name_lo.m4a"
        trash.files_dir().mkdir(parents=True)
        trash.info_dir().mkdir(parents=True)
        taken.write_bytes(b"another run's copy")
        info = trash.info_dir() / "name_lo.m4a.trashinfo"
        info.write_text("[Trash Info]\n", encoding="utf-8")

        real_plan = trash.plan

        def fixed_name(source, reserved=None):
            plan = real_plan(source, reserved=reserved)
            return trash.TrashPlan(original=plan.original, name="name_lo.m4a")

        monkeypatch.setattr(dr.trash, "plan", fixed_name)
        result = DupeResolverStage().execute(ctx)

        assert result.files_errored == 1
        assert taken.read_bytes() == b"another run's copy", "another file's trash copy was deleted"
        assert info.exists(), "another file's .trashinfo was deleted"
        assert lose.exists(), "the file that could not move must stay put"

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="Windows does not preserve the POSIX executable bit asserted here.",
    )
    def test_manifest_and_restore_script_written(self, ctx):
        high = _make_archive_row(
            ctx, "high.flac", "Artist", "Album", "Title", bitrate=900_000, size_bytes=500
        )
        low = _make_archive_row(
            ctx, "low.m4a", "Artist", "Album", "Title", bitrate=128_000, size_bytes=200
        )
        _stage_duplicate_pair(ctx, "dup_test2", high, low)

        DupeResolverStage().execute(ctx)

        review_dir = _move_log_dir(ctx)
        manifests = list(review_dir.glob("moved_manifest_*.csv"))
        scripts = list(review_dir.glob("restore_*.sh"))
        python_scripts = list(review_dir.glob("restore_*.py"))
        assert len(manifests) == 1
        assert len(scripts) == 1
        assert len(python_scripts) == 1
        assert scripts[0].stat().st_mode & 0o100  # executable bit set

        content = manifests[0].read_text(encoding="utf-8")
        assert "source,destination,group_id,duplicate_type" in content
        assert str(low) in content

    def test_restore_script_actually_reverses_the_move(self, ctx):
        high = _make_archive_row(
            ctx, "high.flac", "Artist", "Album", "Title", bitrate=900_000, size_bytes=500
        )
        low = _make_archive_row(
            ctx, "low.m4a", "Artist", "Album", "Title", bitrate=128_000, size_bytes=200
        )
        _stage_duplicate_pair(ctx, "dup_test3", high, low)

        DupeResolverStage().execute(ctx)
        assert not low.exists()

        review_dir = _move_log_dir(ctx)
        restore_script = next(review_dir.glob("restore_*.sh"))
        python_restore_script = restore_script.with_suffix(".py")
        moved_path = _moved(ctx, low)
        from musaeus import trash

        info_path = trash.info_path_for(moved_path)

        import subprocess

        if os.name == "nt":
            subprocess.run(
                [sys.executable, str(python_restore_script)], check=True, capture_output=True
            )
        else:
            python_run = subprocess.run(
                [sys.executable, str(python_restore_script)],
                check=True,
                capture_output=True,
                text=True,
            )
            assert "restored:" in python_run.stdout
            assert low.exists()
            assert not info_path.exists(), "the Python restore left its .trashinfo behind"
            low.replace(moved_path)
            info_path.write_text("[Trash Info]\n", encoding="utf-8")
            subprocess.run(["bash", str(restore_script)], check=True, capture_output=True)
            assert not info_path.exists(), "the bash restore left its .trashinfo behind"

        assert low.exists()  # back where it started

    def test_the_shell_restore_drops_a_per_device_trash_record(self, tmp_path):
        """The generated shell must find the info for a vault file's trash."""
        import shutil
        import subprocess

        from musaeus.stages.dupe_resolver import _MoveLog

        source = tmp_path / "vault" / "Projects" / "low.m4a"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"audio")
        trash_dir = tmp_path / "vault" / ".Trash-4242"
        destination = trash_dir / "files" / "low.m4a"
        destination.parent.mkdir(parents=True)
        info = trash_dir / "info" / "low.m4a.trashinfo"
        info.parent.mkdir()
        info.write_text("[Trash Info]\n", encoding="utf-8")

        log = _MoveLog(tmp_path / "run", tmp_path / "musaeus.db")
        log.before_move(str(source), str(destination))
        shutil.move(str(source), str(destination))
        assert log.restore_path is not None

        subprocess.run(["bash", str(log.restore_path)], check=True, capture_output=True)

        assert source.read_bytes() == b"audio"
        assert not destination.exists()
        assert not info.exists(), "the shell restore left the per-device record"


class TestDupeResolverCodecPriority:
    def test_lossless_kept_over_lossy_despite_lower_bitrate_number(self, ctx):
        """Regression test: bitrate alone is not a fair cross-codec
        comparison -- a highly-compressible lossless FLAC can report a
        LOWER bitrate number than a lossy file of the same audio,
        despite being the objectively better copy. Real scenario found
        live during this session's testing."""
        from musaeus.db import upsert_archive

        lossy = ctx.inbox / "lossy_high_number.m4a"
        lossy.parent.mkdir(parents=True, exist_ok=True)
        lossy_hash = _tone(lossy, "lossy")
        upsert_archive(
            ctx.conn,
            {
                "file_path": str(lossy),
                "audio_hash": lossy_hash,
                "status": "CATALOGUED",
                "artist": "Artist",
                "album": "Album",
                "title": "Title",
                "codec": "aac",
                "bitrate": 131_382,
                "size_bytes": 1000,
            },
        )

        lossless = ctx.inbox / "lossless_low_number.flac"
        _tone(lossless, "lossless")
        upsert_archive(
            ctx.conn,
            {
                "file_path": str(lossless),
                "audio_hash": _h("lossless"),
                "status": "CATALOGUED",
                "artist": "Artist",
                "album": "Album",
                "title": "Title",
                "codec": "flac",
                "bitrate": 129_200,
                "size_bytes": 900,
            },
        )
        ctx.conn.commit()

        _stage_duplicate_pair(ctx, "dup_codec_test", lossless, lossy)

        result = DupeResolverStage().execute(ctx)

        assert result.success is True
        assert lossless.exists()  # lossless kept, despite the lower bitrate number
        assert not lossy.exists()  # lossy moved to review, despite the higher bitrate number

        keep_status = ctx.conn.execute(
            "SELECT status FROM duplicates WHERE file_path = ?", (str(lossless),)
        ).fetchone()["status"]
        assert keep_status == "keep"


class TestDupeResolverArchiveRowFollowsFile:
    def test_archive_file_path_updated_to_new_location(self, ctx):
        """Regression test: the loser's archive row must follow the file
        to its new location, not just the duplicates table. Found via a
        full-chain dry run -- Canonicalize picked up a DupeResolver-
        relocated row still pointing at the old (now-empty) path and
        errored on 'file missing on disk'."""
        high = _make_archive_row(
            ctx, "high.flac", "Artist", "Album", "Title", bitrate=900_000, size_bytes=500
        )
        low = _make_archive_row(
            ctx, "low.m4a", "Artist", "Album", "Title", bitrate=128_000, size_bytes=200
        )
        _stage_duplicate_pair(ctx, "dup_followpath", high, low)

        DupeResolverStage().execute(ctx)

        target = _moved(ctx, low)
        row = ctx.conn.execute(
            "SELECT file_path, status FROM archive WHERE id = (SELECT id FROM archive WHERE file_path = ?)",
            (str(target),),
        ).fetchone()
        assert row is not None, "no archive row found at the new location"
        assert row["file_path"] == str(target)
        assert row["status"] == "DUPE_REVIEW"

        # And the OLD path must have no row left claiming CATALOGUED status
        # (which is what would make Canonicalize/Forge/etc pick it up again).
        stale = ctx.conn.execute(
            "SELECT status FROM archive WHERE file_path = ?", (str(low),)
        ).fetchone()
        assert stale is None  # no row at the old path anymore


class TestALoneCopyOfAnotherGroup:
    """2026-10-25 (Prince "Sign O' The Times"): a NEAR group had lost its
    partner's row; the lone library copy was taken for an incoming CROSS_BATCH
    duplicate and moved to review with no keeper -- the song's last copy."""

    def _lone(self, ctx):
        lib = _make_archive_row(ctx, "lib/sign.m4a", "Prince", "Sign O' The Times",
                                "Sign O' The Times (Edit)", 900_000, 900)  # fmt: skip
        ctx.conn.execute(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, audio_hash) "
            "VALUES ('near_x', ?, 'NEAR', 0.93, 'r', (SELECT audio_hash FROM archive WHERE file_path = ?))",
            (str(lib), str(lib)),
        )
        ctx.conn.commit()
        return lib

    def test_it_is_never_moved(self, ctx):
        lib = self._lone(ctx)
        DupeResolverStage().execute(ctx)
        assert lib.exists()
        status = ctx.conn.execute(
            "SELECT status FROM duplicates WHERE group_id = 'near_x'"
        ).fetchone()[0]
        assert status == "stale", "closed, so the pair is judged again when found"

    def test_the_preview_agrees(self, ctx):
        self._lone(ctx)
        actions, _ = DupeResolverStage.plan_actions(ctx.conn, ctx.config)
        assert actions == []


class TestDupeResolverCrossBatchGroup:
    def test_lone_cross_batch_member_moves_no_keeper_needed(self, ctx):
        """A CROSS_BATCH group has exactly one member in THIS batch's
        duplicates table -- the incoming file. There's no in-batch
        keeper to compare against; the incoming file simply moves."""
        incoming = _make_archive_row(
            ctx,
            "incoming.m4a",
            "New Artist",
            "New Album",
            "New Title",
            bitrate=256_000,
            size_bytes=300,
        )
        ctx.conn.execute(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, audio_hash) "
            "VALUES (?, ?, 'CROSS_BATCH', 1.0, ?, (SELECT audio_hash FROM archive WHERE file_path = ?))",
            ("crossdupe_abc", str(incoming), ctx.run_id, str(incoming)),
        )
        ctx.conn.commit()

        result = DupeResolverStage().execute(ctx)

        assert result.success is True
        assert result.files_changed == 1
        assert not incoming.exists()
        target = _moved(ctx, incoming)
        assert target.exists()


class TestDupeResolverIdempotency:
    def test_already_resolved_group_not_touched_again(self, ctx):
        high = _make_archive_row(
            ctx, "high.flac", "Artist", "Album", "Title", bitrate=900_000, size_bytes=500
        )
        low = _make_archive_row(
            ctx, "low.m4a", "Artist", "Album", "Title", bitrate=128_000, size_bytes=200
        )
        _stage_duplicate_pair(ctx, "dup_test4", high, low)

        first = DupeResolverStage().execute(ctx)
        assert first.files_changed == 1

        second = DupeResolverStage().execute(ctx)
        assert second.files_processed == 0  # nothing pending anymore


class TestDupeResolverErrorHandling:
    def test_missing_file_reported_not_crash(self, ctx):
        high = _make_archive_row(
            ctx, "high.flac", "Artist", "Album", "Title", bitrate=900_000, size_bytes=500
        )
        low_path = ctx.inbox / "vanished.m4a"  # never actually created
        from musaeus.db import upsert_archive

        upsert_archive(
            ctx.conn,
            {
                "file_path": str(low_path),
                "audio_hash": "pcm:" + str(low_path),
                "status": "CATALOGUED",
                "artist": "Artist",
                "album": "Album",
                "title": "Title",
                "bitrate": 64_000,
                "size_bytes": 100,
            },
        )
        ctx.conn.commit()
        _stage_duplicate_pair(ctx, "dup_test5", high, low_path)

        result = DupeResolverStage().execute(ctx)

        assert result.files_errored == 1
        assert any("missing on disk" in e for e in result.errors)

    def test_missing_file_already_resolved_by_prior_run_is_skipped_not_errored(self, ctx):
        """Regression test for the 2026-08-18 finding: 422 duplicates-table
        rows stuck 'pending' forever because a file staged into more than
        one group across *separate runs* (not covered by the within-run
        already_moved dict) gets its first group's move recorded in the
        events log, but a second, later-created group for the same
        original path is left permanently 'pending' -- re-erroring on the
        same already-moved file every future run. Simulates that exact
        state: a duplicates row pointing at a path that's gone, plus a
        DUPE_MOVED_FOR_REVIEW event proving a prior run already handled it."""
        high = _make_archive_row(
            ctx, "high.flac", "Artist", "Album", "Title", bitrate=900_000, size_bytes=500
        )
        already_moved_source = ctx.inbox / "already_moved.m4a"  # never created --
        # simulates a file a PRIOR run already physically relocated.
        ctx.conn.execute(
            "INSERT INTO events (run_id, event_type, file_path, old_value, new_value, stage) "
            "VALUES ('prior_run', 'DUPE_MOVED_FOR_REVIEW', ?, ?, ?, 'dupe_resolver')",
            (
                str(already_moved_source) + ".moved",
                str(already_moved_source),
                str(already_moved_source) + ".moved",
            ),
        )
        ctx.conn.commit()
        from musaeus.db import upsert_archive

        upsert_archive(
            ctx.conn,
            {
                "file_path": str(already_moved_source),
                "audio_hash": "pcm:" + str(already_moved_source),
                "status": "CATALOGUED",
                "artist": "Artist",
                "album": "Album",
                "title": "Title",
                "bitrate": 64_000,
                "size_bytes": 100,
            },
        )
        ctx.conn.commit()
        _stage_duplicate_pair(ctx, "dup_stale_pending", high, already_moved_source)

        result = DupeResolverStage().execute(ctx)

        assert result.files_errored == 0
        assert not any("missing on disk" in e for e in result.errors)
        assert any("already resolved by a prior run" in n for n in result.notes)

        status = ctx.conn.execute(
            "SELECT status FROM duplicates WHERE group_id = ? AND file_path = ?",
            ("dup_stale_pending", str(already_moved_source)),
        ).fetchone()[0]
        assert status == "archive"


class TestDupeResolverManifestEnrichment:
    def test_manifest_includes_kept_and_moved_codec_bitrate(self, ctx):
        """Grey's explicit ask (2026-08-12): the manifest CSV must show
        the actual codec/bitrate signal behind each decision per row,
        not just the decision itself -- otherwise reviewing a group
        means manually joining archive.codec/bitrate by hand."""
        from musaeus.db import upsert_archive

        keep = ctx.inbox / "keep.flac"
        keep.parent.mkdir(parents=True, exist_ok=True)
        _tone(keep, "keep")
        upsert_archive(
            ctx.conn,
            {
                "file_path": str(keep),
                "audio_hash": _h("keep"),
                "status": "CATALOGUED",
                "artist": "Artist",
                "album": "Album",
                "title": "Title",
                "codec": "flac",
                "bitrate": 900_000,
                "size_bytes": 900,
            },
        )
        lose = ctx.inbox / "lose.mp3"
        lose_hash = _tone(lose, "lose")
        upsert_archive(
            ctx.conn,
            {
                "file_path": str(lose),
                "audio_hash": lose_hash,
                "status": "CATALOGUED",
                "artist": "Artist",
                "album": "Album",
                "title": "Title",
                "codec": "mp3",
                "bitrate": 128_000,
                "size_bytes": 300,
            },
        )
        ctx.conn.commit()
        _stage_duplicate_pair(ctx, "dup_enrich_test", keep, lose)

        DupeResolverStage().execute(ctx)

        manifest = next((_move_log_dir(ctx)).glob("moved_manifest_*.csv"))
        content = manifest.read_text(encoding="utf-8")
        header = content.splitlines()[0]
        assert header == (
            "source,destination,group_id,duplicate_type,"
            "moved_codec,moved_bitrate,kept_path,kept_codec,kept_bitrate"
        )
        data_line = content.splitlines()[1]
        assert str(lose) in data_line
        assert "mp3" in data_line
        assert "128000" in data_line
        assert str(keep) in data_line
        assert "flac" in data_line
        assert "900000" in data_line


class TestDupeResolverLiveExactHashCluster:
    """Regression test for the 2026-08-12 incident: `musaeus dedupe
    --auto`/manual review only ever flips duplicates.status -- it never
    moves a file, and duplicates.file_path goes stale once a file is
    later finalized. Confirmed in the real vault: 6,434 EXACT-type
    duplicates rows had a stale 'archive' decision that was never
    enforced, producing thousands of literal duplicate files sitting
    side by side in ALAC-Library. These tests prove DupeResolver now
    catches live audio_hash collisions among CATALOGUED rows directly,
    with NO corresponding duplicates-table entry at all -- the exact
    shape of the real bug, not a fixture that assumes the old (broken)
    detection path would have caught it."""

    def test_catches_hash_collision_with_no_duplicates_table_row(self, ctx):
        from musaeus.db import upsert_archive

        keep = ctx.inbox / "keeper.flac"
        keep.parent.mkdir(parents=True, exist_ok=True)
        # H3: the resolver asks the file now, so the collision is real audio.
        shared = _tone(keep)
        upsert_archive(
            ctx.conn,
            {
                "file_path": str(keep),
                "status": "CATALOGUED",
                "artist": "Artist",
                "album": "Album",
                "title": "Title",
                "codec": "alac",
                "bitrate": 900_000,
                "size_bytes": 900,
                "audio_hash": shared,
            },
        )
        stale_dupe = ctx.inbox / "already_finalized_duplicate.m4a"
        _tone(stale_dupe)
        upsert_archive(
            ctx.conn,
            {
                "file_path": str(stale_dupe),
                "status": "CATALOGUED",
                "artist": "Artist",
                "album": "Album",
                "title": "Title",
                "codec": "alac",
                "bitrate": 300_000,
                "size_bytes": 300,
                "audio_hash": shared,
            },
        )
        ctx.conn.commit()
        # Deliberately NOT inserting any row into `duplicates` -- this is
        # the exact shape of the real bug: nothing in the duplicates
        # table points at these two rows at all anymore.

        result = DupeResolverStage().execute(ctx)

        assert result.success is True
        assert result.files_changed == 1
        assert keep.exists()  # higher-bitrate copy kept in place
        assert not stale_dupe.exists()  # lower-bitrate copy moved out

        row = ctx.conn.execute(
            "SELECT status, file_path FROM archive WHERE file_path = ?", (str(keep),)
        ).fetchone()
        assert row["status"] == "CATALOGUED"  # keeper untouched

        moved_row = ctx.conn.execute(
            "SELECT status FROM archive WHERE file_path LIKE ?",
            (f"%{stale_dupe.stem}%",),
        ).fetchone()
        assert moved_row is None or moved_row["status"] != "CATALOGUED"

    def test_a_row_whose_path_holds_another_recording_is_not_an_exact_twin(self, ctx):
        """H3, audit 2026-12-01.

        The cluster is built from `archive.audio_hash`, and a row can carry the
        arrival's hash while a different recording sits at its path -- the
        measured case was a row claiming `26a6a7f2…` over an 880 Hz file, with
        the arrival really `26a6a7f2…`. The pair looked identical, the arrival
        was moved to review as the loser, and the 30-day hold deleted it: the
        library kept a row for a song it no longer had.
        """
        from musaeus.db import upsert_archive

        arrival = ctx.inbox / "arrival.flac"
        shared = _tone(arrival, "wanted")
        stale = ctx.inbox / "stale_row.flac"
        _tone(stale, "other")  # the file is NOT the audio its row claims
        for path, title in ((stale, "Title"), (arrival, "Title")):
            upsert_archive(
                ctx.conn,
                {
                    "file_path": str(path),
                    "status": "CATALOGUED",
                    "artist": "Artist",
                    "album": "Album",
                    "title": title,
                    "codec": "alac",
                    "bitrate": 900_000,
                    "audio_hash": shared,
                },
            )
        ctx.conn.commit()

        result = DupeResolverStage().execute(ctx)

        assert arrival.exists(), "the last copy was moved into the hold"
        assert stale.exists()
        assert result.files_changed == 0
        assert any("not the recording" in e for e in result.errors), result.notes
        assert result.success is False, "an identity refusal was reported as OK"

    def test_an_exact_group_does_not_move_a_copy_when_a_file_holds_another_recording(self, ctx):
        """CodeRabbit, #358: Source 1 moved before Source 2's check could see it.

        Both rows claim one hash, so `_mismatch` passes -- a row rewritten from
        disk (`rebuild-from-disk --replace`) leaves them equal while the file
        holds another recording. The high-bitrate copy was then the keeper and
        the only valid copy was moved to review.
        """
        from musaeus.db import upsert_archive

        valid = ctx.inbox / "valid.flac"
        h = _tone(valid, "wanted")
        replaced = ctx.inbox / "replaced.flac"
        _tone(replaced, "other")  # the file is NOT the audio its row claims
        for path, bitrate in ((valid, 900_000), (replaced, 1_600_000)):
            upsert_archive(
                ctx.conn,
                {
                    "file_path": str(path),
                    "status": "CATALOGUED",
                    "artist": "Artist",
                    "album": "Album",
                    "title": "Title",
                    "codec": "alac",
                    "bitrate": bitrate,
                    "audio_hash": h,
                },
            )
        ctx.conn.executemany(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, status, audio_hash) "
            "VALUES ('dup_exact', ?, 'EXACT', 'pending', ?)",
            [(str(valid), h), (str(replaced), h)],
        )
        ctx.conn.commit()

        actions, _ = DupeResolverStage.plan_actions(ctx.conn, ctx.config)
        assert actions == [], "the preview showed a move the run refuses"

        result = DupeResolverStage().execute(ctx)

        assert valid.exists(), "the valid copy was moved out by Source 1"
        assert result.files_changed == 0
        assert any("not the recording" in e for e in result.errors), result.errors
        assert result.success is False, "an identity refusal was reported as OK"

    def test_ignores_catalogued_rows_with_distinct_hashes(self, ctx):
        """Sanity guard: two different, non-duplicate files must never
        be treated as a cluster just because they're both CATALOGUED."""
        from musaeus.db import upsert_archive

        a = ctx.inbox / "song_a.flac"
        a.parent.mkdir(parents=True, exist_ok=True)
        a.write_bytes(b"X" * 900)
        upsert_archive(
            ctx.conn,
            {
                "file_path": str(a),
                "status": "CATALOGUED",
                "artist": "Artist",
                "album": "Album",
                "title": "Song A",
                "codec": "flac",
                "bitrate": 900_000,
                "size_bytes": 900,
                "audio_hash": "hash_a",
            },
        )
        b = ctx.inbox / "song_b.flac"
        b.write_bytes(b"Y" * 900)
        upsert_archive(
            ctx.conn,
            {
                "file_path": str(b),
                "status": "CATALOGUED",
                "artist": "Artist",
                "album": "Album",
                "title": "Song B",
                "codec": "flac",
                "bitrate": 900_000,
                "size_bytes": 900,
                "audio_hash": "hash_b",
            },
        )
        ctx.conn.commit()

        result = DupeResolverStage().execute(ctx)

        assert result.files_processed == 0
        assert a.exists()
        assert b.exists()

    def test_ignores_rows_already_quarantined(self, ctx):
        """A row already at status='DUPE_REVIEW' (already resolved,
        whether by this stage or a prior pass) must not be re-clustered
        just because it happens to share an audio_hash with something
        still CATALOGUED."""
        from musaeus.db import upsert_archive

        keep = ctx.inbox / "keeper2.flac"
        keep.parent.mkdir(parents=True, exist_ok=True)
        keep.write_bytes(b"X" * 900)
        upsert_archive(
            ctx.conn,
            {
                "file_path": str(keep),
                "status": "CATALOGUED",
                "artist": "Artist",
                "album": "Album",
                "title": "Title",
                "codec": "alac",
                "bitrate": 900_000,
                "size_bytes": 900,
                "audio_hash": "already_handled_hash",
            },
        )
        already_moved = _trash() / "old.m4a"
        already_moved.parent.mkdir(parents=True, exist_ok=True)
        upsert_archive(
            ctx.conn,
            {
                "file_path": str(already_moved),
                "status": "DUPE_REVIEW",
                "artist": "Artist",
                "album": "Album",
                "title": "Title",
                "codec": "alac",
                "bitrate": 300_000,
                "size_bytes": 300,
                "audio_hash": "already_handled_hash",
            },
        )
        ctx.conn.commit()

        result = DupeResolverStage().execute(ctx)

        assert result.files_processed == 0
        assert keep.exists()


class TestDupeResolverDryRun:
    def test_dry_run_makes_no_changes(self, ctx_dry):
        high = _make_archive_row(
            ctx_dry, "high.flac", "Artist", "Album", "Title", bitrate=900_000, size_bytes=500
        )
        low = _make_archive_row(
            ctx_dry, "low.m4a", "Artist", "Album", "Title", bitrate=128_000, size_bytes=200
        )
        _stage_duplicate_pair(ctx_dry, "dup_test6", high, low)

        result = DupeResolverStage().execute(ctx_dry)

        assert result.dry_run is True
        assert result.files_changed == 1
        assert low.exists()  # nothing actually moved
        assert high.exists()

        review_dir = _move_log_dir(ctx_dry)
        assert not review_dir.exists() or not list(review_dir.glob("*.csv"))

        status = ctx_dry.conn.execute(
            "SELECT status FROM duplicates WHERE file_path = ?", (str(low),)
        ).fetchone()["status"]
        assert status == "pending"  # unchanged


class TestDuplicateHandlingReview:
    """MUSAEUS_DUPLICATE_HANDLING=review leaves copies in place for the desktop app."""

    def test_pending_group_is_parked_and_no_file_moves(self, ctx, monkeypatch):
        monkeypatch.setenv("MUSAEUS_DUPLICATE_HANDLING", "review")
        high = _make_archive_row(
            ctx, "high.flac", "Artist", "Album", "Title", bitrate=900_000, size_bytes=500
        )
        low = _make_archive_row(
            ctx, "low.m4a", "Artist", "Album", "Title", bitrate=128_000, size_bytes=200
        )
        _stage_duplicate_pair(ctx, "dup_review", high, low)

        result = DupeResolverStage().execute(ctx)

        assert result.success is True
        assert result.files_changed == 0
        assert high.exists() and low.exists()
        statuses = [
            r["status"]
            for r in ctx.conn.execute(
                "SELECT status FROM duplicates WHERE group_id = ? ORDER BY id", ("dup_review",)
            )
        ]
        assert statuses == ["review", "review"]
        low_row = ctx.conn.execute(
            "SELECT status, file_path FROM archive WHERE file_path = ?", (str(low),)
        ).fetchone()
        assert low_row["status"] == "CATALOGUED"
        assert low_row["file_path"] == str(low)
        assert not ctx.conn.execute(
            "SELECT 1 FROM events WHERE event_type = 'DUPE_MOVED_FOR_REVIEW' AND old_value = ?",
            (str(low),),
        ).fetchone()
        assert any("parked for review" in note for note in result.notes)

    def test_dry_run_in_review_mode_writes_nothing(self, ctx_dry, monkeypatch):
        monkeypatch.setenv("MUSAEUS_DUPLICATE_HANDLING", "review")
        high = _make_archive_row(
            ctx_dry, "high.flac", "Artist", "Album", "Title", bitrate=900_000, size_bytes=500
        )
        low = _make_archive_row(
            ctx_dry, "low.m4a", "Artist", "Album", "Title", bitrate=128_000, size_bytes=200
        )
        _stage_duplicate_pair(ctx_dry, "dup_review_dry", high, low)

        result = DupeResolverStage().execute(ctx_dry)

        assert result.dry_run is True
        assert result.files_changed == 0
        assert high.exists() and low.exists()
        statuses = [
            r["status"]
            for r in ctx_dry.conn.execute(
                "SELECT status FROM duplicates WHERE group_id = ?", ("dup_review_dry",)
            )
        ]
        assert statuses == ["pending", "pending"]
        assert any("DRY RUN" in note for note in result.notes)

    def test_the_preview_names_no_moves_in_review_mode(self, ctx, monkeypatch):
        monkeypatch.setenv("MUSAEUS_DUPLICATE_HANDLING", "review")
        high = _make_archive_row(
            ctx, "high.flac", "Artist", "Album", "Title", bitrate=900_000, size_bytes=500
        )
        low = _make_archive_row(
            ctx, "low.m4a", "Artist", "Album", "Title", bitrate=128_000, size_bytes=200
        )
        _stage_duplicate_pair(ctx, "dup_review_preview", high, low)

        actions, reason = DupeResolverStage.plan_actions(ctx.conn, ctx.config)

        assert actions == []
        assert "review" in reason
        assert high.exists() and low.exists()

    def test_a_live_exact_cluster_is_not_moved_in_review_mode(self, ctx, monkeypatch):
        from musaeus.db import upsert_archive

        monkeypatch.setenv("MUSAEUS_DUPLICATE_HANDLING", "review")
        first = ctx.inbox / "one.flac"
        first.parent.mkdir(parents=True, exist_ok=True)
        shared = _tone(first)
        second = ctx.inbox / "two.m4a"
        _tone(second)
        for path, bitrate in ((first, 900_000), (second, 300_000)):
            upsert_archive(
                ctx.conn,
                {
                    "file_path": str(path),
                    "status": "CATALOGUED",
                    "artist": "Artist",
                    "album": "Album",
                    "title": "Title",
                    "codec": "alac",
                    "bitrate": bitrate,
                    "size_bytes": bitrate,
                    "audio_hash": shared,
                },
            )
        ctx.conn.commit()

        result = DupeResolverStage().execute(ctx)

        assert result.success is True
        assert result.files_changed == 0
        assert first.exists() and second.exists()
        assert (
            ctx.conn.execute(
                "SELECT COUNT(*) FROM archive WHERE status = 'CATALOGUED'",
            ).fetchone()[0]
            == 2
        )
        assert any("left in place" in note for note in result.notes)


class TestDupeResolverOverlappingGroups:
    """Reproduces the 2026-08-14 real-run failure: a single physical file
    staged as a loser in more than one duplicates-table group (e.g. flagged
    independently by both the EXACT/NEAR detector and the CROSS_BATCH
    detector -- the same underlying file, two different group_ids). Before
    the fix, the second group to reach that file found its own snapshot of
    duplicates.file_path pointing at a path the first group had already
    moved, and misreported a legitimate prior move as "file missing on
    disk" (51,310 errors in the real run, ~19,000 of them exactly this)."""

    def test_second_group_referencing_same_file_is_skipped_not_errored(self, ctx):
        high = _make_archive_row(
            ctx, "high.flac", "Artist", "Album", "Title", bitrate=900_000, size_bytes=500
        )
        low = _make_archive_row(
            ctx, "low.m4a", "Artist", "Album", "Title", bitrate=128_000, size_bytes=200
        )
        # low is staged as a loser in TWO different groups -- the real-world
        # shape of a file independently flagged by two detectors.
        _stage_duplicate_pair(ctx, "dup_group_a", high, low)
        ctx.conn.execute(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, audio_hash) "
            "VALUES (?, ?, ?, 1.0, ?, (SELECT audio_hash FROM archive WHERE file_path = ?))",
            ("dup_group_b", str(low), "CROSS_BATCH", ctx.run_id, str(low)),
        )
        ctx.conn.commit()

        result = DupeResolverStage().execute(ctx)

        assert result.files_changed == 1  # moved exactly once
        assert result.files_errored == 0  # NOT reported as "file missing on disk"
        assert not low.exists()  # actually moved
        assert high.exists()  # the keeper stays

    def test_a_file_kept_by_one_group_is_not_moved_as_anothers_loser(self, ctx):
        """The gap `already_moved` never closed.

        Overlapping groups reached contradictory verdicts on the same file
        and nothing reconciled them: measured on the live vault 2026-08-31,
        2,918 NEAR files sit in more than one group, and "Al Green - Let's
        Stay Together" is `keep` in near_f122326e and `archive` in
        near_2231ee82 simultaneously. Which verdict won was decided by
        whichever group happened to be processed last.

        `already_moved` only suppressed the misleading "file missing on
        disk" error when a later group met an earlier group's move. It did
        not stop that group deciding to move a file an earlier group had
        chosen to keep -- it made the wrong outcome quiet rather than
        preventing it.

        Groups are now merged into connected components before resolution,
        so one keeper serves the whole component and the contradiction is
        unrepresentable rather than merely unlikely.
        """
        best = _make_archive_row(
            ctx, "best.flac", "Artist", "Album", "Title", bitrate=900_000, size_bytes=500
        )
        middle = _make_archive_row(
            ctx, "middle.m4a", "Artist", "Album", "Title", bitrate=500_000, size_bytes=300
        )
        worst = _make_archive_row(
            ctx, "worst.m4a", "Artist", "Album", "Title", bitrate=128_000, size_bytes=200
        )
        # middle LOSES to best in one group and WINS over worst in another.
        # Resolved per-group, group two keeps a file group one just moved.
        _stage_duplicate_pair(ctx, "grp_one", best, middle)
        _stage_duplicate_pair(ctx, "grp_two", middle, worst)

        result = DupeResolverStage().execute(ctx)

        assert best.exists(), "the component's single best copy must survive"
        assert not middle.exists(), "middle loses to best and must move"
        assert not worst.exists(), "worst loses to best and must move"
        assert result.files_errored == 0
        assert result.files_changed == 2, "exactly the two non-keepers move"


class TestOriginalTrumpsRemaster:
    """Grey's rule, 2026-08-21: a remaster and its original are the SAME
    song for grouping, but when one must be kept the original wins."""

    def _m(self, **kw):
        base = {"codec": "alac", "bitrate": 1000, "size_bytes": 1000, "title": "", "album": ""}
        base.update(kw)
        return base

    def test_original_beats_remaster(self):
        original = self._m(title="A Monday Date")
        remaster = self._m(title="A Monday Date (Remastered)")
        assert sorted([remaster, original], key=_keeper_sort_key)[0] is original

    def test_reissue_marker_read_from_album_too(self):
        # The marker lands in whichever field the source used.
        original = self._m(title="Song", album="Greatest Hits")
        remaster = self._m(title="Song", album="Chicago High Life (2013 Remaster)")
        assert sorted([remaster, original], key=_keeper_sort_key)[0] is original

    def test_lossless_remaster_still_beats_lossy_original(self):
        """Codec outranks the reissue rule deliberately.

        The preference is about which *release* to keep, not a licence to
        keep a worse file -- a lossless remaster is a better artifact than
        a lossy original.
        """
        lossy_original = self._m(codec="aac", title="Song")
        lossless_remaster = self._m(codec="alac", title="Song (Remastered)")
        assert (
            sorted([lossy_original, lossless_remaster], key=_keeper_sort_key)[0]
            is lossless_remaster
        )

    def test_reissue_outranks_bitrate(self):
        """A remaster is often louder and larger without being wanted."""
        original = self._m(title="Song", bitrate=900)
        remaster = self._m(title="Song (Remaster)", bitrate=1500)
        assert sorted([remaster, original], key=_keeper_sort_key)[0] is original

    def test_plain_titles_unaffected(self):
        a = self._m(title="Song", bitrate=1200)
        b = self._m(title="Song", bitrate=800)
        assert sorted([b, a], key=_keeper_sort_key)[0] is a


class TestStudioOverLive:
    """Grey's third keeper rule, confirmed 2026-08-22.

    Full order: (1) lossless over lossy, (2) original over remaster when
    both are the same codec, (3) studio over live when both are the same
    codec AND type. Each rank only decides groups the ranks above it tie
    on -- which is why a live original still beats a studio remaster.
    """

    def _m(self, **kw):
        base = {"codec": "alac", "bitrate": 1000, "size_bytes": 1000, "title": "", "album": ""}
        base.update(kw)
        return base

    def test_studio_beats_live_all_else_equal(self):
        studio = self._m(title="Stormy Monday")
        live = self._m(title="Stormy Monday (live at Fillmore East)")
        assert sorted([live, studio], key=_keeper_sort_key)[0] is studio

    def test_live_marker_read_from_album_too(self):
        studio = self._m(title="Layla", album="Layla and Other Assorted Love Songs")
        live = self._m(title="Layla", album="Unplugged")
        assert sorted([live, studio], key=_keeper_sort_key)[0] is studio

    def test_studio_beats_live_even_when_the_live_copy_is_lossless(self):
        """Grey, 2026-10-22: studio over live, above sound quality ("yes").
        Until then the codec came first and a lossless live take won."""
        lossy_studio = self._m(codec="aac", title="Song")
        lossless_live = self._m(codec="alac", title="Song (Live)")
        assert sorted([lossy_studio, lossless_live], key=_keeper_sort_key)[0] is lossy_studio

    def test_studio_remaster_beats_live_original(self):
        """Grey's keep rule (2026-10-03, keep_rule.py): studio/live is step 2,
        original/remaster step 3 -- "placed after studio/live: 'keep this'".

        The resolver ranked reissue above live until 2026-10-05, when it was
        made to use the keep rule; this test asserted that older order.
        """
        live_original = self._m(title="Song (Live)")
        studio_remaster = self._m(title="Song (Remastered)")
        assert sorted([live_original, studio_remaster], key=_keeper_sort_key)[0] is studio_remaster

    def test_studio_wins_before_bitrate_is_considered(self):
        """A louder, larger live take must not outrank the studio cut."""
        studio = self._m(title="Song", bitrate=900)
        live = self._m(title="Song (Live)", bitrate=1500)
        assert sorted([live, studio], key=_keeper_sort_key)[0] is studio

    def test_plain_titles_unaffected(self):
        hi = self._m(title="Song", bitrate=1200)
        lo = self._m(title="Song", bitrate=800)
        assert sorted([lo, hi], key=_keeper_sort_key)[0] is hi


class TestOrderingAndRelocation:
    """Two defects found by a five-file test batch on 2026-08-25.

    The stage moved the loser and then wrote its row, so a failed write
    left the file relocated and the row pointing nowhere (scope §4.25).

    And it treated any missing source as lost, recognising a prior move
    only when *this stage* had recorded it. A file relocated by another
    stage -- ClassicalComposer refiling under a composer, a manual
    restore -- reads identically from here, and five such rows failed the
    whole stage with rc=1 while every one of the files sat safely on disk.
    """

    def test_a_failed_move_leaves_the_row_untouched(self, ctx, monkeypatch):
        keeper = _make_archive_row(ctx, "keep.m4a", "A", "Al", "Song", 900, 900)
        loser = _make_archive_row(ctx, "lose.m4a", "A", "Al", "Song", 100, 100)
        _stage_duplicate_pair(ctx, "grp1", keeper, loser)

        def boom(*a, **k):
            raise OSError("disk full")

        monkeypatch.setattr("musaeus.trash._move", boom)

        DupeResolverStage().run(ctx)

        status = ctx.conn.execute(
            "SELECT status FROM archive WHERE file_path = ?", (str(loser),)
        ).fetchone()["status"]
        assert status == "CATALOGUED", "the row must not claim a move that failed"
        assert loser.exists()

    def test_a_file_relocated_by_another_stage_is_skipped_not_failed(self, ctx):
        keeper = _make_archive_row(ctx, "keep2.m4a", "B", "Al", "Song", 900, 900)
        loser = _make_archive_row(ctx, "lose2.m4a", "B", "Al", "Song", 100, 100)
        _stage_duplicate_pair(ctx, "grp2", keeper, loser)

        # another stage moved it, recorded under its own event type
        moved_to = ctx.inbox / "elsewhere.m4a"
        loser.rename(moved_to)
        ctx.conn.execute(
            "INSERT INTO events (run_id,event_type,file_path,old_value,new_value,stage,note) "
            "VALUES (?,?,?,?,?,?,?)",
            ("x", "ARTIST_SET_TO_COMPOSER", str(moved_to), str(loser), str(moved_to), "other", ""),
        )
        ctx.conn.commit()

        result = DupeResolverStage().run(ctx)

        assert result.files_errored == 0, "a relocated file is not a lost file"
        assert any("relocated by another stage" in n for n in result.notes)

    def test_a_stale_row_with_no_archive_record_is_skipped_not_failed(self, ctx):
        """A duplicates-table entry naming a path the library no longer
        tracks is stale history — an old INBOX path from before ingest
        moved the file, or one already handled. Not a lost file.

        Safe to key on the missing archive row: a genuinely lost file KEEPS
        its row pointing at the gone path, and doctor's "rows with a missing
        file" check is what catches that.
        """
        keeper = _make_archive_row(ctx, "keep3.m4a", "C", "Al", "Song", 900, 900)
        loser = _make_archive_row(ctx, "lose3.m4a", "C", "Al", "Song", 100, 100)
        _stage_duplicate_pair(ctx, "grp3", keeper, loser)

        # the library stopped tracking that path entirely, and the file is gone
        ctx.conn.execute("DELETE FROM archive WHERE file_path = ?", (str(loser),))
        ctx.conn.commit()
        loser.unlink()

        result = DupeResolverStage().run(ctx)

        assert result.files_errored == 0
        assert any("no archive row for this path" in n for n in result.notes)

    def test_a_genuinely_lost_file_still_errors(self, ctx):
        """The row survives, so this must NOT be swallowed as stale."""
        keeper = _make_archive_row(ctx, "keep4.m4a", "D", "Al", "Song", 900, 900)
        loser = _make_archive_row(ctx, "lose4.m4a", "D", "Al", "Song", 100, 100)
        _stage_duplicate_pair(ctx, "grp4", keeper, loser)

        loser.unlink()  # file gone, archive row intact

        result = DupeResolverStage().run(ctx)

        assert result.files_errored == 1
        assert any("file missing on disk" in e for e in result.errors)


class TestNoFileAppearsInTwoComponents:
    """The invariant `_connected_groups` exists to establish, stated directly.

    A review CSV built from raw `duplicates` group_ids -- rather than from
    components -- can list one path in two groups, and then a reviewer's two
    rulings for that path can disagree. That happened on 2026-09-06: a
    170-group CSV listed 57 paths twice, 23 of them ended up carrying both
    DELETE and KEEP, the apply honoured both in sequence, and it reported
    zero errors while leaving 6 catalogued rows pointing at files it had
    just deleted.

    The pipeline was never wrong here -- `_connected_groups` had merged
    those groups since 2026-08-31. The CSV bypassed it. This test names the
    property so that anyone building a review artifact can grep for it and
    find the one function they must route through.
    """

    def _stage(self, ctx, group_id, *paths):
        for p in paths:
            ctx.conn.execute(
                "INSERT INTO duplicates (group_id, file_path, duplicate_type, status, audio_hash) "
                "VALUES (?,?,?,'pending', (SELECT audio_hash FROM archive WHERE file_path = ?))",
                (group_id, str(p), "NEAR", str(p)),
            )
        ctx.conn.commit()

    def test_a_path_shared_by_two_groups_yields_one_component(self, ctx, tmp_path):
        a, b, c = (tmp_path / n for n in ("a.m4a", "b.m4a", "c.m4a"))
        self._stage(ctx, "g1", a, b)
        self._stage(ctx, "g2", b, c)  # b is in both
        comps = _connected_groups(ctx.conn, ["g1", "g2"])
        assert len(comps) == 1, f"g1 and g2 share b and must merge; got {comps}"

    def test_no_path_can_reach_two_components(self, ctx, tmp_path):
        """The property itself: across every component, each path once."""
        paths = {n: tmp_path / f"{n}.m4a" for n in "abcdef"}
        self._stage(ctx, "g1", paths["a"], paths["b"])
        self._stage(ctx, "g2", paths["b"], paths["c"])  # chains onto g1
        self._stage(ctx, "g3", paths["d"], paths["e"])  # separate
        self._stage(ctx, "g4", paths["e"], paths["f"])  # chains onto g3
        comps = _connected_groups(ctx.conn, ["g1", "g2", "g3", "g4"])

        seen: dict[str, int] = {}
        for i, comp in enumerate(comps):
            rows = ctx.conn.execute(
                "SELECT DISTINCT file_path FROM duplicates WHERE group_id IN "
                f"({','.join('?' for _ in comp)}) AND status = 'pending'",
                comp,
            ).fetchall()
            for (fp,) in rows:
                assert fp not in seen, (
                    f"{fp} reachable from component {seen[fp]} and {i} -- two "
                    "rulings for one file become possible"
                )
                seen[fp] = i
        assert len(comps) == 2, f"expected g1+g2 and g3+g4; got {comps}"

    def test_disjoint_groups_are_not_merged(self, ctx, tmp_path):
        """The merge must not be greedy: unrelated groups stay separate, or
        one reviewer decision would silently govern unrelated songs."""
        a, b, c, d = (tmp_path / n for n in ("a.m4a", "b.m4a", "c.m4a", "d.m4a"))
        self._stage(ctx, "g1", a, b)
        self._stage(ctx, "g2", c, d)
        assert len(_connected_groups(ctx.conn, ["g1", "g2"])) == 2


# ── P0-E: an already-moved member cannot be named keeper ─────────────────────
#
# `dup_status` was selected by _get_group_members and never read. Losers are
# marked 'archive' when they move; the keeper stays 'pending'. So the group is
# still pending on the next run, every member is re-ranked -- moved ones
# included -- and an already-moved file winning on bitrate would be named
# keeper while the real keeper was moved away after it. The library would be
# left with neither.


def test_an_archived_member_never_outranks_a_live_one() -> None:
    from musaeus.stages.dupe_resolver import _keeper_sort_key

    moved_but_better = {
        "codec": "flac",
        "bitrate": 1000,
        "size_bytes": 50_000_000,
        "dup_status": "archive",
        "title": "x",
        "album": "y",
    }
    live_but_worse = {
        "codec": "alac",
        "bitrate": 900,
        "size_bytes": 40_000_000,
        "dup_status": "pending",
        "title": "x",
        "album": "y",
    }

    best = sorted([moved_but_better, live_but_worse], key=_keeper_sort_key)[0]
    assert best is live_but_worse, "an already-moved file was chosen as keeper"


def test_quality_still_decides_among_live_members() -> None:
    """The new rank must not disturb the ordering it sits above."""
    from musaeus.stages.dupe_resolver import _keeper_sort_key

    lossy = {
        "codec": "mp3",
        "bitrate": 320,
        "size_bytes": 10_000_000,
        "dup_status": "pending",
        "title": "x",
        "album": "y",
    }
    lossless = {
        "codec": "flac",
        "bitrate": 900,
        "size_bytes": 40_000_000,
        "dup_status": "pending",
        "title": "x",
        "album": "y",
    }

    assert sorted([lossy, lossless], key=_keeper_sort_key)[0] is lossless


def test_a_missing_dup_status_is_treated_as_live() -> None:
    """The live-exact path builds members with no duplicates row at all."""
    from musaeus.stages.dupe_resolver import _keeper_sort_key

    m = {"codec": "flac", "bitrate": 900, "size_bytes": 40_000_000, "title": "x", "album": "y"}
    assert _keeper_sort_key(m)[0] == 0


class TestBug1AStoredPathIsNotAnIdentity:
    """Bug 1 (proven on ABC "Poison Arrow" and Eddie Rabbitt; 17 songs restored
    2026-09-24). A duplicate group names its members by PATH. Between finding
    the group and resolving it, files get renamed -- organize runs at the end
    of every default run -- and a different recording can take a freed path.
    The resolver used to move whatever sat there."""

    def _group_then_path_reused(self, ctx):
        high = _make_archive_row(
            ctx, "a.flac", "ABC", "Lexicon", "Poison Arrow", bitrate=900_000, size_bytes=500
        )
        low = _make_archive_row(
            ctx, "b.m4a", "ABC", "Lexicon", "Poison Arrow", bitrate=128_000, size_bytes=200
        )
        _stage_duplicate_pair(ctx, "dup_bug1", high, low)
        # b.m4a is renamed away; an unrelated recording then lands on its old path
        moved_to = ctx.inbox / "b renamed.m4a"
        low.rename(moved_to)
        ctx.conn.execute(
            "UPDATE archive SET file_path = ? WHERE file_path = ?", (str(moved_to), str(low))
        )
        stranger = _make_archive_row(
            ctx,
            "b.m4a",
            "Eddie Rabbitt",
            "Hits",
            "Drivin' My Life Away",
            bitrate=64_000,
            size_bytes=150,
            audio_hash="pcm:eddie-rabbitt",  # a different recording
        )
        return high, stranger, moved_to

    def test_a_different_recording_at_a_stored_path_is_never_moved(self, ctx):
        high, stranger, moved_to = self._group_then_path_reused(ctx)
        result = DupeResolverStage().execute(ctx)
        assert stranger.exists(), "a unique recording was moved as someone else's duplicate"
        assert high.exists() and moved_to.exists()
        assert any("different recording" in e for e in result.errors)
        status = {
            r[0]
            for r in ctx.conn.execute("SELECT status FROM duplicates WHERE group_id='dup_bug1'")
        }
        assert status == {"stale"}, "a group that cannot be trusted must not stay pending forever"

    def test_a_group_recorded_before_identities_were_stored_moves_nothing(self, ctx):
        high = _make_archive_row(ctx, "a.flac", "A", "B", "C", bitrate=900_000, size_bytes=500)
        low = _make_archive_row(ctx, "b.m4a", "A", "B", "C", bitrate=128_000, size_bytes=200)
        for fp in (high, low):
            ctx.conn.execute(
                "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id) VALUES ('legacy', ?, 'EXACT', 1.0, 'old')",
                (str(fp),),
            )
        ctx.conn.commit()
        result = DupeResolverStage().execute(ctx)
        assert high.exists() and low.exists()
        assert any("no recording identity" in e for e in result.errors)


def test_every_place_that_records_a_duplicate_stores_its_identity():
    """The resolver's check is only as good as what detection recorded. Any
    INSERT INTO duplicates under musaeus/ must write audio_hash."""
    import re

    root = Path(__file__).resolve().parents[1] / "musaeus"
    offenders = []
    for f in root.rglob("*.py"):
        for m in re.finditer(
            r"INSERT(?: OR \w+)? INTO duplicates\s*\(([^)]*)\)", f.read_text(encoding="utf-8")
        ):
            if "audio_hash" not in m.group(1):
                offenders.append(f"{f.relative_to(root.parent)}: {m.group(0)[:60]}")
    assert not offenders, offenders


class TestArrivalTwinOfARejectedCopy:
    """Grey, 2026-10-24: the 5.1 Beatles "Lucy In The Sky With Diamonds (2017 Mix)"
    was sent to review on 10-21 (the stereo copy kept). The same audio arrived
    again and was ADDED: its twin was in review, not denied, so the resolver saw
    one live copy. An arrival whose twin LOST to another copy goes to review too."""

    def _scene(self, ctx, keeper_is_arrival: bool):
        arrival = _make_archive_row(
            ctx, "new/lucy.m4a", "Beatles", "Sgt", "Lucy", 768_000, 300, "h51"
        )
        if keeper_is_arrival:
            keeper = arrival
        else:
            keeper = _make_archive_row(
                ctx, "lib/lucy.m4a", "Beatles", "Sgt", "Lucy", 900_000, 900, "h2"
            )
            ctx.conn.execute(
                "UPDATE archive SET finalized_at = '2026-10-01' WHERE file_path = ?", (str(keeper),)
            )
        rejected = _trash() / "lucy.m4a"
        rejected.parent.mkdir(parents=True, exist_ok=True)
        _tone(rejected, "h51")
        from musaeus.db import upsert_archive

        upsert_archive(ctx.conn, {"file_path": str(rejected), "status": "DUPE_REVIEW", "artist": "Beatles",
                                  "album": "Sgt", "title": "Lucy", "audio_hash": _h("h51")})  # fmt: skip
        rows = [("decided", str(keeper), "keep", _h("h2") if not keeper_is_arrival else _h("h51")),
                ("decided", str(rejected), "archive", _h("h51")),
                ("dup_h51", str(rejected), "archive", _h("h51")),
                ("dup_h51", str(arrival), "pending", _h("h51"))]  # fmt: skip
        ctx.conn.executemany(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, status, "
            "audio_hash) VALUES (?, ?, 'EXACT', 1.0, 'r', ?, ?)",
            [(g, fp, st, h) for g, fp, st, h in rows],
        )
        ctx.conn.commit()
        return arrival, keeper

    def test_an_arrival_whose_twin_lost_to_a_library_copy_goes_to_review(self, ctx):
        arrival, keeper = self._scene(ctx, keeper_is_arrival=False)
        DupeResolverStage().execute(ctx)
        status = ctx.conn.execute(f"SELECT status FROM archive WHERE audio_hash = '{_h('h51')}' AND file_path NOT LIKE "
                                  "'%2026-10-21%'").fetchone()[0]  # fmt: skip
        assert status == "DUPE_REVIEW" and not arrival.exists() and keeper.exists()

    def test_the_keeper_of_that_decision_is_never_moved(self, ctx):
        """Same batch: Act 2 set the loser aside; the keeper waits in INBOX for Act 3."""
        arrival, _ = self._scene(ctx, keeper_is_arrival=True)
        DupeResolverStage().execute(ctx)
        assert arrival.exists()
        assert (
            ctx.conn.execute(
                "SELECT status FROM archive WHERE file_path = ?", (str(arrival),)
            ).fetchone()[0]
            == "CATALOGUED"
        )

    def _status(self, ctx, path):
        return ctx.conn.execute(
            "SELECT status FROM archive WHERE file_path = ?", (str(path),)
        ).fetchone()

    def test_a_keeper_filed_since_the_decision_still_counts(self, ctx):
        """Codex review of #234: the decision recorded the keeper's INBOX path;
        Finalize filed it since, so a path join no longer found it."""
        arrival, keeper = self._scene(ctx, keeper_is_arrival=False)
        ctx.conn.execute(
            "UPDATE duplicates SET file_path = ? WHERE group_id = 'decided' AND status = 'keep'",
            (str(ctx.inbox / "old" / "lucy.m4a"),),
        )
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert not arrival.exists() and keeper.exists()

    def test_a_different_song_now_at_the_keepers_path_is_not_the_keeper(self, ctx):
        """Codex review of #234: the arrival is the only live copy of its audio
        when the recorded keeper is gone, whatever now sits at its old path."""
        arrival, keeper = self._scene(ctx, keeper_is_arrival=False)
        ctx.conn.execute(
            "UPDATE archive SET audio_hash = 'other' WHERE file_path = ?", (str(keeper),)
        )
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert arrival.exists() and self._status(ctx, arrival)[0] == "CATALOGUED"

    def test_only_the_decision_about_the_copy_in_review_counts(self, ctx):
        """Codex review of #234, round 2: another decision about the same audio, whose
        keeper is still catalogued, moved the arrival although its own twin's keeper
        is gone."""
        arrival, keeper = self._scene(ctx, keeper_is_arrival=False)
        ctx.conn.execute(
            "UPDATE archive SET audio_hash = 'gone' WHERE file_path = ?", (str(keeper),)
        )
        other = _make_archive_row(
            ctx, "lib/other.m4a", "Beatles", "Sgt", "Lucy", 900_000, 900, "h3"
        )
        ctx.conn.executemany(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, status, "
            "audio_hash) VALUES ('older', ?, 'EXACT', 1.0, 'r', ?, ?)",
            [
                (str(other), "keep", _h("h3")),
                (str(ctx.inbox / "long-gone.m4a"), "archive", _h("h51")),
            ],
        )
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert arrival.exists() and self._status(ctx, arrival)[0] == "CATALOGUED"

    def test_a_review_path_reused_by_another_recording_does_not_count(self, ctx):
        """Codex review of #234, round 3: the decision matched by path must be about
        the same audio as the copy in review now."""
        arrival, keeper = self._scene(ctx, keeper_is_arrival=False)
        ctx.conn.execute("UPDATE duplicates SET audio_hash = 'older' WHERE group_id = 'decided' "
                         "AND status = 'archive'")  # fmt: skip
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert arrival.exists() and self._status(ctx, arrival)[0] == "CATALOGUED"

    def test_the_preview_shows_that_move(self, ctx):
        """Codex review of #234, round 5: `musaeus plan` showed nothing, then the
        resolver moved the arrival."""
        arrival, _ = self._scene(ctx, keeper_is_arrival=False)
        actions, _ = DupeResolverStage.plan_actions(ctx.conn, ctx.config)
        assert [a["source"] for a in actions] == [str(arrival)]

    def test_two_arrivals_of_that_audio_both_go_to_review(self, ctx):
        """Codex review of #234, round 6: with two live arrivals the rule was skipped
        and one of them was kept."""
        arrival, keeper = self._scene(ctx, keeper_is_arrival=False)
        second = _make_archive_row(
            ctx, "new2/lucy.m4a", "Beatles", "Sgt", "Lucy", 768_000, 300, "h51"
        )
        ctx.conn.execute(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, status, "
            f"audio_hash) VALUES ('dup_h51', ?, 'EXACT', 1.0, 'r', 'pending', '{_h('h51')}')",
            (str(second),),
        )
        ctx.conn.commit()
        assert len(DupeResolverStage.plan_actions(ctx.conn, ctx.config)[0]) == 2
        DupeResolverStage().execute(ctx)
        assert not arrival.exists() and not second.exists() and keeper.exists()

    def test_the_keeper_stays_when_every_copy_is_the_same_audio(self, ctx):
        """Codex review of #234, round 7: rejected copy, keeper and a new arrival all
        the same audio -- the keeper was moved and the arrival kept."""
        keeper, _ = self._scene(ctx, keeper_is_arrival=True)
        second = _make_archive_row(
            ctx, "new2/lucy.m4a", "Beatles", "Sgt", "Lucy", 768_000, 300, "h51"
        )
        ctx.conn.execute(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, status, "
            f"audio_hash) VALUES ('dup_h51', ?, 'EXACT', 1.0, 'r', 'pending', '{_h('h51')}')",
            (str(second),),
        )
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert keeper.exists() and self._status(ctx, keeper)[0] == "CATALOGUED"

    def test_a_live_exact_copy_is_ranked_by_the_keep_rule_first(self, ctx):
        """Codex review of #234, round 10 (reproduced): with another catalogued exact
        copy, the twin rule moved the studio-tagged arrival before the keep rule
        could keep it over the live-tagged copy."""
        arrival, _ = self._scene(ctx, keeper_is_arrival=False)
        live = _make_archive_row(
            ctx, "lib2/lucy.m4a", "Beatles", "Sgt", "Lucy (Live)", 768_000, 300, "h51"
        )
        ctx.conn.execute(
            "UPDATE archive SET finalized_at = '2026-10-01' WHERE file_path = ?", (str(live),)
        )
        ctx.conn.execute(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, status, "
            f"audio_hash) VALUES ('dup_h51', ?, 'EXACT', 1.0, 'r', 'pending', '{_h('h51')}')",
            (str(live),),
        )
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert arrival.exists() and self._status(ctx, arrival)[0] == "CATALOGUED"

    def test_a_filed_copy_missing_from_disk_does_not_count(self, ctx):
        """Codex review of #234, round 12 (reproduced): a filed row whose file is gone
        blocked the rule and the arrival stayed."""
        arrival, keeper = self._scene(ctx, keeper_is_arrival=False)
        from musaeus.db import upsert_archive

        upsert_archive(ctx.conn, {"file_path": str(ctx.inbox / "gone" / "lucy.m4a"), "status": "CATALOGUED",
                                  "artist": "Beatles", "title": "Lucy", "audio_hash": _h("h51"),
                                  "finalized_at": "2026-10-01"})  # fmt: skip
        ctx.conn.execute(
            "UPDATE archive SET finalized_at = '2026-10-01' WHERE file_path LIKE '%/gone/lucy.m4a'"
        )
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert not arrival.exists() and keeper.exists()

    def test_a_review_twin_missing_from_disk_does_not_count(self, ctx):
        """Codex review of #234, round 13 (reproduced): a review row whose file is gone
        still sent the arrival to review."""
        arrival, _ = self._scene(ctx, keeper_is_arrival=False)
        (_trash() / "lucy.m4a").unlink()
        DupeResolverStage().execute(ctx)
        assert arrival.exists() and self._status(ctx, arrival)[0] == "CATALOGUED"

    def test_an_arrival_the_person_kept_is_not_moved(self, ctx):
        """Codex review of #234, round 14 (reproduced): an arrival Grey kept in
        `musaeus dedupe` was moved to review."""
        arrival, _ = self._scene(ctx, keeper_is_arrival=False)
        ctx.conn.execute(
            "UPDATE archive SET kept_by_person_at = '2026-10-24' WHERE file_path = ?",
            (str(arrival),),
        )
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert arrival.exists() and self._status(ctx, arrival)[0] == "CATALOGUED"

    def test_the_keeper_is_found_on_disk_past_a_missing_row(self, ctx):
        """Codex review of #234, round 14 (reproduced): LIMIT 1 picked a keeper row
        whose file is gone, and the arrival stayed."""
        from musaeus.db import upsert_archive

        upsert_archive(ctx.conn, {"file_path": str(ctx.inbox / "aaa" / "gone.m4a"), "status": "CATALOGUED",
                                  "artist": "Beatles", "title": "Lucy", "audio_hash": _h("h2")})  # fmt: skip
        ctx.conn.commit()
        arrival, keeper = self._scene(ctx, keeper_is_arrival=False)
        DupeResolverStage().execute(ctx)
        assert not arrival.exists() and keeper.exists()

    def test_a_copy_kept_earlier_in_the_batch_stays(self, ctx):
        """Codex review of #234, round 15 (reproduced): a copy already marked keep,
        still in INBOX before Finalize, was moved BY THE TWIN RULE when another exact
        copy arrived. Those live copies are the keep rule's to rank."""
        arrival, _ = self._scene(ctx, keeper_is_arrival=False)
        kept = _make_archive_row(
            ctx, "earlier/lucy.m4a", "Beatles", "Sgt", "Lucy", 768_000, 300, "h51"
        )
        ctx.conn.executemany(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, status, "
            f"audio_hash) VALUES (?, ?, 'EXACT', 1.0, 'r', ?, '{_h('h51')}')",
            [("batch", str(kept), "keep"), ("dup_h51", str(kept), "pending")],
        )
        ctx.conn.commit()
        result = DupeResolverStage().execute(ctx)
        # The keep rule ranks the two live copies (Grey, 2026-10-10: it may move an
        # earlier keeper); the twin rule does not decide. One copy stays.
        assert not any("moved to review too" in n for n in result.notes)
        live = [
            p for p in (kept, arrival) if p.exists() and self._status(ctx, p)[0] == "CATALOGUED"
        ]
        assert len(live) == 1

    def test_a_kept_copy_whose_path_changed_stays(self, ctx):
        """Codex review of #234, round 16 (reproduced): the keep decision was recorded
        at the INBOX path; Canonicalize staged the file, and the twin rule moved it."""
        arrival, _ = self._scene(ctx, keeper_is_arrival=False)
        staged = _make_archive_row(
            ctx, "STAGED/lucy.m4a", "Beatles", "Sgt", "Lucy", 768_000, 300, "h51"
        )
        ctx.conn.executemany(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, status, "
            f"audio_hash) VALUES (?, ?, 'EXACT', 1.0, 'r', ?, '{_h('h51')}')",
            [
                ("batch", str(ctx.inbox / "was-here" / "lucy.flac"), "keep"),
                ("dup_h51", str(staged), "pending"),
            ],
        )
        ctx.conn.commit()
        result = DupeResolverStage().execute(ctx)
        assert not any("moved to review too" in n for n in result.notes)

    def test_a_keep_overridden_by_the_later_rejection_does_not_count(self, ctx):
        """Batch 2 rerun #3, 2026-10-25: an Oct 2 decision had kept this audio; Grey's
        Oct 21 sheet then sent that very copy to review. The old keep made the twin
        rule step aside, and 7 rejected songs were kept again."""
        arrival, keeper = self._scene(ctx, keeper_is_arrival=False)
        twin = _trash() / "lucy.m4a"
        ctx.conn.execute(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, status, "
            f"audio_hash, staged_at) VALUES ('oct2', ?, 'EXACT', 1.0, 'r', 'keep', '{_h('h51')}', '2026-10-02 14:30:57')",
            (str(ctx.inbox / "Unsorted" / "lucy.m4a"),),
        )
        ctx.conn.execute(
            "INSERT INTO events (run_id, ts, event_type, file_path, old_value, new_value) VALUES "
            "('sheet', '2026-10-21 22:35:31', 'DUPE_MOVED_FOR_REVIEW', ?, ?, ?)",
            (str(twin), str(ctx.inbox / "old" / "lucy.m4a"), str(twin)),
        )
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert not arrival.exists() and keeper.exists()

    def test_a_record_of_a_missing_file_is_never_marked_keep(self, ctx):
        """Batch 2 rerun #2, 2026-10-24: after the arrival went to review, the records of
        files long gone were ranked and one of them was marked keep."""
        arrival, _ = self._scene(ctx, keeper_is_arrival=False)
        ctx.conn.executemany(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, status, "
            f"audio_hash) VALUES ('dup_h51', ?, 'EXACT', 1.0, 'r', 'archive', '{_h('h51')}')",
            [(str(ctx.inbox / "gone1" / "lucy.m4a"),), (str(ctx.inbox / "gone2" / "lucy.m4a"),)],
        )
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        kept_gone = ctx.conn.execute(
            "SELECT COUNT(*) FROM duplicates d WHERE d.status = 'keep' AND NOT EXISTS "
            "(SELECT 1 FROM archive a WHERE a.file_path = d.file_path)"
        ).fetchone()[0]
        assert not arrival.exists() and kept_gone == 0

    def test_a_reused_review_path_does_not_date_the_rejection(self, ctx):
        """Codex review of #236 (reproduced): a later move of ANOTHER recording into the
        twin's review path made a newer keep look older than the rejection."""
        arrival, _ = self._scene(ctx, keeper_is_arrival=False)
        twin = _trash() / "lucy.m4a"
        ctx.conn.execute(
            "UPDATE duplicates SET staged_at = '2026-10-21 22:35:31' WHERE group_id = 'decided'"
        )
        ctx.conn.execute(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, status, "
            f"audio_hash, staged_at) VALUES ('batch', ?, 'EXACT', 1.0, 'r', 'keep', '{_h('h51')}', '2026-10-24 10:00:00')",
            (str(ctx.inbox / "staged" / "lucy.m4a"),),
        )
        ctx.conn.execute(
            "INSERT INTO events (run_id, ts, event_type, file_path, old_value, new_value) VALUES "
            "('later', '2026-10-25 01:00:00', 'DUPE_MOVED_FOR_REVIEW', ?, ?, ?)",
            (str(twin), str(ctx.inbox / "other" / "song.m4a"), str(twin)),
        )
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert arrival.exists(), "the newer keep (2026-10-24) still makes the rule step aside"

    def test_a_catalogued_row_whose_file_is_gone_is_not_ranked(self, ctx):
        """Codex review of #236 (reproduced): a row still CATALOGUED but missing on disk
        outranked the copy that is there and was marked keep."""
        from musaeus.db import upsert_archive

        here = _make_archive_row(ctx, "here/song.m4a", "A", "B", "Song", 128_000, 100, "hy")
        gone = str(ctx.inbox / "gone" / "song.flac")
        upsert_archive(ctx.conn, {"file_path": gone, "status": "CATALOGUED", "artist": "A", "album": "B",
                                  "title": "Song", "codec": "flac", "bitrate": 900_000,
                                  "size_bytes": 900, "audio_hash": _h("hx")})  # fmt: skip
        aside = _trash() / "song.m4a"
        aside.parent.mkdir(parents=True, exist_ok=True)
        aside.write_bytes(b"X" * 100)
        upsert_archive(ctx.conn, {"file_path": str(aside), "status": "DUPE_REVIEW", "artist": "A",
                                  "title": "Song", "audio_hash": _h("hz")})  # fmt: skip
        ctx.conn.executemany(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, status, "
            "audio_hash) VALUES ('g', ?, 'NEAR', 1.0, 'r', ?, ?)",
            [
                (str(here), "pending", _h("hy")),
                (gone, "pending", _h("hx")),
                (str(aside), "archive", _h("hz")),
            ],
        )
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        marks = [
            r[0]
            for r in ctx.conn.execute("SELECT status FROM duplicates WHERE file_path = ?", (gone,))
        ]
        assert "keep" not in marks and here.exists()

    def test_a_missing_copy_is_not_ranked_beside_copies_that_are_there(self, ctx):
        """Codex review of #236, round 2 (reproduced): with two real copies present, a
        catalogued row whose file is gone outranked them and was marked keep."""
        from musaeus.db import upsert_archive

        a = _make_archive_row(ctx, "a/song.m4a", "A", "B", "Song", 256_000, 200, "ha")
        b = _make_archive_row(ctx, "b/song.m4a", "A", "B", "Song", 128_000, 100, "hb")
        gone = str(ctx.inbox / "gone" / "song.flac")
        upsert_archive(ctx.conn, {"file_path": gone, "status": "CATALOGUED", "artist": "A", "album": "B",
                                  "title": "Song", "codec": "flac", "bitrate": 900_000,
                                  "size_bytes": 900, "audio_hash": _h("hx")})  # fmt: skip
        ctx.conn.executemany(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, status, "
            "audio_hash) VALUES ('g', ?, 'NEAR', 1.0, 'r', 'pending', ?)",
            [(str(a), _h("ha")), (str(b), _h("hb")), (gone, _h("hx"))],
        )
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        marks = [
            r[0]
            for r in ctx.conn.execute("SELECT status FROM duplicates WHERE file_path = ?", (gone,))
        ]
        assert "keep" not in marks and (a.exists() or b.exists())

    def test_closing_missing_copies_keeps_their_decisions(self, ctx):
        """A missing copy's 'archive' decision (a rejected copy's old path) is what the
        twin rule reads; only PENDING records of missing copies close."""
        a = _make_archive_row(ctx, "a/song.m4a", "A", "B", "Song", 256_000, 200, "ha")
        b = _make_archive_row(ctx, "b/song.m4a", "A", "B", "Song", 128_000, 100, "hb")
        old = str(ctx.inbox / "was" / "song.m4a")
        ctx.conn.executemany(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, status, "
            "audio_hash) VALUES ('g', ?, 'NEAR', 1.0, 'r', ?, ?)",
            [
                (str(a), "pending", _h("ha")),
                (str(b), "pending", _h("hb")),
                (old, "archive", _h("hx")),
            ],
        )
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert (
            ctx.conn.execute(
                "SELECT status FROM duplicates WHERE file_path = ?", (old,)
            ).fetchone()[0]
            == "archive"
        )

    def test_the_rejection_is_dated_by_its_own_move(self, ctx):
        """Codex review of #236, round 3 (reproduced): a decision grouped on Oct 2 moved
        the copy on Oct 21; a keep from Oct 10 looked newer than the "rejection"."""
        arrival, keeper = self._scene(ctx, keeper_is_arrival=False)
        twin = _trash() / "lucy.m4a"
        was = str(ctx.inbox / "was" / "lucy.m4a")
        ctx.conn.execute(
            "UPDATE duplicates SET staged_at = '2026-10-02 10:00:00' WHERE group_id = 'decided'"
        )
        ctx.conn.execute(
            "UPDATE duplicates SET file_path = ? WHERE group_id = 'decided' AND status = 'archive'",
            (was,),
        )
        ctx.conn.execute(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, status, "
            f"audio_hash, staged_at) VALUES ('oct10', ?, 'EXACT', 1.0, 'r', 'keep', '{_h('h51')}', '2026-10-10 10:00:00')",
            (str(ctx.inbox / "oct10" / "lucy.m4a"),),
        )
        ctx.conn.execute(
            "INSERT INTO events (run_id, ts, event_type, file_path, old_value, new_value) VALUES "
            "('sheet', '2026-10-21 22:35:31', 'DUPE_MOVED_FOR_REVIEW', ?, ?, ?)",
            (str(twin), was, str(twin)),
        )
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert not arrival.exists() and keeper.exists()


_SAME_TITLE_DECISION = (
    "UPDATE duplicates SET title = 'The Tide Is High (Remastered 2001)' "
    "WHERE group_id = 'sheet' AND status = 'archive'"
)


class TestThePersonsChoiceStands:
    """Grey, 2026-10-25 (Blondie "The Tide Is High"): on Oct 21 Grey kept the
    "Remastered 2001" and sent the "Edit" to review. Another file of the Edit
    arrived; the keep rule ranks original before remaster, and it replaced the
    copy Grey kept. A later arrival never replaces a hand-kept copy when it is the
    same version the person rejected."""

    # "(Mono)" stands in for the Edit Grey rejected: since 2026-10-30 an Edit
    # ranks lower by the keep rule itself, and these tests need a version the
    # rule alone would keep over "Remastered 2001".
    def _scene(self, ctx, arrival_title: str):
        kept = _make_archive_row(ctx, "lib/tide.m4a", "Blondie", "Autoamerican",
                                 "The Tide Is High (Remastered 2001)", 900_000, 900, "hk")  # fmt: skip
        ctx.conn.execute(
            "UPDATE archive SET finalized_at = '2026-10-01', kept_by_person_at = '2026-10-21T22:35:28', "
            "codec = 'alac', duration = 280.3 WHERE file_path = ?",
            (str(kept),),
        )
        rejected = _trash() / "tide-edit.m4a"
        rejected.parent.mkdir(parents=True, exist_ok=True)
        _tone(rejected, "hr")
        from musaeus.db import upsert_archive

        upsert_archive(ctx.conn, {"file_path": str(rejected), "status": "DUPE_REVIEW", "artist": "Blondie",
                                  "title": "The Tide Is High (Mono)", "audio_hash": _h("hr")})  # fmt: skip
        arrival = _make_archive_row(ctx, "new/tide.flac", "Blondie", "Autoamerican", arrival_title,
                                    900_000, 900, "ha")  # fmt: skip
        ctx.conn.execute(
            "UPDATE archive SET codec = 'flac', duration = 233.9 WHERE file_path = ?",
            (str(arrival),),
        )
        ctx.conn.executemany(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, status, "
            "audio_hash, title) VALUES (?, ?, ?, 1.0, 'r', ?, ?, ?)",
            [("sheet", str(kept), "PERSON", "keep", _h("hk"), "The Tide Is High (Remastered 2001)"),
             ("sheet", str(ctx.inbox / "was" / "tide-edit.m4a"), "PERSON", "archive", _h("hr"),
              "The Tide Is High (Mono)"),
             ("g", str(kept), "NEAR", "pending", _h("hk"), None),
             ("g", str(arrival), "NEAR", "pending", _h("ha"), None)],
        )  # fmt: skip
        ctx.conn.execute(
            "INSERT INTO events (run_id, ts, event_type, file_path, old_value, new_value) VALUES "
            "('sheet', '2026-10-21 22:35:31', 'DUPE_MOVED_FOR_REVIEW', ?, ?, ?)",
            (str(rejected), str(ctx.inbox / "was" / "tide-edit.m4a"), str(rejected)),
        )
        ctx.conn.commit()
        return kept, arrival

    def test_the_version_the_person_rejected_never_replaces_their_choice(self, ctx):
        kept, arrival = self._scene(ctx, "The Tide Is High (Mono)")
        DupeResolverStage().execute(ctx)
        assert kept.exists() and not arrival.exists()

    def test_the_rejected_version_without_its_label_is_still_rejected(self, ctx):
        """Batch 10, 2026-10-30: "Nowhere To Run" with no label, at the length of
        the "(Original Mix)" Grey rejected, replaced the kept single (mono)."""
        kept, arrival = self._scene(ctx, "The Tide Is High")
        ctx.conn.execute(f"UPDATE archive SET duration = 233.9 WHERE audio_hash = '{_h('hr')}'")
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert kept.exists() and not arrival.exists()

    def test_a_rejected_version_named_after_a_dash_is_still_rejected(self, ctx):
        """CodeRabbit, review of #265: "Song - Edit" kept its label in the base title."""
        kept, arrival = self._scene(ctx, "The Tide Is High")
        ctx.conn.execute(f"UPDATE archive SET duration = 233.9 WHERE audio_hash = '{_h('hr')}'")
        ctx.conn.execute(
            "UPDATE duplicates SET title = 'The Tide Is High - Edit' "
            "WHERE group_id = 'sheet' AND status = 'archive'"
        )
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert kept.exists() and not arrival.exists()

    def test_another_take_of_the_same_title_is_not_the_rejected_one(self, ctx):
        kept, arrival = self._scene(ctx, "The Tide Is High")
        ctx.conn.execute(f"UPDATE archive SET duration = 250.0 WHERE audio_hash = '{_h('hr')}'")
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert arrival.exists() and not kept.exists(), "the original still beats the remaster"

    def test_the_preview_agrees(self, ctx):
        kept, arrival = self._scene(ctx, "The Tide Is High (Mono)")
        actions, _ = DupeResolverStage.plan_actions(ctx.conn, ctx.config)
        assert [a["source"] for a in actions] == [str(arrival)]

    def test_a_better_copy_of_the_same_title_still_ranks_with_the_kept_one(self, ctx):
        """Grey 2026-10-10 still holds when the person chose between copies of one
        title: only a choice between versions (different titles) is held."""
        kept, arrival = self._scene(ctx, "The Tide Is High (Remastered 2001)")
        ctx.conn.execute("UPDATE archive SET duration = 320.0 WHERE file_path = ?", (str(arrival),))
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert arrival.exists() and not kept.exists(), (
            "the better, longer copy of the same title wins"
        )

    def test_the_choice_holds_after_the_kept_copy_is_refiled(self, ctx):
        """Codex review of #239 (reproduced): the decision was looked up by the kept
        copy's current path; filing it since lost the decision."""
        kept, arrival = self._scene(ctx, "The Tide Is High (Mono)")
        ctx.conn.execute(
            "UPDATE duplicates SET file_path = ? WHERE group_id = 'sheet' AND status = 'keep'",
            (str(ctx.inbox / "old-place" / "tide.m4a"),),
        )
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert kept.exists() and not arrival.exists()

    def test_an_automatic_keep_is_not_the_persons_choice(self, ctx):
        """Codex review of #239 (reproduced): any old keep counted, not only the
        person's own decision."""
        kept, arrival = self._scene(ctx, "The Tide Is High (Mono)")
        # An automatic decision: no PERSON group, and no titles stored with it.
        ctx.conn.execute(
            "UPDATE duplicates SET duplicate_type = 'NEAR', title = NULL WHERE group_id = 'sheet'"
        )
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert sum(p.exists() for p in (kept, arrival)) == 1 and arrival.exists()

    def test_the_rejected_title_is_the_rejected_copys_not_the_arrivals(self, ctx):
        """Codex review of #239, round 2 (reproduced): an arrival sharing the rejected
        copy's audio lent its own title as the "rejected" one."""
        kept, arrival = self._scene(ctx, "The Tide Is High (Remastered 2001)")
        # The person chose between two copies of one title; the arrival is an Edit
        # with the rejected copy's audio.
        ctx.conn.execute(_SAME_TITLE_DECISION)  # the person chose between two "Remastered 2001"
        ctx.conn.execute(
            f"UPDATE archive SET title = 'The Tide Is High (Remastered 2001)' WHERE audio_hash = '{_h('hr')}'"
        )
        ctx.conn.execute("UPDATE archive SET title = 'The Tide Is High (Mono)', audio_hash = ?, duration = 320.0 "
                         "WHERE file_path = ?", (_h("hr"), str(arrival)))  # fmt: skip
        ctx.conn.execute(
            "UPDATE duplicates SET audio_hash = ? WHERE file_path = ?", (_h("hr"), str(arrival))
        )
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert not (kept.exists() and not arrival.exists()), (
            "the arrival was not rejected by its own title"
        )

    def test_the_choice_survives_a_merged_cross_batch_group(self, ctx):
        """Codex review of #239, round 2 (reproduced): a CROSS_BATCH group merged in,
        and its rule picked the arriving Edit after the person's choice."""
        kept, arrival = self._scene(ctx, "The Tide Is High (Mono)")
        ctx.conn.execute(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, status, "
            f"audio_hash) VALUES ('crossdupe_x', ?, 'CROSS_BATCH', 1.0, 'r', 'pending', '{_h('hk')}')",
            (str(kept),),
        )
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert kept.exists() and not arrival.exists()

    def test_an_unrelated_review_row_cannot_change_a_same_title_choice(self, ctx):
        """Codex review of #239, round 3 (reproduced): another review row with the
        rejected audio but titled "Edit" turned a choice between two "Remastered
        2001" copies into a choice against the Edit."""
        from musaeus.db import upsert_archive

        kept, arrival = self._scene(ctx, "The Tide Is High (Mono)")
        ctx.conn.execute(_SAME_TITLE_DECISION)  # the person chose between two "Remastered 2001"
        ctx.conn.execute("UPDATE archive SET title = 'The Tide Is High (Remastered 2001)' "
                         f"WHERE status = 'DUPE_REVIEW' AND audio_hash = '{_h('hr')}'")  # fmt: skip
        other = _trash() / "other-edit.m4a"
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_bytes(b"X" * 300)
        upsert_archive(ctx.conn, {"file_path": str(other), "status": "DUPE_REVIEW", "artist": "Blondie",
                                  "title": "The Tide Is High (Mono)", "audio_hash": _h("hr")})  # fmt: skip
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert arrival.exists() and not kept.exists(), (
            "the keep rule ranks them (a choice between copies)"
        )

    def test_a_reused_review_path_cannot_change_a_same_title_choice(self, ctx):
        """Codex review of #239, round 4 (reproduced): the review path of the
        rejected "Remastered 2001" copy later held a different recording titled
        "Edit"; its title turned a same-title choice into a choice against the Edit."""
        kept, arrival = self._scene(ctx, "The Tide Is High (Mono)")
        ctx.conn.execute(_SAME_TITLE_DECISION)  # the person chose between two "Remastered 2001"
        ctx.conn.execute("UPDATE archive SET audio_hash = 'hz' "
                         f"WHERE status = 'DUPE_REVIEW' AND audio_hash = '{_h('hr')}'")  # fmt: skip
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert arrival.exists() and not kept.exists(), (
            "the keep rule ranks them (a choice between copies)"
        )

    def test_the_choice_stands_after_the_rejected_review_copy_is_cleared(self, ctx):
        """Codex review of #239, round 5 (reproduced): the rejected title was read
        from the rejected copy's review row; once review was cleared (file and row
        gone) a later Edit replaced the person's choice. The title is stored with
        the person's decision."""
        kept, arrival = self._scene(ctx, "The Tide Is High (Mono)")
        for (p,) in ctx.conn.execute(
            "SELECT file_path FROM archive WHERE status = 'DUPE_REVIEW'"
        ).fetchall():
            Path(p).unlink()
        ctx.conn.execute("DELETE FROM archive WHERE status = 'DUPE_REVIEW'")
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert kept.exists() and not arrival.exists()

    def test_a_choice_made_in_the_console_stands_too(self, ctx):
        """A choice in `musaeus dedupe` (the console) is the person's as much as a
        sheet's: carry_out stores the titles with it."""
        kept = _make_archive_row(ctx, "lib/tide.m4a", "Blondie", "Autoamerican",
                                 "The Tide Is High (Remastered 2001)", 900_000, 900, "hk")  # fmt: skip
        edit = _make_archive_row(ctx, "lib/tide-edit.m4a", "Blondie", "Autoamerican",
                                 "The Tide Is High (Mono)", 900_000, 900, "hr")  # fmt: skip
        ctx.conn.execute("UPDATE archive SET codec = 'alac', duration = 280.3, finalized_at = '2026-10-01' "
                         "WHERE file_path = ?", (str(kept),))  # fmt: skip
        ctx.conn.executemany(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, "
            "audio_hash) VALUES ('c', ?, 'NEAR', 1.0, 'r', ?)",
            [(str(kept), _h("hk")), (str(edit), _h("hr"))],
        )
        ctx.conn.commit()
        assert DupeResolverStage().carry_out(ctx, ["c"], [str(kept)], [str(edit)]).success
        arrival = _make_archive_row(ctx, "new/tide.flac", "Blondie", "Autoamerican",
                                    "The Tide Is High (Mono)", 900_000, 900, "ha")  # fmt: skip
        ctx.conn.execute("UPDATE archive SET codec = 'flac', duration = 233.9 WHERE file_path = ?",
                         (str(arrival),))  # fmt: skip
        ctx.conn.executemany(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, status, "
            "audio_hash) VALUES ('g', ?, 'NEAR', 1.0, 'r', 'pending', ?)",
            [(str(kept), _h("hk")), (str(arrival), _h("ha"))],
        )
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert kept.exists() and not arrival.exists()

    def test_a_later_title_fix_on_the_kept_copy_does_not_undo_a_version_choice(self, ctx):
        """Codex review of #239, round 6 (reproduced): the rejected title was
        compared with the kept copy's CURRENT title, not the one stored with the
        decision."""
        kept, arrival = self._scene(ctx, "The Tide Is High (Mono)")
        ctx.conn.execute("UPDATE archive SET title = 'The Tide Is High (Mono)' WHERE file_path = ?",
                         (str(kept),))  # fmt: skip
        # Longer, so the keep rule picks the arrival over the renamed kept copy.
        ctx.conn.execute("UPDATE archive SET duration = 320.0 WHERE file_path = ?", (str(arrival),))
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert kept.exists() and not arrival.exists()

    def test_a_later_title_fix_does_not_turn_a_copy_choice_into_a_version_choice(self, ctx):
        """Codex review of #239, round 6 (reproduced): the person chose between two
        "Remastered 2001" copies; the kept copy's title was tidied since. A better
        "Remastered 2001" arrival still ranks with it (2026-10-10)."""
        kept, arrival = self._scene(ctx, "The Tide Is High (Remastered 2001)")
        ctx.conn.execute(_SAME_TITLE_DECISION)
        ctx.conn.execute(
            "UPDATE archive SET title = 'The Tide Is High (2001 Remaster)' WHERE file_path = ?",
            (str(kept),),
        )
        ctx.conn.execute("UPDATE archive SET duration = 320.0 WHERE file_path = ?", (str(arrival),))
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        assert arrival.exists() and not kept.exists(), (
            "the better, longer copy of the same title wins"
        )

    def test_a_rejected_copy_that_failed_to_move_is_still_rejected(self, ctx, monkeypatch):
        """Codex review of #239, round 7 (reproduced): in the console, one rejected
        copy (another version) moved and a second, the Edit, failed to move; its row stayed pending with no
        title, and on the next run it replaced the copy the person kept."""

        kept = _make_archive_row(ctx, "lib/tide.m4a", "Blondie", "Autoamerican",
                                 "The Tide Is High (Remastered 2001)", 900_000, 900, "hk")  # fmt: skip
        e1 = _make_archive_row(ctx, "lib/tide-single.m4a", "Blondie", "Autoamerican",
                               "The Tide Is High (Single Version)", 900_000, 900, "hr")  # fmt: skip
        e2 = _make_archive_row(ctx, "lib/tide-edit2.flac", "Blondie", "Autoamerican",
                               "The Tide Is High (Mono)", 900_000, 900, "hs")  # fmt: skip
        ctx.conn.execute("UPDATE archive SET codec = 'alac', duration = 280.3, finalized_at = '2026-10-01' "
                         "WHERE file_path = ?", (str(kept),))  # fmt: skip
        ctx.conn.execute(
            "UPDATE archive SET codec = 'flac', duration = 233.9 WHERE file_path = ?", (str(e2),)
        )
        ctx.conn.executemany(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, "
            "audio_hash) VALUES ('c', ?, 'NEAR', 1.0, 'r', ?)",
            [
                (str(kept), _h("hk")),
                (str(e1), _h("hr")),
                (str(e2), _h("hs")),
            ],
        )
        ctx.conn.commit()
        from musaeus import trash

        real_move = trash._move

        def fails_once_for_e2(src, dst):
            if Path(src) == e2:
                monkeypatch.setattr(trash, "_move", real_move)
                raise OSError("disk full")
            return real_move(src, dst)

        monkeypatch.setattr(trash, "_move", fails_once_for_e2)
        DupeResolverStage().carry_out(ctx, ["c"], [str(kept)], [str(e1), str(e2)])
        assert e2.exists() and not e1.exists(), "set-up: e1 moved, e2 failed"
        DupeResolverStage().execute(ctx)
        assert kept.exists() and not e2.exists(), "the retry carries out the person's choice"

    def test_a_better_copy_of_another_version_still_wins_past_the_rejected_one(self, ctx):
        """Codex review of #239, round 9 (reproduced): the rejected Edit ranked
        first, a new Album Version second, the hand-kept Remaster third. The guard
        jumped to the kept copy; the rejected version is set aside and the rest
        ranked as ever, so the Album Version wins (Grey, 2026-10-10)."""
        kept, arrival = self._scene(ctx, "The Tide Is High (Mono)")
        album = _make_archive_row(ctx, "new/tide-album.flac", "Blondie", "Autoamerican",
                                  "The Tide Is High (Album Version)", 900_000, 900, "hv")  # fmt: skip
        ctx.conn.execute(
            "UPDATE archive SET codec = 'flac', duration = 230.0 WHERE file_path = ?", (str(album),)
        )
        ctx.conn.execute(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, status, "
            f"audio_hash) VALUES ('g', ?, 'NEAR', 1.0, 'r', 'pending', '{_h('hv')}')",
            (str(album),),
        )
        ctx.conn.commit()
        actions, _ = DupeResolverStage.plan_actions(ctx.conn, ctx.config)
        assert sorted(a["source"] for a in actions) == sorted([str(kept), str(arrival)])
        DupeResolverStage().execute(ctx)
        assert album.exists() and not arrival.exists() and not kept.exists()

    def test_the_copies_left_are_ranked_again_after_the_rejected_one(self, ctx):
        """Codex review of #239, round 10 (reproduced): with the rejected Edit set
        aside, the next copy was taken from the old order, made without the length
        step among the rest; the shorter Album Version was kept."""
        kept, arrival = self._scene(ctx, "The Tide Is High (Mono)")
        ctx.conn.execute("UPDATE archive SET duration = 240.0 WHERE file_path = ?", (str(arrival),))
        albums = {}
        for name, secs, h in [("a-short", 230.0, "hv1"), ("b-long", 235.0, "hv2")]:
            albums[name] = _make_archive_row(ctx, f"new/{name}.flac", "Blondie", "Autoamerican",
                                             "The Tide Is High (Album Version)", 900_000, 900, h)  # fmt: skip
            ctx.conn.execute("UPDATE archive SET codec = 'flac', duration = ? WHERE file_path = ?",
                             (secs, str(albums[name])))  # fmt: skip
            ctx.conn.execute(
                "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, status, "
                "audio_hash) VALUES ('g', ?, 'NEAR', 1.0, 'r', 'pending', ?)",
                (str(albums[name]), _h(h)),
            )
        ctx.conn.commit()
        DupeResolverStage().execute(ctx)
        got = {n: p.exists() for n, p in [("edit", arrival), ("kept", kept), *albums.items()]}
        assert got == {"edit": False, "kept": False, "a-short": False, "b-long": True}


def test_older_person_decisions_get_the_title_of_their_own_copy(tmp_path):
    """open_db fills the new title column once, for decisions made before it:
    from the copy at the decision's path or where it was moved for review, and
    only with its audio (Codex review of #239, round 5)."""
    from musaeus.db import open_db, upsert_archive

    db = tmp_path / "old.db"
    conn = open_db(db)
    conn.execute("ALTER TABLE duplicates DROP COLUMN title")  # a catalogue from before
    for path, h, title in [
        ("/lib/tide.m4a", "hk", "The Tide Is High (Remastered 2001)"),
        ("/rev/tide-edit.m4a", "hr", "The Tide Is High (Mono)"),
        ("/was/tide-edit.m4a", "hz", "Another Song"),
    ]:  # its old path, reused
        upsert_archive(
            conn, {"file_path": path, "status": "CATALOGUED", "title": title, "audio_hash": h}
        )
    conn.executemany(
        "INSERT INTO duplicates (group_id, file_path, duplicate_type, status, audio_hash) "
        "VALUES ('sheet', ?, 'PERSON', ?, ?)",
        [("/lib/tide.m4a", "keep", "hk"), ("/was/tide-edit.m4a", "archive", "hr")],
    )
    conn.execute(
        "INSERT INTO events (run_id, ts, event_type, file_path, old_value, new_value) VALUES "
        "('sheet', '2026-10-21', 'DUPE_MOVED_FOR_REVIEW', '/rev/tide-edit.m4a', "
        "'/was/tide-edit.m4a', '/rev/tide-edit.m4a')"
    )
    conn.commit()
    conn.close()
    conn = open_db(db)
    got = dict(conn.execute("SELECT status, title FROM duplicates").fetchall())
    assert got == {
        "keep": "The Tide Is High (Remastered 2001)",
        "archive": "The Tide Is High (Mono)",
    }


@pytest.mark.parametrize(
    ("title", "album"),
    [
        ("Live And Let Die", "Use Your Illusion I"),
        ("How Do I Live", ""),
        ("Live", "Best Of The Bangles"),
        ("Something To Live For", "Barney Bentall And The Legendary Hearts"),
        ("Live It Up, Pts. 1 & 2", ""),
        ("Live Is Life", "Live Is Life - Single"),
    ],
)
def test_live_in_a_songs_name_is_no_live_recording(title, album):
    """2026-11-01: 21 studio songs named "Live ..." ranked as live and lost to any copy."""
    from musaeus.stages.dupe_resolver import _is_live

    assert not _is_live({"title": title, "album": album})


@pytest.mark.parametrize(
    ("title", "album"),
    [
        ("Song (Live)", ""),
        ("Song - Live", ""),
        ("Song (Live At Leeds)", ""),
        ("Blee Blop Blues (Live (1957/Newport))", ""),
        ("Live From Matt Molloy's Pub", ""),
        ("Song", "April Wine Live"),
        ("Song", "Live!"),
        ("Song", "Live 8: One Day One Concert One World"),
        ("Song", "Live 1975"),
        ("Song", "Unplugged"),
        ("Synchronicity I (Live In Atlanta, 1983 - Remastered 2003)", "Synchronicity"),
    ],
)
def test_a_live_label_phrase_or_album_is_still_live(title, album):
    from musaeus.stages.dupe_resolver import _is_live

    assert _is_live({"title": title, "album": album})


def test_a_cha_cha_named_after_the_song_is_an_arrangement():
    """Grey, 2026-11-01: "add words then standard rules apply"."""
    from musaeus.stages.dupe_resolver import _is_arranged

    assert _is_arranged({"title": "Moon River Cha Cha"})
    assert _is_arranged({"title": "Moon River (Cha-Cha Version)"})
    assert _is_arranged({"title": "Moon River Cha Cha (Remastered (2003))"})
    assert not _is_arranged({"title": "Cha Cha Slide"})


class TestAGroupWithNothingLeft:
    """2026-11-11: 13 groups whose every copy had been refused again on arrival
    (songs deleted on purpose) -- no catalogue row, no file. Each run said "the
    copy to keep is not on disk -- nothing moved" and left them pending."""

    def _gone_group(self, ctx):
        paths = [str(ctx.inbox / f"gone_{i}.flac") for i in range(3)]  # never created
        ctx.conn.executemany(
            "INSERT INTO duplicates (group_id, file_path, duplicate_type, confidence, run_id, audio_hash) "
            "VALUES ('dup_gone', ?, 'EXACT', 1.0, 'r', 'h_gone')",
            [(p,) for p in paths],
        )
        ctx.conn.commit()

    def test_it_is_closed_not_left_pending(self, ctx):
        self._gone_group(ctx)
        result = DupeResolverStage().execute(ctx)
        statuses = {r[0] for r in ctx.conn.execute(
            "SELECT status FROM duplicates WHERE group_id = 'dup_gone'")}  # fmt: skip
        assert statuses == {"stale"}
        assert not any("not on disk" in n for n in result.notes), result.notes
        assert result.files_errored == 0

    def test_a_dry_run_closes_nothing(self, ctx_dry):
        self._gone_group(ctx_dry)
        DupeResolverStage().execute(ctx_dry)
        statuses = {r[0] for r in ctx_dry.conn.execute(
            "SELECT status FROM duplicates WHERE group_id = 'dup_gone'")}  # fmt: skip
        assert statuses == {"pending"}

    def test_catalogued_copies_whose_files_are_away_stay_pending(self, ctx):
        """A drive away for a while: the rows are still catalogued, the files
        missing. The group must still be there when the drive is back."""
        from musaeus.db import upsert_archive

        paths = [ctx.inbox / f"away_{i}.flac" for i in range(2)]  # never created
        for p in paths:
            upsert_archive(ctx.conn, {"file_path": str(p), "audio_hash": f"pcm:{p.name}",
                                      "status": "CATALOGUED", "artist": "A", "album": "B",
                                      "title": "T", "bitrate": 900_000, "size_bytes": 100})  # fmt: skip
        ctx.conn.commit()
        _stage_duplicate_pair(ctx, "near_away", paths[0], paths[1], dtype="NEAR")
        DupeResolverStage().execute(ctx)
        statuses = {r[0] for r in ctx.conn.execute(
            "SELECT status FROM duplicates WHERE group_id = 'near_away'")}  # fmt: skip
        assert statuses == {"pending"}, statuses
