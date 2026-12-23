"""One rule for every column the hub adds to an existing store."""

from __future__ import annotations

import sqlite3


def add_column(
    conn: sqlite3.Connection, table: str, column: str, definition: str
) -> bool:
    """Add one column. True if it was added now, False if it was there.

    The upgrade runs at every start, so "duplicate column name" is the normal
    answer and means done. EVERY other error stops the start, naming the
    statement. Passing over them as well (every step did, until r8 mended one)
    let a locked moment bring the hub up without a column its inbox reads:
    each read then failed until somebody restarted it, and the start that let
    it happen looked healthy.

    Cheap when there is nothing to do: sqlite answers "duplicate" before it
    asks for the write lock.
    """
    statement = f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
    try:
        conn.execute(statement)
    except sqlite3.OperationalError as e:
        if f"duplicate column name: {column}" in str(e).lower():
            return False
        raise RuntimeError(
            f"the hub's database could not be upgraded: {statement!r} failed "
            f"with {type(e).__name__}: {e}. The hub does not start without "
            f"{column!r}: what reads it would fail until a restart."
        ) from e
    return True
