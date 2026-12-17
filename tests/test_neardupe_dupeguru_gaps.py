"""Three gaps dupeGuru showed in the near-duplicate finder (Grey, 2026-10-05).

Grey ran dupeGuru over the masters. Of the 202 pairs it listed, our finder did not stage:
  * 91 pairs filed under two artist credits, mostly "Stevie Ray Vaughan" beside
    "Stevie Ray Vaughan & Double Trouble" (the artist buckets never compared them);
  * 19 live pairs, 10 of them the same performance, kept apart by the live guard because the
    titles differed only by "-" against "/" or the lengths by 1.3 s, and "Copacabana (At The
    Copa)" was taken for a live recording because of "at the".
"""

from __future__ import annotations

import pytest

from musaeus.config import MusicConfig
from musaeus.context import RunContext
from musaeus.db import open_db, upsert_archive
from musaeus.stages.neardupe import (
    NearDupeStage,
    _has_live_marker,
    _primary_artist_key,
    _same_take,
)


@pytest.fixture
def ctx(tmp_path):
    meta = tmp_path / "MetaData"
    meta.mkdir()
    (meta / "artist_canon.tsv").write_text("", encoding="utf-8")
    cfg = MusicConfig(
        vault_root=tmp_path, inbox=tmp_path / "INBOX", staging=tmp_path / "STAGING",
        quarantine=tmp_path / "Q", runs_root=tmp_path / "RUNS", meta_dir=meta,
        alac_library=tmp_path / "ALAC-Library", db_path=tmp_path / "musaeus.db",
    )  # fmt: skip
    return RunContext.new(cfg, open_db(cfg.db_path), dry_run=True)


def _add(ctx, path, artist, title, duration):
    upsert_archive(ctx.conn, {"file_path": path, "status": "CATALOGUED", "artist": artist,
                              "title": title, "duration": duration, "bitrate": 320000,
                              "size_bytes": 5_000_000})  # fmt: skip
    ctx.conn.commit()


def _staged(ctx):
    """Groups staged. A failed stage also stages none, so a 0 must not hide it
    (CodeRabbit review of #257)."""
    result = NearDupeStage().execute(ctx)
    assert result.success, result.errors
    return result.files_changed


@pytest.mark.parametrize(
    ("credit", "want"),
    [
        ("Stevie Ray Vaughan & Double Trouble", "stevie ray vaughan"),
        ("Janis Joplin, Big Brother & The Holding Company", "janis joplin"),
        ("Duke Ellington & His Orchestra", "duke ellington"),
        ("The Bangles, Susanna Hoffs", "bangles"),
        ("Kenny Rogers feat. Dolly Parton", "kenny rogers"),
        ("Stevie Ray Vaughan", ""),  # one artist: no primary to join
        ("Hall And Oates", "hall"),  # offered only if a plain "Hall" bucket exists
    ],
)
def test_the_first_artist_of_a_credit(credit, want):
    assert _primary_artist_key(credit) == want


def test_a_credit_with_a_collaborator_is_compared_with_the_plain_name(ctx, tmp_path):
    _add(ctx, str(tmp_path / "a.m4a"), "Stevie Ray Vaughan", "Testify", 201.6)
    _add(ctx, str(tmp_path / "b.m4a"), "Stevie Ray Vaughan & Double Trouble", "Testify", 201.6)
    assert _staged(ctx) == 1


def test_the_credit_with_a_second_act_at_another_length_is_not_a_copy(ctx, tmp_path):
    # Kenny Rogers "Ruby" 179.2 s with The First Edition, 167.4 s alone:
    # 11.8 s apart, so two recordings (Grey, 2026-12-13).
    _add(ctx, str(tmp_path / "a.m4a"), "Kenny Rogers", "Ruby, Don't Take Your Love To Town", 167.4)
    _add(ctx, str(tmp_path / "b.m4a"), "Kenny Rogers, The First Edition",
         "Ruby, Don't Take Your Love To Town", 179.2)  # fmt: skip
    assert _staged(ctx) == 0


def test_a_credit_with_no_plain_bucket_is_left_alone(ctx, tmp_path):
    _add(ctx, str(tmp_path / "a.m4a"), "Simon & Garfunkel", "The Boxer", 308.0)
    _add(ctx, str(tmp_path / "b.m4a"), "Paul Simon", "The Boxer", 308.0)
    assert _staged(ctx) == 0


def test_one_credit_spelled_two_ways_is_compared(ctx, tmp_path):
    """Pat Travers "Boom Boom" sat twice in one folder: "&" in one credit, "," in the
    other, so the two credit buckets were never compared (follow-up, 2026-10-27)."""
    _add(ctx, str(tmp_path / "a.m4a"), "Pat Travers & Carmine Appice",
         "Boom Boom (Out Go The Lights)", 192.9)  # fmt: skip
    _add(ctx, str(tmp_path / "b.m4a"), "Pat Travers, Carmine Appice",
         "Boom Boom (Out Go The Lights)", 194.2)  # fmt: skip
    assert _staged(ctx) == 1


def test_one_credit_spelled_two_ways_at_another_length_is_not_a_copy(ctx, tmp_path):
    # 37.1 s apart: one song, two recordings (Grey, 2026-12-13).
    _add(ctx, str(tmp_path / "a.m4a"), "Pat Travers & Carmine Appice",
         "Boom Boom (Out Go The Lights)", 192.9)  # fmt: skip
    _add(ctx, str(tmp_path / "b.m4a"), "Pat Travers, Carmine Appice",
         "Boom Boom (Out Go The Lights)", 230.0)  # fmt: skip
    assert _staged(ctx) == 0


def test_two_credits_with_unknown_lengths_are_paired_by_the_song(ctx, tmp_path):
    """One song by its title needs no length (Grey, 2026-11-09). A missing
    length is not evidence of a different recording, so the title still pairs
    them (2026-12-13)."""
    _add(ctx, str(tmp_path / "a.m4a"), "Pat Travers & Carmine Appice",
         "Boom Boom (Out Go The Lights)", None)  # fmt: skip
    _add(ctx, str(tmp_path / "b.m4a"), "Pat Travers, Carmine Appice",
         "Boom Boom (Out Go The Lights)", None)  # fmt: skip
    assert _staged(ctx) == 1


def test_a_credit_naming_one_more_act_is_another_credit(ctx, tmp_path):
    _add(ctx, str(tmp_path / "a.m4a"), "Crosby, Stills & Nash", "Helplessly Hoping", 161.0)
    _add(ctx, str(tmp_path / "b.m4a"), "Crosby, Stills, Nash & Young", "Helplessly Hoping", 161.0)
    assert _staged(ctx) == 0


def test_one_name_is_not_two_names_joined_by_and(ctx, tmp_path):
    """One act, "John Paul", and two, "John & Paul": dropping the "and" made them
    one credit (CodeRabbit review of #257)."""
    _add(ctx, str(tmp_path / "a.m4a"), "John Paul", "Song", 200.0)
    _add(ctx, str(tmp_path / "b.m4a"), "John & Paul", "Song", 200.0)
    assert _staged(ctx) == 0


def test_each_song_is_compared_by_its_own_credit(ctx, tmp_path):
    """Two credits, "John, Paul" and "The John Paul", share one bucket, read by
    its first credit: the solo act met "John & Paul" (CodeRabbit review of #257)."""
    _add(ctx, str(tmp_path / "a.m4a"), "John, Paul", "Other Song", 180.0)
    _add(ctx, str(tmp_path / "b.m4a"), "The John Paul", "Song", 200.0)
    _add(ctx, str(tmp_path / "c.m4a"), "John & Paul", "Song", 200.0)
    assert _staged(ctx) == 0


def test_a_near_spelling_never_splits_a_name(ctx, tmp_path):
    """The canon knows "John & Paul". "John Paul" is close enough to read as that
    duo, so the solo act met "The John, Paul" (CodeRabbit review of #257)."""
    (ctx.config.meta_dir / "artist_canon.tsv").write_text(
        "john & paul\tJohn & Paul\n", encoding="utf-8"
    )
    _add(ctx, str(tmp_path / "a.m4a"), "The John, Paul", "Song", 200.0)
    _add(ctx, str(tmp_path / "b.m4a"), "John Paul", "Song", 200.0)
    assert _staged(ctx) == 0


def test_live_copies_titled_alike_but_for_punctuation_are_one_performance():
    a = {
        "title": "Parisienne Walkways (Live At Royal Albert Hall, London - 1993)",
        "duration": 407.7,
    }
    b = {
        "title": "Parisienne Walkways (Live At Royal Albert Hall, London / 1993)",
        "duration": 407.7,
    }
    assert _same_take(a, b)


def test_live_copies_1_3_seconds_apart_are_one_performance_and_8_seconds_are_not():
    assert _same_take({"title": "Crossroads (Live)", "duration": 258.5},
                      {"title": "Crossroads (Live)", "duration": 259.8})  # fmt: skip
    assert not _same_take({"title": "Do You Feel Like We Do (Live)", "duration": 836.7},
                          {"title": "Do You Feel Like We Do (Live)", "duration": 826.8})  # fmt: skip


def test_at_the_copa_is_not_a_live_marker():
    assert not _has_live_marker("Copacabana (At The Copa) (Long Version)")
    assert _has_live_marker("Seventh Son (Live At Whisky A Go-Go)")
    assert _has_live_marker("Crossroads (Live)")


def test_a_band_named_after_its_leader_is_compared_with_the_leader(ctx, tmp_path):
    """Grey, 2026-10-23: "Jimi Hendrix" arrivals were never compared with the
    library's "The Jimi Hendrix Experience" -- one act."""
    _add(ctx, str(tmp_path / "a.m4a"), "The Jimi Hendrix Experience", "Up From The Skies", 175.0)
    _add(ctx, str(tmp_path / "b.m4a"), "Jimi Hendrix", "Up From The Skies", 175.4)
    assert _staged(ctx) == 1
