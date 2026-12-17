#!/usr/bin/env python3
"""
MUSAEUS — GenreValidate Stage

The one piece of ORPHEUS's retired CrewAI agent crew worth carrying over:
its "Genre Validation Specialist", which checked that artist->genre
assignments agreed with MasterLaw.csv. The crew's other two agents (code
reviewer, code fixer) are already covered by ruff, mypy, 636 tests and
CodeRabbit on every PR; this one had no equivalent, and the library had
11,901 genre-tagged files with nothing validating them.

Rebuilt natively rather than ported: the crew needed CrewAI, Mem0, a
qdrant vector store and an OmniRoute LLM router, none of which still
exist here, and none of which a table lookup requires.

Three jobs, kept deliberately separate because they carry different risk:

  FILL  -- the row has no genre. MasterLaw is asked first; when the law
           has no opinion, another catalogued track by the same lead artist can
           supply the genre if its evidence is clear. Additive, nothing is
           overwritten, so this runs by default. 881 rows on the live
           library at build time.

  CORRECT -- the row has a genre that disagrees with MasterLaw AND no ruling
           has been recorded (genre_ruled_at IS NULL). ScholarStage writes
           source tags verbatim and never consults MasterLaw, so a fresh
           row's genre is whatever iTunes or the rip said -- an opinion, not
           a decision. MasterLaw wins over an unreviewed source tag.
           Logged as GENRE_CORRECTED_FROM_LAW. NOT stamped as a ruling: a
           genre the law set follows the law, so a later MasterLaw change
           reaches it (Grey, 2026-10-11: only genres Grey chose by hand are
           frozen; review of slice B, finding 4 -- stamping froze them, and
           MasterLaw changes stopped reaching them: Jigsaw stayed Rock with
           the law at Pop). MasterLaw's own credit lines follow their lead
           artist since 2026-10-11 (Grey's 10-06 one-genre-per-artist), so
           what the law says is what Grey decided.

  FLAG  -- the row has a genre that disagrees with MasterLaw AND a ruling
           IS recorded (genre_ruled_at IS NOT NULL). The owner has seen this
           conflict and chosen a side. REPORT ONLY. Never auto-corrected.

Separator note: the library stores "Disco-Electronic" where MasterLaw
says "Disco/Electronic", because Sanitize strips "/" for filesystem
safety. GenreLaw._norm folds that difference. Skipping it reports ~1,000
conflicts that are pure formatting.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ..artist_form import folder_artist
from ..canon.genre_law import GenreLaw
from ..context import RunContext, StageResult, elision
from ..db import ensure_columns
from ..genre_evidence import ArtistEvidence, build_source_index, evidence_for, format_evidence
from ..rows import row_value
from .base import BaseStage

logger = logging.getLogger(__name__)

_COMMIT_EVERY = 200


class GenreValidateStage(BaseStage):
    """Validate library genres against the artist->genre law."""

    @classmethod
    def plan_candidates(cls, conn, cfg) -> tuple[int, str]:
        """Rows this stage would act on. Read-only; see planner.py."""
        actions, description = cls.plan_actions(conn, cfg)
        return len(actions), description

    @classmethod
    def plan_actions(cls, conn, cfg) -> tuple[list[dict[str, str]], str]:
        """List every row this stage would change, with its evidence.

        Read-only. The planner calls this for `genre-validate --dry-run` so
        the owner can see the rows and the reason before anything is written.
        """
        meta_dir = getattr(cfg, "meta_dir", None)
        if meta_dir is None:
            return [], "no MetaData directory; cannot preview genre changes"
        ctx = SimpleNamespace(config=SimpleNamespace(meta_dir=Path(meta_dir)))
        law = cls._law(ctx)
        if not len(law):
            return [], "no MasterLaw.csv in MetaData -- nothing to validate against"
        allowed = cls._allowed_vocabulary(ctx)
        canon = cls._canon(ctx)
        rows = cls._rows(conn, order="rowid").fetchall()
        decisions = cls._decide_all(rows, law, allowed, canon)
        actions: list[dict[str, str]] = []
        same_artist = 0
        conflicts: list[tuple[Any, ArtistEvidence]] = []
        for row, kind, new, via, evidence in decisions:
            if kind == "blank_unknown" and evidence is not None:
                conflicts.append((row, evidence))
            if kind not in cls._WRITES:
                continue
            assert new is not None
            artist = str(row_value(row, "artist") or "").strip()
            title = str(row_value(row, "title") or "").strip()
            fp = row_value(row, "file_path", f"rowid {row_value(row, 'rid')}")
            old = str(row_value(row, "genre") or "").strip()
            label = repr(artist) if not title else f"{artist!r} — {title!r}"
            if kind == "fill_sibling":
                same_artist += 1
                action = "fill blank genre from the same lead artist"
                reason = f"{label}; {format_evidence(evidence)}"
            elif kind in ("fill", "fill_lead"):
                action = "fill blank genre"
                reason = f"{label}; MasterLaw says {new!r}" + (
                    f" via lead artist {via!r}" if via else ""
                )
            elif kind == "illegal_fixed":
                action = "replace unlisted genre"
                reason = f"{label}; {old!r} is not in Genre_Allowed.txt; {new!r}"
            else:  # law_wins
                action = "correct genre from MasterLaw"
                reason = f"{label}; no ruling; {old!r} -> {new!r}"
            actions.append(
                {
                    "action": action,
                    "source": fp,
                    "destination": new,
                    "reason": reason,
                }
            )
        if actions:
            description = (
                f"{len(actions)} row(s) would change genre; {same_artist} would take "
                "the genre from another catalogued track by the same lead artist "
                "(read-only preview)"
            )
        else:
            description = (
                "no genre changes on current DB (MasterLaw and same-lead-artist "
                "catalogued evidence checked)"
            )
        if conflicts:
            shown = "; ".join(
                f"{row_value(row, 'file_path') or 'row ' + str(row_value(row, 'rid'))}: "
                f"{format_evidence(ev)}"
                for row, ev in conflicts[:5]
            )
            more = f"; +{len(conflicts) - 5} more" if len(conflicts) > 5 else ""
            description += (
                f"; {len(conflicts)} blank row(s) left alone by conflicting "
                f"same-lead-artist evidence: {shown}{more}"
            )
        return actions, description

    NAME = "genre-validate"
    #: The planner lists every action for this stage: blanks are a short list,
    #: and the owner asked to see every row before a write.
    PREVIEW_ALL_ACTIONS = True

    #: Artists whose multi-genre state _check deliberately left alone this
    #: run, so verify_effect can tell a pending ruling from a partial write.
    #: Class-level default so verify_effect never raises on a path that never
    #: reached _check (_consolidate, or an early return when MasterLaw is absent).
    _conflict_artists: frozenset[str] = frozenset()
    #: The genre values _check wrote this run.
    _written_genres: frozenset[str] = frozenset()
    #: Set by _consolidate to the artists it left alone on a tie; None when
    #: the run was the ordinary check, so verify_effect knows which job ran.
    _tie_artists: frozenset[str] | None = None

    #: The outcomes of _decide that write a row.
    _WRITES = frozenset({"fill", "fill_lead", "fill_sibling", "illegal_fixed", "law_wins"})

    def verify_effect(self, ctx: RunContext, result: StageResult) -> list[str]:
        """Confirm the run did what it set out to do -- and only judge that.

        The check before 2026-10-11 judged the whole library against
        MasterLaw's genre set: any genre no MasterLaw line uses failed it,
        even one this stage deliberately keeps (a Genre_Allowed genre for an
        act the law does not know, or a stamped ruling). Since #166 a failed
        check fails the run, so 'Classic Rock' on twenty John Lennon masters
        stopped Act 1 on a run that had written every row correctly
        (Grey's code review, 2026-10-11, finding 1).

        Two things are now failures, both about this run's own writes:

          * a row the stage's own rules still want to change. The rules are
            run again over the library (_decide, the same function _check
            used), so a partial write -- 900 rows consolidated and 3 missed
            -- or a write that never landed is found, while a genre the rules
            leave alone on purpose never is;
          * a genre written this run that Genre_Allowed.txt does not list.

        What the library holds beyond that -- two genres under one artist
        for a recorded reason, genres outside the vocabulary that the stage
        could not resolve, case variants -- is reported in the notes.
        """
        if self._tie_artists is not None:
            return self._verify_consolidate(ctx, result)

        problems: list[str] = []
        allowed = self._allowed_vocabulary(ctx)
        if allowed:
            off = sorted(self._written_genres - allowed, key=str.lower)
            if off:
                problems.append(
                    f"{len(off)} genre(s) written this run are absent from "
                    "Genre_Allowed.txt: " + ", ".join(repr(g) for g in off[:5])
                )

        law = self._law(ctx)
        canon = self._canon(ctx)
        rows = self._rows(ctx.conn, order="rowid").fetchall()
        decisions = self._decide_all(rows, law, allowed, canon)
        left = []
        for row, kind, new, _via, _evidence in decisions:
            if kind in self._WRITES:
                left.append((row["artist"], row["genre"], new))
        if left:
            # Items are repr'd, not joined raw: a genre VALUE can itself
            # contain ", " -- the live library held one called 'Pop, Rock'
            # across 72 tracks -- so a bare join renders one item as two.
            names = ", ".join(f"{a} ({g!r} -> {n!r})" for a, g, n in left[:3])
            problems.append(
                f"{len(left)} row(s) still need the change genre-validate made "
                f"{result.files_changed} change(s) to bring about: {names}"
            )

        self._library_notes(ctx, result, law, allowed)
        return problems

    def _verify_consolidate(self, ctx: RunContext, result: StageResult) -> list[str]:
        """--consolidate's rule: one genre per artist, ties aside.

        One genre per artist (never per song) is Grey's standing rule, and
        it is the one a partial write breaks most quietly: consolidating 900
        rows and missing 3 leaves an artist straddling two genres, which no
        count in the result would reveal. Checked with a GROUP BY rather than
        by re-reading what was written, so a no-op cannot pass. A tie is left
        alone on purpose, so it is not a failure.
        """
        problems: list[str] = []
        ties = self._tie_artists or frozenset()
        multi = [r for r in self._multi_genre_artists(ctx.conn) if r["artist"] not in ties]
        if multi:
            names = ", ".join(f"{r['artist']} ({r['n']})" for r in multi[:3])
            problems.append(
                f"{len(multi)} artist(s) still carry more than one genre after "
                f"genre-validate --consolidate claimed {result.files_changed} "
                f"change(s): {names}"
            )
        # A majority winner is whatever the library mostly said, which can be
        # a genre the vocabulary does not list ('Pop, Rock'): this run's own
        # write, so a failure, as in the ordinary check.
        allowed = self._allowed_vocabulary(ctx)
        if allowed:
            off = sorted(self._written_genres - allowed, key=str.lower)
            if off:
                problems.append(
                    f"{len(off)} genre(s) written this run are absent from "
                    "Genre_Allowed.txt: " + ", ".join(repr(g) for g in off[:5])
                )
        law = self._law(ctx)
        rows = self._rows(ctx.conn, order="rowid").fetchall()
        index = build_source_index(rows, allowed)
        pending = []
        for row in rows:
            if (row["genre"] or "").strip():
                continue
            artist = (row["artist"] or "").strip()
            if not artist:
                continue
            verdict = law.genre_for(artist)
            if not verdict:
                rid = int(row_value(row, "rid")) if row_value(row, "rid") is not None else None
                ev = evidence_for(artist, row["mb_artist_name"], index, rid=rid)
                if ev is not None and ev.genre and (not allowed or ev.genre in allowed):
                    verdict = ev.genre
            if verdict:
                pending.append((row["file_path"], verdict))
        if pending:
            names = ", ".join(f"{fp} (None -> {g!r})" for fp, g in pending[:3])
            problems.append(
                f"{len(pending)} blank row(s) still need a genre after "
                f"genre-validate --consolidate claimed {result.files_changed} "
                f"change(s): {names}"
            )
        self._library_notes(ctx, result, law, allowed)
        return problems

    @staticmethod
    def _multi_genre_artists(conn) -> list:
        return list(
            conn.execute(
                "SELECT artist, COUNT(DISTINCT genre) AS n FROM archive "
                "WHERE status='CATALOGUED' AND genre IS NOT NULL AND trim(genre)!='' "
                "GROUP BY artist HAVING n > 1 ORDER BY n DESC"
            ).fetchall()
        )

    def _library_notes(self, ctx: RunContext, result: StageResult, law, allowed) -> None:
        """What the library holds that this run did not cause. Notes only."""
        multi = self._multi_genre_artists(ctx.conn)
        # An artist can straddle two genres for two unlike reasons: a ruled
        # conflict (the owner's genre disagrees with the law on some files and
        # genre_ruled_at is set -- the ruling IS the decision), or a state
        # the law has no say over (an act MasterLaw does not know). Neither is
        # this run's doing; a partial write is caught by verify_effect above.
        pending = [r for r in multi if r["artist"] in self._conflict_artists]
        other = [r for r in multi if r["artist"] not in self._conflict_artists]
        if pending:
            names = ", ".join(f"{r['artist']} ({r['n']})" for r in pending[:3])
            result.notes.append(
                f"  {len(pending)} artist(s) straddle two genres because a "
                f"library-vs-law conflict has a ruling -- not a stage failure: {names}"
            )
        if other:
            names = ", ".join(f"{r['artist']} ({r['n']})" for r in other[:3])
            result.notes.append(
                f"  {len(other)} artist(s) carry more than one genre that the law "
                f"has no say over -- not a stage failure: {names}"
            )

        in_use = [
            r["genre"]
            for r in ctx.conn.execute(
                "SELECT DISTINCT genre FROM archive WHERE status='CATALOGUED' "
                "AND genre IS NOT NULL AND trim(genre)!=''"
            )
        ]
        # Genre_Allowed.txt, not MasterLaw's own values: GenreLaw.genres is
        # derived from MasterLaw, so any value that reaches the law becomes
        # vocabulary and permits() blesses it for ever. Measured 2026-08-24:
        # "Electronic/Dance" (64 tracks) and "Classic Rock" (11) sat in the
        # library under that blessing. The hand-written file can disagree.
        if allowed:
            unlisted = sorted(set(in_use) - allowed, key=str.lower)
            if unlisted:
                result.notes.append(
                    f"  {len(unlisted)} genre(s) in use but absent from "
                    "Genre_Allowed.txt: " + ", ".join(repr(g) for g in unlisted[:5])
                )
        # permits() is forgiving, so a stored "pop" passes where the law
        # spells "Pop" -- found 2026-08-23 on one track (Gwen Stefani,
        # "Hollaback Girl") that sat through several clean audits.
        if len(law):
            variants = [g for g in in_use if g not in law.genres and law.permits(g)]
            if variants:
                result.notes.append(
                    f"  {len(variants)} genre(s) legal but not spelled canonically: "
                    + ", ".join(repr(v) for v in variants[:5])
                )

    @staticmethod
    def _law(ctx: RunContext | SimpleNamespace) -> GenreLaw:
        return GenreLaw(ctx.config.meta_dir / "MasterLaw.csv")

    @staticmethod
    def _canon(ctx: RunContext | SimpleNamespace):
        """GenreCanon, or None when the vault has no canon files."""
        if getattr(ctx, "config", None) is None:
            return None
        from ..canon.genre import GenreCanon

        allowed = ctx.config.meta_dir / "Genre_Allowed.txt"
        mapping = ctx.config.meta_dir / "Genre_Canonical_Map.txt"
        if not allowed.exists():
            return None
        return GenreCanon(allowed, mapping)

    @staticmethod
    def _allowed_vocabulary(ctx: RunContext | SimpleNamespace) -> set[str]:
        """The vocabulary from Genre_Allowed.txt, or empty if absent.

        This is the only genre check in the project that is not
        self-certifying. `GenreLaw.genres` is `set(self._map.values())` --
        derived from MasterLaw's own contents -- so any value that reaches
        the law becomes vocabulary and `permits()` returns True for it
        forever. `Genre_Allowed.txt` is written by hand and is the file
        GenreCanon actually enforces, so it can disagree with the library,
        which is exactly what makes it worth checking.
        """
        # A context without config (unit tests stubbing the law) has no vault
        # to read a vocabulary from, and an empty set correctly disables the
        # check rather than reporting every genre as unlisted.
        if getattr(ctx, "config", None) is None:
            return set()
        path = ctx.config.meta_dir / "Genre_Allowed.txt"
        if not path.exists():
            return set()
        with open(path, encoding="utf-8") as fh:
            return {ln.strip() for ln in fh if ln.strip() and not ln.startswith("#")}

    def validate(self, ctx: RunContext) -> None:
        law = self._law(ctx)
        logger.info("[genre-validate] MasterLaw knows %d artist(s)", len(law))

    @staticmethod
    def _rows(conn, order: str = "artist, album, track"):
        """The catalogued rows _decide reads, in *order*."""
        cols = {r[1] for r in conn.execute("PRAGMA table_info(archive)")}
        # genre_ruled_at is added by this stage's first real run, and
        # mb_artist_name by enrichment, so either can be absent. folder_artist
        # uses mb_artist_name to keep a credit that MusicBrainz knows as ONE
        # artist whole. title is optional in old test fixtures; the planner
        # uses it only for readable evidence.
        ruled_col = "genre_ruled_at" if "genre_ruled_at" in cols else "NULL AS genre_ruled_at"
        mb_col = "mb_artist_name" if "mb_artist_name" in cols else "NULL AS mb_artist_name"
        title_col = "title" if "title" in cols else "NULL AS title"
        return conn.execute(
            f"SELECT rowid AS rid, file_path, artist, {title_col}, genre, {ruled_col}, {mb_col} "
            f"FROM archive WHERE status='CATALOGUED' ORDER BY {order}"
        )

    @classmethod
    def _decide_all(
        cls, rows, law: GenreLaw, allowed: set[str], canon
    ) -> list[tuple[Any, str, str | None, str | None, ArtistEvidence | None]]:
        """Decisions for every row, with projected same-lead-artist evidence.

        The first pass applies MasterLaw and GenreCanon alone. Each row's
        effective genre after that pass builds the same-lead-artist source index,
        so a genre fixed by this run can fill a blank sibling in the same
        run and the self-check reaches the same answer. Only blank rows with
        no law opinion need the evidence lookup.
        """
        projected: list[dict] = []
        base: list[tuple[Any, str, str | None, str | None]] = []
        for row in rows:
            kind, new, via = cls._decide(row, law, allowed, canon)
            raw = str(row_value(row, "genre") or "").strip()
            effective = new if kind in cls._WRITES and new is not None else raw
            projected.append(
                {
                    "rid": row_value(row, "rid"),
                    "file_path": row_value(row, "file_path"),
                    "artist": row_value(row, "artist"),
                    "title": row_value(row, "title"),
                    "genre": effective,
                    "mb_artist_name": row_value(row, "mb_artist_name"),
                }
            )
            base.append((row, kind, new, via))
        index = build_source_index(projected, allowed)
        decisions: list[tuple[Any, str, str | None, str | None, ArtistEvidence | None]] = []
        for row, kind, new, via in base:
            evidence = None
            if kind == "blank_unknown":
                artist = str(row_value(row, "artist") or "").strip()
                rid_raw = row_value(row, "rid")
                try:
                    rid = int(rid_raw) if rid_raw is not None else None
                except (TypeError, ValueError):
                    rid = None
                evidence = evidence_for(artist, row_value(row, "mb_artist_name"), index, rid=rid)
                if (
                    evidence is not None
                    and evidence.genre is not None
                    and (not allowed or evidence.genre in allowed)
                ):
                    kind, new = "fill_sibling", evidence.genre
            decisions.append((row, kind, new, via, evidence))
        return decisions

    @staticmethod
    def _decide(row, law: GenreLaw, allowed: set[str], canon) -> tuple[str, str | None, str | None]:
        """What this stage does with one row: (outcome, genre, lead artist).

        The outcomes that write are in _WRITES; the genre is the value
        written (or, for "conflict" and "law_outside", the law's). The lead
        artist is set when the law's genre came through it. One function for
        _check and verify_effect, so the check judges by the stage's rules.
        """
        artist = (row["artist"] or "").strip()
        genre = (row["genre"] or "").strip()
        law_genre = law.genre_for(artist)

        # An ABSENT genre is settled here, BEFORE the vocabulary test.
        #
        # '' is not in the vocabulary either, so the test below cannot
        # tell "no genre" from "a genre we retired". Until 2026-09-07 it
        # did not try: every blank fell into the outside-the-vocabulary
        # branch, was filled from the law there, and was counted as
        # `illegal_fixed`. That made the `if not genre:` block below
        # unreachable in any vault that has a Genre_Allowed.txt, which is
        # all of them.
        #
        # The stage then reported "filled empty genre: 0" in the same
        # breath as filling 13, set files_changed = 0 while changing 13
        # rows, and logged GENRE_OUTSIDE_VOCABULARY with old_value='' and
        # the note "'' is not in Genre_Allowed.txt". So the count was
        # wrong, the change count was wrong, and the audit trail said the
        # wrong thing had happened -- a reader grepping GENRE_FILLED
        # would have found nothing at all.
        #
        # A missing genre is missing. It is not an illegal value.
        if not genre:
            # A credit with no ruling of its own -- "Phil Collins, Marilyn
            # Martin", "Gorillaz feat. Bobby Womack" -- takes its lead
            # artist's (Grey, 2026-09-25). The lead is the artist the track
            # FILES under, so the genre and the folder agree about whose
            # track it is; and folder_artist is what keeps a band like
            # Earth, Wind & Fire whole rather than reading it as Earth.
            # Only an EMPTY genre is filled this way, and only when the
            # full credit has no ruling: the exact credit always wins.
            via = None
            if law_genre is None:
                lead = folder_artist(artist, row["mb_artist_name"])
                if lead and lead != artist:
                    law_genre = law.genre_for(lead)
                    via = lead if law_genre else None
            if law_genre is None:
                # No genre AND no law entry. _decide_all looks for another
                # catalogued track by the same lead artist; without clear evidence
                # this needs a ruling from the owner, and is counted
                # separately from a retired genre walking back in.
                return "blank_unknown", None, None
            if allowed and law_genre not in allowed:
                # The law itself holds a genre the vocabulary does not list.
                # Writing it would put an unlisted genre into the library
                # (and the next run would then "correct" its own fill), so
                # MasterLaw is reported for fixing instead.
                return "law_outside", law_genre, via
            return ("fill_lead" if via else "fill"), law_genre, via

        # A genre outside the closed vocabulary is not a disagreement --
        # it is not a genre. Library-vs-law conflicts stay report-only
        # because the library holds the owner's decision (section 4.19),
        # but there is no decision to protect in a value the vocabulary
        # does not contain, and leaving it means a retired genre walks
        # back in on the next ingest.
        #
        # Measured 2026-08-25 on a five-file test batch: "Pop, Rock" --
        # drained to zero and retired the day before -- returned on the
        # very first new file, because ScholarStage writes the file's own
        # genre tag verbatim and never consults GenreCanon. This stage
        # ran and left it, because it only ever filled EMPTY genres.
        if allowed and genre not in allowed:
            # A credit with no ruling of its own takes its lead artist's here
            # too (Grey, 2026-10-06, below). Asking only the full credit sent
            # "Some Lead, Friend" tagged 'pop' to the map ('Pop') on one run
            # and to the lead's 'Rock' on the next -- two writes for one
            # decision, and the self-check, which runs these rules again,
            # failed the first run (pre-merge review of #178).
            if law_genre is None:
                lead = folder_artist(artist, row["mb_artist_name"])
                if lead and lead != artist:
                    law_genre = law.genre_for(lead)
            replacement = law_genre if law_genre in allowed else None
            if replacement is None:
                resolved = canon.resolve(genre) if canon else None
                replacement = resolved if resolved in allowed else None
            if replacement:
                return "illegal_fixed", replacement, None
            return "illegal_stuck", None, None

        # A credit with no ruling of its own takes its lead artist's even
        # when it arrived WITH a genre (Grey, 2026-10-06: "one genre per
        # artist"). Only empty genres were filled from the lead, so
        # "Stevie Ray Vaughan & Double Trouble" kept its source tag
        # "Southern Rock" for ever while Stevie Ray Vaughan is Blues --
        # 23 songs under a second genre, and 10 artists split in all.
        via_lead = None
        if law_genre is None:
            lead = folder_artist(artist, row["mb_artist_name"])
            if lead and lead != artist:
                law_genre = law.genre_for(lead)
                via_lead = lead if law_genre else None
        if law_genre is None:
            return "unknown", None, None

        if law.agrees(via_lead or artist, genre):
            return "agreed", None, via_lead
        if not (row["genre_ruled_at"] or "").strip() and allowed and law_genre in allowed:
            # NO RULING RECORDED -- there is no owner decision to protect.
            #
            # Report-only exists because "the library holds the owner's
            # decision" (section 4.19). That is true of a file the owner
            # has reviewed. It is NOT true of a file ingested ten minutes
            # ago: ScholarStage writes the embedded genre tag verbatim and
            # never consults MasterLaw, so a fresh row's genre is whatever
            # the source said -- an opinion, not a ruling.
            #
            # Treating that as a decision made every new arrival a
            # permanent conflict resolvable by nobody.
            #
            # Gated on the law's target being IN the vocabulary, and on a
            # vocabulary existing. Always validate a mapped result against
            # the current Genre_Allowed.txt, never against the map alone,
            # because a map target can itself be stale. With no vocabulary
            # file this falls back to report-only rather than writing a
            # value nothing can check.
            return "law_wins", law_genre, via_lead
        # A RULING EXISTS (genre_ruled_at is set), or no vocabulary is
        # loaded to validate the law's target against. Report only --
        # the owner has seen this conflict and chosen a side.
        return "conflict", law_genre, via_lead

    def _check(self, ctx: RunContext, dry_run: bool) -> StageResult:
        result = self._make_result(dry_run=dry_run)
        law = self._law(ctx)

        if not len(law):
            result.notes.append("no MasterLaw.csv in MetaData -- nothing to validate against")
            ctx.record_stage(result)
            return result

        # genre_ruled_at distinguishes a genre the owner decided from a genre
        # a source happened to tag. Without it the report-only rule protects
        # rulings that do not exist -- ScholarStage writes source tags verbatim
        # and never sets any ruling marker, so every fresh row looked like a
        # human decision. Added lazily so a vault that never ran this stage
        # before never grows the column until the first real run.
        if not dry_run:
            ensure_columns(ctx.conn, (("genre_ruled_at", "TEXT"),))

        rows = self._rows(ctx.conn).fetchall()
        result.files_processed = len(rows)

        filled = conflicts = unknown = agreed = illegal_fixed = law_wins = 0
        filled_lead = filled_sibling = 0
        blank_unknown = 0
        illegal_stuck: dict[str, int] = {}
        law_outside: dict[str, int] = {}
        written: set[str] = set()
        allowed = self._allowed_vocabulary(ctx)
        canon = self._canon(ctx)
        decisions = self._decide_all(rows, law, allowed, canon)
        sibling_notes: list[str] = []
        sibling_conflicts: list[str] = []
        verb_fill = "would fill" if dry_run else "filled"
        # Keyed by (artist, library genre, law genre), not per file. A
        # conflict is a property of the ARTIST: the first run printed the
        # same "Ac-dc: 'Rock' vs law 'Hard Rock'" line 25 times and filled
        # the report with nothing, because AC/DC has 78 tracks. Grouping
        # turns 375 file-level conflicts into the handful of actual
        # decisions there are to make.
        conflict_groups: dict[tuple[str, str, str], int] = {}

        for i, (row, kind, new, via, evidence) in enumerate(decisions, 1):
            artist = (row["artist"] or "").strip()
            genre = (row["genre"] or "").strip()

            if kind == "blank_unknown":
                blank_unknown += 1
                if evidence is not None:
                    sibling_conflicts.append(
                        f"  same-lead-artist evidence left blank: {row['file_path']}  "
                        f"[{format_evidence(evidence)}]"
                    )
            elif kind == "law_outside":
                assert new is not None
                law_outside[new] = law_outside.get(new, 0) + 1
            elif kind == "illegal_stuck":
                illegal_stuck[genre] = illegal_stuck.get(genre, 0) + 1
            elif kind == "unknown":
                unknown += 1
            elif kind == "agreed":
                agreed += 1
            elif kind == "conflict":
                conflicts += 1
                assert new is not None
                key = (artist, genre, new)
                conflict_groups[key] = conflict_groups.get(key, 0) + 1
            elif kind in ("fill", "fill_lead"):
                if via:
                    filled_lead += 1
                else:
                    filled += 1
            elif kind == "fill_sibling":
                filled_sibling += 1
                sibling_notes.append(
                    f"  {verb_fill} from another catalogued track by the same lead artist: "
                    f"{row['file_path']} -> {new!r}  [{format_evidence(evidence)}]"
                )
            elif kind == "illegal_fixed":
                illegal_fixed += 1
            elif kind == "law_wins":
                law_wins += 1

            if kind in self._WRITES and not dry_run:
                assert new is not None
                # None of these writes is a ruling, so none is marked as one:
                # a genre the law set follows the law, and a later MasterLaw
                # change must reach it (Grey, 2026-10-11; review of slice B,
                # finding 4).
                if kind == "law_wins":
                    sql = "UPDATE archive SET genre = ? WHERE rowid = ?"
                else:
                    # A blank or an unlisted genre is not a ruling to keep, so
                    # a stamp on it goes: left, it froze the law's genre written
                    # here against every later MasterLaw change (pre-merge
                    # review of #180).
                    sql = "UPDATE archive SET genre = ?, genre_ruled_at = NULL WHERE rowid = ?"
                ctx.conn.execute(sql, (new, row["rid"]))
                written.add(new)
                if kind in ("fill", "fill_lead"):
                    ctx.log_event(
                        "GENRE_FILLED",
                        file_path=row["file_path"],
                        stage=self.NAME,
                        new_value=new,
                        note=(
                            f"empty genre filled from MasterLaw via the lead artist ({via} of {artist})"
                            if via
                            else f"empty genre filled from MasterLaw ({artist})"
                        ),
                    )
                elif kind == "fill_sibling":
                    ctx.log_event(
                        "GENRE_FILLED",
                        file_path=row["file_path"],
                        stage=self.NAME,
                        new_value=new,
                        note=(
                            "empty genre filled from another catalogued track by the "
                            f"same lead artist: {format_evidence(evidence)}"
                        ),
                    )
                elif kind == "illegal_fixed":
                    ctx.log_event(
                        "GENRE_OUTSIDE_VOCABULARY",
                        file_path=row["file_path"],
                        old_value=genre,
                        new_value=new,
                        stage=self.NAME,
                        note=f"{genre!r} is not in Genre_Allowed.txt ({artist})",
                    )
                else:
                    ctx.log_event(
                        "GENRE_CORRECTED_FROM_LAW",
                        file_path=row["file_path"],
                        old_value=genre,
                        new_value=new,
                        stage=self.NAME,
                        note=(
                            f"no ruling recorded for {artist!r}; source tag "
                            f"{genre!r} corrected to MasterLaw {new!r}"
                            f"{f' via the lead artist {via!r}' if via else ''}. "
                            "TaggerStage must write the tag before Scholar "
                            "reads this file again, or the upsert restores it."
                        ),
                    )

            if not dry_run and i % _COMMIT_EVERY == 0:
                ctx.conn.commit()

        if not dry_run:
            ctx.conn.commit()

        # Remembered for verify_effect, which must distinguish an artist left
        # alone on purpose (owner ruling exists) from one left alone by a
        # partial write (which is the actual defect verify_effect exists to catch).
        self._conflict_artists = frozenset(artist for (artist, _h, _l) in conflict_groups)
        self._written_genres = frozenset(written)
        self._tie_artists = None

        # All write branches count toward files_changed so verify_effect
        # quotes back a number that reflects what actually happened on disk.
        result.files_changed = filled + filled_lead + filled_sibling + illegal_fixed + law_wins
        verb = "would fill" if dry_run else "filled"
        result.notes.append(f"MasterLaw artists: {len(law)}")
        result.notes.append(f"  genre agrees:            {agreed}")
        result.notes.append(f"  {verb} empty genre:       {filled}")
        if filled_lead:
            result.notes.append(
                f"  {verb} from the lead artist: {filled_lead}  "
                "(duets and credits with no ruling of their own)"
            )
        if filled_sibling:
            result.notes.append(
                f"  {verb} from another catalogued track by the same lead artist: "
                f"{filled_sibling}  (same-lead-artist catalogued evidence)"
            )
            result.notes.extend(sibling_notes[:40])
            if len(sibling_notes) > 40:
                result.notes.append(f"  {elision(len(sibling_notes) - 40, unit='row(s)')}")
        result.notes.append(f"  artist unknown to law:   {unknown}")
        if blank_unknown:
            result.notes.append(
                f"  no genre, artist not in the law: {blank_unknown}  (needs a ruling)"
            )
        if sibling_conflicts:
            result.notes.append(
                f"  same-lead-artist evidence conflicts, left blank: {len(sibling_conflicts)}"
            )
            result.notes.extend(sibling_conflicts[:40])
            if len(sibling_conflicts) > 40:
                result.notes.append(f"  {elision(len(sibling_conflicts) - 40, unit='row(s)')}")
        verb2 = "would correct" if dry_run else "corrected"
        result.notes.append(f"  {verb2} genre outside the vocabulary: {illegal_fixed}")
        if law_wins:
            verb3 = "would correct" if dry_run else "corrected"
            result.notes.append(
                f"  {verb3} to law (no ruling recorded): {law_wins}  (source tag, not a decision)"
            )
        if illegal_stuck:
            result.notes.append("  OUTSIDE THE VOCABULARY and unresolvable -- these need a ruling:")
            for g, n in sorted(illegal_stuck.items(), key=lambda kv: -kv[1]):
                result.notes.append(f"    {g!r}  ({n} file{'s' if n != 1 else ''})")
        if law_outside:
            result.notes.append(
                "  MasterLaw's genre is not in Genre_Allowed.txt, so these blanks "
                "were left empty -- fix MasterLaw or the vocabulary:"
            )
            for g, n in sorted(law_outside.items(), key=lambda kv: -kv[1]):
                result.notes.append(f"    {g!r}  ({n} file{'s' if n != 1 else ''})")
        result.notes.append(
            f"  CONFLICTS (report only, ruling exists): {conflicts} file(s) "
            f"across {len(conflict_groups)} artist(s)"
        )
        if conflict_groups:
            result.notes.append("  decisions to make (most files first):")
            ranked = sorted(conflict_groups.items(), key=lambda kv: (-kv[1], kv[0][0]))
            for (artist, have, law_says), n in ranked[:40]:
                result.notes.append(
                    f"    {artist}: {have!r} vs law {law_says!r}  ({n} file{'s' if n != 1 else ''})"
                )
            if len(ranked) > 40:
                result.notes.append(f"    {elision(len(ranked) - 40, unit='artist(s)')}")

        ctx.record_stage(result)
        return result

    def _consolidate(self, ctx: RunContext) -> StageResult:
        """Enforce one genre per ARTIST, not per song.

        Grey's rule, 2026-08-21: genre belongs to the artist. A library
        where Bob Dylan is 84 tracks of "Rock" and 24 of "Folk Rock" is
        not richer for the distinction, it is just harder to browse -- and
        browsing by artist is how this library is actually used.

        Which genre wins, in order:
          1. MasterLaw, where it has an opinion. It is the curated
             authority and the whole point of having one.
          2. Otherwise the artist's dominant genre by file count. Not a
             guess so much as a reading of what the library already
             mostly says -- Rolling Stones at 114 Rock against 2 Blues
             was never really two genres.

        Ties are left ALONE rather than broken arbitrarily: a genuine
        50/50 split is a decision, and this should not invent one.
        """
        result = self._make_result(dry_run=False)
        law = self._law(ctx)

        counts: dict[str, dict[str, int]] = {}
        for row in ctx.conn.execute(
            "SELECT artist, genre, COUNT(*) AS n FROM archive "
            "WHERE status='CATALOGUED' AND genre IS NOT NULL AND trim(genre) != '' "
            "GROUP BY artist, genre"
        ):
            counts.setdefault(row["artist"], {})[row["genre"]] = row["n"]

        by_law = by_majority = ties = changed = 0
        tie_artists: set[str] = set()
        written: set[str] = set()
        for artist, genres in counts.items():
            if len(genres) < 2:
                continue

            winner = law.genre_for(artist)
            if winner:
                by_law += 1
            else:
                ranked = sorted(genres.items(), key=lambda kv: -kv[1])
                if len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
                    ties += 1
                    tie_artists.add(artist)
                    result.notes.append(
                        f"  TIE, left alone: {artist} " + ", ".join(f"{g}:{n}" for g, n in ranked)
                    )
                    continue
                winner = ranked[0][0]
                by_majority += 1

            cur = ctx.conn.execute(
                "UPDATE archive SET genre = ? WHERE status='CATALOGUED' "
                "AND artist = ? AND genre IS NOT ?",
                (winner, artist, winner),
            )
            changed += cur.rowcount
            if cur.rowcount:
                written.add(winner)

        # A blank genre is not a disagreement, so the loop above never sees
        # it: `counts` is built only from rows that already HAVE a genre, and
        # the artists it does see are filtered to len(genres) >= 2. So an
        # artist with nothing at all was skipped twice over, while MasterLaw
        # held the answer the whole time -- 33 catalogued tracks on
        # 2026-09-05, among them Gladys Knight (13, R&B/Funk/Soul), Billie
        # Holiday (3, Jazz), Bing Crosby and Dire Straits.
        #
        # MasterLaw fills a blank first. When the law has no opinion, an
        # unambiguous same-lead-artist catalogued genre fills it instead; a split
        # among the siblings is left alone because choosing a side would be a
        # guess.
        by_law_blank = 0
        for row in ctx.conn.execute(
            "SELECT DISTINCT artist FROM archive "
            " WHERE status='CATALOGUED' AND artist IS NOT NULL AND trim(artist) != '' "
            "   AND (genre IS NULL OR trim(genre) = '')"
        ).fetchall():
            artist = row["artist"]
            verdict = law.genre_for(artist)
            if not verdict:
                continue
            cur = ctx.conn.execute(
                "UPDATE archive SET genre = ? WHERE status='CATALOGUED' "
                " AND artist = ? AND (genre IS NULL OR trim(genre) = '')",
                (verdict, artist),
            )
            if cur.rowcount:
                written.add(verdict)
                by_law_blank += 1
                changed += cur.rowcount
                ctx.log_event(
                    "GENRE_FILLED_FROM_LAW",
                    file_path=artist,
                    new_value=verdict,
                    stage=self.NAME,
                    note="row had no genre; MasterLaw had an opinion",
                )

        # Same-lead-artist evidence fills the blanks the law left. Read after the
        # writes above so every source row has its settled catalogued genre.
        allowed = self._allowed_vocabulary(ctx)
        all_rows = self._rows(ctx.conn, order="rowid").fetchall()
        index = build_source_index(all_rows, allowed)
        sibling_artists: set[str] = set()
        sibling_notes: list[str] = []
        sibling_conflicts: list[str] = []
        for row in all_rows:
            genre = (row["genre"] or "").strip()
            artist = (row["artist"] or "").strip()
            if genre or not artist:
                continue
            rid_raw = row_value(row, "rid")
            try:
                rid = int(rid_raw) if rid_raw is not None else None
            except (TypeError, ValueError):
                rid = None
            evidence = evidence_for(artist, row_value(row, "mb_artist_name"), index, rid=rid)
            if evidence is not None and evidence.genre is None:
                sibling_conflicts.append(
                    f"  same-lead-artist evidence left blank: {row['file_path']}  "
                    f"[{format_evidence(evidence)}]"
                )
                continue
            if (
                evidence is None
                or evidence.genre is None
                or (allowed and evidence.genre not in allowed)
            ):
                continue
            verdict = evidence.genre
            cur = ctx.conn.execute(
                "UPDATE archive SET genre = ? WHERE rowid = ? "
                "AND status='CATALOGUED' AND (genre IS NULL OR trim(genre) = '')",
                (verdict, row["rid"]),
            )
            if not cur.rowcount:
                continue
            written.add(verdict)
            sibling_artists.add(artist)
            changed += cur.rowcount
            sibling_notes.append(
                f"  filled from another catalogued track by the same lead artist: "
                f"{row['file_path']} -> {verdict!r}  [{format_evidence(evidence)}]"
            )
            ctx.log_event(
                "GENRE_FILLED",
                file_path=row["file_path"],
                new_value=verdict,
                stage=self.NAME,
                note=(
                    "empty genre filled from another catalogued track by the "
                    f"same lead artist: {format_evidence(evidence)}"
                ),
            )

        ctx.conn.commit()
        # verify_effect checks --consolidate by its own rule, ties aside.
        self._tie_artists = frozenset(tie_artists)
        self._written_genres = frozenset(written)
        result.files_changed = changed
        if sibling_artists:
            result.notes.insert(
                0,
                f"artists given a genre from another catalogued track: {len(sibling_artists)}",
            )
            result.notes.extend(sibling_notes[:40])
            if len(sibling_notes) > 40:
                result.notes.append(f"  {elision(len(sibling_notes) - 40, unit='row(s)')}")
        if sibling_conflicts:
            result.notes.append(
                f"  same-lead-artist evidence conflicts, left blank: {len(sibling_conflicts)}"
            )
            result.notes.extend(sibling_conflicts[:40])
            if len(sibling_conflicts) > 40:
                result.notes.append(f"  {elision(len(sibling_conflicts) - 40, unit='row(s)')}")
        result.notes.insert(0, f"artists given a genre from MasterLaw: {by_law_blank}")
        result.notes.insert(1, f"artists consolidated by MasterLaw:  {by_law}")
        result.notes.insert(1, f"artists consolidated by majority:   {by_majority}")
        result.notes.insert(2, f"ties left for a human:              {ties}")
        result.notes.insert(3, f"files retagged:                     {changed}")
        ctx.record_stage(result)
        return result

    def dry_run(self, ctx: RunContext) -> StageResult:
        return self._check(ctx, dry_run=True)

    def run(self, ctx: RunContext) -> StageResult:
        if ctx.get("genre_consolidate", False):
            return self._consolidate(ctx)
        return self._check(ctx, dry_run=False)
