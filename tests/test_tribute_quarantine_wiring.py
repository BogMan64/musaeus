"""TributeQuarantine runs inside Act 1, and proves its deletions landed.

Wired into DEFAULT_PIPELINE on 2026-09-01. It is the only stage that
REMOVES work rather than doing it, so its position is the whole point:
every stage after it -- GenreValidate's per-artist law, Act 2's dedup,
Act 3's transcode -- costs per row, and a row taken out here is cost not
paid. The 2026-09-01 INBOX arrived with 175 filename-flagged karaoke
files; transcoding those to ALAC before deciding to remove them is the
expensive order.

Since 2026-12-06 it DELETES real music on a regex match, inside Act 1,
without a human present. So it verifies three things the old mover did
not have to: the file is gone, the row is no longer library content, and
the delete list exists. The list is the only record left once the file
cannot be restored.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from musaeus.stages import DEFAULT_PIPELINE
from musaeus.stages.tribute_quarantine import TributeQuarantineStage

# ── Position in the chain ─────────────────────────────────────────────────────


def _names() -> list[str]:
    return [s.__name__ for s in DEFAULT_PIPELINE]


def test_it_is_in_the_default_pipeline() -> None:
    assert "TributeQuarantineStage" in _names()


def test_it_runs_after_the_stages_that_settle_the_artist_name() -> None:
    """It matches on artist/title/album; those two stages are what make
    those columns canonical. Matching the raw tag would be matching a name
    the run is about to change."""
    n = _names()
    assert n.index("ArtistConsolidateStage") < n.index("TributeQuarantineStage")
    assert n.index("VariousArtistsFixStage") < n.index("TributeQuarantineStage")


def test_it_runs_before_genre_law_dedup_and_transcode() -> None:
    """Everything after it is cost paid per row. Junk must not reach the
    genre law, the dedup groups, or the encoder."""
    n = _names()
    for later in ("GenreValidateStage", "CanonicalizeStage", "DupeResolverStage"):
        assert n.index("TributeQuarantineStage") < n.index(later), (
            f"{later} would run on files this stage is about to remove"
        )


def test_scholar_has_already_set_the_status_it_selects_on() -> None:
    """It queries status='CATALOGUED'. Scholar is what sets that, so the
    stage would silently match nothing if it ran first."""
    n = _names()
    assert n.index("ScholarStage") < n.index("TributeQuarantineStage")


# ── Verification ──────────────────────────────────────────────────────────────


class _Ctx:
    def __init__(self, conn, runs_root: Path, run_id="run_test", started_at=None):
        self.conn = conn
        self.run_id = run_id
        self.config = SimpleNamespace()
        self.runs_root = runs_root
        self.started_at = started_at or "2000-01-01T00:00:00+00:00"

    def get(self, _key, default=None):
        return "2026-09-01"


class _Result:
    def __init__(self, files_changed=1):
        self.files_changed = files_changed


@pytest.fixture
def conn() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE archive (file_path TEXT PRIMARY KEY, status TEXT)")
    c.execute(
        "CREATE TABLE events (id INTEGER PRIMARY KEY, run_id TEXT, stage TEXT, "
        "event_type TEXT, file_path TEXT, old_value TEXT, new_value TEXT)"
    )
    return c


def _deleted(conn, path: Path, status="DELETED", run="run_test"):
    conn.execute("INSERT INTO archive (file_path, status) VALUES (?,?)", (str(path), status))
    conn.execute(
        "INSERT INTO events (run_id, stage, event_type, file_path, old_value, new_value) "
        "VALUES (?,?,?,?,?,?)",
        (run, "tribute-quarantine", "FILE_DELETED", str(path), "CATALOGUED", status),
    )
    conn.commit()


def _scene(tmp_path: Path, *, gone=True, listed=True):
    """Build a deletion that did (or did not) happen properly."""
    runs = tmp_path / "RUNS"
    logs = runs / "LOGS"
    logs.mkdir(parents=True)
    source = tmp_path / "lib" / "Karaoke Channel - Your Song.m4a"
    source.parent.mkdir(parents=True)
    if not gone:
        source.write_bytes(b"x")
    if listed:
        # The list is named for the run; another run's list must not count.
        # A header-only list is not a record of what went -- it needs a data row.
        (logs / "junk_deleted_20260901T000000Z_run_test.csv").write_text(
            "source,artist,title,album,reason,wanted\n"
            "lib/Karaoke Channel - Your Song.m4a,Karaoke Channel,The,Your Song,,artist_pattern:karaoke,\n",
            encoding="utf-8",
        )
    return runs, source


def test_a_deletion_that_landed_verifies(conn, tmp_path: Path) -> None:
    runs, source = _scene(tmp_path)
    _deleted(conn, source)
    assert TributeQuarantineStage().verify_effect(_Ctx(conn, runs), _Result()) == []


def test_a_file_logged_deleted_but_still_on_disk_is_reported(conn, tmp_path: Path) -> None:
    runs, source = _scene(tmp_path, gone=False)
    _deleted(conn, source)
    problems = TributeQuarantineStage().verify_effect(_Ctx(conn, runs), _Result())
    assert any("still on disk" in p for p in problems)


def test_a_row_left_catalogued_is_reported(conn, tmp_path: Path) -> None:
    """The DB would still count a deleted file as library content."""
    runs, source = _scene(tmp_path)
    _deleted(conn, source, status="CATALOGUED")
    problems = TributeQuarantineStage().verify_effect(_Ctx(conn, runs), _Result())
    assert any("no DELETED row" in p for p in problems)


def test_a_deleted_file_with_no_row_is_reported(conn, tmp_path: Path) -> None:
    """A GHOST row -- or no row at all -- loses the record of what went."""
    runs, source = _scene(tmp_path)
    conn.execute(
        "INSERT INTO events (run_id, stage, event_type, file_path, old_value, new_value) "
        "VALUES (?,?,?,?,?,?)",
        ("run_test", "tribute-quarantine", "FILE_DELETED", str(source), "CATALOGUED", "DELETED"),
    )
    conn.commit()
    problems = TributeQuarantineStage().verify_effect(_Ctx(conn, runs), _Result())
    assert any("no DELETED row" in p for p in problems)


def test_a_deleted_file_with_a_ghost_row_is_reported(conn, tmp_path: Path) -> None:
    runs, source = _scene(tmp_path)
    _deleted(conn, source, status="GHOST")
    problems = TributeQuarantineStage().verify_effect(_Ctx(conn, runs), _Result())
    assert any("no DELETED row" in p for p in problems)


def test_a_missing_delete_list_is_reported(conn, tmp_path: Path) -> None:
    """The file is gone, the row updated, the count was right -- and there
    is no record of what went."""
    runs, source = _scene(tmp_path, listed=False)
    _deleted(conn, source)
    problems = TributeQuarantineStage().verify_effect(_Ctx(conn, runs), _Result())
    assert any("no delete list" in p for p in problems)


def test_another_runs_list_in_the_same_window_does_not_count(conn, tmp_path: Path) -> None:
    """A list from a different run, written at the same moment, is not this
    run's record (CodeRabbit, #368)."""
    runs, source = _scene(tmp_path, listed=False)
    other = runs / "LOGS" / "junk_deleted_20260901T000000Z_other_run.csv"
    other.write_text("source,artist,title,album,reason,wanted\n", encoding="utf-8")
    _deleted(conn, source)
    problems = TributeQuarantineStage().verify_effect(_Ctx(conn, runs), _Result())
    assert any("no delete list" in p for p in problems)


def test_changes_claimed_with_no_events_is_a_problem_not_a_pass(conn, tmp_path: Path) -> None:
    runs, _ = _scene(tmp_path)
    problems = TributeQuarantineStage().verify_effect(_Ctx(conn, runs), _Result(files_changed=7))
    assert problems and "no FILE_DELETED" in problems[0]
