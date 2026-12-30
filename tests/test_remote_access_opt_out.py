"""A lane the operator keeps off remote access stays off it.

The launcher adds --remote-control to every lane outside a container, except
the lanes named under `remote_exclude` in ~/.mcp-hub/config.json. A settings
file it could not read counted as "nobody is named", without a word: one stray
comma, and the next restart opened a lane that should have stayed closed.

Every case runs the real script's own launch function in a throwaway home,
with the keyboard stubbed, so no session is started or typed into.
"""

from __future__ import annotations

import json
import pathlib
import subprocess

import pytest

SQUAD = pathlib.Path(__file__).resolve().parents[1] / "squad" / "squad"
LANE = "lane-a"
FLAG = "--remote-control"

# What `restart` passes: nothing, or its own arguments in place of the roster's.
STARTS = pytest.mark.parametrize(
    "override", [None, "--model opus"], ids=["start", "restart with its own arguments"])

SCRIPT = """
source "$1" help >/dev/null 2>&1
type_line()    { printf 'TYPED %s\\n' "$2"; }
hub_optedin()  { return 1; }
container_of() { return 1; }
tm()           { echo "a test reached tmux" >&2; exit 97; }
shift
launch_agent_cmd "$@"
"""


def _launch(tmp_path, config, override=None, args="--verbose",
            stderr_only=False):
    """Launch LANE once. `config` is the settings file's text, None for no
    file, or a path for a link to it. Returns (the line typed to start it,
    its roster line, all output, or only the error output)."""
    home = tmp_path / "home"
    (home / ".mcp-hub").mkdir(parents=True, exist_ok=True)
    settings = home / ".mcp-hub" / "config.json"
    if isinstance(config, pathlib.Path):
        settings.symlink_to(config)
    elif config is not None:
        settings.write_bytes(
            config if isinstance(config, bytes) else config.encode())
    roster = tmp_path / "squad.conf"
    roster.write_text(f"{LANE}|{home}||{args}|\n", encoding="utf-8")
    res = subprocess.run(
        ["bash", "-c", SCRIPT, "_", str(SQUAD), LANE,
         *([] if override is None else [override])],
        env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(home),
             "SQUAD_CONF": str(roster), "SQUAD_SOCKET": "test-remote-opt-out",
             "TMPDIR": str(tmp_path)},
        capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stdout + res.stderr
    typed = [ln for ln in res.stdout.splitlines() if ln.startswith("TYPED ")]
    assert len(typed) == 1, res.stdout + res.stderr
    out = res.stderr if stderr_only else res.stdout + res.stderr
    return typed[0], roster.read_text(encoding="utf-8"), out


@STARTS
def test_a_listed_lane_is_started_without_it(tmp_path, override):
    typed, roster, out = _launch(
        tmp_path, json.dumps({"remote_exclude": ["other", LANE]}), override)
    assert FLAG not in typed
    assert FLAG not in roster
    assert "config.json" not in out, "nothing is wrong with this file"


@STARTS
@pytest.mark.parametrize("config", [
    None,
    "{}",
    '{"projects": ["org/repo"]}',
    '{"remote_exclude": []}',
    '{"remote_exclude": ["other", "lane", "lane-a-2", "LANE-A"]}',
], ids=["no file", "empty settings", "no list", "empty list", "other lanes listed"])
def test_a_lane_nobody_listed_gets_it_as_before(tmp_path, config, override):
    typed, roster, out = _launch(tmp_path, config, override)
    assert FLAG in typed
    assert FLAG in roster
    assert "config.json" not in out, "nothing is wrong with this file"


@STARTS
@pytest.mark.parametrize("config", [
    '{"remote_exclude": ["lane-a",]}',
    "",
    b'{"remote_exclude": ["\xff\xfe"]}',
    '["lane-a"]',
    '{"remote_exclude": "other, lane-b"}',
    '{"remote_exclude": {"other": true}}',
    '{"remote_exclude": null}',
    '{"remote_exclude": false}',
    '{"remote_exclude": ["other", 7]}',
], ids=["stray comma", "empty file", "not text", "not a settings object",
        "plain text", "an object", "null", "false", "not all names"])
def test_a_list_it_cannot_read_keeps_the_lane_off_and_says_so(
        tmp_path, config, override):
    typed, roster, out = _launch(tmp_path, config, override)
    assert FLAG not in typed
    assert FLAG not in roster
    said = [ln for ln in out.splitlines() if "config.json" in ln]
    assert len(said) == 1, out
    assert LANE in said[0]
    assert "remote" in said[0]


def test_a_folder_in_its_place_keeps_the_lane_off(tmp_path):
    """Something is there and it can't be read, so it isn't "no file"."""
    (tmp_path / "home" / ".mcp-hub" / "config.json").mkdir(parents=True)
    typed, roster, out = _launch(tmp_path, None)
    assert FLAG not in typed
    assert FLAG not in roster
    assert "config.json" in out


def test_the_warning_is_one_line_on_the_error_output(tmp_path):
    """Callers read the normal output; and Python's own error text beside the
    warning would bury it."""
    _, _, err = _launch(tmp_path, "{", stderr_only=True)
    assert len(err.splitlines()) == 1, err
    assert "config.json" in err


def test_a_link_to_a_file_that_is_gone_keeps_the_lane_off(tmp_path):
    """That is a file that can't be read, not the absence of one."""
    typed, roster, out = _launch(tmp_path, tmp_path / "gone.json")
    assert FLAG not in typed
    assert FLAG not in roster
    assert "config.json" in out


@STARTS
def test_a_flag_already_in_the_roster_line_stays(tmp_path, override):
    """The list stops it being ADDED. Taking it out is the operator's edit."""
    typed, roster, _ = _launch(
        tmp_path, json.dumps({"remote_exclude": [LANE]}), override,
        args=f"--verbose {FLAG}")
    assert typed.count(FLAG) == 1
    assert roster.count(FLAG) == 1
