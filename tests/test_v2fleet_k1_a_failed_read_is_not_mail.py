"""A hub read that FAILED is not mail.

When a hub tool raises, the client does not see an exception: it gets an
ordinary answer marked `isError`, whose text says "Error executing tool ...".
On the base the Stop hook takes that text for a message. It blocks the Stop to
show it, the model answers, the next Stop reads the same fault, and so on: a
fault on the hub becomes a loop in every lane. The retries written for a failed
read never run either, because they wait for an exception.

Driven through the real MCP client and server, so the error answers are the
ones a lane would get.

FALSIFIERS (red on the base by behaviour): a store the inbox cannot be read
from; a failed broadcast read beside good mail; a failed first try; a failed
list_agents.
GUARDS: the mail is still there once the hub is mended; mail that quotes an
error is still mail.
"""

from __future__ import annotations

import asyncio
import io
import json
import sqlite3
from types import SimpleNamespace

import mcp
import mcp.client.streamable_http as streamable_http
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

import mcp_hub.server as hub
from mcp_hub import cli
from mcp_hub.server import create_server
from tests.g1_real_hub import call, rows

LANE = "lane-a"
FAULT = "Error executing tool"


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_HUB_AGENT_KEYS", "observe")
    monkeypatch.setenv("MCP_HUB_STATE_DIR", str(tmp_path / "state"))
    for name in ("MCP_HUB_OPERATOR_TOKEN", "MCP_HUB_DEFER_LOW"):
        monkeypatch.delenv(name, raising=False)
    records: list[dict] = []
    monkeypatch.setattr(cli, "_log_activity", records.append)
    return records


@pytest.fixture
def drains(_env):
    return _env


@pytest.fixture
def db(tmp_path):
    return tmp_path / "hub.db"


@pytest.fixture
def server(db, monkeypatch):
    server = create_server(db_path=db)
    for name in (LANE, "bob"):
        do(server, "register", {"name": name, "project": "p", "squads": "sq"})

    class _Client:
        """cli's `ClientSession`, joined to `server` by the real protocol."""

        def __init__(self, *_a, **_k):
            self._link = create_connected_server_and_client_session(
                server._mcp_server)

        async def __aenter__(self):
            self._session = await self._link.__aenter__()
            return self

        async def __aexit__(self, *exc):
            return await self._link.__aexit__(*exc)

        async def initialize(self):
            return None  # the link has done it

        async def call_tool(self, name, args):
            return await self._session.call_tool(name, args)

    class _Http:
        async def __aenter__(self):
            return None, None, None

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(mcp, "ClientSession", _Client)
    monkeypatch.setattr(streamable_http, "streamablehttp_client",
                        lambda *_a, **_k: _Http())
    return server


def do(server, tool, args) -> str:
    return asyncio.run(call(server, tool, args))


def dm(server, text):
    do(server, "send", {"from_agent": "bob", "to": LANE, "message": text})


def cast(server, text):
    do(server, "broadcast", {"from_agent": "bob", "message": text, "scope": "sq"})


def stop(monkeypatch, capsys, again=False, said=None) -> str:
    """One run of the lane's Stop hook: what it prints, "" for "you may stop".
    `said` collects what it wrote to stderr."""
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
        {"session_id": "s1", "stop_hook_active": again})))
    capsys.readouterr()
    assert cli.stop_hook_command(SimpleNamespace(
        name=LANE, project="p", hub_url="http://hub.invalid/mcp")) == 0
    captured = capsys.readouterr()
    if said is not None:
        said.append(captured.err)
    out = captured.out.strip()
    return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""


def alter(db, sql):
    """On the hub's own connection: a read that failed half-way leaves its
    transaction open there, and that shuts out any other writer."""
    conn = hub._get_db(db)
    conn.execute(sql)
    conn.commit()


def fail(server, tool, when=lambda args: True):
    """Make one hub tool raise. Returns the calls it was given."""
    real, seen = server._tool_manager._tools[tool].fn, []

    def _fn(**args):
        seen.append(args)
        if when(args):
            raise sqlite3.OperationalError("database is locked")
        return real(**args)

    server._tool_manager._tools[tool].fn = _fn
    return seen


# ---- falsifiers -------------------------------------------------------------


@pytest.mark.parametrize("again", [False, True])
def test_an_inbox_that_cannot_be_read_lets_the_lane_stop(
        server, db, drains, monkeypatch, capsys, again):
    dm(server, "the plan changed")
    alter(db, "ALTER TABLE messages RENAME COLUMN offered_at TO gone")
    assert stop(monkeypatch, capsys, again) == ""
    assert [(d["surfaced"], d["error"]) for d in drains] == [(False, True)]


def test_a_failed_broadcast_read_does_not_ride_on_the_mail(
        server, db, monkeypatch, capsys):
    dm(server, "the plan changed")
    fail(server, "get_broadcasts_for_agent")
    said = []
    shown = stop(monkeypatch, capsys, said=said)
    assert "the plan changed" in shown and FAULT not in shown
    assert "broadcasts not read" in said[0], "it failed without a word"
    assert rows(db, "SELECT read FROM messages WHERE to_agent = ?", LANE) == [(1,)]
    assert stop(monkeypatch, capsys) == ""


@pytest.mark.parametrize("tool, put", [
    ("get_messages", dm), ("get_broadcasts_for_agent", cast)])
def test_a_failed_first_try_is_tried_again(
        server, monkeypatch, capsys, tool, put):
    put(server, "the plan changed")
    seen = fail(server, tool, when=lambda args: bool(args.get("rendered_refs")))
    shown = stop(monkeypatch, capsys)
    assert "the plan changed" in shown and FAULT not in shown
    assert len(seen) == 2


def test_a_failed_list_agents_does_not_read_as_offline(
        server, monkeypatch, capsys):
    fail(server, "list_agents")
    assert stop(monkeypatch, capsys) == ""


# ---- guards -----------------------------------------------------------------


def test_the_mail_is_shown_once_the_hub_is_mended(
        server, db, monkeypatch, capsys):
    dm(server, "the plan changed")
    cast(server, "to the squad")
    alter(db, "ALTER TABLE messages RENAME COLUMN offered_at TO gone")
    stop(monkeypatch, capsys)
    alter(db, "ALTER TABLE messages RENAME COLUMN gone TO offered_at")
    shown = stop(monkeypatch, capsys)
    assert "the plan changed" in shown and "to the squad" in shown


def test_mail_that_quotes_an_error_is_still_mail(server, monkeypatch, capsys):
    dm(server, f"{FAULT} get_messages: no such column: offered_at")
    assert FAULT in stop(monkeypatch, capsys)
