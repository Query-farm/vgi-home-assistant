"""The mock Home Assistant's data and request handling, free of any web framework.

``server.py`` serves it with aiohttp for the tests; ``cf_worker.py`` serves the same
code as the public read-only demo on Cloudflare Workers. Nothing here imports
anything outside the standard library.

Response shapes follow Home Assistant 2026.11. History and statistics are
generated from the absolute hour, so any time window is deterministic: the
outside temperature changes at the top of every hour, the kitchen light
toggles every 6 hours and the energy meter grows every hour.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import re
from typing import Any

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


def solar_change(hour_index: int) -> float:
    """Solar production: 0.8 kWh an hour between 08:00 and 18:00 UTC."""
    return 0.8 if 8 <= hour_index % 24 < 18 else 0.0


def export_change(hour_index: int) -> float:
    """Grid export: the midday surplus, 0.3 kWh an hour between 10:00 and 16:00 UTC."""
    return 0.3 if 10 <= hour_index % 24 < 16 else 0.0


def cost_change(hour_index: int) -> float:
    """Cost of grid import at EUR 0.25 per kWh."""
    return round(energy_change(hour_index) * 0.25, 4)


def coffee_change(hour_index: int) -> float:
    """The coffee maker's plug: 0.05 kWh at 07:00 and 08:00 UTC."""
    return 0.05 if hour_index % 24 in (7, 8) else 0.0


# Meters with long-term statistics: statistic id -> hourly change.
METERS = {
    "sensor.energy_consumption": energy_change,
    "sensor.energy_export": export_change,
    "sensor.solar_production": solar_change,
    "sensor.energy_cost": cost_change,
    "sensor.coffee_maker_energy": coffee_change,
}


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
        _state(
            "person.ada",
            "home",
            {"friendly_name": "Ada", "device_trackers": ["device_tracker.ada_phone"], "user_id": "user-ada"},
        ),
        _state(
            "sensor.energy_export",
            "321.0",
            {
                "unit_of_measurement": "kWh",
                "device_class": "energy",
                "state_class": "total_increasing",
                "friendly_name": "Energy Export",
            },
        ),
        _state(
            "sensor.solar_production",
            "876.5",
            {
                "unit_of_measurement": "kWh",
                "device_class": "energy",
                "state_class": "total_increasing",
                "friendly_name": "Solar Production",
            },
        ),
        _state(
            "zone.home",
            "1",
            {
                "latitude": 52.37,
                "longitude": 4.89,
                "radius": 100,
                "passive": False,
                "persons": ["person.ada"],
                "editable": True,
                "icon": "mdi:home",
                "friendly_name": "Home",
            },
        ),
        _state(
            "zone.office",
            "0",
            {
                "latitude": 52.36,
                "longitude": 4.9,
                "radius": 150.0,
                "passive": False,
                "persons": [],
                "editable": True,
                "icon": "mdi:briefcase",
                "friendly_name": "Office",
            },
        ),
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
    _entity("automation.motion_light", "automation", None, unique_id="1700000000001"),
    _entity("person.ada", "person", None, unique_id="ada"),
]


def _device(
    device_id: str, name: str, manufacturer: str, model: str, area_id: str | None, **extra: Any
) -> dict[str, Any]:
    return {
        "area_id": area_id,
        "configuration_url": None,
        "config_entries": [extra.pop("entry", "entry-zha")],
        "connections": [["mac", f"00:11:22:33:44:{sum(map(ord, device_id)) % 90 + 10}"]],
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
    *(
        {
            "statistic_id": sid,
            "display_unit_of_measurement": "EUR" if sid == "sensor.energy_cost" else "kWh",
            "has_mean": False,
            "mean_type": 0,
            "has_sum": True,
            "name": None,
            "source": "recorder",
            "statistics_unit_of_measurement": "EUR" if sid == "sensor.energy_cost" else "kWh",
            "unit_class": None if sid == "sensor.energy_cost" else "energy",
        }
        for sid in METERS
    ),
]

# Home Assistant 2026.11 layout: one grid source per connection, with import and export together.
ENERGY_PREFS = {
    "energy_sources": [
        {
            "type": "grid",
            "stat_energy_from": "sensor.energy_consumption",
            "stat_energy_to": "sensor.energy_export",
            "stat_cost": "sensor.energy_cost",
            "entity_energy_price": None,
            "number_energy_price": None,
            "stat_compensation": None,
            "entity_energy_price_export": None,
            "number_energy_price_export": 0.08,
            "cost_adjustment_day": 0.0,
        },
        {"type": "solar", "stat_energy_from": "sensor.solar_production", "config_entry_solar_forecast": None},
    ],
    "device_consumption": [{"stat_consumption": "sensor.coffee_maker_energy", "name": "Coffee maker"}],
}

PERSONS = {
    "storage": [
        {
            "id": "ada",
            "name": "Ada",
            "user_id": "user-ada",
            "device_trackers": ["device_tracker.ada_phone"],
            "picture": None,
        }
    ],
    "config": [],
}

REPAIR_ISSUES = [
    {
        "breaks_in_ha_version": None,
        "created": "2026-01-01T00:00:02+00:00",
        "dismissed_version": None,
        "domain": "nest",
        "is_fixable": False,
        "issue_domain": None,
        "issue_id": "unable_to_connect",
        "learn_more_url": None,
        "severity": "error",
        "translation_key": "unable_to_connect",
        "translation_placeholders": {"title": "Nest"},
        "ignored": False,
    },
    {
        "breaks_in_ha_version": "2027.1.0",
        "created": "2026-01-01T00:00:03+00:00",
        "dismissed_version": None,
        "domain": "homeassistant",
        "is_fixable": False,
        "issue_domain": "zha",
        "issue_id": "deprecated_yaml_zha",
        "learn_more_url": "https://www.home-assistant.io/integrations/zha",
        "severity": "warning",
        "translation_key": "deprecated_yaml",
        "translation_placeholders": {"domain": "zha", "integration_title": "Zigbee Home Automation"},
        "ignored": False,
    },
    {
        "breaks_in_ha_version": None,
        "created": "2026-01-01T00:00:04+00:00",
        "dismissed_version": "2026.11.3",
        "domain": "hue",
        "is_fixable": True,
        "issue_domain": None,
        "issue_id": "bridge_firmware",
        "learn_more_url": None,
        "severity": "warning",
        "translation_key": "bridge_firmware",
        "translation_placeholders": None,
        "ignored": True,
    },
]

TRANSLATIONS = {
    "component.nest.issues.unable_to_connect.title": "{title} is unable to connect",
    "component.zha.issues.deprecated_yaml.title": "The {integration_title} YAML configuration is being removed",
    "component.zha.issues.deprecated_yaml.description": "Move your {domain} configuration to the UI.",
    "component.hue.issues.bridge_firmware.title": "Hue bridge firmware is out of date",
}


def _trace(domain: str, item_id: str, run: int, start: str, finish: str | None, **extra: Any) -> dict[str, Any]:
    return {
        "last_step": extra.pop("last_step", "action/0"),
        "run_id": f"{item_id}-run-{run}",
        "state": "stopped" if finish else "running",
        "script_execution": extra.pop("script_execution", "finished" if finish else None),
        "timestamp": {"start": start, "finish": finish},
        "domain": domain,
        "item_id": item_id,
        "error": extra.pop("error", None),
        "context": {"id": f"ctx-{item_id}-{run}", "parent_id": None, "user_id": None},
        **extra,
    }


TRACES = {
    "automation": [
        _trace(
            "automation",
            "1700000000001",
            1,
            "2026-01-01T06:00:00+00:00",
            "2026-01-01T06:00:01+00:00",
            trigger="state of binary_sensor.hallway_motion",
        ),
        _trace(
            "automation",
            "1700000000001",
            2,
            "2026-01-01T12:00:00+00:00",
            "2026-01-01T12:00:00.200000+00:00",
            trigger="state of binary_sensor.hallway_motion",
            script_execution="failed_conditions",
            last_step="condition/0",
        ),
        _trace(
            "automation",
            "1700000000001",
            3,
            "2026-01-01T18:00:00+00:00",
            "2026-01-01T18:00:02+00:00",
            trigger="state of binary_sensor.hallway_motion",
            script_execution="error",
            error="Unable to find service light.turn_onn",
        ),
    ],
    "script": [
        _trace(
            "script", "goodnight", 1, "2026-01-01T22:00:00+00:00", "2026-01-01T22:00:05+00:00", last_step="sequence/2"
        )
    ],
}

BACKUP_INFO = {
    "backups": [
        {
            "addons": [],
            "agents": {"backup.local": {"protected": True, "size": 524288000}},
            "backup_id": "b1a2c3d4",
            "database_included": True,
            "date": "2026-01-02T03:00:00+00:00",
            "extra_metadata": {"with_automatic_settings": True},
            "failed_agent_ids": [],
            "folders": ["media", "share"],
            "homeassistant_included": True,
            "homeassistant_version": "2026.11.3",
            "name": "Automatic backup 2026.11.3",
            "with_automatic_settings": True,
        },
        {
            "addons": [],
            "agents": {
                "backup.local": {"protected": True, "size": 520093696},
                "cloud.cloud": {"protected": True, "size": 520093696},
            },
            "backup_id": "a9b8c7d6",
            "database_included": True,
            "date": "2026-01-01T03:00:00+00:00",
            "extra_metadata": {"with_automatic_settings": True},
            "failed_agent_ids": ["cloud.cloud"],
            "folders": ["media", "share"],
            "homeassistant_included": True,
            "homeassistant_version": "2026.11.3",
            "name": "Automatic backup 2026.11.3",
            "with_automatic_settings": True,
        },
    ],
    "agent_errors": {},
    "last_attempted_automatic_backup": "2026-01-02T03:00:00+00:00",
    "last_completed_automatic_backup": "2026-01-02T03:00:00+00:00",
    "next_automatic_backup": "2026-01-03T03:00:00+00:00",
    "next_automatic_backup_additional": False,
    "state": "idle",
}

# Statistics imported with recorder/import_statistics: statistic id -> (metadata, {start: row}).
IMPORTED: dict[str, tuple[dict[str, Any], dict[float, dict[str, Any]]]] = {}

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


def meter_total(statistic_id: str, hour_index: int) -> float:
    """Running total of a meter through ``hour_index`` (whole days in closed form, then the remainder)."""
    meter = METERS[statistic_id]
    first = int(DATA_ORIGIN // HOUR)
    days, extra = divmod(hour_index - first + 1, 24)
    per_day = sum(meter(first + i) for i in range(24))
    return days * per_day + sum(meter(first + days * 24 + i) for i in range(extra))


def statistics_for(statistic_id: str, start: float, end: float, period: str) -> list[dict[str, Any]]:
    if statistic_id in IMPORTED:
        rows = IMPORTED[statistic_id][1]
        hourly = [
            {"end": t + HOUR, **row, "start": t, "change": None} for t, row in sorted(rows.items()) if start <= t < end
        ]
        previous = None
        for row in hourly:
            if row.get("sum") is not None:
                row["change"] = None if previous is None else round(row["sum"] - previous, 6)
                previous = row["sum"]
        return [{**r, "start": r["start"] * 1000, "end": r["end"] * 1000} for r in hourly]
    hourly: list[dict[str, Any]] = []
    for h in hours_between(start, end):
        t = h * HOUR
        if statistic_id == "sensor.outside_temperature":
            temp = temperature_at(h)
            hourly.append({"start": t, "end": t + HOUR, "mean": temp, "min": temp - 0.5, "max": temp + 0.5})
        elif statistic_id in METERS:
            meter = METERS[statistic_id]
            change = meter(h)
            total = round(meter_total(statistic_id, h), 3)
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


# ------------------------------------------------------------- request handling

# The public demo sets this: anything that would change the house is refused.
READ_ONLY = False
READ_ONLY_MESSAGE = "This is a read-only demo of Home Assistant: actions, events and imports are disabled."
SERVICE_CALLS: list[dict[str, Any]] = []

Reply = tuple[int, str, str]  # status, content type, body
JSON = "application/json"


def _json(value: Any, status: int = 200) -> Reply:
    return status, JSON, json.dumps(value)


def _bad(message: str, status: int = 400) -> Reply:
    return _json({"message": message}, status)


def _calendar(entity_id: str, query: dict[str, str]) -> Reply:
    if entity_id != "calendar.personal":
        return _bad("Entity not found", 400)
    try:
        start, end = parse(query["start"]), parse(query["end"])
    except KeyError, ValueError:
        return _bad("Start and end are required")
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
    return _json(out)


def _history(start_text: str, query: dict[str, str]) -> Reply:
    ids = query.get("filter_entity_id")
    if not ids:
        return _bad("filter_entity_id is missing")
    start = parse(start_text)
    end = parse(query["end_time"]) if "end_time" in query else start + 86400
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
    return _json(result)


_TEMPLATE_STATES = re.compile(r"\{\{\s*states\('([^']+)'\)\s*\}\}")
_TEMPLATE_ATTR = re.compile(r"\{\{\s*state_attr\('([^']+)',\s*'([^']+)'\)\s*\}\}")
_TEMPLATE_AREA = re.compile(r"""\{\{\s*area_name\(["']([^"']+)["']\)\s*\}\}""")


def _template(body: dict[str, Any]) -> Reply:
    """A toy renderer: states(), state_attr(), area_name() and literal text; 'fail' raises."""
    text = str(body.get("template", ""))
    if "fail" in text:
        return _bad("Error rendering template: TemplateSyntaxError: unexpected 'fail'")

    def area_of(entity_id: str) -> str:
        ent = next((e for e in ENTITY_REGISTRY if e["entity_id"] == entity_id), None)
        area = ent and (
            ent["area_id"] or next((d["area_id"] for d in DEVICE_REGISTRY if d["id"] == ent["device_id"]), None)
        )
        return next((a["name"] for a in AREA_REGISTRY if a["area_id"] == area), "None")

    text = _TEMPLATE_STATES.sub(lambda m: STATES.get(m.group(1), {}).get("state", "unknown"), text)
    text = _TEMPLATE_ATTR.sub(lambda m: str(STATES.get(m.group(1), {}).get("attributes", {}).get(m.group(2))), text)
    text = _TEMPLATE_AREA.sub(lambda m: area_of(m.group(1)), text)
    return 200, "text/plain", text


def _call_service(domain: str, service: str, query: dict[str, str], data: dict[str, Any]) -> Reply:
    known = {(g["domain"], s) for g in SERVICES for s in g["services"]}
    if (domain, service) not in known:
        return 400, "text/plain", "400: Bad Request"  # what Home Assistant 2026.11 sends
    if READ_ONLY:
        return _bad(READ_ONLY_MESSAGE, 403)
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
    if "return_response" in query:
        response: Any = None
        if domain == "weather":
            response = {"weather.home": {"forecast": [{"datetime": "2026-01-02T00:00:00+00:00", "temperature": 11.0}]}}
        return _json({"changed_states": changed, "service_response": response})
    return _json(changed)


def handle_http(method: str, path: str, query: dict[str, str], body: bytes) -> Reply:
    """Answer one REST request (authentication is the caller's job).

    Args:
        method: HTTP method.
        path: URL path, e.g. ``/api/states``.
        query: Query parameters.
        body: Request body (JSON for POSTs).

    Returns:
        Status, content type and body.

    """
    parts = path.split("/")
    try:
        data = json.loads(body) if body else {}
    except ValueError:
        return _bad("Invalid JSON")
    if method == "GET":
        simple: dict[str, Any] = {
            "/api/": {"message": "API running."},
            "/api/config": CONFIG,
            "/api/states": list(STATES.values()),
            "/api/services": SERVICES,
            "/api/events": [
                {"event": "state_changed", "listener_count": 12},
                {"event": "call_service", "listener_count": 3},
            ],
            "/api/calendars": [{"entity_id": "calendar.personal", "name": "Personal"}],
            "/mock/service_calls": SERVICE_CALLS,
        }
        if path in simple:
            return _json(simple[path])
        if path == "/api/error_log":
            return 200, "text/plain", ERROR_LOG
        if len(parts) == 4 and path.startswith("/api/states/"):
            state = STATES.get(parts[3])
            return _json(state) if state else _bad("Entity not found.", 404)
        if len(parts) == 4 and path.startswith("/api/calendars/"):
            return _calendar(parts[3], query)
        if len(parts) == 4 and path.startswith("/api/logbook/"):
            start = parse(parts[3])
            end = parse(query["end_time"]) if "end_time" in query else start + 86400
            entity = query.get("entity")
            return _json(logbook_for(start, end, entity.split(",") if entity else None))
        if len(parts) == 5 and path.startswith("/api/history/period/"):
            return _history(parts[4], query)
    if method == "POST":
        if path == "/api/template":
            return _template(data)
        if len(parts) == 5 and path.startswith("/api/services/"):
            return _call_service(parts[3], parts[4], query, data)
        if len(parts) == 4 and path.startswith("/api/events/"):
            if READ_ONLY:
                return _bad(READ_ONLY_MESSAGE, 403)
            return _json({"message": f"Event {parts[3]} fired."})
    return 404, "text/plain", "404: Not Found"


def _import_statistics(cmd: dict[str, Any]) -> Any:
    metadata, stats = cmd.get("metadata") or {}, cmd.get("stats") or []
    statistic_id = str(metadata.get("statistic_id", ""))
    source = metadata.get("source")
    if source == "recorder" and not re.fullmatch(r"[a-z0-9_]+\.[a-z0-9_]+", statistic_id):
        raise ValueError(f"Invalid statistic_id {statistic_id}")
    if source != "recorder" and statistic_id.split(":", 1)[0] != source:
        raise ValueError(f"Invalid statistic_id {statistic_id}")
    rows = IMPORTED.setdefault(statistic_id, (metadata, {}))[1]
    IMPORTED[statistic_id] = (metadata, rows)
    for s in stats:
        start = parse(s["start"])
        if start % HOUR:
            raise ValueError("Invalid timestamp: must be at the top of the hour")
        rows[start] = {k: v for k, v in s.items() if k != "start"}
    if not any(s["statistic_id"] == statistic_id for s in STATISTIC_IDS):
        STATISTIC_IDS.append(
            {
                "statistic_id": statistic_id,
                "display_unit_of_measurement": metadata.get("unit_of_measurement"),
                "has_mean": metadata.get("has_mean"),
                "mean_type": metadata.get("mean_type", 0),
                "has_sum": metadata.get("has_sum"),
                "name": metadata.get("name"),
                "source": source,
                "statistics_unit_of_measurement": metadata.get("unit_of_measurement"),
                "unit_class": metadata.get("unit_class"),
            }
        )
    return None


def _now() -> float:
    return dt.datetime.now(UTC).timestamp()


def handle_ws(cmd: dict[str, Any]) -> dict[str, Any]:
    """Answer one WebSocket command with its ``result`` message (``subscribe_events`` only acknowledges).

    Args:
        cmd: The command, with ``id`` and ``type``.

    Returns:
        The result message to send back.

    """
    msg_id, kind = cmd.get("id"), cmd.get("type")

    def fail(code: str, message: str) -> dict[str, Any]:
        return {"id": msg_id, "type": "result", "success": False, "error": {"code": code, "message": message}}

    static: dict[str, Any] = {
        "config/entity_registry/list": ENTITY_REGISTRY,
        "config/device_registry/list": DEVICE_REGISTRY,
        "config/area_registry/list": AREA_REGISTRY,
        "config/floor_registry/list": FLOOR_REGISTRY,
        "config/label_registry/list": LABEL_REGISTRY,
        "config_entries/get": CONFIG_ENTRIES,
        "recorder/list_statistic_ids": STATISTIC_IDS,
        "energy/get_prefs": ENERGY_PREFS,
        "person/list": PERSONS,
        "repairs/list_issues": {"issues": REPAIR_ISSUES},
        "backup/info": BACKUP_INFO,
        "subscribe_events": None,
    }
    if kind in static:
        result: Any = static[kind]
    elif kind == "get_states":
        result = list(STATES.values())
    elif kind == "frontend/get_translations":
        wanted = tuple(f"component.{d}.{cmd.get('category')}." for d in cmd.get("integration") or [])
        result = {"resources": {k: v for k, v in TRANSLATIONS.items() if k.startswith(wanted)}}
    elif kind == "trace/list":
        result = [
            t for t in TRACES.get(str(cmd.get("domain")), []) if "item_id" not in cmd or t["item_id"] == cmd["item_id"]
        ]
    elif kind == "history/history_during_period":
        start = parse(cmd["start_time"])
        end = parse(cmd["end_time"]) if cmd.get("end_time") else _now()
        attrs = not cmd.get("no_attributes") and not cmd.get("minimal_response")
        result = {}
        for entity_id in cmd["entity_ids"]:
            rows = history_for(entity_id, start, end, bool(cmd.get("include_start_time_state", True)), attrs)
            if rows:
                result[entity_id] = rows
    elif kind == "recorder/statistics_during_period":
        start = parse(cmd["start_time"])
        end = parse(cmd["end_time"]) if cmd.get("end_time") else _now()
        result = {}
        for sid in cmd["statistic_ids"]:
            rows = statistics_for(sid, start, end, cmd.get("period", "hour"))
            if rows:
                result[sid] = rows
    elif kind == "recorder/import_statistics":
        if READ_ONLY:
            return fail("unauthorized", READ_ONLY_MESSAGE)
        try:
            result = _import_statistics(cmd)
        except (KeyError, ValueError) as err:
            return fail("invalid_format", str(err))
    else:
        return fail("unknown_command", "Unknown command.")
    return {"id": msg_id, "type": "result", "success": True, "result": result}


def subscription_events(msg_id: Any, event_type: str | None) -> list[dict[str, Any]]:
    """The five events a ``subscribe_events`` subscription receives (filtered by type)."""
    out = []
    for i in range(5):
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
        out.append(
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
    return out
