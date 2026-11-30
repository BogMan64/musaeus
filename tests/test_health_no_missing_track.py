"""A song without a track number is not an issue any more.

Grey ruled track numbers out of the library (2026-11-27) and every master's
track tag was removed on 2026-11-30; the catalogue column is cleared the same
day. HealthStage still reported MISSING_TRACK for every row without one --
6,573 rows before the clear, 7,975 after -- which asks the operator to restore
the tag that was deliberately removed. The check goes; the column stays.
"""

from __future__ import annotations

from musaeus.stages.health import _check_row


def _clean_row(**over: object) -> dict:
    row = {
        "title": "Song",
        "artist": "Artist",
        "album": "Album",
        "year": 2000,
        "genre": "Jazz",
        "duration": 200.0,
        "bitrate": 900_000,
        "codec": "alac",
        "ext": ".m4a",
        "audio_hash": "abc123",
        "track": None,
    }
    row.update(over)
    return row


def test_a_row_without_a_track_is_not_an_issue() -> None:
    codes = {code for code, _severity in _check_row(_clean_row())}
    assert "MISSING_TRACK" not in codes


def test_a_row_with_a_track_is_also_clean() -> None:
    codes = {code for code, _severity in _check_row(_clean_row(track=3))}
    assert codes == set()


def test_the_other_checks_still_fire() -> None:
    codes = {code for code, _severity in _check_row(_clean_row(title=""))}
    assert "MISSING_TITLE" in codes
