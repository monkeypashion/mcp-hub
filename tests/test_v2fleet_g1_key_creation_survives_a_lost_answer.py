"""v2-fleet g1 (mcp-hub review 2026-12-22, finding 3): creating a lane's key
survives a lost answer.

The hub minted the key, saved its hash, and returned the key once. If that one
answer was lost, the hub held a key no file held: every later `ensure` was
refused, and under THE RULE the lane could not read its own inbox until an
operator reset.

Now the machine makes the key, saves it (0600) as `<name>.pending`, and sends
it in the header the hub already reads. The hub stores its hash; the same key
again is a success that changes nothing. Only then does it become
`<name>.key`. A client that sends no key, and a hub that ignores one, both
work as before.

The real client runs against the real hub over the HTTP context; only the
network is replaced (g1_real_hub).

FALSIFIERS (red on the base by behaviour): k1, k2, k3, k4, k5, k6.
GUARDS (green before and after): an old client is minted for, an old hub's
key is the one held, a conflict writes no key, keys off is silent.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import re
import stat
from pathlib import Path

import pytest

from mcp_hub import cli
from mcp_hub.server import create_server
from tests.g1_real_hub import KEY_HEADER, call, install, rows

LANE = "lane-a"
KEY_RE = re.compile(r"AGENT-KEY: ([0-9a-f]{64})")
K1, K2 = "ab" * 32, "cd" * 32


@pytest.fixture(autouse=True)
def _observe(monkeypatch):
    monkeypatch.setenv("MCP_HUB_AGENT_KEYS", "observe")
    monkeypatch.delenv("MCP_HUB_OPERATOR_TOKEN", raising=False)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "hub.db"


@pytest.fixture
def server(db: Path):
    return create_server(db_path=db)


def _ensure(*, force: bool = False) -> int:
    return cli.agent_key_command(argparse.Namespace(
        action="ensure", name=LANE, project=None, force=force,
        hub_url="http://hub.invalid/mcp"))


def _held() -> str:
    path = cli._agent_key_file(LANE)
    return path.read_text() if path.exists() else ""


def _files() -> list[Path]:
    d = cli._agent_key_file(LANE).parent
    return sorted(d.iterdir()) if d.is_dir() else []


def _sha(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _hub_hash(db: Path, name: str = LANE) -> list[str]:
    return [r[0] for r in rows(
        db, "SELECT key_hash FROM agent_keys WHERE name = ?", name)]


def _claim(server, name: str, key: str = "") -> str:
    return asyncio.run(call(server, "claim_agent_key", {"name": name},
                            {KEY_HEADER: key} if key else {}))


def test_k1_a_lost_answer_is_mended_by_the_next_ensure(
        server, db, monkeypatch):
    lose = {"claim_agent_key"}
    install(monkeypatch, server, lose=lose)
    assert _ensure() == 0            # a hook never blocks a lane
    assert len(_hub_hash(db)) == 1   # the hub did the work
    assert _held() == ""             # and nothing here says "held" yet
    lose.clear()
    assert _ensure() == 0
    assert _held() and [_sha(_held())] == _hub_hash(db)


def test_k2_the_key_is_on_disk_before_the_hub_is_asked(
        server, db, monkeypatch):
    seen: list[tuple[str, int]] = []

    def _before(_tool):
        seen.extend((p.read_text(), stat.S_IMODE(os.stat(p).st_mode))
                    for p in _files())

    install(monkeypatch, server, before=_before)
    assert _ensure() == 0
    assert len(seen) == 1, "no key file existed when the hub was asked"
    key, mode = seen[0]
    assert [_sha(key)] == _hub_hash(db)
    assert mode == 0o600


def test_k3_the_same_key_again_changes_nothing(server, db):
    first, second = _claim(server, LANE, K1), _claim(server, LANE, K1)
    assert "REFUSED" not in first + second, (first, second)
    assert _hub_hash(db) == [_sha(K1)]
    assert rows(db, "SELECT * FROM agent_key_events") == []


def test_k4_the_key_never_comes_back_or_travels_as_an_argument(
        server, monkeypatch, capsys):
    calls = install(monkeypatch, server)
    assert _ensure() == 0
    key = _held()
    assert re.fullmatch(r"[0-9a-f]{64}", key)
    out = capsys.readouterr()
    assert key not in out.out + out.err
    for _tool, args, _headers, answer in calls:
        assert key not in answer and key not in str(args)


def test_k5_a_malformed_key_is_refused_and_stores_nothing(server, db):
    for bad in ("AB" * 32, "ab" * 31, "ab" * 32 + "a", "zz" * 32):
        assert _claim(server, LANE, bad).startswith("REFUSED"), bad
    assert _hub_hash(db) == []


def test_k6_another_names_key_is_refused(server, db):
    assert "REFUSED" not in _claim(server, "bob", K1)
    assert _claim(server, LANE, K1).startswith("REFUSED")
    assert _hub_hash(db) == [] and _hub_hash(db, "bob") == [_sha(K1)]


def test_guard_a_different_key_never_replaces_a_held_one(server, db):
    kept = KEY_RE.search(_claim(server, LANE)).group(1)
    assert _claim(server, LANE, K2).startswith("REFUSED")
    assert _hub_hash(db) == [_sha(kept)]
    assert rows(db, "SELECT verdict FROM agent_key_events") == [
        ("claim-conflict",)]


def test_guard_a_client_that_sends_no_key_is_minted_one(server, db):
    key = KEY_RE.search(_claim(server, LANE)).group(1)
    assert _hub_hash(db) == [_sha(key)]


def test_guard_a_conflict_is_loud_and_holds_no_key(
        server, monkeypatch, capsys):
    _claim(server, LANE)
    install(monkeypatch, server)
    assert _ensure() == 1
    assert _held() == ""
    assert "already holds" in capsys.readouterr().err


def test_guard_an_older_hubs_minted_key_is_the_one_held(monkeypatch):
    """A hub that ignores the sent key mints its own and returns it. Holding
    the sent one instead would leave the lane with a key nobody knows."""
    async def _old_hub(_url, name):
        return f"AGENT-KEY: {K2}\nMinted for '{name}'."

    monkeypatch.setattr(cli, "_claim_agent_key", _old_hub)
    assert _ensure() == 0
    assert _held() == K2
    assert [p.name for p in _files()] == [f"{LANE}.key"]


def test_guard_one_key_file_is_left_after_a_good_ensure(
        server, monkeypatch):
    install(monkeypatch, server)
    assert _ensure() == 0
    assert [p.name for p in _files()] == [f"{LANE}.key"]
    assert stat.S_IMODE(os.stat(_files()[0]).st_mode) == 0o600


def test_guard_after_a_reset_force_takes_a_new_key(server, db, monkeypatch):
    install(monkeypatch, server)
    assert _ensure() == 0
    old = _held()
    asyncio.run(server._tool_manager.call_tool(
        "reset_agent_key", {"name": LANE}, context=None))
    assert _ensure(force=True) == 0
    assert _held() != old and [_sha(_held())] == _hub_hash(db)
