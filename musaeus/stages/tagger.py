#!/usr/bin/env python3
"""
MUSAEUS — Tagger Stage

Writes normalised metadata from the archive table back into audio file tags.
Fields written: artist, album, title, genre, year, albumartist.

The track number is NOT written (Grey, 2026-11-27: "Strip them, and have
tagger stop writing them back"). It was written from 2026-10-03 to
2026-11-27 at his earlier request ("Track numbers please return"); that is
reversed. An existing track tag is left alone by this stage -- removing it
is `scripts/strip_track.py`'s job, so the tagger never silently rewrites a
file it was asked only to normalise.

albumartist is a special case. It has no archive column, so unlike every
other field here it is not driven by the DB -- it is only *repaired*, and
only when the file's existing value is demonstrably the same artist in a
non-canonical spelling (normalizing it lands on the DB artist). A
genuinely different albumartist is left untouched, because it legitimately
differs from the track artist on compilations ("Various Artists") and on
split/guest credits. Before this existed the field was never written at
all, so it kept whatever the source file arrived with: confirmed live
2026-08-21, 2,035 of 5,894 article-artist files (34.5%) had artist and
albumartist disagreeing.

Rules:
  - Only writes fields that differ from what's already in the file.
  - Never touches the audio stream.
  - Logs every change as a TAGGER_WRITE event.
  - Skips files with status != 'CATALOGUED'.
  - Periodic DB commits every _COMMIT_EVERY files.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from pathlib import Path
from typing import Any

from ..artist_form import ampersand, has_article, sort_form, tag_artist
from ..context import RunContext, StageResult
from ..only_files import scope_sql
from ..playlist_album import is_playlist_album
from ..safe_save import MastersLocked, write_beside
from ..track_numbers import keep_track_numbers
from .album_fill import CLEARED_BY_CHECK
from .base import NO_VERIFICATION, BaseStage, StageError, VerifyResult
from .normalize import _move_article_to_suffix

logger = logging.getLogger(__name__)

_COMMIT_EVERY = 50


# ── albumartist: when it must follow artist, and when it must not ─────────────
#
# albumartist has no archive column and was never written by this stage, so it
# kept whatever spelling the source file arrived with -- forever. Measured on
# the live library 2026-08-29: 1,735 of 10,588 files (16.4%) had artist and
# albumartist disagreeing. Sorting mp3tag by Album Artist makes it obvious --
# "Abba" beside "ABBA", "Ad Libs, The" beside "THE AD LIBS".
#
# The old rule repaired only one shape (leading article -> suffix), which left
# most of the 1,735 untouched. A blanket mirror is wrong too, and the
# measurement says exactly where the line falls:
#
#     292  article / punctuation convention   "THE AD LIBS" -> "Ad Libs, The"   MIRROR
#     544  collaboration credit, NO album     "50 Cent" / "50 Cent, Nate Dogg"
#                                             a loose single; the credit is
#                                             noise and the canon already
#                                             collapsed artist to the solo name MIRROR
#     359  collaboration credit, ON an album  "Art Blakey" /
#                                             "Art Blakey & The Jazz Messengers"
#                                             on "Moanin'" -- there it IS the
#                                             album's credited artist            KEEP
#     246  classical composer vs performer    "Antonio Vivaldi" /
#                                             "Anne-Sophie Mutter". Filing
#                                             classical under composer is
#                                             policy; the performer is real
#                                             information and lives nowhere else KEEP
#     181  differ ONLY by letter case         "TLC" / "Tlc" -- and here the
#                                             ARTIST is the damaged field         KEEP
#     110  unrelated                          no rule fits; a human decides       KEEP
#       3  compilation marker                 "Various Artists" / "Soundtrack"    KEEP
#
# Album context is the discriminator, and it is the one Grey ruled on
# (2026-08-29): mirror the album-less singles, keep the album credits.

_ARTICLE_SUFFIX = re.compile(r"^(.*?)[,(]\s*(?:the|a|an)\s*\)?$", re.I)
_ARTICLE_PREFIX = re.compile(r"^(?:the|a|an)\s+(.*)$", re.I)
_PUNCT = re.compile(r"[^\w\s]")
_WS = re.compile(r"\s+")

# Splitting a credit on "," is how "10,000 Maniacs" became artist "10" and how
# "Ray, Goodman & Brown" became "Ray" -- both are in the library today. A comma
# followed by digits is inside one name, not between two. "feat." needs its
# dot: a bare "feat" is Little Feat (artist_form._COLLAB).
_CREDIT_SPLIT = re.compile(
    r"\s*(?:,(?!\s*\d)|&|/|;|\bfeat\.|\bfeaturing\b|\bwith\b|\bvs\.?\b|\band\b)\s*",
    re.I,
)

# An albumartist naming an ensemble is a performer credit, not a spelling of
# the composer. Checked in addition to genre, because genre is not always set.
_ENSEMBLE = re.compile(
    r"orchestra|philharmon|symphon|ensemble|quartet|quintet|consort|academy"
    r"|camerata|chamber|baroque|choir|capella|chorale|sinfoni",
    re.I,
)

_COMPILATION_MARKERS = frozenset(
    {"various artists", "various", "va", "soundtrack", "original soundtrack", "ost"}
)


def _fold_name(name: str) -> str:
    """Reduce a name to what survives spelling: case, accents, punctuation, article.

    "Abba" / "ABBA", "AC/DC" / "Ac/dc", "Ronettes, The" / "Ronettes (the)" /
    "The Ronettes" all fold to the same string. Order matters -- the article
    has to be handled while its comma or bracket is still there, which is the
    bug that made an earlier draft of this miss "Black Eyed Peas, The".
    """
    s = unicodedata.normalize("NFKD", name)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.lower().strip()
    for _ in range(2):
        m = _ARTICLE_SUFFIX.match(s)
        if m and m.group(1).strip():
            s = m.group(1).strip()
            continue
        m = _ARTICLE_PREFIX.match(s)
        if m and m.group(1).strip():
            s = m.group(1).strip()
            continue
        break
    s = s.replace("&", " and ").replace("+", " and ")
    s = _PUNCT.sub("", s)
    return _WS.sub(" ", s).strip()


def _first_credit(name: str) -> str:
    """The lead name in a credit list. "50 Cent, Nate Dogg" -> "50 Cent"."""
    parts = [p for p in _CREDIT_SPLIT.split(name) if p and p.strip()]
    return parts[0].strip() if parts else name.strip()


def albumartist_should_follow(
    db_artist: str, file_albumartist: str, *, album: str = "", genre: str = ""
) -> bool:
    """True when albumartist should be rewritten to the canonical artist.

    Returns False for anything it is not sure about. This writes to real
    files, and a wrong mirror destroys information no other field carries.
    """
    artist = (db_artist or "").strip()
    aa = (file_albumartist or "").strip()

    # Nothing to source a value from.
    if not artist or not aa:
        return False

    # A compilation's albumartist is genuinely not the track artist.
    if _fold_name(aa) in _COMPILATION_MARKERS:
        return False

    # Classical is filed under composer by policy; albumartist holds the
    # performer, which is the only place that information exists.
    if genre.strip().lower() == "classical" or _ENSEMBLE.search(aa):
        return False

    if aa == artist:
        # Both fields hold the same string, but it may not be the spelling the
        # tag should carry: "Huey Lewis And The News" in both, where the tag
        # reads "Huey Lewis & The News" (Grey, 2026-11-26). The artist field
        # is rewritten, so albumartist must follow or the two diverge and no
        # later run corrects it. Only an and/& difference opens this door --
        # a moved article or a case-only difference is judged below.
        return ampersand(aa) != aa and tag_artist(artist) != aa

    # Same name, different spelling -- but NOT when the only difference is
    # letter case. Measured 2026-08-29: 181 such files, and in most of them
    # the albumartist is CORRECT and the artist is the damaged one, because
    # `_smart_title()` title-cased acronyms and stylized names into nonsense:
    #
    #     albumartist 'TLC'   artist 'Tlc'      albumartist 'ABBA'  artist 'Abba'
    #     albumartist 'N.W.A' artist 'N.w.a'    albumartist 'SZA'   artist 'Sza'
    #     albumartist 'Paul McCartney'          artist 'Paul Mccartney'
    #     albumartist 'k.d. lang'               artist 'K.d. Lang'
    #
    # Mirroring would copy that damage over the last correct copy of the name.
    # The artist field is what needs repairing, not albumartist -- so refuse,
    # and leave the evidence on disk. Article and punctuation conventions
    # ("THE AD LIBS" -> "Ad Libs, The") still pass: they differ by more than case.
    if _fold_name(aa) == _fold_name(artist):
        # Mirror only when an ARTICLE actually moved, and the moved form is
        # the artist. That is the one difference this project treats as a
        # convention rather than a spelling. Everything else that folds equal
        # -- "A*Teens" vs "ATeens", "1910 Fruitgum Co." vs "1910 Fruitgum Co"
        # -- would lose a character the albumartist still has.
        moved = _move_article_to_suffix(aa)
        return moved != aa and moved.lower() == artist.lower()

    # A collaboration credit. On a real album it IS the album's artist and must
    # survive; on a loose single it is a leftover the canon already resolved.
    if album:
        return False

    # The same casing trap one level down. "24kGoldn, iann dior" leads with
    # the correctly-spelled artist while the artist field holds "24kgoldn";
    # mirroring would write the damaged spelling into the one field that
    # still had it right. If the lead credit and the artist differ ONLY by
    # case, the artist is the damaged one -- refuse, as above.
    lead = _first_credit(aa)
    if lead.lower() == artist.lower() and lead != artist:
        return False

    folded = _fold_name(artist)
    return _fold_name(lead) == folded or _fold_name(_first_credit(artist)) == _fold_name(aa)


# ── Tag read/write helpers ────────────────────────────────────────────────────


def _read_tags(path: Path) -> dict[str, str]:
    """Read existing tags from file. Returns {} on failure."""
    ext = path.suffix.lower()
    try:
        if ext in (".m4a", ".alac", ".mp4"):
            from mutagen.mp4 import MP4  # type: ignore[import-untyped]

            audio: Any = MP4(str(path))
            tags: dict = audio.tags or {}

            def _g(key: str) -> str:
                v = tags.get(key, [])
                return str(v[0]) if v else ""

            # trkn is stored as [(track_num, total)] — extract the number directly.
            _trkn = tags.get("trkn", [])
            track_str = str(_trkn[0][0]) if _trkn and _trkn[0] else ""
            _disk = tags.get("disk", [])
            disc_str = str(_disk[0][0]) if _disk and _disk[0] else ""
            return {
                "artist": _g("\xa9ART"),
                "albumartist": _g("aART"),
                "sort_artist": _g("soar"),
                "sort_albumartist": _g("soaa"),
                "album": _g("\xa9alb"),
                "title": _g("\xa9nam"),
                "genre": _g("\xa9gen"),
                "year": _g("\xa9day"),
                "track": track_str,
                "disc": disc_str,
            }

        if ext == ".flac":
            from mutagen.flac import FLAC  # type: ignore[import-untyped]

            audio = FLAC(str(path))

            def _gf(key: str) -> str:
                v = audio.get(key, [])
                return v[0] if v else ""

            return {
                "artist": _gf("artist"),
                "albumartist": _gf("albumartist"),
                "sort_artist": _gf("artistsort"),
                "sort_albumartist": _gf("albumartistsort"),
                "album": _gf("album"),
                "title": _gf("title"),
                "genre": _gf("genre"),
                "year": _gf("date"),
                "track": _gf("tracknumber"),
                "disc": _gf("discnumber"),
            }

        if ext == ".mp3":
            from mutagen.easyid3 import EasyID3  # type: ignore[import-untyped]

            try:
                audio = EasyID3(str(path))
            except Exception:
                return {}

            def _gm(key: str) -> str:
                v = audio.get(key, [])
                return v[0] if v else ""

            return {
                "artist": _gm("artist"),
                "albumartist": _gm("albumartist"),
                "sort_artist": _gm("artistsort"),
                "sort_albumartist": _gm("albumartistsort"),
                "album": _gm("album"),
                "title": _gm("title"),
                "genre": _gm("genre"),
                "year": _gm("date"),
                "track": _gm("tracknumber"),
                "disc": _gm("discnumber"),
            }

    except Exception as exc:
        logger.debug("read_tags failed %s: %s", path, exc)
    return {}


def _write_tags_in_place(path: Path, changes: dict[str, str], ext: str | None = None) -> bool:
    """Write *changes* dict to file tags. Returns True on success. *ext*: the
    master's extension when *path* is a copy beside it (name.m4a.tagging)."""
    if not changes:
        return True
    ext = (ext or path.suffix).lower()
    try:
        if ext in (".m4a", ".alac", ".mp4"):
            from mutagen.mp4 import MP4  # type: ignore[import-untyped]

            audio: Any = MP4(str(path))
            if audio.tags is None:
                audio.add_tags()
            _map = {
                "artist": "\xa9ART",
                "albumartist": "aART",
                "sort_artist": "soar",
                "sort_albumartist": "soaa",
                "album": "\xa9alb",
                "title": "\xa9nam",
                "genre": "\xa9gen",
                "year": "\xa9day",
            }
            if keep_track_numbers():
                _map["track"] = "trkn"
                _map["disc"] = "disk"
            # Every field asked for must be one this branch can store. Until
            # 2026-10-03 "track" was missing here: skipped without a word, the
            # file re-saved anyway, success reported -- 1,983 masters "written"
            # on every Act 3 and never converging, each re-tagging its edition
            # copies. An unknown field is now a failure, before anything is saved.
            # "track" is unknown now too: the tagger no longer writes a track
            # number (Grey, 2026-11-27), so a caller asking for one is told.
            unknown = [f for f in changes if f not in _map]
            if unknown:
                logger.warning("write_tags %s: cannot store %s in MP4", path, unknown)
                return False
            for field, val in changes.items():
                if field in ("track", "disc"):
                    # trkn / disk hold [(number, total)], not a string.
                    _key = _map[field]
                    if val == "":
                        audio.tags.pop(_key, None)
                    else:
                        try:
                            _num = int(str(val).split("/")[0].strip())
                        except ValueError:
                            _num = 0
                        if _num > 0:
                            audio[_key] = [(_num, 0)]
                    continue
                if val == "":
                    audio.tags.pop(_map[field], None)  # "" removes the tag
                else:
                    audio[_map[field]] = [val]
            audio.save()
            return True

        if ext == ".flac":
            from mutagen.flac import FLAC  # type: ignore[import-untyped]

            audio = FLAC(str(path))
            _map_f = {
                "artist": "artist",
                "albumartist": "albumartist",
                "sort_artist": "artistsort",
                "sort_albumartist": "albumartistsort",
                "album": "album",
                "title": "title",
                "genre": "genre",
                "year": "date",
            }
            if keep_track_numbers():
                _map_f["track"] = "tracknumber"
                _map_f["disc"] = "discnumber"
            # As the MP4 branch: a field this format cannot store is a
            # failure, not a silent skip with success reported (review of
            # slice A: sort_artist was dropped here, so FLAC and MP3 masters
            # never converged).
            unknown = [f for f in changes if f not in _map_f]
            if unknown:
                logger.warning("write_tags %s: cannot store %s", path, unknown)
                return False
            for field, val in changes.items():
                key = _map_f[field]
                if val == "":
                    audio.pop(key, None)  # "" removes the tag
                else:
                    audio[key] = [val]
            audio.save()
            return True

        if ext == ".mp3":
            from mutagen.easyid3 import EasyID3  # type: ignore[import-untyped]

            try:
                audio = EasyID3(str(path))
            except Exception:
                from mutagen.id3 import ID3  # type: ignore[import-untyped]

                audio = ID3()
            _map_m = {
                "artist": "artist",
                "albumartist": "albumartist",
                "sort_artist": "artistsort",
                "sort_albumartist": "albumartistsort",
                "album": "album",
                "title": "title",
                "genre": "genre",
                "year": "date",
            }
            if keep_track_numbers():
                _map_m["track"] = "tracknumber"
                _map_m["disc"] = "discnumber"
            # As the MP4 branch: a field this format cannot store is a
            # failure, not a silent skip with success reported (review of
            # slice A: sort_artist was dropped here, so FLAC and MP3 masters
            # never converged).
            unknown = [f for f in changes if f not in _map_m]
            if unknown:
                logger.warning("write_tags %s: cannot store %s", path, unknown)
                return False
            for field, val in changes.items():
                key = _map_m[field]
                if val == "":
                    audio.pop(key, None)  # "" removes the tag
                else:
                    audio[key] = [val]
            audio.save(str(path))
            return True

    except Exception as exc:
        logger.warning("write_tags failed %s: %s", path, exc)
        return False

    # Unsupported format: a skip is not a write. Returning True here counted
    # the master as tagged, logged TAGGER_WRITE and sealed it verified while
    # the file was unchanged (audit M9).
    logger.warning("write_tags %s: cannot write tags to unsupported format %s", path, ext)
    return False


# ── Tagger Stage ──────────────────────────────────────────────────────────────


class TaggerStage(BaseStage):
    """
    Write normalised metadata from the DB archive back to file tags.

    Only changes fields that genuinely differ — no-op writes are skipped.
    The stage never modifies the audio stream.
    """

    @classmethod
    def plan_candidates(cls, conn, cfg) -> tuple[int, str]:
        """Rows this stage would act on. Read-only; see planner.py."""
        scope = scope_sql(conn)
        n = conn.execute(
            f"SELECT COUNT(*) FROM archive WHERE status='CATALOGUED'{scope}"
        ).fetchone()[0]
        what = "catalogued files whose tags would be checked"
        if scope:
            what = "files in the --only-file batch whose tags would be checked"
        return int(n), what

    NAME = "tagger"

    def validate(self, ctx: RunContext) -> None:
        try:
            import mutagen  # noqa: F401
        except ImportError:
            raise StageError("mutagen not installed — run: pip install mutagen") from None

    # ── helpers ───────────────────────────────────────────────────────────────

    def _get_pending(self, ctx: RunContext) -> list[dict]:
        # album_verified_at belongs to album-fill and may not exist yet.
        cols = {r[1] for r in ctx.conn.execute("PRAGMA table_info(archive)")}
        verified = ", album_verified_at" if "album_verified_at" in cols else ""
        numbers = (
            ", mb_track_number, mb_disc_number"
            if {"mb_track_number", "mb_disc_number"} <= cols
            else ""
        )
        # --only-file: a batch writes the rows it named, not the library.
        scope = scope_sql(ctx)
        rows = ctx.conn.execute(
            f"""
            SELECT file_path, artist, album, title, genre, year, track{verified}{numbers}
              FROM archive
             WHERE status = 'CATALOGUED'{scope}
             ORDER BY artist, album, track
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def _compute_changes(self, db_row: dict, file_tags: dict[str, str]) -> dict[str, str]:
        """Return only the fields that need updating."""
        changes: dict[str, str] = {}
        # `artist` is deliberately NOT in this map. It is the one field whose
        # tag value is not the column value: the row holds the sort form
        # ("Stooges, The") and the tag must hold the natural form ("The
        # Stooges") -- see the block below and artist_form.py for why.
        #
        # It was in this map until 2026-09-06, and the two rules fought. The
        # generic rule queued the SORT form whenever the tag differed from
        # the column, which is permanently true of a CORRECTLY tagged file;
        # the block below only overrode that when the natural form differed
        # from the tag, which is exactly when it does not. So a correct file
        # had its artist tag overwritten with the sort form, the next run put
        # the natural form back, and the run after that undid it again --
        # 3,161 of 16,286 files alternating between the two spellings on
        # every pass, forever. Four consecutive runs reported 3,997, 3,161,
        # 3,161, 3,161 changes and the library never converged.
        #
        # The damage was not just churn: on any run that ended with the sort
        # form written, those files carried the exact spelling that
        # artist_form.py exists to keep OUT of the artist tag -- the one
        # MusicBrainz has never matched (0 of 2,158 hits).
        # `track` is deliberately NOT in this map (Grey, 2026-11-27: "Strip
        # them, and have tagger stop writing them back"). It was added on
        # 2026-10-03 at his request ("Track numbers please return"), and that
        # is reversed now: 1,402 catalogue rows carry a track number, the
        # tagger put it into the file on every pass, and a strip was undone by
        # the next run. Leaving it here would keep the numbers coming back.
        field_map = {
            "album": "album",
            "title": "title",
            "genre": "genre",
            "year": "year",
        }
        for db_field, tag_field in field_map.items():
            db_val = str(db_row.get(db_field) or "").strip()
            file_val = str(file_tags.get(tag_field) or "").strip()
            if db_val and db_val != file_val:
                changes[db_field] = db_val

        # Track and disc numbers: stripped by default (Grey, 2026-11-27).
        # Only when setup says to keep them, and only numbers MusicBrainz
        # supplied (mb_*), never the old export ids in the `track` column.
        if keep_track_numbers():
            for db_field, tag_field in (
                ("mb_track_number", "track"),
                ("mb_disc_number", "disc"),
            ):
                db_val = str(db_row.get(db_field) or "").strip()
                file_val = str(file_tags.get(tag_field) or "").strip()
                if db_val and db_val != file_val:
                    changes[tag_field] = db_val

        # A playlist's name in the ALBUM tag is a source-folder artefact, not an
        # album (Grey, 2026-10-03). Act 1 no longer lets one into the catalogue;
        # where the catalogue has no album, the leftover tag is removed so it
        # cannot come back on a rebuild from the files. A real album is never
        # touched, and the catalogue's album, when there is one, wins above.
        if not str(db_row.get("album") or "").strip() and is_playlist_album(file_tags.get("album")):
            changes["album"] = ""
        # The same for an album the arrival check cleared (album-fill): left in
        # the tag, a rebuild from the files would bring it back (Codex review of
        # #229). The organize that follows files the song as Unsorted.
        if (
            not str(db_row.get("album") or "").strip()
            and str(db_row.get("album_verified_at") or "").startswith(CLEARED_BY_CHECK)
            and str(file_tags.get("album") or "").strip()
        ):
            changes["album"] = ""

        # ── the two forms of the artist name ──────────────────────────────
        #
        # The database stores the sort form ("Stooges, The"), inherited from
        # ORPHEUS so that a folder listing sorts under S. That string was
        # also going into the `artist` TAG, which is the field every external
        # service reads -- and MusicBrainz has never heard of "Stooges, The".
        # Measured 2026-08-29: 376 of 839 cached misses were in that form,
        # and 0 of 2,158 hits were.
        #
        # So the two jobs get two fields. `soar`/`soaa` are the standard sort
        # atoms; iTunes, Plex and mp3tag all honour them, and nothing in this
        # project had ever written one. The path keeps the sort form too --
        # see organize.py, which derives it independently of the tag.
        db_artist = str(db_row.get("artist") or "").strip()
        if db_artist:
            natural = tag_artist(db_artist)
            if natural != str(file_tags.get("artist") or "").strip():
                changes["artist"] = natural

            # Only when the two forms actually differ. Writing a sort tag
            # identical to the artist is noise on every file without an
            # article, and would rewrite the whole library to say nothing.
            if has_article(db_artist):
                sort = sort_form(db_artist)
                if sort != str(file_tags.get("sort_artist") or "").strip():
                    changes["sort_artist"] = sort

        file_aa = str(file_tags.get("albumartist") or "").strip()
        album = str(db_row.get("album") or file_tags.get("album") or "").strip()
        genre = str(db_row.get("genre") or file_tags.get("genre") or "").strip()
        if albumartist_should_follow(db_artist, file_aa, album=album, genre=genre):
            # Mirror only the fields that would actually change. The decision
            # above is "should albumartist follow the artist"; it answers yes
            # whenever the file holds an article variant, including the case
            # where the variant it holds is already the natural form we would
            # write. Emitting the value regardless meant 3,161 files were
            # rewritten with their own contents on every run (measured
            # 2026-09-06) and counted as changes, so the stage could never
            # reach a steady state and its own change count meant nothing.
            #
            # The test must stay on _compute_changes rather than on the
            # predicate: the predicate is still right to say "yes, follow",
            # and it is this layer's job not to write what is already there.
            natural = tag_artist(db_artist)
            if natural != file_aa:
                changes["albumartist"] = natural
            if has_article(db_artist):
                sort_aa = sort_form(db_artist)
                if sort_aa != str(file_tags.get("sort_albumartist") or "").strip():
                    changes["sort_albumartist"] = sort_aa

        return changes

    # ── run ───────────────────────────────────────────────────────────────────

    def verify_effect(self, ctx: RunContext, result: StageResult) -> VerifyResult:
        """A file this stage says it tagged must actually carry those tags.

        Tagger is the same shape as AlbumArt, which on 2026-08-31 reported
        "changed=10549 ✓verified" while every single embed failed: it wrote
        through a library, counted its own intentions, and nothing read the
        file back. mutagen's save() can fail silently on a read-only file,
        a format it will not serialise, or a container it half-understands,
        and the row would still be counted as changed.

        So the read-back goes through ffprobe, NOT mutagen -- deliberately
        a different reader from the writer. Confirming a write with the
        same library that made it proves the library is self-consistent,
        not that anything landed on disk.

        Samples the rows this run actually wrote, rather than re-probing
        the library: the fault being caught is wholesale failure, not one
        awkward file.
        """
        from .scholar import ProbeError, _extract_meta, _probe

        rows = ctx.conn.execute(
            """
            SELECT a.file_path, a.artist, a.title
              FROM archive a
              JOIN events e ON e.file_path = a.file_path
             WHERE e.event_type = 'TAGGER_WRITE' AND e.run_id = ?
             ORDER BY e.id DESC LIMIT 8
            """,
            (ctx.run_id,),
        ).fetchall()
        if not rows:
            return []

        problems: list[str] = []
        checked = 0
        for r in rows:
            path = Path(r["file_path"])
            if not path.is_file():
                problems.append(f"tagged file is gone: {path.name}")
                continue
            try:
                meta = _extract_meta(_probe(path))
            except (ProbeError, OSError) as exc:
                # An unreadable file is not a tagging failure; say so rather
                # than converting a probe problem into a false alarm.
                logger.warning("[tagger] cannot re-probe %s: %s", path.name, exc)
                continue
            checked += 1
            for field in ("artist", "title"):
                want = (r[field] or "").strip()
                # A missing tag is as much a failure as a wrong one: the read-back
                # exists to catch writes that did not land (audit M9).
                # The artist TAG is deliberately the natural form -- run()
                # writes natural_form() and puts the sort form in `soar`, for
                # the MusicBrainz reason documented there. Comparing the tag
                # against the row's sort form therefore reported every single
                # article artist as unverified: measured 2026-09-06, 3,161 of
                # 16,286 files, every run, for a library that was correct on
                # disk the whole time. A check that is permanently red is a
                # check nobody reads, and this one exists to catch the
                # AlbumArt failure where 10,549 writes silently did nothing.
                if field == "artist":
                    want = tag_artist(want)
                got = (meta.get(field) or "").strip()
                if want and (not got or want.casefold() != got.casefold()):
                    problems.append(f"{path.name}: {field} on disk is {got!r}, row says {want!r}")
        if not checked and not problems:
            return NO_VERIFICATION
        return problems

    def run(self, ctx: RunContext) -> StageResult:
        result = self._make_result(dry_run=False)
        pending = self._get_pending(ctx)

        total = len(pending)
        result.notes.append(f"catalogued files: {total}")

        changed_count = 0
        skip_count = 0
        error_count = 0
        locked_count = 0
        locked_reason = ""

        for i, row in enumerate(pending, 1):
            fp = row["file_path"]
            path = Path(fp)

            if not path.exists():
                result.files_skipped += 1
                skip_count += 1
                continue

            file_tags = _read_tags(path)
            changes = self._compute_changes(row, file_tags)

            result.files_processed += 1

            if not changes:
                result.files_skipped += 1
                skip_count += 1
                continue

            try:
                ok = _write_tags(path, changes)
            except MastersLocked as exc:
                # A master in a locked archive (+i) cannot be changed. That is
                # the archive's protection, not a fault: skip it, report it,
                # and go on with the rest of the library. Before 2026-12-26
                # this stopped the stage at file 5,150 of 15,108.
                result.files_skipped += 1
                locked_count += 1
                if not locked_reason:
                    locked_reason = str(exc)
                logger.info("tagger: skipped locked master %s", path.name)
            else:
                if ok:
                    result.files_changed += 1
                    changed_count += 1
                    ctx.log_event(
                        "TAGGER_WRITE",
                        file_path=fp,
                        new_value=str(changes),
                        stage="tagger",
                    )
                else:
                    result.files_errored += 1
                    error_count += 1

            if i % _COMMIT_EVERY == 0:
                ctx.conn.commit()
                logger.info("tagger: checkpoint %d/%d", i, total)

        ctx.conn.commit()

        result.notes.append(f"  tags written  : {changed_count}")
        result.notes.append(f"  already clean : {skip_count}")
        if locked_count:
            result.notes.append(f"  locked (+i)   : {locked_count} (skipped, file unchanged)")
            if locked_reason:
                result.notes.append(f"    reason: {locked_reason}")
        if error_count:
            result.notes.append(f"  errors        : {error_count}")
            result.success = False

        ctx.record_stage(result)
        return result

    # ── dry_run ───────────────────────────────────────────────────────────────

    def dry_run(self, ctx: RunContext) -> StageResult:
        result = self._make_result(dry_run=True)
        pending = self._get_pending(ctx)

        total = len(pending)
        would_change = 0
        would_skip = 0

        for row in pending:
            path = Path(row["file_path"])
            if not path.exists():
                would_skip += 1
                continue
            file_tags = _read_tags(path)
            changes = self._compute_changes(row, file_tags)
            if changes:
                would_change += 1
            else:
                would_skip += 1

        result.files_processed = total
        result.files_changed = would_change
        result.files_skipped = would_skip
        result.notes.append(f"[DRY RUN] would update {would_change} file(s)")
        result.notes.append(f"  already clean : {would_skip}")

        ctx.record_stage(result)
        return result


def _write_tags(path: Path, changes: dict[str, str]) -> bool:
    """_write_tags_in_place, run on a copy beside the master that replaces it only
    once written and checked (musaeus.safe_save.write_beside): saved in place,
    a kill or full disk mid-save damaged the master (review of slice A)."""
    if not changes or path.suffix.lower() not in (".m4a", ".alac", ".mp4", ".flac", ".mp3"):
        return _write_tags_in_place(path, changes)  # nothing to write: no copy
    # The master's extension, not the copy's (.tagging): the format is chosen
    # from it, and a copy read as "unsupported" was reported written.
    return write_beside(
        path, lambda tmp: _write_tags_in_place(tmp, changes, ext=path.suffix), failed=False
    )
