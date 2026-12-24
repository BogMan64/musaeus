"""
MUSAEUS — Album Fill Stage (Enrichment, after AcoustID)

Fills an EMPTY album name, conservatively, from the strongest evidence first.
Grey, 2026-10-03: "please add it in where you suggest" -- the three
standalone scripts of 2026-09-21/23 (fill_albums_from_acoustid.py,
fill_albums_from_discogs.py, fill_albums_waterfall.py) took 2,192 albumless
tracks to 688 and were never wired in. This is them, as one stage, with
their rules unchanged:

  1. AcoustID   the recording's release groups, looked up with the
                fingerprint the AcoustID stage already stored (no fpcalc),
                from the one linked recording whose artist and title agree.
                Only a plain "Album" with no secondary type -- or the
                artist's own soundtrack (Grey, 2026-10-26) -- crediting our
                artist; more than one -> MusicBrainz first-release date,
                earliest wins (one lookup per release group, cached).
  2. Discogs    artist + title text, only where AcoustID left it empty and
                credentials exist. Format must be Album and not Single, EP,
                Compilation, Unofficial, Promo or Sampler; the release must
                credit our artist; earliest year wins.
  3. Deezer     exact artist + exact title, studio albums only (no greatest
                hits, collections, live-at...), one unambiguous album.
  4. iTunes     the same strict rules (Grey, 2026-10-03): exact artist and
                title, no single/EP/compilation/live album, earliest release
                (iTunes alone picked "Built for Speed", dated 1974, for a
                1981 Stray Cats song). A reissue label -- "(Deluxe Edition)",
                "(Remastered)" -- is removed and the plain album confirmed
                (Grey, 2026-11-26); the label itself is never written.

The album a text source (2, 3, 4) names is taken only if MusicBrainz confirms
the song is on that official studio album; otherwise the next source is asked.
Their own filters let compilations through ("Special Collection", "Recorded
Live", a film soundtrack: the Odds & Sods songs, Grey, 2026-10-22).

Text sources (2, 3) never try a title naming a specific version -- live,
remix, acoustic, demo, edit...: the searches ignore the qualifier and return
the studio album for a live take. A fingerprint knows which recording it
holds; text does not.

Anything ambiguous is LEFT EMPTY. A confidently wrong album is worse than a
missing one: it looks authoritative, moves the file into a wrong folder, and
nothing downstream can tell it was a guess. An album that exists is never
overwritten.

Each site is paced to its own published limit (AcoustID 3/s, MusicBrainz
1/s, Discogs 60/min, Deezer ~4/s), and a later site is asked only about what
the earlier ones could not settle. Grey asked for the free pass first: the
fingerprints are already stored, so nothing is fingerprinted again.

A row is stamped album_fill_checked_at once a source has ANSWERED -- filled,
or deliberately left empty -- and is not asked again. A row that got no
answer (network down, site refused) stays unstamped and is asked next run.
The album lives in the catalogue; the next Act 3's tagger writes it into the
master and organize files it into its album folder.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
import unicodedata
import urllib.error
from datetime import datetime, timezone
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from ..brackets import BRACKETED, CLOSE, OPEN, strip_bracketed
from ..context import RunContext, StageResult
from ..db import ensure_columns
from ..net import user_agent
from ..network_policy import check as _network_check
from ..network_policy import redact
from ..playlist_album import is_playlist_album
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
from .acousticid import _pick_matching_recording
from .base import BaseStage
from .normalize import stored_album

logger = logging.getLogger(__name__)

_ACOUSTID_URL = "https://api.acoustid.org/v2/lookup"
_MB_RG_URL = "https://musicbrainz.org/ws/2/release-group/{}?fmt=json"
_DISCOGS_URL = "https://api.discogs.com/database/search"
_DEEZER_URL = "https://api.deezer.com/search"
_ITUNES_URL = "https://itunes.apple.com/search"
_MB_RECORDING_URL = "https://musicbrainz.org/ws/2/recording/"

_AID_RATE_S = 0.34  # AcoustID: 3 requests/second
_MB_RATE_S = 1.1  # MusicBrainz: 1 request/second
_DISCOGS_RATE_S = 1.1  # Discogs: 60 requests/minute authenticated
_DEEZER_RATE_S = 0.25
_ITUNES_RATE_S = 3.0  # Apple publishes about 20 requests per minute
_TIMEOUT_S = 30
_COMMIT_EVERY = 25
_MB_CANDIDATES_MAX = 6  # cap MusicBrainz calls per track

#: A long wait requested by any album site stops live lookups for this run.
_COOLDOWN = Cooldown()

_DISCOGS_BAD = {"single", "ep", "compilation", "unofficial release", "promo", "sampler"}
#: A title naming a DIFFERENT recording: a live take, a remix, a demo ...
#: A ``Single Version`` is deliberately NOT here (Grey, 2026-11-26): it is the
#: same studio performance cut for radio, so a source naming it is answering
#: about our song. Its album is still held to every other rule.
_VERSION_QUALIFIER = re.compile(
    r"\b(live|unplugged|in concert|remix|re-?recorded|acoustic|demo|"
    r"radio edit|extended|instrumental|karaoke|reprise|"
    r"mono|stereo version|alternate)\b",
    re.I,
)

#: "Edit" names a cut only as a whole label -- "(Edit)", "(Single Edit)", "- Edit"
#: -- never as a word of the title or of a longer bracket: "Edit the Sad Parts"
#: and "Song (Edit the Script)" are songs (Codex review of #232, rounds 2-3).
_EDIT_LABEL = re.compile(
    rf"[{OPEN}]\s*(?:[\w'.\"]+\s+)?edit(?:\s+version)?\s*[{CLOSE}]"
    r"|\s-\s+(?:[\w'.\"]+\s+)?edit(?:\s+version)?\s*$",
    re.I,
)


def _names_a_version(title: str) -> bool:
    """A live take, a remix ... or an "(Edit)" -- a title naming a version."""
    return bool(_VERSION_QUALIFIER.search(title or "") or _EDIT_LABEL.search(title or ""))


#: A classical work by its title: a catalogue number, or a known composer's name
#: before a colon ("Mozart: ..."). Its credit is often the performers, so
#: MusicBrainz cannot confirm its album by artist -- Horowitz's "Mozart: Piano
#: Concerto No. 23 ... K. 488" lost its album to the check. Grey, 2026-10-23,
#: option B: the composer's name makes it classical; a form word alone does not
#: ("Symphony of Destruction" is Megadeth's).
_CATALOGUE_NUMBER = re.compile(r"\b(?:K|KV|BWV|HWV|RV|TWV|WWV|Hob|Op|WoO)\.?\s?\d", re.I)


def _composers(conn, meta_dir) -> set[str]:  # type: ignore[no-untyped-def]
    """Known composers, folded: Composer_Canon.tsv's names and their surnames,
    and every artist the library files as Classical."""
    from .classical_composer import CANON_FILENAME, load_composer_canon

    canon = load_composer_canon(meta_dir / CANON_FILENAME) if meta_dir else {}
    names = set(canon) | {c.lower() for c in canon.values()}
    names |= {
        (a or "").lower()
        for (a,) in conn.execute(
            "SELECT DISTINCT artist FROM archive WHERE genre LIKE 'Classical%' AND artist IS NOT NULL"
        )
    }
    return {norm(n) for n in names} | {norm(n).split(" ")[-1] for n in names if len(n) > 3} - {""}


def _names_a_classical_work(title: str, composers: set[str]) -> bool:
    """A catalogue number, or "Composer: work" with a composer we know."""
    if _CATALOGUE_NUMBER.search(title or ""):
        return True
    prefix, colon, _ = (title or "").partition(":")
    return bool(colon) and (norm(prefix) in composers or norm(prefix).split(" ")[-1] in composers)


def _live_only(groups: list[dict]) -> bool:
    """The fingerprint's recording is on live albums only: a live recording."""
    # A compilation the live take was also put on says nothing (Codex review of #233).
    albums = [
        g
        for g in groups
        if g.get("type") == "Album" and "Compilation" not in (g.get("secondarytypes") or [])
    ]
    return bool(albums) and all("Live" in (g.get("secondarytypes") or []) for g in albums)


def _on_its_album(groups: list[dict], album: str, artist: str) -> bool:
    """The recording is on this album, a studio or a live one -- not a compilation.

    Grey, 2026-10-23: a live recording keeps its live album -- Jimi Hendrix's
    "Tax Free" from "Miami Pop Festival" was given the studio "War Heroes".
    The artist's own soundtrack counts too (_own_soundtrack).
    """
    want = norm(album)
    return any(
        g.get("type") == "Album"
        # Plain or Live only: not a compilation, remix or DJ-mix (Codex review of #233).
        and set(g.get("secondarytypes") or [])
        <= {"Live"} | _own_soundtrack(_group_credit(g), artist)
        and norm(g.get("title")) == want
        for g in groups
    )


def _group_credit(group: dict) -> list[dict]:
    """An AcoustID release group's artists as a MusicBrainz artist credit."""
    return [{"name": a.get("name") or "", "joinphrase": " & "} for a in group.get("artists") or []]


def _own_soundtrack(credit: list[dict], artist: str) -> set[str]:
    """{"Soundtrack"}, the secondary type allowed, when the album credits our artist.

    Grey, 2026-10-26: an artist's own soundtrack album is a real album ("Purple
    Rain", "A Hard Day's Night", "Help!"); a film's various-artists soundtrack
    is not (the Odds & Sods songs, 2026-10-22).
    """
    return {"Soundtrack"} if credit and _credits(credit, artist, only_ours=False) else set()


#: An album name that is a compilation, not the record the song came from.
#:
#: Grey, 2026-11-26: add the "Platinum & Gold Collection" and "Gold
#: Collection" series. Measured that day on 30 empty rows: the Pointer
#: Sisters' "He's So Shy" had "Special Things" hidden behind
#: "(Bonus Track Version)" and "Platinum & Gold Collection: The Pointer
#: Sisters" as its only other exact match -- a compilation the filter did not
#: recognise, so the row was a tie and stayed empty. It was writing that
#: series before. ("Gold" alone is NOT added: "Gold" is a real album name for
#: some artists, and the series always says "Gold Collection" or "Platinum &
#: Gold Collection". For the same reason the Platinum alternative REQUIRES
#: "Collection": an album may be called "Platinum & Gold", and refusing it
#: would be the same mistake as refusing "Gold" itself.)
_DEEZER_BAD_ALBUM = re.compile(
    r"\b(greatest hits|best of|the collection|essential|anthology|"
    r"compilation|\blive\b|hits|vol\.? ?\d|now that|"
    r"ultimate|definitive|platinum collection|"
    r"platinum\s*(?:&|and)\s*gold\s+collection"
    r"|gold collection|super hits)\b",
    re.I,
)


#: Words that label an EDITION of an album, not a different album (Grey: the
#: original wins). Grey, 2026-11-26: such a name may confirm the plain album,
#: but the suffix is never written into a tag.
_REISSUE_WORDS = (
    r"deluxe|remaster(?:ed)?|anniversary|expanded|re-?issue|bonus|"
    r"special edition|legacy edition|collector'?s"
)
_REISSUE_MARKER = re.compile(rf"\b(?:{_REISSUE_WORDS})\b", re.I)

#: A bracketed group that holds an edition word: "(Deluxe Edition)",
#: "[Remastered 2015]", "101(remaster)". Only a whole bracketed group is
#: removed -- never a word of the album's own name, which is how a first cut
#: turned "The Supremes Sing Holland - Dozier - Holland (Expanded Edition)"
#: into "The Supremes Sing Holland - Dozier" (found 2026-11-26).
_REISSUE_BRACKET = re.compile(
    rf"[{OPEN}]\s*([^{OPEN}{CLOSE}]*\b(?:{_REISSUE_WORDS})\b[^{OPEN}{CLOSE}]*)[{CLOSE}]",
    re.I,
)

#: A " - " tail that IS the label and nothing else: " - Deluxe Edition",
#: " - Remastered", " - 2015 Remaster", " - 50th Anniversary Edition". A tail
#: with words of its own (" - Special Edition Motion Picture Soundtrack") is
#: part of the name, so it is left alone and the name is refused instead.
_DASH_LABEL = re.compile(
    r"^(?:super\s+)?(?:(?:deluxe|expanded|special|legacy|collector'?s)\s+version"
    r"|(?:deluxe|expanded|special|legacy|collector'?s)\s+edition"
    r"|deluxe(?:\s+edition)?"
    r"|(?:digitally\s+)?remaster(?:ed)?(?:\s+(?:version|\d{4}))?"
    r"|\d{4}\s+remaster(?:ed)?"
    r"|re-?issue(?:\s+edition)?"
    r"|\d{1,2}(?:st|nd|rd|th)\s+anniversary(?:\s+(?:edition|deluxe(?:\s+edition)?))?"
    r")$",
    re.I,
)


#: What may remain inside a bracket once the edition words are taken out:
#: "Expanded Edition", "Super Deluxe / 2024 Remaster", "50th Anniversary
#: Edition", "Reissue Edition With Bonus Tracks". Anything else -- "Live,
#: Remastered", "The Original Movie Soundtrack Deluxe Edition" -- is part of
#: the album's name, and stripping it would turn a live record into a
#: studio-looking name (CodeRabbit on #335, 2026-11-26).
_EDITION_FILLER = re.compile(
    rf"\b(?:{_REISSUE_WORDS}|edition|version|tracks?|super|digitally|definitive|"
    r"the|of|with|and|deluxe)\b|\d{4}|\d{1,2}(?:st|nd|rd|th)|[\s/&,+.'\-]",
    re.I,
)


def _is_pure_label(inner: str) -> bool:
    """True when a bracketed group holds edition words and nothing else."""
    return not _EDITION_FILLER.sub("", inner or "").strip(" .-")


def plain_album(name: str) -> str | None:
    """The album's own name, with an edition label removed; None if unsure.

    "Toto IV (Deluxe Edition)" is the album "Toto IV" reissued, so its plain
    name may be used to confirm the album -- but "… (Deluxe Edition)" is never
    written into a tag (Grey, 2026-11-26). A marker that is not a label of its
    own ("Toto IV Remastered", "For Collectors Only") makes the name unusable:
    half a name is worse than none, and the suffix may not be written.
    """
    n = (name or "").strip()
    if not n:
        return None
    if not _REISSUE_MARKER.search(n):
        return n
    plain = n
    while True:
        m = _REISSUE_BRACKET.search(plain)
        if m and _is_pure_label(m.group(1)):
            plain = f"{plain[: m.start()]} {plain[m.end() :]}"
            continue
        # The tail after a " - " may hold a hyphen of its own (" - Re-issue"),
        # so every dash is tried in turn and the first whole label wins.
        tail = next(
            (
                (d.start(), plain[d.end() :])
                for d in re.finditer(r"\s+-\s+", plain)
                if _DASH_LABEL.match(plain[d.end() :].strip())
            ),
            None,
        )
        if tail:
            plain = plain[: tail[0]]
            continue
        break
    plain = re.sub(r"\s{2,}", " ", plain).strip(" -")
    if not plain or plain == n or _REISSUE_MARKER.search(plain):
        return None
    return plain


class Unavailable(Exception):
    """No answer was obtained: not 'nothing found', just not asked successfully."""


class _OutageGuard:
    """Bound how long a run keeps asking sites that are down.

    Counts consecutive rows that got no answer. After OUTAGE_STOP_AFTER the
    run stops making live lookups, with OUTAGE_PROBES bounded probes so a few
    poisoned rows cannot block the rest of the backlog. Rows skipped this way
    stay unstamped and are asked again on a later run.
    """

    def __init__(self, cooldown: Cooldown) -> None:
        self.cooldown = cooldown
        self.consecutive = 0
        self.mode = False
        self.probes = 0
        self.deferred = 0
        self.stopped = False

    def allow(self) -> bool:
        if self.cooldown.remaining() > 0:
            self.stopped = True
            return False
        if not self.mode:
            return True
        if self.probes <= 0:
            self.stopped = True
            return False
        self.probes -= 1
        return True

    def success(self) -> None:
        self.consecutive = 0
        self.mode = False
        self.probes = 0

    def failure(self) -> None:
        self.consecutive += 1
        if not self.mode and self.consecutive >= OUTAGE_STOP_AFTER:
            self.mode = True
            self.probes = OUTAGE_PROBES
            logger.warning(
                "[album-fill] %d consecutive rows got no answer — trying %d "
                "more bounded probe(s) before stopping live lookups for this run",
                self.consecutive,
                OUTAGE_PROBES,
            )


def norm(s: str | None) -> str:
    s = unicodedata.normalize("NFKD", s or "").lower()
    s = strip_bracketed(s)
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _spelled_out(title: str) -> str:
    """A dropped g put back: "Puttin'" is "Putting" (Grey, 2026-10-26: our titles
    stay as released; MusicBrainz writes "(Putting Up With) The Joneses"). Any
    apostrophe: streaming tags write "Puttin’" (Codex review of #251)."""
    return re.sub(r"\b(\w+in)['’‘ʼ](?!\w)", r"\1g", title or "")


def same_name(a: str | None, b: str | None) -> bool:
    """One name, with words in brackets dropped -- or kept as plain words.

    Kept as words too: MusicBrainz writes AC/DC's album "For Those About to Rock
    We Salute You", with no brackets, and the arriving "(We Salute You)" lost its
    words on one side only (batch 3, 2026-10-25).
    """
    flat = lambda s: norm(re.sub(r"[()\[\]{}]", " ", s or ""))  # noqa: E731
    a, b = _spelled_out(a or ""), _spelled_out(b or "")
    return norm(a) == norm(b) or flat(a) == flat(b)


def _get_json(url: str, headers: dict[str, str] | None = None) -> dict:
    """Ask a site for JSON, retrying busy or unreachable responses."""
    for attempt in range(BUSY_ATTEMPTS):
        remaining = _COOLDOWN.remaining()
        if remaining > 0:
            raise Unavailable(
                f"a site asked for a longer pause — {remaining:.0f}s remain; lookup deferred"
            )
        _network_check(url)
        try:
            with urlopen(
                Request(url, headers={"User-Agent": user_agent(), **(headers or {})}),
                timeout=_TIMEOUT_S,
            ) as r:
                data: dict = json.load(r)
                return data
        except urllib.error.HTTPError as exc:
            if exc.code in BUSY_HTTP_CODES:
                # An oversized Retry-After must set the cooldown even on the
                # final attempt; the attempt cap only limits ordinary retries.
                retry_after = retry_after_seconds(exc)
                if retry_after is not None and retry_after > RETRY_MAX_S:
                    _COOLDOWN.start(retry_after)
                    logger.warning(
                        "[album-fill] a site asked for a %.1fs wait (longer than "
                        "the %.0fs local cap) — no more live lookups for this run",
                        retry_after,
                        RETRY_MAX_S,
                    )
                    raise Unavailable(redact(str(exc))) from None
            if exc.code in BUSY_HTTP_CODES and attempt < BUSY_ATTEMPTS - 1:
                retry_after = retry_after_seconds(exc)
                delay = backoff_seconds(attempt, retry_after)
                logger.warning(
                    "[album-fill] site busy (HTTP %s), retrying in %.1fs (attempt %d/%d)",
                    exc.code,
                    delay,
                    attempt + 1,
                    BUSY_ATTEMPTS - 1,
                )
                time.sleep(delay)
                continue
            # A transport error's own text can carry the URL and its key (F5).
            raise Unavailable(redact(str(exc))) from None
        except json.JSONDecodeError as exc:
            # A malformed body is not a busy site; retrying would just wait.
            raise Unavailable(redact(str(exc))) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < BUSY_ATTEMPTS - 1:
                delay = backoff_seconds(attempt)
                logger.warning(
                    "[album-fill] site unreachable, retrying in %.1fs (attempt %d/%d): %s",
                    delay,
                    attempt + 1,
                    BUSY_ATTEMPTS - 1,
                    redact(str(exc)),
                )
                time.sleep(delay)
                continue
            raise Unavailable(redact(str(exc))) from None
    return {}  # unreachable but satisfies type checker


# ── The network, one function per question (tests stand in for these) ──────


def acoustid_release_groups(
    fingerprint: str,
    duration: float,
    api_key: str,
    artist: str,
    title: str,
    acts: dict[str, int] | None = None,
) -> list[dict]:
    """The albums of the one recording that is this song (artist and title agree).

    A fingerprint can be linked to several recordings, wrong ones too. Asked
    for release groups alone, AcoustID returns all of theirs as one list, and
    the earliest won: "All About Soul" became Turnstiles (Grey, 2026-10-22).
    """
    params = {
        "client": api_key,
        "fingerprint": fingerprint,
        "duration": str(int(duration)),
        "meta": "recordings releasegroups",
        "format": "json",
    }
    data = _get_json(f"{_ACOUSTID_URL}?{urlencode(params)}")
    if data.get("status") != "ok":
        raise Unavailable(f"status={data.get('status')!r}")
    results = sorted(data.get("results") or [], key=lambda x: x.get("score", 0), reverse=True)
    # The AcoustID stage's search (_acousticid_lookup): every result scoring
    # 0.80 or more, the first agreeing recording wins. A recording with no
    # artist credit cannot agree with ours (Codex review of #223).
    for result in results:
        if float(result.get("score", 0)) < 0.80:
            continue
        # A recording with no albums has nothing to give (round 4).
        recordings = [
            r for r in result.get("recordings") or [] if r.get("artists") and r.get("releasegroups")
        ]
        rid = _pick_matching_recording(recordings, artist, title, duration) or _pick_again(
            recordings, artist, title, duration, acts
        )
        if rid:
            # An album with no credit of its own stays uncredited: it may be a
            # various-artists album, and choose_from_release_groups refuses it.
            for recording in recordings:
                if recording.get("id") == rid:
                    groups = recording.get("releasegroups")
                    return groups if isinstance(groups, list) else []
    return []


def _is_joint(artist: str) -> bool:
    """A joint credit names a person in full ("Paul McCartney, Wings"); a band
    named with commas is single words ("Earth, Wind & Fire", "Crosby, Stills
    & Nash") and is never split into acts (Codex review of #235, round 3)."""
    from ..art_sources import _parts

    return "," in artist and any(" " in p.strip() for p in _parts(artist))


def _pick_again(
    recordings: list[dict],
    artist: str,
    title: str,
    duration: float,
    acts: dict[str, int] | None = None,
) -> str | None:
    """The recording, asked again in MusicBrainz's form of our song.

    Grey, 2026-10-26 (option A): our titles and credits stay as released. A
    dropped g is spelled out ("Puttin' Up With The Joneses" is "(Putting Up With)
    The Joneses"), and a joint credit is asked by its first act when every act
    the recording credits is one of ours: "The Chieftains, Brendan Begley" is The
    Chieftains' "Medley: ...: The Arrival of the Wren Boys" (batch 11).
    """
    spelled = _spelled_out(title)
    if spelled != title:
        rid = _pick_matching_recording(recordings, artist, spelled, duration)
        if rid:
            return rid
    if not _is_joint(artist):
        return None
    ours = [r for r in recordings if _credits(_group_credit(r), artist, True, acts)]
    for form in dict.fromkeys((title, spelled)):
        rid = _pick_matching_recording(ours, _joint_acts(artist, acts)[0], form, duration)
        if rid:
            return rid
    return None


def mb_first_release(release_group_id: str) -> str | None:
    return _get_json(_MB_RG_URL.format(release_group_id)).get("first-release-date") or None


def discogs_search(artist: str, title: str, key: str, secret: str) -> list[dict]:
    q = {"artist": artist, "track": title, "type": "release", "per_page": 25}
    auth = {"Authorization": f"Discogs key={key}, secret={secret}"}
    results: list[dict] = _get_json(f"{_DISCOGS_URL}?{urlencode(q)}", auth).get("results", [])
    return results


def deezer_search(artist: str, title: str) -> list[dict]:
    query = urlencode({"q": f"{artist} {title}", "limit": 10})
    items: list[dict] = _get_json(f"{_DEEZER_URL}?{query}").get("data", [])
    return items


def mb_confirm(
    artist: str,
    album: str,
    title: str,
    live_ok: bool = False,
    acts: dict[str, int] | None = None,
) -> tuple[bool, str]:
    """Ask MusicBrainz whether this song is on an official studio album of this name.

    live_ok: a live album of that name counts too -- for an arriving album the
    fingerprint could not place (Codex review of #233, round 4).

    A name another source proposed is only a claim. MusicBrainz is asked the
    one question that settles it: is a recording of this title, credited to
    this artist, on an OFFICIAL release of that name whose group is a plain
    Album? Raises Unavailable when it cannot answer (a 503 is not "no").
    """
    q = lambda x: strip_bracketed(x).replace("\\", " ").replace('"', " ").strip()  # noqa: E731

    # Official albums only, in the search itself: unfiltered, the first ten
    # answers for "Brilliant Disguise" on "Tunnel Of Love" were all bootlegs
    # ("Tunnel of Love Express Tour"), and the studio album was never seen.
    def search(credit: str, form=q) -> list[dict]:
        query = (
            # artistname: the act's own MusicBrainz name -- "Harry Nilsson" is
            # credited "Nilsson", and artist: alone found nothing (batch 7, 2026-10-25).
            f'recording:"{form(title)}" AND (artist:"{q(credit)}" OR artistname:"{q(credit)}")'
            f' AND release:"{form(album)}" AND status:official AND primarytype:album'
        )
        time.sleep(_MB_RATE_S)
        data = _get_json(
            f"{_MB_RECORDING_URL}?{urlencode({'query': query, 'fmt': 'json', 'limit': 25})}"
        )
        return list(data.get("recordings", []))

    found = choose_mb_confirmation(search(artist), artist, title, album, live_ok=live_ok)
    # Asked again with bracketed words kept as plain words: without "(We Salute
    # You)" MusicBrainz gave AC/DC's song only on compilations, and the studio
    # album was cleared (batch 3 rerun #3, 2026-10-25).
    plain = lambda x: q(re.sub(r"\s+", " ", re.sub(r"[()\[\]{}]", " ", x)))  # noqa: E731
    if not found[0] and (plain(title) != q(title) or plain(album) != q(album)):
        found = choose_mb_confirmation(search(artist, plain), artist, title, album, live_ok=live_ok)
    # And with a dropped g spelled out: MusicBrainz writes "(Putting Up With) The
    # Joneses", and "Puttin'" found nothing (batch 8, Grey 2026-10-26).
    spelled = lambda x: plain(_spelled_out(x))  # noqa: E731
    has_g = spelled(title) != plain(title) or spelled(album) != plain(album)
    if not found[0] and has_g:
        found = choose_mb_confirmation(
            search(artist, spelled), artist, title, album, live_ok=live_ok
        )
    if found[0] or not _is_joint(artist):
        return found
    # A joint credit ("Paul McCartney, Wings") found nothing that confirms, and
    # that "nothing" cleared a right album (batch 2 rerun, 2026-10-24). Asked
    # again by its first name; an answer counts only if every act it credits is
    # one of ours -- "Paul McCartney and Wings" is, and so is the band alone that
    # MusicBrainz credits with "Cheap Thrills" ("Big Brother & The Holding
    # Company, Janis Joplin", batch 7, 2026-10-25); a band "Earth" or a solo
    # "John Paul" is not (Codex review of #235, rounds 1-2).
    # The first act with each title form: a joint credit and a dropped g together
    # were never asked (Codex review of #251).
    first = _joint_acts(artist, acts)[0]
    for form in (q, spelled) if has_g else (q,):
        retry = choose_mb_confirmation(
            search(first, form), artist, title, album, live_ok=live_ok, only_ours=True, acts=acts
        )
        if retry[0]:
            return retry
    return found


def itunes_search(artist: str, title: str) -> list[dict]:
    query = urlencode({"term": f"{artist} {title}", "entity": "song", "limit": 25})
    results: list[dict] = _get_json(f"{_ITUNES_URL}?{query}").get("results", [])
    return results


# ── The choices, pure (the rules of the 2026-09 scripts, unchanged) ─────────


def choose_from_release_groups(
    groups: list[dict], artist: str, first_release=mb_first_release
) -> tuple[str | None, str]:
    clean = [
        g
        for g in groups
        if g.get("type") == "Album"
        and set(g.get("secondarytypes") or []) <= _own_soundtrack(_group_credit(g), artist)
    ]
    if not clean:
        return None, "no plain Album among candidates"
    want = norm(artist).split(" ")[0] if artist else ""
    if want:
        matched = [
            g for g in clean if any(want in norm(a.get("name")) for a in (g.get("artists") or []))
        ]
        if not matched:
            # Even when it is the only one (Codex review of #223).
            return None, "no candidate credits our artist"
        clean = matched
    if len(clean) == 1:
        return clean[0].get("title"), "single clean Album"
    dated = []
    for g in clean[:_MB_CANDIDATES_MAX]:
        d = first_release(g["id"])
        if d:
            dated.append((d, g.get("title")))
    if not dated:
        return None, f"{len(clean)} candidates, no release dates"
    dated.sort()
    if len(dated) > 1 and dated[0][0] == dated[1][0]:
        return None, "earliest date is a tie"
    return dated[0][1], f"earliest of {len(dated)} ({dated[0][0]})"


def choose_from_discogs(results: list[dict], artist: str) -> tuple[str | None, str]:
    want = norm(artist).split(" ")[0] if artist else ""
    cands = []
    for x in results:
        fmts = {f.lower() for f in (x.get("format") or [])}
        if "album" not in fmts or (fmts & _DISCOGS_BAD):
            continue
        title = x.get("title") or ""
        if " - " not in title:
            continue
        who, album = title.split(" - ", 1)
        if want and want not in norm(who):
            continue
        try:
            year: int | None = int(str(x.get("year") or ""))
        except ValueError:
            year = None
        cands.append((year or 9999, album.strip()))
    if not cands:
        return None, "no Album release credited to our artist"
    names = {c[1] for c in cands}
    if len(names) == 1:
        return cands[0][1], "one album, unambiguous"
    cands.sort()
    if cands[0][0] == 9999:
        return None, f"{len(names)} candidates, no years to choose on"
    if len({c[1] for c in cands if c[0] == cands[0][0]}) > 1:
        return None, f"{len(names)} candidates, earliest year is a tie"
    return cands[0][1], f"earliest of {len(names)} ({cands[0][0]})"


def choose_from_deezer(items: list[dict], artist: str, title: str) -> tuple[str | None, str]:
    want_a, want_t = norm(artist), norm(title)
    names: list[str] = []
    for t in items:
        if norm((t.get("artist") or {}).get("name")) != want_a or norm(t.get("title")) != want_t:
            continue
        if _names_a_version(t.get("title") or ""):
            continue  # norm() drops brackets: "Rosanna (Live)" would match "Rosanna"
        alb = plain_album((t.get("album") or {}).get("title") or "")
        if not alb or _DEEZER_BAD_ALBUM.search(alb) or norm(alb) == want_t:
            continue
        names.append(alb)
    if not names:
        return None, "no studio album for an exact artist+title match"
    uniq = list(dict.fromkeys(names))
    if len(uniq) == 1:
        return uniq[0], "unambiguous"
    return None, f"{len(uniq)} candidate albums"


def choose_from_itunes(items: list[dict], artist: str, title: str) -> tuple[str | None, str]:
    """iTunes, under the same strict rules as the others.

    Exact artist and exact title (a "(Live)" or "(Single Version)" title is a
    different recording and does not match); an album that is a single, EP,
    compilation or reissue is skipped; the EARLIEST release wins; two albums
    with the same earliest date are a tie and the row is left empty.
    """
    want_a, want_t = norm(artist), norm(title)
    dated: list[tuple[str, str]] = []
    for t in items:
        if norm(t.get("artistName")) != want_a or norm(t.get("trackName")) != want_t:
            continue
        if _names_a_version(t.get("trackName") or ""):
            continue  # norm() drops brackets: "Rosanna (Live)" would match "Rosanna"
        alb = plain_album(t.get("collectionName") or "")
        if not alb or norm(alb) == want_t:
            continue
        if _DEEZER_BAD_ALBUM.search(alb):
            continue
        if re.search(r"\s-\s(single|ep)$", alb, re.I) or (t.get("trackCount") or 0) < 4:
            continue
        dated.append(((t.get("releaseDate") or "9999")[:10], alb))
    if not dated:
        return None, "no studio album for an exact artist+title match"
    names = {a for _, a in dated}
    if len(names) == 1:
        return dated[0][1], "unambiguous"
    dated.sort()
    if len({a for d, a in dated if d == dated[0][0]}) > 1:
        return None, f"{len(names)} candidate albums, earliest date is a tie"
    return dated[0][1], f"earliest of {len(names)} ({dated[0][0]})"


def discogs_confirm(artist: str, album: str, title: str, key: str, secret: str) -> tuple[bool, str]:
    """A second opinion: does Discogs list an Album release of this name by this artist?

    Weaker than MusicBrainz's answer: Discogs' search filters on the song
    title but does not return the tracklist, so this says the album exists
    under that artist and the search found the song with it. Raises
    Unavailable when it cannot answer.
    """
    q = {
        "artist": artist,
        "release_title": album,
        "track": title,
        "type": "release",
        "per_page": 25,
    }
    auth = {"Authorization": f"Discogs key={key}, secret={secret}"}
    time.sleep(_DISCOGS_RATE_S)
    results = _get_json(f"{_DISCOGS_URL}?{urlencode(q)}", auth).get("results", [])
    return choose_discogs_confirmation(results, artist, album)


def choose_discogs_confirmation(results: list[dict], artist: str, album: str) -> tuple[bool, str]:
    """Pure: an Album-format release titled *album*, credited to *artist*, not a single/EP/compilation."""
    first = norm(artist).split(" ")[0] if artist else ""
    for x in results:
        fmts = {f.lower() for f in (x.get("format") or [])}
        if "album" not in fmts or (fmts & _DISCOGS_BAD):
            continue
        title = x.get("title") or ""
        if " - " not in title:
            continue
        who, name = title.split(" - ", 1)
        if first in norm(who) and norm(name) == norm(album):
            return True, f"Discogs: lists the album '{name.strip()}' ({x.get('year') or '?'})"
    return False, "Discogs could not confirm an album of that name by this artist"


#: A recording's search score that may confirm: title, artist and album must also
#: match exactly. Was 90: the recording on the studio album scored 76 behind one
#: only on a compilation -- Stevie Wonder's "Innervisions", AC/DC's "For Those
#: About To Rock" (batch 5, 2026-10-25). Below 70 the search is guessing.
_MB_MIN_SCORE = 70


_ARTICLES = frozenset({"the", "a", "an"})


def _act(name: str) -> str:
    """One act's key. A name of articles only is keyed in full: "The The" is a
    band, not an act named "The" (Codex review of #249, rounds 2-3)."""
    from ..art_sources import _key

    key = _key(name)
    return key if key not in _ARTICLES else re.sub(r"[^0-9a-z]", "", name.casefold())


def _acts(credit: str | None) -> set[str]:
    """The act keys of a credit, articles aside -- the catalogue stores "Smiths, The",
    and "The, The" is The The."""
    from ..art_sources import _parts

    keys = {_act(p) for p in _parts(credit or "")}
    return keys - _ARTICLES or {_act(credit or "")}


#: A band named as a list of words: "Earth, Wind & Fire", "Crosby, Stills &
#: Nash", "Peter, Paul and Mary". One act, never split at its commas.
_LISTED_BAND = re.compile(r"\w+(?:\s*,\s*\w+)+\s*(?:&|\band\b)\s*\w+", re.I)


def _joint_acts(artist: str, acts: dict[str, int] | None = None) -> list[str]:
    """The acts of a comma-joined credit, a band named as a list kept whole.

    First in the credit it is the band: "Earth, Wind & Fire, Maurice White" is
    two acts (Codex review of #249, round 2). Later in it, the library decides
    (Grey, 2026-10-26): *acts* counts the library's songs per act, and the list
    is one act when more songs are by it than by any of its pieces -- 9 by
    "Earth, Wind & Fire", none by "Earth" (Codex review of #249, round 4).
    """
    pieces = [p.strip() for p in artist.split(",")]
    count = lambda name: (acts or {}).get(_act(name), 0)  # noqa: E731
    out: list[str] = []
    i = 0
    while i < len(pieces):
        for j in range(len(pieces), i + 1, -1):  # the longest list first
            run = ", ".join(pieces[i:j])
            if _LISTED_BAND.fullmatch(run) and (
                i == 0 or count(run) > max(count(p) for p in pieces[i:j])
            ):
                out.append(run)
                i = j
                break
        else:
            out.append(pieces[i])
            i += 1
    return [a for a in out if a]


def _credits(
    credit: list[dict], artist: str, only_ours: bool, acts: dict[str, int] | None = None
) -> bool:
    """Does a MusicBrainz artist credit credit our acts (see choose_mb_confirmation)?"""
    from ..art_sources import _parts

    names = [(c.get("name") or "", (c.get("artist") or {}).get("name") or "") for c in credit]
    if only_ours:
        # Whole acts of ours, never a piece of one: a band "Big Brother" is not
        # "Big Brother & The Holding Company" (Codex review of #249).
        ours = {_act(a) for a in _joint_acts(artist, acts)}
        whole = lambda n: _act(n) in ours or all(_act(p) in ours for p in _parts(n))  # noqa: E731
        return bool(names) and all(any(n.strip() and whole(n) for n in pair) for pair in names)
    # Every name of the arriving credit must be credited: the first WORD alone
    # let "The Smiths" match "The Beatles" (Codex review of #246).
    want = _acts(artist)
    joins = [c.get("joinphrase") or "" for c in credit]
    as_credited = "".join(n + j for (n, _), j in zip(names, joins, strict=True))
    by_name = "".join((r or n) + j for (n, r), j in zip(names, joins, strict=True))
    return want <= _acts(as_credited) | _acts(by_name)


def choose_mb_confirmation(
    recordings: list[dict],
    artist: str,
    title: str,
    album: str,
    live_ok: bool = False,
    only_ours: bool = False,
    acts: dict[str, int] | None = None,
) -> tuple[bool, str]:
    """Pure: does any recording carry *title* by *artist* on an official studio album *album*?

    A credited act counts by its credited name or its MusicBrainz name: "Nilsson"
    is Harry Nilsson, "Paul & Linda McCartney" is Paul McCartney and Linda
    McCartney (batches 7 and 11, 2026-10-25).

    only_ours: every act the recording credits is one of ours, and not every one
    of ours need be credited -- for a joint credit's retry only (mb_confirm).
    """
    for rec in recordings:
        if (
            rec.get("score", 0) < _MB_MIN_SCORE
            or not same_name(rec.get("title"), title)
            or not _credits(rec.get("artist-credit") or [], artist, only_ours, acts)
        ):
            continue
        for rel in rec.get("releases") or []:
            rg = rel.get("release-group") or {}
            if (
                same_name(rel.get("title"), album)
                and rel.get("status") == "Official"
                and rg.get("primary-type") == "Album"
                and set(rg.get("secondary-types") or [])
                <= ({"Live"} if live_ok else set())
                | _own_soundtrack(rel.get("artist-credit") or [], artist)
            ):
                year = (rel.get("date") or "?")[:4]
                return True, f"MusicBrainz: on the official album '{rel['title']}' ({year})"
    return (
        False,
        "MusicBrainz could not confirm this song is on an official studio album of that name",
    )


def _library_acts(conn) -> dict[str, int]:  # type: ignore[no-untyped-def]
    """The library's songs per act, for _joint_acts (Grey, 2026-10-26)."""
    counts: dict[str, int] = {}
    for (artist,) in conn.execute(
        "SELECT artist FROM archive WHERE status='CATALOGUED' AND artist IS NOT NULL"
    ):
        counts[_act(artist)] = counts.get(_act(artist), 0) + 1
    return counts


def _confirmed(
    claim: tuple[str | None, str], artist: str, title: str, acts: dict[str, int] | None = None
) -> tuple[str | None, str]:
    """A text search's album, only if MusicBrainz agrees; otherwise none.

    iTunes' catalogue is full of compilations and placeholder dates, and
    Discogs and Deezer gave the Odds & Sods songs "Special Collection",
    "Recorded Live" and a film soundtrack (Grey, 2026-10-22).
    """
    album, reason = claim
    if album is None:
        return claim
    ok, evidence = mb_confirm(artist, album, title, acts=acts)
    return (album if ok else None), f"{reason}; {evidence}"


#: album_verified_at of an album the check cleared; the tagger then removes
#: the album tag too, so a rebuild from the files cannot bring it back.
CLEARED_BY_CHECK = "cleared: not confirmed"


def _ensure_columns(conn) -> None:  # type: ignore[type-arg]
    """The column this stage owns, beside the code that reads it.

    album_verified_at is added by db.open_db instead, before any intake, so
    the albums already in the catalogue can be told from arrivals.
    """
    ensure_columns(conn, (("album_fill_checked_at", "TEXT"),))


#: An album that is not an album. Grey, 2026-10-03 ("yes"): a source folder's
#: playlist name -- "My playlist S", 1,841 songs in the USB1 batch -- counts
#: as no album, so a real one may replace it. Nothing else is ever replaced.
#: Which names are playlists is playlist_album's rule, called from SQL
#: (_playlist_rule): this said `LIKE 'My playlist%'`, which missed a name
#: ending in "Playlist" that the rest of MUSAEUS treats as one (review of
#: slice A).
NO_ALBUM_SQL = "(album IS NULL OR TRIM(album)='' OR is_playlist_album(album))"


def _playlist_rule(conn) -> None:  # type: ignore[no-untyped-def]
    """Make playlist_album.is_playlist_album callable from this connection's SQL."""
    conn.create_function("is_playlist_album", 1, is_playlist_album, deterministic=True)


_CANDIDATES = (
    f"FROM archive WHERE status='CATALOGUED' AND {NO_ALBUM_SQL} "
    "AND (album_fill_checked_at IS NULL OR album_fill_checked_at='')"
)

#: An album a song ARRIVED with, not yet checked (Grey, 2026-10-23, option B:
#: the streaming service's names include "70s Hits" and "Greatest Hits").
#: Classical is left alone: MusicBrainz credits its recordings to performers,
#: and MUSAEUS files classical by composer, so the check could never agree.
_TO_CHECK = (
    "FROM archive WHERE status='CATALOGUED' AND NOT "
    f"{NO_ALBUM_SQL} AND (album_verified_at IS NULL OR album_verified_at='') "
    "AND COALESCE(genre, '') NOT LIKE 'Classical%'"
)


class AlbumFillStage(BaseStage):
    """Album Fill — an empty album from AcoustID, then Discogs, then Deezer."""

    NAME = "album-fill"

    @classmethod
    def plan_candidates(cls, conn, cfg) -> tuple[int, str]:
        """Rows this stage would act on. Read-only; see planner.py."""
        what = "catalogued rows with no album, not yet asked"
        _playlist_rule(conn)
        # Arriving albums to check. Before album_verified_at exists every album
        # in the catalogue is old (open_db stamps them all), so none; songs
        # still in INBOX are counted by ingest, and checked when they arrive.
        try:
            to_check = int(conn.execute(f"SELECT COUNT(*) {_TO_CHECK}").fetchone()[0])
        except sqlite3.OperationalError:
            to_check = 0
        what += f", plus {to_check:,} arriving album(s) to check with MusicBrainz"
        for query in (
            f"SELECT COUNT(*) {_CANDIDATES}",
            # album_fill_checked_at arrives on the first real run
            f"SELECT COUNT(*) FROM archive WHERE status='CATALOGUED' AND {NO_ALBUM_SQL}",
        ):
            try:
                return int(conn.execute(query).fetchone()[0]) + to_check, what
            except sqlite3.OperationalError:
                continue
        return to_check, what  # a catalogue without an album column has nothing to fill

    def validate(self, ctx: RunContext) -> None:
        if not ctx.config.acousticid_api_key:
            logger.warning("[album-fill] no AcoustID key: only Discogs and Deezer will be asked")

    def _fill(self, ctx: RunContext, dry_run: bool) -> StageResult:
        result = self._make_result(dry_run=dry_run)
        if dry_run:
            n, what = self.plan_candidates(ctx.conn, ctx.config)
            result.files_processed = n
            result.notes.append(f"[DRY RUN] {n:,} {what}; no site asked")
            ctx.record_stage(result)
            return result

        from .acousticid import _ensure_columns as _fingerprint_columns

        _COOLDOWN.reset()  # a cooldown lasts one stage run
        _fingerprint_columns(ctx.conn)  # read below; AcoustID may never have run here
        _ensure_columns(ctx.conn)
        _playlist_rule(ctx.conn)
        cfg = ctx.config
        aid_key = cfg.acousticid_api_key
        dg_key, dg_secret = cfg.discogs_consumer_key, cfg.discogs_consumer_secret
        tally: dict[str, int] = {}
        recordings: dict[int, list[dict]] = {}  # the fingerprint's albums, once per row
        acts = _library_acts(ctx.conn)
        outage = _OutageGuard(_COOLDOWN)
        result.files_changed += self._check_arrived_albums(
            ctx, tally, recordings, acts, outage=outage
        )
        rows = ctx.conn.execute(
            f"SELECT id, file_path, artist, title, chromaprint, chromaprint_duration {_CANDIDATES} "
            "ORDER BY artist, title"
        ).fetchall()
        mb_cache: dict[str, str | None] = {}

        def first_release(rg_id: str) -> str | None:
            if rg_id not in mb_cache:
                time.sleep(_MB_RATE_S)
                mb_cache[rg_id] = mb_first_release(rg_id)
            return mb_cache[rg_id]

        for i, row in enumerate(rows, 1):
            result.files_processed += 1
            artist, title = (row["artist"] or "").strip(), (row["title"] or "").strip()
            album, source, reason, answered = None, "", "", False
            # Only a row that will ask a live site may use a breaker probe.
            fingerprint = row["chromaprint"] and row["chromaprint_duration"]
            needs_lookup = bool(
                artist and title and ((aid_key and fingerprint) or not _names_a_version(title))
            )
            if needs_lookup and not outage.allow():
                outage.deferred += 1
                result.files_skipped += 1
                tally["no answer (asked again next run)"] = (
                    tally.get("no answer (asked again next run)", 0) + 1
                )
                continue
            try:
                # No artist or no title, no way to tell which recording is ours:
                # not asked, not stamped (Codex review of #223, rounds 2 and 3).
                groups: list[dict] = []
                if aid_key and artist and title and fingerprint:
                    if row["id"] in recordings:
                        groups = recordings[row["id"]]
                    else:
                        time.sleep(_AID_RATE_S)
                        groups = acoustid_release_groups(
                            row["chromaprint"],
                            row["chromaprint_duration"],
                            aid_key,
                            artist,
                            title,
                            acts,
                        )
                    album, reason = (
                        choose_from_release_groups(groups, artist, first_release)
                        if groups
                        else (None, "no AcoustID release groups")
                    )
                    source, answered = "acoustid", True
                # A live recording is never given a studio album by name (Grey,
                # 2026-10-23): the text sources know only the song, not the take.
                text_ok = (
                    artist and title and not _names_a_version(title) and not _live_only(groups)
                )
                if _live_only(groups) and album is None:
                    reason = "a live recording: no studio album by name"
                if album is None and text_ok and dg_key and dg_secret:
                    time.sleep(_DISCOGS_RATE_S)
                    album, reason = _confirmed(
                        choose_from_discogs(
                            discogs_search(artist, title, dg_key, dg_secret), artist
                        ),
                        artist,
                        title,
                        acts,
                    )
                    source, answered = "discogs", True
                if album is None and text_ok:
                    time.sleep(_DEEZER_RATE_S)
                    album, reason = _confirmed(
                        choose_from_deezer(deezer_search(artist, title), artist, title),
                        artist,
                        title,
                        acts,
                    )
                    source, answered = "deezer", True
                if album is None and text_ok:
                    time.sleep(_ITUNES_RATE_S)
                    album, reason = _confirmed(
                        choose_from_itunes(itunes_search(artist, title), artist, title),
                        artist,
                        title,
                        acts,
                    )
                    source, answered = "itunes", True
            except Unavailable as exc:
                # Not an answer: leave the row unstamped, ask again next run.
                outage.failure()
                result.files_skipped += 1
                tally["no answer (asked again next run)"] = (
                    tally.get("no answer (asked again next run)", 0) + 1
                )
                logger.warning("[album-fill] %s: %s", row["file_path"], exc)
                continue
            if not answered:
                # Nothing could be asked: no stored fingerprint, and a title
                # naming a version is never searched by text. Not stamped, so a
                # fingerprint stored later still gets its turn. Such a row must
                # not reset the breaker.
                result.files_skipped += 1
                tally["nothing to ask"] = tally.get("nothing to ask", 0) + 1
                continue
            outage.success()

            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            if album:
                # As Normalize stores it: every word capitalised (Grey, 2026-10-11),
                # or the folder took the source's spelling for one run and moved
                # again on the next ("Exile on Main St", batch 3, 2026-10-25).
                album = stored_album(album)
                changed = ctx.conn.execute(
                    "UPDATE archive SET album=?, album_fill_checked_at=?, album_verified_at=? "
                    f"WHERE id=? AND {NO_ALBUM_SQL}",
                    (album, now, now, row["id"]),
                ).rowcount
                if changed:
                    result.files_changed += 1
                    ctx.log_event("ALBUM_FILLED", file_path=row["file_path"], new_value=album,
                                  stage=self.NAME, note=f"{source}: {reason}")  # fmt: skip
                    tally[f"filled from {source}"] = tally.get(f"filled from {source}", 0) + 1
            else:
                ctx.conn.execute(
                    "UPDATE archive SET album_fill_checked_at=? WHERE id=?", (now, row["id"])
                )
                ctx.log_event("ALBUM_LEFT_EMPTY", file_path=row["file_path"], stage=self.NAME,
                              note=f"{source or 'none'}: {reason}")  # fmt: skip
                tally["left empty"] = tally.get("left empty", 0) + 1
            if i % _COMMIT_EVERY == 0:
                ctx.conn.commit()
        ctx.conn.commit()
        for k, v in sorted(tally.items(), key=lambda kv: -kv[1]):
            result.notes.append(f"{v:,} {k}")
        if outage.stopped or outage.deferred:
            result.notes.append(
                f"  stopped live site lookups after {outage.consecutive} consecutive "
                f"failure(s) — {outage.deferred} row(s) left for a later run."
            )
        ctx.record_stage(result)
        return result

    def _check_arrived_albums(
        self,
        ctx: RunContext,
        tally: dict[str, int],
        recordings: dict[int, list[dict]],
        acts: dict[str, int],
        outage: _OutageGuard | None = None,
    ) -> int:
        """Keep an album a song arrived with only if MusicBrainz confirms it.

        Confirmed: stamped, kept. Not confirmed: cleared, so the fill below looks
        the album up in this same run. No answer: left as it is, asked next run.
        A title naming a version (live, remix...) is not asked: its own album
        is often a live album, which the check, made for studio albums, refuses.
        Returns the number of albums cleared.
        """
        cleared = 0
        if outage is None:
            outage = _OutageGuard(_COOLDOWN)
        aid_key = ctx.config.acousticid_api_key
        composers = _composers(ctx.conn, ctx.config.meta_dir)
        rows = ctx.conn.execute(
            f"SELECT id, file_path, artist, title, album, chromaprint, chromaprint_duration "
            f"{_TO_CHECK} ORDER BY artist, title"
        ).fetchall()
        for row in rows:
            artist, title = (row["artist"] or "").strip(), (row["title"] or "").strip()
            if not artist or not title:
                continue
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            # The version as a label -- "(Live)", "- Live 1972" -- not a word of
            # the title: "Live and Let Die" is checked (Codex review of #229, round 3).
            label = " ".join(BRACKETED.findall(title)) + " " + title.partition(" - ")[2]
            if _VERSION_QUALIFIER.search(label) or _EDIT_LABEL.search(title):
                ctx.conn.execute(
                    "UPDATE archive SET album_verified_at=? WHERE id=?",
                    (f"not asked: the title names a version ({now})", row["id"]),
                )
                continue
            if _names_a_classical_work(title, composers):
                ctx.conn.execute(
                    "UPDATE archive SET album_verified_at=? WHERE id=?",
                    (f"not asked: the title names a classical work ({now})", row["id"]),
                )
                continue
            if not outage.allow():
                outage.deferred += 1
                tally["arriving album: no answer (asked again next run)"] = (
                    tally.get("arriving album: no answer (asked again next run)", 0) + 1
                )
                continue
            fingerprint_failed = False
            try:
                # The fingerprint first: it knows which recording this is, a live
                # one included; MusicBrainz's search knows studio albums only.
                if aid_key and row["chromaprint"] and row["chromaprint_duration"]:
                    time.sleep(_AID_RATE_S)
                    # No fingerprint answer: MusicBrainz still can (Codex review of #233).
                    try:
                        recordings[row["id"]] = acoustid_release_groups(
                            row["chromaprint"],
                            row["chromaprint_duration"],
                            aid_key,
                            artist,
                            title,
                            acts,
                        )
                    except Unavailable:
                        fingerprint_failed = True
                groups = recordings.get(row["id"], [])
                if _on_its_album(groups, row["album"], artist):
                    ok, evidence = True, "fingerprint: the recording is on this album"
                elif _live_only(groups):
                    # A live recording keeps its live albums only: a title search
                    # finds the studio take (Codex review of #233, round 4).
                    ok, evidence = False, "fingerprint: a live recording, not on this album"
                else:
                    # No fingerprint answer: a live album of that name counts too.
                    ok, evidence = mb_confirm(
                        artist, row["album"], title, live_ok=not groups, acts=acts
                    )
                    if not ok and fingerprint_failed:
                        # The studio-only search's "no" is not a no for a live album
                        # (Codex review of #233, round 3): ask again next run.
                        raise Unavailable(
                            "fingerprint lookup failed and MusicBrainz could not confirm"
                        )
            except Unavailable as exc:
                outage.failure()
                tally["arriving album: no answer (asked again next run)"] = (
                    tally.get("arriving album: no answer (asked again next run)", 0) + 1
                )
                logger.warning("[album-fill] %s: %s", row["file_path"], exc)
                continue
            outage.success()
            if ok:
                ctx.conn.execute(
                    "UPDATE archive SET album_verified_at=? WHERE id=?", (now, row["id"])
                )
                tally["arriving album confirmed"] = tally.get("arriving album confirmed", 0) + 1
                continue
            ctx.conn.execute(
                "UPDATE archive SET album=NULL, album_verified_at=? WHERE id=?",
                (f"{CLEARED_BY_CHECK} ({now})", row["id"]),
            )
            ctx.log_event("ALBUM_CLEARED", file_path=row["file_path"], old_value=row["album"],
                          stage=self.NAME, note=f"arriving album not confirmed: {evidence}")  # fmt: skip
            tally["arriving album not confirmed, looked up"] = (
                tally.get("arriving album not confirmed, looked up", 0) + 1
            )
            cleared += 1
        ctx.conn.commit()
        return cleared

    def dry_run(self, ctx: RunContext) -> StageResult:
        return self._fill(ctx, dry_run=True)

    def verify_effect(self, ctx: RunContext, result: StageResult) -> list[str]:
        """A row the stage says it filled must have that album now, and a row it
        cleared must not carry the rejected name (Codex review of #229, round 3)."""
        problems: list[str] = []
        rows = ctx.conn.execute(
            "SELECT a.file_path, a.album, e.new_value FROM archive a JOIN events e "
            "ON e.file_path = a.file_path WHERE e.run_id = ? AND e.event_type = 'ALBUM_FILLED' "
            "ORDER BY e.id DESC LIMIT 10",
            (ctx.run_id,),
        ).fetchall()
        wrong = [r["file_path"] for r in rows if (r["album"] or "") != (r["new_value"] or "")]
        if wrong:
            problems.append(
                f"{len(wrong)} filled row(s) do not carry the album written: {wrong[:3]}"
            )
        # Unless a source filled the same name back in this run: AcoustID found
        # Santana's "Shaman" and Bobby McFerrin's "The Mozart Sessions" after the
        # text search could not (the first real batch, 2026-10-23).
        back = ctx.conn.execute(
            "SELECT a.file_path FROM archive a JOIN events e ON e.file_path = a.file_path "
            "WHERE e.run_id = ? AND e.event_type = 'ALBUM_CLEARED' AND e.stage = ? "
            "AND a.album = e.old_value AND NOT EXISTS (SELECT 1 FROM events f "
            "WHERE f.run_id = e.run_id AND f.file_path = e.file_path "
            "AND f.event_type = 'ALBUM_FILLED' AND f.new_value = a.album) LIMIT 10",
            (ctx.run_id, self.NAME),
        ).fetchall()
        if back:
            problems.append(
                f"{len(back)} cleared row(s) still carry the rejected album: "
                f"{[r[0] for r in back][:3]}"
            )
        return problems

    def run(self, ctx: RunContext) -> StageResult:
        return self._fill(ctx, dry_run=False)
