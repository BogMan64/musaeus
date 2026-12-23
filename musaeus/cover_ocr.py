#!/usr/bin/env python3
"""
MUSAEUS — cover-art OCR for albumless tracks.

Reads the embedded cover of each CATALOGUED row with no album name and
reports the readable text OCR finds. Read-only: it opens no audio file for
writing, never changes the catalogue, and writes no report file (the report
goes to stdout, as text or JSON).

"Albumless" uses the shared album-name rule (`album_rules.NO_ALBUM_SQL`): an
empty album name, a playlist name standing in for an album, or a whole-name
placeholder ("Unknown", "Unknown Album"). That is the same rule the album-name
proposal script uses.

The OCR engine is optional (`rapidocr-onnxruntime`, the `ocr` extra). It is
imported only when a scan has rows to read, so the rest of MUSAEUS works
without it. Tests can pass a stand-in engine; the real one is wrapped by
`default_engine()`.
"""

from __future__ import annotations

import base64
import io
import json
import re
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus
from urllib.request import Request, urlopen

from .album_rules import NO_ALBUM_SQL, register_album_rules
from .art_quality import image_dimensions
from .artist_form import comparison_key, natural_form
from .brackets import base_title
from .fuzzy import normalize
from .net import user_agent
from .network_policy import NetworkDenied
from .network_policy import check as _network_check

#: OCR lines below this confidence are dropped as unreadable.
MIN_SCORE = 0.5

#: A small cover is upscaled to at least this long edge before OCR, as the
#: earlier audit did: 500-640 px covers read poorly at their native size.
OCR_MIN_EDGE_PX = 700

INSTALL_HINT = 'pip install -e ".[ocr]"'

#: MusicBrainz asks for no more than one request a second.
MB_MIN_GAP_S = 1.1
_MB_RELEASE_URL = "https://musicbrainz.org/ws/2/release/?"
_last_mb_call = 0.0

#: A cover line that cannot be an album title on its own: a bare year, a disc
#: or track marker, punctuation only.
_NOT_ALBUM_TEXT = re.compile(
    r"^(?:\d{1,4}|(?:cd|disc|track|side)\s*\d+|\d+\s*/\s*\d+|[^a-z0-9]+)$", re.IGNORECASE
)

# Row statuses.
STATUS_TEXT = "text"
STATUS_NO_TEXT = "no_text"
STATUS_NO_COVER = "no_cover"
STATUS_MISSING = "missing"
STATUS_ERROR = "error"

#: An engine takes the cover image bytes and returns (text, score) pairs.
OcrEngine = Callable[[bytes], Sequence[tuple[str, float]]]


class OcrUnavailable(RuntimeError):
    """The optional OCR engine is not installed or could not start."""


@dataclass(frozen=True)
class OcrLine:
    """One line of readable cover text."""

    text: str
    score: float

    def as_dict(self) -> dict[str, Any]:
        return {"text": self.text, "score": round(self.score, 3)}


@dataclass
class CoverOcrRow:
    """What OCR found on one albumless track's embedded cover."""

    id: int
    artist: str
    title: str
    file_path: str
    status: str = STATUS_NO_COVER
    cover_bytes: int = 0
    cover_width: int | None = None
    cover_height: int | None = None
    lines: list[OcrLine] = field(default_factory=list)
    artist_seen: bool = False
    title_seen: bool = False
    note: str = ""
    #: Album names a lookup service matched to the cover text (proposals only).
    album_proposals: list[dict[str, str]] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join(line.text for line in self.lines)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "artist": self.artist,
            "title": self.title,
            "file_path": self.file_path,
            "status": self.status,
            "cover_bytes": self.cover_bytes,
            "cover_width": self.cover_width,
            "cover_height": self.cover_height,
            "lines": [line.as_dict() for line in self.lines],
            "text": self.text,
            "artist_seen": self.artist_seen,
            "title_seen": self.title_seen,
            "note": self.note,
            "album_proposals": list(self.album_proposals),
        }


@dataclass
class CoverOcrReport:
    """The complete read-only report for the albumless rows."""

    rows: list[CoverOcrRow]
    min_score: float = MIN_SCORE

    def summary(self) -> dict[str, int]:
        counts = dict.fromkeys(
            (STATUS_TEXT, STATUS_NO_TEXT, STATUS_NO_COVER, STATUS_MISSING, STATUS_ERROR), 0
        )
        for row in self.rows:
            counts[row.status] = counts.get(row.status, 0) + 1
        return {
            "total": len(self.rows),
            "with_cover": counts[STATUS_TEXT] + counts[STATUS_NO_TEXT],
            "with_text": counts[STATUS_TEXT],
            "no_text": counts[STATUS_NO_TEXT],
            "no_cover": counts[STATUS_NO_COVER],
            "missing": counts[STATUS_MISSING],
            "error": counts[STATUS_ERROR],
            "artist_seen": sum(1 for row in self.rows if row.artist_seen),
            "title_seen": sum(1 for row in self.rows if row.title_seen),
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "read_only": True,
            "min_score": self.min_score,
            "summary": self.summary(),
            "tracks": [row.as_dict() for row in self.rows],
        }

    def render_json(self) -> str:
        return json.dumps(self.as_dict(), indent=2, ensure_ascii=False)

    def render(self) -> str:
        summary = self.summary()
        extra = ""
        if summary["no_cover"]:
            extra += f", {summary['no_cover']} without cover art"
        if summary["missing"]:
            extra += f", {summary['missing']} missing file(s)"
        if summary["error"]:
            extra += f", {summary['error']} error(s)"
        lines = [
            "MUSAEUS — cover-art OCR for albumless tracks (read-only)",
            "",
            f"  {summary['total']} albumless track(s): {summary['with_cover']} with cover art, "
            f"{summary['with_text']} with readable text, "
            f"{summary['no_text']} with no readable text{extra}",
            f"  OCR confidence floor: {self.min_score:.2f}",
            f"  Artist seen in text: {summary['artist_seen']}   "
            f"Title seen in text: {summary['title_seen']}",
        ]
        if not self.rows:
            lines.extend(["", "  No albumless tracks."])
            return "\n".join(lines)
        for row in self.rows:
            lines.append("")
            artist = row.artist or "(no artist)"
            title = row.title or "(no title)"
            lines.append(f"  [{row.id}] {artist} — {title}")
            if row.status == STATUS_MISSING:
                lines.append(f"    file not found on disk: {row.file_path}")
            elif row.status == STATUS_ERROR:
                lines.append(f"    error: {row.note}")
            elif row.status == STATUS_NO_COVER:
                lines.append("    no embedded cover art")
            else:
                dims = f"{row.cover_width}x{row.cover_height}, " if row.cover_width else ""
                lines.append(f"    cover: {dims}{row.cover_bytes:,} bytes")
                if row.status == STATUS_NO_TEXT:
                    lines.append("    no readable text")
                else:
                    lines.append("    cover text:")
                    for line in row.lines:
                        lines.append(f"      {line.text}")
                    lines.append(
                        f"    artist in text: {'yes' if row.artist_seen else 'no'}"
                        f"   title in text: {'yes' if row.title_seen else 'no'}"
                    )
            for proposal in row.album_proposals:
                year = f" ({proposal['year']})" if proposal["year"] else ""
                lines.append(
                    f"    proposed album: {proposal['album']}{year}"
                    f"  [from cover text: {proposal['cover_text']}]"
                )
        return "\n".join(lines)


#: Ways one artist tag names more than one act.
_ARTIST_SPLIT = re.compile(
    r"\s*(?:,|;|/|&|\bfeat\.?\b|\bft\.?\b|\bfeaturing\b|\bwith\b)\s*", re.IGNORECASE
)


def text_mentions(ocr_text: str, name: str) -> bool:
    """True when any part of *name* appears as words in *ocr_text*.

    Matching is token-bounded first, so "The Who" does not match "whole" and
    "The Sweet" does not match "Sweetener". A multi-word name may also match
    when OCR runs its words together ("AWORLDWITHOUTLOVE" carries "A World
    Without Love"). Composite artist tags are checked one act at a time, so
    "Peter, Paul & Mary" matches a cover that carries only one of the names.
    """
    normalized_ocr = normalize(ocr_text)
    folded_ocr = normalized_ocr.replace(" ", "")
    if not folded_ocr or not normalize(name):
        return False
    parts = [part.strip() for part in _ARTIST_SPLIT.split(name or "") if part.strip()]
    for part in parts or [name]:
        phrase = normalize(part)
        if not phrase:
            continue
        pattern = rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])"
        if re.search(pattern, normalized_ocr):
            return True
        joined = phrase.replace(" ", "")
        if " " in phrase and len(joined) >= 3 and joined in folded_ocr:
            return True
    return False


def _title_seen(ocr_text: str, title: str) -> bool:
    return text_mentions(ocr_text, title) or text_mentions(ocr_text, base_title(title))


def _prepare_image(data: bytes) -> bytes:
    """Upscale a small cover in memory; return the original bytes on failure."""
    try:
        from PIL import Image
    except ImportError:
        return data
    try:
        with Image.open(io.BytesIO(data)) as img:
            rgb = img.convert("RGB")
            width, height = rgb.size
            shortest = min(width, height)
            if shortest < OCR_MIN_EDGE_PX:
                scale = max(1, (OCR_MIN_EDGE_PX + shortest - 1) // shortest)
                try:
                    resample = Image.Resampling.LANCZOS
                except AttributeError:
                    resample = Image.LANCZOS  # type: ignore[attr-defined]
                rgb = rgb.resize((width * scale, height * scale), resample)
            out = io.BytesIO()
            rgb.save(out, format="PNG")
            return out.getvalue()
    except Exception:  # noqa: BLE001 -- the OCR engine reports the bad image
        return data


def default_engine() -> OcrEngine:
    """The real OCR engine (RapidOCR), loaded on demand.

    Raises OcrUnavailable when the optional package is not installed or its
    model does not start, with the command that fixes it.
    """
    try:
        from rapidocr_onnxruntime import RapidOCR
    except Exception as exc:  # noqa: BLE001 -- report any broken optional install cleanly
        state = "is not installed" if isinstance(exc, ImportError) else f"failed to import: {exc}"
        raise OcrUnavailable(
            f"cover-art OCR needs the optional package rapidocr-onnxruntime, which {state}. "
            f"Install it with: {INSTALL_HINT} (or: pip install rapidocr-onnxruntime)"
        ) from exc
    try:
        reader = RapidOCR()
    except Exception as exc:  # noqa: BLE001 -- report start-up failure plainly
        raise OcrUnavailable(f"cover-art OCR engine could not start: {exc}") from exc

    def recognize(image: bytes) -> list[tuple[str, float]]:
        raw, _elapsed = reader(_prepare_image(image))
        found: list[tuple[str, float]] = []
        for item in raw or []:
            try:
                _box, text, score = item
            except (TypeError, ValueError):
                continue
            if str(text or "").strip():
                found.append((str(text), float(score)))
        return found

    return recognize


def embedded_art(path: str | Path) -> bytes | None:
    """The first embedded cover image in *path*, or None when there is none.

    Reads only. An unreadable file raises and the scanner records it per row.
    """
    from mutagen import File as MutagenFile

    audio = MutagenFile(str(path))
    if audio is None:
        return None
    pictures = getattr(audio, "pictures", None)
    if pictures:
        data = getattr(pictures[0], "data", pictures[0])
        if data:
            return bytes(data)
    tags = getattr(audio, "tags", None)
    if tags is None:
        return None
    try:
        covr = tags.get("covr")
    except Exception:  # noqa: BLE001 -- a tag map without covr is simply no art
        covr = None
    if covr:
        return bytes(covr[0])
    getall = getattr(tags, "getall", None)
    if callable(getall):
        try:
            apics = getall("APIC")
        except Exception:  # noqa: BLE001 -- format has no APIC frames
            apics = []
        if apics:
            data = getattr(apics[0], "data", None)
            if data:
                return bytes(data)
    for key in ("metadata_block_picture", "METADATA_BLOCK_PICTURE"):
        try:
            raw = tags.get(key)
        except Exception:  # noqa: BLE001 -- format does not take this key
            raw = None
        if raw:
            try:
                from mutagen.flac import Picture

                return bytes(Picture(base64.b64decode(raw[0])).data)
            except Exception:  # noqa: BLE001 -- a broken picture block is no art
                return None
    return None


def _clean_lines(raw: Any, min_score: float) -> list[OcrLine]:
    lines: list[OcrLine] = []
    for item in raw or []:
        if isinstance(item, OcrLine):
            text_value, score_value = item.text, item.score
        else:
            try:
                text_value, score_value = item[0], item[1]
            except (TypeError, IndexError, KeyError):
                continue
        text = re.sub(r"\s+", " ", str(text_value or "")).strip()
        if not text:
            continue
        try:
            score = float(score_value)
        except (TypeError, ValueError):
            continue
        if score >= min_score:
            lines.append(OcrLine(text=text, score=score))
    return lines


def albumless_rows(
    conn: sqlite3.Connection,
    *,
    limit: int = 0,
    ids: Sequence[int] | None = None,
) -> list[sqlite3.Row]:
    """CATALOGUED rows with no album name, using the shared album rule."""
    register_album_rules(conn)
    sql = (
        "SELECT id, COALESCE(artist, '') AS artist, COALESCE(title, '') AS title, "
        "COALESCE(file_path, '') AS file_path "
        "FROM archive WHERE status = 'CATALOGUED' AND " + NO_ALBUM_SQL
    )
    params: list[Any] = []
    if ids:
        marks = ",".join("?" for _ in ids)
        sql += f" AND id IN ({marks})"
        params.extend(int(i) for i in ids)
    sql += " ORDER BY artist, title, id"
    if limit and limit > 0:
        sql += " LIMIT ?"
        params.append(int(limit))
    return list(conn.execute(sql, params).fetchall())


def _scan_row(row: sqlite3.Row, ocr: OcrEngine | None, min_score: float) -> CoverOcrRow:
    item = CoverOcrRow(
        id=int(row["id"]),
        artist=str(row["artist"] or ""),
        title=str(row["title"] or ""),
        file_path=str(row["file_path"] or ""),
    )
    path = Path(item.file_path) if item.file_path else None
    if path is None or not path.is_file():
        item.status = STATUS_MISSING
        item.note = "file not found on disk"
        return item
    try:
        data = embedded_art(path)
    except Exception as exc:  # noqa: BLE001 -- report per row, keep scanning
        item.status = STATUS_ERROR
        item.note = f"could not read cover: {type(exc).__name__}: {exc}"
        return item
    if not data:
        item.status = STATUS_NO_COVER
        return item
    item.cover_bytes = len(data)
    dims = image_dimensions(data)
    if dims:
        item.cover_width, item.cover_height = dims
    try:
        raw_lines = ocr(data) if ocr is not None else []
    except Exception as exc:  # noqa: BLE001 -- report per row, keep scanning
        item.status = STATUS_ERROR
        item.note = f"OCR failed: {type(exc).__name__}: {exc}"
        return item
    item.lines = _clean_lines(raw_lines, min_score)
    if not item.lines:
        item.status = STATUS_NO_TEXT
        return item
    item.status = STATUS_TEXT
    item.artist_seen = text_mentions(item.text, item.artist)
    item.title_seen = _title_seen(item.text, item.title)
    return item


def scan_albumless(
    conn: sqlite3.Connection,
    *,
    engine: OcrEngine | None = None,
    limit: int = 0,
    ids: Sequence[int] | None = None,
    min_score: float = MIN_SCORE,
) -> CoverOcrReport:
    """OCR the embedded covers of albumless tracks. Read-only.

    *engine* exists so tests can supply deterministic OCR text; when omitted
    the real RapidOCR engine is loaded, and OcrUnavailable is raised if it is
    not installed. One unreadable file or failed OCR does not stop the scan:
    that row carries an error status and the report continues.
    """
    if not 0.0 <= min_score <= 1.0:
        raise ValueError("min_score must be between 0 and 1")
    rows = albumless_rows(conn, limit=limit, ids=ids)
    ocr = engine
    if rows and ocr is None:
        ocr = default_engine()
    return CoverOcrReport(
        rows=[_scan_row(row, ocr, min_score) for row in rows], min_score=min_score
    )


# ── Album proposals from the cover text ─────────────────────────────────────


def album_text_candidates(
    text_lines: Sequence[str], artist: str, title: str, *, limit: int = 6
) -> list[str]:
    """OCR lines that could name the album, in reading order.

    Drops a line that only repeats the artist or the song title, a bare year
    or track marker, and anything shorter than three characters. A line that
    contains the artist name as part of a longer title is kept: an album
    called "The Best of The Bangles" is the answer, not noise.
    """
    drop = (
        {
            normalize(artist),
            normalize(natural_form(artist or "")),
            normalize(title),
            normalize(base_title(title)),
        }
        - {""}
    )
    out: list[str] = []
    seen: set[str] = set()
    for raw in text_lines:
        line = re.sub(r"\s+", " ", str(raw or "")).strip(" .-–—|")
        key = normalize(line)
        if len(line) < 3 or not key or _NOT_ALBUM_TEXT.match(line) or key in drop or key in seen:
            continue
        seen.add(key)
        out.append(line)
        if len(out) >= limit:
            break
    return out


def _mb_release_search(artist: str, text: str) -> list[tuple[str, str]]:
    """MusicBrainz release search: (album title, date) for *text* by *artist*.

    Only releases crediting our artist are kept; the service's own relevance
    score is not trusted. Raises on a network or decode failure.
    """
    global _last_mb_call
    artist_q = natural_form(artist or "")
    if not artist_q or not text.strip():
        return []
    query = f'release:"{text.strip()}" AND artist:"{artist_q}"'
    url = _MB_RELEASE_URL + "query=" + quote_plus(query) + "&fmt=json&limit=5"
    _network_check(url)
    gap = MB_MIN_GAP_S - (time.monotonic() - _last_mb_call)
    if gap > 0:
        time.sleep(gap)
    req = Request(url, headers={"User-Agent": user_agent()})
    with urlopen(req, timeout=30) as resp:  # noqa: S310 -- fixed https URL, checked above
        data = json.load(resp)
    _last_mb_call = time.monotonic()
    want = comparison_key(artist)
    found: list[tuple[str, str]] = []
    for release in data.get("releases") or []:
        album = str(release.get("title") or "").strip()
        if not album:
            continue
        credits = [
            str(credit.get("name") or (credit.get("artist") or {}).get("name") or "")
            for credit in release.get("artist-credit") or []
        ]
        if want not in {comparison_key(c) for c in credits if c}:
            continue
        found.append((album, str(release.get("date") or "")))
    return found


def propose_albums(
    report: CoverOcrReport, search: Callable[[str, str], Sequence[tuple[str, str]]] | None = None
) -> CoverOcrReport:
    """Match the album-like cover text of each row against a lookup service.

    Proposals only: the catalogue, the files and the report's other fields are
    never changed by a lookup. *search(artist, text)* returns (album, date)
    pairs; the default asks MusicBrainz through the network gateway. A failed
    lookup is reported in the row's note and never recorded as "no album".
    A gateway refusal (NetworkDenied) is NOT swallowed: it stops the run and
    reaches the caller, because a refused lookup is a policy answer, not a
    missing album.
    """
    ask = search if search is not None else _mb_release_search
    for row in report.rows:
        if row.status != STATUS_TEXT:
            continue
        candidates = album_text_candidates(
            [line.text for line in row.lines], row.artist, row.title
        )
        found: dict[str, dict[str, str]] = {}
        for text in candidates:
            try:
                answers = ask(row.artist, text)
            except NetworkDenied:
                raise
            except Exception as exc:  # noqa: BLE001 -- one failed row, keep going
                row.note = f"album lookup failed: {type(exc).__name__}: {exc}"
                break
            for album, date in answers:
                album = str(album or "").strip()
                if not album:
                    continue
                year = str(date or "")[:4]
                year = year if year.isdigit() else ""
                key = normalize(album)
                current = found.get(key)
                if current is None:
                    found[key] = {
                        "album": album,
                        "year": year,
                        "source": "musicbrainz",
                        "cover_text": text,
                    }
                elif year and (not current["year"] or year < current["year"]):
                    # Earliest release date wins, as album_fill does.
                    current["year"] = year
                    current["cover_text"] = text
        row.album_proposals = sorted(
            found.values(), key=lambda p: (p["year"] or "9999", p["album"].lower())
        )
    return report


def album_from_cover(
    file_path: str | Path,
    artist: str,
    title: str,
    *,
    engine: OcrEngine | None = None,
    search: Callable[[str, str], Sequence[tuple[str, str]]] | None = None,
) -> tuple[str | None, str]:
    """One album name for a file from its embedded cover, or (None, reason).

    OCR reads the cover and the album-like lines are asked of MusicBrainz.
    Only a release crediting this artist is returned, and the earliest year
    wins, as album_fill does. A missing cover, missing OCR engine or
    unreadable file returns None with the reason so the caller keeps its
    other sources. A gateway refusal (NetworkDenied) is raised, never hidden.
    """
    path = Path(file_path)
    if not path.is_file():
        return None, "file not found for cover OCR"
    try:
        data = embedded_art(path)
    except Exception as exc:  # noqa: BLE001 -- report the reason, keep going
        return None, f"could not read cover: {type(exc).__name__}"
    if not data:
        return None, "no embedded cover"
    ocr = engine
    if ocr is None:
        try:
            ocr = default_engine()
        except OcrUnavailable as exc:
            return None, str(exc)
    try:
        lines = _clean_lines(ocr(data), MIN_SCORE)
    except Exception as exc:  # noqa: BLE001 -- report the reason, keep going
        return None, f"OCR failed: {type(exc).__name__}"
    candidates = album_text_candidates([line.text for line in lines], artist, title)
    if not candidates:
        return None, "no album text on cover"
    ask = search if search is not None else _mb_release_search
    best: tuple[str, str] | None = None
    for text in candidates:
        for album, date in ask(artist, text):
            name = str(album or "").strip()
            if not name:
                continue
            year = str(date or "")[:4]
            year = year if year.isdigit() else ""
            if best is None or (year and (not best[1] or year < best[1])):
                best = (name, year)
    if best is None:
        return None, "cover OCR text not found on MusicBrainz"
    return best[0], f"cover OCR {best[1] or 'year unknown'}"
