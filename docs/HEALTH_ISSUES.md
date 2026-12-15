# health issues — what the 99,413 rows were, and what changed

Written 2026-12-08 after the report showed `99,413` issues and `12,860` errors.
Everything below was measured on the real vault with **read-only** queries
(`sqlite3.connect("file:…?mode=ro", uri=True)`), then verified by an
independent pass before anything was changed.

Read this before trusting any health number, and before writing a new stage
that moves, renames or deletes a catalogue file.

## The finding

`validation_issues` is keyed by `file_path`. It holds one row per
`(file_path, issue)`. Nothing prunes a row when the file moves or disappears,
with one exception: `organize` rewrites the path for the rows it moves.

On 2026-12-08 the table held:

| | rows | |
|---|---:|---|
| total | 99,413 | 45,681 distinct paths |
| **path no longer in `archive`** | **92,389** (93%) | 39,046 dead paths |
| ├ filename still in the library | 14,296 | looked like a move; it is not — see below |
| └ filename nowhere (deleted or purged) | 78,093 | only pruning fixes these |
| still in `archive` | 7,024 | 6,635 paths, **all warnings** |
| ├ `MISSING_TRACK` (retired check) | 6,581 | all `track IS NULL` |
| ├ still true today | 288 | 276 paths |
| └ fixed since it was recorded | 155 | 154 paths |

So **all 12,860 "errors" were dead rows** — every file they named was gone —
and the only current problems were 288 warnings on 276 files (234 missing
album, 33 missing genre, 10 low quality, 6 missing year, 5 lossless expected).

### The 3,216-row cohort

`ZERO_DURATION` + `MISSING_TITLE` + `MISSING_ARTIST` on the same 3,216 paths,
with `UNKNOWN_CODEC` + `SUSPICIOUS_BITRATE` on 3,212 of them. That signature
is a file ffprobe could not read: no duration, no tags, no codec, no bitrate.

- 0 of 3,216 paths were still in `archive`;
- 0 of 3,216 existed on disk;
- 3,128 were under `QUARANTINE/`, 84 under `INBOX/` — unreadable arrivals.

They were flagged correctly when they were written, quarantined, then deleted
by the 30-day hold; the issue rows outlived the files. Genuine history, not a
current problem.

## Why it happened

Archive paths change in several places, and only one of them told the table:

| writer | path change | kept `validation_issues` in sync |
|---|---|---|
| `organize` | per-file move, folder rename | **yes** (`stages/organize.py`) |
| `finalize` | INTO `ALAC-Archival` | no — fixed 2026-12-08 |
| `hold_expiry` | deletes the row and the file | no — fixed 2026-12-08 |
| `dupe-resolver` | loser moves to `REVIEW` | **yes** — fixed 2026-12-08 |
| `corrupt` | moves to `QUARANTINE` (scan and gate) | **yes** — fixed 2026-12-08 |
| `canonicalize`, `classical_composer`, `deny_list`, `various_artists_fix`, `tribute_quarantine` | converted / refused / review location | **yes** — fixed 2026-12-08 |
| scripts | one-off repairs | not covered; each script owns its own writes |

Retired checks add the rest: `health` stopped emitting `MISSING_TRACK` when
Grey ruled track numbers out (2026-11-27, tags stripped 11-30), but removing a
check never removed the rows it had written.

`health-report` counted rows and never joined `archive`, so the graveyard was
presented as the library.

## What changed (2026-12-08)

1. **`musaeus/db.py`** — two helpers, one home:
   - `repath_validation_issues(conn, old, new)` carries a file's rows to its
     new path, dropping any row whose issue the destination already records.
   - `drop_validation_issues(conn, path)` removes them when the file goes.
2. **`finalize`** calls the repath helper at both places it rewrites
   `archive.file_path`; **`corrupt`**, **`dupe-resolver`**, **`canonicalize`**,
   **`classical_composer`**, **`deny_list`**, **`various_artists_fix`** and
   **`tribute_quarantine`** do the same wherever they move a file;
   **`hold_expiry`** drops the issues before deleting the row. `organize` already did its own,
   and still does. `tests/test_validation_issues_track_the_file.py` walks the
   source and fails if an `UPDATE archive … file_path` appears in a function
   with no repath call.
3. **`health`** purges `RETIRED_ISSUE_CODES` (`MISSING_TRACK`) on every run, so
   a retired check cannot leave rows behind again.
4. **`health-report`** (`musaeus/health_report.py`) now splits **live** from
   **stale**, shows the age of each issue, and counts only live rows as
   problems. The dashboard (`scripts/musaeus_report.py`) counts live issues
   too, and shows the stale total separately.
5. **`scripts/musaeus_health_cleanup.py`** — the one-off, dry run by default:
   deletes every row whose path left the catalogue, deletes retired codes,
   and deletes rows that no longer reproduce. `--execute` copies `musaeus.db`
   into `_db_backups/` first with SQLite's backup API.

### Why the dead rows were deleted, not repathed

The first version repathed by filename: 10,444 dead paths had a filename that
still exists in the library, which looks like a move. It is not. Many are
older `INBOX` copies whose master exists under the same name, and carrying
their issues across attached 3,969 problems to files that do not have them —
live issues went from 288 to 4,257 in the trial run. A filename is not an
identity. The trial was rolled back from the backup, the repath step was
removed, and the dead rows are deleted; a health run recreates a row for any
file that still fails.

## Accepting a warning

Some warnings will never be fixed: an old recording at a low bitrate, a single
with no album. You can mark such a warning accepted, with a reason.

- `accepted_warnings` holds one row per `(audio_hash, issue)` with `reason`,
the `file_path` at the time, and `accepted_at`. The key is the audio, not the
path, so the ruling follows the file through a move or rename.
- Only warnings can be accepted. Errors stay active even if an accepted row
for that issue exists.
- Health still writes the warning to `validation_issues`. Acceptance does not
hide the fact; it records that a person looked at it and ruled.
- `health-report`, `musaeus report` and the console status count active issues
separately from accepted warnings.

Review-sheet workflow:

1. `python3 scripts/health_review/write_warning_sheet.py` writes
   `~/Desktop/MUSAEUS_health_warnings_REVIEW.csv` (active warnings only, one
   row per audio hash and issue; warnings on files with no audio hash are
   counted and left off).
2. Set `accept=yes` and type a `reason` on the rows you accept.
3. `python3 scripts/health_review/apply_warning_sheet.py SHEET.csv` shows a dry
   run; add `--live` to store the rows. Each write is logged as
   `WARNING_ACCEPTED` in the events table.

## Rules that follow

- A stage that changes `archive.file_path` must call
  `repath_validation_issues`. A stage that deletes an archive row must call
  `drop_validation_issues`. `tests/test_validation_issues_track_the_file.py`
  parses every stage and fails when a function's **literal SQL** assigns
  `file_path` without a repath call (a column name interpolated at runtime is
  invisible to it — `approval.py` did that, and only review caught it);
  `test_a_losers_issues_follow_it_to_review` and
  `test_expiring_a_row_takes_its_health_rows_with_it` run two stages for real.
- Retiring a health check means adding its code to
  `musaeus.db.RETIRED_ISSUE_CODES`, so the next health run removes the rows.
- `events` still names old paths on purpose: that is the audit trail, and it
  is not supposed to agree with today's filesystem.

## How to reproduce

```bash
# live vs stale, with ages
python3 -m musaeus health-report

# the cleanup plan (writes nothing)
python3 scripts/musaeus_health_cleanup.py
```

The read-only queries behind the table above:

```sql
-- dead rows
SELECT COUNT(*) FROM validation_issues v
LEFT JOIN archive a ON a.file_path = v.file_path WHERE a.id IS NULL;

-- live rows by issue
SELECT v.issue, v.severity, COUNT(*) FROM validation_issues v
JOIN archive a ON a.file_path = v.file_path GROUP BY 1,2 ORDER BY 3 DESC;
```
