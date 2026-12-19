#!/usr/bin/env python3
"""
MUSAEUS — DupeResolver Stage (end of Act 2)

Physically relocates duplicate-group losers out of the batch and into the
system trash, per Grey's instruction of 2026-12-08. This stage never
deletes: the trash offers Restore, and emptying it is the person's act,
not a stage's.

Runs at the END of Act 2 (after Sentinel/CrossDupe/NearDupe have all had
a chance to flag everything they're going to flag for this batch), and
BEFORE Act 3 (Canonicalize/Forge/Tagger/Finalize). This ordering is the
actual point of building this now rather than later: a confirmed
duplicate gets pulled out of the batch before any ffmpeg conversion or
loudness measurement is wasted on a file that's about to be set aside
anyway.

Destination (Grey, 2026-12-08): the system trash, XDG
    ${XDG_DATA_HOME:-~/.local/share}/Trash/files/<name>
for a file on the home device, or a trash on the file's own disk:
    $topdir/.Trash-$uid/files/<name>
with a .trashinfo naming the original, so a file manager offers Restore.
The old QUARANTINE/DUPES_MOVED hold, and the REVIEW folder before it, are
gone; a loser is never deleted by a stage. The event name
DUPE_MOVED_FOR_REVIEW is kept for history.

A resolved file that turns out NOT to be a duplicate after human review
restores from the trash to its original path, which is the path the
manifest and restore script name (not the ALAC-Library path Finalize
would have produced for it).

Keeper selection:
  - EXACT / NEAR groups (multiple files WITHIN this batch): Grey's keep
    rule (keep_rule.py, via _keeper_sort_key and _rank) -- the one rule.
    `musaeus dedupe`'s auto writes nothing and leaves groups to it.
  - CROSS_BATCH groups (this batch's file vs. something already in
    ALAC-Library from a prior batch): there is nothing to choose
    between -- the prior-batch copy is untouched and already safe, so
    the incoming file is simply the one that moves.

Two resolution sources feed the same move+manifest logic (Grey's
2026-08-12 fix, after a confirmed incident -- see below):
  1. duplicates-table-driven groups (status='pending') -- NEAR,
     CROSS_BATCH, and any freshly-detected EXACT group.
  2. Live EXACT-hash clusters, derived directly from archive.audio_hash
     collisions among CATALOGUED rows (_get_live_exact_clusters),
     bypassing duplicates.status entirely. This exists because
     `musaeus dedupe --auto`/manual review only ever flips
     duplicates.status -- it never moves a file, and duplicates.file_path
     goes stale the moment a file is later finalized to a new path by
     the normal pipeline. Before this fix, that meant an EXACT decision
     made via `musaeus dedupe` was silently never enforced: confirmed in
     the real vault, 6,434 EXACT-type duplicates rows had a stale
     'archive' decision that nothing downstream ever acted on, and 3,480
     collision-suffixed filenames (e.g. "... (2).m4a") landed in
     ALAC-Library in one night as a direct, physical consequence -- both
     copies of each pair got canonicalized and finalized side by side.
     audio_hash survives every move Canonicalize/Finalize make, so
     re-deriving live duplicate clusters from it (rather than trying to
     reconcile a stale path back to an old decision) catches this
     historical backlog and any future recurrence in one mechanism.

Every move is recorded in a per-run manifest CSV (source, destination,
group_id, duplicate_type, moved_codec, moved_bitrate, kept_path,
kept_codec, kept_bitrate -- the codec/bitrate columns exist so a human
reviewing the CSV can see the actual signal behind each decision at a
glance, not just the decision itself) plus an auto-generated bash
restore script (mkdir -p + mv -n pairs, chmod +x) -- ORPHEUS's own
move_lesser_dedupe_candidates.py pattern, ported directly: never
destructive, always reversible from one file.

What this stage deliberately does NOT do:
  - Decide whether something IS a duplicate. That's Sentinel/CrossDupe/
    NearDupe's job, already done by the time this stage runs, for
    everything except the live-EXACT-hash-cluster path above, which
    re-derives the keeper fresh from current data since a stale prior
    decision can't be reliably replayed.
  - Touch groups/rows already resolved -- a duplicates-table group with
    nothing left in 'pending', or an archive row already at
    status='DUPE_REVIEW', is left alone. Re-running this stage is safe.
"""

from __future__ import annotations

import csv
import json
import logging
import os
import re
import shlex
import sqlite3
import stat
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

from .. import trash
from ..brackets import CLOSE, OPEN, base_title
from ..context import RunContext, StageResult
from ..db import SET_ASIDE_STATUSES
from ..dedupe import ACTED_ON_SQL
from ..hasher import audio_hash
from ..keep_rule import LENGTH_SLACK_S, keep_key
from ..restore_script import PYTHON_RESTORE_HEADER, python_restore_call
from .base import BaseStage
from .organize import _remove_emptied_dirs, destination_root

logger = logging.getLogger(__name__)

#: Keep decisions made on the MUSAEUS GUI's Duplicates page. The GUI closes
#: its group as keep/archive and writes one event per decision; the resolver
#: carries out the rejected copies that are still on disk.
GUI_KEEP_EVENT = "GUI_DUPLICATE_KEPT"
GUI_UNDO_EVENT = "GUI_DUPLICATE_UNDO"
GUI_EVENT_STAGE = "musaeus-gui"


def _batch_date(ctx: RunContext) -> str:
    """Same convention as FinalizeStage._batch_date -- overridable for
    tests, defaults to today's real UTC date, computed once per run."""
    override = ctx.get("finalize_batch_date")
    if override:
        return str(override)
    return datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")


def _connected_groups(conn, group_ids: list[str]) -> list[list[str]]:
    """Merge groups that share a file into single components.

    Groups overlap. NEAR matching is fuzzy, so one recording lands in
    several groups, and resolving each independently lets them contradict
    each other: measured on the live vault 2026-08-31, 2,918 NEAR files sit
    in more than one group, and one -- "Al Green - Let's Stay Together" --
    is marked `keep` in near_f122326e and `archive` in near_2231ee82 at the
    same time. Nothing reconciles those. Which one wins is decided by
    whichever group happens to be processed last.

    `already_moved` in _resolve() was the previous mitigation, but it only
    stops a later group MISREPORTING an earlier group's move as "file
    missing". It does not stop that group deciding to move a file an
    earlier group had chosen to keep -- it just makes the outcome quiet.

    Merging first makes the contradiction unrepresentable: one keeper per
    component, and every other member of it is a loser. This is the same
    correction applied by hand to the 102 ACOUSTIC groups on 2026-08-31,
    where 102 groups collapsed to 95 components.

    EXACT clusters keyed by audio_hash cannot overlap -- a file has exactly
    one hash -- so this only concerns the duplicates-table path.

    Joined through a shared file's rows of ANY status, not only pending ones:
    a file marked keep in one group and pending in another joined nothing, so
    the two groups were resolved apart -- two copies of one song left, or the
    file kept in the first and moved as the second's loser. `musaeus dedupe`
    already joined them, so the console showed one set and Act 2 did another
    (Grey's code review, 2026-10-11, finding 4). One function now serves both.
    """
    if not group_ids:
        return []

    parent: dict[str, str] = {g: g for g in group_ids}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    placeholders = ",".join("?" for _ in group_ids)
    rows = conn.execute(
        f"""
        SELECT file_path, group_id, audio_hash FROM duplicates
         WHERE group_id IN ({placeholders})
        """,
        group_ids,
    ).fetchall()

    # A shared PATH is not enough: paths are reused, and two groups that
    # recorded different songs at one path (318 such paths live) are not one
    # set -- joined, a song was moved as another song's loser (pre-merge
    # review of #184). Joined when the recordings agree, or one side never
    # stored one.
    by_path: dict[str, list[tuple[str, str | None]]] = {}
    for r in rows:
        by_path.setdefault(r["file_path"], []).append((r["group_id"], r["audio_hash"] or None))
    for shared in by_path.values():
        for i, (ga, ha) in enumerate(shared):
            for gb, hb in shared[i + 1 :]:
                if ga in parent and gb in parent and (ha is None or hb is None or ha == hb):
                    union(ga, gb)

    components: dict[str, list[str]] = {}
    for g in group_ids:
        components.setdefault(find(g), []).append(g)
    return [sorted(v) for v in components.values()]


def _get_pending_groups(conn) -> list[str]:
    rows = conn.execute(
        f"SELECT DISTINCT group_id FROM duplicates WHERE {ACTED_ON_SQL} ORDER BY group_id"
    ).fetchall()
    return [r[0] for r in rows]


# Markers of a reissued/reprocessed version rather than the original
# release. Grey's rule (2026-08-21): a remaster and its original are the
# SAME song for grouping purposes, but when one must be kept, "the
# original trumps the remaster".
_REISSUE_MARKERS: tuple[str, ...] = (
    "remaster",
    "remastered",
    "remix",
    "re-recorded",
    "rerecorded",
    "anniversary edition",
    "deluxe edition",
    "expanded edition",
    "digital remaster",
)
_REISSUE_RE = re.compile(
    r"\b(?:"
    + "|".join(re.escape(w) for w in sorted(_REISSUE_MARKERS, key=len, reverse=True))
    + r")\b",
    re.IGNORECASE,
)
# A new mix is further from the original than a remaster of it: "Tumbling Dice
# (2009 Mix)" lost to "(2005 Digital Remaster)" (Grey, 2026-10-27). A year or
# "New" names a new mix; "Single Mix" or "Original 1973 Stereo Mix" does not.
# shortcut: a mix year before 1990 is read as the original mix ("1965 Stereo
# Mix"); upgrade if an older new mix turns up. A surround mix sent to stereo is
# a new mix too: "(5.1 Mix)" loses to the original stereo (Grey, 2026-10-28).
_REMIX_RE = re.compile(
    r"\b(?:re-?mix(?:ed)?|(?:new|199\d|20\d\d|5\.1)\s+(?:stereo\s+|mono\s+|surround\s+)?mix"
    r"|surround\s+mix)\b",
    re.IGNORECASE,
)
_ORIGINAL_RE = re.compile(r"\boriginal\b", re.IGNORECASE)
# Grey, 2026-10-30: a named mix ("Art Mix", "Steve Angello & Sebastian Ingrosso
# Mix"), an edit, and an extended, club, dub, single, radio, 7''/12'', film or
# movie version rank as a new mix ("yes"; "album wins"). Read only in a label,
# a bracket or a " - " part: a song may be named "Club Tropicana".
_LOWER_MIX_RE = re.compile(
    r"\bmix\b|\bedit\b|\bextended\b"
    r"|(?:\b(?:single|radio|film|movie|club|dub|pop|dance)|\b(?:7|12)(?:''|\"|-inch))"
    r"\s+(?:version|edit|mix)\b"
    # "(Mono Single)": a single without "Version" (CodeRabbit, review of #269).
    r"|\bmono\s+single\b",
    re.IGNORECASE,
)
#: Mixes that are not new ones: the album's own, its stereo or mono form.
_NEUTRAL_MIX_RE = re.compile(r"\b(?:original|album|lp|stereo|mono)\s+(?:mix|version)\b", re.I)
_MONO_RE = re.compile(r"\bmono\b", re.IGNORECASE)
#: The old release a mono label lifts: a single or an edit, never a club or extended mix.
_MONO_RELEASE_RE = re.compile(r"\b(?:single|edit)\b|\b(?:7|45)(?:''|\"|-inch)", re.IGNORECASE)
# An arrangement is not the original either: Bach's "Air" for orchestra over
# its longer piano arrangement (Grey, 2026-10-26: "A. Original"). Read inside
# a bracket only, "(Arr. For Piano)": a song may be NAMED "The Arrangement"
# (Codex review of #256). "Arr" not "Trans": "Trans-Europe Express".
# Grey, 2026-10-30, on "Oh! Darling (Jam)" and "Hoogie Boogie (Instrumental
# Version)" kept over the album and vocal versions: a jam, instrumental, acoustic,
# demo, alternate, outtake or rehearsal version ranks lower, like an arrangement.
# Not "session" ("The Sun Sessions" are the originals) nor "take" ("Master Take").
_ARRANGED_RE = re.compile(
    r"\b(?:arr|arranged|arrangement|transcribed|transcription|bearbeitung)\b", re.IGNORECASE
)
_LOWER_VERSION_RE = re.compile(
    r"\b(?:jam|instrumental|acoustic|demo|alternate|outtake|rehearsal|cha[\s-]cha)\b", re.IGNORECASE
)
#: A dance arrangement named after the song, outside a bracket: "Moon River Cha Cha"
#: (Grey, 2026-11-01: "add words then standard rules apply").
_DANCE_ARRANGEMENT_RE = re.compile(r"\s(?:cha[\s-]cha)\s*$", re.IGNORECASE)
#: An artist credit in a bracket: "(feat. Pearl Jam)" is not a jam (CodeRabbit, #266).
_CREDIT_RE = re.compile(r"^\s*(?:feat\.?|featuring|ft\.?|with)\s", re.IGNORECASE)
_BRACKET_SPLIT_RE = re.compile(rf"([{OPEN}{CLOSE}])")


# A live recording is a different performance, not a worse copy -- but when
# a duplicate group holds both and only one can be kept, Grey's rule
# (confirmed 2026-08-22) is studio first: the keep rule's first step, above
# the codec since Grey, 2026-10-22 (keep_rule.py).
_LIVE_MARKERS: tuple[str, ...] = (
    "live",
    "in concert",
    "unplugged",
    "concert",
    "at the bbc",
    "bbc session",
    "radio session",
    "live session",
)
_LIVE_RE = re.compile(
    r"\b(?:"
    + "|".join(re.escape(w) for w in sorted(_LIVE_MARKERS, key=len, reverse=True))
    + r")\b",
    re.IGNORECASE,
)
#: In a song's or album's NAME the word "live" is a word of the name -- "Live And
#: Let Die", "How Do I Live", the single "Live Is Life" -- so there only a live
#: phrase counts ("Live At Leeds", "Live Version", "Live 8"), or an album name
#: ending in it ("April Wine Live", "Live!"). In a label it always counts: "(Live)",
#: "- Live 1983".
_LIVE_PHRASE_RE = re.compile(
    r"\blive\s+(?:at|from|in|version|recordings?|sessions?|albums?|\d+)\b", re.IGNORECASE
)
_LIVE_NAME_RE = re.compile(
    r"\b(?:"
    + "|".join(
        re.escape(w) for w in sorted(_LIVE_MARKERS, key=len, reverse=True) if "live" not in w
    )
    + r")\b",
    re.IGNORECASE,
)


def _is_live(m: dict) -> bool:
    """True if this copy advertises itself as a live recording.

    Read from title AND album: sources put it in either -- "Stormy Monday
    (live at Fillmore East)" as a title, "Unplugged" as an album -- or it is
    the length of a copy that does (_share_live_take).
    """
    return bool(m.get("live_take")) or _labelled_live(m)


def _labelled_live(m: dict) -> bool:
    """The copy's own title or album says live, or MusicBrainz marks its recording
    live (mb-work: "Before The Flood" names no "live"; Grey, 2026-11-01) -- never a
    length read from another copy.

    A label says it ("(Live)", "- Live 1983"); a name only by a live phrase
    (_LIVE_PHRASE_RE): 21 studio songs named "Live And Let Die", "Live Forever",
    "How Do I Live" ranked as live and lost to any other copy (2026-11-01).
    """
    labels, names = [], []
    for text in (m.get("title") or "", m.get("album") or ""):
        # Inner brackets first, then the ones around them: "(Live (1957/Newport))".
        while inner := _bracket_labels(text):
            labels += inner
            text = _outside(text)
        name, *tail = text.split(" - ")
        labels += tail
        names.append(name)
    return (
        bool(m.get("mb_live"))
        or any(_LIVE_RE.search(label) for label in labels)
        or any(_LIVE_NAME_RE.search(n) or _LIVE_PHRASE_RE.search(n) for n in names)
        # An album named for it: "April Wine Live", "Live!". A song so named is
        # not: "How Do I Live".
        or bool(re.search(r"\blive\W*$", names[1], re.IGNORECASE))
    )


def _is_reissue(m: dict) -> bool:
    """True if this copy advertises itself as a remaster/reissue.

    Read from title AND album, because the marker lands in either
    depending on the source -- "A Monday Date (Remastered)" as a title,
    "Chicago High Life (2013 Remaster)" as an album.
    """
    haystack = f"{m.get('title') or ''} {m.get('album') or ''}"
    return bool(_REISSUE_RE.search(haystack))


def _is_remix(m: dict) -> bool:
    """True if this copy's title or album says it is a new mix."""
    return _mix_kind(m) == 2


def _mix_kind(m: dict) -> int:
    """2 a new mix, 1 a single or edit labelled mono, 0 neither.

    Title and album apart: a title "Original" must not hide an album "Remixed"
    (Codex review of #258). "Original" in the marker's own label says it is the
    original mix, "(Original (Re-Mix))"; a song NAMED "Original Sin" can still
    be remixed. Grey, 2026-10-31, keeping the Isley Brothers' "This Old Heart Of
    Mine (Single Version / Mono)" over its longer "(Jesse Javan Remix)": "mono
    beats remix". A mono single or edit is the old release, so it ranks with a
    remaster: above any new mix, still below the album ("album wins").
    """
    kind = 0
    title, album = m.get("title") or "", m.get("album") or ""
    # "Song (Single Version)" on "The Singles (Mono)", or "Song (Single Version)
    # (Mono)", is a mono single too; a song NAMED "Mono" is not (CodeRabbit,
    # review of #269).
    labels = [*_bracket_labels(title), *_bracket_labels(album), _outside(album),
              *_outside(title).split(" - ")[1:]]  # fmt: skip
    mono = any(_MONO_RE.search(p) for label in labels for p in _mix_parts(label))
    for text in (title, album):
        for hit in _REMIX_RE.finditer(text):
            if not _ORIGINAL_RE.search(_label_of(text, hit.start())):
                return 2
        for hit in _LOWER_MIX_RE.finditer(text):
            label = _label_of(text, hit.start())
            if label == text:
                continue
            # Each part on its own: "(Original Mix - Radio Edit)" is an edit; a
            # credit or a film's title is no mix: "(feat. Little Mix)", "(From
            # The Film "The Mix")" (CodeRabbit, review of #267).
            inner = re.sub(rf"^\s*[{OPEN}]|[{CLOSE}]\s*$", "", label)
            for part in _mix_parts(inner):
                if _ORIGINAL_RE.search(part):
                    continue
                if _LOWER_MIX_RE.search(_NEUTRAL_MIX_RE.sub(" ", part)):
                    # "(Club Mix / Mono)" is still a mix (CodeRabbit, review of #269).
                    if not mono or not _MONO_RELEASE_RE.search(part):
                        return 2
                    kind = 1
    return kind


def _mix_parts(label: str) -> list[str]:
    """A label's parts that can speak of the mix. A credit or a film's title says
    nothing of it, mono included: "(Single Version / From The Film Mono)",
    "(Single Version, From The Film Mono)" (CodeRabbit, review of #269)."""
    parts = re.split(r"\s+-\s+|\s*/\s*|\s*,\s*(?=from\b)", label, flags=re.IGNORECASE)
    return [
        p for p in parts if not _CREDIT_RE.match(p) and not re.match(r"\s*from\b", p, re.IGNORECASE)
    ]


#: A year in a live label: "(Live 1968)", "(Live At Central Park ... September 19, 1981)".
_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")


def _recorded_year(m: dict) -> int | None:
    """The year a live copy was recorded, from its own label that says live:
    "Crossroads (Live 1968)" -> 1968. A label that also says remaster(ed) is not
    read: its year may be the remaster's ("(Live / Remastered 2009)"). Read whole,
    nested brackets in it: "(Live 2009 (Remastered))" (CodeRabbit, review of #282)."""
    for text in (m.get("title") or "", m.get("album") or ""):
        outside = text
        while _bracket_labels(outside):
            outside = _outside(outside)
        for label in _outer_labels(text) + outside.split(" - ")[1:]:
            if _LIVE_RE.search(label) and not re.search(r"remaster", label, re.IGNORECASE):
                years = [int(y) for y in _YEAR_RE.findall(label)]
                if years:
                    return min(years)
    return None


def _share_live_year(members: list[dict]) -> None:
    """Grey, 2026-11-02 (Strawberry's rule of 10-29, "Crossroads 1968 over 1988"):
    of two live recordings, the earlier is kept. Marked only when every live
    member names its year and the years differ: one undated take may be the
    earliest. Set by the whole group first (swap tool): a pair's own comparison
    keeps it, as _share_unknown_album does (CodeRabbit, review of #263)."""
    if members and all("live_year" in m for m in members):
        return
    live = [m for m in members if _is_live(m)]
    years = [_recorded_year(m) for m in live]
    marked = len(live) >= 2 and all(years) and len(set(years)) > 1
    for m in members:
        m["live_year"] = None
    if marked:
        for m, year in zip(live, years, strict=True):
            m["live_year"] = year


def _bracket_labels(text: str) -> list[str]:
    """What each innermost bracket holds: "(Single Version) (Mono)" -> both."""
    return re.findall(rf"[{OPEN}]([^{OPEN}{CLOSE}]*)[{CLOSE}]", text)


def _outer_labels(text: str) -> list[str]:
    """What each outermost bracket holds, nested brackets kept:
    "(Live 2009 (Remastered))" -> ["Live 2009 (Remastered)"]."""
    labels, depth, start = [], 0, 0
    for i, ch in enumerate(text):
        if re.fullmatch(rf"[{OPEN}]", ch):
            start = start if depth else i + 1
            depth += 1
        elif re.fullmatch(rf"[{CLOSE}]", ch) and depth:
            depth -= 1
            if not depth:
                labels.append(text[start:i])
    return labels


def _outside(text: str) -> str:
    """The text with its brackets taken out."""
    return re.sub(rf"[{OPEN}][^{OPEN}{CLOSE}]*[{CLOSE}]", " ", text).strip()


def _label_of(text: str, at: int) -> str:
    """The whole label a marker at *at* sits in: the outermost bracket open there,
    to its close; else the " - " part around it (Codex review of #258, round 3)."""
    depth, start = 0, 0
    for i, ch in enumerate(text):
        if re.fullmatch(rf"[{OPEN}]", ch):
            if not depth and i < at:
                start = i
            depth += 1
        elif re.fullmatch(rf"[{CLOSE}]", ch):
            depth = max(depth - 1, 0)
            if not depth and start < at <= i:
                return text[start : i + 1]
        if i == at - 1 and not depth:
            break
    if depth and start < at:
        return text[start:]
    return text[:at].rsplit(" - ", 1)[-1] + text[at:].split(" - ", 1)[0]


def _is_arranged(m: dict) -> bool:
    """True if this copy's title or album says, inside a bracket, it is an arrangement.

    Title and album apart: "Song (Original Mix" must not run on into its album.
    Brackets are counted, so "(For Piano [2024] Arr.)" is still inside one.
    """
    name = m.get("title") or ""
    while _bracket_labels(name):  # "Moon River Cha Cha (Remastered (2003))"
        name = _outside(name)
    if _DANCE_ARRANGEMENT_RE.search(name):
        return True
    for text in (m.get("title") or "", m.get("album") or ""):
        depth = 0
        for piece in _BRACKET_SPLIT_RE.split(text):
            if re.fullmatch(rf"[{OPEN}]", piece):
                depth += 1
            elif re.fullmatch(rf"[{CLOSE}]", piece):
                depth = max(depth - 1, 0)
            elif depth and (
                _ARRANGED_RE.search(piece)
                or _LOWER_VERSION_RE.search(
                    # A credit's own words never count; a label after it does:
                    # "(feat. Jane - Acoustic Version)" (CodeRabbit, #266).
                    piece.split(" - ", 1)[1]
                    if _CREDIT_RE.match(piece) and " - " in piece
                    else ""
                    if _CREDIT_RE.match(piece)
                    else piece
                )
            ):
                return True
    return False


#: duplicates.status values meaning "this row has already been dealt with".
#: A member in one of these states is not a candidate to keep.
# Not 'keep'. An EXACT group is named after its recording (dup_<hash>), so a
# new arrival identical to a library master joins the master's OLD group,
# where the master is still marked 'keep'. Ranked as already dealt with, the
# master lost to its own copy (P!nk, Pointer Sisters, SRV, 2026-09-26).
_ALREADY_RESOLVED: frozenset[str] = frozenset({"archive", "review"})
#: Never the keeper: moved away already, or archived by a person.


def _looks_baked(m: dict) -> bool:
    """True if the catalogue records this copy as made by the retired -18 LUFS bake.

    A record, not a measurement (Grey, 2026-10-29: "If it was baked already,
    there should be a ref in the metadata"). Loudness alone took 21 originals
    for baked copies, Grey's hand-kept 96 kHz "Suspicious Minds" among them,
    and swapped them for 44.1 kHz downloads (Streamrip batches 1-6). The old
    copies are marked by scripts/mark_baked_copies.py.
    """
    return bool(m.get("lufs_baked_at"))


def _share_baked_mark(members: list[dict]) -> None:
    """Mark a member baked when another member with the same audio is.

    A new arrival with the SAME audio as a baked master is that baked copy,
    but read on its own it never looked baked, and won: 119 masters were
    swapped for identical copies of themselves (2026-09-26).
    """
    baked = {_hash_of(m) for m in members if _looks_baked(m)} - {None, ""}
    for m in members:
        if _hash_of(m) in baked:
            m["lufs_baked_at"] = m.get("lufs_baked_at") or "same audio as a baked copy"


def _hash_of(m: dict) -> str | None:
    return m.get("current_hash") or m.get("recorded_hash") or m.get("audio_hash")


#: Tighter than NearDupe's 2 s same take: a studio copy wrongly read as live
#: would lose Grey's first rule.
_LIVE_TAKE_SECONDS = 0.5


def _share_version_label(members: list[dict]) -> None:
    """Mark every copy with the same audio as one labelled a lower version.

    A filed "Song (Demo)" and an unlabelled copy of the same audio are the same
    demo: read alone, the unlabelled one could beat the original on quality
    (CodeRabbit, review of #266). Shared by audio identity, as the baked record is.
    """
    lower = {_hash_of(m) for m in members if _is_arranged(m)} - {None, ""}
    # A new mix too: an unlabelled copy of a "(Radio Edit)" is that edit (#267).
    mixed = {_hash_of(m) for m in members if _is_remix(m)} - {None, ""}
    # And a mono single: an unlabelled copy of it is not the original (CodeRabbit,
    # review of #269). Before the unknown-album grade, which keeps it.
    mono = {_hash_of(m) for m in members if _mix_kind(m) == 1} - {None, ""} - mixed
    for m in members:
        if _hash_of(m) in lower:
            m["lower_version"] = True
        if _hash_of(m) in mixed:
            m["new_mix"] = True
        if _hash_of(m) in mono:
            m.setdefault("era_as", 1)


def _share_live_take(members: list[dict]) -> None:
    """Mark every member within 0.5 s of a live-labelled one as that live take.

    One take labelled live on one copy only: Bruce Hornsby's "The End Of The
    Innocence (Live)" lost to its own 2003 remaster as "studio" (batch 7,
    2026-10-25). Shared by the resolver and the swap tool, as loudness is.
    """
    # Seeded by labels only: a copy read as live by length must not pass it on,
    # 100.0 -> 100.4 -> 100.8 s (Codex review of #248, round 2).
    live = [float(m["duration"]) for m in members if m.get("duration") and _labelled_live(m)]
    for m in members:
        d = float(m.get("duration") or 0)
        if d and any(abs(d - x) <= _LIVE_TAKE_SECONDS for x in live):
            m["live_take"] = True


def _era(m: dict) -> int:
    """Keep rule step 3: 0 the original, 1 a remaster or a mono single, 2 a new mix."""
    kind = _mix_kind(m)
    return 2 if kind == 2 else 1 if kind or _is_reissue(m) else 0


def _share_unknown_album(members: list[dict]) -> None:
    """Rank a copy with no album yet, and no label in its title, as equal to the
    best known copy of its group on the original/remaster step.

    Such a copy may be the original or a remaster: nothing says. Read as the
    original, a download with no album at Act 2 beat Grey's 192 kHz copies on
    "Slugcology 101(remaster)" and "Rock Of The Westies (Remastered)" -- the
    same remasters (2026-10-29). The known copies keep their order: switching
    the step off for the whole group let Glen Campbell's "Rhinestone Cowboy
    (Remix)" beat the plain original on sample rate (Streamrip batch 7).
    """
    unknown = [
        m
        for m in members
        if not (m.get("album") or "").strip()
        and not _is_reissue(m)
        and not _mix_kind(m)
        and not _title_says_original(m)
    ]
    # A copy sharing a new mix's audio is that mix, as keep_key ranks it (#267).
    known = [
        2 if m.get("new_mix") else m.get("era_as", _era(m))
        for m in members
        if not any(m is u for u in unknown)
    ]
    for m in unknown:
        # Set by the whole group first (swap tool): a pair's own comparison must
        # not re-grade it against one copy (CodeRabbit, review of #263).
        # No label at all: the original or a remaster, never a new mix -- so not
        # below a remaster: "Roses Are Red" lost to its own "(Single Version)"
        # when the single was the only known copy (library check, 2026-10-30).
        m.setdefault("era_as", min(min(known, default=0), 1))


def _title_says_original(m: dict) -> bool:
    """True for "Song (Original Mix)" or "Song - Original": a label after the
    song's name, not a song NAMED "Original Sin" (- Single Version) (CodeRabbit,
    review of #262)."""
    t = m.get("title") or ""
    name = re.split(rf" - |[{OPEN}]", t, maxsplit=1)[0]
    return any(hit.start() >= len(name) for hit in _ORIGINAL_RE.finditer(t))


def _keeper_sort_key(m: dict) -> tuple[int, ...]:
    """Best keeper first: Grey's keep rule (musaeus/keep_rule.py), one rule for
    the resolver and the swap tool.

    The resolver ranked by codec, baked, reissue, live, then BITRATE and size;
    Grey's rule of 2026-10-03 says sample rate only ("bitrate between two ALAC
    copies is noise") and then the longer copy. Planned on the live vault
    2026-10-05: 32 of 256 moves kept the shorter copy and 3 kept the lower
    sample rate. Grey: "you may change the keep rule". The length step is
    applied by _rank (a sort key cannot hold a 2 s tolerance).

    Order: already moved away; format; an original over an old baked copy;
    studio over live; original over remaster; the act alone over the song with
    a guest; sample rate; then the copy already filed stays, then the one
    catalogued first (Grey, 2026-10-29: a
    tie makes the copy in the library first "the winner moving forward");
    bitrate and size only break a tie nothing else can
    (a fixed order, not a judgement of quality).
    """
    return (
        # A member this resolver has already moved away cannot be the keeper.
        # Ranked first because it is not a quality judgement at all -- it is
        # whether the file is still where the library expects it.
        #
        # P0-E, 2026-09-09: losers are marked 'archive' while the keeper stays
        # 'pending', so the group is still pending on the next run and every
        # member -- moved ones included -- is re-ranked. An already-moved
        # member winning would be named keeper and the real keeper moved away
        # after it, leaving the library with neither.
        #
        # A member with no catalogue row at its path is not there either: the
        # file was filed, moved or removed since the group was found.
        # A copy a person archived in `musaeus dedupe` is never the keeper.
        1
        if (m.get("dup_status") or "") in _ALREADY_RESOLVED
        or ("current_row" in m and m["current_row"] is None)
        else 0,
        *keep_key(m),
        # Equally good copies: keep the one already filed. Size decided this
        # before, so a few bytes of tags on a new arrival swapped 79 library
        # copies for identical ones (2026-09-25).
        0 if m.get("finalized_at") else 1,
        m.get("id") or m.get("current_row") or 0,
        -(m.get("bitrate") or 0),
        -(m.get("size_bytes") or 0),
    )


def _rank(members: list[dict]) -> None:
    """Sort best keeper first, then Grey's length step (keep_rule step 5).

    Among the members tied with the best on every step before length, the
    longest is kept when it is at least LENGTH_SLACK_S longer than the one
    otherwise first: "Higher Love" 5:48.7 and 5:51.5, both 192 kHz, kept the
    shorter by bitrate (2026-10-05).
    """
    # Live marks come from the members ranked now: one dropped as missing must
    # not leave its mark behind (Codex review of #248, round 3).
    for m in members:
        m.pop("live_take", None)
        m.pop("lower_version", None)
        m.pop("new_mix", None)
        m.pop("era_as", None)
        m.pop("live_year", None)
    _share_live_take(members)
    _share_live_year(members)
    _share_version_label(members)
    _share_unknown_album(members)
    members.sort(key=_keeper_sort_key)
    if len(members) < 2:
        return
    steps = len(keep_key(members[0])) + 1
    best = _keeper_sort_key(members[0])[:steps]
    tied = [m for m in members if _keeper_sort_key(m)[:steps] == best]
    longest = max(tied, key=lambda m: float(m.get("duration") or 0))
    gap = float(longest.get("duration") or 0) - float(members[0].get("duration") or 0)
    if longest is not members[0] and gap >= LENGTH_SLACK_S:
        members.remove(longest)
        members.insert(0, longest)


def _get_group_members(conn, group_id: str) -> list[dict]:
    """Members of one duplicate group, per the duplicates table, sorted
    by _keeper_sort_key (best keeper candidate first)."""
    rows = conn.execute(
        """
        SELECT d.file_path, d.duplicate_type, d.confidence, d.status AS dup_status,
               d.audio_hash AS recorded_hash, a.audio_hash AS current_hash, a.id AS current_row,
               a.status AS current_status, a.finalized_at, a.lufs,
               a.artist, a.album, a.title, a.ext, a.codec, a.bitrate, a.size_bytes,
               a.sample_rate, a.duration, a.kept_by_person_at, a.lufs_baked_at, a.mb_live
          FROM duplicates d
          LEFT JOIN archive a USING (file_path)
         WHERE d.group_id = ?
        """,
        (group_id,),
    ).fetchall()
    members = [dict(r) for r in rows]
    _rank(members)
    return members


def _get_live_exact_clusters(conn) -> list[list[dict]]:
    """
    Find clusters of CATALOGUED archive rows sharing the same audio_hash
    -- i.e. exact-content duplicates still sitting live in the pipeline
    right now -- derived directly from archive.audio_hash rather than
    the duplicates table's own bookkeeping.

    This is a deliberate, confirmed-necessary bypass, not a stylistic
    choice (2026-08-12 incident): `musaeus dedupe --auto`/manual review
    only ever flips duplicates.status to 'keep'/'archive' -- it never
    moves a file or touches archive.file_path or archive.status. And
    duplicates.file_path itself goes stale the moment a file is later
    finalized to a new path by the normal pipeline (INBOX -> STAGING ->
    ALAC-Library), which happens to EVERY file regardless of any
    dedupe.py decision, since nothing downstream consults
    duplicates.status at all. The result, confirmed in the real vault:
    6,434 EXACT-type duplicates rows had a stale 'archive' decision that
    was never physically enforced, and 3,480 collision-suffixed
    filenames (e.g. "... (2).m4a") landed in ALAC-Library in a single
    night as a direct, physical consequence -- both the "keeper" and the
    "archived" copy of each pair were canonicalized and finalized side
    by side, because nothing after Sentinel/dedupe.py ever looked at
    duplicates.status again.

    audio_hash is the fix: Canonicalize/Finalize update file_path and
    status but never touch audio_hash, so it stays a reliable identity
    key across any number of moves -- unlike file_path, which is exactly
    what goes stale. Querying live CATALOGUED rows by audio_hash finds
    every still-unresolved exact-content duplicate regardless of what
    duplicates.status claims, catching both this historical backlog and
    any future recurrence in one mechanism, rather than trying to
    reconcile stale paths back to old decisions that can no longer be
    reliably replayed.
    """
    rows = conn.execute(
        """
        SELECT audio_hash, COUNT(*) as n
          FROM archive
         WHERE status = 'CATALOGUED' AND audio_hash IS NOT NULL AND audio_hash != ''
         GROUP BY audio_hash
        HAVING COUNT(*) > 1
        """
    ).fetchall()

    clusters: list[list[dict]] = []
    for row in rows:
        members = conn.execute(
            """
            SELECT id, file_path, artist, album, title, ext, codec, bitrate, size_bytes,
                   finalized_at, lufs, audio_hash, sample_rate, duration, kept_by_person_at,
                   lufs_baked_at, mb_live
              FROM archive
             WHERE audio_hash = ? AND status = 'CATALOGUED'
            """,
            (row["audio_hash"],),
        ).fetchall()
        member_dicts = [dict(m) for m in members]
        _share_baked_mark(member_dicts)
        _rank(member_dicts)
        clusters.append(member_dicts)
    return clusters


def _mark(ctx: RunContext, group_ids: Sequence[str], file_path: str, status: str) -> None:
    """Record a verdict on a path in EVERY group of its component.

    Groups sharing a file are resolved as one, but only the first group's
    rows were marked; the rest stayed 'pending' (145 after the Act 2 of
    2026-09-26) and came back on a later Act 2 as "the file at that path is
    now a different recording" once Act 3 had renamed their files.
    """
    marks = ",".join("?" for _ in group_ids)
    ctx.conn.execute(
        f"UPDATE duplicates SET status = ? WHERE group_id IN ({marks}) AND file_path = ?",
        (status, *group_ids, file_path),
    )


def _event_note(note) -> dict:
    """The JSON object in an event note, or {} when it is not JSON."""
    try:
        data = json.loads(note or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _archive_copy(conn, dup: dict) -> dict | None:
    """The catalogue row for one duplicate row: archive id, audio hash, then path.

    Files move and get renamed, so the stored path alone is not the key. Same
    order as the MUSAEUS GUI's own copy lookup.
    """
    cols = "id, file_path, status, audio_hash, codec, bitrate"
    if dup.get("archive_id") is not None:
        row = conn.execute(
            f"SELECT {cols} FROM archive WHERE id = ?", (dup["archive_id"],)
        ).fetchone()
        if row is not None:
            return dict(row)
    if dup.get("audio_hash"):
        row = conn.execute(
            f"SELECT {cols} FROM archive WHERE audio_hash = ? ORDER BY id LIMIT 1",
            (dup["audio_hash"],),
        ).fetchone()
        if row is not None:
            return dict(row)
    row = conn.execute(
        f"SELECT {cols} FROM archive WHERE file_path = ?", (dup["file_path"],)
    ).fetchone()
    return dict(row) if row is not None else None


def _gui_decision_candidates(conn) -> list[tuple[str, dict, list[dict]]]:
    """Rejected copies from a MUSAEUS GUI keep decision that are still on disk.

    A GUI keep closes its group as keep/archive, so the pending-group source
    does not see it. The decision event records the kept copy and the rejected
    copies. Each rejected copy is checked again here: its group row still says
    archive, its catalogue row is still CATALOGUED and holds the recording the
    group named, and its file is on disk and not already in the trash. A copy
    already moved has an archive row at DUPE_REVIEW and is skipped, as is an
    undone decision.
    """
    try:
        undone = {
            _event_note(note).get("undoes")
            for (note,) in conn.execute(
                "SELECT note FROM events WHERE event_type = ?", (GUI_UNDO_EVENT,)
            )
        }
        events = conn.execute(
            "SELECT run_id, note FROM events WHERE event_type = ? AND stage = ? ORDER BY id",
            (GUI_KEEP_EVENT, GUI_EVENT_STAGE),
        ).fetchall()
    except sqlite3.OperationalError:
        # A stub catalogue with no events table (preview arity tests).
        return []
    dup_cols = "id, group_id, file_path, duplicate_type, status, audio_hash, archive_id"
    out: list[tuple[str, dict, list[dict]]] = []
    for decision_id, note in events:
        if decision_id in undone:
            continue
        data = _event_note(note)
        group_id = data.get("group_id")
        rows = data.get("rows")
        if not group_id or not isinstance(rows, list) or not rows:
            continue
        kept_rows = [r for r in rows if isinstance(r, dict) and r.get("new_status") == "keep"]
        rejected_rows = [
            r for r in rows if isinstance(r, dict) and r.get("new_status") == "archive"
        ]
        if not kept_rows or not rejected_rows:
            continue
        keeper = None
        for r in kept_rows:
            dup = conn.execute(
                f"SELECT {dup_cols} FROM duplicates WHERE id = ?", (r.get("id"),)
            ).fetchone()
            if dup is None or dup["status"] != "keep":
                continue
            copy = _archive_copy(conn, dict(dup))
            if (
                copy is None
                or copy["status"] != "CATALOGUED"
                or not dup["audio_hash"]
                or copy["audio_hash"] != dup["audio_hash"]
                or not Path(copy["file_path"]).is_file()
            ):
                continue
            keeper = copy
            break
        if keeper is None:
            continue
        losers: list[dict] = []
        for r in rejected_rows:
            dup = conn.execute(
                f"SELECT {dup_cols} FROM duplicates WHERE id = ?", (r.get("id"),)
            ).fetchone()
            if dup is None or dup["status"] != "archive":
                continue
            copy = _archive_copy(conn, dict(dup))
            if (
                copy is None
                or copy["status"] != "CATALOGUED"
                or not dup["audio_hash"]
                or copy["audio_hash"] != dup["audio_hash"]
            ):
                continue
            source = Path(copy["file_path"])
            if not source.is_file() or trash.is_trashed(source):
                continue
            losers.append(
                {
                    "file_path": copy["file_path"],
                    "duplicate_type": dup["duplicate_type"],
                    "recorded_hash": dup["audio_hash"],
                    "current_hash": copy["audio_hash"],
                    "codec": copy.get("codec"),
                    "bitrate": copy.get("bitrate"),
                }
            )
        if losers:
            out.append((group_id, keeper, losers))
    return out


def _mismatch(m: dict) -> bool:
    """True if a group member cannot be trusted to be the recording the group was about.

    Bug 1. A member is recorded by PATH, and by now that path may hold a
    different recording -- renamed files free paths and other files take
    them. The recording the group was about is duplicates.audio_hash,
    captured when the group was found; the file there now is
    archive.audio_hash at that path. Unless every member still matches,
    nothing in the group moves: a wrong keeper is as bad as a wrong loser.
    Unverifiable -- no identity recorded (rows from before 2026-09-24), or a
    catalogue row there with no audio_hash -- counts as not matching, because
    that is precisely the population the bug came from.

    A path with NO catalogue row is different: the file was moved away by
    another stage, nothing can be moved wrongly from there, and _move_losers
    already skips such a member (see its relocation handling).
    """
    if not m.get("recorded_hash"):
        return True
    if m.get("current_row") is None:
        return False
    return bool(m.get("current_hash") != m.get("recorded_hash"))


def _file_holds_its_row(m: dict) -> bool:
    """True when the file at this member's path holds the audio its row records.

    A row's `audio_hash` is a record, not a reading. Canonicalize and Finalize
    update `file_path` and leave it alone, so a NameError-free rename can leave
    it over a different recording -- and a live EXACT cluster built from those
    records then staged the arrival, the last copy, into the hold that deletes
    it (audit 2026-12-01, H3). The bytes are asked here, at the collision site:
    one decode per candidate, not one per catalogue row.

    A file that cannot be decoded is not proof either (Grey, 2026-12-04).
    """
    # Live clusters select `audio_hash`; duplicates-table members select the
    # catalogue row's copy of it as `current_hash`.
    stored = m.get("audio_hash") or m.get("current_hash")
    path = Path(m["file_path"])
    if not stored or not path.is_file():
        return False
    try:
        return bool(audio_hash(path, strict=True) == stored)
    except Exception:  # noqa: BLE001 -- undecodable proves nothing
        return False


def _component_members(conn, groups: Sequence[str]) -> list[dict]:
    """Every copy in a set of groups that share files, once each, ranked by
    the keep rule. What the resolver decides on, and what `musaeus dedupe`
    shows: one list, one order (review of #135-#139, finding 11)."""
    members: list[dict] = []
    seen: set[str] = set()
    for gid in groups:
        for m in _get_group_members(conn, gid):
            if m["file_path"] not in seen:
                seen.add(m["file_path"])
                members.append(m)
    _share_baked_mark(members)
    _rank(members)
    return members


def _is_there(member: dict) -> bool:
    """A copy that is there: a catalogue row, and its file on disk."""
    return member.get("current_row") is not None and Path(member["file_path"]).is_file()


def _lost_to_another(conn, arrival: dict, aside: list[dict]) -> dict | None:
    """The copy a set-aside twin of this arrival lost to, when it is still catalogued.

    Grey, 2026-10-24: an arrival with the same audio as a copy waiting in review
    goes to review too -- the decision that put it there stands. Only an arrival
    (not finalized), and only when that copy lost to ANOTHER copy: in the batch
    that set it aside, the arrival may be the keeper, waiting in INBOX for Act 3.
    """
    h = arrival.get("current_hash")
    # A copy the person kept in `musaeus dedupe` is theirs (Codex review of #234, round 14).
    if not h or arrival.get("finalized_at") or arrival.get("kept_by_person_at"):
        return None
    twins = [
        m["file_path"]
        for m in aside
        if m.get("current_status") == "DUPE_REVIEW"
        and m.get("current_hash") == h
        and Path(m["file_path"]).is_file()  # on disk (Codex review of #234, round 13)
    ]
    if not twins:
        return None
    qs = ",".join("?" * len(twins))
    # An exact copy already filed in the library: those copies are ranked by the
    # keep rule, which may keep this arrival (Codex review of #234, round 10).
    # Another plain ARRIVAL does not count: both go (round 6).
    # On disk: a filed row whose file is gone holds no copy (round 12, reproduced).
    filed = conn.execute(
        "SELECT file_path FROM archive WHERE audio_hash = ? AND status = 'CATALOGUED' "
        "AND COALESCE(finalized_at, '') <> '' AND file_path <> ?",
        (h, arrival["file_path"]),
    ).fetchall()
    if any(Path(r[0]).exists() for r in filed):
        return None
    # The decision about THAT copy -- recorded at its path, or at the path it was
    # moved to review from -- not any decision about this audio (Codex review of
    # #234, round 2). Its keeper by recording, not by recorded path: Finalize
    # files it after the decision, and a reused path holds another song (round 1).
    rows = conn.execute(
        # Dated by its own move -- from the decision's path into the twin's review
        # path -- or, with none recorded, by the decision (Codex review of #236,
        # round 3): grouped on Oct 2, moved on Oct 21.
        "SELECT a.*, COALESCE((SELECT MAX(e.ts) FROM events e WHERE e.event_type = "
        f"'DUPE_MOVED_FOR_REVIEW' AND e.old_value = d.file_path AND e.new_value IN ({qs})), "
        "d.staged_at) AS decided_at FROM duplicates d "
        "JOIN duplicates k ON k.group_id = d.group_id AND k.status = 'keep' "
        "JOIN archive a ON a.audio_hash = k.audio_hash AND a.status = 'CATALOGUED' "
        f"WHERE d.status = 'archive' AND d.audio_hash = ? AND (d.file_path IN ({qs}) OR d.file_path IN ("
        "SELECT old_value FROM events WHERE event_type = 'DUPE_MOVED_FOR_REVIEW' "
        f"AND new_value IN ({qs}))) "
        # A keeper of the same audio makes the arrival a plain exact copy of a
        # live one: the keep rule ranks those, and this rule must not pick the
        # keeper itself out (Codex review of #234, round 7).
        "AND k.audio_hash <> '' AND k.audio_hash <> ? AND a.file_path <> ? "
        "ORDER BY decided_at DESC",
        (*twins, h, *twins, *twins, h, arrival["file_path"]),
    ).fetchall()
    # A keeper whose file is on disk, past any row whose file is gone (round 14).
    won = next((dict(r) for r in rows if Path(r["file_path"]).is_file()), None)
    if won is None:
        return None
    # A copy of this audio kept by a decision -- this one, or another whose path
    # has changed since -- is the keep rule's to rank, not this rule's to move
    # (Codex review of #234, rounds 7, 15, 16). By audio: a path changes. Only a
    # keep made at or after the decision that rejected the twin: an Oct 2 keep of
    # this very copy, rejected by Grey's Oct 21 sheet, kept 7 rejected songs in
    # the library again (batch 2 rerun #3, 2026-10-25). Dated by that decision,
    # not by a move into its review path, which another recording may reuse
    # (Codex review of #236).
    if conn.execute(
        "SELECT 1 FROM duplicates WHERE audio_hash = ? AND status = 'keep' "
        "AND (? IS NULL OR COALESCE(staged_at, '') >= ?)",
        (h, won["decided_at"], won["decided_at"]),
    ).fetchone():
        return None
    return won


def _held_by_person(
    conn, members: list[dict], keeper: dict | None, pool: list[dict]
) -> dict | None:
    """The keeper instead of *keeper* when it is a copy of a version a person rejected.

    Grey, 2026-10-25 (Blondie "The Tide Is High"): on the Oct 21 sheet Grey kept
    the "Remastered 2001" and sent the "Edit" to review. Another file of the Edit
    arrived, the keep rule ranks original before remaster, and it replaced the
    copy Grey kept. A later copy of the version the person REJECTED never wins
    over their choice; a better copy of another version still may (2026-10-10):
    copies of rejected versions are set aside and the next of *pool* (ranked,
    the copies that may be kept) is the keeper (Codex review of #239, round 9).
    """
    norm = lambda s: " ".join((s or "").casefold().split())  # noqa: E731
    if keeper is None or keeper.get("kept_by_person_at") or not norm(keeper.get("title")):
        return None
    rejected: dict[str, dict] = {}  # rejected version -> the copy kept over it
    # The same take with its label gone: "Nowhere To Run" at the length of the
    # "(Original Mix)" Grey rejected replaced the kept single (batch 10, 2026-10-30).
    takes: list[tuple[str, float, float, dict]] = []  # base title, rejected s, kept s
    base = lambda s: norm(base_title(s or ""))  # noqa: E731
    for m in members:
        if not m.get("kept_by_person_at") or not m.get("current_hash") or not _is_there(m):
            continue
        # The person's decisions where m was kept -- found by m's recording, not
        # its path, which filing changes (Codex review of #239). Only a person's
        # decision (a sheet's or the console's) stores titles, as they were then:
        # never read from a review row that may be gone or another copy's
        # (rounds 1-5). Not kept is rejected: moved ('archive'), or a move that
        # failed (left 'pending' by the console, 'stale' by a sheet; round 7).
        rows = conn.execute(
            "SELECT k.title, d.title, d.audio_hash FROM duplicates k "
            "JOIN duplicates d ON d.group_id = k.group_id AND d.status <> 'keep' "
            "WHERE k.status = 'keep' AND k.title IS NOT NULL AND d.title IS NOT NULL "
            "AND k.audio_hash = ?",
            (m["current_hash"],),
        ).fetchall()
        # A choice between VERSIONS: the rejected title differed from the kept one
        # when chosen ("Edit" vs "Remastered 2001"), both as stored with the
        # decision -- a title tidied since changes neither (round 6). Same titles
        # were a choice between copies, and a better copy may still replace the
        # kept one (2026-10-10).
        for k, d, dh in rows:
            if norm(d) != norm(k):
                rejected.setdefault(norm(d), m)
                was = (
                    dh
                    and conn.execute(
                        "SELECT duration FROM archive WHERE audio_hash = ? AND duration IS NOT NULL",
                        (dh,),
                    ).fetchone()
                )
                if was and m.get("duration"):
                    takes.append((base(d), float(was[0]), float(m["duration"]), m))

    def held_over(c: dict) -> dict | None:
        """The kept copy *c* is a rejected version of, or None."""
        if c.get("kept_by_person_at"):
            return None
        if norm(c.get("title")) in rejected:
            return rejected[norm(c.get("title"))]
        d = float(c.get("duration") or 0)
        for title, rejected_s, kept_s, kept in takes:
            if base(c.get("title")) == title and abs(d - rejected_s) <= 0.5 < abs(d - kept_s):
                return kept
        return None

    def of_rejected(c: dict) -> bool:
        return held_over(c) is not None

    if not of_rejected(keeper):
        return None
    # Ranked again: the length step compares the copies in the running, so the
    # old order without the rejected copy is not the keep rule's (round 10).
    eligible = [c for c in pool if not of_rejected(c)]
    _rank(eligible)
    return eligible[0] if eligible else held_over(keeper)


def _pick_keeper_and_losers(members: list[dict]) -> tuple[dict | None, list[dict]]:
    """
    Members are already ranked by Grey's keep rule (_rank, keep_rule.py),
    so the first row is the keeper. CROSS_BATCH groups only ever have one member in THIS
    batch's duplicates table (the incoming file -- the prior-batch copy
    isn't a row here at all), so that lone member is always the "loser"
    relative to the untouched, already-safe library copy.
    """
    if not members:
        return None, []
    keep = members[0]
    losers = members[1:] if len(members) > 1 else members
    if len(members) == 1:
        return None, members  # CROSS_BATCH: nothing to keep, incoming file moves
    return keep, losers


_MANIFEST_FIELDS = [
    "source",
    "destination",
    "group_id",
    "duplicate_type",
    "moved_codec",
    "moved_bitrate",
    "kept_path",
    "kept_codec",
    "kept_bitrate",
]


class _MoveLog:
    """The run's manifest and restore script, written as each move happens.

    Both were written once, at the end: a killed run left files moved with no
    record of where they came from (review of #86, finding 10). A move's
    restore line is on disk before the file moves, and only acts if the file
    is where the move put it, so the script is right after a kill at any point.
    The files appear with the first move; a run that moves nothing writes none.
    """

    def __init__(self, review_dir: Path, db_path: Path) -> None:
        self.review_dir = review_dir
        # The catalogue path travels into every generated restore call, so a
        # restored master gets its row back too (audit M11).
        self.db_path = db_path
        # Microseconds: each carry-out in `musaeus dedupe` writes its own log, and
        # two in one second overwrote each other's restore script (review of
        # #140-#142, finding 6).
        self.stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        self.manifest_path: Path | None = None
        self.restore_path: Path | None = None
        self.python_restore_path: Path | None = None

    def _open(self) -> None:
        if self.restore_path is not None:
            return
        self.review_dir.mkdir(parents=True, exist_ok=True)
        self.manifest_path = self.review_dir / f"moved_manifest_{self.stamp}.csv"
        with open(self.manifest_path, "w", newline="", encoding="utf-8") as fh:
            csv.DictWriter(fh, fieldnames=_MANIFEST_FIELDS).writeheader()
        self.restore_path = self.review_dir / f"restore_{self.stamp}.sh"
        self.restore_path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n\n", encoding="utf-8")
        self.restore_path.chmod(self.restore_path.stat().st_mode | stat.S_IEXEC)
        self.python_restore_path = self.review_dir / f"restore_{self.stamp}.py"
        self.python_restore_path.write_text(PYTHON_RESTORE_HEADER, encoding="utf-8")

    @staticmethod
    def _append(path: Path, text: str) -> None:
        with open(path, "a", encoding="utf-8", newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())

    def before_move(self, source: str, destination: str) -> None:
        self._open()
        assert self.restore_path is not None and self.python_restore_path is not None
        # shlex.quote: a path is data, never shell (review of #86, finding 4).
        src, dst = shlex.quote(source), shlex.quote(destination)
        # The trash spec makes Restore remove its .trashinfo. A leftover keeps
        # naming a file that is back, and pushes the next same-named move to
        # "<name>.1"; remove it only after mv really moved the file. The info
        # directory is next to files in every trash root: the home trash, or
        # the per-device trash a vault file went to.
        info = '"$(dirname "$(dirname ' + dst + ')")/info/$(basename ' + dst + ').trashinfo"'
        self._append(
            self.restore_path,
            f"if [ -e {dst} ]; then mkdir -p {shlex.quote(os.path.dirname(source))}; "
            f"mv -n {dst} {src}; [ -e {dst} ] || rm -f {info}; fi\n",
        )
        self._append(
            self.python_restore_path,
            python_restore_call(source, destination, str(self.db_path)),
        )

    def after_move(self, row: dict) -> None:
        self._open()
        assert self.manifest_path is not None
        with open(self.manifest_path, "a", newline="", encoding="utf-8") as fh:
            csv.DictWriter(fh, fieldnames=_MANIFEST_FIELDS, extrasaction="ignore").writerow(row)
            fh.flush()
            os.fsync(fh.fileno())


class DupeResolverStage(BaseStage):
    """
    DupeResolver — physically move duplicate-group losers to the system
    trash (Grey, 2026-12-08: QUARANTINE/DUPES_MOVED is gone). It does not
    delete: the trash offers Restore, and emptying it is the person's act,
    not a stage's. The restore script and manifest are written to
    RUNS/dupe-moves/<date>/ before each move.
    """

    def verify_effect(self, ctx: RunContext, result: StageResult) -> list[str]:
        """A file this stage claims to have moved must be AT the new path.

        Moves are the costliest thing to get silently wrong: a stage that
        reports "moved 6,480 files" while the DB and disk disagree leaves
        rows pointing at nothing, and that is precisely how a file ended up
        treated as its own duplicate (scope doc section 4.17). Sampling a
        few is enough to catch a wholesale failure.
        """
        # This run's own moves, not whichever rows happen to be in review: a
        # check that sampled nothing used to answer "nothing wrong" (R4).
        moves = ctx.conn.execute(
            "SELECT new_value FROM events WHERE run_id = ? AND event_type = 'DUPE_MOVED_FOR_REVIEW' "
            "ORDER BY id DESC LIMIT 5",
            (ctx.run_id,),
        ).fetchall()
        # Every real move writes this event, and a change here IS a move.
        if result.files_changed and not moves and not result.dry_run:
            return [f"reported {result.files_changed} move(s) but recorded none in this run"]
        missing = [r["new_value"] for r in moves if not Path(r["new_value"]).exists()]
        if not missing:
            return []
        return [
            f"reported {result.files_changed} change(s) but {len(missing)} of "
            f"{len(moves)} files this run moved for review are not on disk"
        ]

    @classmethod
    def plan_candidates(cls, conn, cfg) -> tuple[int, str]:
        """Rows this stage would act on. Read-only; see planner.py."""
        pending = {
            r[0]
            for r in conn.execute(f"SELECT DISTINCT group_id FROM duplicates WHERE {ACTED_ON_SQL}")
        }
        gui = {gid for gid, _keeper, _losers in _gui_decision_candidates(conn)}
        return len(pending | gui), "duplicate groups awaiting resolution"

    @classmethod
    def plan_actions(cls, conn, cfg) -> tuple[list[dict[str, str]], str]:
        """Name today's review moves using the resolver's keeper decisions.

        This deliberately uses only the read-only connection and filesystem
        probes. New duplicate groups found earlier in a future run are unknown.
        """
        actions: list[dict[str, str]] = []
        moved: set[str] = set()
        reserved: set[Path] = set()
        # A catalogue row at the destination stops the real move (unique
        # file_path): shown as blocked (Codex review of #230, round 3).
        owned = {r[0] for r in conn.execute("SELECT file_path FROM archive")}

        def add(loser: dict, keeper: dict | None, group_id: str) -> None:
            source = Path(loser["file_path"])
            if str(source) in moved or not source.exists() or trash.is_trashed(source):
                return
            target = trash.plan(source, reserved=reserved).files_path
            reserved.add(target)
            moved.add(str(source))
            actions.append(
                {
                    "action": "blocked" if str(target) in owned else "move to trash",
                    "source": str(source),
                    "destination": str(target),
                    "reason": f"duplicate {loser.get('duplicate_type') or 'unknown'}; "
                    f"keep {keeper['file_path'] if keeper else 'prior library copy'}; "
                    f"group {group_id}",
                }
            )

        sound = [
            gid
            for gid in _get_pending_groups(conn)
            if not any(_mismatch(m) for m in _get_group_members(conn, gid))
        ]
        for component in _connected_groups(conn, sound):
            everyone = _component_members(conn, component)
            # The resolver refuses a whole component when any EXACT member's
            # file is not the recording its row names. The preview must not
            # show moves the run will refuse (CodeRabbit, #358).
            if any(
                m.get("duplicate_type") == "EXACT" and _is_there(m) and not _file_holds_its_row(m)
                for m in everyone
            ):
                continue
            members = [m for m in everyone if m.get("current_status") not in SET_ASIDE_STATUSES]
            # The resolver's own exception: an arrival whose twin in review lost
            # to another copy goes too (Codex review of #234, rounds 5-6).
            aside = [m for m in everyone if m not in members]
            for m in list(members) if aside else []:
                won = _lost_to_another(conn, m, aside)
                if won is not None and Path(won["file_path"]).exists():
                    add(m, won, component[0])
                    members.remove(m)
            if sum(_is_there(m) for m in members) < 2 and len(everyone) > 1:
                continue
            if not members:
                continue
            if sum(not _is_there(m) for m in members) and sum(_is_there(m) for m in members) >= 2:
                members = [m for m in members if _is_there(m)]  # as the resolver does
            _share_baked_mark(members)
            _rank(members)
            keeper, losers = _pick_keeper_and_losers(members)
            qs = ",".join("?" * len(component))
            cross = {
                r[0]
                for r in conn.execute(
                    f"SELECT file_path FROM duplicates WHERE duplicate_type = 'CROSS_BATCH' "
                    f"AND group_id IN ({qs})",
                    list(component),
                )
            }
            # A lone copy moves only as an incoming CROSS_BATCH duplicate, whose
            # twin is the library master. A lone member of any other group has
            # lost its partner's row: there is nothing to keep it against, so it
            # never moves (2026-10-25, Prince "Sign O' The Times": the song's
            # last library copy went to review with no keeper).
            if keeper is None and losers and not cross:
                continue
            pool = members
            if cross and len(members) > 1:
                rest = [m for m in members if m["file_path"] not in cross]
                if rest:
                    keeper = rest[0]
                    losers = [m for m in members if m is not keeper]
                    pool = rest
            held = _held_by_person(conn, members, keeper, pool)  # last, as the resolver does
            if held is not None:
                keeper, losers = held, [m for m in members if m is not held]
            live = [m for m in members if m.get("current_row") is not None]
            if live and all(m.get("kept_by_person_at") for m in live):
                continue
            if keeper is not None and not Path(keeper["file_path"]).exists():
                continue
            for loser in losers:
                add(loser, keeper, component[0])

        # GUI keep decisions close their group as keep/archive, so the pending
        # query above never sees them. Planned before the live exact clusters
        # so the person's choice wins over a re-ranking of identical copies.
        for group_id, keeper, losers in _gui_decision_candidates(conn):
            for loser in losers:
                add(loser, keeper, group_id)

        for index, members in enumerate(_get_live_exact_clusters(conn)):
            members = [m for m in members if m["file_path"] not in moved]
            if len(members) < 2 or all(m.get("kept_by_person_at") for m in members):
                continue
            # Source 2 refuses a cluster whose files are not the audio their
            # rows name; the preview must not show those moves either.
            if any(not _file_holds_its_row(m) for m in members):
                continue
            for loser in members[1:]:
                loser["duplicate_type"] = "EXACT"
                if Path(members[0]["file_path"]).exists():
                    add(loser, members[0], f"exacthash_{index:06d}")
        return (
            actions,
            "current duplicate copies to move to the trash; later detections are unknown",
        )

    NAME = "dupe-resolver"

    def validate(self, ctx: RunContext) -> None:
        count = len(_get_pending_groups(ctx.conn))
        logger.info("[dupe-resolver] %d pending duplicate group(s)", count)

    @staticmethod
    def _roots(ctx: RunContext) -> list[Path]:
        """Where a loser can be moved FROM, for the emptied-folder cleanup."""
        archive = getattr(getattr(ctx, "config", None), "alac_archive", None)
        tiers = [ctx.alac_library] + ([Path(archive)] if archive is not None else [])
        return [*tiers, ctx.inbox, ctx.staging]

    def _write_manifest_and_restore_script(
        self, ctx: RunContext, batch_date: str, moves: list[dict]
    ) -> tuple[Path, Path]:
        """
        moves: list of dicts (source, destination, group_id,
        duplicate_type, moved_codec, moved_bitrate, kept_path,
        kept_codec, kept_bitrate). The codec/bitrate columns exist so a
        human reviewing the CSV can see, per row, the actual signal that
        drove each decision at a glance -- Grey's explicit ask
        (2026-08-12): without them, reviewing any single group meant
        manually joining archive.codec/bitrate by hand, which isn't
        workable across thousands of rows.
        Returns (manifest_path, restore_script_path).
        """
        log = _MoveLog(ctx.config.runs_root / "dupe-moves" / batch_date, ctx.config.db_path)
        for m in moves:
            log.before_move(m["source"], m["destination"])
            log.after_move(m)
        assert log.manifest_path is not None and log.restore_path is not None
        return log.manifest_path, log.restore_path

    #: The run's move log; None in a dry run.
    _log: _MoveLog | None = None

    def carry_out(
        self, ctx: RunContext, groups: Sequence[str], kept: Sequence[str], archived: Sequence[str]
    ) -> StageResult:
        """A person's choice in `musaeus dedupe`, carried out at once.

        Grey, 2026-10-09: a choice is no longer saved for the next Act 2, by
        which time its files may have been refiled -- four reviews running
        found saved choices misapplied. The caller holds the masters lock.
        All is checked again here against the catalogue as it is now: the set
        is still exactly the copies chosen, each still the recording it was,
        and a kept copy is on disk. Then the archived copies move to review by
        the resolver's own move (restore script, a commit per move), each kept
        copy is marked on its catalogue row (kept_by_person_at: the resolver
        never moves it, wherever it is refiled), and the set's rows close.
        """
        result = StageResult(stage_name=self.NAME, success=True)
        members = _component_members(ctx.conn, groups)
        by_path = {
            m["file_path"]: m
            for m in members
            if m.get("current_row") is not None
            and m.get("current_status") not in SET_ASIDE_STATUSES
        }
        chosen = set(kept) | set(archived)
        why = None
        if not kept:
            why = "no copy is kept"
        elif set(kept) & set(archived):
            why = "a copy is both kept and archived"
        elif chosen != set(by_path):
            why = "the copies changed since they were shown"
        elif any(_mismatch(by_path[p]) for p in chosen):
            why = "a file is no longer the recording it was"
        elif not any(Path(p).exists() for p in kept):
            why = "no kept copy is on disk"
        if why:
            result.success = False
            result.errors.append(f"nothing moved: {why}")
            return result
        keeper = next(by_path[p] for p in kept if Path(p).exists())
        batch_date = _batch_date(ctx)
        moved: list[dict] = []
        self._log = _MoveLog(ctx.config.runs_root / "dupe-moves" / batch_date, ctx.config.db_path)
        self._move_losers(
            ctx,
            result,
            batch_date,
            moved,
            groups[0],
            keeper,
            [by_path[p] for p in archived],
            dry_run=False,
            update_duplicates_table=True,
            already_moved={},
            group_ids=list(groups),
        )
        if archived and not result.files_changed:
            # Nothing moved: no keep is recorded either, so the person's
            # "choose again" starts from where it was (review of #149).
            result.success = False
            ctx.conn.commit()
            return result
        now = datetime.now(tz=timezone.utc).isoformat(timespec="seconds")
        for p in kept:
            ctx.conn.execute(
                "UPDATE archive SET kept_by_person_at = ? WHERE id = ?",
                (now, by_path[p]["current_row"]),
            )
            _mark(ctx, groups, p, "keep")
        # Each copy's title, stored with the person's decision: a later copy of
        # the version they rejected never replaces their choice, even once review
        # is cleared (Grey, 2026-10-25; Codex review of #239, round 5) -- a copy
        # whose move failed included: it is still rejected (round 7). And when it
        # was decided: staged_at is when the set was found (review of #279).
        ctx.conn.executemany(
            "UPDATE duplicates SET title = ?, decided_at = datetime('now') "
            f"WHERE group_id IN ({','.join('?' * len(groups))}) "
            "AND file_path = ?",
            [(by_path[p].get("title"), *groups, p) for p in chosen],
        )
        # Rows still open that nobody chose: copies set aside or gone since the
        # set was found. A copy whose move failed stays pending for Act 2.
        qs = ",".join("?" * len(groups))
        cs = ",".join("?" * len(chosen))
        ctx.conn.execute(
            f"UPDATE duplicates SET status = 'stale' WHERE group_id IN ({qs}) "
            f"AND status = 'pending' AND file_path NOT IN ({cs})",
            [*groups, *chosen],
        )
        ctx.conn.commit()
        # The moves checked on disk, as an Act 2's are (review of #140-#142,
        # finding 11).
        result.errors.extend(self.verify_effect(ctx, result))
        result.success = not result.errors
        if moved and self._log is not None:
            result.notes.append(f"moved {len(moved)} file(s) to review")
            result.notes.append(f"restore script: {self._log.restore_path}")
        ctx.record_stage(result)
        return result

    def _move_losers(
        self,
        ctx: RunContext,
        result: StageResult,
        batch_date: str,
        moved: list[dict],
        group_id: str,
        keeper: dict | None,
        losers: list[dict],
        dry_run: bool,
        update_duplicates_table: bool,
        already_moved: dict[str, str],
        group_ids: Sequence[str] = (),
    ) -> None:
        """
        Shared per-loser move+update+log+manifest-append logic, used by
        both resolution sources in _resolve() (duplicates-table-driven
        groups, and audio_hash-derived live EXACT clusters). Mutates
        result and moved in place.

        already_moved: source-path -> group_id that already resolved it,
        accumulated across every group processed so far THIS stage run.
        Members list is a snapshot taken once per group from _get_group_members/
        _get_live_exact_clusters -- it does not see moves made by other
        groups processed earlier in the same _resolve() call. A single
        physical file frequently gets staged into more than one group
        (e.g. flagged by both the EXACT/NEAR detector and CROSS_BATCH
        detector), so without this check, the second group to reach that
        file finds it already gone from its original path and misreports
        a legitimate prior move as "file missing on disk" -- confirmed
        as the dominant cause of a 51,310-error DupeResolver failure
        (2026-08-14 run): ~19,000 of those were exactly this, not real
        errors.
        """
        keeper_desc = keeper["file_path"] if keeper else "(no keeper on record)"
        gids = tuple(group_ids) or (group_id,)
        if losers and keeper is not None and not Path(keeper["file_path"]).exists():
            # Moving the losers would leave the library with no copy: the one
            # to keep is not on disk. Nobody checked, so a keeper whose file
            # had gone meant every real copy was moved out (review of #86,
            # finding 6). The group stays pending for a person to look at.
            # (No keeper at all is the lone CROSS_BATCH member, whose twin is
            # the master CrossDupe found in the library.)
            result.files_skipped += len(losers)
            result.notes.append(
                f"group {group_id}: the copy to keep ({keeper_desc}) is not on disk -- "
                f"nothing moved"
            )
            return
        for item_index, loser in enumerate(losers):
            result.files_processed += 1
            source = Path(loser["file_path"])
            source_key = str(source)
            dtype = loser.get("duplicate_type") or ""

            prior_group = already_moved.get(source_key)
            if prior_group is not None:
                result.files_skipped += 1
                result.notes.append(
                    f"[{dtype}] skipped {source.name}: already resolved under group {prior_group}"
                )
                continue

            if not source.exists():
                # Before treating this as a real error: the same physical
                # file may already have been resolved by a *different*
                # group in an earlier run (a title re-flagged as a
                # duplicate a second time after already being quarantined
                # once -- e.g. re-downloaded and re-detected). The
                # `already_moved` dict above only covers moves made earlier
                # in *this* _resolve() call; it can't see a prior run's
                # moves. The events log is the one place that history is
                # actually recorded (old_value=source at the time of the
                # original move), so check it before giving up. Confirmed
                # 2026-08-18: 422 duplicates-table rows stuck 'pending'
                # forever this way, all 370 distinct paths already moved
                # per a matching DUPE_MOVED_FOR_REVIEW event -- not lost
                # files, just a group that never got told its file was
                # already handled elsewhere.
                already_handled = ctx.conn.execute(
                    "SELECT 1 FROM events WHERE event_type = 'DUPE_MOVED_FOR_REVIEW' "
                    "AND old_value = ? LIMIT 1",
                    (source_key,),
                ).fetchone()
                if already_handled:
                    result.files_skipped += 1
                    result.notes.append(
                        f"[{dtype}] skipped {source.name}: already resolved by a prior run "
                        f"(stale duplicates-table row)"
                    )
                    if update_duplicates_table and not dry_run:
                        _mark(ctx, gids, source_key, "archive")
                    continue

                # Before calling it lost, ask the archive row where the file
                # lives now. The events check above only recognises a move
                # this stage itself made; a file relocated by any other
                # stage -- ClassicalComposer refiling under a composer, a
                # manual DUPE_REVIEW_REVERSED restore -- is equally moved,
                # and equally not missing. Measured 2026-08-25: five such
                # rows failed the whole stage (rc=1) when every one of the
                # files was safely on disk under a new path.
                # By its recording, not by path: the path is exactly what
                # changed. The old query compared a path with itself and could
                # never match, and its result was never used (R5, 2026-09-23).
                moved_elsewhere = None
                recorded = loser.get("recorded_hash") or loser.get("current_hash")
                if recorded:
                    for r in ctx.conn.execute(
                        "SELECT file_path FROM archive WHERE audio_hash = ? AND file_path != ?",
                        (recorded, source_key),
                    ):
                        if Path(r["file_path"]).exists():
                            moved_elsewhere = r["file_path"]
                            break
                if moved_elsewhere is None:
                    ev = ctx.conn.execute(
                        "SELECT file_path FROM events WHERE old_value = ? "
                        "AND file_path IS NOT NULL ORDER BY id DESC LIMIT 1",
                        (source_key,),
                    ).fetchone()
                    if ev and Path(ev["file_path"]).exists():
                        moved_elsewhere = ev["file_path"]
                if moved_elsewhere:
                    result.files_skipped += 1
                    result.notes.append(
                        f"[{dtype}] skipped {source.name}: relocated by another stage"
                    )
                    if update_duplicates_table and not dry_run:
                        _mark(ctx, gids, source_key, "archive")
                    continue

                # No file, and no archive row either: this duplicates-table
                # entry names a path the library stopped tracking long ago
                # -- an old INBOX path from before ingest moved the file, or
                # one already handled by a DUPE_RESTORED/STALE_ROW_DROPPED.
                # It is stale history, not a lost file.
                #
                # Safe to key on the missing row: a genuinely lost file
                # KEEPS its archive row pointing at the gone path, and
                # doctor's "rows with a missing file" check is what catches
                # that. This branch only fires where the library itself has
                # no record of the path at all.
                still_tracked = ctx.conn.execute(
                    "SELECT 1 FROM archive WHERE file_path = ? LIMIT 1", (source_key,)
                ).fetchone()
                if not still_tracked:
                    result.files_skipped += 1
                    result.notes.append(
                        f"[{dtype}] skipped {source.name}: stale duplicates-table row, "
                        f"no archive row for this path"
                    )
                    if update_duplicates_table and not dry_run:
                        _mark(ctx, gids, source_key, "archive")
                    continue

                result.files_errored += 1
                result.errors.append(f"{source}: file missing on disk")
                continue

            # Already in the trash: moving it again would only rename it
            # inside the trash. Close the group so it is not retried.
            if trash.is_trashed(source):
                result.files_skipped += 1
                result.notes.append(f"[{dtype}] left {source.name}: already in the trash")
                if update_duplicates_table and not dry_run:
                    _mark(ctx, gids, source_key, "archive")
                continue

            # Inside the guard, not above it. The move below has isolated
            # per-item OSErrors since it was written, but _target_path was
            # one line outside that guard -- and it does filesystem work
            # (unique_path's exists() check), so it raises the same class of
            # error. On 2026-09-03 one 388-byte artist name raised OSError 36
            # here and aborted every remaining move in the run, leaving the
            # dedupe half-done. One bad path should cost one file, not the
            # stage. No rollback needed: nothing has been written yet.
            try:
                plan = trash.plan(source)
                target = plan.files_path
            except OSError as exc:
                result.files_errored += 1
                result.errors.append(f"{source}: cannot build a trash path: {exc}")
                logger.warning("[dupe-resolver] trash path failed %s: %s", source, exc)
                continue

            if dry_run:
                result.notes.append(
                    f"[{dtype}] would move {source.name} -> {target} (keeping {keeper_desc})"
                )
                result.files_changed += 1
                already_moved[source_key] = group_id
                continue

            # Row first, then the move (scope section 4.25). A move cannot
            # be rolled back and a database write can, so this ordering
            # leaves neither half applied when something fails.
            #
            # Scoped to THIS item with a SAVEPOINT. There is one commit, after
            # every group, so the previous conn.rollback() here was not scoped
            # to the item at all -- it discarded the whole uncommitted
            # transaction. A failure on file 41 reverted all 40 earlier archive
            # updates while their files stayed physically moved: rows left
            # CATALOGUED pointing at sources that no longer existed, and a
            # manifest claiming all 40 had moved. That is precisely the
            # divergence this ordering exists to prevent.
            #
            # The savepoint name is built from a loop counter and never from a
            # filename: savepoint names are identifiers, so they cannot be
            # bound parameters and have to be interpolated.
            savepoint = f"dupe_item_{item_index}"
            ctx.conn.execute(f"SAVEPOINT {savepoint}")
            ctx.conn.execute(
                "UPDATE archive SET status = 'DUPE_REVIEW', file_path = ? WHERE file_path = ?",
                (str(target), str(source)),
            )
            try:
                if self._log is not None:
                    self._log.before_move(str(source), str(target))  # on disk first
                plan.execute()
            except OSError as exc:
                # ROLLBACK TO does not release; without the RELEASE these
                # accumulate on the transaction stack for the whole run.
                # OSError covers shutil.Error, which subclasses it. A
                # sqlite3.Error here means something worse and is deliberately
                # not swallowed per-item.
                #
                # Only the row is left to undo: plan.execute() drops the
                # .trashinfo and takes back any copy it made, so the file is
                # where it was. Cleaning up from here would be wrong as well
                # as redundant -- `target` names a path another file may have
                # taken since plan(), and unlinking that is not this stage's.
                ctx.conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                ctx.conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                result.files_errored += 1
                result.errors.append(f"{source}: {exc}")
                logger.warning("[dupe-resolver] move failed %s: %s", source, exc)
                continue

            # The folder the file left may now be empty -- an album folder in
            # ALAC-Archival is a phantom album in a folder-browsed library
            # (2026-09-25: four of them from one Act 2). Up to, never including,
            # the root the file lived under.
            # The MOST SPECIFIC root, as organize decides it: a tier nested in
            # another (MUSAEUS_ALAC_ARCHIVE inside ALAC_Library) must stop the
            # climb, or the tier itself is removed (cloud review of #39).
            root = destination_root(source, self._roots(ctx))
            if root is not None:
                _remove_emptied_dirs(source.parent, root)

            if update_duplicates_table:
                _mark(ctx, gids, str(source), "archive")
            # The archive row's status must change too, and file_path
            # must follow the file to its new location -- otherwise a
            # later stage's WHERE status='CATALOGUED' query has no way
            # to know this row moved, and would try to act on a path
            # that no longer has a file (confirmed as a real failure
            # during a full-chain dry run: Canonicalize picked up a
            # DupeResolver-relocated row and errored on the missing
            # source). status='DUPE_REVIEW' is a new, distinct status
            # (not CATALOGUED, not GHOST -- this is an intentional,
            # tracked relocation, not a disappearance).
            ctx.log_event(
                "DUPE_MOVED_FOR_REVIEW",
                file_path=str(target),
                old_value=str(source),
                new_value=str(target),
                stage=self.NAME,
                note=f"group={group_id} type={dtype} kept={keeper_desc}",
            )
            moved.append(
                {
                    "source": str(source),
                    "destination": str(target),
                    "group_id": group_id,
                    "duplicate_type": dtype,
                    "moved_codec": loser.get("codec") or "",
                    "moved_bitrate": loser.get("bitrate") or "",
                    "kept_path": keeper["file_path"] if keeper else "",
                    "kept_codec": (keeper.get("codec") or "") if keeper else "",
                    "kept_bitrate": (keeper.get("bitrate") or "") if keeper else "",
                }
            )
            # The item is complete -- row, file, duplicates table and event.
            # Releasing here rather than straight after the move keeps the
            # bookkeeping inside the same unwind unit as the move itself.
            ctx.conn.execute(f"RELEASE SAVEPOINT {savepoint}")
            # Committed as each move completes: a single commit at the end let
            # a killed run keep its files moved and roll their rows back
            # (review of #86, finding 10).
            ctx.conn.commit()
            if self._log is not None:
                self._log.after_move(moved[-1])
            result.files_changed += 1
            already_moved[source_key] = group_id
            logger.info("[dupe-resolver] moved %s -> %s", source, target)

    def _resolve(self, ctx: RunContext, dry_run: bool) -> StageResult:
        result = self._make_result(dry_run=dry_run)
        groups = _get_pending_groups(ctx.conn)
        gui_decisions = _gui_decision_candidates(ctx.conn)
        live_exact_clusters = _get_live_exact_clusters(ctx.conn)
        result.notes.append(f"pending duplicate group(s): {len(groups)}")
        if gui_decisions:
            result.notes.append(
                f"GUI keep decision(s) with rejected copies to move: {len(gui_decisions)}"
            )
        if live_exact_clusters:
            result.notes.append(
                f"live EXACT-hash cluster(s) needing resolution "
                f"(audio_hash collisions among CATALOGUED rows, independent of "
                f"duplicates-table state): {len(live_exact_clusters)}"
            )

        if not groups and not gui_decisions and not live_exact_clusters:
            result.notes.append(
                "nothing to resolve — no pending duplicate groups, GUI keep decisions or live exact clusters"
            )
            ctx.record_stage(result)
            return result

        batch_date = _batch_date(ctx)
        moved: list[dict] = []
        self._log = (
            None
            if dry_run
            else _MoveLog(ctx.config.runs_root / "dupe-moves" / batch_date, ctx.config.db_path)
        )
        # Source-path -> group_id, accumulated across every group processed
        # in this _resolve() call. See _move_losers' docstring: a single
        # physical file often gets staged into more than one group, and
        # without this a later group misreports an earlier group's
        # successful move as "file missing on disk".
        already_moved: dict[str, str] = {}

        # ── Source 1: duplicates-table-driven groups (NEAR, CROSS_BATCH,
        # and any freshly-detected EXACT group still genuinely 'pending') ──
        # Resolve COMPONENTS, not groups. Overlapping groups otherwise reach
        # contradictory verdicts on the same file -- see _connected_groups.
        # Judged group by group, BEFORE groups sharing a file are joined:
        # judged per component, one group whose file had changed closed every
        # group joined to it, sound ones included -- 7 baked copies stayed
        # beside their originals that way (2026-09-26). A dropped group's
        # verdict on its members is void; the sound groups decide alone.
        sound: list[str] = []
        for gid in groups:
            group_members = _get_group_members(ctx.conn, gid)
            stale = [m for m in group_members if _mismatch(m)]
            if not stale:
                sound.append(gid)
                continue
            for m in stale:
                why = (
                    "no recording identity was stored with the group"
                    if not m.get("recorded_hash")
                    else "the file at that path is now a different recording"
                    if m.get("current_hash")
                    else "the catalogue row at that path has no audio fingerprint"
                )
                result.errors.append(
                    f"duplicate group {gid}: nothing moved -- {m['file_path']}: {why}"
                )
            # A refusal is a failure to resolve, not a quiet skip: the run must
            # not report OK while it left a set untouched (CodeRabbit, #358).
            result.files_errored += len(stale)
            result.files_skipped += len(group_members)
            if not dry_run:
                ctx.conn.execute(
                    f"UPDATE duplicates SET status = 'stale' WHERE group_id = ? AND {ACTED_ON_SQL}",
                    (gid,),
                )

        for component in _connected_groups(ctx.conn, sound):
            group_id = component[0]
            members = _component_members(ctx.conn, component)
            if not members:
                continue

            # An EXACT member is the same claim a live cluster makes: this row
            # names the audio at this path. `_mismatch` compares ROWS, so a row
            # rewritten from disk (`rebuild-from-disk --replace`) passes while
            # the file holds another recording, and Source 1 then moves the
            # last valid copy before Source 2's check can see it (CodeRabbit,
            # #358). Ask the file here too, before anything in the component
            # moves -- the set-aside branch below moves arrivals as well.
            unproven = [
                m
                for m in members
                if m.get("duplicate_type") == "EXACT"
                and _is_there(m)
                and not _file_holds_its_row(m)
            ]
            if unproven:
                for m in unproven:
                    result.errors.append(
                        f"duplicate group {group_id}: nothing moved -- {m['file_path']}: "
                        "the file is not the recording its catalogue row records"
                    )
                result.files_errored += len(unproven)
                result.files_skipped += len(members)
                if not dry_run:
                    ctx.conn.executemany(
                        "UPDATE duplicates SET status = 'stale' "
                        f"WHERE group_id = ? AND {ACTED_ON_SQL}",
                        [(gid,) for gid in component],
                    )
                continue

            # A member already set aside is not a candidate at all -- neither
            # to move nor to KEEP. As a keeper it was the worse failure: a
            # review copy that outranked the library master kept its place,
            # and the master was moved out as the loser, leaving the library
            # with no copy (cloud review of #37, 2026-09-25). If that leaves
            # one member, it is the only live copy: nothing to resolve.
            aside = [m for m in members if m.get("current_status") in SET_ASIDE_STATUSES]
            if aside:
                members = [m for m in members if m not in aside]
                result.notes.append(
                    f"group {group_id}: {len(aside)} member(s) already set aside, left alone"
                )
                # Left alone, and closed: its row stayed 'pending' for ever,
                # so the group came back on every Act 2 listing the same
                # rows -- 17 groups, 2026-09-27.
                if not dry_run:
                    for m in aside:
                        _mark(ctx, component, m["file_path"], "archive")
                # An arrival whose twin in review lost to another copy goes too,
                # each by that decision -- one or several (Grey, 2026-10-24;
                # Codex review of #234, round 6).
                arrived = len(members)
                for m in list(members):
                    won = _lost_to_another(ctx.conn, m, aside)
                    if won is None:
                        continue
                    result.notes.append(
                        f"group {group_id}: same audio as a copy in review that lost to "
                        f"{won['file_path']}: moved to review too"
                    )
                    self._move_losers(
                        ctx, result, batch_date, moved, group_id, won, [m],
                        dry_run=dry_run, update_duplicates_table=True,
                        already_moved=already_moved, group_ids=component,
                    )  # fmt: skip
                    members.remove(m)
                if arrived and not members:
                    continue
                # Only copies that are there are ranked: a record of a file long
                # gone, ranked first, was marked keep (batch 2 rerun #2) -- also a
                # row still catalogued whose file is gone (Codex review of #236).
                if sum(_is_there(m) for m in members) < 2:
                    result.files_skipped += len(members) + len(aside)
                    if not dry_run:
                        # Closed as 'stale', not 'archive': 'archive' says
                        # "already moved", and a live copy so marked could
                        # never be a keeper again -- an identical arrival in
                        # its group was kept and it was moved (review of
                        # #129-#134, finding 11).
                        ctx.conn.executemany(
                            "UPDATE duplicates SET status = 'stale' "
                            f"WHERE group_id = ? AND {ACTED_ON_SQL}",
                            [(gid,) for gid in component],
                        )
                    continue

            # No copy of the group is left: every one gone from disk and from
            # the catalogue (refused again on arrival as songs deleted on
            # purpose, 2026-11-07). Nothing can be kept or moved, and the
            # rows came back on every run as "the copy to keep is not on
            # disk" (13 groups, 2026-11-11). Closed as 'stale', as above.
            # Only copies with neither a catalogue row nor a file: a catalogued
            # copy whose drive is away for a while keeps its group (local
            # CodeRabbit).
            if members and all(
                m.get("current_row") is None and not Path(m["file_path"]).exists() for m in members
            ):
                result.files_skipped += len(members)
                if not dry_run:
                    ctx.conn.executemany(
                        "UPDATE duplicates SET status = 'stale' "
                        f"WHERE group_id = ? AND {ACTED_ON_SQL}",
                        [(gid,) for gid in component],
                    )
                result.notes.append(
                    f"group {group_id}: no copy left on disk or in the catalogue: closed"
                )
                continue

            # One keeper for the whole component, so a file kept by one of
            # its groups can no longer be moved as another's loser.
            # Ranked again without the copies set aside: the keep rule's length
            # step otherwise measured against a set-aside copy (review of #149).
            # With two or more copies that are there, only those are ranked; the
            # missing ones' PENDING records close (Codex review of #236, round 2).
            # Decisions stay: an 'archive' at a rejected copy's old path is what
            # the twin rule reads.
            gone = [m for m in members if not _is_there(m)]
            if gone and len(members) - len(gone) >= 2:
                members = [m for m in members if _is_there(m)]
                if not dry_run:
                    qs = ",".join("?" * len(component))
                    ctx.conn.executemany(
                        "UPDATE duplicates SET status = 'stale' "
                        f"WHERE file_path = ? AND group_id IN ({qs}) AND {ACTED_ON_SQL}",
                        [(m["file_path"], *component) for m in gone],
                    )
            _share_baked_mark(members)
            _rank(members)
            keeper, losers = _pick_keeper_and_losers(members)
            # An incoming CROSS_BATCH duplicate always moves, also when its
            # group was merged with a NEAR group: the library already holds
            # it. Ranked with the rest it could be kept and an unrelated song
            # moved instead (R1 of the 2026-09-23 review, still true 2026-10-07).
            qs = ",".join("?" * len(component))
            cross = {
                r[0]
                for r in ctx.conn.execute(
                    f"SELECT file_path FROM duplicates WHERE duplicate_type = 'CROSS_BATCH' "
                    f"AND group_id IN ({qs})",
                    list(component),
                )
            }
            # A lone copy moves only as an incoming CROSS_BATCH duplicate, whose
            # twin is the library master. A lone member of any other group has
            # lost its partner's row: there is nothing to keep it against, so it
            # never moves (2026-10-25, Prince "Sign O' The Times": the song's
            # last library copy went to review with no keeper).
            # Its rows close, so the pair is judged again when it is found.
            if keeper is None and losers and not cross:
                if not dry_run:
                    ctx.conn.executemany(
                        f"UPDATE duplicates SET status = 'stale' WHERE group_id = ? AND {ACTED_ON_SQL}",
                        [(gid,) for gid in component],
                    )
                result.notes.append(f"group {group_id}: one copy, nothing to keep it against: left")
                continue
            pool = members
            if cross and len(members) > 1:
                rest = [m for m in members if m["file_path"] not in cross]
                # Every member flagged: keep the ranked keeper. Choosing none
                # moved the whole group, library copies too (review of #86,
                # finding 3, a regression from the R1 fix).
                if rest:
                    keeper = rest[0]
                    losers = [m for m in members if m is not keeper]
                    pool = rest
            # A copy the person kept by hand stays against a later arrival of the
            # version they rejected (Grey, 2026-10-25) -- decided last, so no other
            # rule picks the arrival after it (Codex review of #239, round 2).
            held = _held_by_person(ctx.conn, members, keeper, pool)
            if held is not None:
                keeper, losers = held, [m for m in members if m is not held]
            # A keep in `musaeus dedupe` settles the copies the person saw; a
            # copy that arrives later is ranked with it by the keep rule, which
            # may move the kept one (Grey, 2026-10-10). Copies all kept by a
            # person are theirs: left alone, and closed (review of #140-#142,
            # findings 2, 5, 8, 12).
            # Over the copies that are there: a kept copy refiled since leaves a
            # row at its old path with no catalogue row and no mark, which made
            # all() false and moved a kept copy with nothing new arrived
            # (review of #149). Those gone rows close as 'stale'.
            live = [m for m in members if m.get("current_row") is not None]
            if live and all(m.get("kept_by_person_at") for m in live):
                if not dry_run:
                    for m in members:
                        _mark(ctx, component, m["file_path"], "keep" if m in live else "stale")
                result.notes.append(
                    f"group {group_id}: every copy kept in `musaeus dedupe`: left alone"
                )
                continue
            self._move_losers(
                ctx,
                result,
                batch_date,
                moved,
                group_id,
                keeper,
                losers,
                dry_run=dry_run,
                update_duplicates_table=True,
                already_moved=already_moved,
                group_ids=component,
            )
            # Never a missing copy: its keep made the twin rule step aside on a
            # later run (batch 2 reruns #2 and #3).
            if keeper and not dry_run and _is_there(keeper):
                _mark(ctx, component, keeper["file_path"], "keep")

        # ── Source 2: keep decisions made on the MUSAEUS GUI. The GUI closes
        # a group as keep/archive, so Source 1 never sees it. Move the rejected
        # copies the person chose, before the identical-copy cluster reranks
        # them. ──
        for group_id, keeper, losers in gui_decisions:
            self._move_losers(
                ctx,
                result,
                batch_date,
                moved,
                group_id,
                keeper,
                losers,
                dry_run=dry_run,
                update_duplicates_table=True,
                already_moved=already_moved,
                group_ids=(group_id,),
            )

        # ── Source 3: live EXACT-hash clusters, derived directly from
        # archive.audio_hash -- catches both the historical backlog left
        # behind by a stale duplicates.status decision, and any future
        # recurrence, without trying to reconcile a path that may no
        # longer be reliable. See _get_live_exact_clusters' docstring. ──
        for idx, members in enumerate(live_exact_clusters):
            # These lists were made before the groups above moved anything.
            # A member moved there is gone, and where the two sources ranked
            # a pair differently, re-ranking it here moved the copy the
            # groups had kept, leaving the library with neither.
            members = [m for m in members if m["file_path"] not in already_moved]
            if len(members) < 2:
                continue
            for m in members:
                m["duplicate_type"] = "EXACT"
            keeper, losers = members[0], members[1:]
            # Copies all kept by a person are theirs (the same song on an album
            # and a compilation); otherwise the keep rule ranks them all,
            # a kept one included (Grey, 2026-10-10).
            if all(m.get("kept_by_person_at") for m in members):
                result.notes.append(
                    f"{len(members)} identical copies all kept in `musaeus dedupe`: left alone"
                )
                continue
            # The cluster exists only because these rows claim the same audio.
            # Ask the files before acting on the claim: a row whose path now
            # holds another recording is how the arrival -- the last copy --
            # was staged into the hold that deletes it (audit 2026-12-01, H3).
            unproven = [m for m in members if not _file_holds_its_row(m)]
            if unproven:
                for m in unproven:
                    result.errors.append(
                        f"identical-copy cluster: nothing moved -- {m['file_path']}: "
                        "the file is not the recording its catalogue row records"
                    )
                result.files_errored += len(unproven)
                result.files_skipped += len(members)
                continue
            synthetic_group_id = f"exacthash_{idx:06d}"
            self._move_losers(
                ctx,
                result,
                batch_date,
                moved,
                synthetic_group_id,
                keeper,
                losers,
                dry_run=dry_run,
                update_duplicates_table=False,
                already_moved=already_moved,
            )

        if not dry_run:
            ctx.conn.commit()

        if moved and self._log is not None:
            result.notes.append(f"moved {len(moved)} file(s) to review")
            result.notes.append(f"manifest: {self._log.manifest_path}")
            result.notes.append(f"restore script: {self._log.restore_path}")
        elif dry_run and result.files_changed:
            result.notes.append(
                f"[DRY RUN] would move {result.files_changed} file(s) — no manifest written"
            )

        if result.files_errored:
            result.success = False

        ctx.record_stage(result)
        return result

    def dry_run(self, ctx: RunContext) -> StageResult:
        return self._resolve(ctx, dry_run=True)

    def run(self, ctx: RunContext) -> StageResult:
        return self._resolve(ctx, dry_run=False)
