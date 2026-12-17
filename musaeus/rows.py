#!/usr/bin/env python3
"""Read one column from an sqlite3.Row or a dict, with a fallback.

One helper for the two places that read catalogue rows which may come from
SQLite or from a plain dict. A missing column or a NULL value gives the
default; anything else is returned unchanged.
"""

from __future__ import annotations


def row_value(row, key: str, default=None):
    """Return row[key], or default when the column is missing or NULL."""
    try:
        value = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if value is None else value
