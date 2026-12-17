"""One User-Agent for every web request, with a configurable contact."""

from __future__ import annotations

from musaeus.net import DEFAULT_CONTACT, contact, user_agent


def test_default_contact_keeps_the_historical_placeholder(monkeypatch):
    monkeypatch.delenv("MUSAEUS_MB_CONTACT", raising=False)
    assert contact() == DEFAULT_CONTACT
    assert DEFAULT_CONTACT in user_agent()


def test_the_contact_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("MUSAEUS_MB_CONTACT", "grey@example.org")
    assert contact() == "grey@example.org"
    assert "grey@example.org" in user_agent()
