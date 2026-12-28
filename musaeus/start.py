"""MUSAEUS — `musaeus start`: the guided first run, in one place.

Grey asked (2026-12-08) for the startup flow to do four things before the
pipeline: run preflight (which already asks whether there are new API keys),
ask where new files arrive, ask which editions to refresh, then show a
summary and ask once.

Two limits are deliberate:

* It decides nothing about duplicates. The keep rule and the master swap are
  not part of this flow; `musaeus start` runs the same pipeline `musaeus run`
  does, and the duplicate decision stays with dupe-resolver. A loser is
  moved to the system trash, never deleted; no part of that lives here.
* The editions are remembered in settings.env (MUSAEUS_START_EDITIONS:
  lossless, car, iphone), chosen in `musaeus setup` and offered here with
  the saved choice as the default. The masters always go to ALAC-Archival;
  each chosen edition is built from the masters after the run. The old
  two-value MUSAEUS_START_SCOPE is still written for older versions.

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

#: The editions `musaeus start` refreshes after a run, in build order.
EDITIONS_KEY = "MUSAEUS_START_EDITIONS"
EDITION_ORDER = ("lossless", "car", "iphone")
EDITION_LABELS = {"lossless": "Lossless", "car": "Car", "iphone": "iPhone"}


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


def read_editions(settings: dict[str, str] | None = None) -> tuple[str, ...]:
    """The editions chosen for refresh after a run, in build order.

    `MUSAEUS_START_EDITIONS` lists them (`lossless,car,iphone`), or `none`
    for archival only. A settings file from before that key falls back to
    `MUSAEUS_START_SCOPE`: `archive+library` meant the Lossless edition.
    """
    data = settings if settings is not None else _load_settings()
    if EDITIONS_KEY in data:
        chosen = {part.strip().lower() for part in data[EDITIONS_KEY].split(",") if part.strip()}
        return tuple(name for name in EDITION_ORDER if name in chosen)
    return ("lossless",) if data.get(SCOPE_KEY) == ARCHIVE_AND_LIBRARY else ()


def scope_for(editions: tuple[str, ...]) -> str:
    """The old two-value scope that matches an editions choice."""
    return ARCHIVE_AND_LIBRARY if "lossless" in editions else ARCHIVE_ONLY


def editions_value(editions: tuple[str, ...]) -> str:
    """The settings text for an editions choice."""
    return ",".join(editions) if editions else "none"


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


def _choose_editions(current: tuple[str, ...]) -> tuple[str, ...] | None:
    print()
    print("  Which editions should this run refresh after the pipeline?")
    print("    lossless — ALAC copies at -18 LUFS, with playlists")
    print("    car      — AAC copies at -14 LUFS")
    print("    iphone   — AAC copies at -14 LUFS")
    print("    none     — archival only (masters in ALAC-Archival)")
    default = editions_value(current)
    while True:
        answer = _ask("Editions (lossless,car,iphone or none)", default)
        if answer is None:
            return None
        parts = [part.strip().lower() for part in answer.split(",") if part.strip()]
        if parts == ["none"]:
            return ()
        if parts and all(part in EDITION_ORDER for part in parts):
            return tuple(name for name in EDITION_ORDER if name in parts)
        print("  Enter lossless, car, iphone (comma separated), or none.")


def count_inbox_audio(inbox: Path) -> int:
    """Audio files waiting anywhere under the INBOX (a preview, not a claim)."""
    if not inbox.is_dir():
        return 0
    return sum(
        1 for path in inbox.rglob("*") if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS
    )


# ── the flow ──────────────────────────────────────────────────────────────────


def _summary(vault: object, inbox: Path, editions: tuple[str, ...], waiting: int) -> None:
    if editions:
        labels = ", ".join(EDITION_LABELS[name] for name in editions)
        writes = f"archival + {labels} (editions refreshed after the run)"
    else:
        writes = "archival only (masters in ALAC-Archival)"
    print()
    print("  " + "─" * 58)
    print(f"  Vault    : {vault}")
    print(f"  Input    : {inbox}")
    print(f"  Waiting  : {waiting:,} audio file(s)")
    print(f"  Editions : {writes}")
    print("  " + "─" * 58)
    print()


def run_start(
    *,
    preflight: Callable[[], tuple[int, list[str]]],
    run_pipeline: Callable[[], int],
    build_edition: Callable[[str], int],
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

    editions = _choose_editions(read_editions())
    if editions is None:
        print("  Nothing ran.", file=sys.stderr)
        return 1

    _summary(config.vault_root, inbox, editions, count_inbox_audio(inbox))
    confirmed = _confirm("Run the pipeline now?")
    if not confirmed:
        print("  Nothing ran.", file=sys.stderr)
        return 1

    try:
        inbox.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"  Cannot create the INBOX {inbox}: {exc}", file=sys.stderr)
        return 1

    remember(
        {
            "MUSAEUS_INBOX": str(inbox),
            EDITIONS_KEY: editions_value(editions),
            SCOPE_KEY: scope_for(editions),
        }
    )

    print("  Running the pipeline...\n")
    result = run_pipeline()
    if result != 0:
        print(
            f"\n  The pipeline stopped (exit {result}); no edition was built.",
            file=sys.stderr,
        )
        return result

    if not editions:
        print("\n  Archival done. No editions were refreshed (archival only).")
        return 0

    for name in editions:
        label = EDITION_LABELS[name]
        print(f"\n  Archival done. Refreshing the {label} edition from the masters...\n")
        code = build_edition(name)
        if code != 0:
            print(f"\n  The {label} edition build stopped (exit {code}).", file=sys.stderr)
            return code
    return 0
