"""A blank standby session is not rung until someone uses it.

Backgrounding a chat also starts an empty session in the same folder. A ring
gives it a turn, and that turn registers it as the lane (reliable-ai 53174)."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json

import pytest

from mcp_hub import cli, lane_doorbell

LANE = "standby-lane"


class _Hub:
    @contextlib.asynccontextmanager
    async def open(self, _url, _headers=None):
        yield self

    async def call_tool(self, _name, _arguments=None):
        return json.dumps({"unread": [{"id": 7, "priority": "urgent"}]})


def _drive(tmp_path, monkeypatch, statuses, *, standby, transcript_at=None):
    """One poll per status; returns the polls (by index) that rang. The
    session's transcript appears before poll `transcript_at`."""
    monkeypatch.setenv("MCP_HUB_STATE_DIR", str(tmp_path / "state"))
    sock, session = tmp_path / "s", tmp_path / "1.json"
    sock.touch()
    transcript = tmp_path / "t.jsonl"
    rings: list[int] = []
    poll = 0

    def put(status):
        session.write_text(json.dumps({"status": status}), encoding="utf-8")

    async def sleep():
        nonlocal poll
        poll += 1
        if poll == transcript_at:
            transcript.touch()
        if poll == len(statuses):
            sock.unlink()
        else:
            put(statuses[poll])

    put(statuses[0])
    monkeypatch.setattr(lane_doorbell, "open_hub", _Hub().open)
    monkeypatch.setattr(lane_doorbell, "send_nudge",
                        lambda _s: rings.append(poll) or True)
    asyncio.run(asyncio.wait_for(lane_doorbell.run(
        LANE, hub_url="http://x/mcp", session_file=session, socket_path=sock,
        sleep=sleep, standby=standby, transcript=transcript), timeout=10))
    return rings


def test_an_unused_standby_is_never_rung_even_for_urgent(tmp_path, monkeypatch):
    assert _drive(tmp_path, monkeypatch, ["idle", "shell", "idle"], standby=True) == []


def test_a_standby_rings_normally_once_it_has_been_used(tmp_path, monkeypatch):
    assert _drive(tmp_path, monkeypatch, ["idle", "busy", "idle"], standby=True) == [2]


def test_a_first_turn_the_doorbell_never_saw_still_counts_as_use(tmp_path, monkeypatch):
    """The hub was unreachable for the whole turn, so no poll read `busy`."""
    assert _drive(tmp_path, monkeypatch, ["idle", "idle", "idle"], standby=True,
                  transcript_at=1) == [1]


def test_any_other_session_rings_at_once(tmp_path, monkeypatch):
    assert _drive(tmp_path, monkeypatch, ["idle", "idle"], standby=False) == [0]


@pytest.mark.parametrize("source,job_dir,expected", [
    ("startup", "/j/67c1acb7", True),    # blank standby
    ("fork", "/j/67c1acb7", False),      # the real chat, backgrounded
    ("startup", "/j/cfde29d1", False),   # inherited from another session
    ("startup", None, False),            # a terminal start
    ("resume", None, False),
])
def test_the_hook_passes_standby_from_source_and_job_dir(
    tmp_path, monkeypatch, source, job_dir, expected,
):
    monkeypatch.setenv("MCP_HUB_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("CLAUDE_JOB_DIR", raising=False)
    if job_dir:
        monkeypatch.setenv("CLAUDE_JOB_DIR", job_dir)
    monkeypatch.setattr(cli, "_read_hook_stdin",
                        lambda: {"cwd": str(tmp_path), "source": source,
                                 "session_id": "67c1acb7-5740-4262-8cb2",
                                 "transcript_path": "/t/67c1acb7.jsonl"})
    monkeypatch.setattr(cli, "_resolve_agent_identity", lambda *_a: (LANE, "p"))
    monkeypatch.setattr(lane_doorbell, "opted_in", lambda _l: True)
    seen = []
    monkeypatch.setattr(lane_doorbell, "_run_attached",
                        lambda _l, _u, **kw: seen.append(kw) or 0)
    assert lane_doorbell.command(argparse.Namespace(
        action=None, from_session_start=True, name=None, project=None,
        hub_url="http://x/mcp")) == 0
    assert seen == [{"standby": expected, "transcript": "/t/67c1acb7.jsonl"}]
