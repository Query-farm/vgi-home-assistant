"""``COPY … TO 'sensor.x' (FORMAT 'home_assistant.statistics')``: import long-term statistics.

Backfills Home Assistant's long-term statistics from any query, typically a utility's
CSV export of hourly meter readings, through the recorder's ``import_statistics``
command. The COPY destination is the statistic id. Rows are collected across batches
(possibly in several worker processes) and imported once, in time order, when the
COPY finishes.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass
from typing import Annotated, Any

import pyarrow as pa
from vgi import Arg
from vgi.copy_to_function import CopyToFunction
from vgi.metadata import FunctionExample
from vgi.table_buffering_function import TableBufferingParams
from vgi.table_function import BindParams

from .client import Connection, websocket
from .convert import UTC, iso, parse_time
from .meta import object_tags

Q = "home_assistant"
MEASURE_COLUMNS = ("mean", "min", "max")
METER_COLUMNS = ("sum", "state", "change")
CHUNK = 1000  # statistics per import command
_ENTITY_ID = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
_EXTERNAL_ID = re.compile(r"^[a-z0-9_]+:[a-z0-9_]+$")
UNIT_CLASSES = {
    "energy": {"Wh", "kWh", "MWh", "GWh", "J", "kJ", "MJ", "GJ", "cal", "kcal", "Mcal", "Gcal"},
    "volume": {"L", "mL", "m³", "ft³", "CCF", "MCF", "gal", "fl. oz."},
    "power": {"W", "kW", "MW", "GW", "mW", "BTU/h"},
    "temperature": {"°C", "°F", "K"},
}


@dataclass(slots=True, frozen=True, kw_only=True)
class ImportOptions:
    """Options for ``COPY … TO '<statistic_id>' (FORMAT 'home_assistant.statistics', …)``."""

    unit: Annotated[
        str,
        Arg(
            "unit", doc="Unit of measurement of the imported values, as Home Assistant writes it. Required.", default=""
        ),
    ] = ""
    name: Annotated[
        str,
        Arg("name", doc="Display name of the statistic. Default: none (Home Assistant shows the id).", default=""),
    ] = ""
    starting_sum: Annotated[
        float,
        Arg(
            "starting_sum",
            doc="With a `change` column only: the running total just before the first row (default 0). Set it "
            "to the existing sum when appending to a statistic that already has data.",
            default=0.0,
        ),
    ] = 0.0


def check_statistic_id(statistic_id: str) -> str:
    """Return the recorder ``source`` for a statistic id, or raise a clear error.

    Args:
        statistic_id: The COPY destination: an entity id (``sensor.grid_energy``) or an external
            statistic id (``utility:grid_import``).

    Returns:
        ``'recorder'`` for an entity id, else the external id's domain.

    Raises:
        ValueError: If the id is neither form.

    """
    if _ENTITY_ID.match(statistic_id):
        return "recorder"
    if _EXTERNAL_ID.match(statistic_id):
        return statistic_id.split(":", 1)[0]
    raise ValueError(
        f"COPY destination {statistic_id!r} is not a statistic id: use an entity id such as 'sensor.grid_energy' "
        "(adds to that sensor's statistics) or an external id such as 'utility:grid_import' (a new statistic), "
        "lower-case letters, digits and underscores only"
    )


def build_import(
    statistic_id: str, rows: list[dict[str, Any]], options: ImportOptions
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Validate rows and build the ``recorder/import_statistics`` metadata and statistics.

    Args:
        statistic_id: The COPY destination.
        rows: Input rows with ``start`` and either measurement columns (mean/min/max) or meter columns
            (sum/state, or change to accumulate into a sum).
        options: The COPY options.

    Returns:
        The metadata object and the statistics list, sorted by start.

    Raises:
        ValueError: On missing or contradictory columns, unaligned or duplicate hours, or a missing unit.

    """
    source = check_statistic_id(statistic_id)
    if not options.unit:
        raise ValueError("the unit option is required, e.g. (FORMAT 'home_assistant.statistics', unit 'kWh')")
    columns = set().union(*(r.keys() for r in rows)) if rows else set()
    if "start" not in columns:
        raise ValueError("the query needs a TIMESTAMPTZ column named start (the beginning of each hour)")
    has_mean = bool(columns & set(MEASURE_COLUMNS))
    has_meter = bool(columns & set(METER_COLUMNS))
    if has_mean == has_meter:
        raise ValueError(
            "give either measurement columns (mean, with optional min and max) or meter columns (sum and/or "
            "state, or change to accumulate hourly amounts into a running sum), not both or neither"
        )
    if "change" in columns and "sum" in columns:
        raise ValueError("give either a sum column or a change column, not both")
    stats: list[dict[str, Any]] = []
    seen: set[dt.datetime] = set()
    for r in rows:
        start = r.get("start")
        when = start if isinstance(start, dt.datetime) else parse_time(start)
        if when is None:
            raise ValueError(f"start is NULL or not a timestamp: {start!r}")
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        when = when.astimezone(UTC)
        if when.minute or when.second or when.microsecond:
            raise ValueError(
                f"start {when.isoformat()} is not at the top of an hour: long-term statistics are hourly, so "
                "aggregate first, e.g. GROUP BY date_trunc('hour', ts)"
            )
        if when in seen:
            raise ValueError(f"two rows have start {when.isoformat()}: give one row per hour")
        seen.add(when)
        item: dict[str, Any] = {"start": when}
        for key in (*MEASURE_COLUMNS, "sum", "state", "change"):
            if r.get(key) is not None:
                item[key] = float(r[key])
        stats.append(item)
    stats.sort(key=lambda s: s["start"])
    if "change" in columns:
        total = options.starting_sum
        for item in stats:
            total += item.pop("change", 0.0)
            item["sum"] = round(total, 6)
    for item in stats:
        item["start"] = iso(item["start"])
    unit_class = next((name for name, units in UNIT_CLASSES.items() if options.unit in units), None)
    metadata = {
        "has_mean": has_mean,
        "mean_type": 1 if has_mean else 0,
        "has_sum": has_meter,
        "name": options.name or None,
        "source": source,
        "statistic_id": statistic_id,
        "unit_of_measurement": options.unit,
        "unit_class": unit_class,
    }
    return metadata, stats


class ImportStatistics(CopyToFunction[ImportOptions]):
    """Import long-term statistics into Home Assistant's recorder."""

    COPY_TO_FORMAT = "statistics"
    COPY_TO_COMMENT = "Import hourly long-term statistics into Home Assistant (needs allow_writes)"

    class Meta:
        """Function metadata surfaced to DuckDB, agents and vgi-lint."""

        name = "import_statistics"
        description = "COPY format that imports hourly long-term statistics into Home Assistant"
        tags = object_tags(
            title="Import Long-Term Statistics",
            category="actions",
            keywords="import statistics, backfill energy, utility data, CSV import, recorder, long-term statistics",
            doc_llm=(
                "A COPY TO format that writes hourly long-term statistics into Home Assistant. Copy a query to "
                "the statistic id with FORMAT 'home_assistant.statistics' and the `unit` option (see the example). "
                "The destination is an entity id (adds to that sensor's statistics) or an external id "
                "'domain:name' (creates a separate statistic you can add to the energy dashboard). The query "
                "needs a `TIMESTAMPTZ` column `start` at the top of each hour, plus either `change` (the amount "
                "used in that hour; accumulated into a running sum from the `starting_sum` option), `sum` and/or "
                "`state` (meter readings), or `mean` with optional `min`/`max` (measurements). Existing hours "
                "are overwritten. Typical use: backfill energy history from a utility's CSV. CHANGES the "
                "recorder database; needs an attachment with allow_writes and an administrator token."
            ),
            doc_md=(
                "## COPY … (FORMAT 'home_assistant.statistics')\n\nBackfill long-term statistics from any "
                "query, for example a utility's CSV of hourly usage, so it appears in the energy dashboard. "
                "**Writes to your recorder database.** Requires `allow_writes`."
            ),
        )
        examples = [
            FunctionExample(
                sql=(
                    "COPY (SELECT TIMESTAMPTZ '2026-02-01 00:00:00+00' + INTERVAL (h) HOUR AS start, "
                    "CASE WHEN h BETWEEN 7 AND 22 THEN 0.6 ELSE 0.2 END AS change FROM range(24) AS t(h)) "
                    "TO 'utility:grid_import' "
                    "(FORMAT 'home_assistant.statistics', unit 'kWh', name 'Utility grid import')"
                ),
                description="Backfill a day of hourly grid import (kWh used per hour) as a new statistic",
            ),
        ]

    @classmethod
    def on_secrets(cls, params: BindParams[ImportOptions]) -> None:
        """Refuse at bind time when writes are disabled or the destination isn't a statistic id."""
        Connection.resolve(params.attach_options).require_writes("COPY … (FORMAT 'statistics')")
        copy_to = params.bind_call.copy_to
        if copy_to is not None:
            check_statistic_id(copy_to.file_path)
        if not params.args.unit:
            raise ValueError("the unit option is required, e.g. (FORMAT 'home_assistant.statistics', unit 'kWh')")

    @classmethod
    def write(
        cls,
        *,
        batch: pa.RecordBatch,
        options: ImportOptions,
        file_path: str,
        params: TableBufferingParams[ImportOptions],
    ) -> None:
        """Stash this batch's rows (as JSON) for the import in ``close``."""
        rows = batch.to_pylist()
        if rows:
            params.storage.state_append(b"rows", b"", json.dumps(rows, default=_json_default).encode())

    @classmethod
    def close(cls, *, options: ImportOptions, file_path: str, params: TableBufferingParams[ImportOptions]) -> int:
        """Import every stashed row in time order; return how many hours were imported."""
        conn = Connection.resolve(params.attach_options)
        conn.require_writes("COPY … (FORMAT 'statistics')")
        rows: list[dict[str, Any]] = []
        for _key, chunk in params.storage.state_log_scan(b"rows", b""):
            rows.extend(json.loads(chunk))
        if not rows:
            return 0
        metadata, stats = build_import(file_path, rows, options)
        with websocket(conn) as ws:
            for i in range(0, len(stats), CHUNK):
                ws.command("recorder/import_statistics", metadata=metadata, stats=stats[i : i + CHUNK])
        return len(stats)


def _json_default(value: Any) -> Any:
    if isinstance(value, dt.datetime):
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    return str(value)
