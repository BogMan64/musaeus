"""What the duplicate resolver does with a copy it does not keep.

`musaeus setup` writes this choice to settings.env:

  trash   move the copy to the system trash (the default)
  review  leave every copy in place and park pending groups for review in
          the desktop app

MUSAEUS never deletes a copy in either mode.
"""

from __future__ import annotations

import os

ENV_KEY = "MUSAEUS_DUPLICATE_HANDLING"
TRASH = "trash"
REVIEW = "review"


def duplicate_handling() -> str:
    """The saved handling, or `trash` for an unset or unknown value."""
    value = os.environ.get(ENV_KEY, "").strip().lower()
    return value if value in (TRASH, REVIEW) else TRASH
