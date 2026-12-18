"""MUSAEUS — build the Lossless edition from the masters.

Every master in ALAC-Archival, baked to -18 LUFS ALAC, at the same relative
path under Libraries/ALAC_Library. `musaeus edition-build lossless`.

The rules it keeps, and why each one exists:

  rows untouched   A catalogue row points at its master for good (Grey,
                   2026-09-25). The retired build_alac_library.py pointed
                   rows at the copies it made, which is how ~1,170 baked
                   copies ended up posing as masters. This module never
                   writes to musaeus.db at all.
  a separate record  What is in the edition lives in edition_ledger
                   (db_history_dir/editions.db), keyed by the master's audio
                   hash -- musaeus.db is wiped between batches.
  copies follow masters  A master that moved or was renamed moves its copy;
                   one re-tagged re-tags its copy. Only a new master, or a
                   copy that is missing, is baked.
  a copy goes only with its master  A copy is removed when its master has
                   positively left: set aside (in review, quarantined...) or
                   gone from disk and from the catalogue. NOT merely because
                   this build did not select it -- after a catalogue reset
                   that was every copy (cloud review of #49).
  trust the file, not the record  A recorded copy is moved, re-tagged or
                   removed only when the file carries the marker naming its
                   master. A record whose file is something else is stale.
  never delete a stranger  A file in the edition folder with no record is
                   reported and left alone.
  interruptible    Each copy is baked to a temporary name, verified, tagged
                   (with a marker naming its master) and only then renamed
                   into place and recorded. A copy renamed but not recorded
                   when the build stopped is recognised by its marker next
                   time and adopted rather than baked again.
  damaged masters are not baked  A master that does not decode cleanly
                   would make a copy that does, hiding the damage.

Lossy masters are baked into ALAC by default (Grey, 2026-11-11: they belong
in the library; 2026-09-27 had left them out). --lossy leave-out leaves them out.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from . import edition_bake, editions
from .config import AUDIO_EXTENSIONS, LOSSLESS_CODECS
from .db import SET_ASIDE_STATUSES
from .edition_ledger import (
    Copy,
    copies,
    forget,
    keep_measurement,
    measured_hashes,
    measurements_of,
    record,
)
from .file_lock import try_lock
from .publish import publish_without_replace
from .safe_save import change_beside

EDITION = "lossless"
TARGET_LUFS = float(edition_bake.TARGET_I)
TMP_SUFFIX = ".edition_tmp"


def _mirror(masters_root: Path, edition_root: Path, master: Path) -> Path:
    """The Lossless edition: the master's own path under the edition root."""
    return edition_root / master.relative_to(masters_root)


def _artist_album(masters_root: Path, edition_root: Path, master: Path) -> Path:
    """The AAC editions: Artist/Album/Title.m4a (no genre level)."""
    return editions.artist_album_path(master, edition_root, masters_root)


@dataclass(frozen=True)
class Kind:
    """What one edition is: its record name, loudness, layout and encode."""

    name: str
    target_i: str
    root_attr: str  # the MusicConfig attribute naming its folder
    place: Callable[[Path, Path, Path], Path]
    #: (master, temporary output, the record's kept measurements by recipe)
    bake: Callable[[Path, Path, Mapping[str, dict]], edition_bake.BakeResult]
    include_lossy: bool
    #: Put a master whose copy had to be compressed on the wanted list.
    #: Grey, 2026-09-27, for the Lossless edition only.
    list_compressed: bool = False
    #: The name people read: "Lossless", "Car", "iPhone".
    label: str = ""
    #: What its measurements' recipes start with (edition_bake).
    recipe_family: str = ""
    #: What a copy is made with (edition_bake.aac_settings), read at call
    #: time; a copy recorded with other settings is made again. None: the
    #: Lossless edition, which does not do this.
    settings: Callable[[], str] | None = None

    def root(self, config: object) -> Path:
        return Path(getattr(config, self.root_attr))


LOSSLESS_KIND = Kind(
    "lossless", edition_bake.TARGET_I, "alac_library", _mirror,
    # Looked up at call time, not bound at import: tests stand in for it.
    lambda src, tmp, known: edition_bake.bake(src, tmp, known=known),
    # Grey, 2026-11-11: the lossy masters belong in the library too, made into
    # ALAC; left out, a plain build never moved their copies after a refile.
    include_lossy=True, list_compressed=True, label="Lossless",
    recipe_family=edition_bake.LOSSLESS_RECIPE,
)  # fmt: skip


def _bake_car(
    src: Path, tmp: Path, known: Mapping[str, dict], allow_click: bool = False
) -> edition_bake.BakeResult:
    # Passed only when set: tests stand in for bake_aac without it.
    if allow_click:
        return edition_bake.bake_aac(src, tmp, noise=True, known=known, allow_click=True)
    return edition_bake.bake_aac(src, tmp, noise=True, known=known)


def _bake_iphone(
    src: Path, tmp: Path, known: Mapping[str, dict], allow_click: bool = False
) -> edition_bake.BakeResult:
    # Passed only when set: tests stand in for bake_aac without it.
    if allow_click:
        return edition_bake.bake_aac(src, tmp, noise=False, known=known, allow_click=True)
    return edition_bake.bake_aac(src, tmp, noise=False, known=known)


#: Grey, 2026-09-28: car and iPhone include the lossy masters (re-encoded
#: once); the car has the noise under every song.
CAR_KIND = Kind(
    "car", edition_bake.AAC_TARGET_I, "car_library", _artist_album,
    _bake_car,
    include_lossy=True, label="Car", recipe_family=edition_bake.AAC_RECIPE_FAMILY,
    settings=lambda: edition_bake.aac_settings(noise=True),
)  # fmt: skip
IPHONE_KIND = Kind(
    "iphone", edition_bake.AAC_TARGET_I, "iphone_library", _artist_album,
    _bake_iphone,
    include_lossy=True, label="iPhone", recipe_family=edition_bake.AAC_RECIPE_FAMILY,
    settings=lambda: edition_bake.aac_settings(noise=False),
)  # fmt: skip
KINDS = {k.name: k for k in (LOSSLESS_KIND, CAR_KIND, IPHONE_KIND)}

#: Worker-seconds of work per second of audio, scaled to 44.1 kHz -- the
#: decode check plus both loudnorm passes. Measured 2026-09-27 on 29 real
#: masters: 0.025 without the decode check, 0.077 with it on 192 kHz
#: masters (847 of the library's are). A flat per-track figure understated
#: the build by half; the estimate now follows length and sample rate.
WORK_PER_AUDIO_SECOND = 0.04
#: The car and iPhone encode, per second of audio at any rate (the rate is
#: brought down before loudnorm). Measured 2026-09-28 on 14 real masters,
#: 2 workers, Grey's i3-1315U: 0.18. Two ffmpegs at once run only 1.4x
#: faster than one on this 15 W chip, so the per-worker figure is high.
AAC_WORK_PER_AUDIO_SECOND = 0.18
#: The share of that which is the measure pass (6.3 of 11.2 s on a 44.1 kHz
#: master, 14.5 of 24.9 on a 192 kHz one, 2026-09-28): what a song whose
#: measurement is already in the record does not cost.
AAC_MEASURE_SHARE = 0.55
#: Head-room kept free on the drive beyond the estimate.
_SPACE_MARGIN = 1.05


def marker_for(master_hash: str, kind: Kind | None = None) -> str:
    """The marker naming *master_hash*'s copy in *kind* (the Lossless
    edition's form, unchanged, so its copies stay recognised)."""
    k = kind or LOSSLESS_KIND
    return f"{k.name} {k.target_i} LUFS master={master_hash}"


#: Approved edition-only artist / album-artist overrides. One TSV line per
#: decoded-audio hash: audio_hash<TAB>artist<TAB>album_artist[<TAB>note].
#: An absent file means no overrides; malformed lines are refused, never guessed.
TAG_OVERRIDES_FILENAME = "edition_tag_overrides.tsv"
_HEX64 = re.compile(r"[0-9A-Fa-f]{64}\Z")


class EditionTagError(ValueError):
    """The edition tag override table is unusable and the caller must not guess."""


@dataclass(frozen=True)
class TagOverride:
    artist: str
    album_artist: str


def load_tag_overrides(path: Path) -> dict[str, TagOverride]:
    """Read the approved edition tag table, or an empty map when it is absent.

    Schema: ``audio_hash<TAB>artist<TAB>album_artist[<TAB>note]``. Blank lines
    and lines starting with ``#`` are ignored. Every other line must have 3 or
    4 tab-separated columns, a 64-hex decoded-audio hash, and non-empty artist
    and album-artist values. Duplicate hashes (case-insensitive hex) are
    refused rather than silently overwriting an earlier ruling.
    """
    path = Path(path)
    if not path.exists():
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise EditionTagError(f"{path.name} could not be read: {exc}") from exc
    out: dict[str, TagOverride] = {}
    for lineno, raw in enumerate(text.splitlines(), 1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        parts = raw.split("\t")
        if len(parts) not in (3, 4):
            raise EditionTagError(
                f"{path.name} line {lineno}: expected "
                "'audio_hash<TAB>artist<TAB>album_artist[<TAB>note]', "
                f"got {raw!r}"
            )
        h = parts[0].strip()
        artist = parts[1].strip()
        album_artist = parts[2].strip()
        if not _HEX64.fullmatch(h):
            raise EditionTagError(
                f"{path.name} line {lineno}: audio_hash must be 64 hex characters, got {h!r}"
            )
        if not artist or not album_artist:
            raise EditionTagError(
                f"{path.name} line {lineno}: artist and album_artist must both be "
                f"non-empty (got {artist!r}, {album_artist!r})"
            )
        for value_name, value in (("artist", artist), ("album_artist", album_artist)):
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
                raise EditionTagError(
                    f"{path.name} line {lineno}: {value_name} contains a control character"
                )
        key = h.lower()
        if key in out:
            raise EditionTagError(
                f"{path.name} line {lineno}: duplicate audio_hash {h!r} (one ruling per recording)"
            )
        out[key] = TagOverride(artist=artist, album_artist=album_artist)
    return out


def tag_policy_for(override: TagOverride | None) -> str:
    """The per-copy tag fingerprint: base comment policy plus this row."""
    payload: dict[str, object] = {"version": 1, "comment": "omit"}
    if override is not None:
        payload["artist"] = override.artist
        payload["album_artist"] = override.album_artist
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _tag_policy_current(recorded: str, override: TagOverride | None) -> bool:
    """Old empty records stay current for the base policy (no mass retag)."""
    return recorded == tag_policy_for(override) or (recorded == "" and override is None)


@dataclass(frozen=True)
class Master:
    path: Path
    audio_hash: str
    codec: str
    lufs: float | None
    lufs_tp: float | None
    size_bytes: int
    mtime_ns: int | None
    decode_ok: int | None = None  # 1 checked clean, 0 checked damaged, None never checked
    seconds_44k: float = 240.0  # its length, scaled to 44.1 kHz: what a bake costs
    seconds: float = 240.0  # its length
    seconds_known: bool = True  # False: no length on record, 240 s assumed
    title: str = ""
    artist: str = ""
    album: str = ""
    tag_override: TagOverride | None = None

    @property
    def work_seconds(self) -> float:
        return self.seconds_44k * WORK_PER_AUDIO_SECOND

    @property
    def lossless(self) -> bool:
        return self.codec.lower() in LOSSLESS_CODECS

    def may_compress(self, target_lufs: float = TARGET_LUFS) -> bool | None:
        """Will linear loudnorm fall back to DYNAMIC (compression)?

        Only the peaks can force it now: the range target is at ffmpeg's
        maximum (edition_bake.TARGET_LRA), so a wide range no longer does.
        Linear mode applies one gain and is refused when that gain would
        push the true peak past -1 dBTP. None when the peak was never
        measured.
        """
        if self.lufs is None or self.lufs_tp is None:
            return None
        gain = target_lufs - self.lufs
        return self.lufs_tp + gain > float(edition_bake.TARGET_TP)


@dataclass
class Plan:
    bake: list[tuple[Master, Path]] = field(default_factory=list)
    adopt: list[tuple[Master, Path]] = field(default_factory=list)
    move: list[tuple[Master, Copy, Path]] = field(default_factory=list)
    retag: list[tuple[Master, Copy]] = field(default_factory=list)
    remove: list[Copy] = field(default_factory=list)
    forget: list[Copy] = field(default_factory=list)
    rebake: list[Copy] = field(default_factory=list)  # copies baked again, in place
    resettled: int = 0  # of those, the ones made with other settings
    click_revoked: int = 0  # copies kept for the click allow list, taken off it
    #: Masters whose old copy is removed only to be made again in this run:
    #: a --limit run removes only those it will also bake.
    remove_then_bake: set[str] = field(default_factory=set)
    up_to_date: int = 0
    kept_unselected: int = 0
    #: Those copies: their masters are on disk but not in this catalogue.
    kept: list[Copy] = field(default_factory=list)
    lossy_left_out: list[Master] = field(default_factory=list)
    over_budget: list[Master] = field(default_factory=list)
    #: The masters this build could make, budget aside: what a budget may be
    #: filled from (cloud review of #53).
    makeable: set[str] = field(default_factory=set)
    #: Audio hashes whose measurement the record already keeps for this kind.
    measured: set[str] = field(default_factory=set)
    #: Masters the second pass blocked (their place taken): not makeable, and
    #: never "over budget" either -- their copy stays where it is.
    cannot_place: dict[str, Copy | None] = field(default_factory=dict)
    same_audio: list[Master] = field(default_factory=list)
    outside_masters: list[str] = field(default_factory=list)
    blocked: list[tuple[Master, str]] = field(default_factory=list)
    #: Damaged copies in the way of a bake, made again over (review of #88,
    #: finding 4).
    damaged: set[str] = field(default_factory=set)
    #: Every file a bake may replace -- a copy baked again, a damaged copy --
    #: with its (size, mtime_ns) when planned: a file changed since is replaced
    #: only if it is this master's copy (one map for one rule, review of
    #: #129-#134, finding 14).
    replace_sig: dict[str, tuple[int, int]] = field(default_factory=dict)
    unrecorded: list[Path] = field(default_factory=list)
    kind_name: str = EDITION
    target_lufs: float = TARGET_LUFS

    @property
    def retag_bytes(self) -> int:
        """What the retags, adopts and moves will write: each copy is
        retagged as a whole copy beside it (_retag)."""
        paths = [Path(c.output_path) for _, c in self.retag]
        paths += [t for _, t in self.adopt] + [Path(c.output_path) for _, c, _ in self.move]
        total = 0
        for p in paths:
            with contextlib.suppress(OSError):
                total += p.stat().st_size
        return total

    #: A lossy master baked into ALAC is written at 32 bits and its own rate,
    #: far above its own size (2026-11-11: 6.1 GB from 0.66 GB of AAC; 55 of
    #: the 87 at 96 kHz). Bound: 32-bit stereo PCM per 44.1 kHz second --
    #: the copies measured 0.36-0.58 of it. Stereo: more channels are mixed
    #: down on arrival (none catalogued).
    LOSSY_ALAC_BYTES_PER_44K_SECOND = 44_100 * 2 * 4
    #: A lossy master with no length on record: its size at 32 kbps, a floor
    #: no catalogued AAC or MP3 goes under, bounds how long it can be.
    LOSSY_MIN_BYTES_PER_SECOND = 4_000

    def _lossless_bytes(self, m: Master) -> int:
        if m.lossless:
            return m.size_bytes
        if m.seconds_known:
            seconds_44k = m.seconds_44k
        else:  # CodeRabbit on #319: four minutes is a guess, not a bound
            seconds_44k = m.size_bytes / self.LOSSY_MIN_BYTES_PER_SECOND
        return int(seconds_44k * self.LOSSY_ALAC_BYTES_PER_44K_SECOND)

    @property
    def bake_bytes(self) -> int:
        """What the bakes will write. A lossless copy is about its master's
        size; an AAC copy is its length at the bitrate (editions'
        estimate, container overhead included) -- 256k is a fraction of
        the master, and counting the master overstated the car by ~8x."""
        if self.kind_name == EDITION:
            return sum(self._lossless_bytes(m) for m, _ in self.bake)
        # Each edition by its own format: the iPhone was sized with the car's
        # (cloud review of #53), right only while both say 256k.
        spec = editions.EDITIONS[self.kind_name]
        return sum(
            editions.estimated_bytes(
                editions.Track(str(m.path), "", "", "", "", m.seconds, m.size_bytes), spec
            )
            for m, _ in self.bake
        )

    def hours(self, workers: int) -> float:
        if self.kind_name == EDITION:
            work = sum(m.work_seconds for m, _ in self.bake)
        else:
            # A song whose measurement is kept skips the measure pass.
            work = sum(
                m.seconds
                * AAC_WORK_PER_AUDIO_SECOND
                * (1 - AAC_MEASURE_SHARE if m.audio_hash in self.measured else 1)
                for m, _ in self.bake
            )
        return work / max(1, workers) / 3600

    def compress_counts(self) -> tuple[int, int]:
        """(will be compressed, may be -- peak never measured)."""
        verdicts = [m.may_compress(self.target_lufs) for m, _ in self.bake]
        return sum(v is True for v in verdicts), sum(v is None for v in verdicts)


def _columns(conn: sqlite3.Connection) -> set[str]:
    return {r[1] for r in conn.execute("PRAGMA table_info(archive)")}


def load_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every catalogue row, whatever its status: the removal rule needs to
    know which masters were set aside, not only which are live."""
    have = _columns(conn)
    decode = "decode_ok" if "decode_ok" in have else "NULL AS decode_ok"
    return conn.execute(
        f"""
        SELECT file_path, audio_hash, codec, lufs, lufs_tp, size_bytes, status, {decode},
               duration, sample_rate, title, artist, album
          FROM archive
         ORDER BY file_path
        """
    ).fetchall()


def _mtime_ns(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def make_plan(
    conn: sqlite3.Connection,
    ledger: sqlite3.Connection,
    masters_root: Path,
    edition_root: Path,
    *,
    kind: Kind | None = None,
    include_lossy: bool | None = None,
    rebake_compressed: bool = False,
    allowed: set[str] | None = None,
    click_allowed: frozenset[str] | None = None,
    tag_overrides: Mapping[str, TagOverride] | None = None,
) -> Plan:
    """Decide what the build does. Reads only; changes nothing.

    *click_allowed*: the masters on the click allow list for this edition.
    None (a preview that did not read it): a copy kept for the list counts as
    current. A set: one whose master is no longer listed is removed and made
    again, so the click check decides afresh.

    *allowed*: the master paths a size-budgeted edition (iPhone) selected. A
    live master outside it is left out, and its copy removed -- dropped for
    space is a reason, where "not in this build" alone is not.

    *tag_overrides*: approved edition-only artist/album-artist rows, keyed by
    decoded-audio hash. A changed row changes that copy's policy fingerprint
    and schedules a retag without relying on the master's mtime.
    """
    kind = kind or LOSSLESS_KIND
    overrides = tag_overrides or {}
    if include_lossy is None:
        include_lossy = kind.include_lossy
    plan = Plan(kind_name=kind.name, target_lufs=float(kind.target_i))
    plan.measured = measured_hashes(ledger, kind.recipe_family)
    recorded = copies(ledger, kind.name)
    # Which master holds each place so far, and whose copy the record puts
    # there: two masters meeting at one place, the one already built keeps it.
    place_holder: dict[str, Master] = {}
    copy_at = {c.output_path: h for h, c in recorded.items()}
    selected: dict[str, tuple[Master, Path]] = {}
    over_budget_hashes: set[str] = set()
    live_hashes: set[str] = set()
    aside_hashes: set[str] = set()
    live_at: dict[str, str] = {}  # path -> the audio a live row says is there

    for r in load_rows(conn):
        h = r["audio_hash"] or ""
        if r["status"] == "CATALOGUED" and h:
            live_at[r["file_path"]] = h
        if r["status"] in SET_ASIDE_STATUSES:
            if h:
                aside_hashes.add(h)
            continue
        if r["status"] != "CATALOGUED":
            continue
        if h:
            live_hashes.add(h)
        path = Path(r["file_path"])
        if not path.is_relative_to(masters_root):
            plan.outside_masters.append(r["file_path"])
            continue
        mtime = _mtime_ns(path)
        codec = r["codec"] or (edition_bake.codec_of(path) if mtime is not None else "")
        m = Master(
            path=path,
            audio_hash=h,
            codec=codec,
            lufs=r["lufs"],
            lufs_tp=r["lufs_tp"],
            size_bytes=int(r["size_bytes"] or 0),
            mtime_ns=mtime,
            decode_ok=r["decode_ok"],
            seconds_44k=float(r["duration"] or 240.0) * (int(r["sample_rate"] or 44_100) / 44_100),
            seconds=float(r["duration"] or 240.0),
            seconds_known=float(r["duration"] or 0) > 0,
            title=r["title"] or "",
            artist=r["artist"] or "",
            album=r["album"] or "",
            tag_override=overrides.get(h.lower()) if h else None,
        )
        if not h:
            plan.blocked.append((m, "no audio fingerprint"))
        elif mtime is None:
            plan.blocked.append((m, "master missing"))
        elif m.decode_ok == 0:
            plan.blocked.append((m, "master fails to decode -- not baked"))
        elif not m.lossless and not include_lossy:
            plan.lossy_left_out.append(m)
        elif h in selected or h in over_budget_hashes:
            plan.same_audio.append(m)
        else:
            target = kind.place(masters_root, edition_root, path)
            holder = place_holder.get(str(target))
            if holder is not None:
                # Two masters, one place: the AAC layout drops the genre
                # folder, so the same Artist/Album/Title under two genres meet.
                # The place is the built one's, not whichever sorts first
                # (cloud review of #53: a newcomer blocked both).
                loser = holder if copy_at.get(str(target)) == h else m
                plan.blocked.append((loser, f"another master has the same place: {target}"))
                if loser is m:
                    continue
                selected.pop(holder.audio_hash, None)
                over_budget_hashes.discard(holder.audio_hash)
                plan.over_budget = [x for x in plan.over_budget if x is not holder]
                plan.makeable.discard(str(holder.path))
            place_holder[str(target)] = m
            plan.makeable.add(str(path))
            if allowed is not None and str(path) not in allowed:
                plan.over_budget.append(m)
                over_budget_hashes.add(h)
                continue
            selected[h] = (m, target)

    marker_cache: dict[str, str | None] = {}

    def marker(p: Path) -> str | None:
        key = str(p)
        if key not in marker_cache:
            marker_cache[key] = edition_bake.read_marker(p)
        return marker_cache[key]

    def ours(p: Path, h: str) -> bool:
        return p.exists() and marker(p) == marker_for(h, kind)

    # Which records can be trusted: the file they name carries their marker.
    # Read only where a decision depends on it -- a copy at its own path,
    # with its master unchanged, cannot be holding another master's audio
    # (two masters cannot share a path), and opening every copy's tags on
    # every plan is thousands of reads for nothing.
    trust_cache: dict[str, bool] = {}

    def trust(h: str) -> bool:
        if h not in trust_cache:
            trust_cache[h] = ours(Path(recorded[h].output_path), h)
        return trust_cache[h]

    # Only what the budget itself left out. A master blocked for another
    # reason (it does not decode, its place is taken) keeps its copy, as it
    # does without a budget (cloud review of #53).
    dropped_for_space = {m.audio_hash for m in plan.over_budget}
    for h, rec in recorded.items():
        if h in selected:
            continue
        # Gone means positively gone: set aside, or its file is not at its
        # path -- missing, or holding a recording the catalogue says is
        # another. Not in this build is not gone: after a catalogue reset
        # nothing is in the build (cloud review of #49).
        elsewhere = live_at.get(rec.master_path, h) != h
        gone = h not in live_hashes and (
            h in aside_hashes or elsewhere or not Path(rec.master_path).exists()
        )
        if h in dropped_for_space:
            gone = True  # dropped from a budgeted edition for space
        if gone:
            plan.remove.append(rec)
        else:
            plan.kept_unselected += 1
            plan.kept.append(rec)

    # Paths that the removals and moves below empty before any bake lands.
    # Every baked-copy swap needs this: the original is renamed into the name
    # the baked copy left, so a NEW master's target still holds the old copy.
    freed = {c.output_path for c in plan.remove if trust(c.master_hash)}
    freed |= {
        recorded[h].output_path
        for h, (_, target) in selected.items()
        if h in recorded and recorded[h].output_path != str(target) and trust(h)
    }

    def taken(path: Path) -> bool:
        return path.exists() and str(path) not in freed

    settings_now = kind.settings() if kind.settings is not None else None
    for h, (m, target) in selected.items():
        c = recorded.get(h)
        made_with = c.settings if c is not None else None
        if c is not None and made_with and made_with.endswith(CLICK_ALLOWED_MARK):
            if (
                click_allowed is not None
                and h not in click_allowed
                and Path(c.output_path).exists()
            ):
                # Taken off the allow list: this copy may click. Removed first,
                # wherever it is and whatever it was made with, then made
                # again at today's place -- refused unless the encode now
                # comes out clean, and never moved or kept meanwhile (Codex
                # review of #215: a settings change or a moved master
                # carried the clicking copy on).
                plan.remove.append(c)
                plan.bake.append((m, target))
                plan.remove_then_bake.add(h)
                plan.click_revoked += 1
                continue
            made_with = made_with[: -len(CLICK_ALLOWED_MARK)]
        elif (
            click_allowed is not None
            and h in click_allowed
            and settings_now is not None
            and c is not None
            and made_with == settings_now
        ):
            # Listed, but made before copies were marked: made once more under
            # the list, so it carries the mark and a later removal from the
            # list reaches it -- at today's place when its master moved,
            # rather than moving the unmarked copy on (round 3).
            if c.output_path == str(target) and target.exists():
                made_with = None
            elif Path(c.output_path).exists():
                plan.remove.append(c)
                plan.bake.append((m, target))
                plan.remove_then_bake.add(h)
                continue
        if (
            settings_now is not None
            and c is not None
            and made_with != settings_now
            and c.output_path == str(target)
            and target.exists()
        ):
            # Made with other settings (Grey, 2026-09-29): made again, and the
            # verified new copy replaces it (execute), as a re-bake does.
            plan.rebake.append(c)
            plan.replace_sig[str(target)] = _signature(target)
            plan.resettled += 1
            plan.bake.append((m, target))
            continue
        if (
            rebake_compressed
            and c is not None
            and c.mode == "dynamic"
            and c.output_path == str(target)
            and target.exists()
        ):
            # Baked again under today's rules; the new copy replaces this one
            # only once it is verified (execute).
            plan.rebake.append(c)
            plan.replace_sig[str(target)] = _signature(target)
            plan.bake.append((m, target))
            continue
        if (
            c is not None
            and c.output_path == str(target)
            and c.master_mtime_ns == m.mtime_ns
            and target.exists()
            and _tag_policy_current(c.tag_policy, m.tag_override)
        ):
            plan.up_to_date += 1
            continue
        if c is not None and trust(h):
            out = Path(c.output_path)
            if out != target:
                if taken(target) and not ours(target, h):
                    plan.blocked.append((m, f"its new place is taken: {target}"))
                    plan.makeable.discard(str(m.path))  # the budget must not go to it
                    plan.cannot_place[str(m.path)] = c
                else:
                    plan.move.append((m, c, target))
            else:
                plan.retag.append((m, c))
            continue
        if c is not None and Path(c.output_path).exists():
            # The file the record names is not this master's copy.
            plan.forget.append(c)
        if ours(target, h):
            plan.adopt.append((m, target))
        elif taken(target) and edition_bake.is_damaged(target):
            # A copy whose retag, adopt or move was killed mid-save: it reads
            # as no MP4 at all, so its marker cannot say whose it is, and it
            # blocked every build after (review of #88, finding 4). Made again;
            # the verified new copy replaces it in one rename.
            plan.damaged.add(str(target))
            plan.replace_sig[str(target)] = _signature(target)
            plan.bake.append((m, target))
        elif taken(target):
            plan.blocked.append((m, f"a file with no record is in the way: {target}"))
            plan.makeable.discard(str(m.path))  # the budget must not go to it
            plan.cannot_place[str(m.path)] = c
        else:
            plan.bake.append((m, target))

    known = {c.output_path for c in recorded.values()} | {str(t) for _, t in selected.values()}
    if edition_root.exists():
        for p in sorted(edition_root.rglob("*")):
            # Audio only, as the audit counts: the playlist stage may write
            # its index into the edition (CAR_Library/Playlists), and those
            # are not strays (cloud review of #53).
            if (
                p.is_file()
                and p.suffix.lower() in AUDIO_EXTENSIONS
                and not p.name.endswith(TMP_SUFFIX)
                and str(p) not in known
            ):
                plan.unrecorded.append(p)
    return plan


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def selection(
    conn: sqlite3.Connection,
    ledger: sqlite3.Connection,
    masters_root: Path,
    edition_root: Path,
    kind: Kind,
    budget_bytes: int | None = None,
    *,
    genres: set[str] | None = None,
    artists: set[str] | None = None,
) -> editions.Selection:
    """What an edition holds, filled only from masters this build can make.

    The plan without a budget says which those are, so a blocked or
    duplicate row never takes the space. Copies kept for masters not in this
    catalogue (after the between-batches wipe) stay on the device and are
    charged first. The build, `musaeus edition` and the console all come
    here, so the preview and the build cannot disagree (cloud review of #53).
    """
    whole, sel = plan_and_selection(
        conn, ledger, masters_root, edition_root, kind, budget_bytes, genres=genres, artists=artists
    )
    return sel


def plan_and_selection(
    conn: sqlite3.Connection,
    ledger: sqlite3.Connection,
    masters_root: Path,
    edition_root: Path,
    kind: Kind,
    budget_bytes: int | None = None,
    *,
    genres: set[str] | None = None,
    artists: set[str] | None = None,
    click_allowed: frozenset[str] | None = None,
    tag_overrides: Mapping[str, TagOverride] | None = None,
) -> tuple[Plan, editions.Selection]:
    """The build's plan and the selection behind it, from one plan.

    The screen shows both, so it must not plan twice: two scans can disagree
    about a copy that changed between them (2026-12-10 review).
    """
    whole = make_plan(
        conn,
        ledger,
        masters_root,
        edition_root,
        kind=kind,
        click_allowed=click_allowed,
        tag_overrides=tag_overrides,
    )
    if budget_bytes is not None:
        # What stays on the device whatever the budget: copies kept for
        # masters not in this catalogue, and the copies of masters that
        # cannot be placed (second review of #53).
        staying = [*whole.kept, *(c for c in whole.cannot_place.values() if c)]
        budget_bytes = max(0, budget_bytes - sum(_size(Path(c.output_path)) for c in staying))
    return whole, editions.select_edition(
        conn,
        editions.EDITIONS[kind.name],
        genres=genres,
        artists=artists,
        budget_bytes=budget_bytes,
        makeable=whole.makeable,
    )


def budgeted(
    conn: sqlite3.Connection,
    ledger: sqlite3.Connection,
    masters_root: Path,
    edition_root: Path,
    kind: Kind,
    budget_bytes: int,
    *,
    rebake_compressed: bool = False,
    click_allowed: frozenset[str] | None = None,
    genres: set[str] | None = None,
    tag_overrides: Mapping[str, TagOverride] | None = None,
) -> tuple[Plan, editions.Selection]:
    """The plan for a budgeted edition, and the selection that fills it.

    *genres*: fill the budget from these genres only. The copies already made
    for other genres stay in the edition folder, so picking a genre never
    costs hours of baking to get the others back (Grey, 2026-11-10).
    """
    whole, sel = plan_and_selection(
        conn,
        ledger,
        masters_root,
        edition_root,
        kind,
        budget_bytes,
        genres=genres,
        click_allowed=click_allowed,
        tag_overrides=tag_overrides,
    )
    # The masters that cannot be placed are let through the budget: blocked
    # again below, their copies kept -- not dropped "for space".
    allowed = {str(t.file_path) for t in sel.included} | set(whole.cannot_place)
    if genres is not None:
        # By audio hash, not the recorded master path: a master refiled since
        # its copy was made must keep that copy too (CodeRabbit + Fable, #315).
        built = set(copies(ledger, kind.name))
        rows = conn.execute(
            "SELECT file_path, audio_hash, genre FROM archive WHERE status = 'CATALOGUED'"
        )
        allowed |= {
            str(Path(path))
            for path, h, genre in rows
            if (h or "") in built and editions.primary_genre(genre or "") not in genres
        }
    plan = make_plan(
        conn, ledger, masters_root, edition_root,
        kind=kind, allowed=allowed, rebake_compressed=rebake_compressed,
        click_allowed=click_allowed, tag_overrides=tag_overrides,
    )  # fmt: skip
    return plan, sel


# ── Guards ─────────────────────────────────────────────────────────────────

#: musaeus subcommands that only read. Anything else -- a pipeline act,
#: organize, finalize, the console (which runs acts in-process) -- can move a
#: master under a build.
READ_ONLY_COMMANDS = frozenset(
    {"edition", "edition-build", "doctor", "version", "status", "runs", "report", "plan"}
)


def _musaeus_words(argv: list[str]) -> list[str] | None:
    """The non-flag words after the musaeus command; None if this is not musaeus."""
    for i, word in enumerate(argv):
        if word == "-m" and i + 1 < len(argv) and argv[i + 1] in ("musaeus", "musaeus.cli"):
            rest = argv[i + 2 :]
        elif Path(word).name == "musaeus" and i <= 1:
            rest = argv[i + 1 :]
        else:
            continue
        return [w for w in rest if not w.startswith("-")]
    return None


def _musaeus_subcommand(argv: list[str]) -> str | None:
    """The subcommand of a musaeus invocation, "" for none, None if not musaeus."""
    words = _musaeus_words(argv)
    if words is None:
        return None
    return words[0] if words else ""


def is_read_only(argv: list[str]) -> bool:
    """True when this invocation cannot move masters.

    `musaeus lock` and `musaeus lock status` only read, so two of them must
    not report each other as active work (CodeRabbit, #332). The SECOND word
    is read for `lock` rather than the command name alone: a future
    `lock <something-else>` may write, and adding "lock" to
    READ_ONLY_COMMANDS would exempt it in advance.
    """
    words = _musaeus_words(argv)
    if not words:
        return False
    if words[0] in READ_ONLY_COMMANDS:
        return True
    return words[0] == "lock" and (len(words) == 1 or words[1] == "status")


def busy_musaeus(procs: Iterable[tuple[int, int, str, list[str]]], me: int) -> list[int]:
    """PIDs of other MUSAEUS work that can move masters under a build.

    *procs* is (pid, parent pid, process name, argv). Matched on the process
    NAME being python or musaeus, never a bare argv search, which matches the
    shell that is asking (CLAUDE.md, pgrep -f). This process and its
    ancestors -- the console that launched the build -- are not "other".
    """
    table = {pid: (ppid, name, argv) for pid, ppid, name, argv in procs}
    mine = set()
    p = me
    while p in table and p not in mine:
        mine.add(p)
        p = table[p][0]
    found = []
    for pid, (_, name, argv) in table.items():
        if pid in mine or not (name.startswith("python") or name == "musaeus"):
            continue
        if _musaeus_words(argv) is not None and not is_read_only(argv):
            found.append(pid)
    return found


def _proc_table() -> Iterator[tuple[int, int, str, list[str]]]:
    for d in Path("/proc").glob("[0-9]*"):
        try:
            # replace: the kernel cuts a long name mid-character (CodeRabbit, #299)
            stat = (d / "stat").read_text(encoding="utf-8", errors="replace")
            argv = [a.decode("utf-8", "replace") for a in (d / "cmdline").read_bytes().split(b"\0")]
        except OSError:
            continue
        name = stat[stat.index("(") + 1 : stat.rindex(")")]
        ppid = int(stat[stat.rindex(")") + 2 :].split()[1])
        yield int(d.name), ppid, name, [a for a in argv if a]


def _default_runs_root(runs_root: Path | str | None) -> Path | None:
    if runs_root is not None:
        return Path(runs_root)
    try:
        from .config import get_config

        return Path(get_config().runs_root)
    except (ValueError, OSError, RuntimeError):
        return None


def pipeline_pids(runs_root: Path | str | None = None) -> list[int]:
    """Other MUSAEUS work running now that could move masters under a build.

    The process table catches a musaeus invocation; the exclusive holder
    records catch official maintenance scripts (whose argv is not a musaeus
    subcommand), detached children and orphaned jobs. A stale record whose pid
    is dead is filtered by holders(), and the kernel flock stays authoritative.
    """
    procs = list(_proc_table())
    found = busy_musaeus(procs, os.getpid())
    root = _default_runs_root(runs_root)
    if root is not None:
        from .masters_lock import holders

        table = {pid: ppid for pid, ppid, _, _ in procs}
        mine = set()
        p = os.getpid()
        while p in table and p not in mine:
            mine.add(p)
            p = table[p]
        for holder in holders(root):
            pid = holder["pid"]  # holders() returns a validated positive int
            if holder.get("mode") == "exclusive" and pid not in mine and pid not in found:
                found.append(pid)
    return found


def describe_work(pids: list[int], runs_root: Path | str | None = None) -> str:
    """What those PIDs are, in words: "the console (pid 12)", "musaeus run (pid 9)".

    A bare `musaeus` IS the console (cli.main: command or "console"). A direct
    maintenance script is named from its holder record, never mislabelled as
    the console just because its argv has no musaeus subcommand.
    """
    procs = list(_proc_table())
    argv_of = {pid: argv for pid, _, _, argv in procs}
    holder_what: dict[int, list[str]] = {}
    root = _default_runs_root(runs_root)
    if root is not None:
        from .masters_lock import holders

        for holder in holders(root):
            holder_what.setdefault(holder["pid"], []).append(str(holder.get("what", "?")))
    parts = []
    for pid in pids:
        sub = _musaeus_subcommand(argv_of.get(pid, []))
        if sub is not None:
            label = "the console" if sub in ("", "console") else f"musaeus {sub}"
            parts.append(f"{label} (pid {pid})")
        elif pid in holder_what:
            parts.extend(f"{what} (pid {pid})" for what in holder_what[pid])
        else:
            parts.append(f"pid {pid}")
    return ", ".join(parts)


@contextmanager
def build_lock(lock_dir: Path, name: str = EDITION) -> Iterator[None]:
    """One build of an edition at a time. file_lock: the OS frees it if we die."""
    lock_dir.mkdir(parents=True, exist_ok=True)
    fh = open(lock_dir / f"edition-build-{name}.lock", "w", encoding="utf-8")  # noqa: SIM115
    try:
        try:
            try_lock(fh, exclusive=True)
        except BlockingIOError as exc:
            raise RuntimeError("another edition build is already running") from exc
        fh.write(str(os.getpid()))
        fh.flush()
        yield
    finally:
        fh.close()


# ── Execution ──────────────────────────────────────────────────────────────


@dataclass
class Outcome:
    baked: int = 0
    adopted: int = 0
    moved: int = 0
    retagged: int = 0
    removed: int = 0
    dynamic: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    stopped: bool = False
    wanted: int = 0  # compressed masters newly put on the wanted list


def _now() -> str:
    return datetime.now(tz=timezone.utc).isoformat(timespec="seconds")


def _copy(
    m: Master,
    output: Path,
    achieved: float | None,
    mode: str,
    kind: Kind,
    settings: str | None = None,
) -> Copy:
    """The record of a copy. *settings*: what it was made with -- today's by
    default; a move or a retag keeps the copy's own."""
    if settings is None:
        settings = kind.settings() if kind.settings is not None else ""
    return Copy(
        edition=kind.name,
        master_hash=m.audio_hash,
        master_path=str(m.path),
        master_mtime_ns=m.mtime_ns,
        output_path=str(output),
        built_at=_now(),
        achieved_lufs=achieved,
        mode=mode,
        settings=settings,
        tag_policy=tag_policy_for(m.tag_override),
    )


#: A copy being retagged, beside its final name. Ends in TMP_SUFFIX, so the
#: sweep at the start of a build removes one a kill left; never mistaken for a
#: stepped-aside copy, whose names end .<12 hex><TMP_SUFFIX>.
RETAG_SUFFIX = ".tagging" + TMP_SUFFIX


def _tag_copy(master: Master, copy: Path, marker: str) -> None:
    """Copy the master's tags, passing approved overrides only when present.

    Keeping the call positional with no override preserves stand-ins used by
    tests and the marker=None path's exact contract.
    """
    override = master.tag_override
    if override is None:
        edition_bake.copy_tags(master.path, copy, marker)
    else:
        edition_bake.copy_tags(
            master.path,
            copy,
            marker,
            artist=override.artist,
            album_artist=override.album_artist,
        )


def _retag(
    ledger: sqlite3.Connection,
    m: Master,
    path: Path,
    kind: Kind,
    achieved: float | None,
    mode: str,
    settings: str | None,
) -> None:
    """Give the copy at *path* the master's tags, then record it.

    Never saved in place: a save stopped part way left a copy that still read,
    marker and all, and played broken -- car and iPhone copies keep moov before
    mdat, so a growing tag block moves the audio (reviews of #127 and
    #129-#134). The tags go on a copy beside it, whose marker is read back
    before it is flushed and renamed into place; only then the record (power
    cut: finding 7; verified: finding 15). The cost is a copy's size in writes
    per retag, which the dry run states.
    """
    marker = marker_for(m.audio_hash, kind)

    def marked(tmp: Path) -> None:
        if edition_bake.read_marker(tmp) != marker:
            raise edition_bake.BakeError(f"the retagged copy does not read back: {path}")

    change_beside(
        path,
        lambda tmp: _tag_copy(m, tmp, marker),
        suffix=RETAG_SUFFIX,
        check=marked,
    )
    record(ledger, _copy(m, path, achieved, mode, kind, settings))


def _signature(p: Path) -> tuple[int, int]:
    st = p.stat()
    return st.st_size, st.st_mtime_ns


def _prune_empty(start: Path, root: Path) -> None:
    d = start
    while d != root and d.is_relative_to(root):
        try:
            d.rmdir()
        except OSError:
            return
        d = d.parent


def _known_measurements(ledger: sqlite3.Connection, m: Master) -> dict[str, dict]:
    """The kept measurements of *m*, restored from the master when the ledger
    lacks them.

    Each master keeps its measurements in its own tag (#73), so a lost or new
    ledger need not measure everything again -- but nothing called
    restore_ledger, so a build did exactly that (review of #88, finding 12).
    """
    have = measurements_of(ledger, m.audio_hash)
    if have:
        return have
    from . import master_measurements

    try:
        if master_measurements.restore_ledger(ledger, m.audio_hash, m.path):
            return measurements_of(ledger, m.audio_hash)
    except Exception:  # noqa: BLE001, S110 -- unreadable tag: the bake measures it, as before
        pass
    return have


#: Added to a copy's recorded settings when the click check flagged it and
#: it was kept for the allow list. The copy stays current while its master is
#: listed; taken off the list, it is removed and made again (Codex review of
#: #210: a revoked copy otherwise stayed in the edition for good).
CLICK_ALLOWED_MARK = " click-allowed"


def load_click_allowed(path: Path, edition: str) -> frozenset[str]:
    """The masters whose *edition* copy is kept though the click check flags
    it: Grey listened to that copy and heard no click (2026-10-19, Muddy
    Waters' "You Need Love", Smokey Robinson's "Going To A Go Go", iPhone).

    One line each: audio hash, TAB, edition (car or iphone), then anything.
    A line counts for the edition it names only: an iPhone copy Grey heard
    says nothing about a car copy nobody did (Codex review of #210). Blank
    lines and lines starting with '#' are skipped. No file: none."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return frozenset()
    hashes = set()
    for line in text.splitlines():
        cols = [c.strip() for c in line.split("\t")]
        if len(cols) >= 2 and cols[0] and not cols[0].startswith("#") and cols[1] == edition:
            hashes.add(cols[0])
    return frozenset(hashes)


def _bake_one(
    m: Master,
    target: Path,
    kind: Kind,
    known: Mapping[str, dict],
    allow_click: bool = False,
) -> tuple[Path, edition_bake.BakeResult]:
    """Worker: decode-check, bake, verify, tag, under a temporary name. No database."""
    if m.decode_ok != 1:
        problem = edition_bake.decode_problem(m.path)
        if problem:
            raise edition_bake.BakeError(f"the master does not decode cleanly: {problem}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + TMP_SUFFIX)
    tmp.unlink(missing_ok=True)
    try:
        try:
            result = _call_bake(kind, m.path, tmp, known, allow_click)
        except edition_bake.BakeError as exc:
            # Only when the failure came on a KEPT measurement, and never
            # while the build is stopping (second review of #53).
            if not getattr(exc, "reused", False) or edition_bake.STOPPING.is_set():
                raise
            # A kept measurement is reused for ever, so a wrong one would fail
            # every build: once more on a fresh one, which the build then
            # keeps in its place (cloud review of #53).
            tmp.unlink(missing_ok=True)
            result = _call_bake(kind, m.path, tmp, {}, allow_click)
        _tag_copy(m, tmp, marker_for(m.audio_hash, kind))
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp, result


def _call_bake(
    kind: Kind, src: Path, tmp: Path, known: Mapping[str, dict], allow_click: bool
) -> edition_bake.BakeResult:
    """The edition's bake; *allow_click* is passed only when set, so a bake
    without the click check (Lossless, tests' stand-ins) is called as before."""
    if allow_click:
        return kind.bake(src, tmp, known, allow_click=True)  # type: ignore[call-arg]
    return kind.bake(src, tmp, known)


def _move_all(
    plan: Plan, ledger: sqlite3.Connection, edition_root: Path, out: Outcome, kind: Kind
) -> None:
    """Two steps, so a chain or a swap of copies finishes in one build: every
    moving copy first steps aside to a temporary name, then each goes to its
    target. Step by step in path order, a swap never finished."""
    staged: list[tuple[Master, Copy, Path, Path]] = []
    for m, c, target in plan.move:
        old = Path(c.output_path)
        aside = old.with_name(f"{old.name}.{m.audio_hash[:12]}{TMP_SUFFIX}")
        try:
            old.rename(aside)
        except OSError as exc:
            out.failed.append((str(m.path), f"could not move its copy: {exc}"))
            continue
        staged.append((m, c, target, aside))
    for m, c, target, aside in staged:
        old = Path(c.output_path)
        try:
            if target.exists():
                # Never rename over a file: it is not this copy.
                raise OSError(f"its new place is taken: {target}")
            target.parent.mkdir(parents=True, exist_ok=True)
            aside.rename(target)
            _retag(ledger, m, target, kind, c.achieved_lufs, c.mode, c.settings)
            out.moved += 1
        except Exception as exc:  # noqa: BLE001 -- one copy, not the build
            if aside.exists() and not old.exists():
                aside.rename(old)
            out.failed.append((str(m.path), f"{type(exc).__name__}: {exc}"))
        _prune_empty(old.parent, edition_root)


def recover_stepped_aside(edition_root: Path, ledger: sqlite3.Connection, kind: Kind) -> int:
    """Put back every finished copy a killed move left stepped aside, and
    clear the half-made encodes beside them. The number put back.

    Before planning, under the build lock (Codex audit 2026-10-16, F11). Run
    only inside execute, after the plan was made, a stepped-aside copy was
    planned as missing and baked again -- and then put back as well: two
    finished copies, the ledger knowing only the new one.
    """
    put_back = 0
    for stale in edition_root.rglob(f"*{TMP_SUFFIX}") if edition_root.exists() else []:
        if _put_back_stepped_aside(stale, ledger, kind):
            put_back += 1
        else:
            stale.unlink(missing_ok=True)
    return put_back


def stepped_aside(edition_root: Path, ledger: sqlite3.Connection, kind: Kind) -> int:
    """How many copies recover_stepped_aside would put back. Reads only: for
    a preview, which plans them as missing."""
    if not edition_root.exists():
        return 0
    return sum(
        1
        for stale in edition_root.rglob(f"*{TMP_SUFFIX}")
        if _put_back_stepped_aside(stale, ledger, kind, dry_run=True)
    )


def _put_back_stepped_aside(
    stale: Path, ledger: sqlite3.Connection, kind: Kind, *, dry_run: bool = False
) -> bool:
    """Put a finished copy a killed move left stepped aside back in its place.

    The move phase renames each moving copy to <name>.<hash12><TMP_SUFFIX>
    before it moves any to its target. Ctrl-C between the two left finished
    copies under that name, and they were deleted with the half-made encodes:
    hours of baking again, and a stick sync in between dropped those songs
    (review of #88, finding 11). Back only when the ledger still records that
    copy at the old place, the place is free, and the file's marker says it is
    that copy. True when put back.
    """
    stem = stale.name[: -len(TMP_SUFFIX)]
    name, dot, short = stem.rpartition(".")
    if not dot or len(short) != 12:
        return False
    old = stale.with_name(name)
    if old.exists():
        return False
    for master_hash, c in copies(ledger, kind.name).items():
        if (
            c.output_path == str(old)
            and master_hash.startswith(short)
            and edition_bake.read_marker(stale) == marker_for(master_hash, kind)
        ):
            if not dry_run:
                stale.rename(old)
            return True
    return False


def _publish_copy(
    tmp: Path,
    target: Path,
    master_hash: str,
    may_replace: Callable[[Path, str], bool],
) -> None:
    """Put a baked copy at *target*, replacing only a copy that is ours.

    A rename replaces a file that took the name after plan(); the plan's own
    check is a moment before it. link() refuses an existing name, so a file
    that appeared there is replaced only when *may_replace* says it is this
    master's own copy (or a damaged copy left untouched since plan). Anything
    else is left alone and the copy is not published.
    """
    try:
        publish_without_replace(tmp, target)
    except FileExistsError:
        if not may_replace(target, master_hash):
            raise edition_bake.BakeError(f"something appeared at {target}") from None
        os.replace(tmp, target)
        return
    tmp.unlink(missing_ok=True)


def removals(plan: Plan, limit: int | None = None) -> list[Copy]:
    """The copies this run deletes.

    A copy removed only to be made again goes only when this run bakes it:
    under --limit the rest wait for a later run (Codex review of #215). The
    console's warning counts this same list, so its words and the build's
    work cannot drift.
    """
    if limit is None:
        return list(plan.remove)
    baking = {m.audio_hash for m, _ in plan.bake[:limit]}
    return [
        c
        for c in plan.remove
        if c.master_hash not in plan.remove_then_bake or c.master_hash in baking
    ]


def execute(
    plan: Plan,
    ledger: sqlite3.Connection,
    edition_root: Path,
    *,
    workers: int = 2,
    limit: int | None = None,
    progress: Callable[[str], None] = print,
    wanted_csv: Path | None = None,
    kind: Kind | None = None,
    click_allowed: frozenset[str] = frozenset(),
) -> Outcome:
    """Carry out *plan*. Removals and moves first, so space is freed before
    it is spent; then the bakes, recorded one by one as they land.

    *wanted_csv*: each master whose copy had to be compressed goes on that
    wanted list (Grey, 2026-09-27: "also add them to TuneMyMusic.csv").

    *click_allowed*: audio hashes whose AAC copy is kept though the click
    check flags it (load_click_allowed).
    """
    kind = kind or LOSSLESS_KIND
    out = Outcome()

    # The command line has already done this before planning (Codex audit
    # 2026-10-16, F11); here for any other caller. Anything put back NOW
    # was left by a build stopped after this plan was made: the plan may bake
    # it again as missing, so it is not carried out (review of #201).
    if recover_stepped_aside(edition_root, ledger, kind) and (plan.bake or plan.move):
        raise RuntimeError(
            "copies a stopped build had left aside were put back after this plan was "
            "made; nothing else was done -- run the build again"
        )

    for c in plan.forget:
        forget(ledger, kind.name, c.master_hash)

    # A copy removed only to be made again goes only when this run makes it:
    # with --limit, the rest wait for a later run (Codex review of #215).
    for c in removals(plan, limit):
        p = Path(c.output_path)
        if p.exists():
            if edition_bake.read_marker(p) != marker_for(c.master_hash, kind):
                out.failed.append((c.output_path, "recorded, but the file there is not the copy"))
                forget(ledger, kind.name, c.master_hash)
                continue
            p.unlink()
            _prune_empty(p.parent, edition_root)
        forget(ledger, kind.name, c.master_hash)
        out.removed += 1

    _move_all(plan, ledger, edition_root, out, kind)

    for m, c in plan.retag:
        try:
            _retag(ledger, m, Path(c.output_path), kind, c.achieved_lufs, c.mode, c.settings)
            out.retagged += 1
        except Exception as exc:  # noqa: BLE001
            out.failed.append((str(m.path), f"{type(exc).__name__}: {exc}"))

    for m, target in plan.adopt:
        # Tagged again: the record takes the master's mtime of today, so a
        # retag between the stopped build and this one would never reach the
        # copy otherwise (second review of #49).
        try:
            # Its make is unknown (the marker names the master, not the
            # settings): recorded as such, so a copy from before a settings
            # change is made again (second review of #53).
            _retag(ledger, m, target, kind, None, "adopted", "")
            out.adopted += 1
        except Exception as exc:  # noqa: BLE001
            out.failed.append((str(m.path), f"{type(exc).__name__}: {exc}"))

    todo = plan.bake[:limit] if limit is not None else plan.bake
    if not todo:
        return out

    def may_replace(target: Path, h: str) -> bool:
        """A copy baked again, or a damaged copy: the verified new copy
        replaces it in one rename -- never a moment without a copy -- if it is
        this master's copy, or damaged and untouched since the plan (reviews
        of #88, finding 4, and of #127)."""
        key = str(target)
        if key not in plan.replace_sig:
            return False
        try:
            if edition_bake.read_marker(target) == marker_for(h, kind):
                return True
            unchanged = plan.replace_sig[key] == _signature(target)
            return unchanged and edition_bake.is_damaged(target)
        except FileNotFoundError:
            return True  # gone since the check: the place is free

    from .idle_throttle import IdleThrottle

    started = time.monotonic()
    pool = ThreadPoolExecutor(max_workers=max(1, workers))
    # A shutdown (SIGTERM) or a closed terminal (SIGHUP) stops the build as
    # Ctrl-C does, cleaning up after itself: they left half-made copies in
    # the edition, which the transfers copied (cloud review of #53).
    restore = _stop_on_signals()
    futures: dict[Future, tuple[Master, Path]] = {}
    try:
        with IdleThrottle() as throttle:
            edition_bake.ACTIVE_THROTTLE = throttle
            # Kept measurements are read here, in this thread: the workers
            # never touch the record.
            known = {m.audio_hash: _known_measurements(ledger, m) for m, _ in todo}
            for m, target in todo:
                # The flag only when set: tests stand in for _bake_one without it.
                allowed = m.audio_hash in click_allowed and kind.settings is not None
                fut = pool.submit(
                    _bake_one, m, target, kind, known[m.audio_hash], *([True] if allowed else []),
                )  # fmt: skip
                futures[fut] = (m, target)
            done = 0
            for fut in as_completed(futures):
                m, target = futures[fut]
                done += 1
                tmp: Path | None = None
                try:
                    tmp, result = fut.result()
                    _publish_copy(tmp, target, m.audio_hash, may_replace)
                    settings = None
                    # Made under the allow list, flagged or not: marked, so
                    # taking it off the list makes it again (Codex review of
                    # #215, round 2 -- an unmarked listed copy was never
                    # re-checked).
                    if m.audio_hash in click_allowed and kind.settings is not None:
                        settings = kind.settings() + CLICK_ALLOWED_MARK
                    try:
                        record(
                            ledger,
                            _copy(m, target, result.achieved_lufs, result.mode, kind, settings),
                        )
                        if (
                            result.recipe
                            and result.measured is not None
                            and known[m.audio_hash].get(result.recipe) != result.measured
                        ):
                            keep_measurement(ledger, m.audio_hash, result.recipe, result.measured)
                    except sqlite3.Error:
                        # The copy is in the edition but the ledger cannot say so
                        # (audit L2). Forget any older row for this master, so the
                        # next plan adopts the copy instead of calling it up to
                        # date.
                        try:
                            forget(ledger, kind.name, m.audio_hash)
                        except sqlite3.Error:
                            # The ledger is unwritable for this too: take the copy
                            # back out, so the next plan bakes it again, as the
                            # CLI promises. One copy's rework, no stale trust.
                            target.unlink(missing_ok=True)
                        raise
                except Exception as exc:  # noqa: BLE001 -- one track, not the build
                    if tmp is not None:
                        tmp.unlink(missing_ok=True)  # never left in the edition
                    reason = (
                        str(exc)
                        if isinstance(exc, edition_bake.BakeError)
                        else (f"{type(exc).__name__}: {exc}")
                    )
                    out.failed.append((str(m.path), reason))
                    continue
                out.baked += 1
                if result.mode == "dynamic":
                    out.dynamic.append(str(target))
                    if kind.list_compressed and wanted_csv is not None and _want(m, wanted_csv):
                        out.wanted += 1
                if done % 25 == 0 or done == len(todo):
                    rate = (time.monotonic() - started) / done
                    left = (len(todo) - done) * rate
                    progress(f"  {done:,}/{len(todo):,} baked  (~{left / 60:.0f} min left)")
    except KeyboardInterrupt:
        out.stopped = True
    finally:
        restore()
        if out.stopped:
            # The queue first, then the running encodes: killed first, a
            # worker could start the next song in between (second review).
            pool.shutdown(wait=False, cancel_futures=True)
            edition_bake.stop_children()
        # Always: queued bakes must not run on after the lock and the
        # throttle are released (cloud review of #49).
        pool.shutdown(wait=True, cancel_futures=True)
        edition_bake.STOPPING.clear()
        edition_bake.ACTIVE_THROTTLE = None
        if out.stopped:
            for stale in edition_root.rglob(f"*{TMP_SUFFIX}"):
                stale.unlink(missing_ok=True)
    return out


def _stop_on_signals() -> Callable[[], None]:
    """Turn SIGTERM and SIGHUP into KeyboardInterrupt; return the undo.

    Only the main thread may set handlers; elsewhere this does nothing.
    """
    if threading.current_thread() is not threading.main_thread():
        return lambda: None

    def stop(signum, frame):
        raise KeyboardInterrupt

    # Windows has no SIGHUP: only the signals this OS has.
    stops = [getattr(signal, n) for n in ("SIGTERM", "SIGHUP") if hasattr(signal, n)]
    old = {s: signal.signal(s, stop) for s in stops}

    def restore() -> None:
        for s, handler in old.items():
            signal.signal(s, handler)

    return restore


def _want(m: Master, wanted_csv: Path) -> bool:
    from .stages.canonicalize import want_track

    row = {"title": m.title, "artist": m.artist, "album": m.album, "file_path": str(m.path)}
    return want_track(wanted_csv, row, "compressed to reach -18 LUFS in the Lossless edition")


def free_bytes(path: Path) -> int:
    probe = path
    while not probe.exists():
        probe = probe.parent
    return shutil.disk_usage(probe).free


def space_needed(plan: Plan) -> int:
    return int(plan.bake_bytes * _SPACE_MARGIN)


#: Copies missing from an edition's folder that mean "moved", not "lost a few":
#: more than this many AND more than this share of what the ledger records.
#: 2026-10-10: the three editions were moved out of the vault by hand, and the
#: next car build planned 8,822 bakes, about 24 h, to make them all again.
MOVED_FLOOR = 50
MOVED_SHARE = 0.10


def missing_copies(ledger: sqlite3.Connection, kind: Kind) -> tuple[int, int]:
    """(copies the ledger records that are not on disk, copies it records).

    A copy a stopped move left stepped aside (<name>.<hash12><TMP_SUFFIX>) is
    not missing: the build puts it back (#107), and counting it made an
    interrupted mass refile look like a moved folder (review of #152)."""
    recorded = copies(ledger, kind.name)
    missing = 0
    for h, c in recorded.items():
        out = Path(c.output_path)
        if out.exists() or out.with_name(f"{out.name}.{h[:12]}{TMP_SUFFIX}").exists():
            continue
        missing += 1
    return missing, len(recorded)


def looks_moved(missing: int, recorded: int) -> bool:
    return missing > MOVED_FLOOR and missing > recorded * MOVED_SHARE


def limited(plan: Plan, limit: int | None) -> Plan:
    """The plan with only the first *limit* bakes, for the space check."""
    if limit is None:
        return plan
    return replace(plan, bake=plan.bake[:limit])


@dataclass(frozen=True)
class Preflight:
    """What the build checks before it changes anything.

    Built by :func:`preflight` from one plan; the screen and the build read
    the same fields, so they cannot disagree about the space a build needs,
    a moved folder, or what a limit deletes (2026-12-10 review).
    """

    plan: Plan
    free: int
    aside: int
    missing: int
    recorded: int
    limit: int | None = None
    rebuild_missing: bool = False

    @property
    def moved(self) -> bool:
        return looks_moved(self.missing, self.recorded) and not self.rebuild_missing

    @property
    def needed(self) -> int:
        return space_needed(limited(self.plan, self.limit))

    @property
    def fits(self) -> bool:
        return self.needed <= self.free

    @property
    def deletes(self) -> list[Copy]:
        return removals(self.plan, self.limit)

    def with_limit(self, limit: int | None) -> Preflight:
        return replace(self, limit=limit)

    def with_rebuild_missing(self, rebuild_missing: bool = True) -> Preflight:
        """The same checks, with a moved folder allowed on purpose."""
        return replace(self, rebuild_missing=rebuild_missing)


def preflight(
    plan: Plan,
    ledger: sqlite3.Connection,
    edition_root: Path,
    kind: Kind,
    *,
    limit: int | None = None,
    rebuild_missing: bool = False,
) -> Preflight:
    """The build's own checks, from one plan.

    The command line and the console both come here, so what the screen
    shows and what the build does use the same free space, moved-folder and
    limit rules (2026-12-10 review).
    """
    missing, recorded = missing_copies(ledger, kind)
    return Preflight(
        plan=plan,
        free=free_bytes(edition_root),
        aside=stepped_aside(edition_root, ledger, kind),
        missing=missing,
        recorded=recorded,
        limit=limit,
        rebuild_missing=rebuild_missing,
    )


def plan_lines(plan: Plan, *, workers: int, free: int | None = None) -> list[str]:
    """The plan in plain words, for the dry run and the console."""
    gb = plan.bake_bytes / 1_000_000_000
    hours = plan.hours(workers)
    lines = [
        f"  To bake       : {len(plan.bake):,} track(s), about {gb:.1f} GB, "
        f"about {hours:.0f} h with {workers} worker(s), more while the machine is in use",
        f"  Already there : {plan.up_to_date:,}",
    ]
    for label, n in (
        ("Adopt", len(plan.adopt)),
        ("Move/rename", len(plan.move)),
        ("Re-tag only", len(plan.retag)),
        ("Remake damaged", len(plan.damaged)),
        ("Remove", len(plan.remove)),
        ("Stale records", len(plan.forget)),
    ):
        if n:
            lines.append(f"  {label:<14}: {n:,}")
    if plan.retag or plan.adopt or plan.move:
        lines.append(
            f"  Retag writes  : about {plan.retag_bytes / 1_000_000_000:,.1f} GB "
            "(each copy retagged as a whole copy beside it, then renamed)"
        )
    will, may = plan.compress_counts()
    if plan.kind_name != EDITION and plan.bake:
        why = (
            "welcome in the car (Grey, 2026-09-28)"
            if plan.kind_name == "car"
            else "ffmpeg's normal range rule, as for the car"
        )
        lines.append(
            f"  Compressed    : at least {will:,} (their peaks); wide-range tracks too -- {why}"
        )
    elif will or may:
        lines.append(
            f"  Compressed    : {will:,} will be, {may:,} may be -- lifting them to "
            f"{plan.target_lufs:.1f} LUFS would push their peaks too high"
        )
    if plan.over_budget:
        lines.append(f"  Over budget   : {len(plan.over_budget):,} track(s) left out for space")
    if plan.resettled:
        lines.append(f"  Re-make       : {plan.resettled:,} copy(ies) made with other settings")
    if plan.click_revoked:
        lines.append(f"  Off click list: {plan.click_revoked:,} copy(ies) removed and made again")
    if len(plan.rebake) > plan.resettled:
        lines.append(
            f"  Re-bake       : {len(plan.rebake) - plan.resettled:,} compressed copy(ies), "
            "with the range rule"
        )
    if plan.lossy_left_out:
        lines.append(
            f"  Lossy masters : {len(plan.lossy_left_out):,} left out "
            f"(--lossy alac, the default, bakes them into ALAC)"
        )
    if plan.same_audio:
        lines.append(f"  Same audio    : {len(plan.same_audio):,} second copy(ies), baked once")
    if plan.kept_unselected:
        lines.append(
            f"  Kept          : {plan.kept_unselected:,} copy(ies) whose master is not in "
            f"this build but has not left the library"
        )
    if plan.blocked:
        lines.append(f"  Not possible  : {len(plan.blocked):,} -- listed in the log")
    if plan.unrecorded:
        lines.append(
            f"  Unknown files : {len(plan.unrecorded):,} in the edition folder with no "
            f"record -- left alone, listed in the log"
        )
    if plan.outside_masters:
        lines.append(
            f"  Not in masters: {len(plan.outside_masters):,} catalogued row(s) outside "
            f"ALAC-Archival -- skipped"
        )
    if free is not None:
        lines.append(f"  Free space    : {free / 1_000_000_000:,.0f} GB")
    return lines
