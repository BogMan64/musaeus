#!/usr/bin/env python3
"""
MUSAEUS — Rebuild the archive table from disk + embedded file tags.

The real replacement for `rebuild-db`, which was disabled 2026-08-21 after
being confirmed unable to work: it replayed the events table, but that table
is a human-readable audit trail and is lossy by design (hashes stored
truncated to 16 chars plus an ellipsis; album/genre/year/track/duration/codec
never recorded at all). See musaeus/rebuild.py for the full evidence.

This module inverts the question. Instead of asking "what happened?", it asks
"what is actually on disk right now?" -- which is answerable, because MUSAEUS
deliberately writes its work back into the files themselves. That principle
("store as much as possible on the m4a so future runs don't redo it", Grey,
2026-08-20) was built for resumability, and it is exactly what makes real
recovery possible.

What is recovered, and from where:

  filesystem   file_path, filename, ext, size_bytes, last_modified
  file tags    artist, albumartist, album, title, genre, year, track
  file tags    bpm, musical_key, energy, danceability   (written by BPMStage)
  file tags    lufs, rg_gain                            (decoded from Forge's
                                                          R128_TRACK_GAIN, the
                                                          same read its own
                                                          tag-shortcut uses)
  ffprobe      duration, bitrate, sample_rate, channels, codec
  recomputed   audio_hash, full_hash
  location     status, finalized_at, canonicalized_at

What is NOT recovered, and must be re-derived by re-running the relevant
stage rather than guessed at here:

  mb_artist_id / mb_artist_name / mb_release_id / mb_enriched_at  -> MBEnrich
  car_export_path / noise_profile                                 -> Curator
  bitrot_checked_at / bitrot_ok                                   -> BitRot
  lufs_tp / rg_peak       (Forge's R128 atom carries gain only, not true peak)
  exact original date_added / rg_tagged_at / bpm_analyzed_at timestamps

Safety: this NEVER deletes. It writes into a fresh table and leaves the
existing archive untouched unless --replace is passed, and even then only
after the rebuild has completed successfully and the old table has been
renamed aside rather than dropped. That is the opposite of the old
rebuild-db, whose fatal flaw was issuing DELETE FROM archive *first* and
discovering it could not repopulate afterwards.
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import AUDIO_EXTENSIONS, MusicConfig
from .db import ALBUM_BEFORE_THE_CHECK
from .hasher import audio_hash_safe, file_hash
from .identity_tags import read_identity
from .stages.bpm import read_existing_tags as _read_bpm_tags
from .stages.forge import read_existing_rg_tags as _read_rg_tags
from .stages.scholar import _extract_meta, _probe

logger = logging.getLogger(__name__)

_ARCHIVE = "archive"

_COMMIT_EVERY = 50

# Directory names under ALAC-Library that carry a status other than the
# ordinary "this is live library content" meaning.
_STATUS_BY_DIR = {
    # Names still present in historical paths and manifests. The live hold is
    # matched through config before this table (see _status_for); these stay
    # so an old tree still rebuilds with the right status.
    "DUPES_MOVED": "DUPE_REVIEW",
    "TRIBUTE_REMOVED": "TRIBUTE_REVIEW",
    "DUPES_MOVED_FOR_REVIEW": "DUPE_REVIEW",
    "TRIBUTE_REMOVED_FOR_REVIEW": "TRIBUTE_REVIEW",
}


def _read_all_tags(path: Path, known_duration: float | str | None = None) -> dict[str, Any]:
    """Read every tag-derived field MUSAEUS knows how to recover.

    Reuses the exact readers the pipeline stages use, rather than a second
    implementation -- duplicated tag handling is what let the article bug
    regress three times (scope doc §5).
    """
    out: dict[str, Any] = {}

    try:
        from mutagen import File as MutagenFile  # type: ignore[import-untyped]

        mf = MutagenFile(str(path), easy=True)
        if mf is not None and mf.tags:

            def _t(*keys: str) -> str:
                for k in keys:
                    v = mf.tags.get(k)
                    if v:
                        return str(v[0]).strip()
                return ""

            out["albumartist"] = _t("albumartist")
    except Exception as exc:
        logger.debug("albumartist read failed for %s: %s", path, exc)

    # BPM/key/energy/danceability -- BPMStage writes these back to the file
    # specifically so they never need recomputing.
    try:
        bpm = _read_bpm_tags(path)
        if bpm:
            out["bpm"] = bpm.get("bpm")
            out["musical_key"] = bpm.get("musical_key") or None
            out["energy"] = bpm.get("energy")
            out["danceability"] = bpm.get("danceability")
    except Exception as exc:
        logger.debug("bpm tag read failed for %s: %s", path, exc)

    # Loudness -- recovered from the embedded ReplayGain/R128 tags. lufs is a
    # physical property of the audio, so it survives the round-trip; lufs_tp
    # and rg_peak do not, because Apple's R128 atom stores gain only.
    try:
        rg = _read_rg_tags(path)
        if rg:
            out["lufs"] = rg.get("lufs")
            out["rg_gain"] = rg.get("rg_gain")
            out["rg_peak"] = rg.get("rg_peak")
    except Exception as exc:
        logger.debug("rg tag read failed for %s: %s", path, exc)

    # Recording identity -- MusicBrainz and AcoustID. IdentityTagStage
    # writes these precisely so a rebuild never has to re-acquire them: an
    # MBID costs a rate-limited second and a fingerprint ~0.8 s of fpcalc,
    # so 10,000 files is hours either way. Without this read half the write
    # half was pointless for rebuild, which is the shape of a round trip
    # only half built.
    try:
        ident = read_identity(path)
        for col in ("mb_artist_id", "mb_release_id", "acousticid_recording"):
            if ident.get(col):
                out[col] = ident[col]

        # The fingerprint is trusted only when its recorded duration still
        # matches the audio. A fingerprint describes the PCM: canonicalize's
        # FLAC->ALAC is lossless so it survives, but a transcode to a lossy
        # codec changes the samples. chromaprint tolerates that well -- which
        # is a property to depend on deliberately, not by accident. A
        # mismatch means the tag outlived the audio it described.
        fp = ident.get("chromaprint")
        recorded = ident.get("chromaprint_duration")
        if fp:
            # Probe only if the duration is not already known. scan_and_rebuild
            # has already run _probe on this file before calling us, so an
            # unconditional second probe costs ~50-100ms per fingerprinted
            # file -- 10-15 minutes across a 10,000-file rebuild, against a
            # commit whose entire purpose is saving rebuild time. _probe
            # RAISES on failure rather than returning falsy, so it is guarded
            # rather than `or {}`-ed.
            actual = known_duration
            if not actual:
                # Only probe when the caller could not tell us. scan_and_rebuild
                # has already run _probe on this file, so probing again cost
                # ~50-100ms per fingerprinted file -- 10-15 minutes across a
                # 10,000-file rebuild, against a commit whose whole purpose is
                # saving rebuild time. _probe RAISES rather than returning
                # falsy, so it is guarded rather than `or {}`-ed.
                try:
                    probed = _probe(path)
                except Exception:
                    probed = {}
                actual = (probed.get("format", {}) or {}).get("duration")

            # Trust the fingerprint ONLY on positive evidence that it still
            # describes this audio.
            #
            # The earlier form said `if recorded and actual and mismatch:
            # distrust / else: trust`, which trusts whenever there is nothing
            # to compare -- a file tagged before chromaprint_duration existed
            # carries a fingerprint and no duration, so it fell straight into
            # the trusting branch. That is the same check-that-cannot-fire
            # this guard was written to remove, one step along.
            #
            # The costs are not symmetric: refusing to trust costs ~0.8s of
            # fpcalc, while wrongly trusting yields an AcoustID recording ID
            # for audio the file no longer holds.
            if not (recorded and actual):
                logger.debug(
                    "chromaprint for %s cannot be checked (recorded=%r actual=%r) -- not trusted",
                    path,
                    recorded,
                    actual,
                )
            elif abs(float(recorded) - float(actual)) > 2.0:
                logger.debug(
                    "chromaprint for %s describes %.1fs but the audio is %.1fs -- not trusted",
                    path,
                    float(recorded),
                    float(actual),
                )
            else:
                out["chromaprint"] = fp
                out["chromaprint_duration"] = float(recorded)
    except Exception as exc:
        logger.debug("identity tag read failed for %s: %s", path, exc)

    return out


def _physical(path: Path) -> Path:
    """The path with its parent directories resolved, keeping the entry name.

    A symlinked REVIEW gives one file two spellings, so the directory chain
    must be resolved. The LAST component is deliberately not followed: a
    symlink filed as a duplicate is its own directory entry with its own
    archive row, and collapsing it into its target would drop that row and
    make missing_from_rebuild() report the master as dropped (CodeRabbit,
    #368).
    """
    try:
        return path.parent.resolve() / path.name
    except (OSError, RuntimeError):
        # A link loop above the file: keep the spelling rather than drop it.
        return path


def _root(path: Path) -> Path:
    """The directory a configured root really is, link and all.

    Roots are directories, so the final component must be followed too: a
    symlinked REVIEW is the same folder as its target, and a file resolved
    through its parent no longer sits under the link's spelling (CodeRabbit,
    #368).
    """
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path


def _status_for(path: Path, alac_library: Path, cfg: MusicConfig | None = None) -> str:
    """Infer status from where the file actually sits.

    Location is the honest signal: DupeResolver physically relocates a loser
    into the dupes review queue, TributeQuarantine into the tribute one.
    Anything else under the library is live content, which by definition
    reached Finalize.

    Since 2026-09-20 those queues live OUTSIDE Libraries/, and since
    2026-12-06 the surviving one sits under QUARANTINE, so they are checked
    against the configured hold FIRST. Without that, a held file falls
    through `relative_to(alac_library)` -> ValueError and would be reported
    CATALOGUED -- a wrong answer in the dangerous direction.

    Location is compared by resolved identity: a stored spelling may go
    through a symlinked REVIEW, and a lexical compare then matches none of
    the configured roots and calls a held file live (CodeRabbit, #368).
    """
    location = _physical(path)
    if cfg is not None:
        for review_dir, status in (
            # A tree from before 2026-12-06 still on disk, until it empties.
            (cfg.legacy_dupes_review_dir, "DUPE_REVIEW"),
            # TRIBUTE_REVIEW is no longer written, but an old tree may still
            # hold rows until it empties. Rebuild must agree with promote:
            # TRIBUTE_REVIEW is a rebuilt status, so its files are scanned.
            (cfg.tribute_review_dir, "TRIBUTE_REVIEW"),
        ):
            try:
                location.relative_to(_root(review_dir))
                return status
            except ValueError:
                pass
    try:
        parts = location.relative_to(_root(alac_library)).parts
    except ValueError:
        return "CATALOGUED"
    for part in parts:
        mapped = _STATUS_BY_DIR.get(part)
        if mapped:
            return mapped
    return "CATALOGUED"


def row_for_file(
    path: Path,
    cfg: MusicConfig,
    *,
    decided: dict[str, tuple[Any, Any]] | None = None,
    compute_hashes: bool = True,
    now: str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Build the catalogue row for one file from the file itself.

    The one row builder: scan_and_rebuild() calls it for every master, and
    scripts/musaeus_recatalogue_orphans.py calls it for the files that have
    no row. A second copy would drift -- the recurring cost this codebase
    already pays for duplicated mechanisms (AGENTS.md).

    Returns the row and the read errors met on the way. A probe or hash
    failure leaves that field out and still returns a row, as a rebuild
    does; a stat failure raises.
    """
    row: dict[str, Any] = {}
    errors: list[str] = []
    st = path.stat()
    stamp = now or datetime.now(tz=timezone.utc).isoformat(timespec="seconds")
    row.update(
        file_path=str(path),
        filename=path.name,
        ext=path.suffix.lower(),
        size_bytes=st.st_size,
        last_modified=datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(
            timespec="seconds"
        ),
        status=_status_for(path, cfg.alac_archive, cfg),
        date_added=stamp,
        last_seen=stamp,
    )

    try:
        row.update(_extract_meta(_probe(path)))
    except Exception as exc:
        errors.append(f"{path.name}: probe failed: {exc}")

    row.update(_read_all_tags(path, row.get("duration")))

    if compute_hashes:
        # Hashed from the master itself. The masters are the un-baked
        # originals the stored hashes were taken from, so the PCM hash
        # matches hash_index.db. (It used to look for a "pristine twin"
        # under ALAC_Library, from when the library held the baked copies;
        # the scan walks the masters, so no twin was ever found -- review of
        # slice E, finding 11.)
        ah, err = audio_hash_safe(path)
        if ah:
            row["audio_hash"] = ah
        elif err:
            errors.append(f"{path.name}: audio_hash: {err}")
        try:
            row["full_hash"] = file_hash(path)
        except OSError as exc:
            errors.append(f"{path.name}: full_hash: {exc}")

    # Live library content necessarily passed Finalize/Canonicalize. The
    # timestamp is not recoverable, so record the file's own mtime rather
    # than inventing "now" and implying it just happened.
    if row["status"] == "CATALOGUED":
        row["finalized_at"] = row["last_modified"]
        row["canonicalized_at"] = row["last_modified"]
        # Library songs, not arrivals: the album check (album-fill) must not
        # ask MusicBrainz about the whole library after a rebuild.
        if decided and str(path) in decided:
            row["album"], row["album_verified_at"] = decided[str(path)]
        elif str(row.get("album") or "").strip():
            row["album_verified_at"] = ALBUM_BEFORE_THE_CHECK
    return row, errors


def insert_row(
    conn: sqlite3.Connection,
    table: str,
    row: dict[str, Any],
    cols: set[str] | None = None,
) -> None:
    """INSERT one built row, keeping only the columns *table* has."""
    if cols is None:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    usable = {k: v for k, v in row.items() if k in cols}
    placeholders = ", ".join("?" for _ in usable)
    conn.execute(
        f"INSERT INTO {table} ({', '.join(usable)}) VALUES ({placeholders})",
        list(usable.values()),
    )


def create_rebuild_table(conn: sqlite3.Connection, table: str) -> None:
    # Mirror archive's shape so the result is directly comparable, and so a
    # later --replace is a rename rather than a schema translation.
    #
    # NOT `CREATE TABLE ... AS SELECT`. That copies column names and types
    # and NOTHING else -- no PRIMARY KEY, no AUTOINCREMENT, no
    # UNIQUE(file_path), no NOT NULL, no DEFAULTs. promote() then renames
    # that constraint-less table over `archive`, after which every
    # upsert_archive() dies on "ON CONFLICT clause does not match any PRIMARY
    # KEY or UNIQUE constraint", rows insert with id=NULL and status=NULL,
    # and duplicate file_paths become possible. Observed on the live vault
    # 2026-08-30: ingest and sentinel both failed on their first row.
    #
    # The real DDL is taken from sqlite_master and re-pointed at the new
    # name, so the rebuild is the same table in every respect but its name.
    ddl_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='archive'"
    ).fetchone()
    if ddl_row is None or not ddl_row[0]:
        raise RuntimeError("cannot read archive's schema; refusing to rebuild")
    ddl = ddl_row[0]
    # `CREATE TABLE archive(` or `CREATE TABLE "archive"(`
    for pattern in (f'CREATE TABLE "{_ARCHIVE}"', f"CREATE TABLE {_ARCHIVE}"):
        if ddl.startswith(pattern):
            ddl = f'CREATE TABLE "{table}"' + ddl[len(pattern) :]
            break
    else:
        raise RuntimeError(f"unrecognised archive DDL, refusing to rebuild: {ddl[:60]}")

    conn.execute(f"DROP TABLE IF EXISTS {table}")
    conn.execute(ddl)


def scan_and_rebuild(
    conn: sqlite3.Connection,
    cfg: MusicConfig,
    *,
    table: str = "archive_rebuilt",
    limit: int = 0,
    compute_hashes: bool = True,
    progress_every: int = _COMMIT_EVERY,
) -> dict[str, Any]:
    """Walk the MASTERS (ALAC-Archival) and rebuild rows into *table*.

    Never touches the existing `archive` table. Returns a summary dict.

    It walked ALAC_Library, where finalize filed before 2026-09-25. Masters
    live in ALAC-Archival now and ALAC_Library holds the Lossless edition,
    so walking it would make every -18 LUFS copy a row and lose every
    master -- the retired bake's drift, all at once.
    """
    lib = cfg.alac_archive
    summary: dict[str, Any] = {
        "scanned": 0,
        "rebuilt": 0,
        "errors": [],
        "table": table,
    }

    if not lib.exists():
        summary["errors"].append(f"library not found: {lib}")
        return summary

    # Legacy holds may still be on disk while they empty. Walk them
    # explicitly, or a rebuild-from-disk silently loses their files.
    scan_roots = [lib]
    for review_dir in (
        cfg.legacy_dupes_review_dir,
        cfg.tribute_review_dir,
    ):
        try:
            review_dir.relative_to(lib)
        except ValueError:
            if review_dir.exists():
                scan_roots.append(review_dir)

    # A symlinked REVIEW gives one physical file two spellings:
    # MUSAEUS_QUARANTINE resolves its hold, the legacy accessor keeps the
    # link. Each spelling passes UNIQUE(file_path), so a plain set would
    # insert two rows for one file. Key by resolved identity, and keep the
    # spelling the live archive already stores: missing_from_rebuild()
    # compares path strings, and promote() would otherwise refuse the row
    # as dropped (CodeRabbit, #368).
    stored_spelling: dict[Path, str] = {}
    with contextlib.suppress(sqlite3.Error):
        # A live row's spelling wins over a DELETED tombstone's. When a
        # release re-arrives at the same physical entry under another
        # parent-symlink spelling, the tombstone can have the lower id;
        # keeping it would report the live row as missing on rebuild and
        # drop what only that row carries (CodeRabbit, #368).
        for stored, _status in conn.execute(
            "SELECT file_path, status FROM archive ORDER BY (status = 'DELETED'), id"
        ):
            stored_spelling.setdefault(_physical(Path(stored)), stored)
    found: dict[Path, Path] = {}
    for root in scan_roots:
        for p in root.rglob("*"):
            if not p.is_file() or p.suffix.lower() not in AUDIO_EXTENSIONS or "_history" in p.parts:
                continue
            ident = _physical(p)
            if ident not in found:
                found[ident] = Path(stored_spelling[ident]) if ident in stored_spelling else p
    files = sorted(found.values())
    if limit:
        files = files[:limit]
    summary["scanned"] = len(files)

    create_rebuild_table(conn, table)

    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    # The album check's decisions, kept: a tag still names an album the check
    # rejected until the next Act 3 rewrites it (Codex review of #229, round 4).
    decided: dict[str, tuple[Any, Any]] = {}
    with contextlib.suppress(sqlite3.Error):  # no catalogue, or one from before the check
        decided = {
            r[0]: (r[1], r[2])
            for r in conn.execute(
                "SELECT file_path, album, album_verified_at FROM archive "
                "WHERE album_verified_at IS NOT NULL AND album_verified_at <> ''"
            )
        }
    now = datetime.now(tz=timezone.utc).isoformat(timespec="seconds")

    for i, path in enumerate(files, 1):
        try:
            row, read_errors = row_for_file(
                path, cfg, decided=decided, compute_hashes=compute_hashes, now=now
            )
            summary["errors"].extend(read_errors)
            insert_row(conn, table, row, cols)
            summary["rebuilt"] += 1

        except Exception as exc:  # one bad file must not end the rebuild
            summary["errors"].append(f"{path}: {exc}")

        if i % progress_every == 0:
            conn.commit()
            logger.info("rebuild-from-disk: %d/%d", i, len(files))

    conn.commit()
    return summary


#: The statuses a rebuild gives, from where a file sits. A row with any other
#: status -- PENDING or HASHED in STAGING, QUARANTINED, GHOST, DELETED -- is
#: one the scan of the masters cannot see, and promote keeps it as it was.
REBUILT_STATUSES = ("CATALOGUED", "DUPE_REVIEW", "TRIBUTE_REVIEW")
_REBUILT_SQL = "('" + "','".join(REBUILT_STATUSES) + "')"


#: Decisions recorded only on the catalogue row -- nothing on disk holds them
#: -- carried onto the same files by promote: a person's keep in `musaeus
#: dedupe`, and a genre ruling (GenreValidate reports, never overwrites, a
#: ruled genre; without the mark MasterLaw would overwrite it; pre-merge
#: review of #160).
_DECISIONS = ("kept_by_person_at", "genre_ruled_at")


class PromoteRefused(RuntimeError):
    """The rebuild would drop rows from the live catalogue."""

    def __init__(self, missing: list[str]) -> None:
        self.missing = missing
        super().__init__(
            f"{len(missing):,} catalogued file(s) are not in the rebuild; promoting it would "
            "drop their rows"
        )


def missing_from_rebuild(conn: sqlite3.Connection, table: str = "archive_rebuilt") -> list[str]:
    """The live rows a promote would replace whose file the rebuild did not find.

    Review of slice E, finding 2: a partial rebuild (a folder or drive only
    partly there, files that failed to read) replaced the whole catalogue,
    and the rows it lacked were dropped without a word.

    A DUPE_REVIEW row is not a lost master: since 2026-12-08 its file is in
    the system trash, outside every root the scan walks, and the row is the
    only record that the copy is held there. promote() carries those rows
    over, so a promote is not refused for a duplicate the trash holds
    (CodeRabbit, #369). One whose trash was emptied has no file at all, and
    the refusal still applies: the row is a record of a copy that is gone.
    """
    rows = conn.execute(
        f"SELECT file_path, status FROM archive WHERE status IN {_REBUILT_SQL} "
        f"AND file_path NOT IN (SELECT file_path FROM {table}) ORDER BY file_path"
    ).fetchall()
    return [path for path, status in rows if status != "DUPE_REVIEW" or not Path(path).exists()]


def _backup_name(conn: sqlite3.Connection) -> str:
    stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    name, n = f"archive_pre_rebuild_{stamp}", 1
    while conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone():
        n += 1
        name = f"archive_pre_rebuild_{stamp}_{n}"
    return name


def promote(
    conn: sqlite3.Connection, *, table: str = "archive_rebuilt", accept_missing: bool = False
) -> str:
    """Swap *table* into place as `archive`, keeping the old one aside.

    The previous archive is RENAMED, never dropped. The whole reason
    rebuild-db was dangerous is that it destroyed the old data before
    knowing it could produce new data; nothing here repeats that.
    Returns the name the old table was preserved under.

    Review of slice E, findings 2-5:
      - It refuses (PromoteRefused) when live rows would be dropped because
        the rebuild lacks their file, unless *accept_missing*.
      - The rows the scan cannot see (any status outside REBUILT_STATUSES)
        come across as they were, and so does a DUPE_REVIEW row whose copy
        the trash still holds -- the scan cannot walk the trash -- and so do
        the decisions only the row records (_DECISIONS: the person's keeps,
        genre rulings): without the keeps the next Act 2 would move copies
        Grey chose to keep.
      - It is one transaction, holding the write lock from the start: a stop
        part way leaves `archive` as it was. Each step used to commit on its
        own, so a stop between the two renames left no `archive` table, and
        the next open made an empty one.
    """
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Inside the transaction: a writer that does not take the masters lock
        # cannot add a catalogued row between the check and the swap (pre-merge
        # review of #160).
        missing = missing_from_rebuild(conn, table)
        if missing and not accept_missing:
            raise PromoteRefused(missing)
        backup = _backup_name(conn)
        old_cols = [r[1] for r in conn.execute("PRAGMA table_info(archive)")]
        new_cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col in _DECISIONS:
            if col in new_cols and col in old_cols:
                conn.execute(
                    f"""
                    UPDATE {table}
                       SET {col} = (
                           SELECT a.{col} FROM archive a
                            WHERE a.file_path = {table}.file_path)
                     WHERE {col} IS NULL
                    """
                )
        shared = ", ".join(c for c in old_cols if c in new_cols and c != "id")
        # A duplicate loser lives in the system trash now, outside every
        # root the scan walks. The rebuild found no file to rebuild for it,
        # so its row comes across as it is -- but only while the copy is
        # still there. An emptied trash leaves a row with no file; carrying
        # it would keep a path that cannot be restored (CodeRabbit, #369).
        held = [
            path
            for (path,) in conn.execute(
                f"SELECT file_path FROM archive WHERE status = 'DUPE_REVIEW' "
                f"AND file_path NOT IN (SELECT file_path FROM {table})"
            )
            if Path(path).exists()
        ]
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS _trash_held (file_path TEXT PRIMARY KEY)")
        conn.execute("DELETE FROM _trash_held")
        conn.executemany(
            "INSERT OR IGNORE INTO _trash_held (file_path) VALUES (?)",
            [(path,) for path in held],
        )
        carried = conn.execute(
            f"""
            INSERT INTO {table} ({shared})
            SELECT {shared} FROM archive
             WHERE (COALESCE(status, '') NOT IN {_REBUILT_SQL}
                    OR (status = 'DUPE_REVIEW'
                        AND file_path IN (SELECT file_path FROM _trash_held)))
               AND file_path NOT IN (SELECT file_path FROM {table})
            """
        ).rowcount
        conn.execute("DROP TABLE IF EXISTS _trash_held")

        # SQLite carries a table's INDEXES along with an ALTER TABLE RENAME, so
        # `idx_archive_hash/artist/status` follow the old table to the backup
        # name and the promoted table has none. Worse, the names are then
        # TAKEN, so db.py's `CREATE INDEX IF NOT EXISTS` on the next open finds
        # them and silently no-ops -- the live archive is left permanently
        # unindexed. Observed on the vault 2026-08-30: 1 index on archive, 4 on
        # the backup.
        #
        # So capture the index DDL first, drop the indexes off the old table
        # before renaming, and recreate them on the promoted one.
        indexes = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name='archive' "
            "AND sql IS NOT NULL"
        ).fetchall()
        for name, _ in indexes:
            conn.execute(f"DROP INDEX IF EXISTS {name}")
        conn.execute(f"ALTER TABLE archive RENAME TO {backup}")
        conn.execute(f"ALTER TABLE {table} RENAME TO archive")
        for _, ddl in indexes:
            conn.execute(ddl)
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    logger.info(
        "promoted; %d row(s) the scan cannot see kept; restored %d index(es)",
        carried,
        len(indexes),
    )
    return backup
