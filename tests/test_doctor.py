"""
Tests for the doctor integrity report.

Two of these pin traps that were rediscovered the hard way on
2026-08-21/22, and both nearly caused real loss:

  song_key must treat "Al Green - Call Me (Come Back Home)" and "Al Green
  - Call Me" as the same recording. Comparing raw titles produced a
  phantom "500 songs lost" report.

  Hash is the wrong test for NEAR duplicates. Different encodings of one
  recording have different PCM hashes by definition, so a hash-based
  survival check calls every near-dupe unique -- which nearly deleted
  1,002 songs whose only copy was in quarantine.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from musaeus.doctor import diagnose, song_key
from tests.audio_fixtures import HAVE_FFMPEG, write_tone


class TestSongKey:
    def test_edition_suffix_in_brackets_is_ignored(self):
        assert song_key("Al Green", "Call Me (Come Back Home)") == song_key("Al Green", "Call Me")

    def test_trailing_edition_marker_is_ignored(self):
        assert song_key("Foghat", "Slow Ride - 2016 Remaster") == song_key("Foghat", "Slow Ride")

    def test_punctuation_and_case_are_ignored(self):
        assert song_key("AC/DC", "T.N.T.") == song_key("ac dc", "TNT")

    def test_different_songs_stay_different(self):
        assert song_key("Queen", "Bicycle Race") != song_key("Queen", "Somebody to Love")

    def test_same_title_different_artist_stays_different(self):
        assert song_key("Beatles, The", "Yesterday") != song_key("Boyz II Men", "Yesterday")

    def test_missing_values_do_not_raise(self):
        assert song_key(None, None) == ("", "")


@pytest.fixture(autouse=True)
def _isolated_trash(tmp_path, monkeypatch):
    """Doctor must not read the shared system trash.

    It is not a review queue, but a real trash on this machine could still
    leak another application's files into the report; isolate it anyway.
    """
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))


@pytest.fixture
def vault(tmp_path: Path):
    lib = tmp_path / "ALAC-Library"
    lib.mkdir()
    db = tmp_path / "musaeus.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE archive (file_path TEXT, artist TEXT, title TEXT, status TEXT, "
        "audio_hash TEXT, genre TEXT, finalized_at TEXT, duration REAL)"
    )
    conn.execute(
        "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, ts TEXT, "
        "event_type TEXT, file_path TEXT, old_value TEXT, new_value TEXT, stage TEXT, note TEXT)"
    )
    conn.execute(
        "CREATE TABLE duplicates (id INTEGER PRIMARY KEY AUTOINCREMENT, group_id TEXT, "
        "file_path TEXT, status TEXT, audio_hash TEXT)"
    )
    conn.commit()
    conn.close()
    # An empty-but-present ledger: a MISSING ledger is a legitimate warning,
    # and this fixture is meant to exercise the clean case.
    idx = tmp_path / "hash_index.db"
    ic = sqlite3.connect(idx)
    ic.execute("CREATE TABLE finalized_hashes (audio_hash TEXT, file_path TEXT)")
    ic.commit()
    ic.close()
    return SimpleNamespace(
        db_path=db,
        alac_library=lib,
        hash_index_path=tmp_path / "hash_index.db",
        vault_root=tmp_path,
        legacy_dupes_review_dir=tmp_path / "REVIEW" / "DUPES_MOVED",
        tribute_review_dir=tmp_path / "TRIBUTE_REMOVED",
    )


def _add(
    vault,
    name,
    *,
    artist,
    title,
    status="CATALOGUED",
    on_disk=True,
    genre="Rock",
    indexed=True,
    duration=200.0,
):
    """Add a row, and by default index it.

    A finalized row missing from the ledger is a real failure -- it is what
    stranded 6,537 rows on 2026-08-21 -- so the fixture has to index by
    default or every test trips that check instead of the one it means to.
    """
    p = vault.alac_library / name
    if on_disk:
        p.write_bytes(b"x")
    h = f"h_{name}"
    conn = sqlite3.connect(vault.db_path)
    conn.execute(
        "INSERT INTO archive VALUES (?,?,?,?,?,?,?,?)",
        # Finalized when its file was written, as a real row is: an older stamp
        # makes doctor's "changed outside MUSAEUS" check (rightly) warn.
        (
            str(p),
            artist,
            title,
            status,
            h,
            genre,
            datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            duration,
        ),  # fmt: skip
    )
    conn.commit()
    conn.close()
    if indexed:
        ic = sqlite3.connect(vault.hash_index_path)
        ic.execute("INSERT INTO finalized_hashes VALUES (?,?)", (h, str(p)))
        ic.commit()
        ic.close()
    return p


class TestDiagnose:
    def test_a_clean_library_reports_ok(self, vault):
        _add(vault, "a.m4a", artist="Queen", title="Bicycle Race")
        rep = diagnose(vault)
        assert not rep.failed
        assert "library integrity: OK" in rep.render()

    def test_a_missing_file_with_no_other_copy_is_a_failure(self, vault):
        _add(vault, "gone.m4a", artist="Aretha Franklin", title="Respect", on_disk=False)
        rep = diagnose(vault)
        assert rep.failed
        assert any("genuinely gone" in f.detail for f in rep.findings)

    def test_a_missing_file_whose_recording_survives_is_only_a_warning(self, vault):
        """The distinction that matters: moved is not lost."""
        _add(vault, "here.m4a", artist="Al Green", title="Call Me")
        _add(vault, "gone.m4a", artist="Al Green", title="Call Me (Come Back Home)", on_disk=False)
        rep = diagnose(vault)
        assert not rep.failed

    def test_a_held_row_whose_file_is_gone_is_a_warning(self, vault):
        """Hold-expiry walks files, so a set-aside copy removed by hand left a
        row nothing reported: 1,955 of them on 2026-11-11."""
        _add(vault, "kept.m4a", artist="Al Green", title="Call Me")
        _add(
            vault, "loser.m4a", artist="Al Green", title="Call Me", status="QUARANTINED",
            on_disk=False,
        )  # fmt: skip
        found = [f for f in diagnose(vault).findings if f.check == "held rows with a missing file"]
        assert [(f.level, f.count) for f in found] == [("warn", 1)]

    def test_a_finalized_row_missing_from_the_ledger_is_a_failure(self, vault):
        """Cross-batch dedup silently stops working when this drifts.

        On 2026-08-21 an over-eager ledger prune stranded 6,537 finalized
        rows with no index entry; the audit caught it, but only after the
        fact.
        """
        _add(vault, "unindexed.m4a", artist="Queen", title="Bicycle Race", indexed=False)
        rep = diagnose(vault)
        assert rep.failed
        assert any("hash ledger" in f.check and f.count == 1 for f in rep.findings)

    def test_a_file_with_no_row_is_reported(self, vault):
        (vault.alac_library / "orphan.m4a").write_bytes(b"x")
        rep = diagnose(vault)
        assert any(f.check == "library files with no row" and f.count == 1 for f in rep.findings)

    def test_a_recorded_edition_copy_is_not_a_file_with_no_row(self, vault, tmp_path):
        # ALAC_Library holds the Lossless edition: copies with no row by
        # design, recorded in the edition ledger (2026-09-27).
        from musaeus.edition_ledger import Copy, open_ledger, record

        vault.db_history_dir = tmp_path / "_db_backups"
        copy = vault.alac_library / "copy.m4a"
        copy.write_bytes(b"x")
        conn = open_ledger(vault.db_history_dir / "editions.db")
        record(conn, Copy("lossless", "h_gone", "m", 1, str(copy), "now", -18.0, "linear"))
        conn.close()
        rep = diagnose(vault)
        assert not any(f.check == "library files with no row" and f.count for f in rep.findings), [
            (f.check, f.count) for f in rep.findings
        ]
        assert any(
            f.check == "edition copies whose master is gone" and f.count == 1 for f in rep.findings
        ), "a copy of a master that left the library is left for the next build to remove"

    def test_a_car_or_iphone_copy_of_a_gone_master_is_reported_too(self, vault, tmp_path):
        # Cloud review of #53: check 2a read only the Lossless record.
        from musaeus.edition_ledger import Copy, open_ledger, record

        vault.db_history_dir = tmp_path / "_db_backups"
        conn = open_ledger(vault.db_history_dir / "editions.db")
        for edition in ("car", "iphone"):
            copy = tmp_path / edition / "copy.m4a"
            copy.parent.mkdir()
            copy.write_bytes(b"x")
            record(conn, Copy(edition, "h_gone", "m", 1, str(copy), "now", -14.0, "linear"))
        conn.close()
        rep = diagnose(vault)
        assert any(
            f.check == "edition copies whose master is gone" and f.count == 2 for f in rep.findings
        ), [(f.check, f.count) for f in rep.findings]

    def test_a_copy_whose_master_is_on_disk_but_not_catalogued_is_not_gone(self, vault, tmp_path):
        # Second review of #53, 7: the build KEEPS such a copy (its master is
        # not positively gone), so "the next edition build removes them"
        # never cleared -- after a wipe, a warning for every copy.
        from musaeus.edition_ledger import Copy, open_ledger, record

        vault.db_history_dir = tmp_path / "_db_backups"
        master = tmp_path / "masters" / "m.m4a"
        master.parent.mkdir()
        master.write_bytes(b"x")
        copy = tmp_path / "car" / "copy.m4a"
        copy.parent.mkdir()
        copy.write_bytes(b"x")
        conn = open_ledger(vault.db_history_dir / "editions.db")
        record(
            conn, Copy("car", "h_uncatalogued", str(master), 1, str(copy), "now", -14.0, "linear")
        )
        conn.close()
        rep = diagnose(vault)
        assert not any(
            f.check == "edition copies whose master is gone" and f.count for f in rep.findings
        ), [(f.check, f.count) for f in rep.findings]

    def test_quarantine_holding_a_sole_copy_is_a_failure(self, vault):
        """Purging quarantine wholesale nearly lost 1,002 songs this way."""
        _add(vault, "q.m4a", artist="Herb Alpert", title="Tijuana Taxi", status="DUPE_REVIEW")
        rep = diagnose(vault)
        assert rep.failed
        assert any("sole copy" in f.check for f in rep.findings)

    def test_quarantine_is_fine_when_the_library_has_the_song(self, vault):
        _add(vault, "keep.m4a", artist="Herb Alpert", title="Tijuana Taxi")
        _add(
            vault,
            "q.m4a",
            artist="Herb Alpert",
            title="Tijuana Taxi (Remastered)",
            status="DUPE_REVIEW",
        )
        rep = diagnose(vault)
        assert not rep.failed

    def test_it_never_writes_to_the_database(self, vault):
        """Read-only: safe to run while a pipeline holds the write lock."""
        _add(vault, "a.m4a", artist="Queen", title="Bicycle Race")
        before = vault.db_path.stat().st_mtime_ns
        diagnose(vault)
        assert vault.db_path.stat().st_mtime_ns == before


class TestLedgerStalenessIsReportedNotWarned:
    """`finalized_hashes.file_path` is documented in db.py as the path at
    time of finalize -- an immutable snapshot -- and audit.py states a row
    moved afterwards is *expected* not to match it.

    So a non-zero count is the normal state of any library where something
    has been renamed, moved or deliberately removed. Warning on it forever
    trains the reader to ignore the whole report, and on 2026-08-24 it did
    worse than that: it tempted a "repair" that rewrote 9 historical
    snapshots to make the number smaller.

    The 4.17 cascade came from CrossDupeStage acting on an unverified hit,
    and is fixed there -- cross_dupe.py confirms the twin exists before
    believing it. Nothing downstream is harmed by these entries.
    """

    def test_a_ledger_entry_for_a_removed_file_does_not_fail_the_report(self, vault):
        import sqlite3

        _add(vault, "kept.m4a", artist="Al Green", title="Call Me")
        # An entry naming content deliberately purged: no archive row, no file.
        ic = sqlite3.connect(vault.hash_index_path)
        ic.execute(
            "INSERT INTO finalized_hashes VALUES (?,?)",
            ("deadbeef" * 8, str(vault.alac_library / "Knock Off - Hey Jude.m4a")),
        )
        ic.commit()
        ic.close()

        rep = diagnose(vault)

        assert not rep.failed
        assert "library integrity: OK" in rep.render()

    def test_the_count_is_still_reported_so_drift_stays_visible(self, vault):
        import sqlite3

        _add(vault, "kept.m4a", artist="Al Green", title="Call Me")
        ic = sqlite3.connect(vault.hash_index_path)
        ic.execute(
            "INSERT INTO finalized_hashes VALUES (?,?)",
            ("deadbeef" * 8, str(vault.alac_library / "Purged - Something.m4a")),
        )
        ic.commit()
        ic.close()

        rep = diagnose(vault)
        line = next(f for f in rep.findings if "gone file" in f.check)

        # Visible as a drift indicator -- a sudden jump is what 4.17 looked
        # like from outside -- but it must not count against the report.
        assert "1" in line.detail
        assert line.count == 0


class TestSoleCopyFallsBackToAudioHash:
    """song_key alone cannot see a copy held under a different artist name.

    That is now the normal case, not an edge case: ClassicalComposerStage
    renames the KEPT copy to the composer while the quarantined duplicate
    keeps its performer credit, so the pair can never match by name.
    Measured 2026-08-25 — Carmignola's Four Seasons and Sarah Nemtanu's
    BWV 1043 both reported as sole copies while their audio sat safely
    catalogued under Vivaldi and Bach.
    """

    def test_a_duplicate_kept_under_another_name_is_not_a_sole_copy(self, vault):
        import sqlite3

        kept = _add(vault, "kept.m4a", artist="Antonio Vivaldi", title="The Four Seasons")
        gone = _add(
            vault, "dupe.m4a", artist="Giuliano Carmignola", title="The Four Seasons", on_disk=True
        )
        # same recording, same audio, different credit
        conn = sqlite3.connect(vault.db_path)
        conn.execute(
            "UPDATE archive SET audio_hash='deadbeef' WHERE file_path IN (?,?)",
            (str(kept), str(gone)),
        )
        conn.execute("UPDATE archive SET status='DUPE_REVIEW' WHERE file_path=?", (str(gone),))
        conn.commit()
        conn.close()

        rep = diagnose(vault)

        # Assert on the finding under test, not rep.failed: rewriting
        # audio_hash after _add has indexed it deliberately desynchronises
        # the hash ledger, which is a different check.
        line = next(f for f in rep.findings if "sole copy" in f.check)
        assert line.count == 0
        assert line.level == "ok"

    @pytest.mark.skipif(not HAVE_FFMPEG, reason="requires ffmpeg")
    def test_a_dupe_whose_keeper_has_a_cleaner_name_is_not_a_sole_copy(self, vault):
        """2026-11-07: 17 of 214 held dupes read as sole copies. Their keeper
        differs in name and audio, and only the duplicate group links them --
        which is how the 30-day hold decides, so doctor asks the same way.

        The keeper's file is real audio (H2): a hash over bytes that cannot be
        decoded is not proof of a copy.
        """
        kept = _add(vault, "kept.m4a", artist="The Cars", title="My Best Friend's Girl")
        dupe = _add(vault, "dupe.m4a", artist="The Cars", title="Cars My Best Friend's Girl, The")
        h_kept = write_tone(kept, "kept")
        h_dupe = write_tone(dupe, "dupe")  # a different recording, as before
        conn = sqlite3.connect(vault.db_path)
        conn.execute("UPDATE archive SET audio_hash=? WHERE file_path=?", (h_kept, str(kept)))
        conn.execute(
            "UPDATE archive SET audio_hash=?, status='DUPE_REVIEW' WHERE file_path=?",
            (h_dupe, str(dupe)),
        )
        conn.executemany(
            "INSERT INTO duplicates (group_id, file_path, status, audio_hash) VALUES ('g', ?, ?, ?)",
            [(str(kept), "keep", h_kept), (str(dupe), "review", h_dupe)],
        )
        conn.commit()
        conn.close()

        line = next(f for f in diagnose(vault).findings if "sole copy" in f.check)

        assert line.count == 0

    def test_a_row_whose_hash_is_its_arrival_audio_proves_nothing(self, vault):
        """M2, audit 2026-12-01: a downmixed keeper keeps the arrival hash.

        Doctor counted `audio_hash` plus a file at the path as a copy of that
        audio, which is the same false proof the hold now refuses. A marked row
        is not a copy of the audio it names.
        """
        kept = _add(vault, "kept.m4a", artist="The Cars", title="My Best Friend's Girl")
        gone = _add(vault, "gone.m4a", artist="The Cars", title="Cars My Best Friend's Girl, The")
        conn = sqlite3.connect(vault.db_path)
        # Doctor reads without upgrading (CodeRabbit, #288); the column is added
        # by this test, as open_db would add it. The group link is dropped so
        # this test isolates the audio_hash half of the check: the keeper test
        # is covered in test_hold_expiry.py.
        # nosemgrep: alter-table-add-column-outside-db -- the state is a catalogue from before the migration, so the test builds the column open_db would add
        conn.execute("ALTER TABLE archive ADD COLUMN audio_hash_is_arrival INTEGER")
        conn.execute("DROP TABLE IF EXISTS duplicates")
        conn.execute(
            "UPDATE archive SET audio_hash='arrival', audio_hash_is_arrival=1 WHERE file_path=?",
            (str(kept),),
        )
        conn.execute(
            "UPDATE archive SET audio_hash='arrival', status='DUPE_REVIEW' WHERE file_path=?",
            (str(gone),),
        )
        conn.commit()
        conn.close()

        line = next(f for f in diagnose(vault).findings if "sole copy" in f.check)

        assert line.count == 1, "a held copy was reported as surviving on an arrival hash"

    def test_a_dupe_whose_keeper_left_the_library_is_still_a_sole_copy(self, vault):
        """The same link must not hide a real loss: the keeper's file is gone."""
        kept = _add(
            vault, "kept.m4a", artist="The Cars", title="My Best Friend's Girl", on_disk=False
        )
        dupe = _add(vault, "dupe.m4a", artist="The Cars", title="Cars My Best Friend's Girl, The")
        conn = sqlite3.connect(vault.db_path)
        conn.execute("UPDATE archive SET audio_hash='h_kept' WHERE file_path=?", (str(kept),))
        conn.execute(
            "UPDATE archive SET audio_hash='h_dupe', status='DUPE_REVIEW' WHERE file_path=?",
            (str(dupe),),
        )
        conn.executemany(
            "INSERT INTO duplicates (group_id, file_path, status, audio_hash) VALUES ('g', ?, ?, ?)",
            [(str(kept), "keep", "h_kept"), (str(dupe), "review", "h_dupe")],
        )
        conn.commit()
        conn.close()

        line = next(f for f in diagnose(vault).findings if "sole copy" in f.check)

        assert line.count == 1

    def test_an_old_catalogue_without_the_group_link_still_gets_a_report(self, vault):
        """Doctor reads without upgrading (CodeRabbit, #288): a duplicates table
        from before audio_hash must not crash the check."""
        dupe = _add(vault, "dupe.m4a", artist="The Cars", title="Cars My Best Friend's Girl, The")
        conn = sqlite3.connect(vault.db_path)
        conn.execute("DROP TABLE duplicates")
        conn.execute("CREATE TABLE duplicates (group_id TEXT, file_path TEXT, status TEXT)")
        conn.execute(
            "UPDATE archive SET audio_hash='h_dupe', status='DUPE_REVIEW' WHERE file_path=?",
            (str(dupe),),
        )
        conn.commit()
        conn.close()

        line = next(f for f in diagnose(vault).findings if "sole copy" in f.check)

        assert line.count == 1

    def test_a_quarantined_row_whose_audio_is_held_nowhere_still_fails(self, vault):
        """The check must keep working — this is the 4.17 signal."""
        import sqlite3

        _add(vault, "other.m4a", artist="Someone Else", title="Different Song")
        gone = _add(vault, "only.m4a", artist="Lost Artist", title="Only Copy")
        conn = sqlite3.connect(vault.db_path)
        conn.execute(
            "UPDATE archive SET status='DUPE_REVIEW', audio_hash='uniquehash' WHERE file_path=?",
            (str(gone),),
        )
        conn.commit()
        conn.close()

        rep = diagnose(vault)

        assert rep.failed
        assert any("sole copy" in f.check and f.count == 1 for f in rep.findings)


class TestRejectedAudioPresentAnyway:
    """The real escape, 2026-09-04. Santana's "Bella" was in INBOX twice: a
    FLAC that Canonicalize converted, duration-checked and correctly
    REFUSED, and an already-ALAC copy of the same truncated audio that was
    classified PASSTHROUGH -- no output, so the check never ran. The
    rejection held; its twin walked past.

    Comparing durations across copies was tried first and abandoned: against
    the real library it produced 802 findings, mostly live versions
    legitimately longer than their studio originals. The exact signal is the
    audio_hash of the file that was rejected."""

    def _reject(self, vault, path):
        conn = sqlite3.connect(vault.db_path)
        conn.execute(
            "INSERT INTO events (event_type, file_path, old_value) VALUES (?,?,?)",
            ("CANONICALIZE_VERIFY_FAILED", str(path) + ".FAILED_VERIFY", str(path)),
        )
        conn.commit()
        conn.close()

    def _same_hash(self, vault, a, b):
        conn = sqlite3.connect(vault.db_path)
        h = conn.execute("SELECT audio_hash FROM archive WHERE file_path=?", (str(a),)).fetchone()[
            0
        ]
        conn.execute("UPDATE archive SET audio_hash=? WHERE file_path=?", (h, str(b)))
        conn.commit()
        conn.close()

    def test_the_santana_escape_is_caught(self, vault):
        # CATALOGUED, as the real rejected sources are -- the check must not
        # count the refused file itself as an escape. It did, on the first
        # run against the live library: 4 findings, all of them the sources.
        src = _add(vault, "bella.flac", artist="Santana", title="Bella")
        twin = _add(vault, "bella.m4a", artist="Santana", title="Bella")
        self._same_hash(vault, src, twin)  # the same truncated audio
        self._reject(vault, src)  # the FLAC was refused
        f = _finding(diagnose(vault), "rejected audio present anyway")
        assert f.level == "fail"
        assert f.count == 1
        assert "bella.m4a" in f.detail

    def test_a_rejection_with_no_surviving_twin_is_ok(self, vault):
        src = _add(vault, "solo.flac", artist="Rage", title="Testify")
        self._reject(vault, src)
        f = _finding(diagnose(vault), "rejected audio present anyway")
        assert f.level == "ok"
        assert "1 rejection(s) on record" in f.detail

    def test_no_rejections_says_so(self, vault):
        _add(vault, "a.m4a", artist="Queen", title="Bicycle Race")
        f = _finding(diagnose(vault), "rejected audio present anyway")
        assert f.level == "ok"
        assert "no rejections" in f.detail

    def test_a_live_version_longer_than_the_studio_cut_is_never_flagged(self, vault):
        """The abandoned duration check called this a truncation. It is a
        different recording and shares no audio_hash, so it cannot trip
        this one."""
        _add(vault, "studio.m4a", artist="Alice Cooper", title="Is It My Body", duration=160.0)
        _add(
            vault,
            "live.m4a",
            artist="Alice Cooper",
            title="Is It My Body (Live in Miami)",
            duration=486.0,
        )
        assert _finding(diagnose(vault), "rejected audio present anyway").level == "ok"


class TestRemovedKnockOffStillHeld:
    """The Chuck Billy case, 2026-09-04. "Seek & Destroy" from *Metallic
    Assault: A Tribute to Metallica* was ruled out and deleted on
    2026-09-01. Three more copies of the same performance were still on
    disk three days later, one CATALOGUED in the newly built library, found
    only because someone went looking.

    tribute_quarantine had no chance: it matches \\btribute\\b and
    \\bkaraoke\\b against artist, title and album, and the album tag naming
    the compilation had been overwritten with "My playlist C" by a playlist
    export. All four credited musicians are real people. The audio_hash is
    the only thing that survives that."""

    def _hash_of(self, vault, p):
        conn = sqlite3.connect(vault.db_path)
        h = conn.execute("SELECT audio_hash FROM archive WHERE file_path=?", (str(p),)).fetchone()[
            0
        ]
        conn.close()
        return h

    def _set_hash(self, vault, p, h):
        conn = sqlite3.connect(vault.db_path)
        conn.execute("UPDATE archive SET audio_hash=? WHERE file_path=?", (h, str(p)))
        conn.commit()
        conn.close()

    def test_a_quarantined_knockoff_with_a_catalogued_twin_is_caught(self, vault):
        gone = _add(
            vault, "junk.m4a", artist="Karaoke Channel", title="Hallelujah", status="TRIBUTE_REVIEW"
        )
        kept = _add(vault, "twin.m4a", artist="Karaoke Channel", title="Hallelujah")
        self._set_hash(vault, kept, self._hash_of(vault, gone))
        f = _finding(diagnose(vault), "removed audio still held")
        assert f.level == "fail" and f.count == 1
        assert "twin.m4a" in f.detail

    def test_a_MANUALLY_deleted_knockoff_counts_too(self, vault):
        """Grey's own ruling sets DELETED, not TRIBUTE_REVIEW. Keying on the
        automatic status alone would miss the case this was built for."""
        gone = _add(
            vault, "chuck.m4a", artist="Chuck Billy", title="Seek & Destroy", status="DELETED"
        )
        kept = _add(vault, "chuck_twin.m4a", artist="Chuck Billy", title="Seek & Destroy")
        self._set_hash(vault, kept, self._hash_of(vault, gone))
        assert _finding(diagnose(vault), "removed audio still held").level == "fail"

    def test_a_truncation_deletion_is_not_treated_as_a_knockoff(self, vault):
        """Santana's row was DELETED for truncation and its twin is the
        REFUSED source, sitting exactly where it belongs. Counting that as an
        escaped knock-off would be noise."""
        src = _add(vault, "bella.flac", artist="Santana", title="Bella")
        gone = _add(vault, "bella_lib.m4a", artist="Santana", title="Bella", status="DELETED")
        self._set_hash(vault, gone, self._hash_of(vault, src))
        conn = sqlite3.connect(vault.db_path)
        conn.execute(
            "INSERT INTO events (event_type, file_path, old_value) VALUES (?,?,?)",
            ("CANONICALIZE_VERIFY_FAILED", str(src) + ".FAILED_VERIFY", str(src)),
        )
        conn.commit()
        conn.close()
        assert _finding(diagnose(vault), "removed audio still held").level == "ok"

    def test_a_genuine_recording_sharing_a_title_is_untouched(self, vault):
        """Metallica's own "Seek & Destroy" must never be swept up with the
        tribute version. Different audio, different hash."""
        _add(
            vault,
            "junk2.m4a",
            artist="Tribute Band",
            title="Seek & Destroy",
            status="TRIBUTE_REVIEW",
        )
        _add(vault, "real.m4a", artist="Metallica", title="Seek & Destroy")
        assert _finding(diagnose(vault), "removed audio still held").level == "ok"


def _finding(rep, check):
    return next(f for f in rep.findings if f.check == check)


class TestDuplicateRefusalsDoNotCollapse:
    """P1-2, fixed 2026-09-05. `rejected_hashes` was a dict keyed on
    audio_hash, so when several refused sources shared one hash only the last
    path survived into `rejected_paths` and the others were reported as
    escaped audio -- naming a refused source that never escaped.

    Two identical truncated files in INBOX is not a corner case: it is the
    exact "existed in INBOX twice" shape this check was written for."""

    def _reject(self, vault, path):
        conn = sqlite3.connect(vault.db_path)
        conn.execute(
            "INSERT INTO events (event_type, file_path, old_value) VALUES (?,?,?)",
            ("CANONICALIZE_VERIFY_FAILED", str(path) + ".FAILED_VERIFY", str(path)),
        )
        conn.commit()
        conn.close()

    def test_two_refused_sources_sharing_a_hash_are_not_an_escape(self, vault):
        a = _add(vault, "bella_1.flac", artist="Carlos Santana", title="Bella")
        b = _add(vault, "bella_2.flac", artist="Carlos Santana", title="Bella")
        conn = sqlite3.connect(vault.db_path)
        conn.execute(
            "UPDATE archive SET audio_hash='shared_h' WHERE file_path IN (?,?)", (str(a), str(b))
        )
        conn.commit()
        conn.close()
        self._reject(vault, a)
        self._reject(vault, b)

        finding = _finding(diagnose(vault), "rejected audio present anyway")
        assert finding.level != "fail", (
            f"both refused sources are still sitting where the refusal put them; "
            f"neither escaped. Got: {finding.detail}"
        )
        assert finding.count in (0, None)


class TestDedupPurgeIsNotAKnockOff:
    """P1-4, fixed 2026-09-05. DELETED is an untyped manual marker, and on
    2026-09-05 deduplication started using it too -- 10,403 redundant copies
    retired that way, each with a legitimate CATALOGUED twin BY DESIGN.
    Read as knock-offs they reported 8,224 survivors and turned library
    integrity to FAIL: the crying-wolf failure doctor's own docstring warns
    about.

    A dedup purge now records DUPE_PURGED. Grey's manual rulings still set a
    bare DELETED and must keep counting -- that is the Chuck Billy case the
    check was built for, and it has no knock-off event on its current path
    because file_path drifts as files move."""

    def _purge_event(self, vault, path):
        conn = sqlite3.connect(vault.db_path)
        conn.execute(
            "INSERT INTO events (event_type, file_path) VALUES (?,?)", ("DUPE_PURGED", str(path))
        )
        conn.commit()
        conn.close()

    def _twin(self, vault):
        gone = _add(
            vault, "dupe.m4a", artist="Bad Company", title="Feel Like Makin' Love", status="DELETED"
        )
        kept = _add(vault, "keeper.m4a", artist="Bad Company", title="Feel Like Makin' Love")
        conn = sqlite3.connect(vault.db_path)
        conn.execute(
            "UPDATE archive SET audio_hash='twin_h' WHERE file_path IN (?,?)",
            (str(gone), str(kept)),
        )
        conn.commit()
        conn.close()
        return gone, kept

    def test_a_purged_duplicate_is_not_reported_as_a_held_knockoff(self, vault):
        gone, _ = self._twin(vault)
        self._purge_event(vault, gone)
        finding = _finding(diagnose(vault), "removed audio still held")
        assert finding.level != "fail", (
            f"the keeper is why the duplicate was deleted. Got: {finding.detail}"
        )

    def test_without_the_purge_event_a_deleted_twin_still_counts(self, vault):
        """The guard must not swallow Grey's manual rulings: a bare DELETED
        with no DUPE_PURGED is still a knock-off removal."""
        self._twin(vault)
        assert _finding(diagnose(vault), "removed audio still held").level == "fail"


class TestAuthoritiesAgree:
    """MUSAEUS keeps several authorities and nothing checked them against
    ONE ANOTHER. On 2026-09-05 that cost three faults in a single evening,
    each a decision Grey had genuinely made, recorded in one place and never
    reaching another:

      - the deny list was downgraded to advisory in the stage, but
        verify_effect still read every row and reported 12 false leaks
      - "Question Mark and the Mysterians" was settled in MasterLaw and
        absent from artist_canon, so the library carried both spellings
      - two canon entries pointed at names that are themselves canon keys,
        and resolve_exact does not follow a chain

    A single authority can be correct and the system still wrong.
    """

    def _meta(self, vault, canon: str = "", law: str = "", allowed: str = ""):
        # The vault fixture is a minimal namespace; give it a meta_dir only
        # where a test actually needs canon files.
        m = getattr(vault, "meta_dir", None)
        if m is None:
            m = Path(vault.db_path).parent / "MetaData"
            vault.meta_dir = m
        m.mkdir(parents=True, exist_ok=True)
        if canon:
            (m / "artist_canon.tsv").write_text(canon, encoding="utf-8")
        if law:
            (m / "MasterLaw.csv").write_text(law, encoding="utf-8")
        if allowed:
            (m / "Genre_Allowed.txt").write_text(allowed, encoding="utf-8")

    def test_a_canon_chain_is_reported(self, vault):
        """A -> B where B -> C. resolve_exact stops at B, so the row never
        reaches C and lands under a name nobody chose."""
        self._meta(vault, canon="Dawn\tTony Orlando\nTony Orlando\tTony Orlando & Dawn\n")
        f = _finding(diagnose(vault), "authorities agree")
        assert f.level == "fail"
        assert "half-way" in f.detail

    def test_a_direct_mapping_is_not_a_chain(self, vault):
        self._meta(vault, canon="Dawn\tTony Orlando & Dawn\nDire Strats\tDire Straits\n")
        assert _finding(diagnose(vault), "authorities agree").level == "ok"

    def test_a_law_genre_outside_the_vocabulary_is_reported(self, vault):
        """Both files claim authority; the law would write a value the
        allow-list rejects."""
        self._meta(vault, law="artist,genre\nSomebody,Folk/Roots\n", allowed="Jazz\nRock\n")
        f = _finding(diagnose(vault), "authorities agree")
        assert f.level == "fail"
        assert "Folk/Roots" in f.detail

    def test_a_separator_is_not_a_disagreement(self, vault):
        """Sanitize writes "/" as "-", so the law's "R&B/Funk/Soul" and the
        vocabulary's "R&B-Funk-Soul" are one genre. Compared as raw strings
        the law looked like it assigned a genre the allow-list forbids, and
        the report named a disagreement that does not exist."""
        self._meta(
            vault,
            law="artist,genre\nSomebody,R&B/Funk/Soul\n",
            allowed="R&B-Funk-Soul\nJazz\n",
        )
        assert _finding(diagnose(vault), "authorities agree").level == "ok"

    def test_agreement_is_reported_as_ok(self, vault):
        self._meta(
            vault,
            canon="Dire Strats\tDire Straits\n",
            law="artist,genre\nDire Straits,Rock\n",
            allowed="Rock\nJazz\n",
        )
        assert _finding(diagnose(vault), "authorities agree").level == "ok"

    def test_no_canon_files_is_not_a_failure(self, vault):
        """A vault that has never had canon files makes no claim to break."""
        assert _finding(diagnose(vault), "authorities agree").level == "ok"


class TestReviewFoldersWithNoRow:
    """The 19 GB that "library files with no row: 0" could not see.

    On 2026-09-06 that check reported 0 while 484 untracked files sat in
    DUPES_MOVED_FOR_REVIEW. It scans alac_library and skips the hold; the
    hold lives under QUARANTINE, which the scan never visits. The ✓ was
    true and useless at once -- worse than a failure, because a ✓ is read
    as "nothing on disk is unaccounted for".
    """

    def _review_dirs(self, vault, tmp_path, monkeypatch):
        # The system trash is shared with every other deletion, so it is not
        # a review queue; only the legacy tree is scanned.
        d = tmp_path / "REVIEW" / "DUPES_MOVED"
        d.mkdir(parents=True)
        return d

    def test_a_stranded_file_is_reported(self, vault, tmp_path, monkeypatch):
        d = self._review_dirs(vault, tmp_path, monkeypatch)
        (d / "Unknown Artist - Unknown Title (312).m4a").write_bytes(b"x")
        f = _finding(diagnose(vault), "review folders with no row")
        assert f.level == "warn" and f.count == 1

    def test_a_file_that_still_has_a_row_is_not_stranded(self, vault, tmp_path, monkeypatch):
        d = self._review_dirs(vault, tmp_path, monkeypatch)
        p = d / "held.m4a"
        p.write_bytes(b"x")
        conn = sqlite3.connect(vault.db_path)
        conn.execute(
            "INSERT INTO archive VALUES (?,?,?,?,?,?,?,?)",
            (str(p), "A", "T", "DUPE_REVIEW", "h_held", "Rock", None, 200.0),
        )
        conn.commit()
        conn.close()
        assert _finding(diagnose(vault), "review folders with no row").level == "ok"

    def test_nested_hold_roots_count_a_stranded_file_once(self, vault, tmp_path):
        """MUSAEUS_QUARANTINE may point inside the legacy hold.

        rglob of the legacy root then reaches the nested hold too, so the
        same file was counted twice and its size added twice
        (CodeRabbit, #368).
        """
        legacy = tmp_path / "REVIEW" / "DUPES_MOVED"
        nested = legacy / "nested"
        nested.mkdir(parents=True)
        vault.legacy_dupes_review_dir = legacy
        (nested / "Unknown Artist - Unknown Title (312).m4a").write_bytes(b"x")

        f = _finding(diagnose(vault), "review folders with no row")
        assert f.level == "warn" and f.count == 1

    @pytest.mark.needs_symlinks
    def test_a_symlinked_hold_does_not_strand_a_tracked_file(self, vault, tmp_path):
        """REVIEW may be a symlink while MUSAEUS_QUARANTINE resolves.

        The file is then scanned under the resolved spelling but stored
        under the legacy one, and it was reported as stranded
        (CodeRabbit, #368).
        """
        real = tmp_path / "Q"
        real.mkdir()
        (tmp_path / "REVIEW").symlink_to(real)
        vault.legacy_dupes_review_dir = tmp_path / "REVIEW" / "DUPES_MOVED"
        legacy_spelling = tmp_path / "REVIEW" / "DUPES_MOVED" / "held.m4a"
        legacy_spelling.parent.mkdir(parents=True)
        legacy_spelling.write_bytes(b"x")
        conn = sqlite3.connect(vault.db_path)
        conn.execute(
            "INSERT INTO archive VALUES (?,?,?,?,?,?,?,?)",
            (str(legacy_spelling), "A", "T", "DUPE_REVIEW", "h_held", "Rock", None, 200.0),
        )
        conn.commit()
        conn.close()

        assert _finding(diagnose(vault), "review folders with no row").level == "ok"

    def test_a_stranded_file_in_the_legacy_tribute_tree_is_reported(self, vault, tmp_path):
        """A tree from before 2026-12-06 may still hold untracked files while
        it empties; the library scan never visits it."""
        legacy = tmp_path / "REVIEW" / "TRIBUTE_REMOVED"
        legacy.mkdir(parents=True)
        vault.tribute_review_dir = legacy
        (legacy / "Karaoke Channel - Song.m4a").write_bytes(b"x")

        f = _finding(diagnose(vault), "review folders with no row")
        assert f.level == "warn" and f.count == 1

    def test_a_non_audio_file_is_not_a_stranded_recording(self, vault, tmp_path, monkeypatch):
        d = self._review_dirs(vault, tmp_path, monkeypatch)
        (d / "notes.csv").write_bytes(b"x")
        (d / "rerun.sh").write_bytes(b"x")
        assert _finding(diagnose(vault), "review folders with no row").level == "ok"

    def test_absent_review_folders_are_not_reported_at_all(self, vault):
        """A vault that has never quarantined anything has no folder, and an
        absent folder is not a finding -- it is silence, correctly."""
        checks = [f.check for f in diagnose(vault).findings]
        assert "review folders with no row" not in checks


class TestTruncatedFragments:
    """A preview clip masquerading as the track.

    ORPHEUS flagged corruption as `duration < 1 second`, which caught a 0s
    file and missed two 1s ones. The tempting fix is to raise the floor.
    Measured on the live library 2026-09-06, a 2-minute floor flags 397
    tracks -- 2.4% of everything -- and they are overwhelmingly COMPLETE:
    "Hit the Road Jack" (2:00), "All Shook Up" (1:58), "It's Not Unusual"
    (2:00). Early rock and 60s pop are supposed to be short.

    So the check compares a file against ANOTHER COPY OF THE SAME SONG,
    not against a constant.
    """

    def test_a_near_zero_file_is_flagged(self, vault):
        _add(vault, "palmer.m4a", artist="Robert Palmer", title="Addicted To Love", duration=0.4)
        f = _finding(diagnose(vault), "truncated fragments")
        assert f.level == "warn" and f.count == 1

    def test_a_clip_beside_the_full_track_is_flagged(self, vault):
        _add(vault, "cruel_full.m4a", artist="Taylor Swift", title="Cruel Summer", duration=179.0)
        _add(vault, "cruel_clip.m4a", artist="Taylor Swift", title="Cruel Summer", duration=21.0)
        f = _finding(diagnose(vault), "truncated fragments")
        assert f.level == "warn" and f.count == 1
        assert "cruel_clip" in f.detail

    def test_a_complete_two_minute_song_is_NOT_flagged(self, vault):
        """The whole reason the floor is not raised. This is the case a
        120-second rule would destroy 397 times over."""
        _add(vault, "jack.m4a", artist="Ray Charles", title="Hit the Road Jack", duration=120.0)
        _add(vault, "shook.m4a", artist="Elvis Presley", title="All Shook Up", duration=118.0)
        assert _finding(diagnose(vault), "truncated fragments").level == "ok"

    def test_a_short_song_with_only_short_siblings_is_spared(self, vault):
        """Simon & Garfunkel's 'Bookends Theme' is 33s and 83s. Both are
        real; neither sibling is long enough to accuse the other."""
        _add(
            vault,
            "bookends_a.m4a",
            artist="Simon & Garfunkel",
            title="Bookends Theme",
            duration=33.0,
        )
        _add(
            vault,
            "bookends_b.m4a",
            artist="Simon & Garfunkel",
            title="Bookends Theme",
            duration=83.0,
        )
        assert _finding(diagnose(vault), "truncated fragments").level == "ok"

    def test_an_edit_is_not_a_fragment(self, vault):
        """A 100s copy beside a 179s one is an edit and must not be
        reported. This is the 60-second ceiling doing the work -- the
        original version of this test claimed to be checking a half-length
        ratio, but mutation testing showed the ceiling caught the case
        first and the ratio could never fail. The ratio is gone; this test
        now says what actually holds."""
        _add(vault, "edit_full.m4a", artist="Band", title="Song", duration=179.0)
        _add(vault, "edit_short.m4a", artist="Band", title="Song", duration=100.0)
        assert _finding(diagnose(vault), "truncated fragments").level == "ok"

    def test_the_boundary_holds_on_both_sides(self, vault):
        """61s beside a 200s copy is spared; 59s is flagged. Pins the
        ceiling itself, so moving it cannot pass unnoticed."""
        _add(vault, "b_full.m4a", artist="Edge", title="Case", duration=200.0)
        _add(vault, "b_over.m4a", artist="Edge", title="Case", duration=61.0)
        assert _finding(diagnose(vault), "truncated fragments").level == "ok"
        _add(vault, "b_under.m4a", artist="Edge", title="Case", duration=59.0)
        f = _finding(diagnose(vault), "truncated fragments")
        assert f.level == "warn" and f.count == 1

    def test_a_missing_file_is_not_reported_as_a_fragment(self, vault):
        """A row whose file is gone is check 1's business, not this one."""
        _add(vault, "gone_full.m4a", artist="Band", title="Tune", duration=200.0)
        _add(vault, "gone_clip.m4a", artist="Band", title="Tune", duration=20.0, on_disk=False)
        assert _finding(diagnose(vault), "truncated fragments").level == "ok"


class TestTheDenyListIsAnAuthorityToo:
    """2026-09-23. The rebuild reset the catalogue, so no DELETED row survived
    to tell this check what Grey had removed -- and it reported "none (4
    removal(s) on record)" while 1,359 catalogued tracks carried audio the
    deny list says he ruled out, let back in by runs made with
    --skip deny-list. The ledger outlives a catalogue reset by design; the
    check has to read it for exactly that reason."""

    def _deny(self, vault, h, reason):
        ic = sqlite3.connect(vault.hash_index_path)
        ic.execute(
            "CREATE TABLE IF NOT EXISTS denied_hashes (audio_hash TEXT PRIMARY KEY, reason TEXT, "
            "source_path TEXT, denied_at TEXT)"
        )
        ic.execute("INSERT INTO denied_hashes (audio_hash, reason) VALUES (?, ?)", (h, reason))
        ic.commit()
        ic.close()

    def _hash_of(self, vault, p):
        conn = sqlite3.connect(vault.db_path)
        h = conn.execute("SELECT audio_hash FROM archive WHERE file_path=?", (str(p),)).fetchone()[
            0
        ]
        conn.close()
        return h

    def test_a_catalogued_track_on_the_deny_list_is_caught_with_no_deleted_row(self, vault):
        back = _add(vault, "back.m4a", artist="Bobby Goldsboro", title="Honey")
        self._deny(vault, self._hash_of(vault, back), "ToBeDeleted folder, ruled by Grey")
        f = _finding(diagnose(vault), "removed audio still held")
        assert f.level == "fail" and f.count == 1
        assert "back.m4a" in f.detail
        assert "ToBeDeleted" in f.detail, "the finding should say why the audio was denied"

    def test_a_deny_entry_for_audio_nobody_holds_is_fine(self, vault):
        _add(vault, "keep.m4a", artist="Queen", title="Bicycle Race")
        self._deny(vault, "h_something_long_gone", "removed by review")
        assert _finding(diagnose(vault), "removed audio still held").level == "ok"


@pytest.mark.needs_symlinks
def test_a_file_in_the_shared_trash_is_not_a_stranded_recording(vault, tmp_path, monkeypatch):
    """Other applications delete into the same trash; doctor must not count them.

    The legacy MUSAEUS tree still reports an untracked audio file, so this
    test fails if the two are treated alike.
    """
    from musaeus import trash

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    trashed = trash.files_dir()
    trashed.mkdir(parents=True)
    (trashed / "another-app.m4a").write_bytes(b"x")
    legacy = tmp_path / "REVIEW" / "DUPES_MOVED"
    legacy.mkdir(parents=True)
    (legacy / "held.m4a").write_bytes(b"x")

    finding = _finding(diagnose(vault), "review folders with no row")

    assert finding.level == "warn" and finding.count == 1, finding
    assert "held.m4a" in finding.detail, finding.detail
    assert "another-app.m4a" not in finding.detail, "the trash file was counted"


@pytest.mark.needs_symlinks
def test_an_untracked_symlink_in_the_hold_is_still_stranded(vault, tmp_path, monkeypatch):
    """A held symlink to a tracked master is its own entry with no row.

    Resolving the final component made it identical to the master, so the
    check reported nothing stranded while an untracked entry sat in the hold
    (CodeRabbit, #368).
    """
    master = tmp_path / "ALAC-Library" / "Rock" / "Artist" / "master.m4a"
    master.parent.mkdir(parents=True)
    master.write_bytes(b"x")
    hold = tmp_path / "REVIEW" / "DUPES_MOVED"
    hold.mkdir(parents=True)
    (hold / "held.m4a").symlink_to(master)

    conn = sqlite3.connect(vault.db_path)
    conn.execute(
        "INSERT INTO archive VALUES (?,?,?,?,?,?,?,?)",
        (str(master), "A", "T", "CATALOGUED", "h_master", "Rock", None, 200.0),
    )
    conn.commit()
    conn.close()

    f = _finding(diagnose(vault), "review folders with no row")
    assert f.level == "warn" and f.count == 1
