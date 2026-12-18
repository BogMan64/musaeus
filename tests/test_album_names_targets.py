"""Album target selection must not treat real albums as placeholders.

A `LIKE '%Unknown%'` target query matched real albums such as Soundgarden's
"Superunknown" and Blue Öyster Cult's "Fire of Unknown Origin", and the same
pattern in the library index kept those real albums out of the shelf answer.
Only a whole-name placeholder ('unknown' or 'unknown album'), a blank album,
or a playlist name counts as no album.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "album_names"))

from propose_album_names import (  # noqa: E402
    ask_library,
    build_library_index,
    load_targets,
)

ROWS = [
    (1, "CATALOGUED", "Bob Dylan", "Blank Null", None, "/v/1.m4a"),
    (2, "CATALOGUED", "Bob Dylan", "Blank Empty", "", "/v/2.m4a"),
    (3, "CATALOGUED", "Bob Dylan", "Blank Spaces", "   ", "/v/3.m4a"),
    (4, "CATALOGUED", "Soundgarden", "Black Hole Sun", "Superunknown", "/v/4.m4a"),
    (5, "CATALOGUED", "Blue Öyster Cult", "Burnin' For You", "Fire of Unknown Origin", "/v/5.m4a"),
    (6, "CATALOGUED", "Al Green", "Full Of Fire", "Unknown Album", "/v/6.m4a"),
    (7, "CATALOGUED", "K-Ci & JoJo", "How Do U Want It (Edit)", "unknown album", "/v/7.m4a"),
    (8, "CATALOGUED", "Somebody", "Some Song", "Unknown", "/v/8.m4a"),
    (9, "CATALOGUED", "Joy Division", "Disorder", "Unknown Pleasures", "/v/9.m4a"),
    (10, "CATALOGUED", "Toto", "Rosanna", "My playlist T", "/v/10.m4a"),
    (11, "CATALOGUED", "Somebody", "Playlist Song", "60's British Invasion Playlist", "/v/11.m4a"),
    (
        12,
        "CATALOGUED",
        "Journey",
        "Don't Stop Believin'",
        "Playlist: The Very Best of Journey",
        "/v/12.m4a",
    ),
    (13, "QUARANTINED", "Ghost", "Blank But Not Catalogued", None, "/v/13.m4a"),
    (14, "CATALOGUED", "", "Missing Artist", None, "/v/14.m4a"),
    (15, "CATALOGUED", "Missing Title", "", None, "/v/15.m4a"),
]


def _db(path: Path) -> Path:
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE archive (id INTEGER PRIMARY KEY, status TEXT, artist TEXT, "
        "title TEXT, album TEXT, file_path TEXT)"
    )
    con.executemany("INSERT INTO archive VALUES (?,?,?,?,?,?)", ROWS)
    con.commit()
    con.close()
    return path


def test_load_targets_selects_only_blank_and_placeholder_albums(tmp_path):
    targets = load_targets(_db(tmp_path / "catalogue.db"), 0)
    got = {row[0] for row in targets}
    assert got == {1, 2, 3, 6, 7, 8, 10, 11}


def test_real_album_names_containing_unknown_are_not_targets(tmp_path):
    got = {row[0] for row in load_targets(_db(tmp_path / "catalogue.db"), 0)}
    assert not ({4, 5, 9} & got), "Superunknown, Fire of Unknown Origin, Unknown Pleasures"


def test_library_index_keeps_real_albums_containing_unknown(tmp_path):
    con = sqlite3.connect(_db(tmp_path / "catalogue.db"))
    try:
        idx = build_library_index(con)
    finally:
        con.close()
    assert ask_library(idx, "Soundgarden", "Black Hole Sun").album == "Superunknown"
    assert ask_library(idx, "Blue Öyster Cult", "Burnin' For You").album == "Fire of Unknown Origin"
    assert ask_library(idx, "Joy Division", "Disorder").album == "Unknown Pleasures"
    assert ask_library(idx, "Journey", "Don't Stop Believin'").album == (
        "Playlist: The Very Best of Journey"
    )
    for artist, title in (
        ("Al Green", "Full Of Fire"),
        ("K-Ci & JoJo", "How Do U Want It (Edit)"),
        ("Somebody", "Some Song"),
        ("Toto", "Rosanna"),
        ("Somebody", "Playlist Song"),
    ):
        assert ask_library(idx, artist, title).album == ""
