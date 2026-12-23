"""The suite closes every database a test opened, and no other.

Tests only: these hold the conftest fixture `_close_the_databases_a_test_opened`
to its own words. The tests run in order, as one story; run the whole file.
"""

from __future__ import annotations

import sqlite3

import pytest

from mcp_hub import server

_opened: list[sqlite3.Connection] = []


def _is_open(conn) -> bool:
    try:
        conn.execute("SELECT 1")
    except sqlite3.ProgrammingError:
        return False
    return True


@pytest.fixture(scope="module")
def shared(tmp_path_factory):
    """Databases this whole file shares, opened before its first test."""
    paths = [tmp_path_factory.mktemp("shared") / f"{n}.db" for n in "abc"]
    return [(path, server._get_db(path)) for path in paths]


def _still_shared(shared) -> bool:
    return all(_is_open(conn) and server._get_db(path) is conn
               for path, conn in shared)


def test_first_opens_two_databases_beside_the_shared_ones(shared, tmp_path):
    assert _still_shared(shared)
    for name in ("one.db", "two.db"):
        _opened.append(server._get_db(tmp_path / name))
    assert all(map(_is_open, _opened))


def test_second_finds_both_closed_and_the_shared_ones_open(shared):
    assert len(_opened) == 2, "run the whole file: the first test opens them"
    # The connections themselves, not the hub's list of them.
    assert [_is_open(c) for c in _opened] == [False, False]
    assert _still_shared(shared)
