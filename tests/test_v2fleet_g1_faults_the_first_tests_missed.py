"""One case for each planted fault the two g1 test files did not catch
(features-json's extra cases, p674, 2026-12-22).

GUARDS, all of them: green where the g1 fixes are, each red under its fault.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
from types import SimpleNamespace

import pytest

from mcp_hub import cli
from mcp_hub.server import create_server
from tests.g1_real_hub import KEY_HEADER, Sess, call, install, rows

LANE, OTHER_KEY = "lane-a", "cd" * 32


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("MCP_HUB_AGENT_KEYS", "observe")
    for name in ("MCP_HUB_OPERATOR_TOKEN", "MCP_HUB_DEFER_LOW"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def db(tmp_path):
    return tmp_path / "hub.db"


@pytest.fixture
def server(db):
    return create_server(db_path=db)


def keyed(server, *names):
    """Each name claimed and armed by a session elsewhere; no key file here."""
    async def go():
        for name in names:
            said = await call(server, "claim_agent_key", {"name": name})
            key = cli.re.search(r"AGENT-KEY: ([0-9a-f]{64})", said).group(1)
            await call(server, "register", {"name": name, "project": "p"},
                       {KEY_HEADER: key}, Sess("claude-code"))
    asyncio.run(go())


def stop(monkeypatch, capsys, name=LANE, session="s1", active=False):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
        {"session_id": session, "stop_hook_active": active})))
    capsys.readouterr()
    assert cli.stop_hook_command(SimpleNamespace(
        name=name, project="p", hub_url="http://hub.invalid/mcp")) == 0
    out = capsys.readouterr()
    return out.out.strip(), out.err


def ensure(force=False):
    return cli.agent_key_command(argparse.Namespace(
        action="ensure", name=LANE, project=None, force=force,
        hub_url="http://hub.invalid/mcp"))


def key_file():
    return cli._agent_key_file(LANE)


def held():
    return key_file().read_text() if key_file().exists() else ""


def hub_holds_ours(db):
    return rows(db, "SELECT key_hash FROM agent_keys WHERE name = ?", LANE) == [
        (hashlib.sha256(held().encode()).hexdigest(),)]


def reset(server):
    asyncio.run(server._tool_manager.call_tool(
        "reset_agent_key", {"name": LANE}, context=None))


# ---- the refused inbox read -------------------------------------------------


def test_a_refusal_is_told_beside_an_already_delivered_spool(server, monkeypatch, capsys):
    monkeypatch.setenv("MCP_HUB_DEFER_LOW", "1")
    keyed(server, LANE)
    install(monkeypatch, server)
    line = "[21:00] **bob** ⟨hub.msg/1?id=1⟩: (already delivered live — see above)"
    assert cli._spool_append(LANE, line)
    assert cli._all_already_delivered(line), "this line is no longer the hub's form"
    assert "would not let" in stop(monkeypatch, capsys)[0]


def test_two_lanes_on_one_box_are_each_told_once(server, monkeypatch, capsys):
    keyed(server, "lane-a", "lane-b")
    install(monkeypatch, server)
    told = [bool(stop(monkeypatch, capsys, name, session)[0])
            for name, session in (("lane-a", "s1"), ("lane-b", "s2")) * 2]
    assert told == [True, True, False, False]


def test_the_refusal_is_logged_every_time(server, monkeypatch, capsys):
    keyed(server, LANE)
    install(monkeypatch, server)
    assert all("inbox read refused" in stop(monkeypatch, capsys)[1] for _ in range(2))


def test_the_drain_record_names_the_cause(server, monkeypatch, capsys):
    keyed(server, LANE)
    install(monkeypatch, server)
    records = []
    monkeypatch.setattr(cli, "_log_activity", records.append)
    stop(monkeypatch, capsys)
    assert [r["cause"] for r in records if r.get("kind") == "drain"] == ["refused_first"]


def test_first_met_in_a_refired_stop_it_waits_for_the_next(server, monkeypatch, capsys):
    keyed(server, LANE)
    install(monkeypatch, server)
    told = [bool(stop(monkeypatch, capsys, active=again)[0]) for again in (True, False)]
    assert told == [False, True]


def test_an_unwritable_marker_does_not_loop(server, monkeypatch, capsys):
    keyed(server, LANE)
    install(monkeypatch, server)
    cli._refused_read_marker(LANE).mkdir(parents=True)
    told = [bool(stop(monkeypatch, capsys, active=again)[0]) for again in (False, True, True)]
    assert told == [True, False, False]


# ---- the lost claim answer --------------------------------------------------


def test_a_refused_force_leaves_the_held_key_held(server, db, monkeypatch):
    install(monkeypatch, server)
    assert ensure() == 0
    key = held()
    assert ensure(force=True) == 1 and held() == key
    assert ensure() == 0 and held() == key and hub_holds_ours(db)


def test_an_answer_that_is_neither_yes_nor_no_keeps_the_key(server, db, monkeypatch):
    install(monkeypatch, server)
    real = cli._claim_agent_key

    async def garbled(url, name):
        await real(url, name)
        return "502 Bad Gateway"

    monkeypatch.setattr(cli, "_claim_agent_key", garbled)
    assert ensure() == 1 and not held()
    monkeypatch.setattr(cli, "_claim_agent_key", real)
    assert ensure() == 0 and hub_holds_ours(db)


def test_a_yes_for_another_key_is_not_a_yes(monkeypatch):
    async def other(_url, _name):
        return "AGENT-KEY-HELD: " + "0" * 64

    monkeypatch.setattr(cli, "_claim_agent_key", other)
    assert ensure() == 1 and not held()


def test_a_lost_answer_to_force_is_mended_by_the_next_plain_ensure(server, db, monkeypatch):
    lose = set()
    install(monkeypatch, server, lose=lose)
    assert ensure() == 0
    reset(server)
    lose.add("claim_agent_key")
    assert ensure(force=True) == 0 and not hub_holds_ours(db)
    lose.clear()
    assert ensure() == 0 and hub_holds_ours(db)


def test_two_starts_share_the_first_pending_key(monkeypatch, tmp_path):
    pending = tmp_path / "d" / "x.pending"
    pending.parent.mkdir()

    def another_start_got_there_first(_n=32):
        pending.write_text(OTHER_KEY)
        return "ab" * 32

    monkeypatch.setattr(cli.secrets, "token_hex", another_start_got_there_first)
    assert cli._offer_key(pending) == OTHER_KEY and pending.read_text() == OTHER_KEY


def test_another_start_that_finished_first_reads_as_held(server, monkeypatch, capsys):
    keyed(server, LANE)
    install(monkeypatch, server, before=lambda _tool: key_file().write_text(OTHER_KEY))
    assert ensure() == 0 and held() == OTHER_KEY
    assert "held" in capsys.readouterr().out


def test_a_refused_force_is_loud(server, monkeypatch, capsys):
    install(monkeypatch, server)
    assert ensure() == 0
    capsys.readouterr()
    assert ensure(force=True) == 1 and "already holds" in capsys.readouterr().err


def test_a_key_that_cannot_be_saved_is_an_error_and_the_hub_is_not_asked(server, monkeypatch):
    calls = install(monkeypatch, server)

    def full(*_a, **_k):
        raise OSError("full")

    monkeypatch.setattr(cli, "_write_key_file", full)
    assert ensure() == 1 and calls == []


@pytest.mark.parametrize("junk", ["", "garbage"])
def test_a_damaged_pending_file_is_replaced(server, db, monkeypatch, junk):
    install(monkeypatch, server)
    pending = cli._pending_key_file(key_file())
    pending.parent.mkdir(parents=True, exist_ok=True)
    pending.write_text(junk)
    assert ensure() == 0 and hub_holds_ours(db)
