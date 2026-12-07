"""A reconnecting GET /mcp listener REPLACES a stale one instead of a 409.

2026-12-07 05:01:19Z: a network blip dropped every lane's listener at once.
Each client retried while the hub still held the dead listener, got 409
"Only one SSE stream is allowed per session" twice, and gave up for good.
Wakes stayed dead fleet-wide until the operator ran /mcp reconnect by hand.

Drives the real SDK transport over ASGI with the hub's patch installed
(importing mcp_hub.server installs it).
"""

from __future__ import annotations

import anyio
from mcp.server.streamable_http import GET_STREAM_KEY, StreamableHTTPServerTransport
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCMessage, JSONRPCNotification

import mcp_hub.server  # noqa: F401 — installs the takeover patch

SID = "sid-takeover"


class FakeClient:
    """One ASGI GET: records what the server sends, disconnects on demand."""

    def __init__(self) -> None:
        self.messages: list[dict] = []
        self.started = anyio.Event()
        self.finished = anyio.Event()
        self._disconnect = anyio.Event()

    @property
    def status(self) -> int | None:
        for m in self.messages:
            if m["type"] == "http.response.start":
                return m["status"]
        return None

    @property
    def body(self) -> bytes:
        return b"".join(
            m.get("body", b"") for m in self.messages if m["type"] == "http.response.body"
        )

    def disconnect(self) -> None:
        self._disconnect.set()

    async def receive(self) -> dict:
        await self._disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(self, message: dict) -> None:
        self.messages.append(message)
        if message["type"] == "http.response.start":
            self.started.set()

    async def run(self, transport: StreamableHTTPServerTransport) -> None:
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/mcp",
            "raw_path": b"/mcp",
            "root_path": "",
            "query_string": b"",
            "headers": [
                (b"accept", b"text/event-stream"),
                (b"mcp-session-id", SID.encode()),
            ],
            "client": ("127.0.0.1", 50000),
            "server": ("127.0.0.1", 8090),
        }
        try:
            await transport.handle_request(scope, self.receive, self.send)
        finally:
            self.finished.set()


async def _notify(write_stream, text: str) -> None:
    note = JSONRPCNotification(
        jsonrpc="2.0", method="claude/channel", params={"content": text, "meta": {}}
    )
    await write_stream.send(SessionMessage(message=JSONRPCMessage(note)))


async def test_second_get_supersedes_a_stale_listener_instead_of_409() -> None:
    transport = StreamableHTTPServerTransport(
        mcp_session_id=SID, is_json_response_enabled=False, event_store=None
    )
    stale, fresh = FakeClient(), FakeClient()

    with anyio.fail_after(10):
        async with transport.connect() as (_read, write), anyio.create_task_group() as tg:
            # The listener whose socket died: the hub still holds its slot.
            tg.start_soon(stale.run, transport)
            await stale.started.wait()
            assert stale.status == 200
            while GET_STREAM_KEY not in transport._request_streams:
                await anyio.sleep(0.01)
            stale_pair = transport._request_streams[GET_STREAM_KEY]

            # The client's reconnect, before the hub noticed the death.
            tg.start_soon(fresh.run, transport)
            await fresh.started.wait()
            assert fresh.status == 200, f"reconnect refused: {fresh.status} {fresh.body!r}"

            # The stale listener is wound up...
            await stale.finished.wait()
            # ...and its exit did NOT tear down its successor's slot.
            while transport._request_streams.get(GET_STREAM_KEY) in (None, stale_pair):
                await anyio.sleep(0.01)
            await anyio.sleep(0.05)  # let any late cleanup run
            assert GET_STREAM_KEY in transport._request_streams
            assert transport._request_streams[GET_STREAM_KEY] is not stale_pair

            # A wake now reaches the fresh listener, and only it.
            await _notify(write, "wake-after-takeover")
            while b"wake-after-takeover" not in fresh.body:
                await anyio.sleep(0.01)
            assert b"wake-after-takeover" not in stale.body

            fresh.disconnect()
            tg.cancel_scope.cancel()


async def test_first_listener_is_unchanged() -> None:
    """No stale listener: the ordinary path, and its exit frees the slot."""
    transport = StreamableHTTPServerTransport(
        mcp_session_id=SID, is_json_response_enabled=False, event_store=None
    )
    client = FakeClient()

    with anyio.fail_after(10):
        async with transport.connect() as (_read, write), anyio.create_task_group() as tg:
            tg.start_soon(client.run, transport)
            await client.started.wait()
            assert client.status == 200
            while GET_STREAM_KEY not in transport._request_streams:
                await anyio.sleep(0.01)
            await _notify(write, "plain-wake")
            while b"plain-wake" not in client.body:
                await anyio.sleep(0.01)

            client.disconnect()
            await client.finished.wait()
            while GET_STREAM_KEY in transport._request_streams:
                await anyio.sleep(0.01)
            tg.cancel_scope.cancel()
