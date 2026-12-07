"""
Tests for HoldExpiryStage.

Grey, 2026-11-05: what QUARANTINE holds is deleted after 30 days,
with nobody checking it by hand. So what matters most here is what the stage
must refuse, because no person is left to catch it: a file too young, the last
copy of a song, a song Grey put on the keep list, a file nothing vouches for.
"""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from musaeus.config import MusicConfig
from musaeus.context import RunContext
from musaeus.db import (
    ensure_deny_list,
    lookup_denied_hash,
    open_db,
    open_hash_index,
    upsert_archive,
)
from musaeus.hasher import HasherError, HasherTimeout, audio_hash
from musaeus.stages import _guards, hold_expiry
from musaeus.stages.hold_expiry import HOLD_DAYS, HoldExpiryStage

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires ffmpeg")


@pytest.fixture
def vault(tmp_path: Path) -> MusicConfig:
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
    for d in (cfg.inbox, cfg.quarantine, cfg.meta_dir, cfg.hash_index_path.parent):
        d.mkdir(parents=True, exist_ok=True)
    return cfg


@pytest.fixture
def ctx(vault) -> RunContext:
    return RunContext.new(vault, open_db(vault.db_path), dry_run=False)


@pytest.fixture
def past_the_hold(monkeypatch):
    """ctime cannot be set, so the clock moves instead."""
    later = time.time() + (HOLD_DAYS + 1) * 86400
    monkeypatch.setattr(hold_expiry.time, "time", lambda: later)


_HASHES: dict[str, str] = {}


def _tone_name_hash(name: str) -> str:
    """The audio a symbolic name stands for, hashed.

    Since H2 the hold re-hashes the real files, so a row's `audio_hash` must be
    the hash of the bytes on disk -- a fixture writing `b"audio"` would now
    (rightly) be refused. The name still selects the recording: same name, same
    tone, same hash.
    """
    if name not in _HASHES:
        with tempfile.TemporaryDirectory() as tmp:
            _HASHES[name] = _write_tone(Path(tmp) / "tone.flac", name)
    return _HASHES[name]


def _write_tone(path: Path, name: str) -> str:
    """A one-second tone whose pitch is chosen by the symbolic name."""
    path.parent.mkdir(parents=True, exist_ok=True)
    codec = "flac" if path.suffix.lower() == ".flac" else "alac"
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


def _held(ctx, folder: Path, name: str, status: str, tone: str, **fields) -> Path:
    path = folder / "2026-11-05" / "Some Artist" / name
    real = _write_tone(path, tone)
    _HASHES[tone] = real
    upsert_archive(
        ctx.conn,
        {"file_path": str(path), "status": status, "audio_hash": real, **fields},
    )
    ctx.conn.commit()
    return path


def _keeper(ctx, loser_tone: str, keeper_tone: str, keeper_status: str = "CATALOGUED") -> Path:
    path = ctx.config.alac_library / "keeper.m4a"
    real = _write_tone(path, keeper_tone)
    _HASHES[keeper_tone] = real
    upsert_archive(
        ctx.conn,
        {"file_path": str(path), "status": keeper_status, "audio_hash": real},
    )
    ctx.conn.executemany(
        "INSERT INTO duplicates (group_id, file_path, status, audio_hash) VALUES ('g', ?, ?, ?)",
        [
            ("/inbox/keeper.flac", "keep", real),
            ("/inbox/loser.flac", "archive", _tone_name_hash(loser_tone)),
        ],
    )
    ctx.conn.commit()
    return path


def _held_hash(ctx, path: Path) -> str:
    """The audio the catalogue records for this file, whatever the fixture wrote."""
    return ctx.conn.execute(
        "SELECT audio_hash FROM archive WHERE file_path = ?", (str(path),)
    ).fetchone()[0]


def _denied_hash(ctx, h: str) -> bool:
    conn = open_hash_index(ctx.config.hash_index_path)
    ensure_deny_list(conn)
    found = lookup_denied_hash(conn, h) is not None
    conn.close()
    return found


def _denied(ctx, tone: str) -> bool:
    conn = open_hash_index(ctx.config.hash_index_path)
    ensure_deny_list(conn)
    found = lookup_denied_hash(conn, _tone_name_hash(tone)) is not None
    conn.close()
    return found


def _row(ctx, path: Path):
    return ctx.conn.execute("SELECT 1 FROM archive WHERE file_path = ?", (str(path),)).fetchone()


def test_a_file_past_the_hold_goes_with_its_row_and_its_records_stay(ctx, past_the_hold):
    cfg = ctx.config
    song = _held(ctx, cfg.dupes_quarantine_dir, "Hey Jude.flac", "DUPE_REVIEW", "h1")
    _keeper(ctx, "h1", "k1")
    manifest = song.parents[1] / "tribute_manifest.csv"
    manifest.write_text("source,destination\n", encoding="utf-8")

    result = HoldExpiryStage().run(ctx)

    assert not song.exists() and _row(ctx, song) is None
    assert _denied(ctx, "h1")
    assert manifest.exists()
    assert not song.parent.exists(), "an emptied artist folder goes too"
    assert result.files_changed == 1
    assert HoldExpiryStage().verify_effect(ctx, result) == []


@pytest.mark.parametrize(
    ("place", "status"),
    [
        (lambda c: c.dupes_quarantine_dir, "DUPE_REVIEW"),
        # A legacy tribute hold keeps expiring until it is empty (2026-12-06).
        (lambda c: c.tribute_review_dir, "TRIBUTE_REVIEW"),
        (lambda c: c.quarantine / "denied", "QUARANTINED"),
        (lambda c: c.quarantine / "corrupted", "QUARANTINED"),
    ],
    ids=["dupes", "tribute", "denied", "corrupted"],
)
def test_every_held_folder_is_covered_and_nothing_goes_early(ctx, monkeypatch, place, status):
    song = _held(ctx, place(ctx.config), "song.flac", status, "h1")
    _keeper(ctx, "h1", "k1")

    HoldExpiryStage().run(ctx)
    assert song.exists(), "a file inside the hold stays"

    later = time.time() + (HOLD_DAYS + 1) * 86400
    monkeypatch.setattr(hold_expiry.time, "time", lambda: later)
    HoldExpiryStage().run(ctx)
    assert not song.exists()


def test_a_damaged_file_is_not_denied_so_its_replacement_can_arrive(ctx, past_the_hold):
    song = _held(ctx, ctx.config.quarantine / "corrupted", "x.flac", "QUARANTINED", "h1")

    HoldExpiryStage().run(ctx)

    assert not song.exists()
    assert not _denied(ctx, "h1")


@pytest.mark.parametrize(
    "keeper_status",
    ["DUPE_REVIEW", "GHOST"],
    ids=["keeper set aside too", "keeper gone"],
)
def test_a_dupe_loser_whose_keeper_left_the_library_is_the_last_copy(
    ctx, past_the_hold, keeper_status
):
    song = _held(ctx, ctx.config.dupes_quarantine_dir, "song.flac", "DUPE_REVIEW", "h1")
    _keeper(ctx, "h1", "k1", keeper_status)

    result = HoldExpiryStage().run(ctx)

    assert song.exists() and _row(ctx, song)
    assert result.files_skipped == 1
    assert any("left the library" in n for n in result.notes)


def test_a_keeper_row_with_no_file_does_not_prove_a_copy_survives(ctx, past_the_hold):
    """Audit only reports a CATALOGUED row whose file has gone (CodeRabbit, #286)."""
    song = _held(ctx, ctx.config.dupes_quarantine_dir, "song.flac", "DUPE_REVIEW", "h1")
    _keeper(ctx, "h1", "k1").unlink()

    HoldExpiryStage().run(ctx)

    assert song.exists() and _row(ctx, song)


def test_a_dupe_loser_goes_when_its_keeper_has_moved_since(ctx, past_the_hold):
    """`duplicates` still has the keeper's INBOX path; only its audio is current."""
    song = _held(ctx, ctx.config.dupes_quarantine_dir, "song.flac", "DUPE_REVIEW", "h1")
    _keeper(ctx, "h1", "k1")

    HoldExpiryStage().run(ctx)

    assert not song.exists()


def test_audio_another_row_carries_is_not_denied(ctx, past_the_hold):
    """An exact copy shares its audio with the survivor; denying it would
    refuse the survivor on the next rebuild."""
    song = _held(ctx, ctx.config.dupes_quarantine_dir, "song.flac", "DUPE_REVIEW", "shared")
    _keeper(ctx, "shared", "shared")

    HoldExpiryStage().run(ctx)

    assert not song.exists()
    assert not _denied(ctx, "shared")


def test_a_song_on_the_keep_list_stays(ctx, past_the_hold):
    (ctx.config.meta_dir / "tribute_keep.tsv").write_text(
        "Randy Crawford\tStreet Life\n", encoding="utf-8"
    )
    song = _held(
        ctx,
        ctx.config.tribute_review_dir,
        "Street Life.flac",
        "TRIBUTE_REVIEW",
        "h1",
        artist="Randy Crawford",
        title="Street Life (Edit)",
    )

    HoldExpiryStage().run(ctx)

    assert song.exists()


def test_a_file_grey_said_stays_stays(ctx, past_the_hold):
    folder = ctx.config.quarantine / "denied"
    stays = _held(ctx, folder, "01. Stays.flac", "QUARANTINED", "h1")
    goes = _held(ctx, folder, "02. Goes.flac", "QUARANTINED", "h2")
    (ctx.config.meta_dir / "hold_keep.txt").write_text("01. Stays.flac\n", encoding="utf-8")

    result = HoldExpiryStage().run(ctx)

    assert stays.exists() and _row(ctx, stays)
    assert not goes.exists()
    assert any("hold_keep.txt" in n for n in result.notes)


def test_a_keep_list_saved_by_a_windows_editor_still_keeps_its_files(ctx, past_the_hold):
    """A byte-order mark hid the first name and a trailing space any other:
    the file then went after 30 days with no message."""
    folder = ctx.config.quarantine / "denied"
    first = _held(ctx, folder, "01. First.flac", "QUARANTINED", "h1")
    second = _held(ctx, folder, "02. Second.flac", "QUARANTINED", "h2")
    (ctx.config.meta_dir / "hold_keep.txt").write_bytes(
        "﻿01. First.flac\r\n02. Second.flac \r\n".encode()
    )

    HoldExpiryStage().run(ctx)

    assert first.exists() and second.exists()


def test_a_file_no_held_row_vouches_for_stays(ctx, past_the_hold):
    folder = ctx.config.dupes_quarantine_dir
    stray = folder / "stray.flac"
    folder.mkdir(parents=True, exist_ok=True)
    stray.write_bytes(b"audio")
    live = _held(ctx, folder, "live.flac", "CATALOGUED", "h1")

    result = HoldExpiryStage().run(ctx)

    assert stray.exists() and live.exists()
    assert result.files_skipped == 2


def test_the_same_hold_under_two_names_is_counted_once(ctx, past_the_hold, monkeypatch):
    """MUSAEUS_QUARANTINE may point at REVIEW.

    Then today's duplicate hold and the legacy one are the same folder, and
    scanning both listed one file twice in a preview and reported the file it
    had just deleted as kept past the hold (CodeRabbit, #368).
    """
    monkeypatch.setattr(ctx.config, "quarantine", ctx.config.vault_root / "REVIEW")
    song = _held(ctx, ctx.config.dupes_quarantine_dir, "song.flac", "DUPE_REVIEW", "h1")
    _keeper(ctx, "h1", "k1")

    preview = HoldExpiryStage().dry_run(ctx)
    assert preview.files_processed == 1 and preview.files_changed == 1

    result = HoldExpiryStage().run(ctx)

    assert not song.exists()
    assert result.files_changed == 1 and result.files_skipped == 0


def test_a_quarantine_nested_in_the_legacy_hold_is_scanned_once(ctx, past_the_hold, monkeypatch):
    """MUSAEUS_QUARANTINE may point inside REVIEW.

    The legacy scan then reaches every file under the nested quarantine too.
    Each path must be handled once, and a damaged file under the nested
    `corrupted/` must keep the damaged rules -- a duplicate loser's audio is
    denied, a damaged file's is not (CodeRabbit, #368).
    """
    nested = ctx.config.vault_root / "REVIEW" / "DUPES_MOVED" / "Q"
    monkeypatch.setattr(ctx.config, "quarantine", nested)
    dupe = _held(ctx, ctx.config.dupes_quarantine_dir, "song.flac", "DUPE_REVIEW", "h1")
    damaged = _held(ctx, nested / "corrupted", "bad.flac", "QUARANTINED", "h2")
    _keeper(ctx, "h1", "k1")

    preview = HoldExpiryStage().dry_run(ctx)
    assert preview.files_processed == 2 and preview.files_changed == 2

    result = HoldExpiryStage().run(ctx)

    assert not dupe.exists() and not damaged.exists()
    assert result.files_changed == 2 and result.files_skipped == 0
    assert _denied(ctx, "h1")
    assert not _denied(ctx, "h2"), "a damaged file must not be denied"


def test_a_preview_deletes_nothing(ctx, past_the_hold):
    song = _held(ctx, ctx.config.quarantine / "denied", "song.flac", "QUARANTINED", "h1")

    result = HoldExpiryStage().dry_run(ctx)

    assert song.exists() and _row(ctx, song)
    assert not ctx.config.hash_index_path.exists(), "a preview creates no ledger"
    assert result.files_changed == 1


def test_a_failed_delete_leaves_no_denial_for_the_next_file_to_commit(
    ctx, past_the_hold, monkeypatch
):
    folder = ctx.config.quarantine / "denied"
    stuck = _held(ctx, folder, "a.flac", "QUARANTINED", "h1")
    goes = _held(ctx, folder, "b.flac", "QUARANTINED", "h2")
    real_unlink = Path.unlink

    def refuse_one(self):
        if self == stuck:
            raise PermissionError("read-only")
        real_unlink(self)

    monkeypatch.setattr(Path, "unlink", refuse_one)
    HoldExpiryStage().run(ctx)

    assert stuck.exists() and not goes.exists()
    assert not _denied(ctx, "h1")
    assert _denied(ctx, "h2")


def test_a_database_error_before_the_delete_leaves_no_half_record(ctx, past_the_hold):
    """BaseStage commits after a stage fails, so what is pending must be undone
    first (CodeRabbit, #286). A real failure, part way through the writes."""
    song = _held(ctx, ctx.config.quarantine / "denied", "song.flac", "QUARANTINED", "h1")
    ctx.conn.execute(
        "CREATE TRIGGER no_delete BEFORE DELETE ON archive "
        "BEGIN SELECT RAISE(ABORT, 'refused'); END"
    )

    with pytest.raises(sqlite3.Error):
        HoldExpiryStage().run(ctx)
    ctx.conn.commit()

    assert song.exists() and _row(ctx, song)
    assert not ctx.conn.execute("SELECT 1 FROM events WHERE event_type = 'HOLD_EXPIRED'").fetchone()


def test_a_file_that_will_not_delete_keeps_its_row(ctx, past_the_hold, monkeypatch):
    song = _held(ctx, ctx.config.quarantine / "denied", "song.flac", "QUARANTINED", "h1")

    def refuse(self):
        raise PermissionError("read-only")

    monkeypatch.setattr(Path, "unlink", refuse)
    result = HoldExpiryStage().run(ctx)

    assert _row(ctx, song)
    assert not _denied(ctx, "h1"), "nothing is denied for a file still here"
    assert not ctx.conn.execute("SELECT 1 FROM events WHERE event_type = 'HOLD_EXPIRED'").fetchone()
    assert result.files_errored == 1 and result.files_changed == 0
    assert not result.success


# ── H2, audit 2026-12-01: no unlink decided from a stored hash ───────────────
#
# `keeper_in_library` asked whether a file exists at a path whose row carries
# the right hash, and `_delete` unlinked whatever sat at the row's path. Both
# read DB values, never the bytes. Measured: the keeper's path was replaced by
# another recording, the intact review copy was deleted on day 30, and the
# library held the wrong song.
#
# Grey, 2026-12-04: a file that cannot be decoded at all is refused too, and
# the run says why. Nothing is deleted on a hash nobody could check.


def test_a_keeper_path_holding_another_recording_is_not_a_keeper_in_the_library(ctx, past_the_hold):
    song = _held(ctx, ctx.config.dupes_quarantine_dir, "song.flac", "DUPE_REVIEW", "h1")
    keeper = _keeper(ctx, "h1", "k1")
    _write_tone(keeper, "h2")  # the keeper's path now holds a different recording

    result = HoldExpiryStage().run(ctx)

    assert song.exists() and _row(ctx, song), "the only copy was deleted"
    assert result.files_skipped == 1
    assert any("left the library" in n for n in result.notes), result.notes


def test_a_held_file_that_is_no_longer_its_recording_is_not_unlinked(ctx, past_the_hold):
    song = _held(ctx, ctx.config.dupes_quarantine_dir, "song.flac", "DUPE_REVIEW", "h1")
    _keeper(ctx, "h1", "k1")
    _write_tone(song, "h2")  # the held path now holds a different recording

    result = HoldExpiryStage().run(ctx)

    assert song.exists() and _row(ctx, song)
    assert any("different recording" in n for n in result.notes), result.notes


def test_a_held_file_that_cannot_be_decoded_is_kept_and_said_so(ctx, past_the_hold):
    song = _held(ctx, ctx.config.dupes_quarantine_dir, "song.flac", "DUPE_REVIEW", "h1")
    _keeper(ctx, "h1", "k1")
    song.write_bytes(b"not audio at all")

    result = HoldExpiryStage().run(ctx)

    assert song.exists() and _row(ctx, song), "deleted on a hash nobody could check"
    assert any("could not be decoded" in n for n in result.notes), result.notes


# ── M2, audit 2026-12-01: the deny guard needs a file, not a row ──────────────
#
# `_delete` refused to deny the audio when ANY other row carried the hash. A
# GHOST row, or a row whose file was downmixed since, stopped the deny and a
# re-arrival passed the list untouched.


def test_a_ghost_row_carrying_the_audio_does_not_stop_it_being_denied(ctx, past_the_hold):
    song = _held(ctx, ctx.config.quarantine / "denied", "song.flac", "QUARANTINED", "h1")
    h = _held_hash(ctx, song)
    upsert_archive(
        ctx.conn,
        {"file_path": str(ctx.config.inbox / "gone.flac"), "status": "GHOST", "audio_hash": h},
    )
    ctx.conn.commit()

    HoldExpiryStage().run(ctx)

    assert not song.exists()
    assert _denied_hash(ctx, h), "a row for a file nobody has refused the replacement"


def test_a_row_whose_file_holds_another_recording_does_not_stop_it_being_denied(ctx, past_the_hold):
    song = _held(ctx, ctx.config.quarantine / "denied", "song.flac", "QUARANTINED", "h1")
    h = _held_hash(ctx, song)
    other = _held(ctx, ctx.config.alac_library, "keeper.m4a", "CATALOGUED", "h2")
    # The other row CLAIMS the held audio, but its file holds a different one.
    ctx.conn.execute("UPDATE archive SET audio_hash = ? WHERE file_path = ?", (h, str(other)))
    ctx.conn.commit()

    HoldExpiryStage().run(ctx)

    assert not song.exists()
    assert _denied_hash(ctx, h), "a claimed hash over another recording refused the replacement"


def test_a_candidate_that_cannot_be_decoded_defers_the_delete(ctx, past_the_hold):
    """CodeRabbit, #359: a decode failure is not a mismatch.

    The held file is proven to be its recording; a second row records the same
    audio but its file cannot be decoded. Nothing proves a copy survives, and
    nothing proves it does not. Deleting here would deny audio that may still
    exist, and the denial would refuse that survivor's next rebuild.
    """
    song = _held(ctx, ctx.config.quarantine / "denied", "song.flac", "QUARANTINED", "h1")
    h = _held_hash(ctx, song)
    other = ctx.config.alac_library / "keeper.m4a"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_bytes(b"not audio at all")
    upsert_archive(
        ctx.conn,
        {"file_path": str(other), "status": "CATALOGUED", "audio_hash": h},
    )
    ctx.conn.commit()

    result = HoldExpiryStage().run(ctx)

    assert song.exists() and _row(ctx, song), "deleted though a possible survivor was unchecked"
    assert not _denied_hash(ctx, h), "the audio was denied while a copy might survive"
    assert result.files_errored == 1
    assert not result.success, "a run that left a file must not report success"
    assert any("could not be decoded" in e for e in result.errors), result.errors


def test_the_preview_defers_when_a_candidate_cannot_be_decoded(ctx, past_the_hold):
    """CodeRabbit, #359: a preview must not promise a delete the run defers.

    Same state as the test above, in dry run: the survivor check is read-only,
    so it runs here too and the note says the file would be kept.
    """
    song = _held(ctx, ctx.config.quarantine / "denied", "song.flac", "QUARANTINED", "h1")
    h = _held_hash(ctx, song)
    other = ctx.config.alac_library / "keeper.m4a"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_bytes(b"not audio at all")
    upsert_archive(
        ctx.conn,
        {"file_path": str(other), "status": "CATALOGUED", "audio_hash": h},
    )
    ctx.conn.commit()

    result = HoldExpiryStage().dry_run(ctx)

    assert song.exists() and _row(ctx, song), "a preview deleted a file"
    assert result.files_skipped == 1
    assert any(n.startswith("[DRY] would keep") for n in result.notes), result.notes
    assert not any("would delete" in n for n in result.notes), result.notes


def test_an_undecodable_file_in_corrupted_expires(ctx, past_the_hold):
    """Review of #358: the corrupt folder's own content must still expire.

    CorruptStage moves a file to QUARANTINE/corrupted because its decode
    failed, so an undecodable file is that folder's normal content. Refusing
    every one of them stranded the folder for ever. Nothing is denied on the
    path (deny=False), so the delete takes nothing from a survivor.
    """
    path = ctx.config.quarantine / "corrupted" / "2026-11-05" / "bad.flac"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"this is not audio at all")
    upsert_archive(
        ctx.conn,
        {"file_path": str(path), "status": "QUARANTINED", "audio_hash": "a" * 64},
    )
    ctx.conn.commit()

    result = HoldExpiryStage().run(ctx)

    assert not path.exists(), "an undecodable corrupt file was kept for ever"
    assert _row(ctx, path) is None
    assert result.files_changed == 1 and result.files_skipped == 0
    assert result.success, result.errors
    assert HoldExpiryStage().verify_effect(ctx, result) == []


def test_a_corrupt_folder_file_that_decodes_to_another_recording_stays(ctx, past_the_hold):
    """The exception is the damaged file itself, not a replacement.

    A file that decodes, at a row whose hash is another recording, is not the
    damage the row records. Deleting it would delete someone's master.
    """
    song = _held(ctx, ctx.config.quarantine / "corrupted", "song.flac", "QUARANTINED", "h1")
    ctx.conn.execute(
        "UPDATE archive SET audio_hash = ? WHERE file_path = ?",
        (_tone_name_hash("h2"), str(song)),
    )
    ctx.conn.commit()

    result = HoldExpiryStage().run(ctx)

    assert song.exists() and _row(ctx, song), "a replacement was deleted"
    assert result.files_skipped == 1 and result.files_changed == 0
    assert any("different recording" in n for n in result.notes), result.notes


@pytest.mark.parametrize(
    ("failure", "why"),
    [
        (HasherTimeout("audio decode timed out (>600s)"), "a timeout"),
        (HasherError("ffmpeg not found — cannot compute audio hash"), "ffmpeg is missing"),
    ],
    ids=["timeout", "missing-ffmpeg"],
)
def test_a_check_that_did_not_finish_is_not_a_decode_verdict(
    ctx, past_the_hold, monkeypatch, failure, why
):
    """CodeRabbit, #360: only a decoder that ran and refused the file counts.

    A timeout, a missing ffmpeg or an I/O error says nothing about the file.
    Deleting on one would delete a healthy file that the next run could
    check, and the identity check cannot try again once the file is gone.
    """
    song = _held(ctx, ctx.config.quarantine / "corrupted", "song.flac", "QUARANTINED", "h1")

    def failed(path, **kwargs):
        raise failure

    # The identity check lives in _guards now; both stages share it.
    monkeypatch.setattr(_guards, "audio_hash", failed)
    result = HoldExpiryStage().run(ctx)

    assert song.exists() and _row(ctx, song), f"deleted on {why}"
    assert result.files_skipped == 1 and result.files_changed == 0
    assert any("did not finish" in n for n in result.notes), result.notes


@pytest.mark.needs_symlinks
def test_a_held_symlink_does_not_deny_its_master(ctx, past_the_hold):
    """A held duplicate may BE a symlink to its catalogued master.

    Expiry unlinks the link only, so the master is a surviving copy. Denying
    the audio would refuse the master on its next rebuild (CodeRabbit, #368).
    """
    shared = _tone_name_hash("shared")
    master = ctx.config.alac_library / "master.flac"
    _write_tone(master, "shared")
    held = ctx.config.dupes_quarantine_dir / "2026-11-05" / "Some Artist" / "link.flac"
    held.parent.mkdir(parents=True, exist_ok=True)
    held.symlink_to(master)
    upsert_archive(
        ctx.conn, {"file_path": str(held), "status": "DUPE_REVIEW", "audio_hash": shared}
    )
    upsert_archive(
        ctx.conn, {"file_path": str(master), "status": "CATALOGUED", "audio_hash": shared}
    )
    ctx.conn.commit()

    HoldExpiryStage().run(ctx)

    assert not held.exists(), "the held link should have expired"
    assert master.exists()
    assert not _denied(ctx, "shared")
