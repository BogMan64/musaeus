"""A held duplicate is finalized and legitimately placed -- not misplaced.

DUPE_REVIEW rows carry finalized_at, so audit's "must live under a final
root" check applies to them. The hold moved out of Libraries/ to
vault_root/REVIEW on 2026-09-20, and when REVIEW/ was removed on
2026-12-06 it moved again to QUARANTINE/DUPES_MOVED. Each move reported
every held row misplaced until the new root was added.
"""

from pathlib import Path


def test_audit_counts_the_review_queues_among_its_final_roots():
    src = (Path(__file__).resolve().parent.parent / "musaeus" / "stages" / "audit.py").read_text(
        encoding="utf-8"
    )
    block = src.split("final_roots = [", 1)[1].split("]", 1)[0]
    assert "dupes_quarantine_dir" in block, "held dupes would be reported misplaced"
    # A legacy REVIEW/TRIBUTE_REMOVED tree may still hold finalized rows
    # while it empties; they are legitimately placed until then.
    assert "tribute_review_dir" in block
    # A hold left in REVIEW/DUPES_MOVED by an older version is still a
    # legitimate final home until that tree is emptied.
    assert "legacy_dupes_review_dir" in block
    assert "alac_archive" in block
    # Not ALAC_Library since 2026-09-27: it holds the Lossless edition, and a
    # row pointing there is a copy posing as a master (the retired bake's
    # drift), which the audit must fail -- see test_audit.py,
    # test_a_row_pointing_into_the_edition_is_reported.
    assert "alac_library" not in block


def test_the_roots_are_config_derived_not_folder_names():
    src = (Path(__file__).resolve().parent.parent / "musaeus" / "stages" / "audit.py").read_text(
        encoding="utf-8"
    )
    block = src.split("final_roots = [", 1)[1].split("]", 1)[0]
    assert "DUPES_MOVED" not in block, "name-based root reintroduced"
