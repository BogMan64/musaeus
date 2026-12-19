"""MusicBrainz enrichment under load: retry, cache, circuit breaker, limit.

The 2026-12-19 sandbox run hit MusicBrainz's global HTTP 503 ("The
MusicBrainz web server is currently busy") for long stretches. The old
client retried once after a fixed 5 s, ignored Retry-After, gave up on the
artist, and left the row open; the stage then tried every remaining artist
in turn and spent hours backing off. It also defined a persistent release
cache in db.py but never read or wrote it.
"""

from __future__ import annotations

import urllib.error
from email.message import Message

import pytest

from musaeus.config import MusicConfig
from musaeus.context import RunContext
from musaeus.db import open_db, upsert_archive
from musaeus.network_policy import NetworkPolicy, policy
from musaeus.stages import mb_enrich


class _Resp:
    def __init__(self, payload: bytes = b"{}") -> None:
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self) -> bytes:
        return self._payload


def _reachable(monkeypatch):
    """Satisfy the stage's HEAD connectivity probe without a real socket."""
    monkeypatch.setattr(mb_enrich, "urlopen", lambda *a, **k: _Resp())


def _ctx(tmp_path, rows):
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
    ctx = RunContext.new(cfg, open_db(cfg.db_path), dry_run=False)
    for i, (artist, album, title) in enumerate(rows):
        p = tmp_path / f"{i}.m4a"
        p.write_bytes(b"audio")
        upsert_archive(
            ctx.conn,
            {
                "file_path": str(p),
                "status": "CATALOGUED",
                "artist": artist,
                "album": album,
                "title": title,
            },
        )
    ctx.conn.commit()
    return ctx


def _no_sleep(monkeypatch):
    monkeypatch.setattr(mb_enrich.time, "sleep", lambda s: None)


class TestBusyRetry:
    def test_retry_after_is_honoured(self, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr(mb_enrich.time, "sleep", sleeps.append)
        headers = Message()
        headers["Retry-After"] = "7"
        calls = {"n": 0}

        def fake_urlopen(req, timeout=0):
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.HTTPError(req.full_url, 503, "busy", headers, None)
            return _Resp(b'{"ok": true}')

        monkeypatch.setattr(mb_enrich, "urlopen", fake_urlopen)
        with policy(NetworkPolicy.ALLOWED):
            assert mb_enrich._mb_get("artist", {"query": "x"}) == {"ok": True}
        assert calls["n"] == 2
        assert sleeps[0] == pytest.approx(7.0)

    def test_transient_busy_recovers_after_more_than_one_retry(self, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr(mb_enrich.time, "sleep", sleeps.append)
        calls = {"n": 0}

        def fake_urlopen(req, timeout=0):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise urllib.error.HTTPError(req.full_url, 503, "busy", Message(), None)
            return _Resp(b'{"ok": true}')

        monkeypatch.setattr(mb_enrich, "urlopen", fake_urlopen)
        with policy(NetworkPolicy.ALLOWED):
            assert mb_enrich._mb_get("artist", {"query": "x"}) == {"ok": True}
        assert calls["n"] == 3
        assert sleeps == [2.0, 4.0]


class TestCaching:
    def test_release_cache_is_used_across_runs(self, tmp_path, monkeypatch):
        ctx = _ctx(tmp_path, [("The Who", "Who's Next", "Baba O'Riley")])
        _reachable(monkeypatch)
        _no_sleep(monkeypatch)
        artist_calls: list[str] = []
        release_calls: list[str] = []

        def artist(name):
            artist_calls.append(name)
            return ("mbid-who", "The Who")

        def release(mbid, album):
            release_calls.append(album)
            return "rel-1"

        monkeypatch.setattr(mb_enrich, "_search_artist", artist)
        monkeypatch.setattr(mb_enrich, "_search_release", release)
        with policy(NetworkPolicy.ALLOWED):
            mb_enrich.MBEnrichStage().run(ctx)
            ctx.set("mb_enrich_force", True)
            mb_enrich.MBEnrichStage().run(ctx)

        assert len(artist_calls) == 1, "persistent artist cache should answer the second run"
        assert len(release_calls) == 1, "persistent release cache should answer the second run"
        row = ctx.conn.execute("SELECT mb_release_id FROM archive").fetchone()
        assert row["mb_release_id"] == "rel-1"


class TestOutage:
    def test_consecutive_failures_stop_the_run(self, tmp_path, monkeypatch):
        ctx = _ctx(
            tmp_path,
            [(f"Artist {i}", "Album", f"Title {i}") for i in range(10)],
        )
        _reachable(monkeypatch)
        _no_sleep(monkeypatch)
        calls: list[str] = []

        def down(name):
            calls.append(name)
            raise mb_enrich.LookupUnavailable("HTTP Error 503: busy")

        monkeypatch.setattr(mb_enrich, "_search_artist", down)
        with policy(NetworkPolicy.ALLOWED):
            res = mb_enrich.MBEnrichStage().run(ctx)

        assert len(calls) == mb_enrich._OUTAGE_STOP_AFTER
        unmarked = ctx.conn.execute(
            "SELECT COUNT(*) FROM archive WHERE mb_enriched_at IS NULL"
        ).fetchone()[0]
        assert unmarked == 10, "an outage must leave every row for a later run"
        assert any("stopped after" in n for n in res.notes)

    def test_an_unavailable_artist_is_not_retried_for_every_track(self, tmp_path, monkeypatch):
        ctx = _ctx(
            tmp_path,
            [("One Artist", f"Album {i}", f"Title {i}") for i in range(5)],
        )
        _reachable(monkeypatch)
        _no_sleep(monkeypatch)
        calls: list[str] = []

        def down(name):
            calls.append(name)
            raise mb_enrich.LookupUnavailable("timed out")

        monkeypatch.setattr(mb_enrich, "_search_artist", down)
        with policy(NetworkPolicy.ALLOWED):
            mb_enrich.MBEnrichStage().run(ctx)

        assert len(calls) == 1
        unmarked = ctx.conn.execute(
            "SELECT COUNT(*) FROM archive WHERE mb_enriched_at IS NULL"
        ).fetchone()[0]
        assert unmarked == 5


class TestBoundedRun:
    def test_limit_bounds_rows_processed(self, tmp_path, monkeypatch):
        ctx = _ctx(
            tmp_path,
            [(f"Artist {i}", "Album", f"Title {i}") for i in range(5)],
        )
        _reachable(monkeypatch)
        _no_sleep(monkeypatch)
        calls: list[str] = []

        def miss(name):
            calls.append(name)
            return None

        monkeypatch.setattr(mb_enrich, "_search_artist", miss)
        ctx.set("mb_enrich_limit", 2)
        with policy(NetworkPolicy.ALLOWED):
            res = mb_enrich.MBEnrichStage().run(ctx)

        assert len(calls) == 2
        stamped = ctx.conn.execute(
            "SELECT COUNT(*) FROM archive WHERE mb_enriched_at IS NOT NULL"
        ).fetchone()[0]
        assert stamped == 2
        assert any("limit:" in n for n in res.notes)

    def test_cli_exposes_mb_limit_both_ways(self):
        from musaeus import cli

        args = cli._build_parser().parse_args(["run", "--mb-limit", "25"])
        _, stash = cli._pipeline_for_run(args)
        assert stash["mb_enrich_limit"] == 25

        mb_args = cli._build_parser().parse_args(["mb-enrich", "--limit", "7"])
        assert mb_args.limit == 7
