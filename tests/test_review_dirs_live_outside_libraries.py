"""A duplicate's losing copy must not live inside Libraries/.

Libraries/ is machine-managed and wipeable -- it was wiped on 2026-09-18.
Since 2026-12-08 the losing copy goes to the system trash, which is under
the user's home and outside the vault entirely; the retired QUARANTINE hold
is gone, so there is no configurable hold path left to validate.

    Anything MUSAEUS can rebuild lives in Libraries/.
    Anything it cannot must not.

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


def test_the_trash_lives_outside_the_vault_and_its_libraries(tmp_path, monkeypatch):
    """The new home for a losing copy is under the user's data dir, not the
    vault: wiping Libraries/ cannot reach it, and neither can a vault wipe."""
    from musaeus import trash

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    vault = tmp_path / "vault"
    cfg = MusicConfig(
        vault_root=vault,
        inbox=vault / "INBOX",
        staging=vault / "STAGING",
        quarantine=vault / "QUARANTINE",
        runs_root=vault / "RUNS",
        meta_dir=vault / "MetaData",
        alac_library=vault / "Libraries" / "ALAC_Library",
        db_path=vault / "musaeus.db",
    )
    for outside in (cfg.vault_root, cfg.libraries, cfg.alac_archive, cfg.alac_library):
        with pytest.raises(ValueError):
            trash.files_dir().relative_to(outside)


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
    # 2026-12-08: losers go to the shared system trash. Doctor must not treat
    # it as a MUSAEUS review queue -- other applications' deletions live there.
    assert "trash.files_dir()" not in helper, "doctor scans the user's whole trash"
    assert 'return None, ""' in helper, "a duplicate hold is still being reported"
    under = src.split("def _under_any(", 1)[1].split("\ndef ", 1)[0]
    assert "_dupes_hold" in under, "_under_any no longer follows the config lookup"
