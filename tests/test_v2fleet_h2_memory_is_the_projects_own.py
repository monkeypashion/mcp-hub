"""A project's staged memory is read and written only by its own lanes.

On the base memory_put, memory_list and memory_get ask for nothing: any
session on the network reads a project's memory files, or replaces one, and
the next import carries the replacement into a lane's own memory.

Now, once a project has a KEYED lane, all three calls need a proven keyed lane
of that project (its bound session or its key) or the verified operator. A
project with no keyed lane works as before, and a call with no network request
is local trust, as everywhere else.

FALSIFIERS (red on the base by behaviour): a caller with no key, a lane of
another project, an unkeyed lane of the same project; import and verify carry
the lane's key and do not take a refusal for a listing.
GUARDS: the project's lane by key and by bound session; the operator; keys
off; a project with no keyed lane; no request; an older client cannot mistake
the refusal for a file to write.
"""

from __future__ import annotations

import argparse
import asyncio

import pytest

from mcp_hub import cli
from mcp_hub.server import create_server
from tests.g1_real_hub import KEY_HEADER, Sess, call, install, rows, text

OP_HEADER = "x-mcp-hub-operator-token"
TOKEN = "h2-operator-token-for-tests"
PROJECT = "acme/widgets"
TOOLS = {
    "memory_put": {"project": PROJECT, "filename": "topic.md", "content": "planted"},
    "memory_list": {"project": PROJECT},
    "memory_get": {"project": PROJECT, "filename": "topic.md"},
}
EACH = pytest.mark.parametrize("tool", sorted(TOOLS))


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("MCP_HUB_AGENT_KEYS", "observe")
    monkeypatch.setenv("MCP_HUB_OPERATOR_TOKEN", TOKEN)


@pytest.fixture
def db(tmp_path):
    return tmp_path / "hub.db"


@pytest.fixture
def server(db):
    """One staged file. lane-a is keyed; lane-u, of the same project, is not;
    lane-z is keyed, of another project."""
    server = create_server(db_path=db)
    server.keys = {}
    for name, project in (("lane-a", PROJECT), ("lane-u", PROJECT), ("lane-z", "acme/other")):
        do(server, "register", {"name": name, "project": project})
        if name != "lane-u":
            said = do(server, "claim_agent_key", {"name": name})
            server.keys[name] = {KEY_HEADER: said.split("AGENT-KEY: ")[1].split()[0]}
    local(server, "memory_put", {**TOOLS["memory_put"], "content": "the plan"})
    return server


def do(server, tool, args, **kw) -> str:
    return asyncio.run(call(server, tool, args, **kw))


def local(server, tool, args) -> str:
    return text(asyncio.run(server._tool_manager.call_tool(tool, args, context=None)))


def staged(db) -> str:
    return rows(db, "SELECT content FROM memory_files")[0][0]


def refused(db, said) -> bool:
    return said.startswith("REFUSED") and "the plan" not in said and staged(db) == "the plan"


@EACH
def test_a_caller_with_no_key_is_refused(server, db, tool):
    assert refused(db, do(server, tool, TOOLS[tool]))


@EACH
def test_a_lane_of_another_project_is_refused(server, db, tool):
    assert refused(db, do(server, tool, TOOLS[tool], headers=server.keys["lane-z"]))


@EACH
def test_an_unkeyed_lane_of_the_same_project_is_refused(server, db, tool):
    """Its name proves nothing: anyone may register an unkeyed name."""
    sess = Sess("claude-code")
    do(server, "register", {"name": "lane-u", "project": PROJECT}, session=sess)
    assert refused(db, do(server, tool, TOOLS[tool], session=sess))


@EACH
def test_a_refusal_is_counted_and_names_the_way_in(server, db, tool):
    said = do(server, tool, TOOLS[tool])
    assert "agent-key ensure" in said
    assert rows(db, "SELECT SUM(count) FROM agent_key_events WHERE verdict = 'refused'"
                " AND action = 'memory'") == [(1,)]


@EACH
def test_the_projects_lane_gets_through_by_key_and_by_session(server, tool):
    sess = Sess("claude-code")
    do(server, "register", {"name": "lane-a", "project": PROJECT},
       headers=server.keys["lane-a"], session=sess)
    for how in ({"headers": server.keys["lane-a"]}, {"session": sess},
                {"headers": {OP_HEADER: TOKEN}}):
        said = do(server, tool, TOOLS[tool], **how)
        assert said and not said.startswith("REFUSED"), said


@EACH
def test_with_keys_off_nothing_is_asked(server, monkeypatch, tool):
    monkeypatch.setenv("MCP_HUB_AGENT_KEYS", "off")
    assert not do(server, tool, TOOLS[tool]).startswith("REFUSED")


@EACH
def test_a_project_with_no_keyed_lane_works_as_before(server, tool):
    args = {**TOOLS[tool], "project": "acme/new"}
    assert not do(server, tool, args).startswith("REFUSED")


@EACH
def test_a_call_with_no_network_request_is_local_trust(server, tool):
    assert not local(server, tool, TOOLS[tool]).startswith("REFUSED")


def test_an_older_import_does_not_write_the_refusal_as_a_file(server):
    """It splits each line of the listing on tabs and takes the first field
    for a file name; a name with a slash is one it skips."""
    said = do(server, "memory_list", {"project": PROJECT})
    assert all("/" in line.split("\t")[0] for line in said.splitlines())


# ---- the client -------------------------------------------------------------


@pytest.fixture
def lane(server, monkeypatch, tmp_path):
    """lane-a's folder on this machine, with its key saved."""
    mem = tmp_path / "mem"
    mem.mkdir()
    monkeypatch.setattr(cli, "_claude_memory_dir", lambda _cwd: mem)
    monkeypatch.setattr(cli, "_derive_agent_identity", lambda _cwd: ("lane-a", PROJECT))
    key_file = cli._agent_key_file("lane-a")
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_text(server.keys["lane-a"][KEY_HEADER])
    key_file.chmod(0o600)
    install(monkeypatch, server)
    return mem, key_file


def args(**more):
    return argparse.Namespace(path=None, hub_url="http://hub.invalid/mcp", force=False,
                              dry_run=False, replace_index=False, **more)


def test_import_and_verify_carry_the_lanes_key(lane, capsys):
    mem, _ = lane
    assert cli.memory_import_command(args()) == 0
    assert (mem / "topic.md").read_text() == "the plan"
    assert cli.memory_verify_command(args()) == 0
    assert "identical: 1/1" in capsys.readouterr().out


def test_a_refused_import_or_verify_fails_and_writes_nothing(lane, capsys):
    mem, key_file = lane
    key_file.unlink()
    for command in (cli.memory_import_command, cli.memory_verify_command):
        assert command(args()) == 1
        assert "REFUSED" in capsys.readouterr().err
    assert list(mem.iterdir()) == []


def test_a_file_refused_halfway_is_not_written_as_its_content(lane, monkeypatch, capsys):
    mem, key_file = lane
    install_before(monkeypatch, lane, "memory_get", key_file)
    assert cli.memory_import_command(args()) == 1
    assert "REFUSED" in capsys.readouterr().err
    assert list(mem.iterdir()) == []


def install_before(monkeypatch, lane, tool, _key_file):
    """The listing is answered; then the lane's key stops being accepted."""
    import mcp

    real = mcp.ClientSession.call_tool

    async def revoked(self, name, args):
        if name == tool:
            self.headers = {}
        return await real(self, name, args)

    monkeypatch.setattr(mcp.ClientSession, "call_tool", revoked)
