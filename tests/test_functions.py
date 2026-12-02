"""Unit tests. The SQL-level tests live in test/sql and run through DuckDB."""

from __future__ import annotations

import datetime as dt
import http.server
import threading
from collections.abc import Iterator
from typing import Any

import pyarrow as pa
import pytest
from vgi.arguments import Arguments
from vgi.client import Client

from home_assistant_worker import client as client_mod
from home_assistant_worker.actions import changed_rows, parse_data, service_payload
from home_assistant_worker.client import (
    ConfigurationError,
    Connection,
    HomeAssistantError,
    RestClient,
    WritesDisabledError,
    websocket,
)
from home_assistant_worker.convert import (
    expand_patterns,
    numeric,
    parse_date_or_time,
    parse_patterns,
    parse_time,
    zone,
)
from home_assistant_worker.history import history_rows, logbook_rows, statistics_rows
from home_assistant_worker.live import calendar_rows, event_row
from home_assistant_worker.scalars import attribute_text
from home_assistant_worker.tables import state_row
from home_assistant_worker.timerange import ChunkCursor, resolve_range

UTC = dt.UTC
SCHEMA = ["main"]


# ------------------------------------------------------------------ conversion


def test_parse_time_accepts_iso_epoch_seconds_and_millis() -> None:
    expected = dt.datetime(2026, 1, 1, tzinfo=UTC)
    assert parse_time("2026-01-01T00:00:00+00:00") == expected
    assert parse_time("2026-01-01T01:00:00+01:00") == expected
    assert parse_time("2026-01-01T00:00:00Z") == expected
    assert parse_time("2026-01-01T00:00:00") == expected  # naive = UTC
    assert parse_time(expected.timestamp()) == expected
    assert parse_time(expected.timestamp() * 1000) == expected
    assert parse_time(None) is None
    assert parse_time("") is None
    assert parse_time("not a time") is None
    assert parse_time(float("nan")) is None


def test_numeric_only_for_finite_numbers() -> None:
    assert numeric("21.5") == 21.5
    assert numeric(" 3 ") == 3.0
    assert numeric(7) == 7.0
    for value in ("on", "unknown", "unavailable", "", None, True, "nan", "inf", float("inf")):
        assert numeric(value) is None


def test_patterns_expand_globs_and_keep_literals() -> None:
    known = ["sensor.a_temperature", "sensor.b_temperature", "sensor.power", "light.kitchen"]
    assert parse_patterns(" Sensor.A , ,light.x ") == ["sensor.a", "light.x"]
    assert expand_patterns(["sensor.*_temperature"], known) == ["sensor.a_temperature", "sensor.b_temperature"]
    # A literal id is kept even if it is no longer a current entity.
    assert expand_patterns(["sensor.gone", "light.*"], known) == ["light.kitchen", "sensor.gone"]
    assert expand_patterns(["vacuum.*"], known) == []


def test_all_day_dates_use_the_given_time_zone() -> None:
    amsterdam = zone("Europe/Amsterdam")
    start, all_day = parse_date_or_time({"date": "2026-03-12"}, amsterdam)
    assert all_day and start == dt.datetime(2026, 3, 11, 23, tzinfo=UTC)
    summer, _ = parse_date_or_time({"date": "2026-07-01"}, amsterdam)
    assert summer == dt.datetime(2026, 6, 30, 22, tzinfo=UTC)
    timed, all_day = parse_date_or_time({"dateTime": "2026-03-10T09:00:00+01:00"}, amsterdam)
    assert not all_day and timed == dt.datetime(2026, 3, 10, 8, tzinfo=UTC)
    assert zone("Not/AZone") is UTC
    assert zone(None) is UTC


# ------------------------------------------------------------------ connection


def test_connection_prefers_attach_options_over_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HA_URL", "http://env:8123")
    monkeypatch.setenv("HA_TOKEN", "env-token")
    conn = Connection.resolve({"url": "https://ha.example.com/api/", "token": "opt-token", "verify_tls": False})
    assert conn.url == "https://ha.example.com"
    assert conn.token == "opt-token"
    assert conn.verify_tls is False
    assert conn.websocket_url == "wss://ha.example.com/api/websocket"
    env_conn = Connection.resolve({})
    assert (env_conn.url, env_conn.token, env_conn.allow_writes) == ("http://env:8123", "env-token", False)
    assert env_conn.websocket_url == "ws://env:8123/api/websocket"


def test_connection_falls_back_to_hass_cli_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("HA_URL", "HA_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HASS_SERVER", "http://hass:8123")
    monkeypatch.setenv("HASS_TOKEN", "hass-token")
    monkeypatch.setenv("HA_ALLOW_WRITES", "yes")
    conn = Connection.resolve(None)
    assert (conn.url, conn.token, conn.allow_writes) == ("http://hass:8123", "hass-token", True)


def test_connection_errors_are_actionable(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("HA_URL", "HA_TOKEN", "HASS_SERVER", "HASS_TOKEN", "HA_TIMEOUT_SECONDS", "HA_VERIFY_TLS"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(ConfigurationError, match="Missing Home Assistant credentials: no URL"):
        Connection.resolve({})
    with pytest.raises(ConfigurationError, match="Missing Home Assistant credentials: no access token"):
        Connection.resolve({"url": "http://ha:8123"})
    with pytest.raises(ConfigurationError, match="must start with http"):
        Connection.resolve({"url": "homeassistant.local", "token": "t"})
    with pytest.raises(ConfigurationError, match="true or false"):
        Connection.resolve({"url": "http://ha", "token": "t", "verify_tls": "maybe"})
    with pytest.raises(ConfigurationError, match="between 0 and 600"):
        Connection.resolve({"url": "http://ha", "token": "t", "timeout_seconds": 0})


def test_token_never_appears_in_repr_or_write_errors() -> None:
    conn = Connection(url="http://ha", token="super-secret")
    assert "super-secret" not in repr(conn)
    with pytest.raises(WritesDisabledError, match="allow_writes") as err:
        conn.require_writes("call_service")
    assert "super-secret" not in str(err.value)


# --------------------------------------------------------------- REST client


class _Counter(http.server.BaseHTTPRequestHandler):
    hits: dict[str, int] = {}

    def _reply(self) -> None:
        self.hits[self.command] = self.hits.get(self.command, 0) + 1
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        body = b'{"message": "boom"}'
        self.send_response(500)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _reply  # noqa: N815
    do_POST = _reply  # noqa: N815

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Stay quiet."""


@pytest.fixture
def failing_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setattr("home_assistant_worker.client.time.sleep", lambda _s: None)
    _Counter.hits = {}
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Counter)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def test_get_is_retried_but_state_changes_are_not(failing_server: str) -> None:
    rest = RestClient(Connection(url=failing_server, token="t"))
    with pytest.raises(HomeAssistantError, match=r"HTTP 500: boom"):
        rest.get_json("/api/states")
    assert _Counter.hits["GET"] == client_mod.MAX_ATTEMPTS
    with pytest.raises(HomeAssistantError, match="HTTP 500"):
        rest.post("/api/services/light/turn_on", {})
    assert _Counter.hits["POST"] == 1


def test_rest_client_retries_429_and_reports_401(mock_ha: str) -> None:
    rest = RestClient(Connection(url=mock_ha, token="test-token"))
    assert rest.get_json("/api/") == {"message": "API running."}  # first answer is a 429
    with pytest.raises(HomeAssistantError, match=r"HTTP 401.*token was rejected"):
        RestClient(Connection(url=mock_ha, token="nope")).get_json("/api/config")


def test_unreachable_instance_is_a_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("home_assistant_worker.client.time.sleep", lambda _s: None)
    conn = Connection(url="http://127.0.0.1:9", token="t", timeout_seconds=2)
    with pytest.raises(HomeAssistantError, match="Could not reach Home Assistant"):
        RestClient(conn).get_json("/api/states")
    with pytest.raises(HomeAssistantError, match="Could not reach Home Assistant"), websocket(conn):
        pass


def test_websocket_commands_and_errors(mock_ha: str) -> None:
    with websocket(Connection(url=mock_ha, token="test-token")) as ws:
        assert len(ws.command("config/floor_registry/list")) == 2
        with pytest.raises(HomeAssistantError, match="Unknown command"):
            ws.command("no/such/command")
    with (
        pytest.raises(HomeAssistantError, match="rejected the access token"),
        websocket(Connection(url=mock_ha, token="nope")),
    ):
        pass


# ---------------------------------------------------------- row conversions


def test_state_row_extracts_common_attributes() -> None:
    row = state_row(
        {
            "entity_id": "sensor.t",
            "state": "21.5",
            "attributes": {"unit_of_measurement": "°C", "friendly_name": "T", "device_class": "temperature"},
            "last_changed": "2026-01-01T00:00:00+00:00",
            "context": {"id": "c1", "user_id": None},
        }
    )
    assert row["domain"] == "sensor" and row["object_id"] == "t"
    assert row["state_numeric"] == 21.5 and row["unit_of_measurement"] == "°C"
    assert row["attributes"] == '{"device_class":"temperature","friendly_name":"T","unit_of_measurement":"°C"}'
    assert row["context_id"] == "c1" and row["context_user_id"] is None
    assert row["last_reported"] is None


def test_history_rows_use_lc_when_present() -> None:
    rows = history_rows({"light.a": [{"s": "on", "lu": 1767225600.0, "lc": 1767222000.0, "a": {"x": 1}}]}, True)
    assert rows[0]["last_changed"] == dt.datetime(2025, 12, 31, 23, tzinfo=UTC)
    assert rows[0]["last_updated"] == dt.datetime(2026, 1, 1, tzinfo=UTC)
    assert rows[0]["attributes"] == '{"x":1}'
    assert history_rows({"light.a": [{"s": "on", "lu": 1767225600.0, "a": {}}]}, False)[0]["attributes"] is None


def test_statistics_rows_read_millisecond_timestamps() -> None:
    rows = statistics_rows({"sensor.e": [{"start": 1767225600000, "end": 1767229200000, "change": 0.5, "sum": None}]})
    assert rows[0]["start"] == dt.datetime(2026, 1, 1, tzinfo=UTC)
    assert rows[0]["change"] == 0.5 and rows[0]["sum"] is None and rows[0]["mean"] is None


def test_logbook_rows_skip_entries_without_time() -> None:
    rows = logbook_rows([{"when": "2026-01-01T00:00:00+00:00", "message": "started"}, {"message": "no time"}])
    assert len(rows) == 1 and rows[0]["message"] == "started"


def test_calendar_rows_are_sorted_by_start() -> None:
    rows = calendar_rows(
        "calendar.x",
        [
            {"summary": "b", "start": {"dateTime": "2026-01-02T00:00:00+00:00"}, "end": {}},
            {"summary": "a", "start": {"date": "2026-01-01"}, "end": {"date": "2026-01-02"}},
        ],
    )
    assert [(r["summary"], r["all_day"]) for r in rows] == [("a", True), ("b", False)]


def test_event_row_extracts_state_change() -> None:
    row = event_row(
        {
            "event_type": "state_changed",
            "data": {"entity_id": "light.a", "old_state": {"state": "off"}, "new_state": {"state": "on"}},
            "time_fired": "2026-01-01T00:00:00+00:00",
            "context": {"id": "c"},
        }
    )
    assert (row["entity_id"], row["old_state"], row["new_state"]) == ("light.a", "off", "on")
    removed = event_row({"event_type": "state_changed", "data": {"entity_id": "light.a", "new_state": None}})
    assert removed["new_state"] is None


def test_attribute_text_renders_non_strings_as_json() -> None:
    assert attribute_text("heat") == "heat"
    assert attribute_text(["off", "heat"]) == '["off","heat"]'
    assert attribute_text(23.4) == "23.4"
    assert attribute_text(None) is None


# --------------------------------------------------------------------- actions


def test_service_payload_and_data_validation() -> None:
    assert service_payload("light.a", '{"brightness_pct": 5}') == {"brightness_pct": 5, "entity_id": "light.a"}
    assert service_payload("light.a, light.b", None) == {"entity_id": ["light.a", "light.b"]}
    assert service_payload(None, " ") == {}
    with pytest.raises(ValueError, match="JSON object"):
        parse_data("[1]", "data")
    with pytest.raises(ValueError, match="JSON object"):
        parse_data("{oops", "data")


def test_changed_rows_carry_response_even_without_changes() -> None:
    assert changed_rows([], None) == []
    only = changed_rows([], {"weather.home": {}})
    assert only == [{"service_response": '{"weather.home":{}}'}]


# ------------------------------------------------------------------ time range


def test_resolve_range_defaults_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = dt.datetime(2026, 6, 1, 12, tzinfo=UTC)
    monkeypatch.setattr("home_assistant_worker.timerange.now", lambda: fixed)
    assert resolve_range(None, None, default_back=dt.timedelta(days=1)) == (fixed - dt.timedelta(days=1), fixed)
    assert resolve_range(None, None, default_forward=dt.timedelta(days=7)) == (fixed, fixed + dt.timedelta(days=7))
    with pytest.raises(ValueError, match="must be after"):
        resolve_range(fixed, fixed)
    with pytest.raises(ValueError, match="longer than 10 years"):
        resolve_range(fixed - dt.timedelta(days=3700), fixed)


def test_chunk_cursor_walks_the_range() -> None:
    cursor = ChunkCursor(next_us=0, end_us=25, chunk_us=10, targets="a,b")
    spans = []
    while (chunk := cursor.take()) is not None:
        spans.append(chunk)
    assert len(spans) == 3 and cursor.target_list == ["a", "b"]


# ------------------------------------------------- through the worker process


def _table(client: Client, name: str, *positional: Any, **named: Any) -> pa.Table:
    arguments = Arguments(
        positional=tuple(pa.scalar(v) for v in positional),
        named={k: pa.scalar(v) for k, v in named.items()},
    )
    batches = list(client.table_function(function_name=name, schema_path=SCHEMA, arguments=arguments))
    return pa.Table.from_batches(batches) if batches else pa.table({})


def _ts(text: str) -> pa.Scalar[Any]:
    return pa.scalar(dt.datetime.fromisoformat(text), type=pa.timestamp("us", tz="UTC"))


def test_history_streams_one_day_per_batch(client: Client) -> None:
    arguments = Arguments(
        positional=(pa.scalar("sensor.outside_temperature"),),
        named={"start_time": _ts("2026-02-01T00:00:00+00:00"), "end_time": _ts("2026-02-04T00:00:00+00:00")},
    )
    batches = list(client.table_function(function_name="history", schema_path=SCHEMA, arguments=arguments))
    assert [b.num_rows for b in batches] == [24, 24, 24]


def test_statistics_through_worker(client: Client) -> None:
    arguments = Arguments(
        positional=(pa.scalar("sensor.energy_consumption"),),
        named={
            "start_time": _ts("2026-02-01T00:00:00+00:00"),
            "end_time": _ts("2026-02-02T00:00:00+00:00"),
            "period": pa.scalar("day"),
        },
    )
    table = pa.Table.from_batches(
        list(client.table_function(function_name="statistics", schema_path=SCHEMA, arguments=arguments))
    )
    assert table.column("change").to_pylist() == [17.75]


def test_writes_are_refused_without_opt_in(client: Client) -> None:
    with pytest.raises(Exception, match="allow_writes"):
        _table(client, "call_service", "light", "turn_off", entity_id="light.kitchen_lights")


def test_log_line_parses_both_timestamp_formats() -> None:
    """2026.x writes a UTC offset; older versions wrote local time; tracebacks don't match."""
    from home_assistant_worker.tables import LOG_LINE

    new = LOG_LINE.match("2026-12-02 13:31:31.436-05:00 WARNING (MainThread) [aiohttp_fast_zlib] zlib missing")
    assert new is not None
    assert (new["offset"], new["level"], new["logger"], new["message"]) == (
        "-05:00",
        "WARNING",
        "aiohttp_fast_zlib",
        "zlib missing",
    )
    old = LOG_LINE.match("2026-01-01 00:00:02.000 ERROR (SyncWorker_3) [homeassistant.components.nest] Unable")
    assert old is not None and old["offset"] is None and old["level"] == "ERROR"
    assert LOG_LINE.match("Traceback (most recent call last):") is None
    assert LOG_LINE.match('  File "x.py", line 1, in f') is None
