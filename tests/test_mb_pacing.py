"""MusicBrainz asks for one request a second and answers a burst with 503.

2026-12-11, after a 1,000-song trial drew 253 lines with a 503, Grey asked
for half a second more on every lookup. Every stage that asks MusicBrainz
waits the shared pace in musaeus/mb_pacing.py, not a number of its own.
"""

from __future__ import annotations

import ast
from pathlib import Path

from musaeus import mb_pacing

ROOT = Path(__file__).resolve().parents[1] / "musaeus"

#: Module-level names a stage gives its own MusicBrainz wait.
PACE_NAMES = {"_MB_RATE_S", "_RATE_LIMIT_S", "_MB_RATE_LIMIT_S", "_MB_PAUSE_S", "_PACING_S"}


def _modules_that_ask_musicbrainz() -> list[tuple[Path, str]]:
    """Source of every module that names musicbrainz.org, with its path."""
    found = []
    for path in sorted(ROOT.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "musicbrainz.org" in text:
            found.append((path, text))
    return found


def test_the_pace_keeps_the_half_second_headroom():
    """The service asks for 1 s; the trial showed 1.1 s still drew 503s."""
    assert mb_pacing.MB_RATE_S >= 1.5


def test_no_stage_gives_itself_a_numeric_musicbrainz_pace():
    """A new stage that hardcodes 1.1 must fail here, not in a live run.

    Names may be aliases of mb_pacing.MB_RATE_S (the tests patch them to 0),
    but a literal number is a pace of its own.
    """
    offenders = []
    for path, text in _modules_that_ask_musicbrainz():
        tree = ast.parse(text, filename=str(path))
        for node in tree.body:
            if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Constant):
                continue
            if not isinstance(node.value.value, (int, float)):
                continue
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in PACE_NAMES:
                    rel = path.relative_to(ROOT.parent)
                    offenders.append(f"{rel}:{node.lineno} {target.id} = {node.value.value!r}")
    assert offenders == [], (
        "these modules pace MusicBrainz with their own number; import "
        "MB_RATE_S from musaeus.mb_pacing instead:\n" + "\n".join(offenders)
    )
