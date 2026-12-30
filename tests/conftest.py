"""Shared hermeticity guards — hoisted from file-local fixtures (Wave 1).

Both guards below existed as file-local fixtures after real incidents, which
meant every NEW test file had to remember to re-declare them — and none did.
A guard that must be copied into each file is a guard that is absent from the
next file. Hoisting is Wave 1 verification infrastructure (see
docs/verification/wave-1.md).

The originals are deliberately left in place where they carry incident
history in their docstrings (tests/test_cli.py:45, tests/test_doorbell.py:37);
double-applying either guard is harmless.
"""

import pytest


@pytest.fixture(autouse=True)
def _hermetic_state_and_daemons(tmp_path, monkeypatch):
    """No test may touch the real ~/.mcp-hub or spawn a real detached daemon.

    History: 2026-07-18, integration tests orphaned real 'alice' and
    'ghost-agent' heartbeat daemons into the developer's home dir, one
    retrying http://nowhere.invalid/mcp forever. The guard lived only in
    tests/test_cli.py; any other file driving stop_hook_command was exposed.

    Tests that exercise the spawn path call the original function via direct
    import (see test_spawn_daemon_detached_*), so the module-attribute no-op
    here does not blind them.
    """
    monkeypatch.setenv("MCP_HUB_STATE_DIR", str(tmp_path / "mcp-hub-state"))
    # The edge writes its list of held lanes on every pass, and squad starts a
    # lane that is not on it. A test that ran a pass emptied the machine's own.
    monkeypatch.setenv("MCP_HUB_HELD_FILE",
                       str(tmp_path / "mcp-hub-held" / "held-lanes.json"))
    monkeypatch.setattr(
        "mcp_hub.cli._spawn_daemon_detached", lambda *_a, **_k: None,
        raising=False,
    )


@pytest.fixture(autouse=True)
def _no_real_squad_binary(monkeypatch):
    """The edge's roster enrolment must not consult the real machine's PATH.

    `DockerExecutor._enrol_container` resolves `squad` via `_resolve_tool`,
    which finds `~/.local/bin/squad` when it exists. The runner is injected so
    nothing is ever EXECUTED — but the resolution still differs per machine,
    so a test asserting enrolment would pass on a developer box and skip on a
    bare CI runner while reporting green. That is the env-coupling class Wave
    1's first bare-runner CI surfaced 17 of.

    Default None ⇒ "this machine has no squad", the deterministic branch.
    Tests that exercise enrolment pin it to a fake path themselves.
    """
    monkeypatch.setattr("mcp_hub.edge._squad_bin", lambda: None,
                        raising=False)


@pytest.fixture(autouse=True)
def _no_watcher_leak():
    """api_v1._watchers is module-level state: never leak between tests.

    History: the doorbell suite cleared it file-locally (before AND after,
    tests/test_doorbell.py:37-44); any other file that touched the watch
    route inherited the previous test's watchers silently.
    """
    from mcp_hub import api_v1

    api_v1._watchers.clear()
    yield
    api_v1._watchers.clear()


@pytest.fixture(autouse=True)
def _close_the_databases_a_test_opened():
    """`_get_db` keeps one connection per database file for the life of its
    thread. The hub has one database; the suite has one per test, and kept
    them all open.

    History: 2026-12-22, the suite held over 1,700 open files halfway through.
    Past 1,023, `select()` refuses a file number, which broke the terminal
    reader in test_v2fleet_r5_falsifiers.py while its tests still passed.

    Only what THIS test opened: a module-wide fixture's stays open.
    """
    from mcp_hub import server

    before = set(getattr(server._local, "conns", {}))
    yield
    conns = getattr(server._local, "conns", {})
    for key in set(conns) - before:
        conns.pop(key).close()
