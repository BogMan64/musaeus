"""One lock on the masters, taken by every job that reads or changes them.

Review of #87, findings 9 and 10 (2026-10-07): nothing stopped two jobs from
running at once. The P0 scope lock (`musaeus/safety/lock.py`) only ever locks
test folders, so on the live vault preflight always found it free; and the
monthly wrappers guessed from the process list (`busy()`), which missed cases
`scripts/musaeus_running.sh` caught and the other way round.

A job that changes masters -- a pipeline run, the bit-rot repair, the delete,
swap and merge tools -- holds it exclusively. The swap tool hands its hold to
the delete tool it runs (handoff), so --retire is locked from choosing to
deleting. A job that only reads them -- an
edition build, the music backup -- holds it shared, so builds still run side by
side but nothing changes a master under them. `fcntl.flock`: the kernel frees it
when the holder dies, `kill -9` included. Who holds it is written beside it for
the message, never for the decision.

A job that cannot get it says who has it and exits with EXIT_BUSY (75, "try
again later"); the monthly wrappers retry on that code.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .file_lock import process_alive, process_start_ticks, try_lock, unlock

#: Seconds from the Windows FILETIME epoch (1601-01-01) to the Unix epoch.
_FILETIME_EPOCH_DIFF = 11_644_473_600

if sys.platform == "win32":
    import _winapi
    import msvcrt

    from .file_lock import try_lock_handoff, unlock_handoff


EXIT_BUSY = 75
LOCK_NAME = "masters.lock"
_HOLDERS = "masters.holders"
_held: list = []  # hold_for_process keeps its file open here until exit
#: (open lock file, exclusive) for every hold this process has now.
_open: list = []
#: The fd number (a handle on Windows) of a parent's held lock file, passed
#: down by handoff().
_FD_ENV = "MUSAEUS_MASTERS_LOCK_FD"
#: Windows: an inherited handle on the parent process holding the lock it
#: handed down. A handle, not a pid: Windows never reuses a pid while a handle
#: on that process is open (CodeRabbit on #309).
_PARENT_ENV = "MUSAEUS_MASTERS_LOCK_PARENT"
_SYNCHRONIZE = 0x00100000  # enough to wait on it, nothing more


def handoff() -> dict[str, Any]:
    """subprocess.run() arguments for a child that must run under THIS
    process's exclusive hold, taking no lock of its own (Codex audit
    2026-10-16, F9).

    The swap tool chooses what to retire under the lock and the delete tool
    deletes it; let go in between, another job could change the choice. The
    child is handed the very open file the lock is on: flock on the same
    open file description is the same lock, so the child's exclusive request
    succeeds while the parent -- waiting on it -- still holds it."""
    for fh, exclusive in _open:
        if exclusive:
            return _hand_down(fh)
    return {"env": dict(os.environ)}


def _hand_down(fh) -> dict[str, Any]:
    if sys.platform == "win32":
        # Windows has no pass_fds: the handle itself is inherited, and only it.
        h = msvcrt.get_osfhandle(fh.fileno())
        os.set_handle_inheritable(h, True)
        me = _winapi.GetCurrentProcess()
        # shortcut: one small handle per handoff stays open; fine for one child per run.
        parent = _winapi.DuplicateHandle(me, me, me, _SYNCHRONIZE, True, 0)
        return {
            "close_fds": True,
            "startupinfo": subprocess.STARTUPINFO(lpAttributeList={"handle_list": [h, parent]}),
            "env": {**os.environ, _FD_ENV: str(h), _PARENT_ENV: str(parent)},
        }
    fd = fh.fileno()
    os.set_inheritable(fd, True)
    return {"pass_fds": (fd,), "env": {**os.environ, _FD_ENV: str(fd)}}


def _own_copy(raw: int) -> int:
    """A new fd on the handed-down file. Closing it (a nested hold ending)
    never closes the parent's (re-review of #202)."""
    if sys.platform == "win32":
        me = _winapi.GetCurrentProcess()
        h = _winapi.DuplicateHandle(me, raw, me, 0, False, _winapi.DUPLICATE_SAME_ACCESS)
        return msvcrt.open_osfhandle(h, 0)
    return os.dup(raw)


def _inherited(lock_file: Path):
    """The parent's lock file, if one was handed down AND really is this lock
    file -- a stray or forged number opens nothing."""
    raw = os.environ.get(_FD_ENV, "")
    if not raw.isdigit():
        return None
    try:
        fd = _own_copy(int(raw))
    except (OSError, OverflowError):
        return None
    try:
        same = os.path.samestat(os.fstat(fd), os.stat(lock_file))
    except OSError:
        same = False
    if not same:
        os.close(fd)
        return None
    return os.fdopen(fd, "a+")


def _parent_alive() -> bool:
    """Windows: the parent that handed down the lock still runs."""
    raw = os.environ.get(_PARENT_ENV, "")
    if sys.platform == "win32" and raw.isdigit():
        try:
            return _winapi.WaitForSingleObject(int(raw), 0) == _winapi.WAIT_TIMEOUT
        except (OSError, OverflowError):
            return False
    return False


def _take(fh, *, exclusive: bool, handed_down: bool) -> None:
    """Lock, or raise BlockingIOError. flock: a handed-down file shares the
    parent's lock, and keeps it if the parent dies. Windows refuses a second
    lock even on the parent's own file, and frees the parent's lock when the
    parent dies (CodeRabbit on #309). So there a handed-down child holds the
    handoff byte, and every other holder checks that byte is free."""
    if sys.platform == "win32":
        if handed_down:
            try_lock_handoff(fh, exclusive=True)
            # The parent may have died before this child took the byte; another
            # job may hold the lock now (CodeRabbit on #309). Alive, the parent
            # still holds it, so nobody else can.
            if not _parent_alive():
                unlock_handoff(fh)
                raise BlockingIOError("the parent that handed down the lock has ended")
            return
        try_lock(fh, exclusive=exclusive)
        try:
            # No race: a child takes the byte only while its parent holds the lock.
            try_lock_handoff(fh, exclusive=False)
        except BlockingIOError:
            unlock(fh)
            raise
        unlock_handoff(fh)
    else:
        try_lock(fh, exclusive=exclusive)


class MastersBusy(RuntimeError):
    """Another job holds the masters lock in a mode this one cannot share."""


def _lock_dir(runs_root: Path | str, *, create: bool = True) -> Path:
    d = Path(runs_root) / "locks"
    if create:
        os.makedirs(d, exist_ok=True)
    return d


def _process_start_token(pid: int) -> str | None:
    """An id for when *pid* started, or None where it is unavailable.

    A pid alone can be reused by an unrelated process after the holder dies.
    The start time stays the same for the life of the process, so a holder
    record with a different start time is stale even while its pid runs.
    """
    if pid <= 0:
        return None
    if sys.platform == "win32":
        ticks = process_start_ticks(pid)
        return None if ticks is None else str(ticks)
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        return stat[stat.rindex(")") + 2 :].split()[19]
    except (OSError, ValueError, IndexError):
        return None


def _process_started_at(pid: int) -> float | None:
    """When *pid* started, as Unix seconds, or None if it cannot be read."""
    if pid <= 0:
        return None
    if sys.platform == "win32":
        ticks = process_start_ticks(pid)
        if ticks is None:
            return None
        return ticks / 10_000_000 - _FILETIME_EPOCH_DIFF
    try:
        return Path(f"/proc/{pid}").stat().st_mtime
    except OSError:
        return None


def _lock_is_held(lock_file: Path) -> bool | None:
    """True if another process holds *lock_file* now; None if not probed.

    Never probe while this process already holds a lock: a second open file
    description could change or disturb our own flock. The probe is POSIX
    only and reads the existing file without creating anything.
    """
    if sys.platform == "win32" or _open or not lock_file.is_file():
        return None
    try:
        with open(lock_file, "rb") as fh:
            try:
                try_lock(fh, exclusive=True)
            except BlockingIOError:
                return True
            unlock(fh)
            return False
    except OSError:
        return None


def _holder_record_live(record: dict, record_path: Path, pid: int) -> bool:
    if not process_alive(pid):
        return False
    token = record.get("start_token")
    if token is not None:
        current = _process_start_token(pid)
        return current is None or str(token) == current
    # A record written before the pid's process started cannot be its holder
    # (legacy records lack start_token; synthetic/corrupt ones too). If the
    # process cannot be queried (for example, access denied), keep the record
    # rather than hide a possible live holder.
    started = _process_started_at(pid)
    if started is None:
        return True
    try:
        recorded = record_path.stat().st_mtime
    except OSError:
        return True
    return recorded + 2 >= started


def holders(runs_root: Path | str) -> list[dict]:
    """Who holds the lock now, as far as their records say (dead ones dropped).

    Asks without creating anything: a status check must be safe to run
    against a path that does not exist (2026-11-25). Malformed records and
    stale records whose pid was reused are ignored.
    """
    out: list[dict] = []
    d = _lock_dir(runs_root, create=False)
    if not d.is_dir():
        return out
    lock_file = d / LOCK_NAME
    if not lock_file.exists():
        return out
    held = _lock_is_held(lock_file)
    if held is False:
        return out
    for f in sorted((d / _HOLDERS).glob("*.json")):
        try:
            h = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(h, dict):
            continue
        try:
            pid = int(h.get("pid", 0) or 0)
        except (TypeError, ValueError):
            continue
        if pid > 0 and _holder_record_live(h, f, pid):
            out.append({**h, "pid": pid})
    return out


def describe_holders(runs_root: Path | str) -> list[str]:
    """One line per live holder: what it is, its pid, its mode and when it began."""
    return [
        f"{h.get('what', '?')} (pid {h.get('pid')}, {h.get('mode')}, since {h.get('since', '?')})"
        for h in holders(runs_root)
    ]


def _describe(hs: list[dict]) -> str:
    if not hs:
        return "another MUSAEUS job"
    return ", ".join(f"{h.get('what', '?')} (pid {h.get('pid')}, {h.get('mode')})" for h in hs)


@contextmanager
def masters_lock(runs_root: Path | str, *, exclusive: bool, what: str) -> Iterator[None]:
    """Hold the masters lock for the block, or raise MastersBusy at once."""
    lock_dir = _lock_dir(runs_root)
    # Exclusive only: a shared request on the parent's open file would turn
    # the parent's exclusive hold into a shared one.
    inherited = _inherited(lock_dir / LOCK_NAME) if exclusive else None
    fh = inherited or open(lock_dir / LOCK_NAME, "a+", encoding="utf-8")  # noqa: SIM115 -- held for the block
    try:
        _take(fh, exclusive=exclusive, handed_down=inherited is not None)
    except BlockingIOError:
        fh.close()
        raise MastersBusy(
            f"the masters are in use by {_describe(holders(runs_root))}; try again when it "
            f"has finished"
        ) from None
    record = lock_dir / _HOLDERS / f"{os.getpid()}-{uuid.uuid4().hex[:8]}.json"
    record.parent.mkdir(exist_ok=True)
    record_data: dict[str, Any] = {
        "pid": os.getpid(),
        "what": what,
        "mode": "exclusive" if exclusive else "shared",
        "since": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    token = _process_start_token(os.getpid())
    if token is not None:
        record_data["start_token"] = token
    record.write_text(
        json.dumps(record_data),  # fmt: skip
        encoding="utf-8",
    )
    _open.append((fh, exclusive))
    try:
        yield
    finally:
        _open.remove((fh, exclusive))
        record.unlink(missing_ok=True)
        if inherited is None:  # never unlock the parent's hold
            unlock(fh)
        elif sys.platform == "win32":
            unlock_handoff(fh)
        fh.close()


def hold_for_process(*, exclusive: bool, what: str, runs_root: Path | str | None = None) -> None:
    """For a script: hold the lock until the process ends, or exit EXIT_BUSY."""
    if runs_root is None:
        from .config import get_config

        runs_root = get_config().runs_root
    cm = masters_lock(runs_root, exclusive=exclusive, what=what)
    try:
        cm.__enter__()
    except MastersBusy as exc:
        print(f"NOT RUN: {exc}", file=sys.stderr)
        sys.exit(EXIT_BUSY)
    _held.append(cm)  # released by the kernel when the process exits
