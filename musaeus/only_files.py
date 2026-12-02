"""A run limited to the rows a person named in a file.

Why this exists
---------------
Grey's batch rule (2026-12-01): a rule that rewrites metadata is applied to
10 rows, then 50, then 100, and each size must finish with nothing to repair
before the next size starts. That needs a switch, not an edit of the stage.

The switch is a text file, one archive id or one path per line::

    # 2026-12-02 -- album title case, batch 1 of 10
    12407
    97684
    Rock/Rod Stewart/Never a Dull Moment/01 - Maggie May.m4a

Blank lines and `#` comments are ignored, so the file can explain itself.

Ids are the durable handle. `archive.id` survives a move and a rename, while
`file_path` is rewritten by organize on every run -- a batch file written in
terms of paths goes stale the moment the first batch moves a file. Paths are
accepted because they are what a person has in front of them, and are
resolved to ids once, before any stage runs.

Why it fails loudly
-------------------
Every ambiguity is an error, never a guess:

- an id that is not in the catalogue,
- an id whose row is not CATALOGUED (REVIEW, QUARANTINE, ghost),
- a path that matches nothing,
- a path that matches more than one row,
- a list with nothing in it.

A scoped run that silently selected zero rows would report "0 changed" and
look like success, which is the exact failure mode this project keeps paying
for. `_run_pipeline_inner` installs the selection before the first stage, so
a bad list stops the run before a file is touched.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from pathlib import Path
from typing import Any

#: Where the resolved ids live in a RunContext's stash.
STASH_KEY = "only_file_ids"
#: Where the list's own path lives, for the run log.
PATH_KEY = "only_file_path"

#: A temp table holding this run's selection. A join against it scales past
#: SQLITE_MAX_VARIABLE_NUMBER, which a 900-parameter IN (...) would not.
_TABLE = "only_file_ids"
SCOPE_SQL = f" AND id IN (SELECT id FROM {_TABLE})"


class OnlyFileError(ValueError):
    """The list cannot be honoured as written. Nothing has been touched."""


def _read_numbered(path: Path) -> list[tuple[int, str]]:
    """The meaningful lines of a list file, each with its physical line number.

    The comment and blank lines are still skipped, but the number kept is the
    one a person sees in an editor. Numbering the filtered list instead made
    an id on line 4 report as "line 2" (CodeRabbit on #350).
    """
    if not path.exists():
        raise OnlyFileError(f"no such list file: {path}")
    if not path.is_file():
        raise OnlyFileError(f"not a regular file: {path}")
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise OnlyFileError(f"cannot read {path}: {exc}") from exc
    entries = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        entries.append((lineno, line))
    return entries


def read_entries(path: Path) -> list[str]:
    """The meaningful lines of a list file, in order, stripped.

    Not a dedupe: `resolve` collapses duplicates after it has checked each
    entry, so a repeated path still gets its own error if it is wrong.
    """
    return [entry for _, entry in _read_numbered(path)]


def _like_pattern(path: str) -> str:
    """`%/<path>` with LIKE's own wildcards escaped.

    `_` and `%` are legal in a filename and are wildcards to LIKE, so an
    unescaped pattern would match a path the person did not name.
    """
    escaped = path.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%/{escaped}"


def _resolve_path(conn: sqlite3.Connection, entry: str, lineno: int) -> tuple[int, str]:
    wanted = entry.rstrip("/")
    rows = conn.execute(
        "SELECT id, file_path, status FROM archive "
        "WHERE file_path = ? OR file_path LIKE ? ESCAPE '\\'",
        (wanted, _like_pattern(wanted)),
    ).fetchall()
    # LIKE is a prefilter; the suffix test is what decides. `substr` on the
    # tail keeps the comparison case-sensitive and separator-exact, which
    # LIKE's default is not.
    hits = [
        r
        for r in rows
        if r[1] == wanted or r[1].endswith("/" + wanted) or r[1] == str(Path(wanted))
    ]
    if not hits:
        raise OnlyFileError(
            f"line {lineno}: no archive row matches {entry!r} "
            "(neither an id nor a path in the catalogue)"
        )
    ids = {r[0] for r in hits}
    if len(ids) > 1:
        shown = "\n".join(f"    {r[0]}  {r[1]}" for r in sorted(hits, key=lambda r: r[0])[:5])
        raise OnlyFileError(
            f"line {lineno}: {entry!r} matches {len(ids)} rows; name one by id instead:\n{shown}"
        )
    return hits[0][0], hits[0][2]


def _require_catalogued(status: str, lineno: int, entry: str) -> None:
    """Both spellings of a row get the same test, or the path is a back door."""
    if status != "CATALOGUED":
        raise OnlyFileError(
            f"line {lineno}: {entry} is {status}, not CATALOGUED; "
            "a batch only rewrites catalogued rows"
        )


def resolve(conn: sqlite3.Connection, entries: Iterable[str]) -> list[int]:
    """Turn a list's entries into archive ids, in file order, deduped.

    Raises OnlyFileError on anything it cannot resolve exactly. A number in
    an error is the entry's position in *entries* (1, 2, ...), which is what a
    caller passing a plain list can see; `load` passes the file's physical
    line numbers instead.
    """
    return _resolve(conn, list(enumerate(entries, start=1)))


def _resolve(conn: sqlite3.Connection, numbered: Iterable[tuple[int, str]]) -> list[int]:
    resolved: list[int] = []
    seen: set[int] = set()
    for lineno, entry in numbered:
        if entry.isdigit():
            row = conn.execute(
                "SELECT id, status FROM archive WHERE id = ?", (int(entry),)
            ).fetchone()
            if row is None:
                raise OnlyFileError(f"line {lineno}: no archive row has id {entry}")
            archive_id, status = row[0], row[1]
            _require_catalogued(status, lineno, f"id {entry}")
        else:
            archive_id, status = _resolve_path(conn, entry, lineno)
            _require_catalogued(status, lineno, entry)
        if archive_id not in seen:
            seen.add(archive_id)
            resolved.append(archive_id)
    if not resolved:
        raise OnlyFileError("the list names no rows")
    return resolved


def load(conn: sqlite3.Connection, path: Path) -> list[int]:
    """Read and resolve a list file. The only entry point a caller needs.

    Errors name the physical line, because that is the file the person reads.
    """
    return _resolve(conn, _read_numbered(path))


def install(conn: sqlite3.Connection, ids: Iterable[int]) -> None:
    """Put this run's selection where the stages' SQL can join against it.

    Called once, before the first stage. Idempotent, so a test or a resumed
    run can call it again without stacking duplicates. An empty selection
    removes the table: "no selection" is a fact about the connection, so a
    stage cannot mistake an empty batch for the whole library.
    """
    ids = list(ids)
    if not ids:
        conn.execute(f"DROP TABLE IF EXISTS {_TABLE}")
        return
    conn.execute(f"CREATE TEMP TABLE IF NOT EXISTS {_TABLE} (id INTEGER PRIMARY KEY)")
    conn.execute(f"DELETE FROM {_TABLE}")
    conn.executemany(f"INSERT OR IGNORE INTO {_TABLE} (id) VALUES (?)", [(i,) for i in ids])


def selected(ctx: Any) -> frozenset[int] | None:
    """The run's selection, or None when the run is not scoped."""
    ids = ctx.get(STASH_KEY)
    if not ids:
        return None
    return frozenset(ids)


def scope_sql(target: Any) -> str:
    """The SQL fragment that limits a query, or "" for an unscoped run.

    *target* is a RunContext or a bare connection. The connection is the one
    source of truth: a run-scoped connection has the temp table, everything
    else does not. That is what lets `--dry-run` report a 2-row batch as 2
    rows -- the planner installs the same table on its read-only connection
    (planner.py), so the preview and the run cannot disagree about the scope.

    It begins with ` AND `, so it appends to an existing WHERE clause.
    """
    conn = getattr(target, "conn", target)
    try:
        held = conn.execute(
            f"SELECT 1 FROM sqlite_temp_master WHERE type='table' AND name='{_TABLE}'"
        ).fetchone()
        if not held:
            return ""
        if not conn.execute(f"SELECT 1 FROM {_TABLE} LIMIT 1").fetchone():
            return ""
    except sqlite3.Error:
        # Not a connection that can hold a temp table (a closed or odd one).
        # Unscoped is the safe answer: it changes nothing about what is read,
        # and the cli refuses a list it cannot resolve long before here.
        return ""
    return SCOPE_SQL
