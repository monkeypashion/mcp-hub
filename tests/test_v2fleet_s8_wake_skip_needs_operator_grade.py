"""v2-fleet step 8, F65 / T80: only the VERIFIED operator skips wake-batching.

On the base send, broadcast and post skip wake-batching for any from_agent
named "operator-console" or "operator", a name anyone can register: with no
operator token configured, a normal message from that name wakes its
recipient at once. Now each site tests the grade already in scope:
grade == "operator-verified" (the token header matched). Urgent still wakes,
and so does a reply to the recipient's last turn, as today.

Recipient R is bound to a recording push and idle; a wake is a push to R.

FALSIFIERS (red on the base by behaviour): W3 at all three sites, for an
unbound sender and for a session BOUND as the operator name (the mutant
"grade compared to 'session-verified'" passes the unbound case only).
GUARDS: W1 (a token is configured and a bound `operator` sends with no
header: the base already refuses it, and nothing wakes R; kept so the
change cannot open it), the verified operator waking R at once at all three
sites, urgent from anyone, a reply to R's last turn.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from mcp_hub.server import create_server

OP_HEADER = "x-mcp-hub-operator-token"
TOKEN = "s8-operator-token-for-tests"
SITES = ("send", "broadcast", "post")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("MCP_HUB_AGENT_KEYS", "observe")
    monkeypatch.delenv("MCP_HUB_OPERATOR_TOKEN", raising=False)


@pytest.fixture
def server(tmp_path: Path):
    srv = create_server(db_path=tmp_path / "hub.db")
    srv._s8_db = tmp_path / "hub.db"
    return srv


class _Sess:
    def __init__(self, client_name: str = "claude-code") -> None:
        self._write_stream = object()
        self.client_params = SimpleNamespace(
            clientInfo=SimpleNamespace(name=client_name))

    async def send_ping(self):
        return None

    async def send_notification(self, notification, *a, **k):
        return None


class _Req:
    def __init__(self, headers):
        self.headers = {k.lower(): v for k, v in headers.items()}
        self.client = SimpleNamespace(host="100.64.0.9", port=1)


class _Ctx:
    def __init__(self, session=None, headers=None):
        self.session = session or _Sess()
        self.request_context = SimpleNamespace(request=_Req(headers or {}))


def _text(result) -> str:
    if isinstance(result, str):
        return result
    for block in getattr(result, "content", None) or result:
        if hasattr(block, "text"):
            return block.text
    return str(result)


async def _call(server, name, args, ctx=None) -> str:
    return _text(await server._tool_manager.call_tool(name, args, context=ctx))


async def _recipient(server):
    """R: bound, subscribed to #ops, in the fleet."""
    out = await _call(server, "register",
                      {"name": "r-lane", "project": "p", "squads": "sq"},
                      _Ctx(_Sess()))
    assert out.startswith("Registered"), out
    await _call(server, "create_channel",
                {"name": "ops", "created_by": "r-lane"})
    await _call(server, "subscribe_channel",
                {"name": "r-lane", "channel": "ops"})


def _args(site: str, sender: str, priority: str, body: str) -> dict:
    if site == "send":
        return {"from_agent": sender, "to": "r-lane", "message": body,
                "priority": priority}
    if site == "broadcast":
        return {"from_agent": sender, "message": body, "priority": priority,
                "scope": "fleet"}
    return {"from_agent": sender, "channel": "ops", "message": body,
            "priority": priority}


async def _woke_r(server, site, sender, ctx, priority="normal") -> bool:
    push = AsyncMock(return_value=True)
    with patch.object(server._hub_registry, "push", push):
        out = await _call(server, site,
                          _args(site, sender, priority, f"{site}-body"), ctx)
    names = [c.args[0] if c.args else c.kwargs.get("name")
             for c in push.call_args_list]
    return "r-lane" in names, out


# =============================================================================
# FALSIFIERS: no token configured, the name alone
# =============================================================================


@pytest.mark.parametrize("site", SITES)
@pytest.mark.parametrize("sender", ["operator-console", "operator"])
async def test_w3_the_name_alone_is_batched_unbound(server, site, sender):
    await _recipient(server)
    woke, out = await _woke_r(server, site, sender, _Ctx())
    assert not out.startswith("REFUSED"), out
    assert not woke, f"{site} from an unverified {sender!r} woke R: {out}"


@pytest.mark.parametrize("site", SITES)
async def test_w3_a_session_bound_as_the_operator_is_batched(server, site):
    await _recipient(server)
    sess = _Sess()
    out = await _call(server, "register", {"name": "operator", "project": "p"},
                      _Ctx(sess))
    assert out.startswith("Registered"), out
    woke, out = await _woke_r(server, site, "operator", _Ctx(sess))
    assert not out.startswith("REFUSED"), out
    assert not woke, f"{site} from a session bound as 'operator' woke R: {out}"


# =============================================================================
# GUARDS
# =============================================================================


@pytest.mark.parametrize("site", SITES)
async def test_w1_token_configured_a_bound_operator_without_it_wakes_no_one(
    server, site, monkeypatch
):
    await _recipient(server)
    monkeypatch.setenv("MCP_HUB_OPERATOR_TOKEN", TOKEN)
    sess = _Sess()
    await _call(server, "register", {"name": "operator", "project": "p"},
                _Ctx(sess))
    woke, out = await _woke_r(server, site, "operator", _Ctx(sess))
    assert not woke, out


@pytest.mark.parametrize("site", SITES)
async def test_guard_the_verified_operator_wakes_at_once(
    server, site, monkeypatch
):
    await _recipient(server)
    monkeypatch.setenv("MCP_HUB_OPERATOR_TOKEN", TOKEN)
    woke, out = await _woke_r(server, site, "operator-console",
                              _Ctx(headers={OP_HEADER: TOKEN}))
    assert woke, out


@pytest.mark.parametrize("site", SITES)
async def test_guard_urgent_from_anyone_wakes(server, site):
    await _recipient(server)
    await _call(server, "register", {"name": "plain-a", "project": "p"})
    woke, out = await _woke_r(server, site, "plain-a", _Ctx(), "urgent")
    assert woke, out


async def test_guard_a_reply_to_rs_last_turn_wakes(server):
    await _recipient(server)
    await _call(server, "register", {"name": "plain-a", "project": "p"})
    await _call(server, "send", {"from_agent": "r-lane", "to": "plain-a",
                                 "message": "q?"}, _Ctx())
    conn = sqlite3.connect(server._s8_db)
    mid = conn.execute(
        "SELECT id FROM messages WHERE from_agent='r-lane' AND body='q?'"
    ).fetchone()[0]
    ref = f"hub.msg/1?id={mid}"
    push = AsyncMock(return_value=True)
    with patch.object(server._hub_registry, "push", push):
        out = await _call(server, "send", {
            "from_agent": "plain-a", "to": "r-lane", "message": "a.",
            "priority": "normal", "in_reply_to": ref}, _Ctx())
    assert "reply-wake fired" in out, out
