"""A duet files under its primary artist. A band does not get taken apart.

"Johnny Mathis & Deniece Williams" made a one-track folder of its own. It
belongs under Johnny Mathis, while the TAG keeps the full credit -- three
fields, three jobs: the tag names who performed, the folder decides where it
sits.

The difficulty is that "&" both joins two artists AND lives inside band
names. Splitting on it blindly turns Simon & Garfunkel into Simon.

Evidence used, strongest first:
  1. MusicBrainz resolved the whole string -> one entity, never split
  2. feat./featuring/ft./with -> always a collaboration
  3. "& The ...", "& His ..." -> the band's own name
  4. otherwise split only when the tail is a full personal name (2+ words)

Measured against the real library on 2026-09-22: mb_artist_name was recorded
for Simon & Garfunkel, Sam & Dave, Ike & Tina Turner, Jr. Walker & The All
Stars and Harold Melvin & The Blue Notes, and absent for the two duets. Hall
& Oates is the case that proves rule 4 earns its place -- a real band with no
MusicBrainz entry, saved only because "Oates" is a single word.
"""

import pytest

from musaeus.artist_form import folder_artist, sort_form


@pytest.mark.parametrize(
    "credit,mb,expected",
    [
        # duets -> file under the primary artist
        ("Johnny Mathis & Deniece Williams", None, "Johnny Mathis"),
        ("Brook Benton & Dinah Washington", None, "Brook Benton"),
        # explicit collaboration markers
        ("Calvin Harris feat. Future", None, "Calvin Harris"),
        ("DJ Khaled featuring Justin Bieber", None, "DJ Khaled"),
        ("Elton John with Dua Lipa", None, "Elton John"),
        ("Drake ft. Rihanna", None, "Drake"),
    ],
)
def test_a_collaboration_files_under_the_primary_artist(credit, mb, expected):
    assert folder_artist(credit, mb) == expected


@pytest.mark.parametrize(
    "band,mb",
    [
        ("Harold Melvin & The Blue Notes", "Harold Melvin & The Blue Notes"),
        ("Jr. Walker & The All Stars", "Jr. Walker & The All Stars"),
        ("Sly & The Family Stone", None),
        ("Lucky Millinder & His Orchestra", None),
        ("Simon & Garfunkel", "Simon & Garfunkel"),
        ("Sam & Dave", "Sam & Dave"),
        ("Ike & Tina Turner", "Ike & Tina Turner"),
        ("Hall & Oates", None),
        ("The Beatles", None),
        # Grey, 2026-10-11: filed under "C". A single initial is no artist.
        ("C & C Music Factory", None),
        ("C. & C. Music Factory", None),
    ],
)
def test_a_band_is_never_taken_apart(band, mb):
    assert folder_artist(band, mb) == band


def test_musicbrainz_agreement_outranks_every_other_rule():
    """A resolved MB name means one entity, whatever the string looks like."""
    assert folder_artist("Ike & Tina Turner", "Ike & Tina Turner") == "Ike & Tina Turner"


def test_a_single_word_tail_is_never_split():
    """Hall & Oates has no MusicBrainz entry here and must still survive."""
    assert folder_artist("Hall & Oates", None) == "Hall & Oates"


def test_the_result_still_sorts():
    """Whatever comes out is still fed through sort_form for the path."""
    assert sort_form(folder_artist("Johnny Mathis & Deniece Williams", None)) == "Johnny Mathis"
    assert sort_form(folder_artist("The Beatles", None)) == "Beatles, The"


def test_empty_and_odd_input_is_returned_unchanged():
    for odd in ("", "&", " & ", "Artist &"):
        assert folder_artist(odd, None) == odd


# ── a comma-separated credit list files under its lead artist ──────────────
#
# "Billie Holiday, Sy Oliver & His Orchestra" is not a band. Browsing by
# artist folder, it belongs under Billie Holiday; the tag keeps the full
# credit. Added 2026-09-23, measured over all 2,678 catalogue artists.


def test_a_backed_credit_files_under_the_lead():
    assert folder_artist("Billie Holiday, Sy Oliver & His Orchestra") == "Billie Holiday"
    assert folder_artist("Billie Holiday, John Simmons & His Orchestra") == "Billie Holiday"
    assert folder_artist("Janis Joplin, Big Brother & The Holding Company") == "Janis Joplin"


def test_a_credit_list_with_an_ampersand_is_not_a_band_name():
    """Nelly, Paul Wall, Ali & Gipp is a credit list, not Earth, Wind & Fire:
    the Gipp credit must not protect it from filing under Nelly."""
    assert folder_artist("Nelly, Paul Wall, Ali & Gipp") == "Nelly"


def test_a_band_whose_own_name_has_commas_is_never_taken_apart():
    # The head is a single word in every one of these, which is what tells a
    # member list from a backing credit.
    for band in ("Earth, Wind & Fire", "Crosby, Stills & Nash", "Blood, Sweat & Tears"):
        assert folder_artist(band) == band


def test_sort_form_is_not_a_credit_list():
    # "Rolling Stones, The" must not become "Rolling Stones" -- that would
    # split one artist across two folders, which is the bug this guards.
    for sorted_name in ("Rolling Stones, The", "Thermals, The", "Healing, The"):
        assert folder_artist(sorted_name) == sorted_name


def test_a_name_suffix_is_not_a_credit_list():
    assert folder_artist("Larry Mullen, Jr") == "Larry Mullen, Jr"


def test_the_feat_rule_is_answered_before_the_comma_rule():
    # Answering the comma first would invent "Gorillaz feat. Asha Puthli".
    assert folder_artist("Gorillaz feat. Asha Puthli, Bobby Womack") == "Gorillaz"


def test_bands_protected_by_the_ampersand_rules_are_still_protected():
    for band in (
        "Hootie & The Blowfish",
        "Bob Marley & The Wailers",
        "Benny Goodman & His Orchestra",
        "Simon & Garfunkel",
    ):
        assert folder_artist(band) == band


def test_a_full_name_before_the_ampersand_still_splits():
    """The initial rule must not protect real duets."""
    assert folder_artist("Johnny Mathis & Deniece Williams") == "Johnny Mathis"
    assert folder_artist("Cher & Gregg Allman") == "Cher"
