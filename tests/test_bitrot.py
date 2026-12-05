"""
Tests for BitRotStage — verify ALAC_Archive content against a
directory-scan baseline (archive_tier_hashes) to catch silent bit rot.
Standalone stage, not part of DEFAULT_PIPELINE.

Second design (2026-08-19, same session): the first version compared
against archive.full_hash instead, but that goes stale for nearly every
finalized file (Canonicalize/Forge/Tagger all legitimately rewrite bytes
after Sentinel computes it). This version establishes its own fresh
baseline from ALAC_Archive's current state and is deliberately not tied
to archive.id/file_path at all -- directory-scan based, keyed by path,
matching ALAC_Archive's own "not DB-row-tracked" design.

Uses real files on disk (not mocked): this stage's whole purpose is a
real hash of real bytes.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from musaeus.config import MusicConfig
from musaeus.context import RunContext
from musaeus.db import open_db, upsert_archive
from musaeus.hasher import file_hash
from musaeus.stages.bitrot import BitRotStage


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


def _archive_file(ctx: RunContext, relpath: str, content: bytes) -> Path:
    path = ctx.config.alac_archive / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _baseline(ctx: RunContext, path: Path) -> None:
    ctx.conn.execute(
        "INSERT INTO archive_tier_hashes (path, sha256, size_bytes) VALUES (?, ?, ?)",
        (str(path), file_hash(path), path.stat().st_size),
    )
    ctx.conn.commit()


def _audio_file(ctx: RunContext, relpath: str, frequency: int = 440) -> Path:
    """A real (tiny) ALAC file: the PCM identity needs audio that decodes."""
    import subprocess

    path = ctx.config.alac_archive / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
         "-i", f"sine=frequency={frequency}:duration=1", "-c:a", "alac", str(path)],
        check=True, stdin=subprocess.DEVNULL,
    )  # fmt: skip
    return path


def _baseline_with_audio(ctx: RunContext, path: Path) -> None:
    from musaeus.hasher import audio_hash

    ctx.conn.execute(
        "INSERT INTO archive_tier_hashes (path, sha256, audio_hash, size_bytes) "
        "VALUES (?, ?, ?, ?)",
        (str(path), file_hash(path), audio_hash(path, strict=True), path.stat().st_size),
    )
    ctx.conn.commit()


class TestRebaseline:
    def test_establishes_baseline_for_all_archive_files(self, ctx):
        _archive_file(ctx, "Artist/Album/a.m4a", b"CONTENT A")
        _archive_file(ctx, "Artist/Album/b.m4a", b"CONTENT B")
        ctx.set("bitrot_rebaseline", True)

        result = BitRotStage().run(ctx)

        assert result.success is True
        assert result.files_changed == 2
        count = ctx.conn.execute("SELECT COUNT(*) FROM archive_tier_hashes").fetchone()[0]
        assert count == 2

    def test_rebaseline_overwrites_existing_entry(self, ctx):
        path = _archive_file(ctx, "Artist/Album/a.m4a", b"ORIGINAL")
        _baseline(ctx, path)
        path.write_bytes(b"CHANGED -- THIS IS NOW THE TRUSTED STATE")
        ctx.set("bitrot_rebaseline", True)

        BitRotStage().run(ctx)

        row = ctx.conn.execute(
            "SELECT sha256 FROM archive_tier_hashes WHERE path = ?", (str(path),)
        ).fetchone()
        assert row["sha256"] == file_hash(path)

    def test_missing_baselines_only_the_files_without_a_row(self, ctx):
        """--missing leaves an existing baseline alone (Grey, 2026-12-04).

        The 19 cat masters with no baseline row needed one; a full rebaseline
        would also rewrite every other SHA-256 and absorb any rot since the
        last pass. The changed file here proves the old row is untouched.
        """
        old = _archive_file(ctx, "Artist/Album/old.m4a", b"ORIGINAL")
        _baseline(ctx, old)
        old.write_bytes(b"CHANGED SINCE THE BASELINE")
        new = _archive_file(ctx, "Artist/Album/new.m4a", b"NEVER BASELINED")
        ctx.set("bitrot_rebaseline", True)
        ctx.set("bitrot_missing", True)

        result = BitRotStage().run(ctx)

        assert result.success is True
        assert result.files_changed == 1
        assert ctx.conn.execute(
            "SELECT sha256 FROM archive_tier_hashes WHERE path = ?", (str(old),)
        ).fetchone()["sha256"] != file_hash(old), "an existing baseline was overwritten"
        assert ctx.conn.execute(
            "SELECT sha256 FROM archive_tier_hashes WHERE path = ?", (str(new),)
        ).fetchone()["sha256"] == file_hash(new)
        assert ctx.conn.execute("SELECT COUNT(*) FROM archive_tier_hashes").fetchone()[0] == 2

    def test_missing_does_not_forget_a_lost_path(self, ctx):
        """A --missing pass is partial: it must never run the gone-path cleanup."""
        gone = _archive_file(ctx, "Artist/Album/gone.m4a", b"LOST")
        _baseline(ctx, gone)
        gone.unlink()
        _archive_file(ctx, "Artist/Album/new.m4a", b"NEW")
        ctx.set("bitrot_rebaseline", True)
        ctx.set("bitrot_missing", True)

        BitRotStage().run(ctx)

        assert (
            ctx.conn.execute(
                "SELECT COUNT(*) FROM archive_tier_hashes WHERE path = ?", (str(gone),)
            ).fetchone()[0]
            == 1
        )

    def test_missing_says_when_every_file_already_has_a_baseline(self, ctx):
        path = _archive_file(ctx, "Artist/Album/a.m4a", b"BASELINED")
        _baseline(ctx, path)
        ctx.set("bitrot_rebaseline", True)
        ctx.set("bitrot_missing", True)

        result = BitRotStage().run(ctx)

        assert result.files_changed == 0
        assert any("already has a baseline" in n for n in result.notes)

    def test_rebaseline_forgets_a_path_whose_file_moved(self, ctx):
        # 2026-10-19: refiles left 5,476 old paths in the baseline, each
        # reported "missing from disk" by every verify after.
        old = _audio_file(ctx, "Pop/Artist/Album/a.m4a")
        _baseline_with_audio(ctx, old)
        new = ctx.config.alac_archive / "Rock" / "Artist" / "Album" / "a.m4a"
        new.parent.mkdir(parents=True)
        old.rename(new)
        ctx.log_event("ORGANIZE_MOVE", file_path=str(old), old_value=str(old), new_value=str(new))
        ctx.set("bitrot_rebaseline", True)

        result = BitRotStage().run(ctx)

        paths = [r[0] for r in ctx.conn.execute("SELECT path FROM archive_tier_hashes")]
        assert paths == [str(new)]
        assert any("no longer on disk: 1" in n for n in result.notes)

    def test_rebaseline_keeps_a_file_lost_without_a_trace(self, ctx):
        # Codex review of #214: a file deleted by accident is not a move.
        # Its row stays, so the next verify still reports it missing.
        lost = _audio_file(ctx, "Pop/Artist/Album/a.m4a")
        _baseline_with_audio(ctx, lost)
        lost.unlink()
        _audio_file(ctx, "Rock/Other/Album/b.m4a", frequency=660)
        ctx.set("bitrot_rebaseline", True)

        result = BitRotStage().run(ctx)

        paths = {r[0] for r in ctx.conn.execute("SELECT path FROM archive_tier_hashes")}
        assert str(lost) in paths
        assert any("no record of where the file went: 1" in n for n in result.notes)

    def test_rebaseline_forgets_a_file_set_aside_in_the_catalogue(self, ctx, tmp_path):
        # The 26 duplicates moved to REVIEW: catalogued at a file that exists.
        old = _audio_file(ctx, "Pop/Artist/Album/a.m4a")
        _baseline_with_audio(ctx, old)
        aside = tmp_path / "REVIEW" / "DUPES_MOVED" / "a.m4a"
        aside.parent.mkdir(parents=True, exist_ok=True)
        old.rename(aside)
        ctx.log_event(
            "DUPE_MOVED_FOR_REVIEW", file_path=str(old), old_value=str(old), new_value=str(aside)
        )
        # A transcoded master keys its audio differently in the catalogue
        # (Codex review of #214, round 3): the move record alone decides.
        upsert_archive(ctx.conn, {"file_path": str(aside), "audio_hash": "source-hash",
                                  "status": "DUPE_REVIEW"})  # fmt: skip
        ctx.conn.commit()
        _audio_file(ctx, "Rock/Other/Album/b.m4a", frequency=660)
        ctx.set("bitrot_rebaseline", True)

        BitRotStage().run(ctx)

        paths = {r[0] for r in ctx.conn.execute("SELECT path FROM archive_tier_hashes")}
        assert str(old) not in paths

    def test_rebaseline_forgets_a_file_deleted_on_purpose(self, ctx):
        # delete_reviewed_tracks denies the audio: a deliberate removal.
        import sqlite3

        gone = _audio_file(ctx, "Pop/Artist/Album/a.m4a")
        _baseline_with_audio(ctx, gone)
        ah = ctx.conn.execute("SELECT audio_hash FROM archive_tier_hashes").fetchone()[0]
        gone.unlink()
        ctx.log_event("DELETED_BY_REVIEW", file_path=str(gone))
        _audio_file(ctx, "Rock/Other/Album/b.m4a", frequency=660)
        led_path = ctx.config.hash_index_path
        led_path.parent.mkdir(parents=True, exist_ok=True)
        led = sqlite3.connect(led_path)
        led.execute("CREATE TABLE denied_hashes (audio_hash TEXT PRIMARY KEY, reason TEXT)")
        led.execute("INSERT INTO denied_hashes VALUES (?, 'deleted by Grey')", (ah,))
        led.commit()
        led.close()
        ctx.set("bitrot_rebaseline", True)

        BitRotStage().run(ctx)

        paths = {r[0] for r in ctx.conn.execute("SELECT path FROM archive_tier_hashes")}
        assert str(gone) not in paths

    def test_rebaseline_keeps_a_lost_copy_though_its_audio_survives(self, ctx):
        # Codex review of #214, round 2: the same audio elsewhere says nothing
        # about this file. With no record of it leaving, its row stays.
        import shutil

        lost = _audio_file(ctx, "Pop/Artist/Album/a.m4a")
        _baseline_with_audio(ctx, lost)
        twin = ctx.config.alac_archive / "Rock" / "Artist" / "Album" / "a.m4a"
        twin.parent.mkdir(parents=True)
        shutil.copy2(lost, twin)
        lost.unlink()
        ctx.set("bitrot_rebaseline", True)

        BitRotStage().run(ctx)

        paths = {r[0] for r in ctx.conn.execute("SELECT path FROM archive_tier_hashes")}
        assert str(lost) in paths

    def test_rebaseline_keeps_a_moved_file_lost_at_its_new_place(self, ctx):
        # Codex review of #214, round 3: moved A -> B, B lost, a twin C
        # survives. The move record does not end at a file: A's row stays.
        import shutil

        a_path = _audio_file(ctx, "Pop/Artist/Album/a.m4a")
        _baseline_with_audio(ctx, a_path)
        b_path = ctx.config.alac_archive / "Rock" / "Artist" / "Album" / "a.m4a"
        b_path.parent.mkdir(parents=True)
        a_path.rename(b_path)
        ctx.log_event(
            "ORGANIZE_MOVE", file_path=str(a_path), old_value=str(a_path), new_value=str(b_path)
        )
        twin = ctx.config.alac_archive / "Jazz" / "Artist" / "Album" / "a.m4a"
        twin.parent.mkdir(parents=True)
        shutil.copy2(b_path, twin)
        b_path.unlink()
        ctx.set("bitrot_rebaseline", True)

        BitRotStage().run(ctx)

        paths = {r[0] for r in ctx.conn.execute("SELECT path FROM archive_tier_hashes")}
        assert str(a_path) in paths

    def test_an_old_move_from_a_path_says_nothing_about_a_later_file_there(self, ctx):
        # Codex review of #214, round 4: song A moved away from a path;
        # another song was baselined there later and lost unrecorded.
        old = ctx.config.alac_archive / "Pop" / "Artist" / "Album" / "a.m4a"
        new = _audio_file(ctx, "Rock/Artist/Album/a.m4a")
        ctx.log_event("ORGANIZE_MOVE", file_path=str(old), old_value=str(old), new_value=str(new))
        ctx.conn.commit()
        later = _audio_file(ctx, "Pop/Artist/Album/a.m4a", frequency=660)
        ctx.conn.execute(
            "INSERT INTO archive_tier_hashes (path, sha256, size_bytes, baselined_at) "
            "VALUES (?, ?, ?, datetime('now', '+1 minute'))",
            (str(later), file_hash(later), later.stat().st_size),
        )
        ctx.conn.commit()
        later.unlink()
        ctx.set("bitrot_rebaseline", True)

        BitRotStage().run(ctx)

        paths = {r[0] for r in ctx.conn.execute("SELECT path FROM archive_tier_hashes")}
        assert str(later) in paths

    def test_no_cleanup_after_a_file_could_not_be_hashed(self, ctx, monkeypatch):
        # Round 4: the moved file's new row was not written, so its old row
        # is all the coverage left.
        from musaeus.stages import bitrot

        old = _audio_file(ctx, "Pop/Artist/Album/a.m4a")
        _baseline_with_audio(ctx, old)
        new = ctx.config.alac_archive / "Rock" / "Artist" / "Album" / "a.m4a"
        new.parent.mkdir(parents=True)
        old.rename(new)
        ctx.log_event("ORGANIZE_MOVE", file_path=str(old), old_value=str(old), new_value=str(new))

        def unreadable(path):
            raise OSError("read error")

        monkeypatch.setattr(bitrot, "file_hash", unreadable)
        ctx.set("bitrot_rebaseline", True)

        BitRotStage().run(ctx)

        paths = {r[0] for r in ctx.conn.execute("SELECT path FROM archive_tier_hashes")}
        assert str(old) in paths

    def test_a_limited_rebaseline_forgets_nothing(self, ctx):
        # Round 4: with a recorded move to an existing file, only the --limit
        # guard keeps this row.
        old = _archive_file(ctx, "Pop/Artist/Album/a.m4a", b"SONG")
        _baseline(ctx, old)
        new = _archive_file(ctx, "Rock/Artist/Album/b.m4a", b"OTHER")
        old.unlink()
        ctx.log_event("ORGANIZE_MOVE", file_path=str(old), old_value=str(old), new_value=str(new))
        ctx.set("bitrot_rebaseline", True)
        ctx.set("bitrot_limit", 1)

        BitRotStage().run(ctx)

        paths = {r[0] for r in ctx.conn.execute("SELECT path FROM archive_tier_hashes")}
        assert str(old) in paths, "a --limit pass saw only part of the archive"

    def test_empty_archive_reports_nothing_to_do(self, ctx):
        ctx.set("bitrot_rebaseline", True)
        result = BitRotStage().run(ctx)
        assert any("nothing to do" in n for n in result.notes)

    def test_dry_run_rebaseline_writes_nothing(self, ctx):
        _archive_file(ctx, "Artist/Album/a.m4a", b"CONTENT")
        ctx.set("bitrot_rebaseline", True)

        result = BitRotStage().dry_run(ctx)

        assert result.files_processed == 1
        count = ctx.conn.execute("SELECT COUNT(*) FROM archive_tier_hashes").fetchone()[0]
        assert count == 0


class TestVerify:
    def test_unchanged_file_reports_ok(self, ctx):
        path = _archive_file(ctx, "Artist/Album/a.m4a", b"CONTENT")
        _baseline(ctx, path)

        result = BitRotStage().run(ctx)

        assert result.success is True
        assert any("ok: 1" in n for n in result.notes)

    def test_changed_bytes_with_no_pcm_identity_are_reported_not_excused(self, ctx):
        """These bytes are not decodable audio, so no PCM identity exists.

        That is the pre-2026-09-08 baseline shape, and it is the case where
        a re-tag cannot be told from rot. It must still be reported: fail
        towards the human, never assume benign.
        """
        path = _archive_file(ctx, "Artist/Album/a.m4a", b"ORIGINAL CONTENT")
        _baseline(ctx, path)
        path.write_bytes(b"CORRUPTED!!CONTENT")  # same length, different bytes

        result = BitRotStage().run(ctx)

        assert result.success is False
        assert any("changed, unclassifiable: 1" in n for n in result.notes)

        events = ctx.conn.execute(
            "SELECT event_type FROM events WHERE event_type='BITROT_DETECTED'"
        ).fetchall()
        assert len(events) == 1

    def test_stored_baseline_never_overwritten_on_mismatch(self, ctx):
        path = _archive_file(ctx, "Artist/Album/a.m4a", b"ORIGINAL CONTENT")
        _baseline(ctx, path)
        original_baseline = ctx.conn.execute(
            "SELECT sha256 FROM archive_tier_hashes WHERE path = ?", (str(path),)
        ).fetchone()["sha256"]
        path.write_bytes(b"CORRUPTED!!CONTENT")

        BitRotStage().run(ctx)

        row = ctx.conn.execute(
            "SELECT sha256 FROM archive_tier_hashes WHERE path = ?", (str(path),)
        ).fetchone()
        assert row["sha256"] == original_baseline

    def test_new_file_not_flagged_corrupt(self, ctx):
        """A file that exists but was never baselined isn't corrupt --
        it just needs a --rebaseline pass.

        It is also not a PASS. The run is the whole archive unbaselined, so
        it compared nothing, and before 2026-09-08 it said so only by
        printing a large "new" count beside a green tick. On the live vault
        that count was 15,816 and nobody read it. A run that verified
        nothing now reports failure and says why.
        """
        _archive_file(ctx, "Artist/Album/new.m4a", b"CONTENT")

        result = BitRotStage().run(ctx)

        assert any("new (no baseline yet" in n and "1" in n for n in result.notes)
        assert not ctx.conn.execute(
            "SELECT 1 FROM events WHERE event_type='BITROT_DETECTED'"
        ).fetchone(), "an unbaselined file is not corrupt"
        assert result.success is False
        assert any("verified almost nothing" in n for n in result.notes)

    def test_missing_baselined_file_reported_separately(self, ctx):
        path = _archive_file(ctx, "Artist/Album/a.m4a", b"CONTENT")
        _baseline(ctx, path)
        path.unlink()

        result = BitRotStage().run(ctx)

        assert any("missing from disk" in n and "1" in n for n in result.notes)

    def test_limit_caps_files_processed(self, ctx):
        for i in range(5):
            p = _archive_file(ctx, f"Artist/Album/{i}.m4a", f"CONTENT {i}".encode())
            _baseline(ctx, p)
        ctx.set("bitrot_limit", 2)

        result = BitRotStage().run(ctx)

        assert result.files_processed == 2

    def test_dry_run_makes_no_changes(self, ctx):
        path = _archive_file(ctx, "Artist/Album/a.m4a", b"CONTENT")
        _baseline(ctx, path)

        result = BitRotStage().dry_run(ctx)

        assert result.files_processed == 1
        # RunContext.new()/record_stage() log their own framework-level
        # events (RUN_START/STAGE_COMPLETE) regardless of stage or mode --
        # that's universal, not something to assert against here. What
        # actually matters: no bit-rot-specific event, no baseline write.
        bitrot_events = ctx.conn.execute(
            "SELECT COUNT(*) FROM events WHERE event_type = 'BITROT_DETECTED'"
        ).fetchone()[0]
        assert bitrot_events == 0

    def test_alac_library_content_never_scanned(self, ctx):
        """This stage checks ALAC_Archive specifically -- ALAC-Library
        gets legitimately rewritten by LUFS baking, so "did it change" is
        never a meaningful question to ask about it here."""
        lib_file = ctx.alac_library / "Artist" / "Album" / "baked.m4a"
        lib_file.parent.mkdir(parents=True, exist_ok=True)
        lib_file.write_bytes(b"BAKED CONTENT")

        result = BitRotStage().run(ctx)

        assert result.files_processed == 0


class TestAMissingMasterIsAFailure:
    """Codex audit 2026-10-16, F6: on 2026-10-15 the scheduled check reported
    success with every master gone from the vault -- a missing file was only
    ever a note. A recording the catalogue still holds and no file carries
    now fails the check and sends the alert."""

    def _master(self, ctx, rel, content, catalogued=True):
        path = _archive_file(ctx, rel, content)
        ctx.conn.execute(
            "INSERT INTO archive_tier_hashes (path, sha256, size_bytes, audio_hash) VALUES (?,?,?,?)",
            (str(path), file_hash(path), path.stat().st_size, "pcm:" + rel),
        )
        if catalogued:
            upsert_archive(ctx.conn, {"file_path": str(path), "status": "CATALOGUED",
                                      "audio_hash": "pcm:" + rel})  # fmt: skip
        ctx.conn.commit()
        return path

    def test_a_catalogued_master_gone_fails_and_alerts(self, ctx, monkeypatch):
        from musaeus.stages import bitrot as bitrot_mod

        sent = []
        monkeypatch.setattr(bitrot_mod, "_notify", lambda rep, unrep, lost=None: sent.append(lost))
        keep = self._master(ctx, "A/Album/keep.m4a", b"KEEP")
        gone = self._master(ctx, "A/Album/gone.m4a", b"GONE")
        gone.unlink()

        result = BitRotStage().run(ctx)

        assert result.success is False
        assert any("MASTERS MISSING: 1" in n for n in result.notes)
        assert sent == [[str(gone)]]
        events = ctx.conn.execute(
            "SELECT file_path FROM events WHERE event_type = 'BITROT_MISSING'"
        ).fetchall()
        assert [e[0] for e in events] == [str(gone)]
        assert keep.exists()

    def test_every_master_gone_is_not_a_pass(self, ctx, monkeypatch):
        from musaeus.stages import bitrot as bitrot_mod

        monkeypatch.setattr(bitrot_mod, "_notify", lambda *a, **k: None)
        for i in range(3):
            self._master(ctx, f"A/Album/{i}.m4a", f"SONG {i}".encode()).unlink()

        result = BitRotStage().run(ctx)

        assert result.success is False
        assert any("MASTERS MISSING: 3" in n for n in result.notes)

    def test_a_master_removed_on_purpose_stays_a_note(self, ctx, monkeypatch):
        from musaeus.stages import bitrot as bitrot_mod

        sent = []
        monkeypatch.setattr(bitrot_mod, "_notify", lambda *a, **k: sent.append(a))
        self._master(ctx, "A/Album/keep.m4a", b"KEEP")
        self._master(ctx, "A/Album/archived.m4a", b"DUPE", catalogued=False).unlink()

        result = BitRotStage().run(ctx)

        assert result.success is True
        assert any("missing from disk" in n and "1" in n for n in result.notes)
        assert not any("MASTERS MISSING" in n for n in result.notes) and sent == []

    # Review of #196: the first version asked the BASELINE which recordings
    # were gone, and the baseline goes stale.

    def _refile(self, ctx, master, rel):
        new = _archive_file(ctx, rel, master.read_bytes())
        master.unlink()
        ctx.conn.execute(
            "UPDATE archive SET file_path = ? WHERE file_path = ?", (str(new), str(master))
        )
        ctx.conn.commit()
        return new

    def test_a_refiled_and_rebaselined_master_is_not_missing(self, ctx, monkeypatch):
        # Finding 1: a rebaseline adds the new path and keeps the old row, which
        # is gone from disk and still names a catalogued recording. Live, that
        # was 5,388 false alarms on every monthly run.
        from musaeus.stages import bitrot as bitrot_mod

        sent = []
        monkeypatch.setattr(bitrot_mod, "_notify", lambda *a, **k: sent.append(a))
        self._refile(ctx, self._master(ctx, "A/Album/song.m4a", b"SONG"), "Rock/A/Album/song.m4a")
        ctx.set("bitrot_rebaseline", True)
        BitRotStage().run(ctx)
        ctx.set("bitrot_rebaseline", False)

        result = BitRotStage().run(ctx)

        assert result.success is True, result.notes
        assert not any("MASTERS MISSING" in n for n in result.notes) and sent == []

    def test_a_limited_run_does_not_call_the_unread_rest_missing(self, ctx, monkeypatch):
        # Finding 2: with --limit N only N files can claim their baseline rows.
        from musaeus.stages import bitrot as bitrot_mod

        monkeypatch.setattr(bitrot_mod, "_notify", lambda *a, **k: None)
        self._master(ctx, "A/Album/0.m4a", b"SONG 0")
        for i in (1, 2):
            self._refile(
                ctx, self._master(ctx, f"A/Album/{i}.m4a", f"SONG {i}".encode()), f"Rock/{i}.m4a"
            )
        ctx.set("bitrot_limit", 1)

        result = BitRotStage().run(ctx)

        assert result.success is True, result.notes
        assert not any("MASTERS MISSING" in n for n in result.notes)

    def test_a_lossy_master_gone_is_missing_too(self, ctx, monkeypatch):
        # Finalize keeps a TRANSCODED master's SOURCE hash on its row; the
        # baseline records the file's own PCM. The two never match.
        from musaeus.stages import bitrot as bitrot_mod

        monkeypatch.setattr(bitrot_mod, "_notify", lambda *a, **k: None)
        self._master(ctx, "A/Album/keep.m4a", b"KEEP")
        lossy = _archive_file(ctx, "A/Album/lossy.m4a", b"AAC")
        ctx.conn.execute(
            "INSERT INTO archive_tier_hashes (path, sha256, size_bytes, audio_hash) VALUES (?,?,?,?)",
            (str(lossy), file_hash(lossy), lossy.stat().st_size, "pcm:the aac"),
        )
        upsert_archive(ctx.conn, {"file_path": str(lossy), "status": "CATALOGUED",
                                  "audio_hash": "pcm:the mp3", "canon_action": "TRANSCODED"})  # fmt: skip
        ctx.conn.commit()
        lossy.unlink()

        result = BitRotStage().run(ctx)

        assert result.success is False
        assert any("MASTERS MISSING: 1" in n for n in result.notes)

    # Re-review of #196.

    def test_a_master_back_by_the_end_of_the_run_is_not_missing(self, ctx, monkeypatch):
        # Point 1: an unlocked script moving masters commits its rows at the
        # end; one missing at the start and found at the end is not lost.
        from musaeus.stages import bitrot as bitrot_mod

        sent = []
        monkeypatch.setattr(bitrot_mod, "_notify", lambda *a, **k: sent.append(a))
        keep = self._master(ctx, "A/Album/keep.m4a", b"KEEP")
        answers = iter([[str(keep)], []])
        monkeypatch.setattr(bitrot_mod, "_lost_masters", lambda conn, root: next(answers))

        result = BitRotStage().run(ctx)

        assert result.success is True, result.notes
        assert not any("MASTERS MISSING" in n for n in result.notes) and sent == []

    @pytest.mark.needs_symlinks
    def test_a_row_written_through_a_linked_path_is_still_checked(self, ctx, monkeypatch):
        # Point 2: the archive's path and the row's must be compared as real paths.
        from musaeus.stages import bitrot as bitrot_mod

        monkeypatch.setattr(bitrot_mod, "_notify", lambda *a, **k: None)
        self._master(ctx, "A/Album/keep.m4a", b"KEEP")
        link = ctx.config.vault_root / "linked_archive"
        link.symlink_to(ctx.config.alac_archive, target_is_directory=True)
        upsert_archive(ctx.conn, {"file_path": str(link / "A/Album/gone.m4a"),
                                  "status": "CATALOGUED", "audio_hash": "pcm:gone"})  # fmt: skip
        ctx.conn.commit()

        result = BitRotStage().run(ctx)

        assert result.success is False
        assert any("MASTERS MISSING: 1" in n for n in result.notes)

    def test_a_dry_run_says_a_master_is_missing_and_records_nothing(self, ctx, monkeypatch):
        # Point 3: one stat per row is no hashing; the dry run says so too.
        from musaeus.stages import bitrot as bitrot_mod

        sent = []
        monkeypatch.setattr(bitrot_mod, "_notify", lambda *a, **k: sent.append(a))
        self._master(ctx, "A/Album/keep.m4a", b"KEEP")
        self._master(ctx, "A/Album/gone.m4a", b"GONE").unlink()

        result = BitRotStage().dry_run(ctx)

        assert result.success is False
        assert any("MASTERS MISSING: 1" in n for n in result.notes)
        events = ctx.conn.execute(
            "SELECT COUNT(*) FROM events WHERE event_type = 'BITROT_MISSING'"
        ).fetchone()[0]
        assert events == 0 and sent == []

    def test_a_master_never_baselined_is_missing_too(self, ctx, monkeypatch):
        from musaeus.stages import bitrot as bitrot_mod

        monkeypatch.setattr(bitrot_mod, "_notify", lambda *a, **k: None)
        self._master(ctx, "A/Album/keep.m4a", b"KEEP")
        upsert_archive(ctx.conn, {"file_path": str(ctx.config.alac_archive / "A/Album/x.m4a"),
                                  "status": "CATALOGUED", "audio_hash": "pcm:x"})  # fmt: skip
        ctx.conn.commit()

        result = BitRotStage().run(ctx)

        assert result.success is False
        assert any("MASTERS MISSING: 1" in n for n in result.notes)


def test_missing_without_rebaseline_is_refused(monkeypatch, capsys):
    """The flag alone would verify, not baseline: refused before any setup."""
    from musaeus import cli

    monkeypatch.setattr(sys, "argv", ["musaeus", "bitrot", "--missing"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    assert "--rebaseline" in capsys.readouterr().err


def test_missing_with_backfill_pcm_is_refused(monkeypatch, capsys):
    """The dispatcher would run the backfill and quietly drop --missing."""
    from musaeus import cli

    monkeypatch.setattr(
        sys, "argv", ["musaeus", "bitrot", "--rebaseline", "--missing", "--backfill-pcm"]
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    assert "one at a time" in capsys.readouterr().err
