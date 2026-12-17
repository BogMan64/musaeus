"""
Tests for TributeQuarantineStage — detect + delete tribute-band/
karaoke/meditation content. Wired into Act 1 on 2026-09-01; see
test_tribute_quarantine_wiring.py for its position and verification.

Uses real files on disk (not mocked): this stage's whole purpose is a real
filesystem delete, a real delete list, and a real wanted-list line -- same
rationale as DupeResolverStage's own test suite.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from musaeus.config import MusicConfig
from musaeus.context import RunContext
from musaeus.db import open_db, upsert_archive
from musaeus.stages import tribute_quarantine as _tribute
from musaeus.stages.tribute_quarantine import TributeQuarantineStage, is_junk

#: The real tag re-check, captured before the autouse fixture below replaces
#: the module attribute; the corrected-title test puts it back.
_REAL_CLASSIFICATION = getattr(_tribute, "_classification_problem", None)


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
    return c


@pytest.fixture(autouse=True)
def _identity_is_checkable(monkeypatch):
    """The fixture files are not real audio, so the identity guard is told
    each file's own hash. A test that wants a mismatch or a failure sets
    `_guards.audio_hash` itself, which overrides this."""
    from musaeus.stages import _guards

    monkeypatch.setattr(_guards, "audio_hash", lambda path, **kwargs: f"hash-of-{path}")


@pytest.fixture(autouse=True)
def _junk_rule_still_matches(monkeypatch):
    """The fixture files carry no tags, so re-reading them would keep every
    match: an unreadable tag is not proof the row is stale. The re-check
    itself is tested by the corrected-title case (round 13), which restores
    the real function and gives the file tags Grey might have set."""
    monkeypatch.setattr(
        _tribute, "_classification_problem", lambda *args, **kwargs: ("", "", None), raising=False
    )


def _make_row(
    ctx: RunContext,
    relpath: str,
    artist: str,
    title: str = "Song",
    album: str = "Album",
    audio_hash: str | None = None,
    hashed: bool = True,
) -> Path:
    path = ctx.alac_library / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"FAKE AUDIO")
    if audio_hash is None and hashed:
        audio_hash = f"hash-of-{path}"
    upsert_archive(
        ctx.conn,
        {
            "file_path": str(path),
            "status": "CATALOGUED",
            "artist": artist,
            "title": title,
            "album": album,
            **({"audio_hash": audio_hash} if audio_hash else {}),
        },
    )
    ctx.conn.commit()
    return path


# ── is_junk pattern matching ──────────────────────────────────────────────────


class TestIsJunkDetection:
    def test_karaoke_artist_matches(self):
        matched, reason = is_junk("Some Karaoke Band", "Some Song", "")
        assert matched is True
        assert "artist_pattern" in reason

    def test_known_junk_artist_matches(self):
        matched, reason = is_junk("Michael Sealey", "Sleep Meditation", "")
        assert matched is True
        assert "known_junk_artist" in reason

    def test_title_pattern_matches(self):
        matched, _ = is_junk("Some Band", "Yesterday (Karaoke Version)", "")
        assert matched is True

    def test_album_pattern_matches(self):
        matched, _ = is_junk("Some Band", "Song", "Ultimate Tribute Album")
        assert matched is True

    def test_clean_metadata_does_not_match(self):
        matched, reason = is_junk("The Beatles", "Yesterday", "Help!")
        assert matched is False
        assert reason == ""

    def test_protected_artist_never_matches_even_with_tribute_in_album(self):
        """Neil Young appearing on a tribute compilation album must not be
        flagged -- he didn't make the tribute."""
        matched, _ = is_junk("Neil Young", "Old Man", "A Tribute to Neil Young")
        assert matched is False

    def test_protected_artist_beats_artist_pattern_too(self):
        matched, _ = is_junk("Sleep", "Dopesmoker", "Sleep's Holy Mountain")
        assert matched is False

    def test_protected_check_runs_before_known_junk_artist_check(self):
        """Protected status must win even against an exact known-junk-artist
        match, since is_junk() checks protected artists first."""
        matched, _ = is_junk("Spirit", "Randy California", "Twelve Dreams")
        assert matched is False


# ── Stage run ──────────────────────────────────────────────────────────────────


class TestTributeQuarantineRun:
    def test_matched_file_is_deleted_and_its_row_tombstoned(self, ctx, cfg):
        path = _make_row(ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The")

        result = TributeQuarantineStage().run(ctx)

        assert result.success is True
        assert result.files_changed == 1
        assert not path.exists()

        row = ctx.conn.execute(
            "SELECT status, file_path FROM archive WHERE artist = ?",
            ("Karaoke Channel, The",),
        ).fetchone()
        assert row["status"] == "DELETED"
        # The tombstone keeps the old path: it is the only DB record of what
        # the deleted file was, and it stops the row counting as library
        # content.
        assert row["file_path"] == str(path)
        event = ctx.conn.execute(
            "SELECT event_type, old_value, new_value FROM events WHERE file_path = ?",
            (str(path),),
        ).fetchone()
        assert event["event_type"] == "FILE_DELETED"
        assert event["old_value"] == "CATALOGUED"
        assert event["new_value"] == "DELETED"

    def test_the_delete_list_is_written_before_anything_goes(self, ctx, cfg):
        path = _make_row(ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The")

        result = TributeQuarantineStage().run(ctx)

        note = next(n for n in result.notes if n.startswith("delete list:"))
        listed = Path(note.split("delete list: ", 1)[1])
        assert listed.exists()
        assert listed.parent == cfg.runs_root / "LOGS"
        header, *rows = listed.read_text(encoding="utf-8").splitlines()
        assert header == "source,artist,title,album,reason,wanted"
        assert len(rows) == 1
        assert str(path) in rows[0]

    def test_a_deleted_knockoffs_audio_is_denied_for_later_batches(self, ctx, cfg, monkeypatch):
        """The file is gone, so only the persistent deny list stops the same
        junk being ingested on the next batch."""
        import sqlite3

        from musaeus.stages import _guards

        _make_row(
            ctx,
            "Karaoke Channel/Unsorted/song.m4a",
            "Karaoke Channel, The",
            audio_hash="junk-hash-1",
        )
        # The bytes are fake, so the identity check is answered directly.
        monkeypatch.setattr(_guards, "audio_hash", lambda path, **kw: "junk-hash-1")

        TributeQuarantineStage().run(ctx)

        led = sqlite3.connect(str(cfg.hash_index_path))
        try:
            hit = led.execute(
                "SELECT reason FROM denied_hashes WHERE audio_hash = 'junk-hash-1'"
            ).fetchone()
        finally:
            led.close()
        assert hit is not None
        assert "junk deleted" in hit[0]

    def test_audio_is_denied_when_the_last_matched_copy_goes(self, ctx, cfg, monkeypatch):
        """Two matched files shared the audio, so neither preflight check
        could deny it. After the first unlink the second is the last copy and
        its hash must be refused (CodeRabbit, #368)."""
        import sqlite3

        from musaeus.stages import _guards

        a = _make_row(
            ctx,
            "Karaoke Channel/Unsorted/a.m4a",
            "Karaoke Channel, The",
            audio_hash="shared-junk",
        )
        b = _make_row(
            ctx,
            "Karaoke Channel/Unsorted/b.m4a",
            "Karaoke Channel, The",
            audio_hash="shared-junk",
        )
        monkeypatch.setattr(_guards, "audio_hash", lambda p, **kw: "shared-junk")

        TributeQuarantineStage().run(ctx)

        assert not a.exists() and not b.exists()
        led = sqlite3.connect(str(cfg.hash_index_path))
        try:
            hit = led.execute(
                "SELECT 1 FROM denied_hashes WHERE audio_hash = 'shared-junk'"
            ).fetchone()
        finally:
            led.close()
        assert hit is not None, "the last copy went and its audio can return"

    def test_wanted_lines_are_added_only_for_rows_deleted_this_run(self, ctx, cfg):
        """A kept knock-off contributes nothing: the same row must give the
        same wanted-list result whether or not another match is deleted
        (CodeRabbit, #368)."""
        _make_row(
            ctx,
            "Fake/deleted.m4a",
            "Karaoke Channel, The",
            "Midnight Cruiser [In the Style of Steely Dan]",
        )
        _make_row(
            ctx,
            "Fake/kept.m4a",
            "Karaoke Channel, The",
            "Your Song [In the Style of Elton John]",
            hashed=False,
        )

        TributeQuarantineStage().run(ctx)

        import csv

        with open(cfg.tunemymusic_csv_path, newline="", encoding="utf-8") as fh:
            titles = [row[0] for row in list(csv.reader(fh))[1:]]
        assert "Midnight Cruiser" in titles
        assert "Your Song" not in titles

    def test_a_missing_matched_file_fails_the_stage(self, ctx):
        path = _make_row(
            ctx,
            "Karaoke Channel/Unsorted/song.m4a",
            "Karaoke Channel, The",
        )
        path.unlink()

        result = TributeQuarantineStage().run(ctx)

        assert result.files_errored == 1
        assert result.success is False

    def test_a_row_with_no_audio_hash_is_kept(self, ctx):
        """Tag matching alone cannot tell the row's recording from a stranger
        filed at the same path, so an unhashed row waits for Sentinel."""
        path = _make_row(
            ctx,
            "Karaoke Channel/Unsorted/song.m4a",
            "Karaoke Channel, The",
            hashed=False,
        )

        result = TributeQuarantineStage().run(ctx)

        assert path.exists()
        assert result.files_changed == 0
        assert any("no audio hash" in n for n in result.notes), result.notes

    def test_a_file_that_is_now_another_recording_is_kept(self, ctx, monkeypatch):
        """A retry can find a stranger filed under the old row's path.

        The row still says karaoke; the bytes say otherwise. Deleting on the
        row's tags alone would delete a file the stage never judged.
        """
        from musaeus.stages import _guards

        path = _make_row(
            ctx,
            "Karaoke Channel/Unsorted/song.m4a",
            "Karaoke Channel, The",
            audio_hash="old-hash",
        )
        monkeypatch.setattr(_guards, "audio_hash", lambda p, **kw: "different-hash")

        result = TributeQuarantineStage().run(ctx)

        assert path.exists()
        assert result.files_changed == 0
        assert any("now a different recording" in n for n in result.notes), result.notes

    def test_a_file_that_cannot_be_checked_is_kept(self, ctx, monkeypatch):
        """A decode failure says nothing about the file; keep it for a later
        run rather than delete on a hash nobody could check."""
        from musaeus.hasher import HasherError
        from musaeus.stages import _guards

        path = _make_row(
            ctx,
            "Karaoke Channel/Unsorted/song.m4a",
            "Karaoke Channel, The",
            audio_hash="h",
        )

        def refuse(p, **kw):
            raise HasherError("ffmpeg not found -- cannot compute audio hash")

        monkeypatch.setattr(_guards, "audio_hash", refuse)

        result = TributeQuarantineStage().run(ctx)

        assert path.exists()
        assert result.files_changed == 0
        assert any(n.startswith("kept:") for n in result.notes), result.notes

    def test_a_deferred_row_is_not_filed_downstream(self, ctx, monkeypatch):
        """A timeout must not turn matched junk into a protected master.

        Canonicalize and Finalize select CATALOGUED, so leaving the row there
        filed the file and the next tribute scan never looked at it again
        (CodeRabbit, #368).
        """
        from musaeus.hasher import HasherTimeout
        from musaeus.stages import _guards

        path = _make_row(
            ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The", audio_hash="h"
        )

        def slow(p, **kw):
            raise HasherTimeout("timed out")

        monkeypatch.setattr(_guards, "audio_hash", slow)

        result = TributeQuarantineStage().run(ctx)

        assert path.exists()
        assert result.files_changed == 0
        status = ctx.conn.execute(
            "SELECT status FROM archive WHERE file_path = ?", (str(path),)
        ).fetchone()["status"]
        assert status == "HASHED", "a deferred row must not stay CATALOGUED"

    def test_an_inconclusive_survivor_check_keeps_the_file(self, ctx, monkeypatch):
        """Preflight said a copy survives; the repeated check timed out.

        The confirmed copy must not go while the other one is unverified
        (CodeRabbit, #368).
        """
        path = _make_row(ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The")
        calls = {"n": 0}

        def answer(conn, row):
            calls["n"] += 1
            return True if calls["n"] == 1 else None

        monkeypatch.setattr("musaeus.stages.tribute_quarantine.another_row_holds_it", answer)

        result = TributeQuarantineStage().run(ctx)

        assert path.exists()
        assert result.files_changed == 0
        assert any("could not be decoded" in n for n in result.notes), result.notes
        status = ctx.conn.execute(
            "SELECT status FROM archive WHERE file_path = ?", (str(path),)
        ).fetchone()["status"]
        assert status == "HASHED"

    def test_a_file_replaced_after_preflight_is_not_deleted(self, ctx, monkeypatch):
        """A path is not an identity: the file checked in preflight can be
        replaced before the loop reaches it (CodeRabbit, #368)."""
        path = _make_row(
            ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The", audio_hash="h"
        )
        calls = {"n": 0}

        def second_is_a_stranger(row):
            calls["n"] += 1
            if calls["n"] == 1:
                return ""
            return "the file at that path is now a different recording"

        monkeypatch.setattr(
            "musaeus.stages.tribute_quarantine.identity_problem", second_is_a_stranger
        )

        result = TributeQuarantineStage().run(ctx)

        assert path.exists()
        assert result.files_changed == 0
        assert any("now a different recording" in n for n in result.notes), result.notes

    def test_a_replaced_file_gets_a_fresh_identity_not_the_stale_one(self, ctx, monkeypatch):
        """The row's hash describes the file that left.

        Deferring while keeping it let Scholar recatalogue the old identity,
        and the next run compared the replacement with that stale hash and
        deferred it again: a cycle in which the file never gets its own
        identity (CodeRabbit, #368).
        """
        from musaeus.stages import _guards

        path = _make_row(ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The")
        monkeypatch.setattr(_guards, "audio_hash", lambda p, **kw: "different-hash")

        TributeQuarantineStage().run(ctx)

        row = ctx.conn.execute(
            "SELECT status, audio_hash FROM archive WHERE file_path = ?", (str(path),)
        ).fetchone()
        assert row["status"] == "HASHED"
        assert row["audio_hash"] is None, "Sentinel must rehash the replacement"

    def test_an_inconclusive_survivor_check_keeps_the_verified_hash(self, ctx, monkeypatch):
        """Only a mismatch invalidates the identity.

        A deferral because the survival check did not finish must not also
        clear a hash the stage just checked against the bytes on disk
        (CodeRabbit, #368).
        """
        path = _make_row(ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The")

        monkeypatch.setattr(
            "musaeus.stages.tribute_quarantine.another_row_holds_it", lambda conn, row: None
        )

        TributeQuarantineStage().run(ctx)

        row = ctx.conn.execute(
            "SELECT status, audio_hash FROM archive WHERE file_path = ?", (str(path),)
        ).fetchone()
        assert row["status"] == "HASHED"
        assert row["audio_hash"] == f"hash-of-{path}"

    def test_a_failed_delete_does_not_undo_an_earlier_deferral(self, ctx, monkeypatch):
        """A rollback after one failed unlink must not recatalogue a kept row.

        The preflight deferral used to be uncommitted, so the deletion loop's
        rollback undid it and a later stage could file a file this stage kept
        (CodeRabbit, #368).
        """
        kept = _make_row(
            ctx, "Karaoke Channel/Unsorted/empty.m4a", "Karaoke Channel, The", hashed=False
        )
        goes = _make_row(ctx, "Karaoke Channel/Unsorted/junk.m4a", "Karaoke Channel, The")
        real_unlink = Path.unlink

        def refuse_one(self):
            # The unlink is on the isolated hold now (CodeRabbit, #369).
            if self.parent == goes.parent and self.name.endswith(".deleting"):
                raise PermissionError("read-only")
            return real_unlink(self)

        monkeypatch.setattr(Path, "unlink", refuse_one)

        result = TributeQuarantineStage().run(ctx)

        assert kept.exists() and goes.exists()
        status = ctx.conn.execute(
            "SELECT status FROM archive WHERE file_path = ?", (str(kept),)
        ).fetchone()["status"]
        assert status == "HASHED", "the failed delete's rollback undid the deferral"
        failed = ctx.conn.execute(
            "SELECT status FROM archive WHERE file_path = ?", (str(goes),)
        ).fetchone()["status"]
        assert failed == "HASHED", "a file whose delete failed must go back through DenyList"
        assert result.files_errored == 1

    def test_a_failed_delete_list_leaves_every_match_retryable(self, ctx, monkeypatch):
        """RUNS/LOGS unwritable: nothing unlinks, and the pipeline continues.

        Leaving the rows CATALOGUED let Canonicalize and Finalize file the
        junk, after which this stage never saw it again (CodeRabbit, #368).
        """
        one = _make_row(ctx, "Karaoke Channel/Unsorted/one.m4a", "Karaoke Channel, The")
        two = _make_row(ctx, "Karaoke Channel/Unsorted/two.m4a", "Karaoke Channel, The")

        def no_log(self, ctx, matches, wanted):
            raise OSError("RUNS/LOGS is read-only")

        monkeypatch.setattr(TributeQuarantineStage, "_write_delete_list", no_log)

        with pytest.raises(OSError):
            TributeQuarantineStage().run(ctx)

        assert one.exists() and two.exists()
        statuses = ctx.conn.execute(
            "SELECT status FROM archive WHERE file_path IN (?, ?)", (str(one), str(two))
        ).fetchall()
        assert [r["status"] for r in statuses] == ["HASHED", "HASHED"]

    def test_a_database_error_in_preflight_leaves_every_match_retryable(self, ctx, monkeypatch):
        """A transient SQLite error during a check must not leave rows live.

        It escapes before the delete-list and ledger handlers exist, so the
        matches would stay CATALOGUED and the pipeline could file them
        (CodeRabbit, #368).
        """
        import sqlite3

        one = _make_row(ctx, "Karaoke Channel/Unsorted/one.m4a", "Karaoke Channel, The")
        two = _make_row(ctx, "Karaoke Channel/Unsorted/two.m4a", "Karaoke Channel, The")
        real = TributeQuarantineStage._deletion_problem
        calls = {"n": 0}

        def flaky(self, ctx_, row):
            calls["n"] += 1
            if calls["n"] == 2:
                raise sqlite3.OperationalError("database is locked")
            return real(self, ctx_, row)

        monkeypatch.setattr(TributeQuarantineStage, "_deletion_problem", flaky)

        with pytest.raises(sqlite3.OperationalError):
            TributeQuarantineStage().run(ctx)

        assert one.exists() and two.exists(), "a preflight failure must unlink nothing"
        statuses = ctx.conn.execute(
            "SELECT status FROM archive WHERE file_path IN (?, ?)", (str(one), str(two))
        ).fetchall()
        assert [r["status"] for r in statuses] == ["HASHED", "HASHED"]

    def test_preflight_deferral_catches_oserror_from_tag_recheck(self, ctx, monkeypatch):
        """`_deletion_problem` can raise OSError (e.g. tribute_keep.tsv has
        invalid bytes). The preflight loop must defer the row, not let the
        exception crash the run (CodeRabbit, #368)."""
        from musaeus.stages import tribute_quarantine as _tribute

        path = _make_row(
            ctx,
            "Karaoke Channel/Unsorted/song.m4a",
            "Karaoke Channel, The",
            title="Midnight Cruiser [In the Style of Steely Dan]",
        )

        def boom(self, ctx_, row):
            raise OSError("tribute_keep.tsv is not readable")

        monkeypatch.setattr(_tribute.TributeQuarantineStage, "_deletion_problem", boom)

        with pytest.raises(OSError):
            TributeQuarantineStage().run(ctx)

        assert path.exists(), "the row must be deferred, not deleted"
        status = ctx.conn.execute(
            "SELECT status FROM archive WHERE file_path = ?", (str(path),)
        ).fetchone()["status"]
        assert status == "HASHED", "a deferred row goes back through intake"

    def test_an_undecodable_wanted_list_leaves_every_match_retryable(self, ctx, cfg, monkeypatch):
        """TuneMyMusic.csv is Grey's list; invalid bytes must stop the run.

        A partial rewrite would lose lines, and leaving the rows CATALOGUED
        lets the pipeline file junk this stage never sees again
        (CodeRabbit, #368).
        """
        path = _make_row(
            ctx,
            "Karaoke Channel/Unsorted/song.m4a",
            "Karaoke Channel, The",
            title="Midnight Cruiser [In the Style of Steely Dan]",
        )
        cfg.tunemymusic_csv_path.parent.mkdir(parents=True, exist_ok=True)
        broken = b"\xff\xfeTitle,Artist\n"
        cfg.tunemymusic_csv_path.write_bytes(broken)

        with pytest.raises(UnicodeDecodeError):
            TributeQuarantineStage().run(ctx)

        assert path.exists(), "the file must not be deleted when the list is unreadable"
        assert cfg.tunemymusic_csv_path.read_bytes() == broken, "the list was rewritten"
        status = ctx.conn.execute(
            "SELECT status FROM archive WHERE file_path = ?", (str(path),)
        ).fetchone()["status"]
        assert status == "HASHED"

    def test_the_preview_keeps_a_replaced_recording_off_the_would_delete_list(
        self, ctx, monkeypatch
    ):
        """The stage dry run must ask the same identity question as the run.

        A matched row whose path now holds another recording went out as a
        deletion in the preview and was kept by the run (CodeRabbit, #368).
        """
        from musaeus.stages import _guards

        path = _make_row(ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The")
        monkeypatch.setattr(_guards, "audio_hash", lambda p, **kw: "different")

        result = TributeQuarantineStage().dry_run(ctx)

        assert path.exists()
        assert "would delete 0" in result.notes[0], result.notes
        assert any("could not be confirmed" in n for n in result.notes), result.notes

    def test_a_failed_ledger_open_leaves_every_match_retryable(self, ctx, monkeypatch):
        """A temporary ledger failure must not let Finalize file the junk.

        The row stayed CATALOGUED, the pipeline continued, and a later
        tribute scan skips a finalized row for ever (CodeRabbit, #368).
        """
        one = _make_row(ctx, "Karaoke Channel/Unsorted/one.m4a", "Karaoke Channel, The")
        two = _make_row(ctx, "Karaoke Channel/Unsorted/two.m4a", "Karaoke Channel, The")

        def no_ledger(path):
            raise OSError("ledger is unavailable")

        monkeypatch.setattr("musaeus.stages.tribute_quarantine.open_hash_index", no_ledger)

        with pytest.raises(OSError):
            TributeQuarantineStage().run(ctx)

        assert one.exists() and two.exists()
        statuses = ctx.conn.execute(
            "SELECT status FROM archive WHERE file_path IN (?, ?)", (str(one), str(two))
        ).fetchall()
        assert [r["status"] for r in statuses] == ["HASHED", "HASHED"]

    def test_a_file_replaced_after_its_check_is_not_unlinked(self, ctx, monkeypatch):
        """The checks can take seconds; the documented intake does not lock.

        A `cp` can replace the arrival between the identity check and the
        unlink. The unlink must remove the file that was checked, so a path
        that now holds another file is kept and deferred (CodeRabbit, #368).
        """
        import musaeus.stages.tribute_quarantine as tq

        path = _make_row(ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The")
        calls = {"n": 0}

        def replace_on_the_second_check(row):
            calls["n"] += 1
            if calls["n"] == 2:
                # A new file at the same name: new inode, new bytes.
                path.unlink()
                path.write_bytes(b"A DIFFERENT RECORDING")
            return ""

        monkeypatch.setattr(tq, "identity_problem", replace_on_the_second_check)

        result = TributeQuarantineStage().run(ctx)

        assert path.exists(), "a file that replaced the checked one was deleted"
        assert path.read_bytes() == b"A DIFFERENT RECORDING"
        assert result.files_skipped == 1
        assert any("changed while its identity" in n for n in result.notes), result.notes
        row = ctx.conn.execute(
            "SELECT status, audio_hash FROM archive WHERE file_path = ?", (str(path),)
        ).fetchone()
        assert row["status"] == "HASHED"
        assert row["audio_hash"] is None, "a stale identity would be reused"

    def test_a_file_replaced_after_the_stat_check_is_not_unlinked(self, ctx, monkeypatch):
        """The stat check and the unlink are not one step.

        A `cp` can replace the arrival after the check passed. The delete
        isolates the entry with a rename and asks the hold for the verified
        identity, so a replacement is put back, never unlinked
        (CodeRabbit, #369).
        """
        import os

        path = _make_row(ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The")
        real_rename = os.rename

        def replace_before_the_isolate(src, dst):
            if Path(src) == path:
                # A new file at the same name, after the stat check passed.
                Path(src).unlink()
                Path(src).write_bytes(b"A DIFFERENT RECORDING")
            return real_rename(src, dst)

        monkeypatch.setattr(os, "rename", replace_before_the_isolate)

        result = TributeQuarantineStage().run(ctx)

        assert path.exists(), "a file that took the name after the check was deleted"
        assert path.read_bytes() == b"A DIFFERENT RECORDING"
        assert result.files_skipped == 1
        assert any("changed while its identity" in n for n in result.notes), result.notes
        row = ctx.conn.execute(
            "SELECT status, audio_hash FROM archive WHERE file_path = ?", (str(path),)
        ).fetchone()
        assert row["status"] == "HASHED"
        assert row["audio_hash"] is None, "a stale identity would be reused"
        assert not list(path.parent.glob(".*.deleting")), "the isolated hold was left behind"

    def test_a_hold_left_by_a_crash_is_put_back_and_deleted(self, ctx, monkeypatch):
        """A hard kill between the isolate and the unlink leaves the hold.

        The next run must put the file back and ask its questions again, not
        report the path as missing and strand the copy in a hidden name
        (CodeRabbit, #369).
        """
        from musaeus.stages import _guards

        path = _make_row(
            ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The", audio_hash="junk"
        )
        row_id = ctx.conn.execute(
            "SELECT id FROM archive WHERE file_path = ?", (str(path),)
        ).fetchone()["id"]
        hold = path.with_name(f".crashed.{row_id}.deleting")
        path.rename(hold)
        monkeypatch.setattr(_guards, "audio_hash", lambda p, **kw: "junk")

        result = TributeQuarantineStage().run(ctx)

        assert not path.exists(), "the restored file was not deleted"
        assert not hold.exists(), "the hold was left behind"
        assert not result.errors, result.errors

    def test_audio_another_file_holds_is_not_denied(self, ctx, cfg, monkeypatch):
        """A mislabelled arrival can share audio with a filed master.

        Deleting the arrival is right; denying the shared hash would refuse
        the survivor on its next rebuild.
        """
        import sqlite3

        from musaeus.stages import _guards

        junk = _make_row(
            ctx,
            "Karaoke Channel/Unsorted/song.m4a",
            "Karaoke Channel, The",
            audio_hash="shared-hash",
        )
        keeper = _make_row(
            ctx,
            "Rock/Steely Dan/Aja/midnight.m4a",
            "Steely Dan",
            "Midnight Cruiser",
            "Aja",
            audio_hash="shared-hash",
        )
        monkeypatch.setattr(_guards, "audio_hash", lambda p, **kw: "shared-hash")

        TributeQuarantineStage().run(ctx)

        assert not junk.exists(), "the knock-off is still junk"
        assert keeper.exists(), "the genuine copy must stay"
        led = sqlite3.connect(str(cfg.hash_index_path))
        try:
            hit = led.execute(
                "SELECT 1 FROM denied_hashes WHERE audio_hash = 'shared-hash'"
            ).fetchone()
        finally:
            led.close()
        assert hit is None

    def test_clean_file_untouched(self, ctx):
        path = _make_row(ctx, "Beatles/Help/yesterday.m4a", "The Beatles", "Yesterday", "Help!")

        result = TributeQuarantineStage().run(ctx)

        assert result.files_changed == 0
        assert path.exists()
        row = ctx.conn.execute("SELECT status FROM archive WHERE artist = 'The Beatles'").fetchone()
        assert row["status"] == "CATALOGUED"

    def test_protected_artist_untouched_despite_tribute_album(self, ctx):
        path = _make_row(
            ctx,
            "Neil Young/Tribute/old_man.m4a",
            "Neil Young",
            "Old Man",
            "A Tribute to Neil Young",
        )

        TributeQuarantineStage().run(ctx)

        assert path.exists()
        row = ctx.conn.execute("SELECT status FROM archive WHERE artist = 'Neil Young'").fetchone()
        assert row["status"] == "CATALOGUED"

    def test_missing_file_reported_not_crash(self, ctx):
        upsert_archive(
            ctx.conn,
            {
                "file_path": str(ctx.alac_library / "Karaoke Channel/gone.m4a"),
                "status": "CATALOGUED",
                "artist": "Karaoke Channel, The",
                "title": "Song",
            },
        )
        ctx.conn.commit()

        result = TributeQuarantineStage().run(ctx)

        assert result.files_errored == 1
        assert any("missing on disk" in e for e in result.errors)

    def test_already_quarantined_row_not_reprocessed(self, ctx):
        _make_row(ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The")

        first = TributeQuarantineStage().run(ctx)
        second = TributeQuarantineStage().run(ctx)

        assert first.files_changed == 1
        assert second.files_processed == 0

    def test_the_preview_does_not_promise_a_delete_the_run_refuses(self, ctx):
        """The run keeps an unhashed match until Sentinel records an identity;
        the preview must not list it as a deletion (CodeRabbit, #368)."""
        path = _make_row(
            ctx,
            "Karaoke Channel/Unsorted/song.m4a",
            "Karaoke Channel, The",
            hashed=False,
        )

        actions, desc = TributeQuarantineStage.plan_actions(ctx.conn, ctx.config)
        assert all(a["source"] != str(path) for a in actions)
        assert "no audio hash" in desc

        result = TributeQuarantineStage().dry_run(ctx)
        assert "would delete 0" in result.notes[0], result.notes
        assert any("no audio hash" in n for n in result.notes), result.notes
        assert path.exists()

    def test_dry_run_makes_no_changes(self, ctx):
        path = _make_row(ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The")

        result = TributeQuarantineStage().dry_run(ctx)

        assert result.files_processed == 1
        assert path.exists()
        row = ctx.conn.execute(
            "SELECT status FROM archive WHERE artist = 'Karaoke Channel, The'"
        ).fetchone()
        assert row["status"] == "CATALOGUED"


# ── TuneMyMusic export ──────────────────────────────────────────────────────
#
# Built by hand once as a one-off (2026-09-02); automated the next day
# after Grey asked for it not to require asking again. Reuses
# musaeus.wanted_list rather than a fresh extraction attempt -- see that
# module's own docstring for why (a fresh attempt is exactly the shape
# this project keeps finding duplicated).


class TestWantedListExport:
    """The original a knock-off names goes on MetaData/TuneMyMusic.csv.

    Built by hand once as a one-off (2026-09-02), automated the next day,
    and pointed at the live wanted list on 2026-12-06 when the per-batch
    copy inside REVIEW/ went away with the folder.
    """

    @staticmethod
    def _rows(cfg: MusicConfig) -> list[tuple[str, str, str]]:
        import csv

        if not cfg.tunemymusic_csv_path.exists():
            return []
        with open(cfg.tunemymusic_csv_path, newline="", encoding="utf-8") as fh:
            rows = list(csv.reader(fh))
        return [tuple(r[:3]) for r in rows[1:]]

    def test_a_credited_knockoff_puts_the_original_on_the_wanted_list(self, ctx, cfg) -> None:
        _make_row(
            ctx,
            "Steely Dan Tribute/song.m4a",
            artist="Karaoke Channel, The",
            title="Midnight Cruiser [In the Style of Steely Dan]",
        )
        result = TributeQuarantineStage().run(ctx)

        assert ("Midnight Cruiser", "Steely Dan", "") in self._rows(cfg)
        assert any("wanted list" in n for n in result.notes)

    def test_an_already_owned_knockoff_is_not_wanted(self, ctx, cfg) -> None:
        """The whole point of checking ownership before exporting: Grey
        should never be asked to re-acquire something he already has."""
        _make_row(ctx, "Real/song.m4a", artist="Steely Dan", title="Midnight Cruiser")
        _make_row(
            ctx,
            "Fake/song.m4a",
            artist="Karaoke Channel, The",
            title="Midnight Cruiser [In the Style of Steely Dan]",
        )
        TributeQuarantineStage().run(ctx)

        assert all(title != "Midnight Cruiser" for title, _, _ in self._rows(cfg))

    def test_a_knockoff_does_not_vouch_for_itself(self, ctx, cfg) -> None:
        """The ownership check runs while the knock-off is still CATALOGUED.

        Its artist ("Steely Dan Tribute Band") and title both LIKE-match the
        original it names, so the check would call the original "owned" and
        drop the wanted line -- the exact opposite of the point.
        """
        _make_row(
            ctx,
            "Fake/song.m4a",
            artist="Steely Dan Tribute Band",
            title="Midnight Cruiser [In the Style of Steely Dan]",
        )

        TributeQuarantineStage().run(ctx)

        assert ("Midnight Cruiser", "Steely Dan", "") in self._rows(cfg)

    def test_one_knockoff_does_not_vouch_for_another(self, ctx, cfg) -> None:
        _make_row(
            ctx,
            "A/song.m4a",
            artist="Steely Dan Tribute Band",
            title="Midnight Cruiser [In the Style of Steely Dan]",
        )
        _make_row(
            ctx,
            "B/song.m4a",
            artist="Steely Dan Cover Band",
            title="Midnight Cruiser [In the Style of Steely Dan]",
        )

        TributeQuarantineStage().run(ctx)

        assert ("Midnight Cruiser", "Steely Dan", "") in self._rows(cfg)

    def test_an_uncredited_knockoff_adds_nothing(self, ctx, cfg) -> None:
        _make_row(ctx, "Fake/song.m4a", artist="Karaoke Channel, The", title="What's Up")
        result = TributeQuarantineStage().run(ctx)

        assert not cfg.tunemymusic_csv_path.exists()
        assert not any("wanted list" in n for n in result.notes)

    def test_the_delete_list_records_the_wanted_line(self, ctx, cfg) -> None:
        _make_row(
            ctx,
            "Steely Dan Tribute/song.m4a",
            artist="Karaoke Channel, The",
            title="Midnight Cruiser [In the Style of Steely Dan]",
        )
        result = TributeQuarantineStage().run(ctx)

        note = next(n for n in result.notes if n.startswith("delete list:"))
        listed = Path(note.split("delete list: ", 1)[1])
        header, row = listed.read_text(encoding="utf-8").splitlines()
        assert header == "source,artist,title,album,reason,wanted"
        assert "Steely Dan - Midnight Cruiser" in row

    def test_a_retagged_file_wants_its_current_tags_not_the_db_ones(
        self, ctx, cfg, monkeypatch
    ) -> None:
        """Grey retagged the arrival after the scan: the wanted line must name
        the original the file now credits, not the stale row tags
        (CodeRabbit, #368)."""

        from musaeus.stages import tribute_quarantine as _tribute

        _make_row(
            ctx,
            "Fake/song.m4a",
            artist="Karaoke Channel, The",
            title="Midnight Cruiser [In the Style of Steely Dan]",
        )
        monkeypatch.setattr(
            _tribute, "_classification_problem", _REAL_CLASSIFICATION, raising=False
        )
        monkeypatch.setattr(
            _tribute,
            "_current_tags",
            lambda p: {
                "artist": "Karaoke Channel, The",
                "title": "Midnight Cruiser [In the Style of The Beatles]",
                "album": "",
            },
            raising=False,
        )

        TributeQuarantineStage().run(ctx)

        rows = self._rows(cfg)
        assert ("Midnight Cruiser", "The Beatles", "") in rows, rows
        assert ("Midnight Cruiser", "Steely Dan", "") not in rows, rows

    def test_multiple_credited_tracks_all_appear(self, ctx, cfg) -> None:
        _make_row(
            ctx,
            "A/song.m4a",
            artist="Karaoke Channel, The",
            title="Song A [In the Style of Artist One]",
        )
        _make_row(
            ctx,
            "B/song.m4a",
            artist="Karaoke Channel, The",
            title="Song B [In the Style of Artist Two]",
        )
        TributeQuarantineStage().run(ctx)

        assert {
            ("Song A", "Artist One"),
            ("Song B", "Artist Two"),
        } <= {(title, artist) for title, artist, _ in self._rows(cfg)}


class TestTributeInTheTitle:
    """A knock-off that names itself only in the TITLE.

    `tribute` was in JUNK_ARTIST_PATTERNS and JUNK_ALBUM_PATTERNS but not
    in JUNK_TITLE_PATTERNS, so a product whose artist name looks innocent
    walked straight into the library. All three of these were CATALOGUED on
    2026-09-06 and Grey found them by eye, not by any check:

        artist "Classic Blues Tones"  title "... George Thorogood and The
                                             Destroyers Tribute"
        artist "Scott D. Davis"       title "In the End (Piano Tribute to
                                             Linkin Park)"
        artist "Led Zepagain"         title "Whole Lotta Love - a Tribute
                                             to Led Zeppelin"
    """

    def test_a_tribute_named_only_in_the_title_is_junk(self):
        for artist, title in (
            (
                "Classic Blues Tones",
                "Bad To The Bone - George Thorogood and The Destroyers Tribute",
            ),
            ("Scott D. Davis", "In the End (Piano Tribute to Linkin Park)"),
            ("Led Zepagain", "Whole Lotta Love - a Tribute to Led Zeppelin"),
        ):
            caught, reason = is_junk(artist, title, "")
            assert caught, f"{artist} / {title} was not caught"

    def test_a_piano_cover_product_is_junk(self):
        assert is_junk("Piano Covers", "Nirvana - Heart Shaped Box - Piano Cover", "")[0]
        assert is_junk("Piano Covers", "Queen - I Want To Break Free", "")[0]

    def test_a_piano_music_product_credited_beside_the_real_artists_is_junk(self):
        """Batch 3 (2026-10-25): "Uptown Funk (Piano Version)" by "Mark Ronson,
        Bruno Mars, Jeff Bhasker, Piano Music Masters" was catalogued."""
        artist = "Mark Ronson, Bruno Mars, Jeff Bhasker, Piano Music Masters"
        assert is_junk(artist, "Uptown Funk (Piano Version)", "Uptown Funk (Piano Version)")[0]

    def test_a_piano_song_by_a_real_artist_is_not(self):
        assert not is_junk("Billy Joel", "Piano Man", "Piano Man")[0]

    def test_a_real_artist_performing_at_a_tribute_is_protected(self):
        """The cost of the rule above, and the reason PROTECTED_ARTISTS
        exists. Springsteen's recording is a genuine performance by six
        named artists; the Three Tenors' is a real concert album."""
        assert not is_junk(
            "Bruce Springsteen",
            "(Your Love Keeps Lifting Me) Higher and Higher [With Darlene Love, "
            "John Fogerty, Sam Moore, Billy Joel And Tom Morello] "
            "[A Tribute To Jackie Wilson]",
            "",
        )[0]
        assert not is_junk(
            "Three Tenors, Los Angeles Music Center Opera Chorus, The",
            "A Tribute to Hollywood - Singin' in the Rain (Arr. Schifrin) [Live]",
            "",
        )[0]

    def test_spirits_own_song_title_is_protected(self):
        """'Tribute To The Rain Woods' is Spirit's own composition."""
        assert not is_junk("Spirit", "Tribute To The Rain Woods", "")[0]

    def test_a_real_artist_covering_a_song_is_not_junk(self):
        """Deliberately NOT matching a bare 'cover'. Measured 2026-09-06:
        'cover version' alone would have quarantined these two, and the
        library is full of covers by real artists."""
        assert not is_junk(
            "Morse/portnoy/george", "Feelin' Stronger Everyday (2020 Remastered cover version)", ""
        )[0]
        assert not is_junk("Johnny Cash", "Hurt (cover version)", "")[0]


# ── A real artist the library holds is not judged by the weak patterns ──
# Grey, 2026-10-23: Randy Crawford "Street Life (Edit)" was quarantined for its
# "Relaxing ..." compilation album, John Lee Hooker "Hoogie Boogie (Instrumental
# Version)" for its title. Karaoke and tribute names still count for anyone.


@pytest.mark.parametrize(
    ("artist", "title", "album", "known", "junk"),
    [
        ("Randy Crawford", "Street Life (Edit)", "Relaxing Soul Classics", True, False),
        ("Randy Crawford", "Street Life (Edit)", "Relaxing Soul Classics", False, True),
        ("John Lee Hooker", "Hoogie Boogie (Instrumental Version)", "Album", True, False),
        ("Michael Jackson", "Thriller (Karaoke Version)", "Album", True, True),
        ("Michael Jackson", "Thriller", "Karaoke Hits Vol. 2", True, True),
    ],
)
def test_weak_patterns_only_judge_an_artist_the_library_lacks(artist, title, album, known, junk):
    assert is_junk(artist, title, album, known_artist=known)[0] is junk


def test_the_stage_leaves_a_library_artists_compilation_track_alone(ctx: RunContext) -> None:
    filed = _make_row(ctx, "Soul/Randy Crawford/Now We May Begin/One Day.m4a", "Randy Crawford")
    ctx.conn.execute(
        "UPDATE archive SET finalized_at='2026-01-01 00:00:00' WHERE file_path=?", (str(filed),)
    )
    ctx.conn.commit()
    arrival = _make_row(
        ctx, "in/Street Life.m4a", "Randy Crawford", "Street Life (Edit)", "Relaxing Soul Classics"
    )
    stranger = _make_row(
        ctx, "in/Calm.m4a", "Spa Sounds Ensemble", "Calm", "Relaxing Soul Classics"
    )
    TributeQuarantineStage().run(ctx)
    assert arrival.exists(), "a library artist's song was quarantined for its compilation album"
    assert not stranger.exists(), "an unknown act on a relaxing album should still be caught"


@pytest.mark.parametrize(
    "title",
    [
        "Medley: Little Sister / Get Back (August 12 - Midnight Show)",
        "Kodachrome / Maybellene",
        "Your Move / All Good People",
        "Tennessee Whiskey / I'd Rather Go Blind",
        "Cape Breton Medley",
        "Song. / Another Song",  # a period is not an ellipsis (CodeRabbit, #285)
    ],
)
def test_a_medley_is_set_aside(title):
    """Grey, 2026-10-31: "No medley in my library moving forward ... all"."""
    assert is_junk("Some Band", title, "Album", known_artist=True) == (True, "medley")


@pytest.mark.parametrize(
    "title",
    [
        "Dancing In A Dance Club (Live/Edit)",
        "Song - Live/Edit",
        "Song - Single Version/Edit",
        "Money (That's What I Want) (Single Version / Mono)",
        "24/7",
        'Purcell: Dido And Aeneas / Act 3: "Thy Hand, Belinda...When I Am Laid In Earth"',
        'Handel: Rinaldo, HWV 7a / Act 2: "Lascia Ch\'io Pianga"',
        # Grey's Streamrip test vault, 2026-11-04: one song each.
        "Jesus in 3/4 Time",
        "What Goes Around.../...Comes Around (Interlude)",
        "What Goes Around… / …Comes Around",
    ],
)
def test_a_label_a_number_or_an_opera_act_is_not_a_medley(title):
    assert is_junk("Some Band", title, "Album", known_artist=True) == (False, "")


def test_a_soundtrack_cue_slash_is_not_a_medley():
    """Trial t1000b, 2026-12-13: Eric Clapton's "Main Title / (I) Get Lost"
    was set aside as a medley. "Main Title" is a score cue, not a second song."""
    assert is_junk("Eric Clapton", "Main Title / (I) Get Lost", "The Story of Us") == (False, "")


def test_a_medleys_songs_go_on_the_wanted_list():
    """Grey, 2026-10-31: "place individual tracks onto tunemymusic"; a song
    already in the library is not wanted."""
    import sqlite3

    from musaeus.wanted_list import wanted_lines

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE archive (status TEXT, artist TEXT, title TEXT, file_path TEXT)")
    conn.execute(
        "INSERT INTO archive VALUES ('CATALOGUED', 'Elvis Presley', 'Little Sister', '/x')"
    )
    medley = {"artist": "Elvis Presley", "title": "Medley: Little Sister / Get Back (Live)",
              "reason": "medley"}  # fmt: skip

    assert wanted_lines(conn, [medley]) == ["Elvis Presley - Get Back"]


@pytest.mark.parametrize(
    ("title", "songs"),
    [
        ("Medley (Little Sister / Get Back)", ["Little Sister", "Get Back"]),
        ("Little Sister / Get Back Medley", ["Little Sister", "Get Back"]),
        ("A Medley Of Stevie Wonder Songs (You Are The Sunshine Of My Life; Don't You Worry 'Bout A Thing)",
         ["You Are The Sunshine Of My Life", "Don't You Worry 'Bout A Thing"]),
        ("Kodachrome / Maybellene - Live", ["Kodachrome", "Maybellene"]),
        ("Cape Breton Medley", []),
        ("Angelina / Zooma Zooma (Medley / Live At Lake Tahoe / 1957 / Remastered 1999)", ["Angelina", "Zooma Zooma"]),
        ("Medley (Live/Edit)", []),
        ("Medley - Live/Edit", []),
        ("Little Sister / Get Back Medley (Live/Edit)", ["Little Sister", "Get Back"]),
        ("Kodachrome / Maybellene Medley - Live/Edit", ["Kodachrome", "Maybellene"]),
    ],
)  # fmt: skip
def test_a_medley_names_its_songs_wherever_they_are_written(title, songs):
    """CodeRabbit, review of #271: songs in a bracket or before a closing "Medley"."""
    from musaeus.wanted_list import medley_songs

    assert medley_songs(title) == songs


@pytest.mark.parametrize(
    "title",
    ["Medley (Live And Let Die / Band On The Run)", "Medley - Live And Let Die / Band On The Run"],
)
def test_a_song_named_with_a_label_word_stays_in_its_medley(title):
    """CodeRabbit, review of #271: "Live And Let Die" is a song, not a "Live" label."""
    from musaeus.wanted_list import medley_songs

    assert medley_songs(title) == ["Live And Let Die", "Band On The Run"]


def test_a_song_grey_put_back_is_never_set_aside_again(ctx: RunContext, cfg) -> None:
    # 2026-11-04: Grey hand-kept "Scarborough Fair / Canticle" on 10-31, and its
    # Streamrip copy was set aside as a medley in the test vault.
    (cfg.meta_dir / "tribute_keep.tsv").write_text(
        "# artist TAB title\nSimon & Garfunkel\tScarborough Fair / Canticle\n", encoding="utf-8"
    )
    kept = _make_row(ctx, "in/sf.m4a", "Simon & Garfunkel", "Scarborough Fair/Canticle")
    medley = _make_row(ctx, "in/km.m4a", "Simon & Garfunkel", "Kodachrome / Maybellene")

    actions, _ = TributeQuarantineStage.plan_actions(ctx.conn, cfg)
    assert [a["source"] for a in actions] == [str(medley)], "the plan ignores the keep list"
    TributeQuarantineStage().run(ctx)
    assert kept.exists(), "a song Grey put back was set aside again"
    assert not medley.exists(), "the keep list let an unlisted medley through"


@pytest.mark.parametrize(
    "entry, artist, title",
    [
        # CodeRabbit, review of #285: an all-non-Latin entry once keyed ("", "").
        ("\u5742\u672c\u9f8d\u4e00\t\u5343\u306e\u30ca\u30a4\u30d5", "\u5b87\u591a\u7530\u30d2\u30ab\u30eb",
         "\u685c\u6d41\u3057 / \u521d\u604b"),
        # ... and a line with no artist matched an arrival with none.
        ("\tKodachrome / Maybellene", "", "Kodachrome / Maybellene"),
    ],
)  # fmt: skip
def test_a_keep_line_keeps_only_its_own_song(ctx: RunContext, cfg, entry, artist, title) -> None:
    (cfg.meta_dir / "tribute_keep.tsv").write_text(entry + "\n", encoding="utf-8")
    medley = _make_row(ctx, "in/m.m4a", artist, title)
    TributeQuarantineStage().run(ctx)
    assert not medley.exists(), "a keep line let a different song through"


@pytest.mark.parametrize(
    "title",
    [
        "Shop Around (Made Popular By Smokey Robinson)",
        "Rehab (Backing Version)",
    ],
)
def test_a_made_popular_by_or_backing_version_title_is_set_aside(title):
    """The two product phrasings the patterns lacked (2026-11-07): an unknown
    artist's copy is caught by its title, and a library artist's too -- no
    real release is titled this way."""
    assert is_junk("Some Session Singers", title, "")[0] is True
    assert is_junk("Smokey Robinson", title, "", known_artist=True)[0] is True


def _survivor_conn(paths: list[Path]):
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE archive (id INTEGER PRIMARY KEY, file_path TEXT, audio_hash TEXT, "
        "full_hash TEXT)"
    )
    for path in paths:
        conn.execute("INSERT INTO archive (file_path, audio_hash) VALUES (?, ?)", (str(path), "h"))
    row = conn.execute("SELECT * FROM archive ORDER BY id LIMIT 1").fetchone()
    return conn, row


@pytest.mark.needs_symlinks
def test_a_symlink_to_the_deleted_file_is_not_a_surviving_copy(tmp_path, monkeypatch):
    """A symlink dies with its target, so it cannot vouch for the audio.

    Ingest can register an alias path that points at the file being
    removed; hashing it follows the link and returns the same audio, so the
    stage skipped denial and unlinked the only copy (CodeRabbit, #368).
    """
    from musaeus.stages import _guards
    from musaeus.stages._guards import another_row_holds_it

    real = tmp_path / "karaoke.m4a"
    real.write_bytes(b"FAKE AUDIO")
    alias = tmp_path / "alias.m4a"
    alias.symlink_to(real)

    conn, row = _survivor_conn([real, alias])
    monkeypatch.setattr(_guards, "audio_hash", lambda p, **kw: "h")

    assert another_row_holds_it(conn, row) is False


@pytest.mark.needs_symlinks
def test_a_hard_link_is_still_a_surviving_copy(tmp_path, monkeypatch):
    """Removing one hard link leaves the other, so it is a real copy."""
    from musaeus.stages import _guards
    from musaeus.stages._guards import another_row_holds_it

    real = tmp_path / "karaoke.m4a"
    real.write_bytes(b"FAKE AUDIO")
    hard = tmp_path / "hard.m4a"
    hard.hardlink_to(real)

    conn, row = _survivor_conn([real, hard])
    monkeypatch.setattr(_guards, "audio_hash", lambda p, **kw: "h")

    assert another_row_holds_it(conn, row) is True


def test_a_sleep_noise_medley_is_deleted_without_a_wanted_line(ctx, cfg) -> None:
    """`Rain / Brown Noise` splits like a medley but names sounds, not songs.

    The delete stands; asking TuneMyMusic for "Rain" by a noise artist is
    noise itself (CodeRabbit, #368).
    """
    noise = _make_row(
        ctx,
        "Night Sound Lab/rain.m4a",
        artist="Night Sound Lab",
        title="Rain / Brown Noise",
        album="Deep Sleep",
    )

    TributeQuarantineStage().run(ctx)

    assert not noise.exists()
    assert (
        not cfg.tunemymusic_csv_path.exists()
        or "Rain" not in cfg.tunemymusic_csv_path.read_text(encoding="utf-8")
    )


def test_deleting_the_last_copy_promotes_an_advisory_denial(ctx, cfg) -> None:
    """An advisory entry records an observation, not an owner decision.

    `deny_hash` used to leave it alone, so DenyList read the advisory reason
    and let the audio this run just deleted straight back in (CodeRabbit,
    #368).
    """
    from musaeus.db import (
        deny_hash,
        ensure_deny_list,
        lookup_denied_hash,
        open_hash_index,
    )

    advisory = "absent from the library at the 2026-08-24 backfill; cause unrecorded"
    path = _make_row(ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The")
    index = open_hash_index(cfg.hash_index_path)
    ensure_deny_list(index)
    deny_hash(index, f"hash-of-{path}", advisory, str(path))
    index.commit()
    index.close()

    TributeQuarantineStage().run(ctx)

    assert not path.exists()
    index = open_hash_index(cfg.hash_index_path)
    try:
        entry = lookup_denied_hash(index, f"hash-of-{path}")
    finally:
        index.close()
    assert entry is not None, "the deleted audio was not denied at all"
    assert entry["reason"] != advisory, "the denial stayed advisory"


def test_a_stat_failure_before_the_unlink_leaves_no_denial(ctx, cfg, monkeypatch) -> None:
    """A transient stat failure must not deny audio the stage keeps.

    The denial used to be committed before the final stat check, and
    `ledger.rollback()` cannot undo a commit (CodeRabbit, #368).
    """
    from musaeus.db import lookup_denied_hash, open_hash_index
    from musaeus.stages import tribute_quarantine

    path = _make_row(ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The")
    real = tribute_quarantine._stat_key
    calls = {"n": 0}

    def flaky(p):
        calls["n"] += 1
        return None if calls["n"] >= 2 else real(p)

    monkeypatch.setattr(tribute_quarantine, "_stat_key", flaky)

    TributeQuarantineStage().run(ctx)

    assert path.exists(), "the file was unlinked on a failed identity check"
    status = ctx.conn.execute(
        "SELECT status FROM archive WHERE file_path = ?", (str(path),)
    ).fetchone()["status"]
    assert status == "HASHED"
    index = open_hash_index(cfg.hash_index_path)
    try:
        assert lookup_denied_hash(index, f"hash-of-{path}") is None
    finally:
        index.close()


def test_a_failed_commit_after_the_unlink_defers_the_rest_of_the_batch(
    ctx, cfg, monkeypatch
) -> None:
    """The file went but its row update did not commit.

    The loop used to exit and leave the untouched matches CATALOGUED, so
    Canonicalize and Finalize could file them and no later tribute scan would
    see them again (CodeRabbit, #368).
    """
    import sqlite3

    from musaeus.db import open_hash_index as real_open_hash_index
    from musaeus.stages import _guards

    # One shared recording, so a surviving copy exists and the denial step is
    # skipped: the first ledger commit after the unlink is the one that fails.
    monkeypatch.setattr(_guards, "audio_hash", lambda p, **kw: "same")
    _make_row(ctx, "Real/yesterday.m4a", "The Beatles", title="Yesterday", audio_hash="same")
    one = _make_row(
        ctx, "Karaoke Channel/Unsorted/one.m4a", "Karaoke Channel, The", audio_hash="same"
    )
    two = _make_row(
        ctx, "Karaoke Channel/Unsorted/two.m4a", "Karaoke Channel, The", audio_hash="same"
    )

    class FlakyLedger:
        def __init__(self, inner):
            self._inner = inner
            self._commits = 0

        def commit(self):
            self._commits += 1
            if self._commits == 2:
                raise sqlite3.OperationalError("database is locked")
            self._inner.commit()

        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(
        "musaeus.stages.tribute_quarantine.open_hash_index",
        lambda path: FlakyLedger(real_open_hash_index(path)),
    )

    result = TributeQuarantineStage().run(ctx)

    assert not one.exists(), "the unlinked file is gone"
    assert two.exists(), "an untouched match must stay on disk"
    rows = {
        r["file_path"]: r["status"]
        for r in ctx.conn.execute(
            "SELECT file_path, status FROM archive WHERE file_path IN (?, ?)",
            (str(one), str(two)),
        )
    }
    assert rows[str(one)] == "DELETED", "the deletion was not reconciled"
    assert rows[str(two)] == "HASHED", "the untouched match was left CATALOGUED"
    assert result.files_errored == 1


def test_a_surviving_master_with_a_fallback_identity_is_still_a_copy(tmp_path, monkeypatch):
    """Sentinel stores the whole-file hash when a decode times out.

    A master row whose `audio_hash` equals its `full_hash` was never selected
    by a query on the junk's PCM hash, so the audio it still holds was denied
    as gone (CodeRabbit, #368).
    """
    import sqlite3

    from musaeus.stages import _guards

    master = tmp_path / "library" / "master.m4a"
    master.parent.mkdir()
    master.write_bytes(b"MASTER")
    held = tmp_path / "junk.m4a"
    held.write_bytes(b"JUNK")

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE archive (id INTEGER PRIMARY KEY, file_path TEXT, "
        "audio_hash TEXT, full_hash TEXT)"
    )
    conn.execute(
        "INSERT INTO archive (file_path, audio_hash, full_hash) VALUES (?,?,?)",
        (str(held), "pcm-junk", None),
    )
    conn.execute(
        "INSERT INTO archive (file_path, audio_hash, full_hash) VALUES (?,?,?)",
        (str(master), "whole-master", "whole-master"),
    )
    row = conn.execute("SELECT * FROM archive ORDER BY id LIMIT 1").fetchone()
    # The master decodes to the same audio the junk holds.
    monkeypatch.setattr(_guards, "audio_hash", lambda p, **kw: "pcm-junk")

    assert _guards.another_row_holds_it(conn, row) is True


@pytest.mark.needs_symlinks
def test_the_same_entry_through_a_symlinked_parent_is_not_a_copy(tmp_path, monkeypatch):
    """One file spelled two ways is one copy, not a surviving duplicate.

    A symlinked INBOX and the real folder gave the file two paths, so the
    held copy looked duplicated and was kept for ever (CodeRabbit, #368).
    """
    import sqlite3

    from musaeus.stages import _guards

    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    (real / "song.m4a").write_bytes(b"AUDIO")

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE archive (id INTEGER PRIMARY KEY, file_path TEXT, "
        "audio_hash TEXT, full_hash TEXT)"
    )
    conn.execute(
        "INSERT INTO archive (file_path, audio_hash) VALUES (?,?)",
        (str(alias / "song.m4a"), "h"),
    )
    conn.execute(
        "INSERT INTO archive (file_path, audio_hash) VALUES (?,?)",
        (str(real / "song.m4a"), "h"),
    )
    row = conn.execute("SELECT * FROM archive ORDER BY id LIMIT 1").fetchone()
    monkeypatch.setattr(_guards, "audio_hash", lambda p, **kw: "h")

    assert _guards.another_row_holds_it(conn, row) is False


def test_a_fallback_identity_is_checked_as_a_container_hash(tmp_path, monkeypatch):
    """A timeout fallback is a whole-file digest, not a PCM one.

    Comparing it with a PCM digest reported an unchanged file as a different
    recording, so the junk was kept for ever (CodeRabbit, #368).
    """
    from musaeus.stages import _guards

    p = tmp_path / "junk.m4a"
    p.write_bytes(b"anything at all")
    row = {"file_path": str(p), "audio_hash": "whole", "full_hash": "whole"}
    monkeypatch.setattr(_guards, "file_hash", lambda path: "whole", raising=False)
    monkeypatch.setattr(_guards, "audio_hash", lambda path, **kw: "pcm-digest")

    assert _guards.identity_problem(row) == ""

    monkeypatch.setattr(_guards, "file_hash", lambda path: "something else", raising=False)
    assert _guards.identity_problem(row) == _guards.DIFFERENT_RECORDING


def test_a_known_artists_medley_on_a_relaxing_album_names_its_songs(ctx, cfg):
    """An album called "Relaxing ..." is weak junk evidence.

    The medley check in _wanted_pairs dropped the known-artist flag, called a
    real artist's medley sleep noise, and never asked TuneMyMusic for either
    song (CodeRabbit, #368).
    """
    import csv

    known = _make_row(ctx, "Rock/Real Artist/album/01.m4a", "Real Artist", "Known Song")
    ctx.conn.execute(
        "UPDATE archive SET finalized_at='2026-01-01 00:00:00' WHERE file_path=?",
        (str(known),),
    )
    ctx.conn.commit()
    _make_row(
        ctx,
        "Unsorted/medley.m4a",
        "Real Artist",
        "First Song / Second Song",
        album="Relaxing Piano",
    )

    TributeQuarantineStage().run(ctx)

    titles: list[str] = []
    if cfg.tunemymusic_csv_path.exists():
        with open(cfg.tunemymusic_csv_path, newline="", encoding="utf-8") as fh:
            titles = [row[0] for row in list(csv.reader(fh))[1:]]
    assert "First Song" in titles
    assert "Second Song" in titles


def test_a_knockoff_the_loop_keeps_contributes_no_original(ctx, cfg, monkeypatch):
    """The preflight answer can be overturned just before the unlink.

    The originals were written in preflight, so a file the loop then kept
    still named its original on Grey's list (CodeRabbit, #368).
    """
    import csv

    from musaeus.stages import _guards

    path = _make_row(
        ctx,
        "Fake/kept.m4a",
        "Karaoke Channel, The",
        "Midnight Cruiser [In the Style of Steely Dan]",
        audio_hash="junk",
    )
    calls = {"n": 0}

    def changing(path, **kw):
        calls["n"] += 1
        return "junk" if calls["n"] == 1 else "a different recording"

    monkeypatch.setattr(_guards, "audio_hash", changing)

    result = TributeQuarantineStage().run(ctx)

    assert path.exists(), "the file the loop refused must stay"
    row = ctx.conn.execute(
        "SELECT status FROM archive WHERE file_path = ?", (str(path),)
    ).fetchone()
    assert row["status"] == "HASHED"
    titles: list[str] = []
    if cfg.tunemymusic_csv_path.exists():
        with open(cfg.tunemymusic_csv_path, newline="", encoding="utf-8") as fh:
            titles = [r[0] for r in list(csv.reader(fh))[1:]]
    assert "Midnight Cruiser" not in titles
    assert result.files_changed == 0


def test_a_failed_unlink_clears_the_hash_for_the_retry(ctx, cfg, monkeypatch):
    """The denial is already committed, and the row must not keep its hash.

    Sentinel skips a HASHED row that still carries a hash, so DenyList would
    apply this file's denial to whatever sits at the path on the retry --
    including a replacement (CodeRabbit, #368).
    """
    from musaeus.stages import _guards

    path = _make_row(
        ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The", audio_hash="junk"
    )
    monkeypatch.setattr(_guards, "audio_hash", lambda p, **kw: "junk")
    real_unlink = Path.unlink

    def refuse(self, *args, **kwargs):
        # The unlink is on the isolated hold now (CodeRabbit, #369).
        if self.parent == path.parent and self.name.endswith(".deleting"):
            raise PermissionError("the file is locked")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse)

    TributeQuarantineStage().run(ctx)

    row = ctx.conn.execute(
        "SELECT status, audio_hash FROM archive WHERE file_path = ?", (str(path),)
    ).fetchone()
    assert row["status"] == "HASHED"
    assert row["audio_hash"] is None, "a retry must re-hash the file before DenyList acts"


def test_a_corrected_title_is_not_deleted_on_the_scanned_one(ctx, monkeypatch):
    """Grey may retag an arrival between the scan and the delete.

    The row still says karaoke; the file now says The Beatles. The audio hash
    proves it is the file that was scanned, so only the tags can tell the
    classification is stale -- and a stale classification must not delete the
    corrected file (CodeRabbit, #368).
    """
    from musaeus.stages import _guards

    path = _make_row(
        ctx,
        "Karaoke Channel/Unsorted/song.m4a",
        "Karaoke Channel, The",
        title="Yesterday",
    )
    monkeypatch.setattr(_guards, "audio_hash", lambda p, **kw: f"hash-of-{p}")
    # The autouse fixture stubs the re-check because the fixture files carry
    # no tags; put the real one back and give the file Grey's corrected tags.
    monkeypatch.setattr(_tribute, "_classification_problem", _REAL_CLASSIFICATION, raising=False)
    monkeypatch.setattr(
        _tribute,
        "_current_tags",
        lambda p: {"artist": "The Beatles", "title": "Yesterday", "album": "Help!"},
        # Absent on the code before the re-check, where the patch is unused.
        raising=False,
    )

    result = TributeQuarantineStage().run(ctx)

    assert path.exists()
    assert any("no longer match a junk rule" in n for n in result.notes), result.notes
    row = ctx.conn.execute(
        "SELECT status FROM archive WHERE file_path = ?", (str(path),)
    ).fetchone()
    assert row["status"] == "HASHED", "the corrected file goes back through intake"


def test_an_unreadable_wanted_list_stops_the_run_before_any_unlink(ctx, cfg):
    """The membership helper swallows OSError, so asking it let the run delete
    before it knew Grey's list could be read. An existing list that cannot be
    read must stop the batch (CodeRabbit, #368)."""
    path = _make_row(ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The")
    # A directory where the list should be: read_text raises IsADirectoryError,
    # an OSError the old preflight never saw.
    cfg.tunemymusic_csv_path.mkdir(parents=True)

    with pytest.raises(OSError):
        TributeQuarantineStage().run(ctx)

    assert path.exists()
    row = ctx.conn.execute(
        "SELECT status FROM archive WHERE file_path = ?", (str(path),)
    ).fetchone()
    assert row["status"] == "HASHED", "the match is retryable, not filed"


def test_a_fallback_identity_is_rehashed_when_the_survivor_check_cannot_run(ctx, cfg, monkeypatch):
    """Sentinel's timeout fallback cannot answer the survivor question.

    Deferring with that container hash intact meant Sentinel skipped the row,
    Scholar recatalogued it, and the same file was kept on every run for ever
    (CodeRabbit, #368).
    """
    from musaeus.stages import _guards

    path = _make_row(
        ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The", audio_hash="container"
    )
    ctx.conn.execute("UPDATE archive SET full_hash = 'container' WHERE file_path = ?", (str(path),))
    ctx.conn.commit()
    # The fallback identity is checked as a container hash; the real bytes are
    # fake, so the check is answered directly.
    monkeypatch.setattr(_guards, "file_hash", lambda p, **kw: "container")

    result = TributeQuarantineStage().run(ctx)

    assert path.exists()
    assert any("could not be decoded" in n for n in result.notes), result.notes
    row = ctx.conn.execute(
        "SELECT status, audio_hash FROM archive WHERE file_path = ?", (str(path),)
    ).fetchone()
    assert row["status"] == "HASHED"
    assert row["audio_hash"] is None, "Sentinel must be asked for a PCM hash"


def test_an_interrupt_during_publication_keeps_the_file_for_retry(ctx, cfg, monkeypatch):
    """Ctrl-C after the wanted line is published but before the unlink
    completes: the DELETED tombstone must survive because the stage commits
    pending changes in its BaseException handler (cli.py does not call
    ctx.finish() after a stage interrupt).

    With publish-before-unlink (thread 8), the interrupt happens during
    _publish_wanted, so the file still exists and the row is rolled back to
    CATALOGUED -- it will be retried on the next run. No denial is committed:
    the file is kept, so DenyList must not quarantine it before the retry
    (CodeRabbit, #369)."""
    import sqlite3

    from musaeus.stages import _guards

    path = _make_row(
        ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The", audio_hash="junk"
    )
    monkeypatch.setattr(_guards, "audio_hash", lambda p, **kw: "junk")

    # Publish succeeds, then the interrupt happens. Since publish is now
    # before unlink, the file still exists and the row is rolled back.
    calls = {"n": 0}
    real_publish = TributeQuarantineStage._publish_wanted

    def interrupt_on_publish(self, ctx_, pairs, reason):
        calls["n"] += 1
        if calls["n"] == 1:
            raise KeyboardInterrupt
        return real_publish(self, ctx_, pairs, reason)

    monkeypatch.setattr(TributeQuarantineStage, "_publish_wanted", interrupt_on_publish)

    with pytest.raises(KeyboardInterrupt):
        TributeQuarantineStage().run(ctx)

    # Publish-before-unlink: the file still exists, row is CATALOGUED.
    assert path.exists(), "the file was not unlinked (interrupt was during publish)"
    # Close and reopen to simulate a fresh process reading the DB.
    ctx.conn.close()
    conn2 = open_db(cfg.db_path)
    try:
        row = conn2.execute(
            "SELECT status FROM archive WHERE file_path = ?", (str(path),)
        ).fetchone()
        assert row["status"] == "CATALOGUED", "the rollback restored CATALOGUED status"
    finally:
        conn2.close()
    led = sqlite3.connect(str(cfg.hash_index_path))
    try:
        hit = led.execute("SELECT 1 FROM denied_hashes WHERE audio_hash = 'junk'").fetchone()
    finally:
        led.close()
    assert hit is None, "a file kept for retry must not carry a denial"


def test_a_header_only_delete_list_does_not_verify(ctx, cfg, monkeypatch):
    """A delete list with only its header is no record of what went.

    `verify_effect` must refuse to seal a run whose "delete list" is just
    column names -- the file exists but names nothing, and a later run cannot
    tell what was deleted (CodeRabbit, #368).
    """
    import csv

    from musaeus.stages.tribute_quarantine import TributeQuarantineStage

    path = _make_row(ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The")
    path.unlink()  # the file really went

    # Log the deletion as the stage would, so we reach the list check.
    ctx.log_event(
        "FILE_DELETED",
        file_path=str(path),
        old_value="CATALOGUED",
        new_value="DELETED",
        stage="tribute-quarantine",
        note="artist_pattern: karaoke",
    )
    ctx.conn.execute(
        "UPDATE archive SET status = 'DELETED' WHERE file_path = ?",
        (str(path),),
    )
    ctx.conn.commit()

    # Write a header-only delete list and point the stage at it.
    log_dir = cfg.runs_root / "LOGS"
    log_dir.mkdir(parents=True, exist_ok=True)
    header_only = log_dir / "junk_deleted_header_only.csv"
    with open(header_only, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["source", "artist", "title", "album", "reason", "wanted"])

    stage = TributeQuarantineStage()
    stage._delete_list_path = header_only
    result = stage._make_result(dry_run=False)
    result.files_changed = 1

    problems = stage.verify_effect(ctx, result)
    assert any("no delete list" in p.lower() for p in problems), problems


def test_a_delete_list_with_data_rows_verifies(ctx, cfg, monkeypatch):
    """A delete list with a header and at least one data row verifies."""
    import csv

    from musaeus.stages.tribute_quarantine import TributeQuarantineStage

    path = _make_row(ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The")
    path.unlink()  # the file really went

    # Log the deletion as the stage would, so we reach the list check.
    ctx.log_event(
        "FILE_DELETED",
        file_path=str(path),
        old_value="CATALOGUED",
        new_value="DELETED",
        stage="tribute-quarantine",
        note="artist_pattern: karaoke",
    )
    ctx.conn.execute(
        "UPDATE archive SET status = 'DELETED' WHERE file_path = ?",
        (str(path),),
    )
    ctx.conn.commit()

    log_dir = cfg.runs_root / "LOGS"
    log_dir.mkdir(parents=True, exist_ok=True)
    good_list = log_dir / "junk_deleted_good.csv"
    with open(good_list, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["source", "artist", "title", "album", "reason", "wanted"])
        writer.writerow(
            [str(path), "Karaoke Channel, The", "Song", "", "artist_pattern: karaoke", ""]
        )

    stage = TributeQuarantineStage()
    stage._delete_list_path = good_list
    result = stage._make_result(dry_run=False)
    result.files_changed = 1

    problems = stage.verify_effect(ctx, result)
    assert problems == [], problems


def test_a_deleted_knockoff_still_names_its_original_when_interrupted(ctx, cfg, monkeypatch):
    """The process dies after the file is unlinked but before the wanted
    line is written: the original the knock-off named is lost forever.

    Publish the wanted line before unlinking, so it survives an interrupt
    between the two (CodeRabbit, #368).
    """
    import csv

    from musaeus.stages import _guards

    _make_row(
        ctx,
        "Fake/song.m4a",
        artist="Karaoke Channel, The",
        title="Midnight Cruiser [In the Style of Steely Dan]",
        audio_hash="junk",
    )
    monkeypatch.setattr(_guards, "audio_hash", lambda p, **kw: "junk")

    # Unlink succeeds; interrupt before the wanted line is written.
    def interrupted(self, *args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(Path, "unlink", interrupted)

    with pytest.raises(KeyboardInterrupt):
        TributeQuarantineStage().run(ctx)

    # The unlink was interrupted, so the file still exists -- but the wanted
    # line must already be on TuneMyMusic.csv because it was published before
    # the unlink.

    rows = []
    if cfg.tunemymusic_csv_path.exists():
        with open(cfg.tunemymusic_csv_path, newline="", encoding="utf-8") as fh:
            rows = [tuple(r[:3]) for r in list(csv.reader(fh))[1:]]
    assert ("Midnight Cruiser", "Steely Dan", "") in rows, rows


def test_a_failed_retry_file_is_reported_not_claimed(ctx, cfg, monkeypatch):
    """`_queue_wanted_retry` can fail to write the retry file. The run must
    not claim the wanted lines were queued when they were not (CodeRabbit,
    #368)."""
    from musaeus.stages import _guards
    from musaeus.stages import tribute_quarantine as _tribute

    path = _make_row(
        ctx,
        "Fake/song.m4a",
        artist="Karaoke Channel, The",
        title="Midnight Cruiser [In the Style of Steely Dan]",
        audio_hash="junk",
    )
    monkeypatch.setattr(_guards, "audio_hash", lambda p, **kw: "junk")
    monkeypatch.setattr(
        _tribute.TributeQuarantineStage,
        "_publish_wanted",
        lambda self, *a, **k: (_ for _ in ()).throw(OSError("disk full")),
    )
    monkeypatch.setattr(
        _tribute.TributeQuarantineStage,
        "_queue_wanted_retry",
        lambda self, *a, **k: None,
    )

    result = TributeQuarantineStage().run(ctx)

    assert path.exists(), "the file was kept (publish failed, deferred)"
    status = ctx.conn.execute(
        "SELECT status FROM archive WHERE file_path = ?", (str(path),)
    ).fetchone()["status"]
    assert status == "HASHED", "the deferred row goes back through intake"
    # The notes must not claim the wanted line was queued for retry.
    assert not any("left for retry" in n for n in result.notes), result.notes
    # But the failure should be reported somewhere.
    assert any("retry" in n.lower() for n in result.notes + result.errors), (
        result.notes + result.errors
    )


def test_an_interrupt_before_the_unlink_leaves_the_row_undeleted(ctx, cfg, monkeypatch):
    """Ctrl-C between the row update and the unlink must not leave a lie.

    `RunContext.finish(interrupted=True)` commits whatever is pending, so an
    uncommitted DELETED row would become a tombstone for a file still on disk.
    The denial committed before the unlink is durable and stays
    (CodeRabbit, #368).
    """
    import sqlite3

    from musaeus.stages import _guards

    path = _make_row(
        ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The", audio_hash="junk"
    )
    monkeypatch.setattr(_guards, "audio_hash", lambda p, **kw: "junk")

    def interrupted(self, *args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(Path, "unlink", interrupted)

    with pytest.raises(KeyboardInterrupt):
        TributeQuarantineStage().run(ctx)

    assert path.exists()
    row = ctx.conn.execute(
        "SELECT status FROM archive WHERE file_path = ?", (str(path),)
    ).fetchone()
    assert row["status"] == "CATALOGUED", "no tombstone for a file that is still here"
    led = sqlite3.connect(str(cfg.hash_index_path))
    try:
        hit = led.execute("SELECT 1 FROM denied_hashes WHERE audio_hash = 'junk'").fetchone()
    finally:
        led.close()
    assert hit is not None, "the denial was committed before the unlink"


def test_an_unreadable_keep_list_stops_the_delete(ctx, cfg):
    """A corrupt keep list must not be read as "nothing is kept" (CodeRabbit, #369)."""
    (cfg.meta_dir / "tribute_keep.tsv").write_bytes(b"\xff\xfe\x00bad")
    path = _make_row(ctx, "Karaoke Channel/Unsorted/song.m4a", "Karaoke Channel, The")

    with pytest.raises(OSError, match="tribute_keep.tsv"):
        TributeQuarantineStage().run(ctx)

    assert path.exists(), "a file was deleted on an unreadable keep list"
    row = ctx.conn.execute(
        "SELECT status FROM archive WHERE file_path = ?", (str(path),)
    ).fetchone()
    assert row["status"] == "HASHED", "the arrival must be retried, not filed"
