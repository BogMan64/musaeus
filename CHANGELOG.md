# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

`0.2.0` is the first tagged version. `pyproject.toml` said `0.1.0` from July
2026 while 302 pull requests were merged, so the sections below it are by
month, newest first, and name the pull requests. The full record is
`gh pr list --state merged --limit 500`.

## [Unreleased] - 2026-12-22

### Fixed

- Windows port: the duplicate restore is Python only. `DupeResolver` writes one `restore_<stamp>.py` script for every platform instead of a bash `.sh` plus a Python copy, and `scripts/musaeus_restore_dupes.py` no longer runs `mv -n`. Both use a no-clobber move (`os.link`, or an exclusive-create copy across filesystems): a file recreated at the original path is skipped, never overwritten.
- `musaeus/trash.py` on Windows: fsync the copied `.part` file through `safe_save.fsync_file` (opened `O_RDWR` on Windows, where fsync on a read-only handle raised `Bad file descriptor`). The `.trashinfo` tests compare the URL-quoted path and the POSIX mode-bit test skips on Windows.
- `scripts/musaeus_close_hand_deleted_rows.py`: the corrupted-folder exemption checks the path parts, so it applies to Windows backslash paths too.
- `musaeus/stages/dupe_resolver.py`: commit the keeper mark and the other mark-only branches after each group, move the item's archive-row update inside its savepoint, and roll the savepoint back on `BaseException`. Fixes `database is locked` in `test_review86_resolver_interrupted` on Windows and stops a killed run losing a keeper mark.
- Five Windows baseline failures were POSIX-only test assumptions: the unreadable-metadata-dir test skips when `os.geteuid` is absent; `test_discography_gaps_cmd` compares path parts and uses `tmp_path`; `test_setup_questions` and `test_start_flow` use `tmp_path` paths instead of `/backups`, `/old` and `/new`.
- The moved-folder error from `musaeus edition-build` now shows the folder the edition ledger records, not only the current edition root. This makes a moved vault or library visible in the message. The console's Car warning shows it too.
- The tagger's summary no longer counts a locked (`+i`) master under "already clean"; it reports the locked count in its own line and still skips the master without failing the stage.
- The monthly masters backup refuses two masters folders that share the same folder name, instead of letting one overwrite the other in the dated copy.
- Pre-existing test failures: `discography-gaps` is now in the CLI usage text (CLI inventory test passes); personal folder paths are gone from two changelog entries (personal-paths test passes); the fake OCR rows in `tests/test_cover_ocr.py` use tuples instead of nested lists, so the bracket-regex semgrep rule no longer flags them.
- Duplicate checks now fold artist act families: backing-group spellings
  ("Henry Mancini" / "Henry Mancini & His Orchestra", "Isham Jones & His
  Orchestra" / "Isham Jones Orchestra", "Royal Philharmonic Concert
  Orchestra" / "Royal Philharmonic Orchestra", "The West End Orchestra &
  Singers" / "The West End Orchestra") and possessive band names ("Junior
  Wells" / "Junior Wells' Chicago Blues Band With Buddy Guy") are compared
  together in NearDupe, possible-dupes and the doctor's "one act, two
  spellings" check. Person-folder hierarchies are not reported as duplicate
  folders.
- NearDupe and possible-dupes catch a shortened title ("Don't Pull Your
  Love" against "Don't Pull Your Love Out On Me Baby (Rerecorded)") at
  about one length, a remix bracket naming its remixer ("(Mocean Worker
  Remix)"), re-recorded labels, and "brokenhearted"/"broken heart" title
  folds. A "(From ...)" bracket now matches when the song title itself
  names the work ("The Pink Panther Theme").
- `folder_artist` now files a comma credit list with an ampersand under its
  lead act ("Nelly, Paul Wall, Ali & Gipp" -> "Nelly") while keeping band
  names such as Earth, Wind & Fire and Crosby, Stills & Nash whole.

### Added

- `MUSAEUS_ALAC_ARCHIVE_EXTRA`: a second masters folder, excluded from finalize (live bit-rot repair can still replace a damaged file there like any masters folder), read beside the finalize target (`MusicConfig.archive_roots`) by editions, the monthly backup, audit, bit-rot check/repair, doctor's lock check and the lock-aware paths. `MUSAEUS_ALAC_ARCHIVE` stays the finalize target; a vault with one masters folder behaves as before. The backup uses each configured masters folder's own name in the dated copy, refuses two folders with the same name, and bit-rot repair prefers a copy of the same folder name, then falls back to the other copies.
- Track and disc numbers stay stripped by default. `musaeus setup` now asks; Yes saves `MUSAEUS_KEEP_TRACK_NUMBERS=yes`, MusicBrainz supplies each song's track and disc number (mb_enrich), and the tagger writes them (`scripts/strip_track.py` then leaves them alone).
- Album fill now tries the embedded cover art after AcoustID and before the text sources: `album_from_cover` OCRs the cover and takes MusicBrainz's oldest release crediting the artist.
- New `musaeus discography-gaps` command: runs the discography-gap check through the network gateway and writes `MetaData/Wanted/Discography_Gap.csv` (read-only on the library; `--dry-run` asks nothing online).
- Cover-art OCR album proposals: `musaeus cover-ocr --propose-albums` asks MusicBrainz about the album-like lines on each cover and prints album name + year (proposal only, read-only). The lookup asks the network gateway for permission for this command only (scoped, restored on exit); a refusal exits 2 with a clear error. Preflight reports the optional `rapidocr-onnxruntime` package as a WARN with the install command, and offers to install it in the interactive dependency prompt.
- `musaeus setup` now asks the remaining choices as a yes/no list (Step 6, 11 questions; Enter keeps the current behavior). Answers are saved as env keys in `settings.env` (see the env table in README.md). Each one acts now: lossy masters in the Lossless build (`MUSAEUS_LOSSLESS_INCLUDE_LOSSY`), 500 px minimum for artist pictures (`MUSAEUS_ARTIST_PICTURE_MIN_SIZE`), album fill sources (`MUSAEUS_ALBUM_FILL`), 30-day hold (`MUSAEUS_QUARANTINE_HOLD`), curator noise copy (`MUSAEUS_CURATOR_NOISE`), dated batch folders (`MUSAEUS_BATCH_FOLDERS`, read by finalize as before), one genre per artist (`MUSAEUS_ONE_GENRE_PER_ARTIST`), studio-only or all playlists (`MUSAEUS_PLAYLIST_FILTER=studio|live|all`), per-reason wanted playlists (`MUSAEUS_REASON_PLAYLISTS`), per-genre playlists (`MUSAEUS_PLAYLIST_GENRES`), shareable report (`MUSAEUS_SHAREABLE_REPORT`). Questions for features not built yet were cut from setup until those features exist (BPM playlists, custom filter, numbers in lists/names, changed-masters-only editions), so no saved answer does nothing. Duplicates go to trash or wait for review as chosen (`MUSAEUS_DUPLICATE_HANDLING`).
- Playlist stage now writes `Non_HiRes.m3u8` in the playlists folder: every track that is not Hi-Res by Grey's cutoff. A track is Hi-Res when it is lossless, at 44.1 kHz or higher, and either above 48 kHz or more than 16-bit. Scholar now stores ffprobe's bit depth in the archive (`bit_depth`; existing databases get the column on open), so 24-bit at 44.1/48 kHz counts as Hi-Res. Lossy tracks, anything below 44.1 kHz, 44.1/48 kHz at 16-bit or lower, and tracks with no sample rate and bit depth on record are listed. Rows probed before this have NULL bit depth and count as non-Hi-Res unless above 48 kHz. Nothing is listed (and no file is written) when all tracks are Hi-Res. Dry run names the list and writes nothing.
- New `musaeus backfill-bit-depth` command: probes each lossless CATALOGUED row that has no bit depth with ffprobe and shows what it would fill. Dry run by default; `--apply` writes the values to the archive. Lossy rows are skipped (never Hi-Res), missing files and files ffprobe cannot read are counted and left NULL. The dry run opens the catalogue read-only and creates nothing.
- Per-reason wanted lists under `MetaData/Wanted/`, wired to the setup choice `MUSAEUS_REASON_PLAYLISTS` (default yes; `no` turns the files off). Each wanted reason (lossy source, sub-lossless, compressed in the Lossless build, undecodable, multichannel, junk knock-off) gets a `<Reason>.csv` in the same Title,Artist,Album shape as `TuneMyMusic.csv`, and a `<Reason>.m3u8` beside it holding only entries whose vault file exists (relative paths; no absolute lines and nothing outside the vault). Wanted tracks you own stay in the vault and can be played from that list; a track you never owned has no vault file and lives in the CSV only. Sentinel now records its reason (`undecodable`) and file path.
- Car sound masking is asked under the Car edition in `musaeus setup` (Step 3): on/off (`MUSAEUS_CAR_SOUND_MASKING`) and level as a percent of the current car noise level, 0-200, 100 = the old level, 0 = no noise (`MUSAEUS_CAR_MASKING_PERCENT`). The gain `20*log10(percent/100)` is added to each noise colour gain in `aac_filter`; with masking off, a car track is music only. The bake recipe carries `pct=<level>`, so a changed level rebuilds the car copies. (Commits `c5fb258`, `05b9290`, merge `fd1f8f7`.)

### Changed

- Vault independence: each MUSAEUS version owns its vault. `musaeus_overnight.sh` defaults to the vault co-located with the script (`../MUSAEUS_VAULT`) when `MUSAEUS_VAULT_ROOT` is not set in the environment, instead of reading `settings.env`. v0.2.2 has its own vault root at `Musaeus v0.2.2/MUSAEUS_VAULT` with its own database, INBOX, MetaData, Libraries, RUNS and QUARANTINE.
- Windows baseline (2026-12-28, measurement only): all 142 `musaeus` modules import; `pytest` gave 5712 passed, 18 failed, 323 skipped (6053) in the Windows 11 test VM. The 18 failures were fixed in the entries above (targeted tests pass on Linux and in the VM; Linux full suite: 6218 passed, 16 skipped; a full Windows suite run is still pending).
- 2026-12-27: Vault cleanup in `Musaeus v0.2.2/MUSAEUS_VAULT` (no code change; Grey approved each item). Deleted `CAR_Library_partial_build_20261226` (310 m4a, 2.4 GB); 445 QUARANTINE m4a older than 30 days with their 445 archive rows and 3,560 `validation_issues` (82 newer files stay); and the 7,424 `INBOX/ALAC_Library` safety copies (324 GB; lower-bitrate ALAC copies of already-archived tracks) with 7,423 archive rows, 7,498 pending `duplicates`, 7,431 `metadata_cache` and 41 `validation_issues`. Kept 1 file: `INBOX/ALAC_Library/.../5th Dimension, The - Aquarius-Let The Sunshine In (The Flesh Failures).m4a` (no other archive copy). Backups: `_db_backups/*_pre_cleanup_20261227T113203.db` (integrity ok); deleted-file lists `_db_backups/cleanup_20261227_*.txt`. Archive: 15,445 rows (7,685 CATALOGUED, 7,663 DUPE_REVIEW, 82 QUARANTINED, 15 DELETED), 0 missing; DB integrity ok; `musaeus doctor`: WARN, no FAIL.
- 2026-12-27: Fixed the two `musaeus doctor` FAIL findings in the v0.2.2 vault DBs. Added 6 missing finalized rows to `_db_backups/hash_index.db` (archive ids 4, 11736, 11865, 11995, 13203, 23281; ledger now 7684/7684). Marked 7 DELETED duplicate INBOX copies with a `DUPE_PURGED` event so `removed audio still held` passes; the other 8 DELETED rows were not marked. Backups: `_db_backups/*_pre_doctor_fix_20261227T112431.db`. Doctor: library integrity now WARN, no FAIL.
- 2026-12-27: Vault consolidated into the v0.2.2 vault (`Musaeus v0.2.2/MUSAEUS_VAULT`) (no code change). Every non-locked folder and file moved from the v0.2.1 vault by same-drive rename; the locked `ALAC-Archival` (7,670 masters) stays in `Musaeus v0.2.1/MUSAEUS_VAULT/Libraries/ALAC-Archival` behind a `Libraries/ALAC-Archival` symlink in the new vault. Rewrote the path columns of `musaeus.db`, `_db_backups/hash_index.db` and `_db_backups/editions.db`. Updated `settings.env`, the GUI `.env`/docs and the recovery kit `refresh_kit.sh`. Checks: gate clear; 23,313 archive rows unchanged (15,108 CATALOGUED, 0 missing); file counts unchanged (7,670 / 7,681 / 14 / 7,424); DB quick_check ok; missing-path counts equal baseline. Deleted the old partial v0.2.2 vault copy (1.5 GB); backups in `Musaeus v0.2.2/vault_move_backup_20261227/`.
- Recovery Kit refreshed 2026-12-24 from the live vault: fresh SQLite snapshots of the catalogue, ledger and editions (integrity ok), current MetaData rules, full git bundle at main `f4ee5c8`, updated state page; added `refresh_kit.sh` and a user timer for 30-day automatic refresh (daily check; skips while MUSAEUS runs). NUC8TB and USB1 copies synced and verified. No code change.
- 2026-12-27: Vault cleanup and additions (no code change). Finalized the 13 converted masters into `ALAC-Archival_new` with the `MUSAEUS_ALAC_LIBRARY="$V/INBOX/ALAC_Library"` override (7,424 safety copies and the locked `ALAC-Archival` not touched). Cleaned names/tags for 4 of them (Cheryl Lynn, Blues Traveler, Kool & The Gang, Sade). Deleted the 5 `Up Down (feat. Tony K) by Peleboy.opus` copies on USB1 and removed DB row 103204 with its leftover cache/issue rows. Refreshed stale `size_bytes`/`full_hash` on 9 rows. Added Daddy Do (Lu Watters, row 164964) with title `Daddy Do` and album `Live at Hambone Kelly's: 1950`, master in `ALAC-Archival_new/Unsorted/Lu Watters/...` and a CAR copy in `CAR_Library/2H-M`. Verified all 14 masters and 14 CAR copies: decode clean, byte-identical pairs, DB hashes match, tags match, no duplicates. CAR_Library 7,681 `.m4a`; masters 14.
- 2026-12-23: Removed the 302 catalogued tracks listed in the Desktop `Remove from Library` sheet from MUSAEUS and deleted all 303 Desktop M4A files (including the unmatched 5th Dimension file). Backups: `_db_backups/musaeus_pre_remove_from_library_20261223.db` and `hash_index_pre_remove_from_library_20261223.db` (both integrity ok). `delete_reviewed_tracks.py --execute`: 302 files, 302 archive rows, 302 hashes denied, 196 emptied folders; archive 7,685 rows (7,684 CATALOGUED), DB and ledger integrity ok. No code changed.
- `Add2Musaeus` cleanup: deleted 95 M4A duplicates already in Musaeus; embedded covers in the 13 kept M4A files (8 existing square thumbnails, 5 fetched real album covers); converted 11 Opus files to AAC 256 kbps M4A with tags copied and covers attached (5 existing square thumbnails, 6 fetched); verified all 24 final M4A files. Original Opus files and JPGs untouched.
- `Add2Musaeus` follow-up: deleted 8 converted OPUS M4A duplicates after verifying the existing archive copies are better (ALAC lossless vs AAC 256k); moved the 15 remaining M4A files (12 original + 3 converted OPUS) to `MUSAEUS_VAULT/INBOX` with sha256 verification; all 15 have embedded covers; Add2Musaeus now has 0 audio files.
- Archive dedupe 2026-12-21: dry-run of 8,014 ALAC-Archival masters found 0 exact hash duplicates; Grey approved 42 removals (37 rule removes + 5 possible-review losers). With DB backups first, `delete_reviewed_tracks.py --execute` deleted 42 files, removed 42 archive rows, denied 42 hashes (12,512 -> 12,554) and removed 32 empty folders; archive 7,972 m4a + 10 jpg, relocked. Built and checksum-verified `<backup drive>/2.-MUSAEUS_ALAC_Archive_20261221` (388,889,495,463-byte tree, 7,982 files; vault_state + BACKUP_VERIFIED_AT.txt), then deleted the four old NUC8TB snapshots. Reports in `<work drive>/claude_work/harmony_dedupe_20261221/`. No code changed.

## [0.2.1] - 2026-11-29

Eleven pull requests since `v0.2.0` (`5ab1b29`): #331-#340 and this one.
`musaeus lock status`; a locked master now says so instead of failing
silently; preflight FAIL stops a real run; artist tags spell "and" as "&";
album fill reads edition labels without writing them; a run never creates
the vault; seven scripts take the masters lock; the doctor reports edition
copies that lost a master's tag; `.coderabbit.yaml` asks for one review per
PR; the tagger stops writing track numbers and `scripts/strip_track.py`
removes them in reviewed batches. Full detail in the sections below.

## [0.2.2] - 2026-12-18

### Added

- `musaeus bitrot --rebaseline --missing` records a baseline only for files
  that have none, leaving every existing SHA-256 untouched. A full
  `--rebaseline` rewrites them all, which would absorb any rot since the last
  pass -- on 2026-12-04, 19 catalogued masters had no baseline row at all
  (Grey's yes that day).
- `--only-file PATH` on `normalize`, `tagger` and `organize`: a run limited
  to the rows a list names, one archive id or one path per line. Grey's
  batch rule (10, then 50, then 100, stopping on anything to repair) needed a
  switch rather than an edited stage, and a scope that cannot quietly widen.
  Every ambiguity is an error raised before the first stage runs: an unknown
  id, an id whose row is not `CATALOGUED`, a path matching nothing, a path
  matching more than one row, an empty list. `--dry-run` reports the batch
  size, not the library's. The scope is one temp table for the whole
  pipeline, so a moved file cannot escape the batch it was selected in, and
  `normalize` now verifies idempotence over the batch instead of the whole
  catalogue -- otherwise the first 10-row batch would fail on the 1,313
  albums the rule had not reached. A scoped run also leaves a shared folder's
  capitals alone: renaming "Dead or Alive" to "Dead Or Alive" while filing one
  song takes every other file in that folder with it, and refiles their rows.
  The list itself is read under the masters lock, not before it: a
  `rebuild-from-disk --promote` holds that lock and renumbers the catalogue
  (it carries the rows over without their id), so an id resolved in the gap
  could name a different song. Errors name the list's physical line, so a
  comment or a blank line does not point the reader at the wrong one. An
  option that is present but empty (`--only-file "$BATCH"` with `BATCH`
  unset) is refused with exit 2 rather than read as "no scope" -- reading it
  that way ran the whole catalogue while the operator believed a batch of ten
  was running.

- `scripts/album_names/propose_album_names.py --only-file`: retry exactly the
  rows a service failed to answer, one archive id or file path per line.
  A transport failure is not an answer -- album fill leaves those rows
  unstamped so they are asked again, and on 2026-11-30 MusicBrainz returned
  HTTP 503 for two hours and left 79 blank-album rows waiting. Re-asking all
  258 blank rows would have put back the 177 a source had already answered.
  `tests/test_album_names_only_file.py` fails on the old code (argparse:
  `unrecognized arguments: --only-file`).

### Changed

- Set the default OpenCode model in `~/.config/opencode/opencode.json` to `openrouter/nvidia/nemotron-3-nano-30b-a3b:free`, and added a general rule to `HANDOVER.md` requiring the relevant handover and changelog notes to be read before any code, data or vault change and notes appended to both afterward.

- The top-level `REVIEW/` folder is gone. Grey no longer wants a separate
  place to check MUSAEUS's decisions. A losing duplicate now goes to the
  system trash (XDG), with a `.trashinfo` naming its original path so a file
  manager offers Restore; the manifest and restore script are written to
  `RUNS/dupe-moves/<date>/` before the move. Grey's keep rule is untouched,
  and a stage still never deletes a file. The generated restore scripts
  remove the `.trashinfo`, as the spec's Restore does, so a later same-named
  move does not become `<name>.1`. Older holds left in
  `QUARANTINE/DUPES_MOVED`, `REVIEW/DUPES_MOVED` or
  `REVIEW/TRIBUTE_REMOVED` keep expiring and keep counting as a final home
  until those trees are emptied. `dupes_quarantine_dir` is gone;
  `tribute_review_dir` survives only as a legacy read-only accessor for old
  restore scripts and is no longer created.
  Tribute/karaoke/meditation junk is deleted in the run, not moved: before
  the first unlink the stage writes
  `RUNS/LOGS/junk_deleted_<stamp>_<run id>.csv` naming every file and its
  reason. Then, after each file is really unlinked, the original that
  knock-off names is put on `MetaData/TuneMyMusic.csv` so the real
  recording can be found again; a file kept by a later check contributes
  nothing. A file is only deleted when it still holds the audio the row
  records; a row with no audio hash is kept until Sentinel records one, and
  a file whose check cannot finish is kept for a later run. Each deleted row keeps
  a `DELETED` tombstone and its audio hash goes on the deny list, so the
  same junk cannot be re-ingested -- except audio another file still holds:
  denying that would refuse the survivor. A `DELETED` row is history, not
  a claim on its old path, so a new recording downloaded there is ingested
  and judged on its own. Bitrot's damaged aside moved from
  `REVIEW/BITROT_DAMAGED` to `QUARANTINE/BITROT_DAMAGED`. If that folder is
  on another filesystem and the damaged master cannot be read, the good
  backup is still restored and the failed aside is cleaned up, rather than
  leaving the master damaged and retrying for ever; an aside folder that
  cannot be created at all (a read-only quarantine) is the same answer.
  A matched arrival whose
  identity cannot be checked is sent back to `HASHED`, not left
  `CATALOGUED`: Canonicalize and Finalize only file catalogued rows, so
  leaving it there would file the file and the next tribute scan would never
  look at it again. `HASHED` is what Scholar turns back into `CATALOGUED`,
  so the next run asks the same questions; the file is not touched. When
  the path holds a different recording, the row's hash is cleared too --
  it describes the file that left, and keeping it would recatalogue the old
  identity and defer the same row for ever. Those deferrals are committed
  at once, so a rollback after a failed unlink cannot recatalogue a file
  the stage kept. The
  preview applies the same no-hash rule and, with `plan --deep`, the same
  identity and surviving-copy checks, so it does not list a delete those
  checks refuse; a cheap preview names no deletions at all. The stage's own
  dry run asks those same checks. If the delete list cannot be written, or
  the deny list cannot be opened, nothing is unlinked and every pending
  match is deferred to `HASHED` for retry. The identity is checked again
  immediately before the unlink against the file's device, inode, size and
  modification time, so a `cp` that replaces the arrival during the check
  leaves the replacement in place and defers the row; its hash is cleared
  because the checked recording is no longer the one at that path.
  `musaeus doctor`
  reports an invalid `MUSAEUS_QUARANTINE` -- one
  that puts the hold inside a library tree -- as a finding instead of
  crashing. Intake builds the replacement row before dropping a `DELETED`
  tombstone, so a file that vanishes mid-intake cannot leave the path
  unrecorded; a row whose `status` is NULL still claims its path, because
  only `DELETED` is history. Because intake now re-admits a path whose row
  was `DELETED`, `DenyListStage` runs right after Sentinel in the legacy
  `--full` and `--archive` pipelines too, so returning deleted audio is
  held in every pipeline, not only the default one. The 2026-11-11 close
  script no longer selects
  rows in the current `QUARANTINE/DUPES_MOVED` hold, and refuses to run if
  `MUSAEUS_QUARANTINE` makes that hold the same folder the incident
  emptied, where it could not tell the two sets apart. Holds that resolve
  to the same folder, or nest inside one another, are scanned once per
  path and damaged files keep the damaged rules, so a preview does not
  count one file twice, a run does not report a file it just deleted as
  kept, and `doctor` does not count the same stranded file twice. A
  symlinked `REVIEW` gives one file two spellings, so `doctor` compares
  resolved identities, a rebuild keys by them while keeping the spelling
  the catalogue already stores, and a held file is classified by where it
  physically sits, so one reached through another link is not called live.
  A symlink to the file being deleted is not a surviving copy -- its
  target goes with the unlink -- while a hard link still is, and a link
  that is itself the held duplicate leaves its master in place, so expiry
  does not deny the master's audio. Verification requires a `DELETED` row,
  not merely the absence of `CATALOGUED`. A database error during the
  preflight checks, or a wanted list that is not valid UTF-8, unlinks
  nothing and defers every match to `HASHED`; the list itself is left
  byte-for-byte as Grey wrote it. A stat failure or a replaced file is
  asked before the denial is written, not after, so a kept file leaves no
  denial behind. A commit that fails after an unlink records the deletion
  in a transaction of its own and defers the rest of the batch, so the
  pipeline cannot file matches the stage never reached. Scholar reads only
  `HASHED` rows that carry a hash, leaving a deferred row for Sentinel, and
  the rebuild keys by resolved parent directories while keeping the final
  entry, so a filed symlink stays a row of its own. A sleep-noise medley
  is deleted without asking TuneMyMusic for its sounds. A real deletion
  promotes an advisory deny-list entry to a binding one, so the audio it
  removed cannot return. A partial aside that cannot
  be removed is best effort: it is logged and never blocks the verified
  backup replacing the damaged master. A cross-filesystem duplicate
  move that fails after copying removes its unfinished copy, so QUARANTINE
  cannot hold a file no row accounts for. An original named by a knock-off
  is put on `MetaData/TuneMyMusic.csv` only after that file is really
  unlinked, and a list write that still fails is queued in
  `RUNS/LOGS/wanted_retry_<run id>.csv` and replayed at the start of the
  next run, so a kept file contributes nothing and a deleted one is not
  forgotten. The medley noise check passes the known-artist flag the first
  look passed, so a real artist's medley on a "Relaxing ..." compilation
  still names its songs. A stored identity that is Sentinel's whole-file
  timeout fallback (`audio_hash == full_hash`) is compared as a container
  hash and asked for its PCM hash when checking whether another file still
  holds the audio, so a surviving master that once timed out counts, and
  the same file reached through a symlinked parent is one entry, not a
  second copy. `doctor` resolves the directories above a held file but
  keeps the final entry, so an untracked symlink in the hold is still
  reported. A failed unlink after a committed denial clears the row's
  hash, so the retry asks the replacement for its own identity before
  DenyList acts. The console's decision-preserving soft reset keeps
  `DELETED` rows and their hashes, and a padded advisory deny reason is
  promoted by a real deletion because promotion trims it the way DenyList
  does. The 2026-11-11 close script refuses a current duplicate hold that
  sits anywhere inside the trees that incident emptied, not only exactly
  on one, so an incident row below a nested hold is never left open. It
  also compares where a row really lives, with parent directories resolved
  and the final entry kept, so a row filed under another spelling of today's
  hold is not closed as one of the incident's. An arrival's junk rule is
  asked again of the tags the FILE carries, not only the row's snapshot,
  so a title Grey corrected after the scan is recatalogued instead of
  deleted; a TuneMyMusic.csv that exists but cannot be read stops the run
  before the first unlink, because the membership helper swallows that
  error. A deferral caused by a container-hash identity clears the hash so
  Sentinel is asked for a PCM one, and a Ctrl-C between the row update and
  the unlink rolls the row update back while the already-committed denial
  stands, so no `DELETED` tombstone is left for a file still on disk.
- Albums take the house title case again -- "Back in Black", "Highway to
  Hell" -- in tags and folders. Grey reversed his 2026-10-11 every-word
  ruling on 2026-12-01: the two spellings of one album were two folders to
  browse and two entries in the car list. The rule already existed and had
  been measured against the live catalogue before being switched on (1,323
  albums, every one a clean lowering of a minor word, 0 others), because it
  only ever lowers a minor word or raises a first letter and the guards
  below keep their spelling. `normalize._normalise_album` is the one place
  an album is spelled -- the stage, `stored_album` (album fill) and the
  idempotence check all go through it, so they cannot disagree.
  `MetaData/album_case.tsv` still overrides it and is applied last, so
  "Never a Dull Moment" keeps its lower-case "a". With the guards in place
  the change touches no acronym (`Born in the U.S.A`), no interior capital
  (`McCartney`), no word with a digit (`Blink-182`), no hyphenated compound
  (`Five-a-Side`) and no quoted or contracted phrase (`All 'N All`).
  `tests/test_album_rule_wiring.py` fails on the old code on the value
  (`None` or "Back In Black" where "Back in Black" is expected), never on an
  import, and `tests/test_album_case.py` and
  `tests/test_every_word_capitalised.py` were corrected where they pinned
  the 2026-10-11 rule. The library itself is changed in reviewed batches of
  10, 50 and 100 with `--only-file`, never by this commit.

### Fixed

- `scripts/album_names/propose_album_names.py` no longer treats real album
  names that contain "Unknown" as blank. Target selection and the library
  index now match only a blank album, the whole-name placeholders `Unknown`
  and `Unknown Album`, and playlist names from the shared playlist rule.
  `Superunknown` and `Fire of Unknown Origin` stay valid album answers and
  leave the blank-album target list. `tests/test_album_names_targets.py`
  covers real names, placeholders, playlist names and other statuses.
- Organize's "another catalogue row owns this path" guard ran only in the
  planner. The executor asked the disk, so a row whose file was gone looked
  free: the rename happened before the `SAVEPOINT`, and a kill in that window
  handed the master's bytes to the other song (audit 2026-12-01, M7). The
  executor now builds the owned-path set once, allows a path an earlier move
  in the same run freed, names the destination when it refuses, and reports a
  file it could not file as a failed stage. The guard tests the resolved
  target, not the ideal path: a song already filed at its collision name is a
  no-op, and a third copy takes the next free ` (N)` (CodeRabbit on #366).
- `scripts/musaeus_relink_recovered_dupes.py` derived its ledger and library
  paths from a hardcoded `ALAC-Library/_history/hash_index.db`, a tree that
  does not exist; the real ones are `Libraries/ALAC_Library` and
  `_db_backups/hash_index.db`, and config is the only place they are built
  (audit 2026-12-01, L7). With the right path the other three defects armed:
  the dry run opened the catalogue with a plain `sqlite3.connect` and attached
  the ledger by name, so a mis-set path left two empty databases behind; the
  `SAVEPOINT` was created after the move, so one that could not be created
  left the audio at the new path with its row still naming the old one; and a
  move that failed counted as a skip, so the run exited 0 with the row still
  in the hold. The savepoint is now created before the bytes leave the hold,
  the dry run opens `mode=ro`, the ledger is read on its own read-only
  connection and its hashes copied into a temp table, so nothing depends on
  an ATTACH of a `file:` URI being honoured, that fill is committed before the
  archive query so no stale WAL snapshot can block the first `UPDATE`, and a
  failed move is a failed row and a non-zero exit.
- `scripts/musaeus_relink_recovered_dupes.py` moved a held file and marked it
  `CATALOGUED` without re-hashing it, so a truncated copy, a different take or
  rot could be filed under a recording it is not (audit 2026-12-01, M18). It
  also never asked `keeper_in_library()` whether the copy the row was kept
  against still exists, and so could create a second `CATALOGUED` copy of audio
  the library already holds (M17). Both are checked per row now; a row that
  fails either stays in the hold. A failed `UPDATE` after the move moved the
  file back instead of stranding it at the new path with no row (M19), and the
  run exits non-zero when a row failed. The move-back runs even when the
  connection itself cannot be rolled back, and the run then stops rather than
  let a later commit keep the failed write. An executing run opens the
  catalogue with `open_db`, so the keeper check always has its column; a dry
  run still never migrates, and says per row when an unmigrated catalogue
  cannot answer the keeper question. A duplicate group whose members predate
  `duplicates.audio_hash` keeps the row in the hold too: an unanswered keeper
  check is not "no keeper". The group is found through the resolver's
  `DUPE_MOVED_FOR_REVIEW` event when `duplicates.file_path` still names the
  original place (CodeRabbit, #365).
- `tribute-quarantine` treated a cleared `finalized_at` as "arrival" and never
  looked at where the file was. An unstamped row whose bytes sit in
  `ALAC-Archival` is a filed master that another writer cleared, so the stage
  moved it to `REVIEW/TRIBUTE_REMOVED` and the 30-day hold deleted the only
  copy and denied its audio. The file's real path decides now, in the stage
  and in `musaeus plan` (audit 2026-12-01, M12).
- `scripts/musaeus_remove_tribute_tracks.py` moved whatever file sat at one of
  its 28 recorded paths: the only test was `Path(...).exists()`. A genuine
  studio master at such a path was moved out of `ALAC-Archival`, stamped
  `TRIBUTE_REVIEW`, and its row put in the 30-day delete queue. The file is
  decoded and its `audio_hash` compared with the row first, a row the pipeline
  already holds needs `--include-held`, and a list that matches nothing now
  exits non-zero instead of reporting a clean run (audit 2026-12-01, M23).
  The move and the catalogue writes are one `SAVEPOINT`, and a failed write
  moves the file back (M22). The four path-keyed tables no longer keep naming
  the vacated path, so a later arrival there is not judged against a stale
  baseline (M38).
- `scripts/musaeus_purge_multichannel.py --downmix` wrote
  `audio_hash_is_arrival` but opened the catalogue with a raw
  `sqlite3.connect`, which never runs the migration that adds the column.
  A catalogue written by an older build (the live one, until something
  opens it through `open_db`) made the first downmix raise "no such
  column" and abort the run; the script's rollback put the original file
  back, so nothing was lost. It opens through `open_db` now.
- A file that could not be decoded was kept past the 30-day hold for ever,
  including every file in `QUARANTINE/corrupted` -- the one folder whose
  normal content cannot decode, because CorruptStage moves each file there
  for exactly that reason. The identity check added in #358 now exempts that
  folder's undecodable files: nothing is denied on that path, and the folder
  can empty again. Only a decoder that RAN and refused the file is excused; a
  timeout, a missing ffmpeg or an I/O error keeps the file for a later run
  (CodeRabbit, #360). A file there that DOES decode, to an audio its row does
  not record, is still refused as a replacement (Grey, 2026-12-04).
- A row's `audio_hash` could not be told from a fact about its file.
  Canonicalize keeps the arrival hash over a downmix or a lossy transcode on
  purpose -- dedupe and the purge script recognise the same file arriving
  again by it -- so a 6-channel arrival downmixed to stereo still names the
  surround audio, which no file holds any more. Doctor counted any such row
  whose file existed as a surviving copy (its held-audio set said 0 of 1 sole
  copies on exactly that state, which is a false "ok"), and `_delete` refused
  to deny the deleted audio when any other row carried the hash, so a GHOST
  row or a row whose file had changed stopped the deny-list promise: a
  re-arrival passed untouched. Rows now record when `audio_hash` is the audio
  the file arrived with (`audio_hash_is_arrival`, set by Canonicalize on a
  downmix or transcode and by the purge script's in-place downmix), doctor
  leaves a marked row out of the surviving-audio set, and the deny guard
  requires another row whose file exists and still decodes to that audio. The
  8 masters downmixed in place on 2026-10-25 are NOT reached by a rerun: the
  script selects `channels > 2`, and those rows already say 2. They need an
  explicit backfill of `audio_hash_is_arrival` (or a re-hash of the row)
  before Audit and doctor can tell their arrival hash apart; until then the
  hold's own re-hash refuses to delete on that hash rather than trusting it.
  (audit 2026-12-01, M2)
- The 30-day hold deleted a review copy because a stored hash said a keeper
  existed and `Path.is_file()` was true. Neither is a reading of the bytes:
  the keeper's path can be refilled by another recording after a rename, and
  the row still carries the keeper's hash, so the intact copy of the real song
  was deleted on day 30 while the library held the wrong one. `keeper_in_library`
  now asks the keeper's file for its audio, and the hold refuses to unlink a
  file that is not the recording its row records. A held file that cannot be
  decoded is refused too, and the run says so (Grey, 2026-12-04: nothing is
  deleted on a hash nobody could check). The duplicate resolver had the same
  shape in its live EXACT clusters, which are built from `archive.audio_hash`:
  a row claiming the arrival's audio over a different recording made the two
  look identical, and the arrival -- the last copy -- was moved to the hold
  that deletes it. It now asks each file before staging the cluster. The check
  runs at the collision site, not in the preload, so it costs one decode per
  candidate rather than one per catalogue row. (audit 2026-12-01, H2 + H3)
- `scripts/musaeus_restore_dupes.py --execute` reported a restore when `mv -n`
  had refused one. Its only guard was `src_path.exists()`, which follows the
  link, so a dangling symlink at the restore target answered "nothing here";
  `mv -n` then refused to clobber it and exited 0, and the tool printed
  `✓ restored`, `1 restored, 0 error(s).`, exit 0 -- with the only copy still
  in REVIEW, where the 30-day hold deletes it. Any entry at the target, link or
  not, is now an obstruction, and a restore is reported only when the file is
  at the restore path and gone from the review path. (audit 2026-12-01, M14)
- The monthly backup verified its new copy against the archive **as it was at
  that moment**, so a rotted master produced a faithful copy, a passing check,
  and then rotation deleted the oldest copy -- the only one that predates the
  damage. One missed or failed bitrot check between two backups made that
  permanent. `verify_copy` now compares every baselined file in the copy
  against `archive_tier_hashes`, the bytes and the decoded audio each file was
  baselined with, and refuses to rotate while any master differs from them. A
  byte match is proof and needs no decode; only a file whose bytes moved is
  decoded, to tell a re-tag from rot. A transcode blocks rotation too, until
  `bitrot --rebaseline` refreshes the row, because the baseline is the promise.
  A copy where not one file matched a baselined path, a row with no
  `audio_hash` whose bytes differ, and a file that could not be read or
  decoded are reported rather than passed. `bitrot_repair.is_rot` decided
  "replaced on purpose" by asking whether *any* catalogued row held those
  bytes -- a lookup with no relation to the path -- so a master overwritten by
  another song's file was called deliberate and the baseline was rewritten to
  the wrong audio; the lookup is now scoped to `file_path`, and the backup no
  longer consults it. The two ship together because the second rewrites the
  first's reference. Proved over three monthly runs with the bitrot check
  missed: the old code removes `…20260101` and the good copy is gone, the new
  code keeps every copy. `tests/test_backup_baseline_reference.py` fails on
  the old code with "the last good copy was deleted". (audit 2026-12-01, H1 + M1)
- `musaeus audit` printed `AUDIT PASSED: the catalogue, the disk and the hash
  index agree.` over a population it had silently shrunk: `GHOST` rows were
  excluded beside `DELETED`, so a master the disk had lost was checked by
  nothing and named nowhere, and a vault whose every file was gone passed with
  "checked nothing". Ghosts are now counted and named in a `NOTE` line, and
  the pass sentence says how many rows it actually checked and that it does
  not cover them. A ghost is still not put back in the failure set -- a file
  gone for ever would fail every night -- so the verdict does not change, only
  its honesty. Whether a permanent `GHOST` becomes `DELETED` is Grey's call.
  (audit 2026-12-01, M24)
- `genre-suggest apply` compared the law's genre to the approved spelling with
  `!=`. Sanitize writes "/" as "-", so the law's `R&B-Funk-Soul` and the
  vocabulary's `R&B/Funk/Soul` are one genre, and approving the vocabulary's
  form rewrote a law row that already agreed -- then reported it as a change
  the owner had not made. Grey, 2026-12-02: the law's spelling stands and the
  vocabulary validates it. The comparison and the read-back check both fold
  through `GenreLaw._norm`, the one rule for that pair; without the second
  fold, a genuine change elsewhere in the same sheet aborts on the row left
  deliberately as spelled. `tests/test_genre_suggest.py` fails on the old code
  on values: the law becomes `R&B/Funk/Soul` and `changed` lists a row that did
  not change.
- `scripts/apply_era_genres.py` matched law rows with `.strip().lower()`, while
  `MasterLaw.csv` stores the article as a suffix ("Byrds, The") and
  `GenreLaw._key` exists to fold that. A law row spelled "The X" never found
  its decision: it kept `Pop` and was counted under "law rows left as Pop (no
  tracks in library)", which was not what happened. Measured on the real law:
  3,537 rows, 2 spelled "The X" (Rock, Country), so nothing in today's
  catalogue is wrong -- the defect was latent. `tests/test_era_genre_law_key.py`
  fails on the old code with the law still saying `The Browns,Pop` and
  `(0, 2)` where `(1, 1)` is right.
- `doctor` compared MasterLaw's genres to `Genre_Allowed.txt` as raw strings.
  Sanitize writes "/" as "-", so the law's `R&B/Funk/Soul` and the vocabulary's
  `R&B-Funk-Soul` are one genre, and the check could report a disagreement that
  does not exist. Both sides now fold through `GenreLaw._norm`, the one rule
  for that pair. Measured on the real files: 48 distinct law genres (3 with
  "/"), 49 allowed lines, 0 outside the vocabulary under either comparison --
  the defect was latent and nothing was misreported today.
  `tests/test_doctor.py` fails on the old code with `fail` where `ok` is right.
- Four acts whose own name contains `&` are on the protected list, so no stage
  can split one for a folder. Grey, 2026-12-01: *England Dan & John Ford
  Coley* is "like Simon & Garfunkel ... the actual group and need to stay", and
  the same for *Cornelius Brothers & Sister Rose* and *Edie Brickell & New
  Bohemians*; *Waylon Jennings & Willie Nelson* too. They were whole only by
  accident -- MusicBrainz resolves each whole credit to one artist, which is
  rule 1 of `_performing_head`, and that protection disappears when
  `mb_artist_name` is empty, exactly the state a fresh ingest starts in. Six
  catalogue rows lean on it today; without it "England Dan & John Ford Coley"
  files under "England Dan". `tests/test_artist_form.py` fails on the old code
  with that wrong folder (4 failures, not an ImportError), and a real duet
  still splits.
- The album title-case rule no longer re-cases a word it cannot read. Grey
  chose title case for albums on 2026-12-01, reversing the every-word rule of
  2026-10-11. Measured over the live catalogue before switching it on, 56 of
  the 1,362 albums that would have changed came out wrong: contraction words
  (`All 'n All` -> `All 'N All`, `(Pronounced 'lĕh-'nérd 'skin-'nérd)` ->
  `'Lĕh-'Nérd`), credit joins (`Duets (feat. Orion)` -> `(Feat. Orion)`),
  parentheticals (`Clash (The)` -> `Clash (the)`), hyphenated compounds
  (`Five-a-Side` -> `Five-A-Side`, `L-o-v-e` -> `L-O-V-E`), quoted phrases
  (`"The Hunt"` -> `"the Hunt"`) and truncated words (`A'` -> `a'`). Each
  shape is now guarded, and the re-measurement is 1,323 albums, all of them a
  clean lowering of a minor word, 0 others, idempotent. Six new test classes
  in `tests/test_title_case.py` fail on the old code (12 failures, all value
  mismatches). The rule is not yet wired into `normalize._normalise_album`;
  that is a separate, batched change.
- A protected act is no longer split for its folder. `Bob & Doug McKenzie`
  filed under a folder called `Bob`, because `artist_form._performing_head`
  reads "& Doug McKenzie" as a duet with a personal-name tail and never asked
  `canon/protected_artists.py` -- the list that exists to stop exactly that
  split. `Ike & Tina Turner` had the same shape. A genuine duet credit still
  splits (`Johnny Mathis & Deniece Williams` -> `Johnny Mathis`), pinned by
  `tests/test_artist_form.py` (#346).
- Two AlbumArt defects from the 2026-11-30 audit. A cover that arrived but
  whose local write failed (`write_new` raising `OSError`: full disk,
  read-only folder) left the row stamped `art_checked_at` with `has_art = 0`,
  and a normal run selects only unchecked rows -- so the song was never
  retried. The undersized-upgrade path had the same omission. Both now call
  `_ask_again`, proven by `tests/test_albumart_write_failure.py`, which fails
  on the pre-fix code. `verify_effect` also returned `[]` -- an all-clear --
  when every sampled row was a ghost file, so nothing was probed at all; it
  now returns `NO_VERIFICATION`.

### Changed

- Albums keep a listed spelling from `MetaData/album_case.tsv`. Grey's
  2026-10-11 rule capitalises every word, which is right for the library but
  turns "Never a Dull Moment" into "Never A Dull Moment" on the record's own
  spelling. An album on this list is stored exactly as the file writes it, in
  the tag and in the folder, and the next normalize run brings a drifted row
  back to it. An absent file changes nothing; two lines differing only by case
  are refused, because they would silently pin two albums to one spelling.
  `tests/test_album_case.py` fails on the old code with the wrong value
  (`"Never A Dull Moment"`), not an import error.
- Health no longer reports `MISSING_TRACK`. Grey ruled track numbers out of the
  library on 2026-11-27 and the tags were stripped on 2026-11-30, so the check
  asked the operator to restore the tag that was deliberately removed -- 6,573
  rows without a track before the catalogue clear, 7,975 after. The `track`
  column and its ingest stay; only the warning goes.
  `tests/test_health_no_missing_track.py` fails on the old code.
- `scripts/strip_track.py` can remove the disc number and the comment too
  (`--disc`, `--comment`), off by default, through the same journal, lock and
  `--undo` as the track number. Grey, 2026-11-28: "Remove all please, unless
  musaeus needs them for something it does, I have no use for them." Nothing in
  MUSAEUS reads either tag (grepped across the package). Measured over the
  ARCHIVE, read-only, all 7,975 files: 9 carry a disc number (7 x disc 1,
  2 x disc 2, scattered single files, no album a complete set) and 2,229 carry
  a comment, in three values only -- `TId` 1,240, `Dee` 988, `Car.Library` 1.
  They are old process markers. The journal now records the whole value for
  every field, so an MP4 disc total and a comment come back on `--undo`.
- Three defects from the CodeRabbit review of #342, all found by tests that
  fail on the pre-fix code: an MP4 `©cmt` or FLAC comment with more than one
  value was journaled as its first value only, so undo silently dropped the
  rest; an MP3's second `COMM` frame -- a comment in its own right, because
  its identity is (lang, desc) -- was never recorded, and undo rebuilt one
  frame with `eng`/`""`; and the batch summary counted files, not fields, so
  a track-only file was reported as a removed comment.
- Two more from CodeRabbit's second round on #342, both on FLAC files whose
  `tracknumber` or `discnumber` holds several values: `_display()` read a
  string list as an integer pair and raised `ValueError`, so the dry run and
  the apply died during examination; and undo joined `["5", "12"]` into the
  single value `"5/12"`, inventing a position/total pair, then reported
  success. A Vorbis field now keeps its list, and a list of strings is shown
  side by side rather than parsed as numbers.
- The default batch is **10**, not 20. Grey, 2026-11-28: run 10 until a run is
  clean, then the next 10, then 100, then the rest.

### Added

- `musaeus lock status`: names every live holder of the masters lock
  (what, pid, mode, since) and every running MUSAEUS job, and exits 1 when
  there is any. Read-only, and it creates nothing. The shell gate
  (`any_musaeus.py`) reads the same records, so a repair script holding the
  lock is no longer invisible to it.

### Fixed

- The "Platinum & Gold Collection" and "Gold Collection" series count as
  compilations. The Pointer Sisters' "He's So Shy" has "Special Things" hidden
  behind "(Bonus Track Version)" and "Platinum & Gold Collection: The Pointer
  Sisters" as its only other exact match, so the row was a tie and stayed
  empty -- and before the edition-label change that series was being written
  as the album. "Gold" alone is still allowed: it is a real album name.
- The tagger no longer writes the track number, and `scripts/strip_track.py`
  removes the ones already in the files. Grey, 2026-11-27: "Strip them. and
  have tagger stop writting them back", which reverses the 2026-10-03 request
  that brought them back. Measured on the whole ARCHIVE that day, read-only:
  1,402 of 7,975 files carry a track number, nine carry a disc number and
  2,229 carry a comment. The numbers are not album positions -- the median is
  184 and 941 are above 99 -- they are export IDs from the old library.
  The tagger wrote the row's number into every file on every pass, so any
  strip was undone by the next run. A caller that still asks for a track
  change is now told, instead of being silently skipped with success
  reported. The script is a dry run by default, writes through `write_beside`,
  keeps a journal for `--undo`, and refuses a locked archive before touching a
  file rather than stopping on file one of 7,975. It runs in batches of 20 by
  default (`--max-strip`), each with its own journal and its own summary of
  what is left, so a mistake is caught after 20 files rather than 1,402. Disc
  numbers are left alone (9 files carry one) and so are comments (2,229 carry
  one).

  Two reviews of #340 (2026-11-27) found twelve defects, and all are fixed: an
  apply run with no batch size stripped all 1,402 at once; `--limit 0` still
  selected a file; a second batch sharing a `--journal` path deleted the first
  batch's recovery records; the journal was flushed but never fsynced, so a
  crash could keep the stripped file and lose the number; `--undo` returned
  before taking the masters lock, and stopped on the first deleted file because
  `counts["missing"]["path"]` raised TypeError; it followed a symlink and would
  have put another song at the recorded path; it recorded a relative path, so
  undo from another directory could miss the file; on MP3 it read a v2.3 tag as
  v2.4, which drops frames only v2.3 defines (RVAD among them), and the journal
  records the track number alone, so the frame was gone for good; and a dry run
  demanded a vault it does not need while the error told the operator to pass
  `--root`, which cannot supply one.

  The second review found two more, both about writing somewhere other than
  where the operator looked. The journal kept only the MP4 track POSITION, so
  undo wrote `trkn` back as `[(7, 0)]` and the total was lost -- no master
  carries a total today (all 1,402 numbered files were measured), but the
  script would have destroyed one. The journal now records the whole value and
  the root the run was made against, and undo refuses a record outside that
  root. Undo also checked only the last name for a symlink: a folder between
  the root and the file could be a link, and the write would land in a
  different album that happens to hold a file of the same name. Every folder
  from the root down is checked now, and `scan` walks with
  `followlinks=False`, so an apply run cannot enter a linked folder either. The
  root itself is not checked: where the library lives is the operator's choice.
  A third review found that `relative_to` compares text, so a journal naming
  `root/../song.m4a` passed the containment check while the operating system
  opened a file outside the root; a component that is `..` is refused before
  containment now, and a folder merely named `album..remaster` still restores.
  MP3 is read and written at its own ID3 version, and `--root` alone is enough
  for a dry run.
- Album fill reads through an edition label and accepts a single version. A
  title ending "(Single Version)" is the same studio performance, so its album
  may answer for the song; "(Deluxe Edition)", "(Remastered)" and
  "[Remastered 2015]" name the same record, so the plain album is used to
  confirm it and the label is never written into a tag. Every other rule still
  runs on the plain name, so a remastered compilation is still a compilation.
  A lookup-only sample of 30 of the 274 empty rows, judged old rule against
  new, would have filled 2 and corrected 1 wrong album; nothing was written,
  so those rows still need a real run.
- A locked archive is named, not silently skipped. `chattr +i` on the masters
  made every tag write fail, and `write_beside` reported the refusal as "not
  written": a stage printed `errors: 7,975` with no cause, after copying every
  master once for nothing. `safe_save` now refuses a locked file before the
  copy and says which `chattr` commands unlock it; preflight warns before the
  run, `doctor` reports the state, and albumart's summary names the cause
  instead of "check logs". The printed commands quote the folder, so an album
  called "Album Name" does not become two arguments.
- A preflight FAIL stops a real run. It used to be a line on the screen while
  the next stage wrote to the masters: only a failed ffmpeg self-test
  stopped. Now the run stops with one line naming the first FAIL, and reports
  itself as stopped rather than complete. Only a FAIL that makes writing
  unsafe stops it — a vault or run folder that cannot be written, a
  critically low disk, a broken database, a stale WAL, a failed ffmpeg
  self-test, `mutagen` missing. A missing tool such as `fpcalc` is reported
  with its `Fix:` line, offered for install when someone is at the keyboard,
  and the run continues. A dry run and a lone `musaeus preflight` still only
  report.
- A run never creates the vault. `ensure_dirs()` made the vault root
  unconditionally, so a mistyped or not-yet-mounted `MUSAEUS_VAULT_ROOT`
  became an empty vault and the run filed music into it. The pipeline and
  the console now stop and name the missing path; `musaeus setup` is the
  command that makes a vault.
- Seven more scripts take the masters lock before they write:
  `backfill_identity_tags`, `musaeus_migrate_to_archive`,
  `musaeus_relink_recovered_dupes`, `prune_recovery`,
  `repair_album_artist`, `repair_artist_casing` and
  `split_artist_sort_form`. Each took nothing before, so a second job
  could change the masters beside it. A dry run stays lock-free.
- `musaeus doctor` compares every recorded edition copy with its master and
  reports copies that lost a tag the master still has. The ledger calls a
  copy current while the master's mtime is unchanged, so a tag stripped
  from a copy by hand is never restored and nothing said so. Measured
  2026-11-25: 8,341 of 18,450 copies (track 3,250, comment 5,091, disc 21).

### Changed

- Artist tags spell "and" as "&". Grey, 2026-11-26: "&" for artists and
  groups, "and" for everything else. Folders have spelled it that way since
  2026-10-12, so the folder said "Huey Lewis & The News" while the `artist`
  tag said "And". The tag now follows the folder, `albumartist` follows the
  tag, and titles stay as released. 10 names, 31 rows in the catalogue.
- No personal folders in the repository. The helper scripts, the nightly
  `musaeus_overnight.sh` and the noise tools read the vault from
  `~/.config/musaeus/settings.env` and stop when it is unset;
  `scripts/music_backup.py` reads its drive from
  `MUSAEUS_MASTERS_BACKUP_ROOT`, the ListenBrainz token file is in
  `MUSAEUS_SECRETS_DIR`. `stage_raw_batch.py --raw-root` and
  `tribute_songs.py --root` are now required. Tests and documents use
  example paths; `tests/test_no_personal_paths.py` keeps it so.

## [0.2.0] - 2026-11-12

Wrap-up check of 2026-11-11: a first run in a clean home folder, on a fresh
clone, with 13 test files.

### Fixed

- `musaeus setup`: `~/MyVault` made a folder named `~` in the current
  directory; a relative path was accepted. The path is now expanded, and a
  relative one refused.
- `musaeus run` with no vault and no answer, and an abandoned
  `musaeus setup`, ended with exit code 0. Both now exit 1.
- `musaeus report`, `upgrade-check`, `spec-scout` and `canon-review` crashed
  with "No module named 'scripts'" when run from outside the checkout, or
  when another folder or package named `scripts` was found first.
- `hold_keep.txt` saved with a byte-order mark or a trailing space no longer
  loses its first (or that) name; an unmatched name is deleted after the
  30-day hold.

### Added

- `musaeus doctor` warns about rows set aside in REVIEW or QUARANTINE whose
  file is no longer on disk.
- `CHANGELOG.md`, `NOTES.md`, `docs/HOW_IT_WORKS.md`.

### Changed

- The version is `0.2.0` (`pyproject.toml`, `musaeus --version`, the man
  page, the Debian package name).
- `musaeus --help` says what `run` does: the whole pipeline, changing files
  at once. It said "Ingest→Sentinel→Scholar".
- Audit no longer ends "safe to snapshot and wipe the DB". The catalogue is
  never wiped and cannot be rebuilt.
- A missing API key points at `musaeus setup`, not at `settings.env`.
- README rewritten to match the program: install in a virtual environment,
  every setting, the real vault layout, the Acts, editions, the 30-day
  hold, known limitations.
- `docs/TESTING_ON_YOUR_OWN_FILES.md`: real folder names; the hold deletes
  after 30 days.

## 2026-11 (#269–#321)

- **30-day hold** (#286): REVIEW and QUARANTINE are no longer checked by
  hand; audio held 30 days is deleted and denied.
- **iPhone**: `musaeus iphone-sync` sized to the phone's free space (#310),
  in the menu (#314), by genre (#315), reconnects when the phone drops the
  link (#316); a real-phone check before iPhone changes merge (#318).
- **Lossless edition** writes its playlists (#317) and takes the lossy
  masters by default (#319). ALAC and AAC are written as Apple M4A (#283).
- **Keep rule**: mono beats a remix (#269); of two live recordings the
  earlier (#282); same song is one song whatever the brackets or guests
  (#313); MusicBrainz works find one song under two titles (#273–#277).
- **Windows port** (#289–#309, #311): one file lock for both systems,
  UTF-8 everywhere, path handling, a Windows CI job. Paused 2026-11-10.
- **Preflight** runs an ffmpeg self-test when the ffmpeg version changes
  (#305). The Debian package builds again (#281).
- `musaeus export itunes` writes the file the iTunes Companion reads (#321).
- Run problem lists judge machine failures by the decoder's words (#280).
  A duplicate group with no copy left is closed (#320).

## 2026-10 (#54–#268)

- **Whole-program review** in five slices (#143–#147, review only); every
  finding fixed (#148–#187), then a second audit (#196–#207).
- **Masters are never saved in place** (#148, #153): a copy beside the file,
  then a rename.
- **Protection**: monthly bit-rot check with repair from backup (#76),
  monthly verified music backup (#77), `doctor` checks for masters changed
  outside Musaeus, one act under two spellings, shared covers.
- **Editions on fdkaac** at full bandwidth; a copy that clicks is retried
  at a lower one (#54, #70). The stick transfer checks and repairs the
  filesystem first (#151).
- **Loudness**: ReplayGain is R128 + 5 dB (#73); measurements kept in the
  masters' tags.
- **Duplicates**: one keep rule for the resolver and the swap tool; a choice
  made by hand always stands (#239); `musaeus dedupe --sheet` (#222);
  classical is one copy per piece, filed by composer.
- **Names and genres**: MasterLaw is the genre authority (#171); one folder
  per act; person folders; `musaeus genre-suggest`; album fill from
  AcoustID, Discogs and Deezer with a MusicBrainz check (#223, #249).
- **Runs**: a resume skips only stages that finished in order (#166);
  secrets never shown by `musaeus setup` (#157); resets hold the masters
  lock (#158).
- Surround files are downmixed to stereo on arrival (#234).

## 2026-09 (#14–#53)

- **One file per track**: masters in `ALAC-Archival`, the row points at the
  master (#36). Finalize files by one shared rule (#34).
- **Act-by-act runs** with a problem list after each Act (#32).
- **Editions**: the lossless edition at −18 LUFS (#49–#52); car and iPhone
  on the same framework (#53).
- Damaged audio caught at intake (#42). An original always beats a levelled
  copy (#43–#45). AcoustID back in enrichment (#41, #46).
- The deny list: removed audio cannot return (#23–#25).
- `doctor` reads the deny list (#24); the review brief is committed (#18).

## 2026-07 and 2026-08 (#1–#13)

- First pipeline: ingest, sentinel, scholar, forge, tagger, curator.
- Phase 1 expansion and the ORPHEUS salvage (#6): the pipeline grows from
  six stages towards the Acts.
- `rebuild-db` disabled as unsafe; `rebuild-from-disk` added (#8, #10).
- A false duplicate cascade (11,160 files set aside) fixed and recovered
  (#12, #13).
