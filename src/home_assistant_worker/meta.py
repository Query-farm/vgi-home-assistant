"""Discovery metadata for the catalog, its schema and helpers shared by every object.

DuckDB, coding agents and the ``vgi-lint`` metadata checker all read these tags.
"""

from __future__ import annotations

import json
from typing import Any

import pyarrow as pa

CATALOG_NAME = "home_assistant"

SOURCE_URL = "https://github.com/your-org/vgi-home-assistant"

# Every object's ``vgi.category`` must name one of these.
SCHEMA_CATEGORIES = [
    {"name": "tables", "title": "Live state & registries", "description": "Entities, devices, areas and more."},
    {"name": "history", "title": "History & statistics", "description": "The recorder: past states and aggregates."},
    {"name": "live", "title": "Calendars & events", "description": "Calendar events and the live event bus."},
    {"name": "templates", "title": "Lookups & templates", "description": "Scalars for states and Jinja2 templates."},
    {
        "name": "system",
        "title": "System health",
        "description": "Repairs, automation traces, backups and the log.",
    },
    {
        "name": "actions",
        "title": "Actions (writes)",
        "description": "Perform actions, fire events and import statistics.",
    },
    {"name": "views", "title": "Views", "description": "Ready-made joins of the registries."},
]

# Arrow/DuckDB type names for result column docs.
_TYPE_NAMES = {
    pa.string(): "VARCHAR",
    pa.float64(): "DOUBLE",
    pa.int32(): "INTEGER",
    pa.int64(): "BIGINT",
    pa.bool_(): "BOOLEAN",
    pa.timestamp("us", tz="UTC"): "TIMESTAMP WITH TIME ZONE",
    pa.list_(pa.string()): "VARCHAR[]",
}


def keywords_array(keywords: str) -> str:
    """Turn ``"a, b, c"`` into the JSON array string ``vgi.keywords`` requires."""
    return json.dumps([k.strip() for k in keywords.split(",") if k.strip()])


def object_tags(*, title: str, category: str, keywords: str, doc_llm: str, doc_md: str) -> dict[str, str]:
    """Build the standard per-object discovery tags."""
    if category not in {c["name"] for c in SCHEMA_CATEGORIES}:
        raise ValueError(f"unknown category {category!r}; add it to SCHEMA_CATEGORIES")
    return {
        "domain": "home automation",
        "vgi.title": title,
        "vgi.category": category,
        "vgi.keywords": keywords_array(keywords),
        "vgi.doc_llm": doc_llm,
        "vgi.doc_md": doc_md,
    }


def column(name: str, type_: pa.DataType, comment: str, *, nullable: bool = True) -> pa.Field[Any]:
    """Build an Arrow field whose ``comment`` shows up in DuckDB's ``DESCRIBE`` and agent tools."""
    return pa.field(name, type_, nullable=nullable, metadata={b"comment": comment.encode()})


def json_column(name: str, comment: str) -> pa.Field[Any]:
    """Build a VARCHAR column holding JSON text; DuckDB's ``->>``/``json_extract`` read it directly."""
    return column(name, pa.string(), f"{comment} JSON text: read fields with ->> '$.field' or cast ::JSON.")


def result_columns(fields: list[pa.Field[Any]]) -> str:
    """Build the ``vgi.result_columns_schema`` tag for a table function's output."""
    return json.dumps(
        [
            {
                "name": f.name,
                "type": _TYPE_NAMES.get(f.type, str(f.type).upper()),
                "description": (f.metadata or {}).get(b"comment", b"").decode(),
            }
            for f in fields
        ]
    )


CATALOG_DOC_LLM = (
    "Query a Home Assistant smart home with SQL. Three kinds of data are available. Live data is read "
    "from Home Assistant on every query: the current state of every entity and the registries that "
    "describe entities, devices, areas, floors and labels, joined for you in the entity_details view. "
    "Recorded data comes from the recorder: raw state history (kept about 10 days by default), "
    "long-term statistics (kept forever; use them for energy and anything older) and the logbook, "
    "which also says what caused each change. Actions change the house and are disabled unless the "
    "catalog was attached with allow_writes. Arguments that take entity ids accept one id, a "
    "comma-separated list or glob patterns such as 'sensor.*_temperature'. JSON columns are `VARCHAR` "
    "text: read fields with ->> '$.field'. Times are `TIMESTAMP WITH TIME ZONE`."
)

CATALOG_DOC_MD = (
    "# Home Assistant for DuckDB\n\n"
    "**Query your [Home Assistant](https://www.home-assistant.io) instance with SQL.** Live entity "
    "states, the entity, device, area, floor and label registries, recorder history, long-term "
    "statistics, the logbook, calendars and the live event bus, as DuckDB tables and functions you "
    "can join with each other or with any other data.\n\n"
    "Attach it with the `url` of your instance and a long-lived access `token` (create one under your "
    "profile, Security tab), or set `HA_URL` and `HA_TOKEN` for the worker. Actions that change the "
    "house are off unless you attach with `allow_writes true`."
)

# The catalog comment is the one-line description directories show.
CATALOG_COMMENT = (
    "Query a Home Assistant smart home from DuckDB: live entity states, device and area registries, "
    "recorder history, long-term statistics, logbook, calendars and events, plus optional actions."
)

SCHEMA_COMMENT = "Home Assistant's live state, registries, recorder history and actions."

SCHEMA_DOC_LLM = (
    "Everything this worker exposes lives in `main`. Use the tables for what is true now (they are read "
    "live, nothing is cached), the history functions for what happened, and the actions only when the "
    "user explicitly asks to change something in the house. Prefer entity_details whenever a question "
    "mentions rooms, floors, devices or manufacturers: it already resolves an entity's area through its "
    "device the way the Home Assistant UI does. For numbers, use state_numeric rather than casting state. "
    "For energy questions (grid import or export, solar, costs) use energy_usage, which finds the right "
    "sensors from the energy dashboard configuration; use statistics only for a named sensor."
)

SCHEMA_DOC_MD = (
    "## main\n\n"
    "Live tables are read from Home Assistant on every query, so they always reflect the current state "
    "of the house.\n\n"
    "History functions read the recorder: raw state changes for recent days, long-term statistics for "
    "energy and anything older, and the logbook for what caused each change.\n\n"
    "System tables report on the instance itself: open repair issues, recent automation runs, backups "
    "and the log.\n\n"
    "Actions perform Home Assistant actions (services), fire events and import long-term statistics. They "
    "need `allow_writes`."
)

AGENT_TEST_TASKS = [
    {
        "name": "lights_on",
        "prompt": "How many lights are on right now? Return one number.",
    },
    {
        "name": "entities_per_domain",
        "prompt": "Which entity domain has the most entities? Return the domain and its entity count.",
    },
    {
        "name": "entities_in_area",
        "prompt": (
            "List the entity ids of every entity in the area named 'Living Room', including entities "
            "that are in it through their device."
        ),
    },
    {
        "name": "temperature_history",
        "prompt": (
            "What was the highest recorded value of sensor.outside_temperature in the last 24 hours? Return one number."
        ),
    },
    {
        "name": "signify_devices",
        "prompt": "How many devices made by Signify are registered? Return one number.",
    },
    {
        "name": "ground_floor_areas",
        "prompt": "List the names of the areas on the floor named 'Ground Floor'.",
    },
    {
        "name": "labelled_entities",
        "prompt": "List the entity ids of the entities that carry the label named 'Energy hog'.",
    },
    {
        "name": "broken_integrations",
        "prompt": (
            "Which configured integrations are not loaded? "
            "Return only two columns: each one's domain and the reason it gives."
        ),
    },
    {
        "name": "light_actions",
        "prompt": "List the service ids (such as turn_on) of the actions in the light domain.",
    },
    {
        "name": "ha_version",
        "prompt": (
            "Which version of Home Assistant is running, and in which time zone? Return the version and the time zone."
        ),
    },
    {
        "name": "upcoming_events",
        "prompt": (
            "How many calendar events does each calendar have in the next 7 days from now? Return the "
            "calendar entity id and the event count."
        ),
    },
    {
        "name": "busiest_event_type",
        "prompt": "Which event type on the event bus has the most listeners? Return the event type.",
    },
    {
        "name": "live_state_changes",
        "prompt": "Listen to the live event bus for 2 seconds. How many state_changed events fired? Return one number.",
    },
    {
        "name": "log_errors",
        "prompt": "How many ERROR-level entries are in the Home Assistant log? Return one number.",
    },
    {
        "name": "automation_activity",
        "prompt": (
            "Which automation caused the most logbook entries in the last 24 hours? "
            "Return only the automation's entity id, in a single column."
        ),
    },
    {
        "name": "daily_energy",
        "prompt": (
            "Using long-term statistics, how much energy did the energy meter consume from 2026-03-01 "
            "00:00 UTC to 2026-03-08 00:00 UTC? Return one number in kWh, rounded to 2 decimals."
        ),
    },
    {
        "name": "energy_statistics",
        "prompt": "Which long-term statistics measure energy? List their statistic ids.",
    },
    {
        "name": "template_sun",
        "prompt": "Render the Home Assistant template {{ states('sun.sun') }} and return the result.",
    },
    {
        "name": "thermostat_lookup",
        "prompt": (
            "What is the current state of climate.thermostat, and its target temperature? Return the "
            "state and the target temperature as a number."
        ),
    },
    {
        "name": "coffee_on",
        "prompt": "Turn on the coffee maker (switch.coffee_maker).",
    },
    {
        "name": "all_lights_off",
        "prompt": "Turn off every light that is currently on.",
    },
    {
        "name": "fire_report_event",
        "prompt": (
            "Fire an event of type 'vgi_report_ready' with the data {\"rows\": 3}, and return the confirmation message."
        ),
    },
    {
        "name": "grid_import_export",
        "prompt": (
            "How much electricity did the house import from the grid and export to the grid on 2026-01-01 "
            "(the UTC day)? Return two numbers in kWh: the import, then the export."
        ),
    },
    {
        "name": "solar_month",
        "prompt": "How many kWh of solar energy were produced in January 2026 (UTC)? Return one number.",
    },
    {
        "name": "open_repairs",
        "prompt": (
            "Which repair issues are currently open in Home Assistant (not dismissed by a user)? Return each "
            "issue's integration domain and its title."
        ),
    },
    {
        "name": "failed_automation_runs",
        "prompt": (
            "Which automation runs recently ended with an error? Return the automation's entity id and the "
            "error message for each."
        ),
    },
    {
        "name": "who_is_home",
        "prompt": "Who is at home right now? Return the names of the people.",
    },
    {
        "name": "latest_backup",
        "prompt": "When was the most recent Home Assistant backup made? Return one timestamp.",
    },
    {
        "name": "grid_meters",
        "prompt": (
            "Which statistics does the energy dashboard use to meter grid import and grid export? Return the "
            "two statistic ids: import first, then export."
        ),
    },
    {
        "name": "office_zone",
        "prompt": "What is the radius, in metres, of the zone named 'Office'? Return one number.",
    },
    {
        "name": "backfill_statistics",
        "prompt": (
            "Backfill a new long-term statistic with the id 'utility:test_import' in Home Assistant: 0.5 kWh "
            "for every hour of 2026-02-01 (the UTC day, 24 hours), unit kWh."
        ),
    },
]

CATALOG_TAGS = {
    "vgi.title": "Home Assistant Data",
    "vgi.subtitle": "Your smart home's states, registries, history, statistics and actions as DuckDB SQL.",
    "vgi.doc_llm": CATALOG_DOC_LLM,
    "vgi.doc_md": CATALOG_DOC_MD,
    "vgi.source_url": SOURCE_URL,
    "vgi.icon_url": "https://brands.home-assistant.io/homeassistant/icon.png",
    "vgi.license": "0BSD",
    "vgi.author": "Query.Farm",
    "vgi.copyright": "Copyright 2026 Query.Farm LLC",
    "vgi.keywords": keywords_array(
        "home assistant, smart home, home automation, iot, sensors, energy, history, statistics, duckdb"
    ),
    "vgi.support_contact": f"{SOURCE_URL}/issues",
    "vgi.support_policy_url": f"{SOURCE_URL}#support",
    "vgi.agent_test_tasks": json.dumps(AGENT_TEST_TASKS),
}
