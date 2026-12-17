"""File-changing previews name paths and leave files and catalogue untouched."""

from pathlib import Path

import pytest

from musaeus.config import MusicConfig
from musaeus.db import deny_hash, ensure_deny_list, open_db, open_hash_index, upsert_archive
from musaeus.planner import build_plan
from musaeus.stages.artist_consolidate import ArtistConsolidateStage
from musaeus.stages.corrupt import CorruptStage
from musaeus.stages.deny_list import DenyListStage
from musaeus.stages.genre_validate import GenreValidateStage
from musaeus.stages.organize import OrganizeStage
from musaeus.stages.tribute_quarantine import TributeQuarantineStage


@pytest.fixture
def vault(tmp_path: Path) -> tuple[MusicConfig, object]:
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
    for root in (cfg.inbox, cfg.staging, cfg.alac_library, cfg.meta_dir):
        root.mkdir(parents=True, exist_ok=True)
    conn = open_db(cfg.db_path)
    yield cfg, conn
    conn.close()


@pytest.fixture(autouse=True)
def _tribute_tags_still_match(monkeypatch):
    """The preview fixture files are not audio and carry no tags.

    Re-reading the tags is the run's own staleness check; it is tested in
    test_tribute_quarantine.py, so here the preview is told the row still
    matches, as a real tagged file would.
    """
    from musaeus.stages import tribute_quarantine

    monkeypatch.setattr(
        tribute_quarantine, "_classification_problem", lambda *a, **k: ("", "", None), raising=False
    )


def add_track(
    conn,
    path: Path,
    *,
    status="CATALOGUED",
    artist="Test Artist",
    title="Song",
    album="Album",
    audio_hash=None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"audio")
    upsert_archive(
        conn,
        {
            "file_path": str(path),
            "status": status,
            "artist": artist,
            "title": title,
            "album": album,
            "audio_hash": audio_hash,
        },
    )
    conn.commit()


def test_organize_lists_move_and_keeps_source(vault) -> None:
    cfg, conn = vault
    source = cfg.inbox / "flat.m4a"
    add_track(conn, source)

    stage = build_plan(cfg, [OrganizeStage]).stages[0]

    assert stage.candidates == 1
    assert stage.actions[0]["action"] == "move"
    assert stage.actions[0]["source"] == str(source)
    assert (
        Path(stage.actions[0]["destination"])
        .as_posix()
        .endswith("Unsorted/Test Artist/Album/Test Artist - Song.m4a")
    )
    assert source.exists()
    assert not Path(stage.actions[0]["destination"]).exists()
    assert conn.execute("SELECT file_path FROM archive").fetchone()[0] == str(source)


def test_organize_reserves_colliding_targets_in_plan(vault) -> None:
    cfg, conn = vault
    first = cfg.inbox / "one.m4a"
    second = cfg.inbox / "two.m4a"
    add_track(conn, first)
    add_track(conn, second)

    stage = build_plan(cfg, [OrganizeStage]).stages[0]

    assert stage.candidates == 2
    assert len({a["destination"] for a in stage.actions}) == 2
    assert any("Song (2).m4a" in a["destination"] for a in stage.actions)
    assert first.exists() and second.exists()


def test_artist_consolidate_lists_canon_rename(vault) -> None:
    cfg, conn = vault
    (cfg.meta_dir / "artist_canon.tsv").write_text("Old Name\tNew Name\n", encoding="utf-8")
    source = cfg.inbox / "song.m4a"
    add_track(conn, source, artist="Old Name")

    stage = build_plan(cfg, [ArtistConsolidateStage]).stages[0]

    assert stage.actions == (
        {
            "action": "artist rename",
            "source": "Old Name",
            "destination": "New Name",
            "reason": "1 catalogued track(s)",
        },
    )
    assert conn.execute("SELECT artist FROM archive").fetchone()[0] == "Old Name"


def test_tribute_preview_names_the_delete_and_reason(vault, monkeypatch) -> None:
    from musaeus.stages import _guards

    cfg, conn = vault
    source = cfg.inbox / "karaoke.m4a"
    # The stage keeps an unhashed match until Sentinel records an identity,
    # so the preview only plans a delete for a row that has one.
    add_track(conn, source, artist="Hit Tunes Karaoke", audio_hash="h")
    # The deep preview hashes each match; this fixture's bytes are not audio.
    monkeypatch.setattr(_guards, "audio_hash", lambda p, **kw: "h")

    stage = build_plan(cfg, [TributeQuarantineStage], deep=True).stages[0]

    assert stage.candidates == 1
    assert stage.actions[0]["action"] == "delete"
    assert stage.actions[0]["source"] == str(source)
    # A delete has no destination; an empty one must not render as an arrow
    # to nowhere in the preview.
    assert stage.actions[0]["destination"] == ""
    assert stage.actions[0]["reason"]
    # A preview never touches the file.
    assert source.exists()


def test_tribute_preview_without_deep_counts_but_names_no_delete(vault) -> None:
    """The identity check hashes every matched file, so only --deep runs it.

    The cheap preview must not call the matches deletions: one may hold a
    different recording by now (CodeRabbit, #368).
    """
    cfg, conn = vault
    source = cfg.inbox / "karaoke.m4a"
    add_track(conn, source, artist="Hit Tunes Karaoke", audio_hash="h")

    stage = build_plan(cfg, [TributeQuarantineStage]).stages[0]

    assert stage.candidates == 1
    assert stage.actions == ()
    assert "identity not checked" in stage.description


def test_tribute_deep_preview_keeps_a_replaced_recording_off_the_list(vault, monkeypatch):
    """A matched row whose path now holds another recording is kept by the
    run, so the deep preview must not name it as a deletion (CodeRabbit,
    #368)."""
    from musaeus.stages import _guards

    cfg, conn = vault
    source = cfg.inbox / "karaoke.m4a"
    add_track(conn, source, artist="Hit Tunes Karaoke", audio_hash="h")
    monkeypatch.setattr(_guards, "audio_hash", lambda p, **kw: "different")

    stage = build_plan(cfg, [TributeQuarantineStage], deep=True).stages[0]

    assert stage.actions == ()
    assert "no longer hold" in stage.description


def test_tribute_deep_preview_keeps_an_unproven_survivor_off_the_list(vault, monkeypatch):
    """The run keeps a match when another row records its audio but that
    row's file cannot be decoded. The deep preview must say the same
    (CodeRabbit, #368)."""
    from musaeus.stages import _guards

    cfg, conn = vault
    source = cfg.inbox / "karaoke.m4a"
    add_track(conn, source, artist="Hit Tunes Karaoke", audio_hash="h")
    monkeypatch.setattr(_guards, "audio_hash", lambda p, **kw: "h")
    monkeypatch.setattr(
        "musaeus.stages.tribute_quarantine.another_row_holds_it", lambda conn, row: None
    )

    stage = build_plan(cfg, [TributeQuarantineStage], deep=True).stages[0]

    assert stage.actions == ()
    assert "could not be decoded" in stage.description


def test_deny_preview_names_quarantine_and_reason(vault) -> None:
    cfg, conn = vault
    source = cfg.inbox / "returning.m4a"
    add_track(conn, source, status="HASHED", audio_hash="h" * 64)
    cfg.hash_index_path.parent.mkdir(parents=True, exist_ok=True)
    index = open_hash_index(cfg.hash_index_path)
    ensure_deny_list(index)
    deny_hash(index, "h" * 64, "removed by owner decision", str(source))
    index.commit()
    index.close()

    stage = build_plan(cfg, [DenyListStage]).stages[0]

    assert stage.candidates == 1
    assert stage.actions[0]["source"] == str(source)
    assert stage.actions[0]["destination"] == str(cfg.quarantine / "denied" / source.name)
    assert stage.actions[0]["reason"] == "removed by owner decision"
    assert source.exists()


def test_corrupt_preview_decodes_and_names_quarantine(vault, monkeypatch) -> None:
    cfg, conn = vault
    source = cfg.inbox / "broken.m4a"
    add_track(conn, source)
    monkeypatch.setattr("musaeus.stages.corrupt.check_file", lambda *a, **k: (True, "suspect"))
    monkeypatch.setattr(
        "musaeus.stages.corrupt.ffmpeg_decode_check",
        lambda *a, **k: (False, "bad audio"),
    )

    stage = build_plan(cfg, [CorruptStage], deep=True).stages[0]

    assert stage.candidates == 1
    assert stage.actions[0]["source"] == str(source)
    assert stage.actions[0]["destination"] == str(cfg.quarantine / "corrupted" / source.name)
    assert "bad audio" in stage.actions[0]["reason"]
    assert source.exists()
    assert conn.execute("SELECT status FROM archive").fetchone()[0] == "CATALOGUED"


def test_corrupt_decodes_only_in_a_deep_plan(vault, monkeypatch) -> None:
    """A plain plan took about 3 minutes on the live library while Corrupt decoded
    audio (Grey, 2026-10-23: only when asked, `musaeus plan --deep`)."""
    cfg, _ = vault
    decoded: list[str] = []
    monkeypatch.setattr(
        CorruptStage,
        "plan_actions",
        classmethod(lambda cls, conn, c: decoded.append("x") or ([], "")),
    )
    stage = build_plan(cfg, [CorruptStage]).stages[0]
    assert decoded == [] and stage.previewable and not stage.actions
    build_plan(cfg, [CorruptStage], deep=True)
    assert decoded == ["x"]


def test_organize_shows_a_move_onto_a_path_the_catalogue_owns_as_blocked(vault) -> None:
    """The real move hits the unique file_path and is undone (Codex review of #230)."""
    cfg, conn = vault
    source = cfg.inbox / "flat.m4a"
    add_track(conn, source)
    first = build_plan(cfg, [OrganizeStage]).stages[0].actions[0]["destination"]
    upsert_archive(conn, {"file_path": first, "status": "DELETED"})  # a stale row, no file
    conn.commit()

    stage = build_plan(cfg, [OrganizeStage]).stages[0]

    assert stage.actions[0]["action"] == "blocked"
    assert "blocked" in stage.description


def test_artist_consolidate_lists_album_spellings_too(vault) -> None:
    """The stage also unifies album spellings per artist (Codex review of #230)."""
    cfg, conn = vault
    add_track(
        conn, cfg.inbox / "a.m4a", artist="Miles Davis", album="Kind of Blue", title="So What"
    )
    add_track(
        conn, cfg.inbox / "b.m4a", artist="Miles Davis", album="Kind Of Blue", title="Blue in Green"
    )

    stage = build_plan(cfg, [ArtistConsolidateStage]).stages[0]

    assert any(a["action"] == "album spelling" for a in stage.actions), stage.actions
    assert "1 album spelling(s)" in stage.description


def test_tribute_preview_follows_the_known_artist_rule(vault, monkeypatch) -> None:
    """The stage leaves a library artist's compilation track alone (#231);
    the preview must say the same.

    The arrival carries a hash and decodes to it, so the only reason it is
    not listed is the known-artist rule. Without that rule the same tags are
    junk -- the control row proves it, and its delete action is the one the
    assertion expects (CodeRabbit, #368).
    """
    from musaeus.stages import _guards

    cfg, conn = vault
    # The deep preview hashes each match; this fixture's bytes are not audio.
    monkeypatch.setattr(
        _guards,
        "audio_hash",
        lambda p, **kw: {"street.m4a": "h", "other.m4a": "c"}.get(Path(p).name, "x"),
    )

    filed = cfg.alac_library / "Soul/Randy Crawford/Now We May Begin/One Day.m4a"
    add_track(conn, filed, artist="Randy Crawford")
    conn.execute(
        "UPDATE archive SET finalized_at='2026-01-01 00:00:00' WHERE file_path=?", (str(filed),)
    )
    conn.commit()
    add_track(conn, cfg.inbox / "street.m4a", artist="Randy Crawford", title="Street Life (Edit)",
              album="Relaxing Soul Classics", audio_hash="h")  # fmt: skip
    # Control: the same junk tags under an artist the library does not hold.
    control = cfg.inbox / "other.m4a"
    add_track(conn, control, artist="Some Other Band", title="Street Life (Edit)",
              album="Relaxing Soul Classics", audio_hash="c")  # fmt: skip

    stage = build_plan(cfg, [TributeQuarantineStage], deep=True).stages[0]

    assert [a["source"] for a in stage.actions] == [str(control)], stage.actions


def test_organize_a_move_into_a_path_an_earlier_move_frees_is_not_blocked(vault) -> None:
    """The real stage updates the earlier row as it moves; the later move goes
    ahead (Codex review of #230, round 2)."""
    cfg, conn = vault
    first = cfg.inbox / "a.m4a"
    add_track(conn, first, title="Song A")
    target = build_plan(cfg, [OrganizeStage]).stages[0].actions[0]["destination"]
    # A second row sits where the first will go, and is itself filed elsewhere.
    squatter = Path(target)
    add_track(conn, squatter, artist="Other Artist", title="Other")

    actions = build_plan(cfg, [OrganizeStage]).stages[0].actions

    assert all(a["action"] != "blocked" for a in actions), actions


def test_artist_consolidate_album_spellings_after_a_rename(vault) -> None:
    """The run renames first, then unifies albums (Codex review of #230, round 2)."""
    cfg, conn = vault
    (cfg.meta_dir / "artist_canon.tsv").write_text("Old Name\tNew Name\n", encoding="utf-8")
    add_track(conn, cfg.inbox / "a.m4a", artist="Old Name", album="Kind of Blue", title="So What")
    add_track(
        conn, cfg.inbox / "b.m4a", artist="New Name", album="Kind Of Blue", title="Blue in Green"
    )

    stage = build_plan(cfg, [ArtistConsolidateStage]).stages[0]

    assert any(a["action"] == "album spelling" for a in stage.actions), stage.actions


def test_deny_preview_shows_a_destination_the_catalogue_owns_as_blocked(vault) -> None:
    """A stale row at the quarantine path stops the real move (Codex review of #230, r3)."""
    cfg, conn = vault
    source = cfg.inbox / "returning.m4a"
    add_track(conn, source, status="HASHED", audio_hash="h" * 64)
    upsert_archive(
        conn, {"file_path": str(cfg.quarantine / "denied" / source.name), "status": "DELETED"}
    )
    conn.commit()
    cfg.hash_index_path.parent.mkdir(parents=True, exist_ok=True)
    index = open_hash_index(cfg.hash_index_path)
    ensure_deny_list(index)
    deny_hash(index, "h" * 64, "removed by owner decision", str(source))
    index.commit()
    index.close()

    stage = build_plan(cfg, [DenyListStage]).stages[0]

    assert stage.actions[0]["action"] == "blocked"


def _twelve_actions():
    return [
        {"action": "fill", "source": f"/row-{i}", "destination": "Rock", "reason": "MasterLaw"}
        for i in range(12)
    ]


class _ManyActions:
    NAME = "many-actions"
    PREVIEW_ALL_ACTIONS = True

    @classmethod
    def plan_actions(cls, conn, cfg):
        return _twelve_actions(), "12 rows"


class _SummaryOnly:
    NAME = "summary-only"

    @classmethod
    def plan_actions(cls, conn, cfg):
        return _twelve_actions(), "12 rows"


def test_preview_all_actions_switch_lists_every_action(vault) -> None:
    """A stage that sets PREVIEW_ALL_ACTIONS shows every row, not the first ten."""
    cfg, _ = vault
    plan = build_plan(cfg, [_ManyActions])
    stage = plan.stages[0]

    assert stage.all_actions is True
    assert len(stage.actions) == 12
    rendered = plan.render()
    assert "/row-0" in rendered and "/row-11" in rendered
    assert "… 2 more" not in rendered


def test_default_preview_keeps_the_first_ten_and_counts_the_rest(vault) -> None:
    cfg, _ = vault
    plan = build_plan(cfg, [_SummaryOnly])
    stage = plan.stages[0]

    assert stage.all_actions is False
    assert len(stage.actions) == 12
    rendered = plan.render()
    assert "/row-0" in rendered and "/row-9" in rendered
    assert "/row-10" not in rendered
    assert "… 2 more" in rendered


def test_genre_validate_opts_in_to_the_full_action_list() -> None:
    assert GenreValidateStage.PREVIEW_ALL_ACTIONS is True
