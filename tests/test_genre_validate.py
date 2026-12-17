"""
Tests for GenreLaw and GenreValidateStage.

The behaviour worth pinning here is the separator folding and the
fill/flag split. Measured against the live library while building this:
naively comparing library genre to MasterLaw reported 2,240 mismatches,
but 881 of those were rows with NO genre at all (a fill, not a conflict)
and ~1,000 more were "Disco-Electronic" vs "Disco/Electronic" -- the same
genre, differing only because Sanitize strips "/" for filesystem safety.
Only 375 were real. A validator that cannot tell those three apart is
worse than none, because it trains you to ignore it.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from musaeus.canon.genre_law import GenreLaw
from musaeus.stages.genre_validate import GenreValidateStage


@pytest.fixture
def law_csv(tmp_path: Path) -> Path:
    p = tmp_path / "MasterLaw.csv"
    p.write_text(
        "artist,genre\n"
        "AC/DC,Hard Rock\n"
        'ABBA,"Pop, Rock"\n'
        "8D Tunes,Disco/Electronic\n"
        "  Spaced  Out  ,Jazz\n",
        encoding="utf-8",
    )
    return p


class TestGenreLaw:
    def test_lookup_is_case_and_space_insensitive(self, law_csv):
        law = GenreLaw(law_csv)
        assert law.genre_for("abba") == "Pop, Rock"
        assert law.genre_for("  ABBA ") == "Pop, Rock"
        assert law.genre_for("spaced out") == "Jazz"

    def test_unknown_artist_returns_none(self, law_csv):
        assert GenreLaw(law_csv).genre_for("Nobody At All") is None

    def test_agrees_returns_none_when_law_has_no_opinion(self, law_csv):
        # None and False mean different things: "no opinion" must not be
        # reported as a conflict.
        assert GenreLaw(law_csv).agrees("Nobody At All", "Rock") is None

    def test_separator_difference_is_not_a_conflict(self, law_csv):
        """The single most important case.

        Sanitize strips "/" from genres for filesystem safety, so the
        library stores "Disco-Electronic" for MasterLaw's
        "Disco/Electronic". Treating that as a mismatch generated about a
        thousand false conflicts on the real library.
        """
        law = GenreLaw(law_csv)
        assert law.agrees("8D Tunes", "Disco-Electronic") is True
        assert law.agrees("8D Tunes", "Disco/Electronic") is True

    def test_real_disagreement_still_flagged(self, law_csv):
        assert GenreLaw(law_csv).agrees("AC/DC", "Rock") is False

    def test_missing_file_is_not_an_error(self, tmp_path):
        law = GenreLaw(tmp_path / "nope.csv")
        assert len(law) == 0
        assert law.genre_for("ABBA") is None


def _ctx(tmp_path: Path, law_csv: Path, rows):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE archive (file_path TEXT, status TEXT, artist TEXT, "
        "album TEXT, track INT, genre TEXT)"
    )
    conn.executemany("INSERT INTO archive VALUES (?,?,?,?,?,?)", rows)
    conn.commit()
    return SimpleNamespace(
        conn=conn,
        config=SimpleNamespace(meta_dir=law_csv.parent),
        get=lambda k, d=None: d,
        record_stage=lambda _r: None,
        log_event=lambda *a, **k: None,
    )


class TestGenreValidateStage:
    def test_fills_empty_genre_but_never_overwrites(self, tmp_path, law_csv):
        ctx = _ctx(
            tmp_path,
            law_csv,
            [
                ("/a.m4a", "CATALOGUED", "ABBA", "Album", 1, ""),
                ("/b.m4a", "CATALOGUED", "AC/DC", "Album", 2, "Rock"),
                ("/c.m4a", "CATALOGUED", "8D Tunes", "Album", 3, "Disco-Electronic"),
                ("/d.m4a", "CATALOGUED", "Nobody", "Album", 4, "Polka"),
            ],
        )
        result = GenreValidateStage().run(ctx)  # type: ignore[arg-type]

        assert result.files_changed == 1  # only the empty one
        genres = dict(ctx.conn.execute("SELECT file_path, genre FROM archive").fetchall())
        assert genres["/a.m4a"] == "Pop, Rock"  # filled
        assert genres["/b.m4a"] == "Rock"  # conflict, left ALONE
        assert genres["/c.m4a"] == "Disco-Electronic"  # separator, untouched
        assert genres["/d.m4a"] == "Polka"  # law has no opinion

    def test_with_no_vocabulary_loaded_every_conflict_stays_report_only(self, tmp_path, law_csv):
        """The fail-safe, and what this fixture actually exercises.

        _ctx builds a bare in-memory DB with no Genre_Allowed.txt, so
        `allowed` is empty. The correct-from-law branch added 2026-09-14 is
        gated on `allowed and law_genre in allowed`, which means a vault with
        no vocabulary file falls back to report-only rather than writing a
        value nothing can validate. A map or law target can itself be stale;
        without the vocabulary there is nothing to check it against.

        The ruled-vs-unruled distinction needs a vocabulary to be visible at
        all, so it is covered in test_genre_outside_vocabulary.py, whose
        fixture writes one. Asserting it here would pass for the wrong
        reason -- the branch is unreachable in this fixture either way.
        """
        ctx = _ctx(tmp_path, law_csv, [("/b.m4a", "CATALOGUED", "AC/DC", "Al", 1, "Rock")])
        result = GenreValidateStage().run(ctx)  # type: ignore[arg-type]
        assert any(
            "CONFLICTS (report only" in n and "1 file(s) across 1 artist" in n for n in result.notes
        )
        assert any("Hard Rock" in n for n in result.notes)
        assert result.files_changed == 0
        assert ctx.conn.execute("SELECT genre FROM archive").fetchone()[0] == "Rock"

    def test_conflicts_are_grouped_by_artist_not_repeated_per_file(self, tmp_path, law_csv):
        """One decision per artist, however many tracks they have.

        The first live run printed the same AC/DC line 25 times and pushed
        every other artist out of the report -- AC/DC has 78 tracks. A
        report you have to scroll past is one you stop reading.
        """
        rows = [(f"/ac{i}.m4a", "CATALOGUED", "AC/DC", "Al", i, "Rock") for i in range(5)]
        rows.append(("/z.m4a", "CATALOGUED", "8D Tunes", "Al", 9, "Jazz"))
        ctx = _ctx(tmp_path, law_csv, rows)
        result = GenreValidateStage().run(ctx)  # type: ignore[arg-type]

        acdc = [n for n in result.notes if "AC/DC" in n]
        assert len(acdc) == 1, acdc
        assert "(5 files)" in acdc[0]
        # The quieter artist must survive into the report, not be crowded out.
        assert any("8D Tunes" in n for n in result.notes)
        assert any("across 2 artist(s)" in n for n in result.notes)

    def test_dry_run_writes_nothing(self, tmp_path, law_csv):
        ctx = _ctx(tmp_path, law_csv, [("/a.m4a", "CATALOGUED", "ABBA", "Al", 1, "")])
        result = GenreValidateStage().dry_run(ctx)  # type: ignore[arg-type]
        assert result.files_changed == 1
        assert ctx.conn.execute("SELECT genre FROM archive").fetchone()[0] == ""

    def test_no_masterlaw_is_a_clean_noop(self, tmp_path):
        missing = tmp_path / "empty_dir" / "MasterLaw.csv"
        missing.parent.mkdir()
        ctx = _ctx(tmp_path, missing, [("/a.m4a", "CATALOGUED", "ABBA", "Al", 1, "")])
        result = GenreValidateStage().run(ctx)  # type: ignore[arg-type]
        assert result.files_changed == 0
        assert any("nothing to validate against" in n for n in result.notes)


@pytest.fixture
def vault_with_genres(tmp_path: Path):
    """A vault whose allowed-genre list deliberately omits the genres given,
    so the vocabulary findings fire."""
    from musaeus.config import MusicConfig
    from musaeus.context import RunContext
    from musaeus.db import open_db, upsert_archive

    def _make(*genres: str) -> RunContext:
        cfg = MusicConfig(
            vault_root=tmp_path,
            inbox=tmp_path / "INBOX",
            staging=tmp_path / "STAGING",
            quarantine=tmp_path / "QUARANTINE",
            runs_root=tmp_path / "RUNS",
            meta_dir=tmp_path / "MetaData",
            alac_library=tmp_path / "ALAC-Library",
            db_path=tmp_path / "musaeus.db",
        )
        cfg.meta_dir.mkdir(parents=True, exist_ok=True)
        # An allow-list that admits something else entirely, so every genre
        # below is "in use but not listed".
        (cfg.meta_dir / "Genre_Allowed.txt").write_text("Jazz\n", encoding="utf-8")
        # The vocabulary block is gated on a non-empty law -- without
        # MasterLaw.csv the whole check short-circuits and reports nothing.
        (cfg.meta_dir / "MasterLaw.csv").write_text(
            "artist,genre\nSomebody Else,Jazz\n", encoding="utf-8"
        )
        ctx = RunContext.new(cfg, open_db(cfg.db_path), dry_run=False)
        for i, g in enumerate(genres):
            f = cfg.alac_library / f"t{i}.m4a"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"x")
            upsert_archive(
                ctx.conn,
                {
                    "file_path": str(f),
                    "status": "CATALOGUED",
                    "artist": f"Artist {i}",
                    "title": f"T{i}",
                    "genre": g,
                },
            )
        ctx.conn.commit()
        return ctx

    return _make


class TestAGenreContainingACommaIsNotAmbiguous:
    """A genre VALUE can itself contain ", ".

    The live library holds one called 'Pop, Rock' across 72 tracks. Joining
    findings with a bare ", " rendered two of them as three and sent a
    reader hunting a missing 'Pop' and 'Rock' that were never missing --
    both are in Genre_Allowed.txt. Found 2026-09-05 running the checks
    against the real library; the message cost a detour before the data did.

    Asserted on the OUTPUT rather than on the source: an earlier version of
    this test grepped for joins without repr() and flagged the artist list,
    which legitimately needs none. It failed for the wrong reason.
    """

    def test_a_comma_bearing_genre_is_reported_as_one_item(self, vault_with_genres):
        ctx = vault_with_genres("Pop, Rock", "Doo Wop")
        stage = GenreValidateStage()
        result = stage._make_result()
        result.files_changed = 1
        # Genres this run did not write are reported in the notes, not as a
        # failure (Grey's code review, 2026-10-11, finding 1).
        assert stage.verify_effect(ctx, result) == []
        vocab = [
            line
            for line in result.notes
            if "outside the closed vocabulary" in line or "absent from Genre_Allowed" in line
        ]
        assert vocab, "expected the vocabulary findings"
        for line in vocab:
            # the count the message states must match what a reader can see
            stated = int(line.split()[0])
            assert line.count("'") == stated * 2, (
                f"{stated} item(s) claimed but {line.count(chr(39)) // 2} delimited: {line}"
            )
            assert "'Pop, Rock'" in line, (
                "a genre containing a comma must render as ONE quoted item"
            )


class TestABlankGenreIsFilledFromTheLaw:
    """A blank genre is not a disagreement, so consolidation never saw one.

    `counts` is built only from rows that already HAVE a genre, and the
    artists it does see are then filtered to len(genres) >= 2. An artist
    with nothing at all was skipped twice over -- while MasterLaw held the
    answer. 33 catalogued tracks on 2026-09-05: Gladys Knight (13,
    R&B/Funk/Soul), Billie Holiday (3, Jazz), Bing Crosby, Dire Straits.
    """

    def _vault(self, tmp_path, law_rows: str, rows: list[tuple[str, str | None]]):
        from musaeus.config import MusicConfig
        from musaeus.context import RunContext
        from musaeus.db import open_db, upsert_archive

        cfg = MusicConfig(
            vault_root=tmp_path,
            inbox=tmp_path / "INBOX",
            staging=tmp_path / "STAGING",
            quarantine=tmp_path / "QUARANTINE",
            runs_root=tmp_path / "RUNS",
            meta_dir=tmp_path / "MetaData",
            alac_library=tmp_path / "ALAC-Library",
            db_path=tmp_path / "musaeus.db",
        )
        cfg.meta_dir.mkdir(parents=True, exist_ok=True)
        (cfg.meta_dir / "MasterLaw.csv").write_text("artist,genre\n" + law_rows, encoding="utf-8")
        ctx = RunContext.new(cfg, open_db(cfg.db_path), dry_run=False)
        for i, (artist, genre) in enumerate(rows):
            f = cfg.alac_library / f"t{i}.m4a"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"x")
            upsert_archive(
                ctx.conn,
                {
                    "file_path": str(f),
                    "status": "CATALOGUED",
                    "artist": artist,
                    "title": f"T{i}",
                    "genre": genre,
                },
            )
        ctx.conn.commit()
        ctx.set("genre_consolidate", True)
        return ctx

    def _genres(self, ctx, artist):
        return [
            r[0] for r in ctx.conn.execute("SELECT genre FROM archive WHERE artist = ?", (artist,))
        ]

    def test_the_law_fills_a_blank(self, tmp_path):
        ctx = self._vault(
            tmp_path,
            "Gladys Knight,R&B/Funk/Soul\n",
            [("Gladys Knight", None), ("Gladys Knight", "")],
        )
        GenreValidateStage().run(ctx)
        assert self._genres(ctx, "Gladys Knight") == ["R&B/Funk/Soul"] * 2

    def test_an_existing_genre_is_never_overwritten(self, tmp_path):
        """Filling a blank must not become re-deciding a settled one."""
        ctx = self._vault(
            tmp_path,
            "Gladys Knight,R&B/Funk/Soul\n",
            [("Gladys Knight", "Soul"), ("Gladys Knight", None)],
        )
        GenreValidateStage().run(ctx)
        assert sorted(self._genres(ctx, "Gladys Knight")) == ["R&B/Funk/Soul", "Soul"]

    def test_no_law_opinion_means_no_guess(self, tmp_path):
        """Majority is deliberately NOT used for blanks. Consolidating a
        disagreement reads existing evidence; inventing a genre for a row
        that has none is a guess, and a guess written into the library is
        indistinguishable from a fact later."""
        ctx = self._vault(
            tmp_path, "Somebody Else,Jazz\n", [("Obscure Band", None), ("Obscure Band", None)]
        )
        GenreValidateStage().run(ctx)
        assert self._genres(ctx, "Obscure Band") == [None, None]

    def test_a_blank_takes_the_genre_other_catalogued_tracks_share(self, tmp_path):
        """Blank-genre rule: another catalogued track by the same artist can
        supply the genre when the evidence is clear."""
        ctx = self._vault(
            tmp_path,
            "Somebody Else,Jazz\n",
            [("Band X", "Rock"), ("Band X", "Rock"), ("Band X", None)],
        )
        GenreValidateStage().run(ctx)
        assert self._genres(ctx, "Band X") == ["Rock", "Rock", "Rock"]

    def test_conflicting_same_artist_genres_leave_a_blank_alone(self, tmp_path):
        ctx = self._vault(
            tmp_path,
            "Somebody Else,Jazz\n",
            [("Band X", "Rock"), ("Band X", "Pop"), ("Band X", None)],
        )
        result = GenreValidateStage().run(ctx)
        assert self._genres(ctx, "Band X").count(None) == 1
        assert result.files_changed == 0
        assert any(
            "same-lead-artist" in n and "conflicts" in n and "Rock" in n and "Pop" in n
            for n in result.notes
        ), result.notes

    def test_it_is_reported_separately_from_consolidation(self, tmp_path):
        """The count must be visible: a silent fill is indistinguishable
        from no fill."""
        ctx = self._vault(tmp_path, "Gladys Knight,R&B/Funk/Soul\n", [("Gladys Knight", None)])
        result = GenreValidateStage().run(ctx)
        assert any(
            "given a genre from MasterLaw: 1" in n.replace("  ", " ")
            or "given a genre from MasterLaw:" in n
            and n.strip().endswith("1")
            for n in result.notes
        ), result.notes


class TestABlankGenreIsNotAnIllegalGenre:
    """The bug only appears when Genre_Allowed.txt EXISTS.

    Every test above builds a vault without a vocabulary file, so `allowed`
    is empty, the outside-the-vocabulary branch never fires, and the blank
    branch is reachable. In a real vault the vocabulary is always present --
    and then '' is "not in the vocabulary" too, so every blank fell into
    that branch, was filled from the law there, and was counted as
    `illegal_fixed`.

    Live consequence on 2026-09-06: the stage printed
    "filled empty genre: 0" in the same breath as filling 13, set
    files_changed = 0 while changing 13 rows, and logged
    GENRE_OUTSIDE_VOCABULARY with old_value='' — so a reader grepping
    GENRE_FILLED found nothing at all. Three wrong signals, one cause.
    """

    def _vault(self, tmp_path, law_rows, allowed, rows):
        from musaeus.config import MusicConfig
        from musaeus.context import RunContext
        from musaeus.db import open_db, upsert_archive

        cfg = MusicConfig(
            vault_root=tmp_path,
            inbox=tmp_path / "INBOX",
            staging=tmp_path / "STAGING",
            quarantine=tmp_path / "QUARANTINE",
            runs_root=tmp_path / "RUNS",
            meta_dir=tmp_path / "MetaData",
            alac_library=tmp_path / "ALAC-Library",
            db_path=tmp_path / "musaeus.db",
        )
        cfg.meta_dir.mkdir(parents=True, exist_ok=True)
        (cfg.meta_dir / "MasterLaw.csv").write_text("artist,genre\n" + law_rows, encoding="utf-8")
        # THE POINT OF THIS CLASS: a real vault always has this file.
        (cfg.meta_dir / "Genre_Allowed.txt").write_text("\n".join(allowed) + "\n", encoding="utf-8")
        ctx = RunContext.new(cfg, open_db(cfg.db_path), dry_run=False)
        for i, (artist, genre) in enumerate(rows):
            f = cfg.alac_library / f"t{i}.m4a"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"x")
            upsert_archive(
                ctx.conn,
                {
                    "file_path": str(f),
                    "status": "CATALOGUED",
                    "artist": artist,
                    "title": f"T{i}",
                    "genre": genre,
                },
            )
        ctx.conn.commit()
        return ctx

    def test_the_fill_is_counted_as_a_fill(self, tmp_path):
        ctx = self._vault(
            tmp_path, "Gladys Knight,Soul\n", ["Soul", "Rock"], [("Gladys Knight", None)]
        )
        result = GenreValidateStage().run(ctx)
        notes = " ".join(result.notes)
        assert "filled empty genre:       1" in notes, notes

    def test_files_changed_reflects_the_rows_actually_written(self, tmp_path):
        """It said 0 while changing 13. verify_effect quotes this number
        back, so a wrong value here makes the verification misleading too."""
        ctx = self._vault(
            tmp_path,
            "Gladys Knight,Soul\n",
            ["Soul"],
            [("Gladys Knight", None), ("Gladys Knight", "")],
        )
        result = GenreValidateStage().run(ctx)
        assert result.files_changed == 2

    def test_the_event_says_what_actually_happened(self, tmp_path):
        """GENRE_FILLED, not GENRE_OUTSIDE_VOCABULARY. The audit trail is
        how this system reconstructs itself; it must not misdescribe."""
        ctx = self._vault(tmp_path, "Gladys Knight,Soul\n", ["Soul"], [("Gladys Knight", None)])
        GenreValidateStage().run(ctx)
        kinds = [
            r[0]
            for r in ctx.conn.execute(
                "SELECT DISTINCT event_type FROM events WHERE event_type LIKE 'GENRE%'"
            )
        ]
        assert "GENRE_FILLED" in kinds, kinds
        assert "GENRE_OUTSIDE_VOCABULARY" not in kinds, kinds

    def test_a_blank_with_no_law_entry_is_reported_separately(self, tmp_path):
        """Not silently lumped in with retired genres: it needs a ruling."""
        ctx = self._vault(tmp_path, "Somebody Else,Soul\n", ["Soul"], [("Unknown Act", None)])
        result = GenreValidateStage().run(ctx)
        notes = " ".join(result.notes)
        assert "no genre, artist not in the law: 1" in notes, notes
        assert result.files_changed == 0

    def test_a_genuinely_illegal_genre_still_goes_to_the_other_branch(self, tmp_path):
        """The fix must not disarm the vocabulary check it sits in front of."""
        ctx = self._vault(
            tmp_path, "Gladys Knight,Soul\n", ["Soul"], [("Gladys Knight", "Retired Genre")]
        )
        result = GenreValidateStage().run(ctx)
        notes = " ".join(result.notes)
        assert "outside the vocabulary: 1" in notes, notes


class TestASameArtistTrackCanFillABlank:
    """A blank-genre track can take the genre from another catalogued track
    by the same lead artist, after MasterLaw has no opinion. Preview names each
    row and its evidence before anything is written."""

    def _vault(
        self,
        tmp_path,
        rows,
        *,
        law_rows="Somebody Else,Jazz\n",
        allowed=("Rock", "Pop", "Jazz", "Celtic"),
    ):
        from musaeus.config import MusicConfig
        from musaeus.context import RunContext
        from musaeus.db import open_db, upsert_archive

        cfg = MusicConfig(
            vault_root=tmp_path,
            inbox=tmp_path / "INBOX",
            staging=tmp_path / "STAGING",
            quarantine=tmp_path / "QUARANTINE",
            runs_root=tmp_path / "RUNS",
            meta_dir=tmp_path / "MetaData",
            alac_library=tmp_path / "ALAC-Library",
            db_path=tmp_path / "musaeus.db",
        )
        cfg.meta_dir.mkdir(parents=True, exist_ok=True)
        (cfg.meta_dir / "MasterLaw.csv").write_text("artist,genre\n" + law_rows, encoding="utf-8")
        if allowed is not None:
            (cfg.meta_dir / "Genre_Allowed.txt").write_text(
                "\n".join(allowed) + "\n", encoding="utf-8"
            )
        ctx = RunContext.new(cfg, open_db(cfg.db_path), dry_run=False)
        for i, spec in enumerate(rows):
            path = cfg.alac_library / spec.get("file", f"t{i}.m4a")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
            upsert_archive(
                ctx.conn,
                {
                    "file_path": str(path),
                    "status": spec.get("status", "CATALOGUED"),
                    "artist": spec.get("artist", ""),
                    "title": spec.get("title", f"T{i}"),
                    "genre": spec.get("genre"),
                },
            )
        ctx.conn.commit()
        return ctx

    @staticmethod
    def _genre(ctx, title):
        return ctx.conn.execute("SELECT genre FROM archive WHERE title = ?", (title,)).fetchone()[0]

    def test_run_fills_the_blank_and_records_the_source_as_evidence(self, tmp_path):
        ctx = self._vault(
            tmp_path,
            [
                {
                    "file": "source.m4a",
                    "artist": "The Beatles",
                    "title": "Come Together",
                    "genre": "Rock",
                },
                {"file": "target.m4a", "artist": "The Beatles", "title": "Something", "genre": ""},
            ],
        )
        result = GenreValidateStage().execute(ctx)

        assert result.success and result.verified is True, result.verify_notes
        assert result.files_changed == 1
        assert self._genre(ctx, "Something") == "Rock"
        assert self._genre(ctx, "Come Together") == "Rock"
        notes = " ".join(result.notes)
        assert "from another catalogued track by the same lead artist" in notes
        assert "Come Together" in notes and "source.m4a" in notes and "Rock" in notes
        event = ctx.conn.execute(
            "SELECT note FROM events WHERE event_type='GENRE_FILLED' "
            "AND file_path LIKE '%target.m4a'"
        ).fetchone()
        assert event is not None
        assert "Come Together" in event["note"] and "source.m4a" in event["note"]

    def test_preview_lists_the_row_and_evidence_without_writing(self, tmp_path):
        from musaeus.planner import build_plan

        ctx = self._vault(
            tmp_path,
            [
                {
                    "file": "source.m4a",
                    "artist": "The Beatles",
                    "title": "Come Together",
                    "genre": "Rock",
                },
                {"file": "target.m4a", "artist": "The Beatles", "title": "Something", "genre": ""},
            ],
        )
        before_events = ctx.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]

        plan = build_plan(ctx.config, [GenreValidateStage])
        stage = plan.stages[0]

        assert stage.candidates == 1
        assert len(stage.actions) == 1
        action = stage.actions[0]
        assert "same lead artist" in action["action"]
        assert action["source"].endswith("target.m4a")
        assert action["destination"] == "Rock"
        assert "source.m4a" in action["reason"]
        assert "Come Together" in action["reason"]
        assert "Rock" in action["reason"]
        assert self._genre(ctx, "Something") == ""
        assert ctx.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == before_events

    def test_stage_dry_run_shows_the_evidence_and_writes_nothing(self, tmp_path):
        ctx = self._vault(
            tmp_path,
            [
                {
                    "file": "source.m4a",
                    "artist": "The Beatles",
                    "title": "Come Together",
                    "genre": "Rock",
                },
                {"file": "target.m4a", "artist": "The Beatles", "title": "Something", "genre": ""},
            ],
        )
        result = GenreValidateStage().dry_run(ctx)

        assert result.files_changed == 1
        assert self._genre(ctx, "Something") == ""
        assert any("same lead artist" in n and "Come Together" in n for n in result.notes)

    def test_article_and_case_spellings_count_as_the_same_artist(self, tmp_path):
        ctx = self._vault(
            tmp_path,
            [
                {"file": "source.m4a", "artist": "The Beatles", "title": "A", "genre": "Rock"},
                {"file": "target.m4a", "artist": "beatles, THE", "title": "B", "genre": ""},
            ],
        )
        GenreValidateStage().run(ctx)
        assert self._genre(ctx, "B") == "Rock"

    def test_non_catalogued_and_other_artist_rows_are_not_evidence(self, tmp_path):
        ctx = self._vault(
            tmp_path,
            [
                {
                    "file": "deleted.m4a",
                    "artist": "The Beatles",
                    "title": "A",
                    "genre": "Pop",
                    "status": "DELETED",
                },
                {"file": "other.m4a", "artist": "Other Band", "title": "B", "genre": "Jazz"},
                {"file": "target.m4a", "artist": "The Beatles", "title": "C", "genre": ""},
            ],
        )
        result = GenreValidateStage().run(ctx)
        assert result.files_changed == 0
        assert self._genre(ctx, "C") == ""

    def test_masterlaw_wins_over_a_same_artist_track(self, tmp_path):
        ctx = self._vault(
            tmp_path,
            [
                {"file": "source.m4a", "artist": "The Beatles", "title": "A", "genre": "Rock"},
                {"file": "target.m4a", "artist": "The Beatles", "title": "B", "genre": ""},
            ],
            law_rows="The Beatles,Pop\n",
        )
        GenreValidateStage().run(ctx)
        assert self._genre(ctx, "B") == "Pop"

    def test_an_unlisted_same_artist_genre_is_not_written(self, tmp_path):
        ctx = self._vault(
            tmp_path,
            [
                {"file": "source.m4a", "artist": "The Beatles", "title": "A", "genre": "Polka"},
                {"file": "target.m4a", "artist": "The Beatles", "title": "B", "genre": ""},
            ],
            allowed=("Rock",),
        )
        result = GenreValidateStage().run(ctx)
        assert result.files_changed == 0
        assert self._genre(ctx, "B") == ""

    def test_a_second_name_in_the_credit_is_not_the_same_artist(self, tmp_path):
        """Grey, 2026-12-16: lead artist only.

        "Paddy Moloney, The Chieftains" files under Paddy Moloney. The
        Chieftains is also in the credit, but its genre must not fill this row.
        """
        ctx = self._vault(
            tmp_path,
            [
                {"file": "jig.m4a", "artist": "The Chieftains", "title": "Jig", "genre": "Celtic"},
                {
                    "file": "soldier.m4a",
                    "artist": "Paddy Moloney, The Chieftains",
                    "title": "Deserted Soldier",
                    "genre": "",
                },
            ],
            allowed=("Celtic", "Jazz"),
        )
        result = GenreValidateStage().run(ctx)
        assert result.files_changed == 0
        assert self._genre(ctx, "Deserted Soldier") == ""

    def test_a_guest_or_cover_artist_does_not_fill_the_blank(self, tmp_path):
        """A cover must not take the genre of the artist it covers."""
        ctx = self._vault(
            tmp_path,
            [
                {
                    "file": "source.m4a",
                    "artist": "The Black Eyed Peas",
                    "title": "Imma Be (original)",
                    "genre": "Hip Hop",
                },
                {
                    "file": "cover.m4a",
                    "artist": "Fresh Beat MCs, Allan Pineda, William James Adams, The Black Eyed Peas",
                    "title": "Imma Be (cover)",
                    "genre": "",
                },
            ],
            allowed=("Hip Hop", "Jazz"),
        )
        result = GenreValidateStage().run(ctx)
        assert result.files_changed == 0
        assert self._genre(ctx, "Imma Be (cover)") == ""

    def test_a_credit_led_by_a_known_artist_takes_its_genre(self, tmp_path):
        """The lead still matches when the credit names others after a comma."""
        ctx = self._vault(
            tmp_path,
            [
                {"file": "source.m4a", "artist": "The Beatles", "title": "A", "genre": "Rock"},
                {"file": "target.m4a", "artist": "The Beatles, Friend", "title": "B", "genre": ""},
            ],
        )
        GenreValidateStage().run(ctx)
        assert self._genre(ctx, "B") == "Rock"

    def test_a_clear_majority_of_same_artist_tracks_fills_the_blank(self, tmp_path):
        ctx = self._vault(
            tmp_path,
            [
                {"file": "a.m4a", "artist": "The Beatles", "title": "A", "genre": "Rock"},
                {"file": "b.m4a", "artist": "The Beatles", "title": "B", "genre": "Rock"},
                {"file": "c.m4a", "artist": "The Beatles", "title": "C", "genre": "Pop"},
                {"file": "d.m4a", "artist": "The Beatles", "title": "D", "genre": ""},
            ],
        )
        GenreValidateStage().run(ctx)
        assert self._genre(ctx, "D") == "Rock"

    def test_conflict_evidence_is_shown_before_writing(self, tmp_path):
        from musaeus.planner import build_plan

        ctx = self._vault(
            tmp_path,
            [
                {"file": "rock.m4a", "artist": "Band X", "title": "Rock Song", "genre": "Rock"},
                {"file": "pop.m4a", "artist": "Band X", "title": "Pop Song", "genre": "Pop"},
                {"file": "target.m4a", "artist": "Band X", "title": "Blank Song", "genre": ""},
            ],
        )
        plan = build_plan(ctx.config, [GenreValidateStage])
        stage = plan.stages[0]

        assert stage.actions == ()
        assert "conflicting same-lead-artist evidence" in stage.description
        assert "target.m4a" in stage.description
        assert "Rock" in stage.description and "Pop" in stage.description

        result = GenreValidateStage().dry_run(ctx)
        assert any(
            "same-lead-artist evidence left blank" in n
            and "target.m4a" in n
            and "Rock" in n
            and "Pop" in n
            for n in result.notes
        ), result.notes
        assert self._genre(ctx, "Blank Song") == ""

    def test_preview_lists_every_changed_row_when_there_are_more_than_ten(self, tmp_path):
        from musaeus.planner import build_plan

        rows = []
        for i in range(12):
            artist = f"Artist {i}"
            rows.append(
                {"file": f"source{i}.m4a", "artist": artist, "title": f"S{i}", "genre": "Rock"}
            )
            rows.append({"file": f"target{i}.m4a", "artist": artist, "title": f"T{i}", "genre": ""})
        ctx = self._vault(tmp_path, rows)

        plan = build_plan(ctx.config, [GenreValidateStage])
        stage = plan.stages[0]
        rendered = plan.render()

        assert stage.candidates == 12
        assert len(stage.actions) == 12
        for i in range(12):
            assert f"target{i}.m4a" in rendered
        assert "more; use" not in rendered
