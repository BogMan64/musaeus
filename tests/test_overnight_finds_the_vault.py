"""musaeus_overnight.sh finds its own vault, never another version's.

Cron sets no MUSAEUS_VAULT_ROOT. The wrapper honours MUSAEUS_VAULT_ROOT when
it is in the environment (expanded like musaeus does); otherwise it uses the
vault beside the script (../MUSAEUS_VAULT). It deliberately does not read
settings.env for the vault choice, and it refuses to run when the shared path
settings point outside the selected vault.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="a bash wrapper for Linux cron")


def _vault_lines() -> str:
    """The wrapper's own lines, from SCRIPT_DIR to the vault it settles on."""
    text = (REPO / "musaeus_overnight.sh").read_text(encoding="utf-8")
    return text[text.index("SCRIPT_DIR=") : text.index("LOG_DIR=")]


def _run(
    home: Path, where: Path, vault: Path | str | None = None
) -> subprocess.CompletedProcess[str]:
    """Run the wrapper's vault lines as a FILE, the way cron does.

    `bash -c` was the harness, and it left BASH_SOURCE[0] unset: the wrapper
    starts with SCRIPT_DIR from BASH_SOURCE. bash 5.2 fails that expansion
    softly and lands on the right folder by accident; bash 5.1 (the CI
    runner) fails it hard and the vault is never found. Running the lines
    from a file is both honest and version-proof.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("MUSAEUS_")}
    env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"))
    if vault is not None:
        env["MUSAEUS_VAULT_ROOT"] = str(vault)
    # The wrapper cds to its own folder to import musaeus; here that folder is
    # a temp one, so name the package the way an install would.
    env["PYTHONPATH"] = str(REPO)
    script = "set -uo pipefail\n" + _vault_lines() + 'printf "%s" "$VAULT_ROOT"\n'
    repo_dir = where / "MUSAEUS"
    repo_dir.mkdir(parents=True, exist_ok=True)
    path = repo_dir / "musaeus_overnight_slice.sh"
    path.write_text(script, encoding="utf-8")
    return subprocess.run(["bash", str(path)], cwd=REPO, env=env, capture_output=True, text=True)


def _settings(home: Path, text: str) -> None:
    (home / ".config" / "musaeus").mkdir(parents=True, exist_ok=True)
    (home / ".config" / "musaeus" / "settings.env").write_text(text, encoding="utf-8")


def test_the_wrapper_honours_musaeus_vault_root_from_the_environment(tmp_path):
    home = tmp_path / "home"
    vault = tmp_path / "O'Brien vault"
    vault.mkdir()
    _settings(home, f'﻿MUSAEUS_VAULT_ROOT = "{tmp_path / "other"}"\n')
    done = _run(home, tmp_path, vault=vault)
    assert done.returncode == 0, done.stderr
    assert done.stderr == "", "the wrapper must not warn on its way to the vault"
    assert Path(done.stdout).resolve() == vault.resolve()


def test_the_wrapper_expands_a_tilde_in_the_environment_vault(tmp_path):
    home = tmp_path / "home"
    assert home.name == "home"
    (home / "vault").mkdir(parents=True)
    done = _run(home, tmp_path, vault="~/vault")
    assert done.returncode == 0, done.stderr
    assert done.stderr == ""
    assert Path(done.stdout).resolve() == (home / "vault").resolve()


def test_the_wrapper_defaults_to_the_vault_beside_it_and_ignores_settings(tmp_path):
    home = tmp_path / "home"
    vault = tmp_path / "MUSAEUS_VAULT"
    vault.mkdir()
    settings_vault = tmp_path / "OTHER_VERSION_VAULT"
    _settings(home, f'﻿MUSAEUS_VAULT_ROOT = "{settings_vault}"\n')
    done = _run(home, tmp_path)
    assert done.returncode == 0, done.stderr
    assert done.stderr == ""
    assert Path(done.stdout).resolve() == vault.resolve()
    assert Path(done.stdout).resolve() != settings_vault.resolve()


def test_a_missing_vault_stops_without_creating_it(tmp_path):
    home = tmp_path / "home"
    vault = tmp_path / "MUSAEUS_VAULT"
    done = _run(home, tmp_path)
    assert done.returncode != 0
    assert "does not exist" in done.stderr
    assert not vault.exists(), "the wrapper must not create the vault"


def test_settings_pointing_inside_another_vault_are_refused(tmp_path):
    home = tmp_path / "home"
    vault = tmp_path / "MUSAEUS_VAULT"
    vault.mkdir()
    other_inbox = tmp_path / "OTHER_VERSION_VAULT" / "INBOX"
    _settings(home, f'MUSAEUS_INBOX = "{other_inbox}"\n')
    done = _run(home, tmp_path)
    assert done.returncode != 0
    assert "point outside the selected vault" in done.stderr
    assert not (vault / "RUNS").exists()
