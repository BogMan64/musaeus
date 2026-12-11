"""
MUSAEUS — Tests: DEFAULT_PIPELINE composition and order

Locks in the current pipeline shape so a future accidental reorder is
caught here rather than discovered live. History: 2026-08-17 moved
Permissions into Act 1, moved Enrich/MBEnrich to default-on (both
stand), and briefly moved Canonicalize ahead of dedup. That last change
was REVERTED 2026-08-18 once cross-format duplicate detection (the
motivating case) was confirmed to already work via PCM-based audio_hash
without it -- see musaeus/stages/__init__.py's module docstring.
2026-08-19: BPM and VariousArtistsFix moved from on-demand-only to
default-on (Grey's explicit call) -- BPM after Finalize near Forge,
VariousArtistsFix at the end of Act 1 right after ArtistConsolidate.
"""

from __future__ import annotations

from musaeus.stages import DEFAULT_PIPELINE
from musaeus.stages.acousticid import AcousticIDStage
from musaeus.stages.acoustid_name import AcoustIDNameStage
from musaeus.stages.album_fill import AlbumFillStage
from musaeus.stages.album_sync import AlbumSyncStage
from musaeus.stages.albumart import AlbumArtStage
from musaeus.stages.artist_consolidate import ArtistConsolidateStage
from musaeus.stages.audit import AuditStage
from musaeus.stages.bpm import BPMStage
from musaeus.stages.canonicalize import CanonicalizeStage
from musaeus.stages.classical_composer import ClassicalComposerStage
from musaeus.stages.corrupt import CorruptStage
from musaeus.stages.cross_dupe import CrossDupeStage
from musaeus.stages.deny_list import DenyListStage
from musaeus.stages.dupe_resolver import DupeResolverStage
from musaeus.stages.enrich import EnrichStage
from musaeus.stages.finalize import FinalizeStage
from musaeus.stages.forge import ForgeStage
from musaeus.stages.genre_validate import GenreValidateStage
from musaeus.stages.health import HealthStage
from musaeus.stages.hold_expiry import HoldExpiryStage
from musaeus.stages.identity_tag import IdentityTagStage
from musaeus.stages.ingest import IngestStage
from musaeus.stages.mb_enrich import MBEnrichStage
from musaeus.stages.mb_work import MBWorkStage
from musaeus.stages.neardupe import NearDupeStage
from musaeus.stages.normalize import NormalizeStage
from musaeus.stages.organize import OrganizeStage
from musaeus.stages.permissions import PermissionsStage
from musaeus.stages.preflight import PreflightStage
from musaeus.stages.sanitize import SanitizeStage
from musaeus.stages.scholar import ScholarStage
from musaeus.stages.sentinel import SentinelStage
from musaeus.stages.spellcheck import SpellCheckStage
from musaeus.stages.tagger import TaggerStage
from musaeus.stages.title_complete import TitleCompleteStage
from musaeus.stages.tribute_quarantine import TributeQuarantineStage
from musaeus.stages.various_artists_fix import VariousArtistsFixStage


def _index(cls: type) -> int:
    return DEFAULT_PIPELINE.index(cls)


def test_permissions_is_in_default_pipeline_right_after_ingest():
    assert _index(PermissionsStage) == _index(IngestStage) + 1


def test_dedup_runs_before_canonicalize_not_after():
    """REVERTED 2026-08-18: Canonicalize runs after dedup again, its
    original position -- so a confirmed duplicate is pulled before any
    ffmpeg conversion is wasted on it. The 2026-08-17 reversal was
    checked and found to fix nothing: sentinel.py's audio_hash is
    PCM-based, so cross-format duplicates (e.g. a FLAC and its future
    ALAC-in-.m4a twin) already match as EXACT duplicates without
    Canonicalize running first."""
    assert _index(CrossDupeStage) < _index(CanonicalizeStage)
    assert _index(NearDupeStage) < _index(CanonicalizeStage)
    assert _index(DupeResolverStage) < _index(CanonicalizeStage)


def test_canonicalize_still_runs_before_finalize():
    assert _index(CanonicalizeStage) < _index(FinalizeStage)


def test_bpm_runs_after_finalize_before_forge():
    """2026-08-19, Grey's explicit call: BPM near Forge, after Finalize
    -- its tag-read-first shortcut + bpm_analyzed_at resumability mean
    the Essentia cost is paid once per new file, not on every run."""
    assert _index(FinalizeStage) < _index(BPMStage) < _index(ForgeStage)


def test_various_artists_fix_runs_at_end_of_act1_before_dedup():
    """2026-08-19, Grey's explicit call: resolve the real artist before
    Act 2's dedup runs, same logic that already put ArtistConsolidate
    ahead of dedup."""
    assert _index(ArtistConsolidateStage) < _index(VariousArtistsFixStage)
    assert _index(VariousArtistsFixStage) < _index(CrossDupeStage)


def test_enrichment_is_default_on_and_positioned_last():
    """2026-08-17, Grey's explicit call: default-on every run, after
    dedup -- implemented as strictly last (after Audit), deliberately
    isolated from the file-safety-critical stages. Unaffected by the
    2026-08-18 Canonicalize revert."""
    assert EnrichStage in DEFAULT_PIPELINE
    assert MBEnrichStage in DEFAULT_PIPELINE

    # Enrichment grew on 2026-08-30 (AcousticID, IdentityTag), so this
    # asserts the PROPERTY Grey's call was about -- the whole enrichment
    # block is contiguous and strictly last, isolated from the
    # file-safety-critical stages -- rather than a fixed pair.
    from musaeus.stages import ENRICHMENT

    assert DEFAULT_PIPELINE[-len(ENRICHMENT) :] == ENRICHMENT
    assert _index(AuditStage) < _index(EnrichStage)

    # Within the block, order is a dependency chain, not a preference.
    # AcoustID came back on 2026-09-25 (Grey): the vault was wiped on 09-24,
    # so the "full-library migration" it was deferred for is ~630 tracks,
    # most restored from the fingerprint ledger. After MBEnrich -- it asks
    # about what text could not settle -- and before IdentityTag.
    assert _index(MBEnrichStage) < _index(AcousticIDStage) < _index(IdentityTagStage)
    # Album fill reads the fingerprint AcoustID stores, and must settle the
    # album before identity is written to the files.
    assert _index(AcousticIDStage) < _index(AlbumFillStage) < _index(IdentityTagStage)
    # The catalogue's final album reaches the files in the same run: album-fill
    # settles it AFTER the tagger, so without this the master and its copies
    # kept the old album until the next run (2026-12-11).
    assert _index(AlbumFillStage) < _index(AlbumSyncStage) < _index(IdentityTagStage)
    assert _index(MBEnrichStage) < _index(IdentityTagStage), (
        "identity is written to the files last, after everything that "
        "resolves it -- otherwise it writes what the run is about to learn"
    )


def test_full_default_pipeline_order_matches_current_design():
    expected = [
        PreflightStage,
        IngestStage,
        PermissionsStage,
        SentinelStage,
        # Immediately after Sentinel: that is the first point an audio_hash
        # exists, and it is before any stage invests work in a file that is
        # about to be refused. Added 2026-08-24.
        DenyListStage,
        ScholarStage,
        # Right after Scholar, 2026-09-25: a file with no tags and no usable
        # file name is named by its sound before anything reads the name.
        AcoustIDNameStage,
        HealthStage,
        CorruptStage,
        AlbumArtStage,
        NormalizeStage,
        # Report-only, added 2026-08-22. Sits after Normalize so it compares
        # names in canonical article form, and before Sanitize/dedupe so a
        # flagged misspelling is visible before anything groups on it.
        SpellCheckStage,
        SanitizeStage,
        ArtistConsolidateStage,
        VariousArtistsFixStage,
        # Wired in 2026-09-01, having been standalone since the ORPHEUS
        # port. It is the only stage that REMOVES work rather than doing
        # it, so everything after it -- the genre law, dedup, the encoder
        # -- is cost it can avoid paying. After ArtistConsolidate and
        # VariousArtistsFix so it matches the settled artist name rather
        # than the raw tag; before GenreValidate so junk artists never
        # reach the genre law. Measured at 27 of 10,446 rows before
        # wiring.
        TributeQuarantineStage,
        # Genre is settled at the end of intake, once the artist is
        # canonical: the law is keyed on artist. Added 2026-08-24 -- it had
        # only ever run on demand, so a new file's genre came from its own
        # tags and nothing checked it against MasterLaw.
        GenreValidateStage,
        CrossDupeStage,
        NearDupeStage,
        DupeResolverStage,
        # Composer attribution AFTER dedup. Filing classical under the
        # composer collapses performers into a few artists, and NearDupe
        # compares titles within an artist -- which quarantined 15 distinct
        # recordings as near-duplicates on 2026-08-25, including two
        # different movements of the same Handel suite at 89%.
        ClassicalComposerStage,
        CanonicalizeStage,
        FinalizeStage,
        BPMStage,
        ForgeStage,
        TaggerStage,
        # Organize BEFORE Audit: Audit is the documented gate, and with
        # Organize after it every audit result described a layout Organize
        # then rewrote.
        OrganizeStage,
        AuditStage,
        EnrichStage,
        MBEnrichStage,
        # Deferred 2026-08-31 (a 21-hour first pass over 10,656 files), back
        # 2026-09-25 on the wiped vault. See stages/__init__.py.
        AcousticIDStage,
        # Grey, 2026-11-01: copies of one song by MusicBrainz work, after the
        # recording AcoustID gives them.
        MBWorkStage,
        # Grey, 2026-10-03: the 2026-09 album scripts wired in, after the
        # fingerprint they read and before identity is written to the files.
        AlbumFillStage,
        # Writes the album album-fill has just settled into the masters and
        # their edition copies: the tagger ran long before it, so the file
        # would otherwise keep the old album for a whole run.
        AlbumSyncStage,
        # Grey, 2026-10-06: titles cut short at the source finished from the
        # MusicBrainz recording, before identity is written to the files.
        TitleCompleteStage,
        IdentityTagStage,
        # Grey, 2026-11-05: last, so nothing deletes before the run has done its work.
        HoldExpiryStage,
    ]
    assert expected == DEFAULT_PIPELINE
