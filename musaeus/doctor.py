#!/usr/bin/env python3
"""
MUSAEUS — Doctor: one answer to "is the library healthy?"

Read-only. Opens the database with mode=ro and never writes, so it is safe
to run at any time, including while something else holds the write lock.

Why this exists: over 2026-08-21/22, answering that question took six
separate ad-hoc SQL queries every time something moved -- and things moved
a lot, from a dupe cascade, an overnight cron, dupeGuru, and PerfectTunes.
Each time the queries were retyped slightly differently, and twice I drew
a wrong conclusion from one of them (blaming a tool for files the owner had
moved; reporting 181 losses that were sitting in a backup under numeric
filename prefixes). A question asked that often deserves one implementation
with the traps already accounted for.

Two traps are baked in here rather than left to be rediscovered:

  Hash is the wrong test for NEAR duplicates. Different encodings of the
  same recording have different PCM hashes by definition, so a hash-based
  "is this audio held elsewhere" check reports every near-dupe as unique.
  Checking that almost deleted 1,002 songs. This compares artist+title
  with edition suffixes stripped as well as by hash.

  Missing on disk is not the same as lost. A file can be absent from its
  recorded path and still be present under another row, in quarantine, or
  in the archive tier. Those are three different situations and only one
  of them is bad.

Distinct from HealthStage (metadata quality: blank fields, odd values) and
`status` (counts and breakdowns). This is integrity: does the database
still describe what is actually on the disk?
"""

from __future__ import annotations

import itertools
import re
import shutil
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .brackets import base_title
from .config import MusicConfig
from .install_hint import install_hint
from .windows_paths import LONG_PATHS_OFF, long_paths_on

_NOISE_RE = re.compile(r"[^a-z0-9]")


_AUDIO_SUFFIXES = frozenset({".m4a", ".flac", ".mp3", ".wav", ".aac", ".ogg"})


def _resolved(path: Path) -> Path:
    """The path with its parent directories resolved, keeping the entry name.

    A symlinked REVIEW gives one physical file two spellings, so the chain
    above the file must be resolved. The LAST component is deliberately not
    followed: an untracked symlink in the hold is its own directory entry
    with no row, and collapsing it into its tracked target would hide it
    from the stranded-file check (CodeRabbit, #368).
    """
    try:
        return path.parent.resolve() / path.name
    except (OSError, RuntimeError):
        # A symlink loop above the file, or a path the OS refuses to resolve:
        # keep the spelling rather than abort a report over one entry.
        return path


def song_key(artist: str | None, title: str | None) -> tuple[str, str]:
    """Identity of a RECORDING, ignoring edition and punctuation.

    "Al Green - Call Me (Come Back Home)" and "Al Green - Call Me" are the
    same song; treating them as different is what produced a phantom
    "500 songs lost" report.

    "&" reads as the word "and" (Grey, 2026-10-12): "Jack & Diane" and
    "Jack And Diane" are one song, not a sole copy each.
    """
    return song_keys(artist, title)[0]


def song_keys(artist: str | None, title: str | None) -> list[tuple[str, str]]:
    """song_key first, then the key with "&" simply dropped -- the rule before
    "&" read as "and", which a tag that lost its "&" ("Hall Oates") matches.

    Asking whether a copy is HELD takes either key. The word "and" itself is
    never dropped: "And I Love Her" is not "I Love Her" (Codex review of
    #209), and a quarantined sole copy must not look held."""
    t = base_title(title or "")
    a = (artist or "").lower()
    t = t.lower()
    folded = (_amp_as_and(a), _amp_as_and(t))
    # Each spelling chosen on its own for artist and title: "Hall & Oates -
    # Rock & Roll" is held by "Hall and Oates - Rock Roll" (Codex review of #209).
    keys = [folded]
    for k in itertools.product(
        dict.fromkeys((folded[0], _NOISE_RE.sub("", a))),
        dict.fromkeys((folded[1], _NOISE_RE.sub("", t))),
    ):
        if k not in keys:
            keys.append(k)
    return keys


def _amp_as_and(text: str) -> str:
    # "&" alone is no name: as "and" it would be the song "And" (Codex
    # review of #209), and a quarantined sole copy would look held.
    if not _NOISE_RE.sub("", text):
        return ""
    return _NOISE_RE.sub("", text.replace("&", "and"))


@dataclass
class Finding:
    level: str  # "ok" | "warn" | "fail"
    check: str
    detail: str
    count: int = 0
    #: "library" -- something about the catalogue or the files it points at.
    #: "host" -- something about this machine. A host finding is real and is
    #: still printed, but it must not decide the LIBRARY verdict: a missing
    #: ifuse says nothing about whether the library is intact.
    scope: str = "library"


@dataclass
class Report:
    findings: list[Finding] = field(default_factory=list)

    def add(
        self, level: str, check: str, detail: str, count: int = 0, scope: str = "library"
    ) -> None:
        self.findings.append(Finding(level, check, detail, count, scope))

    @property
    def failed(self) -> bool:
        return any(f.level == "fail" for f in self.findings)

    @staticmethod
    def _verdict(findings: list[Finding]) -> str:
        if any(f.level == "fail" for f in findings):
            return "FAIL"
        return "WARN" if any(f.level == "warn" for f in findings) else "OK"

    def render(self) -> str:
        icon = {"ok": "✓", "warn": "!", "fail": "✗"}
        lines = [f"  {icon[f.level]}  {f.check:<34} {f.detail}" for f in self.findings]
        lines.append("")
        # The library verdict answers one question: is the catalogue, and are
        # the files it points at, intact? Host findings are printed above and
        # get their own line. Folding them in meant a machine without ifuse
        # reported "library integrity: WARN", which is a sentence about the
        # library that was not true.
        lib = [f for f in self.findings if f.scope != "host"]
        host = [f for f in self.findings if f.scope == "host"]
        lines.append(f"  library integrity: {self._verdict(lib)}")
        if host:
            lines.append(f"  this machine:      {self._verdict(host)}")
        return "\n".join(lines)


def diagnose(cfg: MusicConfig) -> Report:
    """Run every integrity check. Read-only.

    One unreadable input must not erase the whole report (audit M5). The
    catalogue checks run in one guarded block, and each check after them is
    guarded on its own, so a bad catalogue, ledger or canon file becomes a
    WARN naming the input and the other checks still print.
    """
    rep = Report()
    try:
        _catalogue_checks(cfg, rep)
    except (sqlite3.Error, OSError) as exc:
        rep.add(
            "warn",
            "catalogue",
            f"could not read {cfg.db_path}: {exc} -- checks that need the catalogue were skipped",
        )
    for check, fn in (
        ("authorities agree", lambda: _authority_disagreements(cfg, rep)),
        ("editions from masters", lambda: _editions_come_from_masters(cfg, rep)),
        ("edition copies keep tags", lambda: _edition_copies_lost_master_tags(cfg, rep)),
        ("names safe on FAT", lambda: _names_safe_on_fat(cfg, rep)),
        ("changed outside MUSAEUS", lambda: _changed_outside_musaeus(cfg, rep)),
        ("one act, two spellings", lambda: _one_act_two_spellings(cfg, rep)),
        ("sort titles that disagree", lambda: _sort_titles_that_disagree(cfg, rep)),
        ("one picture many artists", lambda: _one_picture_many_artists(cfg, rep)),
        ("artist tag form", lambda: _artist_tag_is_natural_form(cfg, rep)),
        ("archive lock", lambda: _archive_lock_state(cfg, rep)),
        ("car edition coverage", lambda: _catalogued_tracks_reach_the_car(cfg, rep)),
        ("external tools", lambda: _external_tools_present(cfg, rep)),
        ("long paths", lambda: _windows_long_paths(rep)),
    ):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 -- doctor reports, never tracebacks
            rep.add("warn", check, f"check could not run: {type(exc).__name__}: {exc}")
    return rep


def _catalogue_checks(cfg: MusicConfig, rep: Report) -> None:
    conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    # Doctor reads without upgrading, and an old catalogue lacks the column
    # that says a row's hash is the audio the file ARRIVED with (M2).
    arrival_mark = (
        ", audio_hash_is_arrival"
        if "audio_hash_is_arrival" in {c[1] for c in conn.execute("PRAGMA table_info(archive)")}
        else ", 0 AS audio_hash_is_arrival"
    )
    rows = conn.execute(
        "SELECT file_path, artist, title, status, audio_hash, finalized_at, duration"
        + arrival_mark
        + " FROM archive"
    ).fetchall()
    lib = [r for r in rows if r["status"] == "CATALOGUED"]
    on_disk = {r["file_path"] for r in rows if Path(r["file_path"]).exists()}

    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    rep.add(
        "ok",
        "rows by status",
        ", ".join(f"{k}={v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1])),
    )

    # 1. Rows whose file is gone -- split by whether the RECORDING survives.
    missing = [r for r in lib if r["file_path"] not in on_disk]
    if missing:
        held = {
            k for r in rows if r["file_path"] in on_disk for k in song_keys(r["artist"], r["title"])
        }
        lost = [r for r in missing if held.isdisjoint(song_keys(r["artist"], r["title"]))]
        rep.add(
            "fail" if lost else "warn",
            "rows with a missing file",
            f"{len(missing)} rows; {len(missing) - len(lost)} whose recording survives elsewhere, "
            f"{len(lost)} genuinely gone",
            len(missing),
        )
    else:
        rep.add("ok", "rows with a missing file", "none")

    # 1b. Held rows whose file is gone. Hold-expiry walks files, not rows, so
    # nothing else closes or reports these (1,955 on 2026-11-11).
    # Here, not at the top: stages/corrupt.py imports this module.
    from .stages.hold_expiry import _HELD_STATUSES

    held_gone = sum(r["status"] in _HELD_STATUSES and r["file_path"] not in on_disk for r in rows)
    if held_gone:
        rep.add(
            "warn",
            "held rows with a missing file",
            f"{held_gone} rows set aside in QUARANTINE whose file is no longer there",
            held_gone,
        )

    # 2. Files on disk that nothing in the database knows about.
    known = {r["file_path"] for r in rows}
    # Both tiers. Since 2026-09-25 finalize files MASTERS into alac_archive and
    # the row points there; scanning only alac_library meant a master left
    # with no row (a failed revert, a row-only change) was never reported.
    # ALAC_Library also holds the Lossless edition: copies with no row by
    # design, known to the edition ledger instead (2026-09-27).
    from .edition_ledger import ledger_path, recorded_copies

    try:
        edition = recorded_copies(cfg, "lossless") or {}
    except (sqlite3.Error, OSError) as exc:
        edition = {}
        where = getattr(cfg, "db_history_dir", None)
        name = str(ledger_path(cfg)) if where is not None else "the edition ledger"
        rep.add(
            "warn",
            "edition ledger",
            f"could not read {name}: {exc} -- edition-copy checks skipped",
        )
    orphans = [
        p
        for tier in (cfg.alac_library, getattr(cfg, "alac_archive", None))
        if tier is not None and Path(tier).exists()
        for p in Path(tier).rglob("*.m4a")
        if "_history" not in p.parts and str(p) not in known and str(p) not in edition
    ]
    rep.add(
        "warn" if orphans else "ok",
        "library files with no row",
        f"{len(orphans)}" + (f"  e.g. {orphans[0].name}" if orphans else ""),
        len(orphans),
    )

    # 2a. Edition copies whose master has left the library -- deleted, or
    #     set aside. The next edition build removes them; until then the
    #     edition holds a song the masters do not.
    #     Every edition's copies, not only the Lossless (cloud review of #53).

    #     Gone by the build's own rule (second review of #53): set aside, or
    #     its master missing from disk. A master on disk but not in the
    #     catalogue (after a wipe) keeps its copy, so it is no warning.
    every_copy = _every_edition_copy(cfg)
    if every_copy:
        from .db import SET_ASIDE_STATUSES

        live = {r["audio_hash"] for r in rows if r["status"] == "CATALOGUED" and r["audio_hash"]}
        aside = {r["audio_hash"] for r in rows if r["status"] in SET_ASIDE_STATUSES}
        gone = [
            c.output_path
            for c in every_copy
            if c.master_hash not in live
            and (c.master_hash in aside or not Path(c.master_path).exists())
            and Path(c.output_path).exists()
        ]
        rep.add(
            "warn" if gone else "ok",
            "edition copies whose master is gone",
            f"{len(gone)}"
            + (
                f"  e.g. {Path(gone[0]).name} -- the next edition build removes them"
                if gone
                else ""
            ),
            len(gone),
        )

    # 2b. The reciprocal of check 2, for the subtrees check 2 deliberately
    #     skips.
    #
    #     Check 2 scans alac_library and excludes the review folders, so it
    #     answers "is anything in the EDITION unaccounted for". Both review
    #     folders live under alac_archive, which that scan never visits at
    #     all -- so on 2026-09-06 it reported 0 while 484 untracked files,
    #     19 GB of them, sat in DUPES_MOVED_FOR_REVIEW under filenames like
    #     "Unknown Artist - Unknown Title (312).m4a". A row is what makes a
    #     file findable; without one nothing here, in the console, or in any
    #     stage would ever have named them again. The check above was true
    #     and useless at the same time, which is worse than a check that
    #     fails, because a ✓ is read as "nothing is unaccounted for".
    #
    #     These folders are meant to hold files that still HAVE a row and are
    #     awaiting Grey's ruling. A file here with no row is not awaiting
    #     anything -- it is lost -- so it is reported separately rather than
    #     folded into check 2, whose exclusions stay exactly as they were.
    #     getattr, not attribute access: diagnose() is called in tests with a
    #     stand-in config that carries only the keys a given test needs, the
    #     same reason _authority_disagreements reaches for meta_dir that way.
    # The shared system trash is NOT a review queue: every application's
    # deletions live there, so scanning it reports other people's files as
    # stranded MUSAEUS recordings. Only the legacy MUSAEUS trees are scanned.
    review_dirs = list(
        dict.fromkeys(
            d
            for d in (
                getattr(cfg, "legacy_dupes_review_dir", None),
                getattr(cfg, "tribute_review_dir", None),
            )
            if d is not None and d.exists()
        )
    )
    # A symlinked REVIEW gives one physical file two spellings:
    # MUSAEUS_QUARANTINE resolves its hold, the legacy accessor keeps the
    # link. Compare resolved identities, and count each physical file once,
    # or a tracked file is reported as stranded under the other spelling
    # (CodeRabbit, #368).
    known_ids = {_resolved(Path(k)) for k in known}
    stranded_by_id: dict[Path, Path] = {}
    for d in review_dirs:
        for p in d.rglob("*"):
            if not (p.is_file() and p.suffix.lower() in _AUDIO_SUFFIXES):
                continue
            ident = _resolved(p)
            if ident not in known_ids and ident not in stranded_by_id:
                stranded_by_id[ident] = p
    stranded = [stranded_by_id[ident] for ident in sorted(stranded_by_id)]
    if stranded:
        size_gb = sum(p.stat().st_size for p in stranded) / 1024**3
        rep.add(
            "warn",
            "review folders with no row",
            f"{len(stranded)} file(s), {size_gb:.1f} GB, e.g. {stranded[0].name}",
            len(stranded),
        )
    elif review_dirs:
        rep.add("ok", "review folders with no row", "none")

    # 2c. Truncated fragments: a preview clip masquerading as the track.
    #
    #     ORPHEUS flagged "potentially corrupt" as bitrate < 64kbps or
    #     duration < 1 second (SCRIPTS/generate_tunemymusic_csv.py). That
    #     floor is nearly right for a zero-length file and useless for
    #     everything else: it caught Robert Palmer at 0s and missed Ariana
    #     Grande and The Commodores at exactly 1s, because the test is
    #     `< 1.0`.
    #
    #     Raising the floor is NOT the answer, and this is the measurement
    #     that settles it (2026-09-06, live library): a 2-minute floor would
    #     flag 397 tracks, 2.4% of everything, and they are overwhelmingly
    #     COMPLETE recordings -- "Hit the Road Jack" (2:00), "All Shook Up"
    #     (1:58), "It's Not Unusual" (2:00), "I Wanna Be Your Man" (1:59).
    #     Early rock and 60s pop are supposed to be short. ~390 false alarms
    #     to find a handful of real fragments is the crying-wolf failure
    #     this module exists to avoid.
    #
    #     What separates a fragment from a short song is not absolute length
    #     but length RELATIVE TO THE SAME RECORDING. A 21-second "Cruel
    #     Summer" is obviously wrong because a 179-second one is sitting
    #     next to it; a 33-second "Bookends Theme" is obviously fine because
    #     the longest copy is 83 seconds. So: short in absolute terms AND
    #     dwarfed by a sibling.
    #
    #     Grouping is song_key, which strips edition words -- so a genuine
    #     short reprise filed under the same title as the full track (the
    #     Eagles' "Doolin-Dalton (Reprise II)") can land here. That is why
    #     this warns rather than fails: it is a list to read, not a verdict.
    _NEAR_ZERO_S = 3.0  # a file this short is not a recording at all
    _FRAGMENT_MAX_S = 60.0  # only ever suspect a short file
    _SIBLING_MIN_S = 120.0  # ...against a sibling long enough to mean it
    #     There was a fourth constant here, a 0.5 ratio requiring the file to
    #     be under half its sibling. Mutation testing killed it: with a 60s
    #     ceiling and a 120s floor, anything reaching that test is under half
    #     BY CONSTRUCTION, so the condition could never fail and no test
    #     could detect its removal. A condition that cannot fail reads as a
    #     safeguard and is not one. The invariant it was trying to express
    #     now lives in the assert below, where changing either number breaks
    #     loudly instead of quietly re-enabling a rule nobody re-checked.
    assert _FRAGMENT_MAX_S * 2 <= _SIBLING_MIN_S, (
        "a flagged file must be at most half its sibling; adjust both bounds "
        "together or restore an explicit ratio test"
    )

    by_song: dict[tuple[str, str], list] = {}
    for r in lib:
        if r["duration"]:
            by_song.setdefault(song_key(r["artist"], r["title"]), []).append(r)

    fragments: list[tuple] = []
    for r in lib:
        d = r["duration"] or 0
        if not d or r["file_path"] not in on_disk:
            continue
        if d < _NEAR_ZERO_S:
            fragments.append((r, d, None))
            continue
        if d >= _FRAGMENT_MAX_S:
            continue
        siblings = by_song.get(song_key(r["artist"], r["title"]), [])
        longest = max((x["duration"] or 0) for x in siblings) if siblings else 0
        if longest >= _SIBLING_MIN_S:
            fragments.append((r, d, longest))
    if fragments:
        r0, d0, l0 = fragments[0]
        eg = f"{Path(r0['file_path']).name[:36]} ({d0:.0f}s"
        eg += f" vs {l0:.0f}s)" if l0 else ", near-zero)"
        rep.add(
            "warn",
            "truncated fragments",
            f"{len(fragments)} file(s) far shorter than another copy of the "
            f"same recording, e.g. {eg}",
            len(fragments),
        )
    else:
        rep.add("ok", "truncated fragments", "none")

    # 3. Hash ledger agreement, both directions.
    _hash_ledger_checks(cfg, rows, rep)

    # 4. Genre coverage and the one-genre-per-artist rule.
    no_genre = conn.execute(
        "SELECT COUNT(*) FROM archive WHERE status='CATALOGUED' AND (genre IS NULL OR trim(genre)='')"
    ).fetchone()[0]
    multi = conn.execute(
        "SELECT COUNT(*) FROM (SELECT artist FROM archive WHERE status='CATALOGUED' "
        "AND genre IS NOT NULL AND trim(genre)!='' GROUP BY artist HAVING COUNT(DISTINCT genre)>1)"
    ).fetchone()[0]
    pct = 100 * (len(lib) - no_genre) / len(lib) if lib else 100.0
    rep.add(
        "warn" if no_genre else "ok",
        "genre coverage",
        f"{pct:.1f}%  ({no_genre} without)",
        no_genre,
    )
    rep.add("warn" if multi else "ok", "artists with >1 genre", str(multi), multi)

    # 5. Quarantine: is anything in there the only copy of its recording?
    quarantined = [r for r in rows if r["status"] in ("DUPE_REVIEW", "TRIBUTE_REVIEW")]
    if quarantined:
        held = {
            k for r in lib if r["file_path"] in on_disk for k in song_keys(r["artist"], r["title"])
        }
        # ...and by audio_hash, which is the stable identity for a recording
        # and survives a rename. song_key alone cannot see a copy that is
        # safely held under a different artist name, and that is now the
        # normal case: ClassicalComposerStage renames the KEPT copy to the
        # composer while the quarantined duplicate keeps its performer
        # credit, so the pair can never match by name.
        #
        # Measured 2026-08-25: Carmignola's Four Seasons and Sarah Nemtanu's
        # BWV 1043 both reported as sole copies while their audio sat
        # catalogued under Vivaldi and Bach. Without this, every classical
        # dedup produces a false FAIL.
        # A marked row's hash is the audio it arrived with, not the audio its
        # file holds now: Canonicalize keeps it over a downmix or lossy
        # transcode. Counting it says a copy of that audio survives when none
        # does, which is the same false proof the hold now refuses (audit
        # 2026-12-01, M2).
        held_audio = {
            r["audio_hash"]
            for r in lib
            if r["audio_hash"] and r["file_path"] in on_disk and not r["audio_hash_is_arrival"]
        }
        # Here, not at the top: stages/corrupt.py imports this module.
        from .stages.hold_expiry import keeper_in_library

        # Doctor reads without upgrading, and an old catalogue lacks the column
        # that links a dupe to its group (CodeRabbit, #288).
        linked = "audio_hash" in {c[1] for c in conn.execute("PRAGMA table_info(duplicates)")}
        solo = [
            r
            for r in quarantined
            if held.isdisjoint(song_keys(r["artist"], r["title"]))
            and not (r["audio_hash"] and r["audio_hash"] in held_audio)
            # ...and the hold's own test, through the duplicate group: a dupe
            # whose keeper is filed under a cleaner name ("Cars My Best
            # Friend's Girl, The" kept as "My Best Friend's Girl") is held.
            # Without it, 17 of 214 read as sole copies on 2026-11-07.
            and not (
                linked and r["status"] == "DUPE_REVIEW" and keeper_in_library(conn, r["audio_hash"])
            )
        ]
        rep.add(
            "fail" if solo else "ok",
            "quarantine holds a sole copy",
            f"{len(solo)} of {len(quarantined)}"
            + ("  -- purging would lose these" if solo else ""),
            len(solo),
        )
    else:
        rep.add("ok", "quarantine", "empty")

    # N. Audio that was REJECTED for truncation, present in the library
    #    anyway under another row.
    #
    #    Added 2026-09-04, from a real escape. Carlos Santana's "Bella"
    #    existed in INBOX twice: as a FLAC, which Canonicalize converted,
    #    duration-checked, and correctly REFUSED; and as an already-ALAC copy
    #    of the same truncated audio, which Canonicalize classified
    #    PASSTHROUGH -- "nothing to convert, no file write at all". A
    #    passthrough produces no output, and that duration check compares a
    #    conversion's OUTPUT against its source, so it never ran. The
    #    rejection worked perfectly; its already-converted twin walked past.
    #
    #    Nothing about the file betrays it. Header, stream and decode all
    #    agree at 143.78s and ffmpeg reports no error: it is a valid short
    #    file. Comparing durations across copies of the same recording was
    #    tried first and abandoned -- measured against this library it
    #    produced 802 findings, mostly live versions legitimately longer than
    #    their studio originals, which is the crying-wolf failure of SOP 4.27
    #    rather than a check.
    #
    #    The signal that IS exact: the rejected file has an audio_hash, and
    #    any other row carrying that same hash holds the same rejected audio.
    #    On the library this fired once, on the one file that escaped, and
    #    nowhere else.
    #    Collected as two sets, not a dict keyed on audio_hash. Two identical
    #    truncated files in INBOX -- the "existed twice" shape this check was
    #    written for -- are both refused and share one audio_hash. A dict keeps
    #    only the last path, and the other source is then reported as escaped
    #    audio: the same false positive already fixed once here (P1-2).
    _refusals = list(
        conn.execute(
            """
            SELECT a.audio_hash AS audio_hash, e.old_value AS src
              FROM events e
              JOIN archive a ON a.file_path = e.old_value
             WHERE e.event_type = 'CANONICALIZE_VERIFY_FAILED'
               AND a.audio_hash IS NOT NULL AND a.audio_hash <> ''
            """
        )
    )
    rejected_hashes = {r["audio_hash"] for r in _refusals}
    #    The rejected source itself still carries its own hash and is still
    #    on disk -- that is the refusal working, not a leak. Only OTHER rows
    #    holding that audio are the escape. EVERY refused source must be here,
    #    not one per hash.
    rejected_paths = {r["src"] for r in _refusals}
    escaped = [
        r
        for r in lib
        if r["audio_hash"] in rejected_hashes
        and r["file_path"] not in rejected_paths
        and r["file_path"] in on_disk
    ]
    if escaped:
        rep.add(
            "fail",
            "rejected audio present anyway",
            f"{len(escaped)} row(s) carry audio a conversion refused, "
            f"e.g. {Path(escaped[0]['file_path']).name}",
            len(escaped),
        )
    elif rejected_hashes:
        rep.add(
            "ok",
            "rejected audio present anyway",
            f"none ({len(rejected_hashes)} rejection(s) on record, all held)",
        )
    else:
        rep.add("ok", "rejected audio present anyway", "no rejections on record")

    # N+1. A knock-off that was removed, still present under another row.
    #
    #      Added 2026-09-04, from the Chuck Billy case. "Seek & Destroy" from
    #      *Metallic Assault: A Tribute to Metallica* was ruled out on
    #      2026-09-01 and deleted. Three more copies of the same performance
    #      were still on disk on 2026-09-04, one of them CATALOGUED in the
    #      newly built library, and they were found only because someone went
    #      looking.
    #
    #      tribute_quarantine could not have caught that copy: it matches
    #      \btribute\b and \bkaraoke\b against artist, title and album, and
    #      the album tag -- the only field naming the compilation -- had been
    #      overwritten with the playlist name "My playlist C" by whatever
    #      exported it. The four credited musicians are all real people. No
    #      field carried any evidence at all.
    #
    #      What survives that is the audio. A copy quarantined as a knock-off
    #      or deleted as one shares its audio_hash with every other copy of
    #      the same performance, whatever the tags say.
    #
    #      DELETED is included because a manual removal (Grey's ruling) does
    #      not set TRIBUTE_REVIEW -- keying on the automatic status alone
    #      would have missed the very case this was built for. Hashes from a
    #      refused conversion are excluded: the Santana row was DELETED for
    #      truncation, not for being a knock-off, and its twin is the refused
    #      source sitting exactly where it should.
    #      DELETED still counts -- Grey's manual rulings set it and nothing
    #      else -- but it is an untyped marker, and on 2026-09-05 dedup
    #      started using it too: 10,403 redundant copies were retired that
    #      way, each with a legitimate CATALOGUED twin by construction.
    #      Read as knock-offs they reported 8,224 survivors and turned
    #      integrity to FAIL: the crying-wolf failure this module warns of.
    #
    #      So a dedup purge now records DUPE_PURGED against the row, and
    #      that is what excludes it -- a reason-bearing signal, which is what
    #      P1-4 asked for. Deliberately NOT keyed on the knock-off events
    #      themselves: only 296 of 543 evented paths still resolve to a live
    #      row, because file_path drifts as files move (Chuck Billy's own
    #      TRIBUTE_QUARANTINED names a TRIBUTE_REMOVED_FOR_REVIEW path he
    #      left weeks ago). Absence of an event is not absence of intent.
    _dupe_purged = {
        r["file_path"]
        for r in conn.execute(
            "SELECT DISTINCT file_path FROM events WHERE event_type = 'DUPE_PURGED' "
            "AND file_path IS NOT NULL AND file_path <> ''"
        )
    }

    def _removed_as_knockoff(r) -> bool:
        if r["status"] == "TRIBUTE_REVIEW":
            return True
        return r["status"] == "DELETED" and r["file_path"] not in _dupe_purged

    removed_knockoff_hashes = {
        r["audio_hash"]
        for r in rows
        if _removed_as_knockoff(r) and r["audio_hash"] and r["audio_hash"] not in rejected_hashes
    }
    #      THE DENY LIST IS AN AUTHORITY TOO. Everything above reads removals
    #      from the catalogue, and a catalogue can be reset. On 2026-09-23,
    #      after a rebuild, no DELETED row survived to say what Grey had
    #      removed, and this check reported "none (4 removal(s) on record)"
    #      while 1,359 catalogued tracks carried audio the deny list says he
    #      ruled out -- let back in by runs made with --skip deny-list. The
    #      ledger outlives a reset by design, so this has to read it for the
    #      same reason. Refused-conversion hashes are excluded here exactly as
    #      above. A ledger with no deny table simply has nothing to add.
    denied_reason: dict[str, str] = {}
    if cfg.hash_index_path.exists():
        try:
            led = sqlite3.connect(f"file:{cfg.hash_index_path}?mode=ro", uri=True)
            try:
                for h, reason in led.execute("SELECT audio_hash, reason FROM denied_hashes"):
                    if h and h not in rejected_hashes:
                        denied_reason[h] = reason or ""
            finally:
                led.close()
        except sqlite3.OperationalError as exc:
            # A ledger with no deny table simply has nothing to add; only a
            # ledger that cannot be read is a warning.
            if "no such table" not in str(exc):
                rep.add(
                    "warn",
                    "deny list",
                    f"could not read {cfg.hash_index_path}: {exc} -- denials not counted",
                )
        except sqlite3.Error as exc:
            rep.add(
                "warn",
                "deny list",
                f"could not read {cfg.hash_index_path}: {exc} -- denials not counted",
            )
    removed_hashes = removed_knockoff_hashes | set(denied_reason)
    knockoff_paths = {r["file_path"] for r in rows if _removed_as_knockoff(r)}
    #      The knockoff_paths test is belt-and-braces, NOT the load-bearing
    #      guard its twin above is. `lib` is CATALOGUED only and a knock-off
    #      path is TRIBUTE_REVIEW or DELETED, and file_path is unique, so it
    #      is disjoint by construction and always True here. It reads like
    #      the rejected_paths check, where the guard IS required because a
    #      refused source stays CATALOGUED -- that asymmetry is real, and
    #      this note exists so the next reader does not assume otherwise.
    survivors = [
        r
        for r in lib
        if r["audio_hash"] in removed_hashes
        and r["file_path"] not in knockoff_paths
        and r["file_path"] in on_disk
    ]

    #      NAMING. This was called "removed knock-off still held" until
    #      2026-09-06. It is broader than that name: a DELETED row with no
    #      DUPE_PURGED counts, and rows are deleted for reasons that are not
    #      knock-offs -- truncation, a title_pattern match, an owner ruling
    #      about something else. All three of the rows it reported on
    #      2026-09-06 were like that, and two of them were fine.
    #
    #      The breadth is NOT the bug and must not be narrowed: it is what
    #      caught the one real defect in that same batch -- a track whose
    #      permanent deletion Grey authorised on 2026-09-03, re-ingested a
    #      day later because the deletion never reached denied_hashes.
    #      Keying on a reason would have suppressed exactly that. So the
    #      name is widened to match the check, and each row now carries the
    #      reason its twin was removed, which turns a false alarm into a row
    #      that explains itself instead of one that has to be re-diagnosed.
    def _removal_reason(r) -> str:
        if r["status"] == "TRIBUTE_REVIEW":
            return "tribute quarantine"
        ev = conn.execute(
            "SELECT event_type, note FROM events WHERE file_path = ? "
            "AND event_type IN ('TRIBUTE_QUARANTINED','FILE_DELETED','DELETED') "
            "ORDER BY id DESC LIMIT 1",
            (r["file_path"],),
        ).fetchone()
        if ev is None:
            return "no removal event on record"
        note = (ev["note"] or "").strip()
        return f"{ev['event_type']}: {note[:60]}" if note else ev["event_type"]

    if survivors:
        by_hash = {r["audio_hash"]: r for r in rows if _removed_as_knockoff(r)}

        def _why(h: str) -> str:
            if h in by_hash:
                return _removal_reason(by_hash[h])
            return f"deny list: {denied_reason.get(h, '')[:60]}"

        detail = "; ".join(
            f"{Path(r['file_path']).name[:38]} [{_why(r['audio_hash'])}]" for r in survivors[:3]
        )
        rep.add(
            "fail",
            "removed audio still held",
            f"{len(survivors)} catalogued row(s) share audio with a removed copy: {detail}",
            len(survivors),
        )
    elif removed_hashes:
        rep.add(
            "ok",
            "removed audio still held",
            f"none ({len(removed_hashes)} removal(s) on record)",
        )
    else:
        rep.add("ok", "removed audio still held", "no removals on record")

    # N+2. The authorities must agree with each other.
    #
    #      MUSAEUS keeps several: MasterLaw.csv (artist -> genre),
    #      artist_canon.tsv (artist -> artist), Genre_Allowed.txt (the
    #      vocabulary) and denied_hashes. Nothing checked them against ONE
    #      ANOTHER, and on 2026-09-05 that cost three separate faults in a
    #      single evening -- each one a decision Grey had genuinely made,
    #      recorded in one authority, and never reaching another:
    #
    #        - the deny list was downgraded to advisory in the stage, but
    #          verify_effect still read every row and reported 12 false leaks
    #        - "Question Mark and the Mysterians" was settled in MasterLaw
    #          and absent from artist_canon, so the library carried both
    #          spellings, two tracks each
    #        - two canon entries pointed at names that are THEMSELVES canon
    #          keys, and resolve_exact does not follow a chain, so a row
    #          stopped half-way to its canonical name
    #
    #      A single authority can be correct and the system still wrong.
    conn.close()


def _hash_ledger_checks(cfg: MusicConfig, rows: list, rep: Report) -> None:
    """Compare the catalogue with the hash ledger (read-only, WARN on a bad ledger)."""
    if not cfg.hash_index_path.exists():
        rep.add("warn", "hash ledger", f"not found at {cfg.hash_index_path}")
        return
    try:
        idx = sqlite3.connect(f"file:{cfg.hash_index_path}?mode=ro", uri=True)
        try:
            ledger = {h for (h,) in idx.execute("SELECT audio_hash FROM finalized_hashes")}
            dead = sum(
                1
                for (p,) in idx.execute("SELECT file_path FROM finalized_hashes")
                if not Path(p).exists()
            )
        finally:
            idx.close()
    except sqlite3.Error as exc:
        rep.add(
            "warn",
            "hash ledger",
            f"could not read {cfg.hash_index_path}: {exc} -- finalized-row and ledger checks skipped",
        )
        return
    finalized = [r for r in rows if r["finalized_at"] and r["audio_hash"]]
    unindexed = [r for r in finalized if r["audio_hash"] not in ledger]
    rep.add(
        "fail" if unindexed else "ok",
        "finalized rows in hash ledger",
        f"{len(finalized) - len(unindexed)}/{len(finalized)}"
        + (f"  {len(unindexed)} MISSING" if unindexed else ""),
        len(unindexed),
    )
    # Reported, not warned about. finalized_hashes.file_path is
    # documented in db.py as the path "at time of finalize" -- an
    # immutable historical snapshot -- and audit.py states that a row
    # moved afterwards is *expected* not to match it. So a non-zero
    # count here is the normal state of a library where anything has
    # ever been renamed, moved or deliberately removed, and warning on
    # it permanently just teaches the reader to ignore the report.
    #
    # The section 4.17 cascade came from CrossDupeStage *acting* on an
    # unverified hit, and that is fixed where it belongs: cross_dupe.py
    # confirms the twin exists on disk before believing it, and reports
    # its own stale count. Nothing downstream is harmed by these
    # entries.
    #
    # Grey's ruling, 2026-08-24: keep entries for deliberately removed
    # content -- they are a true record of what was once held. Note
    # this does NOT stop that content being re-ingested; the ledger
    # cannot do that by design. A deny-list consulted by IngestStage
    # would be the mechanism for that, and does not exist.
    #
    # The number still earns its place as a drift indicator: a sudden
    # jump means files moved en masse, which is what 4.17 looked like
    # from the outside.
    rep.add(
        "ok",
        "ledger entries naming a gone file",
        f"{dead}  (finalize-time snapshots; expected)" if dead else "0",
        0,
    )


def _archive_lock_state(cfg: MusicConfig, rep: Report) -> None:
    """Is the archive locked, and therefore refusing every tag change?

    The immutable flag (+i) is the archive's protection: no tool, and no
    mistake of this one, can rewrite or delete a master. It also stops the
    five tag writers, which finish by renaming a written copy over the master
    (safe_save.change_beside). Whether that is a problem depends on intent,
    so this is a WARN and it names the unlock and re-lock commands rather
    than reporting a fault.

    Measured 2026-11-25: 7,975 of 7,975 masters locked. The fault it hid was
    silent -- write_beside swallowed the refused rename and the stage printed
    a bare error count (see safe_save.MastersLocked).

    Reads every masters folder (config.archive_roots): the new writable one
    and the older locked one, so the 7,670 locked masters are still seen.
    """
    roots = getattr(cfg, "archive_roots", None) or (getattr(cfg, "alac_archive", None),)
    roots = [Path(r) for r in roots if r is not None and Path(r).is_dir()]
    if not roots:
        return
    from .immutability import lock_hint, locked_in, unlock_hint

    n = 0
    examples = []
    locked_roots = []
    for root in roots:
        count, found = locked_in(root)
        if count:
            locked_roots.append(root)
            n += count
            examples.extend(found)
    if not n:
        # An unreadable file counts as unlocked, so the scan cannot promise
        # that a write will succeed -- only that it found no lock.
        rep.add(
            "ok",
            "archive lock flag",
            "no immutable files detected: tag changes were not blocked by one",
        )
        return
    unlock = "; ".join(unlock_hint(r) for r in locked_roots)
    lock = "; ".join(lock_hint(r) for r in locked_roots)
    rep.add(
        "warn",
        "archive lock flag",
        f"{n:,} master file(s) are immutable, so tagger, forge, bpm, "
        f"identity_tags and albumart cannot write them (e.g. {examples[0].name}). "
        f"To change tags: {unlock}, run, then {lock}",
        n,
    )


def _artist_tag_is_natural_form(cfg: MusicConfig, rep: Report) -> None:
    """Is any artist stored in SORT form, where the world cannot read it?

    MUSAEUS stored "Beatles, The" in archive.artist. That is the right thing
    for a folder-browsed library -- it files under B -- and the wrong thing
    for the field every external service reads. artist_form.py measured it on
    2026-08-29: 376 of 839 cached misses were in `X, The` form, and 0 of
    2,158 hits were.

    It went on to break five separate things, each found independently:

      source lookups     1,072 proposal rows in X, The form; 1,071 returned
                         nothing -- 99.9%
      MusicBrainz        its quoted phrase search is exact, so the sort form
                         finds 0 recordings
      MasterLaw checks   ad-hoc membership tests miss; GenreLaw._key folds
                         the article but hand-written code does not
      CAR match-back     (artist, title) exact match failed for 2,359 tracks
      playlist fallback  those rows then had no car_export_path

    Five patches, one cause. The migration of 2026-09-16 moved the sort form
    to the `soar` tag where it belongs and left `artist` natural.

    This check exists so it stays that way. A cleanup with no standing guard
    is a cleanup that has to be repeated.
    """
    from .artist_form import natural_form

    if not Path(cfg.db_path).is_file():
        rep.add("ok", "artist tag form", "no database -- skipped")
        return
    conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT artist, COUNT(*) FROM archive WHERE status='CATALOGUED' "
            "AND COALESCE(artist,'') <> '' GROUP BY artist"
        ).fetchall()
    except sqlite3.Error as exc:
        rep.add("warn", "artist tag form", f"could not read the catalogue: {exc}")
        return
    finally:
        conn.close()

    # NOT has_article(). That returns True for "The Beatles" as readily as for
    # "Beatles, The" -- its job is "does this name carry an article at all",
    # and its docstring says so. Used here it reported all 1,914 rows still in
    # sort form immediately AFTER the migration had correctly converted them,
    # which is a guard that can never go green. The sort-form test is whether
    # converting to natural form CHANGES the string.
    # .strip() on the left because natural_form strips on the right. Without
    # it a whitespace-only artist -- or a padded " The Beatles " -- is
    # reported as SORT form, which is both untrue and unactionable. Whitespace
    # hygiene is a different check than article position.
    offenders = [(a, n) for a, n in rows if a.strip() != natural_form(a)]
    if not offenders:
        rep.add("ok", "artist tag form", "every artist is in natural form")
        return
    tracks = sum(n for _a, n in offenders)
    worst = ", ".join(f"{a} ({n})" for a, n in sorted(offenders, key=lambda x: -x[1])[:3])
    rep.add(
        "warn",
        "artist tag form",
        f"{len(offenders)} artist(s) across {tracks} track(s) are stored in SORT "
        f"form, which no music service can read: {worst}",
        count=tracks,
    )


def _an_old_car_edition(cfg: MusicConfig) -> bool:
    """Rows the retired car builder marked (car_export_path): its edition."""
    try:
        conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
        try:
            return bool(
                conn.execute(
                    "SELECT 1 FROM archive WHERE COALESCE(car_export_path, '') <> '' LIMIT 1"
                ).fetchone()
            )
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def _every_edition_copy(cfg: MusicConfig) -> list:
    """Every recorded copy of every edition (edition_ledger.Copy), read-only."""
    from .edition_build import KINDS
    from .edition_ledger import copies, ledger_path, open_for_reading

    if getattr(cfg, "db_history_dir", None) is None or not ledger_path(cfg).exists():
        return []
    ledger = open_for_reading(ledger_path(cfg))
    try:
        return [c for name in KINDS for c in copies(ledger, name).values()]
    except sqlite3.Error:
        return []
    finally:
        ledger.close()


def _mp4_tags(path: Path) -> dict | None:
    """A file's MP4 tags, or None when it cannot be read.

    ``{}`` means "read, and it has no tags". An unreadable file is neither, and
    saying it is empty made every populated master tag look lost on it
    (CodeRabbit on #338, 2026-11-27).
    """
    from mutagen.mp4 import MP4

    try:
        return dict(MP4(str(path)).tags or {})
    except Exception:  # noqa: BLE001 - the caller reports it as not examined
        return None


#: Tags an edition's definition may legitimately remove from its copies.
#: Empty today: no edition strips anything until the operator chooses which
#: editions keep track numbers (planned). The hook is here so that choice is
#: not reported as drift the day it arrives.
_STRIPPABLE = ("trkn", "disk", "\xa9cmt")


def _strips(edition: str) -> set[str]:
    """The tags this edition is defined to remove. None, today."""
    return set()


def _edition_copies_lost_master_tags(cfg: MusicConfig, rep: Report) -> None:
    """An edition copy must carry the tags its master has, minus its own rule.

    On 2026-11-24 a hand script removed trkn, disk and ©cmt from the copies
    in all three editions (measured 2026-11-25: every copy in ALAC_Library,
    CAR_Library and iPHONE_Library has trkn 0, comment 0, disc 0). The ledger
    calls a copy current while the MASTER's mtime is unchanged, so the next
    edition build does not restore them, and nothing said so.

    A rebuild is the fix, and the build must be told the copies are stale:
    deleting a copy makes it stale by definition. The finding says which tag
    and one example, so the operator can look before rebuilding anything.
    """
    recorded = _every_edition_copy(cfg)
    if not recorded:
        rep.add("ok", "edition copies keep master tags", "no edition ledger -- skipped")
        return

    labels = {"trkn": "track", "disk": "disc", "\xa9cmt": "comment"}
    lost = dict.fromkeys(_STRIPPABLE, 0)
    affected = 0
    missing_master = 0
    missing_output = 0
    unreadable = 0
    compared = 0
    example: tuple[str, str, str] | None = None
    masters: dict[str, dict | None] = {}

    for copy in recorded:
        master, output = Path(copy.master_path), Path(copy.output_path)
        if not master.exists():
            missing_master += 1  # reported by _editions_come_from_masters
            continue
        if not output.exists():
            # Never built. It cannot carry the tags because it is not there,
            # and counting it as checked made the success line claim it did
            # (CodeRabbit on #338, 2026-11-27).
            missing_output += 1
            continue
        if copy.master_path not in masters:
            masters[copy.master_path] = _mp4_tags(master)
        master_tags = masters[copy.master_path]
        copy_tags = _mp4_tags(output)
        if master_tags is None or copy_tags is None:
            unreadable += 1  # not evidence of damage, and not a comparison
            continue
        compared += 1
        strips = _strips(copy.edition)
        hit = [
            key
            for key in _STRIPPABLE
            if key not in strips and master_tags.get(key) and not copy_tags.get(key)
        ]
        if not hit:
            continue
        affected += 1
        for key in hit:
            lost[key] += 1
        if example is None:
            example = (copy.edition, output.name, labels[hit[0]])

    not_examined = [
        f"{missing_master:,} with no master",
        f"{missing_output:,} not yet built",
        f"{unreadable:,} unreadable",
    ]
    skipped = [part for part in not_examined if not part.startswith("0 ")]
    skipped_note = (
        f" ({len(recorded) - compared:,} not examined: {', '.join(skipped)})" if skipped else ""
    )

    if not affected:
        rep.add(
            "ok",
            "edition copies keep master tags",
            f"{compared:,} recorded copy/copies carry every tag their master has{skipped_note}",
            count=compared,
        )
        return

    parts = [f"{labels[key]} {lost[key]:,}" for key in _STRIPPABLE if lost[key]]
    detail = (
        f"{affected:,} of {compared:,} compared copy/copies are missing a tag their master "
        f"still has ({', '.join(parts)}). The build calls such a copy current while the "
        "master's mtime is unchanged, so it will not restore them: remove those copies "
        "(or rebuild the edition) once you are ready."
        f"{skipped_note}"
    )
    if example:
        detail += f" e.g. {example[0]}: {example[1]} lost its {example[2]}"
    rep.add("warn", "edition copies keep master tags", detail, count=affected)


def _catalogued_tracks_reach_the_car(cfg: MusicConfig, rep: Report) -> None:
    """How many catalogued tracks have no car edition, and could have one?

    The 2026-09-15 build reported success with 726 catalogued tracks holding
    no car_export_path. Every one of them has a master on disk, so every one
    of them COULD have been encoded -- they were simply not, and nothing said
    so. A build that half-finishes and calls it a success is the expensive
    kind of quiet: the USB gets made, the tracks are not on it, and the first
    report is somebody noticing in the car months later.

    This does not encode anything and does not fail a build. It answers "is
    the car edition actually complete?", which until now had no answer short
    of counting by hand.

    Rows whose master is GONE are counted separately and are not a car
    problem -- nothing can be built from a missing master, and that is
    _editions_come_from_masters' business.
    """
    if not Path(cfg.db_path).is_file():
        rep.add("ok", "car edition coverage", "no database -- skipped")
        return
    # The car edition built by `musaeus edition-build car` (2026-09-28)
    # records its copies in the edition ledger by the master's audio hash;
    # car_export_path stays empty. When that ledger holds car copies, count
    # from it -- every catalogued master with no car copy, lossy included
    # (Grey: the lossy masters go in the car too).
    from .edition_ledger import recorded_copies

    car = recorded_copies(cfg, "car")
    if car or not _an_old_car_edition(cfg):
        # Counted from the car build's own plan (cloud review of #53): what
        # it would make, and apart from that what it cannot -- two masters
        # meeting at one Artist/Album/Title, a master that does not decode.
        # Counting "no copy yet" promised those to the build on every run.
        from . import edition_build as eb
        from .edition_ledger import ledger_path, open_for_reading

        missing_setup = [
            a
            for a in ("db_history_dir", "alac_archive", eb.CAR_KIND.root_attr)
            if not getattr(cfg, a, None)
        ]
        if missing_setup:
            rep.add("ok", "car edition coverage", "no car edition configured -- skipped")
            return
        conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        ledger = open_for_reading(ledger_path(cfg))
        try:
            plan = eb.make_plan(
                conn, ledger, Path(cfg.alac_archive), eb.CAR_KIND.root(cfg), kind=eb.CAR_KIND,
                extra_masters=eb.archive_extras(cfg),
            )  # fmt: skip
        except sqlite3.OperationalError as exc:
            # A catalogue that predates the edition build's columns has no
            # car edition to be incomplete: skipped, as before. No catalogue
            # table at all is a fault.
            if "no such column" in str(exc):
                rep.add(
                    "ok", "car edition coverage", f"skipped -- the catalogue predates it ({exc})"
                )
            else:
                rep.add("warn", "car edition coverage", f"could not read the catalogue: {exc}")
            return
        except Exception as exc:  # noqa: BLE001 -- a finding, never a traceback
            # With no ffprobe the plan cannot tell a codec-less row's codec,
            # and the doctor died before its own tools check could say so
            # (cloud review of #53).
            rep.add("warn", "car edition coverage", f"could not work out the car plan: {exc}")
            return
        finally:
            conn.close()
            ledger.close()
        # A copy to be re-made with today's settings has a car copy; a master
        # that is gone is not a car problem (this docstring); one outside
        # the masters is -- the car build never makes it.
        remake = len(plan.rebake)
        to_make = len(plan.bake) - remake
        cannot = sum(1 for _, why in plan.blocked if why != "master missing")
        cannot += len(plan.outside_masters)
        parts = []
        if to_make:
            parts.append(
                f"{to_make} catalogued track(s) have no car copy -- "
                "`musaeus edition-build car` makes them"
            )
        if cannot:
            parts.append(
                f"{cannot} track(s) cannot be built for the car -- "
                "`musaeus edition-build car --dry-run` says why"
            )
        if remake:
            parts.append(f"{remake} car copy(ies) will be re-made with today's settings")
        rep.add(
            "warn" if parts else "ok",
            "car edition coverage",
            "; ".join(parts) or "every catalogued track has a car copy",
            to_make + cannot,
        )
        return
    conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
    try:
        # A catalogue with no car_export_path column has no car edition to be
        # incomplete -- that is a schema that predates the column, not a
        # fault, and doctor runs against whatever config it is handed. Warning
        # here turned a minimal fixture's clean report into a WARN and took
        # two existing doctor tests with it; the same shape as the meta_dir
        # assumption that once broke 28.
        # `cols` is EMPTY for a table that does not exist -- PRAGMA answers
        # with no rows rather than an error -- so "no columns" must fall
        # through to the query and be reported, while "columns, but not this
        # one" is the old-schema case that is genuinely not applicable.
        cols = {r[1] for r in conn.execute("PRAGMA table_info(archive)")}
        if cols and "car_export_path" not in cols:
            rep.add("ok", "car edition coverage", "no car_export_path column -- skipped")
            return
        # codec, because a LOSSY master cannot become a car file and never
        # will: should_make_aac refuses lossy -> AAC, and it is right to --
        # transcoding a 256k AAC to another 256k AAC throws away quality for
        # nothing. Measured on the 2026-09-16 targeted build: of 726 tracks
        # with no car file, 412 were refused for exactly this reason. Counting
        # them as a gap produced a number that can never reach zero, and a
        # warning that can never be satisfied is a warning people learn to
        # ignore.
        has_codec = "codec" in cols
        col = "COALESCE(codec,'')" if has_codec else "''"
        rows = conn.execute(
            f"SELECT file_path, {col} FROM archive WHERE status='CATALOGUED' "
            "AND COALESCE(car_export_path,'') = ''"
        ).fetchall()
        total = conn.execute("SELECT COUNT(*) FROM archive WHERE status='CATALOGUED'").fetchone()[0]
    except sqlite3.Error as exc:
        rep.add("warn", "car edition coverage", f"could not read the catalogue: {exc}")
        return
    finally:
        conn.close()

    if not rows or not total:
        rep.add("ok", "car edition coverage", "every catalogued track has a car file")
        return

    from .editions import master_path_for

    lib = Path(getattr(cfg, "alac_library", "") or "")
    arc = Path(getattr(cfg, "alac_archive", "") or "")
    #: Codecs a car edition can be built FROM. Anything else is already
    #: lossy and is left alone.
    lossless = {"alac", "flac", "wav", "aiff", "ape", "wavpack", ""}
    buildable = lossy = 0
    for fp, codec in rows:
        if (codec or "").strip().lower() not in lossless:
            lossy += 1
            continue
        try:
            # .is_master, NOT .path.is_file(). master_path_for FALLS BACK to
            # the row's own file_path when no master exists, so the path is
            # readable either way and the boolean is the only thing that
            # distinguishes "the master is there" from "there is no master".
            res = master_path_for(Path(fp), lib, arc)
            if res.is_master and res.path.is_file():
                buildable += 1
        except (OSError, ValueError):
            continue

    pct = (total - len(rows)) * 100 // total
    tail = f" ({lossy} more are lossy masters a build cannot improve on)" if lossy else ""
    if buildable == 0:
        rep.add(
            "ok",
            "car edition coverage",
            f"{pct}% covered; nothing left that a build could add{tail}",
        )
        return
    rep.add(
        "warn",
        "car edition coverage",
        f"{buildable} catalogued track(s) have a lossless master and no car file, "
        f"so a build would produce them -- car edition is {pct}% complete{tail}",
        count=buildable,
    )


#: The command-line programs MUSAEUS shells out to, what breaks without each,
#: and how to install it on Debian -- which is what this machine runs.
#:
#: (name, what it is for, apt package, required?)
_EXTERNAL_TOOLS: tuple[tuple[str, str, str, bool], ...] = (
    ("ffmpeg", "every encode, bake and mask", "ffmpeg", True),
    ("ffprobe", "duration, sample rate and channel checks", "ffmpeg", True),
    ("fpcalc", "AcoustID fingerprinting", "libchromaprint-tools", False),
    ("fdkaac", "the car and iPhone editions' AAC encode", "fdkaac", False),
    ("idevice_id", "seeing an attached iPhone", "libimobiledevice-utils", False),
    ("ifuse", "copying the iPhone edition onto the device", "ifuse", False),
    ("rsync", "the backup tiers", "rsync", False),
)
#: Their features (iPhone transfer, backup tiers) run on Linux only for now.
_LINUX_ONLY_TOOLS = frozenset({"idevice_id", "ifuse", "rsync"})


def _windows_long_paths(rep: Report) -> None:
    """Can this Windows machine save a path of 260 characters or more?"""
    on = long_paths_on()
    if on is None:
        return
    if on:
        # The setting covers Python. Each program must also accept long paths
        # itself, and nothing here can tell whether ffmpeg, fdkaac or fpcalc do.
        rep.add(
            "ok",
            "long paths",
            "on for MUSAEUS itself; ffmpeg, fdkaac and fpcalc may still refuse them",
            scope="host",
        )
        return
    rep.add("warn", "long paths", LONG_PATHS_OFF, scope="host")


def _external_tools_present(cfg: MusicConfig, rep: Report) -> None:
    """Is every program MUSAEUS shells out to actually installed?

    Absence is not the same for all of them, so this does not report one
    number. Without ffmpeg nothing works at all. Without fpcalc the
    AcoustID stage quietly does nothing -- it was installed here all along
    and the stage still never produced a row, which is the kind of gap that
    only turns up when somebody looks. Without ifuse the iPhone edition
    builds perfectly and then has no way onto the phone, which is a bad
    moment to find out.

    A missing OPTIONAL tool is a note with the command to fix it, not a
    failure: MUSAEUS runs fine without ifuse if you never use an iPhone.
    """
    missing_required: list[str] = []
    missing_optional: list[str] = []
    for name, why, pkg, required in _EXTERNAL_TOOLS:
        if shutil.which(name) or (sys.platform == "win32" and name in _LINUX_ONLY_TOOLS):
            continue
        (missing_required if required else missing_optional).append(
            f"{name} ({why}) -- {install_hint(pkg)}"
        )

    if missing_required:
        rep.add(
            "warn",
            "external tools",
            "MISSING, and nothing works without them: " + "; ".join(missing_required),
            count=len(missing_required),
            scope="host",
        )
        return
    if missing_optional:
        rep.add(
            "warn",
            "external tools",
            f"{len(missing_optional)} optional tool(s) absent: " + "; ".join(missing_optional),
            count=len(missing_optional),
            scope="host",
        )
        return
    rep.add(
        "ok",
        "external tools",
        "every program MUSAEUS shells out to is installed",
        scope="host",
    )


def _authority_disagreements(cfg: MusicConfig, rep: Report) -> None:
    """Cross-check the canon files against each other. Read-only."""
    # getattr, not attribute access: doctor runs against whatever config it is
    # handed, and a minimal one need not carry meta_dir. The first version of
    # this check assumed it and took 28 existing doctor tests down with it --
    # a cross-authority check that breaks the caller is worse than none.
    meta = getattr(cfg, "meta_dir", None)
    if meta is None:
        rep.add("ok", "authorities agree", "no meta_dir on this config")
        return
    meta = Path(meta)
    canon_path = meta / "artist_canon.tsv"
    law_path = meta / "MasterLaw.csv"
    allowed_path = meta / "Genre_Allowed.txt"

    if not canon_path.exists() and not law_path.exists():
        rep.add("ok", "authorities agree", "no canon files to cross-check")
        return

    problems: list[str] = []

    # A canon entry pointing at a name that is itself a canon key. resolve_exact
    # does not follow a chain, so such a row lands half-way and stops.
    if canon_path.exists():
        try:
            from .canon.artist import ArtistCanon

            canon = ArtistCanon(canon_path)
            chains = [
                f"{raw!r} -> {target!r} -> {canon.resolve_exact(target)!r}"
                for raw, target in canon._map.items()
                if canon.resolve_exact(target) and canon.resolve_exact(target) != target
            ]
            if chains:
                problems.append(
                    f"{len(chains)} artist_canon entry(ies) point at a name that is "
                    f"itself a canon key, so a row stops half-way: {chains[0]}"
                )
        except Exception as exc:  # a broken canon is its own report, not this one
            problems.append(f"artist_canon.tsv could not be read: {type(exc).__name__}")

    # A genre MasterLaw assigns that the vocabulary forbids: the law would write
    # a value the allow-list rejects, and both files claim to be authoritative.
    if law_path.exists() and allowed_path.exists():
        try:
            import csv as _csv

            from .canon.genre_law import GenreLaw

            allowed = {
                ln.strip()
                for ln in allowed_path.read_text(encoding="utf-8").splitlines()
                if ln.strip() and not ln.startswith("#")
            }
            assigned = {
                r[-1].strip()
                for r in _csv.reader(law_path.open(encoding="utf-8"))
                if len(r) >= 2 and r[0].strip().lower() != "artist" and r[-1].strip()
            }
            # "/" and "-" are the same genre. Sanitize takes the separator
            # out of the value, so the law's "R&B/Funk/Soul" reaches the
            # library as "R&B-Funk-Soul"; comparing raw strings reported a
            # disagreement that does not exist. GenreLaw._norm is the one
            # folding rule for this pair.
            allowed_keys = {GenreLaw._norm(g) for g in allowed}
            off = sorted(g for g in assigned if GenreLaw._norm(g) not in allowed_keys)
            if off:
                problems.append(
                    f"{len(off)} genre(s) MasterLaw assigns are not in "
                    f"Genre_Allowed.txt: " + ", ".join(repr(g) for g in off[:4])
                )
        except Exception as exc:
            problems.append(f"MasterLaw.csv could not be read: {type(exc).__name__}")

    if problems:
        for detail in problems:
            rep.add("fail", "authorities agree", detail, len(problems))
    else:
        rep.add("ok", "authorities agree", "canon files are consistent with each other")


def _editions_come_from_masters(cfg: MusicConfig, rep: Report) -> None:
    """Is any edition being built from another edition?

    The scope has always said "no edition is ever built from another", and
    on 2026-09-14 three quarters of the car edition was being built from the
    -18 LUFS lossless edition. Nothing noticed, because a baked row's
    file_path follows the EDITION, and the code that staged those rows read
    file_path while its own docstring said "master".

    A rule that only a person can check is a rule that gets broken between
    the times that person looks. This is that check, made mechanical.

    Two questions, both answerable from the filesystem alone:

      Does every catalogued row have a master behind it? A row whose master
      is missing can only be built from its edition copy, which is the rule
      being broken with no alternative.

      Does CAR_Library hold more tracks than there are masters? It cannot,
      honestly -- it would mean the edition contains something the masters
      do not.
    """
    archive = getattr(cfg, "alac_archive", None)
    library = getattr(cfg, "alac_library", None)
    if not archive or not library:
        rep.add("ok", "editions from masters", "no library paths configured -- skipped")
        return
    if not Path(archive).is_dir():
        rep.add("warn", "editions from masters", f"masters tree not found: {archive}")
        return

    conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT file_path FROM archive WHERE status='CATALOGUED'").fetchall()
    finally:
        conn.close()

    from .editions import master_path_for

    no_master = 0
    for (fp,) in rows:
        if not master_path_for(fp, Path(library), Path(archive)).is_master:
            no_master += 1

    if no_master:
        rep.add(
            "warn",
            "editions from masters",
            f"{no_master:,} catalogued row(s) have no master on disk -- an edition "
            f"built now would take those from the -18 library copy, which the scope forbids",
            no_master,
        )
    else:
        rep.add(
            "ok",
            "editions from masters",
            f"all {len(rows):,} catalogued rows resolve to a master",
        )


#: A picture on songs filed under this many artists is not one album's cover.
_SHARED_PICTURE_ARTISTS = 4


def _one_picture_many_artists(cfg: MusicConfig, rep: Report) -> None:
    """Is one embedded picture worn by many artists' songs? (Grey, 2026-10-06)

    On 2026-10-06 one picture ("nskm unsorted vol.1") sat on 159 songs by 108
    artists, another ("The 2 Live Crew") on 38: 223 songs wore other albums'
    covers. 182 arrived that way inside the source files, so no rule at intake
    catches them all -- this says so whenever it happens. Counted by the
    artist FOLDER, so one album of duets (Delerium & four singers) is not
    flagged.
    """
    import hashlib

    from mutagen.mp4 import MP4

    root = getattr(cfg, "alac_archive", None)
    if not root or not Path(root).is_dir():
        return
    root = Path(root)
    worn_by: dict[str, set[str]] = {}
    songs: dict[str, int] = {}
    for p in root.rglob("*.m4a"):
        try:
            tags = MP4(p).tags
            cover = tags.get("covr") if tags is not None else None
        except Exception:  # noqa: BLE001 -- a file mutagen cannot read is another check's finding
            continue
        if not cover:
            continue
        key = hashlib.sha1(bytes(cover[0])).hexdigest()
        rel = p.relative_to(root).parts
        artist = rel[1] if len(rel) > 2 else rel[0]  # Genre/Artist/Album/Track
        worn_by.setdefault(key, set()).add(artist)
        songs[key] = songs.get(key, 0) + 1
    shared = {k: v for k, v in worn_by.items() if len(v) >= _SHARED_PICTURE_ARTISTS}
    check = "one cover per album"
    if shared:
        worst = max(shared, key=lambda k: songs[k])
        rep.add(
            "warn",
            check,
            f"{len(shared)} picture(s) are each on songs by {_SHARED_PICTURE_ARTISTS}+ artists "
            f"({sum(songs[k] for k in shared):,} songs); the worst is on {songs[worst]} songs "
            f"by {len(shared[worst])} artists, e.g. {', '.join(sorted(shared[worst])[:3])}",
            sum(songs[k] for k in shared),
        )
    else:
        rep.add("ok", check, f"no picture is shared by {_SHARED_PICTURE_ARTISTS} or more artists")


def _names_safe_on_fat(cfg: MusicConfig, rep: Report) -> None:
    """Can every library be copied onto a FAT32 stick as named? (Grey, 2026-10-03)

    The car stick is FAT32: it refuses \\ : * ? " < > |, drops a trailing dot
    or space, and ignores letter case. ext4 does none of that, so a name can
    be fine here and lose a song there -- two files differing only by case
    land on one name on the stick. The USB transfer refuses such a copy; this
    says so before anyone tries. One rule for both: musaeus/fat_names.py.

    Folders differing only by case (26 pairs among the masters on 2026-10-03)
    merge harmlessly on a stick, but each is one album shown as two, and the
    place a file clash comes from -- reported too.
    """
    from .edition_build import KINDS, TMP_SUFFIX
    from .fat_names import folders_differing_only_by_case, names_unsafe_on_fat

    trees = [("masters", getattr(cfg, "alac_archive", None))]
    trees += [(kind.label, getattr(cfg, kind.root_attr, None)) for kind in KINDS.values()]
    for label, root in trees:
        if not root or not Path(root).is_dir():
            continue
        root = Path(root)
        files, dirs = [], []
        for p in root.rglob("*"):
            if p.is_dir():
                dirs.append(p)
            elif not p.name.endswith(TMP_SUFFIX):
                files.append(p)
        bad, clashes = names_unsafe_on_fat(files, root)
        pairs = folders_differing_only_by_case(dirs, root)
        problems = []
        if bad:
            problems.append(
                f"{len(bad):,} file(s) a FAT32 stick cannot hold as named, "
                f"e.g. {bad[0].relative_to(root)}"
            )
        if clashes:
            problems.append(
                f"{len(clashes):,} group(s) of files that would overwrite each other "
                f"(differ only by case), e.g. {clashes[0][0].relative_to(root)}"
            )
        if pairs:
            problems.append(
                f"{len(pairs):,} folder pair(s) differ only by letter case "
                f"(one folder on a stick), e.g. {pairs[0][0].relative_to(root)}"
            )
        check = f"FAT32-safe names: {label}"
        if problems:
            rep.add("warn", check, "; ".join(problems), len(bad) + len(clashes) + len(pairs))
        else:
            rep.add("ok", check, f"all {len(files):,} file(s) safe on a FAT32 stick")


#: Between MUSAEUS's last record of writing a master and the file's own date.
#: Generous on purpose: some stamps are stored in local time and some in UTC,
#: and a change hours after a run is still caught.
_OUTSIDE_SLACK_S = 12 * 3600
#: Row stamps that mean "MUSAEUS wrote this file" (beside the event log).
_WRITE_STAMPS = (
    "finalized_at",
    "canonicalized_at",
    "rg_tagged_at",
    "bpm_analyzed_at",
    "identity_tagged_at",
)
# Not art_checked_at or title_checked_at: they say MUSAEUS LOOKED at a file,
# and a look after an outside tag edit hid the edit (Grey's code review,
# 2026-10-11, finding 5). An embed logs ART_EMBEDDED; a title is written by
# Tagger, which logs TAGGER_WRITE.
#: Events that MOVE a file: its history goes from the old path to the new.
#: Named, not inferred from "two paths in the event": DUPLICATE_FOUND and
#: ACOUSTIC_DUPE_FOUND name two files that are both still there, and carrying
#: one's history to the other hid an outside edit to the second (Grey's code
#: review, 2026-10-11, finding 5; 2,685 and 1,097 such events live).
_MOVE_EVENTS = frozenset(
    {
        "FINALIZE_MOVE",
        "FINALIZE_ADOPTED",
        "ORGANIZE_MOVE",
        "ORGANIZE_RENAME",
        "DUPE_MOVED_FOR_REVIEW",
        "TRIBUTE_QUARANTINED",
        "TRIBUTE_MOVED_FOR_REVIEW",
        "QUARANTINE",
        "DENIED_REINGEST",
        "VARIOUS_ARTISTS_FIXED",
        "ARTIST_CONSOLIDATED",
        "CANONICALIZE",
        "COMPOSER_REFILED",
        "MANUAL_REPAIR",
        # Scripts that move masters (pre-merge review of #182).
        "RELINK_RECOVERED",
        "MIGRATE_TO_ARCHIVE",
    }
)
#: Events that write a master's contents. A database-only event is not a
#: write; a move keeps the file's date (its history is carried, see below).
_WRITE_EVENTS = frozenset(
    {
        "FORGE_TAG",
        "RG_TAGGED",
        "TAGGER_WRITE",
        "STRIP_TRACK",
        "BPM_ANALYZED",
        "IDENTITY_TAGGED",
        "ART_EMBEDDED",
        "ART_UPGRADED",
        "CANONICALIZE",
        "FINALIZE_MOVE",
        "LOUDNESS_TAGS_WRITTEN",
        "MASTER_WRITE_BACKFILLED",
        "BITROT_REPAIRED",  # restored from a backup, tags copied back on
        "ART_REPLACED",  # the 2026-10-06 cover fixes
    }
)
#: How many of the changed masters have their audio re-hashed.
_OUTSIDE_AUDIO_SAMPLE = 20


def _epoch(value: object) -> float | None:
    """A stored time as seconds; a time with no zone is taken as UTC (SQLite's
    datetime('now'))."""
    from datetime import datetime, timezone

    if not value:
        return None
    try:
        t = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.timestamp()


def _changed_outside_musaeus(cfg: MusicConfig, rep: Report) -> None:
    """Masters whose file changed since MUSAEUS last recorded writing them.

    Grey, 2026-10-11: "how could an end user [see this] -- read-only". About
    1,840 masters had their tags changed on 2026-10-09/10 by a tag editor, with
    no MUSAEUS record behind it; finding that took a hand comparison. This is
    that comparison: each master's file date against the latest MUSAEUS write
    on record -- events that write a file (followed across moves) and the
    row's write stamps -- and, for a sample
    of the changed ones, the audio re-hashed against the catalogue, which
    tells "only the tags (or cover) changed" from "the audio changed".

    Read-only. A master with no MUSAEUS record at all is counted as not
    judged, never as changed.
    """
    from collections import Counter
    from datetime import datetime

    conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(archive)")}
        stamps = [c for c in _WRITE_STAMPS if c in cols]
        extra = "".join(f", {c}" for c in stamps)
        rows = conn.execute(
            f"SELECT file_path, audio_hash{extra} FROM archive WHERE status = 'CATALOGUED'"
        ).fetchall()
        events = conn.execute(
            "SELECT event_type, file_path, old_value, new_value, ts FROM events "
            "WHERE file_path IS NOT NULL ORDER BY id"
        ).fetchall()
    finally:
        conn.close()

    # The last time MUSAEUS wrote each file. Only events that write a file
    # count: a database-only event (MB_ARTIST_FOUND, GENRE_FILLED ...) after an
    # outside edit hid it. A move (Organize, Finalize, a refile) keeps the
    # file's date, so its history moves with it to the new path: a file Tagger
    # wrote and Organize then renamed read as changed outside (pre-merge review
    # of #169).
    from .config import AUDIO_EXTENSIONS

    last_write: dict[str, float] = {}
    for etype, fp, old_value, new_value, ts in events:
        if etype in _WRITE_EVENTS:
            t = _epoch(ts)
            if t is not None and t > last_write.get(fp, 0.0):
                last_write[fp] = t
        # A move logged as (old -> new) under the old path (Organize), or under
        # the new path with the old one in old_value (VA fix, dupe moves,
        # consolidate): either way the old path's history goes to the new one.
        if etype not in _MOVE_EVENTS:
            continue
        for src, dst in ((fp, new_value), (old_value, fp)):
            if (
                src
                and dst
                and src != dst
                and Path(str(src)).is_absolute()  # a Windows path starts with its drive, not "/"
                and Path(str(dst)).is_absolute()
                and Path(str(dst)).suffix.lower() in AUDIO_EXTENSIONS
                and src in last_write
            ):
                last_write[dst] = max(last_write.get(dst, 0.0), last_write[src])

    changed: list[tuple[str, float, str | None]] = []
    unjudged = 0
    for r in rows:
        fp = r["file_path"]
        try:
            st = Path(fp).stat()
        except OSError:
            continue  # a missing file is another check's finding
        mtime = st.st_mtime
        touches = [last_write.get(fp)] + [_epoch(r[c]) for c in stamps]
        known = [t for t in touches if t is not None]
        if not known:
            unjudged += 1
            continue
        if mtime > max(known) + _OUTSIDE_SLACK_S:
            changed.append((fp, mtime, r["audio_hash"]))

    note = f"; {unjudged:,} with no MUSAEUS record, not judged" if unjudged else ""
    if not changed:
        rep.add(
            "ok",
            "changed outside MUSAEUS",
            f"none of {len(rows):,} masters changed since MUSAEUS last wrote them{note}",
        )
        return

    days = Counter(datetime.fromtimestamp(m).strftime("%Y-%m-%d") for _, m, _ in changed)
    when = ", ".join(f"{d} {n:,}" for d, n in sorted(days.items())[-5:])

    from .hasher import audio_hash_safe

    step = max(1, len(changed) // _OUTSIDE_AUDIO_SAMPLE)
    sample = sorted(changed)[::step][:_OUTSIDE_AUDIO_SAMPLE]
    audio_changed: list[str] = []
    unreadable = 0
    for fp, _, recorded in sample:
        now, err = audio_hash_safe(Path(fp))
        if err or not now or not recorded:
            unreadable += 1
        elif now != recorded:
            audio_changed.append(fp)
    checked = len(sample) - unreadable
    if audio_changed:
        verdict = (
            f"AUDIO CHANGED on {len(audio_changed)} of {checked} re-checked, "
            f"e.g. {Path(audio_changed[0]).name}"
        )
    elif checked:
        verdict = f"audio identical on all {checked} re-checked (tags or cover only)"
    else:
        verdict = "audio not re-checked (no sampled file could be decoded)"
    rep.add(
        "fail" if audio_changed else "warn",
        "changed outside MUSAEUS",
        f"{len(changed):,} master(s) changed since MUSAEUS last wrote them "
        f"(by day: {when}); {verdict}{note}",
        len(changed),
    )


def _spelling_key(name: str) -> str:
    """What two spellings of one act share (artist_form.act_key)."""
    from .artist_form import act_key

    return act_key(name)


def _one_act_two_spellings(cfg: MusicConfig, rep: Report) -> None:
    """Is one act filed under two spellings? (Grey, 2026-10-11)

    "Jan & Dean" beside "Jan And Dean", "Run-DMC" beside "Run-D.M.C.": one act,
    two artist folders, on the masters and on every edition. Found by hand on
    2026-10-11 (six acts, from canon lines that disagreed on "&" and "and").
    This is that search: the artist folder each catalogued song files under
    (organize.library_artist -- the filing rulings, MusicBrainz, then
    folder_artist), grouped by a spelling that ignores case, accents,
    punctuation, "The" and "&"/"and", and by act family
    (artist_form.act_family_name): "Isham Jones & His Orchestra" beside
    "Isham Jones Orchestra", "Henry Mancini" beside "Henry Mancini & His
    Orchestra", "Royal Philharmonic Concert Orchestra" beside "Royal
    Philharmonic Orchestra". Folders already sharing a person in
    person_folders.tsv are the intended person hierarchy, not a duplicate.
    Read-only. The fix is an artist_canon.tsv or artist_filing.tsv line,
    applied at the next run.
    """
    from collections import defaultdict

    from .artist_form import act_family_name, act_key
    from .filing import load as filing_load
    from .filing import person_for
    from .stages.organize import library_artist

    conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(archive)")}
        mb = "mb_artist_name" if "mb_artist_name" in cols else "NULL"
        # Per song: a song Grey filed in a folder of its own (folder_names.tsv)
        # counts in that folder, not its artist's.
        rows = conn.execute(
            f"SELECT artist, {mb}, audio_hash FROM archive WHERE status = 'CATALOGUED'"
        ).fetchall()
    finally:
        conn.close()
    filing = filing_load(cfg.meta_dir) if getattr(cfg, "meta_dir", None) else {}

    from .stages.organize import folder_spelling

    # As the folder is actually spelled: "Jan And Dean" and "Jan & Dean" are
    # one folder since 2026-10-12, so not "two spellings" (pre-merge review
    # of #192).
    folders: dict[str, int] = defaultdict(int)
    for artist, mb_name, h in rows:
        folders[folder_spelling(library_artist(artist, mb_name, filing, h))] += 1
    groups: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for folder, n in folders.items():
        key = act_key(act_family_name(folder))
        if key:
            groups[key].append((folder, n))
    split = []
    for members in groups.values():
        if len(members) < 2:
            continue
        persons = {person_for(filing, folder) for folder, _ in members}
        if len(persons) == 1 and None not in persons:
            continue  # intended person/act hierarchy, not a duplicate folder
        split.append(sorted(members))
    split.sort()
    if not split:
        rep.add("ok", "one act, two spellings", f"none among {len(folders):,} artist folders")
        return
    shown = "; ".join(" | ".join(f"{f} ({n})" for f, n in g) for g in split[:4])
    more = f"; and {len(split) - 4} more" if len(split) > 4 else ""
    rep.add(
        "warn",
        "one act, two spellings",
        f"{len(split)} act(s) filed under two or more spellings: {shown}{more} -- "
        "an artist_canon.tsv line joins them",
        len(split),
    )


_ARTICLE = ("the ", "a ", "an ")


def _sort_title(path: Path) -> tuple[str, str] | None:
    """(title, sort title) from a master's tags, or None when it has no sort
    title (or cannot be read)."""
    try:
        from mutagen import File as MutagenFile  # type: ignore[import-untyped]

        f = MutagenFile(str(path))
    except Exception:  # noqa: BLE001 -- unreadable is another check's finding
        return None
    if f is None or not f.tags:
        return None
    tags = f.tags
    pairs = (("\xa9nam", "sonm"), ("title", "titlesort"), ("TIT2", "TSOT"))
    for title_key, sort_key in pairs:
        try:
            sort = tags.get(sort_key)
            title = tags.get(title_key)
        except Exception:  # noqa: BLE001 -- a key this format does not take
            continue
        if sort:
            first = lambda v: str(v[0] if isinstance(v, list) else v)  # noqa: E731
            return first(title) if title else "", first(sort)
    return None


def _sort_titles_that_disagree(cfg: MusicConfig, rep: Report) -> None:
    """Masters whose song-title sort name is not their title. (Grey, 2026-10-11)

    iTunes' "CopyNameToSortName" script set every sort title back to the title,
    because a stale one makes a player list the song under another name.
    MUSAEUS never writes a sort title, but one carried in from a source stays
    in the master. A sort title that only drops a leading "The"/"A"/"An" is
    deliberate (iTunes AutoSort) and only counted; any other difference is
    listed with examples, for information (Grey found the live ones fine).
    Read-only: reads every master's tags (about a minute).
    """
    conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
    try:
        paths = [
            r[0] for r in conn.execute("SELECT file_path FROM archive WHERE status='CATALOGUED'")
        ]
    finally:
        conn.close()

    article_only = 0
    differ: list[tuple[str, str, str]] = []
    for fp in paths:
        got = _sort_title(Path(fp))
        if got is None:
            continue
        title, sort = got
        t, so = title.strip().casefold(), sort.strip().casefold()
        if t == so:
            continue
        stripped = next((t[len(a) :] for a in _ARTICLE if t.startswith(a)), t)
        if so == stripped.strip():
            article_only += 1
            continue
        differ.append((Path(fp).name, title, sort))

    note = f"; {article_only:,} drop only a leading The/A/An (normal)" if article_only else ""
    if not differ:
        rep.add("ok", "song sort names", f"none differ from the title{note}")
        return
    shown = "; ".join(f"{t!r} sorts as {so!r}" for _, t, so in differ[:4])
    # Information, not a warning: Grey looked at the 79 on the live library
    # (2026-10-11) and they are fine as they are -- mostly a remaster or a
    # punctuation form of the same title.
    rep.add(
        "ok",
        "song sort names",
        f"{len(differ):,} master(s) sort under another name (for information): {shown}{note}",
        len(differ),
    )
