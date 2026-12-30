"""Tests only: behaviours the hub has and no test held.

fj planted faults in the version that went live on 2026-12-23. The code was
right in every case, and seven of the faults turned no test red. Each test here
goes red on one of them:

- a later broadcast confirmed past TWO unconfirmed ones hides the first;
- the private network's IPv6 range is widened to every private address;
- an upgrade step that failed for another reason than a lock is passed over;
- an upgrade step is gone, for a column a new store is created with;
- /health stops reading one column an inbox needs, or does not say what failed.

The eighth, the suite's own clean-up, is in
test_v2fleet_j2_suite_closes_only_its_own.py.
"""

from __future__ import annotations

import asyncio
import sqlite3

import pytest
from starlette.testclient import TestClient

from mcp_hub.schema import add_column
from mcp_hub.server import create_server, init_db
from tests.g1_real_hub import Sess, call, rows
from tests.test_v2fleet_k2_no_start_on_a_store_it_cannot_upgrade import (
    columns,
    older,
    upgrade,
)

LANE = "lane-a"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("MCP_HUB_AGENT_KEYS", "observe")
    for name in ("MCP_HUB_OPERATOR_TOKEN", "MCP_HUB_DEFER_LOW"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def db(tmp_path):
    return tmp_path / "hub.db"


def do(server, tool, args, **kw) -> str:
    return asyncio.run(call(server, tool, args, **kw))


# ---- mail -------------------------------------------------------------------


def test_a_confirm_past_two_unconfirmed_broadcasts_skips_neither(db):
    server = create_server(db_path=db)
    for name in (LANE, "bob"):
        do(server, "register", {"name": name, "project": "p", "squads": "sq"})
    for text in ("first", "second", "third"):
        do(server, "broadcast", {"from_agent": "bob", "message": text, "scope": "sq"})
    read = {"agent_name": LANE, "bind": False}
    assert "third" in do(server, "get_broadcasts_for_agent", read)
    [(third,)] = rows(db, "SELECT id FROM messages WHERE body = 'third'")
    do(server, "confirm_received", {"agent_name": LANE, "refs": str(third)})
    left = do(server, "get_broadcasts_for_agent", read)
    assert "first" in left and "second" in left


# ---- the first claim of a name ----------------------------------------------


@pytest.mark.parametrize("home, away", [
    ("fd7a:115c:a1e0::9", "fd12:3456:789a::9"),     # private, not Tailscale's
    ("fd7a:115c:a1e0::9", "fd7a:115c:a1e1::9"),     # the range next to it
    ("100.64.0.9", "100.63.255.9"),                 # below the v4 range
    ("100.64.0.9", "100.128.0.9"),                  # and above it
])
def test_only_the_private_networks_own_addresses_are_compared(db, home, away):
    """Any other address may be a proxy's, so the claim goes through and is
    recorded as unchecked."""
    server = create_server(db_path=db)
    do(server, "register", {"name": LANE, "project": "p"},
       session=Sess("claude-code"), host=home)
    said = do(server, "claim_agent_key", {"name": LANE}, host=away)
    assert said.startswith("AGENT-KEY"), "the claim was refused"
    assert rows(db, "SELECT verdict FROM agent_key_events WHERE action = 'claim'"
                ) == [("claimed-unchecked",)]


# ---- the upgrade ------------------------------------------------------------


class _Failing:
    def __init__(self, said):
        self.said = said

    def execute(self, _sql):
        raise sqlite3.OperationalError(self.said)


@pytest.mark.parametrize("said", [
    "attempt to write a readonly database",
    "Cannot add a NOT NULL column with default value NULL",
    "duplicate column name: another",
    "no such table: agents",
    "disk I/O error",
])
def test_only_this_columns_duplicate_counts_as_already_there(said):
    with pytest.raises(RuntimeError) as stopped:
        add_column(_Failing(said), "agents", "bio", "TEXT")
    assert said in str(stopped.value)
    assert "ALTER TABLE agents ADD COLUMN bio" in str(stopped.value)


# A new store gets these with its tables, so without their upgrade step only an
# OLDER store lacks them, and every other test starts from a new one.
CREATED_AND_ADDED = [
    ("decisions", "clear_strikes"),
    ("decisions", "stale"),
    ("agents", "bio"),
    ("messages", "priority"),
    ("wake_log", "held_max"),
    ("api_machine_agents", "comms"),
    ("api_machine_agents", "running"),
    ("api_seats", "spec"),
]


@pytest.mark.parametrize("table, column", CREATED_AND_ADDED)
def test_an_older_store_gets_a_column_new_stores_are_created_with(db, table, column):
    upgrade(db)
    older(db, [(table, column)])
    assert column not in columns(db, table)
    upgrade(db)
    assert column in columns(db, table)


# ---- /health ----------------------------------------------------------------


@pytest.mark.parametrize("table, column", [
    ("messages", "read"),
    ("messages", "offered_at"),
    ("agents", "last_broadcast_seen_id"),
    ("agents", "broadcast_offered_id"),
])
def test_health_says_which_column_the_inbox_is_missing(db, table, column):
    init_db(db)
    client = TestClient(create_server(db_path=db).streamable_http_app())
    assert client.get("/health").status_code == 200
    older(db, [(table, column)])
    answer = client.get("/health")
    assert answer.status_code == 503
    assert f"no such column: {column}" in answer.json()["database"]
