"""Album spellings Grey keeps as written (MetaData/album_case.tsv).

The rule since 2026-10-11 is every word capitalised. Grey, 2026-12-01: one
album, "Never a Dull Moment", is spelled with a lower-case "a" on the record
and stays that way. The exception is a file, not a second rule.

These tests pin both directions: a listed album keeps its spelling and is
brought back to it if the catalogue already drifted, and an album that is not
listed takes the rule underneath -- title case since Grey reversed the
every-word ruling on 2026-12-01 (see tests/test_album_rule_wiring.py). On the
old code the first test fails with the wrong value ("Never A Dull Moment"),
not an ImportError.
"""

from __future__ import annotations

import os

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


def test_an_unlisted_album_takes_the_title_case(tmp_path, monkeypatch):
    """Grey, 2026-12-01: title case again, after the every-word rule of
    2026-10-11. The pin above overrides it for the albums named; every other
    album takes the rule."""
    meta = _write(tmp_path, "Never a Dull Moment\n")
    monkeypatch.setenv("MUSAEUS_META_DIR", str(meta))
    assert stored_album("Back In Black") == "Back in Black"
    assert stored_album("Never A Dull Moment Live") == "Never a Dull Moment Live"


def test_no_file_means_no_exception(tmp_path, monkeypatch):
    """No pin file: the rule alone decides, and it is title case now."""
    monkeypatch.setenv("MUSAEUS_META_DIR", str(tmp_path))
    assert pinned_album("Never a Dull Moment") is None
    assert stored_album("Never A Dull Moment") == "Never a Dull Moment"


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


# ── Review of #347: the resolver must behave like the configuration ──────────
#
# Both of these fail on the reviewed head (3a1c0c4's parent, 44fd3c6): the
# first returns None because "~/meta" is never expanded, the second returns
# None because every stat failure was read as "no file".


def test_a_tilde_path_in_the_environment_is_expanded(tmp_path, monkeypatch):
    """settings.env is read without a shell, so ~ must be expanded here too."""
    meta = tmp_path / "meta"
    meta.mkdir()
    (meta / "album_case.tsv").write_text("Never a Dull Moment\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MUSAEUS_META_DIR", "~/meta")
    monkeypatch.delenv("MUSAEUS_VAULT_ROOT", raising=False)
    assert stored_album("Never A Dull Moment") == "Never a Dull Moment"


@pytest.mark.skipif(
    not hasattr(os, "geteuid"), reason="chmod 000 is POSIX-only; Windows has no geteuid"
)
def test_an_unreadable_metadata_dir_is_an_error_not_a_missing_file(tmp_path, monkeypatch):
    """An authority that cannot be read must stop the run, not vanish."""
    if os.geteuid() == 0:  # pragma: no cover - root ignores the mode bits
        pytest.skip("root can stat through mode 000")
    meta = tmp_path / "meta"
    meta.mkdir()
    (meta / "album_case.tsv").write_text("Never a Dull Moment\n", encoding="utf-8")
    monkeypatch.setenv("MUSAEUS_META_DIR", str(meta))
    meta.chmod(0o000)
    try:
        with pytest.raises(AlbumCaseError, match="could not be read"):
            pinned_album("Never A Dull Moment")
    finally:
        meta.chmod(0o755)
