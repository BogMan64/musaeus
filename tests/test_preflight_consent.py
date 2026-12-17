"""Ctrl-C and Ctrl-D at preflight's install prompt are not consent (audit M8).

`_confirm` returned `default` in its exception branch, so the "Install now?
[Y/n]" prompt ran `sudo apt-get install -y` and `pip install` on Ctrl-D and
Ctrl-C. Enter with no text still takes the default.
"""

from __future__ import annotations

import builtins
import subprocess

from musaeus.stages.preflight import PreflightStage


def _confirm_with(monkeypatch, behaviour):
    def fake_input(_prompt=""):
        return behaviour()

    monkeypatch.setattr(builtins, "input", fake_input)
    return PreflightStage._confirm("Install now?", default=True)


def test_ctrl_c_is_not_consent(monkeypatch):
    def boom():
        raise KeyboardInterrupt

    assert _confirm_with(monkeypatch, boom) is False


def test_eof_is_not_consent(monkeypatch):
    def boom():
        raise EOFError

    assert _confirm_with(monkeypatch, boom) is False


def test_blank_enter_still_takes_the_default(monkeypatch):
    assert _confirm_with(monkeypatch, lambda: "") is True


def test_explicit_no_and_yes(monkeypatch):
    assert _confirm_with(monkeypatch, lambda: "n") is False
    assert _confirm_with(monkeypatch, lambda: "y") is True


def test_no_install_runs_when_the_operator_interrupts(monkeypatch):
    ran = []
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **k: ran.append(cmd) or type("R", (), {"returncode": 0})(),
    )
    obj = PreflightStage.__new__(PreflightStage)
    obj._missing_apt = {"ffmpeg": "ffmpeg"}
    obj._missing_pip = ["mutagen"]
    obj._dependency_fails = set()
    monkeypatch.setattr(builtins, "input", lambda _p="": (_ for _ in ()).throw(KeyboardInterrupt))
    ok, warn, fail = [], [], []
    obj._offer_installs(ok, warn, fail)

    assert ran == [], f"interrupt still installed: {ran}"
    assert any("declined" in line for line in ok)
