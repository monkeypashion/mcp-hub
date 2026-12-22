"""v2-fleet step 8, F64 / T79: a live lane's seat is not taken without its key.

On the base three paths re-point a LIVE, push-deliverable binding with no
proof that the caller is the lane: register() (ungated by design, recording
DISPLACED after the fact), touch_session (any tool call naming the lane) and
the url-rebind sweep (?agent=X is typed by whoever opens the stream).

Now, for a KEYED name X held by a live session S1 and a new session S2:
register(X) binds S2 only with X's key or the verified operator (recording
DISPLACED, as today); otherwise it is REFUSED, S1 keeps the seat and X's
inbox gets one low-priority notice. An ordinary restart presents the key and
is never refused (an EMPTY seat without the key: roadmap item 7's file). touch_session binds nothing
over a live seat without the key, and the tool call still runs. The sweep
moves a live seat only to a transport carrying the name's key.

Deliverability is REAL here: the hub's own StreamableHTTPSessionManager
table holds fake transports, and a transport holding the GET stream is a
live wake channel (the r16 harness). Every case runs over the HTTP context.

FALSIFIERS (red on the base by behaviour): B1, B1', C1, C2.
GUARDS: G2, G3, the verified operator, C1 and C2 with the key, an unbound
name binding on its next tool call.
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


async def _takeover_refused(h: _Hub, db: Path, name: str, s1: _Sess) -> None:
    for _attempt in range(2):
        out = await _call(h.server, "register", {"name": name, "project": "p"},
                          _Ctx(_new(h)))
        assert out.startswith("REFUSED"), out
        assert "your old session is still attached" in out, out
        assert h.registry.get(name) is s1, "the live seat was taken"
    notices = _hub_notices(db, name)
    assert len(notices) == 1, [n["body"] for n in notices]
    assert notices[0]["priority"] == "low"
    assert "register" in notices[0]["body"], notices[0]["body"]


async def test_b1_takeover_refused(h, db):
    _kx, s1 = await _seat(h, "x")
    await _takeover_refused(h, db, "x", s1)


async def test_b1_prime_the_same_for_an_unarmed_name(h, db):
    _k, s1 = await _seat(h, "x2", arm=False)
    await _takeover_refused(h, db, "x2", s1)


async def test_c1_a_tool_call_does_not_move_a_live_seat(h, db):
    _kx, s1 = await _seat(h, "x")
    await _call(h.server, "register", {"name": "bob", "project": "p"})
    out = await _call(h.server, "send",
                      {"from_agent": "x", "to": "bob", "message": "c1-body"},
                      _Ctx(_new(h)))
    assert not out.startswith("REFUSED"), out
    assert _conn(db).execute(
        "SELECT 1 FROM messages WHERE body='c1-body'").fetchone(), (
        "touch_session must skip the bind, not refuse the call")
    assert h.registry.get("x") is s1, "a keyless tool call moved the seat"


async def test_c2_the_sweep_does_not_move_a_live_seat(h, db):
    _kx, s1 = await _seat(h, "x")
    _k2, s1b = await _seat(h, "x2", arm=False)
    for name in ("x", "x2"):
        sid = h.sids[id(_new(h))]
        await h.request(sid, agent=name)
    await h.sweep()
    assert h.registry.get("x") is s1, "?agent=x without the key took x's seat"
    assert h.registry.get("x2") is s1b, "?agent=x2 took an unarmed live seat"


# =============================================================================
# GUARDS
# =============================================================================


async def test_g2_an_ordinary_restart_binds_silently(h, db):
    kx, s1 = await _seat(h, "x")
    h.disconnect(s1)
    s2 = _new(h)
    out = await _call(h.server, "register", {"name": "x", "project": "p"},
                      _Ctx(s2, {KEY_HEADER: kx}))
    assert out.startswith("Registered"), out
    assert h.registry.get("x") is s2
    assert _hub_notices(db, "x") == []


async def test_g3_the_key_takes_a_live_seat_and_says_so(h, db):
    kx, _s1 = await _seat(h, "x")
    s2 = _new(h)
    out = await _call(h.server, "register", {"name": "x", "project": "p"},
                      _Ctx(s2, {KEY_HEADER: kx}))
    assert out.startswith("Registered"), out
    assert h.registry.get("x") is s2
    assert any("DISPLACED" in n["body"] for n in _hub_notices(db, "x"))


async def test_guard_the_verified_operator_takes_a_live_seat(h, db):
    _kx, _s1 = await _seat(h, "x")
    s2 = _new(h)
    out = await _call(h.server, "register", {"name": "x", "project": "p"},
                      _Ctx(s2, {OP_HEADER: TOKEN}))
    assert out.startswith("Registered"), out
    assert h.registry.get("x") is s2
    assert any("DISPLACED" in n["body"] for n in _hub_notices(db, "x"))


async def test_guard_c1_with_the_key_re_points(h):
    kx, _s1 = await _seat(h, "x")
    await _call(h.server, "register", {"name": "bob", "project": "p"})
    s2 = _new(h)
    out = await _call(h.server, "send",
                      {"from_agent": "x", "to": "bob", "message": "hi"},
                      _Ctx(s2, {KEY_HEADER: kx}))
    assert not out.startswith("REFUSED"), out
    assert h.registry.get("x") is s2


async def test_guard_c2_with_the_key_re_points(h):
    kx, _s1 = await _seat(h, "x")
    s2 = _new(h)
    await h.request(h.sids[id(s2)], key=kx, agent="x")
    await h.sweep()
    assert h.registry.get("x") is s2


async def test_guard_an_unbound_name_binds_on_its_next_tool_call(h):
    kx, _s1 = await _seat(h, "x")
    await _call(h.server, "register", {"name": "bob", "project": "p"})
    h.registry.unbind_name("x")
    s2 = _new(h)
    await _call(h.server, "send",
                {"from_agent": "x", "to": "bob", "message": "back"},
                _Ctx(s2, {KEY_HEADER: kx}))
    assert h.registry.get("x") is s2
