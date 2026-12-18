#!/usr/bin/env python3
"""
Remove the track number from a MUSAEUS file's tags, and verify every write.

Grey, 2026-11-27: "Strip them. and have tagger stop writting them back".

The track number was put INTO the files on purpose from 2026-10-03 ("Track
numbers please return"), and the tagger did that on every pass. Measured
2026-11-27 on the whole ARCHIVE with mutagen, read-only:

    1,402 of 7,975 catalogue rows carry a track number
    1,402 of 7,975 files carry one in the tag  (median 184, max 857)
          9 files carry a disc number
      2,229 files carry a comment

Those numbers are not album positions: the median is 184 and 941 of the 1,402
are above 99. They are export IDs from the old library, which is the case for
removing them rather than renaming anything.

So the tagger had to change first, or a strip would be undone by the next
run. Both halves are in this branch: the tagger no longer proposes a track
change, and this script removes the ones already there.

What is stripped
----------------
The track number always: `trkn` on MP4, `tracknumber` on FLAC and MP3.

Two more tags only when asked: `--disc` removes the disc number (`disk`,
`discnumber`, `TPOS`) and `--comment` removes the comment (`\xa9cmt`,
`comment`, `COMM`). Both are off by default, so nothing is removed that was
not asked for.

Grey, 2026-11-28, on the disc numbers and the comments: "Remove all please,
unless musaeus needs them for something it does, I have no use for them."
Nothing in MUSAEUS reads either: grepped across the package, no stage, check
or export touches `disk` or the MP4 comment tag. Measured over the ARCHIVE,
read-only, all 7,975 files: 9 carry a disc number (7 x disc 1, 2 x disc 2,
scattered single files -- no album is a complete set) and 2,229 carry a
comment, in exactly three values: `TId` 1,240, `Dee` 988, `Car.Library` 1.
They are old process markers, not provenance.

The track TOTAL (`trkn`'s or `disk`'s second value) goes with its own tag: it
is part of the same frame, and undo records the whole value, so it comes back.

Safety
------
  - Dry run by default. `--apply` is the only way to write.
  - Every write goes through `write_beside`: a copy beside the file takes its
    place only if the copy still reads as the same audio. A kill or a full
    disk mid-write leaves the file as it was.
  - A locked archive is refused BEFORE any file is touched: `--apply` on a
    root with immutable files changes nothing, says how many there are and
    prints the command that unlocks it (the ARCHIVE is locked `+i`, on
    purpose). Per file, `write_beside` also refuses a locked master and says
    which one.
  - Symlinks and anything outside `--root` are refused -- when stripping and
    when undoing.
  - A journal is written before the first file is touched, fsynced to the
    disk before the file it describes, and never overwritten: a second batch
    cannot delete the first batch's record. `--undo` puts the numbers back.
  - `--apply` and `--undo` take the masters lock. A dry run never does.
  - An MP3 is read and written at its own ID3 version, so removing the track
    number cannot drop a frame only v2.3 defines.
  - The batch size defaults to 10 (`--max-strip`). Grey, 2026-11-28: run 10;
    if the run reports an error, fix it and run the same 10 again until a run
    is clean; then the next 10; when 10 is clean repeatedly, move to 100 until
    clean, then the rest.

Usage:
    python3 scripts/strip_track.py                      # dry run, whole ARCHIVE
    python3 scripts/strip_track.py --limit 20           # dry run, 20 files
    python3 scripts/strip_track.py --apply --limit 20
    python3 scripts/strip_track.py --apply             # 10 files; this is the batch
    python3 scripts/strip_track.py --apply --disc --comment
    python3 scripts/strip_track.py --apply --max-strip 100
    python3 scripts/strip_track.py --undo JOURNAL.jsonl
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_AUDIO_SUFFIXES = (".m4a", ".mp4", ".alac", ".flac", ".mp3")


def _absolute(path: Path) -> Path:
    """The same file, named from / rather than from the working directory.

    A journal line that says "music/song.m4a" means a different file -- or
    none -- when --undo is run from somewhere else (CodeRabbit on #340,
    2026-11-27).
    """
    return Path(os.path.abspath(path))


def _mp3_major_version(path: Path) -> int:
    """The major version in the file's ID3 header: 3 or 4.

    mutagen reads a v2.3 file as v2.4 by default, and dropping frames that
    only v2.3 defines (RVAD among them) is part of that conversion. Saving
    then commits the loss, even though the write only asked to remove the
    track number -- and the journal records the track number alone, so the
    frame could not be restored. Read and write at the file's own version
    instead (CodeRabbit on #340, 2026-11-27; measured with mutagen 1.46.0).
    """
    with open(path, "rb") as fh:
        header = fh.read(5)
    if len(header) < 5 or header[:3] != b"ID3" or header[3] not in (3, 4):
        return 4
    return header[3]


def _mp3(path: Path) -> Any:
    """The file's ID3 tag, read without converting it to another version."""
    from mutagen.id3 import ID3  # type: ignore[import-untyped]

    version = _mp3_major_version(path)
    return ID3(str(path), translate=False, v2_version=version), version


class Unreadable(Exception):
    """The file's tags could not be read at all.

    Not the same answer as "this file has no track number": a corrupt file
    would otherwise be counted as clean, and the run would report a library it
    never read (Grey's rule: say what was not checked).
    """


def _m4a(path: Path) -> Any:
    from mutagen.mp4 import MP4  # type: ignore[import-untyped]

    return MP4(str(path))


def read_field(path: Path, field: str) -> Any:
    """The whole tag for *field* -- "track", "disc" or "comment" -- or None.

    One reader for every format and every field, so the value a strip removes
    and the value undo writes back can never be read two different ways.

    Raises Unreadable when the tags cannot be read at all: "no disc number" and
    "this file is corrupt" are different answers, and a run that confuses them
    reports a library it never read.
    """
    suffix = path.suffix.lower()
    try:
        if suffix in (".m4a", ".mp4", ".alac"):
            tags = _m4a(path).tags or {}
            if field == "comment":
                # `\xa9cmt` is a LIST of strings. The first reader returned only
                # v[0]; removal deletes the whole tag, so every other value was
                # lost on undo (CodeRabbit on #342). One value still reads as a
                # bare string, so a single-value journal looks the same as before.
                return _one_or_many([str(x) for x in tags.get("\xa9cmt") or []])
            pair = tags.get("trkn" if field == "track" else "disk")
            if not pair or not pair[0]:
                return None
            first = pair[0]
            return [int(x) for x in first] if len(first) > 1 else [int(first[0])]
        if suffix == ".flac":
            from mutagen.flac import FLAC  # type: ignore[import-untyped]

            key = {"track": "tracknumber", "disc": "discnumber", "comment": "comment"}[field]
            v = FLAC(str(path)).get(key, [])
            # A Vorbis field is a list as well, with the same loss as `\xa9cmt`.
            return _one_or_many([str(x) for x in v])
        if suffix == ".mp3":
            if field == "comment":
                audio, _ = _mp3(path)
                frames = audio.getall("COMM")
                if not frames:
                    return None
                # A COMM frame's identity is (lang, desc), so two frames are two
                # comments. Recording the first frame's first text and then
                # delall("COMM") destroyed the rest and both identities
                # (CodeRabbit on #342). Always a list, even for one frame.
                return [
                    {
                        "text": [str(t) for t in getattr(f, "text", [])],
                        "lang": getattr(f, "lang", None) or "eng",
                        "desc": getattr(f, "desc", None) or "",
                        "encoding": int(getattr(f, "encoding", 3)),
                    }
                    for f in frames
                ]
            from mutagen.easyid3 import EasyID3  # type: ignore[import-untyped]

            key = {"track": "tracknumber", "disc": "discnumber"}[field]
            v = EasyID3(str(path)).get(key, [])
            return str(v[0]) if v else None
    except Exception as exc:
        raise Unreadable(f"{path.name}: {exc}") from exc
    return None


def _one_or_many(values: list[str]) -> Any:
    """A bare string for one value, the list for several -- or None for none.

    The journal of a single-value tag stays a plain string, so records written
    before 2026-11-29 and readers that expect a scalar still work.
    """
    if not values:
        return None
    return values[0] if len(values) == 1 else values


def read_track_value(path: Path) -> Any:
    """The complete track tag as the format stores it, or None.

    `read_track` answers "what number is this?" for the operator. This answers
    "what would have to be written back?", and they are not the same for MP4:
    `trkn` holds a position AND a total, [(7, 12)], and the display reader
    returned only the 7. Undo then wrote [(7, 0)] and the total was gone
    (CodeRabbit on #340, second review).

    JSON-safe: a list for MP4, a string for FLAC and MP3 (which keep the total
    in the same tag as text, "7/12").
    """
    return read_field(path, "track")


def read_track(path: Path) -> str | None:
    """The file's track number as a plain string, or None when it has none."""
    value = read_field(path, "track")
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        return str(value[0])
    return str(value).split("/")[0]


def _remove_field(tmp: Path, suffix: str, field: str) -> bool:
    """Remove one tag from the copy beside the file. False if the format cannot."""
    if suffix in (".m4a", ".mp4", ".alac"):
        audio = _m4a(tmp)
        if audio.tags is None:
            return False
        audio.tags.pop({"track": "trkn", "disc": "disk", "comment": "\xa9cmt"}[field], None)
        audio.save()
    elif suffix == ".flac":
        from mutagen.flac import FLAC  # type: ignore[import-untyped]

        audio = FLAC(str(tmp))
        audio.pop({"track": "tracknumber", "disc": "discnumber", "comment": "comment"}[field], None)
        audio.save()
    elif suffix == ".mp3":
        audio, version = _mp3(tmp)
        audio.delall({"track": "TRCK", "disc": "TPOS", "comment": "COMM"}[field])
        audio.save(v2_version=version)
    else:
        return False
    return True


def _write_field(tmp: Path, suffix: str, field: str, value: Any) -> bool:
    """Put one tag back on the copy. False if the format cannot."""
    if suffix in (".m4a", ".mp4", ".alac"):
        audio = _m4a(tmp)
        if audio.tags is None:
            return False
        if field == "comment":
            # Scalars (an older journal) and lists both restore in full.
            audio.tags["\xa9cmt"] = (
                [str(x) for x in value] if isinstance(value, list) else [str(value)]
            )
        else:
            audio.tags["trkn" if field == "track" else "disk"] = [_m4a_track_pair(value)]
        audio.save()
    elif suffix == ".flac":
        from mutagen.flac import FLAC  # type: ignore[import-untyped]

        audio = FLAC(str(tmp))
        key = {"track": "tracknumber", "disc": "discnumber", "comment": "comment"}[field]
        if field == "comment" or _is_text_list(value):
            # A Vorbis field keeps its values as a list. `_track_text()` joins a
            # list with "/", which turned ["5", "12"] into the single value
            # "5/12" -- a position and a total that never existed -- and undo
            # called that a success (CodeRabbit on #342). Scalars from an older
            # journal still write as one value, and an MP4-shaped integer pair
            # still becomes "5/12" text.
            audio[key] = [str(x) for x in value] if isinstance(value, list) else str(value)
        else:
            audio[key] = _track_text(value)
        audio.save()
    elif suffix == ".mp3":
        if field == "comment":
            from mutagen.id3 import COMM

            audio, version = _mp3(tmp)
            audio.delall("COMM")
            for spec in _comment_frames(value):
                audio.add(
                    COMM(
                        encoding=int(spec["encoding"]),
                        lang=spec["lang"],
                        desc=spec["desc"],
                        text=list(spec["text"]),
                    )
                )
            audio.save(v2_version=version)
        else:
            from mutagen.id3 import TPOS, TRCK

            audio, version = _mp3(tmp)
            frame_id = "TRCK" if field == "track" else "TPOS"
            audio.delall(frame_id)
            audio.add((TRCK if field == "track" else TPOS)(encoding=3, text=[_track_text(value)]))
            audio.save(v2_version=version)
    else:
        return False
    return True


def _comment_frames(value: Any) -> list[dict[str, Any]]:
    """A journal comment value as COMM-frame specs, for every shape it can take.

    Current records are a list of frames. An older record is one string, or a
    list of strings from the MP4/FLAC shapes; both become one frame each, with
    the identity such a record always implied.
    """
    if isinstance(value, str):
        return [_frame_spec([value])]
    if isinstance(value, list) and all(isinstance(x, str) for x in value):
        return [_frame_spec([str(x)]) for x in value]
    if isinstance(value, list):
        return [dict(x) if isinstance(x, dict) else _frame_spec([str(x)]) for x in value]
    return [_frame_spec([str(value)])]


def _frame_spec(text: list[str]) -> dict[str, Any]:
    return {"text": text, "lang": "eng", "desc": "", "encoding": 3}


def _display(value: Any) -> str:
    """The value as one readable string, for the journal and the examination.

    An MP4 track or disc is a pair of INTEGERS, [(7, 12)], and its display is
    "7/12". A FLAC or Vorbis field is a list of STRINGS, which are separate
    values -- ["5/12", "6/12"] is two of them, not a pair -- so they are shown
    side by side. Reading a string list as an integer pair is what crashed the
    examination on a FLAC with two tracknumber values (CodeRabbit on #342).
    """
    if isinstance(value, (list, tuple)):
        if value and all(isinstance(x, int) and not isinstance(x, bool) for x in value):
            position = int(value[0])
            total = int(value[1]) if len(value) > 1 and value[1] else 0
            return f"{position}/{total}" if total else str(position)
        return ", ".join(str(x) for x in value)
    return str(value)


def _track_position(value: Any) -> int | None:
    """The track position archive.track stores (the first number, no total)."""
    if isinstance(value, (list, tuple)):
        if not value:
            return None
        value = value[0]
    text = str(value).partition("/")[0].strip()
    try:
        return int(text)
    except ValueError:
        return None


def read_title(path: Path) -> str | None:
    suffix = path.suffix.lower()
    try:
        if suffix in (".m4a", ".mp4", ".alac"):
            v = (_m4a(path).tags or {}).get("\xa9nam")
            return str(v[0]) if v else None
        if suffix == ".flac":
            from mutagen.flac import FLAC  # type: ignore[import-untyped]

            v = FLAC(str(path)).get("title", [])
            return str(v[0]) if v else None
        if suffix == ".mp3":
            from mutagen.easyid3 import EasyID3  # type: ignore[import-untyped]

            v = EasyID3(str(path)).get("title", [])
            return str(v[0]) if v else None
    except Exception:
        return None
    return None


def strip_one(path: Path, *, apply: bool, fields: tuple[str, ...] = ("track",)) -> bool:
    """Remove the requested tags from *path*. True when it changed the file.

    The write goes beside the file and replaces it only if the copy still
    reads: a master is never edited in place (review of slice A, findings
    4-6). Every removed tag is read again afterwards, and the title is read
    before and after -- if it moved, something wrote more than was asked for
    and the copy is refused.
    """
    suffix = path.suffix.lower()
    values: dict[str, Any] = {}
    for field in fields:
        found = read_field(path, field)
        if found is not None and found != "":
            values[field] = found
    if not values:
        return False
    if not apply:
        return True

    from musaeus.safe_save import write_beside

    title_before = read_title(path)

    def write(tmp: Path) -> bool:
        return all(_remove_field(tmp, suffix, field) for field in values)

    if not write_beside(path, write, failed=False):
        return False

    for field in values:
        if read_field(path, field) is not None:
            raise AssertionError(f"{path.name}: the {field} tag is still there after the write")
    if read_title(path) != title_before:
        raise AssertionError(
            f"{path.name}: the title changed ({title_before!r} -> {read_title(path)!r})"
        )
    return True


def scan(root: Path, limit: int | None) -> tuple[list[Path], Counter]:
    """Every audio file under *root*, and what was skipped and why.

    os.walk with followlinks=False, not rglob: rglob descends into a symlinked
    folder, so a link inside the library was a way for a write to land outside
    the tree the operator named (CodeRabbit on #340, second review).
    """
    tally: Counter = Counter()
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        here = Path(dirpath)
        for name in sorted(dirnames):
            if (here / name).is_symlink():
                tally["symlinked folder -- not entered"] += 1
        dirnames[:] = sorted(d for d in dirnames if not (here / d).is_symlink())
        for name in sorted(filenames):
            path = here / name
            if path.is_symlink():
                tally["symlink -- refused"] += 1
                continue
            if path.suffix.lower() not in _AUDIO_SUFFIXES:
                continue
            # Before appending, not after: with the check afterwards a limit of
            # 0 still selected one file, and an apply run stripped it
            # (CodeRabbit on #340, 2026-11-27).
            if limit is not None and len(found) >= limit:
                return found, tally
            found.append(path)
    return found, tally


def _sync(fh: Any) -> None:
    """Hand the journal line to the disk, not just to the OS.

    flush() leaves it in the page cache. A power cut could then keep the
    stripped file and lose the record of what it was, which is the one thing
    --undo has (CodeRabbit on #340, 2026-11-27).
    """
    fh.flush()
    os.fsync(fh.fileno())


def journal(fh: Any, path: Path, value: Any, root: Path | None = None) -> None:
    """A track-only record. Kept so an older caller and an older journal work."""
    journal_values(fh, path, {"track": value}, root)


def journal_values(
    fh: Any,
    path: Path,
    values: dict[str, Any],
    root: Path | None = None,
    audio_hash: str | None = None,
) -> None:
    """Durable before the file is touched, so --undo can put it back.

    "values" is the whole tag for every field removed -- an MP4 track or disc
    is a position AND a total, and a scalar cannot restore the second. The
    track fields are also written at the top level ("track", "value"), because
    that is the shape every journal written before 2026-11-29 has, and undo
    still reads those. "root" is what the run was made against, so undo knows
    where its own tree ends.
    """
    record: dict[str, Any] = {
        "path": str(_absolute(path)),
        "root": str(root) if root is not None else None,
        "when": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "fields": sorted(values),
        "values": values,
    }
    if audio_hash:
        # The recording the record describes, so --undo refuses a path that
        # now holds a different song (audit L9).
        record["audio_hash"] = audio_hash
    if "track" in values:
        record["track"] = _display(values["track"])
        record["value"] = values["track"]
    fh.write(json.dumps(record) + "\n")
    _sync(fh)


def _m4a_track_pair(value: Any) -> tuple[int, int]:
    """(position, total) from a journal value, old or new."""
    if isinstance(value, (list, tuple)):
        position = int(value[0])
        total = int(value[1]) if len(value) > 1 and value[1] else 0
        return position, total
    position, _, total = str(value).partition("/")
    return int(position), int(total) if total.isdigit() else 0


def _is_text_list(value: Any) -> bool:
    """True for a list of strings -- several Vorbis values, not a number pair."""
    return isinstance(value, list) and bool(value) and all(isinstance(x, str) for x in value)


def _track_text(value: Any) -> str:
    """The value as a FLAC or MP3 track tag: "7", or "7/12" when it had a total."""
    return _display(value) if isinstance(value, (list, tuple)) else str(value)


def _path_refusal(path: Path, root: Path | None) -> str | None:
    """Why this record must not be restored, or None when it is safe.

    write_beside replaces the file the path resolves to, so a link in the last
    name OR in a folder between the recorded root and the file makes it write
    somewhere else -- another album, or another library. The root itself is
    not checked: where the library lives is the operator's choice
    (CodeRabbit on #340, second review).
    """
    if path.is_symlink():
        return "symlink -- refused"
    if root is None:
        return None  # a journal from before the root was recorded
    # Before containment: relative_to() compares text, so "/vault/../song.m4a"
    # counts as inside "/vault" while the operating system opens a file outside
    # it. Only a component that IS ".." is traversal; "album..remaster" is a
    # name (CodeRabbit on #340, third review).
    if ".." in path.parts:
        return "parent traversal -- refused"
    try:
        path.relative_to(root)
    except ValueError:
        return "outside the recorded root -- refused"
    current = path.parent
    while current != root and current != current.parent:
        if current.is_symlink():
            return "symlinked folder -- refused"
        current = current.parent
    return None


def _record_undo(
    db_path: Path | None, path: Path, values: dict[str, Any], run_id: str
) -> None:
    """Restore archive.track and log the undo as a MUSAEUS write."""
    if db_path is None:
        return
    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        if "track" in values:
            track = _track_position(values["track"])
            if track is not None:
                conn.execute(
                    "UPDATE archive SET track = ? WHERE file_path = ?", (track, str(path))
                )
        restored_track = _display(values["track"]) if "track" in values else None
        conn.execute(
            "INSERT INTO events (run_id, event_type, file_path, old_value, new_value, "
            "stage, note) VALUES (?, 'STRIP_TRACK', ?, NULL, ?, 'strip_track', ?)",
            (
                run_id,
                str(path),
                restored_track,
                "restored " + ", ".join(sorted(values)),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def undo(journal_path: Path, db_path: Path | None = None) -> Counter:
    """Put the recorded tags back and restore their catalogue rows."""
    from musaeus.safe_save import write_beside

    if db_path is None:
        try:
            from musaeus.config import MusicConfig

            db_path = MusicConfig.from_env().db_path
        except Exception:
            db_path = None
    if db_path is not None and not db_path.is_file():
        db_path = None
    run_id = "strip_track_undo_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    counts: Counter = Counter()
    for line in journal_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        path = Path(rec["path"])
        root = Path(rec["root"]) if rec.get("root") else None
        refusal = _path_refusal(path, root)
        if refusal is not None:
            counts[refusal] += 1
            continue
        if not path.is_file():
            # A direct increment: counts["missing"]["path"] was a TypeError on
            # the zero Counter value, and the first deleted file aborted the
            # whole undo (CodeRabbit on #340).
            counts["missing"] += 1
            continue
        recorded = rec.get("audio_hash")
        if isinstance(recorded, str) and recorded:
            from musaeus.hasher import HasherError, audio_hash

            try:
                current = audio_hash(path, strict=True)
            except HasherError:
                counts["cannot verify the recording -- refused"] += 1
                continue
            if current != recorded:
                counts["file replaced since the strip -- refused"] += 1
                continue
        # "values" is every tag the run removed. A journal written before
        # 2026-11-29 has "value" (the whole track tag) or "track" (a scalar),
        # and still restores.
        values = rec.get("values")
        if not isinstance(values, dict):
            values = {"track": rec.get("value", rec.get("track"))}

        suffix = path.suffix.lower()  # NOT tmp's: the copy is "<name>.tagging"

        def write(tmp: Path, values: dict[str, Any] = values, suffix: str = suffix) -> bool:
            return all(_write_field(tmp, suffix, f, v) for f, v in values.items())

        if not write_beside(path, write, failed=False):
            counts["failed"] += 1
            continue
        try:
            missing = [f for f in values if read_field(path, f) is None]
        except Unreadable:
            counts["failed"] += 1  # wrote it, and cannot prove it: say so
            continue
        if missing:
            counts["failed"] += 1  # wrote it, and it is not there: say so
        else:
            try:
                _record_undo(db_path, path, values, run_id)
            except sqlite3.Error as exc:
                counts["failed"] += 1
                print(
                    f"  {path}: restored the file, not the catalogue row: {exc}",
                    file=sys.stderr,
                )
            else:
                counts["restored"] += 1
    return counts


def _at_least_one(text: str) -> int:
    """An argparse type for a count that only makes sense as 1 or more."""
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be 1 or more, not {value}")
    return value


def _no_config(error: Exception | None, *, doing: str) -> None:
    """Say what to set, not something that cannot help.

    The old message said "Pass --root", which cannot fix a missing vault: the
    masters lock and the journal live under the vault's runs root, and --root
    only chooses which library is scanned (CodeRabbit on #340, 2026-11-27).
    """
    print(f"Could not resolve config ({error}).", file=sys.stderr)
    print(
        f"  Set MUSAEUS_VAULT_ROOT (export it, or run `musaeus setup`);\n"
        f"  {doing} needs the vault for the masters lock and the journal, and --root\n"
        f"  only chooses which library is scanned.",
        file=sys.stderr,
    )


class _masters_held:  # noqa: N801 - reads like a context manager at the call site
    """The exclusive masters lock, or a printed refusal and EXIT_BUSY.

    Undo writes masters too, so it takes the same lock as an apply run: it
    used to return before the lock was taken and could rewrite a master while
    another job held it (CodeRabbit on #340, 2026-11-27).

    The block form, rather than hold_for_process, so a run that applies and
    then undoes is not blocked by its own hold.
    """

    def __init__(self, runs_root: Path) -> None:
        self._runs_root = runs_root
        self._cm: Any = None

    def __enter__(self) -> None:
        from musaeus.masters_lock import EXIT_BUSY, MastersBusy, masters_lock

        self._cm = masters_lock(self._runs_root, exclusive=True, what="scripts/strip_track.py")
        try:
            self._cm.__enter__()
        except MastersBusy as exc:
            print(f"NOT RUN: {exc}", file=sys.stderr)
            raise SystemExit(EXIT_BUSY) from None
        return None

    def __exit__(self, *exc: Any) -> None:
        self._cm.__exit__(*exc)


def _sync_dir(path: Path) -> None:
    """Make a new journal's NAME durable, not only its contents."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return  # a platform that cannot open a directory: nothing to do
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--root", type=Path, help="library root (default: the vault's ARCHIVE)")
    ap.add_argument("--apply", action="store_true", help="write; without this nothing changes")
    ap.add_argument(
        "--limit", type=_at_least_one, help="stop after this many audio files (1 or more)"
    )
    ap.add_argument(
        "--max-strip",
        type=_at_least_one,
        default=10,
        metavar="N",
        help="stop after changing N files (a batch, 10 by default); "
        "the next run carries on where this one stopped",
    )
    ap.add_argument(
        "--disc",
        action="store_true",
        help="also remove the disc number (off by default)",
    )
    ap.add_argument(
        "--comment",
        action="store_true",
        help="also remove the comment (off by default)",
    )
    ap.add_argument("--journal", type=Path, help="where to record the numbers removed")
    ap.add_argument("--undo", type=Path, metavar="JOURNAL", help="put recorded numbers back")
    args = ap.parse_args()

    from musaeus.config import MusicConfig

    cfg = None
    cfg_error: Exception | None = None
    try:
        cfg = MusicConfig.from_env()
    except Exception as exc:  # ValueError when the vault is not configured
        cfg_error = exc

    if args.undo:
        if not args.undo.is_file():
            print(f"No such journal: {args.undo}", file=sys.stderr)
            return 2
        if cfg is None:
            _no_config(cfg_error, doing="--undo")
            return 2
        with _masters_held(cfg.runs_root):
            counts = undo(args.undo, cfg.db_path)
        for k, v in counts.most_common():
            print(f"  {v:6d}  {k}")
        # Not 0: a restore that could not be proven is not a success.
        return 1 if counts["failed"] else 0

    root_source = args.root if args.root is not None else (cfg.alac_archive if cfg else None)
    if root_source is None:
        _no_config(cfg_error, doing="reading the archive")
        return 2
    root = _absolute(root_source)
    if not root.is_dir():
        print(f"Not a directory: {root}", file=sys.stderr)
        return 2

    if args.apply and cfg is None:
        # A dry run needs nothing but --root. A write needs the lock and the
        # journal, and both live in the vault's runs root.
        _no_config(cfg_error, doing="--apply")
        return 2

    if args.apply:
        with _masters_held(cfg.runs_root):
            return _apply(root, args, cfg)

    files, tally = scan(root, args.limit)
    # The fields, not the default: a dry run that says "1,402 files" while
    # 2,229 comments are also in scope under-reports what is about to go
    # (found by running the new dry run on the real ARCHIVE, 2026-11-29).
    _examine(root, files, tally, _fields_from_args(args))
    print("\nDRY RUN -- nothing written. Add --apply to remove them.")
    return 0


def _fields_from_args(args: argparse.Namespace) -> tuple[str, ...]:
    """The tags this run was asked to remove. Track is always one of them."""
    fields = ["track"]
    if getattr(args, "disc", False):
        fields.append("disc")
    if getattr(args, "comment", False):
        fields.append("comment")
    return tuple(fields)


_LABEL = {"track": "track number", "disc": "disc number", "comment": "comment"}


def _examine(
    root: Path, files: list[Path], tally: Counter, fields: tuple[str, ...] = ("track",)
) -> tuple[list[tuple[Path, dict[str, Any]]], list[tuple[Path, str]]]:
    """Print what was found, and what could not be read at all."""
    print(f"Root: {root}")
    print(f"Audio files: {len(files):,}")
    for k, v in tally.most_common():
        print(f"  {v:6d}  {k}")

    found: list[tuple[Path, dict[str, Any]]] = []
    unreadable: list[tuple[Path, str]] = []
    per_field: Counter = Counter()
    for p in files:
        try:
            values = {f: read_field(p, f) for f in fields}
        except Unreadable as exc:
            unreadable.append((p, str(exc)))
            continue
        values = {f: v for f, v in values.items() if v is not None and v != ""}
        for f in values:
            per_field[f] += 1
        if values:
            found.append((p, values))
    print(f"Files carrying at least one of these: {len(found):,}")
    for field in fields:
        print(f"With a {_LABEL[field]}: {per_field[field]:,}")
    if unreadable:
        print(f"Unreadable: {len(unreadable):,}  (NOT examined; nothing was assumed)")
        for path, why in unreadable[:10]:
            print(f"  {path.relative_to(root)}: {why}")
        if len(unreadable) > 10:
            print(f"  ... and {len(unreadable) - 10:,} more")
    if found:
        for path, values in found[:10]:
            shown = _display(values["track"]) if "track" in values else ", ".join(sorted(values))
            print(f"  {shown:>4}  {path.relative_to(root)}")
        if len(found) > 10:
            print(f"  ... and {len(found) - 10:,} more")
    else:
        print("\nNothing to do.")
    return found, unreadable


def _apply(root: Path, args: argparse.Namespace, cfg: Any) -> int:
    """One batch: scan, then strip at most --max-strip files. Lock is held."""
    from musaeus.immutability import locked_in, unlock_hint

    # The ARCHIVE is chattr +i on purpose. Refuse the whole run before the
    # first copy is made, rather than stopping on file one of 7,975.
    locked, examples = locked_in(root)
    if locked:
        print(
            f"NOT RUN: {locked:,} file(s) under {root} are immutable "
            f"(chattr +i), so no tag writer can save over them.",
            file=sys.stderr,
        )
        for path in examples:
            print(f"  {path.relative_to(root)}", file=sys.stderr)
        print(
            f"\nUnlock the archive first, then run again:\n  {unlock_hint(root)}",
            file=sys.stderr,
        )
        return 2

    fields = _fields_from_args(args)
    files, tally = scan(root, args.limit)
    numbered, _ = _examine(root, files, tally, fields)
    if not numbered:
        return 0

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    journal_path = args.journal or (
        cfg.runs_root
        / "reports"
        / f"strip_track_{stamp}_{uuid.uuid4().hex[:6]}.jsonl"  # no two batches share a name
    )
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # "x", not "w": a journal is never overwritten. With "w" a second batch
        # sharing a --journal path deleted the first batch's recovery records,
        # and those files stayed stripped (CodeRabbit on #340, 2026-11-27).
        fh = open(journal_path, "x", encoding="utf-8")  # noqa: SIM115 -- closed below
    except FileExistsError:
        print(
            f"NOT RUN: {journal_path} already exists.\n"
            "  A journal is the only record of what was removed, so it is never\n"
            "  overwritten. Give this batch a new --journal path, or --undo that one first.",
            file=sys.stderr,
        )
        return 2
    _sync_dir(journal_path.parent)

    changed = 0
    not_removed = 0
    # Per field, not per file: `changed` counts files, and a file with a track
    # number and no comment counted as a comment removal in every field's line
    # (CodeRabbit on #342).
    removed: Counter = Counter()
    run_id = f"strip_track_{stamp}_{uuid.uuid4().hex[:6]}"
    conn: sqlite3.Connection | None = None
    if Path(cfg.db_path).is_file():
        conn = sqlite3.connect(str(cfg.db_path), timeout=30)
        conn.row_factory = sqlite3.Row

    def _identity(path: Path) -> str | None:
        if conn is not None:
            row = conn.execute(
                "SELECT audio_hash FROM archive WHERE file_path = ?", (str(path),)
            ).fetchone()
            if row and row["audio_hash"]:
                return str(row["audio_hash"])
        from musaeus.hasher import HasherError, audio_hash

        try:
            return audio_hash(path, strict=True)
        except HasherError:
            return None

    try:
        with fh:
            for path, values in numbered:
                if changed >= args.max_strip:
                    break
                try:
                    # Durable before the file is touched: every value that is about
                    # to go, not only the track number.
                    journal_values(fh, path, values, root, audio_hash=_identity(path))
                    if strip_one(path, apply=True, fields=fields):
                        changed += 1
                        for found_field in values:
                            removed[found_field] += 1
                        if conn is not None:
                            # Leave the record every other master writer leaves:
                            # archive.track no longer names a number the file lost,
                            # and doctor counts the write as MUSAEUS's own (M21).
                            old_track = _display(values["track"]) if "track" in values else None
                            if "track" in values:
                                conn.execute(
                                    "UPDATE archive SET track = NULL WHERE file_path = ?",
                                    (str(path),),
                                )
                            conn.execute(
                                "INSERT INTO events (run_id, event_type, file_path, old_value, "
                                "new_value, stage, note) "
                                "VALUES (?, 'STRIP_TRACK', ?, ?, ?, 'strip_track', ?)",
                                (
                                    run_id,
                                    str(path),
                                    old_track,
                                    None,
                                    "removed " + ", ".join(sorted(values)),
                                ),
                            )
                            conn.commit()
                        print(f"  removed {changed:>4}  {path.relative_to(root)}")
                    else:
                        not_removed += 1
                except Exception as exc:
                    print(f"\nSTOPPED on {path}: {exc}", file=sys.stderr)
                    print(f"  Journal: {journal_path}  (--undo puts them back)", file=sys.stderr)
                    return 1
    finally:
        if conn is not None:
            conn.close()

    print(f"\nTrack numbers removed: {removed['track']:,}")
    for extra in ("disc", "comment"):
        if extra in fields:
            print(f"{_LABEL[extra].capitalize()}s removed: {removed[extra]:,}")
    if not_removed:
        print(f"Not removed: {not_removed:,}  (the write was refused; the file is as it was)")
    left = len(numbered) - changed
    print(f"Still numbered after this run: {left:,}")
    if left:
        print(f"Batch limit reached ({args.max_strip}). Run again to carry on.")
    print(f"Journal: {journal_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
