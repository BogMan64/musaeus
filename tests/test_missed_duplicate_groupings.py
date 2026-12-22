"""The Desktop "Dublicate groupings" examples (Grey, 2026-12-22).

Four kinds of near-duplicate were missed: a shortened song title, a remix
credited differently, an act-family album credit, and a band named after its
leader. NearDupe and possible-dupes must see each one, and the doctor must
report the duplicate artist-folder families.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from musaeus import possible_dupes as pd
from musaeus.artist_form import folder_artist
from musaeus.config import MusicConfig
from musaeus.context import RunContext
from musaeus.db import open_db, upsert_archive
from musaeus.stages.neardupe import NearDupeStage, _same_song

#: (artist_a, title_a, duration_a, artist_b, title_b, duration_b)
MISSED_PAIRS = [
    (
        "Hamilton",
        "Don't Pull Your Love",
        162.0,
        "Hamilton",
        "Don't Pull Your Love Out On Me Baby (Rerecorded)",
        166.0,
    ),
    (
        "Jimmy Ruffin",
        "What Becomes Of A Broken Heart",
        179.7,
        "Jimmy Ruffin",
        "What Becomes Of The Brokenhearted (Mocean Worker Remix)",
        306.7,
    ),
    (
        "Henry Mancini",
        "The Pink Panther Theme",
        157.3,
        "Henry Mancini & His Orchestra, Plas Johnson",
        'The Pink Panther Theme (From "The Pink Panther")',
        157.3,
    ),
    (
        "Isham Jones & His Orchestra",
        "Stompin' At The Savoy",
        167.7,
        "Isham Jones Orchestra",
        "Stompin' At The Savoy",
        167.2,
    ),
    (
        "Junior Wells",
        "Snatch It Back And Hold It",
        396.5,
        "Junior Wells' Chicago Blues Band With Buddy Guy",
        "Snatch It Back And Hold It",
        173.9,
    ),
]


@pytest.fixture
def ctx(tmp_path: Path):
    meta = tmp_path / "MetaData"
    meta.mkdir()
    (meta / "artist_canon.tsv").write_text("", encoding="utf-8")
    cfg = MusicConfig(
        vault_root=tmp_path,
        inbox=tmp_path / "INBOX",
        staging=tmp_path / "STAGING",
        quarantine=tmp_path / "Q",
        runs_root=tmp_path / "RUNS",
        meta_dir=meta,
        alac_library=tmp_path / "ALAC-Library",
        db_path=tmp_path / "musaeus.db",
    )
    return RunContext.new(cfg, open_db(cfg.db_path), dry_run=True)


@pytest.fixture
def conn(tmp_path: Path):
    c = open_db(tmp_path / "possible.db")
    yield c
    c.close()


def _add(ctx, path: str, artist: str, title: str, duration: float) -> None:
    upsert_archive(
        ctx.conn,
        {
            "file_path": path,
            "status": "CATALOGUED",
            "artist": artist,
            "title": title,
            "duration": duration,
            "bitrate": 256000,
            "size_bytes": 5_000_000,
            "audio_hash": "pcm:" + path,
        },
    )
    ctx.conn.commit()


def _song(conn, path: str, artist: str, title: str, duration: float) -> None:
    upsert_archive(
        conn,
        {
            "file_path": path,
            "status": "CATALOGUED",
            "artist": artist,
            "title": title,
            "duration": duration,
            "codec": "alac",
            "audio_hash": "pcm:" + path,
        },
    )


@pytest.mark.parametrize(
    ("a_artist", "a_title", "a_dur", "b_artist", "b_title", "b_dur"), MISSED_PAIRS
)
def test_neardupe_stages_every_missed_pair(
    ctx, tmp_path, a_artist, a_title, a_dur, b_artist, b_title, b_dur
):
    _add(ctx, str(tmp_path / "a.m4a"), a_artist, a_title, a_dur)
    _add(ctx, str(tmp_path / "b.m4a"), b_artist, b_title, b_dur)
    result = NearDupeStage().execute(ctx)
    assert result.success, result.errors
    assert result.files_changed == 1


@pytest.mark.parametrize(
    ("a_artist", "a_title", "a_dur", "b_artist", "b_title", "b_dur"), MISSED_PAIRS
)
def test_possible_dupes_lists_every_missed_pair(
    conn, a_artist, a_title, a_dur, b_artist, b_title, b_dur
):
    _song(conn, "/m/a.m4a", a_artist, a_title, a_dur)
    _song(conn, "/m/b.m4a", b_artist, b_title, b_dur)
    conn.commit()
    pairs = pd.find(conn)
    assert len(pairs) == 1
    assert pairs[0].why.split(",")[0] in {"same song", "same title"}


def test_from_bracket_named_by_the_title_is_one_song():
    assert _same_song("The Pink Panther Theme", 'The Pink Panther Theme (From "The Pink Panther")')


def test_a_shortened_title_is_not_every_longer_title(ctx, tmp_path):
    # "St. Louis Blues March" is another song, 54 s apart: not an extension match.
    _add(ctx, str(tmp_path / "a.m4a"), "Glenn Miller", "St. Louis Blues", 212.1)
    _add(ctx, str(tmp_path / "b.m4a"), "Glenn Miller", "St. Louis Blues March", 266.3)
    _add(ctx, str(tmp_path / "c.m4a"), "Glenn Miller", "Love", 180.0)
    _add(ctx, str(tmp_path / "d.m4a"), "Glenn Miller", "Love Story", 181.0)
    assert NearDupeStage().execute(ctx).files_changed == 0


def test_a_credit_list_with_ampersand_files_under_the_lead():
    assert folder_artist("Nelly, Paul Wall, Ali & Gipp") == "Nelly"
