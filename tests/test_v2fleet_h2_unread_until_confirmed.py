"""Mail is marked read when the client CONFIRMS it, not when the hub sends it.

On the base get_messages marks its rows read, and get_broadcasts_for_agent
moves its cursor, before the answer has left the hub. A redeploy or a dropped
link in that second loses the mail: the hub calls it read, and nobody saw it.

Now an answer sent over the network only OFFERS its rows. They become read when
the lane confirms them: the Stop hook at the end of the call that read them
(`confirm_received`), or the next drain's delivery report, which names what the
lane's own session file proves was shown. Shown twice is possible, lost is not.

A client that never confirms keeps its mail readable, and is not woken again
and again for it: one hold wake at most for each message, no doorbell, and no
later wake carries it.

FALSIFIERS (red on the base by behaviour): the lost answers, the direct read,
the partial confirm, the session file's evidence.
GUARDS: a landed answer is shown once; an older client; an older hub; a caller
with no network request; a confirm reaches only what was offered to that lane.
"""

from __future__ import annotations

import asyncio
import io
import json
from types import SimpleNamespace

import pytest

import mcp_hub.server as hub
from mcp_hub import cli
from mcp_hub.server import HOLD_MAX_SECONDS, create_server
from tests import g1_real_hub
from tests.g1_real_hub import Sess, call, install, rows

LANE = "lane-a"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("MCP_HUB_AGENT_KEYS", "observe")
    for name in ("MCP_HUB_OPERATOR_TOKEN", "MCP_HUB_DEFER_LOW"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def db(tmp_path):
    return tmp_path / "hub.db"


@pytest.fixture
def server(db):
    server = create_server(db_path=db)
    for name in (LANE, "bob"):
        do(server, "register", {"name": name, "project": "p", "squads": "sq"})
    return server


def do(server, tool, args, **kw) -> str:
    return asyncio.run(call(server, tool, args, **kw))


def dm(server, text, priority="normal", to=LANE):
    do(server, "send", {"from_agent": "bob", "to": to, "message": text,
                        "priority": priority})


def cast(server, text):
    do(server, "broadcast", {"from_agent": "bob", "message": text, "scope": "sq"})


def stop(monkeypatch, capsys, transcript="") -> str:
    """One run of the lane's Stop hook: the text it hands the session."""
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
        {"session_id": "s1", "transcript_path": str(transcript)})))
    capsys.readouterr()
    assert cli.stop_hook_command(SimpleNamespace(
        name=LANE, project="p", hub_url="http://hub.invalid/mcp")) == 0
    out = capsys.readouterr().out.strip()
    return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""


def unread(db) -> int:
    return rows(db, "SELECT COUNT(*) FROM messages WHERE to_agent = ? AND read = 0",
                LANE)[0][0]


def read_direct(server, tool="get_messages", **args) -> str:
    return do(server, tool, {"agent_name": LANE, "bind": False, **args})


def ref(db, body) -> str:
    return f"hub.msg/1?id={rows(db, 'SELECT id FROM messages WHERE body = ?', body)[0][0]}"


# ---- the lost answer ------------------------------------------------------


@pytest.mark.parametrize("lost, put", [
    ("get_messages", dm), ("get_broadcasts_for_agent", cast)])
def test_an_answer_lost_on_the_way_is_shown_at_the_next_stop(
        server, monkeypatch, capsys, lost, put):
    lose = {lost}
    install(monkeypatch, server, lose=lose)
    put(server, "the plan changed")
    assert "the plan changed" not in stop(monkeypatch, capsys)
    lose.clear()
    assert "the plan changed" in stop(monkeypatch, capsys)
    assert "the plan changed" not in stop(monkeypatch, capsys), "shown, so done"


def test_a_lost_broadcast_answer_does_not_cost_the_mail_beside_it(
        server, db, monkeypatch, capsys):
    lose = {"get_broadcasts_for_agent"}
    install(monkeypatch, server, lose=lose)
    dm(server, "to you")
    cast(server, "to the squad")
    assert "to you" in stop(monkeypatch, capsys)
    assert unread(db) == 0
    lose.clear()
    again = stop(monkeypatch, capsys)
    assert "to the squad" in again and "to you" not in again


def test_a_lost_coverage_gap_notice_is_shown_at_the_next_stop(
        server, db, monkeypatch, capsys):
    conn = hub._get_db(db)
    conn.execute("UPDATE agents SET gap_notice = 'Coverage gap: 1 DM(s)' WHERE name = ?",
                 (LANE,))
    conn.commit()
    lose = {"get_messages"}
    install(monkeypatch, server, lose=lose)
    assert "Coverage gap" not in stop(monkeypatch, capsys)
    lose.clear()
    assert "Coverage gap" in stop(monkeypatch, capsys)
    assert "Coverage gap" not in stop(monkeypatch, capsys)


def test_a_landed_answer_is_shown_once_and_marked_read(server, db, monkeypatch, capsys):
    install(monkeypatch, server)
    dm(server, "hello")
    cast(server, "news")
    shown = stop(monkeypatch, capsys)
    assert "hello" in shown and "news" in shown
    assert unread(db) == 0
    assert stop(monkeypatch, capsys) == ""


def test_what_the_stop_hook_shortened_is_confirmed_too(server, db, monkeypatch, capsys):
    install(monkeypatch, server)
    for n in range(hub.COMPACT_FULL_MESSAGES + 4):
        dm(server, f"note {n}")
    stop(monkeypatch, capsys)
    assert unread(db) == 0


# ---- the confirm that never lands -------------------------------------------


def _record(path, *records):
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def _stop_context(text):
    return {"type": "attachment", "attachment": {
        "type": "hook_additional_context", "hookEvent": "Stop", "content": [text]}}


def _tool_answer(tool, text):
    return (
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "toolu_1", "name": tool, "input": {}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_1",
             "content": json.dumps({"result": text}, ensure_ascii=False)}]}},
    )


def test_a_lost_confirm_is_made_good_by_the_session_file(
        server, db, monkeypatch, capsys, tmp_path):
    install(monkeypatch, server, lose={"confirm_received"}, before=_no_confirm)
    dm(server, "hello")
    cast(server, "news")
    shown = stop(monkeypatch, capsys)
    assert "hello" in shown and "news" in shown and unread(db) == 1
    seen = _record(tmp_path / "t.jsonl", _stop_context(shown))
    assert stop(monkeypatch, capsys, seen) == "", "the lane has read both"
    assert unread(db) == 0


def test_without_the_session_file_a_lost_confirm_costs_a_repeat(
        server, monkeypatch, capsys):
    install(monkeypatch, server, before=_no_confirm)
    dm(server, "hello")
    assert "hello" in stop(monkeypatch, capsys)
    assert "hello" in stop(monkeypatch, capsys)


def _no_confirm(tool):
    if tool == "confirm_received":
        raise RuntimeError("the link dropped before the confirm left")


# ---- a read made by the lane itself -----------------------------------------


@pytest.mark.parametrize("tool, put", [
    ("get_messages", dm), ("get_broadcasts_for_agent", cast)])
def test_a_direct_read_is_finished_by_the_session_file(
        server, monkeypatch, capsys, tmp_path, tool, put):
    install(monkeypatch, server)
    put(server, "read by hand")
    answer = read_direct(server, tool)
    assert "read by hand" in answer
    seen = _record(tmp_path / "t.jsonl", *_tool_answer(f"mcp__hub__{tool}", answer))
    assert stop(monkeypatch, capsys, seen) == "", "not shown twice"
    assert read_direct(server, tool) == ""


def test_a_direct_read_whose_answer_was_lost_is_shown_at_the_next_stop(
        server, monkeypatch, capsys):
    install(monkeypatch, server)
    dm(server, "read by hand")
    read_direct(server)     # the answer never reached the session file
    assert "read by hand" in stop(monkeypatch, capsys)


def test_the_same_text_from_another_tool_is_not_evidence(
        server, monkeypatch, capsys, tmp_path):
    install(monkeypatch, server)
    dm(server, "read by hand")
    answer = read_direct(server)
    seen = _record(tmp_path / "t.jsonl", *_tool_answer("Bash", answer))
    assert "read by hand" in stop(monkeypatch, capsys, seen)


# ---- a client that never confirms -------------------------------------------


def _wakes(server, sess) -> list[str]:
    """Run the hold sweep once; the wake texts sent so far."""
    asyncio.run(server._hub_hold_sweep_pass())
    return sess.sent


class _Lane(Sess):
    def __init__(self):
        super().__init__("claude-code")
        self._write_stream = object()
        self.sent: list[str] = []

    async def send_notification(self, note, *a, **k):
        root = getattr(note, "root", note)
        self.sent.append(str(getattr(root, "params", root)))


@pytest.fixture
def clock(monkeypatch):
    """hub's own clock, moved by hand."""
    real = hub.time.time
    shift = {"s": 0.0}
    monkeypatch.setattr(hub.time, "time", lambda: real() + shift["s"])
    return shift


def test_mail_never_confirmed_stays_readable(server, db):
    dm(server, "hello")
    for _ in range(3):
        assert "hello" in read_direct(server)
    assert unread(db) == 1


def test_mail_never_confirmed_wakes_the_lane_once_and_no_more(server, clock):
    lane = _Lane()
    server._hub_registry.bind(LANE, lane)
    dm(server, "hello")
    read_direct(server)
    for _ in range(6):
        clock["s"] += HOLD_MAX_SECONDS + 60
        _wakes(server, lane)
        read_direct(server)     # it reads each time, and never confirms
    assert len([w for w in lane.sent if "hello" in w]) == 1


def test_a_broadcast_never_confirmed_is_not_a_repeat_wake(server, clock):
    lane = _Lane()
    server._hub_registry.bind(LANE, lane)
    cast(server, "news")
    assert "news" in read_direct(server, "get_broadcasts_for_agent")
    for _ in range(4):
        clock["s"] += HOLD_MAX_SECONDS + 60
        _wakes(server, lane)
    assert lane.sent == []
    assert "news" in read_direct(server, "get_broadcasts_for_agent")


def test_a_later_wake_does_not_carry_the_old_pile(server, clock):
    lane = _Lane()
    server._hub_registry.bind(LANE, lane)
    for n in range(3):
        dm(server, f"old {n}")
    read_direct(server)
    clock["s"] += HOLD_MAX_SECONDS + 60
    _wakes(server, lane)        # the one hold wake, with all three
    lane.sent.clear()
    clock["s"] += HOLD_MAX_SECONDS + 60
    dm(server, "new and urgent", "urgent")
    assert any("new and urgent" in w for w in lane.sent)
    assert not any("old" in w for w in lane.sent), lane.sent


def test_the_doorbell_does_not_count_offered_mail(server):
    dm(server, "hello")
    assert json.loads(read_direct_ids(server))["count"] == 1
    read_direct(server)
    assert json.loads(read_direct_ids(server))["count"] == 0


def read_direct_ids(server) -> str:
    return do(server, "unread_ids", {"agent_name": LANE})


def test_new_mail_is_not_hidden_behind_old_unconfirmed_mail(server):
    for n in range(4):
        dm(server, f"old {n}")
    read_direct(server, limit=4)
    dm(server, "brand new")
    assert "brand new" in read_direct(server, limit=4)


def test_a_lost_answer_wakes_the_lane_again_within_the_hold_time(
        server, monkeypatch, capsys, clock):
    """The lane went idle without seeing it, so silence would hide it."""
    lane = _Lane()
    server._hub_registry.bind(LANE, lane)
    install(monkeypatch, server, lose={"get_messages"})
    dm(server, "the plan changed")
    stop(monkeypatch, capsys)
    clock["s"] += HOLD_MAX_SECONDS + 60
    assert any("the plan changed" in w for w in _wakes(server, lane))


# ---- what a confirm can reach -----------------------------------------------


def test_only_the_confirmed_messages_are_marked_read(server, db):
    dm(server, "one")
    dm(server, "two")
    read_direct(server)
    do(server, "confirm_received", {"agent_name": LANE, "refs": ref(db, "two")})
    left = read_direct(server)
    assert "one" in left and "two" not in left


def test_a_confirm_past_an_unconfirmed_broadcast_does_not_skip_it(server, db):
    cast(server, "one")
    cast(server, "two")
    read_direct(server, "get_broadcasts_for_agent")
    do(server, "confirm_received", {"agent_name": LANE, "refs": ref(db, "two")})
    assert "one" in read_direct(server, "get_broadcasts_for_agent")
    do(server, "confirm_received", {"agent_name": LANE, "refs": ref(db, "one")})
    assert read_direct(server, "get_broadcasts_for_agent") == ""


def test_mail_that_was_never_offered_cannot_be_confirmed(server, db):
    dm(server, "unseen")
    do(server, "confirm_received", {"agent_name": LANE, "refs": ref(db, "unseen")})
    assert unread(db) == 1
    shown = read_direct(server, compact=True, mark_idle=True, rendered_refs="none")
    assert "unseen" in shown and "already delivered live" not in shown


def test_one_lane_cannot_confirm_anothers_mail(server, db):
    dm(server, "for lane-a")
    read_direct(server)
    do(server, "confirm_received", {"agent_name": "bob", "refs": ref(db, "for lane-a")})
    assert unread(db) == 1


def test_a_keyed_lanes_mail_is_confirmed_only_by_that_lane(server, db):
    dm(server, "for lane-a")
    read_direct(server)
    do(server, "claim_agent_key", {"name": LANE})
    said = do(server, "confirm_received",
              {"agent_name": LANE, "refs": ref(db, "for lane-a")})
    assert said.startswith("REFUSED") and unread(db) == 1


@pytest.mark.parametrize("keyed", [True, False])
def test_a_plain_read_leaves_mail_unread_until_that_lane_confirms_it(server, db, keyed):
    """What G1 and G4 of the step 8 file no longer say, now that they drain
    the way the Stop hook does."""
    headers = {}
    if keyed:
        key = do(server, "claim_agent_key", {"name": LANE}).split("AGENT-KEY: ")[1].split()[0]
        headers = {"x-mcp-hub-agent-key": key}
    dm(server, "the plan changed")
    assert "the plan changed" in do(server, "get_messages", {"agent_name": LANE},
                                    headers=headers)
    assert unread(db) == 1
    do(server, "confirm_received",
       {"agent_name": LANE, "refs": ref(db, "the plan changed")}, headers=headers)
    assert unread(db) == 0


# ---- older clients, older hubs, no network ----------------------------------


def test_an_older_stop_hook_still_gets_its_mail_once(server, db):
    """It cannot confirm, and showing it the same mail at every Stop would
    never let the lane stop: for that caller alone, sent is read."""
    dm(server, "hello")
    cast(server, "news")
    old = {"compact": True, "rendered_refs": "none"}
    assert "hello" in read_direct(server, mark_idle=True, **old)
    assert "news" in read_direct(server, "get_broadcasts_for_agent", **old)
    assert unread(db) == 0
    assert read_direct(server, mark_idle=True, **old) == ""
    assert read_direct(server, "get_broadcasts_for_agent", **old) == ""


def test_a_new_stop_hook_works_against_an_older_hub(server, monkeypatch, capsys):
    real = g1_real_hub.call

    async def older(server, name, args, *a, **k):
        if name == "confirm_received":
            return "Unknown tool: confirm_received"
        return await real(server, name,
                          {k: v for k, v in args.items() if k != "confirms"}, *a, **k)

    monkeypatch.setattr(g1_real_hub, "call", older)
    install(monkeypatch, server)
    dm(server, "hello")
    assert "hello" in stop(monkeypatch, capsys)
    assert stop(monkeypatch, capsys) == ""


def test_a_caller_with_no_network_request_marks_read_at_once(server, db):
    dm(server, "hello")
    out = asyncio.run(server._tool_manager.call_tool(
        "get_messages", {"agent_name": LANE}, context=None))
    assert "hello" in g1_real_hub.text(out)
    assert unread(db) == 0


def test_an_unconfirmed_answer_does_not_say_it_was_marked_read(server):
    long = "x" * (hub.COMPACT_FULL_BODY_CHARS + 500)
    dm(server, long)
    cast(server, long)
    for tool in ("get_messages", "get_broadcasts_for_agent"):
        said = read_direct(server, tool, compact=True, confirms=True)
        assert "marked read" not in said and "cursor is advanced" not in said
        assert "get_history(" in said


def test_a_lanes_own_broadcast_does_not_hide_one_it_has_not_seen(server):
    """Sending used to move the sender's cursor past everything before it."""
    cast(server, "from bob")
    do(server, "broadcast", {"from_agent": LANE, "message": "my own", "scope": "sq"})
    shown = read_direct(server, "get_broadcasts_for_agent")
    assert "from bob" in shown and "my own" not in shown


def test_a_lanes_own_broadcast_is_never_its_news(server):
    do(server, "broadcast", {"from_agent": LANE, "message": "my own", "scope": "sq"})
    assert read_direct(server, "get_broadcasts_for_agent") == ""
    cast(server, "from bob")
    assert "my own" not in read_direct(server, "get_broadcasts_for_agent")


def test_a_pushed_broadcast_does_not_absorb_an_unconfirmed_one(server, db):
    """The hub used to take a live push as proof of everything before it."""
    cast(server, "one")
    read_direct(server, "get_broadcasts_for_agent")
    cast(server, "two")
    gen = server._hub_registry.generation(LANE) or "g"
    server._hub_registry.generation = lambda name: gen
    hub._get_db(db).execute(
        "UPDATE agents SET broadcast_pending_id = (SELECT MAX(id) FROM messages),"
        " broadcast_pending_gen = ? WHERE name = ?", (gen, LANE))
    hub._get_db(db).commit()
    shown = read_direct(server, "get_broadcasts_for_agent")
    assert "one" in shown and "two" in shown
