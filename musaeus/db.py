#!/usr/bin/env python3
"""
MUSAEUS — Database
Single shared SQLite connection with WAL mode.
Event log is the source of truth — the archive table is derived from it.
Rebuilding the DB from scratch is always possible.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

# ── Schema ────────────────────────────────────────────────────────────────────

_SCHEMA = """
-- Immutable event log: every mutation appended, never updated.
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT NOT NULL,
    ts          TEXT DEFAULT (datetime('now')),
    event_type  TEXT NOT NULL,
    file_path   TEXT,
    old_value   TEXT,
    new_value   TEXT,
    stage       TEXT,
    note        TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_run   ON events(run_id);
CREATE INDEX IF NOT EXISTS idx_events_path  ON events(file_path);
CREATE INDEX IF NOT EXISTS idx_events_type  ON events(event_type);

-- Archive: materialized view of the current state of every known file.
-- Rebuild with: musaeus rebuild-db
CREATE TABLE IF NOT EXISTS archive (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path       TEXT UNIQUE NOT NULL,
    audio_hash      TEXT,           -- content-addressed: audio stream only
    full_hash       TEXT,           -- SHA-256 of whole file (for change detection)
    filename        TEXT,
    ext             TEXT,
    size_bytes      INTEGER,
    artist          TEXT,
    album           TEXT,
    title           TEXT,
    genre           TEXT,
    year            TEXT,
    track           INTEGER,
    duration        REAL,
    bitrate         INTEGER,
    sample_rate     INTEGER,
    channels        INTEGER,
    codec           TEXT,
    status          TEXT DEFAULT 'PENDING',
    date_added      TEXT DEFAULT (datetime('now')),
    last_seen       TEXT DEFAULT (datetime('now')),
    last_modified   TEXT,
    lufs            REAL,           -- integrated loudness (EBU R128)
    lufs_tp         REAL,           -- true peak dBTP
    rg_gain         REAL,           -- ReplayGain track gain dB
    rg_peak         REAL,           -- ReplayGain track peak (linear)
    rg_tagged_at    TEXT,           -- ISO timestamp of last RG tag write
    car_export_path TEXT,           -- path in the car-export library
    noise_profile   TEXT            -- noise variant used in car export
);
CREATE INDEX IF NOT EXISTS idx_archive_hash     ON archive(audio_hash);
CREATE INDEX IF NOT EXISTS idx_archive_artist   ON archive(artist);
CREATE INDEX IF NOT EXISTS idx_archive_status   ON archive(status);

-- Duplicates: staged duplicate pairs for review/resolution.
CREATE TABLE IF NOT EXISTS duplicates (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id        TEXT NOT NULL,
    file_path       TEXT NOT NULL,
    duplicate_type  TEXT,           -- EXACT, NEAR, CROSS_FORMAT, LIKELY_ALT_VERSION
    confidence      REAL,
    status          TEXT DEFAULT 'pending',  -- pending | keep | archive | review
    run_id          TEXT,
    staged_at       TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_dupes_group  ON duplicates(group_id);
CREATE INDEX IF NOT EXISTS idx_dupes_path   ON duplicates(file_path);

-- Validation issues logged by the Bouncer stage.
--
-- The uniqueness key deliberately EXCLUDES run_id. With run_id in the key,
-- "the same problem on the same file" was a new row on every single run --
-- the table reached 343,938 rows and was pruned to 15,604 on 2026-08-24,
-- then regrew by 30-50k per run because the key had not changed. The prune
-- was treating the symptom.
--
-- One row per (file_path, issue), with run_id and checked_at holding the
-- MOST RECENT sighting. That is also the more useful question: "what is
-- wrong with this file now", not "how many times have we noticed".
CREATE TABLE IF NOT EXISTS validation_issues (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path   TEXT NOT NULL,
    issue       TEXT NOT NULL,
    severity    TEXT DEFAULT 'warning',
    run_id      TEXT,
    checked_at  TEXT DEFAULT (datetime('now')),
    UNIQUE(file_path, issue)
);

-- Health warnings a person marked accepted, with a reason. Keyed by
-- (audio_hash, issue), not by file_path: the ruling is about the audio and
-- must follow the file through a move or rename. Only warnings may be
-- accepted; errors stay active (musaeus/accepted_warnings.py).
CREATE TABLE IF NOT EXISTS accepted_warnings (
    audio_hash  TEXT NOT NULL,
    issue       TEXT NOT NULL,
    reason      TEXT NOT NULL,
    file_path   TEXT,               -- where it was when accepted (context only)
    accepted_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (audio_hash, issue),
    CHECK (length(trim(audio_hash)) > 0),
    CHECK (length(trim(issue)) > 0),
    CHECK (length(trim(reason)) > 0)
);

-- Metadata cache: raw ffprobe results, always rebuildable.
CREATE TABLE IF NOT EXISTS metadata_cache (
    file_path       TEXT PRIMARY KEY,
    title           TEXT,
    artist          TEXT,
    album           TEXT,
    genre           TEXT,
    year            TEXT,
    track           INTEGER,
    duration        REAL,
    bitrate         INTEGER,        -- always stored as INTEGER
    sample_rate     INTEGER,
    channels        INTEGER,
    codec           TEXT,
    raw_json        TEXT,
    scanned_at      TEXT DEFAULT (datetime('now'))
);

-- Bit-rot baseline for ALAC_Archive content (musaeus/stages/bitrot.py).
-- Deliberately keyed by path, not archive.id -- ALAC_Archive is itself
-- deliberately not DB-row-tracked (build_alac_library.py's own docstring:
-- avoiding a second path column that could drift out of sync with real
-- filesystem state), so this table follows the same philosophy rather
-- than fighting it. Established once via `musaeus bitrot --rebaseline`
-- (a deliberate, explicit action -- never automatic, since silently
-- re-baselining on every run would absorb real corruption into the "new
-- normal" instead of catching it), then verified against on every
-- `musaeus bitrot` run afterward.
CREATE TABLE IF NOT EXISTS archive_tier_hashes (
    path          TEXT PRIMARY KEY,
    sha256        TEXT NOT NULL,
    size_bytes    INTEGER,
    baselined_at  TEXT DEFAULT (datetime('now'))
);
"""


# ── Live migrations ───────────────────────────────────────────────────────────

#: album_verified_at of an album already in the catalogue when the arrival
#: check came (album-fill): never checked, never cleared by it.
ALBUM_BEFORE_THE_CHECK = "before the arrival check (2026-10-23)"

# Each entry: (table, column_name, column_def)
# Applied in order every time open_db() is called — idempotent.
_MIGRATIONS: list[tuple[str, str, str]] = [
    # The PCM identity of the baselined file. bitrot keys on `path`, but a
    # path is not an identity -- organize, canonicalize, finalize and the
    # LUFS bake all move files, and every move silently orphaned a baseline
    # row. Verified 2026-09-08: all 1,385 baselined paths were gone and all
    # 15,816 files on disk read as "new", so the check reported nothing
    # while comparing nothing. audio_hash survives both a move and a
    # re-tag, so it is what lets verify tell those apart from rot.
    ("archive_tier_hashes", "audio_hash", "TEXT"),
    # What a duplicates row was ABOUT, recorded when the group is found.
    # The row names a file by path, and a path is not an identity: files are
    # renamed between detection and resolution (organize runs at the end of
    # every default run), and the resolver used to move whatever sat at the
    # stored path -- a different, unique recording, more than once (bug 1:
    # ABC "Poison Arrow", Eddie Rabbitt; 17 songs restored 2026-09-24).
    # dupe_resolver refuses to move a member whose file no longer matches.
    ("duplicates", "audio_hash", "TEXT"),
    # Added 2026-10-09 for choices saved for Act 2; unused since they are
    # carried out at once (kept: columns are not dropped).
    ("duplicates", "archive_id", "INTEGER"),
    # When a person kept this copy in `musaeus dedupe`. On the catalogue row,
    # whose id survives organize and finalize refiling the file, so the keep
    # follows the file; the resolver never moves a copy so marked (Grey,
    # 2026-10-09: choices are carried out at once, not saved by path).
    ("archive", "kept_by_person_at", "TEXT"),
    # Each copy's title in a person's decision, as it was then (Grey, 2026-10-25),
    # written only by a person's decision (a sheet or the console): the resolver
    # reads from it which VERSION the person rejected, and the rejected copy's own
    # row goes when review is cleared (Codex review of #239, round 5). Older sheet
    # decisions are filled once, from that copy: at the decision's path or where
    # it was moved for review, and with its audio.
    ("duplicates", "title", "TEXT"),
    # When a person's decision was carried out. A console decision marks the rows
    # Act 2 staged when it found the set, so staged_at is not the decision's time
    # (CodeRabbit, review of #279). Empty for older decisions.
    ("duplicates", "decided_at", "TEXT"),
    # An album a song ARRIVED with, checked with MusicBrainz by album-fill
    # (Grey, 2026-10-23). Added here, when the catalogue is opened and before
    # any intake, so the albums already there can be told from arrivals: they
    # are stamped ALBUM_BEFORE_THE_CHECK and never checked (Codex review of #229).
    ("archive", "album_verified_at", "TEXT"),
    # The song a recording performs, by MusicBrainz work (Grey, 2026-10-31/11-01:
    # "B list items move copies to review"), its first credited artist, and
    # whether MusicBrainz marks the recording live. Written by mb-work; here so
    # the resolver can read mb_live on a catalogue that stage has never seen.
    ("archive", "mb_work_ids", "TEXT"),
    ("archive", "mb_work_artist", "TEXT"),
    ("archive", "mb_live", "INTEGER"),
    ("archive", "mb_work_checked_at", "TEXT"),
    # 1 when `audio_hash` is the audio the file ARRIVED with, not the audio it
    # holds now. Canonicalize keeps the arrival hash over a downmix or a lossy
    # transcode on purpose -- the purge script and dedupe use it to recognise
    # the same file arriving again -- but every later question ("is this audio
    # still in the library?") then read a fact about a file that may be false
    # (audit 2026-12-01, M2). The mark lets Audit and doctor say so instead of
    # reporting the row as describing its file. Lossless conversions do not
    # change the PCM, so they do not set it.
    ("archive", "audio_hash_is_arrival", "INTEGER"),
    ("archive", "lufs", "REAL"),
    ("archive", "lufs_tp", "REAL"),
    ("archive", "rg_gain", "REAL"),
    ("archive", "rg_peak", "REAL"),
    ("archive", "rg_tagged_at", "TEXT"),
    ("archive", "car_export_path", "TEXT"),
    ("archive", "noise_profile", "TEXT"),
    # Act 3 — Canonicalize + Finalize (ALAC-Library). Nullable timestamp
    # columns, same pattern as rg_tagged_at: NULL means "not done yet",
    # set means "done", stages skip already-done rows unless --force.
    ("archive", "canonicalized_at", "TEXT"),
    # What Canonicalize actually did to this file:
    #   PASSTHROUGH  — already ALAC-in-.m4a (or already AAC-in-.m4a for a
    #                  sub-lossless source), no re-encode needed
    #   CONVERTED    — lossless source (flac/wav/aiff) re-containered to
    #                  ALAC-in-.m4a, no lossy re-encode
    #   TRANSCODED   — sub-lossless source (mp3/ogg/etc) re-encoded to
    #                  256k AAC-in-.m4a; a real lossy-to-lossy transcode,
    #                  also logged to TuneMyMusic.csv
    ("archive", "canon_action", "TEXT"),
    ("archive", "finalized_at", "TEXT"),
    # Corrupt's decode (deep_scan owns the writes). Part of the schema since
    # Finalize refuses an arrival that has not decoded clean (Grey's code
    # review, 2026-10-11, finding 2): a column added only when Corrupt first
    # ran was absent wherever it never had.
    ("archive", "decode_checked_at", "TEXT"),
    ("archive", "decode_ok", "INTEGER"),
    ("archive", "decode_errors", "INTEGER"),
    # Phase 2A — ALAC-Library LUFS bake (scripts/alac_library/build_alac_library.py,
    # standalone, not a pipeline stage). Same nullable-timestamp resumability
    # pattern as canonicalized_at/finalized_at. lufs_baked_target records what
    # target was actually baked to (-18.0 today), self-documenting without
    # needing to re-derive it from the script's source.
    ("archive", "lufs_baked_at", "TEXT"),
    ("archive", "lufs_baked_target", "REAL"),
    # BPM tagging (musaeus/stages/bpm.py, standalone -- not wired into
    # DEFAULT_PIPELINE, same precedent as GhostStage/PermissionsStage).
    # Same nullable-timestamp resumability pattern as the others above.
    # bpm/musical_key/energy/danceability all come from one Essentia
    # analysis pass over the same decoded audio -- ported together from
    # orpheus_audio_analyzer.py since computing just one would still pay
    # the full decode+analysis cost of the others. "key" avoided as a
    # column name (reserved-word-adjacent); "musical_key" to be
    # unambiguous.
    ("archive", "bpm", "REAL"),
    ("archive", "musical_key", "TEXT"),
    ("archive", "energy", "REAL"),
    ("archive", "danceability", "REAL"),
    ("archive", "bpm_analyzed_at", "TEXT"),
    # Bit-rot check (musaeus/stages/bitrot.py). First design (2026-08-19,
    # same night): compared against archive.full_hash. Superseded within
    # the same session once live-vault testing showed full_hash goes
    # stale for any file that passes through Canonicalize/Forge/Tagger --
    # all of which legitimately rewrite bytes AFTER Sentinel computes
    # full_hash, which is nearly every finalized file, not just baked
    # ones. full_hash is fine for what it was actually built for
    # (Sentinel's own retag-vs-audio-change detection); it was never
    # meant to survive the rest of the pipeline. bitrot_checked_at/
    # bitrot_ok are dead columns from that superseded design -- left in
    # place (SQLite ALTER TABLE can't cheaply drop columns) but unused;
    # see archive_tier_hashes below for the real mechanism.
    ("archive", "bitrot_checked_at", "TEXT"),
    ("archive", "bitrot_ok", "INTEGER"),
    # AcoustID fingerprinting (musaeus/stages/acousticid.py). These five
    # were MISSING ENTIRELY -- absent from _SCHEMA and from this list --
    # while the stage has always UPDATEd all five of them. Verified
    # against a real open_db() database: the UPDATE raises "no such
    # column: chromaprint" on the first file, so the stage cannot reach
    # even its second statement. That is why `musaeus acousticid` has
    # never produced a row (MUSAEUS_TODO §8 records it as "never run";
    # as written it could not have run). Same nullable pattern as every
    # other addition here: NULL means not analysed yet.
    ("archive", "chromaprint", "TEXT"),
    ("archive", "chromaprint_duration", "REAL"),
    ("archive", "acousticid_recording", "TEXT"),
    ("archive", "acousticid_score", "REAL"),
    ("archive", "acousticid_checked_at", "TEXT"),
    # MusicBrainz enrichment (musaeus/stages/mb_enrich.py). Same nullable
    # timestamp pattern as every other long-running stage above.
    #
    # It was the one stage without one, selecting on `mb_artist_id IS NULL`
    # instead. That skips a track MusicBrainz FOUND, but a track it did not
    # find keeps mb_artist_id NULL for ever and is re-queried on every
    # single run -- at a rate-limited second each, plus 503 backoffs. "Not
    # yet looked up" and "looked up, not found" were indistinguishable in
    # the row, so the second was retried indefinitely.
    #
    # Set whether or not a match was found: it records that the lookup
    # HAPPENED, which is the thing that must not be repeated.
    ("archive", "mb_enriched_at", "TEXT"),
]


def _validation_issues_key_includes_run_id(conn: sqlite3.Connection) -> bool:
    """True while the old UNIQUE(file_path, issue, run_id) key is in place."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='validation_issues'"
    ).fetchone()
    if row is None or not row[0]:
        return False
    sql = " ".join(row[0].split()).lower()
    return "unique(file_path, issue, run_id)" in sql


@contextmanager
def _schema_change(conn: sqlite3.Connection) -> Iterator[None]:
    """One transaction for a schema change, holding the write lock from its
    start (BEGIN IMMEDIATE). Review of slice E, findings 9 and 10: each step
    used to commit on its own, so a change cut short was left half done, and
    two processes opening the database at once could both see a column missing
    and both add it -- the second open failed on "duplicate column name".
    Inside a transaction already open, it joins that one."""
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _rebuild_validation_issues(conn: sqlite3.Connection) -> int:
    """Drop run_id from the uniqueness key, collapsing the duplicates it bred.

    SQLite cannot alter a UNIQUE constraint in place, so the table is rebuilt.
    Duplicates collapse to the MOST RECENT sighting of each (file_path, issue)
    -- `MAX(id)` rather than MIN, because the useful row is the current state
    of the file, not the first time anyone noticed.

    All in one transaction: a stop part way leaves the old table as it was
    (review of slice E, finding 9). It used to run through executescript,
    which commits each statement on its own.

    Returns the number of rows removed, so a caller can report it rather than
    discovering the table silently changed size.
    """
    with _schema_change(conn):
        before = conn.execute("SELECT COUNT(*) FROM validation_issues").fetchone()[0]
        conn.execute(
            """
            CREATE TABLE validation_issues__new (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                file_path   TEXT NOT NULL,
                issue       TEXT NOT NULL,
                severity    TEXT DEFAULT 'warning',
                run_id      TEXT,
                checked_at  TEXT DEFAULT (datetime('now')),
                UNIQUE(file_path, issue)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO validation_issues__new (file_path, issue, severity, run_id, checked_at)
            SELECT v.file_path, v.issue, v.severity, v.run_id, v.checked_at
              FROM validation_issues v
              JOIN (
                    SELECT MAX(id) AS keep_id
                      FROM validation_issues
                     GROUP BY file_path, issue
                   ) latest ON latest.keep_id = v.id
            """
        )
        conn.execute("DROP TABLE validation_issues")
        conn.execute("ALTER TABLE validation_issues__new RENAME TO validation_issues")
        after = conn.execute("SELECT COUNT(*) FROM validation_issues").fetchone()[0]
    return int(before) - int(after)


def _finish_rekey_cut_short(conn: sqlite3.Connection) -> None:
    """Put right a re-key the old code left half done.

    It committed each statement on its own, so a stop part way could leave
    validation_issues__new behind, and every later open failed on creating it
    again (review of slice E, finding 9). While the old table is still there,
    the copy is thrown away and made again. Once the old table was dropped,
    open_db has since created an empty one and the copy is the history: it
    goes back in, behind anything seen since.
    """
    if not _table_exists(conn, "validation_issues__new"):
        return
    if not _validation_issues_key_includes_run_id(conn):
        conn.execute(
            """
            INSERT OR IGNORE INTO validation_issues
                   (file_path, issue, severity, run_id, checked_at)
            SELECT file_path, issue, severity, run_id, checked_at
              FROM validation_issues__new
            """
        )
    conn.execute("DROP TABLE validation_issues__new")


def ensure_columns(
    conn: sqlite3.Connection,
    specs: Iterable[tuple[str, str]],
    table: str = "archive",
) -> int:
    """Add columns the caller owns, if they are not there yet.

    Returns the number added, so a caller can log a migration rather than
    performing one silently.

    WHY THIS EXISTS. Nine modules had written this same eight-line function
    -- integrity, mb_enrich, transcode, original_year, identity_tag,
    acousticid, auditor, albumart and deep_scan -- each reading
    PRAGMA table_info, diffing a set, and ALTERing in a loop. Not one of
    them was wrong. That is the point: it is a shape small enough that
    writing it again is easier than finding it, which is exactly how three
    bracket regexes, five duration-tolerance constants and seven duration
    readers accumulated in this codebase in the same way.

    WHAT IT DELIBERATELY DOES NOT DO. It does not decide WHICH columns a
    stage needs. Each stage still declares its own, next to the code that
    reads them, because that ownership is real -- acousticid's columns mean
    nothing to albumart. Only the mechanism is shared. Same split as
    brackets.py (share the alphabet, not the judgement) and duration.py
    (share the reading, not the choice).

    Distinct from _MIGRATIONS, which carries the columns the core schema
    owns and applies them at open_db. A stage's own columns are added when
    the stage first runs, so a vault that never runs AcousticID never grows
    its five columns.
    """
    missing = [(col, decl) for col, decl in specs if col not in _columns(conn, table)]
    if not missing:
        return 0
    added = 0
    with _schema_change(conn):
        existing = _columns(conn, table)  # again, under the lock: another may have added it
        for col, decl in missing:
            if col not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
                added += 1
    if added and conn.in_transaction:
        conn.commit()  # a caller's transaction, joined: committed as before
    return added


def _migrations_due(conn: sqlite3.Connection) -> bool:
    return (
        any(col not in _columns(conn, table) for table, col, _ in _MIGRATIONS)
        or _validation_issues_key_includes_run_id(conn)
        or _table_exists(conn, "validation_issues__new")
    )


def _apply_migrations(conn: sqlite3.Connection) -> None:
    """Add new columns to existing tables when the schema evolves.

    Looked at first without a lock, so an open with nothing to do (nearly every
    one) takes no write lock. Otherwise everything is done in one transaction
    holding the write lock, and looked at again inside it: two processes
    opening an older database at once no longer both add a column (review of
    slice E, finding 10), and a stop part way leaves the database as it was.
    """
    if not _migrations_due(conn):
        return
    with _schema_change(conn):
        for table, col, coltype in _MIGRATIONS:
            if col not in _columns(conn, table):
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {coltype}")
                if (table, col) == ("archive", "album_verified_at"):
                    conn.execute(
                        "UPDATE archive SET album_verified_at=? "
                        "WHERE album IS NOT NULL AND TRIM(album)<>''",
                        (ALBUM_BEFORE_THE_CHECK,),
                    )
                if (table, col) == ("duplicates", "title"):
                    conn.execute(
                        "UPDATE duplicates SET title = (SELECT a.title FROM archive a "
                        "WHERE a.audio_hash = duplicates.audio_hash AND (a.file_path = "
                        "duplicates.file_path OR a.file_path IN (SELECT new_value FROM events "
                        "WHERE event_type = 'DUPE_MOVED_FOR_REVIEW' "
                        "AND old_value = duplicates.file_path)) LIMIT 1) "
                        "WHERE duplicate_type = 'PERSON' AND audio_hash <> ''"
                    )

        # A constraint change, not a column addition -- the loop above cannot
        # express it. Idempotent: once the key is rebuilt this is a no-op.
        _finish_rekey_cut_short(conn)
        if _validation_issues_key_includes_run_id(conn):
            removed = _rebuild_validation_issues(conn)
            logger.info(
                "[db] validation_issues re-keyed on (file_path, issue); "
                "%d duplicate row(s) collapsed",
                removed,
            )


# ── Connection factory ────────────────────────────────────────────────────────


def open_db(db_path: Path) -> sqlite3.Connection:
    """
    Open (or create) the Musaeus SQLite DB.
    - WAL mode for crash safety + concurrent reads
    - Row factory for dict-style access
    - Schema applied on first open
    - Live column migrations applied on every open (idempotent)
    Returns an open connection. Caller is responsible for closing.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    # Apply PRAGMAs via individual execute() calls BEFORE executescript() so
    # that busy_timeout is active when DDL tries to acquire the write lock.
    # executescript() bypasses the normal busy-timeout machinery and also
    # issues an implicit COMMIT, so PRAGMAs inside the script body are too late.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    # 10s was not enough once two heavy writers existed. A Car build died
    # outright on "database is locked" 2026-08-31 because an acousticid
    # drain held it, losing the bookkeeping for hours of finished encoding.
    # An encode or a pipeline stage holds the write lock for as long as its
    # current row takes; waiting is nearly always right, and failing after
    # ten seconds nearly always wrong. Overridable for tests and for tools
    # that genuinely want to fail fast.
    _busy_ms = int(os.environ.get("MUSAEUS_BUSY_TIMEOUT_MS", "300000"))
    conn.execute(f"PRAGMA busy_timeout={_busy_ms}")
    conn.executescript(_SCHEMA)
    conn.commit()
    _apply_migrations(conn)
    return conn


# ── Event log helpers ─────────────────────────────────────────────────────────


def log_event(
    conn: sqlite3.Connection,
    run_id: str,
    event_type: str,
    file_path: str | None = None,
    old_value: str | None = None,
    new_value: str | None = None,
    stage: str | None = None,
    note: str | None = None,
) -> None:
    """Append one event to the immutable event log."""
    conn.execute(
        """
        INSERT INTO events (run_id, event_type, file_path, old_value, new_value, stage, note)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (run_id, event_type, file_path, old_value, new_value, stage, note),
    )


def get_file_history(conn: sqlite3.Connection, file_path: str) -> list[sqlite3.Row]:
    """Return all events for a given file path, oldest first."""
    return conn.execute(
        "SELECT * FROM events WHERE file_path = ? ORDER BY id",
        (file_path,),
    ).fetchall()


# ── Archive helpers ───────────────────────────────────────────────────────────


def add_duplicate_member(
    conn: sqlite3.Connection,
    group_id: str,
    file_path: str,
    duplicate_type: str,
    run_id: str,
    confidence: float = 1.0,
) -> None:
    """Put *file_path* in *group_id* as a member still to be resolved.

    One row per (group, file). duplicates has no UNIQUE key, so the
    `INSERT OR IGNORE` the stages used never ignored anything: an EXACT group
    is named after its recording, and each new copy of a recording added the
    first file to the old group again beside its earlier row (117 doubled
    pairs live; review of slice B, finding 7). A file already in the group
    now has that row opened again -- status pending, this run, the file's
    current hash -- exactly what the second row used to say, without the
    stale first one.
    """
    reopened = conn.execute(
        """
        UPDATE duplicates
           SET status = 'pending', duplicate_type = ?, confidence = ?, run_id = ?,
               audio_hash = (SELECT audio_hash FROM archive WHERE file_path = ?)
         WHERE group_id = ? AND file_path = ?
        """,
        (duplicate_type, confidence, run_id, file_path, group_id, file_path),
    ).rowcount
    if not reopened:
        conn.execute(
            """
            INSERT INTO duplicates
                (group_id, file_path, duplicate_type, confidence, run_id, audio_hash)
            VALUES (?, ?, ?, ?, ?, (SELECT audio_hash FROM archive WHERE file_path = ?))
            """,
            (group_id, file_path, duplicate_type, confidence, run_id, file_path),
        )


def upsert_archive(conn: sqlite3.Connection, row: dict) -> None:
    """
    Insert or update an archive row.

    On INSERT (new row), every field below gets a value (None where the
    caller didn't supply one — that's a normal NULL for a brand-new row).

    On UPDATE (existing row, i.e. ON CONFLICT), only fields the caller
    ACTUALLY PASSED IN `row` are overwritten. This matters because
    several callers intentionally update a narrow subset of columns —
    e.g. sentinel.py's audio_hash/status pass, or scholar.py's metadata
    pass which never mentions filename/ext at all. Before this fix, the
    UPDATE clause unconditionally set every field to `row.get(f)`, which
    is None for anything the caller omitted — so, concretely, every
    Scholar run was silently nulling out filename and ext that Ingest
    had correctly set moments earlier. Only including a field in the
    UPDATE when `f in row` fixes that without changing INSERT behaviour
    (a fresh row still gets every column, defaulting to None/NULL).
    """
    fields = [
        "file_path",
        "audio_hash",
        "full_hash",
        "filename",
        "ext",
        "size_bytes",
        "artist",
        "album",
        "title",
        "genre",
        "year",
        "track",
        "duration",
        "bitrate",
        "sample_rate",
        "channels",
        "codec",
        "status",
        "last_seen",
        "last_modified",
    ]
    placeholders = ", ".join("?" for _ in fields)
    updates = ", ".join(f"{f}=excluded.{f}" for f in fields if f != "file_path" and f in row)
    if not updates:
        # Nothing but file_path was supplied (or ON CONFLICT would be a
        # true no-op) — DO NOTHING avoids an invalid empty SET clause.
        conflict_clause = "ON CONFLICT(file_path) DO NOTHING"
    else:
        conflict_clause = f"ON CONFLICT(file_path) DO UPDATE SET {updates}"
    conn.execute(
        f"""
        INSERT INTO archive ({", ".join(fields)}) VALUES ({placeholders})
        {conflict_clause}
        """,
        [row.get(f) for f in fields],
    )


def get_archive_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM archive").fetchone()[0])


def get_archive_by_status(conn: sqlite3.Connection, status: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM archive WHERE status = ? ORDER BY artist, album, title",
        (status,),
    ).fetchall()


# ── Persistent hash index (survives a musaeus.db wipe) ───────────────────────
#
# musaeus.db is transient per-batch working state, wiped after every
# completed batch (see config.alac_library / db_history_dir). Cross-batch
# duplicate detection against already-finalized ALAC-Library content has
# no DB rows to query once that wipe happens, so it needs its own tiny,
# separate, persistent SQLite file living under ALAC-Library itself:
# config.hash_index_path. This is intentionally a different schema/file
# from the main vault DB -- it is never wiped and only ever grows.

_HASH_INDEX_SCHEMA = """
CREATE TABLE IF NOT EXISTS finalized_hashes (
    audio_hash   TEXT NOT NULL,
    file_path    TEXT NOT NULL,   -- final ALAC-Library path at time of finalize
    finalized_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (audio_hash, file_path)
);
CREATE INDEX IF NOT EXISTS idx_finalized_hash ON finalized_hashes(audio_hash);
"""


def open_hash_index(path: Path) -> sqlite3.Connection:
    """Open (or create) the persistent cross-batch audio-hash index."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.executescript(_HASH_INDEX_SCHEMA)
    conn.commit()
    return conn


def record_finalized_hash(conn: sqlite3.Connection, audio_hash: str, file_path: str) -> None:
    """Record that *file_path* (audio_hash) now exists in ALAC-Library."""
    conn.execute(
        "INSERT OR IGNORE INTO finalized_hashes (audio_hash, file_path) VALUES (?, ?)",
        (audio_hash, file_path),
    )


DENIED_HASHES_SCHEMA = """
CREATE TABLE IF NOT EXISTS denied_hashes (
    audio_hash   TEXT PRIMARY KEY,
    reason       TEXT NOT NULL,
    source_path  TEXT,              -- what it was called when removed
    denied_at    TEXT DEFAULT (datetime('now'))
);
"""


FINGERPRINTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS fingerprints (
    audio_hash           TEXT PRIMARY KEY,
    chromaprint          TEXT,
    chromaprint_duration REAL,
    acousticid_recording TEXT,
    acousticid_score     REAL,
    checked_at           TEXT DEFAULT (datetime('now'))
);
"""


def ensure_fingerprints(conn: sqlite3.Connection) -> None:
    """Create the fingerprint ledger if it isn't there yet.

    In hash_index.db, beside the deny list, for the same reason and after
    the same lesson.

    A fingerprint pass over the library costs about 0.8 s per file. The
    2026-08-30 run spent 21 hours and reached 7,545 of 10,656 files before
    it was stopped for holding the write lock. Every one of those results
    was written to `archive`, and `archive` was later rebuilt: measured
    2026-09-16, acousticid_recording, acousticid_score and
    acousticid_checked_at are non-null on ZERO rows. Twenty-one hours of
    work, gone, with nothing to show it had ever happened.

    Keyed on audio_hash rather than file_path because that is what a
    fingerprint is a property OF. The audio does not change when the
    catalogue is rebuilt, when the artist is re-filed, when the article
    moves, or when an album folder is re-cased -- all of which happened to
    this library in a single day.
    """
    conn.executescript(FINGERPRINTS_SCHEMA)
    conn.commit()


def remember_fingerprint(
    conn: sqlite3.Connection,
    audio_hash: str,
    chromaprint: str | None,
    chromaprint_duration: float | None,
    recording: str | None,
    score: float | None,
    checked_at: str | None,
) -> None:
    """Record a fingerprint so a rebuild never has to pay for it again.

    The local fingerprint and the AcousticID answer have different truth
    conditions -- the first is computed here and true regardless of the
    network, the second asserts that AcousticID replied -- so a row may
    carry a chromaprint with no recording, and a later run can fill the
    recording in without recomputing the fingerprint. COALESCE keeps
    whichever half is already known.
    """
    conn.execute(
        """
        INSERT INTO fingerprints
            (audio_hash, chromaprint, chromaprint_duration,
             acousticid_recording, acousticid_score, checked_at)
        VALUES (?,?,?,?,?,?)
        ON CONFLICT(audio_hash) DO UPDATE SET
            chromaprint          = COALESCE(excluded.chromaprint, chromaprint),
            chromaprint_duration = COALESCE(excluded.chromaprint_duration,
                                            chromaprint_duration),
            acousticid_recording = COALESCE(excluded.acousticid_recording,
                                            acousticid_recording),
            acousticid_score     = COALESCE(excluded.acousticid_score,
                                            acousticid_score),
            checked_at           = COALESCE(excluded.checked_at, checked_at)
        """,
        (audio_hash, chromaprint, chromaprint_duration, recording, score, checked_at),
    )


def lookup_fingerprint(conn: sqlite3.Connection, audio_hash: str) -> sqlite3.Row | None:
    """The stored fingerprint for this audio, or None."""
    conn.row_factory = sqlite3.Row
    row: sqlite3.Row | None = conn.execute(
        "SELECT * FROM fingerprints WHERE audio_hash = ?", (audio_hash,)
    ).fetchone()
    return row


def ensure_deny_list(conn: sqlite3.Connection) -> None:
    """Create the deny-list table if it isn't there yet.

    Lives in hash_index.db rather than the vault DB deliberately: like the
    finalized-hash ledger, it has to survive a DB reset. A deny-list that
    is wiped whenever musaeus.db is rebuilt would let every purged track
    back in on the next ingest, which is the exact failure it exists to
    prevent.
    """
    conn.executescript(DENIED_HASHES_SCHEMA)
    conn.commit()


#: Rows already set aside: in review, quarantined, held as a tribute, recorded
#: as gone, or deleted. None is in the batch or the library, so none may be
#: flagged as a duplicate of it, and none may be picked to keep in its place.
#: One list, because each place that kept its own copy missed a status the
#: others knew (cloud review of #37, 2026-09-25: DELETED).
SET_ASIDE_STATUSES: tuple[str, ...] = (
    "DUPE_REVIEW",
    "QUARANTINED",
    "TRIBUTE_REVIEW",
    "GHOST",
    "DELETED",
)


#: Deny-list reasons that record an OBSERVATION, not an owner decision. The
#: 2026-08-24 bulk backfill wrote 82 entries from "ledger rows with no live
#: file" in one second; 67 were not removals at all. They stay listed because
#: the observation is true, but DenyListStage reports them and lets the audio
#: through. A real removal must replace such an entry with a binding reason,
#: or the audio it just deleted would be let back in (CodeRabbit, #368).
ADVISORY_REASONS: tuple[str, ...] = (
    "absent from the library at the 2026-08-24 backfill; cause unrecorded",
)


def deny_hash(
    conn: sqlite3.Connection,
    audio_hash: str,
    reason: str,
    source_path: str | None = None,
    *,
    replace_advisory: bool = False,
) -> None:
    """Record that this audio must not be re-ingested.

    `INSERT OR IGNORE` leaves an existing entry alone, which is what callers
    that only add a note want. `replace_advisory=True` is for a real
    deletion: an advisory entry for the same audio is promoted to the binding
    reason, because the junk stage has now seen the last copy go and the
    audio must not pass DenyList. Any existing binding entry keeps its own,
    earlier reason.
    """
    if replace_advisory:
        marks = ",".join("?" * len(ADVISORY_REASONS))
        conn.execute(
            "INSERT INTO denied_hashes (audio_hash, reason, source_path) VALUES (?,?,?) "
            "ON CONFLICT(audio_hash) DO UPDATE SET "
            "reason = excluded.reason, source_path = excluded.source_path "
            # DenyList trims before classifying, so promotion must trim too:
            # an advisory reason with padding is enforced as advisory and
            # would otherwise survive a real deletion (CodeRabbit, #368).
            f"WHERE trim(denied_hashes.reason) IN ({marks})",
            (audio_hash, reason, source_path, *ADVISORY_REASONS),
        )
        return
    conn.execute(
        "INSERT OR IGNORE INTO denied_hashes (audio_hash, reason, source_path) VALUES (?,?,?)",
        (audio_hash, reason, source_path),
    )


def undeny_hash(conn: sqlite3.Connection, audio_hash: str) -> dict[str, object] | None:
    """Lift a deny-list entry, returning what it said -- or None if there was none.

    For when a ruling is reversed and a denied track is kept after all. A
    kept track whose audio stays denied is refused on the next normal
    rebuild, and doctor reports it as removed audio still held.

    The ledger keeps no history of its own, so the lifted entry is RETURNED:
    the caller must record it (scripts/undeny_hashes.py writes it into the
    event log). A lift that records nothing erases the reason the audio was
    denied in the first place.

    Returns a plain dict and leaves conn.row_factory alone, so it behaves the
    same on a connection from open_hash_index (sqlite3.Row) and on a plain
    sqlite3.connect() one -- a helper should not change the row type of a
    connection it was handed.
    """
    cur = conn.execute("SELECT * FROM denied_hashes WHERE audio_hash = ?", (audio_hash,))
    found = cur.fetchone()
    if found is None:
        return None
    lifted = dict(zip([d[0] for d in cur.description], found, strict=True))
    conn.execute("DELETE FROM denied_hashes WHERE audio_hash = ?", (audio_hash,))
    return lifted


def lookup_denied_hash(conn: sqlite3.Connection, audio_hash: str) -> sqlite3.Row | None:
    """Return the deny-list entry for *audio_hash*, or None.

    Keyed on the PCM audio hash, so it survives re-tagging and container
    rewriting -- the same property that makes audio_hash the stable
    identity everywhere else. It does NOT catch a different rip or a
    different master of the same song: those are different audio and will
    hash differently. This is a "do not re-add THIS recording" list, not a
    "never acquire this song" list, and the difference matters when
    explaining why something got through.
    """
    conn.row_factory = sqlite3.Row
    row: sqlite3.Row | None = conn.execute(
        "SELECT * FROM denied_hashes WHERE audio_hash = ?", (audio_hash,)
    ).fetchone()
    return row


def lookup_finalized_hash(conn: sqlite3.Connection, audio_hash: str) -> list[sqlite3.Row]:
    """Return every ALAC-Library file_path already recorded for *audio_hash*."""
    return conn.execute(
        "SELECT file_path, finalized_at FROM finalized_hashes WHERE audio_hash = ?",
        (audio_hash,),
    ).fetchall()


def snapshot_db_before_wipe(db_path: Path, history_dir: Path) -> Path | None:
    """
    Copy db_path to a timestamped file under history_dir before a reset
    wipes it -- documented as intended behavior (config.db_history_dir's
    own docstring) since 2026-08-17, but neither reset code path
    (cli.py's _cmd_reset, console.py's _reset_menu hard reset) actually
    called it. Returns None (no-op) if db_path doesn't exist yet -- a
    fresh install with nothing to snapshot.

    Uses sqlite3's backup API rather than a plain file copy: this
    project's connections run in WAL mode (PRAGMA journal_mode=WAL), so
    recent commits can still be sitting in a `-wal` sidecar file rather
    than the main .db file -- a raw copy of just the main file could
    silently miss them. backup() produces a correct, consistent
    point-in-time snapshot regardless of WAL state, no manual checkpoint
    step needed.
    """
    if not db_path.exists():
        return None

    history_dir.mkdir(parents=True, exist_ok=True)
    # Microsecond resolution: two resets seconds apart are unlikely, but
    # two calls within the same test/script run are not, and a collision
    # would silently overwrite an earlier snapshot rather than error.
    timestamp = datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    snapshot_path = history_dir / f"musaeus_pre_reset_{timestamp}Z.db"

    source = sqlite3.connect(str(db_path))
    try:
        dest = sqlite3.connect(str(snapshot_path))
        try:
            source.backup(dest)
        finally:
            dest.close()
    finally:
        source.close()

    return snapshot_path


# ── Persistent MusicBrainz lookup cache ──────────────────────────────────────
#
# Separate file, same reasoning as the hash index: musaeus.db is wiped
# between batches, so a cache living there re-asks MusicBrainz about the
# same artists every run. Negative answers are cached too -- "MB does not
# know this artist" is as expensive to learn as a hit, and re-learning it
# each batch costs the same rate-limited second.

_MB_CACHE_SCHEMA = """
CREATE TABLE IF NOT EXISTS mb_artist (
    artist_key TEXT PRIMARY KEY,
    mbid       TEXT,
    mb_name    TEXT,
    found      INTEGER NOT NULL,
    looked_up  TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS mb_release (
    artist_mbid TEXT NOT NULL,
    album_key   TEXT NOT NULL,
    release_mbid TEXT,
    found       INTEGER NOT NULL,
    looked_up   TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (artist_mbid, album_key)
);
"""


def open_mb_cache(path: Path) -> sqlite3.Connection:
    """Open (or create) the persistent MusicBrainz lookup cache."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.executescript(_MB_CACHE_SCHEMA)
    conn.commit()
    return conn


def mb_cache_get_artist(conn: sqlite3.Connection, artist_key: str):
    """Return (mbid, name) for a hit, None for a cached miss, and raises
    KeyError when the artist has never been looked up.

    Three outcomes, not two. Collapsing "cached miss" into "unknown" would
    make every negative answer cost a rate-limited request on every batch,
    which is most of what this cache exists to avoid.
    """
    row = conn.execute(
        "SELECT mbid, mb_name, found FROM mb_artist WHERE artist_key = ?", (artist_key,)
    ).fetchone()
    if row is None:
        raise KeyError(artist_key)
    return (row["mbid"], row["mb_name"]) if row["found"] else None


def mb_cache_put_artist(conn: sqlite3.Connection, artist_key: str, match) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO mb_artist (artist_key, mbid, mb_name, found) VALUES (?,?,?,?)",
        (artist_key, match[0] if match else None, match[1] if match else None, 1 if match else 0),
    )
    conn.commit()


def mb_cache_get_release(conn: sqlite3.Connection, artist_mbid: str, album_key: str):
    row = conn.execute(
        "SELECT release_mbid, found FROM mb_release WHERE artist_mbid = ? AND album_key = ?",
        (artist_mbid, album_key),
    ).fetchone()
    if row is None:
        raise KeyError((artist_mbid, album_key))
    return row["release_mbid"] if row["found"] else None


def mb_cache_put_release(conn: sqlite3.Connection, artist_mbid: str, album_key: str, mbid) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO mb_release (artist_mbid, album_key, release_mbid, found) "
        "VALUES (?,?,?,?)",
        (artist_mbid, album_key, mbid, 1 if mbid else 0),
    )
    conn.commit()


#: A validation row is live when its file is still in the catalogue, and stale
#: when the path has left it (moved, deleted, purged). One definition, because
#: the health report, `musaeus report`, `musaeus status` and the cleanup script
#: all ask this question, and five hand-written copies of it had begun to
#: drift (2026-12-10 review).
LIVE_ISSUES = "validation_issues v JOIN archive a ON a.file_path = v.file_path"
STALE_ISSUES = "validation_issues v LEFT JOIN archive a ON a.file_path = v.file_path"

#: Live warnings a person accepted: one accepted_warnings row for this audio
#: hash and issue, and the row is a warning (errors can never be accepted).
#: Both fragments carry no WHERE, so a caller can add its own filter or
#: ORDER BY without colliding with one already there.
ACCEPTED_ISSUES = (
    "validation_issues v JOIN archive a ON a.file_path = v.file_path "
    "JOIN accepted_warnings w ON w.audio_hash = a.audio_hash "
    "AND w.issue = v.issue AND v.severity = 'warning'"
)
#: Live issues that are not accepted warnings: every error, and every warning
#: with no accepted_warnings row for its audio hash and issue.
ACTIVE_ISSUES = (
    "validation_issues v JOIN archive a ON a.file_path = v.file_path "
    "AND NOT EXISTS ("
    "SELECT 1 FROM accepted_warnings w "
    "WHERE w.audio_hash = a.audio_hash AND w.issue = v.issue "
    "AND v.severity = 'warning')"
)

#: Tables that name a master by its absolute path. A move must update them, or
#: the row names a place the file is not. OrganizeStage, the consolidate script
#: and the tribute-removal script all walk this one list (AGENTS.md, on copies
#: of one mechanism).
PATH_COLUMNS = (
    ("archive_tier_hashes", "path"),
    ("duplicates", "file_path"),
    ("validation_issues", "file_path"),
    ("metadata_cache", "file_path"),
)


# ── validation issues follow their file ──────────────────────────────────────
# validation_issues is keyed by file_path. Until 2026-12-08 only organize kept
# that key true, and 92,389 of 99,413 rows ended up naming files that had moved
# or gone -- every one of the reports' 12,860 "errors" among them. A stage that
# rewrites archive.file_path calls the first helper; one that deletes an
# archive row calls the second. See docs/HEALTH_ISSUES.md.


def repath_validation_issues(conn: sqlite3.Connection, old_path, new_path) -> int:
    """Carry a file's validation rows to its new path; return rows moved.

    The moved file's rows win: a row already at the destination for one of
    the same issues describes whatever was there before, so REPLACE drops it.
    The table is UNIQUE(file_path, issue), so a plain UPDATE would raise on
    that collision and fail the move just made on disk.
    """
    old, new = str(old_path), str(new_path)
    if old == new:
        return 0
    return conn.execute(
        "UPDATE OR REPLACE validation_issues SET file_path = ? WHERE file_path = ?", (new, old)
    ).rowcount


def drop_validation_issues(conn: sqlite3.Connection, path) -> int:
    """Remove the validation rows for a file whose archive row is going away."""
    return conn.execute("DELETE FROM validation_issues WHERE file_path = ?", (str(path),)).rowcount


#: Codes no longer emitted by any stage. `health` stopped reporting
#: MISSING_TRACK when Grey ruled track numbers out (2026-11-27); rows it had
#: already written stayed behind, and 6,581 were still being counted on
#: 2026-12-08 because removing a check never removed its rows. This is the one
#: list: the stage purges it, the report labels it, the cleanup counts it.
RETIRED_ISSUE_CODES = ("MISSING_TRACK",)


def purge_retired_issues(conn: sqlite3.Connection) -> int:
    """Delete rows written by checks that no longer exist; return the count."""
    marks = ",".join("?" for _ in RETIRED_ISSUE_CODES)
    return conn.execute(
        f"DELETE FROM validation_issues WHERE issue IN ({marks})",
        RETIRED_ISSUE_CODES,
    ).rowcount
