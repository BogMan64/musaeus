"""The masters' monthly backup to NUC8TB, on its own (Grey, 2026-10-07).

The nightly backup (backup-tiers/nuc_backup.sh) covers /home and /etc only; the
music vault on FORGE2TB was backed up by hand, and those copies quietly went a
week stale. This makes a dated copy every month, the way the hand-made ones were
laid out, so the bit-rot repair (musaeus/bitrot_repair.py) finds it:

    <root>/2.-MUSAEUS_ALAC_Archive_YYYYMMDD/ALAC-Archival/...      the masters
    <root>/2.-MUSAEUS_ALAC_Archive_YYYYMMDD/vault_state/...        catalogue, ledger, MetaData

Unchanged songs are hard-linked to the previous copy (rsync --link-dest), so a
month costs only what changed. Linked copies share disk blocks: they protect
against a damaged or deleted master on FORGE2TB, not against NUC8TB itself
failing -- that is what the USB2 copy in the drawer is for.

`vault_state/_db_backups/` carries the live ledger and cache files
(`hash_index.db`, `editions.db`, `mb_cache.db`) and other small files, but not
the historical `musaeus_pre_*.db`, `hash_index_pre_*.db`, `editions_pre_*.db`
and similar one-off snapshots: those are point-in-time copies, and carrying all
of them grew every monthly copy by tens of gigabytes. The ledgers are also
copied consistently at the top of `vault_state/` through `sqlite3.backup()`.

A new copy is made under <name>.partial and checked before anything old is
removed: rsync, comparing checksums, must find no difference from the masters,
the counts must match, and the database copies must pass integrity_check. Only
then is it renamed to its dated name, and only then are copies beyond the newest
KEEP removed -- only folders named exactly 2.-MUSAEUS_ALAC_Archive_YYYYMMDD;
nothing else on the drive is ever touched.

A copy that fails its check keeps the .partial name, so it is never counted as
one of the KEEP and never used by the bit-rot repair. Written under the final
name, it once would have been both: the next month's rotation deleted the last
good copy to keep it (review of #87, finding 3).

A second run on the same day builds its own .partial beside the day's verified
copy, and the verified copy is set aside only once the new one has passed its
check (Codex audit 2026-10-16, F7: it used to be taken back under .partial
first, so a failed retry left the day with no counted copy at all). The
.partial is the run's own, so rsync --delete inside it is safe -- without it, a
master renamed since the last attempt left its old name behind, the counts never
agreed again and every retry that day failed.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from .edition_ledger import LEDGER_FILENAME
from .file_lock import try_lock
from .hasher import audio_hash, file_hash

PREFIX = "2.-MUSAEUS_ALAC_Archive_"
_NAME_RE = re.compile(r"^2\.-MUSAEUS_ALAC_Archive_(\d{8})$")
KEEP = 2
PARTIAL = ".partial"
#: The day's previous verified copy, for the moment between setting it aside
#: and naming the new one. Never counted; put back or removed by the next run.
SUPERSEDED = ".superseded"
#: A new copy with fewer files than this share of the newest dated copy is
#: not trusted to replace or rotate anything without --allow-shrink: masters
#: that were moved or emptied would otherwise "verify" against themselves
#: (review of #200, finding 1 -- on 2026-10-13 every master WAS moved away).
SHRINK_FLOOR = 0.9
#: The live ledgers and cache from _db_backups that belong in a monthly copy.
#: hash_index.db and editions.db are also copied consistently at the top of
#: vault_state/ by _databases(); mb_cache.db is a rebuildable cache. Other .db
#: files there are historical snapshot dumps, and subdirectories are old
#: snapshot folders (pre_reorg_20261212/). Scope these rules to _db_backups so
#: a same-named file in MetaData is never skipped.
_VAULT_STATE_LIVE_DBS = ("hash_index.db", LEDGER_FILENAME, "mb_cache.db")
_VAULT_STATE_INCLUDES = tuple(f"--include=/_db_backups/{name}*" for name in _VAULT_STATE_LIVE_DBS)
_VAULT_STATE_EXCLUDES = (
    "--exclude=/_db_backups/*.db*",
    "--exclude=/_db_backups/*/",
)


@dataclass
class Report:
    dest: Path
    problems: list[str] = field(default_factory=list)
    removed: list[Path] = field(default_factory=list)
    files: int = 0
    #: Copies left under .partial by earlier failed runs: never counted, never
    #: removed by rotation, reported so a person can look.
    unverified: list[Path] = field(default_factory=list)


def _databases(vault: Path) -> tuple[tuple[str, Path], ...]:
    """The SQLite files a copy must carry consistently, by name in vault_state/.

    hash_index.db is the deny list: copied raw it could be caught mid-write and
    was never checked (review of #87, finding 13)."""
    return (
        ("musaeus.db", vault / "musaeus.db"),
        (LEDGER_FILENAME, vault / "_db_backups" / LEDGER_FILENAME),
        ("hash_index.db", vault / "_db_backups" / "hash_index.db"),
    )


def dated_copies(root: Path) -> list[Path]:
    """This root's monthly copies, newest first (by the date in the name)."""
    found = [
        d for d in root.iterdir()
        if d.is_dir() and _NAME_RE.match(d.name) and (d / "ALAC-Archival").is_dir()
    ] if root.is_dir() else []  # fmt: skip
    return sorted(found, key=lambda d: d.name, reverse=True)


def to_remove(copies: list[Path], keep: int = KEEP) -> list[Path]:
    """The copies beyond the newest *keep*."""
    return copies[keep:]


def _rsync(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["rsync", "-a", *args], capture_output=True, text=True, check=False)


def _recover(root: Path) -> None:
    """Finish any swap a crash cut short (see _replace), whatever its day --
    a run on another day would otherwise leave it for ever (review of #200,
    finding 3)."""
    for aside in sorted(root.glob(f"{PREFIX}*{SUPERSEDED}")):
        final = aside.with_name(aside.name[: -len(SUPERSEDED)])
        if not (aside.is_dir() and _NAME_RE.match(final.name)):
            continue
        if final.is_dir():
            shutil.rmtree(aside)  # the new copy was named: the old one was on its way out
        else:
            aside.rename(final)  # the new one never was: the verified old one is the copy


def _replace(work: Path, final: Path) -> None:
    """Name the verified *work* copy *final*, setting aside the day's earlier
    copy only now. A directory cannot be renamed over another, so for a moment
    the old copy is under SUPERSEDED; _recover finishes the job if a crash
    lands there."""
    aside = final.with_name(final.name + SUPERSEDED)
    if final.is_dir():
        final.rename(aside)
    work.rename(final)
    if aside.is_dir():
        shutil.rmtree(aside)


def make_copy(vault: Path, root: Path, today: str) -> tuple[Path, list[str]]:
    """Copy the masters and the vault's state into <root>/<PREFIX><today>.partial.

    The day's verified copy, if there is one, is left alone and linked against
    (F7); the .partial is this run's own, so files that have left the masters
    are deleted from it.
    """
    _recover(root)
    dest = root / f"{PREFIX}{today}{PARTIAL}"
    previous = next(iter(dated_copies(root)), None)
    (dest / "vault_state").mkdir(parents=True, exist_ok=True)
    problems: list[str] = []
    link = [f"--link-dest={previous / 'ALAC-Archival'}"] if previous else []
    r = _rsync(
        "--delete",
        *link,
        f"{vault / 'Libraries' / 'ALAC-Archival'}/",
        f"{dest / 'ALAC-Archival'}/",
    )
    if r.returncode:
        problems.append(
            f"copying the masters failed (rsync {r.returncode}): {r.stderr.strip()[:200]}"
        )
    for name, src in _databases(vault):
        if src.is_file():
            s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
            t = sqlite3.connect(dest / "vault_state" / name)
            s.backup(t)
            t.close()
            s.close()
    r = _rsync(
        "--delete",
        "--delete-excluded",
        *_VAULT_STATE_INCLUDES,
        *_VAULT_STATE_EXCLUDES,
        str(vault / "MetaData"),
        str(vault / "_db_backups"),
        f"{dest / 'vault_state'}/",
    )
    if r.returncode:
        problems.append(f"copying MetaData/_db_backups failed (rsync {r.returncode})")
    return dest, problems


def _baseline_problems(vault: Path, dest: Path) -> list[str]:
    """Masters that no longer hold the bytes they were baselined with.

    `verify_copy`'s only reference is the archive as it is now, so it proves
    the copy is faithful to today's master -- rot included. Rotation then
    deletes the oldest copy, which is the only one that predates the damage
    (audit 2026-12-01, H1).

    `archive_tier_hashes` holds the bytes and the decoded audio each file had
    when it was baselined, and it is the reference here. Every baselined file
    in the copy is compared by byte hash first: that reads the file but does
    not decode it, and a match is proof the copy is the master as baselined.
    Only a file whose bytes moved on is decoded, to tell a re-tag (the audio is
    unchanged, so nothing is lost) from rot.

    An audio difference from the baseline blocks rotation even when the file
    was deliberately replaced or transcoded: the baseline is the promise, and
    until it is refreshed by `musaeus bitrot --rebaseline` this copy cannot be
    certified. Blocking is the safe direction -- the alternative is deleting
    the only byte-exact copy of a master (CodeRabbit review of #355).

    A copy in which nothing could be compared is reported rather than passed:
    a check that silently matched no key at all is the failure this repository
    has hit twice ("verified almost nothing" beside a green tick).
    """
    db = dict(_databases(vault))["musaeus.db"]
    if not db.is_file():
        return []
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(archive_tier_hashes)")}
        if not columns:
            return []  # no baseline table: a fresh vault, nothing to promise yet
        # Only open_db() runs the vault's migrations and the backup path never
        # opens it, so the table can predate the audio_hash column. The byte
        # baseline in sha256 is still worth comparing on its own.
        audio = "audio_hash" if "audio_hash" in columns else "NULL"
        rows = {
            row[0]: (row[1], row[2])
            for row in conn.execute(f"SELECT path, sha256, {audio} FROM archive_tier_hashes")
        }
    except sqlite3.Error as exc:
        return [
            "the baseline in the vault's catalogue could not be read, so this copy "
            f"was not verified against it: {exc}"
        ]
    if not rows:
        return []
    src_root = vault / "Libraries" / "ALAC-Archival"
    copy_root = dest / "ALAC-Archival"
    compared = 0
    bad: list[str] = []
    unreadable: list[str] = []
    for p in copy_root.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(copy_root)
        row = rows.get(str(src_root / rel))
        if row is None:
            continue
        compared += 1
        stored_sha, stored_audio = row
        try:
            if stored_sha and file_hash(p) == stored_sha:
                continue  # the copy is the master exactly as it was baselined
        except OSError:
            unreadable.append(str(rel))
            continue
        if not stored_audio:
            # Bytes differ and there is no audio baseline to judge it by.
            # Migrated vaults carry such rows (db.py adds the column empty).
            bad.append(str(rel))
            continue
        try:
            current = audio_hash(p, strict=True)
        except Exception:  # noqa: BLE001 -- undecodable: that is not "verified"
            unreadable.append(str(rel))
            continue
        if current != stored_audio:
            bad.append(str(rel))
    problems: list[str] = []
    if bad:
        problems.append(
            f"{len(bad)} master(s) no longer hold the bytes they were baselined "
            f"with, so this copy holds the damage: {', '.join(bad[:3])}. Keeping "
            "every copy; repair, or rebaseline if the change was deliberate, "
            "before backing up again"
        )
    if unreadable:
        problems.append(
            f"{len(unreadable)} file(s) in the copy could not be read against "
            f"the baseline, so they are not verified: {', '.join(unreadable[:3])}"
        )
    if not compared:
        problems.append(
            "not one file in the copy matched a baselined path, so the baseline "
            f"check compared nothing (it looked under {src_root}). The archive "
            "has moved, or the baseline belongs to another vault -- refusing to "
            "rotate on a check that looked at nothing"
        )
    return problems


def verify_copy(vault: Path, dest: Path) -> tuple[int, list[str]]:
    """(files in the copy, problems). No problems means the copy is complete."""
    problems: list[str] = []
    src = vault / "Libraries" / "ALAC-Archival"
    # --checksum: size and modification time alone passed a damaged copy that
    # kept both (review of #87, finding 13). This reads both sides in full.
    r = _rsync(
        "--dry-run", "--checksum", "--itemize-changes", f"{src}/", f"{dest / 'ALAC-Archival'}/"
    )
    left = [line for line in r.stdout.splitlines() if line.strip()]
    if r.returncode or left:
        problems.append(
            f"the copy differs from the masters ({len(left)} item(s), rsync {r.returncode})"
        )
    n_src = sum(1 for p in src.rglob("*") if p.is_file())
    n_dst = sum(1 for p in (dest / "ALAC-Archival").rglob("*") if p.is_file())
    if n_src != n_dst:
        problems.append(f"{n_dst} files in the copy, {n_src} in the masters")
    for name, src_db in _databases(vault):
        if not src_db.is_file():
            continue
        try:
            conn = sqlite3.connect(f"file:{dest / 'vault_state' / name}?mode=ro", uri=True)
            ok = conn.execute("pragma integrity_check").fetchone()[0]
        except sqlite3.Error as exc:
            ok = str(exc)
        if ok != "ok":
            problems.append(f"{name} copy failed its integrity check: {ok}")
    problems.extend(_baseline_problems(vault, dest))
    return n_dst, problems


def _files(copy: Path) -> int:
    return sum(1 for p in (copy / "ALAC-Archival").rglob("*") if p.is_file())


def run(
    vault: Path,
    root: Path,
    keep: int = KEEP,
    today: str | None = None,
    allow_shrink: bool = False,
) -> Report:
    """Make, check, and only then rotate. Never removes anything after a problem.

    One run at a time on a root: two would build in the same .partial and
    race in _replace (review of #200, finding 4). The lock is on the root
    folder itself, so no file is added to the drive."""
    # shortcut: Windows cannot open a folder to lock it, so this raises there;
    # step 7 of the Windows plan gives backup its own way to copy and lock.
    fd = os.open(root, os.O_RDONLY)
    try:
        try:
            try_lock(fd, exclusive=True)
        except BlockingIOError:
            return Report(root, ["another backup run is using this drive"])
        return _run(vault, root, keep, today, allow_shrink)
    finally:
        os.close(fd)


def _run(vault: Path, root: Path, keep: int, today: str | None, allow_shrink: bool) -> Report:
    today = today or date.today().strftime("%Y%m%d")
    _recover(root)  # before counting: a copy set aside is still the last copy
    # The LARGEST copy kept, not the newest: compared only with the newest,
    # masters drained a little each month (100 -> 91 -> 82) passed every run
    # and rotated the last full copy away (re-review of #200). A shrink that
    # was meant needs --allow-shrink until the big copy has rotated out.
    newest = max(dated_copies(root), key=_files, default=None)
    had = _files(newest) if newest else 0
    work, problems = make_copy(vault, root, today)
    files, more = verify_copy(vault, work)
    if files == 0:
        more.append("the masters folder holds no files: not a backup")
    elif had and files < had * SHRINK_FLOOR and not allow_shrink:
        more.append(
            f"{files} files against {had} in {newest.name if newest else 'the last copy'}: "
            f"the masters shrank by more than {1 - SHRINK_FLOOR:.0%} -- moved or emptied? "
            f"If it was meant, run again with --allow-shrink"
        )
    report = Report(work, problems + more, files=files)
    report.unverified = sorted(
        d
        for d in root.iterdir()
        if d.is_dir() and d != work and d.name.endswith((PARTIAL, SUPERSEDED))
    )
    if report.problems:
        return report  # stays .partial: an old copy is the only good one; keep them all
    (work / "BACKUP_VERIFIED_AT.txt").write_text(f"{date.today().isoformat()}\n", encoding="utf-8")
    dest = root / f"{PREFIX}{today}"
    _replace(work, dest)
    report.dest = dest
    for old in to_remove(dated_copies(root), keep):
        if old != dest and _NAME_RE.match(old.name):
            shutil.rmtree(old)
            report.removed.append(old)
    return report
