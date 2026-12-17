#!/usr/bin/env python3
"""Propose release years for catalogued tracks that have no year.

READ-ONLY on the vault. Opens the database `mode=ro`, writes ONE CSV and its
own answer cache, and touches no audio file, no tag and no database row. A
person reviews the CSV before anything writes a year.

The album-name pass (`propose_album_names.py`) asked sources by TRACK title and
wrote the year it got from iTunes, MusicBrainz or Discogs. That left 45 blank
years behind: the album-name script writes only `album`, and its
`0-ALREADY IN YOUR LIBRARY` tier never asked an online source. This script asks
the other question: given an album name we now have, what year did the
release come out?

Sources
-------
MusicBrainz release-group search, iTunes album search, Deezer album search
plus album details, and Discogs release search. Last.fm is not asked: its
track.getInfo endpoint has no release date. Local album siblings are shown as
a hint only. Their years are edition years and often reissues (measured on the
live catalogue: "Californication" has 2014 and 2016, "Hybrid Theory" has
2021), so they are never counted as a source vote.

Tiers
-----
  1-AGREED            two or more sources give the same year
  2-<SOURCE> ONLY     one source gives a year
  3-SOURCES DISAGREE  sources give different years; the earliest year is
                      proposed for review (later years are usually reissues)
  4-NO ANSWER         no source gives a year
  NO ALBUM NAME       the catalogue row has no album to search by

Matching rules
--------------
A source result must match BOTH the stored album name and the artist. Album
names are compared through the bracket-aware `album_fill.same_name`, with the
degree/ordinal marks folded (iTunes calls 98°'s album "98º and Rising").
Artist names go through `artist_form.act_key`, so "The Black Eyed Peas" and
"Black Eyed Peas", or "Beyoncé" and "Beyonce", are one act. Compilations,
singles, EPs, live releases and unofficial releases are not used as the album
release year. When one source offers several editions of the album, its
earliest dated edition is used.

Transport failures are NOT answers. They appear in `source_errors`, are not
cached, and are retried on the next run. A successful lookup with no matching
album is cached, like an empty answer in the album-name proposal cache.

Usage
-----
    python3 scripts/album_names/propose_years.py --dry-run
    python3 scripts/album_names/propose_years.py
    python3 scripts/album_names/propose_years.py --out ~/Desktop/MUSAEUS_years_PROPOSED.csv
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from musaeus.artist_form import act_key, natural_form  # noqa: E402
from musaeus.config import MusicConfig  # noqa: E402
from musaeus.mb_pacing import MB_RATE_S  # noqa: E402
from musaeus.network_policy import NetworkPolicy, policy, redact  # noqa: E402
from musaeus.stages import album_fill as af  # noqa: E402
from musaeus.stages.mb_enrich import mb_get  # noqa: E402

DEFAULT_CACHE = Path.home() / ".cache" / "album-years" / "cache.db"
DEFAULT_OUT = Path.home() / "Desktop" / "MUSAEUS_years_PROPOSED.csv"

SOURCES = ("musicbrainz", "itunes", "deezer", "discogs")
MAX_SOURCE_FAILURES = 3
DEEZER_DETAIL_MAX = 12
_ITUNES_URL = "https://itunes.apple.com/search"
_DEEZER_SEARCH_URL = "https://api.deezer.com/search/album"
_DEEZER_ALBUM_URL = "https://api.deezer.com/album/{}"
_DISCOGS_URL = "https://api.discogs.com/database/search"

_DEGREE_MARKS = str.maketrans({"°": "", "º": ""})
_SINGLE_EP_RE = re.compile(r"(?:\s-\s*|\s+)(?:single|ep)\s*$", re.I)

COLUMNS = [
    "archive_id",
    "artist",
    "title",
    "album",
    "genre",
    "proposed_year",
    "confidence",
    "musicbrainz_year",
    "itunes_year",
    "deezer_year",
    "discogs_year",
    "library_sibling_years",
    "note",
    "evidence",
    "source_errors",
    "file_path",
]

CONFIDENCE_ORDER = {
    "1-AGREED": 0,
    "2-MUSICBRAINZ ONLY": 1,
    "2-ITUNES ONLY": 2,
    "2-DEEZER ONLY": 3,
    "2-DISCOGS ONLY": 4,
    "3-SOURCES DISAGREE": 5,
    "4-NO ANSWER": 6,
    "NO ALBUM NAME": 7,
}


class SourceUnavailable(RuntimeError):
    """A source did not answer. Not the same as 'it answered and found nothing'."""


@dataclass
class YearAnswer:
    year: str = ""
    detail: str = ""


class Throttle:
    """Per-source pacing, borrowed from the rates the stages already use."""

    MINIMUMS = {
        "musicbrainz": MB_RATE_S,
        "itunes": af._ITUNES_RATE_S,
        "deezer": af._DEEZER_RATE_S,
        "discogs": af._DISCOGS_RATE_S,
    }

    def __init__(self) -> None:
        self._last: dict[str, float] = {}

    def wait(self, source: str) -> None:
        gap = self.MINIMUMS[source]
        last = self._last.get(source, 0.0)
        delta = time.monotonic() - last
        if delta < gap:
            time.sleep(gap - delta)
        self._last[source] = time.monotonic()


def _clean_album_text(text: str | None) -> str:
    return (text or "").translate(_DEGREE_MARKS)


def _album_matches(candidate: str | None, album: str | None) -> bool:
    """Same album name, bracket- and punctuation-aware, degree marks folded."""
    a, b = _clean_album_text(candidate), _clean_album_text(album)
    return bool(a and b) and af.same_name(a, b)


def _valid_year(value: str | None) -> str:
    """A plausible 4-digit release year, or '' when it is not.

    A year in the future beyond next year is a placeholder, not a date. A year
    before 1900 is not a release year for this library's recordings.
    """
    value = str(value or "").strip()
    if not re.fullmatch(r"\d{4}", value):
        return ""
    year = int(value)
    if year < 1900 or year > datetime.now(timezone.utc).year + 1:
        return ""
    return value


def _year_from_date(value: str | None) -> str:
    """The leading YYYY of an ISO-ish release date, validated."""
    match = re.match(r"\s*(\d{4})", value or "")
    return _valid_year(match.group(1)) if match else ""


def _answer_from_candidates(
    candidates: list[tuple[str, str, str]], source_label: str
) -> YearAnswer:
    """Earliest dated candidate for one source, with a short evidence line."""
    if not candidates:
        return YearAnswer()
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    year, date, title = candidates[0]
    years = sorted({item[0] for item in candidates})
    detail = f"{source_label}: {title}"
    if date and date != year:
        detail += f" ({date})"
    else:
        detail += f" ({year})"
    if len(years) > 1:
        detail += f"; other edition years: {', '.join(years[1:])}"
    return YearAnswer(year=year, detail=detail)


def choose_musicbrainz(groups: list[dict], artist: str, album: str) -> YearAnswer:
    """Earliest studio-album release group matching this artist and album."""
    candidates: list[tuple[str, str, str]] = []
    for group in groups or []:
        if group.get("primary-type") != "Album" or group.get("secondary-types"):
            continue
        title = (group.get("title") or "").strip()
        if not _album_matches(title, album):
            continue
        credits = group.get("artist-credit") or []
        names = [
            (
                credit.get("name")
                or (credit.get("artist") or {}).get("name")
                or ""
            ).strip()
            for credit in credits
        ]
        if not any(name and act_key(name) == act_key(artist) for name in names):
            continue
        date = (group.get("first-release-date") or "").strip()
        year = _year_from_date(date)
        if year:
            candidates.append((year, date, title))
    return _answer_from_candidates(candidates, "MusicBrainz")


def choose_itunes(results: list[dict], artist: str, album: str) -> YearAnswer:
    """Earliest iTunes album matching the artist and album name."""
    candidates: list[tuple[str, str, str]] = []
    for result in results or []:
        title = (result.get("collectionName") or "").strip()
        if not _album_matches(title, album) or _SINGLE_EP_RE.search(title):
            continue
        track_count = result.get("trackCount")
        if isinstance(track_count, int) and track_count < 4:
            continue
        if act_key(result.get("artistName") or "") != act_key(artist):
            continue
        date = (result.get("releaseDate") or "").strip()
        year = _year_from_date(date)
        if year:
            candidates.append((year, date[:10], title))
    return _answer_from_candidates(candidates, "iTunes")


def deezer_matching_items(
    items: list[dict], artist: str, album: str
) -> list[dict]:
    """Deezer search rows that match both the artist and the album name."""
    wanted = act_key(artist)
    matches: list[dict] = []
    for item in items or []:
        title = (item.get("title") or "").strip()
        if not _album_matches(title, album):
            continue
        row_artist = (item.get("artist") or {}).get("name") or ""
        if act_key(row_artist) != wanted:
            continue
        if (item.get("record_type") or "").lower() in ("single", "ep"):
            continue
        matches.append(item)
    return matches


def choose_deezer(details: list[dict], artist: str, album: str) -> YearAnswer:
    """Earliest Deezer album detail matching the artist and album name."""
    candidates: list[tuple[str, str, str]] = []
    wanted = act_key(artist)
    for detail in details or []:
        title = (detail.get("title") or "").strip()
        if not _album_matches(title, album):
            continue
        row_artist = (detail.get("artist") or {}).get("name") or ""
        if row_artist and act_key(row_artist) != wanted:
            continue
        if (detail.get("record_type") or "").lower() in ("single", "ep"):
            continue
        date = (detail.get("release_date") or "").strip()
        year = _year_from_date(date)
        if year:
            candidates.append((year, date, title))
    return _answer_from_candidates(candidates, "Deezer")


def choose_discogs(results: list[dict], artist: str, album: str) -> YearAnswer:
    """Earliest Discogs Album release matching the artist and album name."""
    candidates: list[tuple[str, str, str]] = []
    bad_formats = set(af._DISCOGS_BAD) | {"live"}
    wanted = act_key(artist)
    for result in results or []:
        title = (result.get("title") or "").strip()
        if " - " not in title:
            continue
        who, name = title.split(" - ", 1)
        if act_key(who) != wanted or not _album_matches(name.strip(), album):
            continue
        formats = {fmt.lower() for fmt in (result.get("format") or [])}
        if "album" not in formats or formats & bad_formats:
            continue
        year = _valid_year(result.get("year"))
        if year:
            candidates.append((year, year, name.strip()))
    return _answer_from_candidates(candidates, "Discogs")


def verdict(answers: dict[str, YearAnswer]) -> tuple[str, str, str]:
    """Confidence tier, proposed year and note from the source answers.
    Two agreeing sources are the signal, as in the album-name proposal. When
    sources disagree, the earliest year is proposed and the conflict stays in
    the note: a later year is usually a reissue, while the original release is
    the earlier date. The reviewer still sees every source year.
    """
    valid = {
        source: answer.year
        for source, answer in answers.items()
        if answer.year and _valid_year(answer.year)
    }
    if not valid:
        return "4-NO ANSWER", "", "no source gave a year"
    if len(valid) == 1:
        source, year = next(iter(valid.items()))
        return f"2-{source.upper()} ONLY", year, f"{source} only"
    counts = Counter(valid.values())
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    if ranked[0][1] >= 2 and (len(ranked) == 1 or ranked[1][1] < ranked[0][1]):
        year = ranked[0][0]
        agreeing = [s for s in SOURCES if valid.get(s) == year]
        others = [
            f"{s}={valid[s]}"
            for s in SOURCES
            if s in valid and valid[s] != year
        ]
        note = "Agreed by: " + ", ".join(agreeing)
        if others:
            note += "; other: " + ", ".join(others)
        return "1-AGREED", year, note
    listed = ", ".join(f"{s}={valid[s]}" for s in SOURCES if s in valid)
    earliest = min(valid.values())
    return (
        "3-SOURCES DISAGREE",
        earliest,
        f"Sources disagree; earliest chosen ({earliest}): {listed}",
    )


def _query_text(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").replace("\\", " ").replace('"', " ")).strip()


def _short_error(exc: Exception) -> str:
    text = re.sub(r"\s+", " ", redact(str(exc) or type(exc).__name__)).strip()
    return text[:160]


def _fetch_with_retry(fn):
    """One retry after five seconds for a 429 or 503 transport failure."""
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - keep the source boundary explicit
        message = str(exc)
        if "429" not in message and "503" not in message and "temporarily unavailable" not in message.lower():
            raise
        time.sleep(5)
        return fn()


def _itunes_params(artist: str, album: str) -> str:
    return urllib.parse.urlencode(
        {
            "term": f"{natural_form(artist)} {_clean_album_text(album)}",
            "media": "music",
            "entity": "album",
            "limit": "25",
        }
    )


def _deezer_search_params(artist: str, album: str) -> str:
    return urllib.parse.urlencode(
        {"q": f"{natural_form(artist)} {_clean_album_text(album)}", "limit": "25"}
    )


def _discogs_params(artist: str, album: str) -> str:
    return urllib.parse.urlencode(
        {
            "artist": natural_form(artist),
            "release_title": album,
            "type": "release",
            "per_page": "25",
        }
    )


class Sources:
    """Network adapters. Tests replace these with pure fakes."""

    def __init__(self, throttle: Throttle, discogs_key: str = "", discogs_secret: str = "") -> None:
        self.throttle = throttle
        self.discogs_key = discogs_key
        self.discogs_secret = discogs_secret

    def musicbrainz(self, artist: str, album: str) -> YearAnswer:
        query = (
            f'releasegroup:"{_query_text(album)}" '
            f'AND artist:"{_query_text(natural_form(artist))}"'
        )
        self.throttle.wait("musicbrainz")
        try:
            data = mb_get("release-group", {"query": query, "limit": "25"})
        except urllib.error.HTTPError as exc:
            raise SourceUnavailable(f"MusicBrainz HTTP {exc.code}") from None
        except Exception as exc:  # noqa: BLE001
            raise SourceUnavailable(_short_error(exc)) from None
        groups = data.get("release-groups")
        if not isinstance(groups, list):
            raise SourceUnavailable("MusicBrainz returned no release-groups list")
        return choose_musicbrainz(groups, artist, album)

    def itunes(self, artist: str, album: str) -> YearAnswer:
        self.throttle.wait("itunes")
        try:
            data = _fetch_with_retry(
                lambda: af._get_json(f"{_ITUNES_URL}?{_itunes_params(artist, album)}")
            )
        except Exception as exc:  # noqa: BLE001
            raise SourceUnavailable(_short_error(exc)) from None
        results = data.get("results")
        if not isinstance(results, list):
            raise SourceUnavailable("iTunes returned no results list")
        return choose_itunes(results, artist, album)

    def deezer(self, artist: str, album: str) -> YearAnswer:
        self.throttle.wait("deezer")
        try:
            data = _fetch_with_retry(
                lambda: af._get_json(
                    f"{_DEEZER_SEARCH_URL}?{_deezer_search_params(artist, album)}"
                )
            )
        except Exception as exc:  # noqa: BLE001
            raise SourceUnavailable(_short_error(exc)) from None
        matches = deezer_matching_items(data.get("data") or [], artist, album)
        details: list[dict] = []
        detail_errors: list[str] = []
        for item in matches[:DEEZER_DETAIL_MAX]:
            album_id = item.get("id")
            if not album_id:
                continue
            self.throttle.wait("deezer")
            try:
                detail = _fetch_with_retry(
                    lambda album_id=album_id: af._get_json(
                        _DEEZER_ALBUM_URL.format(album_id)
                    )
                )
            except Exception as exc:  # noqa: BLE001
                # One edition failing must not throw away another edition's
                # answer. Only a total failure is a transport failure.
                detail_errors.append(_short_error(exc))
                continue
            if detail.get("error"):
                detail_errors.append(str(detail.get("error"))[:160])
                continue
            details.append(detail)
        if not details and detail_errors:
            raise SourceUnavailable(detail_errors[0])
        return choose_deezer(details, artist, album)

    def discogs(self, artist: str, album: str) -> YearAnswer:
        if not (self.discogs_key and self.discogs_secret):
            raise SourceUnavailable("Discogs credentials are not configured")
        self.throttle.wait("discogs")
        headers = {
            "Authorization": f"Discogs key={self.discogs_key}, secret={self.discogs_secret}"
        }
        try:
            data = _fetch_with_retry(
                lambda: af._get_json(
                    f"{_DISCOGS_URL}?{_discogs_params(artist, album)}", headers
                )
            )
        except Exception as exc:  # noqa: BLE001
            raise SourceUnavailable(_short_error(exc)) from None
        results = data.get("results")
        if not isinstance(results, list):
            raise SourceUnavailable("Discogs returned no results list")
        return choose_discogs(results, artist, album)


def cache_open(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS answer (
            artist TEXT NOT NULL,
            album TEXT NOT NULL,
            source TEXT NOT NULL,
            year TEXT NOT NULL DEFAULT '',
            detail TEXT NOT NULL DEFAULT '',
            asked_at TEXT DEFAULT (datetime('now')),
            PRIMARY KEY (artist, album, source)
        )
        """
    )
    conn.commit()
    return conn


def cache_get(
    conn: sqlite3.Connection, artist: str, album: str, source: str
) -> YearAnswer | None:
    row = conn.execute(
        "SELECT year, detail FROM answer WHERE artist=? AND album=? AND source=?",
        (natural_form(artist), album, source),
    ).fetchone()
    return YearAnswer(year=row[0] or "", detail=row[1] or "") if row else None


def cache_put(
    conn: sqlite3.Connection, artist: str, album: str, source: str, answer: YearAnswer
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO answer(artist, album, source, year, detail) VALUES (?,?,?,?,?)",
        (natural_form(artist), album, source, answer.year, answer.detail),
    )
    conn.commit()


def load_targets(db_path: Path) -> list[dict]:
    if not db_path.is_file():
        raise SystemExit(f"Vault database not found: {db_path}")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT id, COALESCE(artist,'') AS artist, COALESCE(title,'') AS title,
                   COALESCE(album,'') AS album, COALESCE(genre,'') AS genre,
                   COALESCE(file_path,'') AS file_path
              FROM archive
             WHERE status='CATALOGUED' AND TRIM(COALESCE(year,''))=''
             ORDER BY COALESCE(artist,'') COLLATE NOCASE, COALESCE(title,'') COLLATE NOCASE
            """
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def library_siblings(db_path: Path) -> dict[tuple[str, str], set[str]]:
    """Years already on other rows with the same artist and album (hints only)."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            """
            SELECT artist, album, year FROM archive
             WHERE status='CATALOGUED'
               AND TRIM(COALESCE(artist,''))<>''
               AND TRIM(COALESCE(album,''))<>''
               AND TRIM(COALESCE(year,''))<>''
            """
        ).fetchall()
    finally:
        conn.close()
    index: dict[tuple[str, str], set[str]] = {}
    for artist, album, year in rows:
        key = (act_key(artist), af.norm(_clean_album_text(album)))
        index.setdefault(key, set()).add(str(year))
    return index


def _sibling_key(artist: str, album: str) -> tuple[str, str]:
    return act_key(artist), af.norm(_clean_album_text(album))


def write_csv(rows: list[dict], out: Path) -> None:
    rows.sort(
        key=lambda row: (
            CONFIDENCE_ORDER.get(row["confidence"], 9),
            row["artist"].lower(),
            row["title"].lower(),
            row["archive_id"],
        )
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    part = out.with_name(out.name + ".part")
    with part.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow({column: row.get(column, "") for column in COLUMNS})
    os.replace(part, out)


def _row_result(
    target: dict,
    answers: dict[str, YearAnswer],
    errors: dict[str, str],
    sibling_years: list[str],
) -> dict:
    album = target["album"].strip()
    if not album:
        confidence, proposed, note = (
            "NO ALBUM NAME",
            "",
            "No album name in the catalogue; name the album first.",
        )
    else:
        confidence, proposed, note = verdict(answers)
    evidence = "; ".join(
        answers[source].detail
        for source in SOURCES
        if source in answers and answers[source].detail
    )
    source_errors = "; ".join(
        f"{source}: {errors[source]}" for source in SOURCES if source in errors
    )
    row = {
        "archive_id": target["id"],
        "artist": target["artist"].strip(),
        "title": target["title"].strip(),
        "album": album,
        "genre": target["genre"].strip(),
        "proposed_year": proposed,
        "confidence": confidence,
        "library_sibling_years": ", ".join(sibling_years),
        "note": note,
        "evidence": evidence,
        "source_errors": source_errors,
        "file_path": target["file_path"],
    }
    for source in SOURCES:
        answer = answers.get(source)
        row[f"{source}_year"] = answer.year if answer and answer.year else ""
    return row


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, help="default: the catalogue in MUSAEUS settings")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument(
        "--dry-run", action="store_true", help="count the targets; no network and no CSV"
    )
    args = parser.parse_args(argv)

    if args.db is None:
        try:
            args.db = MusicConfig.from_env().db_path
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2

    targets = load_targets(args.db)
    with_album = [row for row in targets if row["album"].strip()]
    without_album = [row for row in targets if not row["album"].strip()]
    print(f"blank-year catalogued rows : {len(targets):,}")
    print(f"  with an album to search  : {len(with_album):,}")
    print(f"  no album name (skipped)  : {len(without_album):,}")
    if args.dry_run:
        print("DRY RUN -- no network and no CSV written.")
        return 0

    try:
        cfg = MusicConfig.from_env()
    except ValueError:
        cfg = None
    discogs_key = (cfg.discogs_consumer_key if cfg else None) or os.environ.get(
        "DISCOGS_CONSUMER_KEY", ""
    )
    discogs_secret = (cfg.discogs_consumer_secret if cfg else None) or os.environ.get(
        "DISCOGS_CONSUMER_SECRET", ""
    )
    active_sources = [
        source for source in SOURCES if source != "discogs" or (discogs_key and discogs_secret)
    ]
    print(f"sources active             : {', '.join(active_sources)}")
    if "discogs" not in active_sources:
        print("note: no Discogs key/secret -- Discogs not asked")
    print(f"answer cache               : {args.cache}")
    print()

    cache = cache_open(args.cache)
    throttle = Throttle()
    sources = Sources(
        throttle,
        discogs_key=discogs_key,
        discogs_secret=discogs_secret,
    )
    call = {
        "musicbrainz": sources.musicbrainz,
        "itunes": sources.itunes,
        "deezer": sources.deezer,
        "discogs": sources.discogs,
    }
    siblings = library_siblings(args.db)
    rows: list[dict] = []
    failures: Counter = Counter()
    disabled: dict[str, str] = {}
    fail_streak: Counter = Counter()

    try:
        with policy(NetworkPolicy.ALLOWED):
            for n, target in enumerate(targets, 1):
                album = target["album"].strip()
                if not album:
                    answers: dict[str, YearAnswer] = {}
                    errors: dict[str, str] = {}
                else:
                    answers = {}
                    errors = {}
                    for source in active_sources:
                        if source in disabled:
                            errors[source] = disabled[source]
                            continue
                        cached = cache_get(cache, target["artist"], album, source)
                        if cached is not None:
                            answers[source] = cached
                            continue
                        try:
                            answer = call[source](target["artist"], album)
                        except Exception as exc:  # noqa: BLE001
                            message = _short_error(exc)
                            errors[source] = message
                            failures[source] += 1
                            fail_streak[source] += 1
                            if fail_streak[source] >= MAX_SOURCE_FAILURES:
                                disabled[source] = (
                                    f"skipped after {MAX_SOURCE_FAILURES} failures: {message}"
                                )
                            continue
                        fail_streak[source] = 0
                        answers[source] = answer
                        cache_put(cache, target["artist"], album, source, answer)
                sibling_years = sorted(
                    siblings.get(_sibling_key(target["artist"], album), set())
                )
                rows.append(_row_result(target, answers, errors, sibling_years))
                if n % 5 == 0 or n == len(targets):
                    print(f"  {n:,}/{len(targets):,} processed", flush=True)
    finally:
        cache.close()

    write_csv(rows, args.out)
    counts = Counter(row["confidence"] for row in rows)
    print()
    for key in sorted(counts, key=lambda name: CONFIDENCE_ORDER.get(name, 9)):
        print(f"  {key:<20} {counts[key]:>4}")
    flagged = sum(1 for row in rows if row["proposed_year"])
    print(f"  {'with proposed year':<20} {flagged:>4}")
    if failures:
        print("  source failures:")
        for source in SOURCES:
            if failures[source]:
                print(f"    {source:<14} {failures[source]:>4}")
    print(f"\n-> {args.out}")
    print("Nothing was written to the database or to any audio file.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
