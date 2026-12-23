"""A live lane's first key is not claimed from another machine.

A name's first claim wins its key. On the base that is anybody's: while an
unkeyed lane is working, a stranger on the network claims the lane's name,
holds its key, and the lane itself is refused from then on.

Now a first claim is compared with the machine the name's LIVE session came
from, and refused when both addresses are the private network's own and they
differ. When either is missing, or is something that names no machine (a
proxy, a docker gateway), the claim goes through and is logged as unchecked,
so a wrong setting shuts no lane out. Every claim, accepted or refused, leaves
the name and the address, so a takeover can be seen and undone with the
operator's reset.

NOT covered, on purpose: two lanes on one machine share an address, and a name
with no live session has no address to compare.

FALSIFIERS (red on the base by behaviour): the refusal through each way a
session is bound; the accepted and unchecked records.
GUARDS: the same machine; an empty seat; a proxy or missing address; the
operator; a lost answer asked again.
"""

from __future__ import annotations

import asyncio
import logging
import secrets

import pytest

from mcp_hub.server import create_server
from tests.g1_real_hub import KEY_HEADER, Sess, call, rows
from tests.test_v2fleet_i7_offline_name_needs_its_key import PEER as SWEPT_FROM
from tests.test_v2fleet_i7_offline_name_needs_its_key import _Hub, _Sess

HOME, AWAY = "100.64.0.9", "100.64.0.200"
HOME6, AWAY6 = "fd7a:115c:a1e0::9", "fd7a:115c:a1e0::200"
GATEWAY = "10.0.1.1"
TOKEN = "h2-operator-token-for-tests"
LANE = "lane-a"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("MCP_HUB_AGENT_KEYS", "observe")
    monkeypatch.setenv("MCP_HUB_OPERATOR_TOKEN", TOKEN)
    monkeypatch.setenv("MCP_HUB_URL_REBIND", "1")


@pytest.fixture
def db(tmp_path):
    return tmp_path / "hub.db"


@pytest.fixture
def server(db):
    return create_server(db_path=db)


def do(server, tool, args, **kw) -> str:
    return asyncio.run(call(server, tool, args, **kw))


def seat(server, host=HOME) -> Sess:
    sess = Sess("claude-code")
    said = do(server, "register", {"name": LANE, "project": "p"}, session=sess, host=host)
    assert said.startswith("Registered")
    return sess


def claim(server, host, **headers) -> str:
    return do(server, "claim_agent_key", {"name": LANE}, headers=headers, host=host)


def took(said) -> bool:
    return said.startswith("AGENT-KEY")


def record(db) -> list[tuple]:
    return rows(db, "SELECT name, verdict, detail FROM agent_key_events WHERE action = 'claim'")


def claimed_from(db) -> list[tuple]:
    """The lasting record of an accepted claim is the key's own row."""
    return rows(db, "SELECT name, claim_peer FROM agent_keys")


def keyed(db) -> bool:
    return rows(db, "SELECT COUNT(*) FROM agent_keys") == [(1,)]


@pytest.mark.parametrize("home, away", [(HOME, AWAY), (HOME6, AWAY6)])
def test_another_machine_cannot_claim_a_live_lanes_name(server, db, home, away):
    seat(server, home)
    said = claim(server, away)
    assert said.startswith("REFUSED") and home not in said, said
    assert not keyed(db)
    [(name, verdict, detail)] = record(db)
    assert (name, verdict) == (LANE, "refused") and away in detail and home in detail


def test_after_the_refusal_the_lane_itself_can_claim(server):
    seat(server)
    claim(server, AWAY)
    assert took(claim(server, HOME))


def test_a_seat_bound_by_a_tool_call_has_an_address_too(server, db):
    seat(server, AWAY)
    server._hub_registry.unbind_name(LANE)
    do(server, "get_messages", {"agent_name": LANE}, session=Sess("claude-code"), host=HOME)
    assert server._hub_registry.get(LANE) is not None
    assert claim(server, AWAY).startswith("REFUSED") and not keyed(db)


async def test_a_seat_bound_by_the_address_sweep_has_an_address_too(db):
    h = _Hub(db)
    await call(h.server, "register", {"name": LANE, "project": "p"})
    h.registry.unbind_name(LANE)
    sess = _Sess()
    await h.request(h.connect(sess), agent=LANE)
    await h.sweep()
    assert h.registry.get(LANE) is sess
    said = await call(h.server, "claim_agent_key", {"name": LANE}, host=AWAY)
    assert said.startswith("REFUSED"), said
    assert took(await call(h.server, "claim_agent_key", {"name": LANE}, host=SWEPT_FROM))


def test_the_same_machine_claims_and_the_record_names_it(server, db, caplog):
    seat(server)
    with caplog.at_level(logging.INFO, logger="mcp_hub.server"):
        assert took(claim(server, HOME))
    assert claimed_from(db) == [(LANE, HOME)] and record(db) == []
    assert any("claimed" in r.getMessage() and LANE in r.getMessage()
               and HOME in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("home, away", [
    (GATEWAY, AWAY), (HOME, GATEWAY), (None, AWAY), (HOME, None),
    ("192.168.1.4", AWAY), (HOME, "not-an-address"),
    (HOME, HOME6)])     # one machine has one address of each kind
def test_addresses_that_cannot_be_compared_let_the_claim_through_and_says_so(
        server, db, home, away, caplog):
    seat(server, home)
    with caplog.at_level(logging.INFO, logger="mcp_hub.server"):
        assert took(claim(server, away))
    [(name, verdict, detail)] = record(db)
    assert (name, verdict) == (LANE, "claimed-unchecked")
    assert str(away or "no address") in detail and str(home or "no address") in detail
    assert any(LANE in r.getMessage() and str(away or "no address") in r.getMessage()
               for r in caplog.records)


def test_a_name_with_no_live_session_is_claimed_as_before(server, db):
    seat(server)
    server._hub_registry.unbind_name(LANE)
    assert took(claim(server, AWAY))
    assert claimed_from(db) == [(LANE, AWAY)]


def test_the_operator_may_claim_from_anywhere(server):
    seat(server)
    assert took(claim(server, AWAY, **{"x-mcp-hub-operator-token": TOKEN}))


def test_a_lost_answer_asked_again_is_not_a_second_claim(server, db):
    seat(server)
    key = secrets.token_hex(32)
    for _ in range(2):
        assert took(claim(server, HOME, **{KEY_HEADER: key}))
    assert claimed_from(db) == [(LANE, HOME)] and record(db) == []


def test_a_name_live_on_two_machines_is_claimed_from_either(server, db):
    """Both sessions carry the name, so either machine is the lane's."""
    seat(server, AWAY)
    seat(server, HOME)
    assert claim(server, "100.64.0.77").startswith("REFUSED") and not keyed(db)
    assert took(claim(server, AWAY))
