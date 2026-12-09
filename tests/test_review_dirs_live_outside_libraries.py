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
