"""Who may take a lane's seat: the cases no test held before.

Tests only. Every one passes on the code as it stands; each was shown to FAIL
with one fault planted in that code (named beside it), so the behaviour it
describes can no longer be lost quietly.

Roadmap item 7 closes an ARMED name's empty seat (armed: the lane has
registered with its key at least once). These say where that rule stops: at a
name with no key, at a lane that never used its key, at a hub with keys off,
at a call from this machine; and that a lane's own session is never caught.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.test_v2fleet_i7_offline_name_needs_its_key import (
    MODE_ENV,
    OP_HEADER,
    TOKEN,
    _call,
    _conn,
    _Ctx,
    _Hub,
    _new,
    _offline,
    _seat,
)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv(MODE_ENV, "observe")
    monkeypatch.setenv("MCP_HUB_URL_REBIND", "1")
    monkeypatch.setenv("MCP_HUB_OPERATOR_TOKEN", TOKEN)


@pytest.fixture
def h(tmp_path) -> _Hub:
    return _Hub(tmp_path / "hub.db")


async def _register(h, name, sess, **headers) -> str:
    return await _call(h.server, "register", {"name": name, "project": "p"},
                       _Ctx(sess, headers))


async def _speak(h, name, ctx) -> None:
    """An ordinary tool call made as `name`: the call that binds by itself."""
    await _register(h, "bob", _new(h))
    out = await _call(h.server, "send",
                      {"from_agent": name, "to": "bob", "message": "hi"}, ctx)
    assert not out.startswith("REFUSED"), out


def _stdio(sess) -> _Ctx:
    """A call with no network request behind it."""
    ctx = _Ctx(sess)
    ctx.request_context = SimpleNamespace(request=None)
    return ctx


# ---- the stream door --------------------------------------------------------


async def test_with_keys_off_the_stream_door_asks_for_nothing(h, monkeypatch):  # U04
    await _offline(h, "x")
    monkeypatch.setenv(MODE_ENV, "off")
    s2 = _new(h)
    await h.request(h.sids[id(s2)], agent="x")
    await h.sweep()
    assert h.registry.get("x") is s2


async def test_the_stream_door_binds_a_name_with_no_key(h):  # U07
    s1 = _new(h)
    await _register(h, "u", s1)
    h.disconnect(s1)
    s2 = _new(h)
    await h.request(h.sids[id(s2)], agent="u")
    await h.sweep()
    assert h.registry.get("u") is s2


# ---- armed is one lane's own fact ----------------------------------------------


@pytest.mark.parametrize("armed", ["x", "z"])   # one sorts before y, one after
async def test_one_armed_lane_does_not_close_another_lanes_name(h, armed):  # A02
    await _seat(h, armed, arm=True)
    await _offline(h, "y", arm=False)
    s2 = _new(h)
    out = await _register(h, "y", s2)
    assert out.startswith("Registered"), out
    assert h.registry.get("y") is s2


# ---- the tool-call door --------------------------------------------------------


async def test_a_tool_call_does_not_take_a_live_seat_from_a_lane_that_never_used_its_key(
        h):  # T02
    _key, s1 = await _seat(h, "x", arm=False)
    await _speak(h, "x", _Ctx(_new(h)))
    assert h.registry.get("x") is s1


async def test_an_armed_lanes_own_session_is_still_marked_active(h):  # T03
    _key, s1 = await _seat(h, "x")
    conn = _conn(h.db)
    conn.execute("UPDATE agents SET is_idle = 1 WHERE name = 'x'")
    conn.commit()
    await _speak(h, "x", _Ctx(s1))      # bound, and sending no key
    assert conn.execute(
        "SELECT is_idle FROM agents WHERE name = 'x'").fetchone()["is_idle"] == 0


@pytest.mark.parametrize("live", [True, False])
async def test_the_operators_tool_call_does_not_sit_in_a_lanes_seat(h, live):  # T04
    if live:
        await _seat(h, "x")
    else:
        await _offline(h, "x")
    console = _new(h)
    await _speak(h, "x", _Ctx(console, {OP_HEADER: TOKEN}))
    assert h.registry.get("x") is not console


@pytest.mark.parametrize("case", ["no key", "keys off", "no network request"])
async def test_where_the_rule_does_not_apply_a_tool_call_binds_as_before(
        h, monkeypatch, case):  # T06
    if case == "no key":
        await _register(h, "x", _new(h))
    else:
        await _seat(h, "x")
    if case == "keys off":
        monkeypatch.setenv(MODE_ENV, "off")
    s2 = _new(h)
    await _speak(h, "x", _stdio(s2) if case == "no network request" else _Ctx(s2))
    assert h.registry.get("x") is s2
