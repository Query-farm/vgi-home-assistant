"""The mock Home Assistant as a Cloudflare Python Worker: the public, read-only demo.

Serves ``core.py`` (the same data and handlers the tests use) over HTTP and the
WebSocket API. Anything that would change the house (actions, events, statistics
imports) is refused, so every visitor sees the same data. The access token is
public: it is the ``DEMO_TOKEN`` variable in ``wrangler.toml``.

Deploy: ``make demo-deploy`` (or ``npx wrangler deploy`` in this directory).
"""

import json
from urllib.parse import parse_qsl, urlparse

import core
from js import Headers, Object, Response, WebSocketPair
from pyodide.ffi import create_proxy, to_js
from workers import WorkerEntrypoint

core.READ_ONLY = True

INDEX = """Mock Home Assistant (read-only demo) for the vgi-home-assistant DuckDB worker.

ATTACH 'home_assistant' (TYPE vgi,
  LOCATION 'uvx --from git+https://github.com/Query-farm/vgi-home-assistant vgi-home-assistant-worker',
  url 'https://{host}', token '{token}');

The data is generated, the same for everyone, and nothing can be changed.
Source: https://github.com/Query-farm/vgi-home-assistant/tree/main/test/mock_ha
"""


def _js(value):
    return to_js(value, dict_converter=Object.fromEntries)


def respond(status, body, content_type="text/plain", extra=None):
    headers = Headers.new()
    headers.set("Content-Type", content_type)
    headers.set("Access-Control-Allow-Origin", "*")
    for key, val in (extra or {}).items():
        headers.set(key, val)
    return Response.new(body if status != 204 else None, _js({"status": status, "headers": headers}))


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        url = urlparse(request.url)
        token = str(getattr(self.env, "DEMO_TOKEN", "demo"))
        if url.path == "/api/websocket":
            return self.websocket(token)
        if url.path in ("/", ""):
            return respond(200, INDEX.format(host=url.netloc, token=token))
        if request.method == "OPTIONS":
            return respond(
                204,
                None,
                extra={
                    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                    "Access-Control-Allow-Headers": "Authorization, Content-Type",
                },
            )
        if request.headers.get("Authorization") != f"Bearer {token}":
            return respond(401, "401: Unauthorized")
        body = (await request.text()).encode() if request.method == "POST" else b""
        status, content_type, text = core.handle_http(request.method, url.path, dict(parse_qsl(url.query)), body)
        return respond(status, text, content_type)

    def websocket(self, token):
        client, server = WebSocketPair.new().object_values()
        server.accept()
        state = {"authed": False}

        def send(message):
            server.send(json.dumps(message))

        def on_message(event):
            try:
                cmd = json.loads(str(event.data))
            except ValueError:
                server.close(1003, "expected JSON")
                return
            if not state["authed"]:
                if cmd.get("type") == "auth" and cmd.get("access_token") == token:
                    state["authed"] = True
                    send({"type": "auth_ok", "ha_version": core.CONFIG["version"]})
                else:
                    send({"type": "auth_invalid", "message": "Invalid access token or password"})
                    server.close(1000, "auth_invalid")
                return
            send(core.handle_ws(cmd))
            if cmd.get("type") == "subscribe_events":
                for message in core.subscription_events(cmd.get("id"), cmd.get("event_type")):
                    send(message)

        server.addEventListener("message", create_proxy(on_message))
        send({"type": "auth_required", "ha_version": core.CONFIG["version"]})
        return Response.new(None, _js({"status": 101, "webSocket": client}))
