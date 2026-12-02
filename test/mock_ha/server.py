"""An offline mock of the Home Assistant REST and WebSocket APIs, for tests.

Run it: ``python test/mock_ha/server.py`` prints ``PORT:<n>`` once listening.

Environment:
    MOCK_HA_TOKEN   bearer token to accept (default ``test-token``)
    MOCK_HA_FLAKY   ``1`` = every GET path answers 429 + Retry-After once first

Response shapes follow Home Assistant 2026.11. History and statistics are
generated from the absolute hour, so any time window is deterministic: the
outside temperature changes at the top of every hour, the kitchen light
toggles every 6 hours and the energy meter grows every hour.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import math
import os
import re
import sys
from typing import Any

from aiohttp import WSMsgType, web

TOKEN = os.environ.get("MOCK_HA_TOKEN", "test-token")
FLAKY = os.environ.get("MOCK_HA_FLAKY") == "1"
UTC = dt.UTC
HOUR = 3600.0
# Recorded data begins here; nothing exists before it.
DATA_ORIGIN = dt.datetime(2026, 1, 1, tzinfo=UTC).timestamp()
FIXED = "2026-01-01T00:00:00+00:00"
CTX = {"id": "01JCTX00000000000000000000", "parent_id": None, "user_id": None}


def iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, tz=UTC).isoformat()


def parse(value: str) -> float:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


# ------------------------------------------------------------------ fixtures


def temperature_at(hour_index: int) -> float:
    return round(10 + 5 * math.sin(2 * math.pi * (hour_index % 24) / 24), 1)


def light_on_at(hour_index: int) -> bool:
    return (hour_index // 6) % 2 == 0


def energy_change(hour_index: int) -> float:
    return round(0.5 + (hour_index % 24) / 48, 3)


def _state(entity_id: str, state: str, attributes: dict[str, Any], changed: str = FIXED) -> dict[str, Any]:
    return {
        "entity_id": entity_id,
        "state": state,
        "attributes": attributes,
        "last_changed": changed,
        "last_reported": changed,
        "last_updated": changed,
        "context": CTX,
    }


STATES: dict[str, dict[str, Any]] = {
    s["entity_id"]: s
    for s in [
        _state(
            "light.kitchen_lights",
            "on",
            {"brightness": 180, "color_mode": "brightness", "friendly_name": "Kitchen Lights"},
        ),
        _state("light.living_room_lamp", "off", {"brightness": None, "friendly_name": "Living Room Lamp"}),
        _state("light.porch", "unavailable", {"friendly_name": "Porch Light"}),
        _state(
            "sensor.outside_temperature",
            "12.5",
            {
                "unit_of_measurement": "°C",
                "device_class": "temperature",
                "state_class": "measurement",
                "friendly_name": "Outside Temperature",
            },
        ),
        _state(
            "sensor.living_room_temperature",
            "21.3",
            {
                "unit_of_measurement": "°C",
                "device_class": "temperature",
                "state_class": "measurement",
                "friendly_name": "Living Room Temperature",
            },
        ),
        _state(
            "sensor.energy_consumption",
            "1234.5",
            {
                "unit_of_measurement": "kWh",
                "device_class": "energy",
                "state_class": "total_increasing",
                "friendly_name": "Energy Consumption",
            },
        ),
        _state(
            "sensor.motion_battery",
            "15",
            {"unit_of_measurement": "%", "device_class": "battery", "friendly_name": "Motion Sensor Battery"},
        ),
        _state(
            "sensor.phone_battery",
            "unknown",
            {"unit_of_measurement": "%", "device_class": "battery", "friendly_name": "Phone Battery"},
        ),
        _state("binary_sensor.hallway_motion", "off", {"device_class": "motion", "friendly_name": "Hallway Motion"}),
        _state("switch.coffee_maker", "off", {"friendly_name": "Coffee Maker"}),
        _state(
            "climate.thermostat",
            "heat",
            {
                "temperature": 20.5,
                "current_temperature": 21.3,
                "hvac_modes": ["off", "heat"],
                "friendly_name": "Thermostat",
            },
        ),
        _state("sun.sun", "above_horizon", {"elevation": 23.4, "rising": False, "friendly_name": "Sun"}),
        _state("calendar.personal", "off", {"friendly_name": "Personal"}),
        _state("weather.home", "sunny", {"temperature": 12.5, "friendly_name": "Home"}),
        _state("automation.motion_light", "on", {"last_triggered": FIXED, "friendly_name": "Motion Light"}),
        _state("person.ada", "home", {"friendly_name": "Ada"}),
    ]
}


def _entity(
    entity_id: str, platform: str, device_id: str | None, area_id: str | None = None, **extra: Any
) -> dict[str, Any]:
    return {
        "area_id": area_id,
        "categories": {},
        "config_entry_id": extra.pop("config_entry_id", None),
        "config_subentry_id": None,
        "created_at": 1767225600.0,
        "device_id": device_id,
        "disabled_by": None,
        "entity_category": None,
        "entity_id": entity_id,
        "has_entity_name": True,
        "hidden_by": None,
        "icon": None,
        "id": f"reg-{entity_id}",
        "labels": [],
        "modified_at": 1767225600.0,
        "name": None,
        "options": {},
        "original_name": None,
        "platform": platform,
        "translation_key": None,
        "unique_id": f"uid-{entity_id}",
        **extra,
    }


ENTITY_REGISTRY = [
    _entity("light.kitchen_lights", "hue", "dev-hue-kitchen", config_entry_id="entry-hue", labels=["energy_hog"]),
    _entity("light.living_room_lamp", "hue", "dev-hue-lamp", config_entry_id="entry-hue"),
    _entity("light.porch", "zha", "dev-porch", area_id="garden", config_entry_id="entry-zha"),
    _entity("sensor.living_room_temperature", "zha", "dev-motion", area_id="living_room", config_entry_id="entry-zha"),
    _entity("sensor.motion_battery", "zha", "dev-motion", entity_category="diagnostic", config_entry_id="entry-zha"),
    _entity("binary_sensor.hallway_motion", "zha", "dev-motion", area_id="hallway", config_entry_id="entry-zha"),
    _entity("switch.coffee_maker", "shelly", "dev-plug", config_entry_id="entry-shelly", labels=["energy_hog"]),
    _entity("sensor.energy_consumption", "shelly", "dev-plug", config_entry_id="entry-shelly", name="Grid Energy"),
    _entity("sensor.outside_temperature", "met", None, config_entry_id="entry-met"),
    _entity("weather.home", "met", None, config_entry_id="entry-met"),
    _entity("sensor.old_sensor", "zha", "dev-motion", disabled_by="user", config_entry_id="entry-zha"),
]


def _device(
    device_id: str, name: str, manufacturer: str, model: str, area_id: str | None, **extra: Any
) -> dict[str, Any]:
    return {
        "area_id": area_id,
        "configuration_url": None,
        "config_entries": [extra.pop("entry", "entry-zha")],
        "connections": [["mac", f"00:11:22:33:44:{abs(hash(device_id)) % 90 + 10}"]],
        "created_at": 1767225600.0,
        "disabled_by": None,
        "entry_type": None,
        "hw_version": None,
        "id": device_id,
        "identifiers": [["zha", device_id]],
        "labels": [],
        "manufacturer": manufacturer,
        "model": model,
        "model_id": None,
        "modified_at": 1767225600.0,
        "name_by_user": None,
        "name": name,
        "primary_config_entry": None,
        "serial_number": None,
        "sw_version": "1.0.0",
        "via_device_id": None,
        **extra,
    }


DEVICE_REGISTRY = [
    _device(
        "dev-hue-kitchen",
        "Hue Kitchen",
        "Signify",
        "LCT015",
        "kitchen",
        entry="entry-hue",
        name_by_user="Kitchen Ceiling",
        via_device_id="dev-hue-bridge",
    ),
    _device(
        "dev-hue-lamp",
        "Hue Lamp",
        "Signify",
        "LWA001",
        "living_room",
        entry="entry-hue",
        via_device_id="dev-hue-bridge",
    ),
    _device("dev-hue-bridge", "Hue Bridge", "Signify", "BSB002", None, entry="entry-hue"),
    _device("dev-porch", "Porch Bulb", "IKEA", "TRADFRI bulb", "garden"),
    _device("dev-motion", "Motion Sensor", "Aqara", "RTCGQ11LM", "living_room"),
    _device("dev-plug", "Coffee Plug", "Shelly", "Plug S", "kitchen", entry="entry-shelly"),
]

AREA_REGISTRY = [
    {
        "aliases": ["cooking"],
        "area_id": "kitchen",
        "floor_id": "ground",
        "humidity_entity_id": None,
        "icon": "mdi:stove",
        "labels": [],
        "name": "Kitchen",
        "picture": None,
        "temperature_entity_id": None,
        "created_at": 1767225600.0,
        "modified_at": 1767225600.0,
    },
    {
        "aliases": [],
        "area_id": "living_room",
        "floor_id": "ground",
        "humidity_entity_id": None,
        "icon": "mdi:sofa",
        "labels": [],
        "name": "Living Room",
        "picture": None,
        "temperature_entity_id": "sensor.living_room_temperature",
        "created_at": 1767225600.0,
        "modified_at": 1767225600.0,
    },
    {
        "aliases": [],
        "area_id": "hallway",
        "floor_id": "first",
        "humidity_entity_id": None,
        "icon": None,
        "labels": [],
        "name": "Hallway",
        "picture": None,
        "temperature_entity_id": None,
        "created_at": 1767225600.0,
        "modified_at": 1767225600.0,
    },
    {
        "aliases": [],
        "area_id": "garden",
        "floor_id": None,
        "humidity_entity_id": None,
        "icon": "mdi:flower",
        "labels": ["outdoor"],
        "name": "Garden",
        "picture": None,
        "temperature_entity_id": None,
        "created_at": 1767225600.0,
        "modified_at": 1767225600.0,
    },
]

FLOOR_REGISTRY = [
    {
        "aliases": [],
        "created_at": 1767225600.0,
        "floor_id": "ground",
        "icon": "mdi:home-floor-0",
        "level": 0,
        "modified_at": 1767225600.0,
        "name": "Ground Floor",
    },
    {
        "aliases": ["upstairs"],
        "created_at": 1767225600.0,
        "floor_id": "first",
        "icon": "mdi:home-floor-1",
        "level": 1,
        "modified_at": 1767225600.0,
        "name": "First Floor",
    },
]

LABEL_REGISTRY = [
    {
        "color": "red",
        "created_at": 1767225600.0,
        "description": "Uses a lot of power",
        "icon": "mdi:flash",
        "label_id": "energy_hog",
        "name": "Energy hog",
        "modified_at": 1767225600.0,
    },
    {
        "color": "green",
        "created_at": 1767225600.0,
        "description": None,
        "icon": None,
        "label_id": "outdoor",
        "name": "Outdoor",
        "modified_at": 1767225600.0,
    },
]


def _entry(entry_id: str, domain: str, title: str, state: str = "loaded", reason: str | None = None) -> dict[str, Any]:
    return {
        "created_at": 1767225600.0,
        "entry_id": entry_id,
        "domain": domain,
        "modified_at": 1767225600.0,
        "title": title,
        "source": "user",
        "state": state,
        "supports_options": True,
        "supports_remove_device": False,
        "supports_unload": True,
        "supports_reconfigure": False,
        "supported_subentry_types": {},
        "pref_disable_new_entities": False,
        "pref_disable_polling": False,
        "disabled_by": None,
        "reason": reason,
        "error_reason_translation_domain": None,
        "error_reason_translation_key": None,
        "error_reason_translation_placeholders": None,
        "num_subentries": 0,
    }


CONFIG_ENTRIES = [
    _entry("entry-hue", "hue", "Philips Hue"),
    _entry("entry-zha", "zha", "Zigbee"),
    _entry("entry-shelly", "shelly", "Coffee Plug"),
    _entry("entry-met", "met", "Home"),
    _entry("entry-broken", "nest", "Nest", state="setup_retry", reason="Unable to connect"),
]

STATISTIC_IDS = [
    {
        "statistic_id": "sensor.outside_temperature",
        "display_unit_of_measurement": "°C",
        "has_mean": True,
        "mean_type": 1,
        "has_sum": False,
        "name": None,
        "source": "recorder",
        "statistics_unit_of_measurement": "°C",
        "unit_class": "temperature",
    },
    {
        "statistic_id": "sensor.living_room_temperature",
        "display_unit_of_measurement": "°C",
        "has_mean": True,
        "mean_type": 1,
        "has_sum": False,
        "name": None,
        "source": "recorder",
        "statistics_unit_of_measurement": "°C",
        "unit_class": "temperature",
    },
    {
        "statistic_id": "sensor.energy_consumption",
        "display_unit_of_measurement": "kWh",
        "has_mean": False,
        "mean_type": 0,
        "has_sum": True,
        "name": None,
        "source": "recorder",
        "statistics_unit_of_measurement": "kWh",
        "unit_class": "energy",
    },
]

SERVICES = [
    {
        "domain": "light",
        "services": {
            "turn_on": {
                "name": "Turn on",
                "description": "Turns on one or more lights.",
                "fields": {
                    "brightness_pct": {"selector": {"number": {"min": 0, "max": 100}}},
                    "transition": {"selector": {"number": {}}},
                },
                "target": {"entity": [{"domain": ["light"]}]},
            },
            "turn_off": {
                "name": "Turn off",
                "description": "Turns off one or more lights.",
                "fields": {"transition": {"selector": {"number": {}}}},
                "target": {"entity": [{"domain": ["light"]}]},
            },
            "toggle": {
                "name": "Toggle",
                "description": "Toggles one or more lights.",
                "fields": {},
                "target": {"entity": [{"domain": ["light"]}]},
            },
        },
    },
    {
        "domain": "switch",
        "services": {
            "turn_on": {
                "name": "Turn on",
                "description": "Turns a switch on.",
                "fields": {},
                "target": {"entity": [{"domain": ["switch"]}]},
            },
            "turn_off": {
                "name": "Turn off",
                "description": "Turns a switch off.",
                "fields": {},
                "target": {"entity": [{"domain": ["switch"]}]},
            },
        },
    },
    {
        "domain": "weather",
        "services": {
            "get_forecasts": {
                "name": "Get forecasts",
                "description": "Get weather forecasts.",
                "fields": {"type": {"required": True, "selector": {"select": {"options": ["daily", "hourly"]}}}},
                "target": {"entity": [{"domain": ["weather"]}]},
                "response": {"optional": False},
            },
        },
    },
    {
        "domain": "homeassistant",
        "services": {
            "check_config": {"name": "Check configuration", "description": "Checks the configuration.", "fields": {}},
            "update_entity": {"fields": {"entity_id": {"required": True}}, "response": {"optional": True}},
        },
    },
]

CONFIG = {
    "allowlist_external_dirs": [],
    "allowlist_external_urls": [],
    "components": ["api", "history", "hue", "light", "met", "recorder", "sensor", "shelly", "zha", "light.hue"],
    "config_dir": "/config",
    "config_source": "storage",
    "country": "NL",
    "currency": "EUR",
    "debug": False,
    "elevation": 3,
    "external_url": None,
    "internal_url": "http://homeassistant.local:8123",
    "language": "en",
    "latitude": 52.37,
    "location_name": "Mock Home",
    "longitude": 4.89,
    "radius": 100,
    "recovery_mode": False,
    "safe_mode": False,
    "state": "RUNNING",
    "time_zone": "Europe/Amsterdam",
    "unit_system": {
        "length": "km",
        "accumulated_precipitation": "mm",
        "area": "m²",
        "mass": "g",
        "pressure": "Pa",
        "temperature": "°C",
        "volume": "L",
        "wind_speed": "m/s",
    },
    "version": "2026.11.3",
    "whitelist_external_dirs": [],
}

CALENDAR_EVENTS = [
    {
        "summary": "Dentist",
        "start": {"dateTime": "2026-03-10T09:00:00+01:00"},
        "end": {"dateTime": "2026-03-10T10:00:00+01:00"},
        "description": "Bring insurance card",
        "location": "Main St 1",
        "uid": "evt-1",
        "recurrence_id": None,
        "rrule": None,
    },
    {
        "summary": "Holiday",
        "start": {"date": "2026-03-12"},
        "end": {"date": "2026-03-14"},
        "description": None,
        "location": None,
        "uid": "evt-2",
        "recurrence_id": None,
        "rrule": None,
    },
    {
        "summary": "Standup",
        "start": {"dateTime": "2026-03-11T08:30:00+00:00"},
        "end": {"dateTime": "2026-03-11T08:45:00+00:00"},
        "description": None,
        "location": None,
        "uid": "evt-3",
        "recurrence_id": "20260311",
        "rrule": "FREQ=DAILY",
    },
]

ERROR_LOG = (
    "2026-01-01 00:00:01.000 INFO (MainThread) [homeassistant.setup] Setting up hue\n"
    "2026-01-01 00:00:02.000 ERROR (MainThread) [homeassistant.components.nest] Unable to connect\n"
    "Traceback (most recent call last):\n"
    '  File "/usr/src/homeassistant/components/nest/__init__.py", line 42, in async_setup_entry\n'
    "TimeoutError\n"
    # Home Assistant 2026.x writes the UTC offset; older versions wrote local time without one.
    "2026-01-01 00:00:03.000+01:00 WARNING (MainThread) [homeassistant.loader] Custom integration found\n"
)

# ---------------------------------------------------------- generated history


def hours_between(start: float, end: float) -> range:
    first = max(math.ceil(start / HOUR), math.ceil(DATA_ORIGIN / HOUR))
    return range(first, math.ceil(end / HOUR))


def history_for(entity_id: str, start: float, end: float, include_start: bool, attrs: bool) -> list[dict[str, Any]]:
    """Compressed states (``s``/``a``/``lu``/``lc``) as history/history_during_period returns them."""
    points: list[tuple[float, str]] = []
    if entity_id == "sensor.outside_temperature":
        points = [(h * HOUR, str(temperature_at(h))) for h in hours_between(start, end)]
        current = lambda t: str(temperature_at(int(t // HOUR)))  # noqa: E731
    elif entity_id == "light.kitchen_lights":
        points = [(h * HOUR, "on" if light_on_at(h) else "off") for h in hours_between(start, end) if h % 6 == 0]
        current = lambda t: "on" if light_on_at(int(t // HOUR)) else "off"  # noqa: E731
    else:
        return []
    out: list[dict[str, Any]] = []
    if include_start and start >= DATA_ORIGIN and (not points or points[0][0] > start):
        out.append({"s": current(start), "lu": start})
    out.extend({"s": s, "lu": t} for t, s in points)
    if attrs:
        base = STATES[entity_id]["attributes"]
        for item in out:
            item["a"] = base
    return out


def statistics_for(statistic_id: str, start: float, end: float, period: str) -> list[dict[str, Any]]:
    hourly: list[dict[str, Any]] = []
    for h in hours_between(start, end):
        t = h * HOUR
        if statistic_id == "sensor.outside_temperature":
            temp = temperature_at(h)
            hourly.append({"start": t, "end": t + HOUR, "mean": temp, "min": temp - 0.5, "max": temp + 0.5})
        elif statistic_id == "sensor.energy_consumption":
            change = energy_change(h)
            total = round(sum(energy_change(i) for i in range(int(DATA_ORIGIN // HOUR), h + 1)), 3)
            hourly.append(
                {"start": t, "end": t + HOUR, "state": total, "sum": total, "change": change, "last_reset": None}
            )
    if period in ("hour", "5minute"):
        groups = [[row] for row in hourly]
    else:
        keyed: dict[Any, list[dict[str, Any]]] = {}
        for row in hourly:
            day = dt.datetime.fromtimestamp(row["start"], tz=UTC).date()
            key = {"day": day, "week": day - dt.timedelta(days=day.weekday()), "month": day.replace(day=1)}[period]
            keyed.setdefault(key, []).append(row)
        groups = list(keyed.values())
    out = []
    for rows in groups:
        first, last = rows[0], rows[-1]
        item: dict[str, Any] = {"start": first["start"] * 1000, "end": last["end"] * 1000}
        if "mean" in first:
            item.update(
                mean=round(sum(r["mean"] for r in rows) / len(rows), 3),
                min=min(r["min"] for r in rows),
                max=max(r["max"] for r in rows),
            )
        else:
            item.update(
                state=last["state"], sum=last["sum"], change=round(sum(r["change"] for r in rows), 3), last_reset=None
            )
        out.append(item)
    return out


def logbook_for(start: float, end: float, entity_ids: list[str] | None) -> list[dict[str, Any]]:
    entries = []
    if not entity_ids or "light.kitchen_lights" in entity_ids:
        for h in hours_between(start, end):
            if h % 6 == 0:
                on = light_on_at(h)
                entry = {
                    "when": iso(h * HOUR),
                    "name": "Kitchen Lights",
                    "message": f"turned {'on' if on else 'off'}",
                    "entity_id": "light.kitchen_lights",
                    "state": "on" if on else "off",
                    "domain": "light",
                    "context_id": f"ctx-{h}",
                }
                if on:
                    entry.update(
                        context_event_type="automation_triggered",
                        context_domain="automation",
                        context_entity_id="automation.motion_light",
                        context_name="Motion Light",
                        context_message="triggered by state of binary_sensor.hallway_motion",
                    )
                else:
                    entry.update(
                        context_event_type="call_service",
                        context_domain="light",
                        context_service="turn_off",
                        context_user_id="user-ada",
                    )
                entries.append(entry)
    return entries


# ------------------------------------------------------------------- REST app

_seen_429: set[str] = set()


@web.middleware
async def auth_and_flaky(request: web.Request, handler: Any) -> web.StreamResponse:
    if request.path == "/api/websocket":
        return await handler(request)
    if request.headers.get("Authorization") != f"Bearer {TOKEN}":
        return web.Response(status=401, text="401: Unauthorized")
    if FLAKY and request.method == "GET" and request.path_qs not in _seen_429:
        _seen_429.add(request.path_qs)
        return web.json_response({"message": "Too many requests"}, status=429, headers={"Retry-After": "0"})
    return await handler(request)


def bad(message: str, status: int = 400) -> web.Response:
    return web.json_response({"message": message}, status=status)


async def api_root(request: web.Request) -> web.Response:
    return web.json_response({"message": "API running."})


async def api_config(request: web.Request) -> web.Response:
    return web.json_response(CONFIG)


async def api_states(request: web.Request) -> web.Response:
    return web.json_response(list(STATES.values()))


async def api_state(request: web.Request) -> web.Response:
    state = STATES.get(request.match_info["entity_id"])
    return web.json_response(state) if state else bad("Entity not found.", 404)


async def api_services(request: web.Request) -> web.Response:
    return web.json_response(SERVICES)


async def api_events(request: web.Request) -> web.Response:
    return web.json_response(
        [{"event": "state_changed", "listener_count": 12}, {"event": "call_service", "listener_count": 3}]
    )


async def api_calendars(request: web.Request) -> web.Response:
    return web.json_response([{"entity_id": "calendar.personal", "name": "Personal"}])


async def api_calendar(request: web.Request) -> web.Response:
    if request.match_info["entity_id"] != "calendar.personal":
        return bad("Entity not found", 400)
    try:
        start, end = parse(request.query["start"]), parse(request.query["end"])
    except KeyError, ValueError:
        return bad("Start and end are required")
    out = []
    # A daily stand-up from June 2026 on, so "upcoming events" queries always find something.
    day = max(dt.datetime.fromtimestamp(start, tz=UTC).date(), dt.date(2026, 6, 1))
    while (begin := dt.datetime(day.year, day.month, day.day, 8, 30, tzinfo=UTC)).timestamp() < end:
        if begin.timestamp() + 900 > start:
            out.append(
                {
                    "summary": "Daily standup",
                    "start": {"dateTime": begin.isoformat()},
                    "end": {"dateTime": (begin + dt.timedelta(minutes=15)).isoformat()},
                    "description": None,
                    "location": None,
                    "uid": "evt-daily",
                    "recurrence_id": day.strftime("%Y%m%d"),
                    "rrule": "FREQ=DAILY",
                }
            )
        day += dt.timedelta(days=1)
    for e in CALENDAR_EVENTS:
        s = e["start"].get("dateTime") or e["start"]["date"] + "T00:00:00+00:00"
        f = e["end"].get("dateTime") or e["end"]["date"] + "T00:00:00+00:00"
        if parse(s) < end and parse(f) > start:
            out.append(e)
    return web.json_response(out)


async def api_logbook(request: web.Request) -> web.Response:
    start = parse(request.match_info["start"])
    end = parse(request.query["end_time"]) if "end_time" in request.query else start + 86400
    entity = request.query.get("entity")
    return web.json_response(logbook_for(start, end, entity.split(",") if entity else None))


async def api_history(request: web.Request) -> web.Response:
    ids = request.query.get("filter_entity_id")
    if not ids:
        return bad("filter_entity_id is missing")
    start = parse(request.match_info["start"])
    end = parse(request.query["end_time"]) if "end_time" in request.query else start + 86400
    result = []
    for entity_id in ids.split(","):
        rows = history_for(entity_id, start, end, True, True)
        if rows:
            result.append(
                [
                    {
                        "entity_id": entity_id,
                        "state": r["s"],
                        "attributes": r.get("a", {}),
                        "last_changed": iso(r["lu"]),
                        "last_updated": iso(r["lu"]),
                    }
                    for r in rows
                ]
            )
    return web.json_response(result)


async def api_error_log(request: web.Request) -> web.Response:
    return web.Response(text=ERROR_LOG, content_type="text/plain")


_TEMPLATE_STATES = re.compile(r"\{\{\s*states\('([^']+)'\)\s*\}\}")
_TEMPLATE_ATTR = re.compile(r"\{\{\s*state_attr\('([^']+)',\s*'([^']+)'\)\s*\}\}")
_TEMPLATE_AREA = re.compile(r"""\{\{\s*area_name\(["']([^"']+)["']\)\s*\}\}""")


async def api_template(request: web.Request) -> web.Response:
    """A toy renderer: states(), state_attr(), area_name() and literal text; 'fail' raises."""
    body = await request.json()
    text = str(body.get("template", ""))
    if "fail" in text:
        return bad("Error rendering template: TemplateSyntaxError: unexpected 'fail'")

    def area_of(entity_id: str) -> str:
        ent = next((e for e in ENTITY_REGISTRY if e["entity_id"] == entity_id), None)
        area = ent and (
            ent["area_id"] or next((d["area_id"] for d in DEVICE_REGISTRY if d["id"] == ent["device_id"]), None)
        )
        return next((a["name"] for a in AREA_REGISTRY if a["area_id"] == area), "None")

    text = _TEMPLATE_STATES.sub(lambda m: STATES.get(m.group(1), {}).get("state", "unknown"), text)
    text = _TEMPLATE_ATTR.sub(lambda m: str(STATES.get(m.group(1), {}).get("attributes", {}).get(m.group(2))), text)
    text = _TEMPLATE_AREA.sub(lambda m: area_of(m.group(1)), text)
    return web.Response(text=text, content_type="text/plain")


SERVICE_CALLS: list[dict[str, Any]] = []


async def api_call_service(request: web.Request) -> web.Response:
    domain, service = request.match_info["domain"], request.match_info["service"]
    known = {(g["domain"], s) for g in SERVICES for s in g["services"]}
    if (domain, service) not in known:
        return web.Response(status=400, text="400: Bad Request")  # what Home Assistant 2026.11 sends
    data = await request.json() if request.can_read_body else {}
    SERVICE_CALLS.append({"domain": domain, "service": service, "data": data})
    targets = data.get("entity_id") or []
    targets = [targets] if isinstance(targets, str) else targets
    changed = []
    for entity_id in targets:
        state = STATES.get(entity_id)
        if state is None or not entity_id.startswith(f"{domain}."):
            continue
        new = {"turn_on": "on", "turn_off": "off"}.get(service)
        if service == "toggle":
            new = "off" if state["state"] == "on" else "on"
        now = iso(dt.datetime.now(UTC).timestamp())
        attrs_changed = False
        if service == "turn_on" and "brightness_pct" in data:
            brightness = round(float(data["brightness_pct"]) * 255 / 100)
            attrs_changed = state["attributes"].get("brightness") != brightness
            state["attributes"] = {**state["attributes"], "brightness": brightness}
        if new and new != state["state"]:
            state["state"] = new
            state["last_changed"] = now
        if (new and state["last_changed"] == now) or attrs_changed:
            state["last_updated"] = now
            changed.append(state)
    if "return_response" in request.query:
        response: Any = None
        if domain == "weather":
            response = {"weather.home": {"forecast": [{"datetime": "2026-01-02T00:00:00+00:00", "temperature": 11.0}]}}
        return web.json_response({"changed_states": changed, "service_response": response})
    return web.json_response(changed)


async def api_fire_event(request: web.Request) -> web.Response:
    return web.json_response({"message": f"Event {request.match_info['event_type']} fired."})


async def api_service_calls(request: web.Request) -> web.Response:
    """Test hook (not a real endpoint): what call_service sent."""
    return web.json_response(SERVICE_CALLS)


# ---------------------------------------------------------------- WebSocket


async def websocket(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(max_msg_size=0)
    await ws.prepare(request)
    await ws.send_json({"type": "auth_required", "ha_version": CONFIG["version"]})
    msg = await ws.receive()
    if msg.type != WSMsgType.TEXT or json.loads(msg.data).get("access_token") != TOKEN:
        await ws.send_json({"type": "auth_invalid", "message": "Invalid access token or password"})
        await ws.close()
        return ws
    await ws.send_json({"type": "auth_ok", "ha_version": CONFIG["version"]})
    tasks: list[asyncio.Task[None]] = []
    async for msg in ws:
        if msg.type != WSMsgType.TEXT:
            break
        cmd = json.loads(msg.data)
        msg_id, kind = cmd.get("id"), cmd.get("type")

        async def ok(result: Any, msg_id: Any = msg_id) -> None:
            await ws.send_json({"id": msg_id, "type": "result", "success": True, "result": result})

        if kind == "config/entity_registry/list":
            await ok(ENTITY_REGISTRY)
        elif kind == "config/device_registry/list":
            await ok(DEVICE_REGISTRY)
        elif kind == "config/area_registry/list":
            await ok(AREA_REGISTRY)
        elif kind == "config/floor_registry/list":
            await ok(FLOOR_REGISTRY)
        elif kind == "config/label_registry/list":
            await ok(LABEL_REGISTRY)
        elif kind == "config_entries/get":
            await ok(CONFIG_ENTRIES)
        elif kind == "recorder/list_statistic_ids":
            await ok(STATISTIC_IDS)
        elif kind == "get_states":
            await ok(list(STATES.values()))
        elif kind == "history/history_during_period":
            start = parse(cmd["start_time"])
            end = parse(cmd["end_time"]) if cmd.get("end_time") else dt.datetime.now(UTC).timestamp()
            attrs = not cmd.get("no_attributes") and not cmd.get("minimal_response")
            result = {}
            for entity_id in cmd["entity_ids"]:
                rows = history_for(entity_id, start, end, bool(cmd.get("include_start_time_state", True)), attrs)
                if rows:
                    result[entity_id] = rows
            await ok(result)
        elif kind == "recorder/statistics_during_period":
            start = parse(cmd["start_time"])
            end = parse(cmd["end_time"]) if cmd.get("end_time") else dt.datetime.now(UTC).timestamp()
            result = {}
            for sid in cmd["statistic_ids"]:
                rows = statistics_for(sid, start, end, cmd.get("period", "hour"))
                if rows:
                    result[sid] = rows
            await ok(result)
        elif kind == "subscribe_events":
            await ok(None)
            event_type = cmd.get("event_type")

            async def emit(msg_id: Any = msg_id, event_type: Any = event_type) -> None:
                for i in range(5):
                    await asyncio.sleep(0.02)
                    etype = "state_changed" if i % 2 == 0 else "call_service"
                    if event_type and etype != event_type:
                        continue
                    data: dict[str, Any] = (
                        {
                            "entity_id": "sensor.outside_temperature",
                            "old_state": {"state": str(10 + i)},
                            "new_state": {"state": str(11 + i)},
                        }
                        if etype == "state_changed"
                        else {"domain": "light", "service": "turn_on"}
                    )
                    await ws.send_json(
                        {
                            "id": msg_id,
                            "type": "event",
                            "event": {
                                "event_type": etype,
                                "data": data,
                                "origin": "LOCAL",
                                "time_fired": iso(DATA_ORIGIN + i),
                                "context": CTX,
                            },
                        }
                    )

            tasks.append(asyncio.create_task(emit()))
        else:
            await ws.send_json(
                {
                    "id": msg_id,
                    "type": "result",
                    "success": False,
                    "error": {"code": "unknown_command", "message": "Unknown command."},
                }
            )
    for task in tasks:
        task.cancel()
    return ws


def make_app() -> web.Application:
    app = web.Application(middlewares=[auth_and_flaky])
    app.router.add_get("/api/", api_root)
    app.router.add_get("/api/config", api_config)
    app.router.add_get("/api/states", api_states)
    app.router.add_get("/api/states/{entity_id}", api_state)
    app.router.add_get("/api/services", api_services)
    app.router.add_get("/api/events", api_events)
    app.router.add_get("/api/calendars", api_calendars)
    app.router.add_get("/api/calendars/{entity_id}", api_calendar)
    app.router.add_get("/api/logbook/{start}", api_logbook)
    app.router.add_get("/api/history/period/{start}", api_history)
    app.router.add_get("/api/error_log", api_error_log)
    app.router.add_post("/api/template", api_template)
    app.router.add_post("/api/services/{domain}/{service}", api_call_service)
    app.router.add_post("/api/events/{event_type}", api_fire_event)
    app.router.add_get("/mock/service_calls", api_service_calls)
    app.router.add_get("/api/websocket", websocket)
    return app


async def main() -> None:
    runner = web.AppRunner(make_app(), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", int(os.environ.get("PORT", "0")))
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    print(f"PORT:{port}", flush=True)
    await asyncio.Event().wait()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
