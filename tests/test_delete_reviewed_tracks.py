"""A deletion removes the track it was asked to remove, and nothing else.

Grey's rule is "delete means delete, not quarantine" and "delete all copies",
so this tool deletes across all three tiers and writes the audio hash to the
deny list -- a deletion that does not reach denied_hashes is not permanent,
because the next ingest of the same audio walks straight back in.

THE BUG THIS FILE EXISTS FOR

Two archive rows can share ONE published file. A track and its "My playlist
X" duplicate carry the same car_export_path, because the car edition is keyed
on (artist, title) and they are the same recording. Deleting the duplicate
then removed the file the KEPT row named, and the kept row silently became a
phantom -- the catalogue pointing at nothing.

Measured live on 2026-09-16: of 82 deletions, 2 did exactly that, to Paul
McCartney's "With a Little Luck" and Rage Against the Machine's "Killing in
the Name". Both were recoverable only because the masters survived.
"""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "delete_reviewed_tracks.py"


@pytest.fixture
def vault(tmp_path, monkeypatch):
    libs = tmp_path / "Libraries"
    for tier in ("ALAC-Archival", "ALAC_Library", "CAR_Library"):
        (libs / tier).mkdir(parents=True)
    (tmp_path / "_db_backups").mkdir()
    (tmp_path / "MetaData").mkdir()
    db = tmp_path / "musaeus.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE archive (id INTEGER PRIMARY KEY, artist TEXT, title TEXT, "
        "status TEXT, audio_hash TEXT, file_path TEXT, car_export_path TEXT, "
        "canon_action TEXT, chromaprint TEXT)"
    )
    conn.execute(
        "CREATE TABLE events (id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, ts TEXT, "
        "event_type TEXT, file_path TEXT, old_value TEXT, new_value TEXT, note TEXT)"
    )
    conn.execute(
        "CREATE TABLE validation_issues (file_path TEXT, issue TEXT, severity TEXT, "
        "PRIMARY KEY (file_path, issue))"
    )
    conn.commit()
    conn.close()
    led = tmp_path / "_db_backups" / "hash_index.db"
    lc = sqlite3.connect(led)
    lc.execute(
        "CREATE TABLE denied_hashes (audio_hash TEXT PRIMARY KEY, reason TEXT, "
        "source_path TEXT, denied_at TEXT DEFAULT CURRENT_TIMESTAMP)"
    )
    lc.commit()
    lc.close()
    monkeypatch.setenv("MUSAEUS_VAULT_ROOT", str(tmp_path))
    monkeypatch.setenv("MUSAEUS_DB", str(db))
    return tmp_path


def _add(vault, rid, artist, title, rel, car=None, h=None) -> str:
    """A track in the old layout: the row names its ALAC_Library copy. The
    files are real -- the tool confirms what it deletes (Codex audit F2/F8) --
    and the same *h* is the same recording. Returns its audio hash."""
    libs = vault / "Libraries"
    real = _tone(libs / "ALAC-Archival" / rel, h or f"h{rid}")
    _marked(libs / "ALAC_Library" / rel, "lossless", real)
    if car:
        c = libs / "CAR_Library" / car
        if not c.exists():  # a shared car file is the first row's copy
            _marked(c, "car", real)
    conn = sqlite3.connect(vault / "musaeus.db")
    conn.execute(
        "INSERT INTO archive (id, artist, title, status, audio_hash, file_path, car_export_path) "
        "VALUES (?,?,?,'CATALOGUED',?,?,?)",
        (
            rid,
            artist,
            title,
            real,
            str(libs / "ALAC_Library" / rel),
            str(libs / "CAR_Library" / car) if car else None,
        ),
    )
    conn.commit()
    conn.close()
    return real


def _tone(path: Path, label: str, seconds: float = 0.3, noise: bool = False) -> str:
    """A real ALAC master; the same *label* is the same audio. Returns its
    audio hash, the identity the tool checks before deleting. *noise*: seeded
    pink noise, for a fingerprint -- a pure tone's is nearly empty, and two
    tones can share one."""
    from musaeus.hasher import audio_hash

    path.parent.mkdir(parents=True, exist_ok=True)
    n = zlib.crc32(label.encode())
    src = (
        f"anoisesrc=seed={n}:color=pink:sample_rate=44100:duration={seconds}"
        if noise
        else f"sine=frequency={200 + n % 1800}:sample_rate=44100:duration={seconds}"
    )
    subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
         "-i", src, "-c:a", "alac", str(path)],
        check=True, stdin=subprocess.DEVNULL,
    )  # fmt: skip
    return audio_hash(path, strict=True)


def _run(vault, ids, execute=True, extra=()):
    f = vault / "ids.txt"
    f.write_text("\n".join(str(i) for i in ids), encoding="utf-8")
    cmd = [sys.executable, str(SCRIPT), str(f), "--reason", "test", *extra]
    if execute:
        cmd.append("--execute")
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=120, cwd=str(SCRIPT.parents[1])
    )


class TestItDeletesEveryCopy:
    def test_all_three_tiers_go(self, vault):
        _add(vault, 1, "Blur", "Song 2", "Blur/Parklife/x.m4a", car="Blur/Parklife/x.m4a")
        r = _run(vault, [1])
        assert r.returncode == 0, r.stderr
        libs = vault / "Libraries"
        for tier in ("ALAC-Archival", "ALAC_Library", "CAR_Library"):
            assert not (libs / tier / "Blur" / "Parklife" / "x.m4a").exists(), tier

    def test_the_row_goes_and_the_hash_is_denied(self, vault):
        h = _add(vault, 1, "Blur", "Song 2", "Blur/Parklife/x.m4a")
        _run(vault, [1])
        conn = sqlite3.connect(vault / "musaeus.db")
        assert conn.execute("SELECT COUNT(*) FROM archive WHERE id=1").fetchone()[0] == 0
        conn.close()
        assert _denied(vault, h)

    def test_no_deny_removes_every_copy_but_lets_the_audio_back_in(self, vault):
        """A test batch is reset to be run again (Grey, 2026-10-22): gone, not refused."""
        h = _add(vault, 1, "Blur", "Song 2", "Blur/Parklife/x.m4a", car="Blur/Parklife/x.m4a")
        r = _run(vault, [1], extra=("--no-deny",))
        assert r.returncode == 0, r.stderr
        for tier in ("ALAC-Archival", "ALAC_Library", "CAR_Library"):
            assert not (vault / "Libraries" / tier / "Blur" / "Parklife" / "x.m4a").exists(), tier
        conn = sqlite3.connect(vault / "musaeus.db")
        assert conn.execute("SELECT COUNT(*) FROM archive WHERE id=1").fetchone()[0] == 0
        conn.close()
        assert not _denied(vault, h)

    def test_no_deny_drops_the_rows_duplicate_records_not_a_survivors(self, vault):
        """Left behind, a record is read as the returning file's: CrossDupe skips a
        path it has flagged (Codex review of #225)."""
        _add(vault, 1, "Blur", "Song 2", "Blur/Parklife/x.m4a")
        _add(vault, 2, "Blur", "Beetlebum", "Blur/Blur/y.m4a")
        conn = sqlite3.connect(vault / "musaeus.db")
        conn.execute(
            "CREATE TABLE duplicates (group_id TEXT, file_path TEXT, duplicate_type TEXT, status TEXT, audio_hash TEXT)"
        )
        for rid in (1, 2):
            path = conn.execute("SELECT file_path FROM archive WHERE id=?", (rid,)).fetchone()[0]
            conn.execute(
                "INSERT INTO duplicates VALUES ('g', ?, 'CROSS_BATCH', 'review', NULL)", (path,)
            )
        conn.commit()
        survivor = conn.execute("SELECT file_path FROM archive WHERE id=2").fetchone()[0]
        conn.close()
        r = _run(vault, [1], extra=("--no-deny",))
        assert r.returncode == 0, r.stderr
        conn = sqlite3.connect(vault / "musaeus.db")
        left = [p for (p,) in conn.execute("SELECT file_path FROM duplicates")]
        conn.close()
        assert left == [survivor]

    def test_no_deny_drops_its_records_left_at_the_path_it_arrived_at(self, vault):
        """Finalize moves the row, not its duplicate records: they stay at the
        INBOX path, where the same file arrives again (Codex review of #225)."""
        h = _add(vault, 1, "Blur", "Song 2", "Blur/Parklife/x.m4a")
        _add(vault, 2, "Blur", "Beetlebum", "Blur/Blur/y.m4a")
        conn = sqlite3.connect(vault / "musaeus.db")
        conn.execute(
            "CREATE TABLE duplicates (group_id TEXT, file_path TEXT, duplicate_type TEXT, audio_hash TEXT, status TEXT)"
        )
        inbox = str(vault / "INBOX" / "Odds" / "01. Blur - Song 2.flac")
        survivor_h = conn.execute("SELECT audio_hash FROM archive WHERE id=2").fetchone()[0]
        conn.execute("INSERT INTO duplicates VALUES ('g', ?, 'NEAR', ?, 'review')", (inbox, h))
        conn.execute(
            "INSERT INTO duplicates VALUES ('g', 'elsewhere', 'NEAR', ?, 'keep')", (survivor_h,)
        )
        conn.commit()
        conn.close()
        r = _run(vault, [1], extra=("--no-deny",))
        assert r.returncode == 0, r.stderr
        conn = sqlite3.connect(vault / "musaeus.db")
        left = [p for (p,) in conn.execute("SELECT file_path FROM duplicates")]
        conn.close()
        assert left == ["elsewhere"]

    def test_no_deny_keeps_a_persons_keep_both_decision(self, vault):
        """Both recordings marked keep is Grey's ruling: it outlives a reset, as a
        denial does (Codex review of #225, round 3)."""
        h = _add(vault, 1, "Blur", "Song 2", "Blur/Parklife/x.m4a")
        conn = sqlite3.connect(vault / "musaeus.db")
        conn.execute(
            "CREATE TABLE duplicates (group_id TEXT, file_path TEXT, duplicate_type TEXT, "
            "audio_hash TEXT, status TEXT)"
        )
        path = conn.execute("SELECT file_path FROM archive WHERE id=1").fetchone()[0]
        conn.execute("INSERT INTO duplicates VALUES ('both', ?, 'NEAR', ?, 'keep')", (path, h))
        conn.execute("INSERT INTO duplicates VALUES ('both', 'other', 'NEAR', 'h2', 'keep')")
        conn.execute("INSERT INTO duplicates VALUES ('one', ?, 'NEAR', ?, 'keep')", (path, h))
        conn.execute("INSERT INTO duplicates VALUES ('one', 'loser', 'NEAR', 'h3', 'archive')")
        # Its partner reset earlier: one keep member left is not "keep both" (round 4)
        conn.execute("INSERT INTO duplicates VALUES ('alone', ?, 'NEAR', ?, 'keep')", (path, h))
        conn.commit()
        conn.close()
        r = _run(vault, [1], extra=("--no-deny",))
        assert r.returncode == 0, r.stderr
        conn = sqlite3.connect(vault / "musaeus.db")
        left = sorted(conn.execute("SELECT group_id, file_path FROM duplicates"))
        conn.close()
        assert left == [("both", path), ("both", "other"), ("one", "loser")]

    def test_no_deny_leaves_the_records_of_a_path_a_survivor_still_names(self, vault):
        """The file stays for the survivor, and so do the records at its path (round 4)."""
        _add(vault, 1, "Blur", "Song 2", "Blur/Parklife/x.m4a")
        conn = sqlite3.connect(vault / "musaeus.db")
        path = conn.execute("SELECT file_path FROM archive WHERE id=1").fetchone()[0]
        conn.execute(
            "INSERT INTO archive (id, artist, title, status, audio_hash, file_path) "
            "VALUES (2, 'Blur', 'Song 2', 'CATALOGUED', 'other', ?)",
            (path,),
        )
        conn.execute(
            "CREATE TABLE duplicates (group_id TEXT, file_path TEXT, duplicate_type TEXT, "
            "audio_hash TEXT, status TEXT)"
        )
        conn.execute(
            "INSERT INTO duplicates VALUES ('g', ?, 'CROSS_BATCH', 'other', 'review')", (path,)
        )
        conn.commit()
        conn.close()
        r = _run(vault, [1], extra=("--no-deny",))
        assert r.returncode == 0, r.stderr
        conn = sqlite3.connect(vault / "musaeus.db")
        left = [p for (p,) in conn.execute("SELECT file_path FROM duplicates")]
        conn.close()
        assert left == [path]

    def test_a_dry_run_changes_nothing(self, vault):
        _add(vault, 1, "Blur", "Song 2", "Blur/Parklife/x.m4a")
        _run(vault, [1], execute=False)
        assert (vault / "Libraries" / "ALAC_Library" / "Blur" / "Parklife" / "x.m4a").exists()
        conn = sqlite3.connect(vault / "musaeus.db")
        assert conn.execute("SELECT COUNT(*) FROM archive WHERE id=1").fetchone()[0] == 1
        conn.close()


class TestItDoesNotTakeASurvivingRowsFile:
    """The 2026-09-16 defect, stated as a test."""

    def test_a_car_file_two_rows_share_is_kept(self, vault):
        shared = "Paul McCartney/Wings Greatest/luck.m4a"
        _add(
            vault,
            1,
            "Paul McCartney",
            "With a Little Luck",
            "Paul McCartney/Wings Greatest/luck.m4a",
            car=shared,
            h="luck",
        )
        _add(
            vault,
            2,
            "Paul McCartney",
            "With A Little Luck",
            "Paul McCartney/My playlist W/luck.m4a",
            car=shared,
            h="luck",
        )
        r = _run(vault, [2])  # delete only the playlist duplicate
        assert r.returncode == 0, r.stderr
        kept = vault / "Libraries" / "CAR_Library" / shared
        assert kept.is_file(), "the surviving row's car file was deleted"
        assert "KEPT" in r.stdout

    def test_the_surviving_row_is_not_left_a_phantom(self, vault):
        shared = "A/Al/x.m4a"
        _add(vault, 1, "A", "X", "A/Al/x.m4a", car=shared)
        _add(vault, 2, "A", "X dup", "A/Playlist/x.m4a", car=shared)
        _run(vault, [2])
        conn = sqlite3.connect(vault / "musaeus.db")
        p = conn.execute("SELECT car_export_path FROM archive WHERE id=1").fetchone()[0]
        conn.close()
        assert Path(p).is_file(), "row 1 now points at a file that is gone"

    def test_the_doomed_rows_own_unshared_files_still_go(self, vault):
        """The guard must not become an excuse to delete nothing."""
        _add(vault, 1, "A", "X", "A/Al/keep.m4a", car="A/Al/keep.m4a")
        _add(vault, 2, "B", "Y", "B/Bl/gone.m4a", car="B/Bl/gone.m4a")
        _run(vault, [2])
        libs = vault / "Libraries"
        assert not (libs / "CAR_Library" / "B" / "Bl" / "gone.m4a").exists()
        assert not (libs / "ALAC-Archival" / "B" / "Bl" / "gone.m4a").exists()
        assert (libs / "CAR_Library" / "A" / "Al" / "keep.m4a").is_file()


def _add_row_only(vault, rid, artist, title, file_path, h):
    """A row whose files are already gone: deleted by hand, outside MUSAEUS."""
    conn = sqlite3.connect(vault / "musaeus.db")
    conn.execute(
        "INSERT INTO archive (id, artist, title, status, audio_hash, file_path) "
        "VALUES (?,?,?,'DUPE_REVIEW',?,?)",
        (rid, artist, title, h, str(file_path)),
    )
    conn.commit()
    conn.close()


def _denied(vault, h):
    lc = sqlite3.connect(vault / "_db_backups" / "hash_index.db")
    n = lc.execute("SELECT COUNT(*) FROM denied_hashes WHERE audio_hash=?", (h,)).fetchone()[0]
    lc.close()
    return n == 1


class TestItDoesNotDenyASurvivingRowsAudio:
    """The 2026-09-23 defect, stated as a test.

    An exact duplicate shares its audio fingerprint with the copy that was
    kept. Denying the duplicate's fingerprint denies the kept track too: it is
    refused on the next rebuild. The file guard above stops a deletion taking
    a surviving row's FILE; this stops it taking a surviving row's AUDIO. Found
    while clearing a hand-deleted review queue: 252 of its 1,136 rows shared
    audio with tracks still in the library.
    """

    def test_audio_a_surviving_row_carries_is_not_denied(self, vault):
        h = _add(vault, 1, "ABC", "Poison Arrow", "ABC/Lexicon/x.m4a", h="shared")
        _add_row_only(vault, 2, "ABC", "Poison Arrow", vault / "REVIEW/gone.m4a", h=h)
        r = _run(vault, [2])
        assert r.returncode == 0, r.stderr
        conn = sqlite3.connect(vault / "musaeus.db")
        assert conn.execute("SELECT COUNT(*) FROM archive WHERE id=2").fetchone()[0] == 0
        conn.close()
        assert not _denied(vault, h), "the kept track's audio was denied"
        assert "NOT DENIED" in r.stdout

    def test_audio_only_doomed_rows_carry_is_still_denied(self, vault):
        """The guard must not become an excuse to deny nothing."""
        _add_row_only(vault, 1, "A", "X", vault / "REVIEW/a.m4a", h="solo")
        _add_row_only(vault, 2, "A", "X", vault / "REVIEW/b.m4a", h="solo")
        _run(vault, [1, 2])
        assert _denied(vault, "solo"), "every copy was deleted, so the audio must be denied"


class TestARowWithNoFileIsStillRecorded:
    """Events were written per deleted FILE. A row whose files were already
    gone left no event at all -- and once its audio is (rightly) not denied,
    no ledger entry either. It would vanish from every record."""

    def test_the_removal_leaves_an_event(self, vault):
        gone = vault / "REVIEW" / "gone.m4a"
        _add_row_only(vault, 1, "A", "X", gone, h="h1")
        _run(vault, [1])
        conn = sqlite3.connect(vault / "musaeus.db")
        n = conn.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='DELETED_BY_REVIEW' AND file_path=?",
            (str(gone),),
        ).fetchone()[0]
        conn.close()
        assert n == 1, "a row was removed from the catalogue with nothing recorded"


class TestItTidiesUpAfterItself:
    """224 removals on 2026-09-23 left ~3,600 empty folders across the tiers."""

    def test_the_folders_a_deletion_empties_go_and_the_tier_roots_stay(self, vault):
        _add(vault, 1, "Blur", "Song 2", "Rock/Blur/Parklife/x.m4a", car="Blur/Parklife/x.m4a")
        r = _run(vault, [1])
        assert r.returncode == 0, r.stderr
        libs = vault / "Libraries"
        for tier, gone in (
            ("ALAC_Library", "Rock"),
            ("ALAC-Archival", "Rock"),
            ("CAR_Library", "Blur"),
        ):
            assert not (libs / tier / gone).exists(), f"{tier}/{gone} left behind empty"
            assert (libs / tier).is_dir(), f"the {tier} root itself must stay"

    def test_a_folder_still_holding_anything_stays(self, vault):
        _add(vault, 1, "Blur", "Song 2", "Rock/Blur/Parklife/x.m4a")
        _add(vault, 2, "Blur", "Girls & Boys", "Rock/Blur/Parklife/y.m4a")
        art = vault / "Libraries" / "ALAC-Archival" / "Rock" / "Blur" / "Parklife" / "cover.jpg"
        art.write_bytes(b"jpg")
        _run(vault, [1])
        assert (
            vault / "Libraries" / "ALAC_Library" / "Rock" / "Blur" / "Parklife" / "y.m4a"
        ).exists()
        assert art.exists(), "a file the catalogue does not know keeps its folder"

    def test_the_car_copy_is_found_from_the_catalogue_not_a_mirrored_guess(self, vault):
        _add(vault, 1, "Blur", "Song 2", "Rock/Blur/Parklife/x.m4a")  # no car_export_path
        stray = vault / "Libraries" / "CAR_Library" / "Rock" / "Blur" / "Parklife" / "x.m4a"
        stray.parent.mkdir(parents=True)
        stray.write_bytes(b"\0")
        _run(vault, [1])
        assert stray.exists(), "the car tier has no genre level; a mirrored path is never its copy"


class TestTheLosslessEditionCopy:
    """Grey, 2026-09-27: deleting a track removes its -18 LUFS edition copy
    at once ("delete all copies"), not at the next edition build. Since
    2026-09-25 the row points at the MASTER in ALAC-Archival, and the copy
    in ALAC_Library is known only to the edition ledger, by audio hash."""

    REL = "Rock/Blur/Parklife/Blur - Song 2.m4a"

    def _track(self, vault, rid) -> str:
        libs = vault / "Libraries"
        master = libs / "ALAC-Archival" / self.REL
        h = _tone(master, "b")
        conn = sqlite3.connect(vault / "musaeus.db")
        conn.execute(
            "INSERT INTO archive (id, artist, title, status, audio_hash, file_path) "
            "VALUES (?, 'Blur', 'Song 2', 'CATALOGUED', ?, ?)",
            (rid, h, str(master) if rid == 1 else str(master) + f".{rid}"),
        )
        conn.commit()
        conn.close()
        return h

    def _copy(self, vault, h):
        from musaeus.edition_ledger import Copy, open_ledger, record

        copy = _marked(vault / "Libraries" / "ALAC_Library" / self.REL, "lossless", h)
        conn = open_ledger(vault / "_db_backups" / "editions.db")
        record(conn, Copy("lossless", h, "m", 1, str(copy), "now", -18.0, "linear"))
        conn.close()
        return copy

    def _recorded(self, vault) -> int:
        conn = sqlite3.connect(vault / "_db_backups" / "editions.db")
        n = conn.execute("SELECT COUNT(*) FROM edition_copies").fetchone()[0]
        conn.close()
        return n

    def test_the_edition_copy_goes_with_the_master(self, vault):
        h = self._track(vault, 1)
        copy = self._copy(vault, h)
        r = _run(vault, [1])
        assert r.returncode == 0, r.stderr
        assert not (vault / "Libraries" / "ALAC-Archival" / self.REL).exists()
        assert not copy.exists(), "the -18 LUFS copy outlived its deleted master"
        assert self._recorded(vault) == 0

    def test_a_dry_run_leaves_the_copy(self, vault):
        h = self._track(vault, 1)
        copy = self._copy(vault, h)
        _run(vault, [1], execute=False)
        assert copy.exists() and self._recorded(vault) == 1

    def test_the_copy_stays_while_a_surviving_track_has_the_same_audio(self, vault):
        h = self._track(vault, 1)
        self._track(vault, 2)  # the same recording, kept
        copy = self._copy(vault, h)
        _run(vault, [1])
        assert copy.exists() and self._recorded(vault) == 1


def test_every_editions_copy_goes_with_the_master(vault):
    # Grey: "delete all copies" -- the car and iPhone copies too (2026-09-28).
    from musaeus.edition_ledger import Copy, open_ledger, record

    rel = "Rock/Blur/Parklife/Blur - Song 2.m4a"
    libs = vault / "Libraries"
    master = libs / "ALAC-Archival" / rel
    hb = _tone(master, "b")
    conn = sqlite3.connect(vault / "musaeus.db")
    conn.execute(
        "INSERT INTO archive (id, artist, title, status, audio_hash, file_path) "
        "VALUES (1, 'Blur', 'Song 2', 'CATALOGUED', ?, ?)",
        (hb, str(master)),
    )
    conn.commit()
    conn.close()
    led = open_ledger(vault / "_db_backups" / "editions.db")
    made = []
    for edition, tier in (("car", "CAR_Library"), ("iphone", "iPHONE_Library")):
        p = _marked(libs / tier / "Blur" / "Parklife" / "Blur - Song 2.m4a", edition, hb)
        record(led, Copy(edition, hb, str(master), 1, str(p), "now", -14.0, "linear"))
        made.append(p)
    led.close()
    r = _run(vault, [1])
    assert r.returncode == 0, r.stderr
    assert not any(p.exists() for p in made), "a car or iPhone copy outlived its master"
    led = sqlite3.connect(vault / "_db_backups" / "editions.db")
    assert led.execute("SELECT COUNT(*) FROM edition_copies").fetchone()[0] == 0
    led.close()


def test_the_files_health_issues_go_with_its_row(vault):
    """validation_issues is keyed by file_path: a row left behind describes a
    file that no longer exists, which by 2026-12-08 was 78,093 rows."""
    rel = "Rock/Blur/Parklife/Blur - Song 2.m4a"
    master = vault / "Libraries" / "ALAC-Archival" / rel
    hb = _tone(master, "b")
    conn = sqlite3.connect(vault / "musaeus.db")
    conn.execute(
        "INSERT INTO archive (id, artist, title, status, audio_hash, file_path) "
        "VALUES (1, 'Blur', 'Song 2', 'CATALOGUED', ?, ?)",
        (hb, str(master)),
    )
    conn.execute(
        "INSERT INTO validation_issues (file_path, issue, severity) VALUES (?,?,?)",
        (str(master), "MISSING_ALBUM", "warning"),
    )
    conn.commit()
    conn.close()

    r = _run(vault, [1])

    assert r.returncode == 0, r.stderr
    conn = sqlite3.connect(vault / "musaeus.db")
    left = conn.execute("SELECT COUNT(*) FROM validation_issues").fetchone()[0]
    conn.close()
    assert left == 0, f"{left} issue row(s) outlived their archive row"


def _marked(path: Path, edition: str, h: str) -> Path:
    """A real (tiny) m4a carrying the edition marker of master *h*."""
    from mutagen.mp4 import MP4, MP4FreeForm

    from musaeus.edition_bake import MARKER_KEY
    from musaeus.edition_build import KINDS, marker_for

    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
         "-i", "anullsrc=r=44100:cl=stereo", "-t", "0.2", "-c:a", "aac", str(path)],
        check=True, stdin=subprocess.DEVNULL,
    )  # fmt: skip
    f = MP4(path)
    if f.tags is None:
        f.add_tags()
    f.tags[MARKER_KEY] = [MP4FreeForm(marker_for(h, KINDS[edition]).encode())]
    f.save()
    return path


def test_a_file_at_a_copys_place_that_is_not_the_copy_is_left(vault):
    # Second review of #49: the tool deleted whatever sat at the recorded
    # path. The build never deletes a file whose marker is not the copy's.
    from musaeus.edition_ledger import Copy, open_ledger, record

    rel = "Rock/Blur/Parklife/Blur - Song 2.m4a"
    libs = vault / "Libraries"
    master = libs / "ALAC-Archival" / rel
    hb = _tone(master, "b")
    conn = sqlite3.connect(vault / "musaeus.db")
    conn.execute(
        "INSERT INTO archive (id, artist, title, status, audio_hash, file_path) "
        "VALUES (1, 'Blur', 'Song 2', 'CATALOGUED', ?, ?)",
        (hb, str(master)),
    )
    conn.commit()
    conn.close()
    stranger = _marked(
        libs / "CAR_Library" / "Blur" / "Parklife" / "Blur - Song 2.m4a", "car", "hx"
    )
    led = open_ledger(vault / "_db_backups" / "editions.db")
    record(led, Copy("car", hb, str(master), 1, str(stranger), "now", -14.0, "linear"))
    led.close()
    r = _run(vault, [1])
    assert r.returncode == 0, r.stderr
    assert stranger.exists(), "another master's copy was deleted"
    led = sqlite3.connect(vault / "_db_backups" / "editions.db")
    assert led.execute("SELECT COUNT(*) FROM edition_copies").fetchone()[0] == 0, (
        "stale record kept"
    )
    led.close()


def test_deleting_the_last_iphone_copy_keeps_the_iphone_folder(vault):
    # Cloud review of #53 (extra list): the empty-folder sweep stopped at the
    # tiers it knew, and iPHONE_Library was not one -- the edition's own
    # folder went with its last copy.
    from musaeus.edition_ledger import Copy, open_ledger, record

    rel = "Rock/Blur/Parklife/Blur - Song 2.m4a"
    libs = vault / "Libraries"
    master = libs / "ALAC-Archival" / rel
    hb = _tone(master, "b")
    conn = sqlite3.connect(vault / "musaeus.db")
    conn.execute(
        "INSERT INTO archive (id, artist, title, status, audio_hash, file_path) "
        "VALUES (1, 'Blur', 'Song 2', 'CATALOGUED', ?, ?)",
        (hb, str(master)),
    )
    conn.commit()
    conn.close()
    copy = _marked(
        libs / "iPHONE_Library" / "Blur" / "Parklife" / "Blur - Song 2.m4a", "iphone", hb
    )
    led = open_ledger(vault / "_db_backups" / "editions.db")
    record(led, Copy("iphone", hb, str(master), 1, str(copy), "now", -14.0, "linear"))
    led.close()
    r = _run(vault, [1])
    assert r.returncode == 0, r.stderr
    assert not copy.exists()
    assert (libs / "iPHONE_Library").is_dir(), "the iPhone edition's folder was removed"


class TestTheBitRotBaselineGoesWithTheMaster:
    """Seven songs deleted on 2026-10-07 stayed in the bit-rot baseline, so the monthly
    check would have listed them as "missing from disk" every month."""

    def _baseline(self, vault, rows):
        conn = sqlite3.connect(vault / "musaeus.db")
        conn.execute(
            "CREATE TABLE archive_tier_hashes (path TEXT PRIMARY KEY, sha256 TEXT, audio_hash TEXT)"
        )
        conn.executemany("INSERT INTO archive_tier_hashes VALUES (?,?,?)", rows)
        conn.commit()
        conn.close()

    def _left(self, vault):
        conn = sqlite3.connect(vault / "musaeus.db")
        return sorted(r[0] for r in conn.execute("SELECT path FROM archive_tier_hashes"))

    def test_by_path_and_by_audio_after_a_move(self, vault):
        h1 = _add(vault, 1, "Blur", "Song 2", "Blur/Parklife/x.m4a")
        h2 = _add(vault, 2, "Blur", "Tender", "Blur/13/y.m4a")
        here = str(vault / "Libraries" / "ALAC_Library" / "Blur/Parklife/x.m4a")
        self._baseline(
            vault,
            [(here, "s1", h1), ("/old/place/y.m4a", "s2", h2), ("/keep/z.m4a", "s3", "h9")],
        )
        assert _run(vault, [1, 2]).returncode == 0
        assert self._left(vault) == ["/keep/z.m4a"]

    def test_never_the_baseline_of_audio_a_survivor_carries(self, vault):
        _add(vault, 1, "Blur", "Song 2", "Blur/Parklife/x.m4a", h="same")
        same = _add(vault, 2, "Blur", "Song 2", "Blur/Best Of/x.m4a", h="same")
        survivor = str(vault / "Libraries" / "ALAC_Library" / "Blur/Best Of/x.m4a")
        self._baseline(vault, [(survivor, "s2", same)])
        assert _run(vault, [1]).returncode == 0
        assert self._left(vault) == [survivor]


def _row(vault, rid) -> bool:
    conn = sqlite3.connect(vault / "musaeus.db")
    n = conn.execute("SELECT COUNT(*) FROM archive WHERE id=?", (rid,)).fetchone()[0]
    conn.close()
    return n == 1


class TestItConfirmsWhatItDeletes:
    """Codex audit, 2026-10-16. A row's paths say only where it last saw its
    files; another recording can be there now. The tool deleted whatever
    was at the path (F2), and an edition copy it had just reported LEFT
    went anyway when the row also named it (F8)."""

    REL = "Blur/Parklife/x.m4a"

    def test_another_recording_at_the_masters_place_refuses_the_row(self, vault):
        h = _add(vault, 1, "Blur", "Song 2", self.REL)
        libs = vault / "Libraries"
        master = libs / "ALAC-Archival" / self.REL
        _tone(master, "another song")  # a different recording now sits there
        r = _run(vault, [1])
        assert master.is_file(), "a different recording was deleted"
        assert (libs / "ALAC_Library" / self.REL).is_file(), "a refused row lost a copy"
        assert _row(vault, 1), "a refused row was removed from the catalogue"
        assert not _denied(vault, h), "a refused row's audio was denied"
        assert r.returncode == 1, r.stdout
        assert "REFUSED" in r.stdout

    def test_a_refused_row_does_not_stop_the_others(self, vault):
        _add(vault, 1, "Blur", "Song 2", self.REL)
        _tone(vault / "Libraries" / "ALAC-Archival" / self.REL, "another song")
        _add(vault, 2, "Blur", "Tender", "Blur/13/y.m4a")
        r = _run(vault, [1, 2])
        assert _row(vault, 1), "the refused row was removed"
        assert not (vault / "Libraries" / "ALAC-Archival" / "Blur/13/y.m4a").exists()
        assert not _row(vault, 2), "a refusal stopped the other rows"
        assert r.returncode == 1

    def test_an_old_car_path_holding_another_masters_copy_is_left(self, vault):
        # F8: the row names this file AND the edition ledger lists it. The
        # marker check said LEFT; the row's own path list then deleted it.
        from musaeus.edition_ledger import Copy, open_ledger, record

        car = vault / "Libraries" / "CAR_Library" / self.REL
        h = _add(vault, 1, "Blur", "Song 2", self.REL, car=self.REL)
        _marked(car, "car", "hx")  # now another master's copy
        led = open_ledger(vault / "_db_backups" / "editions.db")
        record(led, Copy("car", h, "m", 1, str(car), "now", -14.0, "linear"))
        led.close()
        r = _run(vault, [1])
        assert r.returncode == 0, r.stdout
        assert "LEFT" in r.stdout
        assert car.is_file(), "another master's car copy was deleted"
        assert not (vault / "Libraries" / "ALAC-Archival" / self.REL).exists()

    # Review of #197.

    def test_a_refused_row_keeps_its_audio_when_a_sibling_shares_it(self, vault):
        # Finding 1: both in one batch, same audio; the first cannot be
        # confirmed. Deleting the second denied that audio, took the shared
        # lossless copy and the first row's bit-rot baseline.
        same = _add(vault, 1, "Blur", "Song 2", self.REL, h="same")
        _add(vault, 2, "Blur", "Song 2", "Blur/Best Of/x.m4a", h="same")
        _tone(vault / "Libraries" / "ALAC-Archival" / self.REL, "another song")
        conn = sqlite3.connect(vault / "musaeus.db")
        conn.execute(
            "CREATE TABLE archive_tier_hashes (path TEXT PRIMARY KEY, sha256 TEXT, audio_hash TEXT)"
        )
        one = str(vault / "Libraries" / "ALAC_Library" / self.REL)
        conn.execute("INSERT INTO archive_tier_hashes VALUES (?, 's', ?)", (one, same))
        conn.commit()
        conn.close()
        r = _run(vault, [1, 2])
        assert not _denied(vault, same), "a refused row's audio was denied by its sibling"
        conn = sqlite3.connect(vault / "musaeus.db")
        left = [x[0] for x in conn.execute("SELECT path FROM archive_tier_hashes")]
        conn.close()
        assert left == [one], "the refused row's bit-rot baseline went"
        assert _row(vault, 1) and not _row(vault, 2)
        assert "NOT DENIED" in r.stdout and r.returncode == 1

    def test_a_copy_reported_kept_is_not_deleted_by_the_rows_own_car_path(self, vault):
        # Finding 2: the copy is the survivor's too (same audio). Reported
        # KEPT, then deleted because the doomed row's car_export_path named it.
        from musaeus.edition_ledger import Copy, open_ledger, record

        car = vault / "Libraries" / "CAR_Library" / self.REL
        h = _add(vault, 1, "Blur", "Song 2", self.REL, h="same")
        _add(vault, 2, "Blur", "Song 2", "Blur/Best Of/x.m4a", car=self.REL, h="same")
        led = open_ledger(vault / "_db_backups" / "editions.db")
        record(led, Copy("car", h, "m", 1, str(car), "now", -14.0, "linear"))
        led.close()
        r = _run(vault, [2])
        assert car.is_file(), "a copy reported KEPT was deleted"
        assert "KEPT" in r.stdout and r.returncode == 0

    def test_a_file_a_survivor_names_is_not_checked_or_refused(self, vault):
        # Finding 3: an old-layout row whose mirrored master is now another
        # row's master. That file is kept whatever it holds, so it is not a
        # reason to refuse the row.
        libs = vault / "Libraries"
        master = libs / "ALAC-Archival" / self.REL
        _tone(master, "one")
        conn = sqlite3.connect(vault / "musaeus.db")
        conn.execute(
            "INSERT INTO archive (id, artist, title, status, audio_hash, file_path) "
            "VALUES (1, 'Blur', 'Song 2', 'CATALOGUED', 'h-one', ?)",
            (str(master),),
        )
        h2 = _tone(vault / "elsewhere.m4a", "two")
        copy = _marked(libs / "ALAC_Library" / self.REL, "lossless", h2)
        conn.execute(
            "INSERT INTO archive (id, artist, title, status, audio_hash, file_path) "
            "VALUES (2, 'Blur', 'Song 2 (old)', 'CATALOGUED', ?, ?)",
            (h2, str(copy)),
        )
        conn.commit()
        conn.close()
        r = _run(vault, [2])
        assert r.returncode == 0 and "REFUSED" not in r.stdout, r.stdout
        assert master.is_file() and not copy.exists() and not _row(vault, 2)

    def test_force_id_deletes_an_unconfirmed_master_and_says_what_was_there(self, vault):
        # Finding 4: a damaged master could otherwise never go with this tool.
        _add(vault, 1, "Blur", "Song 2", self.REL)
        master = vault / "Libraries" / "ALAC-Archival" / self.REL
        master.write_bytes(b"not audio any more")
        r = _run(vault, [1])
        assert master.is_file() and "could not be read" in r.stdout
        r = _run(vault, [1], extra=("--force-id", "1"))
        assert r.returncode == 0, r.stdout
        assert not master.exists() and "FORCED" in r.stdout and not _row(vault, 1)

    def test_an_id_listed_twice_is_deleted_once(self, vault):
        _add(vault, 1, "Blur", "Song 2", self.REL)
        r = _run(vault, [1, 1])
        assert r.returncode == 0, r.stderr
        conn = sqlite3.connect(vault / "musaeus.db")
        n = conn.execute(
            "SELECT COUNT(*) FROM events WHERE event_type = 'DELETED_BY_REVIEW'"
        ).fetchone()[0]
        conn.close()
        assert n == 2, "the master and its lossless copy, once each"
        assert "1 row(s)" in r.stdout

    def test_a_refusal_is_recorded(self, vault):
        _add(vault, 1, "Blur", "Song 2", self.REL)
        _tone(vault / "Libraries" / "ALAC-Archival" / self.REL, "another song")
        _run(vault, [1])
        conn = sqlite3.connect(vault / "musaeus.db")
        n = conn.execute(
            "SELECT COUNT(*) FROM events WHERE event_type = 'DELETE_REFUSED'"
        ).fetchone()[0]
        conn.close()
        assert n == 1

    @pytest.mark.skipif(not shutil.which("fpcalc"), reason="needs fpcalc")
    def test_a_re_encoded_master_is_confirmed_by_its_fingerprint(self, vault):
        # A TRANSCODED master keeps its SOURCE's audio hash, so its own audio
        # never matches the row's. Refusing it would leave every lossy
        # master undeletable.
        from musaeus.stages.acousticid import _fpcalc

        master = vault / "Libraries" / "ALAC-Archival" / self.REL
        _tone(master, "lossy", seconds=8, noise=True)
        self._transcoded(vault, master, _fpcalc(str(master))[1])
        r = _run(vault, [1])
        assert r.returncode == 0, r.stdout
        assert not master.exists()
        assert _denied(vault, "the source's hash")

    @pytest.mark.skipif(not shutil.which("fpcalc"), reason="needs fpcalc")
    def test_a_re_encoded_master_of_another_recording_is_refused(self, vault):
        from musaeus.stages.acousticid import _fpcalc

        master = vault / "Libraries" / "ALAC-Archival" / self.REL
        _tone(master, "lossy", seconds=8, noise=True)
        stored = _fpcalc(str(master))[1]
        _tone(master, "another song", seconds=8, noise=True)
        assert _fpcalc(str(master))[1] != stored  # the test's own premise
        self._transcoded(vault, master, stored)
        r = _run(vault, [1])
        assert master.is_file(), "a different recording was deleted"
        assert _row(vault, 1)
        assert r.returncode == 1 and "REFUSED" in r.stdout

    def _transcoded(self, vault, master, chromaprint):
        conn = sqlite3.connect(vault / "musaeus.db")
        conn.execute(
            "INSERT INTO archive (id, artist, title, status, audio_hash, file_path, "
            "canon_action, chromaprint) VALUES (1, 'Blur', 'Song 2', 'CATALOGUED', "
            "'the source''s hash', ?, 'TRANSCODED', ?)",
            (str(master), chromaprint),
        )
        conn.commit()
        conn.close()
