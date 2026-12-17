#!/usr/bin/env python3
"""
ORPHEUS — Build AAC Library
Console: [18] Build AAC Car / [19] Build AAC Port
Purpose: Parallel two-pass LUFS normalization and AAC encode for car or portable profiles from the ALAC archive.
Usage:   python3 build_aac_library.py --profile car|port [--apply] [--workers N]
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import os as _os
import shutil as _shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from lib.orpheus_naming import (
    AUDIO_EXTENSIONS,
    build_track_filename,
    clean_album_for_path,
    clean_metadata_from_tags,
    ffmpeg_metadata_args,
    log_metadata_cleaning_event,
    log_naming_event,
    resolve_album_artist_for_path,
)
from lib.orpheus_paths import (
    AAC_CAR_EXPORT,
    AAC_PORT_EXPORT,
    ALAC_BATCH_001,
    INBOX_CURRENT,
    LUFS_AAC_CAR_NORMALIZED,
    LUFS_AAC_PORTABLE_NORMALIZED,
    LUFS_ARCHIVE_NORMALIZED,
    MUSIC_VAULT_ALAC,
    RUNS_ROOT,
)
from orpheus_noise_generator import _decodes_cleanly
from source_quality_policy import should_make_aac

INPUT_DIR = ALAC_BATCH_001
FALLBACK_SOURCE = INBOX_CURRENT

# Primary ALAC source (already populated by [17] Build ALAC)
_ALAC_VAULT = MUSIC_VAULT_ALAC

# Forge normalized output locations (preferred source when present)
_FORGE_ARCHIVE = LUFS_ARCHIVE_NORMALIZED
_FORGE_CAR = LUFS_AAC_CAR_NORMALIZED
_FORGE_PORTABLE = LUFS_AAC_PORTABLE_NORMALIZED

# Profile → preferred Forge source (falls back to INPUT_DIR if not present / empty)
_FORGE_SOURCES: dict[str, Path] = {
    "car": _FORGE_CAR,
    "portable": _FORGE_PORTABLE,
}


def resolve_input_dir(profile_name: str) -> Path:
    """
    Returns the best available input directory for a given profile.

    Priority:
      1. Forge-normalized output for this profile  (RUNS/LUFS_NORMALIZED/…)
      2. ALAC Vault — Music.Vault/ALAC/             (populated by [17] Build ALAC)
      3. Original ALAC batch folder                 (EXPORTS/ALAC_LIBRARY/BATCH_001)
      4. Conversion inbox fallback                  (CONVERSION_INBOX/CURRENT)

    Prints which source was selected so the operator always knows.

    Priority 0 (added 2026-08-16, for the standalone MUSAEUS Car-Library
    wrapper): if ORPHEUS_AAC_INPUT_DIR is set, use it unconditionally,
    ahead of the whole ORPHEUS-internal fallback chain below -- this
    script otherwise has no CLI arg for the input source at all, which
    is wrong for a caller that isn't ORPHEUS itself.
    """
    env_override = os.environ.get("ORPHEUS_AAC_INPUT_DIR")
    if env_override:
        override_path = Path(env_override)
        audio_count = sum(1 for _ in override_path.rglob("*.m4a")) if override_path.exists() else 0
        print(f"[Override] Using ORPHEUS_AAC_INPUT_DIR ({audio_count} files): {override_path}")
        return override_path

    # Priority 1: Forge-normalized output for this profile
    forge_src = _FORGE_SOURCES.get(profile_name)
    if forge_src and forge_src.exists():
        audio_count = sum(1 for _ in forge_src.rglob("*.m4a"))
        if audio_count > 0:
            print(f"[Forge] Using LUFS-normalized source ({audio_count} files): {forge_src}")
            return forge_src

    # Priority 2: ALAC Vault (primary, already populated)
    if _ALAC_VAULT.exists():
        audio_count = sum(1 for _ in _ALAC_VAULT.rglob("*.m4a"))
        if audio_count > 0:
            print(f"[Vault] Using ALAC vault ({audio_count} files): {_ALAC_VAULT}")
            return _ALAC_VAULT

    # Priority 3: Original ALAC batch folder
    if INPUT_DIR.exists():
        audio_count = sum(1 for _ in INPUT_DIR.rglob("*.m4a"))
        if audio_count > 0:
            print(f"[Source] Using ALAC batch folder ({audio_count} files): {INPUT_DIR}")
            return INPUT_DIR

    # Priority 4: Conversion inbox fallback (rebuild from scratch)
    if FALLBACK_SOURCE.exists():
        audio_count = sum(1 for _ in FALLBACK_SOURCE.rglob("*"))
        if audio_count > 0:
            print(f"[Fallback] Using conversion inbox ({audio_count} files): {FALLBACK_SOURCE}")
            return FALLBACK_SOURCE

    print(f"[Cache] Using original ALAC source: {INPUT_DIR}")
    return INPUT_DIR


FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"


def _workers_default() -> int:
    """How many tracks to encode at once.

    Was a flat 4. Measured on the 2026-09-15 car build of 11,554 tracks: with
    4 workers the machine sat at 58-60% user CPU with 35-39% IDLE and ZERO
    I/O wait on an 8-core box -- so the limit was this constant, not the
    hardware and not the disk. At 283 tracks/hour that build was heading for
    ~41 hours.

    Each track costs two full decodes (loudnorm measure, then encode) plus a
    masking pass, so the work is CPU-bound and parallelises cleanly.

    Leaves a core free: the idle throttle already yields to Grey when he is
    at the keyboard, but a build that saturates every core still makes the
    machine unpleasant in the seconds before the throttle notices.
    """
    env = os.environ.get("MUSAEUS_AAC_WORKERS", "").strip()
    if env.isdigit() and int(env) > 0:
        return int(env)
    return max(1, (os.cpu_count() or 4) - 1)


MAX_WORKERS = _workers_default()
OVERWRITE = True


def _env_flag(name: str) -> bool:
    """Read a boolean environment variable by its VALUE, not its presence.

    M-06, 2026-09-08. This was `bool(os.environ.get(name))`, which tests
    whether the variable is set at all. `bool("0")` is True, so anyone
    setting MUSAEUS_FORCE_REENCODE=0 -- or `false`, or `no` -- to turn the
    override OFF turned it ON, and re-encoded all 10,545 files instead of
    none. The one spelling that disabled it was unsetting it entirely, which
    is the one an operator reaches for last.

    Worth grepping both repos for the pattern rather than fixing only here.
    """
    raw = os.environ.get(name)
    if raw is None:
        return False
    return raw.strip().lower() not in ("", "0", "false", "no", "off")


FORCE_REENCODE = _env_flag("MUSAEUS_FORCE_REENCODE")

# ffprobe blocks indefinitely on a truncated container -- precisely this
# script's input. _probe has carried a timeout since it was written; the
# later helpers did not (M-08). Four hung probes exhaust MAX_WORKERS and the
# build stalls with no output at all.
_PROBE_TIMEOUT_SEC = 30

DEFAULT_LUFS = -16.0

# Two-pass loudnorm targets not covered by the per-profile target_lufs value
# below. Matches ORPHEUS's own normalize_selected_lufs.py defaults -- no
# MUSAEUS-specific reason to diverge, and keeping them the same avoids a
# second, unexplained set of loudness constants in the codebase.
TARGET_TP = "-1.0"
TARGET_LRA = "11.0"

# Tolerance for post-bake duration comparison (seconds), same rationale and
# same value as canonicalize.py's _DURATION_TOLERANCE_SEC: container/codec
# differences (and AAC encoder priming samples) can shift reported duration
# slightly even when the audio content is correct.
_DURATION_TOLERANCE_SEC = 2.0


def _duration_tolerance(recorded_sec: float | None) -> float:
    """How far a duration of this length may drift before it means something.

    A MIRROR of `musaeus/duration.py`'s `tolerance_for()`, kept in step by a
    test rather than by an import: this file is vendored ORPHEUS code and
    runs standalone, importing `lib.orpheus_naming` and friends, not
    `musaeus`. Adding a musaeus import here would break the standalone
    property the vendoring exists to preserve.

    The floor is a floor, not the whole answer -- a flat 2 s is right for a
    short track and far too strict for a long one, where container rounding
    and encoder padding scale with length. 2% of a five-minute track is 6 s.

    M-03, 2026-09-08. Before this there were THREE rules in two functions:

        _verify_bake            flat 2.0, no scaling
        _output_matches_source  inline max(1.0, src * 0.02)
        musaeus.duration        max(2.0, recorded * 0.02)

    and a comment claiming the second asked "the same thing _verify_bake
    asks of a fresh encode". It did not. A 30 s track drifting 1.4 s on AAC
    priming was ACCEPTED at write time by the flat 2.0 and REJECTED on the
    next run by the 1.0 floor -- so it was deleted and re-encoded, every
    run, for ever, reporting success each time.

    The 1.0 floor appears in no ruling. The 2026-09-02 ruling settled
    1.5-vs-2.0 at 2.0, and CLAUDE.md already lists this constant as a
    recurring duplication ("5 copies, 1.5 four times, 2.0 once, same stated
    rationale"). This is the sixth copy, named so it can be pinned.
    """
    if not recorded_sec or recorded_sec <= 0:
        return _DURATION_TOLERANCE_SEC
    return max(_DURATION_TOLERANCE_SEC, recorded_sec * 0.02)


PROFILES = {
    "car": {
        "folder": "AAC_CAR",
        "audio_bitrate": "256k",
        "target_lufs": -14.0,
        "output_root": AAC_CAR_EXPORT,
    },
    "portable": {
        "folder": "AAC_PORTABLE",
        "audio_bitrate": "192k",
        "target_lufs": DEFAULT_LUFS,
        "output_root": AAC_PORT_EXPORT,
    },
    "port": {  # alias for portable
        "folder": "AAC_PORTABLE",
        "audio_bitrate": "192k",
        "target_lufs": DEFAULT_LUFS,
        "output_root": AAC_PORT_EXPORT,
    },
}


def normalize_tag_dict(tags: dict[str, str]) -> dict[str, str]:
    return {str(k).lower(): str(v) for k, v in tags.items()}


def first_nonempty(*values: str | None) -> str | None:
    for value in values:
        if value is not None:
            value = str(value).strip()
            if value:
                return value
    return None


def ffprobe_metadata(file_path: Path) -> tuple[dict[str, str], bool]:
    cmd = [
        FFPROBE,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(file_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(result.stdout)

    format_tags = normalize_tag_dict(data.get("format", {}).get("tags", {}) or {})
    streams = data.get("streams", []) or []

    stream_tags: dict[str, str] = {}
    has_attached_picture = False

    for stream in streams:
        codec_type = stream.get("codec_type")
        disposition = stream.get("disposition", {}) or {}
        tags = normalize_tag_dict(stream.get("tags", {}) or {})

        if codec_type == "audio":
            stream_tags.update(tags)

        if codec_type == "video" and disposition.get("attached_pic") == 1:
            has_attached_picture = True

    merged = {}
    merged.update(stream_tags)
    merged.update(format_tags)

    return merged, has_attached_picture


def derive_output_path(
    file_path: Path, tags: dict[str, str], output_root: Path, profile_folder: str
) -> tuple[Path, dict[str, str]]:
    clean_tags = clean_metadata_from_tags(tags, fallback_title=file_path.stem)

    artist_resolution = resolve_album_artist_for_path(
        clean_tags.get("album_artist", ""),
        clean_tags.get("artist", ""),
    )

    artist_safe = artist_resolution.path_artist
    album_safe = clean_album_for_path(clean_tags.get("album", "Unknown Album"))

    output_dir = output_root / "BATCH_001" / artist_safe / album_safe
    output_file = output_dir / build_track_filename(
        artist_resolution.canonical_artist,
        clean_tags.get("title", file_path.stem),
        ".m4a",
    )

    log_metadata_cleaning_event(
        source_script="build_aac_library.py",
        source_path=file_path,
        raw_tags=tags,
        clean_tags=clean_tags,
        details={"profile_folder": profile_folder},
    )

    log_naming_event(
        source_script="build_aac_library.py",
        source_path=file_path,
        destination_path=output_file,
        raw_artist=clean_tags.get("album_artist", ""),
        album=clean_tags.get("album", ""),
        title=clean_tags.get("title", ""),
        filename=output_file.name,
        method=artist_resolution.method,
        details={
            "profile_folder": profile_folder,
            "matched": artist_resolution.matched,
            "confidence": artist_resolution.confidence,
            "policy": "Album Artist / Album / Album Artist - Title.m4a",
        },
    )

    return output_file, clean_tags


# ── Two-pass loudnorm (measure + bake) ───────────────────────────────────────
#
# Ported from ORPHEUS's own normalize_selected_lufs.py (confirmed working
# two-pass EBU R128 implementation) rather than reimplemented from scratch.
# This closes the gap flagged in MUSAEUS_OPEN_ITEMS.md: PROFILES[...]["target_lufs"]
# was defined but never actually consumed anywhere in this file -- the AAC
# encode ran with no loudness normalization at all despite this module's own
# docstring claiming "two-pass LUFS normalization and AAC encode" as its
# purpose.


def ffmpeg_measure_loudnorm(path: Path, target_i: str, target_tp: str, target_lra: str) -> dict:
    """Pass 1: analysis-only loudnorm run, returns ffmpeg's measured_* JSON block."""
    filter_str = f"loudnorm=I={target_i}:TP={target_tp}:LRA={target_lra}:print_format=json"
    cmd = [
        FFMPEG,
        "-hide_banner",
        "-nostats",
        "-i",
        str(path),
        "-af",
        filter_str,
        "-f",
        "null",
        "-",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    stderr = result.stderr or ""

    start = stderr.rfind("{")
    end = stderr.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise RuntimeError(f"Could not parse loudnorm measurement for: {path}")

    return json.loads(stderr[start : end + 1])


def build_second_pass_filter(measured: dict, target_i: str, target_tp: str, target_lra: str) -> str:
    """Pass 2 filter string: applies the actual normalization using pass-1's measured_* values."""
    return (
        f"loudnorm="
        f"I={target_i}:TP={target_tp}:LRA={target_lra}:"
        f"measured_I={measured['input_i']}:"
        f"measured_LRA={measured['input_lra']}:"
        f"measured_TP={measured['input_tp']}:"
        f"measured_thresh={measured['input_thresh']}:"
        f"offset={measured['target_offset']}:"
        f"linear=true:print_format=summary"
    )


def _verify_bake(source: Path, output: Path) -> None:
    """
    Post-bake check, same discipline as canonicalize.py's _verify_conversion:
    output must have an audio stream, and duration must match the source
    within tolerance. Raises RuntimeError on any mismatch -- caller must not
    trust the output.
    """

    def _probe(p: Path) -> dict:
        cmd = [
            FFPROBE,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(p),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            raise RuntimeError(f"ffprobe failed on {p} ({proc.returncode}): {proc.stderr[:200]}")
        return json.loads(proc.stdout)

    src_probe = _probe(source)
    out_probe = _probe(output)

    out_audio = [s for s in out_probe.get("streams", []) if s.get("codec_type") == "audio"]
    if not out_audio:
        raise RuntimeError("verification failed: baked output has no audio stream")

    def _duration(probe: dict) -> float | None:
        d = probe.get("format", {}).get("duration")
        try:
            return float(d) if d else None
        except (TypeError, ValueError):
            return None

    src_dur = _duration(src_probe)
    out_dur = _duration(out_probe)
    if (
        src_dur is not None
        and out_dur is not None
        and abs(src_dur - out_dur) > _duration_tolerance(src_dur)
    ):
        raise RuntimeError(
            f"verification failed: duration mismatch (source={src_dur:.2f}s, output={out_dur:.2f}s)"
        )


def _quarantine_failed_tmp(tmp_output: Path | None) -> None:
    """
    Leave a failed bake attempt visible instead of silently deleting it --
    same rationale as canonicalize.py's _quarantine_failed_staging: a
    FAILED_VERIFY file left in the output tree is itself a signal something
    needs manual review, and never being silently retried or dropped means
    no partial/unverified bake can ever be mistaken for a good one.
    """
    if tmp_output is None or not tmp_output.exists():
        return
    failed_path = tmp_output.with_name(tmp_output.name + ".FAILED_VERIFY")
    with contextlib.suppress(OSError):
        tmp_output.rename(failed_path)


def car_sample_rate(source_rate: int | None) -> int | None:
    """Target sample rate for a car head unit, or None to leave it alone.

    Nothing pinned the rate, so ffmpeg's AAC encoder simply capped at its own
    maximum: a 192 kHz master came out as 96 kHz AAC. 44.1 and 48 kHz AAC-LC
    are supported essentially everywhere; above 48 kHz support is patchy and
    a head unit that cannot decode it fails on the whole file, not gracefully.
    Measured on the live library 2026-08-31: 4,862 of 10,545 catalogued files
    (46%) are above 48 kHz -- 4,223 of them at 192 kHz.

    Capped, not forced. Forcing 48 would resample the 5,439 files already at
    44.1 kHz (52% of the library) at a non-integer ratio, which adds no
    information, grows the file, and risks artefacts for nothing.

    Each rate stays inside its own clock family so the ratio is an exact
    power of two -- 192->48 and 96->48 are /4 and /2, 88.2->44.1 is /2 --
    rather than crossing families and resampling at 160/147.
    """
    if not source_rate:
        return None  # unreadable: do not guess
    if source_rate <= 48_000:
        # Pin it to itself rather than returning None. The rate must ALWAYS
        # be stated: ffmpeg's loudnorm filter resamples internally and emits
        # at its own rate, so an unpinned encode takes the FILTER's rate,
        # not the source's. Measured 2026-08-31: a 44,100 Hz master came out
        # as 96,000 Hz AAC through the loudnorm chain, with no downsample
        # anywhere in sight to blame. Capping only on the way down left every
        # other file exposed to that.
        return source_rate
    return 44_100 if source_rate % 44_100 == 0 else 48_000


def probe_sample_rate(file_path: Path) -> int | None:
    """Source sample rate, or None when it cannot be read (leave it alone)."""
    try:
        proc = subprocess.run(
            [
                FFPROBE,
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=sample_rate",
                "-of",
                "csv=p=0",
                str(file_path),
            ],
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT_SEC,
        )
    except (subprocess.SubprocessError, OSError):
        # A deadline that fires means what a bad exit code already means
        # here: this file cannot be measured. Answer with the function's own
        # "unreadable" value rather than letting the exception travel to a
        # broad handler three frames away, where it reads as a mystery
        # rather than as an unreadable file. (M-08.)
        return None
    raw = (proc.stdout or "").strip().splitlines()
    if proc.returncode != 0 or not raw:
        return None
    try:
        return int(raw[0].strip().rstrip(","))
    except ValueError:
        return None


def probe_channels(file_path: Path) -> int | None:
    """Source channel count, or None when unreadable (leave it alone).

    Mirrors probe_sample_rate deliberately: the two format properties that
    must be STATED rather than inherited are read the same way.
    """
    try:
        proc = subprocess.run(
            [
                FFPROBE,
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=channels",
                "-of",
                "csv=p=0",
                str(file_path),
            ],
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT_SEC,
        )
    except (subprocess.SubprocessError, OSError):
        # See probe_sample_rate: a fired deadline is an unreadable file.
        return None
    raw = (proc.stdout or "").strip().splitlines()
    if proc.returncode != 0 or not raw:
        return None
    try:
        return int(raw[0].strip().rstrip(","))
    except ValueError:
        return None


def build_ffmpeg_command(
    input_file: Path,
    output_file: Path,
    bitrate: str,
    has_attached_picture: bool,
    clean_tags: dict[str, str],
    loudnorm_filter: str,
    target_rate: int | None = None,
    source_channels: int | None = None,
) -> list[str]:
    cmd = [FFMPEG]

    cmd.append("-y" if OVERWRITE else "-n")
    cmd += ["-i", str(input_file)]

    metadata_args = ffmpeg_metadata_args(clean_tags)

    # -f mp4 forced explicitly (not inferred from output_file's extension):
    # the caller writes to a .bake_tmp-suffixed temp path first (verify-then-
    # atomic-swap, matching canonicalize.py), so the on-disk extension at
    # write time is not reliably ".m4a".
    if has_attached_picture:
        cmd += [
            "-map",
            "0:a:0",
            "-map",
            "0:v:0",
            "-c:a",
            "aac",
            "-b:a",
            bitrate,
            *(["-ar", str(target_rate)] if target_rate else []),
            # Channels, stated. Left unsaid, ffmpeg inherits the source's
            # layout: three 5.1 masters (Beck, Billy Squier, Hoobastank)
            # shipped to the car as 5.1 AAC on 2026-09-01, which many head
            # units will not decode. Same shape as the sample rate above,
            # in the same command -- an unstated format property is decided
            # by the input, not by the target.
            #
            # MONO STAYS MONO (Grey, 2026-09-02): -ac 2 would upmix the one
            # genuinely mono master, a 1940s Ink Spots recording, inventing
            # a channel that was never recorded. So this downmixes only
            # what has MORE than two channels.
            *(["-ac", "2"] if (source_channels or 0) > 2 else []),
            "-af",
            loudnorm_filter,
            "-c:v",
            "copy",
            "-disposition:v:0",
            "attached_pic",
            "-map_metadata",
            "0",
            *metadata_args,
            "-f",
            "mp4",
            str(output_file),
        ]
    else:
        cmd += [
            "-map",
            "0:a:0",
            "-c:a",
            "aac",
            "-b:a",
            bitrate,
            *(["-ar", str(target_rate)] if target_rate else []),
            # See the note in the branch above: stated, not inherited.
            *(["-ac", "2"] if (source_channels or 0) > 2 else []),
            "-af",
            loudnorm_filter,
            "-map_metadata",
            "0",
            *metadata_args,
            "-f",
            "mp4",
            str(output_file),
        ]

    return cmd


def _probe_rate_and_channels(path: Path) -> tuple[int | None, int | None]:
    """Sample rate and channel count in one ffprobe, or (None, None).

    One call, not two: convert_one already spawns four ffprobes per file, and
    -show_entries takes both fields at once.
    """
    try:
        proc = subprocess.run(
            [
                FFPROBE,
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=sample_rate,channels",
                "-of",
                "csv=p=0",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT_SEC,
        )
    except (subprocess.SubprocessError, OSError):
        return None, None
    raw = (proc.stdout or "").strip().splitlines()
    if proc.returncode != 0 or not raw:
        return None, None
    parts = raw[0].split(",")
    if len(parts) < 2:
        return None, None
    try:
        # ffprobe prints the fields in declaration order: sample_rate,channels.
        return int(parts[0]), int(parts[1])
    except ValueError:
        return None, None


def _output_matches_source(source: Path, output: Path) -> bool:
    """True when *output* is the encode the CURRENT settings would produce.

    Existence alone is not enough: a truncated file from an interrupted run
    would then be preserved permanently. Duration is the cheap check that
    catches it -- a partial encode is short, and a file ffprobe cannot read
    returns nothing. The tolerance is `_duration_tolerance()`, the same rule
    `_verify_bake` applies to a fresh encode; before M-03 this inlined a
    different one and the two disagreed.

    Duration alone is not enough either, and that was M-02 in the Repair
    Register. This check exists so a re-run resumes instead of re-encoding
    9 hours of already-correct files -- but it was answering "is something
    roughly this long present?" when the question is "is this the output the
    current settings would produce?". Those came apart the moment the encoder
    gained the `-ar` cap and the `-ac 2` downmix: an output encoded before
    them has exactly the right DURATION and the wrong rate and channels, so
    it reported `SKIP DONE | already encoded` for ever. By car_sample_rate's
    own measurement that is 4,862 of 10,545 files above 48 kHz, 4,223 of them
    at 192 kHz -- the files the cap was added FOR, kept out of reach of the
    fix by the check that was supposed to protect them.

    A property is compared only when it can be established. An unreadable
    probe on either side leaves that property unjudged rather than failing
    the file, because a False here means "delete and re-encode" and the
    unreadable-source case is M-01: nothing is deleted on a measurement we
    could not take. Duration remains mandatory.
    """
    try:
        src = _probe_duration(source)
        out = _probe_duration(output)
    except Exception:
        return False
    if src is None or out is None or src <= 0:
        return False
    # The same rule _verify_bake applies to a fresh encode -- which is what
    # the comment here always claimed and, until M-03, was not true.
    if abs(src - out) > _duration_tolerance(src):
        return False

    src_rate, src_ch = _probe_rate_and_channels(source)
    out_rate, out_ch = _probe_rate_and_channels(output)

    want_rate = car_sample_rate(src_rate)
    if want_rate is not None and out_rate is not None and out_rate != want_rate:
        return False

    # -ac 2 fires only above two channels; mono stays mono, which is why the
    # expectation is "2 if the source is surround, otherwise unchanged".
    if src_ch is not None and out_ch is not None:
        want_ch = 2 if src_ch > 2 else src_ch
        if out_ch != want_ch:
            return False

    return True


def _probe_duration(path: Path) -> float | None:
    try:
        res = subprocess.run(
            [
                FFPROBE,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "csv=p=0",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT_SEC,
        )
    except (subprocess.SubprocessError, OSError):
        # See probe_sample_rate: a fired deadline is an unreadable file.
        return None
    if res.returncode != 0:
        return None
    try:
        return float(res.stdout.strip().rstrip(","))
    except ValueError:
        return None


def _published_twin(output_file: Path) -> Path | None:
    """Where this staged output ends up once the edition is published.

    THE BUG THIS FIXES, measured 2026-09-16 on the car build:

    The resume check asked only whether the file existed in the STAGING tree.
    But build_car_library.publish_edition MOVES the finished tree into
    Libraries/CAR_Library and drops the BATCH_nnn layer, so staging is empty
    after a successful publish. A later run therefore found no staged output
    and re-encoded everything -- nine hours to reproduce files already correct
    on disk, which is exactly the waste the resume check was added to prevent.

    Worse in the other direction: a run that started while a PREVIOUS staging
    tree still existed reported "SKIP DONE | already encoded" for 819 tracks,
    then published a tree that did not contain them. The skip was true of a
    directory that was about to be emptied. Those 819 ended with no CAR file
    and no car_export_path, and nothing reported it as a failure.

    So the question "is this already done?" has to be asked of the place the
    edition actually LIVES, not the place it is built.

        staging    <output_root>/<folder>/BATCH_nnn/<Artist>/<Album>/file
        published  <MUSAEUS_PUBLISHED_ROOT>/<Artist>/<Album>/file

    Returns None when no published root is configured, which keeps this
    script standalone-runnable exactly as before.
    """
    root = os.environ.get("MUSAEUS_PUBLISHED_ROOT")
    if not root:
        return None
    # .parts includes the anchor ("/" on posix), so an absolute two-component
    # path reports three and the anchor gets joined into the result -- a
    # published path with a stray root segment in the middle of it. Count the
    # real components.
    parts = output_file.parts
    if output_file.anchor:
        parts = parts[1:]
    if len(parts) < 3:
        return None

    # The LAST THREE components, always -- because that is exactly what
    # publish_edition does (`tail = rel[-3:]`), and these two have to encode
    # ONE layout rule or the resume check looks somewhere the publisher never
    # writes.
    #
    # They did not agree. This kept everything after the BATCH layer, so a
    # path one level deeper than BATCH/Artist/Album/file -- a disc subfolder,
    # say -- produced <root>/Artist/Album/Disc 1/track while the publisher had
    # written <root>/Album/Disc 1/track. The twin is never found, and the
    # track re-encodes on every run, for ever, reporting success each time.
    # Latent only because derive_output_path currently writes a flat layout;
    # two functions disagreeing about one rule is the defect, not the symptom.
    #
    # The BATCH layer needs no special case once the rule is "last three":
    # dropping it and keeping Artist/Album/file are the same operation on the
    # layout derive_output_path writes. publish_edition tests
    # `rel[0].upper().startswith("BATCH_")` only to decide what is PUBLISHABLE
    # at all -- its own working assets live beside the batch -- and that is
    # its business, not this function's.
    return Path(root).joinpath(*parts[-3:])


def convert_one(file_path: Path, profile_name: str) -> str:
    allowed, policy = should_make_aac(file_path)
    if not allowed:
        return (
            f"SKIP AAC | {file_path} | "
            f"classification={policy['classification']} | "
            f"preserve_lossless={policy['preserve_lossless']} | "
            f"aac_allowed={policy['aac_allowed']}"
        )

    profile = PROFILES[profile_name]
    target_i = str(profile["target_lufs"])
    output_file: Path | None = None
    tmp_output: Path | None = None
    try:
        # Must check the same ORPHEUS_AAC_OUTPUT_DIR override main() checks --
        # this function re-derives output_root independently (it's called via
        # ThreadPoolExecutor.submit(convert_one, file_path, profile_name), so
        # it can't just receive main()'s local variable) and previously fell
        # straight back to the hardcoded profile default, silently writing
        # real output to ORPHEUS's own install path even when main() printed
        # the overridden path. Confirmed live 2026-08-16 testing this wrapper.
        env_output_override = os.environ.get("ORPHEUS_AAC_OUTPUT_DIR")
        output_root = Path(env_output_override) if env_output_override else profile["output_root"]
        tags, has_attached_picture = ffprobe_metadata(file_path)
        output_file, clean_tags = derive_output_path(
            file_path, tags, output_root, profile["folder"]
        )
        output_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_output = output_file.with_name(output_file.name + ".bake_tmp")

        # Resume rather than redo. There was no completed-work check at all,
        # so a re-run re-encoded everything: after the 2026-09-01 staging
        # collision stopped a Car build at 4,858 of 10,545, restarting it
        # began the whole library again -- roughly nine hours to reproduce
        # files already sitting correct on disk.
        #
        # The check is deliberately not just "the path exists". A partial or
        # corrupt output would then be kept for ever, which is worse than
        # re-encoding it. It has to be a readable audio file whose duration
        # matches the source, which is the same thing _verify_bake asks of a
        # fresh encode. Set MUSAEUS_FORCE_REENCODE=1 to re-encode regardless.
        #
        # That environment variable is the only override this script has;
        # it defines no flag for it. Until 2026-09-08 this comment named one
        # that has never existed, so following it produced an argparse error
        # while the control that works went unnamed (M-07). The history is in
        # git and the TODO -- a comment's job is to say what works.
        # Where the FINISHED edition lives, if the caller published a
        # previous build. See _published_twin below for why this matters.
        published = _published_twin(output_file)

        if (
            not FORCE_REENCODE
            and published is not None
            and published.exists()
            and _output_matches_source(file_path, published)
        ):
            return f"SKIP DONE | {file_path.name} | already published"

        if output_file.exists() and not FORCE_REENCODE:
            if _output_matches_source(file_path, output_file):
                return f"SKIP DONE | {file_path.name} | already encoded"
            # Never destroy an existing encode because the SOURCE could not
            # be read. _output_matches_source() returns False for two very
            # different situations -- "this output is wrong" and "I could not
            # measure the source" -- and only the first justifies deleting
            # anything. Without this check an unreadable or missing master
            # takes its good car copy down with it, which is the one case
            # where the copy is the last surviving playable file.
            #
            # Reported as M-01 in the Repair Register, 2026-09-08. It had not
            # fired: at the time of the fix no CATALOGUED row was missing its
            # file, so the trigger did not exist. It is a latent defect, and
            # the cost of it firing is silent, permanent data loss.
            if _probe_duration(file_path) is None:
                raise RuntimeError(
                    "source could not be probed, so the existing encode cannot "
                    "be verified against it -- the encode has been left in "
                    "place. Check the source before re-running."
                )
            output_file.unlink()  # genuinely unusable: fall through and redo it

        # Refuse rather than encode unpinned. Both flags below are emitted
        # conditionally -- `["-ar", rate] if rate else []` and `["-ac","2"] if
        # channels > 2` -- and both probes answer None on any ffprobe failure,
        # so a failed probe does not produce a wrong rate, it produces NO -ar
        # at all. car_sample_rate's own docstring says what that costs: "the
        # rate must ALWAYS be stated... an unpinned encode takes the FILTER's
        # rate, not the source's. Measured 2026-08-31: a 44,100 Hz master came
        # out as 96,000 Hz AAC." The silence is the bug. (M-12.)
        source_rate = probe_sample_rate(file_path)
        source_channels = probe_channels(file_path)
        if source_rate is None or source_channels is None:
            raise RuntimeError(
                "could not read the source sample rate or channel count, so "
                "the encode would be unpinned and could come out at the "
                "filter's rate rather than the source's -- refusing this file"
            )
        target_rate = car_sample_rate(source_rate)

        measured = ffmpeg_measure_loudnorm(file_path, target_i, TARGET_TP, TARGET_LRA)
        loudnorm_filter = build_second_pass_filter(measured, target_i, TARGET_TP, TARGET_LRA)

        cmd = build_ffmpeg_command(
            input_file=file_path,
            output_file=tmp_output,
            bitrate=profile["audio_bitrate"],
            has_attached_picture=has_attached_picture,
            clean_tags=clean_tags,
            loudnorm_filter=loudnorm_filter,
            target_rate=target_rate,
            source_channels=source_channels,
        )

        subprocess.run(cmd, capture_output=True, text=True, check=True)
        _verify_bake(file_path, tmp_output)

        tmp_output.rename(output_file)
        return f"CONVERTED | {file_path.name} -> {output_file} | LUFS target={target_i}"

    except subprocess.CalledProcessError as e:
        _quarantine_failed_tmp(tmp_output)
        stderr = (e.stderr or "").strip().splitlines()
        err_line = stderr[-1] if stderr else str(e)
        return f"ERROR | {file_path.name} | {err_line}"

    except RuntimeError as e:
        _quarantine_failed_tmp(tmp_output)
        return f"ERROR | {file_path.name} | {e}"

    except Exception as e:
        _quarantine_failed_tmp(tmp_output)
        return f"ERROR | {file_path.name} | {e}"


def gather_input_files(input_dir: Path) -> list[Path]:
    files = []
    for path in sorted(input_dir.rglob("*")):
        if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS:
            files.append(path)
    return files


def _noise_bed_is_shippable(src: Path) -> tuple[bool, str]:
    """Is this bed fit to be mixed under the whole library? (O-01/O-02)

    The chain gated on `noise_src.exists()` and nothing else, so every `.m4a`
    in the directory was shipped on the strength of its filename. A bed is not
    one track among ten thousand -- it goes *under* all of them, so a bad one
    is the only defect here that damages the entire edition at once.

    The generator already knows what "good" means: it grew `_is_good_track`
    after Pink_Noise_60min.m4a sat at 3,064 s of an intended 3,600, looking
    finished and being skipped for ever (measured 2026-09-01). The consumer
    never learned. Reusing its decode check rather than writing a fourth one.

    **Why the generator's check and not `musaeus.duration.decodes_cleanly`.**
    That one is the corrected copy -- it passes `-vn` and classifies stderr,
    because an .m4a carries cover art as a video stream and a malformed JPEG
    beside perfect audio otherwise reads as damage. The generator's lacks both.
    For THIS input class that difference cannot bite, and it is measured, not
    assumed: all six beds in RUNS/Noise probe as a single audio stream, no
    artwork, 44.1 kHz (2026-09-08). Were a bed ever to carry art, this check
    would start calling it damaged -- loudly and wrongly, but never silently.
    The alternative was importing musaeus here, which `_duration_tolerance`
    above explains is exactly what the vendoring exists to prevent.

    Returns (ok, reason_if_not).
    """
    rate = probe_sample_rate(src)
    if rate is None:
        # M-12's rule, applied here: an unprobeable file is refused, not
        # shipped unpinned. Below, a None rate reaches car_sample_rate, which
        # returns None ("do not guess"), which took the raw-copy branch -- the
        # probe failing silently removed the very cap it should have triggered.
        return False, "sample rate could not be probed"
    if not _decodes_cleanly(src):
        return False, "does not decode cleanly — truncated or damaged"
    return True, ""


def copy_noise_tracks(output_root: Path) -> None:
    """Copy generated noise tracks into the car library Artist/Album structure."""
    # RUNS_ROOT is ORPHEUS's own constant and points at
    # the retired ORPHEUS project's RUNS folder, which has no Noise/ -- MUSAEUS's
    # noise tracks live under MUSAEUS_VAULT/RUNS/Noise. The wrapper already
    # passes ORPHEUS_NOISE_DIR for the masking step; honour it here too,
    # rather than reporting "no noise tracks found" while four of them sit
    # on disk. Found 2026-08-31.
    env_noise = _os.environ.get("ORPHEUS_NOISE_DIR")
    noise_src = Path(env_noise) if env_noise else RUNS_ROOT / "Noise"
    noise_dest = output_root / "ORPHEUS" / "Acoustic Treatment"

    found = sorted(noise_src.glob("*.m4a")) if noise_src.exists() else []
    if not found:
        print("[Noise] No noise tracks found in RUNS/Noise/ — run [NO] Noise Generator first.")
        return

    # O-01/O-02: existence was the whole gate. Validate before shipping, and
    # report every refusal by name -- a bed silently dropped is as bad as a bad
    # bed silently shipped, because both end with the operator believing the
    # edition has what it does not.
    noise_files = []
    for src in found:
        ok, why = _noise_bed_is_shippable(src)
        if ok:
            noise_files.append(src)
        else:
            print(f"[Noise] REFUSED {src.name} — {why}")
    if not noise_files:
        print(f"[Noise] no usable beds of {len(found)} found — regenerate with [NO].")
        return

    noise_dest.mkdir(parents=True, exist_ok=True)
    copied = 0
    for src in noise_files:
        dst = noise_dest / src.name

        # These were raw-copied, which bypassed the encoder entirely and so
        # bypassed the sample-rate cap with it: three of the four noise
        # tracks are 96 kHz at source and shipped at 96 kHz, exactly the
        # rate a head unit is least likely to decode. The music was capped
        # and the filler beside it was not. Measured 2026-08-31.
        #
        # Probed once, not twice: the second call could disagree with the
        # first, and a comparison whose two sides come from separate probes
        # decides nothing reliably.
        source_rate = probe_sample_rate(src)
        target = car_sample_rate(source_rate)
        if target is not None and target < (source_rate or 0):
            cmd = [
                FFMPEG,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(src),
                "-c:a",
                "aac",
                "-b:a",
                "256k",
                "-ar",
                str(target),
                "-map_metadata",
                "0",
                "-f",
                "mp4",
                str(dst),
            ]
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode != 0:
                # Was: copy as-is. That shipped the very 96 kHz file the
                # re-encode existed to replace, under a line saying so -- the
                # failure path quietly undoing the fix on the success path.
                print(
                    f"[Noise] REFUSED {src.name} — re-encode to {target} Hz failed: "
                    f"{res.stderr.strip().splitlines()[-1] if res.stderr.strip() else 'no detail'}"
                )
                dst.unlink(missing_ok=True)
                continue
            print(
                f"[Noise] {src.name}  →  {dst.relative_to(output_root)}  (resampled to {target} Hz)"
            )
            copied += 1
            continue
        _shutil.copy2(src, dst)
        print(f"[Noise] {src.name}  →  {dst.relative_to(output_root)}")
        copied += 1
    print(f"[Noise] {copied} file(s) placed in {noise_dest}, {len(found) - copied} refused")


def main() -> None:
    parser = argparse.ArgumentParser(description="Build ORPHEUS AAC library from ALAC/FLAC source.")
    parser.add_argument(
        "--profile",
        choices=sorted(PROFILES.keys()),
        required=True,
        help="AAC export profile to build.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview files to convert without encoding.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually encode files (skip dry-run prompt).",
    )
    args = parser.parse_args()
    if not args.apply:
        print("\n>>> DRY-RUN: NO changes will be written.")
        try:
            response = input("Apply changes? [y/N] ").strip().lower()
        except EOFError:
            response = ""
        if response == "y":
            args.apply = True
        else:
            print("  (dry-run confirmed — skipping writes)\n")
            return

    env_output_override = os.environ.get("ORPHEUS_AAC_OUTPUT_DIR")
    if env_output_override:
        output_root = Path(env_output_override)
    else:
        output_root = PROFILES[args.profile]["output_root"] / "BATCH_001"
    report_file = output_root / "CONVERSION_REPORT.txt"
    output_root.mkdir(parents=True, exist_ok=True)

    effective_input = resolve_input_dir(args.profile)
    files = gather_input_files(effective_input)
    if not files:
        print(f"No supported audio files found in: {effective_input}")
        print("Tip: run [17] Build ALAC first to populate EXPORTS/ALAC_LIBRARY/BATCH_001")
        return

    print(f"Profile: {args.profile}")
    print(f"Input:   {effective_input}")
    print(f"Output:  {output_root}")
    print(f"Files:   {len(files)}")
    print(f"Workers: {MAX_WORKERS}")
    if args.dry_run:
        print("\n  *** DRY RUN — no files will be converted ***")
        for f in sorted(files)[:20]:
            print(f"    {f.name}")
        if len(files) > 20:
            print(f"    ... and {len(files) - 20} more")
        return
    print()

    results: list[str] = []

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = [executor.submit(convert_one, file_path, args.profile) for file_path in files]
        for future in as_completed(futures):
            result = future.result()
            results.append(result)
            print(result)

    results.sort()
    converted = sum(1 for x in results if x.startswith("CONVERTED |"))
    errors = sum(1 for x in results if x.startswith("ERROR |"))

    summary = [
        "ORPHEUS AAC CONVERSION REPORT",
        f"Profile: {args.profile}",
        f"Input: {effective_input}",
        f"Output: {output_root}",
        f"Files found: {len(files)}",
        f"Converted: {converted}",
        f"Errors: {errors}",
        "",
        *results,
        "",
    ]
    report_file.write_text("\n".join(summary), encoding="utf-8")

    print()
    print("Done.")
    print(f"Converted: {converted}")
    print(f"Errors: {errors}")
    print(f"Report: {report_file}")

    if args.profile in {"car"}:
        print()
        copy_noise_tracks(output_root)


if __name__ == "__main__":
    main()
