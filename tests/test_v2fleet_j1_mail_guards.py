"""Mail, wakes, staged memory and first claims: the cases no test held before.

Tests only. Every one passes on the code as it stands; each was shown to FAIL
with one fault planted in that code (named beside it), so the behaviour it
describes can no longer be lost quietly.
"""

from __future__ import annotations

import argparse
import io
import json
from types import SimpleNamespace

import mcp
import pytest

import mcp_hub.server as hub
from mcp_hub import cli
from mcp_hub.seat import hooks_settings_content
from mcp_hub.server import HOLD_MAX_SECONDS, create_server
from tests.g1_real_hub import KEY_HEADER, Sess, call, install, rows
from tests.test_v2fleet_i7_offline_name_needs_its_key import _Hub, _Sess

LANE, MATE = "lane-a", "lane-b"
PROJECT = "acme/widgets"
HOME, AWAY = "100.64.0.9", "100.64.0.200"
MAIL, NEWS = "get_messages", "get_broadcasts_for_agent"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("MCP_HUB_AGENT_KEYS", "observe")
    for name in ("MCP_HUB_OPERATOR_TOKEN", "MCP_HUB_DEFER_LOW"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def db(tmp_path):
    return tmp_path / "hub.db"


@pytest.fixture
async def server(db):
    server = create_server(db_path=db)
    for name, squads in ((LANE, "sq,quiet"), (MATE, "sq"), ("bob", "sq,quiet,other")):
        await call(server, "register", {"name": name, "project": PROJECT, "squads": squads})
    return server


@pytest.fixture
def clock(monkeypatch):
    """hub's own clock, moved by hand."""
    real = hub.time.time
    shift = {"s": 0.0}
    monkeypatch.setattr(hub.time, "time", lambda: real() + shift["s"])
    return shift


async def dm(server, text, **more):
    await call(server, "send", {"from_agent": "bob", "to": LANE, "message": text, **more})


async def cast(server, text, scope="sq", who="bob"):
    out = await call(server, "broadcast",
                     {"from_agent": who, "message": text, "scope": scope})
    assert not out.startswith("REFUSED"), out


async def read(server, tool=MAIL, who=LANE, **args) -> str:
    return await call(server, tool, {"agent_name": who, "bind": False, **args})


async def confirm(server, db, *bodies, who=LANE) -> str:
    refs = [rows(db, "SELECT id FROM messages WHERE body = ?", b)[0][0] for b in bodies]
    return await call(server, "confirm_received",
                      {"agent_name": who, "refs": ",".join(map(str, refs))})


# ---- a seat may confirm its mail ------------------------------------------------


def test_a_seat_is_allowed_to_confirm_its_mail():  # S11
    allow = hooks_settings_content()["permissions"]["allow"]
    assert {f"mcp__hub__{t}" for t in (MAIL, NEWS, "confirm_received")} <= set(allow)


# ---- which broadcasts hold the read mark back ------------------------------------


@pytest.mark.parametrize("sent_to_another", [False, True])
async def test_a_broadcast_never_sent_to_the_lane_cannot_be_confirmed(
        server, db, sent_to_another):  # U19
    await cast(server, "news")
    if sent_to_another:
        assert "news" in await read(server, NEWS, who=MATE)
    assert await confirm(server, db, "news") == "confirmed 0 message(s)"
    for _ in range(2):
        assert "news" in await read(server, NEWS)


@pytest.mark.parametrize("between", [
    "its own",              # U09
    "another squad's",      # U10
    "a muted squad's",      # U15
])
async def test_a_broadcast_the_lane_is_never_shown_does_not_hold_the_mark(
        server, db, between):
    await call(server, "mute_squad", {"name": LANE, "squad": "quiet"})
    await cast(server, "one")
    if between == "its own":
        await cast(server, "unshown", who=LANE)
    else:
        await cast(server, "unshown", scope="other" if "another" in between else "quiet")
    await cast(server, "two")
    shown = await read(server, NEWS)
    assert "one" in shown and "two" in shown and "unshown" not in shown
    await confirm(server, db, "one", "two")
    assert await read(server, NEWS) == ""


@pytest.mark.parametrize("scope", ["sq", "fleet"])
async def test_confirming_a_later_broadcast_does_not_skip_an_earlier_one(
        server, db, scope):
    await cast(server, "one", scope=scope)
    await cast(server, "two")
    await read(server, NEWS)
    await confirm(server, db, "two")
    assert "one" in await read(server, NEWS)


async def test_another_lanes_confirm_does_not_count_as_mine(server, db):  # U11
    await cast(server, "one")
    await cast(server, "two")
    for who in (LANE, MATE):
        await read(server, NEWS, who=who)
    await confirm(server, db, "one", who=MATE)
    await confirm(server, db, "two")
    assert "one" in await read(server, NEWS)


# ---- what in a session file proves mail was shown ----------------------------------


def _hook(text, kind="hook_additional_context", event="Stop"):
    return [{"type": "attachment", "attachment": {
        "type": kind, "hookEvent": event, "content": [text]}}]


def _said(text, meta, opening):
    return [{"type": "user", "isMeta": meta, "message": {
        "role": "user", "content": f"{opening}\n{text}"}}]


def _tool(text, name, asked=None):
    return [
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "toolu_1", "name": name,
             "input": asked or {}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": text}]}}]


async def _next_stop(server, monkeypatch, capsys, tmp_path, shape) -> str:
    """The lane read its mail; `shape` is how its session file holds the text.
    Returns what the Stop hook then shows."""
    await dm(server, "the plan changed")
    records = shape(await read(server))
    seen = tmp_path / "t.jsonl"
    seen.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    calls = install(monkeypatch, server)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
        {"session_id": "s1", "transcript_path": str(seen)})))
    capsys.readouterr()
    await _in_thread(cli.stop_hook_command, SimpleNamespace(
        name=LANE, project=PROJECT, hub_url="http://hub.invalid/mcp"))
    assert MAIL in [c[0] for c in calls]
    return capsys.readouterr().out


async def _in_thread(command, *args):
    """cli's commands start their own event loop, so they need a thread."""
    import anyio

    return await anyio.to_thread.run_sync(lambda: command(*args))


@pytest.mark.parametrize("shape", [
    lambda t: _hook(t, event="SessionStart"),                       # R02
    lambda t: _hook(t, event="UserPromptSubmit"),
    lambda t: _hook(t, event="SubagentStop"),
    lambda t: _hook(t, kind="hook_success"),                        # R03
    lambda t: _said(t, False, "Stop hook feedback:"),               # R04
    lambda t: _said(t, True, "Caveat: from a local command"),       # R05
    lambda t: _said(t, True, "Quoted. Stop hook feedback:"),
    lambda t: _said(t, True, "Stop hook output:"),
    lambda t: _tool(t, "notes__get_messages"),                      # R06
    lambda t: _tool(t, "my_notes__get_messages"),
    # The call names a mail tool, so its record is not skipped unread.  R07
    lambda t: _tool(t, "mcp__docs__search", {"query": MAIL}),
    lambda t: _tool(t, "mcp__docs__get_page", {"query": MAIL}),
    lambda t: _tool(t, "mcp__hub__get_history", {"query": MAIL}),
    lambda t: _tool(t, "mcp__hub__get_channel_messages", {"query": MAIL}),
    lambda t: _tool(t, "mcp__hub__get_broadcasts", {"query": MAIL}),
], ids=["the session-start hook", "the prompt hook", "a subagent's stop hook",
        "another record", "typed by a person", "another client note",
        "a note that quotes it", "a note that opens like it",
        "not an MCP server", "nor this one", "another server's tool",
        "another server's get tool", "the hub's history", "a channel's posts",
        "the open broadcast feed"])
async def test_the_same_text_from_elsewhere_does_not_prove_it_was_shown(
        server, monkeypatch, capsys, tmp_path, shape):
    assert "the plan changed" in await _next_stop(
        server, monkeypatch, capsys, tmp_path, shape)


@pytest.mark.parametrize("shape", [
    lambda t: _hook(t),
    lambda t: _said(t, True, "Stop hook feedback:"),                # R18
    lambda t: _tool(t, "mcp__hub__get_messages"),
], ids=["the stop hook", "the older stop hook", "the lane's own read"])
async def test_each_real_way_of_showing_it_does(
        server, monkeypatch, capsys, tmp_path, shape):
    assert "the plan changed" not in await _next_stop(
        server, monkeypatch, capsys, tmp_path, shape)


# ---- wakes ------------------------------------------------------------------------


class _Lane(Sess):
    def __init__(self):
        super().__init__("claude-code")
        self._write_stream = object()
        self.sent: list[str] = []

    async def send_notification(self, note, *a, **k):
        root = getattr(note, "root", note)
        self.sent.append(str(getattr(root, "params", root)))


async def _sweep(server, clock) -> None:
    clock["s"] += HOLD_MAX_SECONDS + 60
    await server._hub_hold_sweep_pass()


async def test_a_hold_wake_for_new_mail_leaves_the_old_pile_out(server, clock):  # W01
    lane = _Lane()
    server._hub_registry.bind(LANE, lane)
    await dm(server, "old")
    await read(server)
    await _sweep(server, clock)
    assert len(lane.sent) == 1 and "old" in lane.sent[0]
    await dm(server, "new")
    await _sweep(server, clock)
    assert len(lane.sent) == 2 and "new" in lane.sent[1] and "old" not in lane.sent[1]


async def test_mail_a_wake_showed_is_not_printed_in_full_again(server, clock):  # W04
    lane = _Lane()
    server._hub_registry.bind(LANE, lane)
    await dm(server, "the plan changed " * 20)
    await read(server)
    await _sweep(server, clock)
    # The woken lane acts, which proves the wake reached it.
    await call(server, "send", {"from_agent": LANE, "to": "bob", "message": "ok"},
               session=lane)
    assert "already delivered live" in await read(server, compact=True, confirms=True)


async def test_a_read_in_the_last_ten_minutes_holds_the_wake(server, clock):  # W07
    lane = _Lane()
    server._hub_registry.bind(LANE, lane)
    await dm(server, "the plan changed")
    clock["s"] += HOLD_MAX_SECONDS + 60
    await read(server)
    await server._hub_hold_sweep_pass()
    assert lane.sent == [], "it was sent to the lane a moment ago"
    await _sweep(server, clock)
    assert len(lane.sent) == 1


@pytest.mark.parametrize("was_read, wakes", [
    (True, 1),      # W03: carried once, then left to the next read
    (False, 2),     # W05: never sent to the lane, so the hold goes on
])
async def test_a_wake_only_the_second_session_got(db, clock, was_read, wakes):
    """The lane's main session has no open stream, so its other one is woken."""
    h = _Hub(db)
    for name in (LANE, "bob"):
        await call(h.server, "register", {"name": name, "project": PROJECT})
    other, main = _Sess(), _Sess()
    h.connect(other)
    h.connect(main, get=False)
    h.registry.bind(LANE, other)
    h.registry.bind(LANE, main)
    await dm(h.server, "the plan changed")
    if was_read:
        await read(h.server)
    for _ in range(3 if was_read else 2):
        await _sweep(h.server, clock)
    assert (len(main.sent), len(other.sent)) == (0, wakes)


# ---- staged memory -----------------------------------------------------------------


@pytest.fixture
async def keys(server) -> dict[str, dict[str, str]]:
    """Two keyed lanes in one project."""
    out = {}
    for name in (LANE, MATE):
        said = await call(server, "claim_agent_key", {"name": name})
        out[name] = {KEY_HEADER: said.split("AGENT-KEY: ")[1].split()[0]}
    return out


@pytest.mark.parametrize("who", [LANE, MATE])
async def test_every_keyed_lane_of_a_project_can_use_its_memory(server, keys, who):  # P05
    file = {"project": PROJECT, "filename": "topic.md"}
    for tool, args in (("memory_put", {**file, "content": "the plan"}),
                       ("memory_list", {"project": PROJECT}), ("memory_get", file)):
        said = await call(server, tool, args, headers=keys[who])
        assert said and not said.startswith("REFUSED"), said


@pytest.fixture
def folder(server, keys, monkeypatch, tmp_path):
    """The lane's folder on this machine: its memory files and its saved key."""
    mem = tmp_path / "mem"
    mem.mkdir()
    monkeypatch.setattr(cli, "_claude_memory_dir", lambda _cwd: mem)
    monkeypatch.setattr(cli, "_derive_agent_identity", lambda _cwd: (LANE, PROJECT))
    key_file = cli._agent_key_file(LANE)
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_text(keys[LANE][KEY_HEADER])
    key_file.chmod(0o600)
    return mem


def _refused_from(monkeypatch, tool, nth):
    """The hub stops taking the lane's key at the nth call of `tool`."""
    real = mcp.ClientSession.call_tool
    seen = {"n": 0}

    async def revoked(self, name, args):
        seen["n"] += name == tool
        if seen["n"] >= nth:
            self.headers = {}
        return await real(self, name, args)

    monkeypatch.setattr(mcp.ClientSession, "call_tool", revoked)


def _args():
    return argparse.Namespace(path=None, hub_url="http://hub.invalid/mcp", force=False,
                              dry_run=False, replace_index=False)


async def test_an_export_stops_at_the_first_refused_file(
        server, folder, monkeypatch, capsys):  # P20 P21
    for name in ("a.md", "b.md", "c.md"):
        (folder / name).write_text(f"text of {name}")
    calls = install(monkeypatch, server)
    _refused_from(monkeypatch, "memory_put", 2)
    assert await _in_thread(cli.memory_export_command, _args()) == 1
    said = capsys.readouterr()
    assert "b.md" in said.err and "REFUSED" in said.err and "exported" not in said.out
    assert [(c[0], c[1].get("filename")) for c in calls] == [
        ("memory_put", "a.md"), ("memory_put", "b.md")], "no more files, no twin told"


async def test_an_import_refused_at_the_second_file_writes_neither(
        server, keys, folder, monkeypatch, capsys):  # P27
    for name in ("a.md", "b.md"):
        await call(server, "memory_put", {"project": PROJECT, "filename": name,
                                          "content": f"text of {name}"},
                   headers=keys[LANE])
    install(monkeypatch, server)
    _refused_from(monkeypatch, "memory_get", 2)
    assert await _in_thread(cli.memory_import_command, _args()) == 1
    assert "REFUSED" in capsys.readouterr().err
    assert list(folder.iterdir()) == []


# ---- first claims --------------------------------------------------------------------


@pytest.fixture
def bare(db):
    """A hub nobody has registered on yet."""
    return create_server(db_path=db)


async def _live(server, *hosts):
    for host in hosts:
        said = await call(server, "register", {"name": LANE, "project": PROJECT},
                          session=Sess("claude-code"), host=host)
        assert said.startswith("Registered")


async def _claim(server, host) -> str:
    return await call(server, "claim_agent_key", {"name": LANE}, host=host)


@pytest.mark.parametrize("home, away", [
    (HOME, "100.127.255.254"), ("100.127.255.254", HOME),       # C02
    (f"::ffff:{HOME}", AWAY), (HOME, f"::ffff:{AWAY}"),         # C03
    ("fd7a:115c:a1e0::9", "fd7a:115c:a1e0:ab12:4843:cd96:6258:b240"),
])
async def test_every_address_of_the_private_network_is_compared(bare, db, home, away):
    await _live(bare, home)
    assert (await _claim(bare, away)).startswith("REFUSED")
    assert rows(db, "SELECT COUNT(*) FROM agent_keys") == [(0,)]


@pytest.mark.parametrize("outside", ["100.63.255.254", "100.128.0.1"])
async def test_an_address_just_outside_it_names_no_machine(bare, db, outside):
    """So the claim goes through, and is recorded as not checked."""
    await _live(bare, HOME)
    assert (await _claim(bare, outside)).startswith("AGENT-KEY")
    assert rows(db, "SELECT COUNT(*) FROM agent_key_events "
                    "WHERE verdict = 'claimed-unchecked'") == [(1,)]


async def test_one_machines_address_in_either_spelling_is_one_machine(bare, db):  # C03
    await _live(bare, f"::ffff:{HOME}")
    assert (await _claim(bare, HOME)).startswith("AGENT-KEY")
    assert rows(db, "SELECT COUNT(*) FROM agent_key_events") == [(0,)], "not unchecked"


@pytest.mark.parametrize("host", [HOME, AWAY])
async def test_a_name_live_on_two_machines_is_claimed_from_each(bare, host):  # C16
    await _live(bare, AWAY, HOME)
    assert (await _claim(bare, host)).startswith("AGENT-KEY")


async def test_a_session_that_is_gone_is_no_machine_of_the_lanes(db):  # C11
    h = _Hub(db)
    gone, live = _Sess(), _Sess()
    for sess, host in ((gone, AWAY), (live, HOME)):
        h.connect(sess)
        await call(h.server, "register", {"name": LANE, "project": PROJECT},
                   session=sess, host=host)
    h.disconnect(gone)
    assert (await _claim(h.server, AWAY)).startswith("REFUSED")
    assert (await _claim(h.server, HOME)).startswith("AGENT-KEY")
