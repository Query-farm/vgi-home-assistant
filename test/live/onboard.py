"""Onboard a fresh Home Assistant dev instance and print a long-lived access token.

Usage: python test/live/onboard.py http://127.0.0.1:18123

Creates the owner user (username 'vgi', a throwaway password) on an instance that
has not been onboarded yet, then mints a long-lived token. For local test
instances only; never point it at a real installation.
"""

from __future__ import annotations

import json
import sys
import urllib.parse
import urllib.request

from websockets.sync.client import connect


def _post(url: str, body: bytes, content_type: str) -> dict[str, object]:
    req = urllib.request.Request(url, data=body, headers={"Content-Type": content_type}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)  # type: ignore[no-any-return]


def main() -> None:
    base = sys.argv[1].rstrip("/")
    client_id = f"{base}/"
    user = {
        "client_id": client_id,
        "name": "VGI Test",
        "username": "vgi",
        "password": "vgi-test-password",
        "language": "en",
    }
    code = _post(f"{base}/api/onboarding/users", json.dumps(user).encode(), "application/json")["auth_code"]
    form = urllib.parse.urlencode({"grant_type": "authorization_code", "code": code, "client_id": client_id})
    access = _post(f"{base}/auth/token", form.encode(), "application/x-www-form-urlencoded")["access_token"]
    ws_url = base.replace("http", "ws", 1) + "/api/websocket"
    with connect(ws_url) as ws:
        ws.recv()
        ws.send(json.dumps({"type": "auth", "access_token": access}))
        assert json.loads(ws.recv())["type"] == "auth_ok"
        ws.send(
            json.dumps(
                {"id": 1, "type": "auth/long_lived_access_token", "client_name": "vgi-live-tests", "lifespan": 3650}
            )
        )
        print(json.loads(ws.recv())["result"])


if __name__ == "__main__":
    main()
