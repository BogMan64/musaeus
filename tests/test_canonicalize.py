"""
Tests for CanonicalizeStage — bring CATALOGUED files to ALAC-in-.m4a
(lossless sources) or 256k AAC-in-.m4a (sub-lossless sources), based on
real ffprobe codec rather than file extension.

Uses real ffmpeg-generated audio files (not mocked) because this stage's
entire purpose is real codec conversion -- a mock would hide exactly the
kind of bug these tests exist to catch (e.g. the "-f mp4" output-format
fix, discovered only by actually running ffmpeg against a real file).
Skips all tests if ffmpeg/ffprobe are not available.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from musaeus.config import MusicConfig
from musaeus.context import RunContext
from musaeus.db import open_db, upsert_archive
from musaeus.stages.canonicalize import CanonicalizeStage

pytestmark = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="ffmpeg/ffprobe not available",
)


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


@pytest.fixture
def ctx_dry(cfg: MusicConfig) -> RunContext:
    cfg.ensure_dirs()
    conn = open_db(cfg.db_path)
    return RunContext.new(cfg, conn, dry_run=True)


def _gen_audio(path: Path, codec: str, duration: int = 2) -> None:
    """Generate a short synthetic audio file with a real codec via ffmpeg."""
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:duration={duration}",
        "-c:a",
        codec,
        str(path),
    ]
    subprocess.run(cmd, capture_output=True, check=True)


def _probe_codec(path: Path) -> str:
    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=codec_name",
            "-of",
            "csv=p=0",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def _register_catalogued(ctx: RunContext, path: Path, codec: str, ext: str) -> None:
    upsert_archive(
        ctx.conn,
        {
            "file_path": str(path),
            "filename": path.name,
            "ext": ext,
            "status": "CATALOGUED",
            "codec": codec,
            "artist": "Test Artist",
            "title": "Test Title",
            "bitrate": 128000,
            "sample_rate": 44100,
            "channels": 1,
            "duration": 2.0,
            # Sentinel hashes every row before Canonicalize runs; the stage's
            # effect check confirms the hash survives conversion, and a
            # failed check now fails the stage (review of slice D, finding 3).
            "audio_hash": "a" * 64,
        },
    )
    ctx.conn.commit()


# ── PASSTHROUGH ────────────────────────────────────────────────────────────────


class TestPassthrough:
    def test_alac_in_m4a_untouched(self, ctx):
        path = ctx.inbox / "already_alac.m4a"
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        _gen_audio(path, "alac")
        _register_catalogued(ctx, path, "alac", ".m4a")

        result = CanonicalizeStage().execute(ctx)

        assert result.success is True
        assert result.files_changed == 1
        row = ctx.conn.execute("SELECT canon_action, file_path FROM archive").fetchone()
        assert row["canon_action"] == "PASSTHROUGH"
        assert row["file_path"] == str(path)
        assert path.exists()  # never rewritten

    def test_aac_in_m4a_untouched(self, ctx):
        path = ctx.inbox / "already_aac.m4a"
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        _gen_audio(path, "aac")
        _register_catalogued(ctx, path, "aac", ".m4a")

        CanonicalizeStage().execute(ctx)

        row = ctx.conn.execute("SELECT canon_action FROM archive").fetchone()
        assert row["canon_action"] == "PASSTHROUGH"


class TestLossyGoesOnTheWantedList:
    """Grey, 2026-09-27: every lossy arrival belongs on TuneMyMusic.csv, the
    list of tracks to find in lossless. Only files Canonicalize CONVERTED
    (MP3 -> AAC) were listed; an AAC-in-.m4a arrival passed straight
    through, and 48 of the library's 51 lossy masters were on no list."""

    def _named(self, ctx, path, codec, title, artist="Jr. Walker", album="Shotgun"):
        _register_catalogued(ctx, path, codec, path.suffix)
        ctx.conn.execute(
            "UPDATE archive SET title = ?, artist = ?, album = ? WHERE file_path = ?",
            (title, artist, album, str(path)),
        )
        ctx.conn.commit()

    def _rows(self, ctx):
        import csv as _csv

        p = ctx.config.tunemymusic_csv_path
        if not p.exists():
            return []
        with open(p, newline="", encoding="utf-8") as fh:
            return list(_csv.reader(fh))[1:]

    def test_a_lossy_file_kept_as_it_is_goes_on_the_list(self, ctx):
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        path = ctx.inbox / "Jr. Walker - Shotgun.m4a"
        _gen_audio(path, "aac")
        self._named(ctx, path, "aac", "Shotgun")
        CanonicalizeStage().execute(ctx)
        assert ["Shotgun", "Jr. Walker", "Shotgun"] in self._rows(ctx)

    def test_a_lossless_file_does_not(self, ctx):
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        path = ctx.inbox / "Jr. Walker - Shotgun.m4a"
        _gen_audio(path, "alac")
        self._named(ctx, path, "alac", "Shotgun")
        CanonicalizeStage().execute(ctx)
        assert self._rows(ctx) == []

    def test_a_track_already_on_the_list_is_not_added_twice(self, ctx):
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        ctx.config.tunemymusic_csv_path.parent.mkdir(parents=True, exist_ok=True)
        ctx.config.tunemymusic_csv_path.write_text(
            '"Title","Artist","Album"\r\n"Shotgun","Jr. Walker",""\r\n', encoding="utf-8"
        )
        path = ctx.inbox / "Jr. Walker - Shotgun.m4a"
        _gen_audio(path, "aac")
        self._named(ctx, path, "aac", "Shotgun")
        CanonicalizeStage().execute(ctx)
        assert [r[:2] for r in self._rows(ctx)].count(["Shotgun", "Jr. Walker"]) == 1

    def test_a_converted_file_is_listed_by_its_tags_not_its_file_name(self, ctx):
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        path = ctx.inbox / "track07.mp3"
        _gen_audio(path, "libmp3lame")
        self._named(ctx, path, "mp3", "Shotgun")
        CanonicalizeStage().execute(ctx)
        assert ["Shotgun", "Jr. Walker", "Shotgun"] in self._rows(ctx)


# ── CONVERTED (lossless -> ALAC) ──────────────────────────────────────────────


class TestConvert:
    def test_flac_converted_to_alac(self, ctx):
        path = ctx.inbox / "source.flac"
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        _gen_audio(path, "flac")
        _register_catalogued(ctx, path, "flac", ".flac")

        result = CanonicalizeStage().execute(ctx)

        assert result.success is True
        assert result.files_changed == 1

        row = ctx.conn.execute("SELECT canon_action, file_path, ext FROM archive").fetchone()
        assert row["canon_action"] == "CONVERTED"
        assert row["ext"] == ".m4a"
        new_path = Path(row["file_path"])
        assert new_path.suffix == ".m4a"
        assert new_path.exists()
        assert not path.exists()  # original .flac gone
        assert _probe_codec(new_path) == "alac"
        assert new_path.read_bytes()[8:12] == b"M4A ", (
            "an isom label reads as corrupted in PerfectTUNES"
        )

    def test_duration_preserved(self, ctx):
        path = ctx.inbox / "source.flac"
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        _gen_audio(path, "flac", duration=5)
        _register_catalogued(ctx, path, "flac", ".flac")

        CanonicalizeStage().execute(ctx)

        row = ctx.conn.execute("SELECT file_path FROM archive").fetchone()
        out = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                # nosemgrep: duration-ffprobe-outside-duration-module -- asserts on the ffprobe command itself, so it must spell it out
                "format=duration",
                "-of",
                "csv=p=0",
                row["file_path"],
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        assert abs(float(out.stdout.strip()) - 5.0) < 1.0


# ── TRANSCODED (sub-lossless -> AAC) ──────────────────────────────────────────


class TestTranscode:
    def test_mp3_transcoded_to_aac(self, ctx):
        path = ctx.inbox / "source.mp3"
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        _gen_audio(path, "libmp3lame")
        _register_catalogued(ctx, path, "mp3", ".mp3")

        result = CanonicalizeStage().execute(ctx)

        assert result.success is True
        row = ctx.conn.execute("SELECT canon_action, file_path, ext FROM archive").fetchone()
        assert row["canon_action"] == "TRANSCODED"
        assert row["ext"] == ".m4a"
        new_path = Path(row["file_path"])
        assert new_path.exists()
        assert not path.exists()
        assert _probe_codec(new_path) == "aac"
        assert new_path.read_bytes()[8:12] == b"M4A ", (
            "an isom label reads as corrupted in PerfectTUNES"
        )

    def test_transcode_logged_to_tunemymusic_csv(self, ctx):
        path = ctx.inbox / "source.mp3"
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        _gen_audio(path, "libmp3lame")
        _register_catalogued(ctx, path, "mp3", ".mp3")

        CanonicalizeStage().execute(ctx)

        csv_path = ctx.config.tunemymusic_csv_path
        assert csv_path.exists()
        content = csv_path.read_text(encoding="utf-8")
        assert "Title,Artist,Album" in content  # importable header, matches batch_*.csv
        # The track identity from its tags, not its filename ("source") --
        # the filename is what this asserted until 2026-09-27, and it is
        # how every converted file was listed as "track07" with no artist.
        assert "Test Title,Test Artist" in content
        assert "source" not in content
        # Codec is diagnostic and stays in the archive row; this file is
        # Title,Artist,Album so it can be imported.
        assert "MP3" not in content


# ── Idempotency / re-run behaviour ─────────────────────────────────────────────


class TestIdempotency:
    def test_already_canonicalized_file_skipped_on_rerun(self, ctx):
        path = ctx.inbox / "source.flac"
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        _gen_audio(path, "flac")
        _register_catalogued(ctx, path, "flac", ".flac")

        first = CanonicalizeStage().execute(ctx)
        assert first.files_changed == 1

        second = CanonicalizeStage().execute(ctx)
        assert second.files_processed == 0
        assert second.files_changed == 0

    def test_force_reprocesses(self, ctx):
        path = ctx.inbox / "source.flac"
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        _gen_audio(path, "flac")
        _register_catalogued(ctx, path, "flac", ".flac")

        CanonicalizeStage().execute(ctx)
        ctx.set("canonicalize_force", True)
        second = CanonicalizeStage().execute(ctx)
        # Already-ALAC-in-m4a after first run -> PASSTHROUGH on forced re-run
        assert second.files_processed == 1


# ── Error handling ────────────────────────────────────────────────────────────


class TestErrorHandling:
    def test_missing_file_reported_not_crash(self, ctx):
        missing = ctx.inbox / "gone.flac"
        _register_catalogued(ctx, missing, "flac", ".flac")

        result = CanonicalizeStage().execute(ctx)

        assert result.files_errored == 1
        assert any("missing" in e.lower() for e in result.errors)


# ── STAGING flow (Grey's 2026-08-11 design decision) ───────────────────────────


class TestStagingFlow:
    def test_converted_file_lands_in_staging_not_inbox(self, ctx):
        """CONVERT/TRANSCODE output must land in config.staging, never as
        a sibling of the source in INBOX. Canonicalize's job stops at a
        verified STAGING copy -- ALAC-Library placement is Finalize's."""
        path = ctx.inbox / "source.flac"
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        _gen_audio(path, "flac")
        _register_catalogued(ctx, path, "flac", ".flac")

        CanonicalizeStage().execute(ctx)

        row = ctx.conn.execute("SELECT file_path FROM archive").fetchone()
        new_path = Path(row["file_path"])
        assert new_path.parent == ctx.staging
        assert not (ctx.inbox / "source.m4a").exists()

    def test_db_collision_leaves_source_and_staged_file_untouched(self, ctx):
        """A real UNIQUE collision on archive.file_path (another row
        already holding the exact STAGING path this row would take) must
        revert nothing on disk: the pre-conversion INBOX original is
        never deleted, and the verified STAGING copy is left in place
        for manual review rather than being wired into the DB."""
        path = ctx.inbox / "source.flac"
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        _gen_audio(path, "flac")
        _register_catalogued(ctx, path, "flac", ".flac")

        row_id = ctx.conn.execute(
            "SELECT id FROM archive WHERE file_path = ?", (str(path),)
        ).fetchone()["id"]
        colliding_staging_path = ctx.staging / f"{row_id}_source.m4a"

        # A decoy row that already occupies the exact path this row's
        # verified STAGING copy would be recorded at. canonicalized_at is
        # set so _get_pending() doesn't also pick up this decoy itself
        # (it exists purely to hold the colliding file_path).
        upsert_archive(
            ctx.conn,
            {
                "file_path": str(colliding_staging_path),
                "status": "CATALOGUED",
            },
        )
        ctx.conn.execute(
            "UPDATE archive SET decode_ok = 1, canonicalized_at = datetime('now') WHERE file_path = ?",
            (str(colliding_staging_path),),
        )
        ctx.conn.commit()

        result = CanonicalizeStage().execute(ctx)

        assert result.files_errored == 1
        assert path.exists()  # original untouched
        assert colliding_staging_path.exists()  # staged copy left behind for review

        row = ctx.conn.execute(
            "SELECT canonicalized_at FROM archive WHERE id = ?", (row_id,)
        ).fetchone()
        assert row["canonicalized_at"] is None

        events = ctx.conn.execute(
            "SELECT event_type FROM events WHERE event_type='CANONICALIZE_DB_COLLISION'"
        ).fetchall()
        assert len(events) == 1

    def test_failed_verification_leaves_marked_file_in_staging(self, ctx, monkeypatch):
        """A verification failure must never silently delete the STAGING
        attempt or silently retry -- it's renamed to .FAILED_VERIFY and
        left there, with a CANONICALIZE_VERIFY_FAILED event logged, and
        the original INBOX source is never touched."""
        from musaeus.stages import canonicalize as canon_mod

        path = ctx.inbox / "source.flac"
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        _gen_audio(path, "flac")
        _register_catalogued(ctx, path, "flac", ".flac")

        def _fail_verify(source, output):
            raise canon_mod.CanonicalizeError("simulated verification failure")

        monkeypatch.setattr(canon_mod, "_verify_conversion", _fail_verify)

        result = CanonicalizeStage().execute(ctx)

        assert result.files_errored == 1
        assert path.exists()  # original completely untouched

        failed = list(ctx.staging.glob("*.FAILED_VERIFY"))
        assert len(failed) == 1

        row = ctx.conn.execute("SELECT canonicalized_at FROM archive").fetchone()
        assert row["canonicalized_at"] is None

        events = ctx.conn.execute(
            "SELECT note FROM events WHERE event_type='CANONICALIZE_VERIFY_FAILED'"
        ).fetchall()
        assert len(events) == 1
        assert "simulated verification failure" in events[0]["note"]

    def test_full_pipeline_leaves_staging_empty(self, ctx):
        """End-to-end: real Canonicalize (flac -> STAGING) followed by
        real Finalize (STAGING -> ALAC-Library) must leave STAGING
        completely empty, matching Grey's design: STAGING should be
        empty at the end of any clean run, and anything left behind is
        itself a signal to check."""
        from musaeus.stages.finalize import FinalizeStage

        path = ctx.inbox / "source.flac"
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        _gen_audio(path, "flac")
        _register_catalogued(ctx, path, "flac", ".flac")

        # Act 1's decode gate, as the pipeline runs it: Finalize files only
        # an arrival that decoded clean (Grey's code review, 2026-10-11).
        from musaeus.stages.corrupt import CorruptStage

        gate = CorruptStage()
        gated = gate._make_result()
        gate._gate_new_arrivals(ctx, gated, dry_run=False)
        assert gated.success and not gated.errors

        canon_result = CanonicalizeStage().execute(ctx)
        assert canon_result.success is True

        staged = list(ctx.staging.glob("*.m4a"))
        assert len(staged) == 1  # confirms the STAGING hop actually happened

        finalize_result = FinalizeStage().execute(ctx)
        assert finalize_result.success is True
        assert finalize_result.files_changed == 1

        assert list(ctx.staging.rglob("*")) == []  # nothing left behind

        row = ctx.conn.execute("SELECT file_path, finalized_at FROM archive").fetchone()
        assert row["finalized_at"] is not None
        final_path = Path(row["file_path"])
        assert final_path.exists()
        # Finalize files the MASTER in ALAC-Archival since 2026-09-25.
        assert final_path.is_relative_to(ctx.config.alac_archive)  # landed as a master


# ── Dry run ───────────────────────────────────────────────────────────────────


class TestDryRun:
    def test_dry_run_makes_no_changes(self, ctx_dry):
        path = ctx_dry.inbox / "source.flac"
        ctx_dry.inbox.mkdir(parents=True, exist_ok=True)
        _gen_audio(path, "flac")
        _register_catalogued(ctx_dry, path, "flac", ".flac")

        result = CanonicalizeStage().execute(ctx_dry)

        assert result.dry_run is True
        assert any("CONVERTED" in n for n in result.notes)
        # Nothing should actually have been written.
        assert path.exists()
        assert not (ctx_dry.inbox / "source.m4a").exists()

        row = ctx_dry.conn.execute("SELECT canonicalized_at FROM archive").fetchone()
        assert row["canonicalized_at"] is None


# ── the preview must be the run's own answer ─────────────────────────────────
#
# dry_run() called _decide_action(row) with no source path, so it neither got
# the ext/codec resolution nor knew about UNKNOWN. It disagreed with run() in
# BOTH directions about an irreversible operation: an AAC-in-.m4a row with an
# empty `ext` column previewed as a 256k lossy TRANSCODE that run() actually
# passes through, and an UNKNOWN codec -- which run() REFUSES -- previewed as
# TRANSCODED, because the ternary had no branch for it.


class TestDryRunAgreesWithRun:
    def test_decide_action_needs_the_source_to_be_right(self):
        from pathlib import Path

        from musaeus.stages.canonicalize import CanonicalizeStage

        s = CanonicalizeStage()
        row = {"codec": "aac", "ext": ""}
        assert s._decide_action(row, Path("/x/a.m4a")) == "PASSTHROUGH"
        assert s._decide_action(row) == "TRANSCODE", (
            "if this ever agrees, the test below stops proving anything"
        )

    def test_unknown_is_a_category_not_a_transcode(self):
        from pathlib import Path

        from musaeus.stages.canonicalize import CanonicalizeStage

        s = CanonicalizeStage()
        assert s._decide_action({"codec": "dts"}, Path("/x/a.mkv")) == "UNKNOWN"

    def test_the_preview_counts_a_refusal_as_a_refusal(self, tmp_path):
        """An UNKNOWN row must not be previewed as 'would be TRANSCODED'."""

        from musaeus.config import MusicConfig
        from musaeus.context import RunContext
        from musaeus.db import open_db, upsert_archive
        from musaeus.stages.canonicalize import CanonicalizeStage

        cfg = MusicConfig(
            vault_root=tmp_path,
            inbox=tmp_path / "INBOX",
            staging=tmp_path / "STAGING",
            quarantine=tmp_path / "QUARANTINE",
            runs_root=tmp_path / "RUNS",
            meta_dir=tmp_path / "MetaData",
            alac_library=tmp_path / "ALAC-Library",
            db_path=tmp_path / "musaeus.db",
        )
        cfg.ensure_dirs()
        conn = open_db(cfg.db_path)
        ctx = RunContext.new(cfg, conn, dry_run=True)

        # A row whose answer DEPENDS on the source path: aac + empty ext is
        # PASSTHROUGH with the path and TRANSCODE without it. A dts row would
        # be UNKNOWN either way and would not discriminate.
        f = cfg.inbox / "already fine.m4a"
        # Real audio: an unreadable .m4a is refused, not passed through (#234).
        _gen_audio(f, "aac")
        upsert_archive(
            conn,
            {
                "file_path": str(f),
                "status": "CATALOGUED",
                "codec": "aac",
                "ext": "",
                "artist": "A",
                "title": "B",
            },
        )
        # ...and one the run would REFUSE outright.
        g = cfg.inbox / "mystery.mkv"
        g.write_bytes(b"not really audio")
        upsert_archive(
            conn,
            {
                "file_path": str(g),
                "status": "CATALOGUED",
                "codec": "dts",
                "artist": "C",
                "title": "D",
            },
        )
        conn.commit()

        result = CanonicalizeStage().dry_run(ctx)
        notes = " ".join(result.notes)
        assert "PASSTHROUGH: 1" in notes, f"preview disagrees with run: {notes}"
        assert "REFUSED" in notes, notes
        assert "TRANSCODED: 1" not in notes, notes


class TestVerifyEffectChecksTheClaim:
    """verify_effect asserted "must be alac" for every sampled row, but the
    CANONICALIZE event is logged for PASSTHROUGH too -- whose definition is
    "already ALAC-in-.m4a, or already AAC-in-.m4a. Nothing to convert."

    On 2026-09-03 that sealed canonicalize ✗UNVERIFIED because five
    correctly-untouched AAC files were reported as "still aac, not alac".
    That is the 2026-09-01 honesty fix inverted: a seal that cries wolf is
    discarded as fast as one that lies. Each outcome now answers for its
    own contract."""

    @pytest.fixture(autouse=True)
    def _stand_ins_decode(self, monkeypatch):
        # These rows are one-byte stand-ins with a faked probe: each outcome's
        # contract is under test here, not the decode, which has its own test
        # (test_review86_canonicalize_truncation.py).
        monkeypatch.setattr("musaeus.stages.canonicalize.decodes_cleanly", lambda p: (True, None))

    def _row(self, ctx, path: Path, claimed: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        upsert_archive(
            ctx.conn,
            {
                "file_path": str(path),
                "status": "CATALOGUED",
                "audio_hash": "a" * 64,
                "duration": 100.0,
            },
        )
        # run() writes canon_action on the row AND logs the event with the
        # same string. The fixture has to do both, or it tests a shape
        # production never produces -- which is how the seal came to read its
        # claim from the event join in the first place. upsert_archive has no
        # canon_action field, so this mirrors run()'s own direct UPDATE.
        ctx.conn.execute(
            "UPDATE archive SET canon_action = ? WHERE file_path = ?", (claimed, str(path))
        )
        ctx.log_event("CANONICALIZE", file_path=str(path), new_value=claimed, stage="canonicalize")
        ctx.conn.commit()

    def _probe(self, codec: str):
        return {"streams": [{"codec_type": "audio", "codec_name": codec, "duration": "100.0"}]}

    @pytest.mark.parametrize(
        "claimed,codec",
        [
            ("PASSTHROUGH", "aac"),  # the false positive that started this
            ("PASSTHROUGH", "alac"),
            ("CONVERTED", "alac"),
            ("TRANSCODED", "aac"),
        ],
    )
    def test_an_outcome_that_honoured_its_contract_is_not_flagged(
        self, ctx, tmp_path, monkeypatch, claimed, codec
    ):
        f = tmp_path / "INBOX" / f"{claimed}_{codec}.m4a"
        self._row(ctx, f, claimed)
        monkeypatch.setattr(
            "musaeus.stages.canonicalize._probe_streams", lambda _p: self._probe(codec)
        )
        problems = CanonicalizeStage().verify_effect(ctx, _StageResultStub())
        assert problems == [], problems

    @pytest.mark.parametrize(
        "claimed,codec",
        [
            ("CONVERTED", "aac"),  # claimed a lossless conversion, still lossy
            ("TRANSCODED", "alac"),  # claimed a 256k AAC export, is not
            ("PASSTHROUGH", "mp3"),  # "already canonical" and demonstrably not
        ],
    )
    def test_an_outcome_that_broke_its_contract_is_still_caught(
        self, ctx, tmp_path, monkeypatch, claimed, codec
    ):
        f = tmp_path / "INBOX" / f"bad_{claimed}_{codec}.m4a"
        self._row(ctx, f, claimed)
        monkeypatch.setattr(
            "musaeus.stages.canonicalize._probe_streams", lambda _p: self._probe(codec)
        )
        problems = CanonicalizeStage().verify_effect(ctx, _StageResultStub())
        assert len(problems) == 1
        assert claimed in problems[0] and codec in problems[0]


class _StageResultStub:
    """verify_effect only needs the argument to exist."""

    files_changed = 0


class TestVerifyEffectFailsClosed:
    """P1-5, fixed 2026-09-05. The claim was read from the CANONICALIZE
    event's new_value through a JOIN, and any value outside
    {CONVERTED, TRANSCODED} fell back to the permissive ("alac", "aac") set
    -- where every plausible codec passes and the check stops discriminating
    while still printing a seal.

    A default in a verification seal must fail closed."""

    def _probe(self, codec: str):
        return {"streams": [{"codec_type": "audio", "codec_name": codec, "duration": "100.0"}]}

    def _row(self, ctx, path: Path, canon_action) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        upsert_archive(
            ctx.conn,
            {
                "file_path": str(path),
                "status": "CATALOGUED",
                "audio_hash": "a" * 64,
                "duration": 100.0,
            },
        )
        ctx.conn.execute(
            "UPDATE archive SET canon_action = ? WHERE file_path = ?", (canon_action, str(path))
        )
        ctx.log_event(
            "CANONICALIZE", file_path=str(path), new_value=canon_action, stage="canonicalize"
        )
        ctx.conn.commit()

    @pytest.mark.parametrize("canon_action", ["REMASTERED", "", None])
    def test_an_unrecognised_outcome_is_refused_not_waved_through(
        self, ctx, tmp_path, monkeypatch, canon_action
    ):
        f = tmp_path / "INBOX" / "unknown_outcome.m4a"
        self._row(ctx, f, canon_action)
        # alac would satisfy the old permissive fallback and pass silently.
        monkeypatch.setattr(
            "musaeus.stages.canonicalize._probe_streams", lambda _p: self._probe("alac")
        )
        problems = CanonicalizeStage().verify_effect(ctx, _StageResultStub())
        assert problems, "an outcome this check cannot verify must not be sealed as verified"
        assert "does not know how to verify" in problems[0]

    def test_the_claim_comes_from_the_row_not_the_event(self, ctx, tmp_path, monkeypatch):
        """canon_action is authoritative. If the event disagrees -- a stale
        or second event for the same path -- the row wins."""
        f = tmp_path / "INBOX" / "disagreement.m4a"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x")
        upsert_archive(
            ctx.conn,
            {
                "file_path": str(f),
                "status": "CATALOGUED",
                "audio_hash": "a" * 64,
                "duration": 100.0,
            },
        )
        ctx.conn.execute(
            "UPDATE archive SET canon_action='CONVERTED' WHERE file_path = ?", (str(f),)
        )  # the row says lossless
        ctx.log_event(
            "CANONICALIZE", file_path=str(f), new_value="TRANSCODED", stage="canonicalize"
        )
        ctx.conn.commit()
        # aac satisfies the EVENT's claim but breaks the ROW's.
        monkeypatch.setattr(
            "musaeus.stages.canonicalize._probe_streams", lambda _p: self._probe("aac")
        )
        problems = CanonicalizeStage().verify_effect(ctx, _StageResultStub())
        assert problems, "the row claimed CONVERTED; aac does not honour that"


# ── Surround is downmixed to stereo (Grey, 2026-10-24) ────────────────────────


def _gen_channels(path: Path, codec: str, channels: int) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
         "-ac", str(channels), "-c:a", codec, str(path)],
        capture_output=True, check=True,
    )  # fmt: skip


def _probe_channels(path: Path) -> int:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
         "stream=channels", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    return int(out.stdout.strip())


class TestSurroundIsDownmixed:
    """Grey, 2026-10-24: a 5.1 Beatles "Lucy In The Sky With Diamonds (2017 Mix)"
    became 6-channel AAC in the master library. Surround is downmixed to
    stereo on the way in; the song is kept. Mono stays mono (2026-09-02)."""

    @pytest.mark.parametrize(
        ("name", "codec", "ext", "canon_codec"),
        [("s.flac", "flac", ".flac", "alac"), ("s.m4a", "alac", ".m4a", "alac"),
         ("s.m4a", "aac", ".m4a", "aac")],
    )  # fmt: skip
    def test_six_channels_become_two(self, ctx, name, codec, ext, canon_codec):
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        path = ctx.inbox / name
        _gen_channels(path, codec, 6)
        _register_catalogued(ctx, path, codec, ext)
        ctx.conn.execute("UPDATE archive SET channels = 6")
        ctx.conn.commit()

        result = CanonicalizeStage().execute(ctx)

        assert result.success is True
        row = ctx.conn.execute("SELECT file_path, channels FROM archive").fetchone()
        out = Path(row["file_path"])
        assert _probe_channels(out) == 2 and _probe_codec(out) == canon_codec
        assert row["channels"] == 2, "the row says what the file now is"

    def test_a_downmix_marks_the_hash_as_the_audio_it_arrived_with(self, ctx):
        """M2, audit 2026-12-01: the arrival hash is kept on purpose -- the
        purge script and dedupe recognise the same file arriving again by it --
        but downstream must be able to tell it from a fact about the file."""
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        path = ctx.inbox / "s.flac"
        _gen_channels(path, "flac", 6)
        _register_catalogued(ctx, path, "flac", ".flac")
        ctx.conn.execute("UPDATE archive SET channels = 6")
        ctx.conn.commit()
        arrived = ctx.conn.execute("SELECT audio_hash FROM archive").fetchone()[0]

        CanonicalizeStage().execute(ctx)

        sql = "SELECT audio_hash, audio_hash_is_arrival FROM archive"
        row = ctx.conn.execute(sql).fetchone()
        assert row["audio_hash"] == arrived, "dedupe and purge still recognise the arrival"
        assert row["audio_hash_is_arrival"] == 1

    def test_a_downmix_is_marked_when_a_later_channel_probe_fails(self, ctx, monkeypatch):
        """CodeRabbit, #359: the marker came from a SECOND probe made only to
        word the message. If that probe failed, a verified 6-to-2 downmix went
        unmarked and doctor could read its arrival hash as a fact about the
        file. The count verified during conversion is the evidence."""
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        path = ctx.inbox / "s.flac"
        _gen_channels(path, "flac", 6)
        _register_catalogued(ctx, path, "flac", ".flac")
        # Any later probe - the one the message used to make - now fails.
        monkeypatch.setattr(
            CanonicalizeStage, "_resolve_channels", staticmethod(lambda row, source: None)
        )

        CanonicalizeStage().execute(ctx)

        sql = "SELECT audio_hash_is_arrival FROM archive"
        row = ctx.conn.execute(sql).fetchone()
        assert row["audio_hash_is_arrival"] == 1

    def test_a_lossless_conversion_does_not_mark_the_hash(self, ctx):
        """ALAC conversion leaves the PCM as it was, so the row still describes
        its file and nothing downstream needs a caveat."""
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        path = ctx.inbox / "s.flac"
        _gen_channels(path, "flac", 2)
        _register_catalogued(ctx, path, "flac", ".flac")

        CanonicalizeStage().execute(ctx)

        sql = "SELECT audio_hash_is_arrival FROM archive"
        row = ctx.conn.execute(sql).fetchone()
        assert row["audio_hash_is_arrival"] in (0, None)

    def test_mono_stays_mono(self, ctx):
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        path = ctx.inbox / "m.flac"
        _gen_channels(path, "flac", 1)
        _register_catalogued(ctx, path, "flac", ".flac")

        CanonicalizeStage().execute(ctx)

        row = ctx.conn.execute("SELECT file_path FROM archive").fetchone()
        assert _probe_channels(Path(row["file_path"])) == 1

    def test_the_file_decides_not_a_stale_row(self, ctx):
        """Codex review of #234: a row saying 2 channels let 6-channel AAC pass through."""
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        path = ctx.inbox / "s.m4a"
        _gen_channels(path, "aac", 6)
        _register_catalogued(ctx, path, "aac", ".m4a")
        ctx.conn.execute("UPDATE archive SET channels = 2")
        ctx.conn.commit()

        CanonicalizeStage().execute(ctx)

        row = ctx.conn.execute("SELECT file_path FROM archive").fetchone()
        assert _probe_channels(Path(row["file_path"])) == 2

    def test_an_unreadable_channel_count_is_not_passed_through(self, ctx, monkeypatch):
        """Codex review of #234, round 2: a failed probe fell back to a stale row
        saying 2, and 6-channel AAC passed through unchecked."""
        import musaeus.stages.canonicalize as canon

        ctx.inbox.mkdir(parents=True, exist_ok=True)
        path = ctx.inbox / "s.m4a"
        _gen_channels(path, "aac", 6)
        _register_catalogued(ctx, path, "aac", ".m4a")
        ctx.conn.execute("UPDATE archive SET channels = 2")
        ctx.conn.commit()

        def _fail(_p):
            raise canon.CanonicalizeError("probe failed")

        monkeypatch.setattr(canon, "_probe_streams", _fail)
        CanonicalizeStage().execute(ctx)

        row = ctx.conn.execute("SELECT canon_action, canonicalized_at FROM archive").fetchone()
        assert row["canon_action"] != "PASSTHROUGH" and not row["canonicalized_at"]

    def test_a_stereo_file_with_a_stale_surround_row_is_kept_and_its_row_fixed(self, ctx):
        """Codex review of #234, round 4: passed through as stereo, the row still said
        6, and BPM skipped the song for good as multichannel."""
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        path = ctx.inbox / "s.m4a"
        _gen_channels(path, "alac", 2)
        _register_catalogued(ctx, path, "alac", ".m4a")
        ctx.conn.execute("UPDATE archive SET channels = 6")
        ctx.conn.commit()

        CanonicalizeStage().execute(ctx)

        row = ctx.conn.execute("SELECT canon_action, channels FROM archive").fetchone()
        assert row["canon_action"] == "PASSTHROUGH" and row["channels"] == 2

    def test_a_stale_codec_row_never_sends_lossless_to_aac(self, ctx):
        """Codex review of #234, round 8: a row saying "aac" for a 6-channel ALAC
        file sent lossless audio to a lossy re-encode."""
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        path = ctx.inbox / "s.m4a"
        _gen_channels(path, "alac", 6)
        _register_catalogued(ctx, path, "aac", ".m4a")

        CanonicalizeStage().execute(ctx)

        row = ctx.conn.execute("SELECT file_path FROM archive").fetchone()
        out = Path(row["file_path"])
        assert _probe_codec(out) == "alac" and _probe_channels(out) == 2

    @pytest.mark.parametrize("channels", [6, 2])
    def test_the_row_takes_the_codec_the_file_has(self, ctx, channels):
        """Codex review of #234, round 11 (reproduced): a row saying "aac" kept saying
        it for the ALAC file, and the keep rule ranked the lossless copy as lossy."""
        ctx.inbox.mkdir(parents=True, exist_ok=True)
        path = ctx.inbox / "s.m4a"
        _gen_channels(path, "alac", channels)
        _register_catalogued(ctx, path, "aac", ".m4a")

        CanonicalizeStage().execute(ctx)

        assert ctx.conn.execute("SELECT codec FROM archive").fetchone()["codec"] == "alac"
