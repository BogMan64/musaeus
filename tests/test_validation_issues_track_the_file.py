"""validation_issues is keyed by file_path, so it has to follow the file.

The 2026-12-08 audit: 92,389 of 99,413 rows named paths that had left the
catalogue, and every one of the report's 12,860 "errors" was among them.
Only organize rewrote the key; finalize and hold-expiry did not. These tests
hold the two helpers that close that, and the summary that must never again
present a dead path as a current problem.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from musaeus.db import drop_validation_issues, open_db, repath_validation_issues
from musaeus.health_report import collect, render


def _add_issue(conn, path: str, issue: str, severity: str = "warning") -> None:
    conn.execute(
        "INSERT INTO validation_issues (file_path, issue, severity) VALUES (?,?,?)",
        (path, issue, severity),
    )


def _add_archive(conn, path: str, **over: object) -> None:
    cols = {"file_path": path, **over}
    conn.execute(
        f"INSERT INTO archive ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
        tuple(cols.values()),
    )


def test_a_move_carries_the_issue_to_the_new_path(tmp_path) -> None:
    conn = open_db(tmp_path / "musaeus.db")
    _add_issue(conn, "/vault/INBOX/a.m4a", "MISSING_ALBUM")

    moved = repath_validation_issues(conn, "/vault/INBOX/a.m4a", "/vault/Lib/a.m4a")

    assert moved == 1
    assert [r[0] for r in conn.execute("SELECT file_path FROM validation_issues")] == [
        "/vault/Lib/a.m4a"
    ]


def test_a_move_onto_an_issue_the_target_already_has_keeps_the_moved_row(tmp_path) -> None:
    """UNIQUE(file_path, issue): the moved file's row is the current one.

    A row already at the destination describes whatever was there before; a
    stale twin of the destination once overrode the moved file's own error.
    """
    conn = open_db(tmp_path / "musaeus.db")
    _add_issue(conn, "/vault/old/a.m4a", "MISSING_ALBUM", "error")
    _add_issue(conn, "/vault/new/a.m4a", "MISSING_ALBUM", "warning")

    repath_validation_issues(conn, "/vault/old/a.m4a", "/vault/new/a.m4a")

    rows = conn.execute("SELECT file_path, issue, severity FROM validation_issues").fetchall()
    assert [tuple(r) for r in rows] == [("/vault/new/a.m4a", "MISSING_ALBUM", "error")]


def test_deleting_a_file_removes_its_issues(tmp_path) -> None:
    conn = open_db(tmp_path / "musaeus.db")
    _add_issue(conn, "/vault/QUARANTINE/bad.flac", "ZERO_DURATION", "error")

    assert drop_validation_issues(conn, "/vault/QUARANTINE/bad.flac") == 1
    assert conn.execute("SELECT COUNT(*) FROM validation_issues").fetchone()[0] == 0


def _assigns_file_path(sql: str) -> bool:
    """True when the statement's SET clause assigns file_path."""
    for match in re.finditer(
        r"UPDATE\s+archive\b(.*?)\bSET\b(.*?)(?:\bWHERE\b|$)", sql, re.I | re.S
    ):
        if re.search(r"\bfile_path\s*=", match.group(2)):
            return True
    return False


def _deletes_an_archive_row(sql: str) -> bool:
    """True for a DELETE that selects archive rows; a table wipe is not one."""
    return bool(re.search(r"DELETE\s+FROM\s+archive\b[^;]*?\bWHERE\b", sql, re.I | re.S))


def _calls(node: ast.AST, name: str) -> bool:
    """True when the function body calls *name*, as `name(...)` or `db.name(...)`."""
    return any(
        isinstance(n, ast.Call)
        and (getattr(n.func, "id", None) or getattr(n.func, "attr", None)) == name
        for n in ast.walk(node)
    )


def test_every_function_that_rewrites_a_path_carries_the_issues() -> None:
    """The guard for the tenth mover.

    Nine stages and `approval` rewrite archive.file_path and each must carry
    the validation rows. Missing it in finalize, dupe-resolver and corrupt is
    what produced 92,389 dead rows by 2026-12-08, so the rule is checked in
    the source, not left to memory. Only literal SQL is seen; a table or a
    column interpolated at runtime (organize's refile loop, approval's sheet)
    is not.
    """
    root = Path(__file__).resolve().parent.parent / "musaeus"
    exempt = {"db.py"}
    offenders: list[str] = []
    for source in sorted(root.rglob("*.py")):
        if source.relative_to(root).as_posix() in exempt:
            continue
        tree = ast.parse(source.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            # Only an ASSIGNMENT in the SET clause counts. `UPDATE archive SET
            # loudness = ? WHERE file_path = ?` names file_path without moving
            # the row, and matches a naive search for `file_path =`.
            rewrites = [
                n.value
                for n in ast.walk(node)
                if isinstance(n, ast.Constant)
                and isinstance(n.value, str)
                and _assigns_file_path(n.value)
            ]
            if not rewrites:
                continue
            if not _calls(node, "repath_validation_issues"):
                offenders.append(f"{source.name}:{node.lineno} {node.name}")
    assert not offenders, (
        f"these functions rewrite archive.file_path without carrying validation_issues: {offenders}"
    )


def test_every_function_that_deletes_an_archive_row_drops_its_issues() -> None:
    """The guard for the deleter, as the one above is for the mover.

    A row and its issues must not outlive each other: four purge scripts
    deleted archive rows and left the issues behind, and by 2026-12-08 that was
    most of the 78,093 rows naming files that no longer existed. A function
    that deletes a row calls drop_validation_issues for its path.

    A whole-table wipe is not a row delete: rebuild.py clears the table and
    replays the events, so the paths that come back keep their rows.
    """
    repo = Path(__file__).resolve().parent.parent
    exempt = {"musaeus/rebuild.py"}
    offenders: list[str] = []
    for folder in ("musaeus", "scripts"):
        for source in sorted((repo / folder).rglob("*.py")):
            rel = source.relative_to(repo).as_posix()
            if rel in exempt:
                continue
            tree = ast.parse(source.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                deletes = [
                    n.value
                    for n in ast.walk(node)
                    if isinstance(n, ast.Constant)
                    and isinstance(n.value, str)
                    and _deletes_an_archive_row(n.value)
                ]
                if deletes and not _calls(node, "drop_validation_issues"):
                    offenders.append(f"{rel}:{node.lineno} {node.name}")
    assert not offenders, (
        f"these functions delete archive rows without dropping validation_issues: {offenders}"
    )


def test_the_summary_counts_live_rows_as_issues_and_dead_ones_as_history(tmp_path) -> None:
    conn = open_db(tmp_path / "musaeus.db")
    _add_archive(conn, "/vault/live.m4a", title="Live")
    _add_issue(conn, "/vault/live.m4a", "MISSING_ALBUM")
    _add_issue(conn, "/vault/gone.m4a", "MISSING_ALBUM")
    _add_issue(conn, "/vault/gone.m4a", "ZERO_DURATION", "error")

    d = collect(conn)

    assert d["live_total"] == 1
    assert d["live_errors"] == 0
    assert d["stale_total"] == 2
    text = render(d)
    assert "Live issues : 1" in text
    assert "Stale rows  : 2" in text
    assert "history, not a problem" in text
    # The distinction is the whole point: a dead path is not an error now.
    assert "Errors    : 0" in text
