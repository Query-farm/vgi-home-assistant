"""Assemble the Home Assistant catalog and run the worker.

Run it:

    vgi-home-assistant-worker                      # stdio: what DuckDB launches by default
    vgi-home-assistant-worker --http --port 8000   # HTTP: for Docker / hosted deploys
    vgi-home-assistant-worker --help

Attach it from DuckDB:

    ATTACH 'home_assistant' (TYPE vgi, LOCATION '/abs/path/to/.venv/bin/vgi-home-assistant-worker',
        url 'http://homeassistant.local:8123', token getenv('HA_TOKEN'));
"""

from __future__ import annotations

import json
from typing import Annotated, Any

from vgi import Worker
from vgi.catalog import Catalog, Schema, View
from vgi.catalog.attach_option import AttachOption

from .actions import CallService, CallServiceRows, FireEvent
from .energy import EnergyUsage
from .history import History, Logbook, Statistics
from .insights import INSIGHT_TABLES
from .live import CalendarEvents, Events
from .meta import (
    CATALOG_COMMENT,
    CATALOG_NAME,
    CATALOG_TAGS,
    SCHEMA_CATEGORIES,
    SCHEMA_COMMENT,
    SCHEMA_DOC_LLM,
    SCHEMA_DOC_MD,
    SOURCE_URL,
    keywords_array,
    object_tags,
)
from .scalars import EntityAttribute, EntityState, RenderTemplate
from .statistics_import import ImportStatistics
from .tables import TABLES

FUNCTIONS: list[type[Any]] = [
    History,
    Logbook,
    Statistics,
    EnergyUsage,
    CalendarEvents,
    Events,
    RenderTemplate,
    EntityState,
    EntityAttribute,
    CallService,
    CallServiceRows,
    FireEvent,
    ImportStatistics,
]


def _stamp_example_queries(functions: list[type[Any]]) -> list[dict[str, str]]:
    """Publish each function's examples as ``vgi.example_queries`` (with descriptions).

    Overloads share one SQL name, so their examples are merged per name.
    Returns every example, for the schema-level list.
    """
    by_name: dict[str, list[dict[str, str]]] = {}
    for fn in functions:
        bucket = by_name.setdefault(fn.Meta.name, [])
        for ex in getattr(fn.Meta, "examples", []):
            entry = {"description": ex.description, "sql": ex.sql}
            if entry not in bucket:
                bucket.append(entry)
    for fn in functions:
        fn.Meta.tags = {**fn.Meta.tags, "vgi.example_queries": json.dumps(by_name[fn.Meta.name])}
    return [entry for entries in by_name.values() for entry in entries]


_ALL_EXAMPLES = _stamp_example_queries(FUNCTIONS)

# Unqualified names resolve inside the attached catalog, whatever alias it was attached under.
ENTITY_DETAILS_SQL = """
SELECT
    s.entity_id,
    s.domain,
    coalesce(e.name, s.friendly_name, e.original_name) AS name,
    s.state,
    s.state_numeric,
    s.unit_of_measurement,
    s.device_class,
    coalesce(e.area_id, d.area_id) AS area_id,
    a.name AS area_name,
    a.floor_id,
    f.name AS floor_name,
    e.device_id,
    d.display_name AS device_name,
    d.manufacturer,
    d.model,
    e.platform,
    e.labels,
    e.entity_category,
    e.disabled_by,
    e.hidden_by,
    s.last_changed,
    s.attributes
FROM states AS s
LEFT JOIN entities AS e ON e.entity_id = s.entity_id
LEFT JOIN devices AS d ON d.id = e.device_id
LEFT JOIN areas AS a ON a.area_id = coalesce(e.area_id, d.area_id)
LEFT JOIN floors AS f ON f.floor_id = a.floor_id
"""

ENTITY_DETAILS = View(
    name="entity_details",
    definition=ENTITY_DETAILS_SQL.strip(),
    comment="Every entity's current state with its area, floor, device and integration, joined from the registries.",
    column_comments={
        "entity_id": "Entity id such as light.kitchen; one row per entity in states.",
        "domain": "Domain, e.g. 'light'.",
        "name": "Display name: the user's name, else the friendly name, else the integration's.",
        "state": "Current state as text.",
        "state_numeric": "Current state as a number, in unit_of_measurement; NULL if not numeric.",
        "unit_of_measurement": "Unit of the state.",
        "device_class": "Device class, e.g. 'temperature'.",
        "area_id": "Area of the entity, or of its device when the entity has none.",
        "area_name": "Name of that area.",
        "floor_id": "Floor of the area.",
        "floor_name": "Name of that floor.",
        "device_id": "Device the entity belongs to.",
        "device_name": "Display name of the device.",
        "manufacturer": "Device manufacturer.",
        "model": "Device model.",
        "platform": "Integration that provides the entity.",
        "labels": "Label ids on the entity.",
        "entity_category": "'config' or 'diagnostic' for secondary entities.",
        "disabled_by": "Why the entity is disabled; NULL = enabled.",
        "hidden_by": "Why the entity is hidden; NULL = visible.",
        "last_changed": "When the state last changed.",
        "attributes": "State attributes as JSON text.",
    },
    tags={
        **object_tags(
            title="Entities by Room",
            category="views",
            keywords="entity, area, room, floor, device, manufacturer, joined, overview",
            doc_llm=(
                "One row per entity in `states`, joined with the entity, device, area and floor registries. "
                "`area_id`/`area_name` use the entity's own area, falling back to its device's area, exactly "
                "as the Home Assistant UI does. Use this view for any question that groups or filters "
                "entities by room, floor, device, manufacturer or integration."
            ),
            doc_md=(
                "## entity_details\n\nEvery entity's current state joined with the registries: area (its own, "
                "else its device's), floor, device, manufacturer and integration."
            ),
        ),
        "vgi.example_queries": json.dumps(
            [
                {
                    "description": "Lights that are on, per area",
                    "sql": "SELECT area_name, count(*) AS lights_on FROM home_assistant.main.entity_details "
                    "WHERE domain = 'light' AND state = 'on' GROUP BY area_name",
                },
                {
                    "description": "Battery levels below 20%, with the device they belong to",
                    "sql": "SELECT device_name, name, state_numeric AS pct FROM home_assistant.main.entity_details "
                    "WHERE device_class = 'battery' AND state_numeric < 20 ORDER BY pct",
                },
            ]
        ),
    },
)


class HomeAssistantWorker(Worker):
    """The worker process: one ``home_assistant`` catalog with one ``main`` schema."""

    class AttachOptions:
        """Options given at ATTACH time; each falls back to an environment variable."""

        url: Annotated[
            str | None,
            AttachOption(desc="Base URL of Home Assistant, e.g. 'http://homeassistant.local:8123'. Env: HA_URL."),
        ]
        token: Annotated[
            str | None,
            AttachOption(
                desc="Long-lived access token (profile > Security). Use getenv('HA_TOKEN'). Env: HA_TOKEN.",
                secret=True,
            ),
        ]
        verify_tls: Annotated[
            bool | None,
            AttachOption(desc="Verify the HTTPS certificate (default true). Env: HA_VERIFY_TLS."),
        ]
        timeout_seconds: Annotated[
            float | None,
            AttachOption(desc="Timeout per request in seconds (default 30). Env: HA_TIMEOUT_SECONDS."),
        ]
        allow_writes: Annotated[
            bool | None,
            AttachOption(
                desc="Enable call_service, call_service_rows, fire_event and statistics import (default false). "
                "Env: HA_ALLOW_WRITES."
            ),
        ]

    catalog = Catalog(
        name=CATALOG_NAME,
        comment=CATALOG_COMMENT,
        source_url=SOURCE_URL,
        tags=CATALOG_TAGS,
        schemas=[
            Schema(
                path=["main"],
                comment=SCHEMA_COMMENT,
                tables=[*TABLES, *INSIGHT_TABLES],
                views=[ENTITY_DETAILS],
                functions=FUNCTIONS,
                tags={
                    "vgi.title": "Home Assistant",
                    "domain": "home automation",
                    "vgi.keywords": keywords_array(
                        "home assistant, entities, states, devices, areas, history, statistics, energy, actions"
                    ),
                    "vgi.doc_llm": SCHEMA_DOC_LLM,
                    "vgi.doc_md": SCHEMA_DOC_MD,
                    "vgi.categories": json.dumps(SCHEMA_CATEGORIES),
                    "vgi.example_queries": json.dumps(_ALL_EXAMPLES),
                },
            )
        ],
    )


def main() -> None:
    """Console-script entry point: parse ``--http`` / ``--unix`` / logging flags and serve."""
    HomeAssistantWorker.main()


if __name__ == "__main__":
    main()
