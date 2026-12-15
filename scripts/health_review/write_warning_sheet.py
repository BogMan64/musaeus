#!/usr/bin/env python3
"""Write a review sheet of the health warnings still active.

Changes no archive row and no validation row: it writes one CSV with the
active warnings, one row per (audio_hash, issue). Warnings already accepted
are not shown. Open the sheet, put `yes` in the `accept` column and type a
reason for each warning you accept, then run apply_warning_sheet.py.

Usage:
    python3 scripts/health_review/write_warning_sheet.py [--db PATH] [--out PATH]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from musaeus.accepted_warnings import write_review_sheet  # noqa: E402
from musaeus.config import get_config  # noqa: E402
from musaeus.db import open_db  # noqa: E402

DEFAULT_OUT = Path.home() / "Desktop" / "MUSAEUS_health_warnings_REVIEW.csv"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", type=Path, help="default: the catalogue in your MUSAEUS settings")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT, help=f"default: {DEFAULT_OUT}")
    args = ap.parse_args(argv)
    if args.db is None:
        args.db = get_config().db_path
    if not args.db.is_file():
        print(f"Vault database not found: {args.db}")
        return 2

    conn = open_db(args.db)
    try:
        written, without_hash = write_review_sheet(conn, args.out)
    finally:
        conn.close()

    print(f"active warnings on the sheet : {written:,}  (one row per audio hash + issue)")
    if without_hash:
        print(f"cannot be accepted (no audio hash) : {without_hash:,}")
    print(f"-> {args.out}")
    print("Set accept=yes and type a reason for each warning you accept, then run:")
    print(f"  python3 scripts/health_review/apply_warning_sheet.py {args.out} --live")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
