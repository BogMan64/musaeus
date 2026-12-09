"""
A playlist entry must never be an absolute path.

PlaylistStage's own docstring says its output works "regardless of where the
USB drive mounts". Until 2026-09-17 a source it could not make relative was
emitted as an absolute path instead of being dropped, which is the silent-
no-op family again: the line looks identical to a working one, every player
accepts the file, and it fails only in the car.

It bites hardest on an edition index. `write_car_index.py` points this stage
at `CAR_Library/Playlists`, and a catalogued row with no `car_export_path`
falls back to its `ALAC_Library` path -- outside that tree. Measured against
the live vault on 2026-09-17: **406 rows** would have shipped to the car USB
as absolute `/mnt/<drive>/...` lines.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from musaeus.db import open_db
from musaeus.stages.playlist import PlaylistStage, _extinf_line

from .disposable_vault import make_disposable_vault


def _add(conn, *, file_path, artist, title, genre, year):
    conn.execute(
        "INSERT INTO archive (file_path, filename, artist, title, genre, year, status) "
        "VALUES (?,?,?,?,?,?,'CATALOGUED')",
        (str(file_path), Path(file_path).name, artist, title, genre, year),
    )


@pytest.fixture
def vault_with_one_inside_and_one_outside(tmp_path):
    """One track inside the edition, one outside it. Only the first is placeable."""
    dv = make_disposable_vault(tmp_path)
    edition = dv.root / "Libraries" / "CAR_Library"
    inside = edition / "The Beatles" / "Revolver" / "Taxman.m4a"
    inside.parent.mkdir(parents=True, exist_ok=True)
    inside.write_bytes(b"not really audio")

    outside = tmp_path / "somewhere_else" / "Elsewhere.m4a"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_bytes(b"not really audio")

    cfg = dataclasses.replace(dv.cfg, playlists=edition / "Playlists")
    conn = open_db(cfg.db_path)
    _add(conn, file_path=inside, artist="The Beatles", title="Taxman", genre="Rock", year="1966")
    _add(
        conn, file_path=outside, artist="Someone Else", title="Elsewhere", genre="Rock", year="1966"
    )
    conn.commit()
    yield dv, cfg, conn, edition
    conn.close()


def _entries(playlist: Path) -> list[str]:
    return [
        ln.strip()
        for ln in playlist.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.startswith("#")
    ]


class TestNoEntryIsEverAbsolute:
    def test_outside_source_is_dropped_not_written_absolute(
        self, vault_with_one_inside_and_one_outside
    ):
        dv, cfg, conn, edition = vault_with_one_inside_and_one_outside
        from musaeus.context import RunContext

        ctx = RunContext.new(cfg, conn)
        PlaylistStage().run(ctx)
        ctx.finish()

        written = sorted((edition / "Playlists").glob("*.m3u8"))
        assert written, "no playlists were written at all"
        for pl in written:
            for entry in _entries(pl):
                assert not Path(entry).is_absolute(), f"{pl.name} wrote an absolute path: {entry}"

    def test_the_placeable_track_still_gets_in(self, vault_with_one_inside_and_one_outside):
        """The drop must be surgical -- refusing the outside source must not
        cost the inside one, or the guard has traded one silent failure for
        another."""
        dv, cfg, conn, edition = vault_with_one_inside_and_one_outside
        from musaeus.context import RunContext

        ctx = RunContext.new(cfg, conn)
        PlaylistStage().run(ctx)
        ctx.finish()

        rock = edition / "Playlists" / "Rock.m3u8"
        assert rock.is_file()
        entries = _entries(rock)
        assert entries == ["../The Beatles/Revolver/Taxman.m4a"], entries

    def test_every_entry_resolves_to_a_real_file(self, vault_with_one_inside_and_one_outside):
        """Relative is not the same as correct. `..` from the playlist folder
        has to land on the edition root in the vault AND on the USB, which is
        only true while the index sits one level below it."""
        dv, cfg, conn, edition = vault_with_one_inside_and_one_outside
        from musaeus.context import RunContext

        ctx = RunContext.new(cfg, conn)
        PlaylistStage().run(ctx)
        ctx.finish()

        for pl in sorted((edition / "Playlists").glob("*.m3u8")):
            for entry in _entries(pl):
                assert (pl.parent / entry).resolve().is_file(), f"{pl.name}: {entry}"

    def test_the_skip_is_reported_and_counted_once(self, vault_with_one_inside_and_one_outside):
        """A silent drop is the failure this guard exists to prevent. The count
        must also be per FILE, not per pass -- each source is offered to the
        path builder once per genre list, once per era list and once for All."""
        dv, cfg, conn, edition = vault_with_one_inside_and_one_outside
        from musaeus.context import RunContext

        ctx = RunContext.new(cfg, conn)
        result = PlaylistStage().run(ctx)
        ctx.finish()

        skipped = [n for n in result.notes if "skipped (path outside" in n]
        assert skipped, f"the skip was not reported: {result.notes}"
        assert ": 1" in skipped[0], skipped[0]


def test_a_car_playlist_points_at_the_car_copy_from_the_edition_record(tmp_path):
    # 2026-09-28: car copies are recorded in the edition ledger by the
    # master's audio hash, not in archive.car_export_path. A car playlist
    # (written inside CAR_Library) must find them there -- the row's own
    # path is the master, outside the car tree, and would be dropped.
    from musaeus.context import RunContext
    from musaeus.edition_ledger import Copy, ledger_path, open_ledger, record

    dv = make_disposable_vault(tmp_path)
    edition = dv.cfg.car_library
    copy = edition / "The Beatles" / "Revolver" / "Taxman.m4a"
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_bytes(b"not really audio")
    master = dv.cfg.alac_archive / "Rock" / "The Beatles" / "Revolver" / "The Beatles - Taxman.m4a"
    master.parent.mkdir(parents=True, exist_ok=True)
    master.write_bytes(b"not really audio")
    cfg = dataclasses.replace(dv.cfg, playlists=edition / "Playlists")
    conn = open_db(cfg.db_path)
    conn.execute(
        "INSERT INTO archive (file_path, filename, artist, title, genre, year, status, audio_hash) "
        "VALUES (?,?,?,?,?,?,'CATALOGUED','h1')",
        (str(master), master.name, "The Beatles", "Taxman", "Rock", "1966"),
    )
    conn.commit()
    led = open_ledger(ledger_path(cfg))
    record(led, Copy("car", "h1", str(master), 1, str(copy), "now", -14.0, "linear"))
    led.close()
    ctx = RunContext.new(cfg, conn)
    PlaylistStage().run(ctx)
    ctx.finish()
    conn.close()
    assert _entries(edition / "Playlists" / "Rock.m3u8") == ["../The Beatles/Revolver/Taxman.m4a"]


class TestAPlaylistAlreadyRight:
    """2026-10-19 (#213): a playlist already right is left as it was."""

    @staticmethod
    def _second_run(cfg, conn):
        from musaeus.context import RunContext

        ctx = RunContext.new(cfg, conn)
        PlaylistStage().run(ctx)
        ctx.finish()
        ctx = RunContext.new(cfg, open_db(cfg.db_path))  # finish() closed the first
        stage = PlaylistStage()
        return ctx, stage, stage.run(ctx)

    def test_a_second_run_counts_nothing_as_changed(self, vault_with_one_inside_and_one_outside):
        dv, cfg, conn, edition = vault_with_one_inside_and_one_outside
        ctx, _, result = self._second_run(cfg, conn)
        ctx.finish()
        assert result.files_changed == 0, "nothing was rewritten, nothing changed"

    def test_a_second_run_still_checks_the_playlists(self, vault_with_one_inside_and_one_outside):
        # Codex review of #213: with every playlist already right nothing was
        # written, no event logged, and verify_effect had nothing to check --
        # "verified" while a playlist could be gone.
        dv, cfg, conn, edition = vault_with_one_inside_and_one_outside
        ctx, stage, result = self._second_run(cfg, conn)
        (edition / "Playlists" / "Rock.m3u8").unlink()
        stage._check_effect(ctx, result)  # the gate a pipeline run goes through
        ctx.finish()
        assert result.verified is False, result.verify_notes
        assert any("Rock.m3u8" in n for n in result.verify_notes), result.verify_notes


def test_a_newline_in_metadata_cannot_add_a_path_line(tmp_path):
    """S-02 (security pass): an M3U record ends at a newline. A title carrying
    one wrote a second line, which a player reads as a path -- past the
    relative-path guard above, which never sees it. CR is the same character
    to every player that reads a playlist, so both fields carry one here."""
    dv = make_disposable_vault(tmp_path)
    track = dv.cfg.libraries / "ALAC_Library" / "Artist" / "Album" / "Track.m4a"
    track.parent.mkdir(parents=True, exist_ok=True)
    track.write_bytes(b"not really audio")

    conn = open_db(dv.cfg.db_path)
    _add(
        conn,
        file_path=track,
        artist="Art\rPublic",
        title="Song\n../../etc/passwd",
        genre="Rock",
        year="1966",
    )
    conn.commit()

    from musaeus.context import RunContext

    ctx = RunContext.new(dv.cfg, conn)
    PlaylistStage().run(ctx)
    ctx.finish()

    playlist = dv.cfg.playlists / "Rock.m3u8"
    lines = playlist.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3, lines  # header, one EXTINF, one relative path
    assert lines[1].startswith("#EXTINF")
    assert "Art Public - Song ../../etc/passwd" in lines[1]
    assert _entries(playlist) == ["../ALAC_Library/Artist/Album/Track.m4a"]


def test_the_filename_fallback_also_emits_one_line():
    """The third site: a row with no tags builds its line from the file name.

    No playlist is written here on purpose. `Path(source).stem` is one path
    component, so a file name cannot smuggle a slashed path -- but it can
    still carry a line break, which is all it takes to end the record early.
    This pins the helper's contract on its own: whatever it is handed, one
    line comes back.
    """
    line = _extinf_line(None, None, "/music/Artist/Evil\npasswd.m4a")
    assert line == "#EXTINF:-1,Evil passwd"
