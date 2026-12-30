"""Guards for three changes that went live without them (features F81 to F84).

Each case here holds one behaviour a planted fault got past: heal's own loop
around the reconnect, the listener slot, the standby setting on its way to the
doorbell, and what counts as "still connected" after a compaction.
"""
from __future__ import annotations

import json
import subprocess

import anyio
import pytest
from mcp.server.streamable_http import GET_STREAM_KEY, StreamableHTTPServerTransport

from mcp_hub import lane_doorbell
from tests.test_cli import _rewake
from tests.test_get_stream_takeover import SID, FakeClient, _notify
from tests.test_v2fleet_r5_falsifiers import IDLE_SCREEN, NUDGE_MARK, Fleet

RECONNECT = "/mcp reconnect hub"


# --- heal's loop around the reconnect ---------------------------------------

@pytest.fixture
def fleet(tmp_path):
    f = Fleet(tmp_path / "fleet", {"lane-a": IDLE_SCREEN})
    # Without this the terminal's echo puts the text under claude's footer.
    tty = subprocess.check_output([f.real_tmux, "-L", f.sock, "display", "-p", "-t", "lane-a",
                                   "#{pane_tty}"], text=True, env=f.tenv).strip()
    subprocess.run(["stty", "-F", tty, "-echo"], check=True)
    yield f
    f.close()


def _heal(f, *, wakeable):
    """One pass; returns the texts it typed into the lane."""
    (f.state / "status-lane-a.json").write_text(
        json.dumps({"online": True, "wakeable": wakeable, "focus_until": 0}))
    before = len(f.lines(0, "SEND", "lane-a"))
    p = f.squad("heal")
    assert p.returncode == 0, p.stderr[-400:]
    return [s for s in f.lines(0, "SEND", "lane-a")[before:] if " -l " in s]


def test_heal_types_the_whole_reconnect_command_and_nothing_after_it(fleet):
    typed = _heal(fleet, wakeable=False)
    assert len(typed) == 1
    assert typed[0].endswith(f" {RECONNECT}"), typed


def test_heal_reconnects_once_then_goes_on_to_the_nudge(fleet):
    assert RECONNECT in _heal(fleet, wakeable=False)[0]
    second = _heal(fleet, wakeable=False)
    assert len(second) == 1 and NUDGE_MARK in second[0], second
    assert not second[0].endswith(f" {RECONNECT}")


def test_a_lane_that_was_healthy_in_between_gets_its_reconnect_again(fleet):
    assert RECONNECT in _heal(fleet, wakeable=False)[0]
    assert _heal(fleet, wakeable=True) == []
    again = _heal(fleet, wakeable=False)
    assert len(again) == 1 and again[0].endswith(f" {RECONNECT}"), again


# --- the listening line -----------------------------------------------------

class Client(FakeClient):
    """A listener with its own headers, that can stop reading."""

    def __init__(self, *headers, accept=b"text/event-stream"):
        super().__init__()
        self.headers = [(b"accept", accept), (b"mcp-session-id", SID.encode()), *headers]
        self.reading = anyio.Event()
        self.reading.set()

    async def send(self, message):
        await super().send(message)
        await self.reading.wait()

    async def run(self, transport):
        async def handle(scope, receive, send):
            await transport.handle_request({**scope, "headers": self.headers}, receive, send)

        class WithHeaders:
            handle_request = staticmethod(handle)
        await super().run(WithHeaders)


def _transport():
    return StreamableHTTPServerTransport(
        mcp_session_id=SID, is_json_response_enabled=False, event_store=None)


async def _listening(client, transport, tg):
    tg.start_soon(client.run, transport)
    await client.started.wait()
    while GET_STREAM_KEY not in transport._request_streams:
        await anyio.sleep(0.01)
    return transport._request_streams[GET_STREAM_KEY]


async def _hears(client, write, text):
    with anyio.move_on_after(3):
        await _notify(write, text)
        while text.encode() not in client.body:
            await anyio.sleep(0.01)
    return text.encode() in client.body


async def test_an_old_line_that_closes_late_leaves_the_new_one_alone():
    """The old listener stopped reading, so it only winds up long after the new
    one has the slot. That late ending must not free it."""
    transport, old, new = _transport(), Client(), Client()
    with anyio.fail_after(15):
        async with transport.connect() as (_read, write), anyio.create_task_group() as tg:
            old_line = await _listening(old, transport, tg)
            old.reading = anyio.Event()
            for n in range(3):
                await _notify(write, f"unread-{n}")
            await anyio.sleep(0.1)

            tg.start_soon(new.run, transport)
            await new.started.wait()
            while transport._request_streams.get(GET_STREAM_KEY) in (None, old_line):
                await anyio.sleep(0.01)
            new_line = transport._request_streams[GET_STREAM_KEY]
            assert not old.finished.is_set(), "the old line closed early: proves nothing"

            old.reading.set()
            await old.finished.wait()
            await anyio.sleep(0.1)
            assert transport._request_streams.get(GET_STREAM_KEY) is new_line
            assert await _hears(new, write, "after-the-late-close")
            tg.cancel_scope.cancel()


@pytest.mark.parametrize("other", [
    lambda: Client((b"last-event-id", b"7")),
    lambda: Client(accept=b"application/json"),
], ids=["a replay request", "a request that accepts no stream"])
async def test_a_request_that_is_not_a_new_line_leaves_the_line_alone(other):
    transport, healthy, extra = _transport(), Client(), other()
    with anyio.fail_after(15):
        async with transport.connect() as (_read, write), anyio.create_task_group() as tg:
            line = await _listening(healthy, transport, tg)
            tg.start_soon(extra.run, transport)
            with anyio.move_on_after(2):
                await extra.finished.wait()
            assert transport._request_streams.get(GET_STREAM_KEY) is line
            assert not healthy.finished.is_set()
            assert await _hears(healthy, write, "still-listening")
            tg.cancel_scope.cancel()


# --- the standby setting on its way to the doorbell's loop ------------------

@pytest.mark.parametrize("standby", [True, False])
def test_the_doorbell_loop_is_told_whether_this_is_a_standby(tmp_path, monkeypatch, standby):
    monkeypatch.setenv("MCP_HUB_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv(lane_doorbell.SOCKET_ENV, str(tmp_path / "4242.sock"))
    seen = []

    async def loop(_lane, **kw):
        seen.append(kw)
        return 0

    monkeypatch.setattr(lane_doorbell, "run", loop)
    transcript = tmp_path / "t.jsonl"
    assert lane_doorbell._run_attached("lane-a", "http://x/mcp", standby=standby,
                                       transcript=str(transcript)) == 0
    assert [(kw.get("standby"), kw.get("transcript")) for kw in seen] == [(standby, transcript)]


# --- "still connected" after a compaction -----------------------------------

@pytest.mark.parametrize("snapshot", [
    {"online": False, "wakeable": True},
    {"online": True, "wakeable": True, "ts_offset": 600},
], ids=["offline though wakeable", "dated in the future"])
def test_a_status_that_does_not_say_connected_now_wakes_the_lane(
    tmp_path, monkeypatch, capsys, snapshot,
):
    rc, log = _rewake(tmp_path, monkeypatch, "compact", snapshot)
    assert rc == 2
    assert "Hub auto-register" in capsys.readouterr().err
    assert log[-1]["fired"] is True
