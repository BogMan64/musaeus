"""S-01 (security pass): the undo script is bash, so its paths must be shell-
quoted. `repr()` is not a shell quote -- a path with both an apostrophe and a
`$(...)` is repr'd in double quotes, and bash expands it.

merge_artist_folders.py is retired and returns 2 before writing anything, so
this exercises the writer directly. It must still be correct if the script is
ever un-retired.
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "merge_artist_folders.py"


def _load():
    spec = importlib.util.spec_from_file_location("merge_artist_folders", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
@pytest.mark.parametrize(
    "folder",
    ["Grey's $(touch INJECTED)", "Two\nlines $(touch INJECTED)"],
    ids=["apostrophe-and-substitution", "line-break"],
)
def test_the_undo_script_quotes_every_path(tmp_path, folder):
    """Run the real script against hostile paths and count what bash did.

    Every quoting site is hostile on purpose, and the move has to be real:
    with nothing on disk at the destination, `set -e` kills the script at the
    first `mkdir`, so a test that only looked for the folder would never reach
    the `mv` line at all.

    The apostrophe case is the injection. The line-break case is the quieter
    half of the same bug: repr wrote the two characters backslash-n, so bash
    created a folder of that literal name and the file never came back.
    """
    src = tmp_path / folder / "Track.flac"
    dst = tmp_path / "My Music" / "Grey's Song $(touch INJECTED).flac"
    dst.parent.mkdir()
    dst.write_text("something for the undo to move back", encoding="utf-8")

    script = tmp_path / "undo.sh"
    _load().write_undo_script(script, [{"src": str(src), "dst": str(dst)}], "20261208T000000Z")

    run = subprocess.run(["bash", str(script)], cwd=tmp_path, capture_output=True, text=True)

    # Report the injection, not its downstream symptom: repr's paths expand, so
    # the first thing to go wrong is the move, several lines later.
    assert not (tmp_path / "INJECTED").exists(), "bash ran a path as a command"
    assert run.returncode == 0, run.stderr
    assert src.is_file(), "the file did not move back to its literal path"
    assert not dst.exists()
