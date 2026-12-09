"""MUSAEUS — `musaeus start`: the guided first run, in one place.

Grey asked (2026-12-08) for the startup flow to do four things before the
pipeline: run preflight (which already asks whether there are new API keys),
ask where new files arrive, ask whether the run writes the archival masters
only or also refreshes the Lossless edition, then show a summary and ask once.

Two limits are deliberate:

* It decides nothing about duplicates. The keep rule and the master swap are
  not part of this flow; `musaeus start` runs the same pipeline `musaeus run`
  does, and the duplicate decision stays with dupe-resolver. A loser is
  moved to the system trash, never deleted; no part of that lives here.
* The scope is remembered in settings.env (MUSAEUS_START_SCOPE), so the
  second run does not ask again. "archive+library" means the Lossless edition
  is rebuilt from the masters after the run; no other edition is touched.

The three callables are injected so the prompts can be tested without a
vault, a preflight, or a pipeline run.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from pathlib import Path

from .config import AUDIO_EXTENSIONS, MusicConfig, _expand, reset_config

#: The remembered choice. Plain text in settings.env, next to the other
#: MUSAEUS_* settings setup writes.
SCOPE_KEY = "MUSAEUS_START_SCOPE"
ARCHIVE_ONLY = "archive"
ARCHIVE_AND_LIBRARY = "archive+library"
SCOPES = (ARCHIVE_ONLY, ARCHIVE_AND_LIBRARY)


# ── settings ──────────────────────────────────────────────────────────────────


def _load_settings() -> dict[str, str]:
    """The settings.env contents, through the one parser that reads it.

    Reused rather than reimplemented: the BOM, the quoting and the sorting
    all already have an owner in setup/wizard.py.
    """
    from .setup import wizard

    return wizard._load_env(wizard._SETTINGS_FILE)


def _save_settings(settings: dict[str, str]) -> None:
    from .setup import wizard

    wizard._save_env(wizard._SETTINGS_FILE, settings)


def read_scope(settings: dict[str, str] | None = None) -> str:
    """The saved scope, or archival-only for a missing or unknown value.

    An old or edited settings.env must not stop a run: the narrower choice is
    the safe fallback, and the summary always says which scope will be used.
    """
    value = (settings if settings is not None else _load_settings()).get(SCOPE_KEY, "")
    return value if value in SCOPES else ARCHIVE_ONLY


def remember(updates: dict[str, str]) -> None:
    """Save settings and make them visible to this process, as setup does."""
    settings = _load_settings()
    settings.update(updates)
    _save_settings(settings)
    os.environ.update(updates)
    # The pipeline reads get_config(), which was loaded before these choices
    # were made: without this it scans the old inbox (CodeRabbit, #369).
    reset_config()


# ── prompts ───────────────────────────────────────────────────────────────────


def _ask(prompt: str, default: str = "") -> str | None:
    """Input with a shown default; None means cancelled (EOF or Ctrl-C)."""
    suffix = f" [{default}]" if default else ""
    try:
        answer = input(f"  {prompt}{suffix}: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    return answer or default


def _confirm(prompt: str, default: bool = True) -> bool | None:
    suffix = " [Y/n]" if default else " [y/N]"
    try:
        answer = input(f"  {prompt}{suffix}: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    if not answer:
        return default
    return answer in ("y", "yes")


def _prompt_inbox(current: Path) -> Path | None:
    """Ask where new files arrive; return None when the answer is unusable."""
    answer = _ask("Where do new files arrive? (the INBOX)", str(current))
    if answer is None:
        return None
    inbox = _expand(answer)
    if not inbox.exists():
        create = _confirm(f"{inbox} does not exist. Create it?")
        if create is None:
            return None
        if not create:
            print("  The INBOX must exist.", file=sys.stderr)
            return None
        # Created after the confirm, not here: a cancelled start must not
        # leave an empty folder behind (the same rule the pipeline follows).
    return inbox


def _choose_scope(current: str) -> str | None:
    print()
    print("  Where should this run write?")
    print("    1) Archival only                — masters in ALAC-Archival")
    print("    2) Archival + Lossless library  — also refresh ALAC_Library afterwards")
    default = "2" if current == ARCHIVE_AND_LIBRARY else "1"
    while True:
        answer = _ask("Choice (1 or 2)", default)
        if answer is None:
            return None
        if answer == "1":
            return ARCHIVE_ONLY
        if answer == "2":
            return ARCHIVE_AND_LIBRARY
        print("  Enter 1 or 2.")


def count_inbox_audio(inbox: Path) -> int:
    """Audio files waiting anywhere under the INBOX (a preview, not a claim)."""
    if not inbox.is_dir():
        return 0
    return sum(
        1 for path in inbox.rglob("*") if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS
    )


# ── the flow ──────────────────────────────────────────────────────────────────


def _summary(vault: object, inbox: Path, scope: str, waiting: int) -> None:
    writes = (
        "archival + Lossless (ALAC_Library rebuilt after the run)"
        if scope == ARCHIVE_AND_LIBRARY
        else "archival only (masters in ALAC-Archival)"
    )
    print()
    print("  " + "─" * 58)
    print(f"  Vault   : {vault}")
    print(f"  Inbox   : {inbox}")
    print(f"  Waiting : {waiting:,} audio file(s)")
    print(f"  Writes  : {writes}")
    print("  " + "─" * 58)
    print()


def run_start(
    *,
    preflight: Callable[[], tuple[int, list[str]]],
    run_pipeline: Callable[[], int],
    build_lossless: Callable[[], int],
    cfg: MusicConfig | None = None,
) -> int:
    """Run the guided flow. Returns an exit code; 1 means nothing ran.

    *preflight* returns (exit code, blocking FAIL lines). *cfg* is injectable
    for tests; in production it is MusicConfig.from_env().
    """
    print()
    print("  MUSAEUS — start")
    print("  " + "═" * 58)

    code, blocking = preflight()
    if code != 0:
        print(f"  Preflight could not run (exit {code}); nothing was changed.", file=sys.stderr)
        return code
    if blocking:
        print(
            f"\n  Preflight reported {len(blocking)} problem(s) that stop a real run:",
            file=sys.stderr,
        )
        for line in blocking:
            print(f"    FAIL  {line}", file=sys.stderr)
        print(
            "  Start stopped before the pipeline. No music file was touched."
            " Fix these and run 'musaeus start' again.",
            file=sys.stderr,
        )
        return 1

    try:
        config = cfg if cfg is not None else MusicConfig.from_env()
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    inbox = _prompt_inbox(Path(config.inbox))
    if inbox is None:
        print("  Nothing ran.", file=sys.stderr)
        return 1

    scope = _choose_scope(read_scope())
    if scope is None:
        print("  Nothing ran.", file=sys.stderr)
        return 1

    _summary(config.vault_root, inbox, scope, count_inbox_audio(inbox))
    confirmed = _confirm("Run the pipeline now?")
    if not confirmed:
        print("  Nothing ran.", file=sys.stderr)
        return 1

    try:
        inbox.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"  Cannot create the INBOX {inbox}: {exc}", file=sys.stderr)
        return 1

    remember({"MUSAEUS_INBOX": str(inbox), SCOPE_KEY: scope})

    print("  Running the pipeline...\n")
    result = run_pipeline()
    if result != 0:
        print(
            f"\n  The pipeline stopped (exit {result}); the Lossless edition was not touched.",
            file=sys.stderr,
        )
        return result

    if scope != ARCHIVE_AND_LIBRARY:
        print("\n  Archival done. The Lossless edition was not rebuilt (scope: archival only).")
        return 0

    print("\n  Archival done. Refreshing the Lossless edition from the masters...\n")
    return build_lossless()
