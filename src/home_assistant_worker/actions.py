"""Functions that change Home Assistant: ``call_service``, ``call_service_rows`` and ``fire_event``.

They are disabled unless the connection allows writes (``ATTACH ... (allow_writes
true)`` or ``HA_ALLOW_WRITES=1``). The check runs at bind time, so a disallowed
call fails before anything is sent.

Calls that change state are never retried after a server error: Home Assistant
may already have acted. Only 429 (rejected before acting) is retried.
"""

from __future__ import annotations

import json
import urllib.parse
from dataclasses import dataclass
from typing import Annotated, Any, ClassVar

import pyarrow as pa
from vgi.arguments import Arg, TableInput
from vgi.invocation import BindResponse
from vgi.metadata import FunctionExample
from vgi.table_function import (
    BindParams,
    OutputCollector,
    ProcessParams,
    TableFunctionGenerator,
    init_single_worker,
)
from vgi.table_in_out_function import OutputCollector as InOutCollector
from vgi.table_in_out_function import TableInOutGenerator

from .client import Connection, HomeAssistantError, RestClient
from .convert import TS, batch, opt_str, parse_time, to_json
from .meta import column, json_column, object_tags, result_columns

Q = "home_assistant.main"
_NAME_PATTERN = r"^[a-z0-9_]+$"
_WRITES_NOTE = (
    " Disabled unless writes are enabled: ATTACH with `allow_writes true` or set HA_ALLOW_WRITES=1 for the worker."
)


def parse_data(data: str | None, what: str) -> dict[str, Any]:
    """Parse a JSON object argument; NULL or '' means ``{}``."""
    if data is None or not data.strip():
        return {}
    try:
        parsed = json.loads(data)
    except ValueError as err:
        raise ValueError(f"{what} must be a JSON object, e.g. '{{\"brightness_pct\": 50}}': {err}") from None
    if not isinstance(parsed, dict):
        raise ValueError(f"{what} must be a JSON object, got {type(parsed).__name__}")
    return parsed


def service_payload(entity_id: str | None, data: str | None) -> dict[str, Any]:
    """Build the request body: the data object plus an optional entity_id target."""
    payload = parse_data(data, "data")
    if entity_id:
        ids = [e.strip() for e in entity_id.split(",") if e.strip()]
        payload["entity_id"] = ids[0] if len(ids) == 1 else ids
    return payload


def call(
    rest: RestClient, domain: str, service: str, payload: dict[str, Any], return_response: bool
) -> tuple[list[dict[str, Any]], Any]:
    """POST one action and return ``(changed_states, service_response)``."""
    path = f"/api/services/{urllib.parse.quote(domain, safe='')}/{urllib.parse.quote(service, safe='')}"
    result = rest.post(path, payload, query={"return_response": None} if return_response else None)
    if isinstance(result, dict):
        return list(result.get("changed_states") or []), result.get("service_response")
    return list(result or []), None


# ----------------------------------------------------------------- call_service


@dataclass(slots=True, frozen=True, kw_only=True)
class CallServiceArgs:
    """Arguments for ``call_service``."""

    domain: Annotated[str, Arg(0, doc="Action domain, e.g. 'light'.", pattern=_NAME_PATTERN)]
    service: Annotated[str, Arg(1, doc="Action name, e.g. 'turn_on'.", pattern=_NAME_PATTERN)]
    entity_id: Annotated[
        str | None,
        Arg("entity_id", default=None, doc="Target entity id, or comma-separated ids. Default: no entity target."),
    ]
    data: Annotated[
        str | None,
        Arg(
            "data",
            default=None,
            doc="Action data as a JSON object, e.g. '{\"brightness_pct\": 50}'. May also hold area_id/device_id.",
        ),
    ]
    return_response: Annotated[
        bool,
        Arg("return_response", default=False, doc="Ask for the action's response data (for actions that return it)."),
    ]


CALL_FIELDS: list[pa.Field[Any]] = [
    column("entity_id", pa.string(), "An entity whose state changed while the action ran."),
    column("state", pa.string(), "Its new state."),
    column("last_changed", TS, "When its state value changed."),
    column("last_updated", TS, "When its state or attributes were written."),
    json_column("attributes", "Its new attributes as JSON."),
    json_column("service_response", "The action's response data (return_response := true), else NULL."),
]


def changed_rows(changed: list[dict[str, Any]], response: Any) -> list[dict[str, Any]]:
    """Rows for ``call_service``: one per changed state, or one row carrying only the response."""
    response_json = to_json(response)
    rows = [
        {
            "entity_id": s.get("entity_id"),
            "state": opt_str(s.get("state")),
            "last_changed": parse_time(s.get("last_changed")),
            "last_updated": parse_time(s.get("last_updated")),
            "attributes": to_json(s.get("attributes")),
            "service_response": response_json,
        }
        for s in changed
    ]
    if not rows and response is not None:
        rows.append({"service_response": response_json})
    return rows


@init_single_worker
class CallService(TableFunctionGenerator[CallServiceArgs, None]):
    """Perform one Home Assistant action (call a service)."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(CALL_FIELDS)

    class Meta:
        """Function metadata surfaced to DuckDB, agents and vgi-lint."""

        name = "call_service"
        description = "Perform a Home Assistant action (call a service) and return the states it changed"
        tags = {
            **object_tags(
                title="Call Service",
                category="actions",
                keywords="call service, perform action, turn on, turn off, control, automation, write",
                doc_llm=(
                    "Perform one Home Assistant action, e.g. domain 'light' and service 'turn_on' with data "
                    "'{\"brightness_pct\": 40}'. Returns one row per entity whose "
                    "state changed while the action ran (possibly none). With `return_response := true`, "
                    "actions that return data (e.g. weather.get_forecasts) put it in `service_response`. "
                    "Actions and their fields are listed in the services table. To act on entities chosen "
                    "by a query (e.g. every light that is on), use call_service_rows instead. This CHANGES "
                    "the house and runs once per query; the config table's writes_enabled says whether this "
                    "attachment allows it." + _WRITES_NOTE
                ),
                doc_md=(
                    "## call_service\n\nPerform one action and return the states it changed. "
                    "**Changes your home.** Requires `allow_writes`."
                ),
            ),
            "vgi.result_columns_schema": result_columns(CALL_FIELDS),
        }
        examples = [
            FunctionExample(
                sql=(
                    f"SELECT entity_id, state FROM {Q}.call_service('light', 'turn_on', "
                    "entity_id := 'light.kitchen_lights', data := '{\"brightness_pct\": 40}')"
                ),
                description="Dim the kitchen lights to 40% and show the new state",
            ),
            FunctionExample(
                sql=(
                    f"SELECT service_response FROM {Q}.call_service('weather', 'get_forecasts', "
                    "entity_id := 'weather.home', data := '{\"type\": \"daily\"}', return_response := true)"
                ),
                description="Fetch the daily forecast through an action that returns data",
            ),
        ]

    @classmethod
    def on_bind(cls, params: BindParams[CallServiceArgs]) -> BindResponse:
        """Refuse early when writes are disabled; validate the data JSON."""
        Connection.resolve(params.attach_options).require_writes("call_service")
        parse_data(params.args.data, "data")
        return BindResponse(output_schema=cls.FIXED_SCHEMA)

    @classmethod
    def process(cls, params: ProcessParams[CallServiceArgs], state: None, out: OutputCollector) -> None:
        """Perform the action once and emit what changed."""
        conn = Connection.resolve(params.attach_options)
        conn.require_writes("call_service")
        args = params.args
        changed, response = call(
            RestClient(conn),
            args.domain,
            args.service,
            service_payload(args.entity_id, args.data),
            args.return_response,
        )
        out.emit(batch(params.output_schema, changed_rows(changed, response)))
        out.finish()


# ------------------------------------------------------------ call_service_rows


@dataclass(slots=True, frozen=True, kw_only=True)
class CallServiceRowsArgs:
    """Arguments for ``call_service_rows``."""

    actions: Annotated[
        TableInput,
        Arg(
            0,
            doc="Rows to perform: text columns domain and service (required), entity_id and data (optional; "
            "data is a JSON object).",
        ),
    ]


ROW_RESULT_FIELDS: list[pa.Field[Any]] = [
    column("domain", pa.string(), "Action domain from the input row."),
    column("service", pa.string(), "Action name from the input row."),
    column("entity_id", pa.string(), "Target from the input row, if any."),
    column("success", pa.bool_(), "Whether Home Assistant accepted the action.", nullable=False),
    column("error", pa.string(), "Why it failed, when success is false."),
    column("changed_states", pa.int32(), "How many entity states changed while it ran."),
    json_column("changed_entity_ids", "The entity ids whose state changed, as a JSON array."),
]


class CallServiceRows(TableInOutGenerator[CallServiceRowsArgs]):
    """Perform one action per input row, reporting success per row."""

    class Meta:
        """Function metadata surfaced to DuckDB, agents and vgi-lint."""

        name = "call_service_rows"
        description = "Perform one Home Assistant action per input row and report success or failure per row"
        tags = {
            **object_tags(
                title="Call Service per Row",
                category="actions",
                keywords="bulk actions, batch, call service, turn off all, control many, write",
                doc_llm=(
                    "Perform one action per row of a subquery. The subquery must have `VARCHAR` columns "
                    "`domain` and `service`, and may have `entity_id` and `data` (a JSON object). Rows run "
                    "in order; a failure is reported in that row's `success`/`error` columns and does not "
                    "stop the others. Feed it a query over the states table to act on many entities at once, "
                    "e.g. every light that is on. This CHANGES the house." + _WRITES_NOTE
                ),
                doc_md=(
                    "## call_service_rows\n\nPerform one action per input row and report each result. "
                    "**Changes your home.** Requires `allow_writes`."
                ),
            ),
            "vgi.result_columns_schema": result_columns(ROW_RESULT_FIELDS),
        }
        examples = [
            FunctionExample(
                sql=(
                    f"SELECT entity_id, success, error FROM {Q}.call_service_rows((SELECT 'light' AS domain, "
                    f"'turn_off' AS service, entity_id FROM {Q}.states WHERE domain = 'light' AND state = 'on'))"
                ),
                description="Turn off every light that is on, reporting each result",
            ),
        ]

    @classmethod
    def on_bind(cls, params: BindParams[CallServiceRowsArgs]) -> BindResponse:
        """Check writes are enabled and the input has domain and service columns."""
        Connection.resolve(params.attach_options).require_writes("call_service_rows")
        schema = params.bind_call.input_schema
        names = set(schema.names) if schema is not None else set()
        missing = {"domain", "service"} - names
        if missing:
            raise ValueError(f"call_service_rows needs input columns domain and service; missing {sorted(missing)}")
        return BindResponse(output_schema=pa.schema(ROW_RESULT_FIELDS))

    @classmethod
    def process(
        cls, params: ProcessParams[CallServiceRowsArgs], state: None, batch_in: pa.RecordBatch, out: InOutCollector
    ) -> None:
        """Perform each row's action and emit one result row per input row."""
        conn = Connection.resolve(params.attach_options)
        conn.require_writes("call_service_rows")
        rest = RestClient(conn)
        rows_in = batch_in.to_pylist()
        results: list[dict[str, Any]] = []
        for row in rows_in:
            domain, service = row.get("domain"), row.get("service")
            entity_id = row.get("entity_id")
            data = row.get("data")
            result: dict[str, Any] = {"domain": domain, "service": service, "entity_id": opt_str(entity_id)}
            try:
                if not domain or not service:
                    raise ValueError("domain and service must not be NULL")
                data_text = data if data is None or isinstance(data, str) else json.dumps(data)
                changed, _ = call(
                    rest, str(domain), str(service), service_payload(opt_str(entity_id), data_text), False
                )
                ids = [str(s.get("entity_id")) for s in changed]
                result.update(success=True, changed_states=len(ids), changed_entity_ids=to_json(ids))
            except (HomeAssistantError, ValueError) as err:
                result.update(success=False, error=str(err), changed_states=0)
            results.append(result)
        out.emit(batch(params.output_schema, results))


# ------------------------------------------------------------------ fire_event


@dataclass(slots=True, frozen=True, kw_only=True)
class FireEventArgs:
    """Arguments for ``fire_event``."""

    event_type: Annotated[str, Arg(0, doc="Event type to fire, e.g. 'my_custom_event'.", pattern=r"^[A-Za-z0-9_.]+$")]
    data: Annotated[str | None, Arg("data", default=None, doc="Event data as a JSON object. Default: {}.")]


FIRE_FIELDS: list[pa.Field[Any]] = [
    column("event_type", pa.string(), "The event type that was fired.", nullable=False),
    column("message", pa.string(), "Home Assistant's confirmation message."),
]


@init_single_worker
class FireEvent(TableFunctionGenerator[FireEventArgs, None]):
    """Fire an event on the Home Assistant event bus."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(FIRE_FIELDS)

    class Meta:
        """Function metadata surfaced to DuckDB, agents and vgi-lint."""

        name = "fire_event"
        description = "Fire an event on Home Assistant's event bus, e.g. to trigger an automation"
        tags = {
            **object_tags(
                title="Fire Event",
                category="actions",
                keywords="fire event, event bus, trigger automation, custom event, write",
                doc_llm=(
                    "Fire one event on the event bus with optional JSON `data`; automations with an event "
                    "trigger for that type will run. Returns one row with Home Assistant's confirmation. "
                    "This CHANGES the house (by triggering automations)." + _WRITES_NOTE
                ),
                doc_md="## fire_event(event_type, data := ...)\n\nFire an event. Requires `allow_writes`.",
            ),
            "vgi.result_columns_schema": result_columns(FIRE_FIELDS),
        }
        examples = [
            FunctionExample(
                sql=f"SELECT message FROM {Q}.fire_event('vgi_report_ready', data := '{{\"rows\": 42}}')",
                description="Fire a custom event that an automation can react to",
            ),
        ]

    @classmethod
    def on_bind(cls, params: BindParams[FireEventArgs]) -> BindResponse:
        """Refuse early when writes are disabled; validate the data JSON."""
        Connection.resolve(params.attach_options).require_writes("fire_event")
        parse_data(params.args.data, "data")
        return BindResponse(output_schema=cls.FIXED_SCHEMA)

    @classmethod
    def process(cls, params: ProcessParams[FireEventArgs], state: None, out: OutputCollector) -> None:
        """Fire the event once."""
        conn = Connection.resolve(params.attach_options)
        conn.require_writes("fire_event")
        event_type = params.args.event_type
        path = f"/api/events/{urllib.parse.quote(event_type, safe='')}"
        result = RestClient(conn).post(path, parse_data(params.args.data, "data"))
        message = result.get("message") if isinstance(result, dict) else opt_str(result)
        out.emit(batch(params.output_schema, [{"event_type": event_type, "message": message}]))
        out.finish()
