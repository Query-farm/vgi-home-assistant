"""Catalog tables: Home Assistant's live state and registries, queried by name.

Each table is backed by a hidden scan function that reads one REST endpoint or
WebSocket command per query, using the connection from the ``ATTACH`` options
(or the environment). Nothing is cached in the worker: every query sees the
current state of the house.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass
from typing import Any, ClassVar

import pyarrow as pa
from vgi.catalog import Table
from vgi.catalog.constraints import constraint_record
from vgi.table_function import (
    OutputCollector,
    ProcessParams,
    TableFunctionGenerator,
    bind_fixed_schema,
    init_single_worker,
)

from .client import Connection, RestClient, ws_command
from .convert import (
    TS,
    batch,
    numeric,
    opt_str,
    parse_time,
    split_entity_id,
    str_list,
    to_json,
    zone,
)
from .meta import column, json_column, object_tags

STR_LIST = pa.list_(pa.string())
MEAN_TYPES = {0: "none", 1: "arithmetic", 2: "circular"}


@dataclass(slots=True, frozen=True, kw_only=True)
class NoArgs:
    """Table scans take no arguments."""


class _Source(TableFunctionGenerator[NoArgs, None]):
    """Base for a table scan: fetch rows once, emit one batch."""

    FIXED_SCHEMA: ClassVar[pa.Schema]

    @classmethod
    def rows(cls, conn: Connection) -> list[dict[str, Any]]:
        """Fetch and convert the table's rows."""
        raise NotImplementedError

    @classmethod
    def process(cls, params: ProcessParams[NoArgs], state: None, out: OutputCollector) -> None:
        """Read the endpoint and emit every row (rows missing a required column are dropped)."""
        conn = Connection.resolve(params.attach_options)
        required = [f.name for f in cls.FIXED_SCHEMA if not f.nullable]
        rows = [r for r in cls.rows(conn) if all(r.get(name) is not None for name in required)]
        out.emit(batch(params.output_schema, rows))
        out.finish()


# --------------------------------------------------------------------------- states


def state_row(item: dict[str, Any]) -> dict[str, Any]:
    """Convert one ``/api/states`` object into a ``states`` row."""
    entity_id = str(item.get("entity_id", ""))
    domain, object_id = split_entity_id(entity_id)
    attrs = item.get("attributes") or {}
    context = item.get("context") or {}
    return {
        "entity_id": entity_id,
        "domain": domain,
        "object_id": object_id,
        "state": opt_str(item.get("state")),
        "state_numeric": numeric(item.get("state")),
        "unit_of_measurement": opt_str(attrs.get("unit_of_measurement")),
        "friendly_name": opt_str(attrs.get("friendly_name")),
        "device_class": opt_str(attrs.get("device_class")),
        "state_class": opt_str(attrs.get("state_class")),
        "attributes": to_json(attrs),
        "last_changed": parse_time(item.get("last_changed")),
        "last_reported": parse_time(item.get("last_reported")),
        "last_updated": parse_time(item.get("last_updated")),
        "context_id": opt_str(context.get("id")),
        "context_user_id": opt_str(context.get("user_id")),
        "context_parent_id": opt_str(context.get("parent_id")),
    }


STATE_FIELDS: list[pa.Field[Any]] = [
    column("entity_id", pa.string(), "Entity id, e.g. 'sensor.living_room_temperature'.", nullable=False),
    column("domain", pa.string(), "Integration domain: the part of entity_id before the dot, e.g. 'sensor'."),
    column("object_id", pa.string(), "The part of entity_id after the dot."),
    column("state", pa.string(), "Current state as text, e.g. 'on', '21.5', 'unavailable'."),
    column("state_numeric", pa.float64(), "The state as a number, in unit_of_measurement; NULL if not numeric."),
    column("unit_of_measurement", pa.string(), "Unit of the state from the attributes, e.g. '°C', 'kWh'."),
    column("friendly_name", pa.string(), "Display name from the attributes."),
    column("device_class", pa.string(), "Device class from the attributes, e.g. 'temperature', 'motion'."),
    column("state_class", pa.string(), "State class: 'measurement', 'total' or 'total_increasing'."),
    json_column("attributes", "Every state attribute as a JSON object."),
    column("last_changed", TS, "When the state value last changed."),
    column("last_reported", TS, "When the state was last reported, even if unchanged."),
    column("last_updated", TS, "When the state or its attributes last changed."),
    column("context_id", pa.string(), "Id of the context that caused the last change."),
    column("context_user_id", pa.string(), "Id of the user who caused the last change, if any."),
    column("context_parent_id", pa.string(), "Id of the parent context, e.g. the automation run."),
]


@bind_fixed_schema
@init_single_worker
class StatesSource(_Source):
    """Rows for the ``states`` table."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(STATE_FIELDS)

    class Meta:
        """Function metadata."""

        name = "states_scan"
        description = "Scan backing the states table"

    @classmethod
    def rows(cls, conn: Connection) -> list[dict[str, Any]]:
        """Read ``GET /api/states``."""
        return [state_row(s) for s in RestClient(conn).get_json("/api/states") or []]


# --------------------------------------------------------------------- registries


@bind_fixed_schema
@init_single_worker
class EntitiesSource(_Source):
    """Rows for the ``entities`` table (entity registry)."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(
        [
            column("entity_id", pa.string(), "Entity id, e.g. 'light.kitchen'.", nullable=False),
            column("id", pa.string(), "Registry entry id (stable even if entity_id is renamed)."),
            column("unique_id", pa.string(), "Unique id assigned by the integration."),
            column("platform", pa.string(), "Integration that provides the entity, e.g. 'hue'."),
            column("device_id", pa.string(), "Device the entity belongs to (devices.id), if any."),
            column("area_id", pa.string(), "Area assigned directly to the entity (areas.area_id); NULL = device's."),
            column("config_entry_id", pa.string(), "Integration entry that created it (integrations.entry_id)."),
            column("name", pa.string(), "Name set by the user, if any."),
            column("original_name", pa.string(), "Name provided by the integration."),
            column("icon", pa.string(), "Icon set by the user, e.g. 'mdi:lamp'."),
            column("entity_category", pa.string(), "'config' or 'diagnostic' for non-primary entities."),
            column("disabled_by", pa.string(), "Why the entity is disabled ('user', 'integration', ...); NULL = on."),
            column("hidden_by", pa.string(), "Why the entity is hidden ('user', 'integration'); NULL = visible."),
            column("has_entity_name", pa.bool_(), "Whether the name is combined with the device name."),
            column("translation_key", pa.string(), "Translation key used for the entity's name."),
            column("labels", STR_LIST, "Label ids attached to the entity (labels.label_id)."),
            json_column("categories", "Category ids per scope, as a JSON object."),
            json_column("options", "Per-domain entity options, as a JSON object."),
            column("created_at", TS, "When the registry entry was created."),
            column("modified_at", TS, "When the registry entry was last modified."),
        ]
    )

    class Meta:
        """Function metadata."""

        name = "entities_scan"
        description = "Scan backing the entities table"

    @classmethod
    def rows(cls, conn: Connection) -> list[dict[str, Any]]:
        """Read the ``config/entity_registry/list`` WebSocket command."""
        out = []
        for e in ws_command(conn, "config/entity_registry/list") or []:
            out.append(
                {
                    **{k: opt_str(e.get(k)) for k in ("entity_id", "id", "unique_id", "platform", "device_id")},
                    **{k: opt_str(e.get(k)) for k in ("area_id", "config_entry_id", "name", "original_name", "icon")},
                    **{k: opt_str(e.get(k)) for k in ("entity_category", "disabled_by", "hidden_by")},
                    "translation_key": opt_str(e.get("translation_key")),
                    "has_entity_name": e.get("has_entity_name"),
                    "labels": str_list(e.get("labels")),
                    "categories": to_json(e.get("categories")),
                    "options": to_json(e.get("options")),
                    "created_at": parse_time(e.get("created_at")),
                    "modified_at": parse_time(e.get("modified_at")),
                }
            )
        return out


@bind_fixed_schema
@init_single_worker
class DevicesSource(_Source):
    """Rows for the ``devices`` table (device registry)."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(
        [
            column("id", pa.string(), "Device id, referenced by entities.device_id.", nullable=False),
            column("display_name", pa.string(), "Name shown in the UI: name_by_user, else name."),
            column("name", pa.string(), "Name provided by the integration."),
            column("name_by_user", pa.string(), "Name set by the user, if any."),
            column("manufacturer", pa.string(), "Manufacturer, e.g. 'Signify'."),
            column("model", pa.string(), "Model name."),
            column("model_id", pa.string(), "Model identifier or part number."),
            column("sw_version", pa.string(), "Firmware or software version."),
            column("hw_version", pa.string(), "Hardware revision."),
            column("serial_number", pa.string(), "Serial number the device reports, if any."),
            column("area_id", pa.string(), "Area the device is in (areas.area_id)."),
            column("via_device_id", pa.string(), "Hub or bridge this device connects through (devices.id)."),
            column("entry_type", pa.string(), "'service' for virtual devices, else NULL."),
            column("disabled_by", pa.string(), "Why the device is disabled; NULL = enabled."),
            column("configuration_url", pa.string(), "URL of the device's own configuration page."),
            column("primary_config_entry", pa.string(), "Main integration entry (integrations.entry_id)."),
            column("config_entries", STR_LIST, "Every integration entry that references the device."),
            column("labels", STR_LIST, "Label ids attached to the device (labels.label_id)."),
            json_column("identifiers", "Integration identifiers as a JSON array of [domain, id] pairs."),
            json_column("connections", "Connections (MAC, Zigbee, ...) as a JSON array of [type, value] pairs."),
            column("created_at", TS, "When the device was added."),
            column("modified_at", TS, "When the device entry was last modified."),
        ]
    )

    class Meta:
        """Function metadata."""

        name = "devices_scan"
        description = "Scan backing the devices table"

    @classmethod
    def rows(cls, conn: Connection) -> list[dict[str, Any]]:
        """Read the ``config/device_registry/list`` WebSocket command."""
        keys = (
            "id", "name", "name_by_user", "manufacturer", "model", "model_id", "sw_version", "hw_version",
            "serial_number", "area_id", "via_device_id", "entry_type", "disabled_by", "configuration_url",
            "primary_config_entry",
        )  # fmt: skip
        out = []
        for d in ws_command(conn, "config/device_registry/list") or []:
            row: dict[str, Any] = {k: opt_str(d.get(k)) for k in keys}
            row["display_name"] = row["name_by_user"] or row["name"]
            row["config_entries"] = str_list(d.get("config_entries"))
            row["labels"] = str_list(d.get("labels"))
            row["identifiers"] = to_json(d.get("identifiers"))
            row["connections"] = to_json(d.get("connections"))
            row["created_at"] = parse_time(d.get("created_at"))
            row["modified_at"] = parse_time(d.get("modified_at"))
            out.append(row)
        return out


@bind_fixed_schema
@init_single_worker
class AreasSource(_Source):
    """Rows for the ``areas`` table (area registry)."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(
        [
            column("area_id", pa.string(), "Area id, e.g. 'living_room'.", nullable=False),
            column("name", pa.string(), "Area name, e.g. 'Living Room'."),
            column("floor_id", pa.string(), "Floor the area is on (floors.floor_id)."),
            column("icon", pa.string(), "Icon, e.g. 'mdi:sofa'."),
            column("picture", pa.string(), "URL of the area's picture."),
            column("aliases", STR_LIST, "Alternative names used by voice assistants."),
            column("labels", STR_LIST, "Label ids attached to the area (labels.label_id)."),
            column("temperature_entity_id", pa.string(), "Sensor chosen as the area's temperature."),
            column("humidity_entity_id", pa.string(), "Sensor chosen as the area's humidity."),
            column("created_at", TS, "When the area was created."),
            column("modified_at", TS, "When the area was last modified."),
        ]
    )

    class Meta:
        """Function metadata."""

        name = "areas_scan"
        description = "Scan backing the areas table"

    @classmethod
    def rows(cls, conn: Connection) -> list[dict[str, Any]]:
        """Read the ``config/area_registry/list`` WebSocket command."""
        keys = ["area_id", "name", "floor_id", "icon", "picture", "temperature_entity_id", "humidity_entity_id"]
        return [
            {
                **{k: opt_str(a.get(k)) for k in keys},
                "aliases": sorted(str_list(a.get("aliases")) or []),
                "labels": str_list(a.get("labels")),
                "created_at": parse_time(a.get("created_at")),
                "modified_at": parse_time(a.get("modified_at")),
            }
            for a in ws_command(conn, "config/area_registry/list") or []
        ]


@bind_fixed_schema
@init_single_worker
class FloorsSource(_Source):
    """Rows for the ``floors`` table (floor registry)."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(
        [
            column("floor_id", pa.string(), "Floor id, e.g. 'ground_floor'.", nullable=False),
            column("name", pa.string(), "Floor name."),
            column("level", pa.int32(), "Storey number counted from the ground floor (0); negative is below ground."),
            column("icon", pa.string(), "Icon, e.g. 'mdi:home-floor-1'."),
            column("aliases", STR_LIST, "Alternative names used by voice assistants."),
            column("created_at", TS, "When the floor was created."),
            column("modified_at", TS, "When the floor was last modified."),
        ]
    )

    class Meta:
        """Function metadata."""

        name = "floors_scan"
        description = "Scan backing the floors table"

    @classmethod
    def rows(cls, conn: Connection) -> list[dict[str, Any]]:
        """Read the ``config/floor_registry/list`` WebSocket command."""
        return [
            {
                "floor_id": opt_str(f.get("floor_id")),
                "name": opt_str(f.get("name")),
                "level": f.get("level"),
                "icon": opt_str(f.get("icon")),
                "aliases": sorted(str_list(f.get("aliases")) or []),
                "created_at": parse_time(f.get("created_at")),
                "modified_at": parse_time(f.get("modified_at")),
            }
            for f in ws_command(conn, "config/floor_registry/list") or []
        ]


@bind_fixed_schema
@init_single_worker
class LabelsSource(_Source):
    """Rows for the ``labels`` table (label registry)."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(
        [
            column("label_id", pa.string(), "Label id, e.g. 'energy_hog'.", nullable=False),
            column("name", pa.string(), "Label name."),
            column("color", pa.string(), "Display color, e.g. 'red' or '#ff0000'."),
            column("icon", pa.string(), "Icon, e.g. 'mdi:flash'."),
            column("description", pa.string(), "Free-text description."),
            column("created_at", TS, "When the label was created."),
            column("modified_at", TS, "When the label was last modified."),
        ]
    )

    class Meta:
        """Function metadata."""

        name = "labels_scan"
        description = "Scan backing the labels table"

    @classmethod
    def rows(cls, conn: Connection) -> list[dict[str, Any]]:
        """Read the ``config/label_registry/list`` WebSocket command."""
        keys = ["label_id", "name", "color", "icon", "description"]
        return [
            {
                **{k: opt_str(lb.get(k)) for k in keys},
                "created_at": parse_time(lb.get("created_at")),
                "modified_at": parse_time(lb.get("modified_at")),
            }
            for lb in ws_command(conn, "config/label_registry/list") or []
        ]


@bind_fixed_schema
@init_single_worker
class IntegrationsSource(_Source):
    """Rows for the ``integrations`` table (config entries)."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(
        [
            column("entry_id", pa.string(), "Config entry id, referenced by entities and devices.", nullable=False),
            column("domain", pa.string(), "Integration domain, e.g. 'hue', 'met'."),
            column("title", pa.string(), "Title shown in Settings > Devices & services."),
            column("source", pa.string(), "How it was set up: 'user', 'zeroconf', 'import', ..."),
            column("state", pa.string(), "'loaded', 'setup_error', 'setup_retry', 'not_loaded', ..."),
            column("reason", pa.string(), "Error text when state is not 'loaded'."),
            column("disabled_by", pa.string(), "Why the entry is disabled; NULL = enabled."),
            column("supports_options", pa.bool_(), "Whether the entry has an options flow."),
            column("supports_unload", pa.bool_(), "Whether the entry can be reloaded without a restart."),
            column("supports_remove_device", pa.bool_(), "Whether devices can be removed from it."),
            column("supports_reconfigure", pa.bool_(), "Whether it has a reconfigure flow."),
            column("pref_disable_new_entities", pa.bool_(), "New entities are added disabled."),
            column("pref_disable_polling", pa.bool_(), "Polling for updates is turned off."),
            column("num_subentries", pa.int32(), "Number of sub-entries."),
            column("created_at", TS, "When the entry was created."),
            column("modified_at", TS, "When the entry was last modified."),
        ]
    )

    class Meta:
        """Function metadata."""

        name = "integrations_scan"
        description = "Scan backing the integrations table"

    @classmethod
    def rows(cls, conn: Connection) -> list[dict[str, Any]]:
        """Read the ``config_entries/get`` WebSocket command."""
        text = ["entry_id", "domain", "title", "source", "state", "reason", "disabled_by"]
        flags = (
            "supports_options", "supports_unload", "supports_remove_device", "supports_reconfigure",
            "pref_disable_new_entities", "pref_disable_polling",
        )  # fmt: skip
        return [
            {
                **{k: opt_str(e.get(k)) for k in text},
                **{k: e.get(k) for k in flags},
                "num_subentries": e.get("num_subentries"),
                "created_at": parse_time(e.get("created_at")),
                "modified_at": parse_time(e.get("modified_at")),
            }
            for e in ws_command(conn, "config_entries/get") or []
        ]


# ------------------------------------------------------------- services & instance


@bind_fixed_schema
@init_single_worker
class ServicesSource(_Source):
    """Rows for the ``services`` table (actions)."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(
        [
            column("domain", pa.string(), "Domain of the action, e.g. 'light'.", nullable=False),
            column("service", pa.string(), "Action name within the domain, e.g. 'turn_on'.", nullable=False),
            column("name", pa.string(), "Human-readable name."),
            column("description", pa.string(), "What the action does."),
            column("field_names", STR_LIST, "Names of the data fields it accepts, sorted."),
            json_column("fields", "Field definitions (description, example, selector) as a JSON object."),
            json_column("target", "Which entities/devices/areas it can target, as JSON; NULL = no target."),
            column("response", pa.string(), "Whether it returns data: 'none', 'optional' or 'only'."),
        ]
    )

    class Meta:
        """Function metadata."""

        name = "services_scan"
        description = "Scan backing the services table"

    @classmethod
    def rows(cls, conn: Connection) -> list[dict[str, Any]]:
        """Read ``GET /api/services``."""
        out = []
        for group in RestClient(conn).get_json("/api/services") or []:
            domain = group.get("domain")
            for service, spec in sorted((group.get("services") or {}).items()):
                spec = spec or {}
                response = spec.get("response")
                mode = "none" if not response else ("optional" if response.get("optional") else "only")
                fields = spec.get("fields") or {}
                out.append(
                    {
                        "domain": domain,
                        "service": service,
                        "name": opt_str(spec.get("name")),
                        "description": opt_str(spec.get("description")),
                        "field_names": sorted(fields),
                        "fields": to_json(fields),
                        "target": to_json(spec.get("target")),
                        "response": mode,
                    }
                )
        return out


@bind_fixed_schema
@init_single_worker
class ConfigSource(_Source):
    """The single row of the ``config`` table."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(
        [
            column("location_name", pa.string(), "Name of the home."),
            column("version", pa.string(), "Home Assistant version, e.g. '2026.11.3'."),
            column("state", pa.string(), "'RUNNING', 'STARTING', 'NOT_RUNNING' or 'STOPPING'."),
            column("latitude", pa.float64(), "Home latitude in degrees."),
            column("longitude", pa.float64(), "Home longitude in degrees."),
            column("elevation", pa.float64(), "Home elevation in meters."),
            column("radius", pa.float64(), "Radius of the home zone in meters."),
            column("time_zone", pa.string(), "IANA time zone, e.g. 'Europe/Amsterdam'."),
            column("country", pa.string(), "ISO 3166 country code."),
            column("language", pa.string(), "Language code, e.g. 'en'."),
            column("currency", pa.string(), "ISO 4217 currency code."),
            column("temperature_unit", pa.string(), "Temperature unit, e.g. '°C'."),
            column("length_unit", pa.string(), "Length unit, e.g. 'km'."),
            column("internal_url", pa.string(), "URL on the local network, if configured."),
            column("external_url", pa.string(), "URL from the internet, if configured."),
            column("recovery_mode", pa.bool_(), "Whether Home Assistant started in recovery mode."),
            column("safe_mode", pa.bool_(), "Whether custom integrations are disabled."),
            column("components", STR_LIST, "Loaded integrations and platforms, sorted."),
            json_column("unit_system", "Every unit of the configured unit system, as a JSON object."),
            column(
                "writes_enabled",
                pa.bool_(),
                "Whether this attachment may perform actions (allow_writes); call_service, "
                "call_service_rows and fire_event fail when false.",
                nullable=False,
            ),
        ]
    )

    class Meta:
        """Function metadata."""

        name = "config_scan"
        description = "Scan backing the config table"

    @classmethod
    def rows(cls, conn: Connection) -> list[dict[str, Any]]:
        """Read ``GET /api/config``."""
        c = RestClient(conn).get_json("/api/config") or {}
        units = c.get("unit_system") or {}
        return [
            {
                **{k: opt_str(c.get(k)) for k in ("location_name", "version", "state", "time_zone", "country")},
                "language": opt_str(c.get("language")),
                **{k: numeric(c.get(k)) for k in ("latitude", "longitude", "elevation", "radius")},
                "currency": opt_str(c.get("currency")),
                "temperature_unit": opt_str(units.get("temperature")),
                "length_unit": opt_str(units.get("length")),
                "internal_url": opt_str(c.get("internal_url")),
                "external_url": opt_str(c.get("external_url")),
                "recovery_mode": c.get("recovery_mode"),
                "safe_mode": c.get("safe_mode"),
                "components": sorted(str_list(c.get("components")) or []),
                "unit_system": to_json(units),
                "writes_enabled": conn.allow_writes,
            }
        ]


@bind_fixed_schema
@init_single_worker
class CalendarsSource(_Source):
    """Rows for the ``calendars`` table."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(
        [
            column("entity_id", pa.string(), "Calendar entity id, for calendar_events().", nullable=False),
            column("name", pa.string(), "Calendar name."),
        ]
    )

    class Meta:
        """Function metadata."""

        name = "calendars_scan"
        description = "Scan backing the calendars table"

    @classmethod
    def rows(cls, conn: Connection) -> list[dict[str, Any]]:
        """Read ``GET /api/calendars``."""
        return [
            {"entity_id": c.get("entity_id"), "name": opt_str(c.get("name"))}
            for c in RestClient(conn).get_json("/api/calendars") or []
        ]


@bind_fixed_schema
@init_single_worker
class EventTypesSource(_Source):
    """Rows for the ``event_types`` table."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(
        [
            column("event_type", pa.string(), "Event type, e.g. 'state_changed'.", nullable=False),
            column("listener_count", pa.int32(), "Number of listeners subscribed to it."),
        ]
    )

    class Meta:
        """Function metadata."""

        name = "event_types_scan"
        description = "Scan backing the event_types table"

    @classmethod
    def rows(cls, conn: Connection) -> list[dict[str, Any]]:
        """Read ``GET /api/events``."""
        return [
            {"event_type": e.get("event"), "listener_count": e.get("listener_count")}
            for e in RestClient(conn).get_json("/api/events") or []
        ]


@bind_fixed_schema
@init_single_worker
class StatisticIdsSource(_Source):
    """Rows for the ``statistic_ids`` table (long-term statistics catalog)."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(
        [
            column("statistic_id", pa.string(), "Statistic id: an entity id or 'domain:name'.", nullable=False),
            column("name", pa.string(), "Display name, if set."),
            column("source", pa.string(), "'recorder' for entity statistics, or the importing integration."),
            column("unit_of_measurement", pa.string(), "Unit the statistic is stored in."),
            column("display_unit_of_measurement", pa.string(), "Unit shown in the UI."),
            column("unit_class", pa.string(), "Unit class, e.g. 'energy', 'temperature'."),
            column("has_mean", pa.bool_(), "Whether mean/min/max are recorded (measurements)."),
            column("has_sum", pa.bool_(), "Whether state/sum are recorded (meters)."),
            column("mean_type", pa.string(), "'none', 'arithmetic' or 'circular' (e.g. wind direction)."),
        ]
    )

    class Meta:
        """Function metadata."""

        name = "statistic_ids_scan"
        description = "Scan backing the statistic_ids table"

    @classmethod
    def rows(cls, conn: Connection) -> list[dict[str, Any]]:
        """Read the ``recorder/list_statistic_ids`` WebSocket command."""
        out = []
        for s in ws_command(conn, "recorder/list_statistic_ids") or []:
            mean_type = s.get("mean_type")
            has_mean = s.get("has_mean")
            if has_mean is None and mean_type is not None:
                has_mean = mean_type != 0
            out.append(
                {
                    "statistic_id": s.get("statistic_id"),
                    "name": opt_str(s.get("name")),
                    "source": opt_str(s.get("source")),
                    "unit_of_measurement": opt_str(s.get("statistics_unit_of_measurement")),
                    "display_unit_of_measurement": opt_str(s.get("display_unit_of_measurement")),
                    "unit_class": opt_str(s.get("unit_class")),
                    "has_mean": has_mean,
                    "has_sum": s.get("has_sum"),
                    "mean_type": MEAN_TYPES.get(mean_type, opt_str(mean_type))
                    if mean_type is not None
                    else ("arithmetic" if has_mean else "none"),
                }
            )
        return out


@bind_fixed_schema
@init_single_worker
class ErrorLogSource(_Source):
    """Rows for the ``error_log`` table."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(
        [
            column("line_number", pa.int32(), "1-based line number in the log.", nullable=False),
            column(
                "entry_line_number",
                pa.int32(),
                "1-based line number of the line that starts this log entry; a traceback's lines share it.",
                nullable=False,
            ),
            column("logged_at", TS, "When the entry was logged; NULL on continuation lines."),
            column(
                "log_level",
                pa.string(),
                "DEBUG, INFO, WARNING, ERROR or CRITICAL; NULL on continuation lines (tracebacks).",
            ),
            column("logger", pa.string(), "Logger name, e.g. 'homeassistant.components.nest'."),
            column("message", pa.string(), "The message after the logger name, or the whole continuation line."),
            column("line", pa.string(), "The raw line of home-assistant.log."),
        ]
    )

    class Meta:
        """Function metadata."""

        name = "error_log_scan"
        description = "Scan backing the error_log table"

    @classmethod
    def rows(cls, conn: Connection) -> list[dict[str, Any]]:
        """Read ``GET /api/error_log`` (administrators only)."""
        text = RestClient(conn).get_text("/api/error_log")
        local: dt.tzinfo | None = None  # Home Assistant's zone, for lines without an offset
        rows: list[dict[str, Any]] = []
        entry = 1
        for number, line in enumerate(text.splitlines(), start=1):
            m = LOG_LINE.match(line)
            if m is None:
                rows.append({"line_number": number, "entry_line_number": entry, "message": line, "line": line})
                continue
            entry = number
            stamp = dt.datetime.fromisoformat(m["time"] + (m["offset"] or ""))
            if stamp.tzinfo is None:
                if local is None:
                    config = RestClient(conn).get_json("/api/config") or {}
                    local = zone(opt_str(config.get("time_zone")))
                stamp = stamp.replace(tzinfo=local)
            rows.append(
                {
                    "line_number": number,
                    "entry_line_number": number,
                    "logged_at": stamp,
                    "log_level": m["level"],
                    "logger": m["logger"],
                    "message": m["message"],
                    "line": line,
                }
            )
        return rows


# 2026-12-02 13:31:31.436-05:00 WARNING (MainThread) [homeassistant.loader] message
# (Home Assistant before 2026.x wrote no UTC offset: that time is in its own zone.)
LOG_LINE = re.compile(
    r"^(?P<time>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?)(?P<offset>Z|[+-]\d{2}:?\d{2})? "
    r"(?P<level>DEBUG|INFO|WARNING|ERROR|CRITICAL) \((?P<thread>[^)]*)\) \[(?P<logger>[^\]]+)\] ?(?P<message>.*)$"
)


# --------------------------------------------------------------------- the tables


def _constraints(table: str, source: type[Any], primary_key: tuple[str, ...]) -> tuple[Any, ...]:
    """NOT NULL for every required column, plus the primary key."""
    records = [
        constraint_record(
            ["main"],
            table,
            f"{table}_{f.name}_nn",
            "NOT_NULL",
            [[f.name]],
            enforcement="ENFORCED",
            validation="ALL_ROWS",
        )
        for f in source.FIXED_SCHEMA
        if not f.nullable
    ]
    if primary_key:
        records.append(
            constraint_record(
                ["main"],
                table,
                f"{table}_pk",
                "PRIMARY_KEY",
                [[c] for c in primary_key],
                enforcement="ENFORCED",
                validation="ALL_ROWS",
            )
        )
    return tuple(records)


def _table(
    name: str,
    source: type[Any],
    *,
    executable: list[dict[str, Any]] | None = None,
    comment: str,
    title: str,
    keywords: str,
    doc_llm: str,
    doc_md: str,
    examples: list[tuple[str, str]],
    primary_key: tuple[str, ...] = (),
    category: str = "tables",
) -> Table:
    """Build a documented catalog table over ``source``."""
    schema: pa.Schema = source.FIXED_SCHEMA
    comments = {f.name: (f.metadata or {}).get(b"comment", b"").decode() for f in schema}
    return Table(
        name=name,
        function=source,
        comment=comment,
        column_comments=comments,
        constraints=_constraints(name, source, primary_key),
        tags={
            **object_tags(title=title, category=category, keywords=keywords, doc_llm=doc_llm, doc_md=doc_md),
            "vgi.example_queries": json.dumps([{"description": d, "sql": s} for d, s in examples]),
            **({"vgi.executable_examples": json.dumps(executable)} if executable else {}),
        },
    )


Q = "home_assistant.main"

TABLES: list[Table] = [
    _table(
        "states",
        StatesSource,
        comment="The current state of every entity: one row per entity, read live from Home Assistant.",
        title="Entity States",
        keywords="state, entity, sensor, current value, attributes, live, now, status",
        doc_llm=(
            "Current state of every Home Assistant entity, one row per entity_id, read live on every query "
            "(GET /api/states). `state` is text ('on', 'off', '21.5', 'unavailable'); `state_numeric` is the "
            "same value as a `DOUBLE` when it parses as a number, else NULL, so aggregate with it. `domain` is "
            "the entity_id prefix (sensor, light, switch, binary_sensor, climate, ...). `attributes` is JSON: "
            "read fields with `attributes->>'$.brightness'`. Common attributes: friendly_name and unit_of_measurement "
            "everywhere; lights have brightness (0-255) and color_mode; climate entities have temperature (the "
            "target setpoint), current_temperature, hvac_action, and target_temp_low/target_temp_high in range "
            "modes. A group (e.g. a light group) lists its members in attributes '$.entity_id', so count physical "
            "lights with `attributes->>'$.entity_id' IS NULL`. Join `entities` on entity_id for area/device/"
            "labels, or use the `entity_details` view, which does those joins for you."
        ),
        doc_md=(
            "## states\n\nThe live state of every entity, one row per entity id. Use `state_numeric` "
            "for math and the JSON `attributes` column for everything else an entity reports."
        ),
        examples=[
            ("How many entities each domain has", f"SELECT domain, count(*) AS n FROM {Q}.states GROUP BY domain"),
            (
                "Every light that is on, with its brightness",
                f"SELECT entity_id, attributes->>'$.brightness' AS brightness FROM {Q}.states "
                "WHERE domain = 'light' AND state = 'on'",
            ),
        ],
        primary_key=("entity_id",),
        executable=[
            {
                "name": "entity_ids_are_unique",
                "description": "Every entity id appears once, and its domain is the part before the dot",
                "sql": f"SELECT count(*) = count(DISTINCT entity_id) AND bool_and(entity_id LIKE domain || '.%') "
                f"AS consistent FROM {Q}.states",
                "expected_result": [{"consistent": "true"}],
            }
        ],
    ),
    _table(
        "entities",
        EntitiesSource,
        comment="The entity registry: platform, device, area, labels and enabled status of every entity.",
        title="Entity Registry",
        keywords="entity registry, platform, integration, device, area, labels, disabled, hidden",
        doc_llm=(
            "The entity registry (WebSocket config/entity_registry/list): one row per registered entity with "
            "the integration `platform`, `device_id` (join devices.id), `area_id` (join areas.area_id; when "
            "NULL the entity inherits the device's area), `labels` (list of label ids), `disabled_by` and "
            "`hidden_by`. Entities created in YAML without a unique_id are not in the registry, so prefer a "
            "LEFT JOIN from `states`."
        ),
        doc_md="## entities\n\nThe entity registry: which integration, device, area and labels each entity has.",
        examples=[
            (
                "Entities per integration, ignoring disabled ones",
                f"SELECT platform, count(*) AS n FROM {Q}.entities WHERE disabled_by IS NULL GROUP BY platform",
            ),
        ],
        primary_key=("entity_id",),
    ),
    _table(
        "devices",
        DevicesSource,
        comment="The device registry: manufacturer, model, firmware and area of every device.",
        title="Device Registry",
        keywords="device registry, manufacturer, model, firmware, hardware, area, zigbee, hub",
        doc_llm=(
            "The device registry (WebSocket config/device_registry/list): one row per device with "
            "`manufacturer`, `model`, `sw_version` (firmware), `area_id` (join areas.area_id) and "
            "`via_device_id` (the hub it connects through). `display_name` is the name shown in the UI. "
            "Entities reference devices by entities.device_id."
        ),
        doc_md="## devices\n\nThe device registry: manufacturer, model, firmware version and area of each device.",
        examples=[
            (
                "Devices per manufacturer",
                f"SELECT manufacturer, count(*) AS n FROM {Q}.devices GROUP BY manufacturer ORDER BY n DESC",
            ),
        ],
        primary_key=("id",),
    ),
    _table(
        "areas",
        AreasSource,
        comment="The area registry: rooms and zones of the home, with their floor.",
        title="Area Registry",
        keywords="area, room, zone, floor, location in home",
        doc_llm=(
            "The area registry (WebSocket config/area_registry/list): rooms such as 'kitchen'. `floor_id` "
            "joins floors.floor_id. Devices (devices.area_id) and entities (entities.area_id) are placed in areas."
        ),
        doc_md="## areas\n\nThe rooms of the home and the floor each is on.",
        examples=[("Every area with its floor", f"SELECT name, floor_id FROM {Q}.areas ORDER BY name")],
        primary_key=("area_id",),
    ),
    _table(
        "floors",
        FloorsSource,
        comment="The floor registry: the floors of the home and their level.",
        title="Floor Registry",
        keywords="floor, level, storey, building",
        doc_llm="The floor registry (WebSocket config/floor_registry/list). `level` 0 is the ground floor.",
        doc_md="## floors\n\nThe floors of the home, with level numbers (0 = ground).",
        examples=[("Floors from the bottom up", f"SELECT name, level FROM {Q}.floors ORDER BY level")],
        primary_key=("floor_id",),
    ),
    _table(
        "labels",
        LabelsSource,
        comment="The label registry: user-defined labels that tag entities, devices and areas.",
        title="Label Registry",
        keywords="label, tag, group, category",
        doc_llm=(
            "The label registry (WebSocket config/label_registry/list). Entities, devices and areas carry "
            "label ids in their `labels` list column: filter with `list_contains(labels, 'my_label')`."
        ),
        doc_md="## labels\n\nUser-defined labels. Match them with `list_contains(labels, label_id)`.",
        examples=[("Every label", f"SELECT label_id, name, color FROM {Q}.labels ORDER BY name")],
        primary_key=("label_id",),
    ),
    _table(
        "integrations",
        IntegrationsSource,
        comment="Configured integrations (config entries) and whether each loaded successfully.",
        title="Configured Integrations",
        keywords="integration, config entry, setup error, loaded, add-on, health",
        doc_llm=(
            "Configured integrations (WebSocket config_entries/get), one row per config entry. `state` is "
            "'loaded' when healthy; 'setup_error', 'setup_retry' or 'failed_unload' mean trouble, with "
            "details in `reason`. entities.config_entry_id joins entry_id."
        ),
        doc_md="## integrations\n\nConfigured integrations. Find broken ones with `WHERE state <> 'loaded'`.",
        examples=[
            (
                "Integrations that failed to load",
                f"SELECT domain, title, state, reason FROM {Q}.integrations WHERE state <> 'loaded'",
            )
        ],
        primary_key=("entry_id",),
    ),
    _table(
        "services",
        ServicesSource,
        comment="Every action (service) Home Assistant can perform, with its fields and target.",
        title="Available Actions",
        keywords="service, action, call service, fields, target, automation",
        doc_llm=(
            "Every action, formerly called a service, that call_service can invoke (GET /api/services). "
            "One row per (domain, service), e.g. ('light', 'turn_on'). `field_names` lists the data fields; "
            "`fields` has their full JSON definitions; `response` says whether it returns data."
        ),
        doc_md="## services\n\nEvery action (service) and the data fields it accepts.",
        examples=[
            (
                "Actions available for lights",
                f"SELECT service, field_names FROM {Q}.services WHERE domain = 'light' ORDER BY service",
            )
        ],
        primary_key=("domain", "service"),
    ),
    _table(
        "config",
        ConfigSource,
        comment="One row describing the Home Assistant instance: version, location, time zone and units.",
        title="Instance Configuration",
        keywords="config, version, location, time zone, unit system, components",
        doc_llm=(
            "Exactly one row about the instance (GET /api/config): `version`, `location_name`, `time_zone`, "
            "coordinates, units and the sorted list of loaded `components`."
        ),
        doc_md="## config\n\nOne row: version, location, time zone, units and loaded components.",
        examples=[("Version and time zone", f"SELECT version, time_zone, location_name FROM {Q}.config")],
        executable=[
            {
                "name": "config_is_one_row",
                "description": "The config table always has exactly one row, on any instance",
                "sql": f"SELECT count(*) = 1 AS one_row FROM {Q}.config",
                "expected_result": [{"one_row": "true"}],
            }
        ],
    ),
    _table(
        "calendars",
        CalendarsSource,
        comment="Calendar entities whose events calendar_events() can read.",
        title="Calendar Entities",
        keywords="calendar, schedule, events, agenda",
        doc_llm="Calendar entities (GET /api/calendars). Pass an entity_id to calendar_events().",
        doc_md="## calendars\n\nCalendar entities, for use with `calendar_events()`.",
        examples=[("Every calendar", f"SELECT entity_id, name FROM {Q}.calendars ORDER BY entity_id")],
        primary_key=("entity_id",),
    ),
    _table(
        "event_types",
        EventTypesSource,
        comment="Event types on the Home Assistant event bus and how many listeners each has.",
        title="Event Bus Types",
        keywords="event bus, event type, listeners, state_changed",
        doc_llm="Event types on the event bus (GET /api/events) with listener counts. Read live events with events().",
        doc_md="## event_types\n\nEvent types on the event bus and their listener counts.",
        examples=[
            (
                "Most-listened event types",
                f"SELECT event_type, listener_count FROM {Q}.event_types ORDER BY listener_count DESC LIMIT 5",
            )
        ],
        primary_key=("event_type",),
    ),
    _table(
        "statistic_ids",
        StatisticIdsSource,
        comment="Every long-term statistic the recorder keeps, with its unit and whether it has means or sums.",
        title="Statistics Catalog",
        keywords="statistics, long-term statistics, energy, recorder, meter, unit",
        doc_llm=(
            "The long-term statistics catalog (WebSocket recorder/list_statistic_ids). Use a statistic_id "
            "with statistics(). `has_mean` statistics (measurements) have mean/min/max; `has_sum` ones "
            "(energy and other meters) have state/sum/change."
        ),
        doc_md="## statistic_ids\n\nEvery long-term statistic, for use with `statistics()`.",
        examples=[
            (
                "Energy meters with long-term statistics",
                f"SELECT statistic_id, unit_of_measurement FROM {Q}.statistic_ids "
                "WHERE has_sum AND unit_class = 'energy'",
            )
        ],
        primary_key=("statistic_id",),
    ),
    _table(
        "error_log",
        ErrorLogSource,
        comment="The lines of Home Assistant's log file (home-assistant.log). Needs an administrator token.",
        title="Home Assistant Log",
        keywords="log, error log, warnings, troubleshooting, home-assistant.log",
        doc_llm=(
            "The lines of home-assistant.log (GET /api/error_log), one row per line, parsed into logged_at, "
            "log_level, logger and message. Count or filter entries with log_level = 'ERROR' (not LIKE on "
            "line, which also matches the word in messages). Traceback lines have NULL log_level and share the "
            "entry_line_number of the entry they belong to. Requires a token belonging to an administrator."
        ),
        doc_md=(
            "## error_log\n\nThe lines of `home-assistant.log`, parsed into time, level, logger and message. "
            "Administrators only."
        ),
        examples=[
            (
                "Errors and warnings per integration",
                f"SELECT logger, log_level, count(*) AS entries FROM {Q}.error_log "
                "WHERE log_level IN ('ERROR', 'WARNING') GROUP BY logger, log_level ORDER BY entries DESC",
            )
        ],
        primary_key=("line_number",),
        category="system",
    ),
]

TABLE_SOURCES: list[type[Any]] = [
    StatesSource,
    EntitiesSource,
    DevicesSource,
    AreasSource,
    FloorsSource,
    LabelsSource,
    IntegrationsSource,
    ServicesSource,
    ConfigSource,
    CalendarsSource,
    EventTypesSource,
    StatisticIdsSource,
    ErrorLogSource,
]
