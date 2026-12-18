"""Safety gate #329: direct scripts, detached jobs, and stale records.

The lock itself is kernel-backed (flock). What is tested here is the guard
around it: a stand-alone maintenance script or orphaned background job that
holds the exclusive lock is visible even though its argv is not a musaeus
subcommand, a dead holder record does not block anything, and a read-only
status/plan stays usable while a job runs.
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from musaeus.masters_lock import EXIT_BUSY, holders, masters_lock

ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX detached-process test")

HOLDER = (
    "import pathlib, sys, time\n"
    "from musaeus.masters_lock import hold_for_process\n"
    "runs, mark = sys.argv[1], pathlib.Path(sys.argv[2])\n"
    "hold_for_process(exclusive=True, what='scripts/apply_era_genres.py --apply', runs_root=runs)\n"
    "mark.write_text('HELD', encoding='utf-8')\n"
    "time.sleep(120)\n"
)

TRY_EXCLUSIVE = (
    "import sys\n"
    "from musaeus.masters_lock import hold_for_process\n"
    "hold_for_process(exclusive=True, what='scripts/repair_artist_casing.py --apply', "
    "runs_root=sys.argv[1])\n"
    "raise SystemExit(0)\n"
)


def _status_env(runs: Path, vault: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MUSAEUS_")}
    env.update(
        {
            "MUSAEUS_VAULT_ROOT": str(vault),
            "MUSAEUS_RUNS_ROOT": str(runs),
            "MUSAEUS_DB_PATH": str(vault / "musaeus.db"),
            "PYTHONPATH": str(ROOT),
        }
    )
    return env


def _start_detached(runs: Path, mark: Path, tmp_path: Path) -> subprocess.Popen:
    proc = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(runs), str(mark)],
        cwd=ROOT,
        env=_status_env(runs, tmp_path / "vault"),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    for _ in range(200):
        if mark.exists():
            return proc
        if proc.poll() is not None:
            raise AssertionError(
                f"holder exited early: {proc.stderr.read() if proc.stderr else ''}"
            )
        time.sleep(0.05)
    proc.kill()
    raise AssertionError("holder did not take the lock")


def test_a_detached_script_is_reported_and_blocks_a_writer(tmp_path):
    runs = tmp_path / "RUNS"
    runs.mkdir()
    vault = tmp_path / "vault"
    vault.mkdir()
    mark = tmp_path / "held"
    proc = _start_detached(runs, mark, tmp_path)
    try:
        env = _status_env(runs, vault)
        status = subprocess.run(
            [sys.executable, "-m", "musaeus.cli", "lock", "status"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert status.returncode == 1, status.stdout + status.stderr
        assert "apply_era_genres.py" in status.stdout
        assert str(proc.pid) in status.stdout

        # The holder is a direct script, not a musaeus argv, yet the planner
        # guard and description see it through its holder record. The subprocess
        # avoids the suite's autouse stub for in-process builds.
        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                "import json, sys; from musaeus import edition_build as eb; "
                "print(json.dumps(eb.pipeline_pids(sys.argv[1]))); "
                "print(eb.describe_work(eb.pipeline_pids(sys.argv[1]), sys.argv[1]))",
                str(runs),
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert probe.returncode == 0, probe.stdout + probe.stderr
        lines = probe.stdout.splitlines()
        assert proc.pid in json.loads(lines[0]), lines
        assert "apply_era_genres.py" in lines[1], lines

        second = subprocess.run(
            [sys.executable, "-c", TRY_EXCLUSIVE, str(runs)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert second.returncode == EXIT_BUSY, second.stdout + second.stderr
        assert "apply_era_genres.py" in second.stderr

        # A lock status query is read-only and did not take or disturb the lock.
        assert [int(h["pid"]) for h in holders(runs)] == [proc.pid]
    finally:
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=30)

    # Kill left the holder JSON behind (no finally ran). The dead pid is
    # ignored, status is clear, and the kernel released the lock so a writer runs.
    records = list((runs / "locks" / "masters.holders").glob("*.json"))
    assert records, "expected the killed holder's stale record to remain"
    assert any(json.loads(p.read_text(encoding="utf-8"))["pid"] == proc.pid for p in records)
    assert holders(runs) == []

    env = _status_env(runs, vault)
    status = subprocess.run(
        [sys.executable, "-m", "musaeus.cli", "lock", "status"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert status.returncode == 0, status.stdout + status.stderr
    assert "clear:" in status.stdout

    third = subprocess.run(
        [sys.executable, "-c", TRY_EXCLUSIVE, str(runs)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert third.returncode == 0, third.stdout + third.stderr


def test_decode_audit_and_stage_raw_batch_take_the_lock_only_when_writing(tmp_path):
    runs = tmp_path / "RUNS"
    runs.mkdir()
    raw = tmp_path / "raw"
    raw.mkdir()
    db = tmp_path / "musaeus.db"
    meta = tmp_path / "MetaData"
    env = {k: v for k, v in os.environ.items() if not k.startswith("MUSAEUS_")}
    env.update(
        {
            "MUSAEUS_VAULT_ROOT": str(tmp_path / "vault"),
            "MUSAEUS_RUNS_ROOT": str(runs),
            "MUSAEUS_DB_PATH": str(db),
            "MUSAEUS_META_DIR": str(meta),
            "PYTHONPATH": str(ROOT),
        }
    )
    with masters_lock(runs, exclusive=True, what="test holder"):
        for script, args in (
            ("decode_audit.py", []),
            ("stage_raw_batch.py", ["--raw-root", str(raw)]),
        ):
            r = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / script), *args],
                cwd=tmp_path,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert r.returncode == EXIT_BUSY, r.stdout + r.stderr
            assert "NOT RUN" in r.stderr

    # The dry-run / status side stays usable while another job holds the lock
    # and writes nothing -- not even a schema migration or a manifest.
    with masters_lock(runs, exclusive=True, what="test holder"):
        before = {p.name: p.stat().st_mtime_ns for p in tmp_path.iterdir() if p.is_file()}
        r = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "decode_audit.py"), "--dry-run"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert not db.exists(), r.stdout + r.stderr
        r = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "stage_raw_batch.py"),
                "--raw-root",
                str(raw),
                "--status",
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert r.returncode == 2, r.stdout + r.stderr
        assert "does not exist" in r.stdout + r.stderr
        assert not db.exists()
        assert not (meta / "raw_rebuild_manifest.csv").exists()
        after = {p.name: p.stat().st_mtime_ns for p in tmp_path.iterdir() if p.is_file()}
        assert after == before

    # An old catalogue without the decode columns is read, never migrated,
    # by a dry run while a writer holds the lock.
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE archive (id INTEGER PRIMARY KEY, status TEXT, artist TEXT, "
        "title TEXT, file_path TEXT, duration REAL, size_bytes INTEGER, codec TEXT)"
    )
    conn.execute(
        "INSERT INTO archive (status, artist, title, file_path, duration, size_bytes, codec) "
        "VALUES ('CATALOGUED', 'A', 'One', '/tmp/one.m4a', 1.0, 10, 'alac')"
    )
    conn.commit()
    conn.close()
    with masters_lock(runs, exclusive=True, what="test holder"):
        r = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "decode_audit.py"), "--dry-run"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert "1 file(s) would be decoded" in r.stdout, r.stdout
    conn = sqlite3.connect(db)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(archive)")}
    conn.close()
    assert "decode_checked_at" not in cols and "decode_ok" not in cols


def test_canon_review_apply_takes_the_lock_but_dry_run_does_not(tmp_path):
    runs = tmp_path / "RUNS"
    runs.mkdir()
    vault = tmp_path / "vault"
    vault.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("MUSAEUS_")}
    env.update(
        {
            "MUSAEUS_VAULT_ROOT": str(vault),
            "MUSAEUS_RUNS_ROOT": str(runs),
            "MUSAEUS_DB_PATH": str(vault / "musaeus.db"),
            "MUSAEUS_META_DIR": str(vault / "MetaData"),
            "PYTHONPATH": str(ROOT),
        }
    )
    script = ROOT / "scripts" / "musaeus_canon_review.py"
    with masters_lock(runs, exclusive=True, what="test holder"):
        write = subprocess.run(
            [sys.executable, str(script), "apply", "--fixes", str(tmp_path / "none.csv")],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert write.returncode == EXIT_BUSY, write.stdout + write.stderr
        assert "NOT RUN" in write.stderr

        dry = subprocess.run(
            [
                sys.executable,
                str(script),
                "apply",
                "--fixes",
                str(tmp_path / "none.csv"),
                "--dry-run",
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert dry.returncode != EXIT_BUSY, dry.stdout + dry.stderr
        assert "NOT RUN" not in dry.stderr


def test_malformed_holder_records_are_ignored_without_a_traceback(tmp_path):
    runs = tmp_path / "RUNS"
    locks = runs / "locks"
    records = locks / "masters.holders"
    records.mkdir(parents=True)
    (locks / "masters.lock").write_text("", encoding="utf-8")
    for name, payload in (
        ("bad-pid.json", '{"pid": "bogus", "what": "x", "mode": "exclusive"}'),
        ("null.json", "null"),
        ("list.json", "[]"),
        ("zero.json", '{"pid": 0, "mode": "exclusive"}'),
    ):
        (records / name).write_text(payload, encoding="utf-8")
    assert holders(runs) == []
    vault = tmp_path / "vault"
    vault.mkdir()
    status = subprocess.run(
        [sys.executable, "-m", "musaeus.cli", "lock", "status"],
        cwd=ROOT,
        env=_status_env(runs, vault),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert status.returncode == 0, status.stdout + status.stderr
    assert "clear:" in status.stdout


def test_pid_reuse_does_not_turn_a_stale_holder_record_into_busy(tmp_path):
    runs = tmp_path / "RUNS"
    locks = runs / "locks"
    records = locks / "masters.holders"
    records.mkdir(parents=True)
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        stale = records / "stale.json"
        stale.write_text(
            json.dumps(
                {
                    "pid": unrelated.pid,
                    "what": "scripts/old_job.py --apply",
                    "mode": "exclusive",
                    "since": "2026-01-01 00:00:00",
                }
            ),
            encoding="utf-8",
        )
        # No lock file at all: the record cannot describe a live holder.
        assert holders(runs) == []
        (locks / "masters.lock").write_text("", encoding="utf-8")
        # With a leftover lock file and no current flock, it is still stale.
        assert holders(runs) == []
        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                "import json, sys; from musaeus import edition_build as eb; "
                "print(json.dumps(eb.pipeline_pids(sys.argv[1])))",
                str(runs),
            ],
            cwd=ROOT,
            env=_status_env(runs, tmp_path / "vault"),
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert probe.returncode == 0, probe.stdout + probe.stderr
        assert unrelated.pid not in json.loads(probe.stdout)
    finally:
        unrelated.kill()
        unrelated.wait(timeout=30)


def test_pid_reuse_is_ignored_even_while_another_job_holds_the_lock(tmp_path):
    runs = tmp_path / "RUNS"
    runs.mkdir()
    vault = tmp_path / "vault"
    vault.mkdir()
    mark = tmp_path / "held"
    proc = _start_detached(runs, mark, tmp_path)
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        records = runs / "locks" / "masters.holders"
        fake = records / "stale-reused.json"
        fake.write_text(
            json.dumps(
                {
                    "pid": unrelated.pid,
                    "what": "scripts/stale.py --apply",
                    "mode": "exclusive",
                    "start_token": "0",
                }
            ),
            encoding="utf-8",
        )
        live = holders(runs)
        assert [int(h["pid"]) for h in live] == [proc.pid]
        assert all("scripts/stale.py" not in str(h.get("what")) for h in live)
        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                "import json, sys; from musaeus import edition_build as eb; "
                "print(json.dumps(eb.pipeline_pids(sys.argv[1])))",
                str(runs),
            ],
            cwd=ROOT,
            env=_status_env(runs, vault),
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert probe.returncode == 0, probe.stdout + probe.stderr
        pids = json.loads(probe.stdout)
        assert proc.pid in pids and unrelated.pid not in pids
    finally:
        unrelated.kill()
        unrelated.wait(timeout=30)
        if proc.poll() is None:
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=30)


def test_the_idle_wrappers_use_the_lock_gate_not_pgrep():
    for name in ("idle_run.sh", "idle_forge.sh"):
        text = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        assert "lock status" in code, name
        assert "pgrep" not in code, name
