"""A hub that could not upgrade its store does not start on it.

At start the hub adds the columns an older store lacks. On the base nearly
every one of those steps passes over ANY database error as "the column is
already there". One locked moment during a deploy, and the hub comes up without
a column its inbox reads: every lane's read fails, and /health says ok.

Now only "duplicate column name" means done. Anything else stops the start and
names the statement, and /health reads the store before it says ok.

FALSIFIERS (red on the base by behaviour): a step that failed; a store held
locked for one moment by another writer; the broadcast backfill cut in half; /health on a
store the inbox cannot be read from.
GUARDS: an older store is upgraded; a second start changes nothing; /health
keeps its answer.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import sqlite3

import pytest
from starlette.testclient import TestClient

import mcp_hub.server as hub
from mcp_hub import api_v1
from mcp_hub.server import create_server, init_db
from tests.g1_real_hub import call, rows

STEP = re.compile(r"ALTER TABLE (\w+) ADD COLUMN (\w+)")
BACKFILL = "UPDATE agents SET last_broadcast_seen_id"


class _Conn:
    """The hub's connection. `fail(sql)` picks the statements that do not get
    the lock; every statement run is kept in `ran`."""

    def __init__(self, conn, fail=lambda sql: False):
        self._conn, self._fail, self.ran = conn, fail, []

    def execute(self, sql, *args):
        said = " ".join(str(sql).split())
        self.ran.append(said)
        if self._fail(said):
            raise sqlite3.OperationalError("database is locked")
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def upgrade(db, fail=lambda sql: False) -> list[str]:
    """Every upgrade the hub makes at start, on its own connection."""
    raw = sqlite3.connect(db, timeout=0.05)
    raw.row_factory = sqlite3.Row
    conn = _Conn(raw, fail)
    real = hub._get_db
    hub._get_db = lambda *_a, **_k: conn
    try:
        init_db(db)
        api_v1.init_api_tables(conn)
    finally:
        hub._get_db = real
        raw.close()
    return conn.ran


def steps(db) -> list[tuple[str, str]]:
    found = [m.groups() for sql in upgrade(db) if (m := STEP.search(sql))]
    assert len(found) >= 35, f"the upgrade steps were not found: {found}"
    return found


def columns(db, table) -> set[str]:
    return {r[1] for r in rows(db, f"PRAGMA table_info({table})")}


def older(db, dropped) -> None:
    """A store without these (table, column) pairs. Renamed, not dropped:
    sqlite cannot drop a column whose definition ends in a comment."""
    conn = sqlite3.connect(db)
    for table, column in dropped:
        conn.execute(f"ALTER TABLE {table} RENAME COLUMN {column} TO old_{column}")
    conn.commit()
    conn.close()


@pytest.fixture
def db(tmp_path):
    return tmp_path / "hub.db"


# ---- falsifiers -------------------------------------------------------------


def test_no_step_that_failed_is_passed_over(db):
    passed_over = []
    for table, column in steps(db):
        want = f"ALTER TABLE {table} ADD COLUMN {column} "
        try:
            upgrade(db, lambda sql, want=want: want in sql + " ")
        except Exception as e:  # noqa: BLE001
            assert want.strip() in " ".join(str(e).split()), (
                f"the start failed without naming the statement: {e!r}")
        else:
            passed_over.append(f"{table}.{column}")
    assert passed_over == []


def test_the_hub_does_not_start_when_one_locked_moment_cost_it_a_column(db):
    """The store is held by another writer for two steps of the start, and let
    go again: the rest of the start goes through."""
    init_db(db)
    older(db, [("messages", "offered_at"), ("agents", "broadcast_offered_id")])
    writer = sqlite3.connect(db, isolation_level=None)

    def held(sql):
        if "ADD COLUMN offered_at" in sql:
            writer.execute("BEGIN IMMEDIATE")
        elif writer.in_transaction and "ADD COLUMN broadcast_offered_id" not in sql:
            writer.execute("ROLLBACK")
        return False

    started = True
    try:
        upgrade(db, held)
    except Exception as e:  # noqa: BLE001
        started = False
        assert "locked" in str(e)
    finally:
        writer.close()
    missing = {"offered_at"} - columns(db, "messages")
    assert not (started and missing), f"the hub started without {missing}"
    upgrade(db)
    assert "offered_at" in columns(db, "messages"), "the next start mends it"
    assert "broadcast_offered_id" in columns(db, "agents")


def _feed(db):
    """Two lanes that lived through five broadcasts, on a store from before
    the broadcast cursor."""
    init_db(db)
    conn = sqlite3.connect(db)
    conn.executemany(
        "INSERT INTO agents (name, registered, last_seen) VALUES (?, 1, 1)",
        [("lane-a",), ("bob",)])
    conn.executemany(
        "INSERT INTO messages (ts, from_agent, channel, body) "
        "VALUES (1, 'bob', 'general', ?)", [(f"old {i}",) for i in range(5)])
    conn.commit()
    conn.close()


def test_a_start_cut_off_in_the_backfill_does_not_replay_old_broadcasts(db):
    _feed(db)
    older(db, [("agents", "last_broadcast_seen_id")])
    with contextlib.suppress(sqlite3.OperationalError, RuntimeError):
        upgrade(db, lambda sql: sql.startswith(BACKFILL))
    upgrade(db)
    assert rows(db, "SELECT DISTINCT last_broadcast_seen_id FROM agents") == [(5,)]


@pytest.mark.parametrize("fault", [
    "ALTER TABLE messages RENAME COLUMN offered_at TO gone",
    "ALTER TABLE agents RENAME COLUMN broadcast_offered_id TO gone",
    "ALTER TABLE messages RENAME TO gone",
])
def test_health_is_not_ok_when_the_inbox_cannot_be_read(db, fault):
    client = TestClient(create_server(db_path=db).streamable_http_app())
    conn = sqlite3.connect(db)
    conn.execute(fault)
    conn.commit()
    conn.close()
    answer = client.get("/health")
    assert answer.status_code == 503
    body = answer.json()
    assert body["status"] != "ok"
    assert body["commit"] and "uptime_seconds" in body, "which build is it?"


# ---- guards -----------------------------------------------------------------


def test_an_older_store_is_upgraded(db):
    dropped = steps(db)
    older(db, dropped)
    assert not [c for t, c in dropped if c in columns(db, t)]
    upgrade(db)
    assert [f"{t}.{c}" for t, c in dropped if c not in columns(db, t)] == []


def test_the_backfill_runs_only_when_the_cursor_is_new(db):
    _feed(db)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE agents SET last_broadcast_seen_id = 3")
    conn.commit()
    conn.close()
    upgrade(db)
    assert rows(db, "SELECT DISTINCT last_broadcast_seen_id FROM agents") == [(3,)]


def test_an_upgraded_store_starts_while_another_writer_holds_it(db):
    """Nothing to add, so nothing to wait for: the old hub may still be
    writing while the new one starts."""
    create_server(db_path=db)
    writer = sqlite3.connect(db, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        conn = sqlite3.connect(db, timeout=0.05)
        for table, column in (("messages", "offered_at"),
                              ("agents", "last_broadcast_seen_id")):
            with pytest.raises(sqlite3.OperationalError, match="duplicate column"):
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} INTEGER")
        conn.close()
    finally:
        writer.execute("ROLLBACK")
        writer.close()


def test_health_keeps_its_answer(db):
    server = create_server(db_path=db)
    client = TestClient(server.streamable_http_app())
    asyncio.run(call(server, "register", {"name": "lane-a", "project": "p"}))
    answer = client.get("/health")
    assert answer.status_code == 200
    body = answer.json()
    assert body["status"] == "ok"
    assert set(body) == {"status", "service", "version", "commit",
                         "uptime_seconds", "started_at", "agents_bound"}
