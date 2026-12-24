"""MusicBrainz enrichment under load: retry, cache, circuit breaker, limit.

The 2026-12-19 sandbox run hit MusicBrainz's global HTTP 503 ("The
MusicBrainz web server is currently busy") for long stretches. The old
client retried once after a fixed 5 s, ignored Retry-After, gave up on the
artist, and left the row open; the stage then tried every remaining artist
in turn and spent hours backing off. It also defined a persistent release
cache in db.py but never read or wrote it.
"""

from __future__ import annotations

import json
import urllib.error
from datetime import datetime, timedelta, timezone
from email.message import Message
from email.utils import format_datetime
from pathlib import Path

import pytest

from musaeus.config import MusicConfig
from musaeus.context import RunContext
from musaeus.db import open_db, upsert_archive
from musaeus.network_policy import NetworkPolicy, policy
from musaeus.resilience import retry_after_seconds
from musaeus.stages import mb_enrich


@pytest.fixture(autouse=True)
def _clear_mb_cooldown():
    mb_enrich._COOLDOWN.reset()
    yield
    mb_enrich._COOLDOWN.reset()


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
    ctx = RunContext.new(cfg, open_db(Path(":memory:")), dry_run=False)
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


def _http_error(code: int, headers: Message | None = None) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("u", code, "busy", headers or Message(), None)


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

    def test_retry_after_accepts_an_http_date(self, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr(mb_enrich.time, "sleep", sleeps.append)
        headers = Message()
        headers["Retry-After"] = format_datetime(
            datetime.now(timezone.utc) + timedelta(seconds=20), usegmt=True
        )
        calls = {"n": 0}

        def fake_urlopen(req, timeout=0):
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.HTTPError(req.full_url, 503, "busy", headers, None)
            return _Resp(b'{"ok": true}')

        monkeypatch.setattr(mb_enrich, "urlopen", fake_urlopen)
        with policy(NetworkPolicy.ALLOWED):
            assert mb_enrich._mb_get("artist", {"query": "x"}) == {"ok": True}
        assert sleeps[0] >= 15.0, "an HTTP-date Retry-After was ignored"

    @pytest.mark.parametrize(
        "raw",
        ["NaN", "inf", "-inf", "Wed, 01 Jan 999999999999999 00:00:00 GMT"],
    )
    def test_malformed_retry_after_values_fall_back(self, raw):
        headers = Message()
        headers["Retry-After"] = raw
        assert retry_after_seconds(_http_error(503, headers)) is None

    def test_retry_after_longer_than_the_local_cap_defers(self, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr(mb_enrich.time, "sleep", sleeps.append)
        headers = Message()
        headers["Retry-After"] = "120"
        calls = {"n": 0}

        def fake_urlopen(req, timeout=0):
            calls["n"] += 1
            raise urllib.error.HTTPError(req.full_url, 503, "busy", headers, None)

        monkeypatch.setattr(mb_enrich, "urlopen", fake_urlopen)
        with policy(NetworkPolicy.ALLOWED), pytest.raises(urllib.error.HTTPError):
            mb_enrich._mb_get("artist", {"query": "x"})
        assert calls["n"] == 1, "retried before the server's requested pause ended"
        assert sleeps == []

    def test_oversized_retry_after_on_the_last_attempt_cools_down_later_lookups(self, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr(mb_enrich.time, "sleep", sleeps.append)
        oversized = Message()
        oversized["Retry-After"] = "120"
        calls: list[str] = []

        def fake_urlopen(req, timeout=0):
            calls.append(req.full_url)
            headers = oversized if len(calls) == mb_enrich.BUSY_ATTEMPTS else Message()
            raise urllib.error.HTTPError(req.full_url, 503, "busy", headers, None)

        monkeypatch.setattr(mb_enrich, "urlopen", fake_urlopen)
        with policy(NetworkPolicy.ALLOWED):
            with pytest.raises(urllib.error.HTTPError):
                mb_enrich._mb_get("artist", {"query": "first"})
            assert mb_enrich._COOLDOWN.remaining() > 0, "the final attempt ignored the long wait"
            with pytest.raises(mb_enrich.LookupUnavailable):
                mb_enrich._mb_get("artist", {"query": "second"})
        assert len(calls) == mb_enrich.BUSY_ATTEMPTS
        assert sleeps == [2.0, 4.0, 8.0]

    def test_oversized_retry_after_cools_down_later_lookups(self, monkeypatch):
        headers = Message()
        headers["Retry-After"] = "120"
        calls: list[str] = []

        def fake_urlopen(req, timeout=0):
            calls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 503, "busy", headers, None)

        monkeypatch.setattr(mb_enrich, "urlopen", fake_urlopen)
        with policy(NetworkPolicy.ALLOWED):
            with pytest.raises(urllib.error.HTTPError):
                mb_enrich._mb_get("artist", {"query": "first"})
            with pytest.raises(mb_enrich.LookupUnavailable):
                mb_enrich._mb_get("artist", {"query": "second"})
        assert len(calls) == 1, "a later lookup ignored the server's long wait"

    def test_stage_defers_remaining_rows_after_an_oversized_retry_after(
        self, tmp_path, monkeypatch
    ):
        ctx = _ctx(
            tmp_path,
            [(f"Artist {i}", "Album", f"Title {i}") for i in range(4)],
        )
        _no_sleep(monkeypatch)
        headers = Message()
        headers["Retry-After"] = "120"
        calls: list[str] = []

        def fake_urlopen(req, timeout=0):
            if getattr(req, "get_method", lambda: "GET")() == "HEAD":
                return _Resp()
            calls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 503, "busy", headers, None)

        monkeypatch.setattr(mb_enrich, "urlopen", fake_urlopen)
        with policy(NetworkPolicy.ALLOWED):
            res = mb_enrich.MBEnrichStage().run(ctx)

        assert len(calls) == 1, "rows were sent to MusicBrainz during its long wait"
        unmarked = ctx.conn.execute(
            "SELECT COUNT(*) FROM archive WHERE mb_enriched_at IS NULL"
        ).fetchone()[0]
        assert unmarked == 4
        asked = ctx.conn.execute(
            "SELECT COUNT(*) FROM archive WHERE mb_enrich_tried_at IS NOT NULL"
        ).fetchone()[0]
        assert asked == 1, "deferred rows must stay unmarked for a later run"
        assert any("stopped live MusicBrainz lookups" in n for n in res.notes), res.notes

    def test_release_lookup_cooldown_stops_live_lookups_and_is_reported(
        self, tmp_path, monkeypatch
    ):
        ctx = _ctx(
            tmp_path,
            [
                ("The Who", "Who's Next", "Baba O'Riley"),
                ("The Who", "Quadrophenia", "The Real Me"),
            ],
        )
        _reachable(monkeypatch)
        _no_sleep(monkeypatch)
        monkeypatch.setattr(mb_enrich, "_search_artist", lambda name: ("mbid-who", "The Who"))
        release_calls: list[str] = []

        def release(mbid, album):
            release_calls.append(album)
            mb_enrich._COOLDOWN.start(120)
            raise mb_enrich.LookupUnavailable("MusicBrainz asked for a longer pause")

        monkeypatch.setattr(mb_enrich, "_search_release", release)
        with policy(NetworkPolicy.ALLOWED):
            res = mb_enrich.MBEnrichStage().run(ctx)

        assert len(release_calls) == 1, "a release lookup ran during the cooldown"
        unmarked = ctx.conn.execute(
            "SELECT COUNT(*) FROM archive WHERE mb_enriched_at IS NULL"
        ).fetchone()[0]
        assert unmarked == 2, "release deferred by the cooldown must stay open"
        assert any("stopped live MusicBrainz lookups" in n for n in res.notes), res.notes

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
    def test_dry_run_ignores_completed_rows_without_the_attempt_column(self, tmp_path, monkeypatch):
        """Before the first real run, mb_enrich_tried_at does not exist yet.

        A dry run cannot add it, so the ordering query fails and the fallback
        must keep the pending-row rule: selecting a completed row (with
        limit 1) would preview the wrong row.
        """
        ctx = _ctx(
            tmp_path,
            [("Artist A", "Album", "Done"), ("Artist B", "Album", "Pending")],
        )
        mb_enrich._ensure_columns(ctx.conn)
        ctx.conn.execute("ALTER TABLE archive DROP COLUMN mb_enrich_tried_at")
        ctx.conn.execute(
            "UPDATE archive SET mb_enriched_at='2026-12-20T00:00:00+00:00', "
            "mb_artist_id='mbid-a', mb_artist_name='Artist A' WHERE artist='Artist A'"
        )
        ctx.conn.commit()
        _no_sleep(monkeypatch)

        res = mb_enrich.MBEnrichStage().dry_run(ctx)

        assert res.files_processed == 1, "the preview selected a completed row"
        assert any("1 artist(s) would be queried" in n for n in res.notes), res.notes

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
            # A later arrival by the same artist/album must be answered from cache.
            p = tmp_path / "second.m4a"
            p.write_bytes(b"audio")
            upsert_archive(
                ctx.conn,
                {
                    "file_path": str(p),
                    "status": "CATALOGUED",
                    "artist": "The Who",
                    "album": "Who's Next",
                    "title": "Bargain",
                },
            )
            ctx.conn.commit()
            mb_enrich.MBEnrichStage().run(ctx)

        assert len(artist_calls) == 1, "persistent artist cache should answer the second run"
        assert len(release_calls) == 1, "persistent release cache should answer the second run"
        rows = ctx.conn.execute("SELECT mb_release_id FROM archive").fetchall()
        assert [r["mb_release_id"] for r in rows] == ["rel-1", "rel-1"]

    def test_force_bypasses_the_release_cache(self, tmp_path, monkeypatch):
        ctx = _ctx(tmp_path, [("The Who", "Who's Next", "Baba O'Riley")])
        _reachable(monkeypatch)
        _no_sleep(monkeypatch)
        release_calls: list[str] = []
        answer = {"mbid": "rel-1"}

        def artist(name):
            return ("mbid-who", "The Who")

        def release(mbid, album):
            release_calls.append(album)
            return answer["mbid"]

        monkeypatch.setattr(mb_enrich, "_search_artist", artist)
        monkeypatch.setattr(mb_enrich, "_search_release", release)
        with policy(NetworkPolicy.ALLOWED):
            mb_enrich.MBEnrichStage().run(ctx)
            answer["mbid"] = "rel-2"
            ctx.set("mb_enrich_force", True)
            mb_enrich.MBEnrichStage().run(ctx)

        assert len(release_calls) == 2, "--force must ask MusicBrainz again"
        row = ctx.conn.execute("SELECT mb_release_id FROM archive").fetchone()
        assert row["mb_release_id"] == "rel-2"

    @pytest.mark.parametrize("code", [401, 403])
    def test_an_auth_refusal_is_not_a_release_miss(self, monkeypatch, code):
        def refused(kind, params):
            raise urllib.error.HTTPError("u", code, "refused", Message(), None)

        monkeypatch.setattr(mb_enrich, "_mb_get", refused)
        with pytest.raises(mb_enrich.LookupUnavailable):
            mb_enrich._search_release("mbid-who", "Who's Next")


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

        assert len(calls) == 5, "3 to trip the breaker + 2 bounded probes, then stop"
        unmarked = ctx.conn.execute(
            "SELECT COUNT(*) FROM archive WHERE mb_enriched_at IS NULL"
        ).fetchone()[0]
        assert unmarked == 10, "an outage must leave every row for a later run"
        assert any("stopped live MusicBrainz lookups" in n for n in res.notes)

    def test_progress_past_three_poison_keys(self, tmp_path, monkeypatch):
        """Three keys that keep failing must not block the rest of the backlog."""
        ctx = _ctx(
            tmp_path,
            [(f"Artist {i}", "Album", f"Title {i}") for i in range(10)],
        )
        _reachable(monkeypatch)
        _no_sleep(monkeypatch)
        calls: list[str] = []
        poison = {"Artist 0", "Artist 1", "Artist 2"}

        def lookup(name):
            calls.append(name)
            if name in poison:
                raise mb_enrich.LookupUnavailable("persistent timeout")
            return None  # a real "not found" answer

        monkeypatch.setattr(mb_enrich, "_search_artist", lookup)
        with policy(NetworkPolicy.ALLOWED):
            res = mb_enrich.MBEnrichStage().run(ctx)

        assert len(calls) == 10, "the run stopped on the three poisoned keys"
        stamped = ctx.conn.execute(
            "SELECT COUNT(*) FROM archive WHERE mb_enriched_at IS NOT NULL"
        ).fetchone()[0]
        assert stamped == 7
        assert not any("stopped live MusicBrainz lookups" in n for n in res.notes)

    def test_deferred_rows_counted_when_an_album_key_is_already_suppressed(
        self, tmp_path, monkeypatch
    ):
        albums = [f"Album {i}" for i in range(1, 6)] + ["Album 6", "Album 6"]
        ctx = _ctx(tmp_path, [("Artist", a, f"Title {a}") for a in albums])
        _reachable(monkeypatch)
        _no_sleep(monkeypatch)
        monkeypatch.setattr(mb_enrich, "_search_artist", lambda name: ("mbid-a", "Artist"))
        release_calls: list[str] = []

        def release(mbid, album):
            release_calls.append(album)
            raise mb_enrich.LookupUnavailable("timeout")

        monkeypatch.setattr(mb_enrich, "_search_release", release)
        with policy(NetworkPolicy.ALLOWED):
            res = mb_enrich.MBEnrichStage().run(ctx)

        assert len(release_calls) == 5
        assert any("7 row(s) left for a later run" in n for n in res.notes), res.notes
        unmarked = ctx.conn.execute(
            "SELECT COUNT(*) FROM archive WHERE mb_enriched_at IS NULL"
        ).fetchone()[0]
        assert unmarked == 7

    def test_later_live_keys_get_a_chance_on_a_subsequent_pass(self, tmp_path, monkeypatch):
        """A stop on early failing keys must not repeat the same prefix for ever."""
        ctx = _ctx(
            tmp_path,
            [(f"Artist {i}", "Album", f"Title {i}") for i in range(10)],
        )
        _reachable(monkeypatch)
        _no_sleep(monkeypatch)
        poison = {f"Artist {i}" for i in range(5)}
        calls: list[str] = []

        def lookup(name):
            calls.append(name)
            if name in poison:
                raise mb_enrich.LookupUnavailable("persistent timeout")
            return None

        monkeypatch.setattr(mb_enrich, "_search_artist", lookup)
        with policy(NetworkPolicy.ALLOWED):
            mb_enrich.MBEnrichStage().run(ctx)
            first_pass = list(calls)
            mb_enrich.MBEnrichStage().run(ctx)

        assert len(first_pass) == 5
        assert any(name not in poison for name in calls[5:]), "second pass retried only the prefix"
        stamped = ctx.conn.execute(
            "SELECT COUNT(*) FROM archive WHERE mb_enriched_at IS NOT NULL"
        ).fetchone()[0]
        assert stamped == 5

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
        assert any("limit: selected 2 of 5 pending row(s); processed 2" in n for n in res.notes)

    def test_limit_advances_past_a_failing_row(self, tmp_path, monkeypatch):
        ctx = _ctx(
            tmp_path,
            [("Artist A", "Album", "Title A"), ("Artist B", "Album", "Title B")],
        )
        _reachable(monkeypatch)
        _no_sleep(monkeypatch)
        calls: list[str] = []

        def lookup(name):
            calls.append(name)
            if name == "Artist A":
                raise mb_enrich.LookupUnavailable("persistent failure")
            return None

        monkeypatch.setattr(mb_enrich, "_search_artist", lookup)
        ctx.set("mb_enrich_limit", 1)
        with policy(NetworkPolicy.ALLOWED):
            mb_enrich.MBEnrichStage().run(ctx)
            mb_enrich.MBEnrichStage().run(ctx)

        assert calls == ["Artist A", "Artist B"]
        rows = {
            r["artist"]: r["mb_enriched_at"]
            for r in ctx.conn.execute("SELECT artist, mb_enriched_at FROM archive")
        }
        assert rows["Artist A"] is None
        assert rows["Artist B"] is not None

    def test_a_bounded_pass_is_not_resumed_by_a_different_cap(self, tmp_path, monkeypatch):
        from musaeus import cli

        resume = tmp_path / "resume_state.json"
        monkeypatch.setattr(cli, "_RESUME_FILE", resume)
        stages = ["MBEnrichStage", "TaggerStage"]
        resume.write_text(
            json.dumps(
                {
                    "completed": ["MBEnrichStage"],
                    "all_stages": stages,
                    "vault": "",
                    "selection": cli._run_scope_key(None, 25),
                }
            ),
            encoding="utf-8",
        )

        assert cli._load_resume(stages, "", cli._run_scope_key(None, 25)) == ["MBEnrichStage"]
        assert cli._load_resume(stages, "", "") is None, "unbounded run skipped MBEnrich"
        assert cli._load_resume(stages, "", cli._run_scope_key(None, 50)) is None

    def test_the_resume_scope_key_carries_the_enrichment_limit(self):
        from musaeus import cli

        assert cli._run_scope_key(None, 0) == ""
        assert cli._run_scope_key(None, 25) == "mb:25"
        assert cli._run_scope_key([1, 2], 25) == "ids:1,2|mb:25"
        assert cli._resume_enrich_limit({"mb_enrich_limit": 25}) == 25
        assert cli._resume_enrich_limit({}) == 0
        assert cli._resume_enrich_limit(None) == 0

    def test_cli_exposes_mb_limit_both_ways(self):
        from musaeus import cli

        args = cli._build_parser().parse_args(["run", "--mb-limit", "25"])
        _, stash = cli._pipeline_for_run(args)
        assert stash["mb_enrich_limit"] == 25

        mb_args = cli._build_parser().parse_args(["mb-enrich", "--limit", "7"])
        assert mb_args.limit == 7
