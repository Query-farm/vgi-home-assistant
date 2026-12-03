"""Unit tests for the energy, repairs, traces and statistics-import helpers."""

from __future__ import annotations

import datetime as dt

import pytest

from home_assistant_worker.energy import usage_rows
from home_assistant_worker.insights import energy_rows
from home_assistant_worker.statistics_import import ImportOptions, build_import, check_statistic_id

UTC = dt.UTC


def test_energy_rows_reads_the_2026_11_layout() -> None:
    prefs = {
        "energy_sources": [
            {
                "type": "grid",
                "name": "Main",
                "stat_energy_from": "sensor.import",
                "stat_energy_to": "sensor.export",
                "stat_cost": "sensor.cost",
                "entity_energy_price": None,
                "number_energy_price": None,
                "stat_compensation": None,
                "entity_energy_price_export": "sensor.export_price",
                "number_energy_price_export": None,
            },
            {"type": "grid", "stat_energy_from": "sensor.import2", "stat_energy_to": None},
            {"type": "battery", "stat_energy_from": "sensor.bat_out", "stat_energy_to": "sensor.bat_in"},
            {"type": "home", "stat_energy_to": "sensor.home"},
            {"type": "water", "stat_energy_from": "sensor.water", "number_energy_price": 1.5},
            {"type": "something_new", "stat_energy_from": "sensor.ignored"},
        ],
        "device_consumption": [{"stat_consumption": "sensor.tv", "included_in_stat": "sensor.plugs"}],
        "device_consumption_water": [{"stat_consumption": "sensor.shower", "name": "Shower"}],
    }
    rows = energy_rows(prefs)
    summary = [(r["position"], r["source_type"], r["flow"], r["statistic_id"]) for r in rows]
    assert summary == [
        (1, "grid", "import", "sensor.import"),
        (2, "grid", "export", "sensor.export"),
        (3, "grid", "import", "sensor.import2"),
        (4, "battery", "discharge", "sensor.bat_out"),
        (5, "battery", "charge", "sensor.bat_in"),
        (6, "home", "consumption", "sensor.home"),
        (7, "water", "consumption", "sensor.water"),
        (8, "device", "consumption", "sensor.tv"),
        (9, "device_water", "consumption", "sensor.shower"),
    ]
    assert rows[0]["cost_statistic_id"] == "sensor.cost" and rows[0]["name"] == "Main"
    assert rows[1]["price_entity_id"] == "sensor.export_price" and rows[1]["cost_statistic_id"] is None
    assert rows[6]["fixed_price"] == 1.5
    assert rows[7]["included_in_statistic"] == "sensor.plugs"
    assert rows[8]["name"] == "Shower"


def test_energy_rows_reads_the_legacy_grid_layout() -> None:
    prefs = {
        "energy_sources": [
            {
                "type": "grid",
                "flow_from": [
                    {"stat_energy_from": "sensor.peak", "stat_cost": None, "number_energy_price": 0.3},
                    {"stat_energy_from": "sensor.offpeak", "entity_energy_price": "sensor.price"},
                ],
                "flow_to": [{"stat_energy_to": "sensor.export", "number_energy_price": 0.08}],
            }
        ],
        "device_consumption": [],
    }
    rows = energy_rows(prefs)
    assert [(r["flow"], r["statistic_id"], r["fixed_price"], r["price_entity_id"]) for r in rows] == [
        ("import", "sensor.peak", 0.3, None),
        ("import", "sensor.offpeak", None, "sensor.price"),
        ("export", "sensor.export", 0.08, None),
    ]
    assert energy_rows({}) == []


def test_usage_rows_labels_statistics_and_attaches_costs() -> None:
    flows = energy_rows(
        {
            "energy_sources": [
                {"type": "grid", "stat_energy_from": "s.imp", "stat_energy_to": "s.exp", "stat_cost": "s.cost"}
            ]
        }
    )
    stats = {
        "s.imp": [{"start": 1767225600000, "end": 1767312000000, "change": 10.0}],
        "s.exp": [{"start": 1767225600000, "end": 1767312000000, "change": 2.0}],
        "s.cost": [{"start": 1767225600000, "end": 1767312000000, "change": 2.5}],
    }
    rows = usage_rows(flows, stats, {"s.imp": "kWh", "s.exp": "kWh"})
    assert [(r["flow"], r["amount"], r["unit"], r["cost"]) for r in rows] == [
        ("import", 10.0, "kWh", 2.5),
        ("export", 2.0, "kWh", None),
    ]
    assert rows[0]["start"] == dt.datetime(2026, 1, 1, tzinfo=UTC)


def test_check_statistic_id() -> None:
    assert check_statistic_id("sensor.grid_energy") == "recorder"
    assert check_statistic_id("utility:grid_import") == "utility"
    for bad in ("Sensor.X", "utility:", "no_dot_or_colon", "a.b.c", "utility:grid import"):
        with pytest.raises(ValueError, match="not a statistic id"):
            check_statistic_id(bad)


def _hour(h: int) -> dt.datetime:
    return dt.datetime(2026, 1, 1, h, tzinfo=UTC)


def test_build_import_accumulates_change_in_time_order() -> None:
    rows = [{"start": _hour(2), "change": 1.0}, {"start": _hour(0), "change": 0.5}, {"start": _hour(1), "change": 0.25}]
    metadata, stats = build_import("utility:grid", rows, ImportOptions(unit="kWh", name="Grid", starting_sum=10.0))
    assert metadata == {
        "has_mean": False,
        "mean_type": 0,
        "has_sum": True,
        "name": "Grid",
        "source": "utility",
        "statistic_id": "utility:grid",
        "unit_of_measurement": "kWh",
        "unit_class": "energy",
    }
    assert stats == [
        {"start": "2026-01-01T00:00:00+00:00", "sum": 10.5},
        {"start": "2026-01-01T01:00:00+00:00", "sum": 10.75},
        {"start": "2026-01-01T02:00:00+00:00", "sum": 11.75},
    ]


def test_build_import_measurements_and_iso_starts() -> None:
    rows = [{"start": "2026-01-01T05:00:00+01:00", "mean": 20.0, "min": None, "max": 21.0}]
    metadata, stats = build_import("sensor.attic", rows, ImportOptions(unit="°C"))
    assert metadata["has_mean"] and metadata["mean_type"] == 1 and metadata["source"] == "recorder"
    assert metadata["unit_class"] == "temperature" and metadata["name"] is None
    assert stats == [{"start": "2026-01-01T04:00:00+00:00", "mean": 20.0, "max": 21.0}]
    _, stats = build_import("utility:gas", [{"start": _hour(0), "sum": 3.0, "state": 3.0}], ImportOptions(unit="m³"))
    assert stats == [{"start": "2026-01-01T00:00:00+00:00", "sum": 3.0, "state": 3.0}]


@pytest.mark.parametrize(
    ("rows", "options", "message"),
    [
        ([{"start": _hour(0), "change": 1.0}], ImportOptions(), "unit option is required"),
        ([{"change": 1.0}], ImportOptions(unit="kWh"), "column named start"),
        ([{"start": _hour(0)}], ImportOptions(unit="kWh"), "not both or neither"),
        ([{"start": _hour(0), "mean": 1.0, "sum": 1.0}], ImportOptions(unit="kWh"), "not both or neither"),
        ([{"start": _hour(0), "sum": 1.0, "change": 1.0}], ImportOptions(unit="kWh"), "sum column or a change"),
        ([{"start": None, "change": 1.0}], ImportOptions(unit="kWh"), "NULL or not a timestamp"),
        (
            [{"start": dt.datetime(2026, 1, 1, 0, 30, tzinfo=UTC), "change": 1.0}],
            ImportOptions(unit="kWh"),
            "top of an hour",
        ),
        ([{"start": _hour(0), "change": 1.0}] * 2, ImportOptions(unit="kWh"), "one row per hour"),
    ],
)
def test_build_import_rejects_bad_input(rows: list[dict[str, object]], options: ImportOptions, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        build_import("utility:x", rows, options)
