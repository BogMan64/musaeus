#!/usr/bin/env python3
"""
MUSAEUS — turning a knock-off into a wanted-list line for TuneMyMusic.

Why this exists
----------------
The three title-credit patterns that flag a track as junk in
tribute_quarantine.py -- "in the style of X", "originally performed by
X", "made famous by X" -- usually NAME the real artist in the process of
describing the fake one. "Midnight Cruiser [In the Style of Steely Dan]"
is simultaneously evidence the track is a knock-off AND a pointer to the
genuine recording it is standing in for.

Built by hand once, 2026-09-02, as a one-off export (MUSAEUS_WANTED_LIST.txt
on the Desktop) after Grey asked for it verbally. He asked the next day
for it to happen automatically -- this is that, wired into
TributeQuarantineStage so every quarantine run produces its own
TuneMyMusic-ready file alongside the existing manifest, rather than
someone remembering to run a script by hand.

The "already owned" check is what makes this worth building at all.
Measured against the library 2026-09-02: 18 credited knock-offs, 6
already owned properly -- pasting the naive list into TuneMyMusic would
have re-acquired 6 records already on file. Skipping that check would
turn a useful export into one that quietly wastes a third of its own
entries.

What this deliberately does NOT do
-----------------------------------
It does not decide whether a track IS a knock-off -- that judgement stays
in tribute_quarantine.is_junk. This only extracts a NAME from a title
that has already been flagged, and reports whether that name is
already owned. Nine of the eleven credit-extraction false starts in this
project have come from being too eager (an earlier draft's title
stripper caught "Cover Version" and "Backing Track" as artist names) --
so the credit patterns here are the exact three phrases already proven
against the live library, not a broader guess.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable

from .brackets import CLOSE, OPEN, strip_bracketed

#: The three phrases that both flag a knock-off AND name the original.
#: Verified against the live library 2026-09-02: these three, and only
#: these three, produced zero false positives across 21 extractions --
#: see feedback_no_knockoff_artists.md. A broader pattern (e.g. any
#: trailing parenthetical) is exactly what produced "Cover Version" and
#: "Backing Track" as fake artist names in an earlier draft.
_CREDIT_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"in the style of ([^)\]}]+)", re.IGNORECASE),
    re.compile(r"originally performed by ([^)\]}]+)", re.IGNORECASE),
    re.compile(r"(?:as )?made famous by[ \-]+([^)\]}]+)", re.IGNORECASE),
    re.compile(r"(?:as )?made popular by[ \-]+([^)\]}]+)", re.IGNORECASE),
]

#: Trailing markup that survives bracket-stripping because it uses a
#: dash rather than a bracket -- "Song - Sound-A-Like As Made Famous By
#: X" -- plus the karaoke/instrumental labels the credit patterns above
#: leave behind once the credited name is removed.
_TRAILING_MARKUP_RE = re.compile(r"\s*-\s*(sound-?a-?like|karaoke|instrumental).*", re.IGNORECASE)


def extract_credited_artist(title: str) -> str | None:
    """The real artist named inside a knock-off's own title, or None.

    >>> extract_credited_artist("Midnight Cruiser [In the Style of Steely Dan]")
    'Steely Dan'
    >>> extract_credited_artist("Just a Regular Song")
    """
    for pattern in _CREDIT_PATTERNS:
        m = pattern.search(title or "")
        if m:
            name = m.group(1).strip(" .]")
            name = re.sub(r"\s*[-–]\s*$", "", name)
            return name or None
    return None


#: Words of an edition label, never of a song list: "(Live/Edit)", "- Single Version/Edit".
VERSION_LABEL_RE = re.compile(
    r"\b(?:live|edit|version|mix|remaster\w*|mono|stereo|single|re-?record\w*|demo|acoustic)\b",
    re.IGNORECASE,
)
_SONG_LIST_RE = re.compile(r"[/;]")
#: Text just after the word "Medley" is its song list, even a song named "Live And Let Die".
_AFTER_MEDLEY_RE = re.compile(r"\bmedley\W*$", re.IGNORECASE)


def _is_label_only(text: str) -> bool:
    """Every part is label words and numbers only: "Live/Edit", "Single Version / Mono"."""
    return all(
        not re.sub(r"[\W\d_]+", "", VERSION_LABEL_RE.sub("", p)) for p in re.split(r"[/;]", text)
    )


def strip_label_suffix(title: str) -> str:
    """The title without an edition label after its last " - ": "Song - Live/Edit"."""
    head, sep, tail = (title or "").rpartition(" - ")
    return (
        head
        if sep
        and VERSION_LABEL_RE.search(tail)
        and (_is_label_only(tail) or not _AFTER_MEDLEY_RE.search(head))
        else title or ""
    )


def medley_songs(title: str) -> list[str]:
    """The songs a medley's title names.

    >>> medley_songs("Medley: Little Sister / Get Back (August 12 - Midnight Show)")
    ['Little Sister', 'Get Back']
    >>> medley_songs("Medley (Little Sister / Get Back)")
    ['Little Sister', 'Get Back']
    >>> medley_songs("Little Sister / Get Back Medley")
    ['Little Sister', 'Get Back']
    >>> medley_songs("Cape Breton Medley")
    []
    """
    t = title or ""
    # A bracket holding the song list, not a label (CodeRabbit, review of #271).
    lists = [m.group(1) for m in re.finditer(rf"[{OPEN}]([^{OPEN}{CLOSE}]*)[{CLOSE}]", t)
             if _SONG_LIST_RE.search(m.group(1)) and not _is_label_only(m.group(1))
             and (_AFTER_MEDLEY_RE.search(t[: m.start()]) or not VERSION_LABEL_RE.search(m.group(1)))]  # fmt: skip
    t = lists[0] if lists else strip_label_suffix(strip_bracketed(t))
    trailing = re.search(r"\s*\bmedley\s*$", t, re.IGNORECASE)
    if trailing:
        # "Little Sister / Get Back Medley" names its songs; "Cape Breton Medley" does not.
        t = t[: trailing.start()] if _SONG_LIST_RE.search(t) else ""
    t = re.sub(r"^.*?\bmedley\b\s*[:-]?\s*", "", t, flags=re.IGNORECASE)
    return [p.strip(" :-") for p in re.split(r"\s*[/;]\s*", t) if p.strip(" :-")]


def clean_title(title: str) -> str:
    """The song title with the knock-off's own markup removed.

    >>> clean_title("Midnight Cruiser [In the Style of Steely Dan]")
    'Midnight Cruiser'
    >>> clean_title("Nuthin' But a G Thang - Sound-a-Like As Made Famous By - Dr. Dre")
    "Nuthin' But a G Thang"
    """
    t = strip_bracketed(title or "")
    t = _TRAILING_MARKUP_RE.sub("", t)
    return t.strip(" -")


def already_owned(
    conn: sqlite3.Connection,
    artist: str,
    title: str,
    exclude_path: str | None = None,
    exclude_paths: Iterable[str] = (),
) -> bool:
    """True when a CATALOGUED row OTHER THAN exclude_path carries this
    artist and title.

    A prefix LIKE match, not exact -- real-world variance in remaster
    tags and punctuation means an exact match under-counts what is
    genuinely already owned. The prefix length (14 chars) is the same
    figure measured against the live library 2026-09-02 that correctly
    matched all 6 already-owned cases with no false matches in that run.

    `exclude_path` exists because the caller is usually asking about a file
    that is ITSELF in the archive (P1-1). A CATALOGUED row whose audio_hash
    went NULL is re-hashed by sentinel; if it now fails to decode, the tags
    read off that same file match its own row, "already owned" returns True,
    and nothing is written. The worst case there is a library master that
    has gone bad -- exactly the case the wanted list exists for, and the one
    it silently dropped. Excluded by file_path rather than rowid because
    that is what the caller holds at that point.

    `exclude_paths` is the same exclusion for a batch: TributeQuarantine asks
    about the original a knock-off names while the knock-off itself is still
    CATALOGUED. One deleted row can otherwise make its own wanted line
    disappear -- and a second knock-off of the same song could vouch for the
    first. Every row the caller is about to delete is excluded.
    """
    if not artist or not title:
        return False
    sql = """
        SELECT 1 FROM archive
         WHERE status = 'CATALOGUED'
           AND lower(artist) LIKE ?
           AND lower(title) LIKE ?
    """
    params: list[str] = [f"%{artist.lower()[:14]}%", f"%{title.lower()[:14]}%"]
    excluded = {str(path) for path in exclude_paths}
    if exclude_path:
        excluded.add(str(exclude_path))
    if excluded:
        sql += "   AND file_path NOT IN (" + ",".join("?" * len(excluded)) + ")\n"
        params.extend(sorted(excluded))
    row = conn.execute(sql + " LIMIT 1", params).fetchone()
    return row is not None


def owned_pairs_batch(
    conn: sqlite3.Connection,
    pairs: Iterable[tuple[str, str]],
    exclude_paths: Iterable[str] = (),
) -> set[tuple[str, str]]:
    """Return the set of input (artist, title) pairs already owned, in one query.

    Same prefix LIKE matching as `already_owned`, but a single SQL statement
    for the whole batch instead of one query per pair (CodeRabbit, #368).
    Comparison is case-insensitive on both sides. Returns the input pairs that
    have at least one matching archive row.
    """
    pairs = [(a, t) for a, t in pairs if a and t]
    if not pairs:
        return set()
    exclude_paths = tuple(exclude_paths)

    # One OR'd LIKE condition per input pair. Matching rows are then checked
    # against each input pair's LIKE prefix in Python to learn which pairs
    # are owned.
    conditions: list[str] = []
    params: list[str] = []
    for artist, title in pairs:
        conditions.append("(lower(artist) LIKE ? AND lower(title) LIKE ?)")
        params.extend([f"%{artist.lower()[:14]}%", f"%{title.lower()[:14]}%"])

    sql = (
        "SELECT lower(artist), lower(title) FROM archive "
        "WHERE status = 'CATALOGUED' AND (" + " OR ".join(conditions) + ")"
    )
    excluded = {str(path) for path in exclude_paths}
    if excluded:
        sql += " AND file_path NOT IN (" + ",".join("?" * len(excluded)) + ")"
        params.extend(sorted(excluded))

    rows = conn.execute(sql, params).fetchall()
    owned: set[tuple[str, str]] = set()
    for r in rows:
        row_artist, row_title = r[0], r[1]
        for artist, title in pairs:
            if row_artist.startswith(artist.lower()[:14]) and row_title.startswith(
                title.lower()[:14]
            ):
                owned.add((artist, title))
    return owned


def wanted_pairs(
    conn: sqlite3.Connection,
    quarantined: list[dict],
    exclude_paths: Iterable[str] = (),
) -> list[tuple[str, str]]:
    """(credited artist, clean title) pairs for TuneMyMusic.

    *quarantined* items need "title" (and may have "artist", not used for
    the credit extraction itself -- the credited artist comes from the
    TITLE, because that is where the knock-off names the original). Only
    rows where a credit was found AND the real artist/title combination is
    not already owned appear in the result. A medley (reason "medley") lists
    each song it names under its own "artist" instead. Order follows
    *quarantined*'s own order.

    Pairs rather than display lines so a caller never has to split
    "Artist - Title" back apart: an artist can itself contain " - "
    ("Earth, Wind & Fire" does not, but a credited project name can), and
    splitting at the first delimiter would then write the wrong artist.
    """
    # Materialised once: a one-shot iterator would be consumed by the first
    # ownership check, letting a knock-off vouch for itself (CodeRabbit, #368).
    exclude_paths = tuple(exclude_paths)

    # Collect non-medley pairs to check in a single SQL statement.
    check: list[tuple[int, str, str]] = []  # (result index, credited, song)
    # One slot per quarantined item: a single pair, a list of pairs (a medley
    # names several songs), or None while nothing has been found for it.
    result: list[tuple[str, str] | list[tuple[str, str]] | None] = []
    medley_items: list[tuple[int, str, list[str]]] = []  # (result index, artist, songs)

    for item in quarantined:
        title = item.get("title") or ""
        artist = item.get("artist") or ""
        if item.get("reason") == "medley":
            # Each song a medley names, by the medley's own artist (Grey,
            # 2026-10-31: "place individual tracks onto tunemymusic").
            songs = medley_songs(title)
            medley_items.append((len(result), artist, songs))
            result.append(None)
            continue
        credited = extract_credited_artist(title)
        if not credited:
            continue
        song = clean_title(title)
        if not song:
            continue
        check.append((len(result), credited, song))
        result.append(None)

    # One SQL statement for the whole batch instead of one query per pair.
    owned = owned_pairs_batch(conn, [(c, s) for _, c, s in check], exclude_paths=exclude_paths)
    owned_lower = {(a.lower(), s.lower()) for a, s in owned}
    for idx, credited, song in check:
        if (credited.lower(), song.lower()) not in owned_lower:
            result[idx] = (credited, song)

    # Medley items: each song checked individually (rare path, few pairs).
    # One medley owns its own result slot, so filling it wholesale is the
    # same as appending song by song.
    for idx, artist, songs in medley_items:
        found: list[tuple[str, str]] = []
        for song in songs:
            if artist and not already_owned(conn, artist, song, exclude_paths=exclude_paths):
                found.append((artist, song))
        if found:
            result[idx] = found

    # Flatten, preserving order.
    pairs: list[tuple[str, str]] = []
    for entry in result:
        if entry is None:
            continue
        if isinstance(entry, list):
            pairs.extend(entry)
        else:
            pairs.append(entry)
    return pairs


def wanted_lines(
    conn: sqlite3.Connection,
    quarantined: list[dict],
    exclude_paths: Iterable[str] = (),
) -> list[str]:
    """ "Artist - Title" lines for TuneMyMusic -- see wanted_pairs."""
    return [
        f"{artist} - {title}" for artist, title in wanted_pairs(conn, quarantined, exclude_paths)
    ]
