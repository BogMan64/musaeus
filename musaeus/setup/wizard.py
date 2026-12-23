"""
MUSAEUS — First-Run Setup Wizard

Triggered automatically on first run (no settings.env) or via `musaeus setup`.
Collects:
  1. Music directory (vault root) — where processed music lives
  2. Inbox path — where new files arrive for processing
  3. Editions — whether to refresh the Lossless edition after each run
  4. Duplicates — system trash, or leave in place for review
  5. Track numbers — stripped (default), or kept from MusicBrainz
  6. More choices — a short yes/no list (masters, art, album fill, hold,
     curator, playlists, reports, editions)
  7. Backup drive — optional target for the masters backup
  8. API keys — with links to registration pages

When Car is chosen in Step 3, also: sound masking on/off and its percent.

Saves to ~/.config/musaeus/settings.env and credentials.env.
"""

from __future__ import annotations

import getpass
import os
import stat
import sys
import tempfile
from pathlib import Path

from .. import choices
from ..config import _expand
from ..dupe_handling import ENV_KEY as DUPLICATE_HANDLING_KEY
from ..dupe_handling import REVIEW as DUPLICATE_REVIEW
from ..dupe_handling import TRASH as DUPLICATE_TRASH
from ..safe_save import fsync_dir
from ..track_numbers import ENV_KEY as TRACK_NUMBERS_KEY
from ..track_numbers import NO as TRACK_NO
from ..track_numbers import YES as TRACK_YES

_CONFIG_DIR = Path.home() / ".config" / "musaeus"
_SETTINGS_FILE = _CONFIG_DIR / "settings.env"
_CREDENTIALS_FILE = _CONFIG_DIR / "credentials.env"

# API keys the system can use, with registration URLs.
#
# Removed 2026-09-14 as housekeeping, both verified unused before removal:
#
#   MUSICBRAINZ_API_KEY -- MusicBrainz requires no key. mb_enrich talks to
#       musicbrainz.org with a User-Agent header and nothing else, per MB's
#       own guidelines, so this only ever prompted for a credential that
#       does not exist.
#   GROQ_API_KEY -- the "AI metadata reviewer (reviewer stage)" it named has
#       no implementation. ReviewerStage appears in one module docstring and
#       one test comment; there is no such stage and nothing ever read the
#       key.
#   SPOTIFY_CLIENT_ID / _SECRET -- Spotify issues a token and then answers
#       /v1/search with 403 "Active premium subscription required for the
#       owner of the app". A token is not permission to search and no code
#       change fixes an account requirement, so the album-name tool uses
#       MusicBrainz instead (free, keyless). Nothing in MUSAEUS reads these.
#   OPENROUTER_API_KEY -- Grey's ruling 2026-09-14: not to be used again.
#       "Quality beats cost saving." Only ever appeared in config; no caller.
#
# A menu that asks for credentials nothing consumes teaches the operator
# that the menu is not to be believed.
API_KEYS = {
    # Core (used by default pipeline stages)
    "LASTFM_API_KEY": {
        "label": "Last.fm",
        "url": "https://www.last.fm/api/account/create",
        "required": False,
        "used_by": "Genre enrichment (enrich stage)",
    },
    "ACOUSTICID_API_KEY": {
        "label": "AcousticID",
        "url": "https://acoustid.org/api-key",
        "required": False,
        "used_by": "Acoustic fingerprint dedup (acousticid stage)",
    },
    # Extended (used by optional stages)
    "DISCOGS_CONSUMER_KEY": {
        "label": "Discogs Consumer Key",
        "url": "https://www.discogs.com/settings/developers",
        "required": False,
        "used_by": "Artist identity fallback (mb-enrich stage, when MusicBrainz has no match)",
    },
    "DISCOGS_CONSUMER_SECRET": {
        "label": "Discogs Consumer Secret",
        "url": "https://www.discogs.com/settings/developers",
        "required": False,
        "used_by": "Artist identity fallback (mb-enrich stage, paired with the consumer key)",
    },
}


def _load_env(path: Path) -> dict[str, str]:
    """Parse a KEY=VALUE env file.

    utf-8-sig, as config.py reads it: with plain utf-8 a byte-order mark
    stayed on the first key's name, the wizard showed that key "(not set)",
    and a save sorted the marked name away from the top of the file, where
    config.py no longer strips it -- the key was lost (pre-merge review of
    #157)."""
    env: dict[str, str] = {}
    if path.exists():
        with open(path, encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                env[key.strip()] = val.strip().strip("\"'")
    return env


def _save_env(path: Path, env: dict[str, str], private: bool = False) -> None:
    """Write a KEY=VALUE env file: to a copy beside it, flushed, then renamed
    over it, so a kill or full disk never leaves it empty or half written --
    an emptied credentials.env lost every key and the stages that need them
    quietly did nothing. *private*: mode 600 (it was written 644, readable by
    every user on the machine). Review of slice E, finding 7.

    Pre-merge review of #157: the copy has a name of its own (two saves at
    once shared one and could mix their lines); a symlinked file is written
    through to its target, as the in-place write did; an existing file keeps
    its mode unless *private* asks for 600; the folder is synced so the
    rename survives a power cut."""
    target = Path(os.path.realpath(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    if private:
        mode = 0o600
    else:
        try:
            mode = stat.S_IMODE(target.stat().st_mode)
        except FileNotFoundError:
            mode = 0o644
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")  # mode 600
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for key, val in sorted(env.items()):
                f.write(f"{key}={val}\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    fsync_dir(target.parent)


def needs_setup() -> bool:
    """Return True if the setup wizard should run (no vault configured).

    Consults the environment first. Without that check this asked only whether
    ``~/.config/musaeus/settings.env`` exists, so exporting ``MUSAEUS_VAULT_ROOT``
    was not enough to configure MUSAEUS: every command dropped into the
    interactive wizard, which then aborts because nothing can answer it. That
    blocks every non-interactive use — containers, cron, systemd — and the
    Docker image had to work around it by seeding the file, which left the
    image and a bare ``pip install`` diverging.

    ``MusicConfig.from_env()`` already treats the variable as sufficient. This
    function disagreeing with it was the same fact living in two places.

    Found 2026-09-05 by running the container, not by reading the code.
    """
    if os.environ.get("MUSAEUS_VAULT_ROOT"):
        return False  # the environment already answers the question
    if not _SETTINGS_FILE.exists():
        return True
    env = _load_env(_SETTINGS_FILE)
    return not env.get("MUSAEUS_VAULT_ROOT")


def _ask(prompt: str, default: str = "") -> str:
    """Input with default shown."""
    suffix = f" [{default}]" if default else ""
    try:
        val = input(f"  {prompt}{suffix}: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return default
    return val or default


def _ask_yes_no(prompt: str, *, default: bool) -> bool:
    """Ask a yes/no question. Enter takes the default."""
    suffix = "Y/n" if default else "y/N"
    while True:
        answer = _ask(f"{prompt} [{suffix}]").strip().lower()
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        print("  Enter y or n.")


def run_wizard(force: bool = False) -> bool:
    """Run the interactive setup wizard.

    Returns True if setup completed, False if user cancelled.
    """
    print()
    print("=" * 60)
    print("  MUSAEUS — Setup Wizard")
    print("=" * 60)
    print()

    _CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    settings_env = _load_env(_SETTINGS_FILE)
    creds_env = _load_env(_CREDENTIALS_FILE)

    # ── Step 1: Music directory (vault root) ──────────────────────────────────
    print("  Step 1: Where should MUSAEUS store your processed music library?")
    print("          This is the 'vault' — the canonical home for your collection.")
    print()

    current_vault = settings_env.get("MUSAEUS_VAULT_ROOT", "")
    vault_root = _ask("Vault root path", default=current_vault)

    if not vault_root:
        print("  Vault root is required. Aborting setup.")
        return False

    # Checked before resolve(), which makes every path absolute; and "~" is
    # expanded, or "~/Music/vault" is a folder named "~" where you stand.
    if not Path(os.path.expandvars(os.path.expanduser(vault_root.strip()))).is_absolute():
        print(f"  Error: must be an absolute path (got: {vault_root})")
        return False
    vault_path = _expand(vault_root, "Vault root")

    settings_env["MUSAEUS_VAULT_ROOT"] = str(vault_path)
    print(f"  ✓ Vault: {vault_path}")
    print()

    # ── Step 2: Input directory ───────────────────────────────────────────────
    print("  Step 2: Where is your input folder? (where new music arrives)")
    print("          (This is the INBOX folder you drop new downloads into.)")
    print()

    default_inbox = settings_env.get("MUSAEUS_INBOX", str(vault_path / "INBOX"))
    inbox = _ask("Input folder location", default=default_inbox)
    # The loader refuses a blank or relative inbox (audit M3); check here too
    # so the wizard cannot write a value its own loader will reject.
    if not inbox.strip():
        print("  Error: the input folder location is required.")
        return False
    if not Path(os.path.expandvars(os.path.expanduser(inbox.strip()))).is_absolute():
        print(f"  Error: must be an absolute path (got: {inbox})")
        return False
    inbox_path = _expand(inbox, "Input folder location")
    settings_env["MUSAEUS_INBOX"] = str(inbox_path)
    print(f"  ✓ Input folder: {inbox_path}")
    print()

    # ── Step 3: Editions ──────────────────────────────────────────────────────
    from ..start import (
        ARCHIVE_ONLY,
        EDITION_LABELS,
        EDITION_ORDER,
        EDITIONS_KEY,
        SCOPE_KEY,
        editions_value,
        read_editions,
        scope_for,
    )

    print("  Step 3: Which editions should MUSAEUS refresh after each run?")
    print("          The masters always go to ALAC-Archival. An edition is a copy")
    print("          built from them: Lossless (ALAC), Car and iPhone (AAC).")
    print()

    if EDITIONS_KEY in settings_env:
        default_editions = read_editions(settings_env)
    elif settings_env.get(SCOPE_KEY) == ARCHIVE_ONLY:
        default_editions = ()
    else:
        # A new setup, or one from before editions were chosen: offer all
        # three so new tracks reach the Lossless, Car and iPhone libraries.
        default_editions = EDITION_ORDER

    chosen: list[str] = []
    for name in EDITION_ORDER:
        label = EDITION_LABELS[name]
        if _ask_yes_no(
            f"Refresh the {label} edition after each run?",
            default=name in default_editions,
        ):
            chosen.append(name)
    editions = tuple(chosen)
    settings_env[EDITIONS_KEY] = editions_value(editions)
    settings_env[SCOPE_KEY] = scope_for(editions)
    if editions:
        names = ", ".join(EDITION_LABELS[name] for name in editions)
        print(f"  ✓ Editions: {names} refreshed after each run")
    else:
        print("  ✓ Editions: none (masters only; build one when you ask)")
    print()

    # Car sound masking: asked under the Car edition, only when it is chosen.
    if "car" in editions:
        raw_mask = settings_env.get(choices.CAR_MASKING_KEY, "yes").strip().lower()
        current_masking = raw_mask not in choices._FALSY
        print("  Car sound masking: a noise bed is mixed under every car track.")
        print()
        masking = _ask_yes_no(
            "Add sound masking under the car tracks?", default=current_masking
        )
        settings_env[choices.CAR_MASKING_KEY] = "yes" if masking else "no"
        if masking:
            default_percent = (
                settings_env.get(choices.CAR_MASKING_PERCENT_KEY)
                or f"{choices.CAR_MASKING_PERCENT_DEFAULT:g}"
            )
            while True:
                answer = _ask(
                    "Masking level (percent of the current level, 0-200)",
                    default=default_percent,
                )
                try:
                    percent = float(answer.strip().rstrip("%"))
                except ValueError:
                    percent = -1.0
                if 0 <= percent <= choices.CAR_MASKING_PERCENT_MAX:
                    break
                print("  Enter a number from 0 to 200.")
            settings_env[choices.CAR_MASKING_PERCENT_KEY] = f"{percent:g}"
            print(f"  ✓ Car sound masking: on at {percent:g}%")
        else:
            print("  ✓ Car sound masking: off")
        print()

    # ── Step 4: Duplicates ────────────────────────────────────────────────────
    print("  Step 4: What happens to a duplicate copy MUSAEUS does not keep?")
    print("          Trash: it moves to the system trash. Restore puts it back.")
    print("          Review: it stays in place and waits in the desktop app.")
    print("          MUSAEUS never deletes a copy in either case.")
    print()

    current_handling = settings_env.get(DUPLICATE_HANDLING_KEY, DUPLICATE_TRASH)
    move_to_trash = _ask_yes_no(
        "Move duplicate copies to the system trash?",
        default=current_handling != DUPLICATE_REVIEW,
    )
    settings_env[DUPLICATE_HANDLING_KEY] = DUPLICATE_TRASH if move_to_trash else DUPLICATE_REVIEW
    if move_to_trash:
        print("  ✓ Duplicates: move copies to the system trash")
    else:
        print("  ✓ Duplicates: leave copies in place for review in the desktop app")
    print()

    # ── Step 5: Track and disc numbers ────────────────────────────────────────
    print("  Step 5: Keep track and disc numbers in the file tags?")
    print("          No (the default): the numbers stay out of the tags.")
    print("          Yes: MusicBrainz supplies each song's place on its album,")
    print("          and the tagger writes the track and disc numbers.")
    print()

    current_keep = settings_env.get(TRACK_NUMBERS_KEY, "").strip().lower() in (
        "1",
        "yes",
        "true",
        "on",
    )
    keep_numbers = _ask_yes_no(
        "Keep track and disc numbers (MusicBrainz supplies them)?",
        default=current_keep,
    )
    settings_env[TRACK_NUMBERS_KEY] = TRACK_YES if keep_numbers else TRACK_NO
    if keep_numbers:
        print("  ✓ Track numbers: kept (from MusicBrainz)")
    else:
        print("  ✓ Track numbers: stripped")
    print()

    # ── Step 6: More choices (yes/no list) ────────────────────────────────────
    print("  Step 6: A few more choices. Each is yes or no; Enter takes the default.")
    print("          The default keeps the current behavior.")
    print()

    def _saved_flag(key: str, default: bool) -> bool:
        raw = settings_env.get(key, "").strip().lower()
        if raw in choices._TRUTHY:
            return True
        if raw in choices._FALSY:
            return False
        return default

    more = [
        (
            choices.LOSSLESS_LOSSY_KEY,
            "Include lossy masters in the Lossless build?",
            True,
        ),
        (
            choices.ARTIST_PICTURE_SIZE_KEY,
            "Use the same 500 px minimum size for artist pictures?",
            True,
        ),
        (
            choices.ALBUM_FILL_KEY,
            "Fill empty album names from AcoustID, cover OCR, Discogs, Deezer and iTunes?",
            True,
        ),
        (
            choices.QUARANTINE_HOLD_KEY,
            "Keep the 30-day hold before a set-aside file is deleted?",
            True,
        ),
        (
            choices.CURATOR_NOISE_KEY,
            "Copy noise tracks to the curator export?",
            True,
        ),
        (
            choices.BATCH_FOLDERS_KEY,
            "Put finalized files in a dated batch folder?",
            False,
        ),
        (
            choices.ONE_GENRE_KEY,
            "Keep one genre per artist?",
            True,
        ),
        (
            choices.PLAYLIST_FILTER_KEY,
            "Limit playlists to studio recordings? (No = all recordings)",
            True,
        ),
        (
            choices.REASON_PLAYLISTS_KEY,
            "Write the per-reason wanted playlists on every run?",
            True,
        ),
        (
            choices.PLAYLIST_GENRES_KEY,
            "Make one playlist per genre?",
            True,
        ),
        (
            choices.PLAYLIST_BPM_KEY,
            "Make playlists by BPM band?",
            False,
        ),
        (
            choices.PLAYLIST_CUSTOM_KEY,
            "Make a custom playlist from a filter you name?",
            False,
        ),
        (
            choices.NUMBERS_IN_NAMES_KEY,
            "Put track and disc numbers in playlists, reports and file names?",
            False,
        ),
        (
            choices.SHAREABLE_REPORT_KEY,
            "Write both a restricted report and a shareable report?",
            True,
        ),
        (
            choices.EDITION_ALL_MASTERS_KEY,
            "Build an edition from all masters? (No = only those changed this run)",
            True,
        ),
    ]
    for key, question, default in more:
        answer = _ask_yes_no(question, default=_saved_flag(key, default))
        if key == choices.PLAYLIST_FILTER_KEY:
            settings_env[key] = "studio" if answer else "all"
        else:
            settings_env[key] = "yes" if answer else "no"
    print("  ✓ More choices saved (run 'musaeus setup' to change them)")
    print()

    # ── Step 7: Backup drive ──────────────────────────────────────────────────
    print("  Step 7: Backup drive for the masters (optional — press Enter to skip)")
    print("          MUSAEUS copies the masters there and checks the copy.")
    print()

    current_backup = settings_env.get("MUSAEUS_MASTERS_BACKUP_ROOT", "")
    backup = _ask("Backup drive path (type none to clear)", default=current_backup)
    if backup.strip().lower() in ("none", "-"):
        settings_env.pop("MUSAEUS_MASTERS_BACKUP_ROOT", None)
        print("  ✓ Backup drive: not set")
    elif backup.strip():
        if not Path(os.path.expandvars(os.path.expanduser(backup.strip()))).is_absolute():
            print(f"  Error: must be an absolute path (got: {backup})")
            return False
        backup_path = _expand(backup, "Backup drive")
        settings_env["MUSAEUS_MASTERS_BACKUP_ROOT"] = str(backup_path)
        print(f"  ✓ Backup drive: {backup_path}")
    else:
        settings_env.pop("MUSAEUS_MASTERS_BACKUP_ROOT", None)
        print("  ✓ Backup drive: skipped")
    print()

    # ── Step 8: API Keys ──────────────────────────────────────────────────────
    print("  Step 8: API Keys (optional — press Enter to skip any)")
    print("          These enable genre enrichment, acoustic naming, and extra lookups.")
    print()

    for key, info in API_KEYS.items():
        current = creds_env.get(key, "")
        # Never shown, in part or whole: the default in [brackets] printed the
        # whole saved key, the AcoustID key included (review of slice E,
        # finding 6). Typed without echo, as the API key manager does.
        print(f"  {info['label']} {'(set)' if current else '(not set)'}")
        print(f"    Used by: {info['used_by']}")
        print(f"    Get key: {info['url']}")
        keep = "keeps the saved key" if current else "skips it"
        val = _read_secret(f"  {key} (Enter {keep})")
        if val:
            creds_env[key] = val
            print("    ✓ Updated")
        elif current:
            print("    ✓ Kept existing")
        else:
            print("    ⚠ Skipped (stage will be a no-op)")
        print()

    # ── Save ──────────────────────────────────────────────────────────────────
    _save_env(_SETTINGS_FILE, settings_env)
    _save_env(_CREDENTIALS_FILE, creds_env, private=True)

    # Create directories
    for d in (
        vault_path,
        inbox_path,
        vault_path / "STAGING",
        vault_path / "QUARANTINE",
        vault_path / "RUNS",
    ):
        d.mkdir(parents=True, exist_ok=True)

    print("=" * 60)
    print("  ✓ Setup complete! Configuration saved to:")
    print(f"    {_SETTINGS_FILE}")
    print(f"    {_CREDENTIALS_FILE}")
    print()
    if editions:
        print("  Run 'musaeus start' to run the pipeline and refresh the chosen editions.")
    else:
        print("  Run 'musaeus run' to start the pipeline.")
    print("  Run 'musaeus setup' to change these settings later.")
    print("=" * 60)
    print()
    return True


# ── API key manager (console 'Enter/Update API Keys' menu) ─────────────────────

# EVERY key MUSAEUS can use, on Grey's instruction 2026-09-14: option 13
# should ask about all of them.
#
# This used to be exactly the four that MusicConfig.from_env() reads, on the
# reasoning that a key the config object never surfaces is a key nothing
# consumes. That reasoning was wrong: a key can be read straight from
# os.environ by a script the config object knows nothing about, which is
# exactly what the album-name tool did with Spotify -- genuinely required to
# run, invisible to the only menu that offers to set it, leaving the operator
# exporting it by hand with nothing saying that was needed.
#
# Reading through MusicConfig is an implementation detail. Needing the key to
# run the system is the thing the operator cares about, so that is the line
# this list draws. Derived from API_KEYS so a key added there is never again
# unreachable from the menu.
MANAGED_KEYS = list(API_KEYS)


def _confirm(prompt: str, default: bool = False) -> bool:
    suffix = " [Y/n]" if default else " [y/N]"
    try:
        val = input(f"  {prompt}{suffix}: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return default
    if not val:
        return default
    return val in ("y", "yes")


def _read_secret(prompt: str) -> str:
    """Read a secret value, masked via getpass when the terminal supports it."""
    if sys.stdin.isatty():
        try:
            return getpass.getpass(f"  {prompt}: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return ""
    print("    ⚠ Non-interactive terminal — input will not be masked.")
    try:
        return input(f"  {prompt}: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return ""


def run_api_key_manager() -> None:
    """
    Interactive 'Enter/Update API Keys' menu: walk every key MUSAEUS can
    use (MANAGED_KEYS -- see the note there on why this is no longer just
    the four MusicConfig reads), show current status with the same
    checkmark convention as MusicConfig.describe(), and let Grey update
    any of them one at a time. Always writes to
    credentials.env specifically -- never settings.env, which is reserved
    for paths -- since credentials.env is the file already gitignored for
    secrets (see module docstring / config.py's loading-priority list).

    Precedence gotcha: config.py's _load_env() loads both settings.env and
    credentials.env via os.environ.setdefault(), meaning anything already
    present in the process environment (most commonly a shell export)
    always wins over what's written here. Detected by comparing the
    resolved os.environ value against what credentials.env itself
    currently holds for that key -- a mismatch means some higher-
    precedence source is active and an update here will be saved but will
    have no effect until that source is removed.
    """
    print()
    print("=" * 60)
    print("  MUSAEUS — Enter/Update API Keys")
    print("=" * 60)

    _CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    creds_env = _load_env(_CREDENTIALS_FILE)
    changed = False

    for key in MANAGED_KEYS:
        info = API_KEYS[key]
        file_value = creds_env.get(key, "")
        env_value = os.environ.get(key, "")
        resolved_set = bool(env_value)

        print()
        print(f"  {info['label']} ({key})")
        print(f"    Used by: {info['used_by']}")
        print(f"    Status: {'✓ set' if resolved_set else '✗ not set'}")

        if env_value and env_value != file_value:
            print(
                f"    ⚠ A higher-precedence source (most likely a shell-exported "
                f"{key}) is currently overriding credentials.env. Updating it here "
                f"will be saved but will have NO effect until that export is removed."
            )

        if not _confirm("Update this key?", default=False):
            continue

        new_val = _read_secret(f"New value for {key}")
        if not new_val:
            print("    ⚠ Empty input — left unchanged.")
            continue

        creds_env[key] = new_val
        _save_env(_CREDENTIALS_FILE, creds_env, private=True)
        changed = True
        print(f"    ✓ Saved to {_CREDENTIALS_FILE}")

        if env_value and env_value != new_val:
            print(
                f"    ⚠ Reminder: {key} is still present in this session's environment "
                f"with a different value -- the saved key will not take effect until "
                f"that export is unset (and the process restarted)."
            )
        else:
            # No higher-precedence value was active, so it's safe -- and
            # matches what a fresh process would load from credentials.env
            # anyway -- to make this take effect immediately.
            os.environ[key] = new_val
            print("    ✓ Active immediately for this session.")

    print()
    print("=" * 60)
    if changed:
        print(f"  ✓ Credentials updated: {_CREDENTIALS_FILE}")
        print("  If any key above showed the shell-export warning, unset that")
        print("  variable (and restart musaeus) for the saved value to take effect.")
    else:
        print("  No changes made.")
    print("=" * 60)
    print()
