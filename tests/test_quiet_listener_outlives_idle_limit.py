"""The library closes a session nobody has used for a while (mcp 1.30.0,
CVE-2026-59951). A bound agent between wakes is quiet for hours, so the hub can
live with that limit only while an open listening stream counts as use.

Run over a real socket: the limit lives in the library's request handling, so a
stubbed transport would prove nothing.
"""

from __future__ import annotations

import asyncio
import math

import httpx
import uvicorn

from mcp_hub.server import create_server

IDLE = 0.5
BOTH = {"Accept": "application/json, text/event-stream"}


def test_the_hub_keeps_the_librarys_limits(tmp_path):
    hub = create_server(db_path=tmp_path / "hub.db")
    hub.streamable_http_app()
    manager = hub.session_manager
    assert manager.stateless is False
    assert manager.session_idle_timeout and math.isfinite(manager.session_idle_timeout)
    assert manager.max_sessions and math.isfinite(manager.max_sessions)


async def _open(client: httpx.AsyncClient, url: str) -> str:
    r = await client.post(url, headers=BOTH, json={
        "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "t", "version": "0"}}})
    assert r.status_code == 200
    sid = r.headers["mcp-session-id"]
    await client.post(url, headers={**BOTH, "mcp-session-id": sid}, json={
        "jsonrpc": "2.0", "method": "notifications/initialized"})
    return sid


async def _until(true, what: str) -> None:
    for _ in range(600):
        if true():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"waited 30 s for {what}")


async def _tools(client: httpx.AsyncClient, url: str, sid: str) -> httpx.Response:
    return await client.post(url, headers={**BOTH, "mcp-session-id": sid}, json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/list"})


async def _scenario(tmp_path) -> None:
    hub = create_server(db_path=tmp_path / "hub.db")
    hub.settings.session_idle_timeout = IDLE
    server = uvicorn.Server(uvicorn.Config(
        hub.streamable_http_app(), host="127.0.0.1", port=0,
        log_level="error", timeout_graceful_shutdown=1))
    serving = asyncio.create_task(server.serve())
    listener = None
    try:
        await _until(lambda: server.started, "the hub to start")
        port = server.servers[0].sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}/mcp"
        live = hub.session_manager._server_instances
        async with httpx.AsyncClient(timeout=30) as client:
            quiet = await _open(client, url)
            opened = asyncio.Event()

            async def listen() -> None:
                async with client.stream(
                        "GET", url, timeout=None,
                        headers={"Accept": "text/event-stream",
                                 "mcp-session-id": quiet}) as r:
                    assert r.status_code == 200
                    opened.set()
                    async for _ in r.aiter_lines():
                        pass

            listener = asyncio.create_task(listen())
            await asyncio.wait_for(opened.wait(), 30)

            # Opened AFTER the listener went quiet: by the time the limit has
            # closed this one, the listener has been quiet for longer.
            unheard = await _open(client, url)
            await _until(lambda: unheard not in live,
                         "the session nobody listens on to be closed")

            assert quiet in live, "a listening agent was closed for being quiet"
            assert not listener.done(), "its stream was dropped"
            assert (await _tools(client, url, unheard)).status_code == 404
            assert (await _tools(client, url, quiet)).status_code == 200

            listener.cancel()
            await _until(lambda: quiet not in live,
                         "the session to be closed once its listener has gone")
    finally:
        if listener is not None:
            listener.cancel()
        server.should_exit = True
        await asyncio.wait([serving], timeout=10)


def test_a_quiet_listener_outlives_the_idle_limit(tmp_path):
    asyncio.run(_scenario(tmp_path))
