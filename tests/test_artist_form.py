"""The two forms of an artist name.

MUSAEUS stored "Stooges, The" in the `artist` tag; MusicBrainz only knows
"The Stooges". Measured 2026-08-29: 376 of 839 cached misses were in
article-suffix form and 0 of 2,158 hits were. The sort form belongs in
`soar`, which is what that atom is for.

This rule has regressed three times -- the "(the)" parenthetical, the
"Beatles, The (the)" double spelling, and De La Soul split into
"La Soul, De" -- so the round-trip and the protected names are pinned here.
"""

from __future__ import annotations

import pytest

from musaeus.artist_form import (
    _performing_head,
    folder_artist,
    has_article,
    natural_form,
    sort_form,
    tag_values,
)
from musaeus.canon.protected_artists import is_protected

ARTICLE_NAMES = [
    ("Stooges, The", "The Stooges", "Stooges, The"),
    ("The Stooges", "The Stooges", "Stooges, The"),
    ("Beatles, The", "The Beatles", "Beatles, The"),
    ("Cranberries, The", "The Cranberries", "Cranberries, The"),
    ("A Tribe Called Quest", "A Tribe Called Quest", "Tribe Called Quest, A"),
]

# Stylized names whose leading word only looks like an article.
PROTECTED = ["De La Soul", "Los Lobos", "La Roux", "Los Lonely Boys", "Les Paul"]

NO_ARTICLE = ["Refused", "Dusty Springfield", "AC/DC", "TLC"]


@pytest.mark.parametrize("stored,natural,sort", ARTICLE_NAMES)
def test_both_directions(stored, natural, sort):
    assert natural_form(stored) == natural
    assert sort_form(stored) == sort


@pytest.mark.parametrize("stored,natural,sort", ARTICLE_NAMES)
def test_each_form_is_idempotent(stored, natural, sort):
    """Applying a transform to its own output must change nothing."""
    assert natural_form(natural) == natural
    assert sort_form(sort) == sort


@pytest.mark.parametrize("stored,natural,sort", ARTICLE_NAMES)
def test_the_round_trip_closes(stored, natural, sort):
    """natural -> sort -> natural, and back, without drift."""
    assert natural_form(sort_form(natural)) == natural
    assert sort_form(natural_form(sort)) == sort


def test_the_parenthetical_form_is_converted_not_accepted():
    """ "(the)" is a real but WRONG form; it regressed three times."""
    assert natural_form("Archies (the)") == "The Archies"
    assert sort_form("Archies (the)") == "Archies, The"


def test_the_double_spelling_does_not_produce_two_articles():
    """ "Beatles, The (the)" must not become "The Beatles, The"."""
    assert natural_form("Beatles, The (the)") == "The Beatles"
    assert sort_form("Beatles, The (the)") == "Beatles, The"


@pytest.mark.parametrize("name", PROTECTED)
def test_a_stylized_name_survives_both_directions(name):
    """ "De La Soul" -> "La Soul, De" was live corruption, 2026-08-16."""
    assert natural_form(name) == name
    assert sort_form(name) == name
    assert not has_article(name)


@pytest.mark.parametrize("name", NO_ARTICLE)
def test_a_name_with_no_article_is_unchanged(name):
    assert natural_form(name) == name
    assert sort_form(name) == name
    assert not has_article(name)


@pytest.mark.parametrize("stored,natural,sort", ARTICLE_NAMES)
def test_has_article_detects_the_real_ones(stored, natural, sort):
    assert has_article(stored)


def test_empty_input_is_handled_everywhere():
    assert natural_form("") == ""
    assert sort_form("") == ""
    assert not has_article("")
    assert tag_values("") == {}
    assert tag_values(None) == {}


def test_whitespace_is_stripped():
    assert natural_form("  Stooges, The  ") == "The Stooges"
    assert sort_form("  The Stooges  ") == "Stooges, The"


# ── the field split this exists to serve ──────────────────────────────────────


def test_tag_values_puts_each_form_in_its_own_field():
    assert tag_values("Stooges, The") == {
        "artist": "The Stooges",
        "sort_artist": "Stooges, The",
    }


def test_tag_values_accepts_either_input_form():
    """A library mid-migration holds both; the answer must not depend on it."""
    assert tag_values("Stooges, The") == tag_values("The Stooges")


def test_tag_values_for_a_plain_name_are_identical():
    """The caller can then skip writing a redundant sort tag."""
    v = tag_values("Refused")
    assert v["artist"] == v["sort_artist"] == "Refused"


# ── "and" in an artist name is "&" (Grey, 2026-11-26) ──────────────────────
#
# Through tag_values(), which exists on both sides of the change: a test that
# imported the new function would fail on the old code with ImportError, and
# an import error proves nothing about the rule.


def test_a_group_joining_two_names_gets_an_ampersand():
    assert tag_values("Huey Lewis And The News")["artist"] == "Huey Lewis & The News"
    assert tag_values("Peter, Paul and Mary")["artist"] == "Peter, Paul & Mary"
    assert tag_values("Iggy And The Stooges")["artist"] == "Iggy & The Stooges"


def test_the_sort_form_still_moves_the_article_first():
    assert tag_values("Stooges, The")["artist"] == "The Stooges"


def test_and_as_a_whole_word_is_left_alone():
    """Band, Sandman, and a name that STARTS with "And ..." are not joins."""
    assert tag_values("Band")["artist"] == "Band"
    assert tag_values("Sandman")["artist"] == "Sandman"
    assert tag_values("And You Will Know Us by the Trail of Dead")["artist"] == (
        "And You Will Know Us by the Trail of Dead"
    )


def test_an_ampersand_already_there_is_left_alone():
    assert tag_values("Simon & Garfunkel")["artist"] == "Simon & Garfunkel"


# ── Grey, 2026-12-01: a protected act keeps its whole name as the folder ──────
#
# The splitter's rule 4 splits on "&" when the tail is two or more words, so
# "Bob & Doug McKenzie" filed under "Bob". A protected name is one act, and
# the protected list exists precisely to stop this -- but _performing_head
# never consulted it. These tests fail on the old code with the wrong folder
# (not an ImportError): folder_artist("Bob & Doug McKenzie") == "Bob".


def test_a_protected_duo_is_not_split_for_the_folder():
    assert folder_artist("Bob & Doug McKenzie") == "Bob & Doug McKenzie"
    assert folder_artist("Ike & Tina Turner") == "Ike & Tina Turner"


def test_the_protected_list_does_not_stop_a_real_duet_credit_splitting():
    """The rule that protects a band must not swallow the split it exists for."""
    assert folder_artist("Johnny Mathis & Deniece Williams") == "Johnny Mathis"


# ── Grey, 2026-12-01: four groups whose own name contains "&" ────────────────
#
# These stayed whole only because MusicBrainz resolved each whole credit to
# one artist, and that protection disappears on a rebuild where
# `mb_artist_name` is empty -- which is the state a fresh ingest starts in.
# Six catalogue rows depend on it. Measured 2026-12-01: without the MusicBrainz
# name, all four split ("England Dan & John Ford Coley" -> "England Dan").
# Each test below fails on the old code with that wrong folder, not an
# ImportError.


@pytest.mark.parametrize(
    "name",
    [
        "England Dan & John Ford Coley",
        "Cornelius Brothers & Sister Rose",
        "Edie Brickell & New Bohemians",
        "Waylon Jennings & Willie Nelson",
    ],
)
def test_a_group_whose_name_contains_an_ampersand_is_kept_whole(name):
    assert is_protected(name) is True
    assert folder_artist(name) == name
    # The case that was never covered: no MusicBrainz name to lean on.
    assert _performing_head(name, None) == name


@pytest.mark.parametrize(
    "credit,head",
    [
        ("Marvin Gaye & Tammi Terrell", "Marvin Gaye"),
        ("Duke Ellington & Coleman Hawkins", "Duke Ellington"),
        ("Johnny Mathis & Deniece Williams", "Johnny Mathis"),
    ],
)
def test_the_new_names_do_not_swallow_a_real_duet(credit, head):
    """A guard list that protects everything protects nothing."""
    assert folder_artist(credit) == head
