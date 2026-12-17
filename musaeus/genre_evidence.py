#!/usr/bin/env python3
"""Evidence for one genre rule: a blank track borrows from its lead artist.

A track's ``artist`` column is often a credit list ("Paddy Moloney, The
Chieftains") or a collaboration ("Pat Travers & Carmine Appice"). Only the
lead artist counts -- the name the track files under, from
``artist_form.folder_artist``. Other names in the credit (guests, backing
bands, co-performers) are not evidence. That stops a cover taking the
original artist's genre, and stops a guest credit lending one.

The winner must be the single most common allowed genre among the evidence.
A tie is a conflict, not a coin toss: callers leave the blank alone and show
the counts. One helper serves GenreValidate and Enrich, so the two cannot
disagree about the rule.
"""

from __future__ import annotations

from dataclasses import dataclass

from .artist_form import act_key, folder_artist
from .rows import row_value


@dataclass(frozen=True)
class TrackRef:
    """One catalogued track that can show an artist's genre."""

    rid: int | None
    file_path: str
    artist: str
    title: str
    genre: str


@dataclass(frozen=True)
class ArtistEvidence:
    """What the catalogue says about the lead artist credited on one track."""

    genre: str | None
    choices: tuple[tuple[str, int], ...]
    tracks: tuple[TrackRef, ...]


def lead_artist_key(name: str, mb_artist_name: str | None = None) -> str:
    """Identity key of the one artist a track files under.

    "Paddy Moloney, The Chieftains" files under Paddy Moloney; "Fresh Beat
    MCs, Allan Pineda, ..." under Fresh Beat MCs. A guest, a co-performer or
    the band after a comma does not count as the same artist.
    """
    name = (name or "").strip()
    if not name:
        return ""
    lead = folder_artist(name, mb_artist_name) or name
    return act_key(lead)


def catalogued_rows(conn):
    """The CATALOGUED rows needed to build or query genre evidence."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(archive)")}
    title_col = "title" if "title" in cols else "NULL AS title"
    mb_col = "mb_artist_name" if "mb_artist_name" in cols else "NULL AS mb_artist_name"
    return conn.execute(
        f"SELECT rowid AS rid, file_path, artist, {title_col}, genre, {mb_col} "
        "FROM archive WHERE status='CATALOGUED' ORDER BY rowid"
    ).fetchall()


def build_source_index(rows, allowed: set[str]) -> dict[str, list[TrackRef]]:
    """Index catalogued genre-bearing rows under their lead artist key."""
    index: dict[str, list[TrackRef]] = {}
    for row in rows:
        artist = str(row_value(row, "artist", "") or "").strip()
        genre = str(row_value(row, "genre", "") or "").strip()
        if not artist or not genre:
            continue
        if allowed and genre not in allowed:
            continue
        rid_raw = row_value(row, "rid")
        try:
            rid = int(rid_raw) if rid_raw is not None else None
        except (TypeError, ValueError):
            rid = None
        ref = TrackRef(
            rid=rid,
            file_path=str(row_value(row, "file_path", "") or ""),
            artist=artist,
            title=str(row_value(row, "title", "") or ""),
            genre=genre,
        )
        key = lead_artist_key(artist, row_value(row, "mb_artist_name"))
        if key:
            index.setdefault(key, []).append(ref)
    return index


def evidence_for(
    artist: str,
    mb_artist_name: str | None,
    index: dict[str, list[TrackRef]],
    *,
    rid: int | None = None,
) -> ArtistEvidence | None:
    """Collect other catalogued tracks with the same lead artist."""
    key = lead_artist_key(artist, mb_artist_name)
    seen: dict[tuple, TrackRef] = {}
    for ref in index.get(key, ()) if key else ():
        if rid is not None and ref.rid == rid:
            continue
        seen[(ref.rid, ref.file_path, ref.artist, ref.title, ref.genre)] = ref
    if not seen:
        return None

    by_genre: dict[str, list[TrackRef]] = {}
    for ref in seen.values():
        by_genre.setdefault(ref.genre, []).append(ref)
    choices = tuple(
        sorted(
            ((genre, len(refs)) for genre, refs in by_genre.items()),
            key=lambda item: (-item[1], item[0].lower(), item[0]),
        )
    )
    winner = choices[0][0] if len(choices) == 1 or choices[0][1] > choices[1][1] else None
    tracks = tuple(
        sorted(
            seen.values(),
            key=lambda t: (t.genre.lower(), t.rid is None, t.rid or 0, t.file_path, t.title),
        )
    )
    return ArtistEvidence(winner, choices, tracks)


def format_evidence(evidence: ArtistEvidence | None) -> str:
    """Short, explicit account of the evidence or the conflict."""
    if evidence is None:
        return "no same-lead-artist catalogued evidence"
    if evidence.genre is None:
        counts = ", ".join(f"{genre!r} x{count}" for genre, count in evidence.choices)
        return f"same-lead-artist catalogued evidence conflicts ({counts}); left blank"
    tracks = [t for t in evidence.tracks if t.genre == evidence.genre]
    samples: list[str] = []
    for track in tracks[:3]:
        bits: list[str] = []
        if track.rid is not None:
            bits.append(f"#{track.rid}")
        if track.title:
            bits.append(repr(track.title))
        if track.artist:
            bits.append(f"by {track.artist!r}")
        bits.append(f"at {track.file_path}" if track.file_path else "with no path")
        samples.append(" ".join(bits))
    more = f"; +{len(tracks) - 3} more" if len(tracks) > 3 else ""
    counts = ", ".join(f"{genre!r} x{count}" for genre, count in evidence.choices)
    return (
        f"{len(tracks)} other catalogued track(s) by the same lead artist say "
        f"{evidence.genre!r} (counts: {counts}; evidence: {'; '.join(samples)}{more})"
    )
