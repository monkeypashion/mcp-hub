"""A hub error is never saved as a memory file, and a failed export says so.

`memory-import` writes what the hub answers. On the base a tool that FAILED
("Error executing tool memory_get: database is locked") answers like any other,
so its error text is written as the file: with --force over the good copy, with
--replace-index over MEMORY.md, which every session loads. `memory-export`
counts a failed file as exported, tells the other clones and exits 0, and the
edge reads that 0 as "this seat's memory is saved" before it destroys the seat.

Now a failed answer stops the import with nothing written, every fetched file
must match the hash the listing gave, and an export counts only what the hub
says it staged: anything else is exit 1 and no clone is told.

FALSIFIERS (red on the base by behaviour): the failed fetch, listing, put, twin
list and twin message; the changed or vanished file; the put the hub turned
down in plain words.
GUARDS: a clean import and export; a hub too old to give hashes; a file that
opens with a refusal's own words.
"""

from __future__ import annotations

import argparse
from types import SimpleNamespace

import mcp
import pytest

from mcp_hub import cli
from mcp_hub.server import create_server
from tests.g1_real_hub import install, rows

PROJECT = "acme/widgets"
LOCKED = "Error executing tool {}: database is locked"
NAMES = ("MEMORY.md", "plan.md", "topic.md")


@pytest.fixture
def db(tmp_path):
    return tmp_path / "hub.db"


@pytest.fixture
def hub(db, monkeypatch, tmp_path):
    """This machine's clone and the hub. `hub.answers` changes what a tool
    says: (tool, a word in its arguments or "") -> (text, failed)."""
    monkeypatch.setenv("MCP_HUB_AGENT_KEYS", "off")
    mem = tmp_path / "mem"
    mem.mkdir()
    monkeypatch.setattr(cli, "_claude_memory_dir", lambda _cwd: mem)
    monkeypatch.setattr(cli, "_derive_agent_identity", lambda _cwd: ("lane-a", PROJECT))
    hub = SimpleNamespace(mem=mem, answers={})
    hub.calls = install(monkeypatch, create_server(db_path=db))
    real = mcp.ClientSession.call_tool

    async def call_tool(self, name, args):
        for (tool, word), (said, failed) in hub.answers.items():
            if tool == name and word in str(args):
                return SimpleNamespace(
                    content=[SimpleNamespace(text=said)], isError=failed)
        return await real(self, name, args)

    monkeypatch.setattr(mcp.ClientSession, "call_tool", call_tool)
    return hub


def run(command, **more) -> int:
    return command(argparse.Namespace(**{
        "path": None, "hub_url": "http://hub.invalid/mcp", "force": False,
        "dry_run": False, "replace_index": False, **more}))


def local(hub, **files) -> dict[str, str]:
    """Write these to the lane's memory folder (`topic` is topic.md)."""
    for name, body in files.items():
        (hub.mem / f"{name}.md").write_text(body)
    return on_disk(hub)


def on_disk(hub) -> dict[str, str]:
    return {p.name: p.read_text() for p in hub.mem.iterdir()}


@pytest.fixture
def staged(hub, capsys):
    """Three files staged by this lane; its own copies have moved on since."""
    local(hub, MEMORY="- [t](topic.md)\n", plan="staged plan", topic="staged topic")
    assert run(cli.memory_export_command) == 0
    capsys.readouterr()
    return local(hub, MEMORY="my index\n", plan="my plan", topic="my topic")


# ---- import -----------------------------------------------------------------


@pytest.mark.parametrize("name", NAMES)
def test_a_failed_fetch_changes_no_file(hub, staged, capsys, name):
    hub.answers[("memory_get", name)] = (LOCKED.format("memory_get"), True)
    assert run(cli.memory_import_command, force=True, replace_index=True) == 1
    assert on_disk(hub) == staged
    said = capsys.readouterr().err
    assert name in said and "database is locked" in said


def test_a_failed_fetch_is_no_new_file_either(hub, staged):
    for path in hub.mem.iterdir():
        path.unlink()
    hub.answers[("memory_get", "topic.md")] = (LOCKED.format("memory_get"), True)
    assert run(cli.memory_import_command) == 1
    assert on_disk(hub) == {}


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("said", ["", "other text", LOCKED.format("memory_get")])
def test_a_file_that_is_not_the_one_listed_changes_nothing(hub, staged, capsys, name, said):
    """Taken off the hub or replaced since the listing, or an error that did
    not say it was one."""
    hub.answers[("memory_get", name)] = (said, False)
    assert run(cli.memory_import_command, force=True, replace_index=True) == 1
    assert on_disk(hub) == staged
    assert name in capsys.readouterr().err


def test_a_failed_answer_is_not_a_file_even_with_the_right_text(hub, staged):
    hub.answers[("memory_get", "topic.md")] = ("staged topic", True)
    assert run(cli.memory_import_command, force=True) == 1
    assert on_disk(hub) == staged


@pytest.mark.parametrize("command", [cli.memory_import_command, cli.memory_verify_command])
def test_a_failed_listing_is_not_a_list_of_files(hub, staged, capsys, command):
    hub.answers[("memory_list", "")] = (LOCKED.format("memory_list"), True)
    assert run(command) == 1
    assert on_disk(hub) == staged
    assert "database is locked" in capsys.readouterr().err


def test_a_clean_import_writes_what_was_staged(hub, staged):
    assert run(cli.memory_import_command, force=True, replace_index=True) == 0
    assert on_disk(hub) == {"MEMORY.md": "- [t](topic.md)\n",
                            "plan.md": "staged plan", "topic.md": "staged topic"}


def test_a_hub_too_old_to_give_hashes_still_serves_an_import(hub, staged):
    hub.answers[("memory_list", "")] = ("topic.md\t12\tlane-a\t2026-01-01T00:00:00", False)
    assert run(cli.memory_import_command, force=True) == 0
    assert on_disk(hub) == {**staged, "topic.md": "staged topic"}


def test_a_file_that_opens_like_a_refusal_is_still_a_file(hub):
    body = "REFUSED: what the hub says when a name has a key\n"
    local(hub, topic=body)
    assert run(cli.memory_export_command) == 0
    (hub.mem / "topic.md").unlink()
    assert run(cli.memory_import_command) == 0
    assert on_disk(hub) == {"topic.md": body}


# ---- export -----------------------------------------------------------------


def told(db) -> list[str]:
    return [r[0] for r in rows(db, "SELECT to_agent FROM messages")]


@pytest.fixture
def twin(db):
    """Another clone of the project, online."""
    import sqlite3

    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO agents (name, project, registered, last_seen) "
                 "VALUES ('lane-b', ?, 1, 1)", (PROJECT,))
    conn.commit()
    conn.close()


@pytest.mark.parametrize("said, failed", [
    (LOCKED.format("memory_put"), True),
    ("invalid filename 'plan.md' — bare names only", False),
    ("", False),
])
def test_an_export_that_lost_a_file_fails(hub, twin, db, capsys, said, failed):
    local(hub, MEMORY="i", plan="p", topic="t")
    hub.answers[("memory_put", "plan.md")] = (said, failed)
    assert run(cli.memory_export_command) == 1
    out = capsys.readouterr()
    assert "plan.md" in out.err and said in out.err
    assert "exported 3" not in out.out
    assert told(db) == [], "no clone is told of a snapshot that is not whole"
    assert rows(db, "SELECT filename FROM memory_files ORDER BY 1") == [
        ("MEMORY.md",), ("topic.md",)], "the files that can be saved are"


def test_a_clean_export_tells_the_other_clone(hub, twin, db, capsys):
    local(hub, topic="t")
    assert run(cli.memory_export_command) == 0
    out = capsys.readouterr().out
    assert "exported 1 file(s)" in out and "notified 1 twin(s): lane-b" in out
    assert told(db) == ["lane-b"]


@pytest.mark.parametrize("tool", ["list_twins", "send"])
def test_a_clone_that_was_not_told_is_not_counted(hub, twin, db, capsys, tool):
    """The files are staged, so the export itself succeeded."""
    local(hub, topic="t")
    hub.answers[(tool, "")] = (LOCKED.format(tool), True)
    assert run(cli.memory_export_command) == 0
    out = capsys.readouterr()
    assert "notified 0 twin(s)" in out.out
    assert "database is locked" in out.err
    assert told(db) == []
