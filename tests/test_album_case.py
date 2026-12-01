"""Album spellings Grey keeps as written (MetaData/album_case.tsv).

The rule since 2026-10-11 is every word capitalised. Grey, 2026-12-01: one
album, "Never a Dull Moment", is spelled with a lower-case "a" on the record
and stays that way. The exception is a file, not a second rule.

These tests pin both directions: a listed album keeps its spelling and is
brought back to it if the catalogue already drifted, and an album that is not
listed still takes the every-word rule. On the old code the first test fails
with the wrong value ("Never A Dull Moment"), not an ImportError.
"""

from __future__ import annotations

import pytest

from musaeus.album_case import AlbumCaseError, load, pinned_album
from musaeus.stages.normalize import _normalise_album, stored_album


def _write(tmp_path, text: str):
    (tmp_path / "album_case.tsv").write_text(text, encoding="utf-8")
    return tmp_path


def test_a_listed_album_keeps_the_files_spelling(tmp_path, monkeypatch):
    meta = _write(tmp_path, "# albums kept as written\nNever a Dull Moment\n")
    monkeypatch.setenv("MUSAEUS_META_DIR", str(meta))
    assert stored_album("Never A Dull Moment") == "Never a Dull Moment"
    assert stored_album("Never a dull moment") == "Never a Dull Moment"


def test_a_listed_album_is_left_alone_once_it_matches(tmp_path, monkeypatch):
    meta = _write(tmp_path, "Never a Dull Moment\n")
    monkeypatch.setenv("MUSAEUS_META_DIR", str(meta))
    assert _normalise_album("Never a Dull Moment") is None
    assert stored_album("Never a Dull Moment") == "Never a Dull Moment"


def test_an_unlisted_album_still_takes_every_word_capitalised(tmp_path, monkeypatch):
    meta = _write(tmp_path, "Never a Dull Moment\n")
    monkeypatch.setenv("MUSAEUS_META_DIR", str(meta))
    assert stored_album("Back in Black") == "Back In Black"
    assert stored_album("Never A Dull Moment Live") == "Never A Dull Moment Live"


def test_no_file_means_no_exception(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSAEUS_META_DIR", str(tmp_path))
    assert pinned_album("Never a Dull Moment") is None
    assert stored_album("Never A Dull Moment") == "Never A Dull Moment"


def test_the_loader_ignores_comments_and_blank_lines(tmp_path):
    meta = _write(tmp_path, "# header\n\n  \nNever a Dull Moment\n")
    assert load(meta) == {"never a dull moment": "Never a Dull Moment"}


def test_two_spellings_of_one_album_are_refused(tmp_path):
    meta = _write(tmp_path, "Never a Dull Moment\nNEVER A DULL MOMENT\n")
    with pytest.raises(AlbumCaseError, match="differ only by case"):
        load(meta)


def test_the_same_line_twice_is_refused(tmp_path):
    meta = _write(tmp_path, "Never a Dull Moment\nNever a Dull Moment\n")
    with pytest.raises(AlbumCaseError, match="already listed"):
        load(meta)


def test_a_two_column_line_is_refused(tmp_path):
    """A pasted 'from<TAB>to' line would be stored with the tab in it."""
    meta = _write(tmp_path, "Never A Dull Moment\tNever a Dull Moment\n")
    with pytest.raises(AlbumCaseError, match="found a tab"):
        load(meta)
