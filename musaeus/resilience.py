"""Shared retry and cooldown helpers for rate-limited music sites.

MusicBrainz and album fill hit the same failure shape: HTTP 429/503 with an
optional Retry-After, long pauses the run must not wait through, and a site
that stays down for many rows. Keep the parsing and timing here so both
stages handle a busy site the same way.
"""

from __future__ import annotations

import math
import time
import urllib.error
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

#: HTTP statuses that mean "busy, try again later", not "bad request".
BUSY_HTTP_CODES = frozenset({429, 503})
#: Attempts per request during an ordinary busy spell.
BUSY_ATTEMPTS = 4
RETRY_BASE_S = 2.0
RETRY_MAX_S = 30.0
#: Consecutive no-answer lookups before live lookups stop for this run,
#: followed by this many bounded probes.
OUTAGE_STOP_AFTER = 3
OUTAGE_PROBES = 2


def retry_after_seconds(exc: urllib.error.HTTPError) -> float | None:
    """The Retry-After delay on a busy response, in seconds, or None.

    Accepts both forms RFC 9110 allows: an integer number of seconds, or an
    HTTP-date. Any unparseable value falls back to the exponential delay.
    """
    headers = getattr(exc, "headers", None)
    raw = headers.get("Retry-After") if headers is not None else None
    if not raw:
        return None
    text = str(raw).strip()
    try:
        value = float(text)
    except (TypeError, ValueError):
        value = None
    if value is not None:
        return max(value, 0.0) if math.isfinite(value) else None
    try:
        when = parsedate_to_datetime(text)
    except (OverflowError, TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max((when - datetime.now(timezone.utc)).total_seconds(), 0.0)


def backoff_seconds(attempt: int, retry_after: float | None = None) -> float:
    """Wait before the next try: Retry-After when longer, else exponential."""
    delay = max(
        retry_after if retry_after is not None else 0.0,
        RETRY_BASE_S * (2**attempt),
    )
    return float(min(delay, RETRY_MAX_S))


class Cooldown:
    """A run-level deadline that stops live lookups until it passes."""

    def __init__(self) -> None:
        self._until: float | None = None

    def remaining(self) -> float:
        """Seconds left in the cooldown, 0 when none."""
        if self._until is None:
            return 0.0
        return max(self._until - time.monotonic(), 0.0)

    def start(self, seconds: float) -> None:
        """Stop live lookups for *seconds* from now."""
        self._until = time.monotonic() + max(seconds, 0.0)

    def reset(self) -> None:
        """Clear the cooldown; a new stage run starts with none."""
        self._until = None
