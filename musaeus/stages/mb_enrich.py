#!/usr/bin/env python3
"""
MUSAEUS — Stage: MBEnrich
MusicBrainz metadata enrichment for CATALOGUED archive rows.

What it does:
  - Finds CATALOGUED rows where mb_enriched_at IS NULL (not yet looked up).
    Deliberately NOT `mb_artist_id IS NULL`: that re-queries every track
    MusicBrainz could not identify, on every run, for ever.
  - Queries MusicBrainz search API for artist MBID and canonical name
  - Queries MusicBrainz release API for album MBID when artist is found
  - Writes back to archive: mb_artist_id, mb_artist_name, mb_release_id
    (columns auto-added on first run via _ensure_columns)
  - Caches per-artist results in memory (avoids repeat queries)
  - Rate-limits to 1 request/second (MusicBrainz free tier requirement)
  - Logs MB_ARTIST_FOUND / MB_ARTIST_NOT_FOUND / MB_RELEASE_FOUND per file
  - dry_run() reports what would be found without any DB changes

Requirements:
  - Network access to musicbrainz.org
  - No API key required (MusicBrainz is free/open)
  - User-Agent header sent per MB guidelines

Graceful degradation:
  - Network errors → artist skipped, run continues
  - Artist not found → mb_artist_id left NULL, run continues
  - MusicBrainz rate-limit (503) → backs off 5 s and retries once

ORPHEUS equivalent: SCRIPTS/orpheus_mb_enricher.py
"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from typing import cast
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .. import discogs
from ..context import RunContext, StageResult
from ..db import (
    ensure_columns,
    mb_cache_get_artist,
    mb_cache_get_release,
    mb_cache_put_artist,
    mb_cache_put_release,
    open_mb_cache,
)
from ..net import user_agent
from ..network_policy import check as _network_check
from ..resilience import (
    BUSY_ATTEMPTS,
    BUSY_HTTP_CODES,
    OUTAGE_PROBES,
    OUTAGE_STOP_AFTER,
    RETRY_MAX_S,
    Cooldown,
    backoff_seconds,
    retry_after_seconds,
)
from .base import NO_VERIFICATION, BaseStage, VerifyResult
from .enrich import _clean_artist_for_lookup

logger = logging.getLogger(__name__)

_MB_BASE = "https://musicbrainz.org/ws/2"
#: Distinguishes "never looked up" from "looked up, not found".
#: None is a real cached answer here, so it cannot double as the
#: absent marker -- doing so would re-query every negative result.
_MISSING = object()

_RATE_LIMIT_S = 1.1  # MB requires ≤ 1 req/s for unauthenticated access
_TIMEOUT_S = 15
_COMMIT_EVERY = 50
_ARTIST_SCORE = 85  # minimum MB score to accept an artist match (0-100)

#: A long wait requested by MusicBrainz stops live lookups for this run.
_COOLDOWN = Cooldown()


# ── Column migration ──────────────────────────────────────────────────────────


def _ensure_columns(conn) -> None:  # type: ignore[type-arg]
    """Columns this stage owns. Mechanism shared via db.ensure_columns;
    the list stays here, next to the code that reads them."""
    ensure_columns(
        conn,
        (
            ("mb_artist_id", "TEXT"),
            ("mb_artist_name", "TEXT"),
            ("mb_release_id", "TEXT"),
            ("mb_enriched_at", "TEXT"),
            ("mb_enrich_tried_at", "TEXT"),
        ),
    )


def _mb_get(path: str, params: dict[str, str]) -> dict:
    """
    Perform a GET request to the MusicBrainz JSON API.

    Retries busy responses (HTTP 429/503) with exponential backoff, honouring
    Retry-After when the server sends it. Raises on other errors or when the
    attempts are exhausted.
    """
    url = f"{_MB_BASE}/{path}?{urlencode({**params, 'fmt': 'json'})}"
    req = Request(url, headers={"User-Agent": user_agent()})

    for attempt in range(BUSY_ATTEMPTS):
        remaining = _COOLDOWN.remaining()
        if remaining > 0:
            # MusicBrainz asked for more than the local cap earlier in this
            # run; a later key must not start another request during that wait.
            logger.warning(
                "[mb_enrich] MusicBrainz asked for a longer pause — %.0fs remain; "
                "leaving the lookup for a later run",
                remaining,
            )
            raise LookupUnavailable(f"MusicBrainz cooldown: {remaining:.0f}s still to wait")
        try:
            # Ask the gateway before dispatching. Under LOCAL_ONLY this raises,
            # and the attempt is recorded BEFORE raising so the broad except
            # below cannot erase the evidence -- see network_policy.py.
            _network_check(_MB_BASE)
            with urlopen(req, timeout=_TIMEOUT_S) as resp:
                data: dict = json.loads(resp.read().decode("utf-8"))
                return data
        except urllib.error.HTTPError as exc:
            if exc.code in BUSY_HTTP_CODES:
                # An oversized Retry-After must set the cooldown even on the
                # final attempt; the attempt cap only limits ordinary retries.
                retry_after = retry_after_seconds(exc)
                if retry_after is not None and retry_after > RETRY_MAX_S:
                    _COOLDOWN.start(retry_after)
                    logger.warning(
                        "[mb_enrich] MusicBrainz asked for a %.1fs wait (longer than "
                        "the %.0fs local cap) — no more live lookups for this run",
                        retry_after,
                        RETRY_MAX_S,
                    )
                    raise
            if exc.code in BUSY_HTTP_CODES and attempt < BUSY_ATTEMPTS - 1:
                retry_after = retry_after_seconds(exc)
                delay = backoff_seconds(attempt, retry_after)
                logger.warning(
                    "[mb_enrich] MusicBrainz busy (HTTP %s), retrying in %.1fs (attempt %d/%d)",
                    exc.code,
                    delay,
                    attempt + 1,
                    BUSY_ATTEMPTS - 1,
                )
                time.sleep(delay)
                continue
            raise
    return {}  # unreachable but satisfies type checker


def _same_artist(ours: str, theirs: str) -> bool:
    """True when two artist names denote the same act.

    Folded through the article transform first, so the library's storage
    form matches the natural form MusicBrainz returns ("Beatles, The" ==
    "The Beatles"), then reduced to alphanumerics so punctuation and case
    differences survive ("R.e.m" == "R.E.M.", "a-ha" == "a\u2010ha").
    Anything beyond that is a different artist.
    """

    def fold(name: str) -> str:
        natural = _clean_artist_for_lookup((name or "").strip())
        # "&" and "and" are the same word in a band name, and the two forms
        # are used interchangeably by tag sources and by MusicBrainz. Without
        # this, stripping punctuation turns "Hall & Oates" into "halloates"
        # and "Hall and Oates" into "hallandoates", and the guard rejects a
        # correct match -- the mirror-image of the bug it was added to fix.
        # Same for "+", which appears in credits like "Black Eyed Peas +
        # Shakira".
        natural = re.sub(r"\s*[&+]\s*", " and ", natural.lower())
        return re.sub(r"[^0-9a-z]+", "", natural)

    return bool(fold(ours)) and fold(ours) == fold(theirs)


class LookupUnavailable(Exception):
    """MusicBrainz gave no answer: timeout, 503, DNS, or a policy refusal.

    Distinct from "MusicBrainz answered, and has no such artist". Both used
    to arrive here as None, and the caller stamped mb_enriched_at on the
    strength of it -- so a network wobble permanently recorded a row as
    looked-up, and a poisoned entry went into the persistent cache on top.
    Measured in the 16:16 run on 2026-08-25: 32 transport failures against
    3 successes. Under the marker written earlier that day, all 32 would
    have been marked done and never asked again.

    Three states, and the schema has to carry all three:
        (mbid, name)        -- found
        None                -- asked, definitively not found  -> stamp
        LookupUnavailable   -- never asked successfully       -> leave alone
    """


def _search_artist(artist_name: str) -> tuple[str, str] | None:
    """
    Search MusicBrainz for an artist by name.

    Returns (mbid, canonical_name), or None when MusicBrainz answered and
    had no match good enough. Raises LookupUnavailable when no answer was
    obtained at all -- never conflate the two.
    """
    try:
        data = _mb_get(
            "artist",
            # NOT quote()d -- _mb_get's urlencode() encodes the whole query
            # once. Pre-encoding here sent "Dusty%20Springfield" as a literal
            # Lucene term, so every artist name containing a space matched
            # nothing at all, silently, for as long as this file existed.
            # Verified live 2026-08-23: single-word names ("Abba", "Cher")
            # resolved; "Dusty Springfield" returned None, and did so again
            # the moment the encoding was removed -- as a match.
            # Searched in MusicBrainz's natural form, not the library's
            # storage form. MUSAEUS files "The Stooges" as "Stooges, The";
            # MusicBrainz has never heard of that, so the query returned no
            # match and the row was cached as "no such artist" -- FOREVER.
            #
            # Measured on mb_cache.db 2026-08-29: 376 of 839 cached misses
            # (45%) are in `X, The` form, and **0 of 2,158 successes are**.
            # Not one article-suffix lookup has ever succeeded. Confirmed
            # live the same day: 'Stooges, The' -> no match, 'The Stooges'
            # -> 794c6bf2. Same for The Crickets and The Pogues.
            #
            # `_clean_artist_for_lookup` already existed and already did
            # this correctly -- `_same_artist` has been folding through it
            # to ACCEPT results all along. It was simply never applied to
            # the query it was written for.
            {"query": f'artist:"{_clean_artist_for_lookup(artist_name)}"', "limit": "3"},
        )
    except Exception as exc:
        # Was `return None`, which the caller could not tell apart from a
        # genuine miss.
        logger.warning("[mb_enrich] artist search error for %r: %s", artist_name, exc)
        raise LookupUnavailable(str(exc)) from exc

    artists = data.get("artists", [])
    for artist in artists:
        score = int(artist.get("score", 0))
        if score < _ARTIST_SCORE:
            continue
        # Score alone is not identity. MusicBrainz will score a containing
        # name at 100 -- measured 2026-08-23 against the live vault, where
        # this wrote 27 wrong MBIDs before it was caught:
        #     "Red"            -> Red Hot Chili Peppers
        #     "Little Feat"    -> Little Richard
        #     "Dion"           -> Celine Dion
        #     "Jan & Dean"     -> Jan Arnald
        # Each was then stamped mb_enriched_at, so it would never have been
        # revisited. The name has to actually agree.
        if _same_artist(artist_name, artist.get("name", "")):
            return artist["id"], artist["name"]
        logger.debug(
            "[mb_enrich] rejecting %r for %r (score %d, different artist)",
            artist.get("name"),
            artist_name,
            score,
        )

    return None


def _lucene_quote(text: str) -> str:
    """Text safe inside a quoted MusicBrainz (Lucene) phrase."""
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _search_release(artist_mbid: str, album_name: str) -> str | None:
    """
    Search MusicBrainz for a release by artist MBID + album title.
    Returns release MBID or None (none found). Raises LookupUnavailable when
    MusicBrainz could not be asked: an outage is not "no release".

    Review of slice C, finding 1: the query said artist:"<MBID>", but
    `artist` is the credited NAME; the artist id field is `arid`. No release
    was ever found (0 of 10,713 lookups on the live vault).
    """
    if not album_name:
        return None
    try:
        data = _mb_get(
            "release",
            {
                # Not quote()d, for the same reason as _search_artist above.
                # A quote in the album name is escaped for the query syntax:
                # 'Music From "Fiddler on the Roof"' was refused as a bad query.
                "query": f'arid:{artist_mbid} AND release:"{_lucene_quote(album_name)}"',
                "limit": "1",
            },
        )
    except urllib.error.HTTPError as exc:
        if 400 <= exc.code < 500 and exc.code not in (401, 403, 429):
            # MusicBrainz answered: it will not find this (a query it cannot
            # parse -- an album name with a quote, say). An answer, not an
            # outage, or the row stays open for ever (pre-merge review of #170).
            # 401/403 are auth/policy failures, not proof the album is absent;
            # they must not be cached as a permanent miss.
            logger.info("[mb_enrich] release search refused (%s) for %r", exc.code, album_name)
            return None
        raise LookupUnavailable(str(exc)) from exc
    except Exception as exc:
        logger.warning(
            "[mb_enrich] release search error for mbid=%s album=%r: %s",
            artist_mbid,
            album_name,
            exc,
        )
        raise LookupUnavailable(str(exc)) from exc

    releases = data.get("releases", [])
    if releases:
        score = int(releases[0].get("score", 0))
        if score >= 70:
            release_id: str = releases[0]["id"]
            return release_id
    return None


# ── Stage ─────────────────────────────────────────────────────────────────────


class MBEnrichStage(BaseStage):
    """
    MBEnrich — MusicBrainz artist + release MBID lookup for CATALOGUED files.
    """

    NAME = "mb_enrich"

    # ── Validate ──────────────────────────────────────────────────────────────

    def validate(self, ctx: RunContext) -> None:
        # Connectivity is no longer checked here as a hard failure (2026-08-17):
        # this stage joined DEFAULT_PIPELINE's default-on chain, and a network
        # hiccup must never block or fail the whole run -- matches EnrichStage's
        # existing graceful-degradation pattern (missing API key -> warn +
        # no-op, not a StageError). The actual connectivity check now lives in
        # _enrich() itself, where a real StageResult can be returned instead of
        # raising. See _enrich()'s early-return block below.

        # Count work to do (columns may not exist yet — use try/except)
        try:
            count = ctx.conn.execute(
                "SELECT COUNT(*) FROM archive "
                "WHERE status='CATALOGUED' AND mb_enriched_at IS NULL "
                "AND artist IS NOT NULL AND trim(artist) != ''"
            ).fetchone()[0]
        except Exception:
            count = ctx.conn.execute(
                "SELECT COUNT(*) FROM archive "
                "WHERE status='CATALOGUED' "
                "AND artist IS NOT NULL AND trim(artist) != ''"
            ).fetchone()[0]

        logger.info("[mb_enrich] %d track(s) need MusicBrainz enrichment", count)

    # ── Shared logic ──────────────────────────────────────────────────────────

    def _enrich(self, ctx: RunContext, dry_run: bool) -> StageResult:
        result = self._make_result(dry_run=dry_run)
        # A cooldown from an earlier stage run must not follow the operator
        # into this one; it lasts for one run.
        _COOLDOWN.reset()
        # Stamping a not-found row would otherwise be a one-way door: an
        # artist MusicBrainz cannot identify today stays unqueried for
        # ever, even after canon work corrects the name that failed. Same
        # escape hatch the other resumable stages carry.
        force: bool = bool(ctx.get("mb_enrich_force", False))
        if force:
            result.notes.append("force: re-querying rows already looked up")

        # Graceful degradation (2026-08-17, matches EnrichStage's missing-
        # API-key pattern): a single lightweight connectivity probe before
        # doing any real work. Unreachable -> skip and report, never fail
        # the stage/run over it. Real per-request failures further down are
        # already caught individually (_search_artist/_search_release) and
        # skip that one artist/release without aborting the rest.
        # Through the gateway like every other request, and never in a dry
        # run, which asks nothing (review of slice C, finding 4: this probe
        # went out under LOCAL_ONLY, unseen).
        if not dry_run:
            try:
                _network_check("https://musicbrainz.org/")
                req = Request(
                    "https://musicbrainz.org/",
                    headers={"User-Agent": user_agent()},
                    method="HEAD",
                )
                urlopen(req, timeout=5)
            except Exception as exc:
                result.notes.append(
                    f"MusicBrainz not reachable — skipping mb_enrich this run. ({exc})"
                )
                ctx.record_stage(result)
                return result

        if not dry_run:
            _ensure_columns(ctx.conn)

        # Fetch rows that need enrichment
        try:
            rows = ctx.conn.execute(
                """
                SELECT file_path, artist, album
                FROM archive
                WHERE status = 'CATALOGUED'
                  AND (mb_enriched_at IS NULL OR :force)
                  AND artist IS NOT NULL AND trim(artist) != ''
                ORDER BY CASE WHEN mb_enrich_tried_at IS NULL
                                OR mb_enrich_tried_at = '' THEN 0 ELSE 1 END,
                         mb_enrich_tried_at,
                         artist, album
                """,
                {"force": 1 if force else 0},
            ).fetchall()
        except Exception:
            # Before the first real run after upgrade, mb_enrich_tried_at does
            # not exist yet and a dry run never adds columns. Keep the
            # pending-row rule and force behavior, with the old ordering
            # (CodeRabbit on #392).
            try:
                rows = ctx.conn.execute(
                    """
                    SELECT file_path, artist, album
                    FROM archive
                    WHERE status = 'CATALOGUED'
                      AND (mb_enriched_at IS NULL OR :force)
                      AND artist IS NOT NULL AND trim(artist) != ''
                    ORDER BY artist, album
                    """,
                    {"force": 1 if force else 0},
                ).fetchall()
            except Exception:
                # mb_enriched_at does not exist either: a catalogue that has
                # never run mb_enrich, so every catalogued row is pending.
                rows = ctx.conn.execute(
                    """
                    SELECT file_path, artist, album
                    FROM archive
                    WHERE status = 'CATALOGUED'
                      AND artist IS NOT NULL AND trim(artist) != ''
                    ORDER BY artist, album
                    """
                ).fetchall()

        total_pending = len(rows)
        limit = int(ctx.get("mb_enrich_limit", 0) or 0)
        if limit > 0 and total_pending > limit:
            rows = rows[:limit]

        # Persistent across runs. The dicts below stay as the in-run layer;
        # this is what stops every batch re-asking MusicBrainz about the
        # same artists. musaeus.db is wiped between batches, so the cache
        # lives beside the hash index instead.
        try:
            mb_cache = open_mb_cache(ctx.config.mb_cache_path)
        except Exception as exc:  # a cache failure must not stop enrichment
            logger.warning("[mb_enrich] persistent cache unavailable: %s", exc)
            mb_cache = None

        # Per-artist cache: artist_lower → (mbid, mb_name) | None
        artist_cache: dict[str, tuple[str, str] | None] = {}
        # Per-artist+album cache: (artist_mbid, album_lower) → release_mbid | None
        release_cache: dict[tuple[str, str], str | None] = {}
        release_unasked: set[tuple[str, str]] = set()  # MusicBrainz down for these, this run

        cache_hits = 0
        unavailable = 0
        found_artists = 0
        found_releases = 0
        not_found = 0
        would_query_artists: set[str] = set()
        artist_unavailable: set[str] = set()  # failed this run: do not retry every track
        consecutive_unavailable = 0
        outage_mode = False
        outage_probes_left = 0
        outage_stopped = False
        deferred_rows = 0

        now = datetime.now(tz=timezone.utc).isoformat(timespec="seconds")

        def mark_tried(path: str) -> None:
            """Record that a live lookup was attempted for *path*.

            Rows skipped because the outage budget ran out are deliberately
            NOT marked: they come first on the next pass, so later live keys
            get a chance without raising the per-run outage bound. Microseconds
            keep rows attempted in one pass ordered for the next turn.
            """
            if dry_run:
                return
            tried_at = datetime.now(tz=timezone.utc).isoformat(timespec="microseconds")
            ctx.conn.execute(
                "UPDATE archive SET mb_enrich_tried_at=? WHERE file_path=?",
                (tried_at, path),
            )

        for row in rows:
            result.files_processed += 1
            fp = row["file_path"]
            artist = (row["artist"] or "").strip()
            album = (row["album"] or "").strip()
            artist_lower = artist.lower()

            # ── Artist lookup ──────────────────────────────────────────────
            if artist_lower not in artist_cache:
                if dry_run:
                    # FIXED 2026-08-18: dry_run must not make the real
                    # network call at all (previously only the DB write
                    # was gated). Not populating artist_cache here is
                    # deliberate -- the release lookup below is naturally
                    # never reached for an uncached artist, since this
                    # branch always continues past it.
                    would_query_artists.add(artist_lower)
                    result.files_skipped += 1
                    continue
                if artist_lower in artist_unavailable:
                    # Already got no answer for this artist earlier in this
                    # run. Asking again for every track would burn a full
                    # outage backoff per song while MusicBrainz is down.
                    result.files_skipped += 1
                    continue
                cached: object = _MISSING
                if mb_cache is not None:
                    try:
                        cached = mb_cache_get_artist(mb_cache, artist_lower)
                    except KeyError:
                        cached = _MISSING
                    except Exception as exc:
                        logger.debug("[mb_enrich] cache read failed: %s", exc)
                if cached is not _MISSING:
                    # Narrowed by the sentinel check: anything that is not
                    # _MISSING came from the cache as the pair this map holds.
                    artist_cache[artist_lower] = cast("tuple[str, str] | None", cached)
                    cache_hits += 1
                else:
                    if _COOLDOWN.remaining() > 0:
                        # MusicBrainz asked for a long pause earlier in this
                        # run: defer the row unmarked so a later run asks it.
                        outage_stopped = True
                        deferred_rows += 1
                        result.files_skipped += 1
                        continue
                    if outage_mode:
                        if outage_probes_left <= 0:
                            outage_stopped = True
                            deferred_rows += 1
                            result.files_skipped += 1
                            continue
                        outage_probes_left -= 1
                    mark_tried(fp)
                    time.sleep(_RATE_LIMIT_S)
                    try:
                        match = _search_artist(artist)
                    except LookupUnavailable as exc:
                        # No answer, so nothing is known and nothing may be
                        # recorded: not the marker, and above all not the
                        # persistent cache, which would carry the mistake
                        # into every future run. The row keeps
                        # mb_enriched_at NULL and is retried next batch --
                        # the one case where re-querying IS the right call.
                        unavailable += 1
                        result.files_skipped += 1
                        artist_unavailable.add(artist_lower)
                        consecutive_unavailable += 1
                        logger.warning(
                            "[mb_enrich] no answer for %r (%s) -- left for a later run",
                            artist,
                            exc,
                        )
                        if _COOLDOWN.remaining() > 0:
                            outage_stopped = True
                        if not outage_mode and consecutive_unavailable >= OUTAGE_STOP_AFTER:
                            outage_mode = True
                            outage_probes_left = OUTAGE_PROBES
                            logger.warning(
                                "[mb_enrich] %d consecutive MusicBrainz failures — using "
                                "cached answers and trying %d more distinct key(s) before "
                                "stopping live lookups for this run",
                                consecutive_unavailable,
                                OUTAGE_PROBES,
                            )
                        continue
                    consecutive_unavailable = 0
                    outage_mode = False
                    outage_probes_left = 0
                    artist_cache[artist_lower] = match
                    if mb_cache is not None:
                        try:
                            mb_cache_put_artist(mb_cache, artist_lower, match)
                        except Exception as exc:
                            logger.debug("[mb_enrich] cache write failed: %s", exc)
                    # Logged here rather than after the cache branch: `match`
                    # is only bound on this path, and reading it after a
                    # cache HIT used whatever the previous iteration left in
                    # it -- or raised NameError on the very first row.
                    if match:
                        logger.info(
                            "[mb_enrich] artist found: %r → %r  mbid=%s",
                            artist,
                            match[1],
                            match[0],
                        )
                    else:
                        logger.debug("[mb_enrich] artist not found: %r", artist)

            artist_match = artist_cache[artist_lower]

            if artist_match is None:
                not_found += 1
                result.files_skipped += 1
                if not dry_run:
                    # Stamp the row even though nothing was found. The
                    # marker records that the LOOKUP HAPPENED, not that it
                    # succeeded -- those are different facts, and only the
                    # first is a reason not to repeat the work.
                    #
                    # Without this, a track MusicBrainz cannot identify
                    # keeps every mb_ column NULL and is re-queried on every
                    # run for ever, at a rate-limited second plus 503
                    # backoffs each. On the live vault that is 2,328 of
                    # 10,873 rows, asked again every single batch.
                    ctx.conn.execute(
                        "UPDATE archive SET mb_enriched_at=? WHERE file_path=?",
                        (now, fp),
                    )
                    ctx.log_event(
                        "MB_ARTIST_NOT_FOUND",
                        file_path=fp,
                        stage=self.NAME,
                        note=f"artist={artist!r}",
                    )
                continue

            mb_artist_id, mb_artist_name = artist_match
            found_artists += 1

            # ── Release lookup ─────────────────────────────────────────────
            release_key = (mb_artist_id, album.lower())
            release_asked = release_key not in release_unasked
            if album and release_asked and release_key not in release_cache:
                cached_release: object = _MISSING
                # --force asks MusicBrainz again: a cached answer must not
                # satisfy a forced release refresh.
                if mb_cache is not None and not force:
                    try:
                        cached_release = mb_cache_get_release(mb_cache, mb_artist_id, album.lower())
                    except KeyError:
                        cached_release = _MISSING
                    except Exception as exc:
                        logger.debug("[mb_enrich] release cache read failed: %s", exc)
                if cached_release is not _MISSING:
                    release_cache[release_key] = cast("str | None", cached_release)
                elif _COOLDOWN.remaining() > 0:
                    # Long wait requested earlier this run: keep the artist,
                    # leave the row open, and make no live release lookup.
                    outage_stopped = True
                    release_asked = False
                    release_unasked.add(release_key)
                elif outage_mode and outage_probes_left <= 0:
                    # Outage budget spent: keep the artist, leave the row
                    # open for a later run, and do not query the network.
                    # The row is counted as deferred after the update below,
                    # so tracks sharing this album key are counted too.
                    outage_stopped = True
                    release_asked = False
                    release_unasked.add(release_key)
                else:
                    if outage_mode:
                        outage_probes_left -= 1
                    mark_tried(fp)
                    time.sleep(_RATE_LIMIT_S)
                    try:
                        mb_release_id = _search_release(mb_artist_id, album)
                    except LookupUnavailable:
                        # Not asked: the artist is kept but the row is left open,
                        # so the release is asked again next run (review of slice
                        # C, finding 1 -- it was stamped closed for good). Not
                        # asked again this run either: one outage cost a timeout
                        # per track of the album (pre-merge review of #170).
                        release_asked = False
                        release_unasked.add(release_key)
                        mb_release_id = None
                        consecutive_unavailable += 1
                        if _COOLDOWN.remaining() > 0:
                            outage_stopped = True
                        if not outage_mode and consecutive_unavailable >= OUTAGE_STOP_AFTER:
                            outage_mode = True
                            outage_probes_left = OUTAGE_PROBES
                            logger.warning(
                                "[mb_enrich] %d consecutive MusicBrainz failures — using "
                                "cached answers and trying %d more distinct key(s) before "
                                "stopping live lookups for this run",
                                consecutive_unavailable,
                                OUTAGE_PROBES,
                            )
                    else:
                        consecutive_unavailable = 0
                        outage_mode = False
                        outage_probes_left = 0
                        release_cache[release_key] = mb_release_id
                        if mb_cache is not None:
                            try:
                                mb_cache_put_release(
                                    mb_cache, mb_artist_id, album.lower(), mb_release_id
                                )
                            except Exception as exc:
                                logger.debug("[mb_enrich] release cache write failed: %s", exc)
                        if mb_release_id:
                            logger.info("[mb_enrich] release found: %r → %s", album, mb_release_id)
            if release_asked:
                mb_release_id = release_cache.get(release_key) if album else None
            else:
                mb_release_id = None  # not the previous row's (final pre-merge review)

            if mb_release_id:
                found_releases += 1

            result.files_changed += 1

            if not dry_run:
                ctx.conn.execute(
                    """
                    UPDATE archive
                       SET mb_artist_id=?,
                           mb_artist_name=?,
                           mb_release_id=CASE WHEN ? THEN ? ELSE mb_release_id END,
                           mb_enriched_at=?
                     WHERE file_path=?
                    """,
                    (
                        mb_artist_id,
                        mb_artist_name,
                        # Not asked (an outage): a release id already known is
                        # kept, not overwritten with NULL (pre-merge review of
                        # #170, --force).
                        1 if release_asked else 0,
                        mb_release_id,
                        now if release_asked else None,
                        fp,
                    ),
                )
                ctx.log_event(
                    "MB_ARTIST_FOUND",
                    file_path=fp,
                    new_value=mb_artist_id,
                    stage=self.NAME,
                    note=f"name={mb_artist_name!r} release={mb_release_id}",
                )

            if album and not release_asked:
                # Release not asked because MusicBrainz was unavailable or
                # the outage budget was spent; this includes later tracks
                # sharing a release key already suppressed in release_unasked.
                deferred_rows += 1

            if result.files_processed % _COMMIT_EVERY == 0 and not dry_run:
                ctx.conn.commit()
                logger.info("[mb_enrich] checkpoint %d", result.files_processed)

        self._discogs_fallback(ctx, result, dry_run)

        prefix = "Would enrich" if dry_run else "Enriched"
        result.notes.append(f"{prefix} {found_artists} artist(s) with MusicBrainz MBID.")
        if found_releases:
            result.notes.append(f"  {found_releases} release MBID(s) found.")
        if not_found:
            result.notes.append(f"  {not_found} artist(s) not found on MusicBrainz.")
        if unavailable:
            # Deferred, not decided. Said plainly because the old code
            # reported errors=0 here while marking these rows done.
            result.notes.append(
                f"  {unavailable} artist(s) got NO ANSWER (network/timeout/503) — "
                f"not marked, will be retried on the next run."
            )
        if would_query_artists:
            result.notes.append(
                f"  {len(would_query_artists)} artist(s) would be queried via "
                f"MusicBrainz in a real run — not looked up now, dry-run makes "
                f"no network calls."
            )
        if limit > 0 and total_pending > len(rows):
            result.notes.append(
                f"  limit: selected {len(rows)} of {total_pending} pending row(s); "
                f"processed {result.files_processed}. The rest are left for a later run."
            )
        if outage_stopped:
            result.notes.append(
                f"  stopped live MusicBrainz lookups after {consecutive_unavailable} "
                f"consecutive failure(s) — {deferred_rows} row(s) left for a later run."
            )

        ctx.record_stage(result)
        return result

    # ── Dry run / Run ─────────────────────────────────────────────────────────

    def dry_run(self, ctx: RunContext) -> StageResult:
        return self._enrich(ctx, dry_run=True)

    def _discogs_fallback(self, ctx: RunContext, result: StageResult, dry_run: bool) -> None:
        """Try Discogs for artists MusicBrainz already asked about and
        could not identify. See musaeus/discogs.py's module docstring for
        the full reasoning; this is deliberately a SEPARATE pass over its
        own row selection rather than woven into the loop above --
        selection here is "MB checked, MB failed, Discogs never checked",
        which is a genuinely different set of rows from "MB never
        checked", and keeping the two loops apart means neither can
        silently break the other's caching.

        No per-run budget, unlike CorruptStage's decode discovery or
        deep_scan: measured against the live backlog 2026-09-03, 499
        never-Discogs-checked rows at the 1.1 s rate limit is ~9 minutes,
        not hours, and this loop only ever processes the subset the MB
        loop above already touched -- it cannot grow unbounded on its
        own. If Discogs's own backlog ever does grow large on its own
        (independent of MB's), a budget would be the right next step.
        """
        consumer_key = getattr(ctx.config, "discogs_consumer_key", None)
        consumer_secret = getattr(ctx.config, "discogs_consumer_secret", None)
        if not (consumer_key and consumer_secret):
            return  # optional; silently a no-op when not configured

        if not dry_run:
            ensure_columns(
                ctx.conn,
                (
                    ("discogs_artist_id", "TEXT"),
                    ("discogs_artist_name", "TEXT"),
                    ("discogs_checked_at", "TEXT"),
                ),
            )

        try:
            rows = ctx.conn.execute(
                """
                SELECT DISTINCT artist FROM archive
                WHERE status = 'CATALOGUED'
                  AND mb_enriched_at IS NOT NULL
                  AND (mb_artist_id IS NULL OR mb_artist_id = '')
                  AND (discogs_checked_at IS NULL OR discogs_checked_at = '')
                  AND artist IS NOT NULL AND trim(artist) != ''
                ORDER BY artist
                """
            ).fetchall()
        except Exception:
            # discogs_checked_at doesn't exist yet -- the realistic case
            # right after this feature is deployed: mb_enrich has already
            # run for real (mb_artist_id exists), but no run has added
            # this stage's own columns yet. Same shape as the main loop's
            # own fallback a few lines above -- a dry run must still say
            # something useful rather than silently reporting nothing.
            try:
                rows = ctx.conn.execute(
                    """
                    SELECT DISTINCT artist FROM archive
                    WHERE status = 'CATALOGUED'
                      AND mb_enriched_at IS NOT NULL
                      AND (mb_artist_id IS NULL OR mb_artist_id = '')
                      AND artist IS NOT NULL AND trim(artist) != ''
                    ORDER BY artist
                    """
                ).fetchall()
            except Exception:
                # mb_artist_id/mb_enriched_at do not exist either -- a
                # database that has never run mb_enrich at all. Nothing
                # to fall back for; the main MB loop's own dry-run note
                # already covers this database's state.
                return

        if not rows:
            return

        if dry_run:
            result.notes.append(
                f"  {len(rows)} artist(s) not on MusicBrainz would be tried on "
                f"Discogs in a real run."
            )
            return

        from datetime import datetime, timezone

        found = 0
        not_found = 0
        unavailable = 0
        for row in rows:
            artist = (row["artist"] or "").strip()
            time.sleep(discogs.RATE_LIMIT_S)
            try:
                match = discogs.search_artist(artist, consumer_key, consumer_secret)
            except discogs.LookupUnavailable as exc:
                unavailable += 1
                logger.warning("[mb_enrich] discogs: no answer for %r (%s)", artist, exc)
                continue

            now = datetime.now(tz=timezone.utc).isoformat(timespec="seconds")
            if match:
                discogs_id, discogs_name = match
                found += 1
                ctx.conn.execute(
                    "UPDATE archive SET discogs_artist_id=?, discogs_artist_name=?, "
                    "discogs_checked_at=? WHERE artist=? AND status='CATALOGUED'",
                    (discogs_id, discogs_name, now, artist),
                )
                ctx.log_event(
                    "DISCOGS_ARTIST_FOUND",
                    stage=self.NAME,
                    note=f"artist={artist!r} discogs_id={discogs_id} name={discogs_name!r}",
                )
                logger.info(
                    "[mb_enrich] discogs found: %r -> %r  id=%s", artist, discogs_name, discogs_id
                )
            else:
                not_found += 1
                # Stamped even on a miss, same reasoning as MB's own
                # not-found stamp above: the marker records that the
                # lookup happened, and its absence is what re-queries an
                # artist forever.
                ctx.conn.execute(
                    "UPDATE archive SET discogs_checked_at=? "
                    "WHERE artist=? AND status='CATALOGUED'",
                    (now, artist),
                )
                ctx.log_event(
                    "DISCOGS_ARTIST_NOT_FOUND",
                    stage=self.NAME,
                    note=f"artist={artist!r}",
                )
            ctx.conn.commit()

        if found:
            result.notes.append(
                f"  {found} artist(s) found on Discogs after MusicBrainz missed them."
            )
        if not_found:
            result.notes.append(f"  {not_found} artist(s) not found on Discogs either.")
        if unavailable:
            result.notes.append(
                f"  {unavailable} artist(s) got no answer from Discogs — retried next run."
            )

    def verify_effect(self, ctx: RunContext, result: StageResult) -> VerifyResult:
        """A row recorded as MB-matched must carry the identifier.

        MB_ARTIST_FOUND is logged when a lookup succeeds; the MBID is
        written separately. An event without an id means the identity was
        found and then lost, which is worse than not looking: the row
        reads enriched and nothing will re-try it.
        """
        cols = {r[1] for r in ctx.conn.execute("PRAGMA table_info(archive)")}
        if "mb_artist_id" not in cols:
            return NO_VERIFICATION
        rows = ctx.conn.execute(
            """
            SELECT a.file_path, a.mb_artist_id FROM archive a
              JOIN events e ON e.file_path = a.file_path
             WHERE e.run_id = ? AND e.event_type IN ('MB_ARTIST_FOUND')
             ORDER BY e.id DESC LIMIT 10
            """,
            (ctx.run_id,),
        ).fetchall()
        if not rows:
            return []
        blank = [Path(r["file_path"]).name for r in rows if not (r["mb_artist_id"] or "").strip()]
        if not blank:
            return []
        return [
            f"{len(blank)} of {len(rows)} row(s) recorded an MB match but carry "
            f"no mb_artist_id: {', '.join(blank[:3])}"
        ]

    def run(self, ctx: RunContext) -> StageResult:
        return self._enrich(ctx, dry_run=False)
