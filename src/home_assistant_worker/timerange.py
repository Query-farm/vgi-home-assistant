"""Time-range arguments shared by the history-style table functions.

Long ranges are read in chunks, one chunk per ``process`` call, so a year of
history streams to DuckDB batch by batch instead of arriving as one response.
The cursor lives in serializable state, so the HTTP transport (where each
batch can be served by a different process) works too.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

import pyarrow as pa
from vgi_rpc import ArrowSerializableDataclass

from .convert import UTC, as_utc

TIMESTAMPTZ = pa.timestamp("us", tz="UTC")
MAX_RANGE = dt.timedelta(days=366 * 10)


def now() -> dt.datetime:
    """Return the current instant in UTC (patched in tests)."""
    return dt.datetime.now(UTC)


def to_us(value: dt.datetime) -> int:
    """Epoch microseconds of an aware datetime."""
    return int(value.timestamp() * 1_000_000)


def from_us(value: int) -> dt.datetime:
    """Aware UTC datetime from epoch microseconds."""
    return dt.datetime.fromtimestamp(value / 1_000_000, tz=UTC)


def resolve_range(
    start: dt.datetime | None,
    end: dt.datetime | None,
    *,
    default_back: dt.timedelta = dt.timedelta(0),
    default_forward: dt.timedelta = dt.timedelta(0),
) -> tuple[dt.datetime, dt.datetime]:
    """Fill in defaults and validate a ``[start, end)`` range.

    Args:
        start: Requested start, or None for ``now - default_back``.
        end: Requested end, or None for ``now + default_forward`` (or start + default_forward).
        default_back: How far back a missing start goes.
        default_forward: How far ahead a missing end goes.

    Returns:
        The aware UTC start and end.

    Raises:
        ValueError: If end is not after start or the range is too long.

    """
    current = now()
    start_utc = as_utc(start) or (current - default_back)
    if end is not None:
        end_utc = as_utc(end)
        assert end_utc is not None
    elif default_forward:
        end_utc = max(current, start_utc) + default_forward
    else:
        end_utc = current
    if end_utc <= start_utc:
        raise ValueError(f"end_time ({end_utc.isoformat()}) must be after start_time ({start_utc.isoformat()})")
    if end_utc - start_utc > MAX_RANGE:
        raise ValueError("the time range is longer than 10 years; narrow start_time/end_time")
    return start_utc, end_utc


@dataclass(kw_only=True)
class ChunkCursor(ArrowSerializableDataclass):
    """Where a chunked read is: the next chunk start and the end, in epoch microseconds.

    ``targets`` holds the resolved entity or statistic ids, comma-joined. It is
    never a secret.
    """

    next_us: int = 0
    end_us: int = 0
    chunk_us: int = 0
    targets: str = ""
    first: bool = True

    def take(self) -> tuple[dt.datetime, dt.datetime] | None:
        """Return the next ``[start, end)`` chunk and advance, or None when done."""
        if self.next_us >= self.end_us:
            return None
        start = self.next_us
        end = min(start + self.chunk_us, self.end_us)
        self.next_us = end
        return from_us(start), from_us(end)

    @property
    def target_list(self) -> list[str]:
        """The resolved ids as a list."""
        return [t for t in self.targets.split(",") if t]
