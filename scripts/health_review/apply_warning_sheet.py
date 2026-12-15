#!/usr/bin/env python3
"""Store the warnings accepted on a review sheet.

The writing half of write_warning_sheet.py. The sheet is a CSV with columns
`accept`, `reason`, `audio_hash`, `issue`, ... Mark a row with `accept=yes`
and type a reason. Apply stores each marked warning in `accepted_warnings`,
keyed by audio hash and issue, so the ruling follows the audio across a move.

Dry run by default. Nothing is written until `--live`.

What it refuses
---------------
* a marked row with no reason;
* an error (only warnings can be accepted);
* a warning that is not a current live warning for that audio;
* a row missing its audio_hash or issue.

What it does
------------
* stores the warning once, with its reason; a repeat run reports it as
  already accepted;
* logs WARNING_ACCEPTED in the events table when live;
* changes no archive row and no validation row.

Usage:
    python3 scripts/health_review/apply_warning_sheet.py SHEET.csv          # dry run
    python3 scripts/health_review/apply_warning_sheet.py SHEET.csv --live   # write
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from musaeus.accepted_warnings import apply_sheet  # noqa: E402
from musaeus.config import get_config  # noqa: E402
from musaeus.db import open_db  # noqa: E402

_REQUIRED = ("accept", "audio_hash", "issue", "reason")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("csv_path", type=Path, help="review sheet from write_warning_sheet.py")
    ap.add_argument("--db", type=Path, help="default: the catalogue in your MUSAEUS settings")
    ap.add_argument(
        "--live", action="store_true", help="write the accepted warnings (default: dry run)"
    )
    args = ap.parse_args(argv)
    if args.db is None:
        args.db = get_config().db_path
    if not args.csv_path.is_file():
        print(f"Review sheet not found: {args.csv_path}")
        return 2
    if not args.db.is_file():
        print(f"Vault database not found: {args.db}")
        return 2

    try:
        # utf-8-sig: Excel saves a UTF-8 CSV with a BOM, and without this the
        # first column name reads as "\ufeffaccept" and every row looks unmarked.
        with open(args.csv_path, newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            fields = reader.fieldnames or []
            missing = [c for c in _REQUIRED if c not in fields]
            if missing:
                print(f"Review sheet is missing column(s): {', '.join(missing)}")
                return 2
            rows = list(reader)
    except (UnicodeDecodeError, csv.Error) as exc:
        print(f"Review sheet cannot be read as CSV text: {exc}")
        return 2

    print(f"review sheet : {args.csv_path}  ({len(rows):,} rows)")
    mode = "LIVE — writing accepted warnings" if args.live else "DRY RUN — nothing written"
    print(f"mode         : {mode}")
    print()

    conn = open_db(args.db)
    try:
        tally = apply_sheet(conn, rows, live=args.live)
    finally:
        conn.close()

    verb = "stored" if args.live else "would be stored"
    print(f"  marked accepted             : {tally['marked']:,}")
    print(f"  {verb:<28}: {tally['accepted']:,}")
    if tally["already_accepted"]:
        print(f"  already accepted            : {tally['already_accepted']:,}")
    if tally["not_marked"]:
        print(f"  not marked                  : {tally['not_marked']:,}")
    if tally["skipped_no_reason"]:
        print(f"  SKIPPED, no reason          : {tally['skipped_no_reason']:,}")
    if tally["skipped_no_key"]:
        print(f"  SKIPPED, no audio hash/issue: {tally['skipped_no_key']:,}")
    if tally["refused_error"]:
        print(
            f"  REFUSED, error              : {tally['refused_error']:,}"
            "   (errors cannot be accepted)"
        )
    if tally["refused_not_current"]:
        print(f"  REFUSED, not current warning: {tally['refused_not_current']:,}")
    if tally["duplicates"]:
        print(f"  duplicate rows              : {tally['duplicates']:,}")
    for problem in tally["problems"]:
        print(f"  ! {problem}")

    if not args.live:
        print("\nTo store these, re-run with --live:")
        print(f"  python3 scripts/health_review/apply_warning_sheet.py {args.csv_path} --live")
    refused = (
        tally["skipped_no_reason"]
        + tally["skipped_no_key"]
        + tally["refused_error"]
        + tally["refused_not_current"]
    )
    return 1 if refused else 0


if __name__ == "__main__":
    raise SystemExit(main())
