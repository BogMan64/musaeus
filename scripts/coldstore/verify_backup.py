#!/usr/bin/env python3
"""Check a cold backup drive is still intact. Standalone -- needs nothing else.

Read this if you are finding it years later
===========================================
This script lives on the backup drive. It needs only Python 3 (any version
from 3.6) and the drive itself. No MUSAEUS, no database, no internet, no
installation. Copy it anywhere, run it against the drive, and it will tell
you whether the files are still the files.

    python3 verify_backup.py create /path/to/drive/folder
    python3 verify_backup.py verify /path/to/drive/folder

`create` writes BACKUP_MANIFEST.sha256 inside that folder, listing every
file with its SHA-256 and size. Run it once, when the copy is fresh and you
trust it.

`verify` re-reads every file and compares. It reports four things:

    OK        the file is byte-for-byte what it was
    CHANGED   the bytes differ -- silent corruption, or an edit
    MISSING   the manifest lists it and it is not there
    NEW       it is there and the manifest does not list it

Why this exists
---------------
A drive sitting unplugged in a drawer is safe from accidents but not from
physics. Magnetic domains weaken, flash cells leak charge, and a bad sector
develops without anyone reading it. Nothing announces this. The file still
opens, the player still shows the right length, and a few seconds of audio
are quietly wrong -- or the file will not open at all on the one day you
need it.

The only defence is to have written down what the bytes were, while you
still trusted them, and to check occasionally. That is all this does.

How often
---------
Once a year is plenty, and spinning the drive up matters as much as the
check: a disk left unpowered for years can fail on the first spin. A yearly
five minutes turns "hopefully fine" into "verified on this date".

If verify reports CHANGED
-------------------------
The backup is damaged, not the original. Re-copy that file from the live
library. If the live library is gone too, that is what the second backup is
for -- do not overwrite anything until you have found a good copy.

Exit codes: 0 all well, 1 problems found, 2 could not run.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import sys
import time
from pathlib import Path

MANIFEST = "BACKUP_MANIFEST.sha256"
CHUNK = 1024 * 1024


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            b = fh.read(CHUNK)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def walk(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            if name == MANIFEST:
                continue
            p = Path(dirpath) / name
            if p.is_file() and not p.is_symlink():
                yield p


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}PB"


def create(root: Path, force: bool = False) -> int:
    out = root / MANIFEST
    if out.exists() and not force:
        print(
            f"{out} already exists. It is the record of what this copy held "
            "before any damage; a new one would describe the drive as it is "
            "now, damage included. Move the old file aside, then re-run with "
            "--force."
        )
        return 2
    files = list(walk(root))
    total = 0
    for f in files:
        with contextlib.suppress(OSError):
            total += f.stat().st_size
    print(f"Hashing {len(files):,} files ({human(total)}). This reads every byte.")
    lines, skipped, done, started = [], [], 0, time.time()
    for i, f in enumerate(files, 1):
        try:
            digest = sha256(f)
            size = f.stat().st_size
        except OSError as exc:
            print(f"  ! could not read {f}: {exc}")
            skipped.append(str(f))
            continue
        rel = f.relative_to(root).as_posix()
        lines.append(f"{digest}  {size}  {rel}")
        done += size
        if i % 200 == 0 or i == len(files):
            pct = 100 * done / total if total else 100
            rate = done / max(time.time() - started, 0.001)
            print(f"  {i:,}/{len(files):,}  {pct:5.1f}%  {human(rate)}/s")
    part = out.with_name(out.name + ".part")
    with open(part, "w", encoding="utf-8") as fh:
        fh.write(f"# Backup manifest written {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        fh.write(f"# {len(lines):,} files, {human(total)}\n")
        fh.write("# sha256  size  path (relative to this folder)\n")
        fh.write("\n".join(lines) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    written = [
        ln
        for ln in part.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.startswith("#")
    ]
    if written != lines:
        part.unlink()
        print("The new manifest did not write cleanly. The old one is untouched.")
        return 2
    part.replace(out)
    print(f"\nWrote {out}")
    print(f"{len(lines):,} files recorded. Keep this file WITH the backup.")
    if skipped:
        print(f"{len(skipped):,} files could not be read and are NOT recorded.")
        return 1
    return 0


def verify(root: Path) -> int:
    man = root / MANIFEST
    if not man.is_file():
        print(f"No {MANIFEST} in {root}.")
        print("Nothing to compare against -- run `create` when you trust the copy.")
        return 2

    lines = man.read_text(encoding="utf-8").splitlines()
    recorded: dict[str, tuple[str, int]] = {}
    stated = None
    for line in lines:
        if not line.strip():
            continue
        if line.startswith("#"):
            if " files," in line and stated is None:
                try:
                    stated = int(line.split()[1].replace(",", ""))
                except (IndexError, ValueError):
                    stated = None
            continue
        digest, size, rel = line.split("  ", 2)
        recorded[rel] = (digest, int(size))
    print(f"Manifest lists {len(recorded):,} files. Re-reading every byte.\n")
    if not recorded:
        print("Problem: the manifest lists no files. Refusing to call an empty folder intact.")
        return 2
    if stated is None:
        print(
            "Problem: the manifest carries no readable file count in its "
            "header. Refusing to call it intact."
        )
        return 1
    if stated != len(recorded):
        print(
            f"Problem: the manifest header says {stated:,} files but only "
            f"{len(recorded):,} records are readable. The manifest is damaged; "
            "this is not an intact backup."
        )
        return 1

    on_disk = {f.relative_to(root).as_posix(): f for f in walk(root)}
    ok = changed = missing = 0
    problems: list[str] = []
    started = time.time()

    for i, (rel, (digest, size)) in enumerate(sorted(recorded.items()), 1):
        f = on_disk.pop(rel, None)
        if f is None:
            missing += 1
            problems.append(f"MISSING  {rel}")
            continue
        try:
            actual = sha256(f)
        except OSError as exc:
            changed += 1
            problems.append(f"UNREADABLE  {rel}  ({exc})")
            continue
        if actual == digest:
            ok += 1
        else:
            changed += 1
            why = "size differs too" if f.stat().st_size != size else "same size, different bytes"
            problems.append(f"CHANGED  {rel}  ({why})")
        if i % 500 == 0:
            el = time.time() - started
            print(f"  {i:,}/{len(recorded):,} checked  ({el / 60:.1f} min)")

    new = sorted(on_disk)
    print("\n" + "=" * 58)
    print(f"  OK       {ok:,}")
    print(f"  CHANGED  {changed:,}")
    print(f"  MISSING  {missing:,}")
    print(f"  NEW      {len(new):,}  (present, not in the manifest)")
    print("=" * 58)

    if problems:
        print("\nProblems:")
        for p in problems[:60]:
            print(f"  {p}")
        if len(problems) > 60:
            print(f"  ... and {len(problems) - 60} more")
    for p in new[:20]:
        print(f"  NEW  {p}")

    if not problems and not new:
        print("\nThis backup is intact. Every file is byte-for-byte as recorded.")
        return 0
    if changed or missing:
        print("\nThe BACKUP is damaged, not the original.")
        print("Re-copy the affected files from the live library.")
        print("Do not overwrite anything until you have found a good copy.")
    return 1


def main() -> int:
    args = sys.argv[1:]
    if not args or args[0] not in ("create", "verify"):
        print(__doc__.split("Why this exists")[0].strip())
        return 2
    if args[0] == "create":
        if len(args) == 2:
            force = False
        elif len(args) == 3 and args[2] == "--force":
            force = True
        else:
            print(__doc__.split("Why this exists")[0].strip())
            return 2
        root = Path(args[1]).expanduser().resolve()
        if not root.is_dir():
            print(f"Not a folder: {root}")
            return 2
        return create(root, force)
    if len(args) != 2:
        print(__doc__.split("Why this exists")[0].strip())
        return 2
    root = Path(args[1]).expanduser().resolve()
    if not root.is_dir():
        print(f"Not a folder: {root}")
        return 2
    return verify(root)


if __name__ == "__main__":
    raise SystemExit(main())
