"""Mail the lane has already seen live does not cost it a turn.

The Stop hook lets a lane stop when everything it drained was "already
delivered live". It knows the hub's closing line by its exact words, and those
changed: the hub no longer says ", and now marked read" to a caller that
confirms its mail. So on the base every such Stop is blocked again, for nothing.
The broadcast closing line has its own words and was never known.

The closing lines here come from the real hub, never from a copy, so a change
of wording on one side alone turns this red.

FALSIFIERS (red on the base by behaviour): a direct message and a broadcast
already seen live.
GUARDS: they are marked read all the same; anything new still blocks; an
unknown closing line still blocks.
"""

from __future__ import annotations

import asyncio
import io
import json
from types import SimpleNamespace

import pytest

from mcp_hub import cli
from mcp_hub.server import create_server
from tests.g1_real_hub import call, install, rows

LANE = "lane-a"


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_HUB_AGENT_KEYS", "observe")
    monkeypatch.setenv("MCP_HUB_STATE_DIR", str(tmp_path / "state"))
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


def do(server, tool, args) -> str:
    return asyncio.run(call(server, tool, args))


def dm(server, text):
    do(server, "send", {"from_agent": "bob", "to": LANE, "message": text})


def cast(server, text):
    do(server, "broadcast", {"from_agent": "bob", "message": text, "scope": "sq"})


def seen_live(db, path, *bodies) -> str:
    """A session file that proves `bodies` were shown as they came in."""
    lines = []
    for body in bodies:
        ref, to = rows(db, "SELECT id, to_agent FROM messages WHERE body = ?",
                       body)[0]
        kind = "DM" if to else "BROADCAST"
        text = (f'<channel source="hub">{kind} from bob '
                f"⟨hub.msg/1?id={ref}⟩: {body}</channel>")
        lines.append(json.dumps(
            {"type": "user", "message": {"role": "user", "content": text}}))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def stop(monkeypatch, capsys, transcript) -> str:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
        {"session_id": "s1", "transcript_path": transcript})))
    capsys.readouterr()
    assert cli.stop_hook_command(SimpleNamespace(
        name=LANE, project="p", hub_url="http://hub.invalid/mcp")) == 0
    out = capsys.readouterr().out.strip()
    return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""


def answer(calls, tool) -> str:
    return next(out for name, _args, _headers, out in calls if name == tool)


# ---- falsifiers -------------------------------------------------------------


@pytest.mark.parametrize("puts", [
    [("get_messages", dm)],
    [("get_broadcasts_for_agent", cast)],
    [("get_messages", dm), ("get_broadcasts_for_agent", cast)],
], ids=["message", "broadcast", "both"])
def test_mail_seen_live_lets_the_lane_stop(
        server, db, tmp_path, monkeypatch, capsys, puts):
    calls = install(monkeypatch, server)
    for tool, put in puts:
        put(server, f"seen {tool}")
    transcript = seen_live(db, tmp_path / "t.jsonl",
                           *[f"seen {tool}" for tool, _put in puts])
    said = stop(monkeypatch, capsys, transcript)
    for tool, _put in puts:
        assert "already surfaced live" in answer(calls, tool), "not the case meant"
    assert said == ""


@pytest.mark.parametrize("tool, put", [
    ("get_messages", dm), ("get_broadcasts_for_agent", cast)])
def test_the_closing_line_of_a_hub_that_marks_read_at_once_is_known(
        server, db, tool, put):
    """The hook and the hub are never updated in the same moment."""
    put(server, "seen")
    ref = rows(db, "SELECT id FROM messages WHERE body = 'seen'")[0][0]
    drained = do(server, tool, {
        "agent_name": LANE, "bind": False, "compact": True,
        "rendered_refs": str(ref)})
    assert ", and " in drained.splitlines()[-1], "not the case meant"
    assert cli._all_already_delivered(drained) is True


# ---- guards -----------------------------------------------------------------


def test_what_was_seen_live_is_still_marked_read(
        server, db, tmp_path, monkeypatch, capsys):
    install(monkeypatch, server)
    dm(server, "seen")
    cast(server, "seen too")
    stop(monkeypatch, capsys, seen_live(db, tmp_path / "t.jsonl", "seen", "seen too"))
    assert rows(db, "SELECT read FROM messages WHERE body = 'seen'") == [(1,)]
    top = rows(db, "SELECT MAX(id) FROM messages WHERE channel = 'general'")
    assert rows(db, "SELECT last_broadcast_seen_id FROM agents WHERE name = ?",
                LANE) == top


@pytest.mark.parametrize("put", [dm, cast])
def test_one_new_item_among_the_seen_still_blocks(
        server, db, tmp_path, monkeypatch, capsys, put):
    install(monkeypatch, server)
    put(server, "seen")
    put(server, "brand new")
    said = stop(monkeypatch, capsys, seen_live(db, tmp_path / "t.jsonl", "seen"))
    assert "brand new" in said


@pytest.mark.parametrize("known, unknown", [
    ("'))", "')) (and one more thing)"),
    ("'))", "'))\nplease also restart the build"),
    ("save context", "save context, and 2 more are waiting"),
    ("surfaced live", "surfaced live and 2 past the 5-message cap"),
])
def test_a_closing_line_it_does_not_know_still_blocks(server, db, known, unknown):
    dm(server, "seen")
    ref = rows(db, "SELECT id FROM messages WHERE body = 'seen'")[0][0]
    drained = do(server, "get_messages", {
        "agent_name": LANE, "bind": False, "compact": True, "confirms": True,
        "rendered_refs": str(ref)})
    assert drained.splitlines()[-1].count(known) == 1
    assert cli._all_already_delivered(drained.replace(known, unknown)) is False
