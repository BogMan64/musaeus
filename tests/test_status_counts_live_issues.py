"""The Library Status screen counts the issues the library still has.

The 2026-12-08 audit found 99,413 validation rows, most of them naming files
that had moved or gone. The screen counted every row, so a library with no
problems showed 99,413 of them (docs/HEALTH_ISSUES.md).

`musaeus status` has no issue line; the screen that shows one is the console's
Library Status. It counts rows joined to the catalogue, and this holds it
there: a row whose file has left the catalogue is history, not a problem now.
"""

from __future__ import annotations

import re

from musaeus.console import Console


def _issues_shown(disposable_vault, capsys) -> int:
    """Run the status screen and read the number on its Issues line."""
    con = Console()
    con._config = disposable_vault.cfg  # bypass the interactive boot check
    con._show_status()
    match = re.search(r"Issues\s*:\s*(\d+)", capsys.readouterr().out)
    assert match is not None, "the status screen printed no Issues line"
    return int(match.group(1))


def _add_issue(conn, path: str) -> None:
    conn.execute(
        "INSERT INTO validation_issues (file_path, issue, severity) VALUES (?,?,?)",
        (path, "MISSING_ALBUM", "warning"),
    )


def test_a_dead_path_is_not_counted_as_a_current_issue(disposable_vault, capsys) -> None:
    """One live issue and nine dead ones show as 1, not 10."""
    vault = disposable_vault
    vault.make_root()
    conn = vault.open_db()
    conn.execute(
        "INSERT INTO archive (file_path, status) VALUES (?, 'CATALOGUED')",
        ("/vault/live.m4a",),
    )
    _add_issue(conn, "/vault/live.m4a")
    for n in range(9):
        _add_issue(conn, f"/vault/gone-{n}.m4a")
    conn.commit()
    conn.close()

    assert _issues_shown(vault, capsys) == 1


def test_a_library_of_dead_rows_alone_shows_no_issues(disposable_vault, capsys) -> None:
    """The 2026-12-08 case: 99,413 rows, and not one names a catalogued file."""
    vault = disposable_vault
    vault.make_root()
    conn = vault.open_db()
    conn.executemany(
        "INSERT INTO validation_issues (file_path, issue, severity) VALUES (?,?,?)",
        ((f"/vault/gone-{n}.m4a", "MISSING_ALBUM", "warning") for n in range(99_413)),
    )
    conn.commit()
    conn.close()

    assert _issues_shown(vault, capsys) == 0
