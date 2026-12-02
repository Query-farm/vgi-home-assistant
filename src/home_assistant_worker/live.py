"""Table functions: ``calendar_events`` and the live ``events`` stream."""

from __future__ import annotations

import datetime as dt
import time
import urllib.parse
from dataclasses import dataclass
from typing import Annotated, Any, ClassVar

import pyarrow as pa
from vgi.arguments import Arg
from vgi.metadata import FunctionExample
from vgi.table_function import (
    OutputCollector,
    ProcessParams,
    TableFunctionGenerator,
    bind_fixed_schema,
    init_single_worker,
)
from vgi_rpc import ArrowSerializableDataclass

from .client import Connection, RestClient, websocket
from .convert import (
    TS,
    batch,
    expand_patterns,
    has_glob,
    iso,
    opt_str,
    parse_date_or_time,
    parse_patterns,
    parse_time,
    to_json,
    zone,
)
from .meta import column, json_column, object_tags, result_columns
from .timerange import TIMESTAMPTZ, resolve_range

Q = "home_assistant.main"

# ------------------------------------------------------------- calendar_events


@dataclass(slots=True, frozen=True, kw_only=True)
class CalendarEventsArgs:
    """Arguments for ``calendar_events``."""

    calendars: Annotated[
        str,
        Arg(0, doc="Calendar entity id, comma-separated ids, or a glob such as 'calendar.*' (every calendar)."),
    ]
    start_time: Annotated[
        dt.datetime | None,
        Arg("start_time", default=None, arrow_type=TIMESTAMPTZ, doc="Start of the window. Default: now."),
    ]
    end_time: Annotated[
        dt.datetime | None,
        Arg(
            "end_time",
            default=None,
            arrow_type=TIMESTAMPTZ,
            doc="End of the window. Default: 7 days after start_time.",
        ),
    ]


@dataclass(kw_only=True)
class CalendarCursor(ArrowSerializableDataclass):
    """The calendars still to read, one per batch, and the window."""

    pending: str = ""
    start: str = ""
    end: str = ""
    time_zone: str = ""


CALENDAR_FIELDS: list[pa.Field[Any]] = [
    column("calendar", pa.string(), "Calendar entity id the event belongs to.", nullable=False),
    column("summary", pa.string(), "Event title."),
    column("start_time", TS, "When the event starts (local midnight of Home Assistant's time zone if all-day)."),
    column("end_time", TS, "When the event ends (exclusive)."),
    column("all_day", pa.bool_(), "Whether it is an all-day event."),
    column("description", pa.string(), "Event description."),
    column("location", pa.string(), "Event location."),
    column("uid", pa.string(), "Event uid, stable across recurrences."),
    column("recurrence_id", pa.string(), "Which occurrence of a recurring event this is."),
    column("rrule", pa.string(), "Recurrence rule (RFC 5545), if recurring."),
]


def calendar_rows(calendar: str, events: list[dict[str, Any]], tz: dt.tzinfo = dt.UTC) -> list[dict[str, Any]]:
    """Convert ``/api/calendars/<id>`` events into rows; all-day dates are midnight in ``tz``."""
    rows = []
    for e in events:
        start, all_day = parse_date_or_time(e.get("start"), tz)
        end, _ = parse_date_or_time(e.get("end"), tz)
        rows.append(
            {
                "calendar": calendar,
                "summary": opt_str(e.get("summary")),
                "start_time": start,
                "end_time": end,
                "all_day": all_day,
                **{k: opt_str(e.get(k)) for k in ("description", "location", "uid", "recurrence_id", "rrule")},
            }
        )
    rows.sort(key=lambda r: (r["start_time"] or dt.datetime.min.replace(tzinfo=dt.UTC), r["summary"] or ""))
    return rows


@bind_fixed_schema
@init_single_worker
class CalendarEvents(TableFunctionGenerator[CalendarEventsArgs, CalendarCursor]):
    """Events of one or more calendars in a time window."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(CALENDAR_FIELDS)

    class Meta:
        """Function metadata surfaced to DuckDB, agents and vgi-lint."""

        name = "calendar_events"
        description = "Events of one or more Home Assistant calendars within a time window"
        tags = {
            **object_tags(
                title="Calendar Events",
                category="live",
                keywords="calendar, events, agenda, schedule, upcoming, appointments",
                doc_llm=(
                    "Events from Home Assistant calendar entities between `start_time` (default now) and "
                    "`end_time` (default 7 days later). `calendars` is an entity id, a comma list, or a glob "
                    "('calendar.*' for every calendar; ids are in the calendars table). Recurring events are "
                    "expanded into one row per occurrence. Every event that overlaps the window is returned, "
                    "including one that started before start_time and is still running; filter on start_time "
                    "to count only events that begin inside it. All-day events have all_day = true and start "
                    "at midnight in Home Assistant's configured time zone."
                ),
                doc_md=(
                    "## calendar_events(calendars, start_time := now(), end_time := ...)\n\n"
                    "Upcoming events from calendar entities."
                ),
            ),
            "vgi.result_columns_schema": result_columns(CALENDAR_FIELDS),
        }
        examples = [
            FunctionExample(
                sql=(
                    f"SELECT calendar, summary, start_time FROM {Q}.calendar_events('calendar.*') "
                    "ORDER BY start_time LIMIT 10"
                ),
                description="The next ten events across every calendar",
            ),
            FunctionExample(
                sql=(
                    f"SELECT start_time::DATE AS day, count(*) AS events FROM {Q}.calendar_events("
                    "'calendar.*', end_time := now() + INTERVAL 30 DAY) GROUP BY day ORDER BY day"
                ),
                description="How busy each of the next 30 days is",
            ),
        ]

    @classmethod
    def initial_state(cls, params: ProcessParams[CalendarEventsArgs]) -> CalendarCursor:
        """Resolve calendar patterns and the window."""
        args = params.args
        start, end = resolve_range(args.start_time, args.end_time, default_forward=dt.timedelta(days=7))
        patterns = parse_patterns(args.calendars)
        if not patterns:
            raise ValueError("calendars is empty: pass a calendar entity id or 'calendar.*'")
        rest = RestClient(Connection.resolve(params.attach_options))
        if has_glob(patterns):
            listed = rest.get_json("/api/calendars") or []
            targets = expand_patterns(patterns, [str(c.get("entity_id")) for c in listed])
        else:
            targets = sorted(set(patterns))
        time_zone = str((rest.get_json("/api/config") or {}).get("time_zone") or "") if targets else ""
        return CalendarCursor(pending=",".join(targets), start=iso(start), end=iso(end), time_zone=time_zone)

    @classmethod
    def process(cls, params: ProcessParams[CalendarEventsArgs], state: CalendarCursor, out: OutputCollector) -> None:
        """Read calendars until one has events, and emit them."""
        rest = RestClient(Connection.resolve(params.attach_options))
        while state.pending:
            calendar, _, rest_ids = state.pending.partition(",")
            state.pending = rest_ids
            path = f"/api/calendars/{urllib.parse.quote(calendar, safe='')}"
            events = rest.get_json(path, {"start": state.start, "end": state.end}) or []
            rows = calendar_rows(calendar, events, zone(state.time_zone))
            if rows:
                out.emit(batch(params.output_schema, rows))
                return
        out.finish()


# ---------------------------------------------------------------------- events


@dataclass(slots=True, frozen=True, kw_only=True)
class EventsArgs:
    """Arguments for ``events``."""

    event_type: Annotated[
        str | None,
        Arg("event_type", default=None, doc="Only this event type, e.g. 'state_changed'. Default: every event."),
    ]
    duration_seconds: Annotated[
        float,
        Arg("duration_seconds", default=10.0, ge=0.1, le=3600.0, doc="How long to listen, in seconds (max 3600)."),
    ]
    max_events: Annotated[
        int,
        Arg("max_events", default=10_000, ge=1, le=1_000_000, doc="Stop early after this many events."),
    ]


EVENT_FIELDS: list[pa.Field[Any]] = [
    column("event_type", pa.string(), "Event type, e.g. 'state_changed', 'call_service'.", nullable=False),
    column("time_fired", TS, "When the event fired."),
    column("origin", pa.string(), "'LOCAL' or 'REMOTE'."),
    column("entity_id", pa.string(), "data.entity_id when the event has one (state_changed does)."),
    column("new_state", pa.string(), "For state_changed: the new state value."),
    column("old_state", pa.string(), "For state_changed: the previous state value."),
    json_column("data", "The full event data as a JSON object."),
    column("context_id", pa.string(), "Context id of the event."),
    column("context_user_id", pa.string(), "User who caused it, if any."),
    column("context_parent_id", pa.string(), "Parent context id, if any."),
]


def event_row(event: dict[str, Any]) -> dict[str, Any]:
    """Convert one bus event into a row."""
    data = event.get("data") or {}
    context = event.get("context") or {}
    new_state = data.get("new_state") if isinstance(data.get("new_state"), dict) else None
    old_state = data.get("old_state") if isinstance(data.get("old_state"), dict) else None
    entity_id = data.get("entity_id")
    return {
        "event_type": event.get("event_type"),
        "time_fired": parse_time(event.get("time_fired")),
        "origin": opt_str(event.get("origin")),
        "entity_id": entity_id if isinstance(entity_id, str) else None,
        "new_state": opt_str(new_state.get("state")) if new_state else None,
        "old_state": opt_str(old_state.get("state")) if old_state else None,
        "data": to_json(data),
        "context_id": opt_str(context.get("id")),
        "context_user_id": opt_str(context.get("user_id")),
        "context_parent_id": opt_str(context.get("parent_id")),
    }


@bind_fixed_schema
@init_single_worker
class Events(TableFunctionGenerator[EventsArgs, None]):
    """Listen to the live event bus for a while."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(EVENT_FIELDS)

    class Meta:
        """Function metadata surfaced to DuckDB, agents and vgi-lint."""

        name = "events"
        description = "Listen to Home Assistant's live event bus for a few seconds and return what fired"
        tags = {
            **object_tags(
                title="Live Events",
                category="live",
                keywords="events, event bus, live, subscribe, stream, state_changed, debug, monitor",
                doc_llm=(
                    "Subscribe to the live event bus for `duration_seconds` (default 10, max 3600) and "
                    "return every event that fired, oldest first; the query blocks while it listens. "
                    "Filter with `event_type` ('state_changed', 'call_service', 'automation_triggered', ...) "
                    "and stop early with `max_events`. For state_changed events, `entity_id`, `new_state` "
                    "and `old_state` are extracted; everything else is in the JSON `data` column. Use it to "
                    "watch what is happening right now; use history() or logbook() for the past."
                ),
                doc_md=(
                    "## events(event_type := NULL, duration_seconds := 10, max_events := 10000)\n\n"
                    "Watch the live event bus for a while."
                ),
            ),
            "vgi.result_columns_schema": result_columns(EVENT_FIELDS),
        }
        examples = [
            FunctionExample(
                sql=(
                    f"SELECT entity_id, count(*) AS changes FROM {Q}.events(event_type := 'state_changed', "
                    "duration_seconds := 30) GROUP BY entity_id ORDER BY changes DESC"
                ),
                description="Which entities change most often, sampled over 30 seconds",
            ),
            FunctionExample(
                sql=(
                    f"SELECT time_fired, data->>'$.domain' AS domain, data->>'$.service' AS action "
                    f"FROM {Q}.events(event_type := 'call_service', duration_seconds := 60)"
                ),
                description="Actions called during the next minute",
            ),
        ]

    @classmethod
    def process(cls, params: ProcessParams[EventsArgs], state: None, out: OutputCollector) -> None:
        """Subscribe, collect until the duration or event limit is reached, emit and finish."""
        args = params.args
        rows: list[dict[str, Any]] = []
        with websocket(Connection.resolve(params.attach_options)) as ws:
            fields = {"event_type": args.event_type} if args.event_type else {}
            sub_id = ws.send("subscribe_events", **fields)
            deadline = time.monotonic() + args.duration_seconds
            subscribed = False
            while len(rows) < args.max_events:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                msg = ws.receive(timeout=remaining)
                if msg is None:
                    break
                if msg.get("id") != sub_id:
                    continue
                if msg.get("type") == "result":
                    if not msg.get("success"):
                        error = (msg.get("error") or {}).get("message", "unknown error")
                        raise RuntimeError(f"Home Assistant refused the event subscription: {error}")
                    subscribed = True
                elif msg.get("type") == "event" and isinstance(msg.get("event"), dict):
                    rows.append(event_row(msg["event"]))
            if not subscribed and not rows:
                raise RuntimeError("Home Assistant did not confirm the event subscription in time")
        out.emit(batch(params.output_schema, rows))
        out.finish()
