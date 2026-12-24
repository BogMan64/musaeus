"""AlbumFillStage: an empty album from AcoustID, then Discogs, then Deezer.

Grey, 2026-10-03: the three album scripts of 2026-09 wired into Enrichment,
their rules unchanged -- album type only, our artist, earliest release,
anything ambiguous LEFT EMPTY, never overwrite, a version title never
searched by text. The network is stood in for; the rules are what is tested.
"""

from __future__ import annotations

import urllib.error
from datetime import datetime, timedelta, timezone
from email.message import Message
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from musaeus.config import MusicConfig
from musaeus.context import RunContext
from musaeus.db import open_db, upsert_archive
from musaeus.resilience import retry_after_seconds
from musaeus.stages import album_fill as af
from musaeus.stages.acousticid import _ensure_columns as fingerprint_columns
from musaeus.stages.album_fill import AlbumFillStage, Unavailable

# The fixture stands in for it; a test that checks the real one puts it back.
_REAL_ACOUSTID_RELEASE_GROUPS = af.acoustid_release_groups


@pytest.fixture(autouse=True)
def _clear_cooldown():
    af._COOLDOWN.reset()
    yield
    af._COOLDOWN.reset()


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = MusicConfig(
        vault_root=tmp_path, inbox=tmp_path / "INBOX", staging=tmp_path / "STAGING",
        quarantine=tmp_path / "Q", runs_root=tmp_path / "RUNS", meta_dir=tmp_path / "MetaData",
        alac_library=tmp_path / "ALAC_Library", db_path=tmp_path / "musaeus.db",
        acousticid_api_key="k", discogs_consumer_key="dk", discogs_consumer_secret="ds",
    )  # fmt: skip
    cfg.ensure_dirs()
    conn = open_db(cfg.db_path)
    fingerprint_columns(conn)
    monkeypatch.setattr(af.time, "sleep", lambda *_: None)
    calls: dict[str, list] = {
        "acoustid": [], "mb": [], "discogs": [], "deezer": [], "itunes": [], "confirm": []
    }  # fmt: skip
    answers: dict[str, object] = {
        "acoustid": [],
        "mb": {},
        "discogs": [],
        "deezer": [],
        "itunes": [],
        # MusicBrainz's yes or no to a text source's album: a set of album names, or True
        "confirm": True,
        # ... and the albums it confirms only when a live album may count
        "confirm_live": set(),
    }

    def _aid(fp, dur, key, artist, title, acts=None):
        calls["acoustid"].append(fp)
        a = answers["acoustid"]
        if isinstance(a, Exception):
            raise a
        return a(fp) if callable(a) else a

    monkeypatch.setattr(af, "acoustid_release_groups", _aid)
    monkeypatch.setattr(
        af, "mb_first_release", lambda rg: calls["mb"].append(rg) or answers["mb"].get(rg)
    )
    monkeypatch.setattr(
        af, "discogs_search", lambda a, t, k, s: calls["discogs"].append(t) or answers["discogs"]
    )
    monkeypatch.setattr(
        af, "deezer_search", lambda a, t: calls["deezer"].append(t) or answers["deezer"]
    )
    monkeypatch.setattr(
        af,
        "itunes_search",
        lambda a, t: (
            calls["itunes"].append(t)
            or (answers["itunes"](t) if callable(answers["itunes"]) else answers["itunes"])
        ),
    )

    def _confirm(artist, album, title, live_ok=False, acts=None):
        calls["confirm"].append(album)
        yes = answers["confirm"]
        live = answers["confirm_live"]
        return (yes is True or album in yes or (live_ok and album in live)), "mb"  # type: ignore[operator]

    monkeypatch.setattr(af, "mb_confirm", _confirm)

    def add(title, artist="Toto", album=None, fp="FP"):
        path = str(cfg.vault_root / f"{artist} - {title}.m4a")
        upsert_archive(conn, {"file_path": path, "filename": Path(path).name, "ext": ".m4a",
                              "status": "CATALOGUED", "artist": artist, "title": title, "album": album})  # fmt: skip
        conn.execute("UPDATE archive SET chromaprint=?, chromaprint_duration=? WHERE file_path=?",
                     (fp, 200.0 if fp else None, path))  # fmt: skip
        conn.commit()
        return path

    def run(dry_run=False):
        ctx = RunContext.new(cfg, conn, dry_run=dry_run)
        stage = AlbumFillStage()
        return (stage.dry_run(ctx) if dry_run else stage.run(ctx)), ctx

    def album(path):
        row = conn.execute("SELECT * FROM archive WHERE file_path=?", (path,)).fetchone()
        # sqlite3.Row: `in row` tests VALUES, so the column test needs .keys().
        has_stamp = "album_fill_checked_at" in row.keys()  # noqa: SIM118
        return (row["album"], row["album_fill_checked_at"] if has_stamp else None)

    names = {"cfg": cfg, "conn": conn, "add": add, "run": run, "album": album}
    return type("E", (), {**names, "calls": calls, "answers": answers})


def _rg(rid, title, artist="Toto", type_="Album", secondary=None):
    return {"id": rid, "title": title, "type": type_, "secondarytypes": secondary or [],
            "artists": [{"name": artist}]}  # fmt: skip


def test_a_single_clean_album_from_the_fingerprint(env):
    p = env.add("Rosanna")
    env.answers["acoustid"] = [_rg("r1", "Toto IV"), _rg("r2", "Hits", secondary=["Compilation"])]
    env.run()
    assert env.album(p)[0] == "Toto IV" and env.album(p)[1]
    assert env.calls["discogs"] == [] and env.calls["deezer"] == [], (
        "later sites only for leftovers"
    )


def test_the_earliest_release_wins_and_each_album_is_dated_once(env):
    p1, p2 = env.add("Bargain", artist="The Who"), env.add("Going Mobile", artist="The Who")
    env.answers["acoustid"] = [
        _rg("who", "Who's Next", "The Who"),
        _rg("fd", "Face Dances", "The Who"),
    ]
    env.answers["mb"] = {"who": "1971-08-14", "fd": "1981-03-16"}
    env.run()
    assert env.album(p1)[0] == env.album(p2)[0] == "Who's Next"
    assert sorted(env.calls["mb"]) == ["fd", "who"], "one MusicBrainz lookup per album, cached"


def _acoustid_reply(meta):
    """AcoustID as it answers: one fingerprint linked to two recordings, one of
    them wrong. Asked for recordings, the albums come per recording; asked for
    release groups alone, every linked recording's albums come as one list."""
    recs = [
        {"id": "soul", "title": "All About Soul", "artists": [{"name": "Billy Joel"}],
         "releasegroups": [_rg("rod", "River of Dreams", "Billy Joel")]},
        {"id": "falls", "title": "Summer, Highland Falls", "artists": [{"name": "Billy Joel"}],
         "releasegroups": [_rg("turn", "Turnstiles", "Billy Joel")]},
    ]  # fmt: skip
    if "recordings" in meta.split():
        return {"status": "ok", "results": [{"score": 0.98, "recordings": recs}]}
    groups = [g for r in recs for g in r["releasegroups"]]
    return {"status": "ok", "results": [{"score": 0.98, "releasegroups": groups}]}


def test_only_the_albums_of_the_recording_that_matches_the_song(env, monkeypatch):
    # Grey, 2026-10-22: "All About Soul" was filed under Turnstiles, an album
    # of a recording the fingerprint is wrongly linked to, because the
    # earliest album of every linked recording won.
    monkeypatch.setattr(af, "acoustid_release_groups", _REAL_ACOUSTID_RELEASE_GROUPS)
    monkeypatch.setattr(
        af, "_get_json", lambda url: _acoustid_reply(parse_qs(urlparse(url).query)["meta"][0])
    )
    p = env.add("All About Soul", artist="Billy Joel")
    env.answers["mb"] = {"rod": "1993-08-10", "turn": "1976-05-19"}
    env.run()
    assert env.album(p)[0] == "River of Dreams"  # stored as Normalize stores it (2026-12-01)


def test_no_recording_matching_the_song_gives_no_album_from_the_fingerprint(env, monkeypatch):
    monkeypatch.setattr(af, "acoustid_release_groups", _REAL_ACOUSTID_RELEASE_GROUPS)
    monkeypatch.setattr(
        af, "_get_json", lambda url: _acoustid_reply(parse_qs(urlparse(url).query)["meta"][0])
    )
    p = env.add("Piano Man", artist="Billy Joel")
    env.answers["mb"] = {"rod": "1993-08-10", "turn": "1976-05-19"}
    env.run()
    assert env.album(p)[0] is None and env.calls["deezer"] == ["Piano Man"], (
        "the text sites are asked instead"
    )


def _aid_rec(rid, title, artist, *groups):
    return {"id": rid, "title": title, "artists": [{"name": artist}] if artist else [],
            "releasegroups": list(groups)}  # fmt: skip


def test_the_song_is_found_in_a_later_result_as_the_acoustid_stage_finds_it(monkeypatch):
    # Codex review of #223: only the top result was read.
    monkeypatch.setattr(af, "_get_json", lambda url: {"status": "ok", "results": [
        {"score": 0.99, "recordings": [_aid_rec("x", "Piano Man", "Billy Joel", _rg("pm", "Piano Man"))]},
        {"score": 0.95, "recordings": [_aid_rec("s", "All About Soul", "Billy Joel",
                                            _rg("rod", "River of Dreams", "Billy Joel"))]},
    ]})  # fmt: skip
    groups = af.acoustid_release_groups("FP", 200.0, "k", "Billy Joel", "All About Soul")
    assert [g["title"] for g in groups] == ["River of Dreams"]


def test_a_recording_with_no_artist_credit_is_not_the_song(monkeypatch):
    # Codex review of #223: "Hurt" with no artist took another act's album.
    monkeypatch.setattr(af, "_get_json", lambda url: {"status": "ok", "results": [
        {"score": 0.99, "recordings": [_aid_rec("h", "Hurt", "", _rg("d", "The Downward Spiral", "Nine Inch Nails"))]},
    ]})  # fmt: skip
    assert af.acoustid_release_groups("FP", 200.0, "k", "Johnny Cash", "Hurt") == []


def test_a_song_with_no_artist_is_not_asked_and_not_stamped(env, monkeypatch):
    # Codex review of #223, round 2: with no artist to check, any "Hurt" agreed.
    monkeypatch.setattr(af, "acoustid_release_groups", _REAL_ACOUSTID_RELEASE_GROUPS)
    monkeypatch.setattr(af, "_get_json", lambda url: {"status": "ok", "results": [
        {"score": 0.99, "recordings": [_aid_rec("h", "Hurt", "Nine Inch Nails",
                                                _rg("d", "The Downward Spiral", "Nine Inch Nails"))]},
    ]})  # fmt: skip
    p = env.add("Hurt", artist="")
    env.run()
    assert env.album(p) == (None, None), "nothing to check it against: asked again later"


def test_an_album_with_no_credit_of_its_own_is_not_ours(monkeypatch):
    # Codex review of #223, rounds 3 and 4: it could be a various-artists
    # album. Unknown is left empty; a wrong album is worse than none.
    rod = {**_rg("rod", "River of Dreams"), "artists": []}
    monkeypatch.setattr(af, "_get_json", lambda url: {"status": "ok", "results": [
        {"score": 0.99, "recordings": [_aid_rec("s", "All About Soul", "Billy Joel", rod)]},
    ]})  # fmt: skip
    groups = af.acoustid_release_groups("FP", 200.0, "k", "Billy Joel", "All About Soul")
    assert af.choose_from_release_groups(groups, "Billy Joel", lambda _: None)[0] is None


def test_a_matching_recording_with_no_albums_does_not_hide_one_with_albums(monkeypatch):
    # Codex review of #223, round 4.
    monkeypatch.setattr(af, "_get_json", lambda url: {"status": "ok", "results": [
        {"score": 0.99, "recordings": [
            _aid_rec("bare", "All About Soul", "Billy Joel"),
            _aid_rec("s", "All About Soul", "Billy Joel", _rg("rod", "River of Dreams", "Billy Joel")),
        ]},
    ]})  # fmt: skip
    groups = af.acoustid_release_groups("FP", 200.0, "k", "Billy Joel", "All About Soul")
    assert [g["title"] for g in groups] == ["River of Dreams"]


def test_of_several_recordings_of_the_song_the_one_its_length_is_gives_the_albums(monkeypatch):
    # Batch 6 (2026-10-25): Boston's studio "Feelin' Satisfied" (251.8 s) is linked
    # to six recordings of the song. A bootleg with no length was listed first, and
    # the arriving "Don't Look Back" was cleared as "a live recording".
    boot = _aid_rec(
        "boot",
        "Feelin' Satisfied",
        "Boston",
        _rg("gw", "Live at Great Woods", "Boston", secondary=["Live"]),
    )
    studio = {
        **_aid_rec("dlb", "Feelin' Satisfied", "Boston", _rg("d", "Don't Look Back", "Boston")),
        "duration": 252.026,
    }
    monkeypatch.setattr(af, "_get_json", lambda url: {"status": "ok", "results": [
        {"score": 0.98, "recordings": [boot, studio]},
    ]})  # fmt: skip
    groups = af.acoustid_release_groups("FP", 251.8, "k", "Boston", "Feelin' Satisfied")
    assert [g["title"] for g in groups] == ["Don't Look Back"]


def test_a_song_with_no_title_is_not_asked_and_not_stamped(env):
    # Codex review of #223, round 3: no title, no recording can agree.
    p = env.add("", artist="Billy Joel")
    env.answers["acoustid"] = [_rg("rod", "River of Dreams", "Billy Joel")]
    env.run()
    assert env.album(p) == (None, None) and env.calls["acoustid"] == []


def test_one_clean_album_crediting_someone_else_is_not_ours():
    groups = [_rg("d", "The Downward Spiral", "Nine Inch Nails")]
    assert af.choose_from_release_groups(groups, "Johnny Cash", lambda _: None)[0] is None


def test_an_album_crediting_someone_else_is_left_empty(env):
    p = env.add("Bargain", artist="The Who")
    env.answers["acoustid"] = [
        _rg("a", "Gospel One", "God's Property"),
        _rg("b", "Gospel Two", "Kirk Franklin"),
    ]
    env.answers["deezer"] = []
    env.run()
    assert env.album(p)[0] is None and env.album(p)[1], "answered, so stamped, and left empty"


def test_discogs_then_deezer_only_for_what_the_fingerprint_left(env):
    p = env.add("Rockmaker")
    env.answers["acoustid"] = []
    env.answers["discogs"] = [
        {"title": "Toto - Rockmaker", "format": ["Vinyl", "Single"], "year": "1978"},
        {"title": "Toto - Toto", "format": ["Vinyl", "Album"], "year": "1978"},
    ]
    env.run()
    assert env.album(p)[0] == "Toto"
    assert env.calls["deezer"] == []


def test_deezer_last_exact_match_studio_album_only(env):
    p = env.add("Africa")
    env.answers["acoustid"] = []
    env.answers["discogs"] = []
    env.answers["deezer"] = [
        {"artist": {"name": "Toto"}, "title": "Africa", "album": {"title": "Greatest Hits"}},
        {"artist": {"name": "Toto"}, "title": "Africa", "album": {"title": "Toto IV"}},
    ]
    env.run()
    assert env.album(p)[0] == "Toto IV"


def test_a_discogs_or_deezer_album_is_taken_only_if_musicbrainz_confirms(env):
    """Grey, 2026-10-22: Discogs and Deezer filled the Odds & Sods songs with
    "The Golden Cream Of The Country" and a film soundtrack. Unconfirmed, the
    next source is asked."""
    p = env.add("Africa")
    env.answers["acoustid"] = []
    env.answers["discogs"] = [
        {"title": "Toto - Golden Cream", "format": ["LP", "Album"], "year": "1969"}
    ]
    env.answers["deezer"] = [
        {"artist": {"name": "Toto"}, "title": "Africa", "album": {"title": "Toto IV"}}
    ]
    env.answers["confirm"] = {"Toto IV"}
    env.run()
    assert env.calls["confirm"] == ["Golden Cream", "Toto IV"]
    assert env.album(p)[0] == "Toto IV"


def test_an_unconfirmed_text_album_is_left_empty_and_stamped(env):
    p = env.add("Hold The Line")
    env.answers["acoustid"] = []
    env.answers["deezer"] = [
        {"artist": {"name": "Toto"}, "title": "Hold The Line", "album": {"title": "Mermaids"}}
    ]
    env.answers["confirm"] = set()
    env.run()
    assert env.calls["confirm"] == ["Mermaids"]
    assert env.album(p)[0] is None and env.album(p)[1], "answered, so stamped"
    note = env.conn.execute(
        "SELECT note FROM events WHERE event_type='ALBUM_LEFT_EMPTY'"
    ).fetchone()[0]
    assert note.startswith("itunes:"), "every source was asked"


def test_musicbrainz_is_asked_for_official_albums_only(monkeypatch):
    """Unfiltered, the first answers for "Brilliant Disguise" on "Tunnel Of Love"
    were all bootlegs, and the studio album was never confirmed (2026-10-22)."""
    urls = []
    monkeypatch.setattr(af.time, "sleep", lambda *_: None)
    monkeypatch.setattr(af, "_get_json", lambda url, headers=None: urls.append(url) or {})
    af.mb_confirm("Bruce Springsteen", "Tunnel Of Love", "Brilliant Disguise")
    query = parse_qs(urlparse(urls[0]).query)["query"][0]
    assert "status:official" in query and "primarytype:album" in query


def test_a_version_title_is_never_searched_by_text(env):
    p = env.add("Rosanna (Live)")
    env.answers["acoustid"] = [_rg("x", "Live Hits", secondary=["Live"])]
    env.run()
    assert env.calls["discogs"] == [] and env.calls["deezer"] == []
    assert env.album(p)[0] is None


def test_an_existing_album_is_never_touched(env):
    p = env.add("Rosanna", album="Toto IV")
    env.run()
    # Its fingerprint may be asked once, to check the arriving album (2026-10-23).
    assert len(env.calls["acoustid"]) <= 1 and env.album(p)[0] == "Toto IV"


def test_no_answer_is_not_an_answer_ask_again_next_run(env):
    p = env.add("Rosanna")
    env.answers["acoustid"] = Unavailable("timeout")
    env.run()
    assert env.album(p) == (None, None), "unstamped"
    env.answers["acoustid"] = [_rg("r1", "Toto IV")]
    env.run()
    assert env.album(p)[0] == "Toto IV"


def test_dry_run_asks_no_site_and_writes_nothing(env):
    p = env.add("Rosanna")
    result, _ = env.run(dry_run=True)
    assert all(v == [] for v in env.calls.values())
    assert env.album(p)[0] is None and result.files_processed == 1
    cols = [r[1] for r in env.conn.execute("PRAGMA table_info(archive)")]
    assert "album_fill_checked_at" not in cols, "a dry run does not even add its column"


def test_filled_rows_are_recorded_as_events(env):
    p = env.add("Rosanna")
    env.answers["acoustid"] = [_rg("r1", "Toto IV")]
    _, ctx = env.run()
    ev = env.conn.execute(
        "SELECT new_value, note FROM events WHERE event_type='ALBUM_FILLED' AND file_path=?", (p,)
    ).fetchone()
    assert ev[0] == "Toto IV" and ev[1].startswith("acoustid:")


def test_a_filled_album_is_stored_as_normalize_stores_it(env):
    """album-fill must write the spelling Normalize would write, or Act 3 files
    the song under one spelling and Normalize moves it on the next run -- the
    "Exile on Main St" churn of batch 3, 2026-10-25, where MusicBrainz's
    "Exile on Main St." became "Exile On Main St" a run later.

    The invariant is unchanged; only the spelling is. Grey reversed the album
    rule on 2026-12-01, so the stored form is MusicBrainz's own -- the "on"
    small and the trailing period kept -- because that is what title case
    produces."""
    p = env.add("Tumbling Dice")
    env.answers["acoustid"] = [_rg("r1", "Exile on Main St.")]
    env.run()
    assert env.album(p)[0] == "Exile on Main St."
    ev = env.conn.execute("SELECT new_value FROM events WHERE event_type='ALBUM_FILLED'").fetchone()
    assert ev[0] == "Exile on Main St."


def test_a_playlist_name_is_not_an_album_and_is_replaced(env):
    """Grey, 2026-10-03: "My playlist S" (1,841 songs) counts as no album."""
    p = env.add("Rosanna", album="My playlist R")
    env.answers["acoustid"] = [_rg("r1", "Toto IV")]
    env.run()
    assert env.album(p)[0] == "Toto IV"


def test_a_playlist_name_left_when_nothing_is_certain(env):
    p = env.add("Rosanna", album="My playlist R")
    env.answers["acoustid"] = [_rg("a", "One"), _rg("b", "Two")]
    env.answers["mb"] = {"a": "1980", "b": "1980"}
    env.answers["deezer"] = []
    env.run()
    assert env.album(p)[0] == "My playlist R", "ambiguous: nothing written"


def _it(track, album, date, artist="Toto", count=10):
    return {"artistName": artist, "trackName": track, "collectionName": album, "releaseDate": date + "T08:00:00Z", "trackCount": count}  # fmt: skip


def test_a_gold_collection_series_is_a_compilation():
    """Grey, 2026-11-26: add the "Platinum & Gold Collection" and "Gold
    Collection" series.

    Measured on the live catalogue that day: the Pointer Sisters' "He's So
    Shy" matches exactly two iTunes albums by that artist, "Special Things
    (Bonus Track Version)" and "Platinum & Gold Collection: The Pointer
    Sisters". The second is a compilation the filter did not know, so the two
    were a tie and the row stayed empty -- and before the reissue relaxation
    it was writing that series into the tag.
    """
    items = [
        _it(
            "He's So Shy",
            "Special Things (Bonus Track Version)",
            "1980-07-23",
            artist="The Pointer Sisters",
            count=10,
        ),
        _it(
            "He's So Shy",
            "Platinum & Gold Collection: The Pointer Sisters",
            "1980-07-23",
            artist="The Pointer Sisters",
            count=12,
        ),
    ]

    assert af.choose_from_itunes(items, "The Pointer Sisters", "He's So Shy") == (
        "Special Things",
        "unambiguous",
    )


@pytest.mark.parametrize(
    "album",
    [
        "Platinum & Gold Collection: The Pointer Sisters",
        "Platinum and Gold Collection",
        "Gold Collection",
        "The Gold Collection",
    ],
)
def test_the_gold_collection_series_is_never_written(album):
    assert (
        af.choose_from_itunes([_it("Rosanna", album, "1982-03-01")], "Toto", "Rosanna")[0] is None
    )


@pytest.mark.parametrize("album", ["Gold", "Golden", "Gold Dust Woman", "Pure Gold"])
def test_the_word_gold_alone_is_not_a_compilation(album):
    """Only the series is filtered. "Gold" is a real album name for some
    artists, and a filter on the bare word would refuse those rows."""
    assert (
        af.choose_from_itunes([_it("Rosanna", album, "1982-03-01")], "Toto", "Rosanna")[0] == album
    )


def test_itunes_earliest_exact_studio_album_wins():
    items = [
        _it("Rosanna", "Toto IV", "1982-03-01"),
        _it("ROSANNA", "Guilty Pleasures", "1982-04-01", count=17),
        _it("Rosanna (Live)", "Absolutely Live", "1993-10-12", count=8),
        _it("Rosanna (Single Version)", "Essential - 80s Love", "1982-03-31", count=20),
    ]
    assert af.choose_from_itunes(items, "Toto", "Rosanna") == (
        "Toto IV",
        "earliest of 2 (1982-03-01)",
    )


@pytest.mark.parametrize(
    ("album", "count"),
    [("Rosanna - Single", 2), ("Rosanna - EP", 4), ("Greatest Hits", 18), ("Toto IV", 3)],
)  # fmt: skip
def test_itunes_skips_singles_eps_compilations_and_short_albums(album, count):
    assert (
        af.choose_from_itunes(
            [_it("Rosanna", album, "1982-03-01", count=count)], "Toto", "Rosanna"
        )[0]
        is None
    )


# ── Grey, 2026-11-26: the two refusals that were too strict ──────────────────


def test_a_single_version_candidate_is_the_same_song():
    """A single version is the same studio performance cut for radio, so its
    album may answer for the song. The album is still held to every other
    rule: this one is a plain album, and MusicBrainz confirms it later."""
    items = [_it("Rosanna (Single Version)", "Toto IV", "1982-03-01")]
    assert af.choose_from_itunes(items, "Toto", "Rosanna")[0] == "Toto IV"

    dz = {
        "artist": {"name": "Toto"},
        "title": "Rosanna (Single Version)",
        "album": {"title": "Toto IV"},
    }
    assert af.choose_from_deezer([dz], "Toto", "Rosanna")[0] == "Toto IV"


def test_our_own_title_naming_a_single_version_is_still_the_song():
    """ "Knock On Wood (Single Version)" is a studio recording: text sources
    may answer for it. A live or remixed title still may not."""
    assert af._names_a_version("Knock On Wood (Single Version)") is False
    assert af._names_a_version("Knock On Wood (Live)") is True
    assert af._names_a_version("Knock On Wood (Remix)") is True


@pytest.mark.parametrize(
    "album",
    [
        "Toto IV (Deluxe Edition)",
        "Toto IV (Remastered)",
        "Toto IV [Remastered 2015]",
        "Toto IV {Deluxe Edition}",
        "Toto IV - Deluxe Edition",
    ],
)  # fmt: skip
def test_a_reissue_album_confirms_the_plain_name(album):
    """The album is the same record; the edition label is what is dropped."""
    assert (
        af.choose_from_itunes([_it("Rosanna", album, "1982-03-01")], "Toto", "Rosanna")[0]
        == "Toto IV"
    )


def test_deezer_writes_the_plain_album_not_its_edition_label():
    dz = {
        "artist": {"name": "Toto"},
        "title": "Rosanna",
        "album": {"title": "Toto IV (Deluxe Edition)"},
    }
    assert af.choose_from_deezer([dz], "Toto", "Rosanna")[0] == "Toto IV"


def test_a_reissue_label_we_cannot_remove_whole_is_refused_not_half_written():
    """Half a name is worse than none, and writing the suffix is not allowed.

    A bare trailing "Remastered", with no bracket and no " - ", is not a label
    we can lift off whole -- so the row is left empty."""
    assert (
        af.choose_from_itunes(
            [_it("Rosanna", "Toto IV Remastered", "1982-03-01")], "Toto", "Rosanna"
        )[0]
        is None
    )
    assert (
        af.choose_from_itunes(
            [_it("Rosanna", "(Deluxe Edition)", "1982-03-01")], "Toto", "Rosanna"
        )[0]
        is None
    )


def test_a_reissue_of_a_collection_is_still_a_collection():
    """Stripping the label must not smuggle a compilation past its own rule."""
    assert (
        af.choose_from_itunes(
            [_it("Africa", "The Essential Toto (Remastered)", "1982-01-01", count=30)],
            "Toto",
            "Africa",
        )[0]
        is None
    )
    assert (
        af.choose_from_itunes(
            [_it("Africa", "Absolutely Live (Deluxe Edition)", "1982-01-01", count=30)],
            "Toto",
            "Africa",
        )[0]
        is None
    )


def test_an_edition_word_never_truncates_the_album_name():
    """The first cut of this rule read the " - " tail too greedily and turned
    "The Supremes Sing Holland - Dozier - Holland (Expanded Edition)" into
    "The Supremes Sing Holland - Dozier" (found auditing the 4,226 album names
    in the catalogue, 2026-11-26). Only a whole bracket, or a whole edition
    label after the last " - ", is removed."""
    album = "The Supremes Sing Holland - Dozier - Holland (Expanded Edition)"
    assert (
        af.choose_from_itunes([_it("Baby Love", album, "1964-01-01")], "Toto", "Baby Love")[0]
        == "The Supremes Sing Holland - Dozier - Holland"
    )


@pytest.mark.parametrize(
    ("album", "expected"),
    [
        ("Abbey Road (Remastered 2009)", "Abbey Road"),
        ("Blood, Sweat & Tears (Expanded Edition)", "Blood, Sweat & Tears"),
        (
            "Country Music - A Film By Ken Burns (The Soundtrack) [Deluxe]",
            "Country Music - A Film By Ken Burns (The Soundtrack)",
        ),
        # A tail with words of its own is part of the name, not a label.
        ("Pretty Woman - Special Edition Motion Picture Soundtrack", None),
        # A marker that is the whole name is not a label to lift off.
        ("Capitol 50th Anniversary The Collectors Series", None),
        ("Toto IV Remastered", None),
    ],
)  # fmt: skip
def test_real_catalogue_album_names_are_kept_whole(album, expected):
    """Six of the 4,226 album names already in the catalogue, chosen for the
    traps: a rule word inside the name, a tail that is not a label, and a name
    that is only a label."""
    assert (
        af.choose_from_itunes([_it("Baby Love", album, "1964-01-01")], "Toto", "Baby Love")[0]
        == expected
    )


def test_a_bracket_naming_a_recording_is_not_an_edition_label():
    """CodeRabbit on #335, 2026-11-26: a bracket was stripped because it
    CONTAINED an edition word, so "Rattle And Hum (Live, Remastered)" became
    "Rattle And Hum" -- a live record wearing a studio name, and the live
    filter could no longer see it. Only a bracket whose whole content is an
    edition label is removed."""
    album = "Rattle And Hum (Live, Remastered)"
    items = [_it("Desire", album, "1988-10-10", artist="U2")]
    assert af.choose_from_itunes(items, "U2", "Desire")[0] is None


def test_a_dash_label_may_hold_a_hyphen_of_its_own():
    """ " - Re-issue" was unreachable: the tail pattern excluded hyphens, so
    the label could never be read. Every dash is tried in turn now."""
    assert (
        af.choose_from_itunes(
            [_it("Rosanna", "Toto IV - Re-issue", "1982-03-01")], "Toto", "Rosanna"
        )[0]
        == "Toto IV"
    )
    # Earlier dashes belong to the name, and stay.
    assert (
        af.choose_from_itunes(
            [_it("Rosanna", "Toto IV - Part 1 - Remastered", "1982-03-01")],
            "Toto",
            "Rosanna",
        )[0]
        == "Toto IV - Part 1"
    )


def test_an_album_that_is_only_the_title_plus_a_label_is_still_not_an_album():
    assert (
        af.choose_from_itunes(
            [_it("Rosanna", "Rosanna (Deluxe Edition)", "1982-03-01")], "Toto", "Rosanna"
        )[0]
        is None
    )


def test_itunes_two_albums_on_one_date_is_a_tie_and_left_empty():
    items = [_it("Africa", "Album One", "1982-01-01"), _it("Africa", "Album Two", "1982-01-01")]
    album, why = af.choose_from_itunes(items, "Toto", "Africa")
    assert album is None and "tie" in why


def test_itunes_another_artist_never_matches():
    assert (
        af.choose_from_itunes(
            [_it("Rosanna", "Cover Album", "2001-01-01", artist="Tribute Band")], "Toto", "Rosanna"
        )[0]
        is None
    )


def test_the_stage_asks_itunes_last_and_only_for_what_is_left(env, monkeypatch):
    monkeypatch.setattr(af, "mb_confirm", lambda a, al, t, acts=None: (True, "mb ok"))
    p = env.add("Africa")
    env.answers["acoustid"] = []
    env.answers["discogs"] = []
    env.answers["deezer"] = []
    env.answers["itunes"] = [_it("Africa", "Toto IV", "1982-03-01")]
    env.run()
    assert env.album(p)[0] == "Toto IV" and env.calls["itunes"] == ["Africa"]
    ev = env.conn.execute("SELECT note FROM events WHERE event_type='ALBUM_FILLED'").fetchone()[0]
    assert ev.startswith("itunes:")


def test_a_live_or_version_candidate_title_is_not_the_same_recording():
    """norm() strips brackets, so "Rosanna (Live)" normalised equal to "Rosanna" and the
    live album could be returned for the studio song (found 2026-10-03)."""
    live = {
        "artist": {"name": "Toto"},
        "title": "Rosanna (Live)",
        "album": {"title": "Absolutely Live"},
    }
    assert af.choose_from_deezer([live], "Toto", "Rosanna")[0] is None
    assert (
        af.choose_from_itunes(
            [_it("Rosanna (Live)", "Absolutely Live", "1993-10-12", count=8)], "Toto", "Rosanna"
        )[0]
        is None
    )


# ── MusicBrainz confirmation: is this song really on that official studio album? ──


def _rec(title="Rosanna", artist="Toto", score=100, releases=None):
    return {
        "title": title,
        "score": score,
        "artist-credit": [{"name": artist}],
        "releases": releases or [],
    }


def _rel(title, status="Official", date="1982", primary="Album", secondary=None):
    rg = {"primary-type": primary, "secondary-types": secondary or []}
    return {"title": title, "status": status, "date": date, "release-group": rg}


def test_musicbrainz_confirms_an_official_studio_album():
    ok, why = af.choose_mb_confirmation(
        [_rec(releases=[_rel("Toto IV")])], "Toto", "Rosanna", "Toto IV"
    )
    assert ok and "Toto IV" in why and "1982" in why


@pytest.mark.parametrize(
    "recs",
    [
        [_rec(releases=[_rel("Toto IV", status="Bootleg")])],
        [_rec(releases=[_rel("Toto IV", secondary=["Compilation"])])],
        [_rec(releases=[_rel("Toto IV", primary="Single")])],
        [_rec(releases=[_rel("Tambu")])],
        [_rec(score=56, releases=[_rel("Toto IV")])],
        [_rec(artist="Tribute Band", releases=[_rel("Toto IV")])],
        [_rec(title="Africa", releases=[_rel("Toto IV")])],
        [],
    ],
)
def test_musicbrainz_does_not_confirm_anything_less(recs):
    assert af.choose_mb_confirmation(recs, "Toto", "Rosanna", "Toto IV")[0] is False


@pytest.mark.parametrize("mb_title", ["For Those About to Rock We Salute You",
                                      "For Those About to Rock (We Salute You)"])  # fmt: skip
def test_words_in_brackets_on_one_side_only_still_name_the_same_album(mb_title):
    """Batch 3 (2026-10-25): AC/DC's arriving "For Those About To Rock (We Salute
    You)" was cleared. Brackets were dropped with their words, and MusicBrainz
    writes the album without brackets, so "for those about to rock" never met
    "for those about to rock we salute you"."""
    name = "For Those About To Rock (We Salute You)"
    recs = [_rec(title=mb_title, artist="AC/DC", releases=[_rel(mb_title, date="1981")])]
    assert af.choose_mb_confirmation(recs, "AC/DC", name, name)[0] is True


def test_a_bracketed_word_is_still_not_another_album():
    recs = [_rec(releases=[_rel("Toto IV Live")])]
    assert af.choose_mb_confirmation(recs, "Toto", "Rosanna", "Toto IV")[0] is False


def test_an_album_named_live_is_never_a_studio_answer():
    """MusicBrainz lists "Forever Gold (Live)" as a plain Album, so the name is filtered too."""
    for album in ("Forever Gold (Live)", "Absolutely Live", "Live at the Roxy 1981"):
        assert (
            af.choose_from_itunes(
                [_it("Rock This Town", album, "2002-12-31", artist="Stray Cats")],
                "Stray Cats",
                "Rock This Town",
            )[0]
            is None
        )
        dz = {
            "artist": {"name": "Stray Cats"},
            "title": "Rock This Town",
            "album": {"title": album},
        }
        assert af.choose_from_deezer([dz], "Stray Cats", "Rock This Town")[0] is None


def test_the_stage_takes_an_itunes_album_only_if_musicbrainz_confirms(env, monkeypatch):
    p_yes, p_no = env.add("Africa"), env.add("Hold The Line")
    env.answers["acoustid"] = []
    env.answers["discogs"] = []
    env.answers["deezer"] = []
    env.answers["itunes"] = lambda t: [_it(t, "Toto IV" if t == "Africa" else "Toto", "1982-03-01")]
    asked = []
    monkeypatch.setattr(
        af, "mb_confirm", lambda a, al, t, acts=None: asked.append(al) or (t == "Africa", f"mb:{t}")
    )
    env.run()
    assert env.album(p_yes)[0] == "Toto IV"
    assert env.album(p_no)[0] is None and env.album(p_no)[1], (
        "unconfirmed: left empty, and stamped as asked"
    )
    assert sorted(asked) == ["Toto", "Toto IV"]


# ── Discogs as a second opinion on an album another source proposed ──


def _dg(title, formats=("Vinyl", "Album"), year="1982"):
    return {"title": title, "format": list(formats), "year": year}


def test_discogs_confirms_an_album_release_by_the_artist():
    ok, why = af.choose_discogs_confirmation([_dg("Toto - Toto IV")], "Toto", "Toto IV")
    assert ok and "Toto IV" in why and "1982" in why


@pytest.mark.parametrize(
    "results",
    [
        [_dg("Toto - Toto IV", formats=("Vinyl", "Single"))],
        [_dg("Toto - Toto IV", formats=("CD", "Compilation"))],
        [_dg("Toto - Toto IV", formats=("CD", "Album", "Unofficial Release"))],
        [_dg("Tribute Band - Toto IV")],
        [_dg("Toto - Tambu")],
        [{"title": "no dash", "format": ["Album"]}],
        [],
    ],
)
def test_discogs_does_not_confirm_anything_less(results):
    assert af.choose_discogs_confirmation(results, "Toto", "Toto IV")[0] is False


# ── An album a song arrives with: checked with MusicBrainz (Grey, 2026-10-23) ──


def _verified(env, path):
    return env.conn.execute(
        "SELECT album_verified_at FROM archive WHERE file_path=?", (path,)
    ).fetchone()[0]


def test_an_arriving_album_musicbrainz_confirms_is_kept(env):
    env.run()  # the column arrives; what was there before is not checked
    p = env.add("Africa", album="Toto IV")
    env.answers["confirm"] = {"Toto IV"}
    env.run()
    assert env.calls["confirm"] == ["Toto IV"] and len(env.calls["acoustid"]) == 1
    assert env.album(p)[0] == "Toto IV" and _verified(env, p)


def test_an_arriving_compilation_is_cleared_and_looked_up_in_the_same_run(env):
    """The Odds & Ends songs arrived as "70s Hits" and "Greatest Hits" (2026-10-23)."""
    env.run()
    p = env.add("Africa", album="70s Hits")
    env.answers["confirm"] = {"Toto IV"}
    env.answers["acoustid"] = [_rg("r1", "Toto IV")]
    env.run()
    assert env.album(p)[0] == "Toto IV"
    ev = env.conn.execute(
        "SELECT old_value FROM events WHERE event_type='ALBUM_CLEARED' AND file_path=?", (p,)
    ).fetchone()
    assert ev[0] == "70s Hits"


def test_albums_in_the_catalogue_before_the_check_are_left_alone(tmp_path):
    """open_db adds the column before any intake and stamps the albums already
    there, so they are never checked (Codex review of #229, round 2)."""
    db = tmp_path / "old.db"
    conn = open_db(db)
    conn.execute("ALTER TABLE archive DROP COLUMN album_verified_at")  # a catalogue from before
    upsert_archive(conn, {"file_path": "/x/a.m4a", "status": "CATALOGUED",
                          "artist": "Toto", "title": "Rosanna", "album": "Greatest Hits"})  # fmt: skip
    conn.commit()
    conn.close()
    conn = open_db(db)
    stamp = conn.execute("SELECT album_verified_at FROM archive").fetchone()[0]
    assert stamp and stamp.startswith("before the arrival check")
    n, _ = AlbumFillStage.plan_candidates(conn, None)
    assert n == 0, "an album from before the check is not one to check"


def test_no_answer_leaves_the_arriving_album_for_the_next_run(env, monkeypatch):
    env.run()
    p = env.add("Africa", album="70s Hits")

    def _down(*_, **__):
        raise Unavailable("503")

    monkeypatch.setattr(af, "mb_confirm", _down)
    env.run()
    assert env.album(p)[0] == "70s Hits" and not _verified(env, p)


def test_classical_and_version_titles_are_not_checked(env):
    env.run()
    live = env.add("Rosanna (Live)", album="Absolutely Live")
    bach = env.add("Air", artist="Johann Sebastian Bach", album="Bach: Greatest Hits")
    env.conn.execute("UPDATE archive SET genre='Classical' WHERE file_path=?", (bach,))
    env.conn.commit()
    env.answers["confirm"] = set()
    env.run()
    assert env.calls["confirm"] == []
    assert env.album(live)[0] == "Absolutely Live" and env.album(bach)[0] == "Bach: Greatest Hits"


def test_an_arrival_never_finalized_is_still_checked(env):
    """Held back by Finalize, or catalogued by a run that stopped and resumed:
    an arrival is told from an old album by when the catalogue was opened, not
    by finalized_at (Codex review of #229, round 2)."""
    new = env.add("Africa", album="70s Hits")
    env.answers["confirm"] = set()
    env.run()
    assert env.calls["confirm"] == ["70s Hits"] and env.album(new)[0] is None


def test_the_preview_counts_arriving_albums_to_check(env):
    env.run()
    env.add("Africa", album="70s Hits")
    n, what = AlbumFillStage.plan_candidates(env.conn, env.cfg)
    assert n == 1 and "arriving album" in what


def test_the_tagger_removes_an_album_the_check_cleared():
    """Left in the tag, a rebuild from the files would bring it back (Codex review of #229)."""
    from musaeus.stages.tagger import TaggerStage

    cleared = {"album": None, "album_verified_at": f"{af.CLEARED_BY_CHECK} (2026-10-23)"}
    assert TaggerStage()._compute_changes(cleared, {"album": "Greatest Hits"}).get("album") == ""
    kept = {"album": None, "album_verified_at": None}
    assert "album" not in TaggerStage()._compute_changes(kept, {"album": "Greatest Hits"})


def test_a_title_with_live_as_a_word_is_still_checked(env):
    """Only a version LABEL is skipped -- "(Live)" -- not the word in a title
    (Codex review of #229, round 3)."""
    p = env.add("Live and Let Die", artist="Wings", album="Greatest Hits")
    env.answers["confirm"] = {"Red Rose Speedway"}
    env.run()
    assert env.calls["confirm"] == ["Greatest Hits"] and env.album(p)[0] is None


def test_a_clear_counts_as_a_change_and_is_verified(env):
    p = env.add("Africa", album="70s Hits")
    env.answers["confirm"] = set()
    result, ctx = env.run()
    assert result.files_changed == 1 and env.album(p)[0] is None
    assert AlbumFillStage().verify_effect(ctx, result) == []
    env.conn.execute("UPDATE archive SET album='70s Hits' WHERE file_path=?", (p,))
    assert AlbumFillStage().verify_effect(ctx, result), "the rejected name came back unnoticed"


def test_a_cleared_album_filled_back_by_a_source_is_verified(env):
    """AcoustID found Santana's "Shaman" after the text check could not; the
    self-check flagged it as the rejected album come back (2026-10-23)."""
    p = env.add("Africa", album="Toto IV")
    env.answers["confirm"] = set()
    env.answers["acoustid"] = [_rg("r1", "Toto IV")]
    result, ctx = env.run()
    assert env.album(p)[0] == "Toto IV"
    assert AlbumFillStage().verify_effect(ctx, result) == []


def test_an_edit_keeps_its_arriving_album_and_is_not_searched_by_text(env):
    """An "(Edit)" is its own cut: neither the arrival check nor a text search
    may give it the studio album by name (Codex review of #232). "Original"
    is not a version here: the original is the studio recording."""
    p = env.add("Rosanna (Edit)", album="Rosanna - Single")
    q = env.add("Africa (Edit)")
    env.answers["confirm"] = set()
    env.answers["acoustid"] = []
    env.answers["deezer"] = [
        {"artist": {"name": "Toto"}, "title": "Africa", "album": {"title": "Toto IV"}}
    ]
    env.run()
    assert env.calls["confirm"] == [] and env.calls["deezer"] == []
    assert env.album(p)[0] == "Rosanna - Single" and env.album(q)[0] is None


def test_edit_as_a_word_of_the_title_is_not_a_version(env):
    """ "Edit the Sad Parts" is a song: searched by text like any other (Codex review of #232)."""
    q = env.add("Edit the Sad Parts", artist="Fiona")
    env.answers["acoustid"] = []
    env.answers["deezer"] = [
        {
            "artist": {"name": "Fiona"},
            "title": "Edit the Sad Parts",
            "album": {"title": "Studio LP"},
        }
    ]
    env.run()
    assert env.calls["deezer"] == ["Edit the Sad Parts"] and env.album(q)[0] == "Studio LP"


@pytest.mark.parametrize(
    ("title", "version"),
    [("Song (Edit)", True), ("Song (Single Edit)", True), ("Song - Edit", True),
     ("Song (Edit the Script)", False), ("Edit the Sad Parts", False)],
)  # fmt: skip
def test_edit_is_a_version_only_as_a_whole_label(title, version):
    """Codex review of #232, round 3: "(Edit the Script)" is part of the title."""
    assert af._names_a_version(title) is version


def test_a_live_recording_keeps_its_live_album(env):
    """Grey, 2026-10-23: Hendrix's live "Tax Free" arrived on "Miami Pop Festival";
    the studio-only check rejected it and a text search gave it "War Heroes"."""
    p = env.add("Tax Free", artist="Jimi Hendrix", album="Miami Pop Festival")
    env.answers["confirm"] = set()
    env.answers["acoustid"] = [_rg("m", "Miami Pop Festival", "Jimi Hendrix", secondary=["Live"])]
    env.run()
    assert env.calls["confirm"] == [], "the fingerprint settled it"
    assert env.album(p)[0] == "Miami Pop Festival"


def test_a_live_recording_is_never_given_a_studio_album_by_name(env):
    p = env.add("Tax Free", artist="Jimi Hendrix")
    env.answers["acoustid"] = [_rg("m", "Miami Pop Festival", "Jimi Hendrix", secondary=["Live"])]
    env.answers["discogs"] = [
        {"title": "Jimi Hendrix - War Heroes", "format": ["LP", "Album"], "year": "1972"}
    ]
    env.run()
    assert env.calls["discogs"] == [] and env.album(p)[0] is None


def test_a_compilation_the_recording_is_on_is_still_not_kept(env):
    p = env.add("Africa", album="70s Hits")
    env.answers["confirm"] = set()
    env.answers["acoustid"] = [_rg("c", "70s Hits", secondary=["Compilation"])]
    env.run()
    assert env.album(p)[0] != "70s Hits"


def test_a_classical_work_is_not_checked(env):
    """Horowitz's "Mozart: Piano Concerto No. 23 ... K. 488" lost its album (2026-10-23)."""
    p = env.add("Mozart: Piano Concerto No. 23 In A Major, K. 488: II. Adagio", artist="Vladimir Horowitz",
                album="Mozart: Piano Concerto No. 23")  # fmt: skip
    env.answers["confirm"] = set()
    env.run()
    assert env.calls["confirm"] == [] and env.album(p)[0] == "Mozart: Piano Concerto No. 23"


def test_a_fingerprint_failure_still_lets_musicbrainz_check_the_album(env):
    """Codex review of #233: an AcoustID timeout skipped MusicBrainz as well."""
    p = env.add("Africa", album="Toto IV")
    env.answers["acoustid"] = Unavailable("timeout")
    env.answers["confirm"] = {"Toto IV"}
    env.run()
    assert env.calls["confirm"] == ["Toto IV"] and env.album(p)[0] == "Toto IV"


def test_a_fingerprint_failure_and_a_musicbrainz_no_keep_the_album_for_next_run(env):
    """Codex review of #233, round 3: with AcoustID down, the studio-only search
    said no to "Miami Pop Festival" and the live album was cleared."""
    p = env.add("Tax Free", artist="Jimi Hendrix", album="Miami Pop Festival")
    env.answers["acoustid"] = Unavailable("timeout")
    env.answers["confirm"] = set()
    env.run()
    stamp = env.conn.execute(
        "SELECT album_verified_at FROM archive WHERE file_path=?", (p,)
    ).fetchone()[0]
    assert env.album(p)[0] == "Miami Pop Festival" and stamp is None, "asked again next run"


def test_a_live_recording_tagged_with_a_studio_album_is_not_confirmed_by_title(env):
    """Codex review of #233, round 4: the fingerprint knew the live "Tax Free",
    and a title search still confirmed the studio "War Heroes" it arrived with."""
    p = env.add("Tax Free", artist="Jimi Hendrix", album="War Heroes")
    env.answers["acoustid"] = [_rg("m", "Miami Pop Festival", "Jimi Hendrix", secondary=["Live"])]
    env.answers["confirm"] = {"War Heroes"}
    env.run()
    assert env.album(p)[0] != "War Heroes"


def test_with_no_fingerprint_answer_a_live_album_still_confirms(env):
    """Codex review of #233, round 4: AcoustID knew no release for the live take,
    and the studio-only search cleared "Miami Pop Festival"."""
    p = env.add("Tax Free", artist="Jimi Hendrix", album="Miami Pop Festival")
    env.answers["acoustid"] = []
    env.answers["confirm"] = set()
    env.answers["confirm_live"] = {"Miami Pop Festival"}
    env.run()
    assert env.album(p)[0] == "Miami Pop Festival"


@pytest.mark.parametrize(("live_ok", "confirmed"), [(False, False), (True, True)])
def test_musicbrainz_counts_a_live_album_only_when_asked(live_ok, confirmed):
    rec = {"score": 100, "title": "Tax Free", "artist-credit": [{"name": "Jimi Hendrix"}],
           "releases": [{"title": "Miami Pop Festival", "status": "Official", "date": "2013",
                         "release-group": {"primary-type": "Album", "secondary-types": ["Live"]}}]}  # fmt: skip
    ok, _ = af.choose_mb_confirmation(
        [rec], "Jimi Hendrix", "Tax Free", "Miami Pop Festival", live_ok=live_ok
    )
    assert ok is confirmed


def test_a_live_take_also_on_a_compilation_is_still_live(env):
    p = env.add("Tax Free", artist="Jimi Hendrix")
    env.answers["acoustid"] = [
        _rg("m", "Miami Pop Festival", "Jimi Hendrix", secondary=["Live"]),
        _rg("c", "Hendrix Best Of", "Jimi Hendrix", secondary=["Compilation"]),
    ]
    env.answers["discogs"] = [
        {"title": "Jimi Hendrix - War Heroes", "format": ["LP", "Album"], "year": "1972"}
    ]
    env.run()
    assert env.calls["discogs"] == [] and env.album(p)[0] is None


@pytest.mark.parametrize("secondary", [["Remix"], ["DJ-mix"]])
def test_a_remix_or_dj_mix_album_is_not_confirmed_by_the_fingerprint(env, secondary):
    env.add("Africa", album="Africa Remixed")
    env.answers["acoustid"] = [_rg("r", "Africa Remixed", secondary=secondary)]
    env.answers["confirm"] = set()
    env.run()
    assert env.calls["confirm"] == ["Africa Remixed"], "only MusicBrainz can confirm it"


def test_a_known_composers_name_before_a_colon_is_classical(env):
    """Grey, 2026-10-23, option B: "Mozart: ..." with Mozart a known composer."""
    env.cfg.meta_dir.mkdir(parents=True, exist_ok=True)
    (env.cfg.meta_dir / "Composer_Canon.tsv").write_text(
        "Wolfgang Amadeus Mozart\tWolfgang Amadeus Mozart\n", encoding="utf-8"
    )
    p = env.add("Mozart: Piano Concerto No. 23 in A major: II. Adagio", artist="Vladimir Horowitz",
                album="Mozart Concertos")  # fmt: skip
    q = env.add("Bach: Goldberg Variations: Aria", artist="Glenn Gould", album="Goldberg")
    env.conn.execute(
        "INSERT INTO archive (file_path, status, artist, genre) VALUES ('/c', 'CATALOGUED', 'Johann Sebastian Bach', 'Classical')"
    )
    env.conn.commit()
    env.answers["confirm"] = set()
    env.run()
    assert env.calls["confirm"] == []
    assert env.album(p)[0] == "Mozart Concertos" and env.album(q)[0] == "Goldberg"


def test_a_form_word_alone_is_not_classical(env):
    """ "Symphony of Destruction" is Megadeth's: its arriving album is checked."""
    env.add("Symphony of Destruction", artist="Megadeth", album="Greatest Hits")
    env.answers["confirm"] = set()
    env.run()
    assert env.calls["confirm"] == ["Greatest Hits"]


@pytest.mark.parametrize(
    ("artist", "searches"), [("Paul McCartney, Wings", 2), ("Earth, Wind & Fire", 1)]
)
def test_a_joint_credit_that_finds_nothing_is_asked_by_its_first_name(
    monkeypatch, artist, searches
):
    """Batch 2 rerun, 2026-10-24: "Paul McCartney, Wings" found no recording at all,
    and "My Love" lost its album "Red Rose Speedway". A credit that finds nothing
    is asked again by its first name; a band name with a comma is found as it is."""
    rec = {"score": 100, "title": "My Love", "artist-credit": [{"name": "Paul McCartney & Wings"}],
           "releases": [{"title": "Red Rose Speedway", "status": "Official", "date": "1973",
                         "release-group": {"primary-type": "Album", "secondary-types": []}}]}  # fmt: skip
    asked = []

    def _mb(url, headers=None):
        query = parse_qs(urlparse(url).query)["query"][0]
        asked.append(query)
        whole = 'artist:"Earth, Wind & Fire"' in query or 'artist:"Paul McCartney"' in query
        return {"recordings": [rec] if whole else []}

    monkeypatch.setattr(af.time, "sleep", lambda *_: None)
    monkeypatch.setattr(af, "_get_json", _mb)
    if artist.startswith("Earth"):
        rec["artist-credit"] = [{"name": "Earth, Wind & Fire"}]
    ok, _ = af.mb_confirm(artist, "Red Rose Speedway", "My Love")
    assert ok and len(asked) == searches


def _rel_on(title, secondary=None, status="Official", date="1981"):
    return {"title": title, "status": status, "date": date,
            "release-group": {"primary-type": "Album", "secondary-types": secondary or []}}  # fmt: skip


def test_words_in_brackets_are_asked_again_as_plain_words(monkeypatch):
    """Batch 3 rerun #3 (2026-10-25, MusicBrainz's real answers): asked with
    "(We Salute You)" dropped, MusicBrainz gave AC/DC's song only on
    compilations, or with a score of 76; asked with the words kept, it gave the
    recording at 100 on the official album, and the album was not cleared."""
    name = "For Those About To Rock (We Salute You)"
    stripped = [
        {"score": 100, "title": "For Those About to Rock", "artist-credit": [{"name": "AC/DC"}],
         "releases": [_rel_on("For Those About to Rock", ["Compilation"])]},
        # Really 76; below the cut-off here, so that the retry is what confirms.
        {"score": 60, "title": "For Those About to Rock (We Salute You)", "artist-credit": [{"name": "AC/DC"}],
         "releases": [_rel_on("For Those About To Rock", date="2009")]},
    ]  # fmt: skip
    whole = [dict(stripped[1], score=100)]
    asked = []

    def _mb(url, headers=None):
        query = parse_qs(urlparse(url).query)["query"][0]
        asked.append(query)
        return {"recordings": whole if "We Salute You" in query else stripped}

    monkeypatch.setattr(af.time, "sleep", lambda *_: None)
    monkeypatch.setattr(af, "_get_json", _mb)
    ok, why = af.mb_confirm("AC/DC", name, name)
    assert ok and len(asked) == 2, why


def test_the_studio_recording_ranked_below_a_compilation_still_confirms():
    """Batch 5 (2026-10-25, MusicBrainz's real answer): Stevie Wonder's "Living For
    The City" on "Innervisions" was cleared. The recording on the studio album
    scored 76, behind one only on a compilation (100), and 90 was required --
    though title, artist and album must all match exactly anyway. AC/DC's scored
    76 too."""
    recs = [
        _rec(title="Living for the City", artist="Stevie Wonder",
             releases=[_rel_on("Talking Book + Innervisions", ["Compilation"])]),
        _rec(title="Living for the City", artist="Stevie Wonder", score=76,
             releases=[_rel_on("The Definitive Collection", ["Compilation"]), _rel_on("Innervisions", date="1973")]),
    ]  # fmt: skip
    assert af.choose_mb_confirmation(recs, "Stevie Wonder", "Living For The City", "Innervisions")[
        0
    ]


@pytest.mark.parametrize(
    ("arriving", "credited", "ok"),
    [("The Smiths", "The Beatles", False), ("Smiths, The", "The Smiths", True),
     ("AC/DC", "AC/DC", True), ("Mark Ronson", "Mark Ronson feat. Bruno Mars", True)],
)  # fmt: skip
def test_every_name_of_the_arriving_credit_must_be_credited(arriving, credited, ok):
    """Codex review of #246 (reproduced): only the first WORD of the artist was
    looked for in the credit, so "The Smiths" matched "The Beatles"; the 90 score
    had hidden it. Every name of the arriving credit must be one of the credited."""
    recs = [_rec(title="Song", artist=credited, score=76, releases=[_rel_on("Album")])]
    assert af.choose_mb_confirmation(recs, arriving, "Song", "Album")[0] is ok


def test_a_name_without_brackets_is_asked_once(monkeypatch):
    asked = []

    def _mb(url, headers=None):
        asked.append(url)
        return {"recordings": []}

    monkeypatch.setattr(af.time, "sleep", lambda *_: None)
    monkeypatch.setattr(af, "_get_json", _mb)
    assert af.mb_confirm("Toto", "Toto IV", "Rosanna")[0] is False and len(asked) == 1


def test_a_retry_by_first_name_needs_every_name_of_the_credit(monkeypatch):
    """Codex review of #235 (reproduced): "Earth, Wind & Fire" found nothing, the
    retry asked "Earth", and a recording by the band Earth confirmed the album."""
    earth = {"score": 100, "title": "Fantasy", "artist-credit": [{"name": "Earth"}],
             "releases": [{"title": "All 'N All", "status": "Official", "date": "1977",
                           "release-group": {"primary-type": "Album", "secondary-types": []}}]}  # fmt: skip

    def _mb(url, headers=None):
        query = parse_qs(urlparse(url).query)["query"][0]
        return {"recordings": [earth] if 'artist:"Earth"' in query else []}

    monkeypatch.setattr(af.time, "sleep", lambda *_: None)
    monkeypatch.setattr(af, "_get_json", _mb)
    assert af.mb_confirm("Earth, Wind & Fire", "All 'N All", "Fantasy")[0] is False


def _credit_rec(credit, title="Song", album="Album"):
    return {"score": 100, "title": title, "artist-credit": [{"name": credit}],
            "releases": [{"title": album, "status": "Official", "date": "2000",
                          "release-group": {"primary-type": "Album", "secondary-types": []}}]}  # fmt: skip


@pytest.mark.parametrize(
    ("credit", "full", "retry", "confirmed"),
    [
        # a solo "John Lennon Paul McCartney" is not the joint "John Lennon, Paul McCartney"
        ("John Lennon, Paul McCartney", [], [_credit_rec("John Lennon Paul McCartney")], False),
        # a stray first hit does not skip the retry
        (
            "Paul McCartney, Wings",
            [_credit_rec("Paul McCartney & Wings", title="Other Song")],
            [_credit_rec("Paul McCartney & Wings")],
            True,
        ),
    ],
)
def test_a_retry_names_the_same_acts_and_is_not_skipped_by_a_stray_hit(
    monkeypatch, credit, full, retry, confirmed
):
    """Codex review of #235, round 2 (both reproduced)."""
    monkeypatch.setattr(af.time, "sleep", lambda *_: None)
    monkeypatch.setattr(
        af,
        "_get_json",
        lambda url, headers=None: {
            "recordings": full
            if f'artist:"{credit}"' in parse_qs(urlparse(url).query)["query"][0]
            else retry
        },
    )
    assert af.mb_confirm(credit, "Album", "Song")[0] is confirmed


def test_a_band_named_with_commas_is_never_split_into_acts(monkeypatch):
    """Codex review of #235, round 3 (reproduced): "Earth, Wind & Fire" was confirmed
    by a recording credited to three acts named Earth, Wind and Fire."""
    asked = []
    three = _credit_rec("Earth & Wind & Fire")

    def _mb(url, headers=None):
        asked.append(url)
        return {"recordings": [] if len(asked) == 1 else [three]}

    monkeypatch.setattr(af.time, "sleep", lambda *_: None)
    monkeypatch.setattr(af, "_get_json", _mb)
    assert af.mb_confirm("Earth, Wind & Fire", "Album", "Song")[0] is False and len(asked) == 1


def _named(*acts):
    """An artist credit as MusicBrainz gives it: (credited name, real name, joinphrase)."""
    return [{"name": n, "artist": {"name": real}, "joinphrase": j} for n, real, j in acts]


@pytest.mark.parametrize(
    ("arriving", "credit"),
    [
        # Batch 7 (2026-10-25, MusicBrainz's real answer): credited "Nilsson"
        ("Harry Nilsson", _named(("Nilsson", "Harry Nilsson", ""))),
        # Batch 11: "RAM" is credited "Paul & Linda McCartney"
        ("Paul McCartney, Linda McCartney",
         _named(("Paul", "Paul McCartney", " & "), ("Linda McCartney", "Linda McCartney", ""))),
    ],
)  # fmt: skip
def test_an_act_credited_by_another_name_is_still_credited(arriving, credit):
    rec = {"score": 100, "title": "Song", "artist-credit": credit, "releases": [_rel_on("Album")]}
    assert af.choose_mb_confirmation([rec], arriving, "Song", "Album")[0]


def test_an_act_is_also_asked_by_its_musicbrainz_name(monkeypatch):
    """Batch 7: artist:"Harry Nilsson" found nothing (the credit says "Nilsson");
    artistname:"Harry Nilsson" found "Without You" on "Nilsson Schmilsson"."""
    rec = {"score": 100, "title": "Without You", "artist-credit": _named(("Nilsson", "Harry Nilsson", "")),
           "releases": [_rel_on("Nilsson Schmilsson", date="1971")]}  # fmt: skip

    def _mb(url, headers=None):
        query = parse_qs(urlparse(url).query)["query"][0]
        return {"recordings": [rec] if 'artistname:"Harry Nilsson"' in query else []}

    monkeypatch.setattr(af.time, "sleep", lambda *_: None)
    monkeypatch.setattr(af, "_get_json", _mb)
    assert af.mb_confirm("Harry Nilsson", "Nilsson Schmilsson", "Without You")[0]


@pytest.mark.parametrize(
    ("arriving", "credit", "ok"),
    [
        # Batch 7: MusicBrainz credits "Cheap Thrills" to the band alone
        ("Big Brother & The Holding Company, Janis Joplin",
         _named(("Big Brother & the Holding Company", "Big Brother & the Holding Company", "")), True),
        # Batch 11: "Back To The Egg" is credited to Wings alone
        ("Wings, Paul McCartney", _named(("Wings", "Wings", "")), True),
        # an act the arriving credit does not name is not ours
        ("Wings, Paul McCartney", _named(("Wings", "Wings", " & "), ("Elvis Costello", "Elvis Costello", "")), False),
        # Codex review of #249 (reproduced): a band "Big Brother" is not part of ours
        ("Big Brother & The Holding Company, Janis Joplin", _named(("Big Brother", "Big Brother", "")), False),
        # Codex review of #249, round 2 (reproduced): a band named as a list stays one act
        ("Earth, Wind & Fire, Maurice White", _named(("Earth", "Earth", "")), False),
        ("Earth, Wind & Fire, Maurice White", _named(("Earth, Wind & Fire", "Earth, Wind & Fire", "")), True),
        # Codex review of #249, round 3 (reproduced): "The" is not "The The" in a retry either
        ("The The, Matt Johnson", _named(("The", "The", "")), False),
    ],
)  # fmt: skip
def test_a_joint_credit_is_confirmed_by_a_credit_naming_only_its_acts(
    monkeypatch, arriving, credit, ok
):
    rec = {"score": 100, "title": "Song", "artist-credit": credit, "releases": [_rel_on("Album")]}

    def _mb(url, headers=None):
        query = parse_qs(urlparse(url).query)["query"][0]
        return {"recordings": [] if f'artist:"{arriving}"' in query else [rec]}

    monkeypatch.setattr(af.time, "sleep", lambda *_: None)
    monkeypatch.setattr(af, "_get_json", _mb)
    assert af.mb_confirm(arriving, "Album", "Song")[0] is ok


def test_a_single_act_is_not_confirmed_by_part_of_its_name():
    """Only a joint credit's retry may accept fewer acts: "Big Brother & The Holding
    Company" alone is not confirmed by a band "Big Brother"."""
    rec = {"score": 100, "title": "Song", "artist-credit": _named(("Big Brother", "Big Brother", "")),
           "releases": [_rel_on("Album")]}  # fmt: skip
    assert not af.choose_mb_confirmation(
        [rec], "Big Brother & The Holding Company", "Song", "Album"
    )[0]


@pytest.mark.parametrize(
    ("credited", "ok"), [("The Beatles", False), ("The", False), ("The The", True)]
)
@pytest.mark.parametrize("arriving", ["The The", "The, The"])
def test_the_band_the_the_is_not_any_band(credited, ok, arriving):
    """With articles set aside, "The The" named no act at all, and every credit matched it."""
    recs = [_rec(title="Song", artist=credited, releases=[_rel_on("Album")])]
    assert af.choose_mb_confirmation(recs, arriving, "Song", "Album")[0] is ok


# Grey, 2026-10-26: an artist's own soundtrack album is a real album ("Purple
# Rain", "A Hard Day's Night", "Help!"); a film's various-artists soundtrack is not.


def test_an_artists_own_soundtrack_is_their_album(env):
    """MusicBrainz types Prince's "Purple Rain" Album + Soundtrack; it was never filled."""
    p = env.add("When Doves Cry", artist="Prince")
    env.answers["acoustid"] = [
        _rg("pr", "Purple Rain", "Prince", secondary=["Soundtrack"]),
        _rg("h", "The Hits 1", "Prince", secondary=["Compilation"]),
    ]
    env.run()
    assert env.album(p)[0] == "Purple Rain"


def test_a_various_artists_soundtrack_is_not_the_artists_album(env):
    p = env.add("It Will Rain", artist="Bruno Mars")
    env.answers["acoustid"] = [
        _rg("tw", "The Twilight Saga: Breaking Dawn", "Various Artists", secondary=["Soundtrack"])
    ]
    env.run()
    assert env.album(p)[0] is None


def test_an_arriving_own_soundtrack_is_kept_by_the_fingerprint(env):
    """Batch 10 (2026-10-25): Prince's "When Doves Cry" arrived on "Purple Rain" and lost it."""
    p = env.add("When Doves Cry", artist="Prince", album="Purple Rain")
    env.answers["confirm"] = set()
    env.answers["acoustid"] = [_rg("pr", "Purple Rain", "Prince", secondary=["Soundtrack"])]
    env.run()
    assert env.calls["confirm"] == [], "the fingerprint settled it"
    assert env.album(p)[0] == "Purple Rain"


_PURPLE_RAIN_CREDIT = ("Prince", "The Revolution")


@pytest.mark.parametrize(
    ("release_credit", "ok"), [(_PURPLE_RAIN_CREDIT, True), (("Various Artists",), False)]
)
def test_musicbrainz_confirms_an_artists_own_soundtrack(release_credit, ok):
    joins = [" & "] * (len(release_credit) - 1) + [""]
    rel = dict(_rel_on("Purple Rain", ["Soundtrack"], date="1984"))
    rel["artist-credit"] = [
        {"name": n, "joinphrase": j} for n, j in zip(release_credit, joins, strict=True)
    ]
    rec = {"score": 100, "title": "When Doves Cry", "releases": [rel],
           "artist-credit": [{"name": "Prince", "joinphrase": " & "}, {"name": "The Revolution"}]}  # fmt: skip
    assert af.choose_mb_confirmation([rec], "Prince", "When Doves Cry", "Purple Rain")[0] is ok


def test_the_artists_own_live_soundtrack_counts_where_a_live_album_may(env):
    """Both rulings at once: a live recording keeps its live album (2026-10-23), and
    the artist's own soundtrack is a real album (2026-10-26) -- "The Last Waltz"."""
    p = env.add("The Weight", artist="The Band", album="The Last Waltz")
    env.answers["confirm"] = set()
    env.answers["acoustid"] = [
        _rg("lw", "The Last Waltz", "The Band", secondary=["Live", "Soundtrack"])
    ]
    env.run()
    assert env.calls["confirm"] == [] and env.album(p)[0] == "The Last Waltz"


# Grey, 2026-10-26 (option A): titles and credits stay as released; the album
# check sees MusicBrainz's form of them as the same song.


def _aid_answer(title, artists, groups):
    rec = {"id": "r1", "title": title, "artists": [{"name": a} for a in artists],
           "duration": 200, "releasegroups": groups}  # fmt: skip
    return {"status": "ok", "results": [{"score": 0.99, "recordings": [rec]}]}


@pytest.mark.parametrize(
    ("artist", "title", "mb_title", "mb_artists", "found"),
    [
        # Batch 8: MusicBrainz writes "(Putting Up With) The Joneses"
        ("Spirit Of The West", "Puttin' Up With The Joneses", "(Putting Up With) The Joneses",
         ["Spirit of the West"], True),
        # Batch 11: a guest MusicBrainz does not credit
        ("The Chieftains, Brendan Begley", "The Arrival Of The Wren Boys",
         "Medley: “The Wren! The Wren!”: The Arrival of the Wren Boys", ["The Chieftains"], True),
        ("The Chieftains, Kevin Conneff, The Voice Squad", "The Dingle Set - Dance",
         "Medley: “The Wren! The Wren!”: The Dingle Set—Dance", ["The Chieftains"], True),
        # an act we do not name is not our recording
        ("The Chieftains, Brendan Begley", "The Arrival Of The Wren Boys",
         "The Arrival of the Wren Boys", ["The Chieftains", "Sting"], False),
    ],
)  # fmt: skip
def test_the_fingerprint_finds_our_song_in_musicbrainz_s_form(
    monkeypatch, artist, title, mb_title, mb_artists, found
):
    groups = [{"id": "g", "title": "Album", "type": "Album", "secondarytypes": [],
               "artists": [{"name": mb_artists[0]}]}]  # fmt: skip
    monkeypatch.setattr(af, "_get_json", lambda url: _aid_answer(mb_title, mb_artists, groups))
    assert bool(af.acoustid_release_groups("FP", 200, "k", artist, title)) is found


def test_a_dropped_g_is_the_same_title():
    assert af.same_name("Puttin' Up With The Joneses", "(Putting Up With) The Joneses")
    assert not af.same_name("Puttin' On The Ritz", "Putting It Off")


def test_a_title_with_a_dropped_g_is_asked_again_spelled_out(monkeypatch):
    """Batch 8: recording:"Puttin' Up With The Joneses" finds nothing; MusicBrainz spells it out."""
    rec = {"score": 100, "title": "(Putting Up With) The Joneses",
           "artist-credit": [{"name": "Spirit of the West"}], "releases": [_rel_on("Save This House")]}  # fmt: skip

    def _mb(url, headers=None):
        query = parse_qs(urlparse(url).query)["query"][0]
        return {"recordings": [rec] if "Putting Up With The Joneses" in query else []}

    monkeypatch.setattr(af.time, "sleep", lambda *_: None)
    monkeypatch.setattr(af, "_get_json", _mb)
    ok, _ = af.mb_confirm("Spirit Of The West", "Save This House", "Puttin' Up With The Joneses")
    assert ok


_EWF_SONGS = {"earthwindandfire": 9}


@pytest.mark.parametrize(
    ("artist", "acts", "split"),
    [
        # Grey, 2026-10-26: the library has 9 songs by "Earth, Wind & Fire", none by "Earth"
        ("Maurice White, Earth, Wind & Fire", _EWF_SONGS, ["Maurice White", "Earth, Wind & Fire"]),
        ("Maurice White, Earth, Wind & Fire", None, ["Maurice White", "Earth", "Wind & Fire"]),
        ("Earth, Wind & Fire, Maurice White", None, ["Earth, Wind & Fire", "Maurice White"]),
        ("Wings, Paul McCartney", {"wingspaulmccartney": 3, "paulmccartney": 40}, ["Wings", "Paul McCartney"]),
    ],
)  # fmt: skip
def test_a_band_named_as_a_list_is_one_act_where_the_library_says_so(artist, acts, split):
    assert af._joint_acts(artist, acts) == split


def test_a_band_earth_does_not_confirm_maurice_white_with_earth_wind_and_fire():
    """Codex review of #249, round 4: the listed band second in the credit was split."""
    rec = {"score": 100, "title": "Song", "artist-credit": [{"name": "Earth"}],
           "releases": [_rel_on("Album")]}  # fmt: skip
    assert not af.choose_mb_confirmation(
        [rec], "Maurice White, Earth, Wind & Fire", "Song", "Album", only_ours=True, acts=_EWF_SONGS
    )[0]


def test_a_dropped_g_with_a_curly_apostrophe_is_the_same_title():
    """Codex review of #251 (reproduced): streaming tags write "Puttin’"."""
    assert af.same_name("Puttin’ Up With The Joneses", "(Putting Up With) The Joneses")


def test_a_joint_credit_is_asked_again_with_its_title_spelled_out(monkeypatch):
    """Codex review of #251 (reproduced): the first act and the spelled-out title
    were never asked together."""
    rec = {"score": 100, "title": "(Putting Up With) The Joneses",
           "artist-credit": [{"name": "Spirit of the West"}], "releases": [_rel_on("Save This House")]}  # fmt: skip

    def _mb(url, headers=None):
        query = parse_qs(urlparse(url).query)["query"][0]
        both = 'artist:"Spirit Of The West"' in query and "Putting Up With The Joneses" in query
        return {"recordings": [rec] if both else []}

    monkeypatch.setattr(af.time, "sleep", lambda *_: None)
    monkeypatch.setattr(af, "_get_json", _mb)
    ok, _ = af.mb_confirm(
        "Spirit Of The West, Guest Fiddler", "Save This House", "Puttin' Up With The Joneses"
    )
    assert ok


@pytest.mark.parametrize("album", ["Platinum & Gold", "Platinum and Gold"])
def test_an_album_called_platinum_and_gold_is_not_filtered(album):
    """Only the named series is filtered, and the series says "Collection".

    An album may be called "Platinum & Gold" without being the series; that is
    the same mistake as refusing "Gold" itself (CodeRabbit on #339,
    2026-11-27).
    """
    assert (
        af.choose_from_itunes([_it("Rosanna", album, "1982-03-01")], "Toto", "Rosanna")[0] == album
    )


class _Resp:
    def __init__(self, payload: bytes = b'{"ok": true}'):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self) -> bytes:
        return self._payload


def test_a_busy_reply_retries_and_honours_retry_after(monkeypatch):
    sleeps: list[float] = []
    calls: list[str] = []
    headers = Message()
    headers["Retry-After"] = "7"
    monkeypatch.setattr(af, "_network_check", lambda url: None)
    monkeypatch.setattr(af.time, "sleep", sleeps.append)

    def fake_urlopen(req, timeout=0):
        calls.append(req.full_url)
        if len(calls) == 1:
            raise urllib.error.HTTPError(req.full_url, 503, "busy", headers, None)
        return _Resp()

    monkeypatch.setattr(af, "urlopen", fake_urlopen)
    assert af._get_json("https://example.test/x") == {"ok": True}
    assert len(calls) == 2
    assert sleeps[0] == pytest.approx(7.0)


def _http_error(code: int = 503, headers: Message | None = None):
    return urllib.error.HTTPError(
        "https://example.test/x", code, "busy", headers or Message(), None
    )


def test_an_oversized_retry_after_cools_down_later_lookups(monkeypatch):
    calls: list[str] = []
    sleeps: list[float] = []
    headers = Message()
    headers["Retry-After"] = "120"
    monkeypatch.setattr(af, "_network_check", lambda url: None)
    monkeypatch.setattr(af.time, "sleep", sleeps.append)

    def fake_urlopen(req, timeout=0):
        calls.append(req.full_url)
        raise urllib.error.HTTPError(req.full_url, 503, "busy", headers, None)

    monkeypatch.setattr(af, "urlopen", fake_urlopen)
    with pytest.raises(Unavailable):
        af._get_json("https://example.test/first")
    assert af._COOLDOWN.remaining() > 0, "the long wait did not start the cooldown"
    with pytest.raises(Unavailable):
        af._get_json("https://example.test/second")
    assert len(calls) == 1, "a later lookup ignored the site's long wait"
    assert sleeps == [], "it waited through the long pause instead of deferring"


def test_an_oversized_retry_after_on_the_last_attempt_cools_down_later_lookups(monkeypatch):
    calls: list[str] = []
    sleeps: list[float] = []
    oversized = Message()
    oversized["Retry-After"] = "120"
    monkeypatch.setattr(af, "_network_check", lambda url: None)
    monkeypatch.setattr(af.time, "sleep", sleeps.append)

    def fake_urlopen(req, timeout=0):
        calls.append(req.full_url)
        headers = oversized if len(calls) == af.BUSY_ATTEMPTS else Message()
        raise urllib.error.HTTPError(req.full_url, 503, "busy", headers, None)

    monkeypatch.setattr(af, "urlopen", fake_urlopen)
    with pytest.raises(Unavailable):
        af._get_json("https://example.test/first")
    assert len(calls) == af.BUSY_ATTEMPTS
    assert sleeps == [2.0, 4.0, 8.0]
    assert af._COOLDOWN.remaining() > 0, "the final attempt ignored the long wait"
    with pytest.raises(Unavailable):
        af._get_json("https://example.test/second")
    assert len(calls) == af.BUSY_ATTEMPTS, "a later lookup ignored the site's long wait"


def test_retry_after_accepts_http_dates_and_rejects_bad_values():
    header = Message()
    header["Retry-After"] = format_datetime(
        datetime.now(timezone.utc) + timedelta(seconds=20), usegmt=True
    )
    assert retry_after_seconds(_http_error(headers=header)) >= 15.0
    for raw in ["NaN", "inf", "-inf", "Wed, 01 Jan 999999999999999 00:00:00 GMT"]:
        bad = Message()
        bad["Retry-After"] = raw
        assert retry_after_seconds(_http_error(headers=bad)) is None


def test_transient_busy_recovers_after_more_than_one_retry(monkeypatch):
    sleeps: list[float] = []
    calls: list[str] = []
    monkeypatch.setattr(af, "_network_check", lambda url: None)
    monkeypatch.setattr(af.time, "sleep", sleeps.append)

    def fake_urlopen(req, timeout=0):
        calls.append(req.full_url)
        if len(calls) <= 2:
            raise urllib.error.HTTPError(req.full_url, 503, "busy", Message(), None)
        return _Resp()

    monkeypatch.setattr(af, "urlopen", fake_urlopen)
    assert af._get_json("https://example.test/x") == {"ok": True}
    assert len(calls) == 3
    assert sleeps == [2.0, 4.0]


def test_non_busy_http_error_is_not_retried(monkeypatch):
    sleeps: list[float] = []
    calls: list[str] = []
    monkeypatch.setattr(af, "_network_check", lambda url: None)
    monkeypatch.setattr(af.time, "sleep", sleeps.append)

    def fake_urlopen(req, timeout=0):
        calls.append(req.full_url)
        raise urllib.error.HTTPError(req.full_url, 403, "forbidden", Message(), None)

    monkeypatch.setattr(af, "urlopen", fake_urlopen)
    with pytest.raises(Unavailable):
        af._get_json("https://example.test/x")
    assert len(calls) == 1 and sleeps == []


def test_malformed_json_is_not_retried(monkeypatch):
    sleeps: list[float] = []
    calls: list[str] = []
    monkeypatch.setattr(af, "_network_check", lambda url: None)
    monkeypatch.setattr(af.time, "sleep", sleeps.append)

    def fake_urlopen(req, timeout=0):
        calls.append(req.full_url)
        return _Resp(b"not json")

    monkeypatch.setattr(af, "urlopen", fake_urlopen)
    with pytest.raises(Unavailable):
        af._get_json("https://example.test/x")
    assert len(calls) == 1 and sleeps == []


def test_transport_error_retries_then_defers(monkeypatch):
    sleeps: list[float] = []
    calls: list[str] = []
    monkeypatch.setattr(af, "_network_check", lambda url: None)
    monkeypatch.setattr(af.time, "sleep", sleeps.append)

    def fake_urlopen(req, timeout=0):
        calls.append(req.full_url)
        raise urllib.error.URLError("Network is unreachable")

    monkeypatch.setattr(af, "urlopen", fake_urlopen)
    with pytest.raises(Unavailable):
        af._get_json("https://example.test/x")
    assert len(calls) == 4, "initial try + 3 retries"
    assert sleeps == [2.0, 4.0, 8.0]


def test_cooldown_does_not_follow_into_the_next_stage_run(env):
    p = env.add("Rosanna")
    env.answers["acoustid"] = []
    af._COOLDOWN.start(120)

    env.run()

    assert env.calls["acoustid"] == ["FP"], "a new run stayed in the old cooldown"
    assert env.album(p)[1] is not None, "the row was deferred instead of asked"


def test_consecutive_no_answer_rows_stop_live_lookups(env):
    paths = [env.add(f"Song {i}") for i in range(6)]
    env.answers["acoustid"] = Unavailable("HTTP Error 503: Service Temporarily Unavailable")

    result, _ = env.run()

    assert len(env.calls["acoustid"]) == 5, "3 failures + 2 probes, then stop"
    assert all(env.album(p) == (None, None) for p in paths), "deferred rows stay unstamped"
    assert any("stopped live site lookups" in n for n in result.notes), result.notes


def test_no_lookup_rows_do_not_use_or_reset_breaker_probes(env):
    # A2 and A5 need no live lookup: no fingerprint and a version title.
    paths = [
        env.add("Alpha", artist="A1", fp="A1"),  # no answer 1
        env.add("Beta (Live)", artist="A2", fp=""),  # nothing to ask
        env.add("Gamma", artist="A3", fp="A3"),  # no answer 2
        env.add("Delta", artist="A4", fp="A4"),  # no answer 3 -> breaker trips, 2 probes
        env.add("Epsilon (Live)", artist="A5", fp=""),  # nothing to ask
        env.add("Zeta", artist="A6", fp="A6"),  # probe 1 fails
        env.add("Eta", artist="A7", fp="A7"),  # probe 2 fails
        env.add("Theta", artist="A8", fp="A8"),  # deferred, no probe left
    ]
    env.answers["acoustid"] = Unavailable("HTTP Error 503: Service Temporarily Unavailable")

    result, _ = env.run()

    assert env.calls["acoustid"] == ["A1", "A3", "A4", "A6", "A7"], (
        "only real lookups may use attempts or probes"
    )
    assert all(env.album(p) == (None, None) for p in paths), "rows stay unstamped"
    assert any("2 nothing to ask" in n for n in result.notes), result.notes
    assert any("1 row(s) left for a later run" in n for n in result.notes), result.notes


def test_an_answered_lookup_resets_the_breaker(env):
    paths = [env.add(title, artist=artist, fp=fp) for title, artist, fp in [
        ("Alpha", "A1", "A1"),
        ("Beta", "A2", "A2"),
        ("Gamma", "A3", "A3"),
        ("Delta", "A4", "A4"),
        ("Epsilon", "A5", "A5"),
        ("Zeta", "A6", "A6"),
        ("Eta", "A7", "A7"),
    ]]  # fmt: skip

    def acoustid(fp):
        if fp == "A3":
            return []  # a real answer: no release groups
        raise Unavailable("HTTP Error 503: Service Temporarily Unavailable")

    env.answers["acoustid"] = acoustid

    result, _ = env.run()

    assert env.calls["acoustid"] == ["A1", "A2", "A3", "A4", "A5", "A6", "A7"]
    assert not any("stopped live site lookups" in n for n in result.notes), result.notes
    assert all(env.album(p)[0] is None for p in paths)


def test_arrived_album_loop_stops_after_repeated_no_answers(env):
    specs = [
        ("A1", "Song", "Album 1"),
        ("A2", "Song", "Album 2"),
        ("A3", "Song (Live)", "Skipped Album"),
        ("A4", "Song", "Album 4"),
        ("A5", "Song", "Album 5"),
        ("A6", "Song", "Album 6"),
        ("A7", "Song", "Album 7"),
    ]
    paths = {a: env.add(title, artist=a, album=album) for a, title, album in specs}
    env.answers["acoustid"] = Unavailable("HTTP Error 503: Service Temporarily Unavailable")
    env.answers["confirm"] = set()

    result, _ = env.run()

    assert env.calls["acoustid"] == ["FP"] * 5, "3 failures + 2 probes, then stop"
    assert env.calls["confirm"] == ["Album 1", "Album 2", "Album 4", "Album 5", "Album 6"], (
        "MusicBrainz was asked only for those rows"
    )
    rows = {
        r["file_path"]: r
        for r in env.conn.execute("SELECT file_path, album, album_verified_at FROM archive")
    }
    for artist, _, album in specs:
        assert rows[paths[artist]]["album"] == album
    assert rows[paths["A3"]]["album_verified_at"].startswith("not asked: the title names")
    for artist in ("A1", "A2", "A4", "A5", "A6", "A7"):
        assert rows[paths[artist]]["album_verified_at"] is None
    assert any("6 arriving album: no answer" in n for n in result.notes), result.notes
    assert any("stopped live site lookups" in n for n in result.notes), result.notes
