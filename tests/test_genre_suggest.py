"""`musaeus genre-suggest` (Grey, 2026-10-11): MusicBrainz and Wikipedia
suggest, Grey decides, MasterLaw changes only for the rows Grey approved."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from musaeus import genre_suggest as gs
from musaeus import network_policy
from musaeus.canon.genre_law import GenreLaw
from musaeus.db import ensure_columns, open_db, upsert_archive
from musaeus.network_policy import NetworkPolicy

WIKITEXT = """{{Infobox musical artist
| name = Fleetwood Mac
| genre = {{hlist|[[Rock music|Rock]]|[[pop rock]]|[[blues rock]]<ref>{{cite web|url=x}}</ref>|<!-- not this -->[[soft rock]]}}
| years_active = 1967–present
}}
'''Fleetwood Mac''' are a band."""

FLATLIST = """{{Infobox musical artist
| genre       = {{flatlist|
* [[Folk music|Folk]]
* [[folk rock]]
* [[Singer-songwriter]]
}}
| label = Elektra
}}"""


@pytest.fixture
def vocab(tmp_path: Path) -> gs.Vocabulary:
    allowed = tmp_path / "Genre_Allowed.txt"
    allowed.write_text(
        "# vocabulary\nRock\nPop\nFolk\nFolk Rock\nSoft Rock\nBlues Rock\nSinger-Songwriter\n"
        "R&B/Funk/Soul\nClassic Pop\nClassical\n",
        encoding="utf-8",
    )
    mapping = tmp_path / "Genre_Canonical_Map.txt"
    mapping.write_text("pop rock => Pop\nsoul => R&B/Funk/Soul\n", encoding="utf-8")
    return gs.Vocabulary(allowed, mapping)


class TestTheInfobox:
    def test_an_hlist_with_links_refs_and_comments(self):
        assert gs.infobox_genres(WIKITEXT) == ["Rock", "pop rock", "blues rock", "soft rock"]

    def test_a_flatlist(self):
        assert gs.infobox_genres(FLATLIST) == ["Folk", "folk rock", "Singer-songwriter"]

    def test_no_genre_field(self):
        assert gs.infobox_genres("{{Infobox person\n| name = X\n}}") == []


class TestTheVocabulary:
    def test_exact_and_mapped_in_any_case(self, vocab):
        assert vocab.resolve("rock") == "Rock"
        assert vocab.resolve("Rock music") == "Rock"
        assert vocab.resolve("POP ROCK") == "Pop"
        assert vocab.resolve("singer songwriter") == "Singer-Songwriter"

    def test_never_a_fuzzy_guess(self, vocab):
        # GenreCanon would fuzz "art pop" toward "Pop"; a suggestion must not.
        assert vocab.resolve("art pop") is None
        assert vocab.resolve("rocks") is None

    def test_a_typed_genre_is_written_as_listed(self, vocab):
        assert vocab.canonical("folk rock") == "Folk Rock"
        assert vocab.canonical("Folk Rokc") is None


class TestOneSuggestion:
    def test_both_agree(self, vocab):
        s = gs.suggest(
            gs.Found(musicbrainz=[("rock", 9), ("pop rock", 3)], wikipedia=["Rock"]), vocab
        )
        assert (s.genre, s.agreement) == ("Rock", "both agree")

    def test_they_differ_and_both_are_shown(self, vocab):
        s = gs.suggest(gs.Found(musicbrainz=[("pop rock", 5)], wikipedia=["Rock"]), vocab)
        assert (s.genre, s.agreement) == ("Pop", "differ: Wikipedia says Rock")

    def test_votes_add_up_across_spellings(self, vocab):
        found = gs.Found(musicbrainz=[("rock", 4), ("pop", 3), ("pop rock", 3)])
        assert gs.suggest(found, vocab).genre == "Pop"

    def test_what_does_not_map_is_listed(self, vocab):
        s = gs.suggest(gs.Found(musicbrainz=[("yacht rock", 2)], wikipedia=["Art pop"]), vocab)
        assert s.genre is None and s.unmapped == ["yacht rock", "Art pop"]


COMPOSER_CANON = {
    "johann sebastian bach": "Johann Sebastian Bach",
    "bach": "Johann Sebastian Bach",
    "andrás schiff": "Johann Sebastian Bach",
    "wolfgang amadeus mozart": "Wolfgang Amadeus Mozart",
    "mozart": "Wolfgang Amadeus Mozart",
    "george gershwin": "George Gershwin",
    "marcello": "Alessandro Marcello",
    "vivaldi": "Antonio Vivaldi",
}


class TestComposerSignal:
    def test_an_exact_canonical_name_in_a_credit_signals_classical(self):
        got = gs.composer_classical_signal(
            ["Khatia Buniatishvili, Wolfgang Amadeus Mozart, Academy Of St Martin In The Fields"],
            [],
            COMPOSER_CANON,
        )
        assert got == "exact canonical composer name (Wolfgang Amadeus Mozart)"

    def test_a_canonical_value_with_no_self_entry_still_counts(self):
        got = gs.composer_classical_signal(["Alessandro Marcello"], [], COMPOSER_CANON)
        assert got == "exact canonical composer name (Alessandro Marcello)"

    def test_short_variants_and_performer_aliases_do_not_signal(self):
        assert gs.composer_classical_signal(["Bach"], [], COMPOSER_CANON) is None
        assert gs.composer_classical_signal(["András Schiff"], ["Prelude"], COMPOSER_CANON) is None
        assert (
            gs.composer_classical_signal(["Franz Liszt Chamber Orchestra"], [], COMPOSER_CANON)
            is None
        )

    def test_a_catalogue_number_in_a_title_signals_classical(self):
        assert gs.composer_classical_signal([], ["Mass in B Minor, BWV 232"], COMPOSER_CANON) == (
            "composer catalogue number (Johann Sebastian Bach)"
        )
        assert gs.composer_classical_signal(
            [], ["Concerto for 2 Mandolins, RV 532"], COMPOSER_CANON
        ) == "composer catalogue number (Antonio Vivaldi)"
        assert gs.composer_classical_signal([], ["Keyboard Sonata, K. 1"], COMPOSER_CANON) is None

    def test_a_catalogue_number_needs_no_canon_file(self):
        assert gs.composer_classical_signal([], ["Mass, BWV 232"], {}) == (
            "composer catalogue number (Johann Sebastian Bach)"
        )

    def test_an_exact_canonical_title_prefix_signals_classical(self):
        assert gs.composer_classical_signal(
            [], ["Johann Sebastian Bach: Toccata"], COMPOSER_CANON
        ) == "exact canonical composer name (Johann Sebastian Bach)"
        assert (
            gs.composer_classical_signal([], ["Mozart: Piano Sonata"], COMPOSER_CANON) is None
        )


def _write_canon(tmp_path: Path) -> None:
    lines = [f"{variant}\t{canonical}" for variant, canonical in COMPOSER_CANON.items()]
    (tmp_path / "Composer_Canon.tsv").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _db(tmp_path: Path):
    conn = open_db(tmp_path / "m.db")
    ensure_columns(conn, (("mb_artist_id", "TEXT"), ("mb_artist_name", "TEXT")))
    rows = [
        ("Fleetwood Mac", "mbid-fm", 3),
        ("Judy Collins", None, 2),
        ("Carole King", "mbid-ck", 1),
        ("Carole King, James Taylor", None, 1),  # a credit: follows its lead
    ]
    n = 0
    for artist, mbid, songs in rows:
        for _ in range(songs):
            n += 1
            upsert_archive(conn, {"file_path": f"/m/{n}.m4a", "status": "CATALOGUED",
                                  "artist": artist, "title": f"t{n}"})  # fmt: skip
            conn.execute(
                "UPDATE archive SET mb_artist_id = ? WHERE file_path = ?", (mbid, f"/m/{n}.m4a")
            )
    conn.commit()
    return conn


def _law(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "MasterLaw.csv"
    p.write_bytes(text.encode("utf-8"))
    return p


ANSWERS = {
    "Fleetwood Mac": gs.Found("mbid-fm", [("soft rock", 6), ("rock", 2)], ["Rock", "soft rock"]),
    "Judy Collins": gs.Found("mbid-jc", [("folk", 7)], ["Folk"]),
    "Carole King": gs.Found("mbid-ck", [("pop", 3)], ["Pop", "soft rock"]),
}


def _read(sheet: Path) -> list[dict]:
    with open(sheet, encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


class TestGenerate:
    def test_the_sheet_holds_only_what_differs_from_the_law(self, tmp_path, vocab):
        conn = _db(tmp_path)
        law = GenreLaw(_law(tmp_path, "artist,genre\r\nFleetwood Mac,Rock\r\nCarole King,Pop\r\n"))
        asked: list[tuple[str, str | None]] = []

        def lookup(artist, mbid):
            asked.append((artist, mbid))
            return ANSWERS[artist]

        sheet = tmp_path / "Desktop" / "sheet.csv"
        rep = gs.generate(conn, law, vocab, tmp_path / "cache.json", sheet, lookup=lookup)

        assert sorted(asked) == [("Carole King", "mbid-ck"), ("Fleetwood Mac", "mbid-fm"),
                                 ("Judy Collins", None)]  # fmt: skip
        rows = {r["artist"]: r for r in _read(sheet)}
        assert set(rows) == {"Fleetwood Mac", "Judy Collins"}  # Carole King agrees
        assert rows["Fleetwood Mac"]["current_genre"] == "Rock"
        assert rows["Fleetwood Mac"]["suggested_genre"] == "Soft Rock"
        assert rows["Fleetwood Mac"]["agreement"] == "differ: Wikipedia says Rock"
        assert rows["Judy Collins"]["current_genre"] == ""
        assert rows["Judy Collins"]["suggested_genre"] == "Folk"
        assert all(r["approve"] == "" for r in rows.values()), "nothing comes pre-approved"
        assert (rep.agree_with_law, rep.rows) == (1, 2)

    def test_a_second_run_asks_nobody(self, tmp_path, vocab):
        conn = _db(tmp_path)
        law = GenreLaw(_law(tmp_path, "artist,genre\r\n"))
        cache = tmp_path / "cache.json"
        gs.generate(conn, law, vocab, cache, tmp_path / "a.csv", lookup=lambda a, m: ANSWERS[a])

        def no_network(artist, mbid):
            raise AssertionError(f"asked again for {artist}")

        rep = gs.generate(conn, law, vocab, cache, tmp_path / "b.csv", lookup=no_network)
        assert (rep.asked, rep.from_cache) == (0, 3)
        assert _read(tmp_path / "a.csv") == _read(tmp_path / "b.csv")

    def test_no_answer_is_not_remembered(self, tmp_path, vocab):
        conn = _db(tmp_path)
        law = GenreLaw(_law(tmp_path, "artist,genre\r\n"))

        def down(artist, mbid):
            raise gs.LookupUnavailable("timeout")

        rep = gs.generate(conn, law, vocab, tmp_path / "c.json", tmp_path / "s.csv", lookup=down)
        assert (rep.unavailable, rep.asked) == (3, 0)
        assert gs._load_cache(tmp_path / "c.json") == {}

    def test_it_never_writes_the_catalogue(self, tmp_path, vocab):
        conn = _db(tmp_path)
        before = conn.execute("SELECT * FROM archive ORDER BY file_path").fetchall()
        law = GenreLaw(_law(tmp_path, "artist,genre\r\n"))
        gs.generate(conn, law, vocab, tmp_path / "c.json", tmp_path / "s.csv",
                    lookup=lambda a, m: ANSWERS[a])  # fmt: skip
        assert conn.execute("SELECT * FROM archive ORDER BY file_path").fetchall() == before


def _composer_db(tmp_path: Path):
    conn = open_db(tmp_path / "m.db")
    rows = [
        ("Johann Sebastian Bach", "Toccata in D Minor"),
        ("Khatia Buniatishvili, Wolfgang Amadeus Mozart", "Piano Concerto No. 20"),
        ("András Schiff", "Prelude"),
        ("George Gershwin", "Love Is Here To Stay"),
        ("Sir Neville Marriner", "Jesu, Joy of Man's Desiring, BWV 147"),
    ]
    for n, (artist, title) in enumerate(rows, 1):
        upsert_archive(conn, {"file_path": f"/m/{n}.m4a", "status": "CATALOGUED",
                              "artist": artist, "title": title})  # fmt: skip
    conn.commit()
    return conn


def test_composer_signal_proposes_classical_and_masterlaw_keeps_its_exception(tmp_path, vocab):
    _write_canon(tmp_path)
    conn = _composer_db(tmp_path)
    law = GenreLaw(_law(tmp_path, "artist,genre\r\nGeorge Gershwin,Jazz\r\n"))
    answers = {
        "Johann Sebastian Bach": gs.Found(musicbrainz=[("pop", 3)], wikipedia=["Pop"]),
        "Khatia Buniatishvili": gs.Found(musicbrainz=[("pop", 3)]),
        "András Schiff": gs.Found(musicbrainz=[("rock", 3)], wikipedia=["Rock"]),
        "George Gershwin": gs.Found(musicbrainz=[("classical", 9)], wikipedia=["Classical"]),
        "Sir Neville Marriner": gs.Found(),
    }
    asked: list[str] = []

    def lookup(artist, mbid):
        asked.append(artist)
        return answers[artist]

    sheet = tmp_path / "s.csv"
    rep = gs.generate(
        conn, law, vocab, tmp_path / "c.json", sheet, lookup=lookup
    )
    rows = {r["artist"]: r for r in _read(sheet)}

    assert rows["Johann Sebastian Bach"]["suggested_genre"] == "Classical"
    assert rows["Johann Sebastian Bach"]["agreement"] == (
        "composer canon: exact canonical composer name (Johann Sebastian Bach)"
    )
    assert rows["Khatia Buniatishvili"]["suggested_genre"] == "Classical"
    assert "Wolfgang Amadeus Mozart" in rows["Khatia Buniatishvili"]["agreement"]
    assert rows["Sir Neville Marriner"]["suggested_genre"] == "Classical"
    assert "catalogue number" in rows["Sir Neville Marriner"]["agreement"]

    assert rows["András Schiff"]["suggested_genre"] == "Rock", "performer alias is not a composer"
    assert "George Gershwin" not in rows and "George Gershwin" not in asked
    assert rep.composer_law_kept == 1 and rep.rows == 4
    assert law.genre_for("George Gershwin") == "Jazz"
    assert all(r["approve"] == "" for r in rows.values())


def test_a_composer_signal_survives_an_unavailable_lookup(tmp_path, vocab):
    _write_canon(tmp_path)
    conn = open_db(tmp_path / "m.db")
    for n, (artist, title) in enumerate(
        [("Johann Sebastian Bach", "Toccata in D Minor"), ("Judy Collins", "Both Sides Now")], 1
    ):
        upsert_archive(conn, {"file_path": f"/m/{n}.m4a", "status": "CATALOGUED",
                              "artist": artist, "title": title})  # fmt: skip
    conn.commit()
    law = GenreLaw(_law(tmp_path, "artist,genre\r\n"))

    def down(artist, mbid):
        raise gs.LookupUnavailable("offline")

    sheet = tmp_path / "s.csv"
    rep = gs.generate(conn, law, vocab, tmp_path / "c.json", sheet, lookup=down)
    rows = {r["artist"]: r for r in _read(sheet)}

    assert set(rows) == {"Johann Sebastian Bach"}
    assert rows["Johann Sebastian Bach"]["suggested_genre"] == "Classical"
    assert "composer canon" in rows["Johann Sebastian Bach"]["agreement"]
    assert rows["Johann Sebastian Bach"]["notes"] == (
        "lookup unavailable; composer canon signal only"
    )
    assert rep.unavailable == 2 and rep.asked == 0 and rep.rows == 1


def test_every_lookup_asks_the_gateway(monkeypatch):
    def no_transport(*a, **k):
        raise AssertionError("urlopen was called under LOCAL_ONLY")

    monkeypatch.setattr(gs, "urlopen", no_transport)
    monkeypatch.setattr(gs, "_MB_PAUSE_S", 0)
    with (
        network_policy.policy(NetworkPolicy.LOCAL_ONLY) as gateway,
        pytest.raises(gs.LookupUnavailable),
    ):
        gs.look_up("Fleetwood Mac", "mbid-fm")
    assert gateway.denials, "the lookup never asked the gateway"


LAW = 'artist,genre\r\nFleetwood Mac,Rock\r\n"Crosby, Stills & Nash",Folk Rock\r\nThe Byrds,Folk Rock\r\n'


def _sheet(tmp_path: Path, rows: list[dict]) -> Path:
    p = tmp_path / "sheet.csv"
    with open(p, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=gs.SHEET_FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in gs.SHEET_FIELDS})
    return p


class TestApply:
    def test_only_approved_rows_change_and_the_rest_stays_byte_for_byte(self, tmp_path, vocab):
        law = _law(tmp_path, LAW)
        sheet = _sheet(tmp_path, [
            {"approve": "yes", "artist": "Fleetwood Mac", "suggested_genre": "Soft Rock"},
            {"approve": "", "artist": "Byrds, The", "suggested_genre": "Rock"},
            {"approve": "y", "artist": "Judy Collins", "suggested_genre": "folk"},
        ])  # fmt: skip

        res = gs.apply(sheet, law, vocab)

        assert res.changed == [("Fleetwood Mac", "Rock", "Soft Rock")]
        assert res.added == [("Judy Collins", "Folk")]
        assert law.read_bytes() == (
            b'artist,genre\r\nFleetwood Mac,Soft Rock\r\n"Crosby, Stills & Nash",Folk Rock\r\n'
            b"The Byrds,Folk Rock\r\nJudy Collins,Folk\r\n"
        )
        assert res.backup is not None and res.backup.read_bytes() == LAW.encode()
        assert sorted(p.name for p in tmp_path.iterdir() if p.name.endswith(".part")) == []

    def test_an_article_form_finds_its_row(self, tmp_path, vocab):
        law = _law(tmp_path, LAW)
        sheet = _sheet(
            tmp_path, [{"approve": "yes", "artist": "Byrds, The", "suggested_genre": "Rock"}]
        )
        res = gs.apply(sheet, law, vocab)
        assert res.changed == [("The Byrds", "Folk Rock", "Rock")] and res.added == []

    def test_an_approved_separator_keeps_the_laws_spelling(self, tmp_path, vocab):
        """Sanitize writes "/" as "-", so "R&B-Funk-Soul" and "R&B/Funk/Soul"
        are one genre. The law is the authority on spelling; approving the
        vocabulary's form must not rewrite the law's."""
        law = _law(tmp_path, "artist,genre\r\nFleetwood Mac,R&B-Funk-Soul\r\n")
        sheet = _sheet(
            tmp_path,
            [{"approve": "yes", "artist": "Fleetwood Mac", "suggested_genre": "R&B/Funk/Soul"}],
        )
        res = gs.apply(sheet, law, vocab)
        assert law.read_bytes() == b"artist,genre\r\nFleetwood Mac,R&B-Funk-Soul\r\n"
        assert res.changed == [] and res.added == []

    def test_a_genuine_change_is_written_while_a_separator_row_is_left(self, tmp_path, vocab):
        """One real change forces the write, so the read-back check runs for
        every marked row -- including the one deliberately left as spelled."""
        law = _law(
            tmp_path,
            "artist,genre\r\nFleetwood Mac,R&B-Funk-Soul\r\nJudy Collins,Folk\r\n",
        )
        sheet = _sheet(
            tmp_path,
            [
                {"approve": "yes", "artist": "Fleetwood Mac", "suggested_genre": "R&B/Funk/Soul"},
                {"approve": "yes", "artist": "Judy Collins", "suggested_genre": "Pop"},
            ],
        )
        res = gs.apply(sheet, law, vocab)
        assert res.changed == [("Judy Collins", "Folk", "Pop")]
        assert law.read_bytes() == (
            b"artist,genre\r\nFleetwood Mac,R&B-Funk-Soul\r\nJudy Collins,Pop\r\n"
        )

    @pytest.mark.parametrize(
        ("typed", "why"), [("Folk Rokc", "not in Genre_Allowed"), ("", "no genre")]
    )
    def test_a_misspelt_or_blank_genre_is_refused(self, tmp_path, vocab, typed, why):
        law = _law(tmp_path, LAW)
        sheet = _sheet(
            tmp_path, [{"approve": "yes", "artist": "Fleetwood Mac", "suggested_genre": typed}]
        )
        res = gs.apply(sheet, law, vocab)
        assert res.refused and why in res.refused[0]
        assert law.read_bytes() == LAW.encode() and res.backup is None

    def test_a_dry_run_writes_nothing(self, tmp_path, vocab):
        law = _law(tmp_path, LAW)
        sheet = _sheet(
            tmp_path, [{"approve": "yes", "artist": "Fleetwood Mac", "suggested_genre": "Pop"}]
        )
        before = sorted(p.name for p in tmp_path.iterdir())
        res = gs.apply(sheet, law, vocab, dry_run=True)
        assert res.changed == [("Fleetwood Mac", "Rock", "Pop")]
        assert law.read_bytes() == LAW.encode()
        assert sorted(p.name for p in tmp_path.iterdir()) == before


# ── Pre-merge review of #188 ─────────────────────────────────────────────────


class TestReviewOf188:
    def test_a_marked_sheet_is_never_written_over(self, tmp_path, vocab):
        conn = _db(tmp_path)
        law = GenreLaw(_law(tmp_path, "artist,genre\r\n"))
        sheet = tmp_path / "sheet.csv"
        sheet.write_bytes(b"approve,artist\r\nyes,Judy Collins\r\n")
        with pytest.raises(FileExistsError):
            gs.generate(
                conn, law, vocab, tmp_path / "c.json", sheet, lookup=lambda a, m: ANSWERS[a]
            )
        assert sheet.read_bytes() == b"approve,artist\r\nyes,Judy Collins\r\n"

    def test_it_stops_asking_when_nothing_answers(self, tmp_path, vocab, monkeypatch):
        conn = _db(tmp_path)
        for n in range(20):
            upsert_archive(conn, {"file_path": f"/x/{n}.m4a", "status": "CATALOGUED",
                                  "artist": f"Act {n:02d}", "title": "t"})  # fmt: skip
        conn.commit()
        law = GenreLaw(_law(tmp_path, "artist,genre\r\n"))
        calls: list[str] = []

        def down(artist, mbid):
            calls.append(artist)
            raise gs.LookupUnavailable("no route to host")

        rep = gs.generate(conn, law, vocab, tmp_path / "c.json", tmp_path / "s.csv", lookup=down)
        assert len(calls) == gs._GIVE_UP_AFTER and rep.gave_up

    def test_a_failed_try_counts_toward_the_limit(self, tmp_path, vocab):
        conn = _db(tmp_path)
        law = GenreLaw(_law(tmp_path, "artist,genre\r\n"))
        calls: list[str] = []

        def down(artist, mbid):
            calls.append(artist)
            raise gs.LookupUnavailable("timeout")

        gs.generate(conn, law, vocab, tmp_path / "c.json", tmp_path / "s.csv", limit=2, lookup=down)
        assert len(calls) == 2

    def test_a_lead_known_only_from_credits_is_asked_about(self, tmp_path):
        conn = open_db(tmp_path / "m.db")
        upsert_archive(conn, {"file_path": "/m/1.m4a", "status": "CATALOGUED",
                              "artist": "Tony Orlando, Dawn", "title": "Knock Three Times"})  # fmt: skip
        conn.commit()
        assert gs.catalogue_acts(conn) == [("Tony Orlando", None, 1)]

    def test_a_name_search_miss_is_not_remembered(self, tmp_path, vocab):
        conn = _db(tmp_path)
        law = GenreLaw(_law(tmp_path, "artist,genre\r\n"))
        miss = gs.Found(note=gs.NOT_FOUND)
        gs.generate(
            conn, law, vocab, tmp_path / "c.json", tmp_path / "s.csv", lookup=lambda a, m: miss
        )
        assert gs._load_cache(tmp_path / "c.json") == {}

    def test_an_exact_genre_beats_an_old_map_rule(self, tmp_path):
        allowed = tmp_path / "a.txt"
        allowed.write_text("Doo Wop\nRock N'Roll\n", encoding="utf-8")
        mapping = tmp_path / "m.txt"
        mapping.write_text("doo-wop => Rock N'Roll\nkaraoke => Karaoke\n", encoding="utf-8")
        v = gs.Vocabulary(allowed, mapping)
        assert v.resolve("doo-wop") == "Doo Wop"
        assert v.resolve("karaoke") is None, "a map target outside the vocabulary is no suggestion"

    @pytest.mark.parametrize(
        ("wikitext", "want"),
        [
            ("{{Infobox musical artist\n| genre = {{hlist\n | [[Rock music|Rock]]\n | [[pop music|pop]]\n}}\n"
             "| label = X\n}}", ["Rock", "pop"]),
            ("{{Infobox musical artist\n| name = X\n| genre = [[Folk music|Folk]], [[country music|country]]}}",
             ["Folk", "country"]),
            ("{{Infobox musical artist\n| genre = {{nowrap|[[Soul music|Soul]]}}{{citation needed|date=May 2020}}, "
             "[[funk]]{{sfn|Smith|2001}}{{efn|Called rock by some}}\n| label = X\n}}", ["Soul", "funk"]),
        ],
    )  # fmt: skip
    def test_infobox_layouts(self, wikitext, want):
        assert gs.infobox_genres(wikitext) == want

    def test_a_masterlaw_not_in_crlf_is_refused(self, tmp_path, vocab):
        law = _law(tmp_path, "artist,genre\nFleetwood Mac,Rock\n")
        sheet = _sheet(
            tmp_path, [{"approve": "yes", "artist": "Fleetwood Mac", "suggested_genre": "Pop"}]
        )
        with pytest.raises(ValueError, match="CRLF"):
            gs.apply(sheet, law, vocab)
        assert law.read_bytes() == b"artist,genre\nFleetwood Mac,Rock\n"

    def test_a_busy_service_is_asked_once_more(self, monkeypatch):
        import io
        import urllib.error

        answers: list = [urllib.error.HTTPError("u", 503, "busy", {}, None), b'{"ok": 1}']

        def fake(req, timeout):
            a = answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return io.BytesIO(a)

        monkeypatch.setattr(gs, "urlopen", fake)
        monkeypatch.setattr(gs, "_BUSY_WAIT_S", 0)
        with network_policy.policy(NetworkPolicy.ALLOWED):
            assert gs._get_json(
                "https://musicbrainz.org/ws/2/x", "https://musicbrainz.org/ws/2"
            ) == {"ok": 1}


def test_a_finer_pop_genre_grey_chose_stays_off_the_sheet(tmp_path, vocab):
    """Grey, 2026-10-11: the sources say "pop", never "classic pop"; Grey's
    finer genre stands and the act is not put on the sheet."""
    conn = _db(tmp_path)
    law = GenreLaw(
        _law(tmp_path, "artist,genre\r\nCarole King,Classic Pop\r\nJudy Collins,Classic Pop\r\n")
    )
    sheet = tmp_path / "s.csv"
    rep = gs.generate(conn, law, vocab, tmp_path / "c.json", sheet, lookup=lambda a, m: ANSWERS[a])
    rows = {r["artist"] for r in _read(sheet)}
    assert "Carole King" not in rows and rep.finer_kept == 1
    assert "Judy Collins" in rows, "a different genre (Folk) is still shown"


# ── After the first full run (2026-10-12): 185 Wikipedia 429s ───────────────


def test_a_wikipedia_refusal_keeps_the_musicbrainz_answer(monkeypatch):
    import io
    import json
    import urllib.error

    mb = {"genres": [{"name": "folk", "count": 3}],
          "relations": [{"type": "wikipedia", "url": {"resource": "https://en.wikipedia.org/wiki/Judy_Collins"}}]}  # fmt: skip

    def fake(req, timeout):
        if "wikipedia" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)
        return io.BytesIO(json.dumps(mb).encode())

    monkeypatch.setattr(gs, "urlopen", fake)
    for pause in ("_MB_PAUSE_S", "_WIKI_PAUSE_S", "_BUSY_WAIT_S"):
        monkeypatch.setattr(gs, pause, 0)
    with network_policy.policy(NetworkPolicy.ALLOWED):
        found = gs.look_up("Judy Collins", "mbid-jc")
    assert found.musicbrainz == [("folk", 3)] and found.note == gs.WIKI_UNAVAILABLE


def test_an_act_wikipedia_refused_is_shown_but_asked_again(tmp_path, vocab):
    conn = _db(tmp_path)
    law = GenreLaw(_law(tmp_path, "artist,genre\r\n"))
    half = gs.Found("mbid-jc", [("folk", 7)], [], gs.WIKI_UNAVAILABLE)
    gs.generate(conn, law, vocab, tmp_path / "c.json", tmp_path / "s.csv",
                lookup=lambda a, m: half if a == "Judy Collins" else ANSWERS[a])  # fmt: skip
    assert "Judy Collins" in {r["artist"] for r in _read(tmp_path / "s.csv")}
    assert "Judy Collins" not in gs._load_cache(tmp_path / "c.json")


def test_new_only_lists_just_this_runs_acts(tmp_path, vocab):
    conn = _db(tmp_path)
    law = GenreLaw(_law(tmp_path, "artist,genre\r\n"))
    cache = tmp_path / "c.json"
    gs.generate(conn, law, vocab, cache, tmp_path / "first.csv",
                lookup=lambda a, m: (_ for _ in ()).throw(gs.LookupUnavailable("x")) if a == "Judy Collins"
                else ANSWERS[a])  # fmt: skip
    rep = gs.generate(conn, law, vocab, cache, tmp_path / "second.csv", new_only=True,
                      lookup=lambda a, m: ANSWERS[a])  # fmt: skip
    assert [r["artist"] for r in _read(tmp_path / "second.csv")] == ["Judy Collins"]
    assert rep.asked == 1


def test_wikipedia_refusing_again_and_again_stops_the_run(tmp_path, vocab):
    """Pre-merge review of #193: each refusal waits a minute, and a refusal
    still counted as an answer, so the run never gave up."""
    conn = _db(tmp_path)
    for n in range(12):
        upsert_archive(conn, {"file_path": f"/x/{n}.m4a", "status": "CATALOGUED",
                              "artist": f"Act {n:02d}", "title": "t"})  # fmt: skip
    conn.commit()
    law = GenreLaw(_law(tmp_path, "artist,genre\r\n"))
    calls: list[str] = []

    def refused(artist, mbid):
        calls.append(artist)
        return gs.Found("mbid", [("folk", 1)], [], gs.WIKI_UNAVAILABLE)

    rep = gs.generate(conn, law, vocab, tmp_path / "c.json", tmp_path / "s.csv", lookup=refused)
    assert (
        len(calls) == gs._GIVE_UP_AFTER
        and rep.gave_up
        and rep.wiki_unavailable == gs._GIVE_UP_AFTER
    )


@pytest.mark.parametrize("after", ["²", "Wed, 21 Oct 2026 07:28:00 GMT", " 7 ", "-3"])
def test_an_odd_retry_after_never_stops_the_run(monkeypatch, after):
    import io
    import urllib.error
    from email.message import Message

    hdrs = Message()
    hdrs["Retry-After"] = after
    answers: list = [urllib.error.HTTPError("u", 429, "slow down", hdrs, None), b'{"ok": 1}']

    def fake(req, timeout):
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return io.BytesIO(a)

    monkeypatch.setattr(gs, "urlopen", fake)
    monkeypatch.setattr(gs.time, "sleep", lambda s: None)
    with network_policy.policy(NetworkPolicy.ALLOWED):
        assert gs._get_json(
            "https://en.wikipedia.org/w/api.php", "https://en.wikipedia.org/w/api.php"
        ) == {"ok": 1}
