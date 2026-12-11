"""AlbumSyncStage: the catalogue's final album reaches the masters and the copies.

Grey's bug, 2026-12-11: album-fill settles an album AFTER the tagger has
written the file (it needs the fingerprint AcoustID stores, and both run in
the enrichment block). A fill, or an arriving album the check cleared, then
sat in the catalogue while the master -- and every edition copy made from it --
kept the old album until the next run. Measured on the 1,000-song trial: 158
masters and their copies carried a compilation's name for one whole run.

A fixed copy also records its master's mtime in the edition ledger, so the next
build does not rewrite the whole copy for tags it already holds.

These tests use real ALAC files: the stage writes a tag, and a tag on a file
that is not a real MP4 is not evidence.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mutagen.mp4 import MP4, MP4FreeForm

from musaeus import edition_build as eb
from musaeus.db import upsert_archive
from musaeus.edition_bake import MARKER_KEY
from musaeus.edition_ledger import LEDGER_FILENAME, Copy, open_ledger, record
from musaeus.edition_ledger import copies as ledger_copies
from musaeus.stages.album_fill import CLEARED_BY_CHECK
from musaeus.stages.album_sync import AlbumSyncStage
from tests.audio_fixtures import HAVE_FFMPEG, write_tone

pytestmark = pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg to write real ALAC tones")

ALBUM_KEY = "\xa9alb"
ARRIVED_WITH = "Your New Favourite Band"  # what the source file said
CATALOGUE_ALBUM = "Smilin' Buddha Cabaret"  # what the catalogue settles on
MASTERS = Path("Libraries") / "ALAC-Archival"
EDITION = Path("Libraries") / "ALAC_Library"


def _album(path: Path) -> str | None:
    values = (MP4(path).tags or {}).get(ALBUM_KEY) or []
    return str(values[0]) if values else None


def _set_album(path: Path, album: str) -> None:
    audio = MP4(path)
    audio[ALBUM_KEY] = [album]
    audio.save()


def _set_title(path: Path, title: str) -> None:
    audio = MP4(path)
    audio["\xa9nam"] = [title]
    audio.save()


def _tone_with_album(path: Path, name: str, album: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = write_tone(path, name)
    _set_album(path, album)
    return digest


def _vault(disposable_vault, tmp_path, *, album: str | None, verified: str | None = None):
    """One master and its recorded copy, both tagged with what the song arrived with."""
    master = disposable_vault.root / MASTERS / "Split Enz" / "Ocean Pearl.m4a"
    copy = disposable_vault.root / EDITION / "Split Enz" / "Ocean Pearl.m4a"
    digest = _tone_with_album(master, f"master-{tmp_path.name}", ARRIVED_WITH)
    _tone_with_album(copy, f"copy-{tmp_path.name}", ARRIVED_WITH)
    # A copy the build would own carries its marker.
    audio = MP4(copy)
    audio[MARKER_KEY] = [MP4FreeForm(eb.marker_for(digest).encode("utf-8"))]
    audio.save()

    conn = disposable_vault.open_db()
    ctx = disposable_vault.new_context(conn)
    upsert_archive(
        conn,
        {
            "file_path": str(master),
            "status": "CATALOGUED",
            "artist": "Split Enz",
            "album": album,
            "title": "Ocean Pearl",
            "genre": "Rock",
            "year": "1993",
            "audio_hash": digest,
        },
    )
    if verified is not None:
        # upsert_archive carries the fixed column list; album_verified_at is
        # album-fill's own column and is stamped by an UPDATE.
        conn.execute(
            "UPDATE archive SET album_verified_at=? WHERE file_path=?", (verified, str(master))
        )
    conn.commit()

    ledger = open_ledger(disposable_vault.cfg.db_history_dir / LEDGER_FILENAME)
    record(
        ledger,
        Copy(
            edition=eb.EDITION,
            master_hash=digest,
            master_path=str(master),
            master_mtime_ns=None,
            output_path=str(copy),
            built_at="2026-12-11T00:00:00Z",
            achieved_lufs=-18.0,
            mode="linear",
        ),
    )
    ledger.close()
    return ctx, master, copy


def _recorded_mtime(vault) -> int | None:
    ledger = open_ledger(vault.cfg.db_history_dir / LEDGER_FILENAME)
    try:
        (row,) = ledger_copies(ledger, eb.EDITION).values()
        return row.master_mtime_ns
    finally:
        ledger.close()


def _plan(vault):
    """What the next Lossless build would do with this vault."""
    conn = vault.open_db()
    ledger = open_ledger(vault.cfg.db_history_dir / LEDGER_FILENAME)
    try:
        return eb.make_plan(conn, ledger, vault.root / MASTERS, vault.root / EDITION)
    finally:
        conn.close()
        ledger.close()


def test_an_album_filled_after_the_tagger_reaches_the_master_and_its_copy(
    disposable_vault, tmp_path
):
    ctx, master, copy = _vault(disposable_vault, tmp_path, album=CATALOGUE_ALBUM)
    assert _album(master) == ARRIVED_WITH and _album(copy) == ARRIVED_WITH

    stage = AlbumSyncStage()
    result = stage.execute(ctx)

    assert result.success
    assert result.files_changed == 2, "the master and its copy, and nothing else"
    assert _album(master) == CATALOGUE_ALBUM
    assert _album(copy) == CATALOGUE_ALBUM
    assert stage.verify_effect(ctx, result) == [], "the write must be read back from disk"


def test_a_stale_copy_is_put_right_even_when_its_master_already_says_the_album(
    disposable_vault, tmp_path
):
    """The state the 1,000-song trial ended in: master right, copy one run behind.

    The copy is what a listener plays, so it is the unit of the correction --
    not a by-product of the master having to change.
    """
    ctx, master, copy = _vault(disposable_vault, tmp_path, album=CATALOGUE_ALBUM)
    _set_album(master, CATALOGUE_ALBUM)

    result = AlbumSyncStage().execute(ctx)

    assert result.success
    assert result.files_changed == 1, "the copy alone"
    assert _album(copy) == CATALOGUE_ALBUM


def test_the_copies_are_left_to_a_running_edition_build(disposable_vault, tmp_path):
    """A build retags and re-bakes the copies; this stage must not race it."""
    ctx, master, copy = _vault(disposable_vault, tmp_path, album=CATALOGUE_ALBUM)
    with eb.build_lock(disposable_vault.cfg.runs_root / "locks", eb.EDITION):
        result = AlbumSyncStage().execute(ctx)
        assert result.files_changed == 1, "the master only"
        assert _album(copy) == ARRIVED_WITH

    AlbumSyncStage().execute(ctx)
    assert _album(copy) == CATALOGUE_ALBUM, "the next run finishes the copy"


def test_an_album_the_arrival_check_cleared_is_removed_from_the_master_and_the_copy(
    disposable_vault, tmp_path
):
    ctx, master, copy = _vault(
        disposable_vault, tmp_path, album=None, verified=f"{CLEARED_BY_CHECK}: 2026-12-11"
    )

    result = AlbumSyncStage().execute(ctx)

    assert result.success
    assert _album(master) is None and _album(copy) is None


def test_a_second_run_writes_nothing(disposable_vault, tmp_path):
    """The stage converges: it writes only a tag that differs, so no churn."""
    ctx, _, _ = _vault(disposable_vault, tmp_path, album=CATALOGUE_ALBUM)
    AlbumSyncStage().execute(ctx)

    again = AlbumSyncStage().execute(ctx)

    assert again.success
    assert again.files_changed == 0


def test_an_empty_catalogue_album_never_clears_a_real_one(disposable_vault, tmp_path):
    """Only album-fill's own clear removes an album; nothing else is touched."""
    ctx, master, copy = _vault(disposable_vault, tmp_path, album=None)

    result = AlbumSyncStage().execute(ctx)

    assert result.success
    assert result.files_changed == 0
    assert _album(master) == ARRIVED_WITH and _album(copy) == ARRIVED_WITH


def test_a_fixed_copy_records_the_masters_mtime_so_the_next_build_skips_it(
    disposable_vault, tmp_path
):
    ctx, master, copy = _vault(disposable_vault, tmp_path, album=CATALOGUE_ALBUM)
    assert _recorded_mtime(disposable_vault) is None
    assert _plan(disposable_vault).retag, "before the fix the build retags the copy"

    result = AlbumSyncStage().execute(ctx)

    assert result.success and result.files_changed == 2
    assert _album(copy) == CATALOGUE_ALBUM
    assert _recorded_mtime(disposable_vault) == master.stat().st_mtime_ns
    plan = _plan(disposable_vault)
    assert plan.up_to_date == 1 and not plan.retag, "the copy must not be retagged again"


def test_a_current_copy_has_its_record_brought_level_without_a_write(
    disposable_vault, tmp_path
):
    """No tag changes, but the record is behind: the build would still retag."""
    ctx, master, copy = _vault(disposable_vault, tmp_path, album=CATALOGUE_ALBUM)
    _set_album(master, CATALOGUE_ALBUM)
    _set_album(copy, CATALOGUE_ALBUM)

    result = AlbumSyncStage().execute(ctx)

    assert result.success and result.files_changed == 0
    assert _recorded_mtime(disposable_vault) == master.stat().st_mtime_ns
    plan = _plan(disposable_vault)
    assert plan.up_to_date == 1 and not plan.retag


def test_a_copy_behind_on_more_than_the_album_keeps_its_old_record(disposable_vault, tmp_path):
    """Only a copy that really caught up may be recorded as current."""
    ctx, master, copy = _vault(disposable_vault, tmp_path, album=CATALOGUE_ALBUM)
    _set_title(copy, "An Older Title")  # behind on the title as well

    result = AlbumSyncStage().execute(ctx)

    assert result.success
    assert _album(copy) == CATALOGUE_ALBUM
    assert _recorded_mtime(disposable_vault) is None, "a later build must retag this copy"
    assert len(_plan(disposable_vault).retag) == 1
