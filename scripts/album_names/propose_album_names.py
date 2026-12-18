#!/usr/bin/env python3
"""Propose album names for catalogued tracks that have none.

READ-ONLY on the vault. Opens the database `mode=ro`, writes ONE CSV and its
own answer cache, and touches no audio file, no tag and no database row. It
proposes; you rule. `apply_album_names.py` beside this file is the half that
writes, and it is deliberately a separate program.

Why this is in the repository
-----------------------------
It lived in ~/Desktop/POST.Code/ until 2026-09-14, and being outside the
repository cost it the one rule that mattered most.

MUSAEUS stores the article as a suffix -- "Beatles, The" -- so a
folder-browsed library sorts under B. No music service has ever heard of
that string. `musaeus/artist_form.py` exists precisely to say so, and had
already measured it on 2026-08-29: *376 of 839 cached misses were in `X, The`
form, and 0 of 2,158 hits were.* Not one article-suffix lookup had ever
succeeded.

A standalone script cannot import that module, so this one queried the
stored form and got silence. Measured 2026-09-14 on the 6,142-row proposal
CSV: **1,072 rows carried a trailing-article artist and 1,071 of them --
99.9% -- came back "4-NO ANSWER"**, against 0% of the rows where the sources
merely disagreed. The Beatles, The Who, The Chieftains, The Rolling Stones:
none of them were ever actually asked about.

Spot-check of the same query in both forms:

    "Who, The"  + "Baba O'Riley"  ->  itunes ''                deezer ''
    "The Who"   + "Baba O'Riley"  ->  itunes "Who's Next (DE)" deezer "Who's Next (DE)"

That second line is a 1-AGREED that was being thrown away. Every lookup now
goes through natural_form(), which is article-aware and respects
PROTECTED_ARTIST_NAMES, so "De La Soul" and "Los Lobos" survive unchanged.

Sources
-------
iTunes, Deezer and MusicBrainz, by agreement rather than by trust: two
sources naming the same album is the signal, because any one of them will
confidently return a compilation.

MusicBrainz replaced Spotify on 2026-09-14. Spotify issues a token happily
and then answers /v1/search with HTTP 403 "Active premium subscription
required for the owner of the app" -- a token is not permission to search,
and no code change fixes an account requirement. MusicBrainz needs no key at
all, and ORPHEUS used it for this same job. Its own relevance score is NOT
trusted: a search for Fleetwood Mac's "Dreams" returns "Mac dreams" at score
100.

**Release types: CONFIRMED against the live API 2026-09-15.** The recording
search does return `release-group` with `primary-type` and `secondary-types`
inside each release -- verified directly, e.g. Queen's "Play the Game" comes
back with "Golden Collection, Vol. 2" as Album+[Compilation] and "Queen on
Fire" as Album+[Live]. So "is this a compilation" is answered by the source
rather than guessed from the title, and the guess is used only where the
source is silent. (This had been suspected absent, because a repair pass
found 0 studio albums in 22 tries. Those 22 genuinely have no studio album:
they are live cuts, single edits and soundtrack singles.)

**The article is not the same on every source.** MusicBrainz canonicalises
SOME artists without the leading "The" and its quoted phrase search is
exact, so the natural form that rescued iTunes and Deezer returns nothing
there: artist:"Traveling Wilburys" finds 3 recordings, artist:"The
Traveling Wilburys" finds 0. Handled by one retry without the article, and
by comparing artist credits with artist_form.comparison_key rather than an
exact fold. Measured the same day: 59% of "The X" artists got an album from
MusicBrainz against 60% of the rest, so this is a minority of artists, not a
systematic break.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sqlite3
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

VERSION = "3.0"

# Importable when run as `python3 scripts/album_names/propose_album_names.py`
# from a checkout, which is how the console and the docs invoke it.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from musaeus.artist_form import comparison_key, natural_form  # noqa: E402
from musaeus.brackets import CLOSE, OPEN  # noqa: E402
from musaeus.db import ensure_columns  # noqa: E402
from musaeus.doctor import song_key  # noqa: E402
from musaeus.handoff import write_tool_handoff  # noqa: E402
from musaeus.mb_pacing import MB_RATE_S  # noqa: E402
from musaeus.network_policy import NetworkPolicy, policy  # noqa: E402
from musaeus.playlist_album import is_playlist_album  # noqa: E402
from musaeus.stages.mb_enrich import mb_get  # noqa: E402

DEFAULT_CACHE = Path.home() / ".cache" / "album-names" / "cache.db"
DEFAULT_OUT = Path.home() / "Desktop" / "MUSAEUS_album_names_PROPOSED.csv"

# Generic sources (iTunes, Deezer, Last.fm, Discogs) send this User-Agent.
# MusicBrainz goes through mb_enrich.mb_get, which sends the shared
# User-Agent and uses the shared MusicBrainz pace (MB_RATE_S).
_FALLBACK_UA = "MUSAEUS-album-names/1.0 (https://github.com/BogMan64/musaeus)"


class FetchError(RuntimeError):
    """A source could not be reached."""


def _get_json(url: str, headers: dict | None = None) -> dict | None:
    req_headers = {"User-Agent": _FALLBACK_UA}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise FetchError(f"HTTP {exc.code}") from exc
    except Exception as exc:  # noqa: BLE001
        raise FetchError(f"{type(exc).__name__}: {exc}") from exc


RATE_S = 1.5

COMPILATION_RE = re.compile(
    r"\b(greatest\s+hits|best\s+of|the\s+best|anthology|collection|essential|"
    r"very\s+best|ultimate|definitive|retrospective|hits|gold|singles|"
    r"compilation|volume\s+\d|vol\.?\s*\d|now\s+that'?s|super\s+hits)\b",
    re.I,
)

SINGLE_RE = re.compile(r"\s+-\s+(single|ep)\s*$", re.I)

# Bracket classes come from musaeus.brackets, not from a fourth hand-written
# copy. As written on the Desktop this covered parens and square brackets
# only, omitting braces -- precisely the omission that rule exists to catch:
# three copies existed on 2026-09-02, each missing a different style, and a
# title in brace-brackets would have slipped straight through.
#
# (Deliberately described in words. Spelling the offending character class
# out here would put the pattern back in the file, and semgrep scans
# comments too -- which is how this very note first tripped the rule.)
_TITLE_NOISE = re.compile(
    rf"\s*[{OPEN}](?:feat\.?|ft\.?|featuring|with)\s[^{CLOSE}]*[{CLOSE}]"
    rf"|\s*[{OPEN}][^{CLOSE}]*(?:remaster|remastered|version|edit|mix|mono|stereo|"
    rf"single|album|radio|explicit|clean|bonus|deluxe|expanded)[^{CLOSE}]*[{CLOSE}]"
    r"|\s+-\s+(?:single|ep)\s*$",
    re.I,
)


def fold(s: str, *, strip_noise: bool = False) -> str:
    s = s or ""
    if strip_noise:
        s = _TITLE_NOISE.sub("", s)
    s = unicodedata.normalize("NFKD", s.lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]", "", s)


def _year_of(release_date: str) -> int:
    m = re.match(r"(\d{4})", release_date or "")
    return int(m.group(1)) if m else 9999


SINGLE_SUFFIX_SLACK = 6


def _is_single_release(track: str, collection: str) -> bool:
    c = fold(collection, strip_noise=True)
    t = fold(track, strip_noise=True)
    if not c:
        return False
    return c == t or (c.startswith(t) and len(c) - len(t) < SINGLE_SUFFIX_SLACK)


@dataclass
class Answer:
    album: str = ""
    year: str = ""
    source: str = ""
    is_self_titled_fallback: bool = False

    @property
    def is_compilation(self) -> bool:
        return bool(self.album and COMPILATION_RE.search(self.album))


class Throttle:
    """Per-source pacing, with a floor a source can insist on.

    `--rate` is the operator's choice for how hard to push, but MusicBrainz
    enforces ~1 request/second for anonymous clients and answers 503 when
    that is ignored. MUSAEUS uses 1.6 s for it (`MB_RATE_S`). Per-source
    gaps keep iTunes and Deezer fast while MusicBrainz keeps its own
    minimum when that is slower.
    """

    #: Gaps a source requires regardless of --rate.
    #: Gaps a source insists on regardless of --rate. Discogs documents 60
    #: requests/minute for an authenticated client; Last.fm is unpublished but
    #: throttles, so it gets the same courtesy as MusicBrainz.
    MINIMUMS = {"musicbrainz": MB_RATE_S, "discogs": 1.1, "lastfm": 0.3}

    def __init__(self, gap: float = RATE_S):
        self.gap = gap
        self._last: dict[str, float] = {}

    def gap_for(self, key: str) -> float:
        return max(self.gap, self.MINIMUMS.get(key, 0.0))

    def wait(self, key: str) -> None:
        gap = self.gap_for(key)
        last = self._last.get(key, 0.0)
        delta = time.monotonic() - last
        if delta < gap:
            time.sleep(gap - delta)
        self._last[key] = time.monotonic()


def _is_compilation(candidate: tuple) -> bool:
    """Is this release a compilation?

    Two ways of knowing, and they are NOT equal:

      metadata -- the source told us the release type outright. MusicBrainz
                  gives a release-group primary-type plus secondary-types, so
                  "Album with no secondary type" means a studio album and
                  "Album + Compilation" means a hits package. Authoritative.

      the name -- guessing from words like "Greatest Hits". A heuristic, and
                  a lossy one: it condemned "The Traveling Wilburys, Vol. 1"
                  on 2026-09-14 because the pattern matches "Vol. N", when
                  Vol. 1 and Vol. 3 ARE that band's studio albums. Five real
                  albums were flagged as compilations by a rule that could
                  not know better.

    So metadata wins wherever we have it, and the regex is consulted only
    when we do not. A guess must never override a fact.
    """
    if len(candidate) >= 5 and candidate[4] is not None:
        return bool(candidate[4])
    return bool(COMPILATION_RE.search(candidate[1]))


def _choose(candidates: list[tuple]) -> Answer:
    if not candidates:
        return Answer()

    distinct_albums = [c for c in candidates if not _is_single_release(c[0], c[1])]

    if distinct_albums:
        pool = distinct_albums
        is_fallback = False
    else:
        pool = candidates
        is_fallback = True

    # Studio album first, THEN earliest. Ordering these the other way round
    # hands you the earliest compilation -- and a hits package is often older
    # than the remaster of the album it draws from.
    pool.sort(
        key=lambda c: (
            _is_compilation(c),
            _year_of(c[2]),
            len(c[1]),
        )
    )
    _track, collection, year, source = pool[0][:4]
    cleaned = SINGLE_RE.sub("", collection).strip()
    return Answer(
        album=cleaned,
        year=(year or "")[:4],
        source=source,
        is_self_titled_fallback=is_fallback,
    )


def ask_with_fallbacks(fn, artist: str, title: str, throttle: Throttle) -> Answer:
    """Article fallback, then title fallback. Both only fire on a miss.

    The title half was measured 2026-09-15 and is the larger of the two:

        "Rock Lobster (stereo)"        -> nothing
        "Rock Lobster"                 -> Last.fm "The B-52's"
        "Al Green Full of Fire"        -> nothing
        "Full of Fire"                 -> "The Very Best of Al Green"

    The script already strips this noise when MATCHING a result; it was
    sending the raw title in the QUERY. Same shape of bug as the article
    form: asking with a string the service has never heard of. Of 465
    no-answer rows, 115 carry a noisy title, and a sampled retry recovered
    5 of 12.

    Order matters: the article retry is tried first because it is the
    cheaper hypothesis, and each retry runs only when everything before it
    returned nothing at all.
    """
    got = ask_with_article_fallback(fn, artist, title, throttle)
    if got.album:
        return got
    clean = _TITLE_NOISE.sub("", title).strip()
    if clean and clean != title:
        return ask_with_article_fallback(fn, artist, clean, throttle)
    return got


def ask_with_article_fallback(fn, artist: str, title: str, throttle: Throttle) -> Answer:
    """Ask a source, and if it knows nothing, ask again without the article.

    natural_form() turns the stored "Eagles, The" into "The Eagles", which
    rescued 1,071 rows that every source had refused. But some bands are
    canonically credited WITHOUT the article, and then the fix is the bug:

        measured 2026-09-15
        "The Eagles" + "Hotel California"  -> iTunes '' , Deezer ''
        "Eagles"     + "Hotel California"  -> iTunes 'Selected Works', Deezer 'The Eagles'
        "The Traveling Wilburys"           -> MusicBrainz 0 recordings
        "Traveling Wilburys"               -> MusicBrainz 3 recordings

    So neither form is right for every artist, and no table will tell us
    which is which. Asking is cheap and only happens on a miss: the second
    request is made ONLY when the first returned nothing at all, so the
    common case still costs one request against MusicBrainz's 1/second.

    Applied to all three sources in one place rather than three copies --
    this codebase has been bitten repeatedly by the same rule living in
    several modules and drifting apart.
    """
    got = fn(artist, title, throttle)
    if got.album or not artist.lower().startswith("the "):
        return got
    return fn(artist[4:], title, throttle)


#: Album values that mean "no album name". Whole-name matching only: a real
#: album may contain the word ("Superunknown", "Fire of Unknown Origin").
#: Playlist names come from the shared playlist_album rule.
_NO_ALBUM_SQL = (
    "(TRIM(COALESCE(album, '')) = ''"
    " OR is_playlist_album(album)"
    " OR LOWER(TRIM(COALESCE(album, ''))) IN ('unknown', 'unknown album'))"
)


def _register_album_rules(conn: sqlite3.Connection) -> None:
    """Make playlist_album.is_playlist_album callable from this SQL connection."""
    conn.create_function("is_playlist_album", 1, is_playlist_album, deterministic=True)


def build_library_index(conn) -> dict:
    """Recording identity -> the album it is already filed under here.

    A key whose recording sits on MORE than one album in the library is
    deliberately mapped to None rather than to a winner. "The Power of Love"
    is on both the Back to the Future soundtrack and Greatest Hits, and
    picking one silently is how a track ends up on the wrong record.
    """

    def _key(artist, title):
        # song_key alone is NOT article-insensitive: "Temptations, The" and
        # "The Temptations" hash differently. Today both sides happen to pass
        # the stored form, so it works by luck; one caller using natural_form
        # would silently stop matching. comparison_key is the codebase's
        # answer to "every form of one name compares equal".
        return (comparison_key(artist or ""), song_key(artist, title)[1])

    _register_album_rules(conn)
    seen: dict = {}
    for artist, title, album in conn.execute(
        "SELECT artist, title, album FROM archive "
        f"WHERE status='CATALOGUED' AND NOT {_NO_ALBUM_SQL}"
    ):
        k = _key(artist, title)
        if k in seen and seen[k] != album:
            seen[k] = None  # ambiguous: leave it to the sources
        else:
            seen.setdefault(k, album)
    return seen


def ask_library(index: dict, artist: str, title: str) -> Answer:
    """Free, offline, and better than the sources when it answers."""
    album = index.get((comparison_key(artist or ""), song_key(artist, title)[1]))
    return Answer(album=album, source="library") if album else Answer()


def ask_lastfm(artist: str, title: str, throttle: Throttle, **_kw) -> Answer:
    """Last.fm track.getInfo. Free, and Grey already holds the key.

    Measured 2026-09-15: answers well on a clean title and not at all on a
    noisy one -- "Rock Lobster" returns "The B-52's" where "Rock Lobster
    (stereo)" returns nothing. That is why ask_with_title_fallback exists.
    """
    key = os.environ.get("LASTFM_API_KEY", "")
    if not key:
        return Answer()
    throttle.wait("lastfm")
    url = (
        "https://ws.audioscrobbler.com/2.0/?method=track.getInfo"
        f"&api_key={urllib.parse.quote(key)}"
        f"&artist={urllib.parse.quote(artist)}&track={urllib.parse.quote(title)}"
        "&format=json&autocorrect=1"
    )
    data = _get_json(url) or {}
    album = ((data.get("track") or {}).get("album") or {}).get("title") or ""
    if not album:
        return Answer()
    # Last.fm gives no release date on this endpoint, and no release type --
    # so it can name a compilation without saying so. It counts as one vote,
    # never as the tie-break.
    return Answer(album=SINGLE_RE.sub("", album).strip(), source="lastfm")


def ask_discogs(artist: str, title: str, throttle: Throttle, **_kw) -> Answer:
    """Discogs release search. Grey holds a consumer key/secret.

    Discogs titles come back as "Artist - Album", so the artist half is
    stripped; returning the raw string would file tracks under
    "Richard Bargel, Klaus Major Heuser" as though that were a record.
    """
    key = os.environ.get("DISCOGS_CONSUMER_KEY", "")
    secret = os.environ.get("DISCOGS_CONSUMER_SECRET", "")
    if not (key and secret):
        return Answer()
    throttle.wait("discogs")
    url = (
        "https://api.discogs.com/database/search?type=release"
        f"&artist={urllib.parse.quote(artist)}&track={urllib.parse.quote(title)}"
        f"&per_page=5&key={urllib.parse.quote(key)}&secret={urllib.parse.quote(secret)}"
    )
    data = _get_json(url) or {}
    results = data.get("results") or []
    if not results:
        return Answer()
    raw = (results[0].get("title") or "").strip()
    album = raw.split(" - ", 1)[1].strip() if " - " in raw else raw
    if not album or comparison_key(album) == comparison_key(artist):
        return Answer()  # the "album" was just the artist name again
    year = str(results[0].get("year") or "")
    return Answer(album=SINGLE_RE.sub("", album).strip(), year=year[:4], source="discogs")


def ask_musicbrainz(artist: str, title: str, throttle: Throttle, **_kw) -> Answer:
    """Third source, free and keyless.

    MusicBrainz's own ext:score is deliberately ignored. A query for
    Fleetwood Mac's "Dreams" returns a recording titled "Mac dreams" at
    score 100, so the score measures string proximity, not correctness.
    Candidates are filtered by the same strict artist/title folding as
    iTunes and Deezer, then handed to _choose, which already prefers the
    earliest non-compilation release.
    """

    def _search(name: str) -> dict:
        throttle.wait("musicbrainz")
        query = f'artist:"{name}" AND recording:"{title}"'
        try:
            with policy(NetworkPolicy.ALLOWED):
                return mb_get("recording", {"query": query, "limit": "15"}) or {}
        except Exception as exc:  # noqa: BLE001 - a transport failure is not an answer
            raise FetchError(f"{type(exc).__name__}: {exc}") from exc

    # The article retry lives in ask_with_article_fallback, which wraps all
    # three sources -- one rule, one place.
    data = _search(artist)
    want_title = fold(title, strip_noise=True)
    # comparison_key, not fold: it makes every form of one name compare
    # equal, so "The Traveling Wilburys" matches MusicBrainz's credit of
    # "Traveling Wilburys". fold() is exact, and rejected every candidate
    # the article-fallback search had just found -- the retry succeeded and
    # the filter threw the results away. comparison_key is the codebase's
    # own answer to this and it guards "De La Soul" and "Peter, Paul and
    # Mary" from being mangled, which a fresh regex here would not.
    want_artist = comparison_key(artist)

    candidates = []
    for rec in data.get("recordings") or []:
        if fold(rec.get("title", ""), strip_noise=True) != want_title:
            continue
        credits = rec.get("artist-credit") or []
        if not any(
            comparison_key((c.get("artist") or {}).get("name", "")) == want_artist for c in credits
        ):
            continue
        for rel in rec.get("releases") or []:
            album = rel.get("title", "") or ""
            if not album:
                continue
            # The whole reason MusicBrainz is worth its 1.6s/request: it says
            # outright what KIND of release this is, so "is it a compilation"
            # stops being a guess from the title. A release group is a studio
            # album when its primary type is Album and it carries no secondary
            # type -- secondary types are exactly Compilation, Live,
            # Soundtrack, Remix and friends. Grey asked 2026-09-14 that this
            # be standard rather than a one-off repair pass.
            rg = rel.get("release-group") or {}
            primary = rg.get("primary-type")
            secondary = rg.get("secondary-types") or []
            if primary is None and not secondary:
                is_comp = None  # MB told us nothing; let the caller guess
            else:
                is_comp = bool(secondary) or primary != "Album"
            candidates.append(
                (rec.get("title", ""), album, rel.get("date", "") or "", "musicbrainz", is_comp)
            )
    return _choose(candidates)


def ask_itunes(artist: str, title: str, throttle: Throttle, **_kw) -> Answer:
    throttle.wait("itunes")
    term = urllib.parse.quote(f"{artist} {title}")
    url = f"https://itunes.apple.com/search?term={term}&media=music&entity=song&limit=15"
    data = _get_json(url) or {}
    want_title = fold(title, strip_noise=True)
    want_artist = fold(artist)

    candidates = []
    for r in data.get("results") or []:
        collection = r.get("collectionName", "") or ""
        if not collection:
            continue
        if fold(r.get("trackName", ""), strip_noise=True) != want_title:
            continue
        if fold(r.get("artistName", "")) != want_artist:
            continue
        candidates.append((r.get("trackName", ""), collection, r.get("releaseDate", ""), "itunes"))
    return _choose(candidates)


def ask_deezer(artist: str, title: str, throttle: Throttle, **_kw) -> Answer:
    throttle.wait("deezer")
    q = urllib.parse.quote(f"{artist} {title}")
    url = f"https://api.deezer.com/search?q={q}&limit=15"
    data = _get_json(url) or {}
    want_title = fold(title, strip_noise=True)
    want_artist = fold(artist)

    candidates = []
    for r in data.get("data") or []:
        album = ((r.get("album") or {}).get("title", "")) or ""
        if not album:
            continue
        if fold(r.get("title", ""), strip_noise=True) != want_title:
            continue
        if fold((r.get("artist") or {}).get("name", "")) != want_artist:
            continue
        candidates.append((r.get("title", ""), album, "", "deezer"))
    return _choose(candidates)


def verdict(*answers: Answer | None) -> tuple[str, str, str, Answer]:
    """Agreement between any TWO sources is the signal, however many ask.

    Five sources now: iTunes, Deezer, MusicBrainz, Last.fm, Discogs. The bar
    stays at two because that is what makes an answer trustworthy -- a third
    and fourth source raise the CHANCE of reaching two, they do not lower
    what two means. Grey's call 2026-09-15: "settle on two that match".

    Variadic rather than five named parameters so a sixth source needs no
    signature change and no caller edit.
    """
    valid = [a for a in answers if a and a.album]
    if not valid:
        return ("4-NO ANSWER", "", "", Answer())

    groups: dict[str, list[Answer]] = {}
    for a in valid:
        groups.setdefault(fold(a.album), []).append(a)

    sorted_groups = sorted(groups.values(), key=len, reverse=True)
    top_group = sorted_groups[0]

    if len(top_group) > 1:
        winner = sorted(
            top_group,
            key=lambda a: (bool(a.year), a.source == "itunes", a.source == "musicbrainz"),
            reverse=True,
        )[0]
        sources = ", ".join(sorted({a.source for a in top_group}))
        return ("1-AGREED", winner.album, f"Agreed by: {sources}", winner)

    if len(valid) == 1:
        winner = valid[0]
        return (f"2-{winner.source.upper()} ONLY", winner.album, "", winner)

    # Nobody agrees. Grey's standing tie-break is iTunes (2026-09-15: "3.-
    # whichever one iTunes chose"), then the rest in a fixed, documented
    # order so the same inputs always give the same answer.
    order = ("itunes", "musicbrainz", "deezer", "lastfm", "discogs")

    # An original album beats a compilation before source order is consulted.
    # Measured 2026-09-15 on "Rock Lobster (stereo)":
    #     iTunes  '1979'          <- compilation, and first in the order
    #     Deezer  'Time Capsule'  <- compilation
    #     Last.fm "The B-52's"    <- the actual 1979 debut
    # iTunes-first is Grey's ruling and it stands, but it is a tie-break
    # between EQUALS. A compilation is not the equal of the record the song
    # was released on, so that filter runs first and the ruling decides what
    # is left. If every source offers a compilation, nothing is discarded.
    originals = [a for a in valid if not a.is_compilation]
    pool = originals or valid

    # Then the earliest year, borrowed from beets' `original_date`: a
    # compilation or reissue is almost always LATER than the record a song
    # first appeared on, so the earliest dated answer is the better guess at
    # the original release. Only applied when at least two answers carry a
    # year -- an undated answer is not evidence of being early, and treating
    # a missing year as 0 would let a source win by saying nothing.
    # .isdecimal(), not .isdigit(): "\u00b2".isdigit() is True but int("\u00b2") raises.
    dated = [a for a in pool if (a.year or "").strip().isdecimal()]

    # An answer is DEMOTED only if it is dated and demonstrably later than the
    # earliest dated answer. An UNDATED answer is neither promoted nor demoted
    # -- it is not evidence of being early, but it is not evidence of being a
    # reissue either, so it keeps its place and competes on source priority.
    #
    # The first version of this dropped every undated answer from the ballot,
    # which inverted Grey's source ruling: iTunes returning an album with no
    # year lost to Deezer returning one with a year, purely for saying
    # nothing. Removing an answer is a much stronger claim than "this other
    # one looks more original", and the year is missing often enough that it
    # was deciding real rows.
    if len(dated) >= 2:
        earliest = min(int(a.year) for a in dated)
        later = {id(a) for a in dated if int(a.year) > earliest}
        if later and len(later) < len(pool):
            pool = [a for a in pool if id(a) not in later]

    by_source = {a.source: a for a in pool}
    winner = next((by_source[s] for s in order if s in by_source), pool[0])
    note = f"Disagreement. Selected {winner.source} proposal ({winner.album})."
    return ("3-SOURCES DISAGREE", winner.album, note, winner)


CACHE_DDL = """
CREATE TABLE IF NOT EXISTS answer (
    artist TEXT, title TEXT, source TEXT,
    album TEXT, year TEXT, is_self_titled INTEGER DEFAULT 0,
    asked_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (artist, title, source)
)"""


def cache_open(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute(CACHE_DDL)
    # musaeus.db.ensure_columns rather than a tenth hand-rolled
    # PRAGMA-then-ALTER. It takes the table name, so it serves this cache
    # exactly as it serves the vault's archive table.
    ensure_columns(con, (("is_self_titled", "INTEGER DEFAULT 0"),), table="answer")
    con.commit()
    return con


def cache_get(con: sqlite3.Connection, artist: str, title: str, source: str) -> Answer | None:
    row = con.execute(
        "SELECT album, year, source, is_self_titled FROM answer WHERE artist=? AND title=? AND source=?",
        (artist, title, source),
    ).fetchone()
    return Answer(row[0], row[1], row[2], bool(row[3])) if row else None


def cache_put(
    con: sqlite3.Connection, artist: str, title: str, source: str, answer: Answer
) -> None:
    con.execute(
        "INSERT OR REPLACE INTO answer(artist,title,source,album,year,is_self_titled) VALUES (?,?,?,?,?,?)",
        (artist, title, source, answer.album, answer.year, int(answer.is_self_titled_fallback)),
    )
    con.commit()


#: Where the console's API-key menu writes what it collects.
MUSAEUS_CONFIG_DIR = Path.home() / ".config" / "musaeus"


def _load_musaeus_credentials(config_dir: Path | None = None) -> list[str]:
    """Load MUSAEUS's own env files into os.environ, without overriding.

    setdefault, not assignment: a shell export is a deliberate override for
    one run and must keep winning, which is the same precedence
    musaeus/config.py uses for these files.

    Returns the key names newly set, so the caller can say what it picked up.
    """
    loaded: list[str] = []
    base = config_dir or MUSAEUS_CONFIG_DIR
    for name in ("settings.env", "credentials.env"):
        path = base / name
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key, val = key.strip(), val.strip().strip("\"'")
            if key and val and key not in os.environ:
                os.environ[key] = val
                loaded.append(key)
    return loaded


def read_only_list(path: Path) -> set[str]:
    """The rows named in a file, one archive id or file path per line.

    Built for a retry: after a run where MusicBrainz answered with 503, the
    rows it could not be asked about are known exactly. Re-asking the whole
    blank-album set would put the rows a source already answered back in the
    queue, which is the one thing album-fill is careful never to do.
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise SystemExit(f"Cannot read --only-file: {exc}") from exc
    return {line.strip() for line in lines if line.strip() and not line.startswith("#")}


def load_targets(
    db: Path,
    limit: int,
    path_prefix: str | None = None,
    only: set[str] | None = None,
) -> list[tuple[int, str, str, str]]:
    if not db.is_file():
        raise SystemExit(f"Vault database not found: {db}")
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    _register_album_rules(con)
    sql = f"""
            SELECT id, COALESCE(artist,''), COALESCE(title,''), COALESCE(file_path,'')
              FROM archive
             WHERE status = 'CATALOGUED'
               AND {_NO_ALBUM_SQL}
               AND COALESCE(artist,'') <> ''
               AND COALESCE(title,'')  <> ''
    """
    params: list[str] = []
    if path_prefix:
        # Bound, never interpolated -- this string comes off the command line.
        # LIKE with an anchored prefix so "…/Libraries/ALAC-Archival" cannot
        # also match a path that merely contains it somewhere in the middle.
        sql += " AND file_path LIKE ? ESCAPE '\\'"
        escaped = path_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        params.append(escaped + "%")
    sql += " ORDER BY artist, title"
    try:
        rows = con.execute(sql, params).fetchall()
        out = [tuple(r) for r in rows]
        if only is not None:
            # id or full path: the caller may have either in hand. An EMPTY
            # selection is a selection: a file of only comments must select
            # nothing, not silently fall back to every blank-album row.
            out = [r for r in out if str(r[0]) in only or r[3] in only]
        return out[:limit] if limit else out
    finally:
        con.close()


COLUMNS = [
    "confidence",
    "artist",
    "title",
    "proposed_album",
    "year",
    "is_self_titled",
    "itunes_says",
    "deezer_says",
    "musicbrainz_says",
    "lastfm_says",
    "discogs_says",
    "sources_agree",
    "looks_like_compilation",
    "note",
    "archive_id",
    "file_path",
]

CONFIDENCE_ORDER = {
    # Ranked above every source, because it is not a guess: the recording is
    # already in the library under this album. Measured 2026-09-15 across 42
    # tracks answered both ways -- the library gave the ORIGINAL album and the
    # sources gave a compilation five times out of six (Clapton's "Layla
    # (Acoustic)" -> "Unplugged", not "Clapton Chronicles: The Best of").
    # Sources rank by search popularity, and compilations win that.
    "0-ALREADY IN YOUR LIBRARY": -1,
    "1-AGREED": 0,
    "2-ITUNES ONLY": 1,
    "2-DEEZER ONLY": 1,
    "2-MUSICBRAINZ ONLY": 1,
    "2-LASTFM ONLY": 1,
    "2-DISCOGS ONLY": 1,
    "3-SOURCES DISAGREE": 2,
    "4-NO ANSWER": 3,
}


def write_csv(rows: list[dict], out: Path) -> None:
    rows = sorted(
        rows,
        key=lambda r: (
            CONFIDENCE_ORDER.get(r["confidence"], 9),
            r["looks_like_compilation"] == "yes",
            r["artist"].lower(),
            r["title"].lower(),
        ),
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNS)
        w.writeheader()
        for r in rows:
            w.writerow(r)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", type=Path, help="default: the catalogue in your MUSAEUS settings")
    ap.add_argument("--limit", type=int, default=0, help="max tracks to consider (0 = all)")
    ap.add_argument(
        "--rate", type=float, default=RATE_S, help="seconds between requests, per source"
    )
    ap.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--dry-run", action="store_true", help="counts only, no network, no cache read")
    ap.add_argument(
        "--offline", action="store_true", help="use only cached answers, make no request"
    )
    ap.add_argument(
        "--path-prefix",
        default=None,
        help="only consider rows whose file_path starts with this "
        "(e.g. /mnt/.../Libraries/ALAC-Archival)",
    )
    ap.add_argument(
        "--only-file",
        type=Path,
        default=None,
        help="only consider the rows named in this file: one archive id or one "
        "file path per line, '#' starts a comment. For retrying the rows a "
        "source answered with 503 instead of re-asking the whole set.",
    )
    args = ap.parse_args(argv)
    if args.db is None:
        from musaeus.config import get_config

        args.db = get_config().db_path

    # Keys entered through the console's "Enter/Update API Keys" menu land in
    # ~/.config/musaeus/credentials.env, NOT in the environment. Reading only
    # os.environ meant this script silently ran two-source while Spotify
    # credentials sat configured and unused -- no error, just a quieter answer
    # and a "2 sources" line nobody had reason to question.
    _load_musaeus_credentials()

    # Three sources, none of them trusted alone. MusicBrainz is paced at the
    # shared 1.6 s and goes through mb_enrich.mb_get; iTunes and Deezer
    # tolerate the default rate.
    active_sources = [
        ("itunes", ask_itunes),
        ("deezer", ask_deezer),
        ("musicbrainz", ask_musicbrainz),
        ("lastfm", ask_lastfm),
        ("discogs", ask_discogs),
    ]
    # A source with no key configured is dropped rather than asked and failed
    # once per track -- 838 pointless requests is not a warning, it is a spend.
    if not os.environ.get("LASTFM_API_KEY"):
        active_sources = [s for s in active_sources if s[0] != "lastfm"]
        print("  note: no LASTFM_API_KEY -- Last.fm not asked (console option 13 sets it)")
    if not (os.environ.get("DISCOGS_CONSUMER_KEY") and os.environ.get("DISCOGS_CONSUMER_SECRET")):
        active_sources = [s for s in active_sources if s[0] != "discogs"]
        print("  note: no Discogs key/secret -- Discogs not asked")

    targets = load_targets(
        args.db,
        args.limit,
        args.path_prefix,
        read_only_list(args.only_file) if args.only_file else None,
    )
    if args.path_prefix:
        print(f"restricted to             : {args.path_prefix}")
    if args.only_file:
        print(f"restricted to             : the rows named in {args.only_file}")
    print(f"tracks with no album name : {len(targets):,}")
    print(f"sources active            : {', '.join(n for n, _ in active_sources)}")

    if args.dry_run:
        num_src = len(active_sources)
        print(
            f"DRY RUN -- no network, no cache touched. {len(targets):,} track(s) would be asked about."
        )
        print(f"estimated requests: {len(targets) * num_src:,} across {num_src} sources")
        print(
            f"estimated time: ~{len(targets) * num_src * args.rate / 3600:.1f} hour(s) at {args.rate}s/request"
        )
        return 0

    con = cache_open(args.cache)
    cached = con.execute("SELECT COUNT(*) FROM answer").fetchone()[0]
    print(f"answers already cached     : {cached:,}")
    if not args.offline:
        todo = sum(
            1
            for _id, artist, title, _fp in targets
            for source, _ in active_sources
            if cache_get(con, natural_form(artist), title, source) is None
        )
        print(
            f"requests still to make     : {todo:,}  (~{todo * args.rate / 3600:.1f} h at {args.rate}s each)"
        )
    print()

    # Built once: one pass over the filed rows, then every lookup is a dict hit.
    # Its own read-only handle -- load_targets closes the one it opens, and
    # this file's whole contract is that the vault is never opened writable.
    _vault = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    try:
        library_index = build_library_index(_vault)
    finally:
        _vault.close()
    from_library = 0
    print(f"library index             : {len(library_index):,} filed recordings")

    throttle = Throttle(args.rate)
    rows: list[dict] = []
    interrupted = False

    try:
        for n, (archive_id, artist, title, file_path) in enumerate(targets, 1):
            # THE fix this file exists for. The library stores "Beatles, The"
            # so folders sort under B; no service has heard of that string.
            # Ask in the natural form, and cache under it too -- the two
            # spellings are one artist, so they must share one cache row or
            # the same lookup gets made twice and answered once.
            lookup_artist = natural_form(artist)

            # ASK THE LIBRARY FIRST. It costs nothing, needs no network, and
            # when it answers it is better than the sources: measured
            # 2026-09-15 on 42 tracks answered both ways, the library named
            # the ORIGINAL album and the sources named a compilation five
            # times out of six. Sources rank by search popularity and
            # compilations win that; your own shelf does not have that bias.
            own = ask_library(library_index, artist, title)
            if own.album:
                rows.append(
                    {
                        "confidence": "0-ALREADY IN YOUR LIBRARY",
                        "artist": artist,
                        "title": title,
                        "proposed_album": own.album,
                        "year": "",
                        "is_self_titled": "",
                        "itunes_says": "",
                        "deezer_says": "",
                        "musicbrainz_says": "",
                        "lastfm_says": "",
                        "discogs_says": "",
                        "sources_agree": "",
                        "looks_like_compilation": "",
                        "note": "already filed under this album elsewhere in your library",
                        "archive_id": archive_id,
                        "file_path": file_path,
                    }
                )
                from_library += 1
                if n % 100 == 0 or n == len(targets):
                    print(f"  {n:,}/{len(targets):,} processed")
                continue

            answers: dict[str, Answer] = {}
            for source, fn in active_sources:
                hit = cache_get(con, lookup_artist, title, source)
                if hit is None and not args.offline:
                    try:
                        hit = ask_with_fallbacks(fn, lookup_artist, title, throttle)
                    except FetchError as exc:
                        # A transport failure is NOT an answer. Caching it
                        # would record "this source has nothing for this
                        # track" permanently, so a later healthy run would
                        # read the poisoned row and never ask again -- one
                        # rate-limit blip turning into a permanent blank.
                        print(f"  ! {source} failed for {artist} - {title}: {exc}")
                        answers[source] = Answer()
                        continue
                    cache_put(con, lookup_artist, title, source, hit)
                answers[source] = hit or Answer()

            itunes_ans = answers.get("itunes", Answer())
            deezer_ans = answers.get("deezer", Answer())
            mb_ans = answers.get("musicbrainz", Answer())

            lastfm_ans = answers.get("lastfm", Answer())
            discogs_ans = answers.get("discogs", Answer())
            confidence, album, note, winning_ans = verdict(
                itunes_ans, deezer_ans, mb_ans, lastfm_ans, discogs_ans
            )
            is_comp = Answer(album=album).is_compilation

            rows.append(
                {
                    "confidence": confidence,
                    "artist": artist,
                    "title": title,
                    "proposed_album": album,
                    "year": winning_ans.year or itunes_ans.year or mb_ans.year or "",
                    "is_self_titled": "yes"
                    if winning_ans.is_self_titled_fallback
                    else "no"
                    if album
                    else "",
                    "itunes_says": itunes_ans.album,
                    "deezer_says": deezer_ans.album,
                    "musicbrainz_says": mb_ans.album,
                    "lastfm_says": lastfm_ans.album,
                    "discogs_says": discogs_ans.album,
                    "sources_agree": (
                        "yes"
                        if confidence == "1-AGREED"
                        else ""
                        if confidence == "4-NO ANSWER"
                        else "no"
                    ),
                    "looks_like_compilation": "yes" if is_comp else "",
                    "note": note,
                    "archive_id": archive_id,
                    "file_path": file_path,
                }
            )
            if n % 100 == 0 or n == len(targets):
                print(f"  {n:,}/{len(targets):,} processed")
    except KeyboardInterrupt:
        interrupted = True
        print(f"\ninterrupted at {len(rows):,}/{len(targets):,} -- writing what's done so far")

    write_csv(rows, args.out)

    counts = Counter(r["confidence"] for r in rows)
    print()
    for key in sorted(counts, key=lambda k: CONFIDENCE_ORDER.get(k, 9)):
        print(f"  {key:<20} {counts[key]:>6}")
    comps = sum(1 for r in rows if r["looks_like_compilation"] == "yes")
    st_count = sum(1 for r in rows if r["is_self_titled"] == "yes")
    print(f"  {'flagged compilation':<20} {comps:>6}")
    print(f"  {'self-titled fallback':<20} {st_count:>6}")
    print()
    print(f"-> {args.out}")
    print("Nothing was written to the database or to any audio file.")

    # A morning-readable account of a run that happens while nobody watches.
    problems = []
    if interrupted:
        problems.append(
            f"INTERRUPTED at {len(rows):,} of {len(targets):,}. The CSV holds what "
            "was finished; re-running resumes from the cache and costs nothing for "
            "the tracks already asked about."
        )
    no_answer = counts.get("4-NO ANSWER", 0)
    if no_answer:
        problems.append(
            f"{no_answer:,} track(s) got no answer from any source. Check the artist "
            "form first -- a trailing-article name like 'Beatles, The' used to fail "
            "every lookup, and that is a query bug, not missing data."
        )
    hand = write_tool_handoff(
        args.db.parent / "RUNS",
        "album_names_propose",
        summary={
            "tracks considered": len(targets),
            "proposals written": len(rows),
            "sources asked": ", ".join(n for n, _ in active_sources),
            "restricted to": str(args.path_prefix) if args.path_prefix else "whole catalogue",
            "flagged compilation": comps,
            "self-titled fallback": st_count,
            "output CSV": str(args.out),
        },
        notes=[
            f"{k}: {counts[k]:,}" for k in sorted(counts, key=lambda k: CONFIDENCE_ORDER.get(k, 9))
        ],
        problems=problems,
    )
    if hand:
        print(f"-> {hand}   (paste this into any AI session)")
    return 1 if interrupted else 0


if __name__ == "__main__":
    sys.exit(main())
