"""Fill archive.bit_depth for lossless rows probed before the column existed.

Scholar stores ffprobe's bit depth for every file it probes, but rows
catalogued before that column existed have NULL. This module probes those
rows again so old 24-bit tracks at 44.1/48 kHz count as Hi-Res in the
Non_HiRes playlist.

Dry run by default: it only reads the archive and the files. With the
CLI's `--apply` flag it writes the probed values and commits. Lossy rows
are skipped: a lossy track is never Hi-Res whatever its bit depth.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from pathlib import Path

from .config import LOSSLESS_CODECS
from .stages.scholar import ProbeError, _extract_meta, _probe

logger = logging.getLogger(__name__)


def probe_bit_depth(path: Path) -> int | None:
    """Bits per sample from ffprobe for one file, or None when unreadable."""
    try:
        depth = _extract_meta(_probe(path))["bit_depth"]
    except ProbeError:
        return None
    return int(depth) if depth is not None else None


def rows_missing_bit_depth(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Lossless CATALOGUED rows whose bit depth is still NULL.

    A catalogue from before the bit_depth column existed has no column at
    all; then every lossless row is listed (dry run never migrates).
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(archive)")}
    only_null = "AND bit_depth IS NULL" if "bit_depth" in cols else ""
    codecs = sorted(LOSSLESS_CODECS)
    placeholders = ",".join("?" for _ in codecs)
    return conn.execute(
        f"""
        SELECT id, file_path, codec, sample_rate, artist, title
          FROM archive
         WHERE status = 'CATALOGUED'
           AND lower(codec) IN ({placeholders})
           {only_null}
         ORDER BY id
        """,
        codecs,
    ).fetchall()


def backfill_bit_depth(
    conn: sqlite3.Connection,
    *,
    apply: bool = False,
    probe: Callable[[Path], int | None] | None = None,
) -> dict[str, int]:
    """Probe each row that has no bit depth; write only when *apply* is true.

    Returns counts: rows (checked), filled (a value came back), missing
    (file not on disk), errors (file on disk, but ffprobe gave no bit depth).
    """
    probe = probe or probe_bit_depth
    rows = rows_missing_bit_depth(conn)
    summary = {"rows": len(rows), "filled": 0, "missing": 0, "errors": 0}
    for row in rows:
        path = Path(row["file_path"])
        if not path.is_file():
            summary["missing"] += 1
            continue
        depth = probe(path)
        if depth is None:
            summary["errors"] += 1
            continue
        if apply:
            conn.execute("UPDATE archive SET bit_depth = ? WHERE id = ?", (depth, row["id"]))
        summary["filled"] += 1
    if apply:
        conn.commit()
    return summary
