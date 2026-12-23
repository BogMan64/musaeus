#!/usr/bin/env python3
"""
MUSAEUS — Stage: AlbumArt
Audit for missing embedded album art and embed sidecar images.

What it does:
  - Scans CATALOGUED files to check for embedded cover art (via ffprobe)
  - Records has_art (1/0) in archive per file
  - For files with missing art, looks for a sidecar image in the same folder:
    cover.jpg, cover.png, folder.jpg, folder.png, artwork.jpg, front.jpg (etc.)
  - If a sidecar is found, embeds it using ffmpeg (non-destructive: rewrites file)
  - Reports all files still missing art after embed pass
  - Writes album_art_report.txt to RUNS_ROOT
  - dry_run(): reports missing art counts without writing anything

Design:
  - Sidecar search is case-insensitive
  - Prefers JPG over PNG (smaller, universal support)
  - Skips files already marked has_art=1 (re-run safe)
  - force=True (via ctx.get("albumart_force")) re-checks everything

ORPHEUS equivalents: SCRIPTS/orpheus_album_art_report.py,
                     SCRIPTS/embed_sidecar_art.py
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path

from .. import choices
from ..art_quality import MIN_EDGE_PX, describe, image_dimensions
from ..context import RunContext, StageResult
from ..db import ensure_columns
from ..safe_save import write_new
from .base import NO_VERIFICATION, BaseStage, StageError, VerifyResult

logger = logging.getLogger(__name__)

_COMMIT_EVERY = 50
_FFMPEG_TIMEOUT = 60
_FFPROBE_TIMEOUT = 10

# Sidecar filenames to look for (checked in order, case-insensitive)
_SIDECAR_NAMES = [
    "cover.jpg",
    "cover.png",
    "folder.jpg",
    "folder.png",
    "artwork.jpg",
    "artwork.png",
    "front.jpg",
    "front.png",
    "AlbumArt.jpg",
    "AlbumArtSmall.jpg",
]


# ── Column migration ──────────────────────────────────────────────────────────


def _ensure_columns(conn) -> None:  # type: ignore[type-arg]
    """Columns this stage owns. Mechanism shared via db.ensure_columns;
    the list stays here, next to the code that reads them."""
    ensure_columns(
        conn,
        (
            ("has_art", "INTEGER"),
            ("art_checked_at", "TEXT"),
            ("art_px", "INTEGER"),
        ),
    )


def _embedded_art(path: str) -> tuple[bool, int] | None:
    """(has_art, longest_edge_px) for the file's embedded cover.

    The stage used to ask only "is there art?", which reported 99.9% coverage
    while 257 files carried covers under 500px. Width and height come from the
    same ffprobe call that answers the first question, so asking the better
    question costs nothing extra. A longest edge of 0 means "art present but
    dimensions unreadable" -- not a reason to replace it.
    """
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        res = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v",
                "-show_entries",
                "stream=width,height",
                "-of",
                "csv=p=0",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=_FFPROBE_TIMEOUT,
        )
    except Exception:
        # Not "no art": a timeout on a slow or spun-down disk, recorded as no
        # cover, had a fetched cover remuxed over the one the file had
        # (review of slice A, finding 10). None: could not tell.
        return None
    if res.returncode != 0:
        return None

    line = res.stdout.strip().splitlines()[0] if res.stdout.strip() else ""
    if not line:
        return False, 0
    try:
        w, h = (int(v) for v in line.split(",")[:2])
        return True, max(w, h)
    except ValueError:
        return True, 0


def _has_embedded_art(path: str) -> bool:
    """Kept as the plain yes/no question -- used by tests and callers that
    only care whether art exists."""
    seen = _embedded_art(path)
    return bool(seen and seen[0])


def _find_sidecar(folder: Path) -> Path | None:
    """Return the first matching sidecar image in folder, or None."""
    # Build a case-insensitive lookup
    try:
        existing = {f.name.lower(): f for f in folder.iterdir() if f.is_file()}
    except OSError:
        return None
    for name in _SIDECAR_NAMES:
        hit = existing.get(name.lower())
        if hit:
            return hit
    return None


#: A cover fetched for one song in a folder of many albums is saved under this
#: name beside that song alone, and removed once embedded (Grey, 2026-10-06).
_PRIVATE_COVER_SUFFIX = ".musaeus_cover.jpg"


def _one_album_folder(ctx: RunContext, folder: Path) -> bool:
    """True when every song filed in *folder* is one artist's one album.

    A cover.jpg is an ALBUM's picture. The USB1 inbox is one flat folder of
    every artist's songs, and a cover fetched there for one song was saved as
    the folder's cover.jpg -- "so the next file in the same album reuses it" --
    and then went onto every song after it with no art: 41 songs carried
    other albums' pictures, among 223 found wrong on 2026-10-06 (one picture
    on 159 songs by 108 artists).
    """
    from ..artist_form import folder_artist

    prefix = os.path.join(str(folder), "")  # one trailing separator, even at a drive root
    rows = ctx.conn.execute(
        "SELECT artist, album, file_path FROM archive WHERE substr(file_path, 1, ?) = ?",
        (len(prefix), prefix),
    ).fetchall()
    pairs = {
        (folder_artist(str(r["artist"] or "")).casefold(), str(r["album"] or "").strip().casefold())
        for r in rows
        if Path(r["file_path"]).parent == folder
    }
    return len(pairs) <= 1


#: The copy a cover is added to, beside the file: not an audio extension, so a
#: copy a kill left is never taken for a song (ingest scans audio extensions).
_ART_SUFFIX = ".artmp"


def _image_format(data: bytes) -> str | None:
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    return None


def _embed_failure_note(failed: list[str], reasons: list[str]) -> str:
    """The stage's line for failed embeds: the count and the first cause.

    "check logs" alone hid a locked archive behind "7,975 embed failures"
    (2026-11-25). The first reason is the one worth reading; the rest are
    per-file and would bury it.
    """
    because = next((r for r in reasons if r), "")
    tail = f": {because[:200]}" if because else " — check logs."
    return f"{len(failed)} embed failure(s){tail}"


def _embed_art(audio_path: str, art_path: Path, why: list[str] | None = None) -> bool:
    """Put the cover at *art_path* into *audio_path*. True on success; on any
    failure the file is as it was.

    The cover is added with mutagen, as a tag, to a copy beside the file; the
    copy is checked (the cover reads back, the length is unchanged), flushed and
    renamed over the file (musaeus.safe_save). It was an ffmpeg remux of the
    whole file, which read the terminal -- a "q" typed during a run replaced a
    10 MB master with a 258-byte one -- and dropped every freeform tag: the
    loudness tags, the MusicBrainz and AcoustID ids, the key, tempo and sort
    tags (review of slice A, findings 1 and 2, both verified by running).
    """
    import mutagen

    from ..safe_save import change_beside

    src = Path(audio_path)
    try:
        data = art_path.read_bytes()
    except OSError:
        return False
    kind = _image_format(data)
    ext = src.suffix.lower()
    if kind is None or ext not in (".m4a", ".mp4", ".flac", ".mp3"):
        return False

    def put(tmp: Path) -> None:
        if ext in (".m4a", ".mp4"):
            from mutagen.mp4 import MP4, MP4Cover

            f = MP4(tmp)
            if f.tags is None:
                f.add_tags()
            assert f.tags is not None
            fmt = MP4Cover.FORMAT_JPEG if kind == "jpeg" else MP4Cover.FORMAT_PNG
            f.tags["covr"] = [MP4Cover(data, imageformat=fmt)]
            f.save()
        elif ext == ".flac":
            from mutagen.flac import FLAC, Picture

            fl = FLAC(tmp)
            pic = Picture()
            pic.type, pic.mime, pic.data = 3, f"image/{kind}", data
            fl.clear_pictures()
            fl.add_picture(pic)
            fl.save()
        else:
            from mutagen.id3 import APIC, ID3, ID3NoHeaderError

            try:
                tags = ID3(tmp)
            except ID3NoHeaderError:
                tags = ID3()
            tags.delall("APIC")
            tags.add(APIC(encoding=3, mime=f"image/{kind}", type=3, desc="Cover", data=data))
            tags.save(tmp)

    def check(tmp: Path) -> None:
        before, after = mutagen.File(src), mutagen.File(tmp)
        if before is None or after is None:
            raise ValueError("unreadable after the cover was added")
        if abs(after.info.length - before.info.length) > 0.01:
            raise ValueError("the length changed when the cover was added")
        if ext in (".m4a", ".mp4"):
            ok = bool((after.tags or {}).get("covr"))
        elif ext == ".flac":
            ok = bool(after.pictures)
        else:
            ok = bool(after.tags and after.tags.getall("APIC"))
        if not ok:
            raise ValueError("the cover does not read back")

    try:
        change_beside(src, put, suffix=_ART_SUFFIX, check=check)
    except Exception as exc:  # noqa: BLE001 -- art is a nicety; the file is as it was
        logger.warning("[albumart] could not add the cover to %s: %s", src.name, exc)
        if why is not None:
            # The stage summary says why, not only how many: a locked archive
            # (safe_save.MastersLocked) must be named in the run output
            # (CodeRabbit, #331).
            why.append(str(exc))
        return False
    return True


# ── Stage ─────────────────────────────────────────────────────────────────────


def _asked(ctx: RunContext, artist: str):
    """How the art sources read their credits for *artist* (art_sources.Asked):
    the artist canon, and -- Grey, 2026-10-17, "for classical albums only
    composer instead of artists" -- the composer, when the row is filed under
    one. A composer row is recognised the way ClassicalComposer filed it: its
    artist is a Composer_Canon.tsv composer. Loaded once per run."""
    from ..art_sources import Asked
    from ..canon.artist import ArtistCanon
    from .classical_composer import CANON_FILENAME, load_composer_canon

    cache = ctx.get("_albumart_canons")
    if cache is None:
        meta = Path(ctx.config.meta_dir)
        cache = (ArtistCanon(meta / "artist_canon.tsv"), load_composer_canon(meta / CANON_FILENAME))
        ctx.set("_albumart_canons", cache)
    artists, composers = cache
    composer = artist if artist in set(composers.values()) else None
    return Asked(artist, alias=artists.resolve_exact, composer=composer, composer_canon=composers)


def _ask_again(ctx: RunContext, fp: str) -> None:
    """Leave *fp* unchecked: nothing could be asked, which is not "no cover".

    The song is marked checked before its cover is fetched, and the next run
    selects only unchecked songs, so a refused or timed-out lookup meant no
    cover for good unless someone passed --force (review of the brief, B-2).
    """
    ctx.conn.execute("UPDATE archive SET art_checked_at = NULL WHERE file_path = ?", (fp,))


def _fetch_sidecar(
    ctx: RunContext, fp: str, result: StageResult, private: bool = False
) -> Path | None:
    """Fetch cover art from the network and drop it beside the file.

    Returns the sidecar path, or None when no art exists or nothing could
    be asked. Network failure is never fatal to the stage: art is a nicety
    and the run has audio to finish processing.
    """
    from ..art_sources import ArtUnavailable, fetch_album_art, fetch_artist_picture
    from ..artist_form import folder_artist

    row = ctx.conn.execute("SELECT artist, album FROM archive WHERE file_path=?", (fp,)).fetchone()
    if row is None:
        return None
    artist = str(row["artist"] or "").strip()
    album = str(row["album"] or "").strip()
    if not artist:
        return None

    try:
        got = fetch_album_art(
            artist, album, ctx.config.lastfm_api_key or "", asked=_asked(ctx, artist)
        )
    except ArtUnavailable as exc:
        logger.debug("[albumart] could not ask for %r/%r: %s", artist, album, exc)
        result.notes.append(f"art lookup unavailable for {artist} — {album}")
        _ask_again(ctx, fp)
        return None
    if not got:
        # No album cover anywhere: a picture of the artist or group instead
        # (Grey, 2026-10-06). It is this song's alone, never a folder's cover.
        try:
            got = fetch_artist_picture(folder_artist(artist))
        except ArtUnavailable as exc:
            logger.debug("[albumart] could not ask for a picture of %r: %s", artist, exc)
            _ask_again(ctx, fp)
            return None
        if not got:
            return None
        if choices.artist_picture_min_size():
            dims = image_dimensions(got[0])
            if dims and max(dims) < MIN_EDGE_PX:
                return None
        private = True

    blob, source = got
    # In a folder of many albums the picture is this song's alone.
    target = (
        Path(fp).with_name(Path(fp).stem + _PRIVATE_COVER_SUFFIX)
        if private
        else Path(fp).parent / "cover.jpg"
    )
    try:
        write_new(target, blob)
    except OSError as exc:
        logger.warning("[albumart] could not write %s: %s", target, exc)
        # A cover that arrived but could not be written is not "no cover".
        # The row was stamped checked before this fetch, so without this it is
        # never asked again (audit 2026-11-30, F1).
        _ask_again(ctx, fp)
        return None

    ctx.log_event(
        "ART_FETCHED",
        file_path=fp,
        new_value=source,
        stage="albumart",
        note=describe(blob),
    )
    logger.info("[albumart] fetched %s from %s for %s", describe(blob), source, Path(fp).name)
    return target


def _replace_undersized(
    ctx: RunContext, fp: str, current_px: int, result: StageResult
) -> bytes | None:
    """Look for a cover BIGGER than the one the file already carries.

    Returns the new image, or None to keep what is there. The floor passed to
    the sources is the current size, not MIN_EDGE_PX: a source offering the
    same 300x300 back is not an improvement, and swapping like for like would
    rewrite the audio for nothing.
    """
    from ..art_sources import ArtUnavailable, fetch_album_art

    row = ctx.conn.execute("SELECT artist, album FROM archive WHERE file_path=?", (fp,)).fetchone()
    if row is None:
        return None
    artist = str(row["artist"] or "").strip()
    album = str(row["album"] or "").strip()
    if not artist:
        return None

    try:
        got = fetch_album_art(
            artist,
            album,
            ctx.config.lastfm_api_key or "",
            min_edge=max(current_px + 1, MIN_EDGE_PX),
            asked=_asked(ctx, artist),
        )
    except ArtUnavailable as exc:
        logger.debug("[albumart] could not ask for %r/%r: %s", artist, album, exc)
        # Asked again next run, as the missing-art path does (#109): the row
        # was stamped checked, and a refusal read as "nothing better exists"
        # left its small cover for good (review of slice A, finding 11).
        if not ctx.dry_run:
            _ask_again(ctx, fp)
        return None
    if not got:
        return None

    blob, source = got
    dims = image_dimensions(blob)
    new_px = max(dims) if dims else 0
    if new_px <= current_px:
        logger.debug(
            "[albumart] %s offered %dpx for %s, not better than %dpx",
            source,
            new_px,
            Path(fp).name,
            current_px,
        )
        return None

    ctx.log_event(
        "ART_UPGRADED",
        file_path=fp,
        old_value=f"{current_px}px",
        new_value=f"{new_px}px from {source}",
        stage="albumart",
    )
    logger.info(
        "[albumart] upgrading %s: %dpx -> %s from %s",
        Path(fp).name,
        current_px,
        describe(blob),
        source,
    )
    return blob


class AlbumArtStage(BaseStage):
    """
    AlbumArt — audit for missing embedded art, embed sidecars where found.
    """

    NAME = "albumart"

    def verify_effect(self, ctx: RunContext, result: StageResult) -> VerifyResult:
        """A file this stage says it gave art to must actually have art.

        This is the stage that made the case for the whole mechanism. On
        2026-08-31 it reported "OK ✓verified | changed=10549" while every
        single embed failed -- `_embed_art` had named its temp file
        `track.m4a.artmp`, ffmpeg could not infer a muxer from `.artmp`,
        and the encode died every time. ART_EMBEDDED had been zero for the
        project's entire history. Nothing noticed, because the stage's
        claim was checked against nothing.

        So the check is deliberately against the FILE, not the row: read
        has_art back from ffprobe rather than from the database column
        this stage just wrote. A stage confirming its own bookkeeping
        proves only that it can write to SQLite.

        Samples rather than re-probing 10,000 files -- the point is to
        catch a wholesale failure, not to double the runtime.
        """
        rows = ctx.conn.execute(
            "SELECT file_path FROM archive "
            " WHERE has_art = 1 AND art_checked_at IS NOT NULL "
            " ORDER BY art_checked_at DESC LIMIT 5"
        ).fetchall()
        if not rows:
            return []

        checked = [r for r in rows if Path(r["file_path"]).is_file()]
        if not checked:
            # Five rows claimed art and not one of their files is on disk:
            # nothing was probed, so this is "I did not look", not "I looked
            # and found nothing wrong" (audit 2026-11-30, F2).
            return NO_VERIFICATION

        artless = [
            Path(r["file_path"]).name for r in checked if not _has_embedded_art(r["file_path"])
        ]
        if not artless:
            return []
        return [
            f"{len(artless)} of {len(checked)} sampled file(s) are recorded as "
            f"having art but ffprobe finds none: {', '.join(artless[:3])}"
        ]

    def validate(self, ctx: RunContext) -> None:
        if not shutil.which("ffprobe"):
            raise StageError("ffprobe not found — AlbumArt requires ffprobe.")
        if not shutil.which("ffmpeg"):
            logger.warning(
                "[albumart] ffmpeg not found — can audit but cannot embed art. "
                "Install ffmpeg to enable sidecar embedding."
            )

        try:
            count = ctx.conn.execute(
                "SELECT COUNT(*) FROM archive WHERE status='CATALOGUED' AND art_checked_at IS NULL"
            ).fetchone()[0]
        except Exception:
            count = ctx.conn.execute(
                "SELECT COUNT(*) FROM archive WHERE status='CATALOGUED'"
            ).fetchone()[0]
        logger.info("[albumart] %d file(s) to check", count)

    def _audit(self, ctx: RunContext, dry_run: bool) -> StageResult:
        result = self._make_result(dry_run=dry_run)

        if not dry_run:
            _ensure_columns(ctx.conn)

        force = ctx.get("albumart_force", False)
        # Replacing a too-small cover reaches the network and rewrites audio,
        # so it is live-run only, exactly like the missing-art fetch.
        replace_small = (
            ctx.get("albumart_replace_small", True) and not dry_run and bool(shutil.which("ffmpeg"))
        )
        embed = ctx.get("albumart_embed", True) and not dry_run and shutil.which("ffmpeg")

        try:
            where_extra = "" if force else "AND art_checked_at IS NULL"
            rows = ctx.conn.execute(
                f"""
                SELECT file_path FROM archive
                WHERE status = 'CATALOGUED'
                  {where_extra}
                ORDER BY file_path
                """
            ).fetchall()
        except Exception:
            rows = ctx.conn.execute(
                "SELECT file_path FROM archive WHERE status='CATALOGUED' ORDER BY file_path"
            ).fetchall()

        from datetime import datetime, timezone

        now = datetime.now(tz=timezone.utc).isoformat(timespec="seconds")

        # Network fetch is a live-run behaviour. A preview must not reach out,
        # and the gateway would refuse it anyway.
        fetched_ok = None if dry_run else _fetch_sidecar

        has_art_count = 0
        missing_art: list[str] = []
        embedded_count = 0
        embed_failed: list[str] = []
        #: Why each embed failed, in order -- the first one names the cause
        #: in the stage summary instead of "check logs".
        embed_reasons: list[str] = []
        undersized: list[str] = []
        upgraded_count = 0

        one_album: dict[Path, bool] = {}
        for row in rows:
            result.files_processed += 1
            fp = row["file_path"]
            folder = Path(fp).parent
            if folder not in one_album:
                one_album[folder] = _one_album_folder(ctx, folder)

            if not Path(fp).exists():
                result.files_skipped += 1
                continue

            seen = _embedded_art(fp)
            if seen is None:
                # Could not tell: left unchecked, asked again next run.
                result.files_skipped += 1
                result.notes.append(f"could not read the cover of {Path(fp).name}: asked again")
                continue
            has, art_px = seen

            if not dry_run:
                ctx.conn.execute(
                    "UPDATE archive SET has_art=?, art_checked_at=?, art_px=? WHERE file_path=?",
                    (1 if has else 0, now, art_px or None, fp),
                )

            if has:
                has_art_count += 1
                result.files_changed += 1
                # Present but too small still counts as a defect worth fixing.
                # 0 means the header would not parse -- leave those alone
                # rather than replacing art we could not measure.
                if replace_small and 0 < art_px < MIN_EDGE_PX:
                    undersized.append(fp)
                    blob = _replace_undersized(ctx, fp, art_px, result)
                    if blob:
                        # This song's upgrade only: never the folder's cover.jpg,
                        # which may be a cover Grey chose by hand and which the
                        # other songs in the folder take (review of slice A).
                        target = Path(fp).with_name(Path(fp).stem + _PRIVATE_COVER_SUFFIX)
                        try:
                            write_new(target, blob)
                        except OSError as exc:
                            logger.warning("[albumart] could not write %s: %s", target, exc)
                            # A better cover arrived but could not be written:
                            # leave the row unchecked so the upgrade is tried
                            # again (audit 2026-11-30, F1).
                            _ask_again(ctx, fp)
                        else:
                            if _embed_art(fp, target, embed_reasons):
                                upgraded_count += 1
                                new_px = max(image_dimensions(blob) or (0, 0))
                                ctx.conn.execute(
                                    "UPDATE archive SET art_px=? WHERE file_path=?",
                                    (new_px, fp),
                                )
                            else:
                                embed_failed.append(fp)
                                logger.warning("[albumart] upgrade embed failed: %s", Path(fp).name)
                            if target.name.endswith(_PRIVATE_COVER_SUFFIX):
                                target.unlink(missing_ok=True)
            else:
                missing_art.append(fp)
                # Try sidecar embed
                if embed:
                    # A folder's cover.jpg is used only when the folder is one
                    # album; in a folder of many, it is some other album's.
                    sidecar = _find_sidecar(folder) if one_album[folder] else None

                    # No sidecar on disk used to end it -- this stage made
                    # zero network calls, so a folder without a cover.jpg
                    # meant the file stayed without art for ever. Fetch one.
                    #
                    # Written to the folder as a sidecar rather than embedded
                    # directly, so the existing embed path stays the single
                    # place that mutates audio, and so the next file in the
                    # same album reuses it instead of asking again.
                    if sidecar is None and fetched_ok is not None:
                        sidecar = fetched_ok(ctx, fp, result, private=not one_album[folder])

                    if sidecar:
                        logger.info(
                            "[albumart] embedding %s → %s",
                            sidecar.name,
                            Path(fp).name,
                        )
                        ok = _embed_art(fp, sidecar, embed_reasons)
                        if ok:
                            embedded_count += 1
                            result.files_changed += 1
                            # The new cover's size too: a size left from an
                            # earlier look (0, or the old cover's) hides a cover
                            # that is really too small (Grey, 2026-10-11).
                            new_px = max(image_dimensions(sidecar.read_bytes()) or (0, 0))
                            ctx.conn.execute(
                                "UPDATE archive SET has_art=1, art_px=? WHERE file_path=?",
                                (new_px or None, fp),
                            )
                            ctx.log_event(
                                "ART_EMBEDDED",
                                file_path=fp,
                                new_value=str(sidecar),
                                stage=self.NAME,
                            )
                        else:
                            embed_failed.append(fp)
                            logger.warning("[albumart] embed failed: %s", Path(fp).name)
                        if sidecar.name.endswith(_PRIVATE_COVER_SUFFIX):
                            sidecar.unlink(missing_ok=True)
                    else:
                        result.files_changed += 1

            if result.files_processed % _COMMIT_EVERY == 0 and not dry_run:
                ctx.conn.commit()
                logger.info("[albumart] checkpoint %d", result.files_processed)

        if not dry_run:
            self._write_report(ctx, missing_art, embedded_count, embed_failed)

        prefix = "Would check" if dry_run else "Checked"
        result.notes.append(
            f"{prefix} {result.files_processed} file(s): "
            f"{has_art_count} have art, {len(missing_art)} missing."
        )
        if embedded_count:
            result.notes.append(f"Embedded sidecar art in {embedded_count} file(s).")
        if embed_failed:
            result.notes.append(_embed_failure_note(embed_failed, embed_reasons))
        if undersized:
            result.notes.append(
                f"{len(undersized)} file(s) carried art under {MIN_EDGE_PX}px; "
                f"upgraded {upgraded_count}."
            )
        if missing_art and not dry_run:
            result.notes.append(
                f"{len(missing_art)} file(s) still missing art — "
                f"see {ctx.config.runs_root / 'album_art_report.txt'}"
            )

        ctx.record_stage(result)
        return result

    def _write_report(
        self,
        ctx: RunContext,
        missing_art: list[str],
        embedded: int,
        failed: list[str],
    ) -> None:
        report_path = ctx.config.runs_root / "album_art_report.txt"
        ctx.config.runs_root.mkdir(parents=True, exist_ok=True)
        lines = [
            "MUSAEUS ALBUM ART REPORT",
            f"Vault     : {ctx.config.vault_root}",
            f"Missing   : {len(missing_art)} file(s)",
            f"Embedded  : {embedded} sidecar(s) embedded this run",
            f"Failures  : {len(failed)}",
            "=" * 72,
            "",
        ]
        if missing_art:
            lines.append("Files missing embedded art:")
            for fp in missing_art:
                lines.append(f"  ✗  {fp}")
            lines.append("")
        if failed:
            lines.append("Embed failures:")
            for fp in failed:
                lines.append(f"  !  {fp}")
            lines.append("")
        with open(report_path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines))
        logger.info("[albumart] report written to %s", report_path)

    def dry_run(self, ctx: RunContext) -> StageResult:
        return self._audit(ctx, dry_run=True)

    def run(self, ctx: RunContext) -> StageResult:
        return self._audit(ctx, dry_run=False)
