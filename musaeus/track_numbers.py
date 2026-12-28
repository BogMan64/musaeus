"""Whether MUSAEUS keeps track and disc numbers in the file tags.

Grey, 2026-11-27: strip them, and have the tagger stop writing them back.
Grey, 2026-12-22: that stays the default. A person who wants the numbers
answers Yes in `musaeus setup`. MusicBrainz then supplies the position of
each song on its album (mb_enrich), and the tagger writes it.

  MUSAEUS_KEEP_TRACK_NUMBERS=no   (default) numbers stay out of the tags
  MUSAEUS_KEEP_TRACK_NUMBERS=yes  numbers from MusicBrainz are written
"""

from __future__ import annotations

import os

ENV_KEY = "MUSAEUS_KEEP_TRACK_NUMBERS"
YES = "yes"
NO = "no"

_TRUTHY = {"1", "yes", "true", "on"}


def keep_track_numbers() -> bool:
    """True when the saved choice is to keep track and disc numbers."""
    return os.environ.get(ENV_KEY, "").strip().lower() in _TRUTHY
