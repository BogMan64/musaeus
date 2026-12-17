#!/usr/bin/env python3
"""Correct the masters' ReplayGain tag and keep their loudness measurements in them.

Grey, 2026-10-06. Two things, one save per master:

  replaygain_track_gain  was written from the -23 LUFS (R128) gain, so players that
                         read ReplayGain (-18 reference) played the masters 5 dB too
                         quietly. Now the master's own R128_TRACK_GAIN + 5 dB. The
                         R128 tag itself is right and is left alone.
  MUSAEUS_LOUDNESS_MEASURED  the edition ledger's measurements of this audio
                         (musaeus/master_measurements.py), so they survive the ledger.

Only CATALOGUED masters; a master already right is skipped, so the run can stop and
resume. Dry run unless --execute. Run only while no musaeus process runs.

    python3 scripts/write_master_loudness_tags.py [--limit N] [--ids FILE] [--execute]
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from musaeus.config import get_config  # noqa: E402
from musaeus.edition_ledger import ledger_path, measurements_of, open_for_reading  # noqa: E402
from musaeus.loudness import R128_APPLE_REFERENCE, replaygain_from_r128  # noqa: E402
from musaeus.master_measurements import KEY, encode  # noqa: E402

R128_KEY = "----:com.apple.iTunes:R128_TRACK_GAIN"
RG_KEY = "----:com.apple.iTunes:replaygain_track_gain"


def _text(tags: Any, key: str) -> str | None:
    raw = tags.get(key) if tags is not None else None
    return bytes(raw[0]).decode("utf-8", "replace").strip() if raw else None


def wanted(tags: Any, lufs: float | None, measured: dict) -> dict[str, bytes]:
    """{tag: bytes} this master should hold that it does not. {} = already right."""
    out: dict[str, bytes] = {}
    r128 = _text(tags, R128_KEY)
    if r128 is not None:
        r128_db = int(r128) / 256.0
    elif lufs is not None:
        r128_db = R128_APPLE_REFERENCE - lufs
        out[R128_KEY] = str(int(round(r128_db * 256))).encode()
    else:
        r128_db = None
    if r128_db is not None:
        rg = f"{replaygain_from_r128(r128_db):+.2f} dB"
        if _text(tags, RG_KEY) != rg:
            out[RG_KEY] = rg.encode()
    if measured:
        blob = encode(measured)
        raw = tags.get(KEY) if tags is not None else None
        if not raw or bytes(raw[0]) != blob:
            out[KEY] = blob
    return out


def write_tags(fp: str, todo: dict[str, bytes], audio_hash: str | None = None) -> None:
    """Give the master at fp the tags in todo, without ever saving the master itself.

    mutagen rewrites the file it saves, so a run killed or a disk filled part way
    through left a damaged master (review of #88, finding 3). The tags go on a copy
    beside the master (<name>.tagging), which takes its place in one rename once on
    disk (musaeus.safe_save, shared with the edition build). A kill leaves the master
    whole, and at most the copy, which the next run replaces.

    The copy is checked before it replaces the master: every tag in todo reads
    back, and, given the master's *audio_hash*, its audio decodes to that hash
    (review of #135-#139, finding 7; CLAUDE.md: verify, then rename).
    """
    from mutagen.mp4 import MP4, MP4FreeForm

    from musaeus.safe_save import change_beside

    def tag(tmp: Path) -> None:
        audio = MP4(tmp)
        if audio.tags is None:
            audio.add_tags()
        tags = audio.tags
        assert tags is not None
        for key, value in todo.items():
            tags[key] = [MP4FreeForm(value)]
        audio.save()

    def check(tmp: Path) -> None:
        tags = MP4(tmp).tags or {}
        for key, value in todo.items():
            raw = tags.get(key)
            if not raw or bytes(raw[0]) != value:
                raise ValueError(f"{key} does not read back on the tagged copy of {fp}")
        if audio_hash:
            from musaeus.hasher import audio_hash as hash_of

            if hash_of(tmp, strict=True) != audio_hash:
                raise ValueError(f"the tagged copy's audio is not the master's: {fp}")

    change_beside(Path(fp), tag, suffix=".tagging", check=check)


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--ids", type=Path, help="only these catalogue ids (one per line)")
    args = ap.parse_args()
    if args.execute:  # the masters lock (review of #87, findings 9 and 10)
        from musaeus.masters_lock import hold_for_process

        hold_for_process(exclusive=True, what="scripts/write_master_loudness_tags.py")

    from mutagen.mp4 import MP4

    cfg = get_config()
    db = sqlite3.connect(cfg.db_path)
    db.row_factory = sqlite3.Row
    ledger = open_for_reading(ledger_path(cfg))
    root = os.path.join(str(Path(cfg.alac_archive)), "")  # one trailing separator
    if args.execute:
        # A copy a killed run left beside a master (<name>.tagging): nothing else
        # sweeps the archive, and the exclusive lock is held (review of
        # #135-#139, finding 6).
        for stale in Path(cfg.alac_archive).rglob("*.m4a.tagging"):
            stale.unlink(missing_ok=True)
    rows = db.execute(
        "SELECT id, file_path, audio_hash, lufs FROM archive WHERE status = 'CATALOGUED' ORDER BY id"
    ).fetchall()
    if args.ids:
        keep = {int(x) for x in args.ids.read_text(encoding="utf-8").split()}
        rows = [r for r in rows if r["id"] in keep]
    run_id = "write_master_loudness_tags_" + time.strftime("%Y%m%dT%H%M%S")
    changed = right = no_loudness = not_master = refused = resumed = 0
    rewrite_bytes = 0
    for r in rows:
        fp = r["file_path"]
        if not fp.startswith(root) or not fp.lower().endswith(".m4a"):
            not_master += 1
            continue
        audio = MP4(fp)
        todo = wanted(audio.tags, r["lufs"], measurements_of(ledger, r["audio_hash"] or ""))
        if not todo:
            if (
                args.execute
                and not db.execute(
                    "SELECT 1 FROM events WHERE event_type = 'LOUDNESS_TAGS_WRITTEN' "
                    "AND file_path = ? LIMIT 1",
                    (fp,),
                ).fetchone()
            ):
                # Tags already right, no record of the write: a run killed
                # between the rename and its event. Doctor would warn on every
                # run; the resume repairs the missing record (audit L10).
                db.execute(
                    "INSERT INTO events (run_id, event_type, file_path, stage, note) "
                    "VALUES (?, 'LOUDNESS_TAGS_WRITTEN', ?, 'write_master_loudness_tags', ?)",
                    (run_id, fp, "resume: tags already right; missing write record repaired"),
                )
                db.commit()
                resumed += 1
            right += 1
            continue
        if _text(audio.tags, R128_KEY) is None and r["lufs"] is None:
            no_loudness += 1
        if args.execute:
            # One master that fails its check is reported and left as it was;
            # it stopped the whole run, at the same id on every rerun (review
            # of #140-#142, finding 13).
            why = try_write_tags(fp, todo, r["audio_hash"])
            if why:
                refused += 1
                print(f"  NOT changed: {fp}: {why}", flush=True)
                continue
            # Every write to a master leaves a record: `musaeus doctor` reads
            # a master changed with none as changed outside MUSAEUS.
            db.execute(
                "INSERT INTO events (run_id, event_type, file_path, stage, note) "
                "VALUES (?, 'LOUDNESS_TAGS_WRITTEN', ?, 'write_master_loudness_tags', ?)",
                (run_id, fp, ", ".join(sorted(map(str, todo)))[:200]),
            )
            db.commit()  # each write's record, so a killed run loses none
        rewrite_bytes += os.path.getsize(fp)
        changed += 1
        if args.limit and changed >= args.limit:
            break
        if changed % 500 == 0:
            print(f"  {changed:,} ...", flush=True)
    if args.execute:
        db.commit()
    verb = "changed" if args.execute else "would change"
    print(f"{verb} {changed:,}; already right {right:,}; no loudness known {no_loudness:,}; "
          f"not a master .m4a {not_master:,}")  # fmt: skip
    print(rewrite_note(changed, rewrite_bytes, executed=args.execute))
    if refused:
        print(f"{refused:,} master(s) NOT changed (each listed above, left as it was)")
    if resumed:
        print(f"write record repaired for {resumed:,} master(s) already right")
    return 1 if refused else 0


def try_write_tags(fp: str, todo: dict[str, bytes], audio_hash: str | None) -> str | None:
    """write_tags, with any failure returned as a reason instead of raised."""
    try:
        write_tags(fp, todo, audio_hash)
    except Exception as exc:  # noqa: BLE001 -- one master, not the run
        return f"{type(exc).__name__}: {exc}"
    return None


def rewrite_note(changed: int, rewrite_bytes: int, *, executed: bool) -> str:
    """What the safe save costs: each changed master is copied whole, tagged and
    renamed (#126), so a full run writes about the size of the archive (review
    of #126: hundreds of GB, said up front rather than found out)."""
    gb = rewrite_bytes / 1_000_000_000
    if executed:
        return f"rewrote {changed:,} master(s), about {gb:,.1f} GB written"
    return (
        f"--execute would rewrite {changed:,} master(s), about {gb:,.1f} GB: each is "
        "copied whole, tagged, checked (its tags read back, its audio decoded once) and "
        "renamed, so a kill never leaves a master half-saved"
    )


if __name__ == "__main__":
    sys.exit(main())
