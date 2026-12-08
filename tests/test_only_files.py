"""`--only-file`: a run limited to the rows a person named.

Grey's batch rule needs a switch that cannot quietly widen: apply to 10, then
50, then 100, and stop if anything needs repair. The three stage tests at the
bottom are the ones that matter -- they run the real stage against a small
catalogue and fail on the parent commit (`5***` ignoring the list) because
every row is still processed, not because of an ImportError.
"""

from __future__ import annotations

import os
import sqlite3
from types import SimpleNamespace

import pytest

from musaeus.only_files import (
    OnlyFileError,
    install,
    read_entries,
    resolve,
    scope_sql,
    selected,
)

# ── reading the list file ────────────────────────────────────────────────────


def test_blank_lines_and_comments_are_ignored(tmp_path):
    p = tmp_path / "batch.txt"
    p.write_text(
        "# album title case, batch 1 of 10\n"
        "\n"
        "  12407  \n"
        "\t# a note that is indented\n"
        "Rock/Rod Stewart/Never a Dull Moment/01 - Maggie May.m4a\n"
        "\n",
        encoding="utf-8",
    )
    assert read_entries(p) == [
        "12407",
        "Rock/Rod Stewart/Never a Dull Moment/01 - Maggie May.m4a",
    ]


def test_a_byte_order_mark_does_not_corrupt_the_first_entry(tmp_path):
    """Notepad writes one. It made the first id unreadable as an id."""
    p = tmp_path / "batch.txt"
    p.write_bytes(b"\xef\xbb\xbf12407\n")
    assert read_entries(p) == ["12407"]


def test_a_missing_list_is_an_error_not_an_empty_batch(tmp_path):
    with pytest.raises(OnlyFileError, match="no such list file"):
        read_entries(tmp_path / "nope.txt")


def test_a_directory_is_not_a_list(tmp_path):
    with pytest.raises(OnlyFileError, match="not a regular file"):
        read_entries(tmp_path)


# ── resolving entries to ids ────────────────────────────────────────────────


@pytest.fixture
def conn() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute(
        "CREATE TABLE archive (id INTEGER PRIMARY KEY, file_path TEXT, status TEXT, "
        "artist TEXT, title TEXT, album TEXT)"
    )
    c.executemany(
        "INSERT INTO archive (id, file_path, status) VALUES (?, ?, ?)",
        [
            (1, "/vault/ALAC-Archival/Rock/Rod Stewart/Never a Dull Moment/01.m4a", "CATALOGUED"),
            (2, "/vault/ALAC-Archival/Rock/Rod Stewart/An Old Raincoat/01.m4a", "CATALOGUED"),
            (3, "/vault/ALAC-Archival/Jazz/Bill Evans/Undercurrent/01.m4a", "REVIEW"),
            (4, "/vault/ALAC-Archival/Rock/Rod Stewart/01.m4a", "CATALOGUED"),
            # The same album under a second prefix, so a bare tail matches two.
            (5, "/backup/ALAC-Archival/Rock/Rod Stewart/An Old Raincoat/01.m4a", "CATALOGUED"),
        ],
    )
    return c


def test_an_id_resolves_to_itself(conn):
    assert resolve(conn, ["1", "2"]) == [1, 2]


def test_ids_keep_the_order_of_the_list(conn):
    assert resolve(conn, ["2", "1"]) == [2, 1]


def test_a_duplicate_is_collapsed_not_run_twice(conn):
    assert resolve(conn, ["1", "1", "2"]) == [1, 2]


def test_an_unknown_id_names_its_line(conn):
    with pytest.raises(OnlyFileError, match="line 2: no archive row has id 999"):
        resolve(conn, ["1", "999"])


def test_a_row_that_is_not_catalogued_is_refused(conn):
    """A batch rewrites masters. REVIEW is not a master, and selecting it
    silently would make the batch act on nothing while reporting success."""
    with pytest.raises(OnlyFileError, match="id 3 is REVIEW"):
        resolve(conn, ["3"])


def test_a_full_path_resolves(conn):
    assert resolve(conn, ["/vault/ALAC-Archival/Rock/Rod Stewart/Never a Dull Moment/01.m4a"]) == [
        1
    ]


def test_a_path_to_a_non_catalogued_row_is_refused_too(conn):
    """The id spelling is refused; the path spelling must not be a back door."""
    with pytest.raises(OnlyFileError, match="is REVIEW, not CATALOGUED"):
        resolve(conn, ["/vault/ALAC-Archival/Jazz/Bill Evans/Undercurrent/01.m4a"])


def test_an_unknown_path_is_an_error(conn):
    with pytest.raises(OnlyFileError, match="no archive row matches"):
        resolve(conn, ["Rock/Nobody/Nowhere/01.m4a"])


def test_a_path_suffix_resolves_so_a_person_need_not_paste_the_prefix(conn):
    assert resolve(conn, ["Rock/Rod Stewart/Never a Dull Moment/01.m4a"]) == [1]


def test_a_suffix_that_matches_two_rows_is_refused_and_shows_them(conn):
    """The same album under two prefixes; guessing would rewrite the wrong one."""
    with pytest.raises(OnlyFileError, match="matches 2 rows") as exc:
        resolve(conn, ["An Old Raincoat/01.m4a"])
    assert "2  /vault/ALAC-Archival/Rock/Rod Stewart/An Old" in str(exc.value)
    assert "5  /backup/ALAC-Archival/Rock/Rod Stewart/An Old" in str(exc.value)


def test_a_wildcard_in_a_path_is_not_a_pattern(conn):
    """`_` and `%` are legal in a filename. An unescaped LIKE would match a
    row the person did not name -- the one failure a batch file cannot have."""
    with pytest.raises(OnlyFileError, match="no archive row matches"):
        resolve(conn, ["Rock/Rod Stewart/Never_%.m4a"])


def test_an_empty_list_is_an_error(conn):
    with pytest.raises(OnlyFileError, match="names no rows"):
        resolve(conn, [])


# ── the scope the stages join against ───────────────────────────────────────


def test_an_unscoped_connection_gets_no_clause():
    assert scope_sql(sqlite3.connect(":memory:")) == ""


def test_a_scoped_connection_gets_the_join(conn):
    install(conn, [1, 2])
    assert "only_file_ids" in scope_sql(conn)


def test_an_empty_selection_removes_the_scope_instead_of_selecting_nothing(conn):
    """Zero rows installed must mean "unscoped", not "match nothing" -- a
    resumed run that selected nothing would otherwise report success."""
    install(conn, [1])
    install(conn, [])
    assert scope_sql(conn) == ""


def test_installing_twice_does_not_keep_the_first_batch(conn):
    """A resumed run must select its own rows, not the union with the last."""
    install(conn, [1, 2])
    install(conn, [2])
    assert selected(SimpleNamespace(get=lambda k, d=None: [2])) == frozenset({2})
    assert [r[0] for r in conn.execute("SELECT id FROM only_file_ids ORDER BY id")] == [2]


# ── the three stages honour the selection ───────────────────────────────────
#
# These are the regression tests. On the parent commit the stash is ignored
# and every row is processed, so the counts below are 2 instead of 1 -- a
# wrong number, not an ImportError. The temp table is created with raw SQL
# here on purpose: the test must not depend on the module it is testing.


def _scope(conn, ids):
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS only_file_ids (id INTEGER PRIMARY KEY)")
    conn.execute("DELETE FROM only_file_ids")
    conn.executemany("INSERT INTO only_file_ids (id) VALUES (?)", [(i,) for i in ids])


class _Ctx:
    """The parts of RunContext these three code paths actually use."""

    def __init__(self, conn, ids=None):
        self.conn = conn
        self._stash = {"only_file_ids": ids} if ids else {}
        self.events = []
        self.results = []

    def get(self, key, default=None):
        return self._stash.get(key, default)

    def set(self, key, value):
        self._stash[key] = value

    def log_event(self, name, **kwargs):
        self.events.append((name, kwargs))

    def record_stage(self, result):
        self.results.append(result)


@pytest.fixture
def batch_db() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute(
        "CREATE TABLE archive (id INTEGER PRIMARY KEY, file_path TEXT, status TEXT, "
        "artist TEXT, album TEXT, title TEXT, genre TEXT, year TEXT, track TEXT, "
        "mb_artist_name TEXT, audio_hash TEXT, album_verified_at TEXT)"
    )
    c.executemany(
        "INSERT INTO archive (id, file_path, status, artist, album, title) "
        "VALUES (?, ?, 'CATALOGUED', ?, ?, ?)",
        [
            (1, "/vault/a/the Band/one.m4a", "the Band", "Music From Big Pink", "The Weight"),
            (2, "/vault/a/the Chieftains/two.m4a", "the Chieftains", "The Best Of", "Carol"),
        ],
    )
    return c


def test_tagger_reads_only_the_named_row(batch_db):
    from musaeus.stages.tagger import TaggerStage

    _scope(batch_db, [1])
    pending = TaggerStage()._get_pending(_Ctx(batch_db, [1]))

    assert [r["file_path"] for r in pending] == ["/vault/a/the Band/one.m4a"]


def test_normalize_rewrites_only_the_named_row(batch_db):
    """Both rows need the article fixed; only one was named."""
    from musaeus.stages.normalize import NormalizeStage

    _scope(batch_db, [1])
    result = NormalizeStage()._normalize(_Ctx(batch_db, [1]), dry_run=True)

    assert result.files_processed == 1, "normalize processed rows the batch did not name"


def test_normalize_verification_is_scoped_to_the_batch():
    """The unselected row is still wrong, and that must not fail the batch.

    A 10-row batch cannot be asked to prove the other 7,965 rows are fixed;
    the global check would report "left work undone" about work it was not
    given, and every batch would fail. Row 1 is already a fixed point, row 2
    is not -- so the only thing that decides the answer is the scope.
    """
    from musaeus.stages.normalize import NormalizeStage

    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute(
        "CREATE TABLE archive (id INTEGER PRIMARY KEY, status TEXT, artist TEXT, "
        "title TEXT, album TEXT, file_path TEXT)"
    )
    c.executemany(
        "INSERT INTO archive (id, status, artist, title) VALUES (?, 'CATALOGUED', ?, ?)",
        [
            (1, "The Band", "The Weight"),
            (2, "the Chieftains", "Carol"),
        ],
    )
    _scope(c, [1])
    stage = NormalizeStage()
    ctx = _Ctx(c, [1])

    problems = stage.verify_effect(ctx, stage._make_result(dry_run=True))

    assert not problems, problems


def test_organize_moves_only_the_named_row(batch_db, tmp_path):
    from musaeus.stages.organize import OrganizeStage

    alac = tmp_path / "ALAC-Library"
    (alac / "x").mkdir(parents=True)
    cfg = SimpleNamespace(
        alac_library=alac,
        alac_archive=None,
        inbox=tmp_path / "INBOX",
        staging=tmp_path / "STAGING",
        meta_dir=None,
    )
    ctx = _Ctx(batch_db, [1])
    ctx.config = cfg
    _scope(batch_db, [1])

    result = OrganizeStage()._organize(ctx, dry_run=True)

    assert result.files_processed <= 1, "organize considered rows the batch did not name"


def test_the_three_batch_stages_accept_the_flag_and_nothing_else_does():
    """The switch is on normalize, tagger and organize -- the three stages a
    metadata rule runs through. A wider flag would let a batch reach a stage
    that has no row filter to honour it, and `--only-file` would then be a
    no-op that looks like a scope."""
    from musaeus.cli import _build_parser

    parser = _build_parser()
    subs = next(
        a for a in parser._actions if isinstance(a, __import__("argparse")._SubParsersAction)
    )
    holders = {name for name, sub in subs.choices.items() if "--only-file" in sub.format_help()}
    assert holders == {"normalize", "tagger", "organize"}, holders


# ── CodeRabbit on #350: two ways a batch could widen ────────────────────────


def test_a_checkpoint_from_another_batch_is_not_resumed(tmp_path, monkeypatch):
    """A checkpoint is a promise about WHICH rows were being processed.

    Batch 1 stops after saving a checkpoint. Batch 2 starts, `_load_resume`
    sees a finished NormalizeStage, skips it, and reports success without
    touching a file. The selection has to be part of the identity.
    Written as raw JSON so this test fails on the parent commit for the right
    reason -- it resumes and returns a stage list -- rather than on a
    signature it does not know.
    """
    import json

    from musaeus import cli

    resume = tmp_path / "resume_state.json"
    monkeypatch.setattr(cli, "_RESUME_FILE", resume)
    resume.write_text(
        json.dumps(
            {
                "completed": ["NormalizeStage"],
                "all_stages": ["NormalizeStage", "TaggerStage"],
                "vault": "",
                "selection": "ids:1",
            }
        ),
        encoding="utf-8",
    )

    assert cli._load_resume(["NormalizeStage", "TaggerStage"]) is None


def test_a_checkpoint_for_the_same_batch_still_resumes(tmp_path, monkeypatch):
    """The fix must not throw away a legitimate resume."""
    from musaeus import cli

    monkeypatch.setattr(cli, "_RESUME_FILE", tmp_path / "resume_state.json")
    stages = ["NormalizeStage", "TaggerStage"]
    cli._save_resume(["NormalizeStage"], stages, "", "ids:1")

    assert cli._load_resume(stages, "", "ids:1") == ["NormalizeStage"]
    assert cli._load_resume(stages, "", "ids:2") is None
    assert cli._load_resume(stages, "", "") is None


def test_the_selection_key_is_order_and_duplicate_insensitive():
    from musaeus.cli import _selection_key

    assert _selection_key(None) == ""
    assert _selection_key([]) == ""
    assert _selection_key([1, 2, 1]) == "ids:1,2"
    assert _selection_key([2, 1]) == _selection_key([1, 2])


def test_organize_preview_plans_only_the_named_row(tmp_path):
    """A preview that lists moves the run will not make is worse than none.

    CodeRabbit on #350: `plan_actions` read every catalogued row, while the
    run was scoped, so `--dry-run --only-file` over-reported. On the parent
    commit this returns 2 actions for a one-row batch.
    """
    from musaeus.stages.organize import OrganizeStage

    alac = tmp_path / "ALAC-Library"
    (alac / "loose").mkdir(parents=True)
    cfg = SimpleNamespace(
        alac_library=alac,
        alac_archive=None,
        inbox=tmp_path / "INBOX",
        staging=tmp_path / "STAGING",
        meta_dir=None,
    )
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE archive (id INTEGER PRIMARY KEY, file_path TEXT, status TEXT, "
        "artist TEXT, album TEXT, title TEXT, genre TEXT, audio_hash TEXT)"
    )
    rows = []
    for i, artist in ((1, "Toto"), (2, "Chicago")):
        p = alac / "loose" / f"{artist} - Song{i}.m4a"
        p.write_bytes(b"")
        rows.append((i, str(p), "CATALOGUED", artist, "An Album", f"Song{i}", "Rock", None))
    conn.executemany(
        "INSERT INTO archive (id, file_path, status, artist, album, title, genre, audio_hash) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )

    unscoped, _ = OrganizeStage.plan_actions(conn, cfg)
    assert len(unscoped) == 2, "the control case must still plan both moves"

    install(conn, [1])
    scoped, what = OrganizeStage.plan_actions(conn, cfg)
    assert len(scoped) == 1, f"the preview planned {len(scoped)} moves for a one-row batch"
    assert "only-file" in what or "batch" in what


def _case_blind_case(tmp_path, name):
    """A folder under old capitals holding two songs, with a row each.

    This is what a case-blind disk looks like from Python on any disk: the
    directory on disk spells "Dead or Alive" and the rule asks for "Dead Or
    Alive", which is the one state `_match_folder_capitals` renames.
    """
    root = tmp_path / name
    album = root / "Rock" / "Dead or Alive" / "Album"
    album.mkdir(parents=True)
    picked = album / "Dead or Alive - Song.m4a"
    other = album / "Dead or Alive - Other.m4a"
    picked.write_bytes(b"a")
    other.write_bytes(b"b")
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE archive (id INTEGER PRIMARY KEY, file_path TEXT, status TEXT)")
    conn.executemany(
        "INSERT INTO archive (id, file_path, status) VALUES (?, ?, ?)",
        [(1, str(picked), "CATALOGUED"), (2, str(other), "CATALOGUED")],
    )
    return root, album, conn


def test_a_scoped_run_does_not_rename_a_shared_folder(tmp_path):
    """One selected song must not drag the other thirty-nine along.

    Filing one song on a case-blind disk renames "Dead or Alive" to "Dead Or
    Alive", and every file in that folder moves with it; `_refile_folder_rows`
    then rewrites every row under it. Right for a whole-library run (CodeRabbit
    on #308: a PENDING file would be scanned in again), wrong for a batch: a
    10-row run would move rows it never named (CodeRabbit on #350).

    The row this batch did move keeps the capitals the rule asks for, and on a
    case-blind disk that spelling resolves to the same directory, so nothing is
    left at a path its row does not name.
    """
    from musaeus.stages.organize import _match_folder_capitals

    root, album, conn = _case_blind_case(tmp_path, "scoped")
    install(conn, [1])
    _match_folder_capitals(conn, root / "Rock" / "Dead Or Alive" / "Album", root)

    assert sorted(os.listdir(root / "Rock")) == ["Dead or Alive"], (
        "a scoped run renamed a folder it does not own"
    )
    paths = [r[0] for r in conn.execute("SELECT file_path FROM archive ORDER BY id")]
    assert paths == [
        str(album / "Dead or Alive - Song.m4a"),
        str(album / "Dead or Alive - Other.m4a"),
    ], f"a scoped run refiled rows it did not select: {paths}"


def test_an_unscoped_run_still_renames_the_folder_and_its_rows_follow(tmp_path):
    """The control: the fix must not disarm #308 for a whole-library run."""
    from musaeus.stages.organize import _match_folder_capitals

    root, _album, conn = _case_blind_case(tmp_path, "unscoped")
    _match_folder_capitals(conn, root / "Rock" / "Dead Or Alive" / "Album", root)

    assert sorted(os.listdir(root / "Rock")) == ["Dead Or Alive"]
    refiled = conn.execute(
        "SELECT COUNT(*) FROM archive WHERE file_path LIKE ?",
        (str(root / "Rock" / "Dead Or Alive" / "Album") + "%",),
    ).fetchone()[0]
    assert refiled == 2, "the folder moved but its rows did not follow it"


# ── CodeRabbit on 8a19c65: when the list is read, and where it points ───────


def test_the_batch_list_is_resolved_while_the_masters_lock_is_held(tmp_path, monkeypatch):
    """An id resolved before the lock can name another song by the time it runs.

    `--only-file` used to be resolved as an argument to `_run_pipeline`, so
    the read happened before the masters lock was taken. `rebuild-from-disk
    --promote` holds that same lock, and `promote()` inserts the carried rows
    WITHOUT their id (`rebuild_from_disk.py`, `c != "id"`), so a promotion in
    that gap renumbers the catalogue. An id resolved before it then names a
    different song -- a wrong-file mutation for organize, a wrong row for
    normalize or tagger (CodeRabbit on #350).

    So the read must happen inside the same lock the stages run under.
    """
    import contextlib

    from musaeus import cli
    from musaeus import masters_lock as lock_mod

    held = {"value": False}
    seen = {"calls": 0}

    @contextlib.contextmanager
    def fake_lock(*_a, **_k):
        held["value"] = True
        try:
            yield
        finally:
            held["value"] = False

    def fake_load(conn, path):
        seen["calls"] += 1
        seen["held"] = held["value"]
        return [1]

    db = tmp_path / "musaeus.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE archive (id INTEGER PRIMARY KEY, file_path TEXT, status TEXT)")
    c.execute("INSERT INTO archive VALUES (1, '/v/ALAC-Archival/Rock/A/01.m4a', 'CATALOGUED')")
    c.commit()
    c.close()

    cfg = SimpleNamespace(
        db_path=db,
        runs_root=tmp_path / "RUNS",
        ensure_dirs=lambda **_k: None,
    )
    monkeypatch.setattr(cli, "get_config", lambda: cfg)
    monkeypatch.setattr(lock_mod, "masters_lock", fake_lock)
    monkeypatch.setattr("musaeus.only_files.load", fake_load)
    monkeypatch.setattr(cli, "_run_pipeline_inner", lambda *a, **k: 0)

    batch = tmp_path / "batch.txt"
    batch.write_text("1\n", encoding="utf-8")

    assert cli._run_pipeline([], dry_run=False, stash={"only_file_path": str(batch)}) == 0
    assert seen["calls"] == 1, "the batch list was never read by the run"
    assert seen["held"] is True, (
        "the list was resolved outside the masters lock: a promotion in that gap "
        "renumbers the catalogue and the ids name other songs"
    )


def test_a_bad_list_stops_the_run_and_releases_the_lock(tmp_path, monkeypatch):
    """The read moved inside the lock, so it must not keep the lock on refusal."""
    import contextlib

    from musaeus import cli
    from musaeus import masters_lock as lock_mod

    state = {"inside": False}

    @contextlib.contextmanager
    def fake_lock(*_a, **_k):
        state["inside"] = True
        try:
            yield
        finally:
            state["inside"] = False

    db = tmp_path / "musaeus.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE archive (id INTEGER PRIMARY KEY, file_path TEXT, status TEXT)")
    c.commit()
    c.close()

    cfg = SimpleNamespace(
        db_path=db,
        runs_root=tmp_path / "RUNS",
        ensure_dirs=lambda **_k: None,
    )
    monkeypatch.setattr(cli, "get_config", lambda: cfg)
    monkeypatch.setattr(lock_mod, "masters_lock", fake_lock)
    monkeypatch.setattr(cli, "_run_pipeline_inner", lambda *a, **k: 0)

    batch = tmp_path / "batch.txt"
    batch.write_text("999\n", encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        cli._run_pipeline([], dry_run=False, stash={"only_file_path": str(batch)})

    assert exc.value.code == 2
    assert state["inside"] is False, "a refused list left the masters lock held"


def test_an_unknown_id_names_its_physical_line(tmp_path):
    """A comment or a blank line must not shift the line the error names.

    `read_entries` drops them and `resolve` then numbered what was left, so
    the id on line 4 was reported as "line 2" and sent the reader to the
    wrong place in the file (CodeRabbit on #350).
    """
    batch = tmp_path / "batch.txt"
    batch.write_text("# batch 1 of 10\n\n12407\n999\n", encoding="utf-8")

    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE archive (id INTEGER PRIMARY KEY, file_path TEXT, status TEXT)")
    c.execute("INSERT INTO archive VALUES (12407, '/v/ALAC-Archival/A/01.m4a', 'CATALOGUED')")

    from musaeus.only_files import load

    with pytest.raises(OnlyFileError) as exc:
        load(c, batch)
    assert "line 4" in str(exc.value), str(exc.value)


def test_a_direct_resolve_caller_keeps_entry_numbering(conn):
    """The control: `resolve` on a list of entries still numbers them 1, 2."""
    with pytest.raises(OnlyFileError) as exc:
        resolve(conn, ["1", "999"])
    assert "line 2" in str(exc.value), str(exc.value)


# ── CodeRabbit on 97b2d65: an empty value is not an absent option ───────────


def test_an_empty_only_file_value_is_refused_not_treated_as_absent():
    """`--only-file "$BACKUP"` with an empty variable must stop the run.

    `_only_file_request` began `if not raw: return {}`, and `{}` is how the
    function says "no scope". So an empty value -- a shell variable that was
    never set, a typo in a script -- turned a batch of 10 into a run over the
    whole catalogue: the exact failure the switch exists to prevent
    (CodeRabbit on #350, 2026-12-02).
    """
    from musaeus.cli import _build_parser, _only_file_request

    args = _build_parser().parse_args(["organize", "--only-file", ""])
    with pytest.raises(SystemExit) as exc:
        _only_file_request(args)
    assert exc.value.code == 2


def test_a_whitespace_only_only_file_value_is_refused_too():
    """A path of spaces is not a list file, and must not mean "no scope"."""
    from musaeus.cli import _build_parser, _only_file_request

    args = _build_parser().parse_args(["organize", "--only-file", "   "])
    with pytest.raises(SystemExit) as exc:
        _only_file_request(args)
    assert exc.value.code == 2


def test_an_absent_only_file_still_means_no_scope():
    """The control: leaving the option out is still a whole-catalogue run.

    If this ever starts raising, the fix went too far -- every ordinary
    `musaeus organize` would refuse to run.
    """
    from musaeus.cli import _build_parser, _only_file_request

    args = _build_parser().parse_args(["organize"])
    assert _only_file_request(args) == {}


def test_an_empty_value_stops_the_run_before_any_stage(tmp_path, monkeypatch):
    """End to end at the seam: the refusal happens before the pipeline."""
    from types import SimpleNamespace

    from musaeus import cli
    from musaeus import masters_lock as lock_mod

    ran = []
    monkeypatch.setattr(cli, "_run_pipeline_inner", lambda *a, **k: ran.append(1) or 0)
    monkeypatch.setattr(
        cli,
        "get_config",
        lambda: SimpleNamespace(
            db_path=tmp_path / "musaeus.db",
            runs_root=tmp_path / "RUNS",
            ensure_dirs=lambda **_k: None,
        ),
    )
    monkeypatch.setattr(lock_mod, "masters_lock", lambda *a, **k: _null_ctx())

    with pytest.raises(SystemExit) as exc:
        cli._run_pipeline([], dry_run=False, stash={"only_file_path": ""})
    assert exc.value.code == 2
    assert ran == [], "the pipeline ran with an empty selection"


def _null_ctx():
    import contextlib

    @contextlib.contextmanager
    def _c():
        yield

    return _c()


# ── Grey's batch rule, 2026-12-01: 10, then 50, then 100 ────────────────────
#
# `--only-file-batch` cuts the resolved list to the batch size. The
# truncation tests fail on the parent commit because the option does not
# exist there: argparse refuses it, so the run cannot be built at all. The
# two "left whole" cases are controls.


def _batch_db(tmp_path, n: int):
    """A catalogue of *n* CATALOGUED rows and a list naming every one."""
    db = tmp_path / "musaeus.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE archive (id INTEGER PRIMARY KEY, file_path TEXT, status TEXT)")
    c.executemany(
        "INSERT INTO archive (id, file_path, status) VALUES (?, ?, ?)",
        [
            (i, f"/vault/ALAC-Archival/Rock/Artist/Album/{i:03d}.m4a", "CATALOGUED")
            for i in range(1, n + 1)
        ],
    )
    c.commit()
    c.close()
    listing = tmp_path / "batch.txt"
    listing.write_text("\n".join(str(i) for i in range(1, n + 1)) + "\n", encoding="utf-8")
    return db, listing


def _resolve_batch(tmp_path, monkeypatch, n: int, batch: int | None):
    from musaeus import cli
    from musaeus.only_files import STASH_KEY

    db, listing = _batch_db(tmp_path, n)
    monkeypatch.setattr(cli, "get_config", lambda: SimpleNamespace(db_path=db))
    stash = cli._only_file_request(SimpleNamespace(only_file=str(listing), only_file_batch=batch))
    resolved = cli._resolve_only_file(stash)
    return resolved[STASH_KEY]


def test_batch_one_keeps_the_first_ten_rows(tmp_path, monkeypatch):
    assert _resolve_batch(tmp_path, monkeypatch, 25, 1) == list(range(1, 11))


@pytest.mark.parametrize("batch,size", [(2, 50), (3, 100)])
def test_batch_two_and_three_keep_fifty_and_a_hundred(tmp_path, monkeypatch, batch, size):
    assert _resolve_batch(tmp_path, monkeypatch, 130, batch) == list(range(1, size + 1))


def test_a_list_shorter_than_the_batch_is_left_whole(tmp_path, monkeypatch):
    """Batch 3 on a 3-row list is those 3 rows, not an error and not padding."""
    assert _resolve_batch(tmp_path, monkeypatch, 3, 3) == [1, 2, 3]


def test_no_batch_keeps_the_whole_list(tmp_path, monkeypatch):
    """The control: the switch still means "every row I named"."""
    assert _resolve_batch(tmp_path, monkeypatch, 25, None) == list(range(1, 26))


def test_the_batch_message_counts_the_list_before_the_cut(tmp_path, monkeypatch, capsys):
    from musaeus import cli
    from musaeus.only_files import STASH_KEY

    db, listing = _batch_db(tmp_path, 25)
    monkeypatch.setattr(cli, "get_config", lambda: SimpleNamespace(db_path=db))
    stash = cli._only_file_request(SimpleNamespace(only_file=str(listing), only_file_batch=1))
    resolved = cli._resolve_only_file(stash)
    assert len(resolved[STASH_KEY]) == 10
    assert "first 10 of 25 row(s)" in capsys.readouterr().out


def test_a_batch_without_a_list_is_refused():
    """`--only-file-batch 1` alone would run the whole catalogue while the
    operator believed a batch was running. Refuse before any stage."""
    from musaeus.cli import _build_parser, _only_file_request

    args = _build_parser().parse_args(["normalize", "--only-file-batch", "1"])
    with pytest.raises(SystemExit) as exc:
        _only_file_request(args)
    assert exc.value.code == 2


def test_only_batches_one_two_and_three_exist():
    """Grey's rule is 10, 50, 100 -- not an arbitrary number."""
    from musaeus.cli import _build_parser

    for value in (1, 2, 3):
        args = _build_parser().parse_args(["normalize", "--only-file-batch", str(value)])
        assert args.only_file_batch == value
    for value in ("4", "0", "-1", "ten"):
        with pytest.raises(SystemExit) as exc:
            _build_parser().parse_args(["normalize", "--only-file-batch", value])
        assert exc.value.code == 2


def test_the_three_batch_stages_take_the_batch_flag_and_nothing_else_does():
    import argparse

    from musaeus.cli import _build_parser

    parser = _build_parser()
    subs = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    holders = {
        name for name, sub in subs.choices.items() if "--only-file-batch" in sub.format_help()
    }
    assert holders == {"normalize", "tagger", "organize"}, holders
