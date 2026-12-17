"""Network album-art sources, and the quality bar they answer to.

AlbumArtStage could only embed a sidecar already on disk -- zero network
calls -- so a file whose folder had no cover.jpg stayed without art for
ever. An earlier note in this project concluded art was blocked on
`mb_release` being empty; that was wrong twice over. iTunes and Last.fm
need no MBID at all, and the Cover Art Archive path works from a
RELEASE-GROUP mbid, which is derived by searching MusicBrainz.
"""

from __future__ import annotations

import io
import struct

import pytest

from musaeus import art_sources as A
from musaeus.art_quality import MIN_EDGE_PX, describe, image_dimensions, is_too_small


def _png(w: int, h: int, pad: int = 20_000) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + b"\x00" * 8 + struct.pack(">II", w, h) + b"\x00" * pad


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


# ── dimensions ────────────────────────────────────────────────────────────────


def test_png_dimensions_are_read_from_the_header():
    assert image_dimensions(_png(600, 400)) == (600, 400)


def test_an_unrecognised_blob_has_no_dimensions():
    assert image_dimensions(b"not an image at all") is None
    assert image_dimensions(b"") is None


def test_too_small_uses_the_longest_edge():
    assert is_too_small(_png(300, 300))
    assert not is_too_small(_png(MIN_EDGE_PX, 100)), "600x100 is wide enough"


def test_unreadable_dimensions_are_not_reported_as_too_small():
    """ "Cannot tell" is not "too small" -- flagging on ignorance would send
    every unusual image for replacement."""
    assert not is_too_small(b"\xff\xd8\xff" + b"\x00" * 30_000)


def test_describe_flags_the_small_ones():
    assert "TOO SMALL" in describe(_png(220, 220))
    assert "TOO SMALL" not in describe(_png(1000, 1000))


# ── source selection ──────────────────────────────────────────────────────────


class TestSourcePreference:
    def test_a_usable_image_short_circuits_the_remaining_sources(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            A, "fetch_itunes", lambda a, b: (calls.append("itunes"), _png(600, 600))[1]
        )
        monkeypatch.setattr(A, "fetch_coverartarchive", lambda a, b: calls.append("caa"))
        monkeypatch.setattr(A, "fetch_lastfm", lambda a, b, k: calls.append("lastfm"))
        blob, src = A.fetch_album_art("Artist", "Album")
        assert src == "itunes"
        assert calls == ["itunes"], "kept asking after a good answer"

    def test_undersized_art_does_not_stop_the_search(self, monkeypatch):
        """A 300x300 from the first source is worse than a 600x600 from the
        second; embedding the small one only moves the file from 'no art' to
        'bad art'."""
        monkeypatch.setattr(A, "fetch_itunes", lambda a, b: _png(300, 300))
        monkeypatch.setattr(A, "fetch_coverartarchive", lambda a, b: _png(1000, 1000))
        monkeypatch.setattr(A, "fetch_lastfm", lambda a, b, k: None)
        blob, src = A.fetch_album_art("Artist", "Album")
        assert src == "coverartarchive"
        assert image_dimensions(blob) == (1000, 1000)

    def test_undersized_art_is_still_returned_when_it_is_all_there_is(self, monkeypatch):
        monkeypatch.setattr(A, "fetch_itunes", lambda a, b: _png(300, 300))
        monkeypatch.setattr(A, "fetch_coverartarchive", lambda a, b: None)
        monkeypatch.setattr(A, "fetch_lastfm", lambda a, b, k: None)
        blob, src = A.fetch_album_art("Artist", "Album")
        assert image_dimensions(blob) == (300, 300), "some art beats no art"

    def test_no_art_anywhere_is_none_not_an_error(self, monkeypatch):
        for n in ("fetch_itunes", "fetch_coverartarchive"):
            monkeypatch.setattr(A, n, lambda *a: None)
        monkeypatch.setattr(A, "fetch_lastfm", lambda *a: None)
        assert A.fetch_album_art("Artist", "Album") is None

    def test_every_source_failing_raises_rather_than_reporting_no_art(self, monkeypatch):
        """Three states, not two. A timeout must not settle a row as
        'this album has no art' -- the same rule as mb_enrich's
        LookupUnavailable."""

        def boom(*a):
            raise A.ArtUnavailable("timeout")

        for n in ("fetch_itunes", "fetch_coverartarchive", "fetch_lastfm"):
            monkeypatch.setattr(A, n, boom)
        with pytest.raises(A.ArtUnavailable):
            A.fetch_album_art("Artist", "Album")


# ── the network gateway is respected ──────────────────────────────────────────


def test_no_source_reaches_the_network_under_local_only(monkeypatch):
    """Preview must not fetch. Same gateway Enrich and MBEnrich answer to."""
    from musaeus.network_policy import NetworkPolicy, policy

    monkeypatch.setattr(
        A.urllib.request, "urlopen", lambda *a, **k: pytest.fail("reached the network")
    )
    with policy(NetworkPolicy.LOCAL_ONLY):
        # No art, and -- the point -- no urlopen. Every source that could be
        # asked was refused, so it raises, with a Last.fm key or without: a
        # source that could not be asked (no key) is not an answer, and
        # counting it as one made a total refusal read as "no art exists"
        # (review of slice A, finding 12).
        with pytest.raises(A.ArtUnavailable):
            A.fetch_album_art("Artist", "Album", lastfm_key="a-key")
        with pytest.raises(A.ArtUnavailable):
            A.fetch_album_art("Artist", "Album")


def test_an_error_page_is_not_mistaken_for_an_image(monkeypatch):
    """Checked on magic bytes, because several of these services return a
    200 with an HTML body and an image Content-Type."""
    assert not A._looks_like_image(b"<html>404</html>" * 900)
    assert not A._looks_like_image(_png(600, 600, pad=10)), "too small to be real"
    assert A._looks_like_image(_png(600, 600))


def test_itunes_prefers_an_exact_album_match(monkeypatch):
    seen = {}

    def fake_json(url):
        return {
            "results": [
                {
                    "artistName": "Artist",
                    "collectionName": "Wrong Album",
                    "artworkUrl100": "http://x/wrong100x100bb.png",
                },
                {
                    "artistName": "Artist",
                    "collectionName": "Right Album",
                    "artworkUrl100": "http://x/right100x100bb.png",
                },
            ]
        }

    def fake_get(url, accept=None):
        seen["url"] = url
        return _png(600, 600)

    monkeypatch.setattr(A, "_get_json", fake_json)
    monkeypatch.setattr(A, "_get", fake_get)
    A.fetch_itunes("Artist", "Right Album")
    assert "right" in seen["url"], f"took the wrong album: {seen['url']}"
    assert "1200x1200" in seen["url"], "did not upgrade the thumbnail size"


# ── Codex audit 2026-10-16, F12: whose album is it ────────────────────────────
# A search ranks; it does not say whose album a result is. Asked for Right
# Artist's "Greatest Hits", each source could answer with Wrong Artist's first,
# and the title check alone took it. The live catalogue has "Greatest Hits" by
# 21 different acts.


def _sources(monkeypatch, itunes=(), deezer=(), tracks=None, groups=()):
    """Fake answers by URL; returns the image URLs fetched."""
    fetched = []
    tracks = tracks or {}

    def fake_json(url):
        if "itunes.apple.com/search" in url:
            return {"results": list(itunes)}
        if "itunes.apple.com/lookup" in url:
            cid = url.split("id=")[1].split("&")[0]
            return {
                "results": [{"wrapperType": "track", "artistName": a} for a in tracks.get(cid, [])]
            }
        if "api.deezer.com/search" in url:
            return {"data": list(deezer)}
        if "api.deezer.com/album/" in url:
            aid = url.split("/album/")[1].split("/")[0]
            return {"data": [{"artist": {"name": a}} for a in tracks.get(aid, [])]}
        raise AssertionError(url)

    def fake_mb_get(path, params):
        assert path == "release-group"
        assert 'artist:"' in params["query"] and "releasegroup:" in params["query"]
        assert params["limit"] == "3"
        return {"release-groups": list(groups)}

    def fake_get(url, accept=None):
        fetched.append(url)
        return _png(1200, 1200)

    from musaeus.stages import mb_enrich

    monkeypatch.setattr(A, "_get_json", fake_json)
    monkeypatch.setattr(mb_enrich, "mb_get", fake_mb_get)
    monkeypatch.setattr(A, "_get", fake_get)
    monkeypatch.setattr(A.time, "sleep", lambda s: None)
    return fetched


def _it(artist, album="Greatest Hits", cid="1"):
    return {
        "artistName": artist,
        "collectionName": album,
        "collectionId": cid,
        "artworkUrl100": f"http://x/{artist.replace(' ', '')}100x100bb.png",
    }


def _dz(artist, album="Greatest Hits", aid="1"):
    return {
        "id": aid,
        "title": album,
        "artist": {"name": artist},
        "cover_xl": f"http://dz/{artist.replace(' ', '')}.png",
    }


def test_itunes_skips_another_acts_album_of_the_same_title(monkeypatch):
    got = _sources(monkeypatch, itunes=[_it("Wrong Artist"), _it("Right Artist", cid="2")])
    assert A.fetch_itunes("Right Artist", "Greatest Hits")
    assert got == ["http://x/RightArtist1200x1200bb.png"]


def test_itunes_takes_nothing_when_only_another_act_has_the_title(monkeypatch):
    got = _sources(monkeypatch, itunes=[_it("Wrong Artist")])
    assert A.fetch_itunes("Right Artist", "Greatest Hits") is None
    assert got == [], "another act's cover was downloaded"


def test_deezer_skips_another_acts_album_of_the_same_title(monkeypatch):
    got = _sources(monkeypatch, deezer=[_dz("Wrong Artist"), _dz("Right Artist", aid="2")])
    assert A.fetch_deezer("Right Artist", "Greatest Hits")
    assert got == ["http://dz/RightArtist.png"]


def test_deezer_takes_nothing_when_only_another_act_has_the_title(monkeypatch):
    got = _sources(monkeypatch, deezer=[_dz("Wrong Artist")])
    assert A.fetch_deezer("Right Artist", "Greatest Hits") is None
    assert got == []


def test_the_act_is_matched_however_its_name_is_written(monkeypatch):
    got = _sources(monkeypatch, itunes=[_it("The Beatles", "1")])
    assert A.fetch_itunes("Beatles, The", "1")
    got = _sources(monkeypatch, deezer=[_dz("Simon and Garfunkel", "Bookends")])
    assert A.fetch_deezer("Simon & Garfunkel", "Bookends") and got


def test_a_compilation_that_lists_the_act_is_its_album(monkeypatch):
    album = "Grosse Pointe Blank - Music From The Film"
    _sources(
        monkeypatch,
        itunes=[_it("Various Artists", album, cid="7")],
        deezer=[_dz("Various Artists", album, aid="7")],
        tracks={"7": ["The Clash", "Right Artist", "The Specials"]},
    )
    assert A.fetch_itunes("Right Artist", album)
    assert A.fetch_deezer("Right Artist", album)


def test_a_compilation_that_does_not_list_the_act_is_not(monkeypatch):
    got = _sources(
        monkeypatch,
        itunes=[_it("Various Artists", "Gold", cid="7")],
        deezer=[_dz("Various Artists", "Gold", aid="7")],
        tracks={"7": ["ABBA", "Wrong Artist"]},
    )
    assert A.fetch_itunes("Right Artist", "Gold") is None
    assert A.fetch_deezer("Right Artist", "Gold") is None
    assert got == []


def _rg(rgid, *credit):
    return {"id": rgid, "artist-credit": list(credit)}


def test_cover_art_archive_skips_another_acts_release_group(monkeypatch):
    got = _sources(
        monkeypatch,
        groups=[
            _rg("wrong", {"name": "Wrong Artist", "joinphrase": ""}),
            _rg("right", {"name": "Paul McCartney", "joinphrase": " & "}, {"name": "Wings"}),
        ],
    )
    assert A.fetch_coverartarchive("Paul McCartney & Wings", "Greatest Hits")
    assert got == ["https://coverartarchive.org/release-group/right/front"]
    got.clear()
    assert A.fetch_coverartarchive("Wings", "Greatest Hits")
    assert got == ["https://coverartarchive.org/release-group/right/front"]


def test_cover_art_archive_reports_mb_failure_as_unavailable(monkeypatch):
    from musaeus.stages import mb_enrich

    def down(path, params):
        raise OSError("offline")

    monkeypatch.setattr(mb_enrich, "mb_get", down)
    monkeypatch.setattr(A.time, "sleep", lambda s: None)
    with pytest.raises(A.ArtUnavailable):
        A.fetch_coverartarchive("Artist", "Album")


# ── Review of #199 ────────────────────────────────────────────────────────────


def _alias(table):
    return lambda credit: table.get(" ".join(credit.lower().split()))


def test_a_band_credit_the_canon_files_under_its_lead_act_is_ours(monkeypatch):
    # Finding 1: artist_canon.tsv shortened these on the way in; the sources
    # still credit the band.
    canon = _alias({
        "tom petty and the heartbreakers": "Tom Petty",
        "wings": "Paul McCartney",
        "daryl hall & john oates": "Hall & Oates",
    })  # fmt: skip
    for ours, theirs in (
        ("Tom Petty", "Tom Petty And The Heartbreakers"),
        ("Paul McCartney", "Wings"),
        ("Hall & Oates", "Daryl Hall & John Oates"),
    ):
        got = _sources(monkeypatch, itunes=[_it(theirs, "An Album")])
        assert A.fetch_itunes(ours, "An Album", A.Asked(ours, alias=canon)), theirs
        assert got, theirs


def test_a_backing_band_or_ensemble_word_does_not_hide_the_lead_act(monkeypatch):
    for ours, theirs in (
        ("Billie Holiday", "Billie Holiday and Her Orchestra"),
        ("Miles Davis", "Miles Davis Quintet"),
        ("Bob Marley", "Bob Marley & The Wailers"),
        ("Joan Jett, The Blackhearts", "Joan Jett & The Blackhearts"),
        ("Queen", "Queen + Adam Lambert"),
        ("Røyksopp", "Royksopp"),
    ):
        _sources(monkeypatch, deezer=[_dz(theirs, "An Album")])
        assert A.fetch_deezer(ours, "An Album"), (ours, theirs)


def test_another_act_is_still_not_ours(monkeypatch):
    for ours, theirs in (("Prince", "Prince Buster"), ("Earth, Wind & Fire", "Earth")):
        got = _sources(monkeypatch, itunes=[_it(theirs, "Gold", cid="")])
        assert A.fetch_itunes(ours, "Gold") is None and got == [], (ours, theirs)


def test_our_own_cover_is_fetched_before_any_track_list(monkeypatch):
    # Finding 2: every compilation's track list was fetched first, and one
    # failed lookup threw away our own cover.
    calls = []
    fetched = _sources(monkeypatch, itunes=[_it("Right Artist"), _it("Various Artists", cid="7")])

    def boom(cid, asked):
        calls.append(cid)
        raise A.ArtUnavailable("HTTP 403")

    monkeypatch.setattr(A, "_itunes_lists", boom)
    assert A.fetch_itunes("Right Artist", "Greatest Hits")
    assert fetched == ["http://x/RightArtist1200x1200bb.png"] and calls == []


def test_a_failed_track_list_with_nothing_else_is_could_not_ask(monkeypatch):
    _sources(monkeypatch, itunes=[_it("Various Artists", cid="7")])
    monkeypatch.setattr(
        A, "_itunes_lists", lambda cid, asked: (_ for _ in ()).throw(A.ArtUnavailable("403"))
    )
    with pytest.raises(A.ArtUnavailable):
        A.fetch_itunes("Right Artist", "Greatest Hits")


def test_a_soundtrack_credited_to_its_composer_is_ours_when_it_lists_us(monkeypatch):
    # Finding 3: not only "Various Artists" releases carry other acts.
    album = "Marley: The Original Soundtrack"
    _sources(
        monkeypatch,
        itunes=[_it("Some Film Composer", album, cid="9")],
        tracks={"9": ["Bob Marley & The Wailers"]},
    )
    assert A.fetch_itunes("Bob Marley", album)


def test_the_track_list_asks_for_the_whole_list_and_survives_null(monkeypatch):
    # Findings 5 and 7.
    seen = []

    def fake_json(url):
        seen.append(url)
        return {"results": None}

    monkeypatch.setattr(A, "_get_json", fake_json)
    assert A._itunes_lists("7", A.Asked("Right Artist")) is False
    assert "limit=200" in seen[0]


# ── Grey, 2026-10-17: "for classical albums only composer instead of artists" ──

HANDEL = "George Frideric Handel"
COMPOSERS = {"george frideric handel": HANDEL, "georg friedrich händel": HANDEL,
             "handel": HANDEL, "franz liszt": "Franz Liszt"}  # fmt: skip


def _composer(name):
    return A.Asked(name, composer=name, composer_canon=COMPOSERS)


def test_a_composers_album_credited_only_to_its_performer_is_not_taken(monkeypatch):
    album = "Handel: Oboe Concertos"
    got = _sources(monkeypatch, itunes=[_it("Andreas Scholl", album, cid="3")],
                   tracks={"3": [HANDEL]})  # fmt: skip
    assert A.fetch_itunes(HANDEL, album, _composer(HANDEL)) is None
    assert got == [], "a performer's credit was taken for the composer"


def test_a_credit_that_names_the_composer_is_taken_in_any_canon_spelling(monkeypatch):
    album = "Handel: Oboe Concertos"
    for credit in ("Andreas Scholl, George Frideric Handel", "Georg Friedrich Händel & AAM"):
        got = _sources(monkeypatch, deezer=[_dz(credit, album)])
        assert A.fetch_deezer(HANDEL, album, _composer(HANDEL)) and got, credit


def test_an_ensemble_named_after_a_composer_is_not_the_composer(monkeypatch):
    got = _sources(monkeypatch, itunes=[_it("Franz Liszt Chamber Orchestra", "Liszt")])
    assert A.fetch_itunes("Franz Liszt", "Liszt", _composer("Franz Liszt")) is None
    assert got == []


def test_the_cover_art_archive_answers_for_the_composer(monkeypatch):
    got = _sources(
        monkeypatch,
        groups=[
            _rg("performer", {"name": "Andreas Scholl"}),
            _rg("composer", {"name": "George Frideric Handel", "joinphrase": "; "},
                {"name": "Andreas Scholl"}),
        ],
    )  # fmt: skip
    assert A.fetch_coverartarchive(HANDEL, "The Voice", _composer(HANDEL))
    assert got == ["https://coverartarchive.org/release-group/composer/front"]


def test_the_stage_reads_a_composer_row_from_the_composer_canon(tmp_path):
    from musaeus.stages.albumart import _asked

    (tmp_path / "Composer_Canon.tsv").write_text(f"Handel\t{HANDEL}\n", encoding="utf-8")
    (tmp_path / "artist_canon.tsv").write_text("Wings\tPaul McCartney\n", encoding="utf-8")

    class Ctx:
        config = type("C", (), {"meta_dir": tmp_path})()
        store: dict = {}

        def get(self, k, d=None):
            return self.store.get(k, d)

        def set(self, k, v):
            self.store[k] = v

    ctx = Ctx()
    assert _asked(ctx, HANDEL).composer == HANDEL
    plain = _asked(ctx, "Paul McCartney")
    assert plain.composer is None and plain.alias("Wings") == "Paul McCartney"


# Second review of #199: the live Composer_Canon.tsv maps PERFORMERS too, so
# ClassicalComposer can file their tracks. They must never count as the composer.
LIVE_CANON = {
    v.lower(): c
    for v, c in (
        ("J.S. Bach", "Johann Sebastian Bach"), ("Bach", "Johann Sebastian Bach"),
        ("Georg Friedrich Händel", HANDEL), ("Handel", HANDEL),
        ("Academy of St Martin In the Fields", "Henry Purcell"),
        ("Akademie Für Alte Musik Berlin", HANDEL),
        ("András Schiff", "Johann Sebastian Bach"), ("Barbara Bonney", "Henry Purcell"),
    )
}  # fmt: skip


def _live(name):
    return A.Asked(name, composer=name, composer_canon=LIVE_CANON)


@pytest.mark.parametrize(
    "composer,credit",
    [
        ("Johann Sebastian Bach", "András Schiff"),
        ("Henry Purcell", "Academy of St Martin In the Fields"),
        ("Henry Purcell", "Academy of St Martin in the Fields & Neville Marriner"),
        (HANDEL, "Akademie Für Alte Musik Berlin"),
        ("Johann Sebastian Bach", "C.P.E. Bach"),
        ("Franz Liszt", "Franz Liszt Chamber Orchestra"),
    ],
)
def test_a_performer_the_canon_files_under_a_composer_is_not_the_composer(composer, credit):
    assert not A._is_ours(credit, _live(composer)), credit


@pytest.mark.parametrize(
    "composer,credit",
    [
        ("Johann Sebastian Bach", "J.S. Bach; András Schiff"),
        (HANDEL, "Händel"),
        (HANDEL, "G.F. Handel, Akademie Für Alte Musik Berlin"),
        ("Wolfgang Amadeus Mozart", "W.A. Mozart"),
        ("Antonio Vivaldi", "Antonio Vivaldi - I Musici"),
        (HANDEL, "Handel: Arias"),
    ],
)
def test_the_composer_is_found_however_the_credit_writes_him(composer, credit):
    assert A._is_ours(credit, _live(composer)), credit


@pytest.mark.parametrize(
    "ours,theirs",
    [("Sly & The Family Stone", "Sly & Robbie"), ("The Band", "The Who"),
     ("Kool & The Gang", "Kool Keith"), ("Paul & Paula", "Peter, Paul and Mary")],
)  # fmt: skip
def test_our_band_name_is_not_cut_to_a_word_that_matches_another_act(ours, theirs):
    canon = _alias({"paul": "Paul & Paula", "kool": "Kool & The Gang"})
    assert not A._is_ours(theirs, A.Asked(ours, alias=canon)), (ours, theirs)


class TestArtworkUrlsFromThirdParties:
    """Artwork URLs arrive inside iTunes, Deezer and Wikipedia replies.

    A caller whose own target is this machine may allow loopback by name
    (`network_policy`'s allow_loopback). This module cannot: it fetches
    whatever a third party put in its JSON, so a hostile or compromised reply
    naming a local address must be refused, not fetched. That is the one line
    that keeps a preview from being steered into a local service.
    """

    def test_a_loopback_artwork_url_is_refused_under_local_only(self):
        from musaeus.network_policy import NetworkPolicy, get_gateway, policy

        with policy(NetworkPolicy.LOCAL_ONLY), pytest.raises(A.ArtUnavailable):
            A._get("http://127.0.0.1:11434/api/version")
        assert get_gateway().denials == ["http://127.0.0.1:11434/api/version"]
