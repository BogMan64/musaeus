"""`musaeus discography-gaps` runs the gap script and writes one CSV.

The script itself asks the network gateway for permission (scoped, via
allow_network) and stays read-only on the library. The command gives it the
vault's wanted folder as the default output and passes its options through.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from musaeus import cli


class _Cfg:
    def __init__(self, tmp_path):
        self.meta_dir = tmp_path / "MetaData"


def test_default_output_is_the_wanted_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "get_config", lambda: _Cfg(tmp_path))
    seen: list[list[str]] = []

    def fake_run(cmd, check=False):
        seen.append(cmd)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("subprocess.run", fake_run)
    code = cli._cmd_discography_gaps(
        SimpleNamespace(dry_run=False, limit=0, min_albums=None, min_tracks=None, out=None)
    )
    assert code == 0
    assert Path(seen[0][1]).parts[-3:] == ("scripts", "discography", "discography_gaps.py")
    out = seen[0][seen[0].index("--out") + 1]
    assert Path(out).parts[-3:] == ("MetaData", "Wanted", "Discography_Gap.csv")


def test_options_are_passed_through(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "get_config", lambda: _Cfg(tmp_path))
    seen: list[list[str]] = []

    def fake_run(cmd, check=False):
        seen.append(cmd)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("subprocess.run", fake_run)
    out = tmp_path / "x.csv"
    cli._cmd_discography_gaps(
        SimpleNamespace(dry_run=True, limit=3, min_albums=2, min_tracks=5, out=str(out))
    )
    assert "--dry-run" in seen[0]
    assert seen[0][seen[0].index("--limit") + 1] == "3"
    assert seen[0][seen[0].index("--min-albums") + 1] == "2"
    assert seen[0][seen[0].index("--min-tracks") + 1] == "5"
    assert seen[0][seen[0].index("--out") + 1] == str(out)
