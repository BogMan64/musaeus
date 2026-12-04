"""Real audio for tests whose subject now verifies a file against its hash.

Since H2/H3 (audit 2026-12-01) the hold and the duplicate resolver decode a
file before believing the `audio_hash` on its row. A fixture that writes
`b"x"` and a made-up hash is not a file that holds that audio, so those tests
need real, decodable audio -- one second per file, encoded once per symbolic
name and cached for the session.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from musaeus.hasher import audio_hash

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))

_TONES: dict[str, str] = {}


def write_tone(path: Path, name: str = "tone") -> str:
    """Write a one-second tone chosen by `name` and return its audio hash.

    The same name always produces the same decoded PCM, so two files written
    with one name are one recording; two names are two recordings.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    codec = "flac" if path.suffix.lower() == ".flac" else "alac"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={300 + sum(name.encode()) % 200}:duration=1",
            "-c:a",
            codec,
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return audio_hash(path, strict=True)


def tone_hash(name: str = "tone") -> str:
    """The audio `write_tone(path, name)` writes, hashed, without keeping the file."""
    if name not in _TONES:
        with tempfile.TemporaryDirectory() as tmp:
            _TONES[name] = write_tone(Path(tmp) / "tone.m4a", name)
    return _TONES[name]
