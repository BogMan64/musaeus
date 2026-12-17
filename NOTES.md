# Notes for when you come back

Updated 2026-12-17 for `0.2.2`, the pre-GUI checkpoint. The last clean-home
walk-through was 2026-11-11; this file keeps what still holds and marks what
changed. Read this first; then `docs/HOW_IT_WORKS.md`; then the handover file
kept outside the repository for the day-to-day state.

How the 2026-11-11 check was done: the full suite on `main` (5,233 passed, 15
skipped); a fresh clone installed in a clean home folder; `musaeus setup`,
then `run`, `doctor` and the lossless and car builds on a scratch vault with
13 test files (7 real songs, a FLAC twin, an MP3 copy, an untagged WAV, a cut
file, an empty file, a text file named `.mp3`). The real vault was only read.

## What works, seen in that run

- Exact duplicates were found across formats (FLAC against ALAC, WAV against
  ALAC) and set aside with a manifest and a restore script.
- The three damaged files went to `QUARANTINE/corrupted`; the report said in
  plain words what was wrong and what to do.
- 13 files took 2 minutes the first time, 15 seconds the second.
- The lossless and car editions built and every copy decoded clean.
- `doctor` agreed with the disk.

## Changed since the 2026-11-11 check

- `rapidfuzz` is now a required dependency (`pip install -e .`). The `fuzzy`
  extra is gone, and preflight fails on a missing `rapidfuzz`.
- Essentia ships as PyPI pre-release wheels; Python 3.11 uses
  `essentia==2.1b6.dev1389` with `--pre`. Without it the `bpm` stage skips rows
  that need analysis with a note instead of failing the run; rows that already
  carry BPM tags still take the tag shortcut.
- The dead `musaeus/freebuff_api.py` client and its 270-line test are gone,
  with the `llm` extra for `openai`.
- MusicBrainz requests keep the shared 1.6 s pace (`musaeus/mb_pacing.py`).
  Set `MUSAEUS_MB_CONTACT` in `settings.env` or the environment to your email
  address or web page; the default `contact@musaeus.local` is a placeholder.
- Blank genres can borrow from another catalogued track by the same **lead**
  artist; a tie leaves the row blank. This is the shared
  `musaeus/genre_evidence.py` rule. `genre-validate --dry-run` shows every
  row, not the first ten.
- The test suite has a `slow` marker for audio conversion, edition and
  full-pipeline modules. `pytest -q -m "not slow"` is the quick logic pass.

## Tests on 2026-12-17

- The last recorded full suite passed **6,091 tests, with 16 skipped**
  (`pytest -q`). A fresh collection after the hygiene pass reports 6,124
  tests, so run the full suite before the release. Read the summary line,
  not the exit code.
- Fast pass: `pytest -q -m "not slow"`. The slow module list is
  `SLOW_TEST_FILES` in `tests/conftest.py`.
- `ruff check .` and `ruff format --check .` are clean. Semgrep and mypy
  pass. CI lints `musaeus/` and `tests/` only.
- Historical 2026-11-11 coverage of `musaeus/`: 83%. The modules that move or
  delete masters (canonicalize, finalize, the resolver, the hold, organize,
  bit rot, backup, the safety layer) were at 86–100%. Not re-measured for
  0.2.2. The thin spots were older on-demand stages:
  `stages/integrity.py`, `stages/auditor.py`, `stages/transcode.py`,
  `stages/curator.py`; `cli.py` and `console.py` read low because tests that
  spawn the program are not counted.

## Known limitations

1. **Essentia ships as PyPI pre-release wheels.** Install it separately with
   `python3 -m pip install --user --pre essentia==2.1b6.dev1389` (last checked
   2026-12-17; newer wheels need Python 3.14) for BPM, key, energy and
   danceability. Without it the `bpm` stage skips rows that need analysis with
   a note; rows with existing BPM tags still take the tag shortcut.
2. **Some run-report wording still calls a missing Python package or an
   unwritable folder "a crash ... needs a code fix".** The stage error line
   names the real cause.
3. **`--dry-run` shows little on a first run**: about half of 36 stages have
   no preview.
4. **MusicBrainz lookups are slow by design**: requests wait 1.6 s apart
   (the service asks for 1 request a second, and 1.1 s still drew 503s in the
   2026-12-11 trial). The requests carry `MUSAEUS_MB_CONTACT` when set; unset,
   they carry `contact@musaeus.local`, which MusicBrainz slows.
5. **The first line a new user sees is a warning about damaged audio.** It
   is the ffmpeg self-test reading its own cut file. It appears once per
   ffmpeg version.
6. **Hold-expiry cannot close a held row whose file is gone.** `doctor` warns
   about such rows; nothing closes them. (The 1,955 of 2026-11-11 were closed
   by hand with a script.)
7. **`iphone-sync` reads the phone's free space once**, before a build that
   can take hours.
8. **The Docker image has no `fdkaac`**, so it cannot build the car and
   iPhone editions. A local image was rebuilt and tested on 2026-12-17 for
   0.2.2: `--version`, `--help`, and an empty-vault `run --dry-run` passed.
   No image has been published.
9. **Linux only.** The Windows port is paused with two Windows tests failing
   on the base.
10. **No GitHub release page exists.** The `.deb` builds from a checkout
    only; `packaging/build-deb.sh` reads the version from `pyproject.toml`.
11. **The original of a converted file is kept for ten runs, not for a
    time.** `RUNS/recovery/` keeps the newest ten folders of each kind
    (`run_records.py`, `KEEP = 10`). After ten more runs that convert
    something, the FLAC behind an ALAC master is gone, however soon.

## Shortcuts taken

- **Five commands load code from `scripts/`** (`report`, `upgrade-check`,
  `spec-scout`, `canon-review`, `strip-tags`). They now find it from any
  folder, but a plain `pip install .` still does not ship it. Moving the
  five helpers into the package would end this for good.
- **About 60 functions have no caller in the program** (`vulture`, 60%
  confidence), most in `state/`, `scheduling.py` and `reporting.py`. Known
  and accepted in `docs/REVIEW_BRIEF.md`; tests keep them alive.
- **`--full`, `--archive` and `--maintain`** run pipelines from before the
  Acts. `--full` is shorter than the default, despite its name.
- **`musaeus review-report` is listed and does nothing.** There is no
  reviewer stage; the command prints the help and exits 1. `rebuild-db` is
  listed and disabled on purpose.
- **`scripts/` holds about 30 one-off repair scripts.** Their folders come
  from `~/.config/musaeus/settings.env` since 2026-11-12. CI still lints
  only `musaeus/` and `tests/`, but the whole tree is now clean under
  `ruff check .` and `ruff format --check .`.
- **The local lab tests run with plain `pytest`.** The old
  `suite_chunks.sh` runner mentioned in earlier notes is not in this tree;
  `pyproject.toml` `testpaths` includes `scripts/fm_radio/tests` and
  `scripts/discography/tests`.
- **CI runs the whole suite twice per job**: the "Report skipped tests"
  step calls `pytest` again to print one line.
- **Dependencies are not pinned.** `mutagen>=1.46` and `rapidfuzz>=3` are
  required; there is no lock file. Essentia is installed separately. Versions
  seen on 2026-11-11: mutagen 1.46.0 and 1.48.1, rapidfuzz 3.14.5, rich
  13.9.4, psutil 7.2.2, openpyxl 3.1.5; no known vulnerability (`pip-audit`).
- **The version number moved twice.** `0.2.0` from 2026-11-12, `0.2.1` from
  2026-11-29, and `0.2.2` with this pass. `pyproject.toml` and
  `musaeus/__init__.py` must agree.

## Housekeeping left

- Publish the `0.2.2` `.deb` on a GitHub release with the `v0.2.2` tag.
- A local 0.2.2 `.deb` was built with placeholder metadata on 2026-12-17:
  `dist/musaeus_0.2.2-1~local1_all.deb`, SHA-256
  `24274f6ab0d40ea6cd8d535c3c2114e09049713cd00bb35864170e084d8824f9`.
  It passed `--version`, `--help`, an empty-vault `run --dry-run`, and the
  missing-vault refusal check. A release build and upload need the
  maintainer email and your approval.
- 310 branches on GitHub, 269 of them already merged; 206 local branches.
- The five review-only pull requests (#143–#147) were closed on 2026-11-12.
  Their findings were all fixed in October.
- `docs/reconstruction/MUSAEUS_TODO.md` and `MUSAEUS_PRIORITIES_*.md` are
  historical records from 2026-10-11 or earlier. They now carry a banner
  pointing to `NOTES.md` and the handover file.
- Open GitHub issues: #328 (hide track numbers in player views), #329
  (process guard for standalone scripts and detached jobs, high priority),
  and #330 (edition-only artist and album-artist metadata).
- The repository is public; the README said "private" until 2026-11-11.
- Personal folders (2026-11-12): about 220 lines in `scripts/`, `tests/`,
  `docs/` and `musaeus_overnight.sh` named this machine's folders. They now
  come from settings.env (`MUSAEUS_VAULT_ROOT`, `MUSAEUS_MASTERS_BACKUP_ROOT`,
  `MUSAEUS_SECRETS_DIR`) or are placeholders, and
  `tests/test_no_personal_paths.py` keeps them out. Old commits still hold
  them; only a history rewrite would remove those.
- The genre checkup sheet on the Desktop still needs `approve=yes`; row 20
  (Paddy Moloney) is an open ruling. The live database has not been changed.

## Ideas for next steps

In the order I would take them:

1. Tag `0.2.2` and publish the `.deb` on its GitHub release.
2. Move on to the GUI on this architecture: plan previews, the event log,
   the handoff reports and the stage classes are the seams to call.
3. Close held rows whose file is gone (needs a yes: it deletes rows).
4. Decide whether to remove the historical `MUSAEUS_TODO.md` and
   `MUSAEUS_PRIORITIES_*.md` files; they are now marked historical.
5. Delete the merged branches and close #143–#147.
6. From the wishlist: a pre-wipe rehearsal command; a "what lives where"
   audit in `doctor`.

## Things that will bite you

- Do not run a `musaeus` command while the test suite runs. The busy guard
  fails tests.
- The installed program is the main checkout (an editable install). Editing
  that folder changes the program you run. Work in a worktree.
- Tests must keep their temporary folder under `/tmp`: the safety layer
  treats any other path as real data.
- `musaeus.db` cannot be rebuilt from the event log. Back it up.
- A rule file in `MetaData/` acts at intake. Songs already filed do not
  follow a changed rule until a run or a script applies it.
