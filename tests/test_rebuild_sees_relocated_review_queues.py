"""rebuild_from_disk must still find the duplicate hold after it moved.

On 2026-09-20 DUPES_MOVED moved out of Libraries/ to vault_root/REVIEW/,
then to QUARANTINE/DUPES_MOVED on 2026-12-06. rebuild_from_disk rglobs
cfg.alac_library, and _status_for() returned "CATALOGUED" for anything it
could not make relative to that library -- so a held file would have been
rebuilt as live content, which is wrong in the dangerous direction.
"""

from pathlib import Path

import pytest

from musaeus.config import MusicConfig
from musaeus.rebuild_from_disk import _status_for


@pytest.fixture
def cfg(tmp_path) -> MusicConfig:
    return MusicConfig(
        vault_root=tmp_path,
        inbox=tmp_path / "INBOX",
        staging=tmp_path / "STAGING",
        quarantine=tmp_path / "QUARANTINE",
        runs_root=tmp_path / "RUNS",
        meta_dir=tmp_path / "MetaData",
        alac_library=tmp_path / "Libraries" / "ALAC_Library",
        db_path=tmp_path / "musaeus.db",
    )


def test_a_file_in_the_dupes_queue_is_not_reported_catalogued(cfg):
    p = cfg.dupes_quarantine_dir / "2026-09-20" / "Artist" / "Album" / "t.m4a"
    assert _status_for(p, cfg.alac_library, cfg) == "DUPE_REVIEW"


def test_a_file_in_the_legacy_hold_is_still_a_held_duplicate(cfg):
    """A REVIEW/DUPES_MOVED tree from before 2026-12-06 must not rebuild as
    live content while it waits to be emptied."""
    p = cfg.legacy_dupes_review_dir / "2026-09-20" / "Artist" / "Album" / "t.m4a"
    assert _status_for(p, cfg.alac_library, cfg) == "DUPE_REVIEW"


def test_a_file_in_the_legacy_hold_is_scanned(cfg):
    cfg.legacy_dupes_review_dir.mkdir(parents=True)
    src = (Path(__file__).resolve().parent.parent / "musaeus" / "rebuild_from_disk.py").read_text(
        encoding="utf-8"
    )
    assert "legacy_dupes_review_dir" in src


def test_ordinary_library_content_is_still_catalogued(cfg):
    p = cfg.alac_library / "Rock" / "Artist" / "Album" / "t.m4a"
    assert _status_for(p, cfg.alac_library, cfg) == "CATALOGUED"


def test_without_cfg_the_old_in_library_layout_still_works(cfg):
    """Back-compat: pre-move trees keep resolving by folder name."""
    p = cfg.alac_library / "DUPES_MOVED_FOR_REVIEW" / "2026-09-18" / "t.m4a"
    assert _status_for(p, cfg.alac_library) == "DUPE_REVIEW"


def test_a_file_in_the_legacy_tribute_tree_is_still_tribute_review(cfg):
    """TRIBUTE_REVIEW is no longer written, but an old tree may still hold
    rows. Rebuild must agree with promote, which counts it as a rebuilt
    status (CodeRabbit, #368)."""
    p = cfg.tribute_review_dir / "2026-09-01" / "Karaoke Channel" / "t.m4a"
    assert _status_for(p, cfg.alac_library, cfg) == "TRIBUTE_REVIEW"


def test_scan_walks_the_review_queues_when_they_sit_outside_the_library():
    src = (Path(__file__).resolve().parent.parent / "musaeus" / "rebuild_from_disk.py").read_text(
        encoding="utf-8"
    )
    assert "scan_roots" in src, "scan no longer walks extra roots"
    assert "dupes_quarantine_dir" in src
    # An old REVIEW/TRIBUTE_REMOVED tree still has to be scanned until it
    # empties, or promote refuses the rows it holds.
    assert "tribute_review_dir" in src


def test_overlapping_hold_roots_scan_each_file_once(tmp_path):
    """A quarantine override may point at the vault's REVIEW folder, making
    both hold roots the same tree. A duplicate listing violates
    UNIQUE(file_path) and doubles the hashing work (CodeRabbit, #368)."""
    from musaeus.db import open_db
    from musaeus.rebuild_from_disk import scan_and_rebuild

    cfg = MusicConfig(
        vault_root=tmp_path,
        inbox=tmp_path / "INBOX",
        staging=tmp_path / "STAGING",
        quarantine=tmp_path / "REVIEW",
        runs_root=tmp_path / "RUNS",
        meta_dir=tmp_path / "MetaData",
        alac_library=tmp_path / "Libraries" / "ALAC_Library",
        db_path=tmp_path / "musaeus.db",
    )
    cfg.alac_library.mkdir(parents=True)
    cfg.alac_archive.mkdir(parents=True)
    held = cfg.dupes_quarantine_dir / "2026-12-06" / "Artist" / "Album" / "t.m4a"
    held.parent.mkdir(parents=True)
    held.write_bytes(b"FAKE AUDIO")

    conn = open_db(cfg.db_path)
    try:
        summary = scan_and_rebuild(conn, cfg, compute_hashes=False)
    finally:
        conn.close()

    assert summary["scanned"] == 1, "the same file was scanned twice"
    # The fake bytes cannot be probed; what must not appear is the duplicate
    # insert's UNIQUE(file_path) failure.
    assert not [e for e in summary["errors"] if "UNIQUE" in e], summary["errors"]


@pytest.mark.needs_symlinks
def test_a_symlinked_hold_is_scanned_once_under_the_stored_spelling(tmp_path):
    """REVIEW may be a symlink while MUSAEUS_QUARANTINE resolves.

    Both roots then reach one physical file under two spellings. A plain
    set keeps both, inventing a second row; and a rebuild that stores the
    other spelling makes missing_from_rebuild() report the live row as
    dropped. The catalogue's own spelling must survive (CodeRabbit, #368).
    """
    from musaeus.db import open_db, upsert_archive
    from musaeus.rebuild_from_disk import missing_from_rebuild, scan_and_rebuild

    real = tmp_path / "REAL_Q"
    real.mkdir()
    (tmp_path / "REVIEW").symlink_to(real)
    cfg = MusicConfig(
        vault_root=tmp_path,
        inbox=tmp_path / "INBOX",
        staging=tmp_path / "STAGING",
        quarantine=real,
        runs_root=tmp_path / "RUNS",
        meta_dir=tmp_path / "MetaData",
        alac_library=tmp_path / "Libraries" / "ALAC_Library",
        db_path=tmp_path / "musaeus.db",
    )
    cfg.alac_library.mkdir(parents=True)
    cfg.alac_archive.mkdir(parents=True)
    held = cfg.dupes_quarantine_dir / "2026-12-06" / "Artist" / "Album" / "t.m4a"
    held.parent.mkdir(parents=True)
    held.write_bytes(b"FAKE AUDIO")
    legacy = cfg.legacy_dupes_review_dir / "2026-12-06" / "Artist" / "Album" / "t.m4a"
    assert legacy.samefile(held), "the fixture did not make two spellings"

    conn = open_db(cfg.db_path)
    try:
        upsert_archive(conn, {"file_path": str(legacy), "status": "DUPE_REVIEW", "audio_hash": "h"})
        conn.commit()

        summary = scan_and_rebuild(conn, cfg, compute_hashes=False)
        rebuilt = [r[0] for r in conn.execute("SELECT file_path FROM archive_rebuilt")]
        missing = missing_from_rebuild(conn)
    finally:
        conn.close()

    assert summary["scanned"] == 1, "one physical file was scanned twice"
    assert rebuilt == [str(legacy)], "the catalogue's spelling was not kept"
    assert missing == [], "the live row was reported as dropped"


@pytest.mark.needs_symlinks
def test_a_live_spelling_wins_over_a_deleted_tombstones(tmp_path):
    """A release re-arrives at the same physical entry under a new spelling.

    The tombstone of the copy that left can carry the lower id, so a plain
    read order puts it first and `setdefault` keeps its spelling. Rebuild then
    stores the tombstone's path, `missing_from_rebuild()` reports the live row
    as dropped, and promotion refuses the complete rebuild -- with
    accept_missing it also drops what only the live row carries
    (CodeRabbit, #368).
    """
    from musaeus.db import open_db, upsert_archive
    from musaeus.rebuild_from_disk import missing_from_rebuild, scan_and_rebuild

    cfg = MusicConfig(
        vault_root=tmp_path,
        inbox=tmp_path / "INBOX",
        staging=tmp_path / "STAGING",
        quarantine=tmp_path / "QUARANTINE",
        runs_root=tmp_path / "RUNS",
        meta_dir=tmp_path / "MetaData",
        alac_library=tmp_path / "Libraries" / "ALAC_Library",
        db_path=tmp_path / "musaeus.db",
    )
    cfg.alac_library.mkdir(parents=True)
    cfg.alac_archive.mkdir(parents=True)
    real = cfg.alac_archive / "Rock" / "Artist" / "Album" / "t.m4a"
    real.parent.mkdir(parents=True)
    real.write_bytes(b"FAKE AUDIO")
    alias = tmp_path / "ARCHIVE_ALIAS"
    alias.symlink_to(cfg.alac_archive)
    stale = alias / "Rock" / "Artist" / "Album" / "t.m4a"
    assert stale.samefile(real), "the fixture did not make two spellings"

    conn = open_db(cfg.db_path)
    try:
        # The tombstone first: without an ORDER BY this is the row seen first.
        upsert_archive(conn, {"file_path": str(stale), "status": "DELETED", "audio_hash": "h"})
        upsert_archive(conn, {"file_path": str(real), "status": "CATALOGUED", "audio_hash": "h"})
        conn.commit()

        scan_and_rebuild(conn, cfg, compute_hashes=False)
        rebuilt = [r[0] for r in conn.execute("SELECT file_path FROM archive_rebuilt")]
        missing = missing_from_rebuild(conn)
    finally:
        conn.close()

    assert rebuilt == [str(real)], "the tombstone's spelling won over the live row's"
    assert missing == [], "the live row was reported as dropped"


@pytest.mark.needs_symlinks
def test_a_stored_spelling_through_a_symlink_is_still_held(tmp_path):
    """A stored path may reach the hold under another spelling.

    MUSAEUS_QUARANTINE can point at a symlink while the stored path names
    the real tree (or another link to it). Classifying it lexically matches
    none of the configured roots, so the rebuild called a held file
    CATALOGUED and promote() replaced its DUPE_REVIEW row: the file left
    the 30-day hold (CodeRabbit, #368).
    """
    real = tmp_path / "REAL_Q"
    real.mkdir()
    (tmp_path / "REVIEW").symlink_to(real)
    (tmp_path / "old").symlink_to(real)
    cfg = MusicConfig(
        vault_root=tmp_path,
        inbox=tmp_path / "INBOX",
        staging=tmp_path / "STAGING",
        quarantine=tmp_path / "REVIEW",
        runs_root=tmp_path / "RUNS",
        meta_dir=tmp_path / "MetaData",
        alac_library=tmp_path / "Libraries" / "ALAC_Library",
        db_path=tmp_path / "musaeus.db",
    )
    stored = tmp_path / "old" / "DUPES_MOVED" / "2026-12-06" / "Artist" / "Album" / "t.m4a"
    stored.parent.mkdir(parents=True)
    stored.write_bytes(b"FAKE AUDIO")

    assert _status_for(stored, cfg.alac_library, cfg) == "DUPE_REVIEW"


@pytest.mark.needs_symlinks
def test_a_held_symlink_entry_is_not_its_master(tmp_path):
    """An absolute symlink filed as a held duplicate is its own entry.

    Both rows exist. Collapsing the link into its target keeps one row,
    missing_from_rebuild() reports the other as missing, and promote()
    refuses the rebuild (CodeRabbit, #368).
    """
    from musaeus.db import open_db, upsert_archive
    from musaeus.rebuild_from_disk import missing_from_rebuild, scan_and_rebuild

    cfg = MusicConfig(
        vault_root=tmp_path,
        inbox=tmp_path / "INBOX",
        staging=tmp_path / "STAGING",
        quarantine=tmp_path / "QUARANTINE",
        runs_root=tmp_path / "RUNS",
        meta_dir=tmp_path / "MetaData",
        alac_library=tmp_path / "Libraries" / "ALAC_Library",
        db_path=tmp_path / "musaeus.db",
    )
    cfg.alac_library.mkdir(parents=True)
    cfg.alac_archive.mkdir(parents=True)
    master = cfg.alac_archive / "Rock" / "Artist" / "Album" / "t.m4a"
    master.parent.mkdir(parents=True)
    master.write_bytes(b"FAKE AUDIO")
    held = cfg.dupes_quarantine_dir / "2026-12-06" / "Artist" / "t.m4a"
    held.parent.mkdir(parents=True)
    held.symlink_to(master)

    conn = open_db(cfg.db_path)
    try:
        upsert_archive(conn, {"file_path": str(master), "status": "CATALOGUED", "audio_hash": "h"})
        upsert_archive(conn, {"file_path": str(held), "status": "DUPE_REVIEW", "audio_hash": "h"})
        conn.commit()

        summary = scan_and_rebuild(conn, cfg, compute_hashes=False)
        rebuilt = [r[0] for r in conn.execute("SELECT file_path FROM archive_rebuilt")]
        missing = missing_from_rebuild(conn)
    finally:
        conn.close()

    assert summary["scanned"] == 2, "the held link and its master are two entries"
    assert sorted(rebuilt) == sorted([str(master), str(held)])
    assert missing == [], "a row was reported as dropped"
