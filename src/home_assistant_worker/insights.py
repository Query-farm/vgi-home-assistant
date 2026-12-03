"""More catalog tables: energy configuration, repairs, automation traces, people, zones and backups.

These follow the same pattern as :mod:`.tables`: one hidden scan per table that
reads Home Assistant live on every query. Several need an administrator token
(repairs, traces, backups); Home Assistant's own refusal is passed through.
"""

from __future__ import annotations

import re
from typing import Any, ClassVar

import pyarrow as pa
from vgi.catalog import Table
from vgi.table_function import bind_fixed_schema, init_single_worker

from .client import Connection, HomeAssistantError, RestClient, websocket, ws_command
from .convert import TS, numeric, opt_str, parse_time, str_list, to_json
from .meta import column, json_column
from .tables import STR_LIST, Q, _Source, _table

# ------------------------------------------------------------------ energy_sources

# (source type, preference key holding the statistic, flow, cost key, price-entity key, fixed-price key)
# Per source type: (preference key holding the statistic, flow, cost key, price-entity key, fixed-price key).
FlowSpec = tuple[str, str, str | None, str | None, str | None]
_FLOWS: dict[str, list[FlowSpec]] = {
    "grid": [
        ("stat_energy_from", "import", "stat_cost", "entity_energy_price", "number_energy_price"),
        ("stat_energy_to", "export", "stat_compensation", "entity_energy_price_export", "number_energy_price_export"),
    ],
    "solar": [("stat_energy_from", "production", None, None, None)],
    "battery": [
        ("stat_energy_from", "discharge", None, None, None),
        ("stat_energy_to", "charge", None, None, None),
    ],
    "home": [("stat_energy_to", "consumption", None, None, None)],
    "gas": [("stat_energy_from", "consumption", "stat_cost", "entity_energy_price", "number_energy_price")],
    "water": [("stat_energy_from", "consumption", "stat_cost", "entity_energy_price", "number_energy_price")],
}
# Home Assistant before 2026.11 kept every grid meter in flow_from / flow_to lists of one grid source.
_LEGACY_GRID: dict[str, FlowSpec] = {
    "flow_from": ("stat_energy_from", "import", "stat_cost", "entity_energy_price", "number_energy_price"),
    "flow_to": ("stat_energy_to", "export", "stat_compensation", "entity_energy_price", "number_energy_price"),
}


def energy_rows(prefs: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten ``energy/get_prefs`` into one row per configured statistic.

    Reads both the current layout (one grid source per connection, Home Assistant
    2026.11+) and the older one (one grid source with ``flow_from``/``flow_to`` lists).

    Args:
        prefs: The command's result: ``energy_sources``, ``device_consumption`` and
            ``device_consumption_water``.

    Returns:
        Rows for the ``energy_sources`` table, in the order the energy dashboard lists them.

    """
    rows: list[dict[str, Any]] = []

    def add(source_type: str, item: dict[str, Any], spec: FlowSpec) -> None:
        stat_key, flow, cost_key, entity_key, number_key = spec
        if not item.get(stat_key):
            return
        # The older layout named the export price keys like the import ones.
        entity_price = item.get(entity_key) if entity_key else None
        number_price = item.get(number_key) if number_key else None
        if flow == "export" and entity_key and entity_price is None:
            entity_price = item.get("entity_energy_price")
        if flow == "export" and number_key and number_price is None:
            number_price = item.get("number_energy_price")
        rows.append(
            {
                "position": len(rows) + 1,
                "source_type": source_type,
                "flow": flow,
                "statistic_id": item[stat_key],
                "name": opt_str(item.get("name")),
                "cost_statistic_id": opt_str(item.get(cost_key)) if cost_key else None,
                "price_entity_id": opt_str(entity_price),
                "fixed_price": numeric(number_price),
                "included_in_statistic": opt_str(item.get("included_in_stat")),
            }
        )

    for source in prefs.get("energy_sources") or []:
        kind = str(source.get("type") or "")
        if kind == "grid" and ("flow_from" in source or "flow_to" in source):
            for key, spec in _LEGACY_GRID.items():
                for item in source.get(key) or []:
                    add("grid", item, spec)
            continue
        for spec in _FLOWS.get(kind, []):
            add(kind, source, spec)
    for key, source_type in (("device_consumption", "device"), ("device_consumption_water", "device_water")):
        for item in prefs.get(key) or []:
            add(source_type, item, ("stat_consumption", "consumption", None, None, None))
    return rows


@bind_fixed_schema
@init_single_worker
class EnergySourcesSource(_Source):
    """Rows for the ``energy_sources`` table."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(
        [
            column("position", pa.int32(), "1-based order in the energy dashboard configuration.", nullable=False),
            column(
                "source_type",
                pa.string(),
                "'grid', 'solar', 'battery', 'home' (a whole-home meter), 'gas', 'water', 'device' (an "
                "individual device's electricity) or 'device_water' (an individual device's water).",
                nullable=False,
            ),
            column(
                "flow",
                pa.string(),
                "'import' (from the grid), 'export' (to the grid), 'production' (solar), 'charge' or "
                "'discharge' (battery), or 'consumption' (gas, water, devices).",
                nullable=False,
            ),
            column(
                "statistic_id",
                pa.string(),
                "The long-term statistic that meters this flow; pass it to statistics().",
                nullable=False,
            ),
            column("name", pa.string(), "Display name of the source or device, if one was set."),
            column(
                "cost_statistic_id",
                pa.string(),
                "Statistic holding the cost (or, for grid export, the compensation), if tracked.",
            ),
            column("price_entity_id", pa.string(), "Entity whose state is the current price per unit, if used."),
            column("fixed_price", pa.float64(), "Fixed price per unit, if one was configured."),
            column(
                "included_in_statistic",
                pa.string(),
                "For a device: the statistic of a parent device that already includes its consumption.",
            ),
        ]
    )

    class Meta:
        """Function metadata."""

        name = "energy_sources_scan"
        description = "Scan backing the energy_sources table"

    @classmethod
    def rows(cls, conn: Connection) -> list[dict[str, Any]]:
        """Read the ``energy/get_prefs`` WebSocket command (empty when the dashboard isn't set up)."""
        try:
            prefs = ws_command(conn, "energy/get_prefs")
        except HomeAssistantError as err:
            if "not_found" in str(err) or "No prefs" in str(err):
                return []
            raise
        return energy_rows(prefs or {})


# ------------------------------------------------------------------------- repairs

_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def _render(text: str | None, placeholders: dict[str, Any] | None) -> str | None:
    if text is None:
        return None
    values = placeholders or {}
    return _PLACEHOLDER.sub(lambda m: str(values.get(m.group(1), m.group(0))), text)


@bind_fixed_schema
@init_single_worker
class RepairsSource(_Source):
    """Rows for the ``repairs`` table."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(
        [
            column("domain", pa.string(), "Integration that raised the issue.", nullable=False),
            column("issue_id", pa.string(), "Issue id, unique within the domain.", nullable=False),
            column("severity", pa.string(), "'critical', 'error' or 'warning'."),
            column("title", pa.string(), "The issue's title as the Repairs dashboard shows it (English)."),
            column("description", pa.string(), "The issue's explanation (English, Markdown), if it has one."),
            column("is_fixable", pa.bool_(), "Whether Home Assistant offers a guided fix."),
            column("ignored", pa.bool_(), "Whether a user dismissed the issue."),
            column("created_at", TS, "When the issue was raised."),
            column("breaks_in_ha_version", pa.string(), "Home Assistant version that will break if unfixed."),
            column("learn_more_url", pa.string(), "Link to documentation about the issue."),
            column("translation_key", pa.string(), "Key of the issue's text in the integration's translations."),
            json_column("translation_placeholders", "Values substituted into the title and description."),
        ]
    )

    class Meta:
        """Function metadata."""

        name = "repairs_scan"
        description = "Scan backing the repairs table"

    @classmethod
    def rows(cls, conn: Connection) -> list[dict[str, Any]]:
        """Read ``repairs/list_issues`` and render each issue's text from the integration's translations."""
        with websocket(conn) as client:
            issues = (client.command("repairs/list_issues") or {}).get("issues") or []
            domains = sorted({str(i.get("issue_domain") or i.get("domain")) for i in issues if i.get("domain")})
            texts: dict[str, str] = {}
            if domains:
                try:
                    texts = (
                        client.command(
                            "frontend/get_translations", language="en", category="issues", integration=domains
                        )
                        or {}
                    ).get("resources") or {}
                except HomeAssistantError:
                    texts = {}
        out = []
        for i in issues:
            prefix = f"component.{i.get('issue_domain') or i.get('domain')}.issues.{i.get('translation_key')}"
            placeholders = i.get("translation_placeholders")
            out.append(
                {
                    "domain": i.get("domain"),
                    "issue_id": i.get("issue_id"),
                    "severity": opt_str(i.get("severity")),
                    "title": _render(texts.get(f"{prefix}.title"), placeholders),
                    "description": _render(texts.get(f"{prefix}.description"), placeholders),
                    "is_fixable": i.get("is_fixable"),
                    "ignored": i.get("ignored"),
                    "created_at": parse_time(i.get("created")),
                    "breaks_in_ha_version": opt_str(i.get("breaks_in_ha_version")),
                    "learn_more_url": opt_str(i.get("learn_more_url")),
                    "translation_key": opt_str(i.get("translation_key")),
                    "translation_placeholders": to_json(placeholders) if placeholders else None,
                }
            )
        return out


# -------------------------------------------------------------------------- traces


@bind_fixed_schema
@init_single_worker
class TracesSource(_Source):
    """Rows for the ``traces`` table."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(
        [
            column("domain", pa.string(), "'automation' or 'script'.", nullable=False),
            column(
                "item_id", pa.string(), "The automation's configuration id, or the script's object id.", nullable=False
            ),
            column(
                "entity_id",
                pa.string(),
                "The automation or script entity (e.g. automation.motion_light), when it can be resolved.",
            ),
            column("run_id", pa.string(), "Id of this run.", nullable=False),
            column("started_at", TS, "When the run started."),
            column("finished_at", TS, "When the run finished; NULL while it is still running."),
            column("state", pa.string(), "'running', 'stopped' or 'debugged'."),
            column(
                "script_execution",
                pa.string(),
                "How it ended: 'finished', 'failed_conditions' (a condition stopped it), 'error', 'aborted', "
                "'cancelled', 'failed_single' (already running), ...",
            ),
            column("trigger", pa.string(), "What triggered an automation run, e.g. 'state of binary_sensor.door'."),
            column("last_step", pa.string(), "Path of the last step reached, e.g. 'condition/0' or 'action/1'."),
            column("error", pa.string(), "Error message if the run failed."),
            column("context_id", pa.string(), "Context id; matches logbook context ids."),
        ]
    )

    class Meta:
        """Function metadata."""

        name = "traces_scan"
        description = "Scan backing the traces table"

    @classmethod
    def rows(cls, conn: Connection) -> list[dict[str, Any]]:
        """Read ``trace/list`` for automations and scripts, resolving entity ids from the entity registry."""
        with websocket(conn) as client:
            registry = client.command("config/entity_registry/list") or []
            runs = [*(client.command("trace/list", domain="automation") or [])]
            runs += client.command("trace/list", domain="script") or []
        by_unique = {
            (e.get("platform"), str(e.get("unique_id"))): e.get("entity_id")
            for e in registry
            if e.get("platform") in ("automation", "script")
        }
        out = []
        for t in runs:
            domain, item_id = t.get("domain"), str(t.get("item_id"))
            stamps = t.get("timestamp") or {}
            entity_id = by_unique.get((domain, item_id))
            if entity_id is None and domain == "script":
                entity_id = f"script.{item_id}"
            out.append(
                {
                    "domain": domain,
                    "item_id": item_id,
                    "entity_id": entity_id,
                    "run_id": opt_str(t.get("run_id")),
                    "started_at": parse_time(stamps.get("start")),
                    "finished_at": parse_time(stamps.get("finish")),
                    "state": opt_str(t.get("state")),
                    "script_execution": opt_str(t.get("script_execution")),
                    "trigger": opt_str(t.get("trigger")),
                    "last_step": opt_str(t.get("last_step")),
                    "error": opt_str(t.get("error")),
                    "context_id": opt_str((t.get("context") or {}).get("id")),
                }
            )
        out.sort(key=lambda r: (r["started_at"] is None, r["started_at"]), reverse=True)
        return out


# ------------------------------------------------------------------------- persons


@bind_fixed_schema
@init_single_worker
class PersonsSource(_Source):
    """Rows for the ``persons`` table."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(
        [
            column(
                "person_id", pa.string(), "Identifier of the person in Home Assistant's person storage.", nullable=False
            ),
            column("entity_id", pa.string(), "The person entity (e.g. person.ada), when it can be resolved."),
            column("name", pa.string(), "The person's name."),
            column("user_id", pa.string(), "Home Assistant user account linked to the person, if any."),
            column(
                "device_trackers",
                STR_LIST,
                "Device trackers whose location decides where the person is (home, away, a zone).",
            ),
            column("source", pa.string(), "'storage' (made in the UI) or 'yaml'."),
        ]
    )

    class Meta:
        """Function metadata."""

        name = "persons_scan"
        description = "Scan backing the persons table"

    @classmethod
    def rows(cls, conn: Connection) -> list[dict[str, Any]]:
        """Read ``person/list``, resolving entity ids from the entity registry."""
        with websocket(conn) as client:
            people = client.command("person/list") or {}
            registry = client.command("config/entity_registry/list") or []
        by_unique = {str(e.get("unique_id")): e.get("entity_id") for e in registry if e.get("platform") == "person"}
        out = []
        for source in ("storage", "config"):
            for p in people.get(source) or []:
                person_id = str(p.get("id"))
                out.append(
                    {
                        "person_id": person_id,
                        "entity_id": by_unique.get(person_id),
                        "name": opt_str(p.get("name")),
                        "user_id": opt_str(p.get("user_id")),
                        "device_trackers": str_list(p.get("device_trackers")) or [],
                        "source": "storage" if source == "storage" else "yaml",
                    }
                )
        return out


# --------------------------------------------------------------------------- zones


@bind_fixed_schema
@init_single_worker
class ZonesSource(_Source):
    """Rows for the ``zones`` table."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(
        [
            column("entity_id", pa.string(), "The zone entity, e.g. zone.home.", nullable=False),
            column("name", pa.string(), "Zone name."),
            column("latitude", pa.float64(), "Latitude of the zone centre, in decimal degrees."),
            column("longitude", pa.float64(), "Longitude of the zone centre, in decimal degrees."),
            column("radius_m", pa.float64(), "Radius in metres."),
            column("passive", pa.bool_(), "Passive zones are used only in automations, never as a person's state."),
            column("persons_inside", pa.int32(), "How many persons are in the zone now (the zone's state)."),
            column("persons", STR_LIST, "Person entities in the zone now."),
            column("icon", pa.string(), "Material Design icon, if set."),
        ]
    )

    class Meta:
        """Function metadata."""

        name = "zones_scan"
        description = "Scan backing the zones table"

    @classmethod
    def rows(cls, conn: Connection) -> list[dict[str, Any]]:
        """Read the ``zone.*`` entities from ``/api/states`` (includes zone.home and YAML zones)."""
        out = []
        for s in RestClient(conn).get_json("/api/states") or []:
            entity_id = str(s.get("entity_id", ""))
            if not entity_id.startswith("zone."):
                continue
            a = s.get("attributes") or {}
            count = numeric(s.get("state"))
            out.append(
                {
                    "entity_id": entity_id,
                    "name": opt_str(a.get("friendly_name")),
                    "latitude": numeric(a.get("latitude")),
                    "longitude": numeric(a.get("longitude")),
                    "radius_m": numeric(a.get("radius")),
                    "passive": a.get("passive"),
                    "persons_inside": int(count) if count is not None else None,
                    "persons": str_list(a.get("persons")) or [],
                    "icon": opt_str(a.get("icon")),
                }
            )
        return sorted(out, key=lambda r: r["entity_id"])


# ------------------------------------------------------------------------- backups


@bind_fixed_schema
@init_single_worker
class BackupsSource(_Source):
    """Rows for the ``backups`` table."""

    FIXED_SCHEMA: ClassVar[pa.Schema] = pa.schema(
        [
            column("backup_id", pa.string(), "Identifier of the backup archive (its slug).", nullable=False),
            column("name", pa.string(), "Backup name."),
            column("created_at", TS, "When the backup was made."),
            column("size_bytes", pa.int64(), "Size of the backup archive in bytes."),
            column("locations", STR_LIST, "Backup agents (locations) holding a copy, e.g. 'hassio.local'."),
            column("failed_locations", STR_LIST, "Agents the backup failed to upload to."),
            column("protected", pa.bool_(), "Whether the backup is password protected (encrypted)."),
            column("automatic", pa.bool_(), "Whether it was made by the automatic backup schedule."),
            column("database_included", pa.bool_(), "Whether the recorder database is included."),
            column("homeassistant_included", pa.bool_(), "Whether the Home Assistant configuration is included."),
            column("homeassistant_version", pa.string(), "Home Assistant version the backup was made with."),
            column("addons", STR_LIST, "Add-ons included (Home Assistant OS and Supervised only)."),
            column("folders", STR_LIST, "Folders included, e.g. 'media', 'share'."),
        ]
    )

    class Meta:
        """Function metadata."""

        name = "backups_scan"
        description = "Scan backing the backups table"

    @classmethod
    def rows(cls, conn: Connection) -> list[dict[str, Any]]:
        """Read the ``backup/info`` WebSocket command (administrators only)."""
        info = ws_command(conn, "backup/info") or {}
        out = []
        for b in info.get("backups") or []:
            agents = b.get("agents") or {}
            sizes = [int(v["size"]) for v in agents.values() if isinstance(v, dict) and v.get("size") is not None]
            protected = [bool(v.get("protected")) for v in agents.values() if isinstance(v, dict)]
            if not sizes and b.get("size") is not None:
                sizes = [int(float(b["size"]))]
            out.append(
                {
                    "backup_id": b.get("backup_id"),
                    "name": opt_str(b.get("name")),
                    "created_at": parse_time(b.get("date")),
                    "size_bytes": max(sizes) if sizes else None,
                    "locations": sorted(agents) or str_list(b.get("agent_ids")) or [],
                    "failed_locations": str_list(b.get("failed_agent_ids")) or [],
                    "protected": any(protected) if protected else b.get("protected"),
                    "automatic": b.get("with_automatic_settings"),
                    "database_included": b.get("database_included"),
                    "homeassistant_included": b.get("homeassistant_included"),
                    "homeassistant_version": opt_str(b.get("homeassistant_version")),
                    "addons": [str(a.get("slug") if isinstance(a, dict) else a) for a in b.get("addons") or []],
                    "folders": str_list(b.get("folders")) or [],
                }
            )
        return sorted(out, key=lambda r: (r["created_at"] is None, r["created_at"]), reverse=True)


# ---------------------------------------------------------------------- the tables

INSIGHT_TABLES: list[Table] = [
    _table(
        "energy_sources",
        EnergySourcesSource,
        comment="The energy dashboard configuration: which statistic meters grid import/export, solar, "
        "battery, gas, water and individual devices.",
        title="Energy Dashboard Sources",
        keywords="energy dashboard, grid, solar, battery, gas, water, import, export, consumption, kWh, cost",
        doc_llm=(
            "The energy dashboard configuration (WebSocket energy/get_prefs), one row per metered flow. "
            "`source_type` is grid, solar, battery, home, gas, water, device or device_water; `flow` is import "
            "or export (grid), production (solar), charge or discharge (battery), or consumption (the rest). "
            "`statistic_id` is the long-term statistic to read with statistics(), so you don't need to know "
            "the user's sensor names. For the amounts themselves use energy_usage(), which reads this "
            "configuration and the statistics in one call. Empty when the energy dashboard has not been set up."
        ),
        doc_md=(
            "## energy_sources\n\nWhat the energy dashboard measures: one row per grid, solar, battery, gas, "
            "water or device flow, with the statistic that meters it. Join `statistic_id` with `statistics()` "
            "to get the numbers without knowing the sensor names."
        ),
        examples=[
            (
                "Which statistics meter each kind of energy flow",
                f"SELECT source_type, flow, count(*) AS meters, string_agg(statistic_id, ', ') AS statistics "
                f"FROM {Q}.energy_sources GROUP BY source_type, flow ORDER BY source_type, flow",
            ),
        ],
        primary_key=("position",),
    ),
    _table(
        "repairs",
        RepairsSource,
        comment="Open issues on the Repairs dashboard: what Home Assistant says needs fixing.",
        title="Repair Issues",
        keywords="repairs, issues, problems, warnings, deprecated, breaking change, health, fix",
        doc_llm=(
            "Issues on the Repairs dashboard (WebSocket repairs/list_issues), one row per (domain, issue_id). "
            "`severity` is critical, error or warning; `title` and `description` are the English text the "
            "dashboard shows; `breaks_in_ha_version` warns of upcoming breakage; `ignored` is true when a user "
            "dismissed it, so filter `WHERE NOT ignored` for open issues. Needs an administrator token."
        ),
        doc_md=(
            "## repairs\n\nThe Repairs dashboard: integration problems, deprecations and upcoming breaking "
            "changes, with their English titles. Administrators only."
        ),
        examples=[
            (
                "Open issues, most severe first",
                f"SELECT domain, severity, title, breaks_in_ha_version FROM {Q}.repairs WHERE NOT ignored "
                "ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'error' THEN 1 ELSE 2 END, domain",
            ),
        ],
        primary_key=("domain", "issue_id"),
        category="system",
    ),
    _table(
        "traces",
        TracesSource,
        comment="Recent automation and script runs (traces): when each ran, what triggered it and how it ended.",
        title="Automation and Script Traces",
        keywords="automation trace, debug automation, why did my automation run, script run, trigger, condition",
        doc_llm=(
            "Stored runs of automations and scripts (WebSocket trace/list), newest first. `entity_id` is the "
            "automation or script entity; `trigger` says what started an automation; `script_execution` says "
            "how the run ended: 'finished' ran its actions, 'failed_conditions' was stopped by a condition, "
            "'error' failed (see `error`). Home Assistant keeps only the last few runs per automation (5 by "
            "default) and loses them on restart, so this answers 'why did it (not) run recently', not long-term "
            "history: use logbook() for that. Needs an administrator token."
        ),
        doc_md=(
            "## traces\n\nRecent runs of each automation and script: trigger, outcome and the step it reached. "
            "Use it to see why an automation did or didn't do anything. Only the last few runs are kept."
        ),
        examples=[
            (
                "How recent automation runs ended",
                f"SELECT entity_id, script_execution, count(*) AS runs, max(started_at) AS last_run "
                f"FROM {Q}.traces WHERE domain = 'automation' GROUP BY entity_id, script_execution "
                "ORDER BY entity_id, runs DESC",
            ),
        ],
        primary_key=("domain", "item_id", "run_id"),
        category="system",
    ),
    _table(
        "persons",
        PersonsSource,
        comment="The people Home Assistant tracks, their linked user and the device trackers that locate them.",
        title="People Tracked",
        keywords="person, people, presence, who is home, device tracker, user",
        doc_llm=(
            "People configured in Home Assistant (WebSocket person/list). Their location is the state of "
            "`entity_id` ('home', 'not_home' or a zone name): join states on entity_id for where each is now, "
            "or pass entity_id to history() for presence over time. `device_trackers` lists the trackers that "
            "decide the location."
        ),
        doc_md=(
            "## persons\n\nThe people Home Assistant tracks. Join `states` on `entity_id` to see who is home, "
            "or use `history()` for presence over time."
        ),
        examples=[
            (
                "Where everyone is now",
                f"SELECT p.name, s.state AS location, s.last_changed FROM {Q}.persons p "
                f"LEFT JOIN {Q}.states s ON s.entity_id = p.entity_id ORDER BY p.name",
            ),
        ],
        primary_key=("person_id",),
    ),
    _table(
        "zones",
        ZonesSource,
        comment="Zones (home and other places) with their location, radius and who is in them now.",
        title="Zones and Places",
        keywords="zone, geofence, location, home, presence, radius",
        doc_llm=(
            "Every zone entity (zone.*, from GET /api/states), including zone.home and zones defined in YAML: "
            "centre coordinates, `radius_m`, and `persons_inside`/`persons` for who is there now. A person's "
            "state is the zone's name when inside it."
        ),
        doc_md="## zones\n\nZones such as home, work or school: location, radius and who is in each now.",
        examples=[
            (
                "Zones that currently have someone in them",
                f"SELECT name, persons_inside, persons FROM {Q}.zones WHERE persons_inside > 0 ORDER BY name",
            ),
        ],
        primary_key=("entity_id",),
    ),
    _table(
        "backups",
        BackupsSource,
        comment="Backups Home Assistant knows about: when each was made, its size, contents and where it is stored.",
        title="Backup Archives",
        keywords="backup, snapshot, restore, last backup, storage, encrypted",
        doc_llm=(
            "Backups (WebSocket backup/info), newest first: `created_at`, `size_bytes`, `locations` (backup "
            "agents holding a copy) and `failed_locations` (uploads that failed), whether it is `protected` "
            "(encrypted), `automatic`, and what it contains. The most recent backup is `max(created_at)`. "
            "Needs an administrator token."
        ),
        doc_md=(
            "## backups\n\nEvery backup: when, how big, where it is stored and what it contains. Check that "
            "backups are recent and reach every location. Administrators only."
        ),
        examples=[
            (
                "Age of the latest backup and how many failed to upload",
                f"SELECT max(created_at) AS latest, count(*) AS backups, "
                f"count(*) FILTER (WHERE len(failed_locations) > 0) AS with_failed_uploads FROM {Q}.backups",
            ),
        ],
        primary_key=("backup_id",),
        category="system",
    ),
]
