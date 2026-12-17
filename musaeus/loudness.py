#!/usr/bin/env python3
"""
MUSAEUS — Loudness measurement module.

Measures integrated loudness (EBU R128) via ffmpeg loudnorm.
Returns LUFS + true-peak; never re-encodes audio.

Reference: -18 LUFS (home listening middle-ground)
  Apple Music target: -16 LUFS
  Spotify target:     -14 LUFS
  EBU R128 broadcast: -23 LUFS
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import subprocess
import threading
from pathlib import Path

from .duration import container_seconds

logger = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────

R128_REFERENCE: float = -18.0  # ReplayGain 2 target for FLAC/MP3 tags
R128_APPLE_REFERENCE: float = -23.0  # EBU R128 reference; required by Apple R128_TRACK_GAIN
_SILENCE_FLOOR: float = -70.0  # below this → treat as silence/unmeasurable

# Per-file ffmpeg timeout: cap at 600s for very long files (30s minimum)
_TIMEOUT_MIN = 30
_TIMEOUT_MAX = 600
_DURATION_FRAC = 0.3  # 30 % of file duration


# ── ffmpeg helpers ────────────────────────────────────────────────────────────


def _get_duration(path: Path) -> float | None:
    """Quick container duration (used to scale the timeout).

    Delegates to musaeus.duration.container_seconds -- this used to carry
    its own copy of the same ffprobe call, one of seven independent
    "read the duration" implementations found in the 2026-09-02 audit.
    Container is the right choice here specifically: this is a timeout
    scale, not a truncation check, so the container/stream distinction
    that matters elsewhere in this codebase does not matter for this call.
    """
    try:
        return container_seconds(path)
    except Exception as exc:
        logger.debug("_get_duration failed for %s: %s", path, exc)
        return None


def _calc_timeout(duration: float | None) -> int:
    if duration is None:
        return 120
    return int(min(_TIMEOUT_MAX, max(_TIMEOUT_MIN, duration * _DURATION_FRAC)))


def _kill_on_timeout(proc: subprocess.Popen, secs: int, path: Path) -> threading.Timer:
    """Return a started timer that kills *proc* after *secs* seconds."""

    def _kill() -> None:
        with contextlib.suppress(OSError):
            proc.kill()
        logger.warning("ffmpeg killed after %ds timeout: %s", secs, path)

    t = threading.Timer(secs, _kill)
    t.daemon = True
    t.start()
    return t


def _extract_loudnorm_json(stderr: str) -> dict | None:
    """
    Robustly extract the loudnorm JSON block from ffmpeg stderr.
    Strategy 1: scan all non-nested {…} blocks in reverse, pick one with 'input_i'.
    Strategy 2: slice from last { to last } and parse.
    """
    for m in reversed(list(re.finditer(r"\{[^{}]*\}", stderr, re.DOTALL))):
        candidate = m.group().strip()
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and "input_i" in parsed:
            return parsed

    lo, hi = stderr.rfind("{"), stderr.rfind("}")
    if lo != -1 and hi != -1 and hi > lo:
        try:
            parsed = json.loads(stderr[lo : hi + 1].strip())
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict) and "input_i" in parsed:
            return parsed

    return None


#: ffmpeg's level on each stderr line, from `-loglevel level+info`. A
#: truncated file decodes to a clean exit 0 with "partial file" errors, and
#: loudnorm measured the part that was there (Codex audit 2026-10-16, F10).
#: Its own report shares stderr at level info, so the damage is told apart
#: by level, not by guessing at text.
#: Any number of "[ctx @ 0x..] " prefixes: ffmpeg 7 prints two before a
#: decoder's error ("[aist#0:0/alac @ ..] [dec:alac @ ..] [error] ..."), and
#: with one allowed that damage read as clean (review of #198, finding 1).
#: Windows ffmpeg prints the address without "0x": "@ 0000018f5e7c2a40".
_LEVEL_RE = re.compile(r"^(?P<ctx>(?:\[[^\]]+ @ (?:0x)?[0-9a-fA-F]+\] )*)\[(?P<level>[a-z]+)\] ?")
_ERROR_LEVELS = frozenset({"error", "fatal", "panic"})


def _decode_damage(stderr: str, path: Path) -> str:
    """The first line of audio damage ffmpeg reported while measuring, or "".

    Error level and above -- what the bake's decode gate sees with `-v
    error` -- judged by the same rule (edition_bake.decode_problem): an
    error about the artwork is not damage to the music.
    """
    errors = []
    for line in stderr.splitlines():
        m = _LEVEL_RE.match(line)
        if m and m.group("level") in _ERROR_LEVELS:
            errors.append((m.group("ctx") or "") + line[m.end() :])
    if not errors:
        return ""
    from .stages.corrupt import audio_relevant_stderr, audio_stream_index

    kept = audio_relevant_stderr("\n".join(errors), audio_stream_index(path))
    return kept.splitlines()[0] if kept else ""


def _run_loudnorm(path: Path, linear: bool, duration: float | None) -> tuple[int, str]:
    """
    Run one ffmpeg loudnorm pass.  Returns (returncode, stderr).
    Uses a threading.Timer to kill runaway processes.
    """
    af = "loudnorm=print_format=json"
    if linear:
        af += ":linear=true"

    cmd = [
        "ffmpeg",
        # Never read the terminal: in the console a keypress ("q") ended the
        # measurement early, and a two-second reading went into the master's
        # tags as "ok" (review of #88, finding 2).
        "-nostdin",
        "-hide_banner",
        "-nostats",
        "-loglevel",
        "level+info",  # each line says its level: _decode_damage
        "-i",
        str(path),
        "-map",
        "0:a:0",  # the first audio stream, as the bake measures
        "-af",
        af,
        "-f",
        "null",
        "-",
    ]
    timeout = _calc_timeout(duration)

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    timer = _kill_on_timeout(proc, timeout, path)
    try:
        _, stderr_bytes = proc.communicate()
    finally:
        timer.cancel()

    return proc.returncode, (stderr_bytes or b"").decode("utf-8", "replace")


# ── Public API ────────────────────────────────────────────────────────────────


def measure_loudness(path: Path) -> tuple[float | None, float | None, str]:
    """
    Measure integrated loudness of *path* using ffmpeg loudnorm.

    Returns (lufs, true_peak_dbtp, reason):
      reason == "ok"           — success
      reason == "silence"      — audio present but below measurable floor
      reason == "json_fail"    — ffmpeg ran but JSON missing (corrupted output)
      reason == "ffmpeg_fail"  — subprocess / timeout error
      reason == "damaged"      — ffmpeg exited 0 but reported damage in the
                                 audio (a truncated file): what it measured
                                 is not the whole track
      reason == "missing"      — file does not exist
    """
    if not path.exists():
        return None, None, "missing"

    try:
        duration = _get_duration(path)

        # Attempt 1: dynamic mode. A run that did not exit 0 measured
        # something other than the whole file, even if it printed its JSON;
        # the bake refuses it too (review of #88, finding 2).
        rc, stderr = _run_loudnorm(path, linear=False, duration=duration)
        damage = _decode_damage(stderr, path) if rc == 0 else ""
        data = _extract_loudnorm_json(stderr) if rc == 0 and not damage else None

        # Attempt 2: linear mode (more tolerant of short/odd files). Not for
        # damage: a second pass reads the same broken stream.
        if data is None and not damage:
            logger.debug("loudnorm dynamic attempt failed (rc=%d), retrying linear: %s", rc, path)
            rc, stderr = _run_loudnorm(path, linear=True, duration=duration)
            damage = _decode_damage(stderr, path) if rc == 0 else ""
            data = _extract_loudnorm_json(stderr) if rc == 0 and not damage else None

        if damage:
            logger.warning("loudnorm read damaged audio, not measured: %s: %s", path, damage)
            return None, None, "damaged"

        if data is None and rc != 0:
            logger.warning("loudnorm exited %d: %s", rc, path)
            return None, None, "ffmpeg_fail"
        if data is None:
            logger.warning("loudnorm JSON parse failed: %s", path)
            return None, None, "json_fail"

        lufs = float(data.get("input_i", -999))
        tp = float(data.get("input_tp", -100))

        if lufs < _SILENCE_FLOOR:
            return lufs, tp, "silence"

        return lufs, tp, "ok"

    except Exception as exc:
        logger.warning("loudness measure error for %s: %s", path, exc)
        return None, None, "ffmpeg_fail"


def replaygain_from_r128(r128_gain: float) -> float:
    """The ReplayGain gain for an R128_TRACK_GAIN of *r128_gain* dB.

    ReplayGain refers to -18 LUFS and R128 to -23, so the same loudness needs a
    gain 5 dB higher. Both tags written from one number were what made every
    master play 5 dB too quiet (#73). The one place this relation is written
    (review of #88, finding 14).
    """
    return r128_gain + (R128_REFERENCE - R128_APPLE_REFERENCE)


def lufs_to_rg(lufs: float, reference: float = R128_REFERENCE) -> float:
    """Convert measured LUFS to a ReplayGain track gain (dB)."""
    return reference - lufs


def dbtp_to_linear(dbtp: float) -> float:
    """Convert true-peak dBTP to a linear ratio."""
    return 10 ** (dbtp / 20.0)
