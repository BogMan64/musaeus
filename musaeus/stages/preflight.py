#!/usr/bin/env python3
"""
MUSAEUS — Preflight Stage

Environment/dependency sanity checks, run before the real pipeline stages.
Ported from ORPHEUS's SCRIPTS/preflight_orpheus.py structure: an OK/WARN/FAIL
accumulator that runs every check regardless of earlier failures, then reports
everything at once. The stage itself never aborts — validate() raises
StageError only if something makes every other check meaningless (e.g. the
config/paths can't even be resolved). Otherwise it's the CALLER's decision
whether a FAIL should block the rest of the run, matching ORPHEUS's own
split: interactive/console-style callers can treat a FAIL as fatal, while an
unattended overnight run can log it and continue.

What it checks, in order:
  1. Required directories exist / are creatable (inbox, staging, quarantine,
     runs, meta_dir) and are writable.
  2. External commands MUSAEUS actually depends on are on PATH: ffmpeg,
     ffprobe (loudness/transcode/integrity/auditor/albumart), fpcalc
     (acousticid), fdkaac (car and iPhone editions). Each failure includes
     a concrete install hint.
  3. Python packages MUSAEUS actually imports: mutagen and rapidfuzz (both
     required dependencies).
  4. Disk space on the vault's filesystem -- two-tier fail/warn, wired to
     the same MIN_FREE_GB convention musaeus_overnight.sh already uses
     (not a new hardcoded threshold).
  5. Database integrity: PRAGMA integrity_check, plus a basic connectivity
     + row-count sanity check. ORPHEUS treats this as a hard-stop-worthy
     condition (interactive callers get a "continue anyway?" prompt); here
     a FAIL is reported the same way as everything else and left to the
     caller.
  6. Stale WAL/SHM files from a previous crashed run (cleanup, not a
     failure -- matches ORPHEUS's cleanup_stale_wal_shm()).

Unlike ORPHEUS's version, this only checks what MUSAEUS's own stages
actually import/call (no PIL/requests/itunespy -- MUSAEUS doesn't use
them). See module docstring history if that changes.

Interactive auto-install (2026-08-17, Grey's call): when run() (never
dry_run()) is invoked from a real terminal (sys.stdin.isatty()) and any
required command or package is missing, preflight asks ONE batch
confirmation ("Install: ffmpeg, mutagen? [Y/n]") covering everything
missing, not a prompt per item. On yes, missing apt packages are
installed via one `sudo apt-get install -y ...` call and missing pip
packages via one `pip install ...` call, each check is re-run to confirm
it actually worked, and the outcome is reported like any other check.
Deliberately still report-only, exactly as before, when there's no TTY
(cron/overnight/piped) or the user declines -- auto-installing without a
human present would be the unattended-automation risk this project's
whole discipline exists to avoid (see scope doc SOP #10); auto-installing
after a human explicitly ran preflight and confirmed is a different,
accepted case (Grey, 2026-08-17).

Also offers to launch the existing API-key manager
(musaeus.setup.run_api_key_manager) under the same interactive-only
condition, rather than reimplementing key entry here.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .. import loudness
from ..context import RunContext, StageResult
from ..install_hint import install_hint
from ..windows_paths import LONG_PATHS_OFF, long_paths_on
from . import corrupt
from .base import BaseStage
from .deny_list import DenyListStage

logger = logging.getLogger(__name__)

# Two-tier disk space thresholds (GB). Matches musaeus_overnight.sh's
# MIN_FREE_GB=50 convention for the "unusable" floor; WARN_FREE_GB is a
# softer heads-up tier below which things are getting tight but not yet
# blocked.
FAIL_FREE_GB = 50
WARN_FREE_GB = 100

# External commands each real MUSAEUS stage depends on, with the stage(s)
# that need them and the apt package that provides them (ffmpeg/ffprobe
# both come from the same "ffmpeg" package -- deduped before install).
_REQUIRED_COMMANDS: tuple[tuple[str, str, str], ...] = (
    ("ffmpeg", "forge, transcode, integrity, auditor, albumart", "ffmpeg"),
    ("ffprobe", "forge, transcode, integrity, auditor, albumart", "ffmpeg"),
    ("fpcalc", "acousticid", "libchromaprint-tools"),
    ("fdkaac", "edition-build car, iphone", "fdkaac"),
)

# Claude Code's edit-guard hook. A long-running Python process executes the
# modules it imported at STARTUP, so editing a module it has not yet imported
# makes it load new code against old dependencies -- a mixture, not a
# rollback. That silently cost the ForClaudeHandoff doc of a 42-hour run on
# 2026-09-05. The hook warns when a MUSAEUS .py is modified mid-run; this
# file checks the hook is actually there, because a hook that never loaded
# looks exactly like one that had nothing to say.
_CLAUDE_SETTINGS = Path.home() / ".claude" / "settings.json"
_EDIT_GUARD_SCRIPT = Path.home() / ".claude" / "hooks" / "musaeus_pipeline_guard.sh"

_FFMPEG_SELFTEST_STATE = "ffmpeg_selftest.json"
_FFMPEG_SELFTEST_FAILURE = (
    "no longer reports damaged files the way MUSAEUS expects; damage checks cannot be trusted"
)


class PreflightStage(BaseStage):
    """
    Preflight — environment sanity checks. Report-only: never mutates
    files or the archive table. Always safe to run, including in dry-run.
    """

    NAME = "preflight"
    # Report-only: it checks the environment and writes nothing but its own
    # delete-after write-probe. Declared rather than left to the default so
    # "makes no claim" is a decision on the record, not an omission.
    CLAIMS_EFFECT = False

    def __init__(self) -> None:
        super().__init__()
        # Populated by _check_commands()/_check_packages(), consumed by
        # _offer_installs() -- reset per instance, and PreflightStage is
        # instantiated fresh per run (see cli.py), so this never leaks
        # state between runs.
        self._missing_apt: dict[str, str] = {}  # cmd -> apt package name
        self._missing_pip: list[str] = []
        # Optional extras (cover-art OCR). Missing them is a WARN, never a FAIL;
        # they are offered for install alongside the required packages.
        self._optional_pip: list[str] = []
        # Unlike the other report-only preflight failures, this one makes it
        # unsafe to let a pipeline alter files. The runner checks this narrow
        # flag after it has printed the report.
        self.ffmpeg_selftest_failed = False
        #: The FAIL lines of the report just made, kept so the runner can stop
        #: before a later stage changes a file (Grey, 2026-11-25).
        self.failures: list[str] = []
        #: The FAIL lines that mean this run cannot safely write. Only these
        #: stop a run; a missing tool is reported and the run goes on, because
        #: a stage that needs the tool fails and names it (Grey, 2026-11-26).
        self.blocking_failures: list[str] = []
        #: The FAIL lines the dependency checks wrote. A repair re-runs those
        #: checks, so the old line has to go with them: keeping it stopped the
        #: run on a dependency the machine had just installed (CodeRabbit, #333).
        self._dependency_fails: set[str] = set()

    def validate(self, ctx: RunContext) -> None:
        # Nothing to validate before validating -- if ctx/config didn't
        # resolve, RunContext construction itself would already have failed.
        pass

    # ── Individual checks ────────────────────────────────────────────────────

    def _check_directories(self, ctx: RunContext, ok: list, warn: list, fail: list) -> None:
        dirs = {
            "inbox": ctx.inbox,
            "staging": ctx.staging,
            "quarantine": ctx.quarantine,
            "runs_root": ctx.runs_root,
        }
        for label, path in dirs.items():
            if not path.exists():
                try:
                    path.mkdir(parents=True, exist_ok=True)
                    ok.append(f"{label}: created {path}")
                except OSError as exc:
                    self._block(fail, f"{label}: cannot create {path} ({exc})")
                    continue
            else:
                ok.append(f"{label}: exists ({path})")

            # Writability check: write + delete a marker file.
            probe = path / ".musaeus_preflight_write_test"
            try:
                probe.write_text("ok", encoding="utf-8")
                probe.unlink()
            except OSError as exc:
                self._block(fail, f"{label}: not writable ({path}): {exc}")

    def _check_archive_lock(self, ctx: RunContext, ok: list, warn: list, fail: list) -> None:
        """Say the archive is immutable BEFORE five writers fail on it.

        tagger, forge, bpm, identity_tags and albumart all put a written copy
        in place of the master (safe_save.change_beside), which the kernel
        refuses while the file carries the immutable flag. Measured
        2026-11-25: 7,975 of 7,975 masters carry it, and the last tagger run
        had 0 changes -- so the fault was one album fix away and invisible.

        A WARN, not a FAIL: a run with nothing to change needs no unlock, and
        stopping every run because the archive is protected would be wrong.
        """
        archive = getattr(ctx.config, "alac_archive", None)
        if archive is None or not Path(archive).is_dir():
            return  # nothing to read; the directories check owns the missing archive
        from ..immutability import lock_hint, locked_in, unlock_hint

        n, examples = locked_in(archive)
        if not n:
            # Not "writable": a file that could not be opened is counted as
            # unlocked, so the scan supports only this narrower claim.
            ok.append(f"archive lock flag: no immutable files detected under {archive}")
            return
        warn.append(
            f"archive is locked: {n:,} master file(s) carry the immutable flag "
            f"(e.g. {examples[0].name}). tagger, forge, bpm, identity_tags and "
            "albumart cannot write them, and will stop with 'the file is "
            f"immutable'. To change master tags: {unlock_hint(archive)}, "
            f"run the stage, then {lock_hint(archive)}."
        )

    def _check_commands(self, ok: list, warn: list, fail: list) -> None:
        for cmd, used_by, apt_pkg in _REQUIRED_COMMANDS:
            found = shutil.which(cmd)
            if found:
                ok.append(f"{cmd}: found ({found})")
            else:
                self._dependency_fail(
                    fail,
                    f"{cmd}: not found on PATH -- required by {used_by}. "
                    f"Fix: {install_hint(apt_pkg)}",
                )
                if sys.platform != "win32":  # no apt there to offer
                    self._missing_apt[cmd] = apt_pkg

    @staticmethod
    def _ffmpeg_version() -> str | None:
        """Return ffmpeg's first version line, or None when it cannot run."""
        try:
            proc = subprocess.run(
                ["ffmpeg", "-version"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        lines = (proc.stdout or b"").decode("utf-8", "replace").splitlines()
        return lines[0].strip() if proc.returncode == 0 and lines else None

    @staticmethod
    def _selftest_state_path(ctx: RunContext) -> Path:
        return ctx.config.runs_root / _FFMPEG_SELFTEST_STATE

    @staticmethod
    def _read_ffmpeg_selftest_state(path: Path) -> dict:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _cut_file_stderr(path: Path) -> str:
        """Capture the corruption decoder's raw stderr for a handoff note."""
        try:
            proc = subprocess.run(
                ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-vn", "-f", "null", "-"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"<could not capture ffmpeg stderr: {type(exc).__name__}: {exc}>"
        return (proc.stderr or b"").decode("utf-8", "replace")

    @staticmethod
    def _run_ffmpeg_selftest() -> tuple[bool, str, str]:
        """Exercise MUSAEUS's actual damage detectors on a tiny ALAC canary."""
        with tempfile.TemporaryDirectory(prefix="musaeus_ffmpeg_selftest_") as temp_dir:
            clean = Path(temp_dir) / "clean.m4a"
            cut = Path(temp_dir) / "cut.m4a"
            try:
                made = subprocess.run(
                    [
                        "ffmpeg",
                        "-nostdin",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-y",
                        "-f",
                        "lavfi",
                        "-i",
                        "anoisesrc=d=3",
                        "-c:a",
                        "alac",
                        "-movflags",
                        "+faststart",
                        str(clean),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    timeout=30,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                return False, f"could not create ALAC canary ({type(exc).__name__}: {exc})", ""
            if made.returncode != 0 or not clean.exists():
                return (
                    False,
                    "could not create ALAC canary",
                    (made.stderr or b"").decode("utf-8", "replace"),
                )

            try:
                payload = clean.read_bytes()
                cut.write_bytes(payload[: int(len(payload) * 0.6)])
            except OSError as exc:
                return False, f"could not create cut ALAC canary ({exc})", ""
            cut_stderr = PreflightStage._cut_file_stderr(cut)

            clean_loudness = loudness.measure_loudness(clean)[2]
            try:
                clean_decode, _ = corrupt.ffmpeg_decode_check(clean)
            except corrupt.DecodeUnavailable as exc:
                return False, f"whole-file corruption decoder unavailable ({exc})", cut_stderr
            if clean_loudness not in {"ok", "silence"}:
                return False, f"loudness marked the whole ALAC {clean_loudness!r}", cut_stderr
            if not clean_decode:
                return False, "corruption decoder marked the whole ALAC damaged", cut_stderr

            cut_loudness = loudness.measure_loudness(cut)[2]
            try:
                cut_decode, _ = corrupt.ffmpeg_decode_check(cut)
            except corrupt.DecodeUnavailable as exc:
                return False, f"cut-file corruption decoder unavailable ({exc})", cut_stderr
            if cut_loudness != "damaged":
                return (
                    False,
                    f"loudness did not mark the cut ALAC damaged (got {cut_loudness!r})",
                    cut_stderr,
                )
            if cut_decode:
                return False, "corruption decoder marked the cut ALAC clean", cut_stderr
            return True, "", cut_stderr

    @staticmethod
    def _write_ffmpeg_selftest_handoff(
        ctx: RunContext, version: str, failed_check: str, stderr: str
    ) -> Path | None:
        try:
            handoffs = ctx.config.runs_root / "HANDOFFS"
            handoffs.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            path = handoffs / f"ffmpeg_selftest_FAILED_{stamp}.txt"
            path.write_text(
                "Paste this note into any AI chat for help diagnosing the ffmpeg compatibility failure.\n\n"
                f"ffmpeg version line: {version}\n"
                f"OS: {platform.platform()}\n"
                f"Check that failed: {failed_check}\n"
                "Expected: the intact ALAC is clean, while the 60%-byte cut ALAC is damaged "
                "in both MUSAEUS detectors.\n\n"
                "Exact stderr from ffmpeg decoding the cut ALAC:\n"
                f"{stderr}\n",
                encoding="utf-8",
            )
            return path
        except OSError as exc:
            logger.error("[preflight] could not write ffmpeg self-test handoff: %s", exc)
            return None

    def _check_ffmpeg_selftest(self, ctx: RunContext, ok: list, warn: list, fail: list) -> None:
        """Run the ALAC damage canary once per installed ffmpeg version."""
        if shutil.which("ffmpeg") is None:
            warn.append(
                "ffmpeg self-test: skipped because ffmpeg is not found (the command check reports this)"
            )
            return
        version = self._ffmpeg_version()
        if version is None:
            fail.append("ffmpeg self-test: could not read ffmpeg -version")
            self.ffmpeg_selftest_failed = True
            return

        state_path = self._selftest_state_path(ctx)
        state = self._read_ffmpeg_selftest_state(state_path)
        if state.get("version") == version and state.get("result") == "pass":
            ok.append(f"ffmpeg self-test: already passed for {version}")
            return

        passed, failed_check, stderr = self._run_ffmpeg_selftest()
        if passed:
            try:
                state_path.write_text(
                    json.dumps(
                        {
                            "version": version,
                            "result": "pass",
                            "date": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        },
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                )
            except OSError as exc:
                # The test passed; only the memory of it is lost, so it reruns next time.
                warn.append(
                    f"ffmpeg self-test: passed for {version}, but could not save the result ({exc})"
                )
                return
            ok.append(f"ffmpeg self-test: passed for {version}")
            return

        handoff = self._write_ffmpeg_selftest_handoff(ctx, version, failed_check, stderr)
        detail = (
            f"; handoff: {handoff}" if handoff is not None else "; could not write handoff note"
        )
        fail.append(f"{version} {_FFMPEG_SELFTEST_FAILURE}{detail}")
        self.ffmpeg_selftest_failed = True

    def _check_packages(self, ok: list, warn: list, fail: list) -> None:
        # Hard dependency: pyproject.toml declares this, tagger/forge import it.
        try:
            import mutagen  # noqa: F401

            ok.append(f"mutagen: available (v{mutagen.version_string})")
        except ImportError:
            self._block(
                fail,
                "mutagen: not installed -- required by forge, tagger. Fix: pip install mutagen",
            )
            self._missing_pip.append("mutagen")

        # Hard dependency: pyproject.toml lists it, and neardupe fails the run
        # without it.
        try:
            import rapidfuzz  # noqa: F401

            ok.append("rapidfuzz: available")
        except ImportError:
            self._block(
                fail,
                "rapidfuzz: not installed -- required for neardupe and fuzzy matching. "
                "Fix: pip install -e .",
            )
            self._missing_pip.append("rapidfuzz")

        # Optional extra: cover-art OCR (musaeus/cover_ocr.py). Without it the
        # rest of MUSAEUS runs; only `musaeus cover-ocr` cannot read covers.
        try:
            import rapidocr_onnxruntime  # noqa: F401

            ok.append("rapidocr-onnxruntime: available (cover-art OCR)")
        except ImportError:
            warn.append(
                "rapidocr-onnxruntime: not installed -- optional, needed for cover-art OCR "
                '(reading album names off covers). Fix: pip install -e ".[ocr]" '
                "or: pip install rapidocr-onnxruntime"
            )
            self._optional_pip.append("rapidocr-onnxruntime")

    def _check_disk_space(self, ctx: RunContext, ok: list, warn: list, fail: list) -> None:
        try:
            usage = shutil.disk_usage(str(ctx.vault_root))
            free_gb = usage.free / (1024**3)
            label = f"disk free on {ctx.vault_root}: {free_gb:.1f} GB"
            if free_gb < FAIL_FREE_GB:
                self._block(fail, f"{label} (< {FAIL_FREE_GB} GB -- critically low)")
            elif free_gb < WARN_FREE_GB:
                warn.append(f"{label} (< {WARN_FREE_GB} GB -- getting tight)")
            else:
                ok.append(label)
        except OSError as exc:
            warn.append(f"could not check disk space on {ctx.vault_root}: {exc}")

    def _check_db_integrity(self, ctx: RunContext, ok: list, warn: list, fail: list) -> None:
        try:
            rows = ctx.conn.execute("PRAGMA integrity_check").fetchall()
            integrity = "; ".join(r[0] for r in rows) if rows else "ok"
            if integrity == "ok":
                ok.append(f"db integrity_check: ok ({ctx.config.db_path})")
            else:
                self._block(fail, f"db integrity_check FAILED: {integrity} ({ctx.config.db_path})")
        except sqlite3.Error as exc:
            self._block(fail, f"db integrity_check could not run: {exc}")
            return

        try:
            count = ctx.conn.execute("SELECT COUNT(*) FROM archive").fetchone()[0]
            ok.append(f"archive table: accessible, {count} row(s)")
        except sqlite3.Error as exc:
            self._block(fail, f"archive table not accessible: {exc}")

    def _check_stale_wal(self, ctx: RunContext, ok: list, warn: list, fail: list) -> None:
        """
        Report leftover -wal/-shm files from a previous crashed process.
        Report-only here (not deleted) -- unlike ORPHEUS's
        cleanup_stale_wal_shm(), preflight must not mutate anything before
        the caller has decided whether to proceed. A live -wal/-shm pair is
        completely normal for an open WAL-mode connection (this stage's own
        ctx.conn included), so this is informational, never a fail.
        """
        db_path = ctx.config.db_path
        for suffix in ("-wal", "-shm"):
            p = Path(str(db_path) + suffix)
            if p.exists():
                ok.append(
                    f"{p.name}: present ({p.stat().st_size} bytes) -- normal for an open WAL connection"
                )

    # ── Interactive, run()-only (never dry_run()) ───────────────────────────────

    @staticmethod
    def _confirm(prompt: str, default: bool = False) -> bool:
        suffix = " [Y/n]" if default else " [y/N]"
        try:
            val = input(f"  {prompt}{suffix}: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            # Ctrl-C and Ctrl-D are not an answer. Returning the default made
            # "Install now? [Y/n]" run sudo apt-get and pip install on Ctrl-D
            # and Ctrl-C (audit M8). Only an explicit blank Enter takes the
            # default.
            print()
            return False
        if not val:
            return default
        return val in ("y", "yes")

    def _block(self, fail: list, line: str) -> None:
        """Record a FAIL that means this run cannot safely write.

        Only these stop a run. A missing command-line tool is a FAIL in the
        report and nothing more: `_offer_installs` offers to install it when
        someone is at the keyboard, and its `Fix:` line is printed when nobody
        is (Grey, 2026-11-26).
        """
        fail.append(line)
        self.blocking_failures.append(line)

    def _dependency_fail(self, fail: list, line: str) -> None:
        """Record a dependency FAIL, remembering it so a repair can withdraw it."""
        fail.append(line)
        self._dependency_fails.add(line)

    def _offer_installs(self, ok: list, warn: list, fail: list) -> None:
        """
        One batch Y/n covering everything missing, not a prompt per item
        (Grey, 2026-08-17). Only called from run() when sys.stdin.isatty();
        dry_run() never reaches this.
        """
        apt_pkgs = sorted(set(self._missing_apt.values()))
        pip_pkgs = sorted(set(self._missing_pip))
        optional_pip = sorted(set(getattr(self, "_optional_pip", [])) - set(pip_pkgs))
        if not apt_pkgs and not pip_pkgs and not optional_pip:
            return

        if apt_pkgs or pip_pkgs:
            names = apt_pkgs + pip_pkgs
            print(
                f"\n  Preflight found {len(names)} missing dependenc{'y' if len(names) == 1 else 'ies'}: {', '.join(names)}"
            )
            if not self._confirm("Install now?", default=True):
                ok.append("dependency auto-install: declined, left as report-only")
                apt_pkgs = []
                pip_pkgs = []
        install_pip = list(pip_pkgs)

        if optional_pip:
            print(
                "\n  Optional: cover-art OCR reads the text off a cover image "
                f"({', '.join(optional_pip)}). A run does not need it."
            )
            if self._confirm(f"Install {', '.join(optional_pip)} now?", default=False):
                install_pip.extend(optional_pip)
            else:
                ok.append("optional OCR auto-install: declined, left as report-only")

        if not apt_pkgs and not install_pip:
            return
        pip_pkgs = install_pip

        if apt_pkgs:
            cmd = ["sudo", "apt-get", "install", "-y", *apt_pkgs]
            print(f"    Running: {' '.join(cmd)}")
            try:
                result = subprocess.run(cmd, capture_output=False)
                if result.returncode == 0:
                    ok.append(f"apt install: {', '.join(apt_pkgs)} -- exit 0")
                else:
                    fail.append(f"apt install: {', '.join(apt_pkgs)} -- exit {result.returncode}")
            except OSError as exc:
                fail.append(
                    f"apt install: {', '.join(apt_pkgs)} -- could not run sudo/apt-get: {exc}"
                )

        if pip_pkgs:
            cmd = [sys.executable, "-m", "pip", "install", *pip_pkgs]
            print(f"    Running: {' '.join(cmd)}")
            try:
                result = subprocess.run(cmd, capture_output=False)
                if result.returncode == 0:
                    ok.append(f"pip install: {', '.join(pip_pkgs)} -- exit 0")
                else:
                    fail.append(f"pip install: {', '.join(pip_pkgs)} -- exit {result.returncode}")
            except OSError as exc:
                fail.append(f"pip install: {', '.join(pip_pkgs)} -- could not run pip: {exc}")

        # Re-run the two checks to confirm the install actually worked,
        # rather than trusting the installer's exit code alone. The first
        # pass's lines go first: a dependency the repair fixed must not leave
        # a FAIL behind that stops the run anyway. A dependency still missing
        # is re-added by the re-check, so it still stops.
        fail[:] = [line for line in fail if line not in self._dependency_fails]
        self._dependency_fails.clear()
        self._missing_apt.clear()
        self._missing_pip.clear()
        if hasattr(self, "_optional_pip"):
            self._optional_pip.clear()
        self._check_commands(ok, warn, fail)
        self._check_packages(ok, warn, fail)

    def _offer_api_keys(self, ok: list) -> None:
        """
        Reuses the existing, already-wired API-key manager
        (musaeus.setup.run_api_key_manager, console.py's own "Enter/Update
        API Keys" menu) instead of reimplementing key entry here. Its
        per-key "Update this key? [y/N]" + blank-to-skip pattern already
        matches what Grey asked for.
        """
        if not self._confirm("Do you have new API keys to add?", default=False):
            return
        from ..setup import run_api_key_manager

        run_api_key_manager()
        ok.append("API key manager: invoked interactively")

    # ── Shared logic ──────────────────────────────────────────────────────────

    def _check_edit_guard_hook(self, ok: list, warn: list, fail: list) -> None:
        """
        Confirm Claude Code's edit-guard hook is installed and runnable.

        Report-only, and skipped entirely when Claude Code is not installed:
        this checks the operator's tooling, not MUSAEUS itself. Never a FAIL
        -- a missing hook makes a mistake harder to notice, it does not make
        the run wrong.

        Deliberately reads only the hook COMMAND strings. settings.json also
        holds env blocks and API headers, which must never reach a log.
        """
        if not _CLAUDE_SETTINGS.exists():
            return  # No Claude Code on this machine; nothing to guard.

        try:
            settings = json.loads(_CLAUDE_SETTINGS.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            # A settings file that does not parse is ignored wholesale, which
            # takes every hook in it down silently -- exactly the failure this
            # check exists to surface.
            warn.append(
                f"claude settings.json does not parse ({type(exc).__name__}); "
                "every hook in it is silently disabled"
            )
            return

        if not isinstance(settings, dict):
            warn.append("claude settings.json is not a JSON object; hooks cannot load")
            return

        hooks = settings.get("hooks")
        entries = hooks.get("PreToolUse", []) if isinstance(hooks, dict) else []
        commands = [
            hook.get("command", "")
            for entry in entries
            if isinstance(entry, dict)
            for hook in entry.get("hooks", [])
            if isinstance(hook, dict) and hook.get("type") == "command"
        ]

        if not any(str(_EDIT_GUARD_SCRIPT) in c for c in commands):
            warn.append(
                "edit-guard hook is not registered in claude settings.json; "
                "editing a MUSAEUS .py during a run will not warn"
            )
        elif not _EDIT_GUARD_SCRIPT.exists():
            warn.append(f"edit-guard hook registered but missing: {_EDIT_GUARD_SCRIPT}")
        elif not os.access(_EDIT_GUARD_SCRIPT, os.X_OK):
            warn.append(
                f"edit-guard hook is not executable: {_EDIT_GUARD_SCRIPT}; "
                "it fails silently on every edit"
            )
        else:
            ok.append(
                "edit-guard hook: registered in settings.json and executable "
                "(whether the running editor has LOADED it is not visible from here)"
            )

    def _run_checks(self, ctx: RunContext, dry_run: bool) -> tuple[list, list, list]:
        ok: list[str] = []
        warn: list[str] = []
        fail: list[str] = []

        self._check_directories(ctx, ok, warn, fail)
        self._check_archive_lock(ctx, ok, warn, fail)
        self._check_commands(ok, warn, fail)
        # A preview is intentionally zero-mutation. The canary writes its
        # version cache on success, so reserve it for a real preflight run.
        if dry_run:
            ok.append("ffmpeg self-test: not run in dry-run mode")
        else:
            self._check_ffmpeg_selftest(ctx, ok, warn, fail)
        self._check_packages(ok, warn, fail)
        self._check_disk_space(ctx, ok, warn, fail)
        self._check_db_integrity(ctx, ok, warn, fail)
        self._check_stale_wal(ctx, ok, warn, fail)
        self._check_edit_guard_hook(ok, warn, fail)
        self._check_windows_long_paths(ok, warn, fail)

        return ok, warn, fail

    def _check_windows_long_paths(self, ok: list, warn: list, fail: list) -> None:
        """Say so before the run starts (Grey, 2026-11-13), not only in doctor."""
        if long_paths_on() is False:
            warn.append(LONG_PATHS_OFF)

    def _report(self, ctx: RunContext, dry_run: bool) -> StageResult:
        result = self._make_result(dry_run=dry_run)
        self.blocking_failures = []
        ok, warn, fail = self._run_checks(ctx, dry_run)

        # Interactive-only, and only for a real run -- dry_run() must stay
        # zero-mutation per BaseStage's contract, and a non-interactive
        # caller (cron, overnight, piped) gets no prompt at all, same
        # report-only behavior as before this feature existed.
        # `musaeus start` runs preflight itself, then the pipeline: the
        # pipeline's own preflight must not ask the same two questions again.
        # It still reports, and still stops the run on a blocking FAIL.
        if not dry_run and sys.stdin.isatty() and not os.environ.get("MUSAEUS_START"):
            self._offer_installs(ok, warn, fail)
            self._offer_api_keys(ok)

        # Read after the install offers, so a dependency that could not be
        # installed counts as the FAIL it is.
        self.failures = list(fail)

        result.files_processed = len(ok) + len(warn) + len(fail)
        result.files_changed = len(ok)
        result.files_skipped = len(warn)
        result.files_errored = len(fail)

        for item in ok:
            result.notes.append(f"  OK    {item}")
        for item in warn:
            result.notes.append(f"  WARN  {item}")
        for item in fail:
            result.notes.append(f"  FAIL  {item}")
            result.errors.append(item)
            logger.error("[preflight] %s", item)

        if self.ffmpeg_selftest_failed:
            result.success = False
            result.notes.append(
                "ffmpeg self-test failed: musaeus run will stop before later stages can change files"
            )

        result.notes.append(f"Preflight: {len(ok)} OK, {len(warn)} WARN, {len(fail)} FAIL")
        if self.blocking_failures:
            result.notes.append(
                f"Preflight: {len(self.blocking_failures)} FAIL stop(s) the run; "
                "the rest are reported only"
            )

        # Report-only: preflight itself never fails the stage result over a
        # FAIL condition -- it's a report, and the caller (interactive CLI,
        # overnight script, or a future pipeline runner) decides whether a
        # FAIL should block the rest of the run. This mirrors ORPHEUS's own
        # split (console pipelines abort on preflight rc!=0, the overnight
        # pulse logs and continues) rather than baking one policy in here.
        ctx.record_stage(result)
        return result

    def dry_run(self, ctx: RunContext) -> StageResult:
        return self._report(ctx, dry_run=True)

    def run(self, ctx: RunContext) -> StageResult:
        return self._report(ctx, dry_run=False)


def stops_the_run(stage: object, *, dry_run: bool = False, more_stages: bool = True) -> bool:
    """True when a finished stage must stop the pipeline before the next one.

    Preflight used to be report-only with one exception: a failed ffmpeg
    self-test. Every other FAIL -- a read-only archive, a critically full
    disk, a corrupt catalogue, a missing command -- was printed and the
    pipeline went on to change files anyway (Grey, 2026-11-25).

    DenyListStage is the same shape: when its deny-list index cannot be
    read (`check_failed` is True), Scholar would catalogue an arrival the
    list might refuse, so the run must stop before Scholar.

    A FAIL is a measured reason the next stage cannot be trusted with the
    files, so a real run now stops there. Three things are not a stop:

    - a dry run, which changes nothing and asks for the preview;
    - a preflight that is the last stage, as `musaeus preflight` is: there is
      nothing after it to protect, and the command stays the report it says;
    - a WARN, such as the archive's lock: a note for the operator, not a
      measured reason the next stage cannot run.
    """
    if dry_run or not more_stages:
        return False
    if isinstance(stage, PreflightStage):
        return bool(stage.blocking_failures) or stage.ffmpeg_selftest_failed
    if isinstance(stage, DenyListStage):
        return bool(stage.check_failed)
    return False


def stop_message(stage: object) -> str:
    """One line naming why the pipeline stopped after this stage."""
    if not isinstance(stage, PreflightStage):
        return "STOPPED: no later stage was run."
    fails = stage.blocking_failures
    if not fails:
        return "STOPPED: the ffmpeg self-test failed; no later stage was run."
    more = f" (and {len(fails) - 1} more)" if len(fails) > 1 else ""
    return (
        f"STOPPED: preflight reported FAIL: {fails[0]}{more}. "
        "No later stage was run, so nothing was changed. Fix the FAIL line(s) "
        "above, then run again."
    )
