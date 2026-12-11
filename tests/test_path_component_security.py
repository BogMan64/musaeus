"""The path sanitizer must turn any text into one safe path component.

2026-12-10 security review, recommendation 5: the function handles Unicode,
Windows reserved names, control characters and a byte limit, so test the
dangerous shapes directly rather than only the examples in the old tests.

These are deterministic cases, not property-based tests: the project does not
depend on hypothesis, and a fix may not add a dependency.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from musaeus.stages.organize import build_track_filename, sanitize_path_component


@pytest.mark.parametrize(
    "text",
    [
        "..",
        "../",
        r"..\..\etc",
        "/etc/passwd",
        r"C:\Windows",
        "x/../../y",
        " . . ",
        "...",
    ],
)
def test_a_parent_or_absolute_text_becomes_one_safe_component(text: str) -> None:
    out = sanitize_path_component(text)
    assert out not in ("", ".", "..")
    assert not Path(out).is_absolute()
    assert "/" not in out and "\\" not in out
    assert Path(out).name == out, "the result must not add a path component"


def test_control_characters_are_removed() -> None:
    assert sanitize_path_component("a\x00b\nc") == "abc"


@pytest.mark.parametrize("name", ["CON", "con.txt", "NUL", "AUX", "COM1.mp3", "LPT9"])
def test_windows_reserved_names_are_prefixed(name: str) -> None:
    out = sanitize_path_component(name)
    assert out.upper().split(".")[0].startswith("_")


@pytest.mark.parametrize("text", ["a" * 1000, "😀" * 500, "ab " * 500])
def test_output_fits_name_max_and_has_no_trailing_dot_or_space(text: str) -> None:
    out = sanitize_path_component(text)
    assert len(out.encode("utf-8")) <= 255
    assert not out.endswith((".", " "))


def test_a_traversal_title_cannot_add_a_path_component() -> None:
    name = build_track_filename("..", "../../etc/passwd", ".m4a")
    assert "/" not in name and "\\" not in name
    assert Path(name).name == name
    assert name.startswith("Unknown - ")
