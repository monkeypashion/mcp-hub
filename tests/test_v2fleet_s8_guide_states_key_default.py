"""v2-fleet step 8, F68 / T83: the guide states the key setting's real default.

On the base CLAUDE.md says "MCP_HUB_AGENT_KEYS=off|observe|enforce (default
observe ...)", while the code defaults to off when the variable is unset and
only the live hub is configured to observe. A lane reading the guide plans
around a protection a fresh deploy does not have.

D1 (red on the base by assertion): the line naming
MCP_HUB_AGENT_KEYS=off|observe|enforce says the code default is off, says the
live hub runs observe, and no longer says "default observe".
D2 (green before and after): with the variable unset, _agent_key_mode()
returns 'off'.
"""

from __future__ import annotations

from pathlib import Path

from mcp_hub import server

GUIDE = Path(__file__).resolve().parent.parent / "CLAUDE.md"


def _line() -> str:
    hits = [ln for ln in GUIDE.read_text(encoding="utf-8").splitlines()
            if "MCP_HUB_AGENT_KEYS=off|observe|enforce" in ln]
    assert len(hits) == 1, hits
    return hits[0]


def test_d1_the_guide_says_the_code_default_is_off_and_live_runs_observe():
    line = _line()
    assert "default observe" not in line, line
    assert "defaults to `off`" in line, line
    assert "live hub runs `observe`" in line, line


def test_d2_the_code_agrees(monkeypatch):
    monkeypatch.delenv("MCP_HUB_AGENT_KEYS", raising=False)
    assert server._agent_key_mode() == "off"
