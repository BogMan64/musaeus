"""Genre suggestions from MusicBrainz and Wikipedia (Grey, 2026-10-11).

Grey's genre review on 2026-10-11 was done by hand with chat2: a sheet of
artists, a look at what MusicBrainz and Wikipedia call each one, and a
decision per artist. Grey asked for MUSAEUS to do the looking:

    musaeus genre-suggest generate     look each act up, write a sheet
    musaeus genre-suggest apply SHEET  load the rows Grey approved

What it asks:

  MusicBrainz   the artist's genre votes (artist/<mbid>?inc=genres). The
                act's MBID comes from the catalogue (mb_artist_id), or a name
                search with mb_enrich's own guard ("Dion" is not Celine Dion).
  Wikipedia     the "genre" field of the article's infobox. The article is
                found through MusicBrainz's own link to it (a Wikipedia or
                Wikidata relation), never by guessing a title.

Every answer is mapped to Genre_Allowed.txt -- an exact match or a
Genre_Canonical_Map.txt rule, never a fuzzy guess -- and what does not map
is listed on the sheet, so the map can learn it. Every request goes through
the network gateway.

The composer canon is a local signal: an exact canonical composer name in an
artist credit or title prefix, or a composer catalogue number in a title,
proposes Classical. MasterLaw keeps the final word, so a deliberate
exception such as George Gershwin = Jazz stays Jazz.

It never changes a genre by itself. `generate` reads the catalogue (read-only)
and writes a sheet. `apply` changes MasterLaw.csv only for the rows Grey
marked, after a backup, under the masters lock; the next GenreValidate (Act 1)
then brings the library to it.
"""

from __future__ import annotations

import contextlib
import csv
import datetime
import json
import logging
import os
import re
import shutil
import sqlite3
import time
import urllib.error
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from .mb_pacing import MB_RATE_S
from .net import user_agent
from .network_policy import check as _network_check
from .safe_save import fsync_file

logger = logging.getLogger(__name__)

_WIKI_API = "https://en.wikipedia.org/w/api.php"
_WIKIDATA = "https://www.wikidata.org/wiki/Special:EntityData"
_TIMEOUT_S = 15
_MB_PAUSE_S = MB_RATE_S
_WIKI_PAUSE_S = 1.0
_BUSY_WAIT_S = 30
_BUSY_TRIES = 3
#: No answers this many acts in a row: the network or a service is down, and
#: going on would spend an hour learning nothing (pre-merge review of #188).
_GIVE_UP_AFTER = 5

#: The sheet's columns, in order. Grey marks `approve` (yes) and may type a
#: different genre over `suggested_genre`; nothing else is read back.
SHEET_FIELDS = [
    "approve",
    "artist",
    "songs",
    "current_genre",
    "suggested_genre",
    "agreement",
    "musicbrainz",
    "wikipedia",
    "not_in_vocabulary",
    "notes",
]

_APPROVED = {"yes", "y", "x"}

#: Grey's finer choices inside a broad genre the sources use. MusicBrainz and
#: Wikipedia say "pop", never "classic pop", so an act Grey ruled Classic Pop
#: would always come back as plain Pop. Grey, 2026-10-11: the finer genre
#: stands, and such acts are left off the sheet.
_FINER_THAN = {"Pop": frozenset({"classic pop", "modern pop", "french pop"})}


#: A name search that found nothing. Not cached: it is as often the name
#: check as a real absence ("Hall & Oates"), so the next run asks again.
NOT_FOUND = "MusicBrainz has no act by this name"
#: MusicBrainz answered and Wikipedia did not: shown, not cached.
WIKI_UNAVAILABLE = "Wikipedia did not answer -- asked again next time"


class LookupUnavailable(Exception):
    """No answer was obtained (timeout, 5xx, refused by the gateway): the act
    is not cached, so the next run asks again."""


# ── What the vocabulary understands ──────────────────────────────────────────


class Vocabulary:
    """Genre_Allowed.txt plus Genre_Canonical_Map.txt -- exact or mapped only.

    GenreCanon.resolve() falls back to a fuzzy match, which is fine for a
    tag that is already nearly a genre and wrong for a suggestion: "art pop"
    and "pop" are 80% alike and not the same advice. So this asks the same
    two files without the fuzzy step.
    """

    def __init__(self, allowed_path: Path, map_path: Path) -> None:
        from .canon.genre import GenreCanon

        canon = GenreCanon(allowed_path, map_path)
        self.allowed: set[str] = set(canon.all_allowed())
        self._lower = {g.lower(): g for g in self.allowed}
        self._map = dict(canon._map)  # lower raw -> canonical
        #: Sibling file read by generate(); callers with only a Vocabulary
        #: do not need to thread a second path.
        self.composer_canon_path = allowed_path.with_name("Composer_Canon.tsv")

    def resolve(self, raw: str) -> str | None:
        r = (raw or "").strip().lower()
        if not r:
            return None
        forms = (r, r.removesuffix(" music"), r.replace("-", " "), r.replace(" ", "-"))
        # Every exact form before any map rule: "doo-wop" is Doo Wop (allowed
        # since 2026-09-05), not the older map rule's Rock N'Roll. And a map
        # target outside Genre_Allowed.txt is no suggestion -- apply would
        # refuse it (pre-merge review of #188).
        for cand in forms:
            if cand in self._lower:
                return self._lower[cand]
        for cand in forms:
            mapped = self._map.get(cand)
            if mapped and mapped.lower() in self._lower:
                return self._lower[mapped.lower()]
        return None

    def canonical(self, typed: str) -> str | None:
        """A genre Grey typed, as Genre_Allowed.txt spells it, or None."""
        return self._lower.get((typed or "").strip().lower())


# ── Composer canon as a Classical signal ─────────────────────────────────────


def composer_classical_signal(
    credits: Iterable[str], titles: Iterable[str], canon: dict[str, str]
) -> str | None:
    """Return why the composer canon says Classical, or None.

    Only two signals count: a whole comma-separated part of an artist credit
    or a title prefix is an exact canonical composer name (not a short variant
    or a performer alias the canon keeps for filing), or a title carries a
    composer catalogue number (BWV, RV, HWV, ...). The caller decides whether
    MasterLaw overrides the signal.
    """
    from .stages.classical_composer import (
        canonical_composer_at_title_prefix,
        canonical_composer_names,
        composer_for,
    )

    canonical = canonical_composer_names(canon)
    for credit in credits:
        for part in (credit or "").split(","):
            name = canonical.get(part.strip().lower())
            if name:
                return f"exact canonical composer name ({name})"
    for title in titles:
        composer, how = composer_for("", title or "", canon)
        if composer and how == "catalogue number":
            return f"composer catalogue number ({composer})"
        name = canonical_composer_at_title_prefix(title or "", canon)
        if name:
            return f"exact canonical composer name ({name})"
    return None


def composer_signals_for_rows(
    rows_by_lead: dict[str, list[tuple[str, str]]], canon: dict[str, str]
) -> dict[str, str]:
    """Map each lead act with a composer signal to the reason for Classical."""
    signals: dict[str, str] = {}
    for lead, entries in rows_by_lead.items():
        signal = composer_classical_signal(
            [artist for artist, _title in entries],
            [title for _artist, title in entries],
            canon,
        )
        if signal:
            signals[lead] = signal
    return signals


def catalogue_composer_signals(conn: sqlite3.Connection, canon: dict[str, str]) -> dict[str, str]:
    """Map each lead act with a composer signal to the reason for Classical."""
    return composer_signals_for_rows(_catalogue_act_rows(conn)[1], canon)


# ── Reading a Wikipedia infobox ──────────────────────────────────────────────

_REF = re.compile(r"<ref[^>]*/>|<ref[^>]*>.*?</ref>", re.S | re.I)
_COMMENT = re.compile(r"<!--.*?-->", re.S)
_LINK = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")
_GENRE_FIELD = re.compile(r"^\s*\|\s*genres?\s*=(.*?)(?=^\s*\|\s*[\w ]+=|\Z)", re.S | re.M | re.I)
_INNERMOST = re.compile(r"\{\{([^{}]*)\}\}")
_TEMPLATE_NAMES = {"hlist", "flatlist", "plainlist", "ubl", "unbulleted list", "flat list"}
#: Templates that only format what they hold: their content is kept.
_WRAPPERS = {"nowrap", "nobr", "small", "nobold", "noitalic"}


def infobox_genres(wikitext: str) -> list[str]:
    """The genres in an infobox's "genre" field, in the order given.

    Handles links ([[Rock music|Rock]] -> "Rock"), {{hlist|..}} and
    {{flatlist| * ..}} lists, references and comments.
    """
    m = _GENRE_FIELD.search(wikitext or "")
    if not m:
        return []
    value = _COMMENT.sub("", _REF.sub("", m.group(1)))
    value = _within_the_field(value)
    value = _LINK.sub(lambda x: x.group(2) or x.group(1), value)
    # Templates from the inside out: a list template gives its items and a
    # wrapper ({{nowrap|..}}) its content; any other ({{citation needed}},
    # {{sfn|..}}, {{efn|a note}}) is dropped,
    # or its name and arguments read as genres (pre-merge review of #188).
    while True:
        inner = _INNERMOST.search(value)
        if not inner:
            break
        name, _, args = inner.group(1).partition("|")
        kind = name.strip().lower()
        keep = "|" + args + "|" if kind in _TEMPLATE_NAMES or kind in _WRAPPERS else "|"
        value = value[: inner.start()] + keep + value[inner.end() :]
    out: list[str] = []
    for part in re.split(r"[|\n*,•·]|<br\s*/?>", value):
        g = re.sub(r"\s+", " ", part).strip(" '\"")
        if not g or g.lower() in _TEMPLATE_NAMES or "=" in g:
            continue
        if g not in out:
            out.append(g)
    return out


def _within_the_field(value: str) -> str:
    """Cut where the field's own braces end: the genre field written last
    runs into the "}}" that closes the infobox."""
    depth = 0
    i = 0
    while i < len(value) - 1:
        pair = value[i : i + 2]
        if pair == "{{":
            depth += 1
            i += 2
            continue
        if pair == "}}":
            if depth == 0:
                return value[:i]
            depth -= 1
            i += 2
            continue
        i += 1
    return value


# ── The lookups (each one through the gateway) ───────────────────────────────


def _get_json(url: str, gate: str) -> dict:
    req = Request(url, headers={"User-Agent": user_agent()})
    for attempt in range(_BUSY_TRIES):
        try:
            # Inside the try: a gateway refusal is "no answer" like a timeout --
            # the act is asked again next time, never recorded as looked up.
            _network_check(gate)
            with urlopen(req, timeout=_TIMEOUT_S) as resp:
                data: dict = json.loads(resp.read().decode("utf-8"))
                return data
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return {}
            if exc.code in (429, 503) and attempt < _BUSY_TRIES - 1:
                # The service asked us to slow down. 185 of the first full run's
                # 187 no-answers were Wikipedia's 429 at a 0.2 s pace and one
                # 5 s retry (2026-10-12): now 1 s between pages, and 30 s,
                # twice, or what Retry-After asks.
                after = exc.headers.get("Retry-After") if exc.headers is not None else None
                try:
                    wait = max(int(str(after).strip()), 0) if after else _BUSY_WAIT_S
                except ValueError:  # an HTTP date, or anything odd
                    wait = _BUSY_WAIT_S
                time.sleep(min(wait, 120))
                continue
            raise LookupUnavailable(f"{gate}: HTTP {exc.code}") from exc
        except Exception as exc:  # timeout, DNS, a gateway refusal
            raise LookupUnavailable(f"{gate}: {exc}") from exc
    raise LookupUnavailable(f"{gate}: still busy")


@dataclass
class Found:
    """What the sources said about one act."""

    mbid: str | None = None
    musicbrainz: list[tuple[str, int]] = field(default_factory=list)  # (genre, votes)
    wikipedia: list[str] = field(default_factory=list)
    note: str = ""


def look_up(artist: str, mbid: str | None) -> Found:
    """Ask MusicBrainz, then the Wikipedia article it links to."""
    from .stages import mb_enrich

    found = Found(mbid=mbid)
    if not found.mbid:
        time.sleep(_MB_PAUSE_S)
        try:
            hit = mb_enrich.search_artist(artist)
        except mb_enrich.LookupUnavailable as exc:
            raise LookupUnavailable(str(exc)) from exc
        if hit is None:
            found.note = NOT_FOUND
            return found
        found.mbid = hit[0]
    time.sleep(_MB_PAUSE_S)
    try:
        data = mb_enrich.mb_get(
            f"artist/{found.mbid}",
            {"inc": "genres+url-rels"},
        )
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            data = {}
        else:
            raise LookupUnavailable(f"MusicBrainz: HTTP {exc.code}") from exc
    except Exception as exc:  # timeout, DNS, a gateway refusal
        raise LookupUnavailable(f"MusicBrainz: {exc}") from exc
    if not data:
        found.note = "MusicBrainz returned nothing for this act's MBID"
    found.musicbrainz = sorted(
        ((g["name"], int(g.get("count") or 0)) for g in data.get("genres", []) if g.get("name")),
        key=lambda gc: -gc[1],
    )
    try:
        # Wikidata (for the title) is Wikimedia too, and refuses the same way:
        # a refusal there keeps MusicBrainz's answer as well (pre-merge review
        # of #193).
        title = _wikipedia_title(data.get("relations", []))
    except LookupUnavailable:
        found.note = WIKI_UNAVAILABLE
        return found
    if title:
        time.sleep(_WIKI_PAUSE_S)
        try:
            page = _get_json(
                _WIKI_API
                + "?"
                + urlencode(
                    {
                        "action": "parse",
                        "page": title,
                        "prop": "wikitext",
                        "section": "0",
                        "format": "json",
                        "formatversion": "2",
                        "redirects": "1",
                    }  # fmt: skip
                ),
                _WIKI_API,
            )
        except LookupUnavailable:
            # MusicBrainz answered; Wikipedia did not. The act keeps what
            # MusicBrainz said, is not cached, and Wikipedia is asked next time.
            found.note = WIKI_UNAVAILABLE
            return found
        found.wikipedia = infobox_genres((page.get("parse") or {}).get("wikitext", ""))
    else:
        found.note = "no Wikipedia article linked from MusicBrainz"
    return found


def _wikipedia_title(relations: Iterable[dict]) -> str | None:
    rels = list(relations)
    for r in rels:
        url = ((r.get("url") or {}).get("resource")) or ""
        m = re.match(r"https?://en\.wikipedia\.org/wiki/(.+)$", url)
        if r.get("type") == "wikipedia" and m:
            from urllib.parse import unquote

            return unquote(m.group(1)).replace("_", " ")
    for r in rels:
        url = ((r.get("url") or {}).get("resource")) or ""
        m = re.search(r"wikidata\.org/wiki/(Q\d+)", url)
        if r.get("type") == "wikidata" and m:
            time.sleep(_WIKI_PAUSE_S)
            q = m.group(1)
            data = _get_json(f"{_WIKIDATA}/{quote(q)}.json", _WIKIDATA)
            site = ((data.get("entities") or {}).get(q) or {}).get("sitelinks", {})
            title = (site.get("enwiki") or {}).get("title")
            if title:
                return str(title)
    return None


# ── One suggestion per act ───────────────────────────────────────────────────


@dataclass
class Suggestion:
    genre: str | None
    agreement: str
    unmapped: list[str]


def suggest(found: Found, vocab: Vocabulary) -> Suggestion:
    """MusicBrainz's most-voted genre and Wikipedia's first, as Grey's genres.

    When they agree, that is the suggestion. When they differ, MusicBrainz's
    (counted votes) is suggested and Wikipedia's shown beside it -- Grey picks.
    """
    unmapped: list[str] = []
    votes: dict[str, int] = {}
    for raw, n in found.musicbrainz:
        g = vocab.resolve(raw)
        if g:
            votes[g] = votes.get(g, 0) + max(n, 1)
        elif raw not in unmapped:
            unmapped.append(raw)
    wiki: list[str] = []
    for raw in found.wikipedia:
        g = vocab.resolve(raw)
        if g:
            if g not in wiki:
                wiki.append(g)
        elif raw not in unmapped:
            unmapped.append(raw)
    mb_top = max(votes, key=lambda g: votes[g]) if votes else None
    wiki_top = wiki[0] if wiki else None
    if mb_top and wiki_top:
        if mb_top == wiki_top:
            return Suggestion(mb_top, "both agree", unmapped)
        return Suggestion(mb_top, f"differ: Wikipedia says {wiki_top}", unmapped)
    if mb_top:
        return Suggestion(mb_top, "MusicBrainz only", unmapped)
    if wiki_top:
        return Suggestion(wiki_top, "Wikipedia only", unmapped)
    return Suggestion(None, "nothing in the vocabulary", unmapped)


# ── generate ─────────────────────────────────────────────────────────────────


def _catalogue_act_rows(
    conn: sqlite3.Connection,
) -> tuple[list[tuple[str, str | None, int]], dict[str, list[tuple[str, str]]]]:
    """Return the acts and each act's (artist credit, title) rows.

    One scan gives catalogue_acts and the composer signal the same lead
    grouping, so the two cannot disagree about whose record is whose.
    """
    from .artist_form import folder_artist

    cols = {r[1] for r in conn.execute("PRAGMA table_info(archive)")}
    mbid = "mb_artist_id" if "mb_artist_id" in cols else "NULL"
    mbname = "mb_artist_name" if "mb_artist_name" in cols else "NULL"
    acts: dict[str, list] = {}
    leads: dict[str, int] = {}
    groups: dict[tuple[str, str | None, str | None], int] = {}
    rows_by_lead: dict[str, list[tuple[str, str]]] = {}
    for artist, mb_id, mb_name, title in conn.execute(
        f"SELECT artist, {mbid}, {mbname}, title FROM archive "
        "WHERE status = 'CATALOGUED' AND artist IS NOT NULL AND trim(artist) != ''"
    ):
        key = (artist, mb_id, mb_name)
        groups[key] = groups.get(key, 0) + 1
        lead = folder_artist(artist, mb_name)
        if lead:
            rows_by_lead.setdefault(lead, []).append((artist or "", title or ""))
    for (artist, mb_id, mb_name), n in sorted(
        groups.items(), key=lambda kv: (kv[0][0], kv[0][1] or "", kv[0][2] or "")
    ):
        lead = folder_artist(artist, mb_name)
        if lead != artist:
            if lead:
                leads[lead] = leads.get(lead, 0) + n
            continue
        a = acts.setdefault(artist, [None, 0, 0])
        if mb_id and n > a[2]:
            a[0], a[2] = mb_id, n
        a[1] += n
    # A lead with no songs under its own name ("Tony Orlando" of "Tony
    # Orlando, Dawn") is still the act the credits follow, so it is asked
    # about too (pre-merge review of #188).
    for lead, n in leads.items():
        if lead not in acts:
            acts[lead] = [None, n, 0]
    result = sorted(((k, v[0], v[1]) for k, v in acts.items()), key=lambda t: t[0].lower())
    return result, rows_by_lead


def catalogue_acts(conn: sqlite3.Connection) -> list[tuple[str, str | None, int]]:
    """(artist, MBID, songs) for each act that files under its own name.

    A credit ("X feat. Y", "X & The Band" filed under X) takes its lead's
    genre (Grey, 2026-10-06), so only the lead is asked about.
    """
    return _catalogue_act_rows(conn)[0]


def _load_cache(path: Path) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data: dict = json.load(fh)
            return data
    except (OSError, ValueError):
        return {}


def _write_aside(path: Path, write: Callable[[Path], None]) -> None:
    """Write beside *path*, then rename over it."""
    part = path.with_name(path.name + ".part")
    try:
        write(part)
        fsync_file(part)
        os.replace(part, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(part)
        raise


def _save_cache(path: Path, cache: dict) -> None:
    def write(p: Path) -> None:
        with open(p, "w", encoding="utf-8") as fh:
            json.dump(cache, fh, ensure_ascii=False, indent=1, sort_keys=True)

    _write_aside(path, write)


@dataclass
class Report:
    acts: int = 0
    asked: int = 0
    from_cache: int = 0
    unavailable: int = 0
    agree_with_law: int = 0
    no_suggestion: int = 0
    rows: int = 0
    gave_up: bool = False
    wiki_unavailable: int = 0
    finer_kept: int = 0
    composer_law_kept: int = 0
    unmapped: dict[str, int] = field(default_factory=dict)


def generate(
    conn: sqlite3.Connection,
    law,
    vocab: Vocabulary,
    cache_path: Path,
    out_path: Path,
    *,
    limit: int | None = None,
    refresh: bool = False,
    lookup: Callable[[str, str | None], Found] = look_up,
    progress: Callable[[str], None] = lambda s: None,
    new_only: bool = False,
    composer_canon: dict[str, str] | None = None,
) -> Report:
    """Look each act up and write the review sheet. Reads the catalogue only."""
    if out_path.exists():
        # It may hold Grey's marks: a second run the same day wiped them
        # (pre-merge review of #188).
        raise FileExistsError(
            f"{out_path} already exists -- apply it, or move it, or pass --out for a new sheet"
        )
    rep = Report()
    cache = {} if refresh else _load_cache(cache_path)
    if composer_canon is None:
        from .stages.classical_composer import load_composer_canon

        composer_canon = load_composer_canon(vocab.composer_canon_path)
    acts, rows_by_lead = _catalogue_act_rows(conn)
    rep.acts = len(acts)
    signals = composer_signals_for_rows(rows_by_lead, composer_canon)
    rows: list[dict] = []
    try:
        _collect(
            acts,
            cache,
            cache_path,
            law,
            vocab,
            rows,
            rep,
            limit,
            lookup,
            progress,
            new_only,
            composer_signals=signals,
        )
    finally:
        # Kept even when the run is stopped: what was fetched is not fetched again.
        _save_cache(cache_path, cache)

    def write(p: Path) -> None:
        with open(p, "w", encoding="utf-8-sig", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=SHEET_FIELDS)
            w.writeheader()
            w.writerows(rows)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    _write_aside(out_path, write)
    rep.rows = len(rows)
    return rep


def _collect(
    acts,
    cache,
    cache_path,
    law,
    vocab,
    rows,
    rep,
    limit,
    lookup,
    progress,
    new_only=False,
    composer_signals: dict[str, str] | None = None,
) -> None:
    failed_in_a_row = 0
    wiki_refused_in_a_row = 0
    classical = vocab.canonical("Classical")
    for i, (artist, mbid, songs) in enumerate(acts, 1):
        signal = (composer_signals or {}).get(artist)
        composer_signal = signal if classical else None
        current = law.genre_for(artist) or ""
        if composer_signal and current and not law.agrees(artist, classical):
            # MasterLaw keeps its exception: George Gershwin = Jazz stays Jazz.
            rep.composer_law_kept += 1
            continue

        found: Found | None = None
        hit = cache.get(artist)
        if hit is not None:
            found = Found(hit.get("mbid"), [tuple(x) for x in hit.get("musicbrainz", [])],
                          list(hit.get("wikipedia", [])), hit.get("note", ""))  # fmt: skip
            rep.from_cache += 1
            if new_only:
                # A second pass: the sheet holds only the acts asked this run,
                # so it does not repeat a sheet Grey is already marking.
                continue
        else:
            # Tries count toward --limit, answered or not. A composer signal is
            # local, so a failed lookup falls back to it rather than dropping
            # the act.
            if limit is not None and rep.asked + rep.unavailable >= limit:
                if not composer_signal:
                    continue
            elif failed_in_a_row >= _GIVE_UP_AFTER:
                if not composer_signal:
                    rep.gave_up = True
                    continue
            else:
                try:
                    found = lookup(artist, mbid)
                except LookupUnavailable as exc:
                    rep.unavailable += 1
                    failed_in_a_row += 1
                    progress(f"  ? {artist}: no answer ({exc})")
                    if failed_in_a_row == _GIVE_UP_AFTER:
                        progress(
                            f"  {_GIVE_UP_AFTER} acts in a row got no answer: not asking more this run"
                        )
                    if not composer_signal:
                        continue
                else:
                    failed_in_a_row = 0
                    rep.asked += 1
                    if found.note == WIKI_UNAVAILABLE:
                        # Each refusal costs a minute of waiting: after a few in a row
                        # Wikipedia is down for us, and the run stops rather than
                        # sitting silent for hours (pre-merge review of #193).
                        rep.wiki_unavailable += 1
                        wiki_refused_in_a_row += 1
                        progress(f"  ~ {artist}: Wikipedia did not answer (MusicBrainz did)")
                        if wiki_refused_in_a_row >= _GIVE_UP_AFTER:
                            failed_in_a_row = _GIVE_UP_AFTER
                            progress(
                                f"  Wikipedia refused {_GIVE_UP_AFTER} acts in a row: not asking more this run"
                            )
                    else:
                        wiki_refused_in_a_row = 0
                    if found.note not in (NOT_FOUND, WIKI_UNAVAILABLE):
                        cache[artist] = {
                            "mbid": found.mbid,
                            "musicbrainz": found.musicbrainz,
                            "wikipedia": found.wikipedia,
                            "note": found.note,
                            "asked": datetime.date.today().isoformat(),
                        }
                    if rep.asked % 25 == 0:
                        _save_cache(cache_path, cache)
                        progress(f"  {i:,} of {len(acts):,} acts")

        if found is None:
            # Only a composer-signal act reaches here without lookup evidence.
            assert classical and composer_signal
            s = Suggestion(classical, f"composer canon: {composer_signal}", [])
            note = "lookup unavailable; composer canon signal only"
            musicbrainz = wikipedia = ""
        else:
            s = suggest(found, vocab)
            for raw in s.unmapped:
                rep.unmapped[raw] = rep.unmapped.get(raw, 0) + 1
            if composer_signal:
                s = Suggestion(classical, f"composer canon: {composer_signal}", s.unmapped)
            note = found.note
            musicbrainz = "; ".join(f"{g} ({n})" for g, n in found.musicbrainz[:6])
            wikipedia = "; ".join(found.wikipedia[:6])
        if s.genre is None:
            rep.no_suggestion += 1
            continue
        if current and law.agrees(artist, s.genre):
            rep.agree_with_law += 1
            continue
        if current.lower() in _FINER_THAN.get(s.genre, frozenset()):
            rep.finer_kept += 1
            continue
        rows.append(
            {
                "approve": "",
                "artist": artist,
                "songs": songs,
                "current_genre": current,
                "suggested_genre": s.genre,
                "agreement": s.agreement,
                "musicbrainz": musicbrainz,
                "wikipedia": wikipedia,
                "not_in_vocabulary": "; ".join(s.unmapped[:6]),
                "notes": note,
            }
        )


# ── apply ────────────────────────────────────────────────────────────────────


@dataclass
class Applied:
    changed: list[tuple[str, str, str]] = field(default_factory=list)  # artist, was, now
    added: list[tuple[str, str]] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    backup: Path | None = None


def apply(sheet: Path, law_path: Path, vocab: Vocabulary, *, dry_run: bool = False) -> Applied:
    """Load the approved rows of *sheet* into MasterLaw.csv.

    Only rows marked yes. The genre is the one in suggested_genre (Grey may
    have typed another); it must be in Genre_Allowed.txt, in any letter case.
    MasterLaw keeps its CRLF lines and every row not approved is left byte for
    byte. A backup is made first; the new file is written aside, read back
    and checked, then renamed over the old one.
    """
    from .canon.genre_law import GenreLaw

    res = Applied()
    with open(sheet, encoding="utf-8-sig", newline="") as fh:
        approved = [
            r for r in csv.DictReader(fh) if (r.get("approve") or "").strip().lower() in _APPROVED
        ]
    wanted: dict[str, tuple[str, str]] = {}  # law key -> (artist, genre)
    for r in approved:
        artist = (r.get("artist") or "").strip()
        typed = (r.get("suggested_genre") or "").strip()
        genre = vocab.canonical(typed)
        if not artist:
            continue
        if not genre:
            res.refused.append(
                f"{artist}: {typed!r} is not in Genre_Allowed.txt -- check the spelling"
                if typed
                else f"{artist}: approved, but no genre in suggested_genre"
            )
            continue
        wanted[GenreLaw._key(artist)] = (artist, genre)

    raw = law_path.read_bytes().decode("utf-8")
    if "\n" in raw.replace("\r\n", ""):
        # MasterLaw is CRLF; a line split any other way would be appended
        # as a duplicate and leave mixed endings (pre-merge review of #188).
        raise ValueError(f"{law_path.name} has lines not ending in CRLF -- not changed")
    lines = raw.split("\r\n")
    header, body = lines[0], lines[1:]
    seen: set[str] = set()
    out = [header]
    for line in body:
        if not line:
            out.append(line)
            continue
        row = next(csv.reader([line]))
        key = GenreLaw._key(row[0]) if row else ""
        if key in wanted and len(row) >= 2:
            artist, genre = wanted[key]
            seen.add(key)
            # The law is the authority on spelling. Sanitize writes "/" as
            # "-", so an approved "R&B/Funk/Soul" over a law row that says
            # "R&B-Funk-Soul" is not a change to make; _norm is the one rule
            # for that pair.
            if GenreLaw._norm(row[1].strip()) != GenreLaw._norm(genre):
                res.changed.append((row[0], row[1], genre))
                line = _csv_line([row[0], genre, *row[2:]])
        out.append(line)
    tail = out.pop() if out and out[-1] == "" else None
    for key, (artist, genre) in wanted.items():
        if key not in seen:
            res.added.append((artist, genre))
            out.append(_csv_line([artist, genre]))
    if tail is not None:
        out.append(tail)
    if dry_run or not (res.changed or res.added):
        return res

    stamp = datetime.datetime.now().strftime("%Y%m%dT%H%M%S")
    res.backup = law_path.with_name(f"{law_path.name}.bak.pre_genre_suggestions_{stamp}")
    shutil.copy2(law_path, res.backup)
    new = "\r\n".join(out).encode("utf-8")

    def write(p: Path) -> None:
        p.write_bytes(new)
        check = GenreLaw(p)
        for _key, (artist, genre) in wanted.items():
            got = check.genre_for(artist)
            # _norm for the same reason as the write: a row left with the
            # law's own spelling is not a failed write.
            if got is None or GenreLaw._norm(got) != GenreLaw._norm(genre):
                raise ValueError(f"MasterLaw did not read back {artist!r} as {genre!r}")

    _write_aside(law_path, write)
    return res


def _csv_line(fields: list[str]) -> str:
    from io import StringIO

    buf = StringIO()
    csv.writer(buf, lineterminator="").writerow(fields)
    return buf.getvalue()


# ── Commands ─────────────────────────────────────────────────────────────────


def default_sheet() -> Path:
    return Path.home() / "Desktop" / f"MUSAEUS_genre_suggestions_{datetime.date.today()}.csv"


def cmd_generate(
    *, dry_run: bool, limit: int | None, refresh: bool, out: str | None, new_only: bool = False
) -> int:
    from .canon.genre_law import GenreLaw
    from .config import get_config
    from .network_policy import NetworkPolicy, policy

    cfg = get_config()
    vocab = Vocabulary(cfg.meta_dir / "Genre_Allowed.txt", cfg.meta_dir / "Genre_Canonical_Map.txt")
    if not vocab.allowed:
        print("ERROR: Genre_Allowed.txt is missing or empty -- nothing to map to.")
        return 1
    law = GenreLaw(cfg.meta_dir / "MasterLaw.csv")
    cache_path = cfg.meta_dir / "genre_suggestions_cache.json"
    conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
    try:
        acts = catalogue_acts(conn)
        cached = _load_cache(cache_path)
        to_ask = [a for a, _m, _n in acts if refresh or a not in cached]
        if dry_run:
            print(f"\nMusaeus genre-suggest generate [DRY RUN]\n  acts: {len(acts):,}")
            print(f"  already looked up: {len(acts) - len(to_ask):,}")
            n = len(to_ask) if limit is None else min(limit, len(to_ask))
            print(f"  would look up: {n:,} (about {n * 10 / 60:.0f} min; nothing asked now)")
            return 0
        sheet = Path(out).expanduser() if out else default_sheet()
        if sheet.exists():
            print(f"ERROR: {sheet} already exists -- it may hold your marks.")
            print("  Apply it first, move it, or pass --out for a new sheet.")
            return 1
        print(
            f"\nMusaeus genre-suggest generate\n  acts: {len(acts):,}, to look up: {len(to_ask):,}"
        )
        # The network for this explicit command only, and only while it asks.
        with policy(NetworkPolicy.ALLOWED):
            rep = generate(conn, law, vocab, cache_path, sheet, limit=limit, refresh=refresh,
                           progress=print, new_only=new_only)  # fmt: skip
    finally:
        conn.close()
    earlier = " (not on this sheet)" if new_only else ""
    print(f"\n  looked up now: {rep.asked:,}   from earlier: {rep.from_cache:,}{earlier}")
    if rep.wiki_unavailable:
        print(
            f"  Wikipedia did not answer (MusicBrainz's answer shown, asked again next time): "
            f"{rep.wiki_unavailable:,}"
        )
    if rep.unavailable:
        print(f"  no answer (asked again next time): {rep.unavailable:,}")
    if rep.gave_up:
        print(
            f"  stopped asking after {_GIVE_UP_AFTER} acts in a row got no answer -- run it again later"
        )
    print(f"  already agree with MasterLaw: {rep.agree_with_law:,}")
    if rep.finer_kept:
        print(f"  your finer pop genre kept (sources say just Pop): {rep.finer_kept:,}")
    if rep.composer_law_kept:
        print(f"  MasterLaw kept over composer signal: {rep.composer_law_kept:,}")
    print(f"  nothing in the vocabulary: {rep.no_suggestion:,}")
    print(f"  rows for you to decide: {rep.rows:,}")
    print(f"\n  Sheet: {sheet}")
    print("  Mark approve = yes on the rows you want (you may type another genre),")
    print(f'  then: musaeus genre-suggest apply "{sheet}"')
    if rep.unmapped:
        top = sorted(rep.unmapped.items(), key=lambda kv: -kv[1])[:12]
        print("\n  Genres the sources use that the vocabulary does not (most common):")
        for g, n in top:
            print(f"    {g}  ({n})")
    return 0


def cmd_apply(sheet: str, *, dry_run: bool) -> int:
    from .config import get_config
    from .masters_lock import EXIT_BUSY, MastersBusy, masters_lock

    cfg = get_config()
    path = Path(sheet).expanduser()
    if not path.exists():
        print(f"ERROR: no such sheet: {path}")
        return 1
    vocab = Vocabulary(cfg.meta_dir / "Genre_Allowed.txt", cfg.meta_dir / "Genre_Canonical_Map.txt")
    law_path = cfg.meta_dir / "MasterLaw.csv"
    try:
        if dry_run:
            res = apply(path, law_path, vocab, dry_run=True)
        else:
            # MasterLaw is read by GenreValidate at the start of Act 1: not
            # rewritten while a run or another writer holds the masters.
            with masters_lock(cfg.runs_root, exclusive=True, what="genre-suggest apply"):
                res = apply(path, law_path, vocab)
    except MastersBusy as exc:
        print(f"Not applied: {exc}")
        return EXIT_BUSY
    except ValueError as exc:
        print(f"Not applied: {exc}")
        return 1
    verb = "would change" if dry_run else "changed"
    print(f"\nMusaeus genre-suggest apply{' [DRY RUN]' if dry_run else ''}")
    for artist, was, now in res.changed:
        print(f"  {verb}: {artist}: {was} -> {now}")
    for artist, genre in res.added:
        print(f"  {'would add' if dry_run else 'added'}: {artist}: {genre}")
    for msg in res.refused:
        print(f"  NOT APPLIED: {msg}")
    if not (res.changed or res.added):
        print("  nothing to change")
    elif not dry_run:
        print(f"\n  MasterLaw backup: {res.backup}")
        print("  The library follows at the next Act 1 (GenreValidate).")
    return 1 if res.refused else 0
