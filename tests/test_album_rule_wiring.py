"""The album rule is title case again (Grey, 2026-12-01).

Grey reversed his 2026-10-11 ruling on 2026-12-01: albums take the house
title case again -- "Back in Black", not "Back In Black" -- in tags and
folders. The rule already existed as `title_case.album_title_case` and had
been measured against the live catalogue (1,323 albums, every one a clean
lowering of a minor word, 0 others) before being switched on; what was
missing was the wiring. `normalize._normalise_album` still called
`every_word_capitalised`, the 2026-10-11 rule.

So this file pins the WIRING, not the rule. `album_title_case`'s own guards
(acronyms, interior capitals, digits, hyphen compounds, quoted phrases,
contractions) are measured in tests/test_title_case.py; the controls here
prove the guards survive the seam unchanged.

On the code before this change each test marked "wiring" fails on a VALUE
(`None` or "Back In Black" where "Back in Black" is expected), never on an
import.
"""

from __future__ import annotations

import sqlite3

import pytest

from musaeus.stages.normalize import NormalizeStage, _normalise_album, stored_album

# ── the rule at the one place an album is spelled ───────────────────────────


def test_an_album_takes_title_case_not_every_word():
    """wiring: the 2026-12-01 ruling, and the reason this PR exists."""
    assert _normalise_album("Back In Black") == "Back in Black"
    assert _normalise_album("Highway To Hell") == "Highway to Hell"


def test_an_album_already_in_title_case_has_nothing_to_do():
    """wiring: the idempotence direction. An album the rule has already
    reached must return None, or Normalize changes it on every single run
    and the 'work left undone' check reports a stage that never settles."""
    assert _normalise_album("Back in Black") is None
    assert _normalise_album("Highway to Hell") is None


def test_a_minor_word_at_either_end_keeps_its_capital():
    """The rule, at the seam: "Of" closes the title, so it stays capitalised."""
    assert stored_album("The Best Of") == "The Best Of"


@pytest.mark.parametrize(
    "album",
    [
        "Five-A-Side",  # wiring control: a glued hyphen compound is left alone
        "All 'N All",  # control: an apostrophe word is a truncation
    ],
)
def test_the_guards_survive_the_seam(album):
    """Controls: these return None on the old code too. If the wiring changed
    them, the guards were lost on the way through, not applied."""
    assert _normalise_album(album) is None


def test_an_acronym_survives_inside_a_lowered_album():
    """wiring: "Born in the U.S.A" -- two minor words lowered, U.S.A intact."""
    assert _normalise_album("Born In The U.S.A") == "Born in the U.S.A"


# ── the pinned spelling still wins, and wins last ───────────────────────────


def test_the_pinned_spelling_still_wins_over_the_rule(tmp_path, monkeypatch):
    """MetaData/album_case.tsv is applied AFTER the rule, so it overrides it.

    The pin has to differ from what the rule produces, or this test proves
    nothing about precedence: "Never a Dull Moment" is exactly what
    album_title_case returns for every spelling of it, so all three
    assertions passed even with pinning switched off (CodeRabbit, #351).
    "Back In Black" is the rule's own input, and the rule lowers it to
    "Back in Black", so a pin to the capitalised form can only survive if
    the pin runs last.

    A control: it passes on the old code too -- the pin must not be lost
    when the rule underneath it changes.
    """
    (tmp_path / "album_case.tsv").write_text("Back In Black\n", encoding="utf-8")
    monkeypatch.setenv("MUSAEUS_META_DIR", str(tmp_path))

    # the pin overrides the rule, from either spelling in the catalogue
    assert stored_album("back in black") == "Back In Black"
    assert stored_album("Back in Black") == "Back In Black"
    # and the pinned spelling is a fixed point, or normalize rewrites it every run
    assert _normalise_album("Back In Black") is None


# ── the stage, and the check that it settled ────────────────────────────────


class _Ctx:
    """The parts of RunContext the normalize stage uses, without a vault."""

    def __init__(self, conn):
        self.conn = conn
        self.events = []
        self.results = []

    def get(self, key, default=None):
        return default

    def log_event(self, name, **kwargs):
        self.events.append((name, kwargs))

    def record_stage(self, result):
        self.results.append(result)


def _ctx(*rows):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE archive (id INTEGER PRIMARY KEY, file_path TEXT, status TEXT, "
        "artist TEXT, title TEXT, album TEXT)"
    )
    conn.executemany(
        "INSERT INTO archive (file_path, status, artist, title, album) "
        "VALUES (?, 'CATALOGUED', ?, ?, ?)",
        rows,
    )
    return _Ctx(conn)


def test_the_stage_writes_the_album_in_title_case():
    """wiring: through the real stage, not just the pure function."""
    ctx = _ctx(("/vault/Rock/AC-DC/Back In Black/01.m4a", "AC/DC", "Hells Bells", "Back In Black"))

    result = NormalizeStage().run(ctx)

    album = ctx.conn.execute("SELECT album FROM archive").fetchone()["album"]
    assert album == "Back in Black", album
    assert result.files_changed == 1
    events = [e for e in ctx.events if e[0] == "NORMALIZE_ALBUM"]
    assert events and events[0][1]["new_value"] == "Back in Black", events


def test_the_check_for_work_left_undone_accepts_title_case():
    """wiring: verify_effect must judge an album by the same rule the stage
    writes. On the old code it reports "would still change if normalized
    again" for a row the new rule had just settled -- the stage failing its
    own post-condition on every run."""
    ctx = _ctx(("/vault/Rock/AC-DC/Back in Black/01.m4a", "AC/DC", "Hells Bells", "Back in Black"))
    result = NormalizeStage()._make_result(dry_run=True)
    result.files_changed = 0

    problems = NormalizeStage().verify_effect(ctx, result)

    assert problems == [], problems


# ── the preview must not promise less than the stage does ───────────────────


def test_the_dry_run_label_says_albums_are_part_of_the_job():
    """wiring: plan_candidates' wording, not its count.

    Before albums joined normalize, "artist/title" described the whole job.
    Since 2026-12-01 the stage also writes the album, so the label named two
    of its three fields and hid the album change from whoever approves a
    batch -- the count was right, the promise was short. On the old code this
    fails on the value ("rows whose artist/title would be normalised"), not on
    an import.
    """
    ctx = _ctx(("/vault/Rock/AC-DC/Back In Black/01.m4a", "AC/DC", "Hells Bells", "Back In Black"))

    n, what = NormalizeStage.plan_candidates(ctx.conn, None)

    assert n == 1, n
    assert "album" in what, what
