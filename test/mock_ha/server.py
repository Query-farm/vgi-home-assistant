"""An offline mock of the Home Assistant REST and WebSocket APIs, for tests.

Run it: ``python test/mock_ha/server.py`` prints ``PORT:<n>`` once listening.

Environment:
    MOCK_HA_TOKEN      bearer token to accept (default ``test-token``)
    MOCK_HA_FLAKY      ``1`` = every GET path answers 429 + Retry-After once first
    MOCK_HA_READ_ONLY  ``1`` = refuse actions, events and statistics imports, like the public demo

The data and request handling live in ``core.py``, shared with the Cloudflare
Workers demo (``cf_worker.py``); this file only adapts them to aiohttp.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

sys.path.insert(0, str(Path(__file__).resolve().parent))
import core

TOKEN = os.environ.get("MOCK_HA_TOKEN", "test-token")
FLAKY = os.environ.get("MOCK_HA_FLAKY") == "1"
core.READ_ONLY = os.environ.get("MOCK_HA_READ_ONLY") == "1"

_seen_429: set[str] = set()


async def http(request: web.Request) -> web.StreamResponse:
    """Authenticate, optionally answer 429 once per path, then hand the request to the core."""
    if request.headers.get("Authorization") != f"Bearer {TOKEN}":
        return web.Response(status=401, text="401: Unauthorized")
    if FLAKY and request.method == "GET" and request.path_qs not in _seen_429:
        _seen_429.add(request.path_qs)
        return web.json_response({"message": "Too many requests"}, status=429, headers={"Retry-After": "0"})
    body = await request.read() if request.can_read_body else b""
    status, content_type, text = core.handle_http(request.method, request.path, dict(request.query), body)
    return web.Response(status=status, text=text, content_type=content_type)


async def websocket(request: web.Request) -> web.WebSocketResponse:
    """The WebSocket API: auth handshake, then one result per command (and events for subscriptions)."""
    ws = web.WebSocketResponse(max_msg_size=0)
    await ws.prepare(request)
    await ws.send_json({"type": "auth_required", "ha_version": core.CONFIG["version"]})
    msg = await ws.receive()
    if msg.type != WSMsgType.TEXT or json.loads(msg.data).get("access_token") != TOKEN:
        await ws.send_json({"type": "auth_invalid", "message": "Invalid access token or password"})
        await ws.close()
        return ws
    await ws.send_json({"type": "auth_ok", "ha_version": core.CONFIG["version"]})
    tasks: list[asyncio.Task[None]] = []
    async for msg in ws:
        if msg.type != WSMsgType.TEXT:
            break
        cmd = json.loads(msg.data)
        await ws.send_json(core.handle_ws(cmd))
        if cmd.get("type") == "subscribe_events":

            async def emit(events: list[dict[str, Any]]) -> None:
                for event in events:
                    await asyncio.sleep(0.02)
                    await ws.send_json(event)

            tasks.append(asyncio.create_task(emit(core.subscription_events(cmd.get("id"), cmd.get("event_type")))))
    for task in tasks:
        task.cancel()
    return ws


def make_app() -> web.Application:
    """The aiohttp application: the WebSocket route, and everything else through the core."""
    app = web.Application()
    app.router.add_get("/api/websocket", websocket)
    app.router.add_route("*", "/{tail:.*}", http)
    return app


async def main() -> None:
    """Serve on 127.0.0.1 ($PORT, or a free port) and print the port."""
    runner = web.AppRunner(make_app(), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", int(os.environ.get("PORT", "0")))
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    print(f"PORT:{port}", flush=True)
    await asyncio.Event().wait()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
