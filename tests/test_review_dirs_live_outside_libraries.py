"""A review queue must never resolve inside Libraries/.

Libraries/ is machine-managed and wipeable -- it was wiped on 2026-09-18.
The duplicate hold holds files awaiting Grey's judgement and CANNOT be
rebuilt from Curated.RAW.Files, so it lives outside it. (There is one queue
now; the tribute queue was deleted with REVIEW/ on 2026-12-06.)

    Anything MUSAEUS can rebuild lives in Libraries/.
    Anything it cannot lives outside it.

TuneMyMusic.csv is the precedent: it sat in Libraries/ALAC-Archival/ and the
wipe took it. 305 rows came back off the NUC backup by luck, not design.
"""

from pathlib import Path

import pytest

from musaeus.config import MusicConfig


@pytest.fixture
def cfg(tmp_path) -> MusicConfig:
    return MusicConfig(
        vault_root=tmp_path,
        inbox=tmp_path / "INBOX",
        staging=tmp_path / "STAGING",
        quarantine=tmp_path / "QUARANTINE",
        runs_root=tmp_path / "RUNS",
        meta_dir=tmp_path / "MetaData",
        alac_library=tmp_path / "ALAC-Library",
        db_path=tmp_path / "musaeus.db",
    )


@pytest.mark.parametrize("attr", ["dupes_quarantine_dir"])
def test_review_dir_is_not_inside_libraries(cfg, attr):
    review = getattr(cfg, attr)
    for wipeable in (cfg.libraries, cfg.alac_archive, cfg.alac_library):
        with pytest.raises(ValueError):
            review.relative_to(wipeable)


@pytest.mark.parametrize("attr", ["dupes_quarantine_dir"])
def test_review_dir_is_inside_the_vault(cfg, attr):
    # outside Libraries/, but still in the vault -- not loose on a Desktop.
    getattr(cfg, attr).relative_to(cfg.vault_root)


def test_a_quarantine_override_inside_libraries_is_refused(tmp_path):
    """The hold is derived from a configurable quarantine, so the survival
    rule must be checked, not assumed: `MUSAEUS_QUARANTINE` pointing into
    Libraries/ would put held masters where a wipe reaches them."""
    cfg = MusicConfig(
        vault_root=tmp_path,
        inbox=tmp_path / "INBOX",
        staging=tmp_path / "STAGING",
        quarantine=tmp_path / "Libraries" / "Q",
        runs_root=tmp_path / "RUNS",
        meta_dir=tmp_path / "MetaData",
        alac_library=tmp_path / "Libraries" / "ALAC_Library",
        db_path=tmp_path / "musaeus.db",
    )
    with pytest.raises(ValueError, match="disposable library tree"):
        _ = cfg.dupes_quarantine_dir


def test_a_library_root_inside_the_hold_is_refused(tmp_path):
    """The same collision read from the other end.

    A library root under QUARANTINE/DUPES_MOVED used to pass: the hold is
    checked against each library tree, not the tree against the hold. Rebuild
    then calls every file under the library a held duplicate, because
    `_status_for()` checks the hold before the library (CodeRabbit, #368).
    """
    hold = tmp_path / "QUARANTINE" / "DUPES_MOVED"
    cfg = MusicConfig(
        vault_root=tmp_path,
        inbox=tmp_path / "INBOX",
        staging=tmp_path / "STAGING",
        quarantine=tmp_path / "QUARANTINE",
        runs_root=tmp_path / "RUNS",
        meta_dir=tmp_path / "MetaData",
        alac_library=hold / "ALAC_Library",
        db_path=tmp_path / "musaeus.db",
    )
    with pytest.raises(ValueError, match="library root is inside the duplicate hold"):
        _ = cfg.dupes_quarantine_dir


def test_doctor_excludes_review_dirs_without_hardcoding_their_names():
    """The exclusion must follow the folders if they move again.

    Checks the whole exclusion path, not one expression: the config lookup
    lives in the _under_any() helper, so asserting only against the orphan
    comprehension would pass a name-based implementation hidden one call away.
    """
    src = (Path(__file__).resolve().parent.parent / "musaeus" / "doctor.py").read_text(
        encoding="utf-8"
    )

    body = src.split("orphans = [", 1)[1].split("]", 1)[0]
    assert "DUPES_MOVED_FOR_REVIEW" not in body, "name-based exclusion reintroduced"
    assert "_under_any" in body, "orphan scan no longer routes through the helper"

    helper = src.split("def _dupes_hold(", 1)[1].split("\ndef ", 1)[0]
    assert "DUPES_MOVED_FOR_REVIEW" not in helper, "helper hardcodes the old name"
    assert "dupes_quarantine_dir" in helper
    under = src.split("def _under_any(", 1)[1].split("\ndef ", 1)[0]
    assert "_dupes_hold" in under, "_under_any no longer follows the config lookup"
