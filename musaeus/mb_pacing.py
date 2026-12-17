"""Pacing for the MusicBrainz requests the pipeline stages make.

MusicBrainz asks anonymous clients for at most one request a second, and it
still answers a burst with 503 "rate limit exceeded". mb_enrich retries such
an answer once after 5 s; the other stages give up on it and leave the row for
a later run. Half a second more on every request is cheaper than that.

Measured 2026-12-11 on a 1,000-song trial at the old 1.1 s pace: MusicBrainz
answered 20 of mb_enrich's artist searches with 503 (each logged twice), and
mb_enrich backed off 264 times. Grey asked for half a second more per request
on the same day. Maintenance scripts and pipeline stages import MB_RATE_S or use the
public mb_enrich.mb_get helper; they do not pace MusicBrainz with their own
number.
"""

from __future__ import annotations

#: Seconds to keep between MusicBrainz requests: the 1 s the service asks for,
#: plus half a second of headroom. A stage sleeps this before each request, or
#: after it, whichever its own loop does; either way no two requests go out
#: closer together than this.
MB_RATE_S = 1.6
