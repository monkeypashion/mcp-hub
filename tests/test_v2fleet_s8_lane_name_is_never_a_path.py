"""v2-fleet step 8, F67 / T82: a lane name is never a path.

On the base a folder's .claude/hub-agent.json can name "../../x", and that
name reaches hold.py's path builders as `<dir>/<agent>.json`: the Stop hook's
clear_boundary / clear_notice_marker then unlink a file outside ~/.mcp-hub
(~/.claude/settings.json for "../../.claude/settings"), and the stamp,
notice and deferral writers create files there.

Now a name that is not a plain lane name ([a-z0-9_][a-z0-9_-]*, anchored)
names no lane at the marker, and every hold.py path builder refuses it, so
nothing is read, written or deleted outside ~/.mcp-hub.

Off the seat, in a temporary HOME holding sentinels ~/.claude/settings.json
and ~/x.json.

FALSIFIERS (red on the base): P1 for each path-shaped or non-plain marker
name ("" too: the base returns its project with no name); P2 for the two
clears and the three writers.
GUARDS: a plain name's boundary and notice files are written and cleared as
today; a plain marker name resolves as today.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from mcp_hub import cli, hold

BAD_NAMES = ["../../x", "..", "a/b", "-x", "X", ""]
ESCAPE = "../../.claude/settings"


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    h = tmp_path / "home"
    (h / ".claude").mkdir(parents=True)
    # A machine that has ever been held has these; ".." resolves through
    # them, so without them an escape would fail for the wrong reason.
    for d in ("hold-boundary", "hold-notice", "hold-deferred"):
        (h / ".mcp-hub" / d).mkdir(parents=True)
        # A plain-start name ("a/../..") resolves through a plain folder,
        # so a check anchored only at the START is tested too (seal M24).
        (h / ".mcp-hub" / d / "a").mkdir()
    (h / ".claude" / "settings.json").write_text('{"sentinel": 1}')
    (h / "x.json").write_text('{"sentinel": 2}')
    monkeypatch.setenv("HOME", str(h))
    for var in ("MCP_HUB_STATE_DIR", "MCP_HUB_HOLD_BOUNDARY_DIR",
                "MCP_HUB_HELD_FILE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(cli, "_derive_agent_identity",
                        lambda cwd: (None, None))
    return h


def _marker(folder: Path, name) -> Path:
    (folder / ".claude").mkdir(parents=True, exist_ok=True)
    (folder / ".claude" / "hub-agent.json").write_text(
        json.dumps({"name": name, "project": "p/q"}), encoding="utf-8")
    return folder


def _resolve(folder: Path):
    args = argparse.Namespace(name=None, project=None)
    return cli._resolve_agent_identity(args, {"cwd": str(folder)})


def _sentinels_intact(home: Path) -> None:
    assert (home / ".claude" / "settings.json").read_text() == '{"sentinel": 1}'
    assert (home / "x.json").read_text() == '{"sentinel": 2}'


def _files_outside_state(home: Path) -> set[str]:
    return {
        str(p.relative_to(home)) for p in home.rglob("*")
        if p.is_file() and ".mcp-hub" not in p.relative_to(home).parts
    }


# =============================================================================
# FALSIFIERS
# =============================================================================


@pytest.mark.parametrize("bad", BAD_NAMES)
def test_p1_a_marker_naming_a_non_plain_name_names_no_lane(home, tmp_path, bad):
    folder = _marker(tmp_path / "proj", bad)
    assert cli._discover_agent_from_marker(str(folder)) == (None, None)
    assert _resolve(folder)[0] is None


@pytest.mark.parametrize("clear", ["clear_boundary", "clear_notice_marker"])
@pytest.mark.parametrize("name", [ESCAPE, "../../x"])
def test_p2_hold_clears_delete_nothing_outside(home, clear, name):
    getattr(hold, clear)(name)
    _sentinels_intact(home)


def test_p2_hold_writers_write_nothing_outside(home):
    before = _files_outside_state(home)
    entry = {"until": 9e9}
    hold.stamp_boundary("../../stamped")
    hold.mark_notice_delivered("../../noticed", entry)
    hold.record_deferral("../../deferred", until=9e9, owner="o")
    assert _files_outside_state(home) == before
    assert hold.boundary_reached_at("../../stamped") is None
    assert hold.held_entry("../../x") is None


# Plain at the start, bad after it: only a WHOLE-name check refuses these
# (a check anchored at the start alone passes them: seal M24).
MID = "a/../../.."


@pytest.mark.parametrize("clear", ["clear_boundary", "clear_notice_marker"])
@pytest.mark.parametrize("name", [MID + "/.claude/settings", MID + "/x"])
def test_p2_a_name_bad_after_a_plain_start_deletes_nothing(home, clear, name):
    getattr(hold, clear)(name)
    _sentinels_intact(home)


def test_p2_a_name_bad_after_a_plain_start_writes_nothing(home):
    before = _files_outside_state(home)
    hold.stamp_boundary(MID + "/stamped")
    hold.mark_notice_delivered(MID + "/noticed", {"until": 9e9})
    hold.record_deferral(MID + "/deferred", until=9e9, owner="o")
    assert _files_outside_state(home) == before
    assert hold.held_entry(MID + "/x") is None


# =============================================================================
# GUARDS
# =============================================================================


def test_guard_a_plain_marker_resolves_as_today(home, tmp_path):
    folder = _marker(tmp_path / "proj", "plain-lane_1")
    assert cli._discover_agent_from_marker(str(folder)) == ("plain-lane_1", "p/q")
    assert _resolve(folder) == ("plain-lane_1", "p/q")


def test_guard_a_plain_names_files_written_and_cleared(home):
    assert hold.stamp_boundary("plain-lane", now=100.0)
    assert hold.boundary_reached_at("plain-lane") == 100.0
    assert (home / ".mcp-hub" / "hold-boundary" / "plain-lane.json").exists()
    hold.clear_boundary("plain-lane")
    assert hold.boundary_reached_at("plain-lane") is None
    hold.mark_notice_delivered("plain-lane", {"until": 5.0})
    marker = home / ".mcp-hub" / "hold-notice" / "plain-lane.json"
    assert marker.exists()
    hold.clear_notice_marker("plain-lane")
    assert not marker.exists()
    _sentinels_intact(home)
