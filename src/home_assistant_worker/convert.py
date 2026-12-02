"""Turn Home Assistant JSON into typed Arrow values."""

from __future__ import annotations

import datetime as dt
import fnmatch
import json
import math
import zoneinfo
from collections.abc import Iterable, Sequence
from typing import Any

import pyarrow as pa

UTC = dt.UTC
TS = pa.timestamp("us", tz="UTC")

# States Home Assistant uses for "no value"; they never parse as numbers.
_NON_VALUES = {"unknown", "unavailable", "none", ""}


def parse_time(value: Any) -> dt.datetime | None:
    """Parse an ISO-8601 string, epoch seconds or epoch milliseconds into an aware UTC datetime.

    Args:
        value: An ISO string, a number of seconds (or milliseconds, if large), or None.

    Returns:
        The instant in UTC, or None when ``value`` is empty or unparseable.

    """
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        seconds = float(value)
        if not math.isfinite(seconds):
            return None
        if abs(seconds) > 1e11:  # milliseconds (statistics endpoints)
            seconds /= 1000.0
        return dt.datetime.fromtimestamp(seconds, tz=UTC)
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def zone(name: str | None) -> dt.tzinfo:
    """Return the named IANA time zone, or UTC when it is missing or unknown."""
    if not name:
        return UTC
    try:
        return zoneinfo.ZoneInfo(name)
    except zoneinfo.ZoneInfoNotFoundError, ValueError:
        return UTC


def parse_date_or_time(value: Any, tz: dt.tzinfo = UTC) -> tuple[dt.datetime | None, bool]:
    """Parse a calendar ``start``/``end`` (``{"dateTime": ...}`` or ``{"date": ...}``).

    Args:
        value: The calendar field.
        tz: Time zone an all-day date belongs to (Home Assistant's own).

    Returns:
        The instant in UTC and whether it was an all-day date.

    """
    if isinstance(value, dict):
        if value.get("dateTime"):
            return parse_time(value["dateTime"]), False
        value = value.get("date")
        if not value:
            return None, False
    if isinstance(value, str) and len(value) == 10:
        day = dt.date.fromisoformat(value)
        return dt.datetime(day.year, day.month, day.day, tzinfo=tz).astimezone(UTC), True
    return parse_time(value), False


def iso(value: dt.datetime) -> str:
    """Render an aware datetime the way Home Assistant expects in URLs."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def as_utc(value: dt.datetime | None) -> dt.datetime | None:
    """Make a DuckDB timestamp argument timezone-aware (naive values are taken as UTC)."""
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def numeric(state: Any) -> float | None:
    """Return the state as a float if it is a finite number, else None."""
    if state is None or isinstance(state, bool):
        return None
    if isinstance(state, int | float):
        return float(state) if math.isfinite(state) else None
    text = str(state).strip()
    if text.lower() in _NON_VALUES:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def to_json(value: Any) -> str | None:
    """Serialize a value as compact JSON text, keeping None as SQL NULL."""
    if value is None:
        return None
    return json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False, default=str)


def str_list(value: Any) -> list[str] | None:
    """Coerce a JSON list (or set-like) into a list of strings."""
    if value is None:
        return None
    if isinstance(value, str):
        return [value]
    return [str(v) for v in value]


def opt_str(value: Any) -> str | None:
    """Stringify a value, keeping None (and empty strings) as NULL."""
    if value is None or value == "":
        return None
    return str(value)


def split_entity_id(entity_id: str) -> tuple[str, str]:
    """Split ``light.kitchen`` into ``("light", "kitchen")``."""
    domain, _, object_id = entity_id.partition(".")
    return domain, object_id


def parse_patterns(spec: str) -> list[str]:
    """Split a comma-separated list of entity ids or glob patterns, dropping blanks."""
    return [p.strip().lower() for p in spec.split(",") if p.strip()]


def has_glob(patterns: Iterable[str]) -> bool:
    """Whether any pattern uses glob syntax (``*``, ``?`` or ``[``)."""
    return any(ch in p for p in patterns for ch in "*?[")


def expand_patterns(patterns: Sequence[str], entity_ids: Iterable[str]) -> list[str]:
    """Return the known entity ids matching any pattern, in sorted order.

    Patterns without glob characters are kept even when unknown, so a removed
    entity's history can still be read.
    """
    known = sorted(set(entity_ids))
    out: set[str] = {p for p in patterns if not has_glob([p])}
    for pattern in patterns:
        if has_glob([pattern]):
            out.update(e for e in known if fnmatch.fnmatchcase(e, pattern))
    return sorted(out)


def batch(schema: pa.Schema, rows: list[dict[str, Any]]) -> pa.RecordBatch:
    """Build a record batch from row dicts, taking only the schema's columns."""
    columns = {f.name: [row.get(f.name) for row in rows] for f in schema}
    return pa.RecordBatch.from_pydict(columns, schema=schema)
