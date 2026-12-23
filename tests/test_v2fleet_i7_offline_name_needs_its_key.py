"""Roadmap item 7: an OFFLINE lane's name is not taken without its key.

Step 8 (F64) protects a keyed name while its seat is LIVE. On the base an
EMPTY seat (never bound since the hub started, or bound to a session that has
gone) is open: a session with no key takes the name through register(), any
tool call naming the lane, or ?agent= and the sweep. It is then the bound
session, which is one of THE RULE's three doors, so it reads the inbox.

Now an ARMED name (its lane has registered with its key at least once), live
or empty, in observe as in enforce, is bound only by a caller presenting its
key, by the verified operator, or by the session already holding it. A
refused register names the fix and leaves the lane one low-priority notice. A
keyless tool call still runs; it binds nothing.

Not covered, on purpose: a keyed name that never armed. Its lane's session may
not carry the key yet, and a deploy empties every seat, so closing it would
cut that lane off. It closes by itself at the lane's first keyed register. An
UNKEYED name, and mode off, keep today's behaviour.

FALSIFIERS (red on the base by behaviour): the three doors, the inbox, the
hub restart, the wrong key, the first keyed register closing the name.
GUARDS: the key binds an empty seat through each door, also right after a hub
restart; the verified operator; a bound session registers again without the
key; a keyed, never-armed name is not locked out; unkeyed; mode off.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import anyio
import pytest
from mcp.server.streamable_http import GET_STREAM_KEY

import mcp_hub.server as hub
from mcp_hub.server import create_server

pytestmark = pytest.mark.anyio

KEY_HEADER = "x-mcp-hub-agent-key"
OP_HEADER = "x-mcp-hub-operator-token"
MODE_ENV = "MCP_HUB_AGENT_KEYS"
TOKEN = "s8-operator-token-for-tests"
PEER = "100.64.0.78"
KEY_RE = re.compile(r"AGENT-KEY: ([0-9a-f]{64})")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv(MODE_ENV, "observe")
    monkeypatch.setenv("MCP_HUB_URL_REBIND", "1")
    monkeypatch.setenv("MCP_HUB_OPERATOR_TOKEN", TOKEN)


class _Sess:
    """A ServerSession stand-in: its write stream is its identity."""

    def __init__(self, client_name: str = "claude-code") -> None:
        self._write_stream = object()
        self.sent: list[object] = []
        if client_name:
            self.client_params = SimpleNamespace(
                clientInfo=SimpleNamespace(name=client_name))

    async def send_ping(self):
        return None

    async def send_notification(self, notification, *a, **k):
        self.sent.append(notification)


class _Transport:
    def __init__(self, sess: _Sess, get: bool = True) -> None:
        self._write_stream = sess._write_stream
        self._request_streams = {GET_STREAM_KEY: object()} if get else {}
        self.is_terminated = False


class _Req:
    def __init__(self, headers: dict[str, str]):
        self.headers = {k.lower(): v for k, v in headers.items()}
        self.client = SimpleNamespace(host=PEER, port=1)


class _Ctx:
    def __init__(self, session=None, headers: dict[str, str] | None = None):
        self.session = session or _Sess("")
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


async def _receive():
    return {"type": "http.request", "body": b"", "more_body": False}


async def _send(_message):
    return None


class _Hub:
    """One hub process with a real session-manager table."""

    def __init__(self, db: Path) -> None:
        self.db = db
        self.server = create_server(db_path=db)
        self.server.streamable_http_app()
        self.manager = self.server.session_manager
        self.registry = self.server._hub_registry
        self.sessions: list[_Sess] = []
        self.sids: dict[int, str] = {}
        self._n = 0

    def connect(self, sess: _Sess, get: bool = True) -> str:
        self._n += 1
        sid = f"s8sid{self._n:04d}"
        self.manager._server_instances[sid] = _Transport(sess, get)
        self.sessions.append(sess)
        self.sids[id(sess)] = sid
        return sid

    def disconnect(self, sess: _Sess) -> None:
        """The client went away: its transport leaves the manager's table,
        so its binding is no longer push-deliverable."""
        self.manager._server_instances.pop(self.sids[id(sess)], None)

    async def request(self, sid: str, key: str | None = None,
                      agent: str = "") -> None:
        headers = [(b"mcp-session-id", sid.encode())]
        if key is not None:
            headers.append((KEY_HEADER.encode(), key.encode("latin-1")))
        scope = {
            "type": "http", "method": "POST", "path": "/mcp",
            "query_string": (f"agent={agent}".encode() if agent else b""),
            "headers": headers, "client": (PEER, 5555),
        }
        try:
            await self.manager.handle_request(scope, _receive, _send)
        except RuntimeError:
            pass  # no task group: the library half never runs here

    async def sweep(self, iterations: int = 2) -> None:
        real_sleep = anyio.sleep
        calls = 0

        async def fast_sleep(_delay):
            nonlocal calls
            calls += 1
            if calls > iterations:
                raise anyio.get_cancelled_exc_class()()
            await real_sleep(0)

        live = list(self.sessions)
        with patch.object(anyio, "sleep", fast_sleep), \
                patch.object(hub, "live_server_sessions", lambda: live):
            try:
                await self.server._hub_url_rebind_sweep()
            except anyio.get_cancelled_exc_class():
                pass


def _conn(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    return conn


def _hub_notices(db: Path, name: str) -> list[sqlite3.Row]:
    return _conn(db).execute(
        "SELECT body, priority FROM messages WHERE to_agent=? AND"
        " from_agent='hub' AND read=0", (name,)).fetchall()


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "hub.db"


@pytest.fixture
def h(db: Path) -> _Hub:
    return _Hub(db)


async def _claim(server, name: str) -> str:
    out = await _call(server, "claim_agent_key", {"name": name}, _Ctx())
    m = KEY_RE.search(out)
    assert m, out
    return m.group(1)


async def _seat(h: _Hub, name: str, *, arm: bool = True):
    """X keyed, held by a live, deliverable S1. Unarmed: S1 registered
    before the key was claimed."""
    s1 = _Sess()
    h.connect(s1, get=True)
    if arm:
        key = await _claim(h.server, name)
        out = await _call(h.server, "register", {"name": name, "project": "p"},
                          _Ctx(s1, {KEY_HEADER: key}))
    else:
        out = await _call(h.server, "register", {"name": name, "project": "p"},
                          _Ctx(s1))
        key = await _claim(h.server, name)
    assert out.startswith("Registered"), out
    assert h.registry.get(name) is s1
    return key, s1


def _new(h: _Hub) -> _Sess:
    s2 = _Sess()
    h.connect(s2, get=True)
    return s2


# =============================================================================
# FALSIFIERS
# =============================================================================


ARMED = pytest.mark.parametrize("arm", [True, False], ids=["armed", "unarmed"])
MODE = pytest.mark.parametrize("mode", ["observe", "enforce"])


async def _offline(h: _Hub, name: str, *, arm: bool = True) -> str:
    """X keyed, its session gone, one DM waiting. Returns the key."""
    key, s1 = await _seat(h, name, arm=arm)
    await _call(h.server, "register", {"name": "bob", "project": "p"})
    h.disconnect(s1)
    out = await _call(h.server, "send",
                      {"from_agent": "bob", "to": name, "message": "for-x-only"})
    assert not out.startswith("REFUSED"), out
    return key


async def _inbox(h: _Hub, name: str, sess: _Sess) -> str:
    return await _call(h.server, "get_messages", {"agent_name": name},
                       _Ctx(sess))


def _unread(db: Path, name: str) -> int:
    return _conn(db).execute(
        "SELECT COUNT(*) c FROM messages WHERE to_agent=? AND read=0"
        " AND body='for-x-only'", (name,)).fetchone()["c"]


@MODE
async def test_e1_register_does_not_take_an_empty_seat(
        h, db, monkeypatch, mode):
    await _offline(h, "x")
    monkeypatch.setenv(MODE_ENV, mode)
    s2 = _new(h)
    for _attempt in range(2):
        out = await _call(h.server, "register", {"name": "x", "project": "p"},
                          _Ctx(s2))
        assert out.startswith("REFUSED"), out
        assert "agent-key ensure" in out, out
    assert h.registry.get("x") is not s2, "a keyless register took x"
    assert "for-x-only" not in await _inbox(h, "x", s2)
    assert _unread(db, "x") == 1, "a refused caller marked x's DM read"


async def test_e1_the_lane_is_told_once(h, db):
    await _offline(h, "x")
    for _attempt in range(3):
        await _call(h.server, "register", {"name": "x", "project": "p"},
                    _Ctx(_new(h)))
    notices = _hub_notices(db, "x")
    assert len(notices) == 1, [n["body"] for n in notices]
    assert notices[0]["priority"] == "low"
    assert "offline" in notices[0]["body"], notices[0]["body"]


async def test_e2_a_tool_call_does_not_take_an_empty_seat(h, db):
    await _offline(h, "x")
    s2 = _new(h)
    out = await _call(h.server, "send",
                      {"from_agent": "x", "to": "bob", "message": "e2-body"},
                      _Ctx(s2))
    assert not out.startswith("REFUSED"), out
    assert _conn(db).execute(
        "SELECT 1 FROM messages WHERE body='e2-body'").fetchone(), (
        "the call must still run; only the bind is skipped")
    assert h.registry.get("x") is not s2, "a keyless tool call took x"
    assert "for-x-only" not in await _inbox(h, "x", s2)


async def test_e3_the_sweep_does_not_give_away_an_empty_seat(h, db):
    await _offline(h, "x")
    s2 = _new(h)
    await h.request(h.sids[id(s2)], agent="x")
    await h.sweep()
    assert h.registry.get("x") is not s2, "?agent=x without the key took x"
    assert "for-x-only" not in await _inbox(h, "x", s2)


async def test_e4_a_hub_restart_does_not_open_the_name(h, db):
    """Every deploy empties every seat at once."""
    await _offline(h, "x")
    h2 = _Hub(db)
    assert h2.registry.get("x") is None
    s2 = _new(h2)
    await h2.request(h2.sids[id(s2)], agent="x")
    await h2.sweep()
    out = await _call(h2.server, "register", {"name": "x", "project": "p"},
                      _Ctx(s2))
    assert out.startswith("REFUSED"), out
    assert h2.registry.get("x") is None


async def test_e5_another_names_key_does_not_open_it(h, db):
    await _offline(h, "x")
    other = await _claim(h.server, "bob")
    s2 = _new(h)
    out = await _call(h.server, "register", {"name": "x", "project": "p"},
                      _Ctx(s2, {KEY_HEADER: other}))
    assert out.startswith("REFUSED"), out
    assert h.registry.get("x") is not s2


async def test_e6_the_first_keyed_register_closes_the_name(h, db):
    kx = await _offline(h, "x", arm=False)
    s1 = _new(h)
    out = await _call(h.server, "register", {"name": "x", "project": "p"},
                      _Ctx(s1, {KEY_HEADER: kx}))
    assert out.startswith("Registered"), out
    h.disconnect(s1)
    s2 = _new(h)
    out = await _call(h.server, "register", {"name": "x", "project": "p"},
                      _Ctx(s2))
    assert out.startswith("REFUSED"), out
    assert h.registry.get("x") is not s2


# =============================================================================
# GUARDS
# =============================================================================


@ARMED
@pytest.mark.parametrize("restart", [False, True], ids=["gone", "hub-restart"])
@pytest.mark.parametrize("door", ["register", "touch", "sweep", "sweep-by-key"])
async def test_guard_the_key_binds_an_empty_seat(h, db, door, restart, arm):
    kx = await _offline(h, "x", arm=arm)
    hub_now = _Hub(db) if restart else h
    s2 = _new(hub_now)
    if door == "register":
        out = await _call(hub_now.server, "register",
                          {"name": "x", "project": "p"},
                          _Ctx(s2, {KEY_HEADER: kx}))
        assert out.startswith("Registered"), out
    elif door == "touch":
        await _call(hub_now.server, "send",
                    {"from_agent": "x", "to": "bob", "message": "back"},
                    _Ctx(s2, {KEY_HEADER: kx}))
    else:
        await hub_now.request(hub_now.sids[id(s2)], key=kx,
                              agent="x" if door == "sweep" else "")
        await hub_now.sweep()
    assert hub_now.registry.get("x") is s2, f"{door}: the real lane is locked out"
    assert _hub_notices(db, "x") == []
    assert "for-x-only" in await _inbox(hub_now, "x", s2)


async def test_guard_the_verified_operator_binds_an_empty_seat(h, db):
    await _offline(h, "x")
    s2 = _new(h)
    out = await _call(h.server, "register", {"name": "x", "project": "p"},
                      _Ctx(s2, {OP_HEADER: TOKEN}))
    assert out.startswith("Registered"), out
    assert h.registry.get("x") is s2


async def test_guard_a_bound_session_registers_again_without_the_key(h, db):
    _kx, s1 = await _seat(h, "x")
    for gone in (False, True):
        if gone:
            h.disconnect(s1)
        out = await _call(h.server, "register", {"name": "x", "project": "p"},
                          _Ctx(s1))
        assert out.startswith("Registered"), out
        assert h.registry.get("x") is s1


@pytest.mark.parametrize("door", ["register", "touch", "sweep"])
async def test_guard_a_never_armed_name_is_not_locked_out(h, db, door):
    """A lane whose session does not carry its key yet survives a deploy."""
    await _offline(h, "x", arm=False)
    h2 = _Hub(db)
    s2 = _new(h2)
    if door == "register":
        out = await _call(h2.server, "register", {"name": "x", "project": "p"},
                          _Ctx(s2))
        assert out.startswith("Registered"), out
    elif door == "touch":
        await _call(h2.server, "send",
                    {"from_agent": "x", "to": "bob", "message": "back"},
                    _Ctx(s2))
    else:
        await h2.request(h2.sids[id(s2)], agent="x")
        await h2.sweep()
    assert h2.registry.get("x") is s2, f"{door}: a never-armed lane is cut off"


async def test_guard_an_unkeyed_name_is_as_before(h, db):
    s1 = _new(h)
    await _call(h.server, "register", {"name": "u", "project": "p"}, _Ctx(s1))
    h.disconnect(s1)
    s2 = _new(h)
    out = await _call(h.server, "register", {"name": "u", "project": "p"},
                      _Ctx(s2))
    assert out.startswith("Registered"), out
    assert h.registry.get("u") is s2


async def test_guard_mode_off_is_as_before(h, db, monkeypatch):
    await _offline(h, "x")
    monkeypatch.setenv(MODE_ENV, "off")
    s2 = _new(h)
    out = await _call(h.server, "register", {"name": "x", "project": "p"},
                      _Ctx(s2))
    assert out.startswith("Registered"), out
    assert h.registry.get("x") is s2
