#!/usr/bin/env python3
"""Shared User-Agent and contact for MUSAEUS web requests.

MusicBrainz asks clients to identify themselves and give a way to reach them.
Set ``MUSAEUS_MB_CONTACT`` in ``~/.config/musaeus/settings.env`` or the
environment to your email address or web page. When it is unset, the
historical placeholder stays so existing installations keep working.
"""

from __future__ import annotations

import os

#: Historical placeholder, used when MUSAEUS_MB_CONTACT is unset.
DEFAULT_CONTACT = "contact@musaeus.local"


def contact() -> str:
    """The contact string for web requests: MUSAEUS_MB_CONTACT or the default."""
    return (os.environ.get("MUSAEUS_MB_CONTACT") or "").strip() or DEFAULT_CONTACT


def user_agent() -> str:
    """The one User-Agent string every MUSAEUS web request sends."""
    return f"Musaeus/1.0 (music-library-manager; {contact()})"
