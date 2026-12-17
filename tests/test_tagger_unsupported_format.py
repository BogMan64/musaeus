"""The tagger never reports a write it cannot make (audit M9).

A catalogued master in an unsupported format (for example .wav or .ogg) was
counted as tagged: `_write_tags_in_place` returned True on the unsupported
branch, so the stage logged TAGGER_WRITE, counted files_changed and sealed the
run with "verified" over an unchanged file.
"""

from __future__ import annotations

import shutil
import subprocess

import pytest
from mutagen.mp4 import MP4

from musaeus.stages.tagger import _write_tags, _write_tags_in_place


def test_unsupported_format_is_not_counted_as_a_write(tmp_path):
    master = tmp_path / "Song.wav"
    master.write_bytes(b"not a supported tag container for this writer")

    assert _write_tags_in_place(master, {"title": "Song"}) is False
    assert _write_tags(master, {"title": "Song"}) is False
    assert master.read_bytes() == b"not a supported tag container for this writer"


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires ffmpeg")
def test_a_supported_real_mp4_is_still_written(tmp_path):
    """The failure above must not turn every write into a failure."""
    master = tmp_path / "Song.m4a"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=mono",
            "-t",
            "0.2",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            str(master),
        ],
        check=True,
        capture_output=True,
    )
    assert _write_tags_in_place(master, {"title": "Song", "artist": "Artist"}) is True
    again = MP4(str(master))
    assert again.tags["\xa9nam"] == ["Song"]
    assert again.tags["\xa9ART"] == ["Artist"]
