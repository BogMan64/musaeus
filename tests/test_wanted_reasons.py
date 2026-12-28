"""Per-reason wanted lists under MetaData/Wanted/.

Every wanted track has a reason (lossy source, undecodable, junk knock-off,
compressed in the Lossless build, multichannel). For each reason one
``<Reason>.csv`` holds the list, and a ``<Reason>.m3u8`` beside it lists
only the tracks whose vault file exists. A wanted track you own stays in
the vault and can be played; a track you never owned has no file and
lives in the CSV only. ``MUSAEUS_REASON_PLAYLISTS=no`` turns the files off.
"""

from __future__ import annotations

import csv
from pathlib import Path

from musaeus import choices
from musaeus.stages.canonicalize import want_track
from musaeus.wanted_list import reason_stem, wanted_dir, write_reason_entry


def _vault(tmp_path: Path):
    vault = tmp_path / "vault"
    meta = vault / "MetaData"
    track = vault / "Libraries" / "ALAC-Archival" / "Artist" / "Album" / "01 Song.m4a"
    track.parent.mkdir(parents=True)
    track.write_bytes(b"audio")
    return meta, meta / "TuneMyMusic.csv", track


def _csv_rows(path: Path) -> list[list[str]]:
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.reader(fh))


class TestReasonStem:
    def test_known_reasons_use_short_names(self):
        assert reason_stem("lossy source, kept as it is") == "Lossy_Source"
        assert reason_stem("sub-lossless source, transcoded to AAC") == "Sub_Lossless"
        assert (
            reason_stem("multichannel audio (no stereo interest -- see BPM skip)") == "Multichannel"
        )
        assert reason_stem("undecodable") == "Undecodable"
        assert (
            reason_stem("compressed to reach -18 LUFS in the Lossless edition")
            == "Compressed_Lossless"
        )

    def test_junk_reason_keeps_its_kind(self):
        assert reason_stem("junk: medley") == "Junk_Medley"
        assert reason_stem("junk: title_pattern: \\bkaraoke\\b") == "Junk_Title_Pattern"

    def test_unknown_reason_is_made_safe(self):
        assert reason_stem("some new: reason/here") == "Some_New_Reason_Here"
        assert reason_stem("") == "Wanted"


class TestWantedDir:
    def test_lives_beside_tunemymusic_csv(self, tmp_path):
        meta, csv_path, _ = _vault(tmp_path)
        assert wanted_dir(csv_path) == meta / "Wanted"


class TestWriteReasonEntry:
    def test_owned_track_gets_a_csv_and_a_playlist(self, tmp_path, monkeypatch):
        monkeypatch.delenv(choices.REASON_PLAYLISTS_KEY, raising=False)
        meta, csv_path, track = _vault(tmp_path)
        assert want_track(
            csv_path,
            {"title": "Song", "artist": "Artist", "album": "Album", "file_path": str(track)},
            "lossy source, kept as it is",
        )
        assert _csv_rows(meta / "Wanted" / "Lossy_Source.csv") == [
            ["Title", "Artist", "Album"],
            ["Song", "Artist", "Album"],
        ]
        playlist = (meta / "Wanted" / "Lossy_Source.m3u8").read_text(encoding="utf-8")
        assert playlist == (
            "#EXTM3U\n"
            "#EXTINF:-1,Artist - Song\n"
            "../../Libraries/ALAC-Archival/Artist/Album/01 Song.m4a\n"
        )
        # The master list still gets its row.
        assert _csv_rows(csv_path) == [["Title", "Artist", "Album"], ["Song", "Artist", "Album"]]

    def test_never_owned_track_is_csv_only(self, tmp_path, monkeypatch):
        monkeypatch.delenv(choices.REASON_PLAYLISTS_KEY, raising=False)
        meta, csv_path, _ = _vault(tmp_path)
        assert write_reason_entry(csv_path, "Original", "Real Artist", "", "junk: medley", "")
        assert _csv_rows(meta / "Wanted" / "Junk_Medley.csv") == [
            ["Title", "Artist", "Album"],
            ["Original", "Real Artist", ""],
        ]
        assert not (meta / "Wanted" / "Junk_Medley.m3u8").exists()

    def test_missing_vault_file_is_csv_only(self, tmp_path, monkeypatch):
        monkeypatch.delenv(choices.REASON_PLAYLISTS_KEY, raising=False)
        meta, csv_path, _ = _vault(tmp_path)
        gone = tmp_path / "vault" / "Libraries" / "ALAC-Archival" / "gone.m4a"
        assert write_reason_entry(csv_path, "Song", "Artist", "", "undecodable", str(gone))
        assert (meta / "Wanted" / "Undecodable.csv").exists()
        assert not (meta / "Wanted" / "Undecodable.m3u8").exists()

    def test_file_outside_the_vault_never_gets_an_absolute_line(self, tmp_path, monkeypatch):
        monkeypatch.delenv(choices.REASON_PLAYLISTS_KEY, raising=False)
        meta, csv_path, _ = _vault(tmp_path)
        outside = tmp_path / "elsewhere" / "loose.m4a"
        outside.parent.mkdir()
        outside.write_bytes(b"audio")
        assert write_reason_entry(
            csv_path, "Song", "Artist", "", "lossy source, kept as it is", str(outside)
        )
        assert (meta / "Wanted" / "Lossy_Source.csv").exists()
        assert not (meta / "Wanted" / "Lossy_Source.m3u8").exists()

    def test_a_second_entry_appends_to_both_files(self, tmp_path, monkeypatch):
        monkeypatch.delenv(choices.REASON_PLAYLISTS_KEY, raising=False)
        meta, csv_path, track = _vault(tmp_path)
        other = track.parent / "02 Song.m4a"
        other.write_bytes(b"audio")
        want_track(
            csv_path,
            {"title": "Song", "artist": "Artist", "file_path": str(track)},
            "lossy source, kept as it is",
        )
        want_track(
            csv_path,
            {"title": "Other", "artist": "Artist", "file_path": str(other)},
            "lossy source, kept as it is",
        )
        rows = _csv_rows(meta / "Wanted" / "Lossy_Source.csv")
        assert [r[0] for r in rows] == ["Title", "Song", "Other"]
        playlist = (meta / "Wanted" / "Lossy_Source.m3u8").read_text(encoding="utf-8")
        assert playlist.count("#EXTM3U") == 1
        assert playlist.count("#EXTINF:-1,Artist - ") == 2
        assert playlist.count("../../Libraries/ALAC-Archival/Artist/Album/") == 2

    def test_same_track_is_not_written_twice(self, tmp_path, monkeypatch):
        monkeypatch.delenv(choices.REASON_PLAYLISTS_KEY, raising=False)
        meta, csv_path, track = _vault(tmp_path)
        row = {"title": "Song", "artist": "Artist", "file_path": str(track)}
        assert want_track(csv_path, row, "lossy source, kept as it is")
        assert not want_track(csv_path, row, "lossy source, kept as it is")
        assert not write_reason_entry(
            csv_path, "Song", "Artist", "", "lossy source, kept as it is", str(track)
        )
        assert len(_csv_rows(meta / "Wanted" / "Lossy_Source.csv")) == 2
        playlist = (meta / "Wanted" / "Lossy_Source.m3u8").read_text(encoding="utf-8")
        assert playlist.count("01 Song.m4a") == 1

    def test_setup_choice_no_writes_no_reason_files(self, tmp_path, monkeypatch):
        monkeypatch.setenv(choices.REASON_PLAYLISTS_KEY, "no")
        meta, csv_path, track = _vault(tmp_path)
        assert want_track(
            csv_path,
            {"title": "Song", "artist": "Artist", "album": "Album", "file_path": str(track)},
            "lossy source, kept as it is",
        )
        assert _csv_rows(csv_path) == [["Title", "Artist", "Album"], ["Song", "Artist", "Album"]]
        assert not (meta / "Wanted").exists()

    def test_empty_reason_writes_nothing(self, tmp_path, monkeypatch):
        monkeypatch.delenv(choices.REASON_PLAYLISTS_KEY, raising=False)
        meta, csv_path, track = _vault(tmp_path)
        assert not write_reason_entry(csv_path, "Song", "Artist", "", "", str(track))
        assert not (meta / "Wanted").exists()


def test_choice_defaults_to_yes(monkeypatch):
    monkeypatch.delenv(choices.REASON_PLAYLISTS_KEY, raising=False)
    assert choices.reason_playlists()
    monkeypatch.setenv(choices.REASON_PLAYLISTS_KEY, "no")
    assert not choices.reason_playlists()
