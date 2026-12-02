"""Home Assistant connection settings and a small REST + WebSocket client.

Settings come from the ``ATTACH`` options first, then the environment:

==================  =====================================  ==========================
ATTACH option       Environment variable                   Meaning
==================  =====================================  ==========================
``url``             ``HA_URL`` (or ``HASS_SERVER``)        Base URL of Home Assistant
``token``           ``HA_TOKEN`` (or ``HASS_TOKEN``)       Long-lived access token
``verify_tls``      ``HA_VERIFY_TLS``                      Verify HTTPS certificates
``timeout_seconds`` ``HA_TIMEOUT_SECONDS``                 Per-request timeout
``allow_writes``    ``HA_ALLOW_WRITES``                    Enable call_service etc.
==================  =====================================  ==========================

The token is never logged, never put in an error message and never stored in
table-function state (state can travel back to DuckDB over HTTP).
"""

from __future__ import annotations

import json
import logging
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from websockets.exceptions import InvalidStatus, WebSocketException
from websockets.sync.client import ClientConnection, connect

log = logging.getLogger(__name__)

USER_AGENT = "vgi-home-assistant-worker/0.1"
DEFAULT_TIMEOUT_SECONDS = 30.0
MAX_ATTEMPTS = 4
MAX_RETRY_DELAY_SECONDS = 30.0

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


class HomeAssistantError(RuntimeError):
    """Home Assistant returned an error, or could not be reached."""


class ConfigurationError(HomeAssistantError):
    """The worker is missing the URL or token it needs."""


class WritesDisabledError(HomeAssistantError):
    """A function that changes Home Assistant was called without writes enabled."""


def _as_bool(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise ConfigurationError(f"{name} must be true or false, got {value!r}")


def _first(options: Mapping[str, Any], option: str, *env_vars: str) -> Any:
    """Return the ATTACH option if given, else the first environment variable set."""
    value = options.get(option)
    if value is not None and value != "":
        return value
    for var in env_vars:
        env = os.environ.get(var)
        if env:
            return env
    return None


@dataclass(frozen=True, slots=True)
class Connection:
    """Resolved settings for one Home Assistant instance."""

    url: str
    token: str
    verify_tls: bool = True
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    allow_writes: bool = False

    def __repr__(self) -> str:
        """Never show the token."""
        return f"Connection(url={self.url!r}, verify_tls={self.verify_tls}, allow_writes={self.allow_writes})"

    @classmethod
    def resolve(cls, options: Mapping[str, Any] | None) -> Connection:
        """Build settings from ATTACH options, falling back to the environment.

        Args:
            options: The ATTACH options (lower-cased names), or None.

        Returns:
            The resolved connection settings.

        Raises:
            ConfigurationError: If the URL or token is missing or malformed.

        """
        opts = options or {}
        url = _first(opts, "url", "HA_URL", "HASS_SERVER")
        token = _first(opts, "token", "HA_TOKEN", "HASS_TOKEN")
        if not url:
            raise ConfigurationError(
                "Missing Home Assistant credentials: no URL. Pass url and token at ATTACH "
                "(url 'http://homeassistant.local:8123', token getenv('HA_TOKEN')) or set HA_URL and "
                "HA_TOKEN in the worker's environment."
            )
        url = str(url).strip().rstrip("/")
        if url.endswith("/api"):
            url = url[: -len("/api")]
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ConfigurationError(f"Home Assistant URL must start with http:// or https://, got {url!r}")
        if not token:
            raise ConfigurationError(
                "Missing Home Assistant credentials: no access token. Pass it at ATTACH (token "
                "getenv('HA_TOKEN')) or set HA_TOKEN in the worker's environment. Create one under your user "
                "profile > Security > Long-lived access tokens."
            )
        verify = _first(opts, "verify_tls", "HA_VERIFY_TLS")
        timeout = _first(opts, "timeout_seconds", "HA_TIMEOUT_SECONDS")
        writes = _first(opts, "allow_writes", "HA_ALLOW_WRITES")
        try:
            timeout_value = float(timeout) if timeout is not None else DEFAULT_TIMEOUT_SECONDS
        except ValueError as err:
            raise ConfigurationError(f"timeout_seconds must be a number, got {timeout!r}") from err
        if not 0 < timeout_value <= 600:
            raise ConfigurationError("timeout_seconds must be between 0 and 600")
        return cls(
            url=url,
            token=str(token).strip(),
            verify_tls=_as_bool(verify, "verify_tls") if verify is not None else True,
            timeout_seconds=timeout_value,
            allow_writes=_as_bool(writes, "allow_writes") if writes is not None else False,
        )

    def require_writes(self, function: str) -> None:
        """Raise unless writes are enabled for this connection.

        Args:
            function: SQL name of the calling function, for the error message.

        Raises:
            WritesDisabledError: If writes are not enabled.

        """
        if not self.allow_writes:
            raise WritesDisabledError(
                f"{function} changes your Home Assistant instance, so it is disabled by default. Enable it by "
                "attaching with allow_writes true, or by setting HA_ALLOW_WRITES=1 in the worker's environment."
            )

    @property
    def websocket_url(self) -> str:
        """The ``/api/websocket`` URL for this instance."""
        parsed = urllib.parse.urlparse(self.url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        return urllib.parse.urlunparse((scheme, parsed.netloc, parsed.path + "/api/websocket", "", "", ""))

    def ssl_context(self) -> ssl.SSLContext | None:
        """Build an SSL context honouring ``verify_tls``, or None for plain HTTP."""
        if not self.url.startswith("https"):
            return None
        context = ssl.create_default_context()
        if not self.verify_tls:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        return context


def _error_detail(body: bytes) -> str:
    """Pull Home Assistant's ``message`` out of an error body, or return the raw text."""
    text = body.decode(errors="replace").strip()
    try:
        parsed = json.loads(text)
    except ValueError:
        return text[:500]
    if isinstance(parsed, dict) and "message" in parsed:
        return str(parsed["message"])[:500]
    return text[:500]


def _retry_delay(attempt: int, retry_after: str | None) -> float:
    if retry_after:
        try:
            return min(float(retry_after), MAX_RETRY_DELAY_SECONDS)
        except ValueError:
            pass
    return min(0.25 * 2.0**attempt, MAX_RETRY_DELAY_SECONDS)


class RestClient:
    """Blocking client for the Home Assistant REST API (``/api/...``)."""

    def __init__(self, conn: Connection) -> None:
        """Bind to one Home Assistant instance."""
        self.conn = conn
        self._ssl = conn.ssl_context()

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str | None] | None = None,
        body: Any = None,
        idempotent: bool = True,
    ) -> tuple[bytes, str]:
        """Send one request with retries and return ``(body, content_type)``.

        GETs are retried on 429, 5xx and connection failures. Requests that change
        state (``idempotent=False``) are retried only on 429, which Home Assistant
        sends before acting.
        """
        url = f"{self.conn.url}{path}"
        if query:
            parts = [
                urllib.parse.quote(k, safe="") if v is None else f"{urllib.parse.quote(k)}={urllib.parse.quote(v)}"
                for k, v in query.items()
            ]
            url = f"{url}?{'&'.join(parts)}"
        headers = {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "Authorization": f"Bearer {self.conn.token}",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            request = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(request, timeout=self.conn.timeout_seconds, context=self._ssl) as resp:
                    return resp.read(), resp.headers.get("Content-Type", "")
            except urllib.error.HTTPError as err:
                retryable = err.code == 429 or (idempotent and err.code >= 500)
                if retryable and attempt < MAX_ATTEMPTS:
                    delay = _retry_delay(attempt, err.headers.get("Retry-After"))
                    log.info("%s %s returned HTTP %d; retrying in %.1fs", method, path, err.code, delay)
                    time.sleep(delay)
                    continue
                detail = _error_detail(err.read(2000))
                hint = ""
                if err.code == 401:
                    hint = " (the access token was rejected; check it is a valid long-lived access token)"
                elif err.code == 403:
                    hint = " (this token's user lacks permission; some endpoints need an administrator)"
                raise HomeAssistantError(
                    f"Home Assistant {method} {path} failed with HTTP {err.code}{hint}: {detail}"
                ) from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
                reason = getattr(err, "reason", err)
                if idempotent and attempt < MAX_ATTEMPTS:
                    delay = _retry_delay(attempt, None)
                    log.info("%s %s failed (%s); retrying in %.1fs", method, path, reason, delay)
                    time.sleep(delay)
                    continue
                raise HomeAssistantError(f"Could not reach Home Assistant at {self.conn.url}: {reason}") from None
        raise AssertionError("unreachable")

    def get_json(self, path: str, query: Mapping[str, str | None] | None = None) -> Any:
        """GET ``path`` and decode the JSON response."""
        raw, _ = self._request("GET", path, query=query)
        return json.loads(raw) if raw else None

    def get_text(self, path: str) -> str:
        """GET ``path`` and return the body as text."""
        raw, _ = self._request("GET", path)
        return raw.decode(errors="replace")

    def post(
        self,
        path: str,
        body: Any,
        *,
        query: Mapping[str, str | None] | None = None,
        idempotent: bool = False,
    ) -> Any:
        """POST JSON to ``path``; decode a JSON response, or return text."""
        raw, content_type = self._request("POST", path, query=query, body=body, idempotent=idempotent)
        if "json" in content_type:
            return json.loads(raw) if raw else None
        return raw.decode(errors="replace")


class WebSocketClient:
    """Blocking client for the Home Assistant WebSocket API (``/api/websocket``)."""

    def __init__(self, ws: ClientConnection, timeout: float) -> None:
        """Wrap an authenticated connection."""
        self._ws = ws
        self._timeout = timeout
        self._next_id = 1

    def send(self, msg_type: str, **fields: Any) -> int:
        """Send a command and return its message id."""
        msg_id = self._next_id
        self._next_id += 1
        self._ws.send(json.dumps({"id": msg_id, "type": msg_type, **fields}))
        return msg_id

    def receive(self, timeout: float | None = None) -> dict[str, Any] | None:
        """Return the next message, or None if ``timeout`` passes first."""
        try:
            raw = self._ws.recv(timeout=self._timeout if timeout is None else timeout)
        except TimeoutError:
            return None
        msg = json.loads(raw)
        if not isinstance(msg, dict):
            raise HomeAssistantError(f"Unexpected WebSocket message from Home Assistant: {raw!r:.200}")
        return msg

    def command(self, msg_type: str, **fields: Any) -> Any:
        """Send a command and wait for its result.

        Args:
            msg_type: The command, e.g. ``config/entity_registry/list``.
            **fields: Extra command fields.

        Returns:
            The command's ``result``.

        Raises:
            HomeAssistantError: If Home Assistant reports failure or does not answer.

        """
        msg_id = self.send(msg_type, **fields)
        deadline = time.monotonic() + self._timeout
        while True:
            remaining = deadline - time.monotonic()
            msg = self.receive(timeout=max(remaining, 0.01)) if remaining > 0 else None
            if msg is None:
                raise HomeAssistantError(f"Home Assistant did not answer {msg_type} within {self._timeout:g}s")
            if msg.get("id") != msg_id or msg.get("type") != "result":
                continue
            if not msg.get("success"):
                error = msg.get("error") or {}
                raise HomeAssistantError(
                    f"Home Assistant {msg_type} failed: {error.get('message') or error.get('code') or 'unknown error'}"
                )
            return msg.get("result")


@contextmanager
def websocket(conn: Connection) -> Iterator[WebSocketClient]:
    """Open and authenticate a WebSocket connection to Home Assistant.

    Args:
        conn: The instance to connect to.

    Yields:
        An authenticated client; the connection closes on exit.

    Raises:
        HomeAssistantError: If the connection or authentication fails.

    """
    try:
        ws = connect(
            conn.websocket_url,
            ssl=conn.ssl_context(),
            open_timeout=conn.timeout_seconds,
            close_timeout=5,
            max_size=64 * 1024 * 1024,
            user_agent_header=USER_AGENT,
        )
    except InvalidStatus as err:
        raise HomeAssistantError(
            f"Home Assistant WebSocket at {conn.websocket_url} refused the connection with HTTP "
            f"{err.response.status_code}"
        ) from None
    except (OSError, TimeoutError, WebSocketException) as err:
        raise HomeAssistantError(f"Could not reach Home Assistant at {conn.url}: {err}") from None
    with ws:
        client = WebSocketClient(ws, conn.timeout_seconds)
        hello = client.receive()
        if hello is None or hello.get("type") != "auth_required":
            raise HomeAssistantError("Home Assistant did not start the WebSocket handshake (is this the right URL?)")
        ws.send(json.dumps({"type": "auth", "access_token": conn.token}))
        reply = client.receive()
        if reply is None or reply.get("type") != "auth_ok":
            message = (reply or {}).get("message", "no reply")
            raise HomeAssistantError(f"Home Assistant rejected the access token over WebSocket: {message}")
        yield client


def ws_command(conn: Connection, msg_type: str, **fields: Any) -> Any:
    """Open a WebSocket, run one command and return its result."""
    with websocket(conn) as client:
        return client.command(msg_type, **fields)
