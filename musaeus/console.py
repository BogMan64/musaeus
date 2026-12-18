#!/usr/bin/env python3
"""
MUSAEUS — Interactive Pipeline Console

A clean, stage-aware terminal UI for running and inspecting the Musaeus pipeline.

Design:
  - Pure stdlib: curses-free. Works over SSH, in tmux, with no extras.
  - All output goes through a single _print() so it's easy to redirect.
  - Menu-driven: numbered choices, never bare input() for pipeline commands.
  - every interactive prompt guards against EOF (non-TTY / piped input).
  - No global state — Console is instantiated, used, and discarded.
  - dry_run mode is first-class: "Preview" always available before "Run".
  - Graceful degradation: if DB is unreachable, shows error and offers retry.

Launch:
    python -m musaeus.console
  or via CLI:
    musaeus console
"""

from __future__ import annotations

import contextlib
import logging
import sys
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import __version__
from .config import MusicConfig, VaultRootMissing, get_config
from .context import RunContext, elision
from .db import open_db, snapshot_db_before_wipe
from .hasher import ffmpeg_available, ffprobe_available
from .network_policy import NetworkPolicy, policy
from .safety.source_watch import SourceWatch, auto_restart_enabled
from .stages import (
    ACT1_INTAKE_CORRECTION,
    ACT2_DEDUP_STAGING,
    ACT3_CANONICALIZE_FINALIZE,
    DEFAULT_PIPELINE,
    ENRICHMENT,
    CuratorStage,
    ForgeStage,
    IngestStage,
    PlaylistStage,
    ScholarStage,
    SentinelStage,
    TaggerStage,
    TributeQuarantineStage,
)
from .stages.base import BaseStage
from .stages.preflight import stop_message, stops_the_run
from .workspace import doc_root, list_docs, list_worktrees, unmerged_commits

logger = logging.getLogger(__name__)

# ── Terminal helpers ──────────────────────────────────────────────────────────

_RESET = "\033[0m"
_BOLD = "\033[1m"
_DIM = "\033[2m"
_GREEN = "\033[32m"
_YELLOW = "\033[33m"
_RED = "\033[31m"
_CYAN = "\033[36m"
_BLUE = "\033[34m"
_MAGENTA = "\033[35m"


def _c(text: str, *codes: str) -> str:
    """Wrap text in ANSI codes if stdout is a TTY."""
    if not sys.stdout.isatty():
        return text
    return "".join(codes) + text + _RESET


def _hr(char: str = "─", width: int = 60) -> str:
    return _c(char * width, _DIM)


def _header(title: str) -> None:
    w = 60
    print()
    print(_c("╔" + "═" * (w - 2) + "╗", _CYAN, _BOLD))
    padded = f"  {title}  "
    padding = w - 2 - len(padded)
    print(_c("║" + padded + " " * padding + "║", _CYAN, _BOLD))
    print(_c("╚" + "═" * (w - 2) + "╝", _CYAN, _BOLD))


def _section(title: str) -> None:
    print()
    print(_c(f"  ▸ {title}", _BOLD, _CYAN))
    print(_hr())


def _ok(msg: str) -> None:
    print(_c(f"  ✓ {msg}", _GREEN))


def _warn(msg: str) -> None:
    print(_c(f"  ⚠ {msg}", _YELLOW))


def _err(msg: str) -> None:
    print(_c(f"  ✗ {msg}", _RED))


def _info(msg: str) -> None:
    print(f"    {msg}")


def _prompt(prompt: str, default: str = "") -> str:
    """
    Read one line of input. Handles EOF (non-TTY) by returning default.
    Never blocks a pipeline.
    """
    suffix = f" [{default}]" if default else ""
    try:
        val = input(f"\n  {prompt}{suffix}: ").strip()
        return val if val else default
    except EOFError:
        return default


#: Returned by _choose for a number that is not on the menu. Non-numeric on
#: purpose -- callers int() the result inside a try and return on ValueError,
#: so this routes to "nothing selected" without every caller needing its own
#: range check.
_NO_SELECTION = "no-selection"


def _choose(prompt: str, options: list[str], default: str = "0") -> str:
    """
    Present a numbered menu and return the chosen value.
    Displays 1-based numbers to the user; returns 0-based index as a string.
    Returns default on EOF.

    **A number outside 1..len(options) is returned unchanged, as a string.**
    Callers do `int(choice)` inside a `try` and return on ValueError, so an
    out-of-range reply lands on that same "no selection" path.

    This is not defensive decoration. Callers index a list with the result --
    `["alac", "car"][idx]` in _usb_menu -- and Python indexes backwards from
    a negative number rather than raising. Under the 1-based display added
    2026-09-10 a typed "0" became idx -1, which selected the LAST entry and
    walked on into a flow that wipes a device. Nothing refused it and
    nothing said anything. Out-of-range must not reach a caller as an int.
    """
    print()
    for i, opt in enumerate(options):
        print(f"    {_c(str(i + 1), _BOLD, _CYAN)}  {opt}")
    try:
        val = input(f"\n  {prompt} [1-{len(options)}]: ").strip()
        if not val:
            return default
        try:
            n = int(val)
        except ValueError:
            return val
        if not 1 <= n <= len(options):
            # Deliberately NOT `val`: "0" is out of range but int("0") is
            # perfectly happy, so returning it would hand the caller index 0
            # -- a real menu entry the operator did not pick. The sentinel is
            # non-numeric so every caller's int() raises and they return.
            _warn(f"{val} is not on the menu — nothing selected.")
            return _NO_SELECTION
        return str(n - 1)
    except EOFError:
        return default


# ── Console class ─────────────────────────────────────────────────────────────


@contextmanager
def _network_authority(dry_run: bool) -> Iterator[None]:
    """Grant network authority for a LIVE console run, and take it back after.

    The console never touched network_policy at all, so the gateway stayed
    at its LOCAL_ONLY default for everything launched from this menu. Every
    network stage -- Enrich, MBEnrich, OriginalYear -- was therefore refused,
    logged a warning and carried on, and the run reported success having done
    no enrichment whatever. Found 2026-08-24; the CLI has granted this at its
    execute path since the gateway was introduced, and the console was simply
    never given the same treatment.

    Scoped rather than set_policy, so an interactive session does not sit
    permissive for the rest of its life after one live run. Preview gets
    nothing, exactly as on the CLI side.
    """
    if dry_run:
        yield
        return
    with policy(NetworkPolicy.ALLOWED):
        yield


#: The USB transfer script, in the source checkout only.
_USB_SCRIPT = (
    Path(__file__).resolve().parent.parent / "scripts" / "usb_transfer" / "transfer_to_usb.py"
)


class Console:
    """
    Interactive Musaeus pipeline console.

    Usage:
        con = Console()
        con.run()
    """

    VERSION = __version__

    def __init__(self) -> None:
        self._config: MusicConfig | None = None
        self._running = True
        # Taken at construction, so it reflects the source as this process
        # actually imported it -- not as it looks when a run is launched.
        self._source = SourceWatch()

    # ── Boot ──────────────────────────────────────────────────────────────────

    def _load_config(self) -> MusicConfig | None:
        try:
            cfg = get_config()
            return cfg
        except ValueError as exc:
            _err(str(exc))
            return None

    def _boot_check(self) -> bool:
        """Validate environment on startup. Returns True if OK to continue."""
        _section("System Check")
        ok = True

        cfg = self._load_config()
        if cfg is None:
            _err("Cannot start — MUSAEUS_VAULT_ROOT is not set.")
            _info("Run `musaeus setup`, or set it in ~/.config/musaeus/settings.env, and restart.")
            return False
        self._config = cfg

        _ok(f"Vault     : {cfg.vault_root}")
        _ok(f"Inbox     : {cfg.inbox}")
        _ok(f"DB        : {cfg.db_path}")

        if ffmpeg_available():
            _ok("ffmpeg    : found")
        else:
            _warn("ffmpeg    : NOT FOUND — audio hashing disabled (falling back to full-file hash)")
            ok = True  # degraded but operational

        if ffprobe_available():
            _ok("ffprobe   : found")
        else:
            _warn("ffprobe   : NOT FOUND — Scholar stage will fail")

        # Ensure directories exist, inside a vault that already exists: the
        # console never makes the vault itself (Grey, 2026-11-25).
        try:
            cfg.ensure_dirs(create_root=False)
        except VaultRootMissing as exc:
            _err(str(exc))
            return False
        except OSError as exc:
            _err(f"Cannot create directories: {exc}")
            return False
        return ok

    # ── DB helpers ────────────────────────────────────────────────────────────

    def _open_db(self):  # type: ignore[return]
        assert self._config is not None
        try:
            return open_db(self._config.db_path)
        except Exception as exc:
            _err(f"Cannot open DB: {exc}")
            return None

    # ── Status display ────────────────────────────────────────────────────────

    def _show_status(self) -> None:
        _section("Library Status")
        conn = self._open_db()
        if conn is None:
            return
        try:
            total = conn.execute("SELECT COUNT(*) FROM archive").fetchone()[0]
            pending = conn.execute(
                "SELECT COUNT(*) FROM archive WHERE status='PENDING'"
            ).fetchone()[0]
            hashed = conn.execute("SELECT COUNT(*) FROM archive WHERE status='HASHED'").fetchone()[
                0
            ]
            catalogued = conn.execute(
                "SELECT COUNT(*) FROM archive WHERE status='CATALOGUED'"
            ).fetchone()[0]
            from .dedupe import ACTED_ON_SQL

            dupes = conn.execute(
                f"SELECT COUNT(DISTINCT group_id) FROM duplicates WHERE {ACTED_ON_SQL}"
            ).fetchone()[0]
            issues = conn.execute("SELECT COUNT(*) FROM validation_issues").fetchone()[0]
            last_run = conn.execute(
                "SELECT MAX(ts) FROM events WHERE event_type='RUN_START'"
            ).fetchone()[0]

            forged = conn.execute(
                "SELECT COUNT(*) FROM archive WHERE rg_tagged_at IS NOT NULL"
            ).fetchone()[0]
            from .edition_ledger import car_copy_count

            car_exported = car_copy_count(self._config, conn)

            _info(f"Total files   : {_c(str(total), _BOLD)}")
            _info(f"  PENDING     : {pending}")
            _info(f"  HASHED      : {hashed}")
            _info(f"  CATALOGUED  : {catalogued}")
            _info(f"  FORGED      : {forged}  (RG tagged)")
            _info(f"  CAR EXPORT  : {car_exported}")
            _info(f"Dupe groups   : {_c(str(dupes), _YELLOW) if dupes else '0'}")
            _info(f"Issues        : {_c(str(issues), _YELLOW) if issues else '0'}")
            _info(f"Last run      : {last_run or 'never'}")

            # Inbox snapshot
            assert self._config is not None
            inbox = self._config.inbox
            if inbox.exists():
                from .config import AUDIO_EXTENSIONS

                inbox_count = sum(
                    1
                    for f in inbox.rglob("*")
                    if f.is_file() and f.suffix.lower() in AUDIO_EXTENSIONS
                )
                _info(f"Inbox files   : {_c(str(inbox_count), _CYAN)}")
            else:
                _warn(f"Inbox missing : {inbox}")

        finally:
            conn.close()

    # ── Source drift ──────────────────────────────────────────────────────────

    def _check_source_drift(self) -> bool:
        """True to proceed with the run, False to abort.

        A process cannot pick up edits to its own source. On drift the
        default is to replace this process with a fresh interpreter --
        which does not return. If that is disabled or fails, refuse the
        run and say why: proceeding would silently execute the old code,
        which is the failure this exists to prevent.
        """
        if not self._source.drifted():
            return True

        changed = self._source.drifted_files()
        _warn(f"Source has changed since this console started ({len(changed)} file(s)).")
        for f in changed[:8]:
            try:
                _info(f"  {f.relative_to(Path(__file__).resolve().parent.parent)}")
            except ValueError:
                _info(f"  {f}")
        if len(changed) > 8:
            _info(f"  {elision(len(changed) - 8)}")
        _info("A running process keeps the modules it imported at startup,")
        _info("so a live run now would use the OLD code.")

        if not auto_restart_enabled():
            _err(
                "Refusing the live run. Restart the console, or unset "
                "MUSAEUS_AUTO_RESTART to restart automatically."
            )
            return False

        _info("Restarting into a fresh interpreter...")
        try:
            # Nothing of this run has been opened yet, but the console may
            # hold a connection from an earlier menu action; exec drops the
            # fds either way (restart() flushes the output first).
            self._source.restart()  # does not return
        except OSError as exc:
            _err(f"Could not restart automatically ({exc}). Quit and relaunch before running live.")
            return False
        return False  # unreachable; execv either replaces us or raised

    def _warn_incomplete_previous_run(self, conn) -> None:  # type: ignore[no-untyped-def]
        """Say so when the last run never reached the end of the pipeline.

        Resume is per-ROW, not per-stage: relaunching re-selects unfinished
        rows, which is safe, but nothing recorded that a stage never ran at
        all. An aborted batch therefore looked exactly like a completed one
        on the next launch. Reported, not blocked -- relaunching IS the
        recovery, and the point is that it stops being invisible.
        """
        try:
            row = conn.execute(
                """
                SELECT run_id,
                       MIN(ts) AS started,
                       MAX(ts) AS last_seen,
                       CAST((julianday('now') - julianday(MAX(ts))) * 1440 AS INTEGER)
                           AS idle_minutes
                  FROM events
                 WHERE run_id LIKE 'run_%'
                 GROUP BY run_id ORDER BY MIN(ts) DESC LIMIT 1
                """
            ).fetchone()
            if row is None:
                return
            prev = row["run_id"]
            # A run still writing events is not an abandoned one. Without
            # this, a run merely WAITING -- preflight blocks on an
            # interactive [y/N] before it does anything -- gets announced
            # as failed, and a warning that cries wolf is one nobody reads.
            idle = row["idle_minutes"]
            still_warm = idle is not None and idle < 5
            ended = conn.execute(
                "SELECT 1 FROM events WHERE run_id=? AND event_type='RUN_END'",
                (prev,),
            ).fetchone()
            if ended:
                return
            done = [
                r["stage"]
                for r in conn.execute(
                    "SELECT DISTINCT stage FROM events "
                    "WHERE run_id=? AND event_type='STAGE_COMPLETE'",
                    (prev,),
                ).fetchall()
            ]
            missing = [c.NAME for c in DEFAULT_PIPELINE if c.NAME not in set(done)]
        except Exception:
            return  # a warning must never be the thing that breaks a run

        if still_warm:
            _warn(f"A previous run is unfinished and was active {idle} minute(s) ago: {prev}")
            _warn("  It may still be running elsewhere — check before starting a second.")
            print()
            return

        _warn(f"Previous run did not complete: {prev}")
        _warn(f"  {len(done)} of {len(DEFAULT_PIPELINE)} stage(s) finished.")
        if missing:
            _warn("  Never ran: " + ", ".join(missing))
        _info("  This run resumes them: each stage re-selects only unfinished rows.")
        print()

    # ── Run pipeline ──────────────────────────────────────────────────────────

    def _masters_held(self, dry_run: bool, what: str, run: Callable[[], None]) -> None:
        """Run *run* holding the masters lock exclusively, as `musaeus run` does
        (#104): a live run here took no lock, so a carry-out in `musaeus dedupe`,
        a build or a backup could change the masters meanwhile (review of
        #140-#142, finding 4). A dry run changes nothing and takes no lock."""
        if dry_run:
            run()
            return
        from .masters_lock import MastersBusy, masters_lock

        assert self._config is not None
        try:
            with masters_lock(self._config.runs_root, exclusive=True, what=f"console: {what}"):
                run()
        except MastersBusy as exc:
            _err(f"Not run: {exc}")

    def _preview(self, selected: list[type], label: str, stash: dict | None = None) -> None:
        """A preview through the planner, as `musaeus run --dry-run` does:
        read-only, no events, no columns, no lock needed.

        It executed the stages with a flag set -- the path the CLI retired
        (P0-02/P0-04) -- so a console Preview wrote RUN_START/STAGE_COMPLETE/
        RUN_END events and added archive columns (review of slice D,
        finding 7).
        """
        from .planner import RunMode, build_plan

        assert self._config is not None
        _section(f"{label}  [PREVIEW]  —  {len(selected)} stage(s)")
        forced = [k for k, v in (stash or {}).items() if v and k.endswith(("force", "retag"))]
        if forced or (stash or {}).get("forge_embed_from_db"):
            _warn("This preview counts the normal run; the forced run would do more.")
        print(build_plan(self._config, list(selected), RunMode.PREVIEW).render())

    def _run_pipeline(
        self,
        dry_run: bool,
        stage_classes: list[type[BaseStage]] | None = None,
        label: str = "Pipeline",
    ) -> None:
        # Checked here rather than at the menu: this is the moment stale
        # code costs a batch, and it keeps ordinary browsing quiet. A dry
        # run mutates nothing, so it is not worth interrupting. BEFORE the
        # masters lock: the check's restart replaces the process, and under
        # the lock it left the lock's holder record naming a live pid that
        # held nothing (Grey's code review, 2026-10-11, finding 10).
        if not dry_run and not self._check_source_drift():
            return
        self._masters_held(
            dry_run, label, lambda: self._run_pipeline_inner(dry_run, stage_classes, label)
        )

    def _run_pipeline_inner(
        self,
        dry_run: bool,
        stage_classes: list[type[BaseStage]] | None = None,
        label: str = "Pipeline",
    ) -> None:
        """Run *stage_classes* (default: the whole pipeline) through one context.

        Taking a list lets the Act menu reuse this exact path -- the same
        drift check, the same network authority, the same incomplete-run
        warning -- instead of growing a second, subtly different runner.
        """
        selected = list(stage_classes) if stage_classes is not None else list(DEFAULT_PIPELINE)
        if dry_run:
            self._preview(selected, label)
            return
        mode = "DRY RUN" if dry_run else "LIVE RUN"
        _section(f"{label}  [{mode}]  —  {len(selected)} stage(s)")

        # The source-drift check runs in _run_pipeline, before the lock.
        assert self._config is not None
        conn = self._open_db()
        if conn is None:
            return

        if not dry_run:
            self._warn_incomplete_previous_run(conn)

        try:
            try:
                ctx = RunContext.new(self._config, conn, dry_run=dry_run)
                # The run's own log, as a CLI run keeps (review of slice D,
                # finding 6); its records are written at the end.
                from .run_records import RunLog

                run_log = RunLog(self._config.runs_root, ctx.run_id)
                stages: list[BaseStage] = [cls() for cls in selected]
                stopped = False

                with _network_authority(dry_run):
                    for i, stage in enumerate(stages):
                        print()
                        print(_c(f"  ── {stage.NAME.upper()} ──", _BOLD, _BLUE))
                        result = stage.execute(ctx)

                        if result.success:
                            _ok(result.summarise())
                        else:
                            _err(result.summarise())

                        for note in result.notes:
                            _info(note)
                        for err in result.errors:
                            _err(f"  ERROR: {err}")

                        if stops_the_run(stage, dry_run=dry_run, more_stages=i + 1 < len(stages)):
                            _err(f"  {stop_message(stage)}")
                            stopped = True
                            break

                print()
                all_ok = not stopped and all(r.success for r in ctx.stage_results)
                if all_ok:
                    _ok(f"{label} complete  run_id={ctx.run_id}")
                else:
                    _warn(f"{label} finished with errors  run_id={ctx.run_id}")

                from .cli import _end_of_run_records

                if not _end_of_run_records(self._config, ctx, run_log):
                    _warn("Some run records could not be written (see above).")
                ctx.finish(interrupted=stopped)
                run_log.close()

            except KeyboardInterrupt:
                # Ctrl-C is a BaseException, so it skipped ctx.finish()
                # entirely and the run left no RUN_END -- indistinguishable
                # from one still running. Record the abort and name the
                # stages that never ran, then re-raise so the console's own
                # handling is unchanged.
                ran = {r.stage_name for r in ctx.stage_results}
                remaining = [s_.NAME for s_ in stages if s_.NAME not in ran]
                print()
                _warn(f"Interrupted after {len(ctx.stage_results)} of {len(stages)} stage(s).")
                if remaining:
                    _warn("These stages did NOT run: " + ", ".join(remaining))
                _info("Relaunching resumes: each stage re-selects only unfinished rows.")
                # A run cut short after Finalize has still added tracks: its
                # records go beside the library, as the CLI does for the same
                # case (2026-09-25; pre-merge review of #168). A second Ctrl-C
                # here must not leave the log open.
                with contextlib.suppress(Exception, KeyboardInterrupt):
                    from .cli import _end_of_run_records

                    _end_of_run_records(self._config, ctx, run_log)
                with contextlib.suppress(Exception):
                    ctx.finish(interrupted=True)
                with contextlib.suppress(Exception):
                    run_log.close()
                raise
            except Exception:
                _err("Pipeline crashed — see traceback below")
                traceback.print_exc()
                with contextlib.suppress(Exception):
                    from .cli import _end_of_run_records

                    _end_of_run_records(self._config, ctx, run_log)
                with contextlib.suppress(Exception):
                    run_log.close()  # its traceback is in the log
        finally:
            # Guaranteed close on every exit path -- including
            # KeyboardInterrupt, which is a BaseException and would
            # otherwise skip both ctx.finish()'s close and the
            # except-Exception branch above, leaking an open connection
            # that then locks out any later stage run in this same
            # process (the exact bug behind two "database is locked"
            # crashes in one session, 2026-08-11). Safe to call even
            # after ctx.finish() already closed it -- closing an
            # already-closed sqlite3.Connection is a documented no-op.
            with contextlib.suppress(Exception):
                conn.close()

    # ── Run single stage ──────────────────────────────────────────────────────

    def _run_stage(self, stage_cls: type[BaseStage], dry_run: bool) -> None:
        if not dry_run and not self._check_source_drift():
            return
        self._masters_held(
            dry_run, stage_cls.__name__, lambda: self._run_stage_inner(stage_cls, dry_run)
        )

    def _run_stage_inner(self, stage_cls: type[BaseStage], dry_run: bool) -> None:
        if dry_run:
            self._preview([stage_cls], stage_cls.__name__)
            return
        mode = "DRY RUN" if dry_run else "LIVE RUN"
        assert self._config is not None
        conn = self._open_db()
        if conn is None:
            return
        try:
            try:
                ctx = RunContext.new(self._config, conn, dry_run=dry_run)
                stage = stage_cls()
                _section(f"{stage.NAME.upper()}  [{mode}]")
                with _network_authority(dry_run):
                    result = stage.execute(ctx)
                if result.success:
                    _ok(result.summarise())
                else:
                    _err(result.summarise())
                for note in result.notes:
                    _info(note)
                for err_msg in result.errors:
                    _err(f"  ERROR: {err_msg}")
                ctx.finish()
            except Exception:
                _err("Stage crashed — see traceback below")
                traceback.print_exc()
        finally:
            # Guaranteed close on every exit path -- see _run_pipeline's
            # identical comment for why this must be a finally, not just
            # the except-Exception branch (KeyboardInterrupt is a
            # BaseException and would otherwise leak the connection).
            with contextlib.suppress(Exception):
                conn.close()

    # ── Recent runs ───────────────────────────────────────────────────────────

    def _show_runs(self) -> None:
        _section("Recent Runs")
        conn = self._open_db()
        if conn is None:
            return
        try:
            rows = conn.execute(
                """
                SELECT run_id, ts, note FROM events
                WHERE event_type='RUN_START'
                ORDER BY id DESC LIMIT 10
                """
            ).fetchall()
            if not rows:
                _info("No runs recorded yet.")
                return
            for row in rows:
                note = row["note"] or ""
                is_dry = "dry_run=True" in note
                mode = _c(" [DRY]", _DIM) if is_dry else ""
                print(f"    {_c(row['run_id'], _CYAN)}{mode}  {row['ts']}")
        finally:
            conn.close()

    # ── Run detail ────────────────────────────────────────────────────────────

    def _show_run_detail(self) -> None:
        conn = self._open_db()
        if conn is None:
            return
        try:
            # Show recent runs first so user can pick without going back to menu 4
            rows_recent = conn.execute(
                """
                SELECT run_id, ts, note FROM events
                WHERE event_type='RUN_START'
                ORDER BY id DESC LIMIT 10
                """
            ).fetchall()
            if rows_recent:
                _section("Recent Runs  (copy a Run ID below)")
                for row in rows_recent:
                    note = row["note"] or ""
                    is_dry = "dry_run=True" in note
                    mode = _c(" [DRY]", _DIM) if is_dry else ""
                    print(f"    {_c(row['run_id'], _CYAN)}{mode}  {row['ts']}")
                print()

            run_id = _prompt("Run ID (or partial)")
            if not run_id:
                return
            rows = conn.execute(
                """
                SELECT run_id, ts, event_type, file_path, stage, note
                FROM events
                WHERE run_id LIKE ?
                ORDER BY id
                LIMIT 200
                """,
                (f"%{run_id}%",),
            ).fetchall()
            if not rows:
                _warn(f"No events found for run_id ~= {run_id!r}")
                return
            _section(f"Events for {rows[0]['run_id']}")
            for row in rows:
                fp = f"  {Path(row['file_path']).name}" if row["file_path"] else ""
                stage = f" [{row['stage']}]" if row["stage"] else ""
                note = f"  {row['note']}" if row["note"] else ""
                print(f"    {_c(row['event_type'], _CYAN)}{stage}{fp}{_c(note, _DIM)}")
        finally:
            conn.close()

    # ── Duplicates viewer ─────────────────────────────────────────────────────

    def _show_duplicates(self) -> None:
        _section("Pending Duplicates")
        conn = self._open_db()
        if conn is None:
            return
        try:
            from .dedupe import ACTED_ON_SQL

            rows = conn.execute(
                f"""
                SELECT group_id, file_path, duplicate_type, confidence
                FROM duplicates
                WHERE {ACTED_ON_SQL}
                ORDER BY group_id, file_path
                LIMIT 100
                """
            ).fetchall()
            if not rows:
                _ok("No pending duplicates.")
                return
            current_group = None
            for row in rows:
                if row["group_id"] != current_group:
                    current_group = row["group_id"]
                    print(
                        f"\n    {_c(row['group_id'], _BOLD)}  "
                        f"{_c(row['duplicate_type'], _YELLOW)}  "
                        f"confidence={row['confidence']:.0%}"
                    )
                print(f"      {Path(row['file_path']).name}")
        finally:
            conn.close()

    # ── Config display ────────────────────────────────────────────────────────

    def _show_config(self) -> None:
        _section("Configuration")
        if self._config:
            for line in self._config.describe().splitlines():
                _info(line)
        else:
            _warn("Config not loaded.")

    # ── API keys ──────────────────────────────────────────────────────────────

    def _manage_api_keys(self) -> None:
        _section("Enter/Update API Keys")
        from .setup import run_api_key_manager

        run_api_key_manager()

        # Refresh so the Configuration view reflects any key that took
        # effect immediately (i.e. no higher-precedence env var was
        # already active for it). Keys that showed the shell-export
        # warning intentionally won't change here -- that's correct,
        # since MusicConfig.from_env() would see the same override.
        with contextlib.suppress(Exception):
            self._config = MusicConfig.from_env()

    # ── Reset / fresh-start ───────────────────────────────────────────────────

    def _reset_menu(self) -> None:
        _section("Reset / Fresh Start")
        _warn("This will mark all files for re-processing or wipe the database.")
        _info("Files in INBOX are never deleted — only the DB records change.")
        print()

        opts = [
            "Soft reset  — re-queue processed files, KEEPS quarantine/dupe/ghost/deleted decisions",
            "Soft reset (including decisions) — also re-queues "
            "QUARANTINED, DUPE_REVIEW, GHOST, DELETED",
            "Hard reset  — delete the entire database (true blank slate, irreversible)",
            "Back",
        ]
        choice = _choose("Reset mode", opts)
        try:
            idx = int(choice)
        except ValueError:
            return

        if idx == 3:
            return

        assert self._config is not None

        # ── Soft reset ────────────────────────────────────────────────────────
        if idx in (0, 1):
            include_decisions = idx == 1
            conn = self._open_db()
            if conn is None:
                return
            try:
                # QUARANTINED and DUPE_REVIEW are judgements Grey made.
                # GHOST is stronger still -- not an opinion but a claim that
                # the file is gone from disk. PENDING means "not yet
                # processed", so resetting a GHOST row does not merely forget
                # a decision, it asserts something false and leaves the
                # pipeline to rediscover the truth by failing to find the
                # file. The reset also nulls audio_hash, which on a GHOST row
                # is the last record of what the file was.
                #
                # Sentinel was fixed 2026-08-31 to make GHOST a one-way door;
                # an unfiltered reset walked straight back through it.
                #
                # DELETED is a judgement too, and now the tombstone
                # TributeQuarantine leaves for junk it removed: resetting it
                # to PENDING clears the hash and doctor stops counting an
                # intentional removal (CodeRabbit, #368).
                protected = ("QUARANTINED", "DUPE_REVIEW", "GHOST", "DELETED")
                where = "status != 'PENDING'"
                if not include_decisions:
                    where += " AND status NOT IN ('QUARANTINED','DUPE_REVIEW','GHOST','DELETED')"

                count = conn.execute(f"SELECT COUNT(*) FROM archive WHERE {where}").fetchone()[0]
                kept = conn.execute(
                    "SELECT status, COUNT(*) FROM archive "
                    "WHERE status IN ('QUARANTINED','DUPE_REVIEW','GHOST','DELETED') "
                    "GROUP BY status ORDER BY status"
                ).fetchall()
                kept_total = sum(r[1] for r in kept)
                kept_desc = ", ".join(f"{r[1]:,} {r[0]}" for r in kept) or "none"

                _warn(f"This will mark {count:,} file(s) back to PENDING.")
                if include_decisions:
                    if kept_total:
                        _warn(
                            f"This INCLUDES {kept_total:,} file(s) carrying decisions "
                            f"({kept_desc}). Those judgements will be lost."
                        )
                    confirm_word = "RESET-ALL"
                else:
                    _info(
                        f"{kept_total:,} file(s) carrying decisions will be LEFT ALONE "
                        f"({kept_desc})."
                    )
                    confirm_word = "YES"

                confirm = _prompt(f"Type {confirm_word} to confirm")
                if confirm != confirm_word:
                    _info("Cancelled.")
                    return

                def soft_reset() -> None:
                    conn.execute(
                        f"""
                        UPDATE archive
                           SET status       = 'PENDING',
                               audio_hash   = NULL,
                               full_hash    = NULL,
                               rg_tagged_at = NULL
                         WHERE {where}
                        """
                    )
                    note = (
                        "console soft-reset (including decisions): "
                        f"{count} files → PENDING, {kept_total} decisions discarded"
                        if include_decisions
                        else (
                            f"console soft-reset: {count} files → PENDING, "
                            f"{kept_total} decision-carrying rows preserved "
                            f"({'/'.join(protected)})"
                        )
                    )
                    conn.execute(
                        "INSERT INTO events (run_id, event_type, note) "
                        "VALUES ('manual', 'SOFT_RESET', ?)",
                        (note,),
                    )
                    conn.commit()
                    _ok(f"Soft reset complete — {count:,} file(s) queued for re-processing.")
                    if not include_decisions and kept_total:
                        _ok(f"Preserved {kept_total:,} decision-carrying row(s).")
                    _info("Run the full pipeline to re-hash and re-catalogue.")

                # Under the masters lock: a run, build or carry-out meanwhile would
                # have its rows changed under it (review of slice E, finding 8).
                self._masters_held(False, "soft reset", soft_reset)
            finally:
                conn.close()

        # ── Hard reset ────────────────────────────────────────────────────────
        elif idx == 2:
            db_path = self._config.db_path
            history_dir = self._config.db_history_dir
            _warn(f"This will PERMANENTLY DELETE: {db_path}")
            _warn("All run history, hashes, metadata, and duplicate decisions will be lost.")
            confirm1 = _prompt("Type DELETE to confirm")
            if confirm1 != "DELETE":
                _info("Cancelled.")
                return
            confirm2 = _prompt("Type DELETE again to be sure")
            if confirm2 != "DELETE":
                _info("Cancelled.")
                return

            def hard_reset() -> None:
                try:
                    snapshot_path = snapshot_db_before_wipe(db_path, history_dir)
                    if snapshot_path is not None:
                        _ok(f"Snapshotted to: {snapshot_path}")
                    # Also remove WAL/SHM sidecar files
                    for suffix in ("", "-wal", "-shm"):
                        p = db_path.parent / (db_path.name + suffix)
                        if p.exists():
                            p.unlink()
                    # Clear the resume state too, exactly as `musaeus reset` does.
                    #
                    # P1-D, 2026-09-09. The CLI's reset calls _clear_resume(); this
                    # path did not. The resume file records which stages finished,
                    # keyed on stage name and nothing else -- so after a hard reset
                    # the next `musaeus run` reads a file that still says "ingest,
                    # sentinel, scholar: done" and SKIPS them against a brand-new
                    # empty database. The run reports success having processed
                    # nothing, which is the worst shape of failure this project
                    # has: a green result that measured nothing.
                    from .cli import _clear_resume

                    _clear_resume()
                    _ok(f"Database deleted: {db_path}")
                    _info(
                        "Restart musaeus to begin fresh — Ingest will re-register all inbox files."
                    )
                    # Stop the console — DB is gone
                    self._running = False
                except OSError as exc:
                    _err(f"Delete failed: {exc}")

            # Under the masters lock: a run, build or carry-out holding the
            # database open would go on writing into the deleted file, and
            # everything after the snapshot would be lost (review of slice E,
            # finding 8).
            self._masters_held(False, "hard reset", hard_reset)

    # ── Dedupe review ─────────────────────────────────────────────────────────

    def _run_dedupe(self) -> None:
        _section("Dedupe Review")
        opts = [
            "Interactive review  (manual keep/archive per group)",
            "Auto                (leave every group to the keep rule)",
            "Report only         (show summary, no changes)",
            "Back",
        ]
        choice = _choose("Dedupe mode", opts)
        try:
            idx = int(choice)
        except ValueError:
            return
        # Interactive review carries a choice out at once -- it moves files --
        # so it must not run stale code either (pre-merge review of #186).
        # Asked before the database is opened, so a restart leaves nothing open.
        if idx == 0 and not self._check_source_drift():
            return
        conn = self._open_db()
        if conn is None:
            return
        try:
            from .dedupe import carry_out_with, print_dedupe_report, run_dedupe_console

            if idx == 0:
                run_dedupe_console(conn, carry_out=carry_out_with(self._config))
            elif idx == 1:
                run_dedupe_console(conn, auto_mode=True)
            elif idx == 2:
                print_dedupe_report(conn)
        finally:
            conn.close()

    # ── Stage submenu ─────────────────────────────────────────────────────────

    def _run_stage_with_stash(
        self, stage_cls: type, dry_run: bool, stash: dict | None = None
    ) -> None:
        # One live stage on stale code is the same failure as a whole run on
        # it (Finalize, Forge --force, Curator move files); it was checked
        # only for the pipeline (pre-merge review of #186).
        if not dry_run and not self._check_source_drift():
            return
        self._masters_held(
            dry_run,
            stage_cls.__name__,
            lambda: self._run_stage_with_stash_inner(stage_cls, dry_run, stash),
        )

    def _run_stage_with_stash_inner(
        self, stage_cls: type, dry_run: bool, stash: dict | None = None
    ) -> None:
        """Like _run_stage but pre-loads ctx stash keys (for curator, forge --force, etc.)."""
        if dry_run:
            self._preview([stage_cls], stage_cls.__name__, stash)
            return
        mode = "DRY RUN" if dry_run else "LIVE RUN"
        assert self._config is not None
        conn = self._open_db()
        if conn is None:
            return
        try:
            try:
                ctx = RunContext.new(self._config, conn, dry_run=dry_run)
                if stash:
                    for k, v in stash.items():
                        ctx.set(k, v)
                stage = stage_cls()
                _section(f"{stage.NAME.upper()}  [{mode}]")
                with _network_authority(dry_run):
                    result = stage.execute(ctx)
                if result.success:
                    _ok(result.summarise())
                else:
                    _err(result.summarise())
                for note in result.notes:
                    _info(note)
                for err_msg in result.errors:
                    _err(f"  ERROR: {err_msg}")
                ctx.finish()
            except Exception:
                _err("Stage crashed — see traceback below")
                traceback.print_exc()
        finally:
            # Guaranteed close on every exit path -- see _run_pipeline's
            # identical comment for why this must be a finally, not just
            # the except-Exception branch (KeyboardInterrupt is a
            # BaseException and would otherwise leak the connection).
            # This is the exact call site from the traceback that
            # exposed the bug (Forge failing with "database is locked"
            # after an interrupted Sentinel run leaked its connection).
            with contextlib.suppress(Exception):
                conn.close()

    def _stage_menu(self) -> None:
        stages: list[tuple[str, type, dict]] = [
            ("Ingest    — register new files from inbox", IngestStage, {}),
            ("Sentinel  — hash files + detect exact dupes", SentinelStage, {}),
            ("Scholar   — extract ffprobe metadata", ScholarStage, {}),
            ("Forge     — measure LUFS + write ReplayGain tags", ForgeStage, {}),
            ("Tagger    — write normalised DB metadata to files", TaggerStage, {}),
            ("Curator   — build car-library export", CuratorStage, {}),
            ("Playlists — build per-genre M3U8 playlists", PlaylistStage, {}),
            (
                "Tribute Quarantine — detect/quarantine karaoke+tribute content"
                "  [standalone, not part of the automatic pipeline]",
                TributeQuarantineStage,
                {},
            ),
        ]
        opts = [label for label, _, _ in stages] + ["Back"]
        choice = _choose("Select stage", opts)
        try:
            idx = int(choice)
        except ValueError:
            return
        if idx >= len(stages):
            return
        label, cls, default_stash = stages[idx]

        stash: dict = dict(default_stash)

        # Curator needs an export root
        if cls is CuratorStage:
            export_raw = _prompt("Export root path (e.g. /mnt/USB)")
            if not export_raw:
                _warn("No export root — cancelled.")
                return
            stash["curator_export_root"] = Path(export_raw)
            noise_choice = _choose(
                "Noise profile",
                ["clean (none)", "pink", "brown", "white", "dual (pink+brown)  [default]"],
                default="4",
            )
            noise_map = {0: "clean", 1: "pink", 2: "brown", 3: "white", 4: "dual"}
            try:
                stash["curator_noise"] = noise_map.get(int(noise_choice), "dual")
            except ValueError:
                stash["curator_noise"] = "dual"

        mode_opts = ["Dry run  (preview only)", "Live run (real changes)", "Back"]
        mode_choice = _choose("Mode", mode_opts)
        try:
            mode_idx = int(mode_choice)
        except ValueError:
            return
        if mode_idx == 0:
            self._run_stage_with_stash(cls, dry_run=True, stash=stash)
        elif mode_idx == 1:
            self._run_stage_with_stash(cls, dry_run=False, stash=stash)

    # ── Workspace: worktrees & docs ───────────────────────────────────────────

    def _misc_menu(self) -> None:
        """The standalone reporting tools, and an honest warning about cost.

        "screensaver" is in the menu label on Grey's instruction 2026-09-16:
        every one of these walks the whole library and asks a rate-limited
        service about each track, so a full run is measured in hours, not
        minutes. A menu entry that looks like the others and then locks the
        console until tomorrow is a trap.

        So this NEVER runs anything itself. It prints the command, and the
        operator runs it in a terminal they own -- where they can watch it,
        stop it, or leave it overnight. The alternative, launching a
        multi-hour job from a menu, hides exactly the thing that matters
        about these tools.
        """
        _section("Misc. Options — screensaver jobs")
        _warn("These walk the whole library against rate-limited services.")
        _info("A full run is HOURS. None of them is started from here; you get")
        _info("the command to run yourself, so you can watch or stop it.")

        tools = [
            (
                "Album names — propose",
                "scripts/album_names/propose_album_names.py",
                "Fills missing album names from iTunes, Deezer, MusicBrainz, "
                "Last.fm and Discogs. Read-only; writes a CSV you review.",
                "--dry-run            # size the job first",
            ),
            (
                "Album names — apply a reviewed CSV",
                "scripts/album_names/apply_album_names.py",
                "Writes reviewed proposals into the catalogue. Never overwrites "
                "an album that is already set.",
                "path/to/your.csv    # add --live when you mean it",
            ),
            (
                "Live hunt",
                "scripts/live_hunt/live_hunt.py",
                "Live recordings with no studio version here. Produces a CSV and "
                "two m3u playlists. Read-only.",
                "",
            ),
            (
                "Discography gaps",
                "scripts/discography/discography_gaps.py",
                "Studio albums you own NOTHING from. Read-only.",
                "",
            ),
            (
                "FM radio identifier",
                "scripts/fm_radio/fm_radio_identifier.py",
                "Which pressing is the one you remember. Read-only.",
                "--limit 20           # start small",
            ),
            (
                "iPhone transfer — how to get the music onto the phone",
                "scripts/iphone_transfer.py",
                "Checks the cable, the pairing and the tools, then prints the "
                "commands to paste. Touches nothing itself.",
                "                     # add --wipe to clear the phone first",
            ),
        ]
        repo = Path(__file__).resolve().parent.parent
        tools = [tool for tool in tools if (repo / tool[1]).is_file()]
        if not tools:
            _info("Standalone tools are available from the source checkout.")
            _prompt("Press Enter to go back")
            return
        labels = [t[0] for t in tools] + ["Back"]
        # default=Back, not _choose's "0". On EOF -- piped stdin exhausted, a
        # non-interactive run -- "0" would SELECT the first tool rather than
        # leave the menu. Matches the idiom already used by the reports menu.
        choice = _choose("Which tool", labels, default=str(len(labels) - 1))
        try:
            idx = int(choice)
        except ValueError:
            return
        if idx == len(tools):
            return

        name, script, what, hint = tools[idx]
        _section(name)
        _info(what)
        print()
        _info("Run it yourself:")
        print(f"    cd {repo}")
        print(f"    python3 {script} {hint}".rstrip())
        print()
        _warn("Expect hours on a full library. Start with a --limit if there is one.")
        _prompt("Press Enter to go back")

    def _show_workspace(self) -> None:
        """Which checkout is running, what else is parked, and where the docs are.

        Read-only on purpose. Switching branches under a console that has
        already imported its modules is exactly finding #17, so this shows
        and does not touch.
        """
        _section("Workspace")

        trees = list_worktrees()
        if not trees:
            _warn("Not a git checkout (or git unavailable) — no worktrees to show.")
        else:
            _info("Checkouts  (* = the one THIS console is running from)")
            print()
            for t in trees:
                for line in t.describe().splitlines():
                    _info(line)
            print()
            _info("Unmerged vs main:")
            for t in trees:
                commits = unmerged_commits(t)
                if not commits:
                    continue
                _info(f"  {t.label}: {len(commits)} commit(s)")
                for c in commits[:3]:
                    _info(f"      {c}")
                if len(commits) > 3:
                    _info(f"      {elision(len(commits) - 3)}")
            print()
            _warn("A console only ever runs the checkout it was launched from.")
            _info("To run another branch's code, quit and relaunch from that path.")

        print()
        docs = list_docs()
        root = doc_root()
        if not docs:
            _warn(f"No MUSAEUS docs found under {root}")
        else:
            _info(f"Documentation archive: {root}")
            _info("Most recent MUSAEUS documents:")
            for d in docs[:12]:
                stamp = datetime.fromtimestamp(d.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
                _info(f"  {stamp}  {d.name}")
            print()
            self._read_doc(docs)

    def _read_doc(self, docs: list[Path]) -> None:
        """Optionally print one document. Head only — these run to 90 KB."""
        labels = [d.name for d in docs[:12]] + ["(back)"]
        choice = _choose("Read one", labels, default=str(len(labels) - 1))
        try:
            idx = int(choice)
        except ValueError:
            return
        if not (0 <= idx < len(labels) - 1):
            return
        doc = docs[idx]
        try:
            text = doc.read_text(errors="replace", encoding="utf-8")
        except OSError as exc:
            _err(f"Could not read {doc.name}: {exc}")
            return
        lines = text.splitlines()
        _section(doc.name)
        for line in lines[:120]:
            print(f"    {line}")
        if len(lines) > 120:
            print()
            _info(f"... {len(lines) - 120} more line(s). Full file: {doc}")

    # ── Acts ──────────────────────────────────────────────────────────────────

    def _act_menu(self) -> None:
        """Run one Act as a unit.

        The Act lists have existed in stages/__init__.py since the pipeline
        was split, but nothing outside that module imported them -- so the
        console could offer the whole 30-stage chain or one hand-picked
        stage, and nothing in between. Re-running a single Act over the
        library is exactly what you want when Act 1 is settled and only the
        later work needs redoing.
        """
        _section("Run an Act")
        acts: list[tuple[str, list[type[BaseStage]]]] = [
            ("Act 1 — Intake & Correction", list(ACT1_INTAKE_CORRECTION)),
            ("Act 2 — Dedup & Staging", list(ACT2_DEDUP_STAGING)),
            ("Act 3 — Canonicalize & Finalize", list(ACT3_CANONICALIZE_FINALIZE)),
            ("Enrichment — Last.fm / MusicBrainz / AcoustID / identity", list(ENRICHMENT)),
            ("Acts 2 + 3 together", list(ACT2_DEDUP_STAGING) + list(ACT3_CANONICALIZE_FINALIZE)),
        ]
        labels = [f"{name}  ({len(stages)} stages)" for name, stages in acts] + ["Back"]
        choice = _choose("Select act", labels)
        try:
            idx = int(choice)
        except ValueError:
            return
        if not (0 <= idx < len(acts)):
            return

        name, stages = acts[idx]
        print()
        _info(f"{name}:")
        for cls in stages:
            _info(f"    {cls.NAME}")

        # Act 2 moves duplicates and Act 3 rewrites audio and moves files.
        # Preview is the default, and it is listed first for that reason.
        mode = _choose("Mode", ["Preview  [DRY RUN]", "Run  [LIVE]", "Back"])
        try:
            m = int(mode)
        except ValueError:
            return
        if m == 0:
            self._run_pipeline(dry_run=True, stage_classes=stages, label=name)
        elif m == 1:
            self._run_pipeline(dry_run=False, stage_classes=stages, label=name)

    # ── Main menu ─────────────────────────────────────────────────────────────

    def _edition_menu(self) -> None:
        """Preview an edition's selection, and build the ones Grey allowed.

        The expensive half of building an edition is the encode, so the
        useful question is what you would get -- answered before committing
        to it rather than after. Lossless, Car and iPhone each show their own
        plan first, and only a typed word starts the encode.

        Car was preview-only until 2026-12-09: a ~44-hour job behind one
        keystroke is a trap. Grey replaced the refusal with options, because
        the ledger keeps every song's measurement, so only the first run
        costs the full estimate. The screen now says which case this is.
        """
        from .edition_build import EditionTagError
        from .editions import EDITIONS, select_edition

        _section("Build an Edition")
        names = ["lossless", "car", "iphone"]
        labels = [
            # A fixed string once named a maintainer's personal music folder
            # until Grey changed it on 2026-09-27: the Lossless edition is
            # built into the vault's Libraries/ALAC_Library, and MUSAEUS must
            # never be pointed at a personal music folder by default.
            "Lossless  — ALAC, -18 LUFS  → vault Libraries/ALAC_Library",
            "Car       — AAC 256k, -14 LUFS, ≤48 kHz  → USB",
            "iPhone    — AAC 256k, -14 LUFS, size-budgeted",
            "Back",
        ]
        choice = _choose("Which edition", labels)
        try:
            idx = int(choice)
        except ValueError:
            return
        if idx == 3:
            return

        spec = EDITIONS[names[idx]]

        if spec.name == "lossless":
            # One selection for the Lossless edition: the build plan. The
            # generic preview counted every catalogued row -- lossy, same
            # audio and blocked ones too -- and printed a second, larger
            # figure just above the plan's (cloud review of #49).
            # Grey, 2026-09-27: built from here "like the iPhone one:
            # preview first, then type BUILD". Car stays preview-only.
            self._lossless_build()
            return

        budget = None
        if spec.name == "iphone":
            # The only edition where a budget is not optional: 81.7 GB of
            # library will not go into a 30 GB phone, so something must be
            # dropped and the owner chooses how much.
            raw = _prompt("Device budget in GB (blank = no limit)").strip()
            if raw:
                try:
                    budget = int(float(raw) * 1_000_000_000)
                except ValueError:
                    _warn(f"Not a number: {raw!r}")
                    return

        conn = self._open_db()
        if conn is None:
            return
        plan = None
        try:
            if spec.name == "iphone":
                # The build's own plan and selection (cloud review of #53):
                # the preview, the time and the build cannot disagree.
                plan, sel = self._iphone_plan(conn, budget)
            elif spec.name == "car":
                # The build's own plan and the selection behind it, from one
                # scan: the screen cannot show a plan the build will not do
                # (2026-12-10 review).
                plan, sel = self._car_plan(conn)
            else:
                sel = select_edition(conn, spec, budget_bytes=budget)
        except EditionTagError as exc:
            _err(str(exc))
            return
        finally:
            conn.close()

        _ok(sel.summary())
        _info(
            f"Format: {spec.codec.upper()}"
            + (f" {spec.bitrate_kbps}k" if spec.bitrate_kbps else " (lossless)")
            + f", {spec.lufs_target} LUFS"
            + (f", capped at {spec.max_sample_rate} Hz" if spec.max_sample_rate else "")
        )

        by_genre: dict[str, int] = {}
        for t in sel.included:
            by_genre[t.genre or "(none)"] = by_genre.get(t.genre or "(none)", 0) + 1
        for g, n in sorted(by_genre.items(), key=lambda kv: (-kv[1], kv[0]))[:10]:
            print(f"      {n:>6,}  {g}")

        if sel.skipped_for_budget:
            _warn(
                f"{len(sel.skipped_for_budget):,} track(s) do not fit. "
                "Lowest-priority genres are dropped first."
            )

        if spec.name == "car":
            # Grey, 2026-12-09: the ban on building the Car from the menu is
            # replaced by options. The reason for the ban -- a ~44-hour job
            # behind one keystroke -- is answered by a typed word, a free
            # space check and the other-work check, not by withholding it.
            self._car_build(plan, sel)
            return

        _info("Selection only — nothing has been encoded or written yet.")

        # Only the iPhone reaches here: Lossless and Car build through their
        # own screens above, each asking for its own word (BUILD / CAR).

        if not sel.included:
            _warn("Nothing selected — there is nothing to build.")
            return
        assert plan is not None
        if not (plan.bake or plan.move or plan.retag or plan.remove or plan.adopt):
            _ok("The iPhone edition is already up to date.")
            return

        # What BUILD would delete is said before it is asked (cloud review of
        # #53): a smaller or mistyped budget read "encode 0 track(s)" and
        # BUILD then removed the copies that no longer fit.
        if plan.remove:
            _warn(
                f"BUILD would delete {len(plan.remove):,} iPhone copy(ies): they no "
                "longer fit this budget, or their master left the library."
            )
        if plan.bake:
            hours = max(1, round(plan.hours(2)))
            _info(
                f"Building would encode {len(plan.bake):,} track(s) — roughly "
                f"{hours} hour(s). It pauses while you use the machine, and it "
                f"resumes if interrupted."
            )
        else:
            _info("Building would encode nothing.")
        if _prompt("Build it now? Type BUILD to confirm").strip() != "BUILD":
            _info("Not built. The selection above is unchanged.")
            return

        import subprocess
        import sys

        # The edition framework's builder (2026-09-28): one AAC pass from each
        # master, recorded in the edition ledger. build_car_library.py encoded
        # twice and recorded its copies in the catalogue, which is wiped.
        cmd = [sys.executable, "-m", "musaeus.cli", "edition-build", "iphone"]
        if budget:
            cmd += ["--budget-gb", str(budget / 1_000_000_000)]
        _info("Running: " + " ".join(cmd[1:]))
        _info("Ctrl-C stops it; already-encoded files are kept and skipped next time.")
        try:
            rc = subprocess.run(cmd).returncode
        except KeyboardInterrupt:
            _warn("Stopped. Encoded files are kept; re-run to continue.")
            return
        if rc == 0:
            _ok("iPhone edition built.")
        else:
            _err(f"Builder exited {rc} — see the output above.")

    def _car_plan(self, conn):
        """What the Car build would do, and the selection behind it.

        Both come from one plan (2026-12-10 review): the screen used to plan
        once for the summary and again for the build, so the two could
        disagree. plan.hours() already discounts a song whose measurement
        the ledger keeps for this recipe family (the car and the iPhone
        share it), so the same screen reads ~44 h the first time and a
        fraction of that afterwards. Nothing here writes.
        """
        from . import edition_build as eb
        from .edition_ledger import ledger_path, open_for_reading

        cfg = self._config
        assert cfg is not None
        ledger = open_for_reading(ledger_path(cfg))
        try:
            # The CLI build reads this list, so the plan must too: a copy
            # taken off the click list is removed and made again, and a
            # preview without the list would call it current and offer no
            # build (second-agent review, 2026-12-09).
            click_allowed = eb.load_click_allowed(
                cfg.meta_dir / "click_allowed.tsv", eb.CAR_KIND.name
            )
            tag_overrides = eb.load_tag_overrides(cfg.meta_dir / eb.TAG_OVERRIDES_FILENAME)
            return eb.plan_and_selection(
                conn,
                ledger,
                Path(cfg.alac_archive),
                eb.CAR_KIND.root(cfg),
                eb.CAR_KIND,
                click_allowed=click_allowed,
                tag_overrides=tag_overrides,
            )
        finally:
            ledger.close()

    def _car_build(self, plan, sel) -> None:
        """Show the Car plan, then build only on an explicit choice.

        Grey, 2026-12-09: the screen the edition was refused from now shows
        what it would cost and offers the build -- everything, or the first N
        (the build records each copy as it lands, so the next run carries on).
        It stops before the word is asked when a stopped build left copies
        aside, when another MUSAEUS job is running, when free space is short
        for what was chosen, and when there is nothing to do at all. A moved
        masters folder offers a rebuild with --rebuild-missing instead, but
        only when the plan has copies to bake.
        """
        import subprocess

        from . import edition_build as eb

        cfg = self._config
        assert cfg is not None
        root = eb.CAR_KIND.root(cfg)

        # The build's own preflight, from the same plan (2026-12-10 review):
        # copies a stopped build left aside, a folder that looks moved, free
        # space for the chosen limit, and the copies it would delete.
        from .edition_ledger import ledger_path, open_for_reading

        ledger = open_for_reading(ledger_path(cfg))
        try:
            pre = eb.preflight(plan, ledger, root, eb.CAR_KIND)
        finally:
            ledger.close()
        free = pre.free
        if pre.aside:
            _warn(
                f"A stopped build left {pre.aside:,} finished copy(ies) set aside. The next "
                "build puts them back and plans again, so nothing is offered here."
            )
            _info("Finish that build first: musaeus edition-build car")
            return

        _section("Car edition — what a build would do")
        print(f"  From the masters: {cfg.alac_archive}")
        print(f"  To              : {root}")
        for line in eb.plan_lines(plan, workers=2, free=free):
            print(line)
        _info(f"  Measurements kept: {len(plan.measured):,} (those songs skip the measure pass)")

        moved = pre.moved
        if moved:
            # Found by the 2026-12-10 review: the screen offered a build the
            # CLI refuses when the folder looks moved. It now offers the same
            # way out the command line has -- a build with --rebuild-missing --
            # as a choice below, never as an assumption (Grey, 2026-12-10).
            _warn(
                f"{pre.missing:,} of the {pre.recorded:,} copies the Car ledger records are "
                f"not in {root}."
            )
            _warn("Was the folder moved? Put it back: the files are there.")
            if not plan.bake:
                # A rebuild with no bakes would only move, remove or forget
                # copies -- the record of a folder that looks moved (audit,
                # 2026-12-10). Offer it only when there is a master to bake.
                if plan.blocked:
                    _warn(
                        f"{len(plan.blocked):,} track(s) cannot be made (Not possible above). "
                        "The edition is not up to date; nothing was built."
                    )
                else:
                    _warn(
                        "No master can be baked, so there is no rebuild to offer here. "
                        "Nothing was changed."
                    )
                return

        if not (plan.bake or plan.move or plan.retag or plan.remove or plan.adopt):
            if plan.blocked:
                # Not "up to date": blocked masters are the ones the build
                # cannot make (2026-12-10 review).
                _warn(
                    f"{len(plan.blocked):,} track(s) cannot be made (Not possible above). "
                    "The edition is not up to date; nothing was built."
                )
            else:
                _ok("The Car edition is already up to date.")
            return

        busy = eb.pipeline_pids()
        if busy:
            _warn(
                f"Other MUSAEUS work is running: {eb.describe_work(busy)}. "
                "Masters can move under a build, so finish it first."
            )
            return

        # A moved folder gets the command line's way out as menu entries:
        # both builds pass --rebuild-missing, and only when chosen. default="2"
        # is still Back, so a piped or exhausted stdin chooses nothing. Same
        # idiom as the Misc menu.
        options = [
            "Build everything" + (" again (--rebuild-missing)" if moved else ""),
            "Build the first N now" + (" (--rebuild-missing)" if moved else " (resumable)"),
            "Back — build nothing",
        ]
        choice = _choose("Car edition", options, default="2")
        try:
            idx = int(choice)
        except ValueError:
            return
        if idx == 2:
            return
        if moved:
            pre = pre.with_rebuild_missing()

        limit = None
        if idx == 1:
            if not plan.bake:
                _info("Nothing to bake; the other work in the plan runs as one build.")
            else:
                raw = _prompt("How many tracks to bake now").strip()
                try:
                    limit = int(raw)
                except ValueError:
                    _warn(f"Not a number: {raw!r}. Nothing was built.")
                    return
                if limit < 1:
                    _warn("A count of at least 1 is needed. Nothing was built.")
                    return
                if limit >= len(plan.bake):
                    _info(f"Only {len(plan.bake):,} track(s) to bake; that is the whole build.")
                    limit = None

        pre = pre.with_limit(limit)
        if not pre.fits:
            _warn(
                f"Not enough free space: about {pre.needed / 1_000_000_000:.1f} GB needed, "
                f"{pre.free / 1_000_000_000:.1f} GB free."
            )
            return

        if limit is not None:
            _warn(f"This will encode the first {limit:,} of {len(plan.bake):,} track(s).")
        elif plan.bake:
            _warn(f"This will encode {len(plan.bake):,} track(s).")
        else:
            # Moves, re-tags, removals and adopts only. "This will encode 0"
            # would hide the work the typed word is confirming (second-agent
            # review, 2026-12-09).
            doing = []
            for label, n in (
                ("move", len(plan.move)),
                ("re-tag", len(plan.retag)),
                ("remove", len(plan.remove)),
                ("adopt", len(plan.adopt)),
            ):
                if n:
                    doing.append(f"{label} {n:,} file{'' if n == 1 else 's'}")
            _warn("Nothing to encode; this will " + (", ".join(doing) or "update the record") + ".")
        deletes = len(pre.deletes)
        if plan.bake and deletes:
            # A limited build still deletes every copy the plan removes,
            # including the ones it makes again (CodeRabbit, #372): name the
            # count, not a cause the plan cannot state.
            _warn(f"This will also delete {deletes:,} copy(ies) before it bakes.")
        if pre.rebuild_missing:
            # Not "every missing copy" (CodeRabbit, #372): a limit bakes only
            # the copies it selects, and a copy whose master is gone cannot be
            # made at all.
            _warn(
                "The folder looks moved: --rebuild-missing is on, so this build "
                "remakes the missing copies it selects."
            )
        _info("It pauses while you use the machine, and a stopped build carries on next time.")
        if _prompt("Type CAR to confirm").strip() != "CAR":
            _info("Not built. The plan above is unchanged.")
            return

        cmd = [sys.executable, "-m", "musaeus.cli", "edition-build", "car"]
        if limit is not None:
            cmd += ["--limit", str(limit)]
        if pre.rebuild_missing:
            cmd += ["--rebuild-missing"]
        _info("Running: " + " ".join(cmd[1:]))
        _info("Ctrl-C stops it; finished copies are kept and skipped next time.")
        try:
            rc = subprocess.run(cmd).returncode
        except KeyboardInterrupt:
            _warn("Stopped. Finished copies are kept; re-run to continue.")
            return
        if rc == 0:
            if limit is None:
                _ok("Car edition built.")
            else:
                _ok(f"Built the first {limit:,} track(s); run it again to carry on.")
        else:
            _err(f"The builder exited {rc} — see the output above.")

    def _iphone_plan(self, conn, budget: int | None):
        """The iPhone build's plan and the selection behind it, read-only."""
        from . import edition_build as eb
        from .edition_ledger import ledger_path, open_for_reading
        from .editions import EDITIONS, select_edition

        cfg = self._config
        assert cfg is not None
        masters, root = Path(cfg.alac_archive), eb.IPHONE_KIND.root(cfg)
        tag_overrides = eb.load_tag_overrides(cfg.meta_dir / eb.TAG_OVERRIDES_FILENAME)
        ledger = open_for_reading(ledger_path(cfg))
        try:
            if budget is not None:
                return eb.budgeted(
                    conn,
                    ledger,
                    masters,
                    root,
                    eb.IPHONE_KIND,
                    budget,
                    tag_overrides=tag_overrides,
                )
            plan = eb.make_plan(
                conn,
                ledger,
                masters,
                root,
                kind=eb.IPHONE_KIND,
                tag_overrides=tag_overrides,
            )
            return plan, select_edition(conn, EDITIONS["iphone"], makeable=plan.makeable)
        finally:
            ledger.close()

    def _lossless_build(self) -> None:
        """The Lossless edition's plan, then the build on a typed BUILD.

        The plan is worked out here, in-process and read-only, from the
        console's own configuration: the dry run that answers "what would it
        do?" writes nothing. Only the build runs as a separate process, the
        way the iPhone build does.
        """
        import subprocess
        import sys

        from . import edition_build as eb
        from .edition_ledger import ledger_path, open_for_reading

        cfg = self._config
        if cfg is None:
            return
        try:
            tag_overrides = eb.load_tag_overrides(cfg.meta_dir / eb.TAG_OVERRIDES_FILENAME)
        except eb.EditionTagError as exc:
            _err(str(exc))
            return
        # The menu's usual connection: the plan only reads, and a read-only
        # one cannot tidy SQLite's -wal/-shm away when it closes. The BUILD
        # itself opens the catalogue read-only (musaeus edition-build).
        conn = self._open_db()
        if conn is None:
            return
        ledger = open_for_reading(ledger_path(cfg))
        try:
            plan = eb.make_plan(
                conn,
                ledger,
                Path(cfg.alac_archive),
                Path(cfg.alac_library),
                tag_overrides=tag_overrides,
            )
        finally:
            conn.close()
            ledger.close()

        _section("Lossless edition — what a build would do")
        # The folder the build really writes to: the menu label is a fixed
        # string, the configured folder is not (second review of #49).
        print(f"  Lossless edition: {cfg.alac_library}")
        print(f"  From the masters: {cfg.alac_archive}")
        for line in eb.plan_lines(plan, workers=2, free=eb.free_bytes(Path(cfg.alac_library))):
            print(line)
        _info("Nothing has been baked or written yet.")
        if not (plan.bake or plan.move or plan.retag or plan.remove or plan.adopt):
            _ok("The edition is already up to date.")
            return
        busy = eb.pipeline_pids()
        if busy:
            _warn(
                f"Other MUSAEUS work is running: {eb.describe_work(busy)}. "
                "Build the edition when it has finished."
            )
            return

        hours = max(1, round(plan.hours(2)))
        _info(
            f"Building bakes {len(plan.bake):,} track(s) — roughly {hours} hour(s). It "
            "pauses while you use the machine, and a stopped build carries on next time."
        )
        if _prompt("Build it now? Type BUILD to confirm").strip() != "BUILD":
            _info("Not built.")
            return
        cmd = [sys.executable, "-m", "musaeus.cli", "edition-build", "lossless"]
        _info("Running: musaeus edition-build lossless")
        _info("Ctrl-C stops it; finished copies are kept and skipped next time.")
        try:
            rc = subprocess.run(cmd).returncode
        except KeyboardInterrupt:
            _warn("Stopped. Finished copies are kept; run it again to carry on.")
            return
        if rc == 0:
            _ok("Lossless edition built.")
        else:
            _err(f"The build exited {rc} — see the output above.")

    def _usb_menu(self) -> None:
        """Front door to scripts/usb_transfer/transfer_to_usb.py.

        This menu never wipes or copies anything itself. It shells out to
        that script unmodified so none of its five safety gates (denylist,
        typed confirmation, TTY check, root check, --execute gate -- see
        that script's own module docstring) are re-implemented or weakened
        here. A dry run always runs first and always prints what would
        happen; the real transfer only starts after you additionally type
        "yes" here AND pass that script's own typed device confirmation.
        """
        import os
        import subprocess

        _section("USB Transfer")
        if sys.platform == "win32":
            # shortcut: the transfer wipes and formats with Linux tools (wipefs,
            # parted, mkfs, /dev/sdX, sudo); a Windows transfer is its own work.
            _warn("USB transfer runs on Linux only for now. Nothing was touched.")
            _prompt("Press Enter to go back")  # else the main menu scrolls it away
            return
        script = _USB_SCRIPT
        if not script.exists():
            _err(f"Script not found: {script}")
            return

        labels = ["ALAC (Lossless)", "Car", "iPhone (VLC, by cable)", "Back"]
        choice = _choose("Which library to transfer", labels)
        try:
            idx = int(choice)
        except ValueError:
            return
        if idx == 3:
            return
        if idx == 2:
            from .iphone_sync import genre_counts, sync

            assert self._config is not None
            try:
                counts = genre_counts(self._config.db_path)
                names = list(counts)
                for i, g in enumerate(names, 1):
                    print(f"    {i:>3}  {g} ({counts[g]:,})")
                raw = _prompt("Genre numbers, e.g. 1 4 7 (blank = all, in priority order)")
                try:
                    nums = [int(x) for x in raw.replace(",", " ").split()]
                except ValueError:
                    nums = [0]  # not a number: refused below
                if not all(1 <= n <= len(names) for n in nums):
                    _warn(f"Not a genre number: {raw!r}. Nothing was touched.")
                else:
                    picked = tuple(dict.fromkeys(names[n - 1] for n in nums))
                    # ~/iphone is the CLI default mount
                    sync(self._config.iphone_library, Path.home() / "iphone", genres=picked)
            except Exception as exc:  # noqa: BLE001 -- keep the menu alive, say what broke
                _err(f"iPhone sync stopped: {exc}")
            _prompt("Press Enter to go back")
            return
        library = ["alac", "car"][idx]

        device = _prompt("Device path, e.g. /dev/sdb (blank = choose from a list)").strip()

        cmd = [sys.executable, str(script), "--library", library]
        if device:
            cmd += ["--device", device]

        _info("Dry run first — nothing is touched yet.")
        subprocess.run(cmd)

        _warn("The next step WIPES the device above and copies the library onto it.")
        proceed = _prompt('Type "yes" to continue to the real transfer, anything else to stop')
        if proceed.strip().lower() != "yes":
            _info("Stopped. Nothing was touched.")
            return

        execute_cmd = cmd + ["--execute"]
        if os.geteuid() != 0:
            # Plain `sudo` resets HOME to /root, and config.py resolves
            # ~/.config/musaeus/settings.env from HOME -- without -E the
            # script can't find MUSAEUS_VAULT_ROOT even though it works
            # fine un-prefixed (2026-09-03, caught before any wipe ran).
            _info("This needs root for the wipe/format step — running it under sudo now.")
            execute_cmd = ["sudo", "-E"] + execute_cmd

        _info("Handing off to the transfer script's own device confirmation now.")
        subprocess.run(execute_cmd)

    def _main_menu(self) -> None:
        options = [
            ("Status", self._show_status),
            ("Run full pipeline  [DRY RUN]", lambda: self._run_pipeline(dry_run=True)),
            ("Run full pipeline  [LIVE]", lambda: self._run_pipeline(dry_run=False)),
            ("Run an Act…  (1 / 2 / 3 / Enrichment)", self._act_menu),
            ("Run single stage…", self._stage_menu),
            ("Build an Edition…  (Lossless / Car / iPhone)", self._edition_menu),
            ("Transfer to USB / iPhone…", self._usb_menu),
            ("Dedupe review", self._run_dedupe),
            ("View recent runs", self._show_runs),
            ("Inspect a run", self._show_run_detail),
            ("View duplicates", self._show_duplicates),
            ("Configuration", self._show_config),
            ("Enter/Update API Keys", self._manage_api_keys),
            ("Reset / fresh start", self._reset_menu),
            ("Workspace — worktrees & docs", self._show_workspace),
            ("Misc. Options…  (screensaver jobs — these can run for HOURS)", self._misc_menu),
            ("Quit", self._quit),
        ]
        # The Debian package has no scripts/: offer only what is there (Codex review of #219).
        if not _USB_SCRIPT.exists():
            options = [o for o in options if o[1] != self._usb_menu]

        _header(f"MUSAEUS  v{self.VERSION}")
        choice = _choose("Select action", [label for label, _ in options])

        try:
            idx = int(choice)
        except ValueError:
            _warn(f"Invalid choice: {choice!r}")
            return

        if 0 <= idx < len(options):
            _, action = options[idx]
            try:
                action()
            except KeyboardInterrupt:
                print()
                _warn("Interrupted.")
        else:
            _warn(f"No option {idx}.")

    def _quit(self) -> None:
        print()
        _ok("Goodbye.")
        self._running = False

    # ── Entry point ───────────────────────────────────────────────────────────

    def run(self) -> None:
        """Start the interactive console loop."""
        # Suppress library-level logging noise in console mode
        logging.basicConfig(
            level=logging.WARNING,
            format="%(levelname)s  %(name)s  %(message)s",
        )

        _header(f"MUSAEUS  v{self.VERSION}  —  Music Library Pipeline")
        print()
        _info("Musaeus — the student of Orpheus, keeper of sacred knowledge.")
        _info("Type a number and press Enter at each menu.")

        if not self._boot_check():
            sys.exit(1)

        while self._running:
            try:
                self._main_menu()
            except KeyboardInterrupt:
                print()
                _warn("Choose the Quit option to exit cleanly.")
            except Exception:
                _err("Unexpected error in console loop:")
                traceback.print_exc()


def main() -> None:
    """Entry point for `musaeus console` and `python -m musaeus.console`."""
    from . import utf8_stdio

    utf8_stdio()
    Console().run()


if __name__ == "__main__":
    main()
