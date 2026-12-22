"""v2-fleet g1 (mcp-hub review 2026-12-22, finding 2): a refused inbox read is
an error the Stop hook says once per session, never mail and never a loop.

Under THE RULE (step 8) a keyed lane whose key file is missing is refused its
own inbox, in observe as in enforce. The hook printed any text the hub
returned as "Direct messages", so every Stop blocked, the lane took a turn,
and the next Stop did the same. The loop backstop applies only when there is
no text.

The real hook runs against the real hub over the HTTP context; only the
network is replaced (g1_real_hub).

FALSIFIERS (red on the base by behaviour): r1, r2, r3, r4.
GUARDS (green before and after): the good-key drain, the DM whose own words
look like a refusal, nothing marked read by a refusal, no key file on an
unkeyed name.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcp_hub import cli
from mcp_hub.server import create_server
from tests.g1_real_hub import KEY_HEADER, Sess, call, install, rows

LANE = "lane-a"
KEY_RE = re.compile(r"AGENT-KEY: ([0-9a-f]{64})")


@pytest.fixture(autouse=True)
def _observe(monkeypatch):
    monkeypatch.setenv("MCP_HUB_AGENT_KEYS", "observe")
    monkeypatch.delenv("MCP_HUB_OPERATOR_TOKEN", raising=False)
    monkeypatch.delenv("MCP_HUB_DEFER_LOW", raising=False)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "hub.db"


@pytest.fixture
def server(db: Path):
    return create_server(db_path=db)


def _lane(server, *, keyed: bool = True, body: str = "please look") -> str:
    """A lane that is online with one DM waiting. Returns its key."""
    async def go() -> str:
        key = ""
        if keyed:
            key = KEY_RE.search(await call(
                server, "claim_agent_key", {"name": LANE})).group(1)
        await call(server, "register", {"name": LANE, "project": "p"},
                   {KEY_HEADER: key} if key else {}, Sess("claude-code"))
        await call(server, "register", {"name": "bob", "project": "p"},
                   {}, Sess("claude-code"))
        await call(server, "send", {"from_agent": "bob", "to": LANE,
                                    "message": body})
        return key
    return asyncio.run(go())


def _hold_key(key: str) -> None:
    path = cli._agent_key_file(LANE)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(key)


def _stop(monkeypatch, capsys, session: str = "s1", active: bool = False) -> str:
    """One Stop. Returns the text it blocked with, "" when it let go."""
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
        {"session_id": session, "stop_hook_active": active})))
    capsys.readouterr()
    assert cli.stop_hook_command(SimpleNamespace(
        name=LANE, project="p", hub_url="http://hub.invalid/mcp")) == 0
    out = capsys.readouterr().out.strip()
    if not out:
        return ""
    doc = json.loads(out)
    return (doc.get("reason")
            or doc["hookSpecificOutput"]["additionalContext"])


def _unread(db: Path) -> int:
    return rows(db, "SELECT COUNT(*) FROM messages WHERE to_agent = ? AND "
                    "read = 0 AND from_agent = 'bob'", LANE)[0][0]


def test_r1_a_refused_read_blocks_once_per_session(
        server, db, monkeypatch, capsys):
    _lane(server)
    install(monkeypatch, server)
    # A natural Stop, the re-fire its block causes, then two later turns.
    said = [_stop(monkeypatch, capsys, active=a)
            for a in (False, True, False, False)]
    assert [bool(s) for s in said] == [True, False, False, False], said


def test_r2_the_refusal_is_never_shown_as_mail(server, monkeypatch, capsys):
    _lane(server)
    install(monkeypatch, server)
    said = _stop(monkeypatch, capsys)
    assert "REFUSED" in said and "agent-key ensure" in said, said
    assert "**Direct messages:**" not in said, said
    assert "**Broadcasts" not in said, said
    assert said.count("REFUSED") == 1, "both reads were refused; say it once"


def test_r3_a_new_session_is_told_again(server, monkeypatch, capsys):
    _lane(server)
    install(monkeypatch, server)
    said = [_stop(monkeypatch, capsys, session=s)
            for s in ("s1", "s1", "s2", "s2")]
    assert [bool(s) for s in said] == [True, False, True, False], said


def test_r4_the_drain_record_says_it_was_an_error(server, monkeypatch, capsys):
    _lane(server)
    install(monkeypatch, server)
    recs = []
    monkeypatch.setattr(cli, "_log_activity", recs.append)
    _stop(monkeypatch, capsys)
    _stop(monkeypatch, capsys)
    drains = [r for r in recs if r.get("kind") == "drain"]
    assert [(r["error"], r["surfaced"]) for r in drains] == [
        (True, True), (True, False)], drains


def test_guard_a_refusal_costs_no_mail_and_the_key_brings_it(
        server, db, monkeypatch, capsys):
    key = _lane(server)
    install(monkeypatch, server)
    _stop(monkeypatch, capsys)
    assert _unread(db) == 1
    _hold_key(key)
    said = _stop(monkeypatch, capsys)
    assert "please look" in said and "REFUSED" not in said, said
    assert _unread(db) == 0


def test_guard_a_dm_whose_words_look_like_a_refusal_is_still_mail(
        server, monkeypatch, capsys):
    _hold_key(_lane(server, body="REFUSED: 'x' holds an agent key"))
    install(monkeypatch, server)
    said = _stop(monkeypatch, capsys)
    assert "**Direct messages:**" in said
    assert "REFUSED: 'x' holds an agent key" in said


def test_guard_an_unkeyed_lane_reads_its_mail_without_a_key(
        server, monkeypatch, capsys):
    _lane(server, keyed=False)
    install(monkeypatch, server)
    assert "please look" in _stop(monkeypatch, capsys)
    assert _stop(monkeypatch, capsys) == ""


def test_guard_the_refusal_never_carries_a_key(server, monkeypatch, capsys):
    key = _lane(server)
    install(monkeypatch, server)
    said = _stop(monkeypatch, capsys)
    assert key not in said
    assert hashlib.sha256(key.encode()).hexdigest() not in said
