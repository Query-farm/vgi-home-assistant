"""``energy_usage()``: the energy dashboard's numbers per period, without knowing any sensor names.

It reads the energy dashboard configuration (``energy/get_prefs``), then the
long-term statistics of every configured flow (and of its cost statistic, when
one is tracked) and labels each row with the flow it belongs to.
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

from .client import Connection, HomeAssistantError, WebSocketClient, websocket
from .convert import TS, batch, iso, numeric, opt_str, parse_time
from .history import _END_DOC, _START_DOC, PERIODS, STAT_CHUNK
from .insights import energy_rows
from .meta import column, object_tags, result_columns
from .timerange import TIMESTAMPTZ, ChunkCursor, resolve_range, to_us

Q = "home_assistant.main"


@dataclass(slots=True, frozen=True, kw_only=True)
class EnergyUsageArgs:
    """Arguments for ``energy_usage``."""

    start_time: Annotated[
        dt.datetime | None,
        Arg("start_time", default=None, arrow_type=TIMESTAMPTZ, doc=_START_DOC.format(default="30 days ago")),
    ]
    end_time: Annotated[dt.datetime | None, Arg("end_time", default=None, arrow_type=TIMESTAMPTZ, doc=_END_DOC)]
    period: Annotated[
        str,
        Arg(
            "period",
            default="day",
            choices=list(PERIODS),
            doc="Aggregation period: '5minute', 'hour', 'day' (default), 'week' or 'month'.",
        ),
    ]


ENERGY_USAGE_FIELDS: list[pa.Field[Any]] = [
    column("start", TS, "Start of the period.", nullable=False),
    column("end", TS, "End of the period."),
    column(
        "source_type",
        pa.string(),
        "'grid', 'solar', 'battery', 'home', 'gas', 'water', 'device' or 'device_water'.",
        nullable=False,
    ),
    column(
        "flow",
        pa.string(),
        "'import', 'export', 'production', 'charge', 'discharge' or 'consumption'.",
        nullable=False,
    ),
    column("statistic_id", pa.string(), "The statistic metering this flow.", nullable=False),
    column("name", pa.string(), "Display name of the source or device, if one was set."),
    column("amount", pa.float64(), "How much flowed during the period, in `unit` (e.g. kWh or m³)."),
    column("unit", pa.string(), "Unit of `amount`, from the statistic."),
    column(
        "cost",
        pa.float64(),
        "Cost during the period (for grid export: compensation earned), in the instance's currency "
        "(config.currency); NULL when costs aren't tracked.",
    ),
]


def _prefs(ws: WebSocketClient) -> list[dict[str, Any]]:
    try:
        return energy_rows(ws.command("energy/get_prefs") or {})
    except HomeAssistantError as err:
        if "not_found" in str(err) or "No prefs" in str(err):
            return []
        raise


def usage_rows(
    flows: list[dict[str, Any]], stats: dict[str, Any], units: dict[str, str | None]
) -> list[dict[str, Any]]:
    """Label statistics with the flow they meter and attach the cost of the same period.

    Args:
        flows: ``energy_sources`` rows.
        stats: A ``recorder/statistics_during_period`` result covering the flows and their cost statistics.
        units: Unit per statistic id.

    Returns:
        ``energy_usage`` rows ordered by start, then dashboard position.

    """
    out: list[dict[str, Any]] = []
    for f in flows:
        costs = {p.get("start"): numeric(p.get("change")) for p in stats.get(f["cost_statistic_id"] or "", []) or []}
        for p in stats.get(f["statistic_id"]) or []:
            out.append(
                {
                    "_position": f["position"],
                    "start": parse_time(p.get("start")),
                    "end": parse_time(p.get("end")),
                    "source_type": f["source_type"],
                    "flow": f["flow"],
                    "statistic_id": f["statistic_id"],
                    "name": f["name"],
                    "amount": numeric(p.get("change")),
                    "unit": units.get(f["statistic_id"]),
                    "cost": costs.get(p.get("start")),
                }
            )
    out.sort(key=lambda r: (r["start"], r.pop("_position")))
    return out


@bind_fixed_schema
@init_single_worker
class EnergyUsage(TableFunctionGenerator[EnergyUsageArgs, ChunkCursor]):
    """Energy dashboard totals per period, labelled by flow."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(ENERGY_USAGE_FIELDS)

    class Meta:
        """Function metadata surfaced to DuckDB, agents and vgi-lint."""

        name = "energy_usage"
        description = "Energy dashboard numbers per period: grid import/export, solar, battery, gas, water, devices"
        tags = {
            **object_tags(
                title="Energy Usage",
                category="history",
                keywords="energy usage, energy dashboard, grid import, export, solar production, battery, gas, "
                "water, kWh, electricity cost, consumption per day, net energy",
                doc_llm=(
                    "The energy dashboard's numbers: for every flow configured in the energy dashboard (see the "
                    "energy_sources table) one row per period with `amount` (e.g. kWh) and, when tracked, "
                    "`cost`. `flow` is 'import' or 'export' (grid), 'production' (solar), 'charge' or "
                    "'discharge' (battery) or 'consumption' (gas, water, individual devices). Use this, not "
                    "statistics(), for questions like 'how much did I import vs export this month', 'how much "
                    "solar did I produce' or 'what did electricity cost': no sensor names needed. Net grid use "
                    "is `sum(amount) FILTER (WHERE flow = 'import') - sum(amount) FILTER (WHERE flow = "
                    "'export')`. Home and device rows measure the same electricity again, so don't add them to "
                    "grid or solar totals. "
                    "`period` defaults to 'day'; day/week/month periods start at midnight in Home Assistant's "
                    "time zone. Default range: the last 30 days. Returns no rows when the energy dashboard "
                    "isn't set up. 'start' and 'end' are reserved words: quote them."
                ),
                doc_md=(
                    "## energy_usage\n\nThe energy dashboard's numbers per period: grid import and export, solar "
                    "production, battery charge and discharge, gas, water and individual devices, with costs "
                    "when Home Assistant tracks them. It finds the sensors from the dashboard configuration, so "
                    "you don't need their names."
                ),
            ),
            "vgi.result_columns_schema": result_columns(ENERGY_USAGE_FIELDS),
        }
        examples = [
            FunctionExample(
                sql=(
                    f"SELECT flow, round(sum(amount), 1) AS kwh, round(sum(cost), 2) AS cost "
                    f"FROM {Q}.energy_usage(start_time := date_trunc('month', now()), period := 'day') "
                    "WHERE source_type = 'grid' GROUP BY flow ORDER BY flow"
                ),
                description="Grid import and export this month, with cost",
            ),
            FunctionExample(
                sql=(
                    f"SELECT \"start\"::DATE AS day, round(sum(amount) FILTER (WHERE flow = 'import') - "
                    f"coalesce(sum(amount) FILTER (WHERE flow = 'export'), 0), 2) AS net_kwh "
                    f"FROM {Q}.energy_usage(period := 'day') WHERE source_type = 'grid' GROUP BY day ORDER BY day"
                ),
                description="Net grid consumption per day over the last 30 days",
            ),
        ]

    @classmethod
    def initial_state(cls, params: ProcessParams[EnergyUsageArgs]) -> ChunkCursor:
        """Resolve the time range; the flows are read again with each chunk."""
        args = params.args
        start, end = resolve_range(args.start_time, args.end_time, default_back=dt.timedelta(days=30))
        return ChunkCursor(
            next_us=to_us(start), end_us=to_us(end), chunk_us=int(STAT_CHUNK[args.period].total_seconds() * 1e6)
        )

    @classmethod
    def process(cls, params: ProcessParams[EnergyUsageArgs], state: ChunkCursor, out: OutputCollector) -> None:
        """Read chunks until one has rows (or the range ends) and emit it."""
        with websocket(Connection.resolve(params.attach_options)) as ws:
            flows = _prefs(ws)
            if not flows:
                out.finish()
                return
            ids = sorted(
                {f["statistic_id"] for f in flows} | {f["cost_statistic_id"] for f in flows if f["cost_statistic_id"]}
            )
            units = {
                str(s.get("statistic_id")): opt_str(
                    s.get("display_unit_of_measurement") or s.get("statistics_unit_of_measurement")
                )
                for s in ws.command("recorder/list_statistic_ids") or []
            }
            while (chunk := state.take()) is not None:
                start, end = chunk
                stats = ws.command(
                    "recorder/statistics_during_period",
                    start_time=iso(start),
                    end_time=iso(end),
                    statistic_ids=ids,
                    period=params.args.period,
                    types=["change"],
                )
                rows = usage_rows(flows, stats or {}, units)
                if rows:
                    out.emit(batch(params.output_schema, rows))
                    return
        out.finish()
