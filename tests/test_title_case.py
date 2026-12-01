"""One ruling on album capitalisation, so the library stops filing an album twice.

Grey, 2026-09-16: "can we set a standard on At vs at, i like at."

28 case-duplicate album folders per tier -- "Back in Black" beside "Back In
Black" -- which on a folder-browsed library is two albums and in the car is
two entries. Merging needs an answer to "which spelling is right", and the
answer has to live in one place.
"""

from __future__ import annotations

import pytest

from musaeus.title_case import MINOR_WORDS, album_title_case


class TestGreysRule:
    @pytest.mark.parametrize(
        "given,wanted",
        [
            ("Back In Black", "Back in Black"),
            ("Highway To Hell", "Highway to Hell"),
            ("Eat To the Beat", "Eat to the Beat"),
            ("Toys In the Attic", "Toys in the Attic"),
            ("Eye In The Sky", "Eye in the Sky"),
            ("Scenes From The Southside", "Scenes from the Southside"),
        ],
    )
    def test_a_minor_word_inside_the_title_is_lowercased(self, given, wanted):
        assert album_title_case(given) == wanted

    def test_an_already_correct_title_is_unchanged(self):
        assert album_title_case("Back in Black") == "Back in Black"

    def test_it_is_idempotent(self):
        once = album_title_case("Back In Black")
        assert album_title_case(once) == once

    def test_an_all_lowercase_title_is_fixed(self):
        assert album_title_case("magical mystery tour") == "Magical Mystery Tour"


class TestTheEndsAlwaysKeepTheirCapital:
    def test_a_minor_word_first_is_capitalised(self):
        assert album_title_case("the wall") == "The Wall"

    def test_a_minor_word_last_is_capitalised(self):
        """ "The Best Of" must not end on a lowercase "of"."""
        assert album_title_case("The Best Of") == "The Best Of"

    def test_a_minor_word_after_a_dash_starts_a_new_phrase(self):
        assert (
            album_title_case("Live 1964 - Concert At Philharmonic Hall")
            == "Live 1964 - Concert at Philharmonic Hall"
        )


class TestWhatItMustNotTouch:
    """Blind .title() is what produced half the mess this fixes."""

    @pytest.mark.parametrize(
        "name",
        ["Born in the U.S.A", "R.E.M. Live", "ABBA Gold", "CCR Chronicle", "MTV Unplugged"],
    )
    def test_an_acronym_survives(self, name):
        assert album_title_case(name) == name

    @pytest.mark.parametrize(
        "name", ["McCartney", "DeBarge Anthology", "MacArthur Park", "O'Brien Live"]
    )
    def test_an_interior_capital_survives(self, name):
        """Mccartney is wrong and looks careless."""
        assert album_title_case(name) == name

    @pytest.mark.parametrize(
        "name", ["Blink-182 Greatest", "The Bootleg Series, Vol. 6", "1984", "Sgt. Pepper"]
    )
    def test_anything_with_a_digit_is_left_alone(self, name):
        assert album_title_case(name) == name

    def test_so_keeps_its_capital(self):
        """ "so" is a conjunction in "and so to bed" and an adverb in "She's So
        Unusual", and nothing here can tell them apart. It is deliberately not
        a minor word, which is right for the album the library holds."""
        assert "so" not in MINOR_WORDS
        assert album_title_case("She's so Unusual") == "She's So Unusual"


class TestItDoesNotMangleSpacing:
    def test_original_spacing_is_reproduced(self):
        assert album_title_case("A  B") == "A  B"

    @pytest.mark.parametrize("value", ["", "   ", None])
    def test_empty_input_is_returned_as_given(self, value):
        assert album_title_case(value) == value

    def test_punctuation_only_is_untouched(self):
        assert album_title_case("!!!") == "!!!"

    def test_a_bracketed_word_is_still_cased(self):
        assert album_title_case("greatest hits (live)") == "Greatest Hits (Live)"


class TestGuardsBeforeItCanBeTheAlbumRule:
    """Grey said yes to title case for albums on 2026-12-01.

    Before the rule can be switched on, three shapes had to be measured. Over
    the live catalogue, 1,362 albums would change: 1,306 were a clean lowering
    of a minor word, and 56 were wrong -- every one of them one of these
    three shapes. Each test below fails on the code that shipped before this.
    """

    def test_a_word_that_starts_with_an_apostrophe_is_never_recased(self):
        # 'n and 'til are contractions, not words to capitalise: "All 'N All"
        # is not a spelling anyone released.
        assert album_title_case("All 'n All") == "All 'n All"
        assert album_title_case("American Stars 'n Bars") == "American Stars 'n Bars"
        assert album_title_case("(Pronounced 'lĕh-'nérd 'skin-'nérd)") == (
            "(Pronounced 'lĕh-'nérd 'skin-'nérd)"
        )
        # The minor words around them still follow the rule.
        assert (
            album_title_case("Dance 'til Quarter To Three With U.S. Bonds")
            == "Dance 'til Quarter to Three with U.S. Bonds"
        )

    def test_a_credit_join_is_left_exactly_as_written(self):
        assert album_title_case("Duets (feat. Orion)") == "Duets (feat. Orion)"
        assert (
            album_title_case(
                "Day After Day (feat. Ian Anderson, Terry Reid & Manchester String Quartet) - Single"
            )
            == "Day After Day (feat. Ian Anderson, Terry Reid & Manchester String Quartet) - Single"
        )

    def test_a_parenthetical_is_its_own_phrase(self):
        # Its first and last words keep their capitals, so "(The)" stays a
        # title reference rather than becoming prose.
        assert album_title_case("Clash (The) - Singles") == "Clash (The) - Singles"
        assert (
            album_title_case("All I Could Do Was Cry (The Argo Singles)")
            == "All I Could Do Was Cry (The Argo Singles)"
        )
        assert (
            album_title_case("(Sittin' On) The Dock Of The Bay")
            == "(Sittin' On) The Dock of the Bay"
        )

    def test_the_rule_still_lowers_the_minor_words_around_them(self):
        assert album_title_case("Toys In The Attic") == "Toys in the Attic"
        assert album_title_case("Back In Black") == "Back in Black"


class TestAHyphenatedCompoundIsOneWord:
    """A hyphen glued to both neighbours never splits a title into words.

    Measured over the live catalogue on 2026-12-01: treating a glued hyphen as
    a phrase break shouted the second half of twelve albums ("Five-A-Side",
    "Son-Of-A Preacher Man", "Sing-A-Longs"), and re-casing an unbroken
    spelled-out word turned "L-o-v-e" into "L-O-V-E". There is no safe rule
    for the inside of a compound, so the whole word is left as written.
    """

    @pytest.mark.parametrize(
        "name",
        [
            "Five-a-Side",
            "L-o-v-e",
            "O-o-h Child / Dear Prudence",
            "Son-of-a Preacher Man",
            "The Times They Are A-Changin'",
            "Voulez-vous",
            "Rock-A-Hula Baby",
        ],
    )
    def test_it_is_left_exactly_as_written(self, name):
        assert album_title_case(name) == name

    @pytest.mark.parametrize(
        "given,wanted",
        [
            # The compound keeps its shape; the free-standing minor word still
            # follows the rule.
            ("Sing-A-Longs And Lullabies", "Sing-A-Longs and Lullabies"),
            ("Lesley Gore Sings Of Mixed-Up Hearts", "Lesley Gore Sings of Mixed-Up Hearts"),
            ("Trick-Or-Treaters And Friends", "Trick-Or-Treaters and Friends"),
        ],
    )
    def test_only_the_free_standing_minor_words_follow_the_rule(self, given, wanted):
        assert album_title_case(given) == wanted

    def test_a_hyphen_standing_apart_still_starts_a_phrase(self):
        """The compound guard must not disarm the spaced-hyphen rule."""
        assert (
            album_title_case("Live 1964 - At Philharmonic Hall")
            == "Live 1964 - At Philharmonic Hall"
        )


class TestAQuotationMarksAPhrase:
    """A quoted title inside an album is its own phrase, like a parenthetical.

    Without this, `"The Hunt"` became `"the Hunt"` and `"In Tromba Marina"`
    became `"in Tromba Marina"` -- two albums, measured 2026-12-01.
    """

    def test_the_first_word_inside_quotes_keeps_its_capital(self):
        assert (
            album_title_case('Wolfgang Amadeus Mozart: String Quartets No. 15, K. 421 "The Hunt"')
            == 'Wolfgang Amadeus Mozart: String Quartets No. 15, K. 421 "The Hunt"'
        )

    def test_a_quote_does_not_leak_past_its_closing_mark(self):
        assert album_title_case('The Four Seasons "In Tromba Marina" And More') == (
            'The Four Seasons "In Tromba Marina" and More'
        )


class TestATruncatedWordIsNotAnArticle:
    def test_a_word_with_an_apostrophe_is_not_lowercased_as_a_minor_word(self):
        """ "The Supremes A' Go-Go" is not the article `a`."""
        assert album_title_case("The Supremes A' Go-Go") == "The Supremes A' Go-Go"
