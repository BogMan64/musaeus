"""One Retry-After parser and one cooldown type for the stages that need them."""

from __future__ import annotations

import ast
from pathlib import Path

from musaeus import resilience
from musaeus.stages import album_fill

_ROOT = Path(__file__).resolve().parent.parent


def test_backoff_uses_retry_after_and_caps() -> None:
    assert resilience.backoff_seconds(0) == 2.0
    assert resilience.backoff_seconds(1) == 4.0
    assert resilience.backoff_seconds(0, 7.0) == 7.0
    assert resilience.backoff_seconds(5) == resilience.RETRY_MAX_S


def test_only_resilience_parses_retry_after() -> None:
    offenders: list[str] = []
    for path in (_ROOT / "musaeus").rglob("*.py"):
        if path.name == "resilience.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and any(
                alias.name == "parsedate_to_datetime" for alias in node.names
            ):
                offenders.append(str(path.relative_to(_ROOT)))
    assert offenders == [], f"use musaeus.resilience.retry_after_seconds: {offenders}"


def test_album_fill_uses_the_shared_cooldown() -> None:
    assert isinstance(album_fill._COOLDOWN, resilience.Cooldown)
