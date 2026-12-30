"""A hold is live for exactly as long as it was asked for, and a lane's own
state is changed only by a session that is not registered as another lane.

Three findings of the project review (part 2, "Smaller"):

* The hub answers with a seat's 50 newest actions. A hold older than that fell
  off the list, so the edge read the lane as released and squad started it.
* A report from the edge was taken whatever the action had become. One that
  came late turned a hold that had been replaced, or had lapsed unasked, into
  the live one.
* `focus` and `update_bio` left out the check their neighbours make, so a
  session registered as one lane could silence another that holds no key.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from mcp_hub import api_v1, edge
from mcp_hub.server import create_server

OPERATOR = "operator-token-for-the-l8-tests"
H = {"Authorization": f"Bearer {OPERATOR}"}


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MCP_HUB_API_TOKEN", OPERATOR)
    server = create_server(db_path=tmp_path / "hub.db")
    with TestClient(server.streamable_http_app()) as c:
        r = c.post("/api/v1/machines", headers=H, json={
            "name": "box-1", "os": "linux", "capabilities": {"docker": True}})
        assert r.status_code == 201, r.text
        c.box = {"Authorization": f"Bearer {r.json()['token']}"}
        r = c.post("/api/v1/seats", headers=H, json={
            "identity": "seat-a", "repo": "acme/widget", "machine": "box-1",
            "folder": "/home/x/widget"})
        assert r.status_code == 201, r.text
        yield c


def _ask(client, kind: str, **args) -> int:
    r = client.post("/api/v1/seats/seat-a/actions", headers=H,
                    json={"kind": kind, "args": args})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _hold(client, reason: str = "over share", hours: float = 3) -> int:
    return _ask(client, "hold", until=time.time() + hours * 3600,
                reason=reason, release_condition="window reset")


def _report(client, action_id: int, status: str = "done", **more):
    return client.patch(f"/api/v1/seats/seat-a/actions/{action_id}",
                        headers=client.box, json={"status": status, **more})


def _listed(client) -> list[dict]:
    r = client.get("/api/v1/seats/seat-a/actions", headers=client.box)
    assert r.status_code == 200, r.text
    return r.json()["actions"]


def _status(client, action_id: int) -> str:
    return {a["id"]: a["status"] for a in _listed(client)}[action_id]


def _live(client) -> dict | None:
    """What the edge writes down for squad, read as the edge reads it."""
    return edge._hold_state(_listed(client), time.time())


def _prompts(client, n: int) -> None:
    for i in range(n):
        _report(client, _ask(client, "prompt", text=f"word {i}"))


def _later(monkeypatch, seconds: float) -> None:
    base = time.time()
    monkeypatch.setattr(api_v1, "_now", lambda: base + seconds)


# --- 1. a hold does not fall off the end of the list ------------------------


def test_a_hold_is_still_live_after_60_later_actions(client):
    _report(client, _hold(client, "over share"))
    _prompts(client, 60)
    state = _live(client)
    assert state is not None, (
        "60 later prompts pushed the hold off the list, so the edge reads the "
        "lane as released")
    assert state["reason"] == "over share"


def test_a_waiting_hold_is_still_handed_out_after_60_prompts(client):
    aid = _hold(client)
    _prompts(client, 60)
    waiting = [a["id"] for a in _listed(client) if a["status"] == "pending"]
    assert waiting == [aid], "a hold nobody has carried out yet was not handed out"


def test_guard_a_release_ends_a_hold_that_is_far_back(client):
    _report(client, _hold(client))
    _prompts(client, 30)
    _report(client, _ask(client, "release"))
    _prompts(client, 60)
    assert _live(client) is None


def test_guard_the_list_stays_short_newest_first_each_once(client):
    _report(client, _hold(client))
    _prompts(client, 60)
    ids = [a["id"] for a in _listed(client)]
    assert ids == sorted(set(ids), reverse=True)
    assert 50 <= len(ids) <= 52


# --- 2. a late report does not bring a hold back ----------------------------


def test_a_late_report_does_not_revive_a_replaced_hold(client):
    old = _hold(client, "the first")
    new = _hold(client, "the second")
    _report(client, new, "failed")
    r = _report(client, old)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "superseded", (
        "the answer must say what the action is, not what was reported")
    assert _live(client) is None, "a hold that had been replaced came back"


def test_a_late_report_does_not_revive_a_lapsed_hold(client, monkeypatch):
    aid = _hold(client)
    _later(monkeypatch, 300)
    assert _status(client, aid) == "expired"
    assert _report(client, aid).json()["status"] == "expired"
    assert _live(client) is None, "a hold shown as lapsed stopped the lane anyway"


def test_a_late_report_does_not_make_a_lapsed_release_count(client, monkeypatch):
    _report(client, _hold(client))
    rel = _ask(client, "release")
    _later(monkeypatch, 300)
    assert _status(client, rel) == "expired"
    _report(client, rel)
    assert _live(client) is not None, "a release that had lapsed freed the lane"


def test_a_second_report_does_not_undo_a_hold(client):
    aid = _hold(client)
    _report(client, aid)
    _report(client, aid, "failed")
    assert _status(client, aid) == "done"
    assert _live(client) is not None


def test_guard_a_report_in_time_counts(client):
    aid = _hold(client)
    assert _report(client, aid).json()["status"] == "done"
    assert _live(client) is not None


def test_guard_a_late_report_on_typing_still_says_what_happened(
    client, monkeypatch
):
    """The keys were sent, whenever the news of it arrives."""
    aid = _ask(client, "prompt", text="hello")
    _later(monkeypatch, 300)
    assert _status(client, aid) == "expired"
    r = _report(client, aid, observed={"sent": True}, pane_after="> hello")
    assert (r.json()["status"], r.json()["pane_after"]) == ("done", "> hello")


# --- 3. focus and update_bio check who is calling ---------------------------


class _Sess:
    _write_stream = object()

    async def send_ping(self):
        return None

    async def send_notification(self, *a, **k):
        return None


def _ctx(session=None):
    req = SimpleNamespace(headers={}, client=SimpleNamespace(host="100.64.0.9",
                                                             port=1))
    return SimpleNamespace(session=session or _Sess(),
                           request_context=SimpleNamespace(request=req))


async def _call(server, tool, args, ctx) -> str:
    out = await server._tool_manager.call_tool(tool, args, context=ctx)
    return out if isinstance(out, str) else str(out)


VERBS = {
    "focus": {"agent_name": "lane-b", "minutes": 60, "reason": "x"},
    "update_bio": {"name": "lane-b", "bio": "changed"},
}


@pytest.fixture
async def two_lanes(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_HUB_AGENT_KEYS", "observe")
    monkeypatch.delenv("MCP_HUB_OPERATOR_TOKEN", raising=False)
    path = tmp_path / "hub.db"
    server = create_server(db_path=path)
    a, b = _Sess(), _Sess()
    for name, sess in (("lane-a", a), ("lane-b", b)):
        out = await _call(server, "register",
                          {"name": name, "project": "p", "bio": "as it was"},
                          _ctx(sess))
        assert out.startswith("Registered"), out

    def state():
        with sqlite3.connect(path) as conn:
            return conn.execute(
                "SELECT bio, focus_until, focus_reason FROM agents "
                "WHERE name = 'lane-b'").fetchone()

    return SimpleNamespace(server=server, a=a, b=b, state=state)


@pytest.mark.parametrize("verb", list(VERBS))
async def test_another_lanes_session_is_refused(two_lanes, verb):
    before = two_lanes.state()
    out = await _call(two_lanes.server, verb, VERBS[verb], _ctx(two_lanes.a))
    assert out.startswith("REFUSED"), out
    assert "lane-a" in out, "the refusal must name who the session is"
    assert two_lanes.state() == before, "it was refused and changed anyway"


@pytest.mark.parametrize("verb", list(VERBS))
async def test_guard_the_lanes_own_session_is_served(two_lanes, verb):
    before = two_lanes.state()
    out = await _call(two_lanes.server, verb, VERBS[verb], _ctx(two_lanes.b))
    assert not out.startswith("REFUSED"), out
    assert two_lanes.state() != before


@pytest.mark.parametrize("verb", list(VERBS))
async def test_guard_a_call_registered_as_nobody_is_served(two_lanes, verb):
    """`mcp-hub focus` on a lane without a key: as the other verbs do."""
    before = two_lanes.state()
    out = await _call(two_lanes.server, verb, VERBS[verb], _ctx())
    assert not out.startswith("REFUSED"), out
    assert two_lanes.state() != before
