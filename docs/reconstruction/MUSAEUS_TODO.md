# MUSAEUS — TODO

**Merged 2026-09-07.** This file was two: MUSAEUS_TODO.md ("execution order,
defers to OPEN_ITEMS for what is open") and MUSAEUS_OPEN_ITEMS.md ("source of
truth on what is open, execution order lives in TODO"). Each named the other
as authoritative, so neither was, and both had drifted — OPEN_ITEMS still
listed the no-genre rows and the advisory deny entries as open when both were
closed. That is the same two-places-disagreeing failure that produced every
bug found this week. One file now. MUSAEUS_OPEN_ITEMS.md is archived.

Counts in the body below were verified against the live vault on
**2026-09-07** and have NOT been re-verified since. Where a number matters,
read "State on 2026-10-11" immediately below — it supersedes them,
and every count in the older "State on …" sections below it. (The file name
still says 2026-09-23 so links to it keep working; the 09-23 copy is kept in
`~/Desktop/MUSAEUS_HANDOVER_2026-10-03/doc_backups/`.)

~~**Claude Opus 5 access ends 2026-09-08. Kiro runs ~30 days after.**~~
**Superseded 2026-09-14:** the subscription was renewed and the September
deadline passed without incident. Items written as "before Sept 8" were
written under a deadline that no longer exists — the priority order still
holds, the urgency does not.

**The working target is now 2026-10-11** (Grey, 2026-09-14): *"Hopefully you
and I will be wrapped up by October 11."* That is roughly four weeks, and it
is a target rather than a cliff — nothing is lost if it slips. Read every
"before the 8th" below as "before the 11th of October", and read the ordering
as still correct.

**Wants live in `MUSAEUS_WISHLIST.md`, not here** (split 2026-09-07). The
line is: a TODO item has a cost if left undone — something is unprotected or
a check is lying. A wishlist item has none; the library is correct without
it. Given limited time, take the TODO.

---

## State on 2026-10-11 — the whole program reviewed and fixed; genres and names settled by Grey

**Measured against the live vault on 2026-10-11.** It supersedes every count below it. Working notes: `~/Desktop/MUSAEUS_HANDOVER_2026-10-03/HANDOVER.md`, from "2026-10-10" on.

| | |
|---|---|
| CATALOGUED (one row per master) | **8,819**; no other statuses |
| distinct artists | 1,571 (before the canon/combines below are applied) |
| CATALOGUED with no genre | 2 |
| CATALOGUED with no album name | 258 |
| lossy masters | 252 (left out of the Lossless edition) |
| `TuneMyMusic.csv` (wanted list) | 635 songs |

| edition | files |
|---|---|
| `ALAC-Archival` (masters) | 8,819 |
| `ALAC_Library` (Lossless) | 8,567 |
| `CAR_Library` | 8,819 |
| `iPHONE_Library` | 8,817 |

**Backups:** `1-ALAC-Archival.2026.10.10` on NUC8TB (Grey's copy, made before the deletions of 10-10 settled). Grey's own `Complete tunage` copy is on NUC8TB; it was removed from FORGE2TB on 10-10.

### What happened, 8 to 11 October (PRs #148–#176)

- **The program was reviewed end to end** in five slices (review-only PRs #143–#147, never merged): A writes to masters, B intake and detection, C enrichment and network, D program core, E data. Every finding became a fix PR, and every fix PR had its own pre-merge review whose findings were fixed in the same PR. Reviews are saved in the handover folder (`code_review_2026-10-1*_slice*.output`).
- **Masters are never saved in place** (#148, #153): Forge, Tagger, BPM, IdentityTag and AlbumArt write a copy beside the master and rename it over (`musaeus/safe_save.py`).
- **A machine failure is not damage** (#162): ffmpeg missing, a timeout or an I/O error no longer sends a healthy master to QUARANTINE; the decode never reads the terminal.
- **What a run counts as done** (#166): a resume skips only the stages that finished in order from the start; any audio waiting in INBOX starts a fresh run; a stage whose effect cannot be confirmed fails the run.
- **Locks and transactions** (#158–#160): resets and `rebuild-from-disk --promote` hold the masters lock; database migrations and the promote are one transaction each.
- **Secrets** (#157): `musaeus setup` never shows a key; `credentials.env` is mode 600 and saved atomically.
- **Enrichment** (#170, #172): MusicBrainz releases are found by artist id (none had been, 0 of 10,713); an outage is never "not found"; AcoustID picks a recording only on the whole artist and the file's own title.
- **Doctor, read-only, three new checks:** masters changed outside MUSAEUS (#169; live: Grey's own 1,843 tag edits of 10-09/10), one act filed under two spellings (#174), song sort names that differ from the title (#175; 79, Grey: fine as they are).
- **Covers** (#176): a cover's size is recorded whenever it changes; 8 stale sizes re-measured.

### Decided by Grey (10 and 11 October)

- **Genres:** MasterLaw is the authority, and a genre the law set follows the law when it changes (#171); only a genre Grey chose by hand is frozen. Credit lines take their lead artist's genre (44 lines aligned). Grey's own changes (John Lennon Rock, Cher Pop, …) and chat2's reviewed answers for 151 artists of Folk, Folk Rock, Disco/Electronic, Psychedelic Rock and Soundtrack are in MasterLaw; 4 left as they are (Disco Fever, Laurent Aknin, Sylvia King, Ulrik Lundström).
- **Names:** one folder per act, first artist only, "&"/"and" as MusicBrainz writes it (Jan & Dean, Question Mark & The Mysterians, Run-DMC, José Feliciano, Ricky Nelson, Bob Seger). Jazz trios/quintets and credits join their leader (Oscar Peterson, Miles Davis, Thelonious Monk, Stan Getz, Billie Holiday); Waylon Jennings & Willie Nelson keeps its credit, filed under Waylon Jennings; C & C Music Factory keeps a whole folder.
- **Dedupe:** a choice is carried out at once; a keep settles only the copies Grey saw; auto leaves everything to the resolver.
- **The stick** will carry the MUSAEUS car edition, with the new check-and-repair (#151), as the last job.

### Open, in the order agreed

**Updated 2026-12-18:** items 1–3 are complete; 4–6 remain operational/owner steps.

1. ~~Grey's code review of everything merged since `3e45013`~~ — **done**: the rest of the program was reviewed end to end in five slices A–E (#143–#147), with follow-up fixes reviewed through #390. The brief (`docs/REVIEW_BRIEF.md`) now marks the old coverage and B-4 safety notes as historical/closed.
2. ~~Build "genre suggestions"~~ — **implemented**: `musaeus genre-suggest generate` / `apply` (`musaeus/genre_suggest.py`, `tests/test_genre_suggest.py`); approved rows are still loaded only by an explicit owner command into MasterLaw.
3. ~~Grey to decide: album names every word capitalised too (tags and folders), or folders only~~ — **decided and implemented**: title case / `stored_album` in one place, with `album_case.tsv` for per-album rulings (`tests/test_album_case.py`, `tests/test_every_word_capitalised.py`).
4. `scripts/clear_law_genre_stamps.py --execute` (dry run: 1,704 law-set stamps), then a full `musaeus run` over ALAC-Archival with an empty INBOX: applies the canon, MasterLaw and filing changes in place. No re-encoding.
5. `musaeus edition-build car` (retags/moves the changed copies), then the stick, last.
6. Next batch: USB1_Curated_RAW.

Known and accepted: 117 doubled rows in the duplicates table (harmless); NearDupe and AcoustID keep their own pair checks; an MP3 with no ID3 tag cannot be tagged (every master is .m4a); MusicBrainz rows closed before #170 need reopening once to find their releases.

### The lesson, again

Each fix PR was reviewed alone, and the reviews kept finding that the fix of one finding broke another rule somewhere else -- a guard test, a fixture's date, the article rule. Two authorities that must agree again: MasterLaw's credit lines had never learned Grey's 10-06 one-genre-per-artist edits, and would have undone them on the next run. When a rule changes, ask which other file still holds the old one.

---

## State on 2026-10-07 — library settled, backups and bit-rot repair automatic; v1 nearly done

**Measured against the live vault on 2026-10-07, morning.** It supersedes every count below it. Working notes: `~/Desktop/MUSAEUS_HANDOVER_2026-10-03/HANDOVER.md`, sections 40–45 and after.

| | |
|---|---|
| CATALOGUED (one row per master) | **8,898**; no other statuses (review folder empty) |
| distinct artists | 1,592 |
| CATALOGUED with no album name | 266 (each with its own picture; Grey: leave) |
| CATALOGUED with no genre | 5 |
| CATALOGUED lossy masters | 258 (all on the wanted list) |
| bit-rot baselines | **8,905** (2026-10-06; 7 since deleted read as "missing" until the delete tool drops them) |
| `TuneMyMusic.csv` (wanted list) | 635 songs, brackets removed, duplicates (classical by catalogue number) removed |

| edition | files |
|---|---|
| `ALAC-Archival` (masters) | 8,898 |
| `ALAC_Library` (Lossless) | 8,640 (lossy masters left out) |
| `CAR_Library` | 8,898 |
| `iPHONE_Library` | 8,896 (Muddy Waters "You Need Love", Smokey Robinson "Going To A Go Go": flagged as encoder clicks at every width; Grey: leave) |

**Backups:** dated copies `2.-MUSAEUS_ALAC_Archive_20261006` on NUC8TB and USB2 (0 differences; USB2 has `BACKUP_MANIFEST.sha256` for `verify_backup.py`). The nightly `backup-tiers/nuc_backup.sh` covers /home and /etc only (music excluded); its retention is now daily 14 / weekly 6 / monthly 1 / yearly 1.

### What happened, 4 to 7 October (PRs #55–#77)

- **Duplicates:** dupeGuru's reports showed three gaps in the finder (credits with a collaborator, same-take live copies, "at the" read as live) — fixed (#66). The resolver now ranks by Grey's keep rule (#67): format, an original over an old −18 LUFS copy, studio then remaster then live, sample rate, the longer copy (≥ 2 s), the copy in place. Grey's 53-group sheet applied; the review folder deleted (607 + later batches); 3 better review copies swapped in.
- **Names:** the 36-character cut in the USB1 source tags found and 14 titles completed; artist names repaired (Kool, Little Feat, Sam & Dave, Ray Parker Jr, The Jacksons, Del-Vikings, Spinners, Payolas …) with `scripts/consolidate_artist_folders.py` — `artist_canon.tsv` alone only acts in Act 1. 51 album folders split by capital letters made one; one genre per artist (Stevie Ray Vaughan: Blues).
- **Covers:** 223 songs wore other albums' pictures (one on 159 songs by 108 artists): 182 arrived that way, 41 came from AlbumArtStage reusing a flat inbox folder's cover.jpg. All replaced (album cover, then song search, then a picture of the artist); 61 compilation pictures on songs with no album replaced by artist photos.
- **Loudness:** every master's `replaygain_track_gain` held the −23 LUFS gain (5 dB too quiet in ReplayGain players) — fixed in the writer and on all 8,905 masters (#73); the edition ledger's measurements now also live in each master (`MUSAEUS_LOUDNESS_MEASURED`), never in the copies.
- **Damaged Faltermeyer "Axel F" masters** (header 181.7 s, audio 109.8 s) found by the measured length check (#69) and deleted; the good ALAC copy stays.

### Rules now in the program (so they hold for new music)

- One genre per artist: a credit takes its lead artist's MasterLaw ruling (#71).
- One album spelling per artist: the one already filed, else the official style (#71).
- A folder's cover.jpg only for a one-album folder; `musaeus doctor` warns on a picture shared by 4+ artists (#72).
- No album cover found → a picture of the artist: Wikipedia music page first, then Deezer's exact name with the most fans (#74).
- A title cut short at the source is finished from its MusicBrainz recording (TitleCompleteStage, enrichment, #75).
- `musaeus bitrot` repairs rot from the newest backup copy whose audio still matches (#76); monthly user timer `musaeus-bitrot.timer` (the 15th, 04:00).
- The masters back themselves up to NUC8TB monthly, checked, keeping the newest two (#77; `musaeus-music-backup.timer`, the 1st, 03:30).
- USB stick: `transfer_to_usb.py --no-format --sync` (#68), dry run first.

### Findings carried from the September ultrareview (PRs #21, #22), re-checked 2026-10-07

Each was re-run against the code of 2026-10-07 with the triage's own reproduction scripts
(the duplicates script given audio identities and the masters' root, which today's resolver needs).

| # | Finding | 2026-10-07 |
|---|---|---|
| R1 | A CROSS_BATCH group merged with a NEAR group: the incoming duplicate is kept and another song moves | fixed (#81) |
| R2 | Organize and Finalize name paths differently | fixed (agree on all four cases) |
| R3 | Merged groups update only the first group's rows | fixed |
| R4 | `DupeResolverStage.verify_effect` returns "nothing wrong" when it sampled nothing | fixed (#81) |
| R5 | The resolver's "relocated" query can never match (`dupe_resolver.py`, `rowid IN`) | fixed (#81) |
| A | `musaeus/safety`: tag-captured files can never pass the boundary's precondition (`tagged:` identity vs SHA-256) | fixed (safety PR) |
| B | Finalize and canonicalize root the boundary at the vault, the checkpoint at STAGING: the checkpoint is never consulted; rollback can lose files | fixed (safety PR); also: undoing a move whose copy was removed no longer quarantines its origin |
| F1 | `_restore_tags` crashes on MP3 and FLAC | fixed: FLAC restores; MP3 is checkpointed by copy |
| F2 | A quarantine journals no result digest, so rollback overwrites newer content | fixed: rollback goes through `restore_quarantined` |
| F3 | `write_bytes` treats a vanished checkpointed file as new | fixed |
| F4 | Rollback catches only `CollisionError`; any other error aborts the rest | fixed |
| F5 | `sha256_file` duplicates `hasher.file_hash` | nit |
| F6 | The operation journal re-reads itself on every append (4,000 appends: 44 s) | fixed: linear (4,000 appends: 3.5 s, the fsyncs) |

### Findings of the October reviews (2026-10-07)

Local `/code-review` runs on the review slices #86 (masters), #87 (protection) and #88 (editions), and one on
`docs/REVIEW_BRIEF.md` (B-). "Reported" is the reviewer's claim, not yet re-checked here; the
reviewer wrote "confirmed" when it ran something.

| # | Finding | Status |
|---|---|---|
| 86-1 | TributeQuarantine (Act 1) rescanned filed masters; would have moved Dean Martin "Sleep Warm" | **fixed #89** (checked on the live library) |
| 86-2 | `cross_dupe.py:104`: any file at a ledger path counts as the master's twin, audio never checked | **fixed #97** |
| 86-3 | `dupe_resolver.py:1008`: a group whose members are all CROSS_BATCH gets no keeper; all move | **fixed #92** (my regression from #81's R1) |
| 86-4 | Restore scripts put raw paths in double quotes; `$` stops them, `$(...)` would run | **fixed #89** |
| 86-5 | NearDupe's "is this live?" reads the title only, the resolver title and album | **fixed #113** |
| 86-6 | The resolver never checks that the keeper's file exists | **fixed #98** |
| 86-7 | `keep_rule.decide` skips the shared-loudness check (the 2026-09-26 swap incident shape) | **fixed #110** |
| 86-8 | `keep_rule.LOSSY` misses wmav1, ac3, eac3, musepack, amrnb | **fixed #110** |
| 86-9 | A 'keep' set in `musaeus dedupe` is ignored by the resolver; 'a' is lowercased into auto-resolve | **fixed #114, #123**: keys are case-sensitive and auto uses the keep rule (#114); the console writes `keep_user`/`archive_user` and the resolver carries them out: a kept copy is the keeper, archived ones move (#123). Follow-ups from the review of #123: #130, #131 (R-2 to R-7, R-11, R-14) |
| 86-10 | An interrupted resolver run: files moved, rows rolled back, no log or restore script | **fixed #102** |
| 86-11 | An interrupted Finalize: the re-run makes a "(2)" copy and the first is untracked (also 87-2) | **fixed #101** (rollback half #100) |
| 86-12 | Organize renames before updating rows; a kill can strand up to 49 masters | **fixed #103** |
| 86-13 | Transcode writes the final file directly, no `-nostdin`, sample rate and channels unset | **fixed #124**: `-nostdin`, written to `.part` then renamed, stereo at 44.1 or 48 kHz |
| 86-14 | Finalize's `verify_effect` samples the newest rows, not this run's | **fixed #115** |
| 86-15 | Canonicalize's truncation check compares two metadata durations | **fixed #116** |
| 87-1 | `scripts/merge_case_duplicate_albums.py` deletes on a name collision with no audio check | **retired #105** (refuses to run) |
| 87-2 | Undoing a move whose source was kept leaves the copy and reports success (`mutation.py:710`) | **fixed #100** |
| 87-3 | Music backup rotation counts copies that never verified; bit-rot repair may use one | **fixed #94** |
| 87-4 | Bit-rot "replaced on purpose" used the arrival hash; transcoded masters never match | **fixed #90** (live: 5 masters) |
| 87-5 | A decode timeout returned a whole-file hash: false rot, wrong rebaseline | **fixed #90** |
| 87-6 | The hasher's ffmpeg ran without `-nostdin` | **fixed #90** |
| 87-7 | A repair moved the master aside before the good copy was in place; one failure ended the run | **fixed #90** |
| 87-8 | `MutationBoundary.move` compares sizes, not hashes, before releasing the source | **fixed #99** |
| 87-9 | The single-run lock can never be taken on the live vault (`lock.py:323`) | **fixed #104** (one masters lock) |
| 87-10 | The monthly wrappers' `busy()` and `musaeus_running.sh` each miss cases; no real lock | **fixed #104** |
| 87-11 | An unreadable master still gave an all-clear | **fixed #90** |
| 87-12 | After a rebaseline, `verify_effect` said "nothing wrong" without looking | **fixed #90** |
| 87-13 | Backup verification compares size and mtime only; `hash_index.db` is copied raw | **fixed #94** |
| 87-14 | `scripts/merge_artist_folders.py` moves Lossless copies, not masters | **retired #105** (refuses to run) |
| 87-15 | `scripts/consolidate_artist_folders.py` creates the alias chain it says it prevents | **fixed #112** |
| 87-m1 | Rollback of a file overwritten twice reports a failure though it restored (`mutation.py:666-676`) | **fixed #120** |
| 87-m2 | Releasing the lock can delete the next holder's record (`lock.py:249-254`) | **fixed #121** |
| 88-1 | `transfer_to_usb.py --no-format --dest` checks nothing about the destination (protected folder, the source itself); it empties the destination file before reading the source | **fixed #96** |
| 88-2 | `loudness.py`: no `-nostdin`, a failed run trusted, every stream measured; forge writes it into master tags | **fixed #93** |
| 88-3 | `scripts/write_master_loudness_tags.py` rewrites every master in place and never checks for a running build | **fixed #104, #126**: holds the masters lock (#104); the tags go on a copy beside the master, which replaces it in one rename, so a kill leaves the master whole (#126) |
| 88-4 | `edition_build.py:865`: retag/adopt/move save tags in place on the final copy; a kill leaves a damaged copy | **fixed #127**: a copy damaged by a killed retag, adopt or move (an MP4 that no longer parses) is made again; the new copy replaces it only if the file is unchanged since the plan. The in-place save stays: a damaged copy costs one bake. A save stopped after the audio moved still parsed and was trusted: journalled in #129 (R-1) |
| 88-5 | `--sync` treats a same-size file as unchanged, so retags never reach the stick (`test_usb_sync.py` fakes a size change) | **fixed #96** |
| 88-6 | The vault's old playlists overwrite the edition's checked ones on the stick ("Holiday.m3u8 -> Honey") | **fixed #96** |
| 88-7 | A copy that fails its hash check stays on the stick and is "already right" next time; the check hashes the page cache | **fixed #96** |
| 88-8 | FAT folds letter case; `--sync` compares case-sensitively (the dry run's 181 case renames) | **fixed #96** |
| 88-9 | The transfer takes no edition build lock | **fixed #96** |
| 88-10 | `edition_ledger.py:260`: "database is locked" reads as "no entry"; car and iPhone builds can run at once | **fixed #106** |
| 88-11 | Ctrl-C in a build's move phase: finished copies are deleted and baked again next build | **fixed #107** |
| 88-12 | `master_measurements.restore_ledger` has no caller: measurements in masters are never read back | **fixed #119** |
| 88-13 | `scripts/iphone_transfer.py` prints a paste block with no `&&` and no quoting; a path with spaces could `rm -rf` the wrong place | **fixed #111** |
| 88-14 | The ReplayGain-from-R128 formula exists twice (`write_master_loudness_tags.py:55`, `forge.py:108`) | **fixed #117** |
| 88-15 | `edition_bake.decoded_seconds` is another duration reader, with its own 600 s timeout | **#125**: the message now says when the master's length could not be decoded. The 600 s limit counts working time, not time paused by the idle throttle, so it is not a track length and pauses do not trip it (the review's reading was off) |
| B-2 | `stages/albumart.py:476-479` marks a song checked before fetching; a refused lookup never retries | **fixed #109** |
| B-4 | With the recovery boundary UNAVAILABLE, canonicalize deletes INBOX originals outright and finalize copies with no journal | **fixed #108** |
| B-12 | Edition tests read the machine's real process table | **fixed in-process** (autouse fixture); subprocess tests still do |
| B-1,3,5-11 | Errors and gaps in `docs/REVIEW_BRIEF.md` (coverage; the ReplayGain sentence backwards; the accepted list) | **fixed** in the same PR as this table |
| R-1 | Review of #123-#127 (2026-10-08, Grey's `/code-review`): `edition_bake.is_damaged` misses a tag save stopped after the audio moved -- the copy still parses and keeps its marker, and plays broken (verified by running) | **fixed #129**: each in-place tag save is journalled in the ledger (RETAGGING) before it starts; a stopped one is made again; the journal had gaps of its own (S-5 to S-8) and gave way to a retag beside the copy in #137 |
| R-2 | The console's auto ranked without `finalized_at`/`current_row`, and since #123 the resolver obeys it: it could keep a new arrival and move the filed master | **fixed #130**: auto writes nothing; the resolver applies the keep rule (Grey, 2026-10-09: "leave it to the resolver") |
| R-3 | A kept copy no longer at its path was made keeper, so nothing ever moved | **fixed #131**: the keep rule chooses, and the run says so |
| R-4 | The stale and set-aside close-outs changed only 'pending' rows: a group with an 'archive_user' row came back, with an error, every run | **fixed #131** |
| R-5 | Auto marked a lone CROSS_BATCH arrival 'keep_user', so it was never moved | **fixed #130** (auto writes nothing) |
| R-6 | Source 2 honoured 'keep_user' by path, not by recording; a kept copy filed under a new path lost its keep | **fixed #131**: path and recorded hash; a recording whose copies were all kept is left alone |
| R-7 | The plan, the console, `musaeus status` and the report counted only 'pending' groups | **fixed #131**: 'archive_user' groups count as awaiting |
| R-8 | A re-bake replaced a damaged copy without checking it was unchanged since the plan | **fixed #129** |
| R-9 | `is_damaged` would call an I/O error damage where mutagen wraps it in its MP4 error | **fixed #129** |
| R-10 | The transcode export renamed its `.part` without reading stderr or decoding it | **fixed #132**: `-v error` stderr checked, the `.part` decoded before the rename |
| R-11 | Archiving every copy kept one and overwrote the person's archive, silently | **fixed #131**: one is still kept (the song stays), and the run says so |
| R-12 | A damaged target removed mid-check failed the bake and left its temporary file | **fixed #129** |
| R-13 | The tag script copies each changed master whole: a full run writes about the archive's size | **#133**: the dry run says how much; the safe save stays. On 2026-10-09 only 3 masters needed a change (0.1 GB) |
| R-14 | The two person statuses were spelled by hand in eight places | **fixed #131**: shared names |
| S-1 | Review of #129-#134 (2026-10-09, Grey's `/code-review`; S-1 to S-5 reproduced): `musaeus dedupe` re-sorted a group after each choice without showing it again, so the next number acted on another file | **fixed #135**: the order shown is kept, and the group is shown again |
| S-2 | A kept copy refiled since the choice read as gone; the keep rule kept the archived copy and both choices were overwritten | **fixed #136**: `duplicates.archive_id` records the row a choice was made on; the resolver follows it (same recording). Not complete: sentinel's twin rows and keeps across groups still misapplied it (review of #135-#139); the saved choice was removed in #140 |
| S-3 | Source 2 matched keeps by path: a refiled kept master was moved with a new identical arrival | **fixed #136**: kept files are catalogue rows. Not complete: sentinel's twin rows and keeps across groups still misapplied it (review of #135-#139); the saved choice was removed in #140 |
| S-4 | Keeps were counted by row: one file kept in two groups shielded an identical arrival | **fixed #136**: counted as files. Not complete: sentinel's twin rows and keeps across groups still misapplied it (review of #135-#139); the saved choice was removed in #140 |
| S-5 | A stopped retag whose master moved left the unparseable copy behind | **fixed #137**: no journal; a copy is retagged beside itself |
| S-6 | A RETAGGING record of an unselected master was never acted on | **fixed #137** (journal removed; none was ever written) |
| S-7 | The done-record was committed before the save reached the disk | **fixed #137**: fsync and rename, then the record |
| S-8 | A stopped copy that parsed without its marker was refused every build | **fixed #137** |
| S-9 | The transcode export was not checked against the source's length; the audio stream was assumed to be input 0 | **fixed #138**: as long as the catalogue recorded; the index from the probe |
| S-10 | The dedupe console listed only 'pending' groups while `musaeus status` counted decided ones | **fixed #136** |
| S-11 | The set-aside close-out marked the live copy left 'archive' ("already moved"), never a keeper again | **fixed #136**: closed as 'stale' |
| S-12 | The report spelled the statuses by hand; the condition lived in the stage module | **fixed #136**: `ACTED_ON_SQL` in dedupe.py, imported everywhere |
| S-13 | README, the CLI usage and a docstring still described the old dedupe auto | **fixed #139** |
| S-14 | Two maps for one rule ("replace only if unchanged since the plan"); a duplicate unlink | **fixed #137**: one map, one branch |
| S-15 | The in-place save was not verified, and each caller had its own safe-save | **fixed #137**: `musaeus/safe_save.change_beside` (copy, change, check, fsync, rename), used by the edition build and the tag script |
| T-1 | Review of #135-#139 (2026-10-09, `/code-review`; five resolver findings verified with sentinel's rows): a keep in one group did not hold in another sharing the file | **fixed #140**: the console shows groups that share a file as one set; a kept copy is marked on its catalogue row and never moved |
| T-2 | Source 1 and Source 2 disagreed on which file a keep named | **fixed #140** (no saved choices) |
| T-3 | Following a refiled choice made a twin row beside sentinel's pending row | **fixed #140** (no saved choices) |
| T-4 | A followed keep's twin kept its group open for ever (regression from #136) | **fixed #140** |
| T-5 | Any keep that could not be found blocked its recording in Source 2 for good (regression from #136) | **fixed #140** |
| T-6 | `change_beside` made its copy outside the try: a copy cut short stayed; nothing swept the masters' `.tagging` copies | **fixed #141** |
| T-7 | The masters' tagged copy was renamed in unchecked | **fixed #141**: its tags read back and its audio hash is the master's |
| T-8 | The transcode's audio index fell back to 0, not None | **fixed #141** |
| T-9 | 2 s / 2 % let a cut export through | **fixed #141**: `REENCODE_TOLERANCE_SEC`; ten real exports measured within 0.001 s |
| T-10 | `musaeus dedupe --report` counted differently from `musaeus status` | **fixed #140**: one condition, plain statuses |
| T-11 | The console ranked and showed members differently from the resolver | **fixed #140**: the console uses the resolver's members and order |
| T-12 | The clean-export test never ran the length check | **fixed #141** |
| T-13 | The dry run's retag size undercounts copies written twice | left as is: a floor, stated as "about" |
| T-14 | An extra ffprobe per export | **fixed #141**: the length from the probe already made |
| T-15 | A dead comment in the resolver | **fixed #140** |

### Open, in the order I'd take them

1. ~~The delete tool should drop the deleted masters' bit-rot baselines~~ (done, #79).
1a. ~~Fix the findings above still open~~ (done: R1, R4, R5 in #81; A, B, F1-F4, F6 in the safety PR; F5 left as a nit).
2. Ultra review of the whole program (Grey, this week), then its fixes.
3. Stick sync when the stick is back from the car (dry run first).
4. One enrichment pass (TitleCompleteStage asks ~8,300 songs once, ~2.5 h unattended).
5. Confirm the iPhone holds the iPhone edition.

After these, MUSAEUS is upkeep: new music through the acts, the monthly bit-rot check and music backup, the nightly home backup.

### The lesson, again

Two things that must agree, quietly ceasing to: the ReplayGain tag and the R128 tag written from one number; `artist_canon.tsv` and the songs already filed; a folder's cover.jpg and the songs in the folder; the network gate refusing and a lookup reporting "no cover". Each was found by checking the files, not the report.

---

## State on 2026-10-03 — fresh vault, USB1 batch filed, editions on fdkaac, car build running

**Measured against the live vault on 2026-10-03, about 08:40 PDT**, while the car build for the USB1 batch was running. It supersedes every count below it. The next session's working notes are in `~/Desktop/MUSAEUS_HANDOVER_2026-10-03/HANDOVER.md`.

| | |
|---|---|
| CATALOGUED (one row per master) | **9,197** |
| DUPE_REVIEW | **3,741**: Grey's review list is `~/Desktop/MUSAEUS_duplicate_review_2026-10-03.xlsx` |
| QUARANTINED | **0**: cleared 2026-10-03; the list is kept in `MetaData/quarantine_deleted_2026-10-03.csv` |
| TRIBUTE_REVIEW | 1 |
| distinct artists | 1,705 |
| CATALOGUED with no album name | 3,671 (filed under "Unsorted") |
| CATALOGUED with no genre | 7 |
| CATALOGUED lossy masters | 293 |
| denied fingerprints (the LEDGER) | 3,508 |
| bit-rot baselines | **0**: cleared by the 09-24 wipe, never regenerated |

| edition (copies of the masters) | files |
|---|---|
| `ALAC-Archival`: the masters, which the rows point at | 9,197 |
| `ALAC_Library`: Lossless edition, −18 LUFS | 3,107 (pre-USB1 library; lossy masters left out) |
| `CAR_Library`: AAC 256k, fdkaac, graph 6 | 2,354 and climbing: **build running**, 6,844 to make |
| `iPHONE_Library`: same encoder | 3,173 (pre-USB1 library) |

`TuneMyMusic.csv` (in `MetaData/` only) has 955 songs.

### What happened, 24 September to 3 October

- **The vault was wiped and rebuilt from raw, once** (2026-09-24, after a verified 428 GB NUC backup). MetaData and the LEDGER were kept. **Grey, 2026-09-30: no more wipes.** New batches go on top of the library.
- **Bug 1 is fixed (#31).** The duplicate resolver checks every member's audio before it moves anything.
- **`musaeus run --act 1|2|3|enrichment` (#32)**, with per-Act problem lists in `RUNS/LOGS/run_<id>_problems.tsv`.
- **Masters first (#36, Grey's choice of one file per track).**
  - The row points at the master in `ALAC-Archival`.
  - Every other library is an *edition*: copies built from the masters and recorded in their own ledger (`_db_backups/editions.db`), never pointed at by a row.
  - `build_alac_library.py` and `build_car_library.py` are retired and refuse to run.
- **Names (#37–#41):** every word capitalised (Grey's choice B), AC/DC credits and folders, AcoustID names for untagged files.
- **Editions (#49–#54):** a Lossless edition (#49); car and iPhone editions on the same framework (#53); loudness measured once and kept.
  - The AAC encoder moved from ffmpeg's native `aac` to **fdkaac** (#53), because the native encoder put clicks into about 4% of songs.
  - Then **full band** (#54): `-w 20000`, with a 19 kHz retry for the three songs that clicked at 20 kHz.
  - Car and iPhone were both re-made and rechecked on 2026-10-01. Two exceptions, both approved by Grey: Tony Bennett "Body And Soul (Audio From Video)" and Zadok the Priest.
- **USB1_Curated_RAW batch (2026-10-02/03):**
  - Act 1 ingested 9,913 (8 damaged, 795 denied, 1,589 duplicates);
  - Act 2 set 3,090 aside for review;
  - Act 3 filed 6,889.
- **Grey's clean-ups, 2026-10-02/03:**
  - 14 artists removed with every trace: 61 rows, 106 files, 61 fingerprints denied, their TuneMyMusic lines too.
  - 2,130 exact duplicates deleted from review.
  - 1,354 quarantined files deleted.
  - 3 renames: Derek → Derek & The Dominos (Blues Rock), The Y Jacks → Terry Jacks, The BC Sweet → The Sweet. Folder, file name, artist and album-artist tags all follow.
- **#55: the rename tool had kept looking for rows under `ALAC_Library`** after #36 moved them to the masters. It would only ever have relabelled the catalogue. Fixed: it moves the master, and the editions follow on their next build.

### Open, in the order I'd take them

1. **Car build (running), then copy it to Grey's 257 GB stick** (`/media/<user>/5651-0F05`, MBR + FAT32, never reformat). Then `edition-build lossless`, then `edition-build iphone` with no size limit (Grey: "unlimited"), then `doctor`.
2. **FAT32-safe names.**
   - Forbidden characters are already handled by the shared filing rule.
   - Names that differ only by case are not: 26 master folder pairs. On FAT32 they merge, and two files differing only by case would overwrite each other.
   - Fix: a case rule in the filing rule, a one-time merge, a doctor check, and a pre-copy check in the transfer.
   - Grey asked for it "in Act 1". Act 1 names no library files, so the filing rule is the single place. Confirm with Grey.
3. **Bit-rot baselines** for all 9,197 masters, after the builds.
4. **Grey's wish list (approved 2026-10-03, worked alone, questions in one list):**
   - audit problems saved to a log;
   - the tagger trusts rename rulings for the album artist;
   - a `remove-artist` command;
   - the review list as a command;
   - measurements copied into the masters' tags;
   - why tempo analysis ran 3× slower;
   - then one ultrareview.
5. **Duplicate review (Grey):** 3,741 songs.
6. **Safety layer (slice #22, A and B together, F6):** no merged fix found; re-check.
7. 3,671 songs with no album name · 7 with no genre · 293 lossy masters to upgrade.

### The lesson, again

The same shape as 2026-09-23: **two things that must agree, quietly ceasing to.**

- #36 moved rows to the masters, and the rename tool kept the old picture. Its dry run reported "0 to move" in a normal-looking line.
- `pipeline_pids()` answers "can anything move masters under a build?" and was being used to answer "is it safe to update the code?". During a build it said "nothing running".
- The audit said "5 errors" and recorded none of them.

Each was found by checking the result against the files, not by reading the report.

---

## State on 2026-09-23 — rebuild finished, library curated, car edition seeded

**Measured against the live vault on 2026-09-23, after the day's removals.**
It supersedes every count below it.

| | |
|---|---|
| CATALOGUED | **9,006** |
| DUPE_REVIEW | **0** (the queue was reviewed and deleted by hand) |
| QUARANTINED | 22 — `doctor`: 4 of them are the only copy of their audio |
| TRIBUTE_REVIEW | 4 |
| distinct artists | 1,598 |
| CATALOGUED with no genre | 9 |
| CATALOGUED with no album name | 293 |
| denied fingerprints (the LEDGER) | 3,313 |

| edition | files |
|---|---|
| `ALAC-Archival` (masters) | 9,078 |
| `ALAC_Library` (−18 LUFS) | 9,002 |
| `CAR_Library` | **7,716** — 85% complete, seeded from backups (below) |
| `iPHONE_Library` | 0 — rebuilt after the car edition |

`TuneMyMusic.csv` now lives **only** in `MetaData/` — 545 songs.

### What happened on 22–23 September

- **`main` caught up.** It was 349 commits behind because PR #14 had sat
  blocked on a red `lint` check since 2026-08-21, so its test jobs had
  **never run**. Clearing lint surfaced 11 CI failures, all fixed:
  `sleep_inhibit` exec'd before checking the inhibitor worked; P0-19's G10
  hardcoded `~/.cache`; `doctor` let a missing `ifuse` fail the
  *library* verdict; `musaeus_notify.py` never asked `network_policy`.
  #14 was squash-merged 2026-09-23; #17, #18 and #23–#27 followed.
- **Reviews.** `docs/REVIEW_BRIEF.md` points any reviewer at this codebase's
  real defect shape. Ultrareview of two slices (#21 duplicates, #22 safety):
  10 of 12 findings reproduced, plus two the reviewer missed (safety A and B,
  which must be fixed together). An outside AI review of 38 scripts: 2 of 7
  checkable claims held; both "critical" ones were wrong.
- **The duplicate resolver moves files by stored path without checking the
  audio (bug 1).** Organize renames files back and forth every run (R2),
  freeing a path that a *different* recording then takes, and the resolver
  later moves whatever sits there. Proven on ABC *Poison Arrow* and Eddie
  Rabbitt. **Not fixed yet.**
- **The dupe-review queue (1,136 rows) was deleted by hand**; the LEDGER was
  caught up with the fixed deletion tool (#23): 884 denied, 252 not — their
  audio is still in the library.
- **The `--skip deny-list` rebuild had re-admitted 1,359 ruled-out tracks**,
  and `doctor` could not see it (fixed, #24 — it now reads the ledger).
  1,189 removed; 170 kept on review and taken off the deny list (#25).
- **ARTISTS_BY_GENRE review:** 224 more tracks removed. 17 songs that the
  resolver bug had pushed out of the library were restored to the ledger
  (un-denied) and wait to be re-ingested.
- **Car library seeded, not re-encoded:** 7,856 files from the NUC's
  pre-rebuild copy and the car USB stick, each checked against its own master
  (length within 2 s, AAC stereo ≤ 48 kHz, clean decode). Linked from the
  seeding's own record — `relink_car_exports.py` would have linked 197 tracks
  to the wrong recording. 7,716 after today's removals.
- **Housekeeping:** three drifted TuneMyMusic lists merged into one (#26);
  `<music drive>/Projects` consolidated; `_db_backups` trimmed from 22 GB to
  under 2 GB, the pre-reset history (20 GB, checksum-verified) moved to
  `NUC/3.-BACKUPS/musaeus_db_history_pre_reset`.
- **The black-screen crash has evidence at last:** `i915: GPU HANG … Failed to
  reset chip … Failed to reset GuC, ret = -110` at 18:24:36. Raptor Lake-P
  graphics on kernel 6.1 with Feb-2023 firmware. Proposed fix: bookworm-
  backports kernel 6.12 plus `firmware-misc-nonfree`.

### Open, in the order I'd take them

1. ~~**The combine batch**~~ — **DONE 2026-09-24.** 93 combines, 207 tracks,
   one folder per artist, every moved track on organize's rule. Needed the tool
   fixed first (PR #28: it could not see the Genre/Artist/Album layout). 12 songs
   kept both copies as "Song (2)" — which copy stays is a later duplicate call
   (Held sheet in `BATCH_COMBINE_DRY_RUN_2026-09-24.xlsx`). MasterLaw: Delerium
   → Celtic, Smokey Robinson & The Miracles → R&B/Funk/Soul, 9 lines added. 6
   masters realigned to their tracks (no-master count 396 → 390). Log:
   `RUNS/LOGS/combine_batch_20260924T145913Z.log`. The 4 RPO covers removed.
2. **Fix duplicate-resolver bug 1** (and R1–R4, and organize/finalize naming,
   R2) **before any new ingest** — a fresh ingest is exactly what triggers it.
3. **Re-ingest after that fix:** the 17 restored songs (copies in
   `~/Desktop/combine`) and the 26 recoverable songs (sources on the NUC; the
   Desktop holding folder has since been removed).
4. **Overnight car build** — `build_car_library.py --from-catalogue
   --only-missing`, about 970 tracks; it ends by writing the head-unit
   playlists. After the batch.
5. **Two tool defects:** `relink_car_exports.py` must require the artist to
   agree; `delete_reviewed_tracks.py` looks for car copies under a genre
   folder the car library does not have.
6. **Safety layer:** fix A and B together; the journal re-reads itself on
   every append (F6).
7. **Crash fix** — kernel and firmware, one change at a time.
8. 4 quarantined sole copies · 413 tracks with no master (no edition may be
   built for them) · 293 with no album · 9 with no genre.
9. iPhone edition and USB stick — after the car build.
10. Bit-rot baselines — owed since the rebuild.

### The lesson, again

Every defect found in these two days was **two things that must agree,
quietly ceasing to**: a stored path and the audio at it; a title and an
artist; the deletion tool's idea of the car layout and the builder's; a check
that read removals from the catalogue while the ledger held them; three copies
of one list. None of them was caught by a linter. Most were found by
measuring the artifact rather than reading the report.

---

## State on 2026-09-21 — rebuild complete, tiers not yet built

All 13,699 raw files are ingested. The library is 10,856 CATALOGUED.

### Closed since 2026-09-19

1. **The review areas moved out of `Libraries/`** to `VAULT/REVIEW/`. Moving
   the folders was the easy part; four places had encoded the old location and
   each failed differently — audit reported all 198 held rows as misplaced and
   FAILED, rebuild_from_disk would have missed every held file and relabelled
   the rest CATALOGUED, doctor excluded them by folder name, and the tribute
   script pointed at a root that no longer exists.
2. **`DUPE_REVIEW` resolved in one pass** under Grey's like-for-like rule:
   3,722 -> 738. 2,880 surplus copies deleted, 79 restored to the library, 26
   library files replaced by a genuinely better copy. 958 were blocked from
   displacing a library file because they only won on 24-bit or 96/192 kHz
   inflation — without that rule nearly a thousand good files would have been
   swapped out for format-inflated ones.
3. **Decode audit swept the library** — 9,394 clean, 5 damaged. All five were
   right-sized and reported full duration; only a decode found them. Two were
   replaced from clean USB1 copies, three went on the wanted list.
4. **A decode gate now runs on arrivals** before Finalize can catalogue them.
   It caught a real damaged file on its first run.
5. **Albums filled from AcoustID fingerprints** — 2,192 albumless tracks ->
   688. 1,482 recovered, 1,110 of them from a single unambiguous candidate.
6. **Artist tags carry the natural form**, folders the sort form. 292 rows.

### Open

1. **`CAR_Library` and `iPHONE_Library` still do not exist.** Both empty.
   Build from ALAC-Archival, never from the -18 library: baking a bake is
   double normalisation.
2. **`ALAC-Archival` is empty.** The masters tier has to be populated before
   anything else, because the bake consumes what is currently the only copy.
3. **Bit-rot baselines cannot be taken yet.** `bitrot` targets ALAC-Archival,
   which has 0 files, so `--rebaseline` is owed AFTER the snapshot, not before.
4. **688 tracks still have no album.** AcoustID declined rather than guessed:
   358 had no plain Album among candidates, 285 no release groups at all.
5. **839 files remain in an `Unsorted/` album folder.**
6. **178 held dupes have an ambiguous twin** — more than one library track
   shares the title. Title matching cannot settle these; fingerprinting can.
7. **`DUPE_REVIEW` is 738**, mostly files with no counterpart left on disk to
   compare against.
8. **Neither USB can hold a library copy.** ALAC_Library is 463 GB against
   433 GB free on USB2 and 325 GB on USB1. The NUC (1.7 TB free) fits.

## State on 2026-09-19 — mid-rebuild

**The library was wiped and is being rebuilt from source.** These numbers are
a snapshot taken while a batch was still running, so they will be wrong by the
time you read them. What matters is the shape, not the totals.

| | |
|---|---|
| CATALOGUED | **3,954** |
| HASHED / PENDING (mid-run) | 949 / 941 |
| DUPE_REVIEW | **361** |
| QUARANTINED | 18 |
| TRIBUTE_REVIEW | 6 |
| distinct artists | 1,491 |
| CATALOGUED with no genre | 96 |
| CATALOGUED with no album name | **0** |

| edition | files |
|---|---|
| `ALAC_Library` | 3,954 |
| `ALAC-Archival` | 367 (only the review holding areas — see below) |
| `CAR_Library` | 0 — not yet rebuilt |
| `iPHONE_Library` | 0 — not yet rebuilt |

**Source of truth: `/media/<user>/USB1/2.- Curated.RAW.Files`, 13,701 files.**
Roughly a third ingested.

### What happened, and why

On 2026-09-18 the database was reset and `Libraries/` deleted, then rebuilt
from the raw folder. That was Grey's call and it was made safe by four things
measured first, in this order:

1. **Coverage.** A PCM-identity check found **1,586 catalogued tracks (18%)
   with no counterpart in the raw folder.** A wipe would have destroyed them
   permanently. They were recovered from the masters and merged into the raw
   folder, which now covers 100% of the catalogue. *This check is the reason
   the rebuild was not a disaster.*
2. **Soundness.** Every one of the 12,286 raw files was decoded — not probed,
   decoded, because `ffmpeg` exits 0 on a truncated file. 12,265 clean, 12
   genuinely damaged, 11 of which had never been ingested. The gate had been
   doing its job for months.
3. **A full backup.** `Libraries/` (929 GB, all four tiers) copied to the NUC
   and verified file-for-file, plus `musaeus.db`, the LEDGER and `MetaData/`.
4. **The rulings exported** — 8,962 album names and 194 `genre_ruled_at`
   markers, keyed on `audio_hash`, restore-tested from the backup copy.

### The LEDGER carried the deletions across the rebuild

**2,521 denied hashes** survived the database reset because the LEDGER lives
at `_db_backups/hash_index.db`, outside `Libraries/`. On the first rebuild
batch it refused **17 of 50 files** without a human looking at one of them —
tracks deleted on 09-16/17 correctly declining to come back.

That is the durability design paying for itself. Had the deny list lived in
`musaeus.db` it would have died with the reset, and 2,506 deletions would have
needed re-reviewing by hand.

Grey has since **suspended it for the rebuild** (`--skip deny-list`), so
everything returns and is re-reviewed against the new genre layout. The
denials are preserved, not discarded.

### The archive now files under Genre/Artist/Album

Grey's ruling, 2026-09-18. Measured before the change: **0 artists spanned
more than one genre, 0 albums would be split**, because MasterLaw rules genre
per ARTIST, not per track. That property is what makes the layout safe, and
there is a guard test for it.

**43 genre folders**, `Unsorted` holds 97 of 3,954 (2.5%) — artists MasterLaw
has not yet ruled on, which is the normal state for new material.

### The raw folder was in worse shape than anyone believed

Four problems found by measuring it, all fixed:

- **Three article conventions at once.** 1,033 files as `Artist (the)`, 906 as
  `Artist, The`, 602 as `The Artist`. `Beatles (the)` is a string MusicBrainz
  has never heard of, so a tenth of the Picard work was doomed before it
  started. Now one convention: **2,514 natural form, 0 broken.**
- **438 filename collisions that were NOT duplicates.** Renaming to the
  correct form would have overwritten 438 recordings with *different*
  recordings of the same song — 14 of 15 sampled pairs had different audio.
  They carry an `[alt N]` tail now and both copies survive.
- **171 karaoke and tribute products** removed at source rather than
  quarantined after ingest.
- **One 0-byte file** (`Journey - Keep on Runnin'`) that had been sitting there
  reporting a valid duration.

### Open

1. **`DUPE_REVIEW` is 361 and grows every batch.** The largest item needing a
   human. 398 groups staged; the resolver settled 266 on its own and left
   **132 pending**. Many are the `[alt N]` pairs deliberately preserved.
2. **`CAR_Library` and `iPHONE_Library` do not exist yet.** Both are rebuilt
   from the masters once the library is complete.
3. **Bit-rot baselines are stale.** 11,008 rows recorded on 09-17 against a
   library that has since been wiped and is being rebuilt. A `--rebaseline`
   is owed at the end.
4. **The review holding areas live inside `Libraries/`** —
   `DUPES_MOVED_FOR_REVIEW` and `TRIBUTE_REMOVED_FOR_REVIEW` hold 367 audio
   files and their restore scripts inside the tree that gets wiped. Agreed
   2026-09-19 to move them to `VAULT/REVIEW/`. Plan in
   `MetaData/PLAN_move_review_out_of_libraries.md`.

### The lesson of the day, twice over

**`TuneMyMusic.csv` lived inside `Libraries/` and the wipe took it.** 305 rows
of Grey's wanted list were recovered from the NUC backup by luck rather than
design. It now also lives in `MetaData/`.

The rule that came out of it, and which the `REVIEW/` move completes:

> **Anything MUSAEUS can rebuild lives in `Libraries/`. Anything it cannot
> lives outside it.**

---

## State on 2026-09-17

Measured against the live vault today, read-only. These numbers supersede
every count elsewhere in this file, including "State on 2026-09-14" below.

| | |
|---|---|
| CATALOGUED | **11,117** |
| QUARANTINED | 18 |
| GHOST | 2 |
| total rows | 11,137 |
| distinct artists | **2,925** |
| CATALOGUED with no genre | **149** |
| CATALOGUED with no album name | **101** |
| duplicate rows / groups staged | 5,422 / 2,830 |
| `MasterLaw.csv` artists | 3,502 |
| `artist_canon.tsv` rules | **266** |
| `artist_filing.tsv` rules | **0** |
| `Composer_Canon.tsv` entries | **48** |
| `Genre_Allowed.txt` vocabulary | 49 |
| INBOX / INBOX_QUEUE | empty, empty |

**Those authority counts are rules, not lines** — comments and blanks
excluded, which is why three of them move against 2026-09-14 without anything
having been deleted. `artist_filing.tsv` holding **16 rules** on 2026-09-14
was a line count minus a header; the file has always been **all header**. It
contains no rules at all, and the right reading is that every artist in the
library files under their own tag, which the file's own comment says is
correct for about 95% of them. `artist_canon.tsv` really did grow — 187 rules
in August, 266 today.


**The bake backlog is closed.** On 2026-09-14 this document said *"that 2,821
is the open work, and it is the number to watch."*

| | | |
|---|---|---|
| `Libraries/ALAC_Library` (the baked library) | **11,113** | finalized |
| `Libraries/ALAC-Archival` (the masters) | **4** | not yet baked |

2,821 → 4. Four rows is not a backlog; it is the tail of a working day.

**The catalogue shrank on purpose.** It is **438 rows smaller** than on
2026-09-14 — that is the net change between two totals, not a count of
delete operations, and it is written that way deliberately. Deletions ran in
seven reviewed batches across 2026-09-16/17, every row reviewed by Grey from
a CSV before it went:
tribute and karaoke products, covers by acts that never released them, live
takes with a studio sibling already in the library, truncated fragments,
`*NSYNC`, and a handful of artists Grey does not want. Deleted means deleted
— all three tiers plus the hash denied in the LEDGER, so a re-ingest cannot
bring them back. Distinct artists fell 3,025 → 2,925 for the same reason,
plus five acts that were filed under two names each and are now one
(Electric Light Orchestra / ELO, John Mellencamp, Bob Seger, Paul McCartney /
Wings, The Beat / The English Beat).

### All four editions now exist

| edition | files | size | target |
|---|---|---|---|
| `ALAC-Archival` — the masters | 11,132 | 475.3 GiB | not baked, by rule |
| `ALAC_Library` — the lossless edition | 11,113 | 492.6 GiB | −18 LUFS |
| `CAR_Library` — AAC 256k, noise-masked | 10,630 | 78.3 GiB | −14 LUFS |
| `iPHONE_Library` — AAC 256k | 5,693 | 41.9 GiB | −14 LUFS |

`MUSAEUS_EDITIONS_VOCABULARY.md` predicted on 2026-08-31 that *"a third
edition (phone, hi-res) would be another row in the Edition table, not a new
scheme."* It was, and the prediction is now tested rather than asserted.

**The car edition now carries its own browsing index.**
`CAR_Library/Playlists/` — 57 M3U8 lists, per genre and per decade plus
`All.m3u8` (10,487 entries) — written by `scripts/car_library/write_car_index.py`
at publish time, so every car build has one.

Grey asked (2026-09-17) whether an index could be written for the Android
head unit. The honest answer is that **no index format stops a head unit
scanning**: Android builds its own media database from a MediaStore scan on
insert, and FAT32 has no directory index, so the scan is a linear walk of
10,630 files however the stick is arranged. What M3U8 buys is a
browse-by-genre view that does not depend on the unit's own database being
correct, for about 4 MB.

It lives *inside* the edition for one reason: the edition is what gets
copied to the stick, so an index anywhere else is an index that does not
travel. Paths are relative (`../Artist/Album/Track.m4a`), which resolves
both in the vault and on the USB because the index sits one level below the
edition root in both.

Both AAC editions are built **from the masters**, never from each other or
from `ALAC_Library` — `doctor` has a check that says so, added 2026-09-15.

**Masking is done and clip-safe, and that is measured.** All **10,654** car
files differ in size from their pre-mask copy in
`~/Desktop/CAR_Library_premask_20260917` — **0 are unmasked**. That check
matters because `noise_profile` is set on 10,707 rows, which is *more* than
there are files: it records the colour the build intended, not that the mix
ran. Every car file carries a brown/pink/white noise bed under it (−12/−15/−18 dB), with a true-peak ceiling at 0.977 linear
and an `alimiter` after the mix. Without the ceiling, 19% of the edition
would have clipped. Measured after masking, the edition sits at −13.8 to
−13.9 LUFS against a −14.0 bake, which is the expected cost of adding a bed.

Two files ffmpeg refused to mask were investigated on 2026-09-17 rather than
deleted. Their **masters were clean**; only the CAR copies had damaged AAC
frames (`Input buffer exhausted before END element found`). Both were re-baked
from the masters through the project's own two-pass loudnorm and re-masked.
The first attempt used single-pass `loudnorm` and landed The Supremes 1.5 LU
hot — caught by measuring the artifact, not by reading the report.

### Where the car edition does and does not reach

| | |
|---|---|
| CATALOGUED rows with a `car_export_path` | 10,707 |
| distinct car files those rows point at | **10,630** |
| car files on disk | **10,630** — reconciled today |
| CATALOGUED rows with **no** car export | **410** |

Three facts hide in that table and each is worth keeping:

- **77 car files are pointed at by more than one catalogued row.** These are
  near-duplicate recordings that legitimately share one car file. It is also
  the reason `scripts/delete_reviewed_tracks.py` has a keep-guard: on its
  first run it removed two car files that a *surviving* row still needed
  (Paul McCartney's "With a Little Luck", Rage Against the Machine's "Killing
  in the Name"). The guard and its test now prevent that.
- ~~**24 car files are referenced by no row at all.**~~ **DELETED
  2026-09-17 on Grey's instruction, and the two numbers above now agree.**
  They were first reported here as tribute and karaoke residue. **That was
  wrong**, and the correction is worth keeping because the real cause is one
  this project keeps meeting: only 4 were cover products. Nine were stale
  copies stranded by the artist-folder merges — six of them Tom Petty files
  left under `Tom Petty/` when the folder became
  `Tom Petty & the Heartbreakers/`. The remaining eleven shared a title with
  a live car file but not its duration, so they were different takes whose
  rows had been deleted.

  What made all 24 deletable was not the reason, it was the test: **no row
  in `archive` referenced any of them, in any column, at any status.** The
  list is kept at `~/Desktop/DELETED_orphan_car_files_2026-09-17.txt`. The
  iPhone edition was checked and left alone — it has no export column of its
  own, so the unreferenced test cannot classify that tree at all, and three
  files that matched by basename turned out to be correctly filed under the
  merged artist names.
- **The 410 with no car export break down as follows**, classified today
  rather than inferred:

  | | |
  |---|---|
  | lossy source (AAC) — the car profile skips these by design | **383** |
  | ALAC, cause not established | **24** |
  | near-duplicate whose sibling already holds the car file | **3** |

  So 386 of the 410 are accounted for and correct. **24 are not**, and they
  are ordinary ALAC rows that should have baked — Hall & Oates' "Maneater"
  and "Rich Girl" among them. That is a real gap and it is open. The earlier
  note in this session that "the 31 unexplained skips were all near-duplicates"
  was about a different, smaller sample and does **not** cover these.

### Open, and measured today

1. **Bit-rot protection is at zero.** `archive_tier_hashes` holds **0**
   baselines against 11,132 masters. On 2026-09-08 it held 1,385. The
   database was reset on 2026-09-10 and the baselines went with it. The stage
   works; it simply has nothing to compare against, and will report every
   file as fine because it has never seen any of them. **This is the same
   failure class as the AcoustID fingerprints below and should be fixed the
   same way** — the baselines belong in the LEDGER
   (`_db_backups/hash_index.db`), which survives a rebuild, not in
   `musaeus.db`, which does not.

2. **AcoustID fingerprints are at zero too.** `chromaprint` and
   `acousticid_recording` are both empty for all 11,117 rows. The durability
   fix landed on 2026-09-16 — `musaeus/db.py` gained a `fingerprints` table
   in the LEDGER keyed on `audio_hash`, and `acousticid.py` reads from and
   writes to it — but the stage has not been run since, so the LEDGER's
   `fingerprints` table does not exist yet. The LEDGER currently holds
   453 `denied_hashes` and 61,176 `finalized_hashes`. Running AcousticID once
   will populate it and, from then on, a rebuild costs nothing.

3. **149 tracks have no genre.** Listed on the Desktop as
   `missing_genres_2026-09-17.csv`. None is protected by `genre_ruled_at`
   (220 rows are), so MasterLaw can fill any of them once an artist is ruled.

4. **101 tracks have no album name.** Down from 4,913 on 2026-09-14. What
   remains is the residue five sources could not agree on; it needs a human.

5. **24 ALAC tracks never reached the car edition and nobody knows why.**
   See the breakdown above. They are not lossy, not near-duplicates, and not
   deliberately skipped — Hall & Oates' "Maneater" and "Rich Girl" are two of
   them. Re-run `build_car_library.py --only-missing` against just these and
   read what it says rather than guessing; if it encodes them, the gap was a
   resume-skip and the resume logic needs another look.

6. ~~**24 orphan car files**~~ — **CLOSED 2026-09-17**, see above.

### What was closed since 2026-09-14

- **P2.5 — 51 `DUPE_REVIEW` rows.** Now **0**.
- **P2.8 — Huey Lewis split.** Now one artist, `Huey Lewis and the News`,
  26 rows. `Anne Murray` 8, and `Tony Burrows` is still 2 + 1 under a
  parenthesised variant — that one remains open.
- **P2.9 — `Dean` → `Jan & Dean`.** Now **0** under `Dean`, 35 under
  `Jan & Dean`.
- **P2.7 — the `& His Orchestra` ampersand split.** 17 rows across 8 artists
  → **1 row** left.
- **The article migration.** `archive.artist` now holds the natural form
  (`The Beatles`), `soar` holds the sort form, and the folder is the sort
  form — three fields, three jobs. `NormalizeStage` was putting the sort form
  back on every run, which would have silently undone the migration; it now
  enforces natural form. MusicBrainz went from 0 hits on article artists to
  491.
- **Album-folder capitalisation.** Grey's ruling is lower-case minor words
  ("at", not "At"). 80 case-duplicate album folders merged across the tiers.
- **The canon chain.** `artist_canon.tsv` briefly held
  `Jeff Lynne's ELO → ELO → Electric Light Orchestra`, which resolves to
  nothing. A guard now refuses to write an entry that chains, and the test
  for it found a second bug in the fix.
- **The iPhone edition and its transfer.** `scripts/iphone_transfer.py`
  prints the `ifuse` commands and never runs them, because the failure mode
  of running them blind is files in VLC's sandbox that the Music app can
  never see.

---

## State on 2026-09-14

Measured against the live vault today, read-only. These numbers supersede
every count elsewhere in this file.

| | |
|---|---|
| CATALOGUED | **11,555** |
| QUARANTINED | 18 |
| GHOST | 1 |
| total rows | 11,574 |
| distinct artists | 3,025 |
| CATALOGUED with no genre | 200 |
| duplicate rows / groups staged | 5,422 / 2,830 |
| MasterLaw artists | 3,501 |
| `artist_filing.tsv` rules | 16 |
| INBOX / INBOX_QUEUE | empty, empty |

**Where those 11,555 catalogued rows actually point:**

| | | |
|---|---|---|
| `Libraries/ALAC_Library` (the baked library) | **8,734** | finalized |
| `Libraries/ALAC-Archival` (the masters) | **2,821** | **not yet baked** |

**That 2,821 is the open work, and it is the number to watch.** A catalogued
row whose `file_path` still points into the masters tree has been ingested
and ruled on but never finalized into the library edition. It is not an
error; it is the bake backlog, made visible. `CAR_Library` is currently
**empty** — the AAC edition has not been rebuilt since the reorganisation.

On-disk: masters 11,554 files / 494 GB, library 8,734 files / 392 GB.

The database is `VAULT_ROOT/musaeus.db` (200 MB, last written 2026-09-14
05:22) — **not** `MetaData/musaeus.db`. `MetaData/` holds the authority
files only. Anything that connects to the wrong path gets a silently-created
empty database rather than an error, which reads as a library of zero files.
**This happened on 2026-09-14** — a read-only status query aimed at
`MetaData/musaeus.db` created a 0-byte file there and reported "no such table:
archive". The stray `MetaData/musaeus.db` should be deleted; it is not the
database and its presence invites exactly this mistake again.

**The Sept 7 counts are not comparable to these.** The 16,200-file figure in
the retired P0 below counted the ALAC_Archive masters being baked; 11,555
counts catalogued rows in the managed library after the archive moved to
NUC8TB. Neither number is wrong; they count different things.

### The undocumented window: 2026-09-10 → 2026-09-13

**No commits were made in this window and no notes were written.** What
follows is *observed from artefacts on 2026-09-14*, not recalled — the
outcomes are visible, the decisions behind them are not recorded anywhere.

Observed:

- **An album-name proposal utility** (`propose_album_names_v3.py`, in
  `~/Desktop/POST.Code/`, never added to the repository). Read-only against
  the database, three-source consensus across **iTunes, Deezer and Spotify**,
  paced at `--rate 2.5` after hitting iTunes HTTP 429s, caching to
  `~/.cache/album-names/cache.db` (998 records). Output:
  `MUSAEUS_album_names_PROPOSED.csv`, 500 rows, confidence-tiered
  (`1-AGREED` where two or more sources concur).
- ~~**Unsorted albums are now 0.**~~ **WRONG — corrected 2026-09-14 by
  measuring.** That claim was carried forward from an earlier session's
  summary and repeated here without being checked, in the very section that
  warns against doing exactly that. The measured position:

  | | |
  |---|---|
  | `Unsorted` directories on disk | **3,946** (1,665 in ALAC_Library, 2,281 in ALAC-Archival) |
  | CATALOGUED rows filed under one | **6,135** |
  | CATALOGUED rows with an empty album | **4,913** |
  | rows the proposal utility targets today | **4,923** (empty + `My playlist%` + `%Unknown%`) |

- **What actually happened in that window — established 2026-09-14 by
  checking the CSV against the database, so this part is no longer inference.**
  The real proposal file is `POST.Code/MUSAEUS_album_names_PROPOSED.csv` with
  **6,142 rows** (the 500-row copy under `MUSAEUS_done/` is an earlier,
  smaller run). Its verdict tiers:

  | tier | rows | applied? |
  |---|---|---|
  | `1-AGREED` | 1,225 | **all 1,225 applied** — every row's album now equals its proposal exactly |
  | `2-DEEZER ONLY` | 652 | not applied |
  | `2-ITUNES ONLY` | 343 | not applied |
  | `3-SOURCES DISAGREE` | 2,053 | not applied |
  | `4-NO ANSWER` | 1,869 | not applied |

  So `apply_agreed_albums.py` **did** run, only on the top tier, and did it
  correctly: 1,225 checked, 1,225 match, 0 blank, 0 overwritten with
  something else. The album-name job is **started, not finished** — the
  ~4,900 rows the sources did not agree on are exactly the 4,913 that still
  have a blank album, and they need a human, not another pass.
- `Composer_Canon.tsv` edited on the 10th; the `Libraries` tree on the 12th;
  `INBOX`, `RUNS` and `STAGING` on the 13th. `INBOX` and `INBOX_QUEUE` are
  both empty now.
- A `_db_backups/musaeus_pre_reset_20260910T040726...db` snapshot was taken
  on the 10th — the name implies a deliberate reset, and the current database
  is a different, later file.
- Also on the Desktop: a Gemini code-review-and-testing plan (PDF, the 13th)
  and idle-aware wrapper scripts (`idle_forge.sh`, `idle_run.sh`) using
  `flock` and tracked PIDs to avoid SQLite lock collisions.

#### Uncommitted in the working tree, and one of it is red

137 lines across four tracked files were modified during that window and
**never committed** (`musaeus/config.py`, `musaeus/console.py`,
`musaeus/stages/genre_validate.py`,
`scripts/alac_library/build_alac_library.py`), with `.bak-2026091*` files
beside three of them. They are left alone here — they are somebody's
in-progress work, not this document's to commit.

**`tests/test_console_edition_menu.py` has 3 failing tests because of one of
them.** `console.py`'s `_choose()` was changed from 0-based to 1-based menu
numbering (displays `i + 1`, converts the reply back with `int(val) - 1`).
The change is reasonable on its own — humans count from 1 — but the tests
still drive the menu with 0-based input, so `test_back_does_nothing`,
`test_iphone_budget_is_applied` and `test_a_bad_budget_is_refused_not_guessed`
all fail. **This is a test/implementation mismatch, not a broken console**,
and it predates the 09-14 documentation pass. Decide whether the 1-based menu
is wanted; if it is, the tests move with it.

#### The agreed order of operations for album names (Grey, 2026-09-14)

**Review → apply to the vault → retag the masters → sync USB2.** In that
order, and the order is the point.

1. **Finish reviewing.** The proposal CSVs live in `~/Desktop/POST.Code/`.
   Ruled so far: `1-AGREED` is applied automatically; a disagreement is
   settled by **iTunes** (Grey, 2026-09-14); the 17 rows that are still
   compilations after that are **accepted as they are**, because they are
   live cuts, single edits and soundtrack singles that genuinely never had a
   studio album.
2. **Apply to the vault** with `scripts/album_names/apply_album_names.py`.
   It refuses to overwrite an album that is already set, so re-running a CSV
   is safe.
3. **Retag the masters**, so the album name lives in the file and not only
   in a database row that a rebuild discards.
4. **Sync USB2 last.** USB2 already mirrors the masters — 11,554 files,
   494 GB, verified 2026-09-14 against `ALAC-Archival` with one folder-name
   difference (`10000 Maniacs` there, `10,000 Maniacs` in the vault) and a
   5/5 byte-identical content spot-check. So this is a delta sync, not a
   494 GB recopy.

**Why not the other way round.** USB2 is the off-site backup. Pointing the
pipeline at it, or writing names into it before the vault agrees, makes the
backup the thing being managed — the same mistake as letting MUSAEUS see
`~/Music`. The vault is authoritative; USB2 receives.

#### The album-name utility, reviewed 2026-09-14

`propose_album_names_v3.py` still lives only in `~/Desktop/POST.Code/`. It is
read-only on the vault (`mode=ro`; it writes a CSV and its own cache and
nothing else), and that claim was checked rather than taken on trust.

Four defects found and fixed while reviewing it:

1. **Its test file was not Python.** `test_propose_album_names_v3.py` began
   with `cat << 'EOF' > ~/Desktop/...` — a shell heredoc pasted verbatim —
   so it had never once run. Repaired.
2. **Coverage had gone backwards.** v2 had 22 tests; v3 shipped 9, dropping
   noise-stripping, year parsing and single-detection entirely. Merged back
   to **26 passing**, including the three-source cases.
3. **Spotify was silently inert.** The script reads `os.environ` only, while
   the console's option 13 writes to `~/.config/musaeus/credentials.env`.
   Grey's Spotify keys were configured and unused, and the run said
   "2 sources" with nothing to suggest a third was expected. It now loads
   MUSAEUS's own env files (setdefault, so a shell export still wins) and
   prints which sources are live.
4. **A fetch failure was cached as an answer.** `cache_put` ran on the
   `except FetchError` path, so one rate-limit blip recorded "this source has
   nothing for this track" permanently and no later run would re-ask. Now a
   transport failure is never cached.

**Spotify cannot work at all**, and this is not a code problem: auth succeeds
and issues a token, then `/v1/search` answers **HTTP 403 "Active premium
subscription required for the owner of the app"**. A token is not permission
to search. The script now probes once at startup and drops Spotify cleanly
rather than failing once per track for thousands of tracks and spending the
whole throttle budget collecting nothing. Restoring Spotify needs Premium on
the account behind the app, not a code change.

**Resolved 2026-09-14: both are now in the repository**, as
`scripts/album_names/propose_album_names.py` and `apply_album_names.py`, with
52 tests and a README. Grey called it, and the move immediately paid for
itself — see below.

#### The article bug: 1,071 rows that were never actually asked about

**This is the biggest single finding of the day, and it is the
authorities-drift failure again.**

MUSAEUS stores the article as a suffix — `Beatles, The` — so a folder-browsed
library sorts under B. No music service has heard of that string.
`musaeus/artist_form.py` exists precisely to say so, and had **already
measured it on 2026-08-29**: *376 of 839 cached misses were in `X, The` form,
and 0 of 2,158 hits were.* Not one article-suffix lookup had ever succeeded.

The rule existed, in the right module, correct. The Desktop script could not
import it, so it asked in the stored form and got silence.

| | |
|---|---|
| proposal rows with a trailing-article artist | **1,072** |
| of those, `4-NO ANSWER` | **1,071 — 99.9%** |
| trailing-article rows in the DISAGREE tier | **0** |

A perfect correlation. The Beatles, The Who, The Chieftains, The Rolling
Stones, The Byrds, The Doors — none of them were ever actually asked about.

    "Who, The" + "Baba O'Riley"  ->  itunes ''                deezer ''
    "The Who"  + "Baba O'Riley"  ->  itunes "Who's Next (DE)" deezer same

That second line is a `1-AGREED` that was being discarded. **Re-asking 25 of
those rows through `natural_form()`: 19 resolved, 5 straight to `1-AGREED`.**
Extrapolated across the 1,071: roughly 810 answers, ~210 auto-applicable.

**The lesson is the one this project keeps relearning:** when a tool gives a
uniformly bad answer, check whether it is being *asked* correctly before
concluding the data is poor. The fix was one function call that already
existed.

#### Third source: MusicBrainz, replacing Spotify

Spotify cannot be a source. MusicBrainz is free, needs no key, and ORPHEUS
used it for this exact job (`SCRIPTS/orpheus_album_tagger.py`, MB score
threshold 90). Its own relevance score is **not** trusted here — a search for
Fleetwood Mac's "Dreams" returns a recording titled "Mac dreams" at score
100 — so it is matched by the same strict folding as iTunes and Deezer.

Measured on 12 real `3-SOURCES DISAGREE` rows: MusicBrainz answered 7 and
broke the tie in 5. On `4-NO ANSWER` rows it answered 0 of 8 — because those
were the article bug, not a missing source.

#### The apply script's missing guard

`apply_agreed_albums.py` selected on confidence alone and updated whatever
row the CSV's `archive_id` named, **with no check on the current album**. It
was safe only because that CSV happened to hold blank-album rows. Re-run
after a later pass had filled some in and it would have replaced real album
names with proposals — the rows it is least entitled to touch being exactly
the ones a human had already ruled on.

`apply_album_names.py` refuses. Dry-run against the already-applied CSV:
**1,225 skipped, 0 written**. The old script would have rewritten all 1,225.

---

## ~~P0 — running now, no action needed~~ — RETIRED 2026-09-14

> Left in place because the measurement is still useful; the live-process
> claim is not. **PID 951539 and PID 1953006 are long gone** — that text
> described processes running on 2026-09-07 and was still saying "running
> now" a week later. Do not trust a PID in a document.

~~**The LUFS bake** (`scripts/alac_library/build_alac_library.py --execute`),
PID 951539. **~1,800 of 16,200 left.**~~

It only runs while you are away from the keyboard — IdleThrottle SIGSTOPs the
encoder and releases 40s after the last input, so `ps` showing state `T` is
correct behaviour, not a stall. Measured: **325/h unattended, 0/h during an
hour of conversation.** *(Throttle behaviour still current — the useful part
of this entry.)*

~~**Queued behind it:** the decode scan of all files never decode-checked
(PID 1953006, waits on the bake, writes to
`~/Desktop/MUSAEUS_corrupt_scan_2026-09-07.log`).~~ **Still the
highest-value thing to run, and still unrun as far as this document knows** —
whether it completed during the undocumented Sept 10–13 window is not
recorded. Re-check before assuming either way.

Do NOT run `organize` while a bake runs; both move files.

---

## P1 — needs me
*(was "before Sept 8" — the deadline is gone, the order is not)*

1. ~~**Lossless-fraud detection.**~~ **BUILT, MEASURED, REJECTED 2026-09-07.**
   It does not work on this library, and the data says so plainly. Do not
   rebuild it without reading this first.

   Method: decode 25s from mid-track, 8192-point FFT, find the highest
   frequency still within 45 dB of the musical band. A lossy encoder should
   leave a brick wall — 16 kHz at 128 kbps, ~19 kHz at 320.

   Calibrated against 20 files whose SOURCE codec was AAC (certainly lossy)
   and 20 whose source was FLAC (certainly lossless):

       lossy    14.6 16.0 17.2 17.2 17.3 17.4 18.4 19.0 19.1 19.6
                19.9 20.0 20.1 20.3 20.6 20.7 20.8 20.9 20.9 21.1   median 19.8
       lossless  9.9 14.4 15.5 15.6 16.0 16.9 18.8 19.4 20.3 20.6
                20.7 20.9 21.1 21.1 21.4 21.6 21.7 22.1 22.1 22.1   median 20.6

   **80% of files fall in the overlap band.** Every threshold mislabels at
   least as many genuine lossless files as it catches lossy ones:

       <16 kHz  catches  1/20 lossy, mislabels 5/20 lossless
       <17 kHz  catches  2/20 lossy, mislabels 6/20 lossless
       <18 kHz  catches  6/20 lossy, mislabels 6/20 lossless
       <20 kHz  catches 12/20 lossy, mislabels 8/20 lossless

   Two reasons, both specific to THIS library. Modern AAC at 256 kbps keeps
   content to 20–21 kHz, so it is spectrally indistinguishable from lossless.
   And genuine lossless transfers of 1950s–70s recordings are band-limited by
   the master tape, not the encoder — The Who's "The Kids Are Alright" tops
   out at 14.7 kHz and one FLAC reaches only 9.9 kHz. A library weighted to
   that era is the worst possible case for this test.

   Shipping it would flag Grey's oldest and most valuable recordings as
   frauds. That is the crying-wolf failure, with the added cost that a
   "this master is fake" report invites deleting a good file.

   The probe is kept at `~/.claude/jobs/39e88957/tmp/fft_probe.py` if anyone
   wants to re-measure. Doing it properly needs encoder-artefact analysis
   (scale-factor banding), not a cutoff threshold.

2. ~~**Push the pending commits.**~~ **DONE 2026-09-08.** Eight commits
   pushed to `fix/dedupe-policy-and-permissions-sweep` (`0394814..1ab15f2`),
   including the decode gate and the cover-art fix. Nothing unpushed.

## P1a — added 2026-09-08 (decode gate + bit rot)

1. ~~**`bitrot` is protecting 8.8% of the masters.**~~ **It was protecting
   0%.** Measured 2026-09-08:
   `archive_tier_hashes` holds **1,385 baselines** against **15,816 files**
   in `ALAC_Archive`. The stage works — it is the only thing in MUSAEUS that
   can catch a file which decoded cleanly in September and rots in January —
   but a file with no baseline entry is reported as *new*, not as corrupt,
   so 91% of the archive is currently outside its reach.

   **Do this:** `~/musaeus_jobs/bitrot.sh baseline`, once, after the CAR
   build finishes. Then `~/musaeus_jobs/bitrot.sh verify` on whatever
   schedule you like.

   **Read before re-baselining:** a rebaseline records whatever is on disk
   *right now* as the truth. Baseline a file that is already rotted and the
   rot becomes the baseline and is never reported again. Baseline after a
   bake, never in response to an unexplained mismatch.

   **DONE 2026-09-08** — and a verify pass first showed the 8.8% figure was
   generous. `archive_tier_hashes` keys on **path**, and every one of the
   1,385 baselined paths was gone from disk:

       files to verify: 15816
       ok: 0
       corrupt (hash mismatch): 0
       new (no baseline yet): 15816
       missing from disk (was baselined, gone now): 1385

   So the baseline was not 8.8% valid. It was **0%** valid. Nothing on disk
   had a usable baseline, and the rebaseline had nothing to overwrite —
   which is the only reason it was safe to run against a live library.

2. ~~**`bitrot`'s baseline goes stale every time a file moves.**~~
   **FIXED IN CODE 2026-09-08 — but the live vault still needs the
   migration below.** Kept in full because the reasoning is what stops it
   being undone.

   **The four commands, in this order. Order matters.**

   ```
   ~/musaeus_jobs/bitrot.sh baseline    # running since 21:12, ~5 h
   ~/musaeus_jobs/bitrot.sh backfill    # ~3 h — gives each row its PCM identity
   ~/musaeus_jobs/prune_stale_baselines.sh
   ~/musaeus_jobs/bitrot.sh verify      # should now say ok: ~15,816, new: 0
   ```

   The baseline currently running was launched **before** the fix, so its
   rows carry byte hashes and no PCM identity. `backfill` adds the identity
   without recomputing a single SHA-256 — on this vault that is 592 GB of
   work not repeated. Run it before the prune: the prune's safety rule
   depends on it.

   **Why the prune rule is narrower than "the path is gone".** A file that
   MOVED also has a baseline row whose path is gone — and that row is
   precisely what lets verify recognise the move. Deleting by missing path
   alone would throw those away and quietly restore the bug. The script
   deletes only rows that are **both** pathless **and** without a PCM
   identity, i.e. rows nothing can ever match again.

   The original diagnosis follows.

   ~~This is the real defect the verify pass exposed, and it will silently
   recur.~~

   `archive_tier_hashes.path` is the key. `organize`, `canonicalize`,
   `finalize` and `migrate_to_archive` all rename or relocate files as a
   matter of course, and the LUFS bake rewrites `archive.file_path`
   outright. Every one of those quietly orphans the baseline row. A verify
   run afterwards reports the file as **new**, not as corrupt — so the check
   goes silent rather than loud, and a silent integrity check reads exactly
   like a passing one.

   That is the same shape as the `library files with no row: 0` incident:
   a green result that means "I looked at nothing".

   **Options as they stood before the fix** (the first was taken):
   - key the baseline on `audio_hash` (PCM identity, already computed,
     already survives re-tagging and moves) instead of on path
   - failing that, re-baseline as the last step of any run that moves
     files, and make `verify` FAIL rather than pass when the "new" count
     is a large fraction of the library

   Until one of those lands, treat a clean `bitrot verify` as meaningful
   only if its `new:` count is near zero. **Check that line first.**

3. **PARTLY CLOSED 2026-09-08 — `corrupt` and `bitrot` now preview.** The two
   the note below picks out as worth doing first both have a
   `plan_candidates(conn, cfg)`, and both are reachable from the real CLI:
   `musaeus dry-run` shows corrupt, `musaeus bitrot --dry-run` shows bitrot.
   Ten stages had one; twelve do now. The remaining 19 still print
   `no preview available`, and everything the entry says about them stands.

   Measured against the live vault at the time of writing:

   ```
   corrupt    16,103  CATALOGUED tracks to scan; at most 200 never-checked
                      files are decoded per run
   bitrot     15,813  15813 file(s) to hash; 0 have no baseline (100.0%
                      covered) — a verify reports those as new, not as corrupt
   ```

   **bitrot's preview leads with baseline coverage, not with a total.** That
   is the number the 2026-09-08 verify pass proves you need: an unbaselined
   file is reported as *new*, not as corrupt, so a mostly-unbaselined archive
   returns a green verify having compared nothing. The 100.0% above is the
   rebaseline holding; the figure independently reproduces the handoff's
   15,813, from a directory walk rather than from the same query.

   Arity was guarded only across `DEFAULT_PIPELINE`, which does not contain
   bitrot — a guard that could not fire for the one standalone stage. There is
   now a second check over every stage that defines the hook (12 found).

   ~~**`--dry-run` previews nothing for 21 of the 31 stages.**~~ It prints
   `no preview available for this stage` and the run wrapper never calls
   the stage at all (`musaeus/planner.py:199` — a stage without a
   `plan_candidates` method gets a `None` count and is skipped).

   Affected: `preflight, permissions, sentinel, deny-list, scholar, health,
   corrupt, albumart, artist-consolidate, various-artists-fix,
   tribute-quarantine, cross-dupe, neardupe, classical-composer,
   canonicalize, finalize, organize, enrich, mb_enrich, identity-tag,
   bitrot`.

   This has already cost real work: an overnight `musaeus corrupt
   --dry-run` scan was queued and did nothing, returning in zero seconds.
   The output is not wrong — it says plainly that it cannot preview — but
   it is easy to read as "nothing to do", especially at the end of a long
   day.

   **Do not use `--dry-run` to estimate the scope of those stages.** It is
   not a preview; it is an admission that there is no preview.

   **This is NOT fixed by making the CLI call each stage's own `dry_run()`
   method.** Those methods exist and look like the obvious answer; calling
   them from the CLI would undo P0-02. `--dry-run` routes to the planner
   deliberately, precisely so it no longer means "execute with a flag set":
   the planner never instantiates a stage, never opens a writable
   connection and never calls `ensure_dirs()`. That guard is the reason the
   blanket refusal on `--dry-run` could be lifted at all.

   **The correct fix is to give a stage a `plan_candidates(conn, cfg)`
   method** — a pure, read-only count against a read-only connection, which
   is what the planner already calls where one exists. Ten stages have one.
   Worth doing for `corrupt` and `bitrot` first, since those are the two
   whose scope somebody actually wants to estimate before committing hours
   to a run.

4. ~~**Run `~/musaeus_jobs/recheck_decode_failures.sh` once.**~~
   **DONE 2026-09-08. The library has been decoded end to end.**

   **16,107 of 16,107 CATALOGUED files decoded in full. 8 are damaged —
   0.05%.** The sweep flagged 11; the recheck cleared 3 as cover-art false
   positives, and every surviving error names the audio stream or the
   container, none the artwork.

   Ruling CSV: `~/Desktop/MUSAEUS_decode_damaged_2026-09-08.csv`.

   | artist | title | verdict |
   |---|---|---|
   | Carlos Santana | Bella | no other copy — re-source |
   | Daryl Hall & John Oates | Kiss on My List | only an 85s copy against 265s |
   | Foreigner | Feels like the First Time (2008 Remaster) | only a 247s copy against 161s |
   | M/a/r/r/s | Pump Up The Volume (UK 12" Remix) | only a 308s copy against 389s |
   | Rage Against the Machine | Testify | replaceable — clean copy, same length |
   | Spirit of the West | Homelands [Jigs…] | replaceable |
   | Who, The | Cut My Hair | replaceable |
   | ZZ Top | Legs | replaceable |

   **Read the middle three carefully before deleting anything.** A first
   pass said all seven had "another clean copy" and that was wrong: a
   same-title match is not a same-recording match. An 85-second file is not
   a replacement for a 265-second song, and a 12" remix is not its own
   single edit. Only a length match within 5% earns the word replaceable.

   **RESOLVED 2026-09-08 — the four replaceable copies are deleted.**
   Manifest: `~/Desktop/MUSAEUS_deleted_damaged_2026-09-08.csv`. Every
   keeper was re-decoded in full immediately before its damaged twin was
   removed, and matched on duration to within 0.03 s. The four unreplaceable
   ones are untouched and still need a ruling.

   **A second selection bug, caught only because deletion is irreversible.**
   The CSV named the wrong survivor for Spirit of the West. It picked the
   *first* candidate inside the 5% window — a 241.2 s, 44.1 kHz/16-bit copy
   — when the real match was a **237.59 s, 96 kHz/24-bit** copy from
   *Tripping Up the Stairs*, 0.03 s from the damaged file. Both passed the
   window; only one is the same recording, and it is also the better master.

   The tolerance test answered "is there something close enough?" when the
   question is **"which of these is the same recording?"** Those differ
   whenever more than one candidate qualifies. **Any future replaceability
   check must rank candidates by closeness and show the runner-up**, not
   return the first hit. A 5% window on a 4-minute song is ±12 seconds —
   easily wide enough to admit a different take, an edit, or a remix.

   **Side finding worth its own look:** that 85-second *Kiss on My List* is
   itself almost certainly a fragment, and `doctor`'s truncated-fragment
   check will never say so — it flags files under 60s beside a sibling over
   120s, and 85s falls in the gap between those bounds. Widening them is
   what the 120s-floor measurement already ruled out (397 complete
   recordings flagged), so the gap is deliberate, not an oversight. It does
   mean fragments between 60s and 120s are invisible to that check.

6. ~~**Run `~/musaeus_jobs/recheck_decode_failures.sh` once, after the
   2026-09-08 sweep finishes.** That sweep was launched from code that
   counted any ffmpeg stderr as damage, and kept it in memory for the whole
   run. Broken cover art therefore reads as broken audio at a rate of about
   0.15% — three false accusations in the first 1,950 files, so expect
   roughly 18 by the end. The recheck decodes only the rows already marked
   damaged and clears the ones that were never damaged. Real damage stays
   flagged.

   **The CSV that sweep writes to the Desktop is not corrected by the
   recheck** — it is a file, written once, and it will list those false
   accusations. Read the recheck's own output as the answer, not
   `MUSAEUS_decode_failures_2026-09-08.csv`. Nothing was moved or deleted
   either way; a wrong entry there costs a second look, not a file.~~

5. **`Spirit of the West — Homelands [Jigs - the Kesh, the Blackthorn
   Stick]` is damaged. Re-source it.** Found by the new pre-bake gate on its
   first run, so it is one of the four previously-undiagnosed unbaked rows.

   Diagnosed 2026-09-08. The master in `ALAC_Archive/2026-09-04/Spirit of
   the West/Spirituality (1983-2008...)` is 48 kHz / 24-bit ALAC declaring
   **237.6 s**. It decodes cleanly to **2:47** and then fails for the rest of
   the file: `Error while decoding stream #0:0: Not yet implemented in
   FFmpeg, patches welcome` ×17, then `Invalid data found`. `#0:0` is the
   **audio** stream, so this is not the cover-art false positive — and it is
   not an unsupported ALAC feature either, or it would have failed at the
   first frame rather than 70% of the way in. It is damage inside the stream:
   exactly the shape the decode audit exists to find, and exactly what would
   otherwise have been baked into a listening copy.

   A different recording of the same tune (96 kHz, from *Tripping Up the
   Stairs*) is already in ALAC-Library and decodes in full. It is a different
   album version, not a replacement.

## P1b — the CAR build's 60 errors (reviewed 2026-09-08)

Reviewed on Grey's question "anything negative here to report?". Log:
`~/Desktop/MUSAEUS_car_build_2026-09-07.log`. The run that resumed
2026-09-08 04:55 UTC: **3,465 converted, 8,437 already done, 60 errors** —
0.5%. All 60 are from this run, not carried over from an earlier one.

**The good news first, and it is genuinely good.** Three of the errors are
`verification failed: duration mismatch`:

| | source | output |
|---|---|---|
| Carlos Santana – *Bella* | 268.2 s | 143.8 s |
| M/a/r/r/s – *Pump Up The Volume (UK 12" Remix)* | 389.1 s | 298.0 s |
| Rage Against the Machine – *Testify* | 210.1 s | 91.3 s |

**All three are on the decode audit's damaged list.** Two entirely
independent methods — a full decode, and a source-vs-output duration
check — found the same three files. That is the strongest evidence in this
project that the decode audit measures something real.

It also shows the CAR builder already had the guard the ALAC bake lacked
until today: it verifies its output against its source and REFUSES rather
than shipping a truncated encode. The pre-bake gate added in `57b9209`
brings the ALAC tier up to the same standard.

**The other 57 are not content problems.** 58 of the 60 error sources decode
clean under a full audit. What is wrong is naming:

- **at least 8: the artist is truncated at `&`.** `Echo & the Bunnymen – The
  Killing Moon` was written to a folder called `Echo`, as
  `Echo - The Killing Moon.m4a`. Same for `Daryl Hall & John Oates`,
  `Earth, Wind & Fire`, `Gladys Knight & The Pips`,
  `Benny Goodman & His Orchestra`. This is Grey's ampersand ruling appearing
  in a third place: **`&` joins artist names and must not be split** when it
  is part of the band's own name.
- **14: the `(N)` dedupe suffix is stripped**, so `... (3).m4a` and `....m4a`
  claim the same output path. **13 of those 14 are already in the car edition
  under the un-suffixed name**, so almost nothing is actually lost here.
- **~35 not root-caused.** The output path is correct and the source decodes,
  but no `.bake_tmp` was produced, so ffprobe reported it missing. Said
  plainly rather than guessed at.

**What it costs, concretely: 32 of the 60 are still absent from the car
edition.** The other 28 are present. Nothing is lost from the library
itself — every one of those 32 remains in ALAC-Library — the car copy is
simply not there.

**Not urgent.** The car edition is the disposable tier: it is rebuilt from
the masters whenever wanted, and being 32 tracks short of 11,900 does not
threaten anything. Fix the ampersand split before the next full CAR rebuild
and most of it goes away.

## P1c — Repair Register triage (2026-09-08)

Thirty findings, `~/Downloads/MUSAEUS Repair Register.pdf`. Triaged and
ranked below so this can be picked up cold. **Ranked by what it costs if left
alone**, not by how hard it is.

Two of the Register's own framing claims are wrong and are corrected here,
both verified: the vendored files are **not** byte-identical (ORPHEUS 461
lines, MUSAEUS 799, patched 2026-08-16 — syncing them would clobber those
patches), and **M-01 does not exist in ORPHEUS at all**. Check each O-finding
against the MUSAEUS copy before assuming it applies twice.

### Tier 1 — loses data, or ships silently wrong audio

| id | state | what it costs |
|---|---|---|
| **M-01** | **FIXED `88ecf5c`** | an unreadable source deleted its own good encode |
| **M-02** | **FIXED `3bb430b`** | **the Register's figure was an inference and is wrong by three orders of magnitude — see below.** Original entry: **the biggest one left.** The resume check compares duration *only*, so every output encoded before the `-ar` cap and `-ac 2` downmix reports `SKIP DONE`. By the code's own docstring that is **4,862 of 10,545 files above 48 kHz, 4,223 of them at 192 kHz**. The car edition is silently wrong for thousands of files and **a normal re-run will never fix them**. Fix: compare sample rate and channel count too — ask "is this what the current settings would produce", not "is something roughly this long here". |
| **M-05** | **FIXED `3363bf2`** | `--dry-run` is nested inside `if args.from_catalogue:`, so a dry run over hand-dropped files takes the else branch into a real ~44-hour encode, with masking and DB writes. A safety flag that does not stop anything. `--limit` and `--budget-gb` are ignored outside that branch too. |
| **M-14** | **FIXED — and it was CONFIRMED, not plausible** | leaked `_staged_<pid>` trees were never cleaned after a successful build, and `find_input_files()` excluded `_output` but not them, so a later non-catalogue run re-ingested the whole catalogue. **Measured 2026-09-08: 3 leaked trees, 41,811 symlinks, 0 genuine dropped files — the script reported 41,031 inputs for a library of ~16,000.** Found while *verifying M-05*: its new dry-run guard printed the 41,031. Before M-05, that same command would have encoded them. |
| **O-01/O-02** | **FIXED `ac0d1ef`** (MUSAEUS copy) | the noise chain gates on `.exists()`: a truncated or 96 kHz bed is accepted and mixed under all ~10,000 tracks. The generator grew `_is_good_track` for exactly this; the consumer never did. **`copy_noise_tracks` now validates each bed and refuses by name. Two further M-12-shaped holes closed with it: an unprobeable bed took the raw-copy branch precisely because nothing could tell what it was, and a failed re-encode copied the source as-is — shipping the 96 kHz file the re-encode existed to replace. ORPHEUS's own copy is untouched; see below.** |


**O-01/O-02 left one thing open, and it is worth knowing (2026-09-08).**
`orpheus_noise_generator._decodes_cleanly` — the check the consumer now reuses —
is a surviving copy of the "any stderr means damage" rule that `c9542c4` fixed
elsewhere. It passes no `-vn` and treats any stderr as damage, so a file with
broken cover art and perfect audio reads as damaged. It is **correct for the
beds it faces** and that is measured, not assumed: all six in `RUNS/Noise` probe
as a single audio stream, no artwork, 44.1 kHz. It is wrong in general.

Not fixed here for two reasons. The file is shared with ORPHEUS (`SCRIPTS/`
carries the same function), so changing it is the sync question rather than a
bug fix; and the corrected version lives in `musaeus.duration`, which this
vendored tree deliberately does not import. **If a noise bed ever carries
artwork, this check will call it damaged — loudly and wrongly, but never
silently**, which is the right way round for a bed that goes under everything.

**M-02, measured after the fix (2026-09-08).** The Register cites *"4,862 of
10,545 files above 48 kHz"* as the damage. That is a count of **sources that
trigger the cap** — the live DB says 5,370 above 48 kHz, 4,465 of them at
192 kHz — **not** a count of wrong outputs. Probing all **15,891** encoded
files found:

| | |
|---|---|
| outputs above 48 kHz | **0** |
| outputs with more than 2 channels | **3** |

The rate cap is working on encode. What M-02 actually left behind is a stale
pre-cap remainder of **three files**, all 48 kHz 5.1, all now correctly
refused by the fixed check:

- `Hoobastank - The Reason` — source 48 kHz/6ch
- `Billy Squier - The Big Beat` — source 48 kHz/6ch
- `Beck - The Paisley Experience` — **source 192 kHz/6ch, output 48 kHz/6ch**

**The Beck file is NOT evidence for M-12 — checked, and the plain
explanation wins.** Its rate was capped 192 → 48 while its channels were not
downmixed, which looked like M-12's signature (the two flags come from two
independent probes, and M-12 says either vanishes when its probe returns
None). The timeline refutes it:

| | |
|---|---|
| `-ar` cap added | **2026-08-31** (`f70c6ad`) |
| all three offending outputs encoded | **2026-09-01** |
| `-ac 2` added | **2026-09-02** (`bbdd4db`) |

All three were encoded in the one-day window when `-ar` existed and `-ac`
did not. The asymmetry is chronology, not a probe failure. **M-12 remains
PLAUSIBLE and still needs reproducing on its own terms.**

Recorded because the wrong version of this note was committed first, and the
check that overturned it — compare the file's mtime against the commit that
added the flag — took about a minute. A finding that "looks like the shape
of" a known defect is a hypothesis, not evidence for it.

**The repair is three files, not a rebuild.** The defect was real — a blind
check hides its misses for ever — but knowing the size changes what you
schedule. A normal `--from-catalogue` run will now redo these three.

**A note on measuring it.** The first offender scan reported one file; an
independent count said three. The scan was simply still running — but its
script also exited silently whenever a probe failed, so it *could* have
under-reported and nobody would have known. It was rewritten to emit
`PROBE_FAILED` instead of skipping, and re-run clean: 3 offenders, 0 probe
failures, agreeing with the count. **A measurement script needs the same
"report your coverage" discipline as the checks it is measuring.**


~~**The three leaked trees are still on disk and now harmless.**~~ **DELETED
2026-09-08 on Grey's word.** `find_input_files()` skips them by name, so nothing
would have walked into them again; the cleanup only removes *this* run's tree,
deliberately — sweeping other PIDs' trees is what caused the 2026-09-01 incident
where a dry run deleted the staging a live build was reading from.

Removed by hand instead, with all five §7 jobs confirmed clear first, so no build
was reading from them. Measured immediately before deletion, and it matched the
Register's figures exactly:

| tree | symlinks | regular files | size |
|---|---|---|---|
| `_staged_2384574` | 15,684 | **0** | 101 MB |
| `_staged_3083696` | 15,684 | **0** | 101 MB |
| `_staged_34543` | 10,443 | **0** | 74 MB |
| | **41,811** | **0** | **276 MB** |

Zero regular files in any of the three: nothing but symlinks and the directories
holding them, every link pointing out to `Libraries/ALAC_Archive/`. `rm -rf` on a
symlink removes the link and never the target, and a canary target was stat'd
before and after to prove it — `MGMT — Time to Pretend`, 72,294,065 bytes, byte
identical afterwards. `_output/` was not touched.

### Tier 2 — guards that cannot fire

The §5 pattern, five more times. Each of these *looks* like protection.

| id | state | what it costs |
|---|---|---|
| **M-03** | **FIXED** | line 545 inlines `max(1.0, src * 0.02)` while `_DURATION_TOLERANCE_SEC = 2.0` sits at line 142, and the comment claims they agree. A 30 s track drifting 1.4 s on AAC priming is **accepted at write time and rejected on the next run — deleted and re-encoded for ever**. The guarding test greps for the constant and is structurally blind to an inline literal. `musaeus/duration.py:63` already has `tolerance_for()`; call it. |
| **M-04** | **FIXED** | `is_protected('Andrews Sisters (the)')` is True; `'Andrews Sisters, The'`, `'The Andrews Sisters'` and `'Andrews Sisters'` are all False — and `normalize.py` actively rewrites the working spelling into the dormant one. `genre_law._key()` already folds all three article forms and its docstring records that 246 rules were dormant for this exact reason. The test pins the dormant spelling, cementing it. |
| **M-10** | **FIXED** | `PROTECTED_ARTIST_NAMES` exists in two modules with **disjoint** contents, so the "one home" guard — which keys on overlap ≥ 2 — can never fire. `normalize.py` runs `UPDATE archive SET artist=?` and imports nothing from canon. |
| **M-09** | **FIXED** | `_load()` clears `_allowed` but not `_allowed_lower`, so a reload after the file disappears raises `ValueError` instead of returning None. |
| **M-11** | **FIXED** | the ERROR-severity semgrep rule has **never scanned `tests/`** — semgrep's bundled defaults exclude it and `--no-git-ignore` does not lift it. Naming a file directly returns five real hits. |


**M-04, measured (2026-09-08).** Of the thirteen canon entries, **exactly one
was dormant** — `andrews sisters (the)` — and the library stores that artist
as **"Andrews Sisters, The", 4 rows**, which is precisely the spelling that
returned False. The other twelve matched their stored spelling already, so
the blast radius was one artist and four files.

The *failure mode* is the systemic part, and it is why this is worth more
than four rows: `normalize.py` rewrites names **into** the suffix form, so
the pipeline actively converted the one working spelling into a non-working
one before anything asked whether it was protected. A dormant rule looks
exactly like an absent one.

`is_protected()` now folds through `GenreLaw._key()` rather than restating
the rule — two modules folding differently *is* the incident, and GenreLaw's
own docstring records 246 genre rules dormant for the same reason. A test
pins the coupling so they cannot drift apart again, and another runs the
whole live artist list through it.

`&` is deliberately **not** folded: "Of Monsters and Men" spells its own name
with "and", and a blanket ampersand fold would protect a name nobody listed.


**M-10, and a correction to how it was described (2026-09-08).** The Register
says the one-home guard "cannot fire". It fires correctly for what it guards
— duplicated **contents**, needing `_MIN_SHARED_ENTRIES` matches — and the two
sets share *no* entries, so it had nothing to see. It answered its own
question right; nobody had asked the other one.

The two lists are **genuinely different concepts**, so they were renamed
rather than merged, exactly as the Register's own repair note allows:

| module | guards against | example |
|---|---|---|
| `canon/protected_artists.py` | an ampersand band being **split** | `Hall & Oates` |
| `stages/normalize.py` → now `ARTICLE_LOOKALIKE_ARTISTS` | a foreign article being **moved to the suffix** | `De La Soul` → `La Soul, De` |

**Nothing was actually broken.** Measured: `_normalise_artist` returns "no
change" for twelve of the thirteen canon names, and the thirteenth is the
article repair, which is intentional and — since M-04 — still protected
afterwards. The hazard was a reader importing the wrong one and getting a
guard that is silently empty for the names they meant. This project's
recurring shape.

A new guard now keys on the **identifier**, not the contents, and it was
proved red-then-green against a deliberately reintroduced collision before
being kept.


**M-03 (2026-09-08).** There were **three** rules, not two:

| where | rule | 30 s track, 1.4 s drift |
|---|---|---|
| `_verify_bake` | flat `2.0`, no scaling | **accepts** |
| `_output_matches_source` | inline `max(1.0, src * 0.02)` | **rejects** |
| `musaeus.duration.tolerance_for` | `max(2.0, recorded * 0.02)` | accepts |

So a track that AAC priming drifts by 1.4 s was **accepted at write time and
rejected on the next run** — deleted, re-encoded, and reported `CONVERTED`,
every run, for ever.

Two things hid it. The resume check's comment claimed it asked *"the same
thing `_verify_bake` asks of a fresh encode"*, which was false — a claim that
reads as verification and is decoration. And the guarding test greps for
`_DURATION_TOLERANCE_SEC\s*=\s*([0-9.]+)`, finds the `2.0` on its own line,
and passes: **an inline literal is structurally invisible to it.**

Both call sites now use one `_duration_tolerance()`, a deliberate **mirror**
of `musaeus/duration.py` — this file is vendored ORPHEUS code that runs
standalone and cannot import `musaeus`. A test pins the two copies across ten
values, which is the only thing keeping them honest. The `1.0` floor is gone:
it appears in no ruling, and 2026-09-02 settled 1.5-vs-2.0 at 2.0.

The new guard parses the file rather than grepping it, and was proved
red-then-green. A first draft *did* grep, and failed on the docstring of the
very function that fixes the bug — a guard that cannot tell code from prose
is the same class of mistake as one that cannot see an inline literal.


**M-09 (2026-09-08).** Reproduced against the real class before touching it:
remove `Genre_Allowed.txt`, call `reload()`, and `_allowed` holds 0 entries
while `_allowed_lower` still holds the previous 3. The next lookup raises
`ValueError: zip() argument 2 is longer than argument 1`, where the contract
says return `None`.

`_allowed_lower` is now derived **outside** the `exists()` branch, so the two
cannot disagree by construction rather than by discipline.

**The `strict=True` zip is not the defect and was kept.** It converted a
silent mis-pairing into a loud one; without it the fuzzy matcher would have
scored each genre against some *other* genre's lower-cased text and returned
a confident wrong answer. Worth naming, because almost everything else in
this register is a guard that could *not* fire — this is one that did.

Also corrects the module docstring, which named
`genre_allowed.txt` / `genre_map.tsv<TAB>`. Neither has ever existed. The
loader's own comment records what that cost: the real map has used `" => "`
since it was written, so **not one of its 51 rules ever loaded**, and with no
allowed file either, `resolve()` returned `None` for every genre ever passed
to it — GenreCanon was wired into EnrichStage and doing nothing at all.


**M-11 (2026-09-08).** Reproduced exactly: the documented command scanned
**136 files, none from `tests/`**, and returned clean. An ERROR-severity rule
had never examined the tree it actually matches in, and the passing exit code
asserted coverage that did not exist.

Fixing it exposed a **second gap the Register did not mention**: the same
defaults were hiding `scripts/car_library/vendor/`, so three findings in the
vendored ORPHEUS code had never been reported either.

The command now scans **296 files, 160 from `tests/`**, and is clean —
clean *because it looked*. Ten matches in `tests/` are suppressed inline,
each carrying `# nosemgrep: <rule-id> -- <reason>`; a test refuses a bare
`nosemgrep`, so every exception is a recorded decision. `vendor/` stays
excluded but explicitly, with its reason written down and its duplication
pinned by `test_car_duration_tolerance_is_one_rule.py` instead.

**One trap for whoever runs these tests.** `conftest.py` redirects `HOME`
before any import so the real credentials file cannot leak into the suite —
correct, and it stays. But semgrep is installed under `~/.local`, so under
the fake HOME its launcher cannot import itself, returns empty stdout, and
that reads as "no findings". A first draft of the new test took that at face
value: **a test about a scanner that silently scans nothing, itself silently
scanning nothing.** It now takes the real home from the password database
rather than the environment, and treats empty output as an error.

### Tier 3 — operator-facing and robustness

| id | state | what it costs |
|---|---|---|
| **M-06** | **FIXED** | `MUSAEUS_FORCE_REENCODE=0` turns force-reencode **on** — `bool("0")` is True. Setting it to `0`/`false`/`no` to *disable* the override triggers a full 10,545-file re-encode. Verified 2026-09-08. Worth grepping both repos for the pattern. |
| **M-07** | **FIXED** | a comment tells the operator to use `--force`; the script defines no such flag, and never names the env var that does work. |
| **M-08** | **FIXED** | three ffprobe helpers dropped the `timeout=30` their sibling in the same file uses. ffprobe blocks for ever on a truncated container — exactly this code's input — and with `MAX_WORKERS = 4`, four such files hang the build silently. |
| **M-12** | **FIXED — and it was real** | `-ar` and `-ac` are dropped whenever the probe returns None, producing the unpinned encode the docstring warns about (a 44.1 kHz master emerged as 96 kHz AAC, measured 2026-08-31). Refuse the file instead. |


**M-06 / M-07 / M-08 (2026-09-08), fixed together — one file, one shape.**
Each is the code and the operator disagreeing about what it does.

- **M-06** — `bool(os.environ.get(...))` tests *presence*, and `bool("0")` is
  True. Setting `MUSAEUS_FORCE_REENCODE` to `0`, `false` or `no` — the three
  spellings anyone reaches for to turn an override off — re-encoded all
  10,545 files. Now `_env_flag()` reads the value; worth grepping both repos
  for the pattern.
- **M-07** — a comment named a `--force` flag the script has never defined,
  so following it produced an argparse error while the control that works
  went unnamed. **A wrong instruction costs more than a missing one.** A test
  now parses the real `add_argument` calls and refuses any comment naming a
  flag that is not among them.
- **M-08** — `probe_sample_rate`, `probe_channels` and `_probe_duration`
  dropped the `timeout=30` their sibling `_probe` has always carried. ffprobe
  blocks for ever on a truncated container, which is this script's diet, and
  with `MAX_WORKERS = 4` four such files exhaust the pool and the build stops
  with no output and no error. **A hang is the worst failure available: it
  looks like slow progress.** Every helper is now asserted to have a deadline,
  per-helper, so a new one cannot be added without one.

**The M-07 test caught my own fix.** My first replacement comment explained
the history and named `--force` while doing it — so the guard flagged it,
correctly. The history moved to git and this file; the comment now only says
what works. That is the right division: a comment's job is to instruct, not
to narrate.


**M-12 (2026-09-08) — confirmed, and it is subtler than "the flags are
dropped".** A failed probe does not produce a *wrong* rate; it produces
**no `-ar` at all**, because both flags are emitted conditionally and both
probes answer `None` on any ffprobe failure. `car_sample_rate`'s own
docstring says what silence costs: *"an unpinned encode takes the FILTER's
rate, not the source's. Measured 2026-08-31: a 44,100 Hz master came out as
96,000 Hz AAC."*

`car_sample_rate(None) → None` is correct on its own terms — "unreadable: do
not guess". **The defect was the caller reading "do not guess" as permission
to proceed.** It now refuses, and `convert_one` turns that into one ERROR
line for that file while the build carries on.

**A defect I introduced this morning, found while fixing this one.** M-08's
`timeout=` stopped the probes hanging — but none of them caught
`TimeoutExpired`, so a fired deadline became an uncaught exception landing on
`convert_one`'s broad `except Exception` three frames away, where it reads as
a mystery rather than as an unreadable file. Each probe now answers with its
own documented "unreadable" value, which the M-12 guard then refuses. **One
way for a file to be unmeasurable, one response to it.**

That is worth stating plainly: a fix that converts a silent hang into a
generic error is an improvement and still not finished.


### M-15 and M-16 — findings my own triage missed

Both were in the Register and absent from the triage above until 2026-09-08.
Recorded plainly: a triage that silently drops two of thirty is the same
failure as a check that scans nothing.

**M-16 — FIXED. Two rules that matched only their own fixtures.** Verified by
probe file, not by reading:

| form | before | after |
|---|---|---|
| `re.compile(r"^(The\|A\|An)\s+")` | missed | caught |
| `re.sub(r"^The\s+")` (capitalised) | missed | caught |
| `[([{` unescaped class | missed | caught |
| the two fixture spellings | caught | caught |

Both rules passed their own validation while missing the codebase. The
seventh instance today of *a check that finds nothing is not a check that
found nothing wrong.*

The broadened rules immediately found real code the old ones could not see: a
hand-written **nine-language** article regex in `musaeus_upgrade_check.py`.
It is **not** replaced by `artist_form.comparison_key`, which handles English
only — substituting would silently narrow the match. Suppressed with the
reason and left here as an open ruling: **should `artist_form` grow a
multi-language comparison key, or should this script keep its own?**

Two mistakes worth keeping. The first broadened bracket pattern produced a
**false positive** on `\[([^\]]+)\]` — an escaped literal plus a group, not
a multi-style class; fixed with a lookbehind requiring an unescaped opening
bracket. And the first suppression sat at the top of a six-line explanation:
**semgrep reads only the line immediately above a match**, so the marker was
never seen. The guard caught both.

**M-15 — premise disproved, decision left to Grey.** The ruff exclusion says
the vendored tree is *"kept byte-identical to upstream so it can be re-synced
without conflicts."* Measured: upstream's `build_aac_library.py` is **461
lines**, this copy is **980**, and seven of today's fixes are in it.
Byte-identity is not recoverable. Cost of the exclusion, measured the same
day: **16 ruff errors nobody has seen** — 6 non-pep585, 5 non-pep604, 3
unsorted-imports, 2 deprecated-import; all cosmetic, 14 auto-fixable.

The Register is right that holding both is the worst of each — no re-sync
**and** no lint. The false rationale is corrected in `pyproject.toml`.
**Deleting the exclusion is a one-line change that reformats 980 lines of
vendored code, so it is a policy call and is left for you.**

### Tier 4 — documentation

- **M-13 — FIXED 2026-09-08.** The reconstruction document ordered "treat a
  stage without a meaningful preview as a defect" while this file warned that
  wiring `dry_run()` into the CLI undoes P0-02. The document now carries the
  correction and names `plan_candidates` as the right fix. **The TODO was
  right; the document was wrong.**
- Stale test count: `README.md:47` and `TESTING_ON_YOUR_OWN_FILES.md:129` say
  2,123; the real count is 2,411. Cosmetic — fix when next in those files.

### Do not chase — the Register says so itself

- **`README.md:43`'s `--dry-run` claim is correct.** The review agent ranked
  this its top finding and then retracted it.
- **The original M-11** ("nine ERROR matches") is not reproducible. The
  rewritten version above is the one to work from.

### If you are picking this up cold

Do **M-02** first. It is the only open finding that is *already* wrong on
disk rather than waiting to go wrong, and the files it affects cannot be
repaired by re-running the build — the broken resume check is what hides
them. Everything else in Tier 1 prevents future damage; M-02 is present
damage.


## P1d — Kiro's full-codebase review (PR #16), worked overnight 2026-09-09

Thirty findings against `main`. Kiro caught its own stale base and re-verified
every one against this branch — **246 commits ahead**, 2,580 tests against
main's 582. Three of its P0s were already fixed here, one exactly as it
recommended. **Seven survived, and all seven are now fixed.**

### The finding underneath the findings

**CI never installed ffmpeg.** ~275 tests skipped, and the ones that skipped
were conversion, verification and quarantine — the only code in this project
that can destroy an irreplaceable file. `canonicalize.py` sat at **20%
coverage beside 2,500 passing tests**, and P0-A lived in the uncovered range.

That is why P0-A survived two and a half weeks of intensive repair work in
which twenty-six Register findings were fixed: **the one class of bug that
cannot be caught is the one whose tests never run.** ffmpeg and semgrep are
now both in CI, and the skip count is printed after every run so the drain is
visible if it returns.

### Fixed

| id | what it was |
|---|---|
| **P0-A** | `_verify_conversion` failed **open** — an unmeasurable duration skipped the comparison entirely and returned success, so a 2-second truncated ALAC passed and the FLAC original was unlinked. Now fails closed, with a stream-level duration fallback and the stream-count check the docstring already claimed. |
| **P0-C** | `finalize` had no `fsync`. A power cut between the rename and `source.unlink()` left an unwritten target and no original — and for a CONVERTED row, STAGING held the only copy. Now syncs the file **and its directory**. |
| **P0-D** | `IntegrityError` is not an `OSError`, so a UNIQUE collision escaped mid-loop with the file already moved and no manifest written. Guarded in the two stages that needed it, with a sweep test so a new stage cannot reintroduce it. |
| **P0-E** | `dup_status` was selected and never read. Losers are marked `archive` while the keeper stays `pending`, so the group is re-processed and an already-moved file could win keeper — leaving the library with neither copy. |
| **P0-G** | `check_file` read its keyword exemption from `path.stem`, so an un-organised arrival named `01 - track01.m4a` whose title is *Intro* lost the exemption and was physically quarantined. |
| **P1-H** | SQL injection through a hand-edited TSV. `artist = 'x' WHERE 1=1 --` would have rewritten every artist in the library from one approved row. Allowlisted from the live schema, so `ensure_columns()` additions still work. |
| **P2-C** | The "event log is the source of truth, DB always rebuildable" claim, in three places. False since `rebuild.py` was disabled 2026-08-21 — and it would have sent someone into a recovery believing a rebuild existed. |

### Also cleared — PR #14 was red on all three CI jobs

**mypy 19 → 0.** Nine were one un-propagated signature (`verify_effect`
returning the `NO_VERIFICATION` sentinel against a `list[str]` declaration).
**Two were real bugs, not annotation noise:** a reachable `None` slice in
`sentinel.py` when a `HasherError` carries an empty message, and
`DEFAULT_PIPELINE` typed as bare `list[type]`. **ruff check and format:**
green, 271 files. **semgrep:** wired and clean.

### Checked before shipping

Failing closed can mean refusing real work, so P0-A was measured against the
live library first: **40 random files, all 40 report a container duration,
none would be refused.** The fallback is a net for the WAV/AIFF edge case,
not a new obstacle.

### Still open from that review

- **N-3's other half**: ~275 ffmpeg skips still use **nine different wording**
  for one condition. A shared `requires_ffmpeg` marker would make the gap
  greppable and countable. Mechanical; good Kiro work.
- **36 pre-existing ruff findings** outside CI's scope, in files this session
  never touched.
- **14 ORPHEUS O-findings**, different repository. O-01/O-02 are the real
  ones — noise beds validated by `.exists()` alone.

## P2 — needs Grey's judgement, cannot be automated

3. ~~**QUARANTINE is 3.1 GB and nobody has ruled on it.**~~ **DONE — this
   entry was stale.** Re-measured 2026-09-08: **22 MB, 1 file.** Grey was
   right that it had been dealt with; this document never learned it. The
   original text follows.

   ~~QUARANTINE is 3.1 GB and nobody has ruled on it.~~
   `denied/` 109 files / 2.6 GB, `corrupted/` 38 files / 492 MB. 65 archive
   rows point into it (51 denied, 14 corrupted). Includes The Communards'
   "Don't Leave Me This Way" — a genuine 1986 record MusicBrainz scores 100,
   sitting in `denied/` since 2026-09-01.

4. ~~**MUSAEUS_HOLD is 866 MB / 45 files**~~ **DONE — the directory no
   longer exists anywhere under `~` or `<music drive>`.** Re-checked
   2026-09-08. Stale entry; original text follows.

   ~~MUSAEUS_HOLD is 866 MB / 45 files, outside the vault, awaiting
   `~/Desktop/MUSAEUS_HOLD_unmatched_2026-09-03.csv`. Aerosmith's
   "What It Takes" (199 MB) is the largest and is already on TuneMyMusic.csv.
   Decide keep-or-delete and the directory can go.

5. **51 DUPE_REVIEW rows**, all with a surviving copy, from three old runs.
   None was in the 170-group CSV — that generator's selection did not cover
   everything in DUPE_REVIEW.

6. **11 truncated fragments** in `~/Desktop/MUSAEUS_fragments_2026-09-06.csv`.

7. **artist-vs-folder pairs — STILL OPEN, and the count is unreliable.**
   Re-checked 2026-09-08. A quick live pass returned 116, but its path
   parsing lands on album folders in some layouts, so **treat neither 87 nor
   116 as authoritative — rebuild the CSV**. One clean sub-check does hold:
   **17 rows across 8 artists** (Benny Goodman, Cab Calloway, Coleman
   Hawkins, Glenn Miller, Billie Holiday, Bing Crosby, Louis Armstrong,
   Wynonie Harris) have a path containing `& His Orchestra` and an artist tag
   that does not — the tag was truncated at the `&`.

   **That is the same ampersand split as the CAR build's folder truncation**
   (`Echo & the Bunnymen` → a folder called `Echo`, P1b above). Two
   authorities losing the same `&`, which makes it a single root cause worth
   finding rather than two lists to hand-correct. Original entry follows.

   ~~87 artist-vs-folder pairs in
   `~/Desktop/MUSAEUS_artist_vs_folder_2026-09-07.csv`, 24 already marked.
   Only 9 are real drift; the rest are fuller credits, case, or the and/&
   rename.

8. **Three artists held — STILL OPEN, re-checked 2026-09-08.** Live counts:
   `Huey Lewis` 29 vs `Huey Lewis & The News` 4; `Tony Burrows` 5 vs
   `Tony Burrows (of First Class)` 1; `Anne Murray` 9. All three are still
   split. Original entry follows.

   ~~Three artists held from ArtistsToReview.csv — Huey Lewis & The News
   (genre "Pop  Rock" is not in the vocabulary), Maurice Williams & the
   Zodiacs (rename target looks reversed), Simon (-> "Garfunkle" is spelled
   "Garfunkel" in the library).

9. **`Dean` → `Jan & Dean` — STILL OPEN, re-checked 2026-09-08:** exactly
   2 rows under `Dean`, 43 under `Jan & Dean`. Unchanged. Original follows.

   ~~`Dean` -> `Jan & Dean` — 2 rows still under "Dean", 43 under the
   canonical name. MB-confirmed on artist AND title.

---

## ~~Deferred by Grey (2026-09-05) — pin all modules at startup~~ — DONE 2026-09-08

**Done with the pipeline idle, which was the condition Grey set.** Both P0 jobs
and all five §7 jobs were confirmed clear by PID first.

`cli.py` gained `_pin_modules()`, called from `main()` immediately after logging
is configured and **before any command dispatch** — so it covers `--skip` runs,
which is the whole reason it is not in `PreflightStage`. Failures are logged and
never abort: a pin that can refuse to start is worse than the staleness it
prevents.

**Measured 2026-09-08: 98 modules, 0.066 s, zero failures** (97 on 2026-09-05 —
the package grew by one). `musaeus.__main__` is skipped, verified still absent
from `sys.modules` afterwards; importing it runs the CLI and blocks.

Guarded by `tests/test_startup_pins_modules.py` — 6 tests, including that every
module is resident afterwards, that the count is checked against the real package
size rather than a constant that would rot, that a broken module is reported
rather than raised, and that the call sits before dispatch and *not* in preflight.

One trap worth recording: the first version referenced a module-level `logger`
that `cli.py` did not have. `python3 -m py_compile` passed it — a `NameError` is
a runtime error, not a syntax error — and it would have crashed every single
invocation. Measure the artifact, not the report: the thing that caught it was
running `musaeus -v status` and reading the output.

**Not done: the deferred imports themselves — 59, measured 2026-09-08** with the
entry's own grep. The pin makes them harmless for a running process, which is
what mattered; it does not tidy them.

Also verified on the unconfigured first-run path (`env -u MUSAEUS_VAULT_ROOT
HOME=/tmp/no-such-home`), since the pin now imports `config.py` before the
wizard can write `settings.env`: 98 modules, **zero warnings**. `_load_env()` is
a no-op when the file is absent and the `ValueError` lives in `from_env()`, not
at import — reasoned first, then measured, because the reasoning is worth
exactly nothing here on its own.

Original entry follows.

~~**Not urgent. Do it when the pipeline is idle.**~~

The 2026-09-05 handoff-doc loss had a root cause deeper than the missing
doc: `cli.py` imported `handoff.py` inside a function, so a 42-hour-old
process loaded *fresh* handoff code against a *stale* `musaeus.context`.
Python caches modules in `sys.modules`, so a deferred import gets new code
with old dependencies — a mixture, not a rollback. Eager-importing
`handoff` fixed that one call site. **60 deferred internal imports remain**
(`grep -rn '^\s\+from \.' musaeus/ --include=*.py`).

**The fix:** import every module at startup, so a mid-run `.py` edit is
inert for the running process — Python then never re-reads any of them.
Measured 2026-09-05: **97 modules, 0.15s, zero failures.**

```python
import importlib, pkgutil, musaeus
for mi in pkgutil.walk_packages(musaeus.__path__, "musaeus."):
    if mi.name.rsplit(".", 1)[-1] == "__main__":
        continue          # importing __main__ RUNS the CLI — it opens the
                          # interactive console and blocks. Verified, not guessed.
    try:
        importlib.import_module(mi.name)
    except Exception as exc:          # report and continue, never abort:
        ...                           # __main__ proves this package can carry
                                      # module-level side effects, and the next
                                      # such module must not take down every run.
```

**Where it goes: `cli.py`'s startup path, NOT `PreflightStage`.** Preflight
is skippable — the 2026-09-05 dedupe ran as `musaeus run --skip ...` — and a
partial run is exactly when someone is most likely to be mid-edit. A pinning
step inside a skippable stage is missing precisely when it is needed.

This makes the *hook and the preflight check below* belt-and-braces rather
than the only defence: the hook warns a human, the pin makes the mistake
harmless.

---

## Done 2026-09-05 — edit-guard hook

`~/.claude/hooks/musaeus_pipeline_guard.sh`, wired as a Claude Code
`PreToolUse` hook on `Edit|Write|Bash`. Warns (never blocks) when a MUSAEUS
`.py` is **modified** while a pipeline actually runs.

Three false-positive sources it avoids, each found by testing rather than
review — a hook that cries wolf gets ignored, which is the failure it exists
to prevent:

1. `pgrep -f` matches its **own** command line. An un-bracketed pattern
   reported "dedupe: RUNNING" ten minutes after it finished. Uses `[m]usaeus`.
2. A shell that merely *mentions* "musaeus run" (a grep, an editor) matches
   the pattern but is not a pipeline. Confirms `/proc/PID/exe` is python.
3. **Reading** a MUSAEUS `.py` (`cat`, `grep`, `pytest`, `sed -n`) is
   harmless. Only mutating commands count — `sed -i`, a redirect/`tee`/`cp`/
   `mv` landing on a `.py`. Known gap: a python heredoc that opens a file for
   writing is not detected; shell strings cannot be parsed reliably.

`PreflightStage._check_edit_guard_hook()` verifies the hook is registered and
executable, so "it silently never loaded" is visible. Report-only, never a
FAIL, silent when Claude Code is not installed, and reads only hook *command*
strings — `settings.json` also holds env blocks and API headers. 8 tests in
`tests/test_preflight.py`.

---

## ~~Small, deferred (2026-09-05) — needs_setup() ignores the environment~~ — DONE 2026-09-08

`needs_setup()` now returns False when `MUSAEUS_VAULT_ROOT` holds a non-empty
value, exactly as the entry below specifies. The image and a bare `pip install`
no longer diverge.

The empty-string case is treated as *unconfigured*, deliberately: the check is
truthiness on the **value**, not presence of the key. `MUSAEUS_VAULT_ROOT=` is
not an answer — the same distinction that made `MUSAEUS_FORCE_REENCODE=0` mean
*on* (M-06, fixed the same day).

Guarded by `tests/test_needs_setup_reads_the_environment.py` — 5 tests, driving
the real function with a real environment rather than asserting on its source,
since the defect was found by running the container and not by reading the code.
The fixture redirects `_SETTINGS_FILE` to a path that does not exist; without
that, the developer's own `settings.env` answers every case and all five tests
pass over nothing.

Original entry follows.

`needs_setup()` (`musaeus/setup/wizard.py`) tests only for
`~/.config/musaeus/settings.env`. It never consults `os.environ`, so
exporting `MUSAEUS_VAULT_ROOT` is not enough — every command drops into the
interactive wizard, which aborts when nothing can answer it. That blocks any
non-interactive use: containers, cron, systemd.

The Docker image works around it by seeding the file, so **the image and a
bare `pip install` now diverge**. Worth closing so that is not rediscovered
later:

```python
def needs_setup() -> bool:
    if os.environ.get("MUSAEUS_VAULT_ROOT"):
        return False          # the environment already answers the question
    if not _SETTINGS_FILE.exists():
        return True
    return not _load_env(_SETTINGS_FILE).get("MUSAEUS_VAULT_ROOT")
```

Found 2026-09-05 by running the container, not by reading the code.

---

## P3 — older execution notes (kept for the reasoning, superseded by P1/P2 above)

Ordered by "would this be painful to discover alone in October?"

1. **Re-dedupe.** dupe-resolver crashed after 5,884 moves; the remainder was
   never processed and is still CATALOGUED. The crash itself is fixed
   (`7653d6d`) but that fix is inert for the run in flight. Run it with
   `--skip` naming every OTHER stage, so only dupe-resolver runs. Derive the
   list rather than copying one -- it is right whatever the pipeline becomes:

   ```bash
   python3 -c "from musaeus.stages import DEFAULT_PIPELINE as P; \
     print(','.join(getattr(c,'NAME',c.__name__) for c in P if getattr(c,'NAME','')!='dupe-resolver'))"
   ```

   `--skip sentinel,scholar` is not enough: canonicalize, finalize, organize,
   audit and the enrichment chain are also unmarked and would re-run. The two
   skipped-for-non-reasons are Scholar's 3,133 (archive copies deliberately
   pulled) and Sentinel's 33 (GHOSTs of deleted files). Note a --skip run
   changes the stage list, so it clears the full-pipeline resume state on
   success — back that file up and restore it after.

2. ~~**Rule the no-genre rows and the advisory deny entries.**~~ **DONE
   2026-09-06.** Genre coverage is 100.0%; the deny list was cleared to
   Grey's ruling and then re-seeded with the 19 hashes he wanted blocked.
   The 18 artists behind the last blank genres were added to MasterLaw, so
   the same rows cannot come back blank.

3. **Read `~/Desktop/MUSAEUS_HOLD_unmatched_2026-09-03.csv`** — the files held
   outside the vault, most of them clean and genuinely absent from the library.
   `hold_count` in MUSAEUS_OPEN_ITEMS.md says how many remain. Decide
   keep-or-delete, then the HOLD directory can go.

4. **Port ORPHEUS's `build_aac_port_iphone.py`.** Still the only edition with no
   builder. Lowest of the four because it adds capability rather than protecting
   what exists, and protection outranks capability whenever time is short.
   *(Written under the Sept 8 deadline; the reasoning survives it. Note this
   item is now partly overtaken — the iPhone edition HAS a builder as of
   2026-09-09: `build_car_library.py --edition iphone`, reachable from the
   console. What is still unported is ORPHEUS's genre-ranked selection.)*

## ~~Known gaps in CorruptStage~~ — CLOSED 2026-09-07

**Done.** doctor's relative rule is now in CorruptStage, so it stops
fragments at ingest rather than only reporting them afterwards.
Measured on the live library: **6 of 11 caught before, 11 of 11 after.**
The two gaps below are what it fixed, kept for the reasoning.


`doctor` now REPORTS truncated fragments by comparison (commit `9e04c71`),
but `CorruptStage` is what would STOP them at ingest, and it still uses the
absolute rule. Measured against the 22 fragments doctor found: **13 caught,
9 escaped.**

1. **`MIN_DURATION_SEC = 45` is absolute.** A 48-second file sitting beside a
   4:27 copy of the same song is obviously a clip, and an absolute floor
   cannot see it. Raising the floor is not the fix -- 120s would flag 397
   complete recordings ("Hit the Road Jack" 2:00, "All Shook Up" 1:58).
   Escaped this way: Def Leppard 48s, Player 56s, Olivia Newton-John 57s,
   Mr. Mister 59s, Eagles 47s.

2. **The keyword exemption fires blind.** `intro|outro|skit|reprise|
   interlude|snippet|clip|bonus|fragment|excerpt|medley|bridge` exempt a file
   regardless of context. For the Eagles' "Doolin-Dalton (Reprise II)" that is
   probably right; for Elvis "Can't Help Falling in Love (Epic intro)" at 21s
   beside a 2:57 copy it is plainly wrong.

**The fix is to port doctor's relative rule into CorruptStage**: near-zero
(under 3s) OR under 60s when another copy of the same recording runs past
120s. It ignores absolute length and keywords entirely, which is exactly why
it survives both cases above. ~1 hour with tests.

## P4 — with Kiro

**The ORPHEUS harvest.** ~260 scripts, read-only, exploratory. Point it at
`<music drive>/Projects/ORPHEUS` — **never at `MUSAEUS_VAULT`.**

~~**Do not spend the last Claude days on ORPHEUS archaeology.**~~ The
deadline that motivated this is gone (subscription renewed), but the
priority judgement stands: archaeology is worth less than the library.

**Kiro's mode is read-only and consult** (set 2026-09-09). Hand Kiro work
that is already written out; Kiro does not originate changes to the vault.

## Done 2026-09-09

Nine commits, all pushed, HEAD `ccb40bd` on
`fix/dedupe-policy-and-permissions-sweep`. The last substantive work in the
repository before this document was updated.

**Defects that were hiding real work**
- `4453627` — **2,862 pending duplicate groups were reported as nothing at
  all.** `scripts/musaeus_report.py` selected `type` from a table whose
  column is `duplicate_type`; one shared bare `except Exception` swallowed
  the error and the report printed a confident zero. Fixed, and the bare
  except replaced with per-query `except sqlite3.Error` recording `None` —
  the report now says "I could not measure this" instead of "there is
  nothing here". A test pins the distinction.
- **1,122 phantom and 361 straggler duplicate rows cleared** — rows pointing
  at files that no longer existed, which had been inflating every dupe count.
- The `duplicates` table name collision fixed; migration 0003 renames the old
  table to `duplicates_legacy` and copies every row, so nothing is lost.

**Authority work**
- `ccb40bd` — **`musaeus/filing.py`: an artist's folder and an artist's tag
  are two different questions.** `artist_canon.tsv` maps a raw tag to the
  canonical TAG; the new `artist_filing.tsv` maps a canonical tag to the
  FOLDER name. Opposite directions, deliberately separate files. `check()`
  reports self-mappings, chains, and collisions with artist_canon.
- `ecfcb96` — 52 artist folders merged onto the artist tag. Manifest and undo
  file written *before* the first move.
- MasterLaw merge-forward applied; the `Pop, Rock => Pop` retirement gap in
  `Genre_Canonical_Map.txt` closed. MasterLaw now 3,501 artists.

**Behaviour changes**
- `f34abf8` — the dated batch folder is now **opt-in**, behind
  `MUSAEUS_BATCH_FOLDERS`. Files land flat by default.
- `381def1` — `musaeus convergence`: tells a pass that is settling from one
  going in circles. The oscillation detector walks the whole value chain, so
  A→B→A closes.
- `dd47e29` — the iPhone edition can be built from the console menu.
- `c8bf945` — `run_state.py` soft-deleted to NUC8TB. 480 lines the program
  never loaded. **The first measurement said 1,848 lines and was wrong** — a
  grep excluding `musaeus/state/` also excluded the `migrations/`
  subpackage that imports it. Re-measured by execution.

**Standing corrections from that day** — worth keeping, because each was a
confident wrong number caught by someone else or by a test:
- "595 files missing" was a filename match; on audio_hash + song_key the real
  answer was 0 missing.
- "3,936 orphaned rows" was a snapshot of a moving target — Grey was moving
  files at the time.
- 62 MasterLaw orphans called "mechanical, no conflicts": **Kiro caught it** —
  9 were artists deliberately removed. `ArtistsToReview.csv` holds 26 REMOVE
  decisions and had never been consulted. This is the authorities-drift
  failure mode: several canon files that can silently disagree.
- A quarantine regex on `/sleep/` caught "Sleeping At Last", a real
  singer-songwriter.

## Done 2026-09-06

A long day with Grey present throughout. Three commits, all pushed:
`399d56b` (doctor), `f7a6839` (Rock N'Roll), `98c4e87` (tagger),
`2c735e5` (tributes, local at time of writing).

**Space and data**
- **18.88 GB freed** — 484 untracked files in the dupe holding area, 481
  verified as surviving elsewhere, 3 tribute acts.
- 6 catalogued rows repaired whose files the dupe-apply had deleted: the
  review CSV listed one path in two groups, so 23 paths carried both DELETE
  and KEEP and the apply honoured both, reporting 0 errors.
- Deleted on Grey's rulings: George Michael (18), Drake + SZA (24, with an
  explicit guard so Nick Drake was untouched), 7 tribute knock-offs,
  7 stranded karaoke files, one James Purify mislabel, two unidentifiable
  rows. Originals of the tributes added to `TuneMyMusic.csv`.

**Authorities brought back into line**
- `&`/`and` convention applied library-wide (167 artists, 369 titles).
- 38 MasterLaw keys swept to match, which would otherwise have gone dormant.
- `Rock & Roll` → `Rock N'Roll` across five places, one of them a tuple in
  `editions.py` that no check reads.
- `Classic Rock` admitted; `Baroque`, `Karaoke`, `Pop, Rock` retired.
- Deny list emptied on Grey's ruling, then 19 hashes re-added as BINDING.
- **doctor: genre coverage 100.0%, artists with >1 genre 0, authorities agree.**

**Three bugs that no count would have shown**
1. `doctor` reported `library files with no row: 0` beside 19 GB it could not
   see — it scans ALAC-Library and the review folders live under
   ALAC_Archive. New reciprocal check; it found 7 stranded files at once.
2. `tagger` rewrote 3,161 files on **every run, forever**: two rules owned
   `artist` and disagreed, so a correct file was clobbered with the sort form
   and the next run put it back. Four runs reported 3997/3161/3161/3161.
   Now `changed=1`. Found only by running the stage twice.
3. `tagger`'s `verify_effect` compared the natural-form tag against the row's
   sort form, so it had been red for every article artist — a check nobody
   would read.

**The pattern.** Every one of these was two places holding the same fact and
disagreeing. That is the thing to keep looking for.

## Deliberately not doing

- **A cover-detection rule.** Agreed 2026-09-03: in if it's the artist's own
  work, OR if it charted for whoever released it. That needs songwriter-vs-
  performer data plus chart history, and jazz/blues standards are exempt by
  design. Springsteen's own *Blinded by the Light* never charted; Manfred
  Mann's went to #1. A rule would destroy the first. This stays a per-record
  judgement.
- ~~**Extending tribute-quarantine to tribute-concert albums.**~~
  **REVERSED 2026-09-06 on Grey's instruction** ("Musaeus knows to reject
  karaoke, please add tributes to that rule"), commit `2c735e5`. The old
  reasoning — that matching the artist name was enough — was wrong: three
  knock-offs were CATALOGUED whose artist names are innocent ("Classic Blues
  Tones", "Scott D. Davis", "Led Zepagain") and only the TITLE said tribute.
  Grey found them by eye. `\btribute\b` is now a title pattern too, with
  Bruce Springsteen and the LA Three Tenors added to PROTECTED_ARTISTS
  because both genuinely performed AT a tribute.

  Still deliberately not done: a bare `cover` pattern. See the cover rule
  above — it would have quarantined Springsteen and Morse/Portnoy/George.
- **Automating the remaining no-genre rows.** Two rounds of mechanical recovery
  returned one row each.
- **Re-enabling the overnight cron.**
- **Reviving ORPHEUS as a running pipeline.**

## Standing hazards

- **Two claims that are each true can be false together.** Found 2026-09-14 in
  `DOCUMENTATION/`. The recovery kit's document map lists `_duplicates/`
  (6,966 files) and `reviews/` (1,681 files) as holding nothing unique. Both
  statements are correct. **Acting on both destroys 8,405 files**, because the
  two directories are largely copies *of each other* rather than of the main
  documentation.

  | action | removed | outcome |
  |---|---|---|
  | delete `_duplicates` alone | 6,966 | safe |
  | delete `reviews` alone | 1,681 | safe |
  | delete both | 8,647 | **8,405 unique files lost** |

  My first two checks each returned "safe" and **both were circular** — each
  left the other directory in the comparison set, so every file matched its own
  copy next door. Only the third test, run against what would actually
  *remain*, was honest. **When testing whether something is safe to delete,
  compare against the survivors, never against the current tree.** Keep
  `MANIFEST.json` and `undo.sh` regardless; they hold 8,924 move records and
  are the only way to reverse the 2026-08-26 reorganisation.

- **A guard can point at a path that no longer exists.** The one live cron job
  wrote root-partition warnings to `FORGE2TB/ACTIVE_PROJECTS/...`, a tree
  removed in the 2026-08-07 reorg, so the disk-full warning could not fire at
  all. Repaired 2026-09-14 and proved by writing to it. Same family as the
  `doctor` check that scanned the wrong tree: a guard nobody has watched fire
  is a guard nobody knows is dead.

- **A long-running process runs the code it imported at startup.** Six fixes
  committed 2026-09-03 are inert for the run in flight.
- **Measure the artifact, not the report** — and "decodes clean" is not
  measuring it. A re-encode OF truncated audio decodes perfectly. Compare
  duration; where it matters, compare the PCM hash.
- **Silence is not evidence, and neither is noise.** A seal that cries wolf is
  discarded as fast as one that lies. Verify what the row CLAIMED.
- **Check the model before trusting a session with vault mutations.**
  `echo "${ANTHROPIC_BASE_URL:-unset}"` — unset means direct to Opus 5.

---

## A note on this document

It deliberately does not restate live counts. Four such claims across this
file and MUSAEUS_OPEN_ITEMS.md went stale within 24 hours of being written on
2026-09-04 -- a file count, a command, a staleness date, and three CSV rows --
and none of them announced that they had. Reasoning ages well; state does not.

So: history and rationale in prose, anything countable behind a command. The
helpers live at the end of MUSAEUS_OPEN_ITEMS.md, and `musaeus doctor` is
better than any of them.
