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


def _docstrings(tree: ast.AST) -> set[int]:
    """Ids of the string nodes that are docstrings; prose is not SQL.

    A docstring is an ast.Constant too, and this module's own documentation
    and the scripts' explain which statement they run. Counting that text as
    a statement would flag a function that never deletes anything.
    """
    found: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = getattr(node, "body", [])
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            found.add(id(body[0].value))
    return found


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


#: A whole-table wipe is not a row delete: rebuild.py clears the table and
#: replays the events, so the paths that come back keep their rows.
_DELETE_EXEMPT = {"musaeus/rebuild.py"}


def _fold(node: ast.AST) -> str | None:
    """Join adjacent literal strings: `"DELETE FROM archive" + " WHERE id"`.

    `ast.literal_eval` refuses a BinOp handed to it on its own in 3.11, so the
    fold is done here. Non-literal operands make the whole expression unknown.
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _fold(node.left), _fold(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _sql_texts(node: ast.AST, prose: set[int]):
    """(node, text) for each literal string, and for literal + literal folded.

    A statement split as "DELETE FROM archive" + " WHERE id = ?" compiles to
    one string, so the guard must read it as one too.
    """
    for n in ast.walk(node):
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            if id(n) not in prose:
                yield n, n.value
        elif isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
            folded = _fold(n)
            if folded is not None:
                yield n, folded


def _module_deleting_names(tree: ast.Module, prose: set[int]) -> set[str]:
    """Names bound at module level to a statement that deletes an archive row.

    `SQL = "DELETE FROM archive WHERE id = ?"` executed inside a function is
    that function's delete; without this, a purge can hide its statement one
    line above itself.
    """
    names: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            targets, value = stmt.targets, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets, value = [stmt.target], stmt.value
        else:
            continue
        if any(_deletes_an_archive_row(text) for _, text in _sql_texts(value, prose)):
            names.update(t.id for t in targets if isinstance(t, ast.Name))
    return names


def _offending_deleters(repo: Path) -> list[str]:
    """Functions that delete an archive row and drop no issues for its path.

    A row and its issues must not outlive each other: four purge scripts
    deleted archive rows and left the issues behind, and by 2026-12-08 that was
    most of the 78,093 rows naming files that no longer existed.

    Only SQL written in the source is seen: a statement built from variables at
    runtime is invisible here, as it is to the mover guard above.
    """
    offenders: list[str] = []
    for folder in ("musaeus", "scripts"):
        root = repo / folder
        if not root.is_dir():
            continue
        for source in sorted(root.rglob("*.py")):
            rel = source.relative_to(repo).as_posix()
            if rel in _DELETE_EXEMPT:
                continue
            tree = ast.parse(source.read_text(encoding="utf-8"))
            prose = _docstrings(tree)
            shared = _module_deleting_names(tree, prose)
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                deletes = any(_deletes_an_archive_row(text) for _, text in _sql_texts(node, prose))
                borrows = any(isinstance(n, ast.Name) and n.id in shared for n in ast.walk(node))
                if (deletes or borrows) and not _calls(node, "drop_validation_issues"):
                    offenders.append(f"{rel}:{node.lineno} {node.name}")
    return offenders


def test_every_function_that_deletes_an_archive_row_drops_its_issues() -> None:
    """The guard for the deleter, as the one above is for the mover."""
    offenders = _offending_deleters(Path(__file__).resolve().parent.parent)
    assert not offenders, (
        f"these functions delete archive rows without dropping validation_issues: {offenders}"
    )


def _scan_one(tmp_path: Path, source: str) -> list[str]:
    """Run the deleter scan on a tree holding one scripts/purge.py."""
    scripts = tmp_path / "scripts"
    scripts.mkdir(exist_ok=True)
    (scripts / "purge.py").write_text(source)
    return _offending_deleters(tmp_path)


def test_the_deleter_guard_catches_a_purge_that_forgets(tmp_path) -> None:
    """Guard the guard: the fifth purge script must fail the check above."""
    bad = (
        "def purge(conn, path):\n"
        # A docstring naming the statement must not count as running it.
        '    """Runs DELETE FROM archive WHERE id = ? for one row."""\n'
        '    conn.execute("DELETE FROM archive WHERE id = ?", (path,))\n'
    )
    assert _scan_one(tmp_path, bad) == ["scripts/purge.py:1 purge"]

    good = (
        "from musaeus.db import drop_validation_issues\n"
        "\n"
        "def purge(conn, path):\n"
        "    drop_validation_issues(conn, path)\n"
        '    conn.execute("DELETE FROM archive WHERE id = ?", (path,))\n'
    )
    assert _scan_one(tmp_path, good) == []


def test_the_deleter_guard_sees_a_statement_split_or_kept_at_module_level(tmp_path) -> None:
    """The two shapes a purge can use to keep its SQL out of one literal."""
    split = 'def purge(conn):\n    conn.execute("DELETE FROM archive" + " WHERE id = ?", (1,))\n'
    assert _scan_one(tmp_path, split) == ["scripts/purge.py:1 purge"]

    constant = (
        'SQL = "DELETE FROM archive WHERE id = ?"\n'
        "\n"
        "def purge(conn):\n"
        "    conn.execute(SQL, (1,))\n"
    )
    assert _scan_one(tmp_path, constant) == ["scripts/purge.py:3 purge"]


def test_the_deleter_guard_does_not_read_prose_as_a_statement(tmp_path) -> None:
    prose = (
        "def purge(conn):\n"
        '    """Never runs DELETE FROM archive WHERE id = ?; kept for the record."""\n'
        '    conn.execute("DELETE FROM duplicates WHERE file_path = ?", (1,))\n'
    )
    assert _scan_one(tmp_path, prose) == []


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
