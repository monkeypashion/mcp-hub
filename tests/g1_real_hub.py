"""The real client code driven against a real in-process hub, over the HTTP
context (headers included). Not a test file: a bridge for the g1 tests.

`install` replaces only the network: cli's `streamablehttp_client` keeps the
headers it was given, and its `ClientSession` hands each call to the server's
own tool with a request carrying those headers. `lose` names tools whose
answer is dropped AFTER the hub has done the work, which is what a redeploy or
a dropped link does.
"""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import mcp
import mcp.client.streamable_http as streamable_http

KEY_HEADER = "x-mcp-hub-agent-key"
HOST = "100.64.0.9"


class Sess:
    _write_stream = object()

    def __init__(self, client_name: str = "") -> None:
        if client_name:
            self.client_params = SimpleNamespace(
                clientInfo=SimpleNamespace(name=client_name))

    async def send_ping(self):
        return None

    async def send_notification(self, *a, **k):
        return None


class Ctx:
    def __init__(self, headers=None, session=None, host=HOST):
        self.session = session or Sess()
        self.request_context = SimpleNamespace(request=SimpleNamespace(
            headers={k.lower(): v for k, v in (headers or {}).items()},
            client=SimpleNamespace(host=host, port=1) if host else None))


def text(result) -> str:
    if isinstance(result, str):
        return result
    for block in getattr(result, "content", None) or result:
        if hasattr(block, "text"):
            return block.text
    return str(result)


async def call(server, name, args, headers=None, session=None,
               host=HOST) -> str:
    return text(await server._tool_manager.call_tool(
        name, args, context=Ctx(headers, session, host)))


def install(monkeypatch, server, *, lose=(), before=None):
    """Route cli's hub clients to `server`. Returns the calls made, as
    (tool, args, headers, answer). `lose` is read at each call, so a test may
    pass a mutable set and mend the link later."""
    calls: list[tuple[str, dict, dict, str]] = []

    @contextlib.asynccontextmanager
    async def _client(_url, *_a, headers=None, **_k):
        yield (dict(headers or {}), None, None)

    class _Session:
        def __init__(self, read, _write, *_a, **_k):
            self.headers = read

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def initialize(self):
            return None

        async def call_tool(self, name, args):
            if before is not None:
                before(name)
            out = await call(server, name, args, self.headers)
            calls.append((name, args, self.headers, out))
            if name in lose:
                raise RuntimeError("the hub went away before its answer landed")
            return SimpleNamespace(content=[SimpleNamespace(text=out)])

    monkeypatch.setattr(mcp, "ClientSession", _Session)
    monkeypatch.setattr(streamable_http, "streamablehttp_client", _client)
    return calls


def rows(db: Path, sql: str, *args) -> list[tuple]:
    conn = sqlite3.connect(db)
    try:
        return [tuple(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()
