#!/usr/bin/env python3
"""The shared rule for "this row has no album name".

Two callers need slightly different lines, and each is named so the
difference stays visible:

  FILLABLE_NO_ALBUM_SQL  album_fill: an empty album or a playlist name.
  NO_ALBUM_SQL           album-name proposals and cover-OCR: the same, plus
                         the whole-name placeholders "unknown" and
                         "unknown album". A real album that merely contains
                         the word ("Superunknown") is not a placeholder.

The SQLite function registration lives here too so report modules do not
import a stage's private helpers.
"""

from __future__ import annotations

import sqlite3

from .playlist_album import is_playlist_album

#: `album_fill`'s rule: blank or a playlist name standing in for an album.
FILLABLE_NO_ALBUM_SQL = "(album IS NULL OR TRIM(album)='' OR is_playlist_album(album))"

#: Album values that mean "no album name" to the proposal script and OCR report.
#: Whole-name matching only: "Superunknown" and "Fire of Unknown Origin" are
#: real albums.
NO_ALBUM_SQL = (
    "(TRIM(COALESCE(album, '')) = ''"
    " OR is_playlist_album(album)"
    " OR LOWER(TRIM(COALESCE(album, ''))) IN ('unknown', 'unknown album'))"
)


def register_album_rules(conn: sqlite3.Connection) -> None:
    """Make playlist_album.is_playlist_album callable from *conn*'s SQL."""
    conn.create_function("is_playlist_album", 1, is_playlist_album, deterministic=True)
