"""--only-file: retry exactly the rows a source failed to answer.

On 2026-11-30 MusicBrainz returned HTTP 503 for two hours. Album fill leaves
those rows unstamped so they are asked again, and 79 of them piled up. Re-asking
the whole blank-album set would put back in the queue the 177 rows a source had
already answered -- which album fill is careful never to do. So the proposal
script takes the list of rows to ask, by archive id or by file path.

On the old code `--only-file` is not an argument at all and argparse exits 2.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "album_names"))

import propose_album_names as propose  # noqa: E402


def _db(path: Path) -> Path:
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE archive (id INTEGER PRIMARY KEY, status TEXT, artist TEXT, "
        "title TEXT, album TEXT, file_path TEXT)"
    )
    rows = [
        (1, "CATALOGUED", "Bob Dylan", "I Shall Be Released", None, "/v/A/dylan.m4a"),
        (2, "CATALOGUED", "The Ad Libs", "The Boy From New York City", None, "/v/A/adlibs.m4a"),
        (3, "CATALOGUED", "Johann Pachelbel", "Canon In D", None, "/v/A/pachelbel.m4a"),
        (4, "CATALOGUED", "Queen", "The Works", "The Works", "/v/A/queen.m4a"),
    ]
    con.executemany("INSERT INTO archive VALUES (?,?,?,?,?,?)", rows)
    con.commit()
    con.close()
    return path


@pytest.fixture(autouse=True)
def _no_credentials(monkeypatch):
    # The real run loads ~/.config/musaeus/*.env; a test has no business there.
    monkeypatch.setattr(propose, "_load_musaeus_credentials", lambda *a, **k: [])


def test_only_file_by_archive_id(tmp_path, capsys, monkeypatch):
    db = _db(tmp_path / "catalogue.db")
    only = tmp_path / "only.txt"
    only.write_text("2\n", encoding="utf-8")
    assert propose.main(["--db", str(db), "--only-file", str(only), "--dry-run"]) == 0
    assert "tracks with no album name : 1" in capsys.readouterr().out


def test_only_file_by_path_and_comments_ignored(tmp_path, capsys, monkeypatch):
    db = _db(tmp_path / "catalogue.db")
    only = tmp_path / "only.txt"
    only.write_text(
        "# the 503 rows\n/v/A/pachelbel.m4a\n\n/v/A/adlibs.m4a\n",
        encoding="utf-8",
    )
    assert propose.main(["--db", str(db), "--only-file", str(only), "--dry-run"]) == 0
    assert "tracks with no album name : 2" in capsys.readouterr().out


def test_a_row_that_already_has_an_album_is_never_included(tmp_path, capsys, monkeypatch):
    db = _db(tmp_path / "catalogue.db")
    only = tmp_path / "only.txt"
    only.write_text("4\n", encoding="utf-8")
    assert propose.main(["--db", str(db), "--only-file", str(only), "--dry-run"]) == 0
    assert "tracks with no album name : 0" in capsys.readouterr().out


def test_an_empty_selection_selects_nothing(tmp_path, capsys, monkeypatch):
    """A file of only comments is a selection of zero rows, not "no filter".

    With `if only:` an empty set fell through to the unrestricted query and the
    run would ask every blank-album row, replacing the whole CSV.
    """
    db = _db(tmp_path / "catalogue.db")
    only = tmp_path / "only.txt"
    only.write_text("\n\n# nothing to do\n", encoding="utf-8")
    assert propose.main(["--db", str(db), "--only-file", str(only), "--dry-run"]) == 0
    assert "tracks with no album name : 0" in capsys.readouterr().out


def test_without_the_option_every_blank_row_is_considered(tmp_path, capsys, monkeypatch):
    db = _db(tmp_path / "catalogue.db")
    assert propose.main(["--db", str(db), "--dry-run"]) == 0
    assert "tracks with no album name : 3" in capsys.readouterr().out


def test_a_missing_only_file_says_so(tmp_path, monkeypatch):
    db = _db(tmp_path / "catalogue.db")
    with pytest.raises(SystemExit) as exc:
        propose.main(["--db", str(db), "--only-file", str(tmp_path / "nope.txt"), "--dry-run"])
    assert "Cannot read --only-file" in str(exc.value)
