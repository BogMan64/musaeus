"""
MUSAEUS — First-Run Setup Wizard

Triggered automatically on first run (no settings.env) or via `musaeus setup`.
Collects:
  1. Music directory (vault root) — where processed music lives
  2. Inbox path — where new files arrive for processing
  3. API keys — with links to registration pages

Saves to ~/.config/musaeus/settings.env and credentials.env.
"""

from __future__ import annotations

import getpass
import os
import stat
import sys
import tempfile
from pathlib import Path

from ..config import _expand
from ..safe_save import fsync_dir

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

    # ── Step 2: Inbox directory ───────────────────────────────────────────────
    print("  Step 2: Where do new music files arrive for processing?")
    print("          (This is the folder you drop new downloads into.)")
    print()

    default_inbox = settings_env.get("MUSAEUS_INBOX", str(vault_path / "INBOX"))
    inbox = _ask("Inbox path", default=default_inbox)
    # The loader refuses a blank or relative inbox (audit M3); check here too
    # so the wizard cannot write a value its own loader will reject.
    if not inbox.strip():
        print("  Error: the inbox path is required.")
        return False
    if not Path(os.path.expandvars(os.path.expanduser(inbox.strip()))).is_absolute():
        print(f"  Error: must be an absolute path (got: {inbox})")
        return False
    inbox_path = _expand(inbox, "Inbox path")
    settings_env["MUSAEUS_INBOX"] = str(inbox_path)
    print(f"  ✓ Inbox: {inbox_path}")
    print()

    # ── Step 3: API Keys ──────────────────────────────────────────────────────
    print("  Step 3: API Keys (optional — press Enter to skip any)")
    print("          These enable enrichment, genre tagging, and AI review.")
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
