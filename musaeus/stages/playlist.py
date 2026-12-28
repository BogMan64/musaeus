#!/usr/bin/env python3
"""
MUSAEUS — Playlist Stage

Builds per-genre M3U8 playlists, per-decade Era_*.m3u8 lists, All.m3u8 and
Non_HiRes.m3u8 (tracks not above CD quality) from the archive.

Source priority:
  1. car_export_path  — if curator has already run (recommended)
  2. file_path        — falls back to INBOX paths for standalone use

Output: vault_root/Playlists/<Genre>.m3u8 with relative paths and
        #EXTINF lines so playlists work on Android / Apple / Kodi
        regardless of where the USB drive mounts.

M3U8 format (portable):
    #EXTM3U
    #EXTINF:-1,Artist - Title
    ../Artist/Album/Track.m4a
"""

from __future__ import annotations

import logging
from collections import defaultdict
from pathlib import Path

from .. import choices
from ..config import LOSSLESS_CODECS
from ..context import RunContext, StageResult
from ..editions import primary_genre
from .base import BaseStage

logger = logging.getLogger(__name__)

_GENRE_MAP: dict[str, str] = {
    "Disco/Electronic": "Disco-Electronic",
    "R&B/Funk/Soul": "R&B-Funk-Soul",
    "Folk Rock": "Folk_Rock",
    "Hard Rock": "Hard_Rock",
    "Hip Hop": "Hip_Hop",
    "Psychedelic Rock": "Psychedelic_Rock",
}


def _as_int(value: object) -> int:
    """An archive number as int, or 0 for missing or non-numeric values."""
    if not value:
        return 0
    if not isinstance(value, (int, float, str, bytes, bytearray)):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _is_hi_res(codec: str | None, sample_rate: int | None, bit_depth: int | None) -> bool:
    """True for a lossless track above CD quality.

    Grey's cutoff (2026-12-23): Hi-Res is above CD, so a track is Hi-Res
    when it is lossless, at CD rate or higher (44.1 kHz), AND either more
    than 48 kHz or more than 16-bit. 24-bit at 44.1/48 kHz is Hi-Res.
    Lossy codecs, anything below 44.1 kHz, 44.1/48 kHz at 16-bit or lower,
    and tracks with neither value known count as non-Hi-Res.
    """
    if (codec or "").lower() not in LOSSLESS_CODECS:
        return False
    rate, depth = _as_int(sample_rate), _as_int(bit_depth)
    return rate >= 44100 and (rate > 48000 or depth > 16)


def _safe_genre(genre: str) -> str:
    genre = genre.strip()
    return _GENRE_MAP.get(genre, genre.replace("/", "-").replace(" ", "_"))


def _primary_genre(genre: str) -> str:
    """Take the first genre when a field contains comma-separated values."""
    return primary_genre(genre)


def _decade(year: str | None) -> str | None:
    """Map a 4-digit year to its decade label ('1967' -> '1960s').

    Returns None for missing or non-numeric years rather than guessing —
    an era list built on a fabricated year is worse than a shorter list.
    """
    if not year:
        return None
    y = year.strip()[:4]
    if len(y) != 4 or not y.isdigit():
        return None
    return f"{y[:3]}0s"


def _write_if_changed(path: Path, content: str) -> bool:
    """Write *content* to *path* unless it already holds exactly that.

    A playlist rewritten with the same lines still gets a new time, and the
    stick sync copies every file whose time changed: all 49 car playlists went
    down the stick again after every build (found 2026-10-19). True when
    written.
    """
    try:
        if path.read_text(encoding="utf-8") == content:
            return False
    except (OSError, UnicodeDecodeError):
        pass
    path.write_text(content, encoding="utf-8")
    return True


def _one_line(value: str) -> str:
    """Metadata as one M3U line.

    An M3U record ends at a newline, so a value carrying one becomes a path
    line of its own -- an entry outside the tree that _make_rel's relative-
    path guard never sees (security pass, S-02).
    """
    return value.replace("\r", " ").replace("\n", " ")


def _extinf_line(artist: str | None, title: str | None, source: str) -> str:
    """Build a #EXTINF:-1,Artist - Title line from DB metadata or filename."""
    if artist and title:
        return f"#EXTINF:-1,{_one_line(artist).strip()} - {_one_line(title).strip()}"
    # Fall back to filename stem
    stem = _one_line(Path(source).stem)
    if " - " in stem:
        parts = stem.split(" - ", 1)
        return f"#EXTINF:-1,{parts[0].strip()} - {parts[1].strip()}"
    return f"#EXTINF:-1,{stem}"


class PlaylistStage(BaseStage):
    """
    Build M3U8 playlists grouped by genre + one All.m3u8.

    Reads from archive WHERE status='CATALOGUED' AND genre IS NOT NULL.
    Uses car_export_path if available; falls back to file_path.

    Writes to vault_root/Playlists/:
        <Genre>.m3u8  — one per genre, relative paths, #EXTINF lines
        All.m3u8      — every matched track once, sorted
    """

    NAME = "playlist"

    def validate(self, ctx: RunContext) -> None:
        count = ctx.conn.execute(
            "SELECT COUNT(*) FROM archive WHERE status='CATALOGUED' AND genre IS NOT NULL"
        ).fetchone()[0]
        logger.info("[playlist] %d catalogued files have genre", count)

    def _build(self, ctx: RunContext, dry_run: bool) -> StageResult:
        result = self._make_result(dry_run=dry_run)
        #: Every playlist this run stands behind, rewritten or already right:
        #: what edition_index keeps when it sweeps out stale ones.
        self.produced: list[Path] = []
        assert ctx.config is not None

        playlist_dir = ctx.config.playlists

        # The era is the recording's, not the copy's: "409" (1962) on a 2012
        # compilation belongs in the 1960s list. original_year.py says every
        # consumer reads COALESCE(original_year, year); this read `year`
        # (review of slice C, finding 10). The column exists once
        # OriginalYearStage has run.
        cols = {r[1] for r in ctx.conn.execute("PRAGMA table_info(archive)")}
        year = "COALESCE(original_year, year)" if "original_year" in cols else "year"
        live = "mb_live" if "mb_live" in cols else "0 AS mb_live"
        depth = "bit_depth" if "bit_depth" in cols else "NULL AS bit_depth"
        rows = ctx.conn.execute(
            f"""
            SELECT file_path, car_export_path, audio_hash, genre, artist, title,
                   {year} AS year, {live}, codec, sample_rate, {depth}
            FROM archive
            WHERE status = 'CATALOGUED'
              AND genre IS NOT NULL AND trim(genre) != ''
            ORDER BY genre, artist, title
            """
        ).fetchall()

        filter_by = choices.playlist_filter()
        if filter_by in ("studio", "live"):
            want = 1 if filter_by == "live" else 0
            rows = [r for r in rows if (1 if r["mb_live"] else 0) == want]
            result.notes.append(f"playlist filter: {filter_by}")

        if not rows:
            result.notes.append("no catalogued files with genre — run Enrich first")
            ctx.record_stage(result)
            return result

        # Group by primary genre; collect (source, artist, title) tuples
        genre_tracks: dict[str, list[tuple[str, str | None, str | None]]] = defaultdict(list)
        all_sources: dict[str, tuple[str | None, str | None]] = {}  # source→(artist,title)
        decade_tracks: dict[str, list[tuple[str, str | None, str | None]]] = defaultdict(list)
        non_hires: list[tuple[str, str | None, str | None]] = []
        no_year = 0
        no_source = 0

        # An edition's copies are recorded in the edition ledger by the
        # master's audio hash (2026-09-27/28), not in car_export_path. A
        # playlist written inside an edition folder indexes THAT edition;
        # the vault's own playlists keep their old preference, the car's.
        from ..edition_build import KINDS
        from ..edition_ledger import recorded_copies

        indexed = "car"
        where = Path(playlist_dir).resolve()
        for kind in KINDS.values():  # which folder is each edition's: Kind.root_attr
            root = getattr(ctx.config, kind.root_attr, None)
            if root and where.is_relative_to(Path(root).resolve()):
                indexed = kind.name
                break
        edition_copy = {h: out for out, h in (recorded_copies(ctx.config, indexed) or {}).items()}

        for row in rows:
            source = (
                edition_copy.get(row["audio_hash"] or "")
                or row["car_export_path"]
                or row["file_path"]
            )
            if not source:
                no_source += 1
                continue
            genre = _primary_genre(row["genre"])
            artist = row["artist"]
            title = row["title"]
            genre_tracks[genre].append((source, artist, title))
            all_sources[source] = (artist, title)

            decade = _decade(row["year"])
            if decade:
                decade_tracks[decade].append((source, artist, title))
            else:
                no_year += 1

            if not _is_hi_res(row["codec"], row["sample_rate"], row["bit_depth"]):
                non_hires.append((source, artist, title))

        result.notes.append(f"genres found: {len(genre_tracks)}")
        result.notes.append(
            f"track-genre assignments: {sum(len(v) for v in genre_tracks.values())}"
        )
        result.notes.append(f"decades found: {len(decade_tracks)}")
        if no_source:
            result.notes.append(f"skipped (no source path): {no_source}")
        if no_year:
            result.notes.append(f"no era list (missing/invalid year): {no_year}")

        if not dry_run:
            playlist_dir.mkdir(parents=True, exist_ok=True)

        written = 0
        unchanged = 0

        # A set, not a list: every source is offered to _make_rel once per
        # genre pass, once per era pass and once for All, so a list would
        # report roughly 2.5x the number of files actually skipped.
        outside: set[str] = set()

        def _make_rel(source: str) -> str | None:
            """Relative path from playlist_dir to source, or None if outside.

            Returning the absolute path for an outside source -- which this
            did until 2026-09-17 -- defeats the entire point of the file.
            The docstring says these playlists work "regardless of where the
            USB drive mounts"; one absolute line pointing into the vault is
            a dead entry the moment the playlist is read anywhere else, and
            it reads as a working line to every player that opens it.

            It matters most for an edition index. Pointed at
            CAR_Library/Playlists, a row with no car_export_path falls back
            to its ALAC_Library path, which is outside that tree -- so every
            un-exported track would have shipped to the car USB as an
            absolute path from another machine. Skipped and counted instead.
            """
            try:
                rel = Path(source).relative_to(playlist_dir.parent)
            except ValueError:
                outside.add(source)
                return None
            return (Path("..") / rel).as_posix()  # "/" on Windows too: the car unit reads it

        # Per-genre playlists (unless the setup choice is No).
        for genre, tracks in sorted(genre_tracks.items()) if choices.playlist_genres() else ():
            safe = _safe_genre(genre)
            out = playlist_dir / f"{safe}.m3u8"
            lines = ["#EXTM3U"]
            for source, artist, title in sorted(tracks, key=lambda t: t[0]):
                rel = _make_rel(source)
                if rel is None:
                    continue
                lines.append(_extinf_line(artist, title, source))
                lines.append(rel)
            content = "\n".join(lines) + "\n"

            changed = True  # a preview counts what a run would write
            if dry_run:
                result.notes.append(f"  [DRY] {out.name}  ({len(tracks)} tracks)")
            else:
                self.produced.append(out)
                changed = _write_if_changed(out, content)
                if changed:
                    ctx.log_event(
                        "PLAYLIST_WRITTEN",
                        file_path=str(out),
                        new_value=f"{len(tracks)} tracks",
                        stage=self.NAME,
                    )
                    result.notes.append(f"  {out.name}  ({len(tracks)} tracks)")
                    written += 1
                else:
                    unchanged += 1

            result.files_processed += len(tracks)
            if changed:
                result.files_changed += len(tracks)

        def _write_plain(out: Path, tracks: list[tuple[str, str | None, str | None]]) -> None:
            """Write a list that re-lists tracks already counted (era, All, Non_HiRes).

            These are not counted in files_processed/files_changed again: the
            counts stay a count of files, not of lines. Nothing is written (or
            reported) when no entry can be placed.
            """
            nonlocal written, unchanged
            lines = ["#EXTM3U"]
            n = 0
            for source, artist, title in sorted(tracks, key=lambda t: t[0]):
                rel = _make_rel(source)
                if rel is None:
                    continue
                lines.append(_extinf_line(artist, title, source))
                lines.append(rel)
                n += 1
            if not n:
                return
            content = "\n".join(lines) + "\n"
            if dry_run:
                result.notes.append(f"  [DRY] {out.name}  ({n} tracks)")
                return
            self.produced.append(out)
            if _write_if_changed(out, content):
                ctx.log_event(
                    "PLAYLIST_WRITTEN",
                    file_path=str(out),
                    new_value=f"{n} tracks",
                    stage=self.NAME,
                )
                result.notes.append(f"  {out.name}  ({n} tracks)")
                written += 1
            else:
                unchanged += 1

        # Per-decade era playlists.
        for decade, tracks in sorted(decade_tracks.items()):
            _write_plain(playlist_dir / f"Era_{decade}.m3u8", tracks)

        # All.m3u8 — every matched source once
        if all_sources:
            _write_plain(
                playlist_dir / "All.m3u8",
                [(source, *all_sources[source]) for source in sorted(all_sources)],
            )

        # Non_HiRes.m3u8 — lossy, below CD rate, 44.1/48 kHz at 16-bit or less,
        # or no sample rate and bit depth on record.
        if non_hires:
            result.notes.append(f"non-Hi-Res tracks: {len(non_hires)}")
            _write_plain(playlist_dir / "Non_HiRes.m3u8", non_hires)

        if outside:
            result.notes.append(
                f"skipped (path outside {playlist_dir.parent}, would need an "
                f"absolute line): {len(outside)}"
            )
        if not dry_run:
            result.notes.append(f"playlists written: {written}")
            if unchanged:
                result.notes.append(f"playlists already right, left as they were: {unchanged}")

        ctx.record_stage(result)
        return result

    def _has_effect_to_check(self, result: StageResult) -> bool:
        """Playlists left as they were are still the run's to stand behind:
        checked even when nothing was rewritten (Codex review of #213)."""
        return result.files_changed > 0 or bool(getattr(self, "produced", None))

    def verify_effect(self, ctx: RunContext, result: StageResult) -> list[str]:
        """A playlist this stage stands behind must exist and have content.

        Every playlist the run produced, rewritten or left as it was already
        right -- not only the ones it wrote: when all were right, nothing was
        written and the check had nothing to look at (Codex review of #213).
        The events record what was written; a write that failed, or produced
        an empty file because the track query returned nothing, leaves the
        count in the log and nothing on disk.
        """
        rows = ctx.conn.execute(
            "SELECT file_path FROM events WHERE run_id = ? "
            " AND event_type = 'PLAYLIST_WRITTEN' ORDER BY id DESC LIMIT 10",
            (ctx.run_id,),
        ).fetchall()
        paths = dict.fromkeys(
            [*(Path(r["file_path"]) for r in rows), *getattr(self, "produced", [])]
        )
        if not paths:
            return []
        problems: list[str] = []
        for p in paths:
            if not p.exists():
                problems.append(f"playlist was not written: {p.name}")
            elif p.stat().st_size == 0:
                problems.append(f"playlist is empty: {p.name}")
        return problems

    def run(self, ctx: RunContext) -> StageResult:
        return self._build(ctx, dry_run=False)

    def dry_run(self, ctx: RunContext) -> StageResult:
        return self._build(ctx, dry_run=True)
