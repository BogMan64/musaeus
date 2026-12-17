"""
MUSAEUS — shared pytest configuration (P0-01)

Ordering matters in this file. Everything up to and including
_redirect_home_and_clear_env() below runs at MODULE IMPORT TIME, i.e.
during pytest's *collection* phase, before any test_*.py module is
imported and before any fixture (even an autouse session fixture) runs.

This matters because musaeus/config.py reads real config files
(~/.config/musaeus/settings.env, credentials.env) and injects their
values into os.environ at ITS OWN module-import time via a call at the
bottom of that module. Every existing test file does
`from musaeus.config import MusicConfig` at module level, so that
import — and therefore the real-value leak — happens during collection.
A HOME redirect placed inside a fixture function runs too late to
prevent it (fixtures execute during test *setup*, which is after
collection). It must happen here, before musaeus.config (or anything
that imports it) is ever imported in this process.

Confirmed empirically during P0-01 (see tasks.md completion evidence):
importing musaeus.config in an unmodified process injects
MUSAEUS_VAULT_ROOT=<the real vault> plus real API
keys into os.environ, because config.py's _load_env() uses
os.environ.setdefault(). Redirecting HOME first means that leak reads
an empty, disposable settings.env location instead (nothing to set).
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

# Before anything else: the real folders the PathGuard protects, read while
# HOME is still the real one (tests/real_roots.py).
import tests.real_roots  # noqa: F401

# ── Step 1: redirect HOME/XDG before anything can leak real config ───────────
#
# A fresh directory per test *session* (not per test) — env vars are
# process-global, so a per-test directory would require re-exporting the
# env on every test anyway. Individual tests that want a per-test config
# home use the `disposable_vault` fixture's `.config_home`, which they can
# point specific module globals at via monkeypatch (see
# tests/test_disposable_vault.py for an example).
_SESSION_FAKE_HOME = Path(tempfile.mkdtemp(prefix="musaeus_pytest_home_"))

os.environ["HOME"] = str(_SESSION_FAKE_HOME)
os.environ["USERPROFILE"] = str(_SESSION_FAKE_HOME)
os.environ["XDG_CONFIG_HOME"] = str(_SESSION_FAKE_HOME / ".config")
os.environ["XDG_DATA_HOME"] = str(_SESSION_FAKE_HOME / ".local" / "share")
os.environ["XDG_CACHE_HOME"] = str(_SESSION_FAKE_HOME / ".cache")
os.environ["XDG_STATE_HOME"] = str(_SESSION_FAKE_HOME / ".local" / "state")

# The idle throttle must never run inside the suite.
#
# It SIGSTOPs this process's ffmpeg/ffprobe children whenever the machine
# is "in use", where in use means someone touched the keyboard or mouse in
# the last 40 seconds. Any test that shells out to ffmpeg therefore passes
# or fails according to whether a human is at the desk -- and it fails by
# TIMING OUT, which reads exactly like a slow disk or a hung encoder.
#
# That cost real time on 2026-09-01: two LUFS bake tests were diagnosed as
# losing a race against the concurrent car encode. They were not. ffprobe
# on the fixture takes 0.077 s, the whole bake 0.626 s with the throttle
# off, and past 90 s with it on -- the child was stopped, not starved. A
# suite whose result depends on mouse movement cannot be trusted to mean
# anything, which matters most when nobody is around to reinterpret it.
os.environ["MUSAEUS_NO_IDLE_THROTTLE"] = "1"

# Defense in depth: also explicitly clear anything that might already be
# set in the ambient shell environment pytest was launched from (config.py
# uses setdefault(), so these would otherwise survive the HOME redirect
# above if already present before pytest started).
#
# Every MUSAEUS_ variable config.py READS -- taken from config.py itself, not
# a hand-kept list. The list named 8 of the 14 paths config reads;
# MUSAEUS_ALAC_ARCHIVE, _LIBRARIES, _CAR_LIBRARY, _IPHONE_LIBRARY, _PLAYLISTS
# and _CURATOR_EXPORT_ROOT survived it, so a shell that exported one would have
# pointed tests at a REAL tier -- and since 2026-09-25 finalize writes masters
# into ALAC_ARCHIVE. Only those: the tests' own opt-in switches
# (MUSAEUS_WRITE_EVIDENCE, MUSAEUS_COVERAGE_SUBPROCESS) are not config and must
# reach the tests -- clearing every MUSAEUS_ name broke them.
_CLEARED_MUSAEUS = sorted(
    set(
        re.findall(
            r'"(MUSAEUS_[A-Z_]+)"',
            (Path(__file__).resolve().parents[1] / "musaeus" / "config.py").read_text(
                encoding="utf-8"
            ),
        )
    )
)
for _env_key in _CLEARED_MUSAEUS:
    os.environ.pop(_env_key, None)

for _env_key in (
    "GROQ_API_KEY",
    "LASTFM_API_KEY",
    "OPENROUTER_API_KEY",
    "ACOUSTICID_API_KEY",
    "MUSICBRAINZ_API_KEY",
    "DISCOGS_API_KEY",
    "SPOTIFY_CLIENT_ID",
    "SPOTIFY_CLIENT_SECRET",
    "APIFY_API_KEY",
):
    os.environ.pop(_env_key, None)

# ── Step 2: now it's safe to import musaeus / the disposable-vault harness ───
# (must stay below Step 1 — see module docstring)

import pytest  # noqa: E402

from tests.disposable_vault import (  # noqa: E402
    DisposableVault,
    PathGuard,
    TransportDenialHarness,
    make_disposable_vault,
)

# ── Step 3: install (but do not yet enable) the session-wide guards ──────────

_path_guard = PathGuard()
_path_guard.install()

_transport_harness = TransportDenialHarness()
_transport_harness.install()


@pytest.fixture(scope="session", autouse=True)
def _musaeus_safety_net():
    """
    Session-wide, always-on safety net (autouse — no test needs to request
    this explicitly). Confirmed via the P0-01 characterization pass that
    the full existing 287-test suite makes zero real-path accesses under
    PROTECTED_REAL_ROOTS and zero outbound socket connections, so enabling
    both guards for the whole session is safe by default and matches the
    design's "local-only / no network by default" posture (MCR-001/DR-06),
    rather than requiring every test to opt in individually.

    Enabled once for the whole session rather than per-test: PathGuard's
    underlying sys.addaudithook() cannot be removed once added (no CPython
    API for that), so re-adding it per test would stack hooks and add
    per-event overhead across the whole run for no benefit — toggling the
    single instance's .enabled flag is what scopes it, not reinstalling.
    """
    _path_guard.enable()
    yield
    _path_guard.disable()
    _transport_harness.uninstall()


@pytest.fixture(scope="session")
def path_guard() -> PathGuard:
    """The session-wide PathGuard instance, for tests that want to inspect
    `.attempts` or deliberately provoke+catch RealPathAccessError."""
    return _path_guard


@pytest.fixture(autouse=True)
def _no_real_musaeus_processes(monkeypatch):
    """Tests never see the machine's real MUSAEUS processes.

    The edition build refuses to start while other MUSAEUS work runs, and it
    asks the real process table (edition_build.pipeline_pids). Read from a
    test, that made results depend on what happened to be running: with a
    stand-in `musaeus run` alive, 6 edition tests failed (review of the brief,
    2026-10-07). A test that wants the guard to see work patches this itself.
    A test that runs the build as a subprocess is not covered: it reads the
    real table in its own process (3 still fail with a stand-in run alive).
    """
    from musaeus import edition_build

    monkeypatch.setattr(edition_build, "pipeline_pids", lambda: [])


@pytest.fixture(autouse=True)
def _restore_network_policy():
    """Put the process-wide network policy back after every test.

    The gateway in musaeus/network_policy.py is module-level mutable
    state. Before this fixture, a test that set ALLOWED and did not
    restore it left every later test in the session running against a
    permissive gateway -- so a safety assertion could pass in isolation
    and silently stop meaning anything in the full run. Found when a
    P0-14 test that read the policy passed alone and failed in the suite.

    Autouse and unconditional: a fixture that has to be requested is one
    a new test can forget to request, and the failure mode is invisible.
    """
    from musaeus.network_policy import get_gateway

    gateway = get_gateway()
    previous = gateway.policy
    try:
        yield
    finally:
        gateway.policy = previous
        # The record of attempts and denials is process-wide as well, so it is
        # cleared here: no test has to remember, and none inherits evidence
        # (or a stale denial) from the test before it.
        gateway.reset()


@pytest.fixture(scope="session")
def transport_harness() -> TransportDenialHarness:
    """The session-wide TransportDenialHarness instance, for tests that
    want to inspect `.attempts` or deliberately provoke+catch
    NetworkAccessDeniedError."""
    return _transport_harness


@pytest.fixture
def disposable_vault(tmp_path: Path) -> DisposableVault:
    """
    Primary per-test fixture: an isolated vault directory, MusicConfig,
    and disposable config-home/recovery/report roots, all rooted under
    this test's own tmp_path. See tests/disposable_vault.py for the full
    API (open_db(), new_context(), etc).
    """
    return make_disposable_vault(tmp_path)


# ── Tests that need symlinks ─────────────────────────────────────────────────
# Windows lets an account create symlinks only with admin rights or Developer
# Mode (WinError 1314 otherwise; Grey's work PC, 2026-11-12). Such tests are
# marked needs_symlinks and skip there instead of failing.


def _can_symlink(where: str | None) -> bool:
    """Probed where the tests will write: --basetemp may be another disk."""
    if where:
        os.makedirs(where, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=where) as d:
        try:
            os.symlink(d, os.path.join(d, "probe"), target_is_directory=True)
        except OSError:
            return False
    return True


# ── Fast/slow split ──────────────────────────────────────────────────────────
# Audio conversion, edition builds and full-pipeline tests take most of the
# suite's runtime. They stay in the default run; this marker lets
# `pytest -m "not slow"` give a quick pass over the pure logic tests.
SLOW_TEST_FILES = frozenset(
    {
        "test_alac_bake_decode_gate.py",
        "test_alac_bake_sample_fmt.py",
        "test_albumart_embed.py",
        "test_bake_timeouts.py",
        "test_bitrot.py",
        "test_build_aac_library_lufs_bake.py",
        "test_build_alac_library_lufs_bake.py",
        "test_canonicalize.py",
        "test_car_iphone_editions.py",
        "test_deep_scan.py",
        "test_edition_aac.py",
        "test_edition_bake.py",
        "test_ffmpeg_selftest.py",
        "test_finalize.py",
        "test_iphone_sync.py",
        "test_lossless_edition.py",
        "test_music_backup.py",
        "test_pipeline_end_to_end.py",
        "test_review86_transcode.py",
        "test_review88_loudness.py",
    }
)


def pytest_configure(config):
    config.addinivalue_line("markers", "needs_symlinks: the test creates symlinks")
    config.addinivalue_line(
        "markers",
        'slow: audio conversion, edition and full-pipeline tests; use -m "not slow"',
    )


def pytest_collection_modifyitems(config, items):
    slow = pytest.mark.slow
    for item in items:
        if Path(str(item.fspath)).name in SLOW_TEST_FILES:
            item.add_marker(slow)
    marked = [item for item in items if "needs_symlinks" in item.keywords]
    if marked and not _can_symlink(config.option.basetemp):
        skip = pytest.mark.skip(reason="this account may not create symlinks")
        for item in marked:
            item.add_marker(skip)
