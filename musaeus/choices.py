"""Saved answers from the setup and start questions.

Every choice is a yes/no value in settings.env (also read from the
environment). Unset or unclear values fall back to the current behavior, so
an older settings file keeps working.
"""

from __future__ import annotations

import math
import os

_TRUTHY = {"1", "yes", "true", "on"}
_FALSY = {"0", "no", "false", "off"}


def _flag(key: str, default: bool) -> bool:
    raw = os.environ.get(key, "").strip().lower()
    if raw in _TRUTHY:
        return True
    if raw in _FALSY:
        return False
    return default


# ── Setup choices ────────────────────────────────────────────────────────────

LOSSLESS_LOSSY_KEY = "MUSAEUS_LOSSLESS_INCLUDE_LOSSY"


def lossless_include_lossy() -> bool:
    """Include lossy masters in the Lossless edition (default: yes)."""
    return _flag(LOSSLESS_LOSSY_KEY, True)


ARTIST_PICTURE_SIZE_KEY = "MUSAEUS_ARTIST_PICTURE_MIN_SIZE"


def artist_picture_min_size() -> bool:
    """Apply the 500 px minimum to artist pictures (default: yes)."""
    return _flag(ARTIST_PICTURE_SIZE_KEY, True)


ALBUM_FILL_KEY = "MUSAEUS_ALBUM_FILL"


def album_fill_enabled() -> bool:
    """Fill empty album names from the online sources (default: yes)."""
    return _flag(ALBUM_FILL_KEY, True)


QUARANTINE_HOLD_KEY = "MUSAEUS_QUARANTINE_HOLD"


def quarantine_hold_enabled() -> bool:
    """Keep the 30-day hold before a set-aside file is deleted (default: yes)."""
    return _flag(QUARANTINE_HOLD_KEY, True)


CURATOR_NOISE_KEY = "MUSAEUS_CURATOR_NOISE"


def curator_noise_enabled() -> bool:
    """Copy noise tracks to the curator export (default: yes)."""
    return _flag(CURATOR_NOISE_KEY, True)


BATCH_FOLDERS_KEY = "MUSAEUS_BATCH_FOLDERS"


def batch_folders_enabled() -> bool:
    """Put finalized files in a dated batch folder (default: no)."""
    return _flag(BATCH_FOLDERS_KEY, False)


ONE_GENRE_KEY = "MUSAEUS_ONE_GENRE_PER_ARTIST"


def one_genre_per_artist() -> bool:
    """Keep one genre per artist (default: yes)."""
    return _flag(ONE_GENRE_KEY, True)


# ── Car sound masking ────────────────────────────────────────────────────────

CAR_MASKING_KEY = "MUSAEUS_CAR_SOUND_MASKING"
CAR_MASKING_PERCENT_KEY = "MUSAEUS_CAR_MASKING_PERCENT"
CAR_MASKING_PERCENT_DEFAULT = 100.0
CAR_MASKING_PERCENT_MAX = 200.0


def car_sound_masking() -> bool:
    """Mix noise under every car track (default: yes, the old car level)."""
    return _flag(CAR_MASKING_KEY, True)


def car_masking_percent() -> float:
    """Masking level as a percent of the current level (default 100)."""
    raw = os.environ.get(CAR_MASKING_PERCENT_KEY, "").strip().rstrip("%")
    try:
        value = float(raw)
    except ValueError:
        return CAR_MASKING_PERCENT_DEFAULT
    if not math.isfinite(value):
        return CAR_MASKING_PERCENT_DEFAULT
    return max(0.0, min(CAR_MASKING_PERCENT_MAX, value))


def car_masking_gain_db() -> float:
    """Gain for the chosen percent, in dB (100% is 0 dB)."""
    percent = car_masking_percent()
    return 20.0 * math.log10(percent / 100.0) if percent > 0 else float("-inf")


def car_masking_active() -> bool:
    """True when the car bake mixes noise at all."""
    return car_sound_masking() and car_masking_percent() > 0


# ── Playlist and report choices ──────────────────────────────────────────────

PLAYLIST_FILTER_KEY = "MUSAEUS_PLAYLIST_FILTER"
PLAYLIST_FILTERS = ("studio", "all", "live")


def playlist_filter() -> str:
    """Which recordings the playlists list: studio (the default), live, all."""
    raw = os.environ.get(PLAYLIST_FILTER_KEY, "").strip().lower()
    return raw if raw in PLAYLIST_FILTERS else "studio"


PLAYLIST_GENRES_KEY = "MUSAEUS_PLAYLIST_GENRES"


def playlist_genres() -> bool:
    """Make one playlist per genre (default: yes)."""
    return _flag(PLAYLIST_GENRES_KEY, True)


SHAREABLE_REPORT_KEY = "MUSAEUS_SHAREABLE_REPORT"


def shareable_report() -> bool:
    """Write the shareable report beside the restricted one (default: yes)."""
    return _flag(SHAREABLE_REPORT_KEY, True)


# Saved now, used when their features are built:
REASON_PLAYLISTS_KEY = "MUSAEUS_REASON_PLAYLISTS"
PLAYLIST_BPM_KEY = "MUSAEUS_PLAYLIST_BPM"
PLAYLIST_CUSTOM_KEY = "MUSAEUS_PLAYLIST_CUSTOM"
NUMBERS_IN_NAMES_KEY = "MUSAEUS_NUMBERS_IN_NAMES"
EDITION_ALL_MASTERS_KEY = "MUSAEUS_EDITION_ALL_MASTERS"
