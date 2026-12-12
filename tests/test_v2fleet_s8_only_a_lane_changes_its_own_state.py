"""v2-fleet step 8, F66 / T81: only a lane changes its own state.

On the base focus takes no context at all (anyone can silence any lane's
non-urgent wakes for up to 8 hours), update_bio has no identity check, and
unregister, set_squads and mute_squad pass an unbound caller with no key in
observe (graded 'asserted', recorded as a 'speak' would-refuse).

Now THE RULE covers all five verbs: for a KEYED name (armed or not, observe
or enforce) the change is made only for its bound session, a request
presenting its key, or the verified operator. Anyone else is refused, nothing
changes, and the refusal is recorded under the verb's own action name. An
unkeyed name and mode off are as on the base. `mcp-hub focus` and
`mcp-hub mute` connect with the lane's key file and pass.

Every case runs over the HTTP context, never ctx=None.

FALSIFIERS (red on the base): S-V1 and S-V2 for each of the five verbs.
GUARDS: bound, Kx and the verified operator served for each verb; unkeyed Z
served unbound; mode off; the CLI focus and mute with X's key file.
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


VERBS = {
    "focus": lambda n: {"agent_name": n, "minutes": 60},
    "update_bio": lambda n: {"name": n, "bio": "b-changed"},
    "unregister": lambda n: {"name": n},
    "set_squads": lambda n: {"name": n, "squads": ""},
    "mute_squad": lambda n: {"name": n, "squad": "sq", "muted": True},
}


async def _world(server):
    kx, sx = await _keyed(server, "keyed-x")
    ky, sy = await _keyed(server, "keyed-y")
    out = await _call(server, "register",
                      {"name": "plain-z", "project": "p", "squads": "sq"})
    assert out.startswith("Registered"), out
    return kx, sx, ky, sy


def _state(db: Path, name: str):
    conn = _conn(db)
    row = conn.execute(
        "SELECT bio, status, focus_until FROM agents WHERE name=?", (name,)
    ).fetchone()
    squads = conn.execute(
        "SELECT squad, muted FROM squad_members WHERE agent=? ORDER BY squad",
        (name,)).fetchall()
    return (tuple(row), tuple(tuple(r) for r in squads))


def _verb_events(db: Path, verb: str) -> int:
    return _conn(db).execute(
        "SELECT COALESCE(SUM(count), 0) FROM agent_key_events"
        " WHERE name='keyed-x' AND action=?", (verb,)).fetchone()[0]


async def _refused_and_unchanged(server, db, verb, ctx):
    before, events = _state(db, "keyed-x"), _verb_events(db, verb)
    out = await _call(server, verb, VERBS[verb]("keyed-x"), ctx)
    assert out.startswith("REFUSED"), (verb, out)
    assert _state(db, "keyed-x") == before, (verb, "the change was made")
    assert _verb_events(db, verb) == events + 1, (
        verb, "the refusal was not recorded under the verb's own name")


async def _served(server, db, verb, name, ctx):
    before = _state(db, name)
    out = await _call(server, verb, VERBS[verb](name), ctx)
    assert not out.startswith("REFUSED"), (verb, out)
    assert _state(db, name) != before, (verb, "served but nothing changed")


# =============================================================================
# FALSIFIERS
# =============================================================================


@pytest.mark.parametrize("verb", list(VERBS))
async def test_s_v1_unbound_no_key(server, db, verb):
    await _world(server)
    await _refused_and_unchanged(server, db, verb, _Ctx())


@pytest.mark.parametrize("verb", list(VERBS))
async def test_s_v2_a_session_bound_to_y(server, db, verb):
    _kx, _sx, _ky, sy = await _world(server)
    await _refused_and_unchanged(server, db, verb, _Ctx(sy))


@pytest.mark.parametrize("verb", list(VERBS))
async def test_s_v2_unbound_with_ys_key(server, db, verb):
    _kx, _sx, ky, _sy = await _world(server)
    await _refused_and_unchanged(server, db, verb,
                                 _Ctx(headers={KEY_HEADER: ky}))


# =============================================================================
# GUARDS
# =============================================================================


@pytest.mark.parametrize("verb", list(VERBS))
async def test_guard_the_bound_session(server, db, verb):
    _kx, sx, *_ = await _world(server)
    await _served(server, db, verb, "keyed-x", _Ctx(sx))


@pytest.mark.parametrize("verb", list(VERBS))
async def test_guard_unbound_with_kx(server, db, verb):
    kx, *_ = await _world(server)
    await _served(server, db, verb, "keyed-x", _Ctx(headers={KEY_HEADER: kx}))


@pytest.mark.parametrize("verb", list(VERBS))
async def test_guard_the_verified_operator(server, db, verb):
    await _world(server)
    await _served(server, db, verb, "keyed-x", _Ctx(headers={OP_HEADER: TOKEN}))


@pytest.mark.parametrize("verb", list(VERBS))
async def test_guard_an_unkeyed_lane_unbound_as_today(server, db, verb):
    await _world(server)
    await _served(server, db, verb, "plain-z", _Ctx())


@pytest.mark.parametrize("verb", list(VERBS))
async def test_guard_mode_off_as_on_the_base(server, db, verb, monkeypatch):
    await _world(server)
    monkeypatch.setenv(MODE_ENV, "off")
    await _served(server, db, verb, "keyed-x", _Ctx())


# --- the CLI: `mcp-hub focus` and `mcp-hub mute` present X's key file -------


@pytest.fixture
def cli_to_server(server, tmp_path, monkeypatch):
    """Route the CLI's MCP client into this server: the request carries
    exactly the headers the CLI built, so the key file is what is tested."""
    from contextlib import asynccontextmanager

    import mcp
    import mcp.client.streamable_http as sh

    seen: list[dict] = []

    @asynccontextmanager
    async def _client(url, *a, headers=None, **k):
        seen.append(dict(headers or {}))
        yield (dict(headers or {}), None, None)

    class _Session:
        def __init__(self, read, _write):
            self.headers = read

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def initialize(self):
            return None

        async def call_tool(self, name, args):
            text = await _call(server, name, args, _Ctx(headers=self.headers))
            return SimpleNamespace(content=[SimpleNamespace(text=text)])

    monkeypatch.setattr(sh, "streamablehttp_client", _client)
    monkeypatch.setattr(mcp, "ClientSession", _Session)
    state = tmp_path / "state"
    (state / "agent-keys").mkdir(parents=True)
    monkeypatch.setenv("MCP_HUB_STATE_DIR", str(state))
    return state, seen


async def test_guard_the_cli_focus_and_mute_with_xs_key_file(
    server, db, cli_to_server
):
    from mcp_hub import cli

    kx, *_ = await _world(server)
    state, seen = cli_to_server
    keyfile = state / "agent-keys" / "keyed-x.key"
    keyfile.write_text(kx + "\n", encoding="utf-8")
    keyfile.chmod(0o600)
    url = "http://hub.invalid/mcp"
    out = await cli._set_focus(url, "keyed-x", 30, "deploy")
    assert not out.startswith("REFUSED"), out
    out = await cli._mute_squad(url, "keyed-x", "sq", True)
    assert not out.startswith("REFUSED"), out
    assert all(h.get(KEY_HEADER) == kx for h in seen), "CLI sent no key"
    row, squads = _state(db, "keyed-x")
    assert row[2] > 0, "focus was not set"
    assert ("sq", 1) in squads, "mute was not set"
