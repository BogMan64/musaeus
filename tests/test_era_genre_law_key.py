"""apply_era_genres must key artists the way the law does.

MasterLaw.csv stores the article as a suffix -- "Byrds, The" -- and
`GenreLaw._key` is the one folding rule that makes "The Byrds" and
"Byrds, The" the same artist. It exists for exactly that reason: 246 law
rules were dormant once because the two sides spelled the article
differently.

`apply_era_genres.py` built its own key with `.strip().lower()`, so a law
row spelled the other way was never matched. The row kept its old genre and
was reported under "law rows left as Pop (no tracks in library)" -- which
is false: there were tracks, the lookup simply missed.

Grey, 2026-12-02: the law's spelling is the one that stands; the vocabulary
is a validator. So the fix changes the key, not the file.

On the old code the first assertion fails on the VALUE -- the law file still
says "The Browns,Pop", and changed/left are 0/2 -- not on an import.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "apply_era_genres.py"


@pytest.fixture
def era(monkeypatch, tmp_path):
    # The old module called get_config() at import, so importing it needs a
    # vault root; setting one keeps the failure on the value, not on the
    # import. The fix removes that need, and the env stays harmless.
    monkeypatch.setenv("MUSAEUS_VAULT_ROOT", str(tmp_path / "vault"))
    spec = importlib.util.spec_from_file_location("apply_era_genres_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_law_row_spelled_the_other_way_is_still_decided(tmp_path, era, monkeypatch):
    law = tmp_path / "MasterLaw.csv"
    law.write_bytes(b"artist,genre\r\nThe Browns,Pop\r\nBuddy Holly,Pop\r\n")
    monkeypatch.setattr(era, "LAW", law)

    changed, left = era.sync_law({"Browns, The": "Classic Pop"}, apply=True)

    text = law.read_bytes().decode("utf-8")
    assert "The Browns,Classic Pop" in text, text
    assert changed == 1, (changed, left)
    # the row with no decision still counts as left, and is still Pop
    assert left == 1, (changed, left)
    assert "Buddy Holly,Pop" in text, text


def test_two_spellings_that_fold_together_do_not_pick_an_era_by_row_order(
    tmp_path, era, monkeypatch
):
    """The law has one row for "The Browns" and "Browns, The". If the two
    spellings give different eras, writing either one is a choice made by
    dict order, not by the owner's rule. Nothing is written."""
    law = tmp_path / "MasterLaw.csv"
    before = b"artist,genre\r\nThe Browns,Pop\r\n"
    law.write_bytes(before)
    monkeypatch.setattr(era, "LAW", law)

    with pytest.raises(ValueError, match="fold"):
        era.sync_law({"Browns, The": "Classic Pop", "The Browns": "Modern Pop"}, apply=True)

    assert law.read_bytes() == before


def test_two_spellings_that_agree_are_one_decision(tmp_path, era, monkeypatch):
    law = tmp_path / "MasterLaw.csv"
    law.write_bytes(b"artist,genre\r\nThe Browns,Pop\r\nBuddy Holly,Pop\r\n")
    monkeypatch.setattr(era, "LAW", law)

    changed, left = era.sync_law(
        {"Browns, The": "Classic Pop", "The Browns": "Classic Pop"}, apply=True
    )

    assert (changed, left) == (1, 1)
    assert "The Browns,Classic Pop" in law.read_bytes().decode("utf-8")
