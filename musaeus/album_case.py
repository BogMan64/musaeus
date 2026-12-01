#!/usr/bin/env python3
"""
MUSAEUS — album spellings that Grey keeps as written.

Grey, 2026-10-11: albums take every word capitalised, in tags and folders
("Back in Black" -> "Back In Black"). That is the rule, and it is why
`normalize._normalise_album` exists.

Grey, 2026-12-01: "Never a Dull Moment" is spelled with a lower-case "a" on
the record itself and stays that way. One album is not a reason to change
the rule for the other 1,754 albums that the rule has already capitalised,
so this is an explicit exception list rather than a second rule. A global
change would rename 1,754 albums and their folders; that decision belongs
in its own reviewed change, not inside a bug fix.

THE FILE
    MetaData/album_case.tsv

One album spelling per line, stored EXACTLY as written here:

    # MUSAEUS Album Case — albums kept as written
    Never a Dull Moment

Rules:
  - a line starting with # is a comment;
  - the album is stored with the spelling the file gives, whatever case
    it is in on the left of the comparison;
  - matching ignores case, so an existing "Never A Dull Moment" in the
    catalogue comes back to the spelling above on the next normalize run;
  - two lines that differ only by case are an error: they would pin two
    different albums to one spelling, silently merging them.

WHAT THIS CANNOT DO
It cannot hold two albums whose titles differ only by case, because the
lookup folds case. No such pair exists in this library (the merge script
`scripts/merge_case_duplicate_albums.py` exists to fold exactly those),
and the duplicate check refuses the file if one ever appears.

Lives in MetaData/ with the other authorities rather than in a database
column: Grey's rulings are files, so a rebuild of the catalogue loses none
of them.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

# The same expansion config.from_env() applies. Imported rather than copied:
# settings.env is read without a shell, so "~/vault" would otherwise be a
# literal folder named "~" -- a second, empty vault -- and a copy of the rule
# is a copy that can drift from it. The import also loads settings.env into
# os.environ, so a caller that never built a MusicConfig still sees
# MUSAEUS_META_DIR.
from .config import _expand

logger = logging.getLogger(__name__)

FILENAME = "album_case.tsv"

HEADER = """\
# MUSAEUS Album Case — album spellings kept as written
#
# Normalize capitalises every word in an album name (Grey, 2026-10-11).
# An album listed here keeps the spelling below instead, in the tag and
# in the folder.
#
# One album per line, exactly as it should be stored:
#
#     Never a Dull Moment
#
# Matching ignores case, so the catalogue's existing spelling is corrected
# to the one written here. Lines starting with # are ignored.
"""


class AlbumCaseError(Exception):
    """The album case file is unusable and the caller must not guess."""


def load(meta_dir: Path) -> dict[str, str]:
    """casefolded album -> stored spelling. A missing file is an empty map.

    An absent file means "no album has a spelling exception", which is the
    normal state: the rule covers the whole library.
    """
    path = Path(meta_dir) / FILENAME
    if not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise AlbumCaseError(f"{FILENAME} could not be read: {exc}") from exc

    out: dict[str, str] = {}
    seen: dict[str, int] = {}
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "\t" in line:
            raise AlbumCaseError(
                f"{FILENAME} line {lineno}: expected one album spelling, found a tab. "
                f"This file stores the album exactly as written; there is no "
                f"'from<TAB>to' form, so a pasted two-column line would be "
                f"stored with the tab still in it."
            )
        key = line.casefold()
        if key in out:
            if out[key] == line:
                raise AlbumCaseError(
                    f"{FILENAME} line {lineno}: {line!r} is already listed on line {seen[key]}."
                )
            raise AlbumCaseError(
                f"{FILENAME} line {lineno}: {line!r} and {out[key]!r} differ only by "
                f"case, so they would be pinned to one spelling and merged. Two "
                f"albums whose titles differ only by case cannot be held apart here."
            )
        seen[key] = lineno
        out[key] = line
    return out


def stored(meta_dir: Path, album: str) -> str | None:
    """The spelling this album must keep, or None when it has no exception."""
    if not album:
        return None
    return load(meta_dir).get(album.strip().casefold())


def _default_meta_dir() -> Path | None:
    """MetaData/, resolved the same way config.from_env() resolves it.

    `MUSAEUS_META_DIR` and `MUSAEUS_VAULT_ROOT` arrive from settings.env,
    which is read without a shell, so "~/vault" is a literal folder named
    "~" unless it is expanded -- the second empty vault that config._expand
    exists to prevent, and the reason this uses that function rather than a
    second copy of it.

    Nothing is cached from import time: the environment can change between
    a test and a run, and the run must see the file that is there now.
    """
    explicit = os.environ.get("MUSAEUS_META_DIR", "").strip()
    if explicit:
        return _expand(explicit)
    root = os.environ.get("MUSAEUS_VAULT_ROOT", "").strip()
    return _expand(root) / "MetaData" if root else None


def _cache_key(path: Path) -> tuple[str, int, int] | None:
    """(path, mtime, size) for the cache, or None when there is no file.

    A missing file is the normal state and means no exceptions. Any other
    stat failure -- no permission on MetaData/, a parent that is not a
    directory -- must NOT read as "no exceptions": that would silently
    apply the every-word rule to the albums this file exists to protect.
    The class docstring promises the caller is never left guessing, so it
    raises.
    """
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise AlbumCaseError(f"{FILENAME} could not be read: {exc}") from exc
    return (str(path), st.st_mtime_ns, st.st_size)


_CACHE_KEY: tuple[str, int, int] | None = None
_CACHE_MAP: dict[str, str] = {}


def pinned_album(album: str) -> str | None:
    """The pinned spelling for an album, using the configured MetaData/.

    Re-reads only when the file's mtime or size changes, so a long run does
    not stat and parse the file once per row, and an edit mid-session is
    still seen by the next call.
    """
    global _CACHE_KEY, _CACHE_MAP
    if not album:
        return None
    meta_dir = _default_meta_dir()
    if meta_dir is None:
        return None
    path = meta_dir / FILENAME
    key = _cache_key(path)
    if key is None:
        _CACHE_KEY, _CACHE_MAP = None, {}
        return None
    if key != _CACHE_KEY:
        _CACHE_KEY, _CACHE_MAP = key, load(meta_dir)
    return _CACHE_MAP.get(album.strip().casefold())
