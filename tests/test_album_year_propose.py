"""Year proposal by album name: pure matching and verdict logic.

No test reaches the network. Every fixture is shaped like the real API
results measured on 2026-12-16: iTunes spells 98°'s album "98º and Rising"
and lists a Deluxe Edition beside the plain album; Deezer titles The Black
Eyed Peas album "THE E.N.D. (THE ENERGY NEVER DIES)"; Discogs prefixes the
artist in its title.
"""

from __future__ import annotations

import csv
import sqlite3
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "album_names"))

import propose_years as py  # noqa: E402


def test_itunes_matches_degree_variant_and_chooses_the_earliest_edition():
    results = [
        {
            "collectionName": "98º and Rising",
            "artistName": "98°",
            "releaseDate": "1998-01-01T08:00:00Z",
            "trackCount": 12,
        },
        {
            "collectionName": "98º and Rising (Deluxe Edition)",
            "artistName": "98°",
            "releaseDate": "2010-01-01T08:00:00Z",
            "trackCount": 20,
        },
    ]
    answer = py.choose_itunes(results, "98°", "98° and Rising")
    assert answer.year == "1998"


def test_itunes_rejects_an_ep_even_with_five_tracks():
    results = [
        {
            "collectionName": "Some EP",
            "artistName": "Artist",
            "releaseDate": "2010-01-01T00:00:00Z",
            "trackCount": 5,
        }
    ]
    assert py.choose_itunes(results, "Artist", "Some EP").year == ""


def test_itunes_ignores_singles_and_other_artists():
    results = [
        {
            "collectionName": "Let Go - Single",
            "artistName": "Avril Lavigne",
            "releaseDate": "2002-01-01T08:00:00Z",
            "trackCount": 1,
        },
        {
            "collectionName": "Let Go",
            "artistName": "Avril Lavigne",
            "releaseDate": "2002-06-04T07:00:00Z",
            "trackCount": 13,
        },
        {
            "collectionName": "Let Go",
            "artistName": "Some Cover Band",
            "releaseDate": "1999-01-01T08:00:00Z",
            "trackCount": 13,
        },
    ]
    answer = py.choose_itunes(results, "Avril Lavigne", "Let Go")
    assert answer.year == "2002"


def test_musicbrainz_takes_earliest_studio_album_and_skips_compilations():
    groups = [
        {
            "title": "Hybrid Theory",
            "primary-type": "Album",
            "secondary-types": ["Compilation"],
            "first-release-date": "1999-01-01",
            "artist-credit": [{"name": "Linkin Park"}],
        },
        {
            "title": "Hybrid Theory",
            "primary-type": "Album",
            "secondary-types": [],
            "first-release-date": "2000-10-24",
            "artist-credit": [{"name": "Linkin Park"}],
        },
        {
            "title": "Hybrid Theory",
            "primary-type": "Album",
            "secondary-types": [],
            "first-release-date": "2000-10-24",
            "artist-credit": [{"name": "Linkin Park"}],
        },
        {
            "title": "Hybrid Theory",
            "primary-type": "Album",
            "secondary-types": [],
            "first-release-date": "1995-01-01",
            "artist-credit": [{"name": "Another Artist"}],
        },
    ]
    answer = py.choose_musicbrainz(groups, "Linkin Park", "Hybrid Theory")
    assert answer.year == "2000"


def test_musicbrainz_matches_artist_with_the_article_moved():
    groups = [
        {
            "title": "The E.N.D. (The Energy Never Dies)",
            "primary-type": "Album",
            "secondary-types": [],
            "first-release-date": "2009-06-03",
            "artist-credit": [{"name": "Black Eyed Peas"}],
        }
    ]
    answer = py.choose_musicbrainz(groups, "The Black Eyed Peas", "The E•N•D")
    assert answer.year == "2009"


def test_deezer_album_details_use_earliest_date_and_skip_singles():
    details = [
        {
            "title": "THE E.N.D. (THE ENERGY NEVER DIES)",
            "artist": {"name": "The Black Eyed Peas"},
            "release_date": "2009-06-09",
            "record_type": "album",
        },
        {
            "title": "THE E.N.D. (THE ENERGY NEVER DIES)",
            "artist": {"name": "The Black Eyed Peas"},
            "release_date": "2024-01-01",
            "record_type": "album",
        },
        {
            "title": "The E•N•D",
            "artist": {"name": "The Black Eyed Peas"},
            "release_date": "2009-06-09",
            "record_type": "single",
        },
    ]
    answer = py.choose_deezer(details, "The Black Eyed Peas", "The E•N•D")
    assert answer.year == "2009"


def test_deezer_rejects_an_ep_in_search_and_detail():
    item = {
        "id": 1,
        "title": "Some EP",
        "artist": {"name": "Artist"},
        "record_type": "ep",
    }
    detail = {
        "title": "Some EP",
        "artist": {"name": "Artist"},
        "release_date": "2010-01-01",
        "record_type": "ep",
    }
    assert py.deezer_matching_items([item], "Artist", "Some EP") == []
    assert py.choose_deezer([detail], "Artist", "Some EP").year == ""


def test_deezer_search_items_match_artist_and_album_only():
    items = [
        {
            "id": 1,
            "title": "THE E.N.D. (THE ENERGY NEVER DIES)",
            "artist": {"name": "The Black Eyed Peas"},
        },
        {
            "id": 2,
            "title": "The Beginning",
            "artist": {"name": "The Black Eyed Peas"},
        },
        {
            "id": 3,
            "title": "THE E.N.D. (THE ENERGY NEVER DIES)",
            "artist": {"name": "A Tribute Band"},
        },
    ]
    matches = py.deezer_matching_items(items, "The Black Eyed Peas", "The E•N•D")
    assert [item["id"] for item in matches] == [1]


def test_discogs_requires_album_format_and_matches_artist():
    results = [
        {
            "title": "Linkin Park - Hybrid Theory",
            "year": 2000,
            "format": ["CD", "Album"],
        },
        {
            "title": "Linkin Park - Hybrid Theory",
            "year": 2020,
            "format": ["CD", "Album", "Compilation"],
        },
        {
            "title": "Linkin Park - Hybrid Theory",
            "year": 2009,
            "format": ["CD", "Album", "Reissue"],
        },
        {
            "title": "Linkin Park - Hybrid Theory",
            "year": 1995,
            "format": ["CD", "Album"],
        },
    ]
    results[-1]["title"] = "Another Artist - Hybrid Theory"
    answer = py.choose_discogs(results, "Linkin Park", "Hybrid Theory")
    assert answer.year == "2000"


def test_two_sources_agree_on_the_year():
    answers = {
        "musicbrainz": py.YearAnswer("2000", "mb"),
        "itunes": py.YearAnswer("2000", "it"),
        "deezer": py.YearAnswer("", ""),
        "discogs": py.YearAnswer("2020", "dg"),
    }
    confidence, year, note = py.verdict(answers)
    assert confidence == "1-AGREED"
    assert year == "2000"
    assert "Agreed by: musicbrainz, itunes" in note
    assert "discogs=2020" in note


def test_one_source_only_names_itself():
    answers = {"itunes": py.YearAnswer("2002", "it")}
    confidence, year, note = py.verdict(answers)
    assert confidence == "2-ITUNES ONLY"
    assert year == "2002"
    assert "only" in note


def test_all_sources_disagree_proposes_the_earliest_year_for_review():
    answers = {
        "musicbrainz": py.YearAnswer("2000", "mb"),
        "itunes": py.YearAnswer("2001", "it"),
        "deezer": py.YearAnswer("2002", "dz"),
    }
    confidence, year, note = py.verdict(answers)
    assert confidence == "3-SOURCES DISAGREE"
    assert year == "2000"
    assert "earliest" in note
    assert "musicbrainz=2000" in note and "deezer=2002" in note


def test_two_against_two_is_disagreement_not_agreement():
    answers = {
        "musicbrainz": py.YearAnswer("2000", "mb"),
        "itunes": py.YearAnswer("2000", "it"),
        "deezer": py.YearAnswer("2001", "dz"),
        "discogs": py.YearAnswer("2001", "dg"),
    }
    confidence, year, note = py.verdict(answers)
    assert confidence == "3-SOURCES DISAGREE"
    assert year == "2000"
    assert "earliest" in note


def test_no_answers_is_no_answer_and_bad_years_are_ignored():
    answers = {"itunes": py.YearAnswer("9999", "bad")}
    confidence, year, _note = py.verdict(answers)
    assert confidence == "4-NO ANSWER"
    assert year == ""


def test_load_targets_selects_blank_year_catalogued_rows_only(tmp_path):
    db = tmp_path / "musaeus.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE archive (id INTEGER, artist TEXT, title TEXT, album TEXT, "
        "year TEXT, genre TEXT, file_path TEXT, status TEXT)"
    )
    conn.executemany(
        "INSERT INTO archive VALUES (?,?,?,?,?,?,?,?)",
        [
            (1, "Artist One", "Song One", "Album One", "", "Pop", "/a.m4a", "CATALOGUED"),
            (2, "Artist Two", "Song Two", "", None, "Rock", "/b.m4a", "CATALOGUED"),
            (
                3,
                "Artist Three",
                "Song Three",
                "Album Three",
                "1999",
                "Jazz",
                "/c.m4a",
                "CATALOGUED",
            ),
            (4, "Artist Four", "Song Four", "Album Four", "", "Pop", "/d.m4a", "DUPE_REVIEW"),
        ],
    )
    conn.commit()
    conn.close()
    targets = py.load_targets(db)
    assert [row["id"] for row in targets] == [1, 2]
    assert targets[1]["album"] == ""


def test_sources_deezer_keeps_a_good_detail_when_one_edition_fails(monkeypatch):
    class NoWait:
        def wait(self, _source):
            pass

    def fake_get_json(url, headers=None):
        if "/search/album" in url:
            return {
                "data": [
                    {"id": 1, "title": "Album", "artist": {"name": "Artist"}},
                    {"id": 2, "title": "Album", "artist": {"name": "Artist"}},
                ]
            }
        if url.endswith("/album/1"):
            return {
                "title": "Album",
                "artist": {"name": "Artist"},
                "release_date": "2000-01-01",
                "record_type": "album",
            }
        raise RuntimeError("network broke on the second edition")

    monkeypatch.setattr(py.af, "_get_json", fake_get_json)
    source = py.Sources(NoWait())
    assert source.deezer("Artist", "Album").year == "2000"


def test_main_uses_a_custom_db_without_vault_env_and_drops_discogs(tmp_path, monkeypatch, capsys):
    db = tmp_path / "musaeus.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE archive (id INTEGER, artist TEXT, title TEXT, album TEXT, "
        "year TEXT, genre TEXT, file_path TEXT, status TEXT)"
    )
    conn.executemany(
        "INSERT INTO archive VALUES (?,?,?,?,?,?,?,?)",
        [
            (1, "Artist One", "Song One", "Album One", "", "Pop", "/a.m4a", "CATALOGUED"),
            (2, "Artist Two", "Song Two", "", "", "Rock", "/b.m4a", "CATALOGUED"),
        ],
    )
    conn.commit()
    conn.close()
    out = tmp_path / "years.csv"
    cache = tmp_path / "cache.db"
    calls = Counter()

    class FakeSources:
        def __init__(self, throttle, **_kwargs):
            pass

        def _answer(self, source, artist, album):
            calls[source] += 1
            if source == "deezer":
                return py.YearAnswer("", "")
            return py.YearAnswer("2000", f"{source}: Album One (2000-01-01)")

        def musicbrainz(self, artist, album):
            return self._answer("musicbrainz", artist, album)

        def itunes(self, artist, album):
            return self._answer("itunes", artist, album)

        def deezer(self, artist, album):
            return self._answer("deezer", artist, album)

        def discogs(self, artist, album):
            return self._answer("discogs", artist, album)

    monkeypatch.setattr(py, "Sources", FakeSources)
    monkeypatch.delenv("MUSAEUS_VAULT_ROOT", raising=False)
    monkeypatch.delenv("DISCOGS_CONSUMER_KEY", raising=False)
    monkeypatch.delenv("DISCOGS_CONSUMER_SECRET", raising=False)

    assert py.main(["--db", str(db), "--out", str(out), "--cache", str(cache)]) == 0
    first = list(csv.DictReader(out.open(newline="", encoding="utf-8")))
    assert len(first) == 2
    top = next(row for row in first if row["archive_id"] == "1")
    assert top["confidence"] == "1-AGREED"
    assert top["proposed_year"] == "2000"
    assert top["source_errors"] == ""
    no_album = next(row for row in first if row["archive_id"] == "2")
    assert no_album["confidence"] == "NO ALBUM NAME"
    assert calls == Counter({"musicbrainz": 1, "itunes": 1, "deezer": 1})
    assert "Discogs not asked" in capsys.readouterr().out

    # The second run reads the cache and asks no source again.
    assert py.main(["--db", str(db), "--out", str(out), "--cache", str(cache)]) == 0
    assert calls == Counter({"musicbrainz": 1, "itunes": 1, "deezer": 1})


def test_row_without_album_is_never_queried_or_given_a_year():
    target = {
        "id": 9,
        "artist": "Green Day",
        "title": "Boulevard Of Broken Dreams - Single Album Version",
        "album": "",
        "genre": "Punk",
        "file_path": "/x.m4a",
    }
    row = py._row_result(target, {}, {}, [])
    assert row["confidence"] == "NO ALBUM NAME"
    assert row["proposed_year"] == ""
    assert "name the album first" in row["note"]
