"""History reads stay short, and an empty read lets go of the database.

On the base there is no index on who SENT a message, so a history read walks
the whole table: 0.1 s at 60,000 messages, 0.4 s at 300,000, and every other
call waits behind it. And a read that finds nothing returns with its write
still open, so another program writing to the same file gets "database is
locked" until the hub's next save.

FALSIFIERS: the walk, the sort, the open write.
GUARD: the two short reads give the lines, order and limit the one long read
gave, a message to oneself appearing once.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
import time

import pytest

import mcp_hub.server as hub
from mcp_hub.server import create_server
from tests.g1_real_hub import KEY_HEADER, call

pytestmark = pytest.mark.usefixtures("_env")


@pytest.fixture
def _env(monkeypatch):
    monkeypatch.setenv("MCP_HUB_AGENT_KEYS", "observe")
    monkeypatch.delenv("MCP_HUB_OPERATOR_TOKEN", raising=False)


@pytest.fixture
def db(tmp_path):
    return tmp_path / "hub.db"


@pytest.fixture
def server(db):
    server = create_server(db_path=db)
    for name in ("alice", "bob", "carol"):
        do(server, "register", {"name": name, "project": "p", "squads": "sq"})
    return server


def do(server, tool, args, **kw) -> str:
    return asyncio.run(call(server, tool, args, **kw))


def fill(db, rows):
    """(from, to, channel, body) rows, a second apart; the last two share a time."""
    conn = hub._get_db(db)
    base = time.time() - 10_000
    conn.executemany(
        "INSERT INTO messages (ts, from_agent, to_agent, channel, body) VALUES (?, ?, ?, ?, ?)",
        [(base + min(n, len(rows) - 2), *row) for n, row in enumerate(rows)])
    conn.commit()


TALK = [
    ("alice", "bob", None, "m0"), ("bob", "alice", None, "m1"),
    ("carol", "bob", None, "m2"), ("alice", None, "general", "m3"),
    ("alice", "alice", None, "m4"), ("bob", "alice", None, "m5"),
    ("carol", "alice", None, "m6"), ("alice", "carol", None, "m7"),
]


def bodies(said) -> list[str]:
    return re.findall(r": (m\d+)$", said, re.M)


def plans(db, server, args, **kw) -> list[str]:
    """How SQLite answers each read of the messages table made by this call."""
    conn, seen = hub._get_db(db), []
    conn.set_trace_callback(seen.append)
    try:
        do(server, "get_history", args, **kw)
    finally:
        conn.set_trace_callback(None)
    reads = [s for s in seen if s.lstrip().upper().startswith("SELECT") and "messages" in s]
    assert reads
    return [row[3] for s in reads for row in conn.execute("EXPLAIN QUERY PLAN " + s)]


def test_a_names_history_never_walks_or_sorts_the_table(server, db):
    fill(db, TALK)
    for step in plans(db, server, {"agent_or_channel": "alice"}):
        assert not step.startswith("SCAN messages") and "TEMP B-TREE" not in step, step


def test_the_history_between_two_lanes_never_walks_the_table(server, db):
    fill(db, TALK)
    key = do(server, "claim_agent_key", {"name": "bob"}).split("AGENT-KEY: ")[1].split()[0]
    do(server, "claim_agent_key", {"name": "alice"})
    how = {"headers": {KEY_HEADER: key}}
    args = {"agent_or_channel": "alice"}
    assert bodies(do(server, "get_history", args, **how)) == ["m0", "m1", "m5"]
    assert bodies(do(server, "get_history", {**args, "limit": 2}, **how)) == ["m1", "m5"]
    assert not [s for s in plans(db, server, args, **how) if s.startswith("SCAN messages")]


@pytest.mark.parametrize("limit", [1, 3, 5, 50])
def test_the_lines_order_and_limit_are_unchanged(server, db, limit):
    fill(db, TALK)
    said = bodies(do(server, "get_history", {"agent_or_channel": "alice", "limit": limit}))
    assert said == ["m0", "m1", "m3", "m4", "m5", "m6", "m7"][-limit:]


@pytest.mark.parametrize("tool", ["get_messages", "get_broadcasts_for_agent"])
@pytest.mark.parametrize("args", [
    {}, {"bind": False}, {"bind": False, "compact": True, "rendered_refs": "none"},
    {"bind": False, "compact": True, "rendered_refs": "7,8"}])
def test_an_empty_read_lets_another_program_write(server, db, tool, args):
    assert do(server, tool, {"agent_name": "alice", **args}) == ""
    other = sqlite3.connect(db, timeout=0)
    other.execute("UPDATE agents SET bio = 'x' WHERE name = 'bob'")
    other.commit()
    other.close()
