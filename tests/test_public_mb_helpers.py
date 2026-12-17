"""Remaining scripts use the public MusicBrainz helper and shared pace."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from musaeus import mb_pacing

ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str, relative: str):
    path = ROOT / relative
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_fill_albums_from_acoustid_uses_public_mb_get(monkeypatch):
    module = _load_script(
        "fill_albums_from_acoustid_under_test", "scripts/fill_albums_from_acoustid.py"
    )
    calls: list[tuple[str, dict[str, str]]] = []

    def fake_mb_get(path: str, params: dict[str, str]) -> dict:
        calls.append((path, params))
        return {"first-release-date": "1971-08-14"}

    monkeypatch.setattr(module, "mb_get", fake_mb_get)
    assert module.mb_first_release("rg-1") == "1971-08-14"
    assert calls == [("release-group/rg-1", {})]
    assert module.MB_RATE_S == mb_pacing.MB_RATE_S


def test_fill_albums_from_acoustid_maps_mb_errors_to_none(monkeypatch):
    module = _load_script(
        "fill_albums_from_acoustid_error_under_test", "scripts/fill_albums_from_acoustid.py"
    )

    def down(path: str, params: dict[str, str]) -> dict:
        raise RuntimeError("offline")

    monkeypatch.setattr(module, "mb_get", down)
    assert module.mb_first_release("rg-1") is None


def test_propose_album_names_uses_public_mb_get(monkeypatch):
    module = _load_script(
        "propose_album_names_under_test", "scripts/album_names/propose_album_names.py"
    )
    calls: list[tuple[str, dict[str, str]]] = []
    response = {
        "recordings": [
            {
                "title": "Song",
                "artist-credit": [{"artist": {"name": "Artist"}}],
                "releases": [
                    {
                        "title": "Album",
                        "date": "2000-01-01",
                        "release-group": {
                            "primary-type": "Album",
                            "secondary-types": [],
                        },
                    }
                ],
            }
        ]
    }

    def fake_mb_get(path: str, params: dict[str, str]) -> dict:
        calls.append((path, params))
        return response

    monkeypatch.setattr(module, "mb_get", fake_mb_get)
    answer = module.ask_musicbrainz("Artist", "Song", module.Throttle(0))
    assert answer.album == "Album"
    assert calls == [
        ("recording", {"query": 'artist:"Artist" AND recording:"Song"', "limit": "15"})
    ]
    assert module.MB_RATE_S == mb_pacing.MB_RATE_S
    assert module.Throttle.MINIMUMS["musicbrainz"] == mb_pacing.MB_RATE_S


def test_propose_album_names_mb_failure_is_fetch_error(monkeypatch):
    module = _load_script(
        "propose_album_names_error_under_test", "scripts/album_names/propose_album_names.py"
    )

    def down(path: str, params: dict[str, str]) -> dict:
        raise RuntimeError("offline")

    monkeypatch.setattr(module, "mb_get", down)
    with pytest.raises(module.FetchError):
        module.ask_musicbrainz("Artist", "Song", module.Throttle(0))


def test_backfill_identity_tags_uses_shared_mb_pace(monkeypatch, tmp_path):
    from musaeus.stages import mb_enrich

    module = _load_script("backfill_identity_tags_under_test", "scripts/backfill_identity_tags.py")
    sleeps: list[float] = []
    monkeypatch.setattr(module.time, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(mb_enrich, "_search_artist", lambda artist: ("mbid", artist))
    module.resolve_online({"Alpha": [tmp_path / "a.m4a"], "Beta": [tmp_path / "b.m4a"]})
    assert sleeps == [mb_pacing.MB_RATE_S]


def test_report_truncated_artists_uses_shared_mb_pace(monkeypatch):
    from types import SimpleNamespace

    import musaeus.config as config_mod

    fake_cfg = SimpleNamespace(vault_root=ROOT, meta_dir=ROOT, db_path=ROOT / "unused.db")
    monkeypatch.setattr(config_mod, "get_config", lambda: fake_cfg)
    module = _load_script(
        "report_truncated_artists_under_test", "scripts/report_truncated_artists.py"
    )
    sleeps: list[float] = []
    monkeypatch.setattr(module.time, "sleep", lambda seconds: sleeps.append(seconds))
    findings = {"Artist": {"signals": set(), "mb_name": ""}}
    module._confirm_inner(findings, 0, lambda artist: ("mbid", artist))
    assert sleeps == [mb_pacing.MB_RATE_S]


def test_mb_helper_policy_is_restored(monkeypatch):
    from musaeus import network_policy

    module = _load_script(
        "fill_albums_from_acoustid_policy_under_test",
        "scripts/fill_albums_from_acoustid.py",
    )
    monkeypatch.setattr(module, "mb_get", lambda path, params: {"first-release-date": "1970"})
    before = network_policy._gateway.policy
    module.mb_first_release("rg-1")
    assert network_policy._gateway.policy is before
