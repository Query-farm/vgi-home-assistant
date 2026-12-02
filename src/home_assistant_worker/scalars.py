"""Scalar functions: ``render_template``, ``entity_state`` and ``entity_attribute``.

Scalars receive a whole column per call. Each distinct input value is looked up
once per batch, so ``SELECT entity_state(entity_id) FROM big_table`` makes one
request per batch (or per distinct template), not one per row.
"""

from __future__ import annotations

import json
import urllib.parse
from typing import Annotated, Any

import pyarrow as pa
from vgi.arguments import Attach, Param, Returns
from vgi.metadata import FunctionExample
from vgi.scalar_function import ScalarFunction

from .client import Connection, HomeAssistantError, RestClient
from .meta import object_tags

Q = "home_assistant.main"
# Above this many distinct entities in a batch, one GET /api/states beats many single GETs.
BULK_THRESHOLD = 8


def render_templates(rest: RestClient, templates: list[str | None]) -> list[str | None]:
    """Render each distinct template once; NULL stays NULL."""
    rendered: dict[str, str] = {}
    for tmpl in templates:
        if tmpl is not None and tmpl not in rendered:
            # Rendering has no side effects, so it is safe to retry.
            result = rest.post("/api/template", {"template": tmpl}, idempotent=True)
            rendered[tmpl] = result if isinstance(result, str) else json.dumps(result)
    return [None if t is None else rendered[t] for t in templates]


def lookup_states(rest: RestClient, entity_ids: list[str | None]) -> dict[str, dict[str, Any]]:
    """Fetch the state objects of the distinct ids; unknown ids are absent from the result."""
    wanted = {e for e in entity_ids if e}
    if not wanted:
        return {}
    if len(wanted) > BULK_THRESHOLD:
        return {s["entity_id"]: s for s in rest.get_json("/api/states") or [] if s.get("entity_id") in wanted}
    found: dict[str, dict[str, Any]] = {}
    for entity_id in wanted:
        try:
            found[entity_id] = rest.get_json(f"/api/states/{urllib.parse.quote(entity_id, safe='')}")
        except HomeAssistantError as err:
            if "HTTP 404" not in str(err):
                raise
    return found


def attribute_text(value: Any) -> str | None:
    """Render an attribute: strings as-is, everything else as JSON; missing as NULL."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False)


class RenderTemplate(ScalarFunction):
    """``render_template(template)``: render a Jinja2 template in Home Assistant."""

    class Meta:
        """Function metadata surfaced to DuckDB, agents and vgi-lint."""

        name = "render_template"
        description = "Render a Home Assistant Jinja2 template and return the text, e.g. '{{ states(...) }}'"
        tags = object_tags(
            title="Render Template",
            category="templates",
            keywords="template, jinja, jinja2, render, states(), area_name, expand, now",
            doc_llm=(
                "Render a Home Assistant Jinja2 template server-side (POST /api/template) and return the "
                "result as text. Everything templates can do is available: `states('sensor.x')`, "
                "`state_attr()`, `area_entities('kitchen')`, `area_name()`, `floor_areas()`, `label_entities()`, "
                "`expand()`, `is_state()`, filters. Each distinct template is rendered once per batch. "
                "NULL in, NULL out. A template error fails the query with Home Assistant's message. Cast "
                "the result yourself (e.g. `::DOUBLE`) when it is a number."
            ),
            doc_md=(
                "## render_template(template)\n\n"
                "Render a [template](https://www.home-assistant.io/docs/configuration/templating/) "
                "in Home Assistant and return the text."
            ),
        )
        examples = [
            FunctionExample(
                sql=f'SELECT {Q}.render_template(\'{{{{ states.light | selectattr("state", "eq", "on") '
                "| list | count }}') AS lights_on",
                description="Count the lights that are on with a template",
            ),
            FunctionExample(
                sql=(
                    f"SELECT entity_id, {Q}.render_template('{{{{ area_name(\"' || entity_id || '\") }}}}') AS area "
                    f"FROM {Q}.states WHERE domain = 'light'"
                ),
                description="The area of every light, using the area_name() template function",
            ),
        ]

    @classmethod
    def compute(
        cls,
        template: Annotated[pa.StringArray, Param(doc="Jinja2 template text; NULL in, NULL out.")],
        options: Annotated[dict[str, Any], Attach()],
    ) -> Annotated[pa.StringArray, Returns()]:
        """Render every distinct template in the column."""
        rest = RestClient(Connection.resolve(options))
        return pa.array(render_templates(rest, template.to_pylist()), type=pa.string())


class EntityState(ScalarFunction):
    """``entity_state(entity_id)``: the current state of an entity."""

    class Meta:
        """Function metadata surfaced to DuckDB, agents and vgi-lint."""

        name = "entity_state"
        description = "Current state of an entity as text, or NULL if it does not exist"
        tags = object_tags(
            title="Entity State",
            category="templates",
            keywords="state, current state, lookup, entity, value",
            doc_llm=(
                "Return the current state (text) of each entity id, read live; NULL for unknown entities "
                "or NULL input. Useful for looking up live state for entity ids that come from other data. "
                "For whole-house queries the states table is faster."
            ),
            doc_md="## entity_state(entity_id)\n\nCurrent state of an entity; NULL when it does not exist.",
        )
        examples = [
            FunctionExample(
                sql=f"SELECT {Q}.entity_state('sun.sun') AS sun",
                description="Whether the sun is above or below the horizon",
            ),
        ]

    @classmethod
    def compute(
        cls,
        entity_id: Annotated[pa.StringArray, Param(doc="Entity id, e.g. 'light.kitchen'; NULL in, NULL out.")],
        options: Annotated[dict[str, Any], Attach()],
    ) -> Annotated[pa.StringArray, Returns()]:
        """Look up every distinct entity in the column."""
        ids = entity_id.to_pylist()
        states = lookup_states(RestClient(Connection.resolve(options)), ids)
        return pa.array(
            [None if e is None or e not in states else states[e].get("state") for e in ids], type=pa.string()
        )


class EntityAttribute(ScalarFunction):
    """``entity_attribute(entity_id, attribute)``: one attribute of an entity."""

    class Meta:
        """Function metadata surfaced to DuckDB, agents and vgi-lint."""

        name = "entity_attribute"
        description = "One attribute of an entity's current state as text (non-strings as JSON)"
        tags = object_tags(
            title="Entity Attribute",
            category="templates",
            keywords="attribute, state attribute, brightness, temperature, lookup",
            doc_llm=(
                "Return one attribute of each entity's current state: strings as-is, numbers, lists and "
                "objects as JSON text (cast to `DOUBLE` or `JSON` as needed). NULL when the entity or attribute "
                "does not exist, or either input is NULL."
            ),
            doc_md="## entity_attribute(entity_id, attribute)\n\nOne attribute of an entity's current state.",
        )
        examples = [
            FunctionExample(
                sql=f"SELECT {Q}.entity_attribute('sun.sun', 'elevation')::DOUBLE AS sun_elevation",
                description="The sun's current elevation in degrees",
            ),
        ]

    @classmethod
    def compute(
        cls,
        entity_id: Annotated[pa.StringArray, Param(doc="Entity id; NULL in, NULL out.")],
        attribute: Annotated[pa.StringArray, Param(doc="Attribute name, e.g. 'brightness'; NULL in, NULL out.")],
        options: Annotated[dict[str, Any], Attach()],
    ) -> Annotated[pa.StringArray, Returns()]:
        """Look up every distinct entity in the column and pick the attribute."""
        ids = entity_id.to_pylist()
        names = attribute.to_pylist()
        states = lookup_states(RestClient(Connection.resolve(options)), ids)
        values: list[str | None] = []
        for e, name in zip(ids, names, strict=True):
            if e is None or name is None or e not in states:
                values.append(None)
            else:
                values.append(attribute_text((states[e].get("attributes") or {}).get(name)))
        return pa.array(values, type=pa.string())
