"""Cover-art OCR for albumless tracks: read-only report and matching.

The OCR engine is injected with deterministic text in most tests. One test
checks that the real RapidOCR adapter's result shape is translated correctly
without loading its model, and one checks embedded art on a real MP4 when
ffmpeg is present.
"""

from __future__ import annotations

import base64
import builtins
import json
import shutil
import sqlite3
import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

import musaeus.cli as cli
from musaeus import cover_ocr
from tests.disposable_vault import snapshot_vault_state

PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _minimal_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE archive (id INTEGER PRIMARY KEY, status TEXT, artist TEXT, "
        "title TEXT, album TEXT, file_path TEXT)"
    )
    return conn


def _insert(conn: sqlite3.Connection, row: tuple) -> None:
    conn.execute(
        "INSERT INTO archive (id, status, artist, title, album, file_path) VALUES (?,?,?,?,?,?)",
        row,
    )


# ── Embedded art extraction ──────────────────────────────────────────────────


def test_embedded_art_reads_real_mp4_cover_and_ignores_absent_art(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("requires ffmpeg")
    audio = tmp_path / "song.m4a"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-c:a",
            "alac",
            str(audio),
        ],
        check=True,
        capture_output=True,
    )
    assert cover_ocr.embedded_art(audio) is None

    from mutagen.mp4 import MP4, MP4Cover

    tags = MP4(str(audio))
    if tags.tags is None:
        tags.add_tags()
    tags.tags["covr"] = [MP4Cover(PNG_1X1, imageformat=MP4Cover.FORMAT_PNG)]
    tags.save()
    assert cover_ocr.embedded_art(audio) == PNG_1X1


def test_embedded_art_reads_flac_pictures_and_mp3_apic(monkeypatch):
    class Picture:
        data = b"flac-picture-bytes"

    class Flac:
        pictures = [Picture()]

    monkeypatch.setattr("mutagen.File", lambda _path: Flac())
    assert cover_ocr.embedded_art("song.flac") == b"flac-picture-bytes"

    class Apic:
        data = b"mp3-apic-bytes"

    class Tags:
        def get(self, _key):
            return None

        def getall(self, key):
            return [Apic()] if key == "APIC" else []

    class Mp3:
        tags = Tags()

    monkeypatch.setattr("mutagen.File", lambda _path: Mp3())
    assert cover_ocr.embedded_art("song.mp3") == b"mp3-apic-bytes"


def test_embedded_art_reads_vorbis_metadata_block_picture(monkeypatch):
    from mutagen.flac import Picture

    picture = Picture()
    picture.type = 3
    picture.mime = "image/jpeg"
    picture.data = b"ogg-cover-bytes"
    encoded = base64.b64encode(picture.write()).decode("ascii")

    class Tags:
        def get(self, key):
            return [encoded] if key == "metadata_block_picture" else None

    class Ogg:
        tags = Tags()

    monkeypatch.setattr("mutagen.File", lambda _path: Ogg())
    assert cover_ocr.embedded_art("song.ogg") == b"ogg-cover-bytes"


# ── Albumless selection ──────────────────────────────────────────────────────


def test_albumless_rows_uses_the_shared_album_rule(tmp_path):
    conn = _minimal_db(tmp_path / "musaeus.db")
    rows = [
        (1, "CATALOGUED", "A", "Song", None, "/v/1.m4a"),
        (2, "CATALOGUED", "B", "Song", "", "/v/2.m4a"),
        (3, "CATALOGUED", "C", "Song", "   ", "/v/3.m4a"),
        (4, "CATALOGUED", "D", "Song", "Real Album", "/v/4.m4a"),
        (5, "CATALOGUED", "E", "Song", "My playlist S", "/v/5.m4a"),
        (6, "CATALOGUED", "F", "Song", "60's British Invasion Playlist", "/v/6.m4a"),
        (7, "CATALOGUED", "G", "Song", "Playlist: The Very Best of Journey", "/v/7.m4a"),
        (8, "CATALOGUED", "H", "Song", "Unknown", "/v/8.m4a"),
        (9, "CATALOGUED", "I", "Song", "Unknown Album", "/v/9.m4a"),
        (10, "CATALOGUED", "J", "Song", "Superunknown", "/v/10.m4a"),
        (11, "CATALOGUED", "K", "Song", "Fire of Unknown Origin", "/v/11.m4a"),
        (12, "QUARANTINED", "L", "Song", None, "/v/12.m4a"),
    ]
    for row in rows:
        _insert(conn, row)
    conn.commit()
    try:
        got = {int(r["id"]) for r in cover_ocr.albumless_rows(conn)}
    finally:
        conn.close()
    assert got == {1, 2, 3, 5, 6, 8, 9}


# ── Matching and scanning ────────────────────────────────────────────────────


def test_text_mentions_handles_ocr_spacing_accents_and_artist_parts():
    assert cover_ocr.text_mentions("CORNELIS VREESWIJK", "Cornelis Vreeswijk")
    assert cover_ocr.text_mentions("Beyonce", "Beyoncé")
    assert cover_ocr.text_mentions("AWORLDWITHOUTLOVE", "A World Without Love")
    assert cover_ocr.text_mentions("THE ULTIMATE PETER, PAUL AND MARY", "Peter, Paul & Mary")
    assert cover_ocr.text_mentions("THE BEST OF THE BANGLES", "The Bangles")
    assert cover_ocr.text_mentions("BANGLES\nBest of the", "The Bangles")
    assert not cover_ocr.text_mentions("Longtime Coming", "The Sweet")
    assert not cover_ocr.text_mentions("HIP HOP DJ", "Fresh Beat MCs")
    assert not cover_ocr.text_mentions("whole lot of love", "The Who")
    assert not cover_ocr.text_mentions("Sweetener", "The Sweet")


def test_scan_filters_scores_checks_names_and_keeps_one_bad_row_from_stopping(
    tmp_path, monkeypatch
):
    db = tmp_path / "musaeus.db"
    conn = _minimal_db(db)
    rows = [
        (1, "CATALOGUED", "Cornelis Vreeswijk, Malmo Orkester", "Fiddler On The Roof", None),
        (2, "CATALOGUED", "The Sweet", "Co-Co", None),
        (3, "CATALOGUED", "No Cover", "Song", None),
        (4, "CATALOGUED", "Quiet", "Song", None),
        (5, "CATALOGUED", "Gone", "Song", None),
        (6, "CATALOGUED", "Broken", "Song", None),
    ]
    for aid, status, artist, title, album in rows:
        path = tmp_path / f"{aid}.m4a"
        if aid != 5:
            path.write_bytes(b"audio")
        _insert(conn, (aid, status, artist, title, album, str(path)))
    conn.commit()

    covers = {
        tmp_path / "1.m4a": b"cover-one",
        tmp_path / "2.m4a": b"cover-two",
        tmp_path / "4.m4a": b"cover-four",
        tmp_path / "6.m4a": b"cover-six",
    }

    def fake_art(path):
        p = Path(path)
        if p.name == "6.m4a":
            raise OSError("cannot read file")
        return covers.get(p)

    calls = []

    def fake_engine(data):
        calls.append(data)
        if data == b"cover-one":
            return [
                ("CORNELIS VREESWIJK", 0.905),
                ("En spjutkastares visor", 0.995),
                ("noise", 0.2),
            ]
        if data == b"cover-two":
            return [("Longtime Coming", 0.98)]
        return []

    monkeypatch.setattr(cover_ocr, "embedded_art", fake_art)
    report = cover_ocr.scan_albumless(conn, engine=fake_engine, min_score=0.5)
    conn.close()

    by_id = {row.id: row for row in report.rows}
    assert by_id[1].status == cover_ocr.STATUS_TEXT
    assert [line.text for line in by_id[1].lines] == [
        "CORNELIS VREESWIJK",
        "En spjutkastares visor",
    ]
    assert by_id[1].artist_seen is True
    assert by_id[1].title_seen is False
    assert by_id[2].status == cover_ocr.STATUS_TEXT
    assert by_id[2].artist_seen is False
    assert by_id[3].status == cover_ocr.STATUS_NO_COVER
    assert by_id[4].status == cover_ocr.STATUS_NO_TEXT
    assert by_id[5].status == cover_ocr.STATUS_MISSING
    assert by_id[6].status == cover_ocr.STATUS_ERROR
    assert "cannot read file" in by_id[6].note
    assert len(calls) == 3, "the engine must not run for a missing cover or broken file"
    assert report.summary() == {
        "total": 6,
        "with_cover": 3,
        "with_text": 2,
        "no_text": 1,
        "no_cover": 1,
        "missing": 1,
        "error": 1,
        "artist_seen": 1,
        "title_seen": 0,
    }


def test_ocr_failure_on_one_row_is_reported_not_raised(tmp_path, monkeypatch):
    db = tmp_path / "musaeus.db"
    conn = _minimal_db(db)
    path = tmp_path / "song.m4a"
    path.write_bytes(b"audio")
    _insert(conn, (1, "CATALOGUED", "Artist", "Song", None, str(path)))
    conn.commit()
    monkeypatch.setattr(cover_ocr, "embedded_art", lambda _p: b"cover")

    def broken_engine(_data):
        raise RuntimeError("model failed")

    report = cover_ocr.scan_albumless(conn, engine=broken_engine)
    conn.close()
    assert report.rows[0].status == cover_ocr.STATUS_ERROR
    assert "model failed" in report.rows[0].note


# ── Report rendering and engine adapter ──────────────────────────────────────


def test_report_renders_zero_rows_and_readable_text_status_lines(tmp_path, monkeypatch):
    assert "No albumless tracks." in cover_ocr.CoverOcrReport(rows=[]).render()
    db = tmp_path / "musaeus.db"
    conn = _minimal_db(db)
    path = tmp_path / "song.m4a"
    path.write_bytes(b"audio")
    _insert(conn, (7, "CATALOGUED", "The Bangles", "Life Is A Carnival", None, str(path)))
    conn.commit()
    monkeypatch.setattr(cover_ocr, "embedded_art", lambda _p: PNG_1X1)
    report = cover_ocr.scan_albumless(
        conn,
        engine=lambda _data: [("The Best of The Bangles", 0.97)],
        min_score=0.9,
    )
    conn.close()
    rendered = report.render()
    assert "cover-art OCR for albumless tracks (read-only)" in rendered
    assert "[7] The Bangles — Life Is A Carnival" in rendered
    assert "The Best of The Bangles" in rendered
    assert "artist in text: yes" in rendered
    assert "title in text: no" in rendered
    payload = json.loads(report.render_json())
    assert payload["read_only"] is True
    assert payload["tracks"][0]["cover_width"] == 1
    assert payload["tracks"][0]["cover_bytes"] == len(PNG_1X1)


def test_prepare_image_upscales_small_cover_and_keeps_bad_bytes():
    assert cover_ocr._prepare_image(b"not-an-image") == b"not-an-image"
    pytest.importorskip("PIL")
    prepared = cover_ocr._prepare_image(PNG_1X1)
    assert prepared != PNG_1X1
    assert cover_ocr.image_dimensions(prepared) == (700, 700)


def test_default_engine_translates_rapidocr_output(monkeypatch):
    class FakeRapidOCR:
        def __call__(self, image):
            assert isinstance(image, (bytes, bytearray))
            # Tuples, not nested lists: only the 3-item unpack matters to the engine.
            box = ((0, 0), (1, 0), (1, 1), (0, 1))
            return (
                (
                    (box, "Cover Line", 0.93),
                    (box, "   ", 0.99),
                ),
                0.2,
            )

    fake = types.ModuleType("rapidocr_onnxruntime")
    fake.RapidOCR = FakeRapidOCR
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", fake)
    engine = cover_ocr.default_engine()
    assert engine(b"not-an-image") == [("Cover Line", 0.93)]


def test_missing_rapidocr_names_the_install_command(monkeypatch):
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", None)
    with pytest.raises(cover_ocr.OcrUnavailable, match=r"rapidocr-onnxruntime"):
        cover_ocr.default_engine()


def test_broken_rapidocr_import_is_a_clean_unavailable_error(monkeypatch):
    real_import = builtins.__import__

    def broken_import(name, *args, **kwargs):
        if name == "rapidocr_onnxruntime":
            raise OSError("libonnxruntime is missing")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", broken_import)
    with pytest.raises(cover_ocr.OcrUnavailable, match="libonnxruntime is missing"):
        cover_ocr.default_engine()


# ── CLI and read-only guarantee ──────────────────────────────────────────────


def test_parser_accepts_cover_ocr_options():
    args = cli._build_parser().parse_args(
        ["cover-ocr", "--json", "--limit", "3", "--id", "23353", "--min-score", "0.7"]
    )
    assert args.command == "cover-ocr"
    assert args.json is True
    assert args.limit == 3
    assert args.ids == [23353]
    assert args.min_score == 0.7
    assert args.propose_albums is False


def test_parser_accepts_propose_albums():
    args = cli._build_parser().parse_args(["cover-ocr", "--propose-albums"])
    assert args.propose_albums is True


# ── Album proposals from the cover text ─────────────────────────────────────


def test_album_text_candidates_drops_artist_title_year_and_keeps_album_text():
    lines = ["The Bangles", "Life Is A Carnival", "1966", "CD 1", "The Best of The Bangles", "A"]
    assert cover_ocr.album_text_candidates(lines, "Bangles, The", "Life Is A Carnival") == [
        "The Best of The Bangles"
    ]


def test_propose_albums_asks_only_about_album_text_and_keeps_earliest_year():
    row = cover_ocr.CoverOcrRow(
        id=1,
        artist="Bangles, The",
        title="Life Is A Carnival",
        file_path="/x.m4a",
        status=cover_ocr.STATUS_TEXT,
        lines=[
            cover_ocr.OcrLine("The Bangles", 0.99),
            cover_ocr.OcrLine("1966", 0.99),
            cover_ocr.OcrLine("Different Light", 0.95),
        ],
    )
    report = cover_ocr.CoverOcrReport(rows=[row])
    asked = []

    def search(artist, text):
        asked.append((artist, text))
        return [("Different Light", "1986-01-23"), ("Different Light", "1985-11-01"), ("", "2000")]

    cover_ocr.propose_albums(report, search=search)
    assert asked == [("Bangles, The", "Different Light")]
    assert row.album_proposals == [
        {
            "album": "Different Light",
            "year": "1985",
            "source": "musicbrainz",
            "cover_text": "Different Light",
        }
    ]


def test_propose_albums_failed_lookup_is_a_note_not_no_album():
    row = cover_ocr.CoverOcrRow(
        id=1,
        artist="Bangles, The",
        title="Life Is A Carnival",
        file_path="/x.m4a",
        status=cover_ocr.STATUS_TEXT,
        lines=[cover_ocr.OcrLine("Different Light", 0.95)],
    )
    report = cover_ocr.CoverOcrReport(rows=[row])

    def search(artist, text):
        raise OSError("network down")

    cover_ocr.propose_albums(report, search=search)
    assert row.album_proposals == []
    assert "album lookup failed" in row.note
    assert "network down" in row.note


def test_propose_albums_refused_by_gateway_fails_clearly(monkeypatch):
    """Under the default LOCAL_ONLY policy the gateway refuses before any
    connection. The refusal is raised, not hidden in a per-row note."""
    from musaeus import network_policy

    row = cover_ocr.CoverOcrRow(
        id=1,
        artist="Bangles, The",
        title="Life Is A Carnival",
        file_path="/x.m4a",
        status=cover_ocr.STATUS_TEXT,
        lines=[cover_ocr.OcrLine("Different Light", 0.95)],
    )
    report = cover_ocr.CoverOcrReport(rows=[row])

    def _boom(*a, **k):
        raise AssertionError("a refused lookup must never open a connection")

    monkeypatch.setattr(cover_ocr, "urlopen", _boom)
    gateway = network_policy.get_gateway()
    prior = gateway.policy
    network_policy.set_policy(network_policy.NetworkPolicy.LOCAL_ONLY)
    try:
        with pytest.raises(network_policy.NetworkDenied) as excinfo:
            cover_ocr.propose_albums(report)
        assert "local-only" in str(excinfo.value)
        assert "refused" in str(excinfo.value)
        assert row.album_proposals == []
        assert "album lookup failed" not in row.note
    finally:
        network_policy.set_policy(prior)


def test_propose_albums_skips_rows_without_cover_text():
    row = cover_ocr.CoverOcrRow(
        id=1, artist="A", title="B", file_path="/x.m4a", status=cover_ocr.STATUS_NO_COVER
    )
    report = cover_ocr.CoverOcrReport(rows=[row])

    def search(artist, text):
        raise AssertionError("nothing to ask about")

    cover_ocr.propose_albums(report, search=search)
    assert row.album_proposals == []
    assert row.note == ""


def _stable_snapshot(vault):
    """Vault state without SQLite's transient -wal/-shm sidecar files."""
    snap = snapshot_vault_state(vault)
    sidecars = {"musaeus.db-wal", "musaeus.db-shm"}
    return (
        tuple(p for p in snap.directory_tree if p not in sidecars),
        {k: v for k, v in snap.file_hashes.items() if k not in sidecars},
        {k: v for k, v in snap.file_tags.items() if k not in sidecars},
        snap.db_exists,
        snap.db_event_count,
        snap.db_archive_count,
        snap.db_content_checksum,
    )


def _cli_vault(disposable_vault, monkeypatch):
    vault = disposable_vault
    cfg = vault.cfg
    cfg.ensure_dirs()
    conn = vault.open_db()
    track = cfg.alac_archive / "Rock" / "The Bangles" / "Unsorted" / "track.m4a"
    track.parent.mkdir(parents=True, exist_ok=True)
    track.write_bytes(b"audio")
    conn.execute(
        "INSERT INTO archive (file_path, artist, title, album, status) VALUES (?,?,?,?,?)",
        (str(track), "The Bangles", "Life Is A Carnival", None, "CATALOGUED"),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(cli, "get_config", lambda: cfg)
    return vault


def test_cli_json_report_is_read_only(disposable_vault, monkeypatch, capsys):
    vault = _cli_vault(disposable_vault, monkeypatch)
    monkeypatch.setattr(cover_ocr, "embedded_art", lambda _p: PNG_1X1)
    monkeypatch.setattr(
        cover_ocr,
        "default_engine",
        lambda: lambda _data: [("The Best of The Bangles", 0.97)],
    )
    before = _stable_snapshot(vault)

    code = cli._cmd_cover_ocr(SimpleNamespace(json=True, limit=0, ids=None, min_score=0.5))

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["read_only"] is True
    assert payload["summary"]["total"] == 1
    assert payload["tracks"][0]["status"] == "text"
    assert payload["tracks"][0]["text"] == "The Best of The Bangles"
    assert payload["tracks"][0]["artist_seen"] is True
    after = _stable_snapshot(vault)
    assert after == before


def test_cli_propose_albums_is_allowed_and_asks_musicbrainz(disposable_vault, monkeypatch, capsys):
    """--propose-albums asks the gateway for this command only, calls
    MusicBrainz with the proposed album text, and restores LOCAL_ONLY after."""
    from musaeus import network_policy

    _cli_vault(disposable_vault, monkeypatch)
    monkeypatch.setattr(cover_ocr, "embedded_art", lambda _p: PNG_1X1)
    monkeypatch.setattr(
        cover_ocr,
        "default_engine",
        lambda: lambda _data: [("The Bangles", 0.99), ("Different Light", 0.95)],
    )
    seen = []

    class _Resp:
        def __init__(self, payload):
            self._data = json.dumps(payload).encode("utf-8")

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=0):
        seen.append(req.full_url)
        return _Resp(
            {
                "releases": [
                    {
                        "title": "Different Light",
                        "date": "1986-01-23",
                        "artist-credit": [{"name": "The Bangles"}],
                    }
                ]
            }
        )

    monkeypatch.setattr(cover_ocr, "urlopen", fake_urlopen)
    gateway = network_policy.get_gateway()
    prior = gateway.policy
    network_policy.set_policy(network_policy.NetworkPolicy.LOCAL_ONLY)
    try:
        code = cli._cmd_cover_ocr(
            SimpleNamespace(json=True, limit=0, ids=None, min_score=0.5, propose_albums=True)
        )
        captured = capsys.readouterr()
        assert code == 0
        assert seen and "musicbrainz.org/ws/2/release" in seen[0]
        assert "Different+Light" in seen[0]
        payload = json.loads(captured.out)
        assert payload["tracks"][0]["album_proposals"] == [
            {
                "album": "Different Light",
                "year": "1986",
                "source": "musicbrainz",
                "cover_text": "Different Light",
            }
        ]
        assert "network allowed for this command only" in captured.err
        assert gateway.policy is network_policy.NetworkPolicy.LOCAL_ONLY
    finally:
        network_policy.set_policy(prior)


def test_cli_propose_albums_refusal_exits_2_with_clear_error(
    disposable_vault, monkeypatch, capsys
):
    from musaeus import network_policy

    _cli_vault(disposable_vault, monkeypatch)
    monkeypatch.setattr(cover_ocr, "embedded_art", lambda _p: PNG_1X1)
    monkeypatch.setattr(cover_ocr, "default_engine", lambda: lambda _d: [("Some Album", 0.95)])

    def refused(report, search=None):
        raise network_policy.NetworkDenied("network access refused: policy is local-only")

    monkeypatch.setattr(cli, "propose_albums", refused)
    code = cli._cmd_cover_ocr(
        SimpleNamespace(json=False, limit=0, ids=None, min_score=0.5, propose_albums=True)
    )
    captured = capsys.readouterr()
    assert code == 2
    assert "ERROR: album lookup refused" in captured.err
    assert "policy is local-only" in captured.err
    assert captured.out == "", "a refused lookup must not print a finished report"


def test_album_from_cover_returns_the_earliest_proposal(tmp_path, monkeypatch):
    from musaeus import cover_ocr

    f = tmp_path / "x.m4a"
    f.write_bytes(b"x")
    monkeypatch.setattr(cover_ocr, "embedded_art", lambda _p: PNG_1X1)
    engine = lambda _data: [  # noqa: E731
        ("The Bangles", 0.99),
        ("Different Light", 0.95),
        ("Greatest Hits", 0.94),
    ]
    answers = {
        "Different Light": [("Different Light", "1986-01-23")],
        "Greatest Hits": [("Greatest Hits", "1990-01-01")],
    }
    name, reason = cover_ocr.album_from_cover(
        f,
        "Bangles, The",
        "Life Is A Carnival",
        engine=engine,
        search=lambda artist, text: answers.get(text, []),
    )
    assert name == "Different Light"
    assert "1986" in reason


def test_album_from_cover_without_cover_is_none(tmp_path, monkeypatch):
    from musaeus import cover_ocr

    f = tmp_path / "x.m4a"
    f.write_bytes(b"x")
    monkeypatch.setattr(cover_ocr, "embedded_art", lambda _p: None)
    name, reason = cover_ocr.album_from_cover(
        f,
        "Bangles, The",
        "Life Is A Carnival",
        engine=lambda _d: [],
    )
    assert name is None
    assert "no embedded cover" in reason


def test_cli_missing_engine_exits_2_without_writing(disposable_vault, monkeypatch, capsys):
    vault = _cli_vault(disposable_vault, monkeypatch)

    def unavailable():
        raise cover_ocr.OcrUnavailable(f"install with {cover_ocr.INSTALL_HINT}")

    monkeypatch.setattr(cover_ocr, "default_engine", unavailable)
    before = _stable_snapshot(vault)

    code = cli._cmd_cover_ocr(SimpleNamespace(json=False, limit=0, ids=None, min_score=0.5))

    assert code == 2
    assert cover_ocr.INSTALL_HINT in capsys.readouterr().err
    after = _stable_snapshot(vault)
    assert after == before
