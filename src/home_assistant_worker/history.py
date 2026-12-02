"""Table functions over the recorder: ``history``, ``logbook`` and ``statistics``.

All three take a time range, read it in chunks (one chunk per batch) and keep
their cursor in serializable state.
"""

from __future__ import annotations

import datetime as dt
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

from .client import Connection, RestClient, websocket, ws_command
from .convert import (
    TS,
    batch,
    expand_patterns,
    has_glob,
    iso,
    numeric,
    opt_str,
    parse_patterns,
    parse_time,
    to_json,
)
from .meta import column, json_column, object_tags, result_columns
from .timerange import TIMESTAMPTZ, ChunkCursor, resolve_range, to_us

Q = "home_assistant.main"
PERIODS = ("5minute", "hour", "day", "week", "month")
# How much time one batch covers. Larger periods have fewer rows per day.
STAT_CHUNK = {
    "5minute": dt.timedelta(days=2),
    "hour": dt.timedelta(days=31),
    "day": dt.timedelta(days=366),
    "week": dt.timedelta(days=366 * 3),
    "month": dt.timedelta(days=366 * 10),
}
HISTORY_CHUNK = dt.timedelta(days=1)
LOGBOOK_CHUNK = dt.timedelta(days=1)

_START_DOC = "Start of the time range. Default: {default}."
_END_DOC = "End of the time range, exclusive. Default: now."


def _known_entity_ids(conn: Connection) -> list[str]:
    return [str(s.get("entity_id")) for s in RestClient(conn).get_json("/api/states") or []]


def resolve_entities(conn: Connection, spec: str) -> list[str]:
    """Expand a comma-separated list of entity ids and globs (``sensor.*_power``)."""
    patterns = parse_patterns(spec)
    if not patterns:
        raise ValueError("entity_ids is empty: pass an entity id, a comma-separated list or a glob like 'sensor.*'")
    if not has_glob(patterns):
        return sorted(set(patterns))
    return expand_patterns(patterns, _known_entity_ids(conn))


# --------------------------------------------------------------------- history


@dataclass(slots=True, frozen=True, kw_only=True)
class HistoryArgs:
    """Arguments for ``history``."""

    entity_ids: Annotated[
        str,
        Arg(
            0,
            doc="Entity id, comma-separated ids, or glob patterns such as 'sensor.*_temperature' "
            "(matched against current entities).",
        ),
    ]
    start_time: Annotated[
        dt.datetime | None,
        Arg("start_time", default=None, arrow_type=TIMESTAMPTZ, doc=_START_DOC.format(default="24 hours ago")),
    ]
    end_time: Annotated[dt.datetime | None, Arg("end_time", default=None, arrow_type=TIMESTAMPTZ, doc=_END_DOC)]
    include_attributes: Annotated[
        bool,
        Arg(
            "include_attributes",
            default=False,
            doc="Return each state's attributes as JSON. Off by default because it is much slower.",
        ),
    ]
    significant_changes_only: Annotated[
        bool,
        Arg(
            "significant_changes_only",
            default=False,
            doc="Skip attribute-only updates for domains where Home Assistant deems them insignificant.",
        ),
    ]


HISTORY_FIELDS: list[pa.Field[Any]] = [
    column("entity_id", pa.string(), "Entity id.", nullable=False),
    column("state", pa.string(), "State as text."),
    column("state_numeric", pa.float64(), "State as a number when numeric, else NULL."),
    column("last_changed", TS, "When this state value began."),
    column("last_updated", TS, "When this state or its attributes were written."),
    json_column("attributes", "State attributes as JSON; NULL unless include_attributes := true."),
]


def history_rows(result: dict[str, Any], include_attributes: bool) -> list[dict[str, Any]]:
    """Flatten a ``history/history_during_period`` result (compressed states) into rows."""
    rows: list[dict[str, Any]] = []
    for entity_id in sorted(result):
        for s in result[entity_id] or []:
            updated = parse_time(s.get("lu"))
            changed = parse_time(s["lc"]) if "lc" in s else updated
            rows.append(
                {
                    "entity_id": entity_id,
                    "state": opt_str(s.get("s")),
                    "state_numeric": numeric(s.get("s")),
                    "last_changed": changed,
                    "last_updated": updated,
                    "attributes": to_json(s.get("a")) if include_attributes else None,
                }
            )
    return rows


@bind_fixed_schema
@init_single_worker
class History(TableFunctionGenerator[HistoryArgs, ChunkCursor]):
    """State history of entities over a time range."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(HISTORY_FIELDS)

    class Meta:
        """Function metadata surfaced to DuckDB, agents and vgi-lint."""

        name = "history"
        description = "State history of one or more entities over a time range, from the recorder"
        tags = {
            **object_tags(
                title="Entity History",
                category="history",
                keywords="history, state changes, time series, recorder, past states, trend",
                doc_llm=(
                    "Every recorded state change of the given entities between `start_time` (default 24 hours "
                    "ago) and `end_time` (default now), from Home Assistant's recorder. `entity_ids` is one "
                    "entity id, a comma-separated list, or glob patterns like 'sensor.*_temperature'. The first "
                    "row per entity is the state already in effect at `start_time` (its last_changed may be "
                    "clipped to start_time). Use `state_numeric` for math; rows stream one day per batch. "
                    "Recorder retention (purge_keep_days, default 10) limits how far back raw history goes; "
                    "use statistics() for older data."
                ),
                doc_md=(
                    "## history\n\nEvery recorded state change of the matching entities in a time range, "
                    "streamed one day per batch. The first row per entity is the state already in effect "
                    "at the start of the range."
                ),
            ),
            "vgi.result_columns_schema": result_columns(HISTORY_FIELDS),
        }
        examples = [
            FunctionExample(
                sql=(
                    f"SELECT entity_id, count(*) AS changes FROM {Q}.history('light.*', "
                    "start_time := now() - INTERVAL 7 DAY) GROUP BY entity_id ORDER BY changes DESC"
                ),
                description="How often each light changed state over the last week",
            ),
            FunctionExample(
                sql=(
                    "SELECT time_bucket(INTERVAL 1 HOUR, last_changed) AS hour, avg(state_numeric) AS avg_temp "
                    f"FROM {Q}.history('sensor.outside_temperature') GROUP BY hour ORDER BY hour"
                ),
                description="Hourly average of a temperature sensor over the last 24 hours",
            ),
        ]

    @classmethod
    def initial_state(cls, params: ProcessParams[HistoryArgs]) -> ChunkCursor:
        """Resolve the entity patterns and the time range."""
        args = params.args
        start, end = resolve_range(args.start_time, args.end_time, default_back=dt.timedelta(days=1))
        conn = Connection.resolve(params.attach_options)
        targets = resolve_entities(conn, args.entity_ids)
        return ChunkCursor(
            next_us=to_us(start), end_us=to_us(end), chunk_us=to_us_delta(HISTORY_CHUNK), targets=",".join(targets)
        )

    @classmethod
    def process(cls, params: ProcessParams[HistoryArgs], state: ChunkCursor, out: OutputCollector) -> None:
        """Read chunks until one has rows (or the range ends) and emit it."""
        targets = state.target_list
        if not targets:
            out.finish()
            return
        conn = Connection.resolve(params.attach_options)
        with websocket(conn) as ws:
            while (chunk := state.take()) is not None:
                start, end = chunk
                result = ws.command(
                    "history/history_during_period",
                    start_time=iso(start),
                    end_time=iso(end),
                    entity_ids=targets,
                    include_start_time_state=state.first,
                    significant_changes_only=params.args.significant_changes_only,
                    minimal_response=not params.args.include_attributes,
                    no_attributes=not params.args.include_attributes,
                )
                state.first = False
                rows = history_rows(result or {}, params.args.include_attributes)
                if rows:
                    out.emit(batch(params.output_schema, rows))
                    return
        out.finish()


def to_us_delta(delta: dt.timedelta) -> int:
    """Convert a timedelta to microseconds."""
    return int(delta.total_seconds() * 1_000_000)


# --------------------------------------------------------------------- logbook


@dataclass(slots=True, frozen=True, kw_only=True)
class LogbookArgs:
    """Arguments for ``logbook``."""

    start_time: Annotated[
        dt.datetime | None,
        Arg("start_time", default=None, arrow_type=TIMESTAMPTZ, doc=_START_DOC.format(default="24 hours ago")),
    ]
    end_time: Annotated[dt.datetime | None, Arg("end_time", default=None, arrow_type=TIMESTAMPTZ, doc=_END_DOC)]
    entity_ids: Annotated[
        str | None,
        Arg(
            "entity_ids",
            default=None,
            doc="Restrict the logbook to the matching entities, using the same syntax as history's entity_ids. "
            "NULL returns entries about every entity.",
        ),
    ]


LOGBOOK_FIELDS: list[pa.Field[Any]] = [
    column("when", TS, "When it happened.", nullable=False),
    column("entity_id", pa.string(), "Entity the entry is about, if any."),
    column("name", pa.string(), "Display name of the entity or source."),
    column("message", pa.string(), "What happened, e.g. 'turned on', 'triggered by state of ...'."),
    column("state", pa.string(), "The new state, for state changes."),
    column("domain", pa.string(), "Domain of the source, e.g. 'automation', 'light'."),
    column("icon", pa.string(), "Icon of the entry."),
    column("context_id", pa.string(), "Context id linking the entry to what caused it."),
    column("context_user_id", pa.string(), "User who caused it, if any."),
    column("context_event_type", pa.string(), "Event that caused it, e.g. 'call_service', 'automation_triggered'."),
    column("context_domain", pa.string(), "Domain of the action that caused it."),
    column("context_service", pa.string(), "Action that caused it, e.g. 'turn_on'."),
    column("context_entity_id", pa.string(), "Entity (e.g. an automation) that caused it."),
    column("context_name", pa.string(), "Name of the entity that caused it."),
    column("context_message", pa.string(), "Message of the entry that caused it."),
]


def logbook_rows(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert ``/api/logbook`` entries into rows."""
    keys = [f.name for f in LOGBOOK_FIELDS if f.name != "when"]
    rows = []
    for e in entries:
        when = parse_time(e.get("when"))
        if when is None:
            continue
        rows.append({"when": when, **{k: opt_str(e.get(k)) for k in keys}})
    return rows


@bind_fixed_schema
@init_single_worker
class Logbook(TableFunctionGenerator[LogbookArgs, ChunkCursor]):
    """Logbook entries over a time range."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(LOGBOOK_FIELDS)

    class Meta:
        """Function metadata surfaced to DuckDB, agents and vgi-lint."""

        name = "logbook"
        description = "Logbook entries (what happened, and what caused it) over a time range"
        tags = {
            **object_tags(
                title="Logbook",
                category="history",
                keywords="logbook, activity, audit, what happened, who turned on, automation triggered, context",
                doc_llm=(
                    "Human-readable logbook entries between `start_time` (default 24 hours ago) and "
                    "`end_time` (default now): state changes, automations triggering, scripts starting, "
                    "Home Assistant starting. The `context_*` columns say what caused each entry (an "
                    "automation, a user via the UI, an action), which answers 'why did the light turn on?'. "
                    "Filter by entity with the named argument `entity_ids` (ids, comma list or globs)."
                ),
                doc_md=(
                    "## logbook(start_time := ..., end_time := ..., entity_ids := ...)\n\n"
                    "What happened, and what caused it."
                ),
            ),
            "vgi.result_columns_schema": result_columns(LOGBOOK_FIELDS),
        }
        examples = [
            FunctionExample(
                sql=(
                    f'SELECT "when", name, message, context_entity_id FROM {Q}.logbook('
                    "entity_ids := 'light.kitchen_lights') ORDER BY \"when\" DESC LIMIT 20"
                ),
                description="Recent logbook entries for a light, and what caused each",
            ),
            FunctionExample(
                sql=(
                    f"SELECT context_entity_id AS automation, count(*) AS actions FROM {Q}.logbook() "
                    "WHERE context_entity_id LIKE 'automation.%' GROUP BY automation ORDER BY actions DESC"
                ),
                description="Which automations caused the most changes in the last 24 hours",
            ),
        ]

    @classmethod
    def initial_state(cls, params: ProcessParams[LogbookArgs]) -> ChunkCursor:
        """Resolve the time range and optional entity filter."""
        args = params.args
        start, end = resolve_range(args.start_time, args.end_time, default_back=dt.timedelta(days=1))
        targets: list[str] = []
        if args.entity_ids:
            targets = resolve_entities(Connection.resolve(params.attach_options), args.entity_ids)
            if not targets:  # a glob that matched nothing: return no rows rather than everything
                return ChunkCursor(next_us=0, end_us=0)
        return ChunkCursor(
            next_us=to_us(start), end_us=to_us(end), chunk_us=to_us_delta(LOGBOOK_CHUNK), targets=",".join(targets)
        )

    @classmethod
    def process(cls, params: ProcessParams[LogbookArgs], state: ChunkCursor, out: OutputCollector) -> None:
        """Read chunks until one has rows (or the range ends) and emit it."""
        rest = RestClient(Connection.resolve(params.attach_options))
        while (chunk := state.take()) is not None:
            start, end = chunk
            query: dict[str, str | None] = {"end_time": iso(end)}
            if state.targets:
                query["entity"] = state.targets
            rows = logbook_rows(rest.get_json(f"/api/logbook/{iso(start)}", query) or [])
            if rows:
                out.emit(batch(params.output_schema, rows))
                return
        out.finish()


# ------------------------------------------------------------------ statistics


@dataclass(slots=True, frozen=True, kw_only=True)
class StatisticsArgs:
    """Arguments for ``statistics``."""

    statistic_ids: Annotated[
        str,
        Arg(
            0,
            doc="Statistic id (an entity id or 'domain:name'), comma-separated ids, or glob patterns "
            "matched against statistic_ids.",
        ),
    ]
    start_time: Annotated[
        dt.datetime | None,
        Arg("start_time", default=None, arrow_type=TIMESTAMPTZ, doc=_START_DOC.format(default="7 days ago")),
    ]
    end_time: Annotated[dt.datetime | None, Arg("end_time", default=None, arrow_type=TIMESTAMPTZ, doc=_END_DOC)]
    period: Annotated[
        str,
        Arg(
            "period",
            default="hour",
            choices=list(PERIODS),
            doc="Aggregation period: '5minute', 'hour', 'day', 'week' or 'month'.",
        ),
    ]


STATISTICS_FIELDS: list[pa.Field[Any]] = [
    column("statistic_id", pa.string(), "Statistic id.", nullable=False),
    column("start", TS, "Start of the period.", nullable=False),
    column("end", TS, "End of the period."),
    column("mean", pa.float64(), "Mean over the period (measurements)."),
    column("min", pa.float64(), "Minimum over the period (measurements)."),
    column("max", pa.float64(), "Maximum over the period (measurements)."),
    column("state", pa.float64(), "Meter reading at the end of the period (meters)."),
    column("sum", pa.float64(), "Running total since the statistic began (meters)."),
    column("change", pa.float64(), "How much the sum grew during the period: use this for consumption."),
    column("last_reset", TS, "When the meter last reset, if it does."),
]


def statistics_rows(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten a ``recorder/statistics_during_period`` result into rows."""
    rows: list[dict[str, Any]] = []
    for statistic_id in sorted(result):
        for p in result[statistic_id] or []:
            rows.append(
                {
                    "statistic_id": statistic_id,
                    "start": parse_time(p.get("start")),
                    "end": parse_time(p.get("end")),
                    **{k: numeric(p.get(k)) for k in ("mean", "min", "max", "state", "sum", "change")},
                    "last_reset": parse_time(p.get("last_reset")),
                }
            )
    return rows


@bind_fixed_schema
@init_single_worker
class Statistics(TableFunctionGenerator[StatisticsArgs, ChunkCursor]):
    """Long-term statistics (5-minute to monthly aggregates)."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(STATISTICS_FIELDS)

    class Meta:
        """Function metadata surfaced to DuckDB, agents and vgi-lint."""

        name = "statistics"
        description = "Long-term statistics (mean/min/max or meter sums) per 5 minutes, hour, day, week or month"
        tags = {
            **object_tags(
                title="Long-Term Statistics",
                category="history",
                keywords="statistics, long-term, energy, consumption, kwh, hourly, daily, monthly, mean, sum",
                doc_llm=(
                    "Pre-aggregated long-term statistics from the recorder, kept indefinitely (unlike raw "
                    "history). `period` is '5minute', 'hour' (default), 'day', 'week' or 'month'; day, week "
                    "and month periods start at midnight in Home Assistant's configured time zone (the config "
                    "table's time_zone), so for exact UTC boundaries use hourly periods and aggregate. "
                    "Measurements (temperature, power) have mean/min/max; meters (energy, gas, water) have "
                    "state/sum/change, where `change` is the consumption in that period. Find ids in the "
                    "statistic_ids table. Default range: the last 7 days. 'start' and 'end' are reserved "
                    'words: quote them ("start").'
                ),
                doc_md=(
                    "## statistics\n\nLong-term statistics, kept forever: mean/min/max for measurements and "
                    "state/sum/change for meters. `change` per period is the consumption, e.g. daily kWh."
                ),
            ),
            "vgi.result_columns_schema": result_columns(STATISTICS_FIELDS),
        }
        examples = [
            FunctionExample(
                sql=(
                    f'SELECT "start"::DATE AS day, round(change, 2) AS kwh FROM {Q}.statistics('
                    "'sensor.energy_consumption', period := 'day', start_time := now() - INTERVAL 30 DAY) "
                    "ORDER BY day"
                ),
                description="Daily energy consumption over the last 30 days",
            ),
            FunctionExample(
                sql=(
                    f"SELECT statistic_id, min(min) AS low, max(max) AS high FROM {Q}.statistics("
                    "'sensor.*temperature*', period := 'day') GROUP BY statistic_id"
                ),
                description="Lowest and highest reading of every temperature sensor this week",
            ),
        ]

    @classmethod
    def initial_state(cls, params: ProcessParams[StatisticsArgs]) -> ChunkCursor:
        """Resolve the statistic patterns and the time range."""
        args = params.args
        start, end = resolve_range(args.start_time, args.end_time, default_back=dt.timedelta(days=7))
        patterns = parse_patterns(args.statistic_ids)
        if not patterns:
            raise ValueError("statistic_ids is empty: pass a statistic id, a comma-separated list or a glob")
        if has_glob(patterns):
            listed = ws_command(Connection.resolve(params.attach_options), "recorder/list_statistic_ids") or []
            known = [str(s.get("statistic_id")) for s in listed]
            targets = expand_patterns(patterns, known)
        else:
            targets = sorted(set(patterns))
        return ChunkCursor(
            next_us=to_us(start),
            end_us=to_us(end),
            chunk_us=to_us_delta(STAT_CHUNK[args.period]),
            targets=",".join(targets),
        )

    @classmethod
    def process(cls, params: ProcessParams[StatisticsArgs], state: ChunkCursor, out: OutputCollector) -> None:
        """Read chunks until one has rows (or the range ends) and emit it."""
        targets = state.target_list
        if not targets:
            out.finish()
            return
        with websocket(Connection.resolve(params.attach_options)) as ws:
            while (chunk := state.take()) is not None:
                start, end = chunk
                result = ws.command(
                    "recorder/statistics_during_period",
                    start_time=iso(start),
                    end_time=iso(end),
                    statistic_ids=targets,
                    period=params.args.period,
                    types=["change", "last_reset", "max", "mean", "min", "state", "sum"],
                )
                rows = statistics_rows(result or {})
                if rows:
                    out.emit(batch(params.output_schema, rows))
                    return
        out.finish()
