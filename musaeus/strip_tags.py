"""The one declaration of the `strip-tags` options and the tags they remove.

`musaeus strip-tags` and `scripts/strip_track.py` do the same job, so they ask
for the same options. Before this module the command's argparse copied the
script's options one by one: every name, type, default and help line existed
twice, and the copies had already drifted. The options, the fields and the
batch size are declared here once. The only difference between the two front
doors is which tags a run removes by default.
"""

from __future__ import annotations

import argparse
from pathlib import Path

#: Every tag a run can remove, in the order reports list them.
ALL_FIELDS: tuple[str, ...] = ("track", "disc", "comment")

#: The fields a run can leave alone. The track number always goes.
OPTIONAL_FIELDS: tuple[str, ...] = tuple(f for f in ALL_FIELDS if f != "track")

#: What a bare `scripts/strip_track.py` run removes: the track number only.
#: The script stays conservative -- nothing goes that was not asked for.
SCRIPT_FIELDS: tuple[str, ...] = ("track",)

#: What `musaeus strip-tags` removes. Grey, 2026-12-13: track, disc and
#: comment are all old process tags with no use in the library.
COMMAND_FIELDS: tuple[str, ...] = ALL_FIELDS

#: How each field is named in the reports.
LABELS: dict[str, str] = {"track": "track number", "disc": "disc number", "comment": "comment"}

#: A batch stops here unless `--max-strip` says otherwise (Grey, 2026-11-28).
DEFAULT_MAX_STRIP = 10


def _at_least_one(text: str) -> int:
    """An argparse type for a count that only makes sense as 1 or more."""
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be 1 or more, not {value}")
    return value


def add_arguments(
    parser: argparse.ArgumentParser, *, fields: tuple[str, ...] = SCRIPT_FIELDS
) -> None:
    """Add every `strip-tags` option to *parser*.

    *fields* is what this front door removes without being asked, and is the
    only difference between the command and the script. A field that is
    already removed gets no flag: `--disc` on a run that always removes the
    disc number could not change anything. The parser also records *fields*,
    so `fields_from_args` reads the same decision.
    """
    parser.add_argument("--root", type=Path, help="library root (default: the vault's ARCHIVE)")
    parser.add_argument("--apply", action="store_true", help="write; without this nothing changes")
    parser.add_argument(
        "--limit", type=_at_least_one, help="stop after this many audio files (1 or more)"
    )
    parser.add_argument(
        "--max-strip",
        type=_at_least_one,
        default=DEFAULT_MAX_STRIP,
        metavar="N",
        help=f"stop after changing N files (a batch, {DEFAULT_MAX_STRIP} by default); "
        "the next run carries on where this one stopped",
    )
    for field in OPTIONAL_FIELDS:
        if field in fields:
            continue
        parser.add_argument(
            f"--{field}",
            action="store_true",
            help=f"also remove the {LABELS[field]} (off by default)",
        )
    parser.add_argument("--journal", type=Path, help="where to record the values removed")
    parser.add_argument("--undo", type=Path, metavar="JOURNAL", help="put the recorded values back")
    parser.set_defaults(strip_fields=tuple(f for f in ALL_FIELDS if f in fields))


def fields_from_args(args: argparse.Namespace) -> tuple[str, ...]:
    """The tags this run removes, in report order. The track number always goes.

    Starts from the front door's own default, then adds whatever `--disc` and
    `--comment` asked for, so a run never removes a tag that nothing declared.
    """
    chosen = set(getattr(args, "strip_fields", SCRIPT_FIELDS))
    for field in OPTIONAL_FIELDS:
        if getattr(args, field, False):
            chosen.add(field)
    return tuple(f for f in ALL_FIELDS if f in chosen)
