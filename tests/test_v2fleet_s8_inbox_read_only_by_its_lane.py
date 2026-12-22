"""v2-fleet step 8, F62 / T77: a lane's inbox is read only by that lane.

On the base, a caller presenting no key (or another lane's key) drains a
keyed lane's inbox in observe mode: the rows come back and are marked read,
so the owner's next drain finds nothing. Observe recorded a would-refuse row
and let the read through, and an UNARMED name was not even recorded.

THE RULE (one rule, not the enforce switch): a KEYED name (an agent_keys
row, while MCP_HUB_AGENT_KEYS is not off) is served only by (1) the session
bound to it, (2) a request presenting its key, or (3) the verified operator.
Armed or not, in observe as in enforce. An UNKEYED name keeps today's
behaviour (the stated residual). With the mode off nothing changes.

Every case runs over the HTTP context (a request carrying, or not carrying,
the key header), never ctx=None, which is in-process trust and passes all.

FALSIFIERS (red on the base by behaviour): A1, A2, A3.
GUARDS (green before and after): G1, G-bound, G4, G5, G-off.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcp_hub.server import create_server

KEY_HEADER = "x-mcp-hub-agent-key"
OP_HEADER = "x-mcp-hub-operator-token"
MODE_ENV = "MCP_HUB_AGENT_KEYS"
TOKEN = "s8-operator-token-for-tests"
KEY_RE = re.compile(r"AGENT-KEY: ([0-9a-f]{64})")
READERS = ("get_messages", "unread_ids", "get_broadcasts_for_agent")


@pytest.fixture(autouse=True)
def _observe(monkeypatch):
    monkeypatch.setenv(MODE_ENV, "observe")
    monkeypatch.setenv("MCP_HUB_OPERATOR_TOKEN", TOKEN)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "hub.db"


@pytest.fixture
def server(db: Path):
    return create_server(db_path=db)


class _Sess:
    _write_stream = object()

    def __init__(self, client_name: str = "") -> None:
        self.sent: list[object] = []
        if client_name:
            self.client_params = SimpleNamespace(
                clientInfo=SimpleNamespace(name=client_name))

    async def send_ping(self):
        return None

    async def send_notification(self, notification, *a, **k):
        self.sent.append(notification)


class _Req:
    def __init__(self, headers: dict[str, str]):
        self.headers = {k.lower(): v for k, v in headers.items()}
        self.client = SimpleNamespace(host="100.64.0.9", port=1)


class _Ctx:
    """An HTTP request's context: a transport session plus its headers."""

    def __init__(self, session=None, headers: dict[str, str] | None = None):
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


def _conn(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    return conn


def _unread(db: Path, to: str) -> int:
    return _conn(db).execute(
        "SELECT COUNT(*) FROM messages WHERE to_agent=? AND read=0", (to,)
    ).fetchone()[0]


def _cursor(db: Path, name: str):
    return _conn(db).execute(
        "SELECT last_broadcast_seen_id FROM agents WHERE name=?", (name,)
    ).fetchone()[0]


async def _claim(server, name) -> str:
    out = await _call(server, "claim_agent_key", {"name": name}, _Ctx())
    m = KEY_RE.search(out)
    assert m, out
    return m.group(1)


async def _keyed(server, name, *, arm=True):
    """A keyed lane: claimed by its CLI; armed when its interactive session
    registers presenting the key. Unarmed: the session registered first and
    the key was claimed after (the rollout's steady state)."""
    sess = _Sess("claude-code")
    if arm:
        key = await _claim(server, name)
        out = await _call(server, "register",
                          {"name": name, "project": "p", "squads": "sq"},
                          _Ctx(sess, {KEY_HEADER: key}))
    else:
        out = await _call(server, "register",
                          {"name": name, "project": "p", "squads": "sq"},
                          _Ctx(sess))
        key = await _claim(server, name)
    assert out.startswith("Registered"), out
    return key, sess


async def _world(server, *, arm=True):
    """keyed-x (3 unread DMs, one unseen broadcast), keyed-y, plain-z
    (unkeyed, 2 unread)."""
    kx, sx = await _keyed(server, "keyed-x", arm=arm)
    ky, sy = await _keyed(server, "keyed-y")
    await _call(server, "register",
                {"name": "plain-z", "project": "p", "squads": "sq"})
    for i in range(3):
        await _call(server, "send", {"from_agent": "plain-z", "to": "keyed-x",
                                     "message": f"for-x-{i}"})
    for i in range(2):
        await _call(server, "send", {"from_agent": "keyed-y", "to": "plain-z",
                                     "message": f"for-z-{i}"})
    await _call(server, "broadcast", {"from_agent": "keyed-y",
                                      "message": "squad-news", "scope": "sq"})
    return kx, sx, ky, sy


async def _all_refused(server, db, ctx_factory):
    cursor0 = _cursor(db, "keyed-x")
    for tool in READERS:
        out = await _call(server, tool, {"agent_name": "keyed-x"},
                          ctx_factory())
        assert out.startswith("REFUSED"), (tool, out)
        assert "present this name's key" in out, (tool, out)
        assert "register" in out, (tool, out)
        assert "for-x-" not in out and "squad-news" not in out, (tool, out)
    assert _unread(db, "keyed-x") == 3, "a refused read marked rows read"
    assert _cursor(db, "keyed-x") == cursor0, "a refused read moved the cursor"


# =============================================================================
# FALSIFIERS
# =============================================================================


async def test_a1_no_proof_no_read(server, db):
    await _world(server)
    await _all_refused(server, db, lambda: _Ctx())


async def test_a2_another_lanes_key_is_not_this_lanes(server, db):
    _kx, _sx, ky, _sy = await _world(server)
    await _all_refused(server, db, lambda: _Ctx(headers={KEY_HEADER: ky}))


async def test_a3_the_mode_is_not_the_switch_unarmed_in_observe(server, db):
    await _world(server, arm=False)
    row = _conn(db).execute(
        "SELECT armed_at FROM agent_keys WHERE name='keyed-x'").fetchone()
    assert row is not None and not row[0], "keyed-x should be keyed, unarmed"
    await _all_refused(server, db, lambda: _Ctx())


# =============================================================================
# GUARDS
# =============================================================================


async def test_g1_the_stop_hooks_drain_presenting_the_key(server, db):
    kx, *_ = await _world(server)
    out = await _call(server, "get_messages", {"agent_name": "keyed-x",
                                             "mark_idle": True},
                      _Ctx(headers={KEY_HEADER: kx}))
    assert "for-x-0" in out and "for-x-2" in out, out
    assert _unread(db, "keyed-x") == 0


async def test_g_bound_the_lanes_own_session(server, db):
    _kx, sx, *_ = await _world(server)
    out = await _call(server, "get_messages", {"agent_name": "keyed-x"},
                      _Ctx(sx))
    assert "for-x-1" in out, out
    out = await _call(server, "get_broadcasts_for_agent",
                      {"agent_name": "keyed-x"}, _Ctx(sx))
    assert "squad-news" in out, out


async def test_g4_an_unkeyed_lane_as_today(server, db):
    await _world(server)
    out = await _call(server, "get_messages", {"agent_name": "plain-z",
                                             "mark_idle": True},
                      _Ctx())
    assert "for-z-0" in out and "for-z-1" in out, out
    assert _unread(db, "plain-z") == 0


async def test_g5_the_verified_operator(server, db):
    await _world(server)
    out = await _call(server, "get_messages", {"agent_name": "keyed-x"},
                      _Ctx(headers={OP_HEADER: TOKEN}))
    assert "for-x-0" in out, out


async def test_g_off_mode_off_serves_as_on_the_base(server, db, monkeypatch):
    await _world(server)
    monkeypatch.setenv(MODE_ENV, "off")
    out = await _call(server, "unread_ids", {"agent_name": "keyed-x"}, _Ctx())
    assert not out.startswith("REFUSED"), out
    out = await _call(server, "get_messages", {"agent_name": "keyed-x"},
                      _Ctx())
    assert "for-x-0" in out, out
