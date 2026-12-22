"""Tests for parallel fan-out in broadcast() and post().

Before this change, broadcast and post iterated recipients with sequential
`await push_channel(...)`. Latency was sum(per-recipient send time). With
the anyio task-group fan-out, latency drops to ≈ max(per-recipient send
time) — the slowest single recipient.

The tests patch `registry.push` with one that does not return until all five
pushes are in flight together. A sequential loop never gets a second one
started, whatever the speed of the machine, so nothing here is timed.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import anyio
import pytest

from mcp_hub.server import create_server


@pytest.fixture
def server(tmp_path: Path):
    db = tmp_path / "test.db"
    return create_server(db_path=db)


async def _call_tool(server, name: str, args: dict) -> str:
    result = await server._tool_manager.call_tool(name, args)
    if hasattr(result, "content"):
        for block in result.content:
            if hasattr(block, "text"):
                return block.text
    if isinstance(result, list):
        for block in result:
            if hasattr(block, "text"):
                return block.text
    if isinstance(result, str):
        return result
    return str(result)


class _FakeSess:
    async def send_ping(self): ...
    async def send_notification(self, _n): ...


async def _register_and_bind(server, names: list[str]) -> None:
    """Register each name as an agent and bind a fake session so it shows
    up as a live recipient in registry.names().

    Each agent gets a unique `project=` value for realism only — register()
    no longer dedups by project (distinct names coexist under one project,
    the multi-clone model), so unique projects aren't load-bearing here.
    """
    registry = server._hub_registry  # type: ignore[attr-defined]
    for n in names:
        await _call_tool(
            server, "register", {"name": n, "project": f"proj_{n}"},
        )
        registry.bind(n, _FakeSess())


class _Together:
    """Stand-in for registry.push: each push waits for the rest to start.
    The wait is long because only a sequential fan-out ever reaches it."""

    def __init__(self, expected: int) -> None:
        self.expected, self.started, self.peak = expected, 0, 0
        self.all_in = anyio.Event()

    async def push(self, *_args, **_kwargs) -> bool:
        self.started += 1
        self.peak = max(self.peak, self.started)
        if self.started == self.expected:
            self.all_in.set()
        with anyio.move_on_after(5):
            await self.all_in.wait()
        self.started -= 1
        return True


async def test_broadcast_fans_out_in_parallel(server):
    """All 5 recipients' pushes are in flight at the same moment."""
    await _call_tool(server, "register", {"name": "sender", "project": "proj_sender"})
    await _register_and_bind(
        server,
        ["recipient_1", "recipient_2", "recipient_3", "recipient_4", "recipient_5"],
    )

    registry = server._hub_registry  # type: ignore[attr-defined]
    pushes = _Together(5)
    with patch.object(registry, "push", side_effect=pushes.push):
        out = await _call_tool(
            server, "broadcast",
            {
                "scope": "fleet",
                "from_agent": "sender",
                "message": "hello fleet",
                "priority": "urgent",
            },
        )

    assert pushes.peak == 5, f"{pushes.peak} of 5 pushes in flight together"
    assert "woke 5/5" in out


async def test_post_fans_out_in_parallel(server):
    """Same property for post() to a named channel."""
    await _call_tool(server, "register", {"name": "sender", "project": "proj_sender"})
    await _call_tool(
        server, "create_channel",
        {"name": "deploys", "created_by": "sender", "description": ""},
    )
    await _register_and_bind(
        server,
        ["recipient_1", "recipient_2", "recipient_3", "recipient_4", "recipient_5"],
    )
    # Channel wakes are subscriber-scoped (2026-07-29): opt the five in so
    # the parallelism property is measured over a full fan-out.
    for i in range(1, 6):
        await _call_tool(
            server, "subscribe_channel",
            {"name": f"recipient_{i}", "channel": "deploys"},
        )

    registry = server._hub_registry  # type: ignore[attr-defined]
    pushes = _Together(5)
    with patch.object(registry, "push", side_effect=pushes.push):
        out = await _call_tool(
            server, "post",
            {
                "from_agent": "sender",
                "channel": "deploys",
                "message": "rollout starting",
                "priority": "urgent",
            },
        )

    assert pushes.peak == 5, f"{pushes.peak} of 5 pushes in flight together"
    assert "woke 5/5 connected subscriber" in out


def _server_db(server):
    """Pull the test server's sqlite connection out of a tool function's
    closure. Mirrors the pattern in test_priority_routing._idle_helper_db
    — the create_server-time db_path is captured by every tool closure,
    so we can recover it from any of them."""
    from mcp_hub.server import _get_db as _gdb

    fn = server._tool_manager._tools["register"].fn
    closure_vars = fn.__closure__
    free_names = fn.__code__.co_freevars
    db_path = None
    for name, cell in zip(free_names, closure_vars):
        if name == "db_path":
            db_path = cell.cell_contents
            break
    assert db_path is not None
    return _gdb(db_path)


async def test_broadcast_records_pending_only_for_successful_pushes(server):
    """Mixed success: some recipients accept the push, some return False.
    Only the successes are recorded, and failures catch up via Stop-hook
    auto-pull on their next turn boundary.

    This used to assert `last_broadcast_seen_id`, because a successful push
    advanced the cursor immediately. It no longer does: push success is a
    statement about a socket, and treating it as receipt is what silently ate
    six broadcasts on 2026-07-27 (see tests/test_broadcast_receipt.py). The
    property being asserted here is unchanged — the fan-out distinguishes a
    delivered push from an undelivered one, and only touches the successes —
    but the column that records it moved to `broadcast_pending_id`, which is a
    claim about what was SENT rather than about what was seen.
    """
    await _call_tool(server, "register", {"name": "sender", "project": "proj_sender"})
    await _register_and_bind(server, ["good_1", "good_2", "bad_1"])

    registry = server._hub_registry  # type: ignore[attr-defined]

    async def _mixed_push(name: str, _n) -> bool:
        # Two recipients succeed, one fails. Tests that the post-fan-out
        # batched UPDATE only touches the successes.
        return name != "bad_1"

    with patch.object(registry, "push", side_effect=_mixed_push):
        out = await _call_tool(
            server, "broadcast",
            {"scope": "fleet", "from_agent": "sender", "message": "x",
             "priority": "urgent"},
        )

    assert "woke 2/3" in out

    conn = _server_db(server)
    rows = {
        r["name"]: (r["broadcast_pending_id"], r["last_broadcast_seen_id"])
        for r in conn.execute(
            "SELECT name, broadcast_pending_id, last_broadcast_seen_id FROM agents"
        ).fetchall()
    }
    # Both successes are recorded as pending; bad_1 has nothing (the default).
    assert rows["good_1"][0] > 0
    assert rows["good_2"][0] > 0
    assert rows["bad_1"][0] == 0
    # And no RECIPIENT's cursor moved — not even the successes. That is the
    # fix: the push going out is not the agent having seen it.
    #
    # The sender is excluded deliberately, not to make this pass: a sender is
    # bumped past their own broadcast by a separate, older rule, and that one
    # is sound for the obvious reason — they wrote it.
    assert all(cursor == 0 for name, (_, cursor) in rows.items()
               if name != "sender"), rows
