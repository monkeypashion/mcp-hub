"""v2-fleet step 8, F63 / T78: another lane sees only its messages with a lane.

On the base get_history(<name>) returns every message to or from the name to
any caller the key gate lets through, and in observe that is every caller:
a lane's whole correspondence is readable by anyone who asks. In enforce,
the gate judges ANOTHER lane's key as a wrong key for this name and refuses
it before any narrower view could be offered.

Now, for a KEYED name (THE RULE, armed or not, observe or enforce): the
owner (its bound session, its key, the verified operator) gets the full
history; another PROVEN identity Y (a session bound to Y, or a request
presenting Y's key) gets only the messages between Y and the name; a caller
proving no identity is refused. A key held by Y is Y's identity, never a
wrong key for the name: it writes no would-refuse row against the name.
Channel history (#...) is unchanged; an unkeyed name is unchanged.

Every case runs over the HTTP context, never ctx=None.

FALSIFIERS (red on the base): H1, H2, H2', H3, H4.
GUARDS: owner bound and by key, the verified operator, #general, unkeyed,
mode off.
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


PAIR = ("m-x-y", "m-y-x")
OTHER = ("m-x-w", "m-w-x")


async def _world(server):
    kx, sx = await _keyed(server, "keyed-x")
    ky, sy = await _keyed(server, "keyed-y")
    kw, _sw = await _keyed(server, "keyed-w")
    for frm, to, body in (("keyed-x", "keyed-y", "m-x-y"),
                          ("keyed-y", "keyed-x", "m-y-x"),
                          ("keyed-x", "keyed-w", "m-x-w"),
                          ("keyed-w", "keyed-x", "m-w-x")):
        out = await _call(server, "send",
                          {"from_agent": frm, "to": to, "message": body})
        assert not out.startswith("REFUSED"), out
    await _call(server, "broadcast", {"from_agent": "keyed-w",
                                      "message": "m-general", "scope": "sq"})
    return kx, sx, ky, sy


def _x_events(db: Path, verdict: str) -> int:
    return _conn(db).execute(
        "SELECT COALESCE(SUM(count), 0) FROM agent_key_events"
        " WHERE name='keyed-x' AND verdict=?", (verdict,)).fetchone()[0]


def _pairwise(out: str) -> None:
    for body in PAIR:
        assert body in out, (body, out)
    for body in OTHER:
        assert body not in out, (body, out)


def _all_four(out: str) -> None:
    for body in PAIR + OTHER:
        assert body in out, (body, out)


def _refused(out: str) -> None:
    assert out.startswith("REFUSED"), out
    assert "present this name's key" in out and "register" in out, out
    for body in PAIR + OTHER:
        assert body not in out, (body, out)


async def _history(server, ctx) -> str:
    return await _call(server, "get_history",
                       {"agent_or_channel": "keyed-x"}, ctx)


# =============================================================================
# FALSIFIERS
# =============================================================================


async def test_h1_a_session_bound_to_y_sees_only_x_and_y(server):
    _kx, _sx, ky, sy = await _world(server)
    _pairwise(await _history(server, _Ctx(sy, {KEY_HEADER: ky})))


async def test_h2_ys_key_alone_proves_y_and_writes_nothing_against_x(
    server, db
):
    _kx, _sx, ky, _sy = await _world(server)
    before = _x_events(db, "would-refuse")
    _pairwise(await _history(server, _Ctx(headers={KEY_HEADER: ky})))
    assert _x_events(db, "would-refuse") == before, (
        "Y's key was judged as a wrong key for keyed-x")


async def test_h2_prime_the_same_in_enforce(server, db, monkeypatch):
    _kx, _sx, ky, _sy = await _world(server)
    armed = _conn(db).execute(
        "SELECT armed_at FROM agent_keys WHERE name='keyed-x'").fetchone()[0]
    assert armed, "keyed-x should be armed"
    monkeypatch.setenv(MODE_ENV, "enforce")
    _pairwise(await _history(server, _Ctx(headers={KEY_HEADER: ky})))


async def test_h3_no_proof_is_refused(server):
    await _world(server)
    _refused(await _history(server, _Ctx()))


async def test_h4_a_key_naming_nobody_is_refused(server):
    await _world(server)
    _refused(await _history(server, _Ctx(headers={KEY_HEADER: "ab" * 32})))


# =============================================================================
# GUARDS
# =============================================================================


async def test_guard_the_owner_bound_and_by_key_sees_all(server):
    kx, sx, *_ = await _world(server)
    _all_four(await _history(server, _Ctx(sx)))
    _all_four(await _history(server, _Ctx(headers={KEY_HEADER: kx})))


async def test_guard_g5_the_verified_operator_sees_all(server):
    await _world(server)
    _all_four(await _history(server, _Ctx(headers={OP_HEADER: TOKEN})))


async def test_guard_channel_history_is_unchanged(server):
    await _world(server)
    out = await _call(server, "get_history", {"agent_or_channel": "#general"},
                      _Ctx())
    assert "m-general" in out, out


async def test_guard_an_unkeyed_names_history_as_today(server):
    await _world(server)
    await _call(server, "register", {"name": "plain-z", "project": "p"})
    await _call(server, "send", {"from_agent": "plain-z", "to": "keyed-w",
                                 "message": "m-z-w"})
    await _call(server, "send", {"from_agent": "keyed-x", "to": "plain-z",
                                 "message": "m-x-z"})
    out = await _call(server, "get_history", {"agent_or_channel": "plain-z"},
                      _Ctx())
    assert "m-z-w" in out and "m-x-z" in out, out


async def test_guard_mode_off_returns_all_as_on_the_base(server, monkeypatch):
    await _world(server)
    monkeypatch.setenv(MODE_ENV, "off")
    _all_four(await _history(server, _Ctx()))
