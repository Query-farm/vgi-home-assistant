# Home Assistant for DuckDB (VGI worker)

Query your [Home Assistant](https://www.home-assistant.io) instance with SQL. This
[VGI](https://query.farm/vgi) worker exposes live entity states, the entity / device / area /
floor / label registries, recorder history, long-term statistics, the logbook, calendars and
the live event bus as DuckDB tables and functions, and, when you opt in, lets SQL perform
actions.

```sql
SELECT area_name, count(*) FILTER (state = 'on') AS lights_on
FROM home_assistant.main.entity_details
WHERE domain = 'light'
GROUP BY area_name;
```

## Quick start

**Prerequisites:** Python 3.14+ and [uv](https://docs.astral.sh/uv/), a Home Assistant
instance, and a long-lived access token (your profile in Home Assistant → **Security** →
**Long-lived access tokens**).

```bash
make build
export HA_TOKEN=eyJ...   # the long-lived access token
```

**DuckDB 2.0:**

```sql
SET allow_extension_repositories = 'allowed';
CREATE EXTENSION REPOSITORY IF NOT EXISTS query_farm WITH PREFIX 'https://duckdb-extensions.query.farm';
INSTALL vgi FROM query_farm;
LOAD vgi FROM query_farm;

ATTACH 'home_assistant' (TYPE vgi,
    LOCATION '/abs/path/to/vgi-home-assistant/.venv/bin/vgi-home-assistant-worker',
    url 'http://homeassistant.local:8123',
    token getenv('HA_TOKEN'));
```

**Haybarn 2.0.1 or newer:** `INSTALL vgi FROM community; LOAD vgi;` then the same `ATTACH`.

`LOCATION` is the command DuckDB runs; use an absolute path. `getenv()` keeps the token out
of your SQL text, and the `vgi` extension redacts it from `duckdb_databases()` and logs.

To attach under another name, or to attach several houses at once, use `AS`:

```sql
ATTACH 'home_assistant' AS cabin (TYPE vgi, LOCATION '...', url 'https://cabin.example.com', token getenv('CABIN_TOKEN'));
```

## Configuration

Each setting is an `ATTACH` option. If you leave it out, the worker falls back to an
environment variable, which suits servers and containers.

| ATTACH option | Environment | Default | Meaning |
|---|---|---|---|
| `url` | `HA_URL` (or `HASS_SERVER`) | (required) | Base URL, e.g. `http://homeassistant.local:8123`. A trailing `/api` is fine. |
| `token` | `HA_TOKEN` (or `HASS_TOKEN`) | (required) | Long-lived access token. Declared secret: masked and never logged. |
| `verify_tls` | `HA_VERIFY_TLS` | `true` | Verify the HTTPS certificate. Set `false` for self-signed certificates. |
| `timeout_seconds` | `HA_TIMEOUT_SECONDS` | `30` | Timeout for each request. |
| `allow_writes` | `HA_ALLOW_WRITES` | `false` | Enable `call_service`, `call_service_rows` and `fire_event`. |

## What's in the catalog

### Tables (live, read on every query, never cached)

| Table | Source | One row per |
|---|---|---|
| `states` | `GET /api/states` | entity: `state`, `state_numeric`, unit, `attributes` (JSON), timestamps, context |
| `entities` | entity registry (WS) | registered entity: platform, device, area, labels, disabled/hidden |
| `devices` | device registry (WS) | device: manufacturer, model, firmware, area, hub (`via_device_id`) |
| `areas` · `floors` · `labels` | registries (WS) | area / floor / label |
| `integrations` | `config_entries/get` (WS) | config entry, with `state` (`loaded`, `setup_retry`, …) and `reason` |
| `services` | `GET /api/services` | action: fields, target, whether it returns data |
| `config` | `GET /api/config` | the instance (exactly one row): version, location, time zone, units |
| `calendars` | `GET /api/calendars` | calendar entity |
| `event_types` | `GET /api/events` | event type and its listener count |
| `statistic_ids` | `recorder/list_statistic_ids` (WS) | long-term statistic |
| `error_log` | `GET /api/error_log` | line of `home-assistant.log` (administrators only) |

**View** `entity_details` joins `states` with the entity, device, area and floor registries.
An entity's area is its own if set, otherwise its device's, exactly as the Home Assistant UI
resolves it.

### Table functions

| Function | What it returns |
|---|---|
| `history(entity_ids, start_time := now()-24h, end_time := now(), include_attributes := false, significant_changes_only := false)` | Recorded state changes. The first row per entity is the state in effect at `start_time`. Streams one day per batch. |
| `statistics(statistic_ids, start_time := now()-7d, end_time := now(), period := 'hour')` | Long-term statistics per `5minute`/`hour`/`day`/`week`/`month`: `mean`/`min`/`max` for measurements, `state`/`sum`/`change` for meters (energy, gas, water). |
| `logbook(start_time := now()-24h, end_time := now(), entity_ids := NULL)` | Logbook entries, with `context_*` columns that say what caused each one (which automation, which user). |
| `calendar_events(calendars, start_time := now(), end_time := start+7d)` | Calendar events. Recurring events are expanded. All-day events start at local midnight in Home Assistant's time zone. |
| `events(event_type := NULL, duration_seconds := 10, max_events := 10000)` | Listens to the live event bus and returns what fired. |

`entity_ids`, `statistic_ids` and `calendars` take one id, a comma-separated list, or glob
patterns (`'sensor.*_temperature'`, `'light.*'`) matched against current entities.

### Scalars

| Function | Returns |
|---|---|
| `render_template(template)` | The rendered text of a Jinja2 template, using everything templates offer (`area_entities()`, `expand()`, …). |
| `entity_state(entity_id)` | Current state, or NULL for an unknown entity. |
| `entity_attribute(entity_id, attribute)` | One attribute: strings as-is, everything else as JSON text. |

Scalars look up each distinct value once per batch. They don't make one request per row.

### Actions (off unless `allow_writes`)

| Function | Effect |
|---|---|
| `call_service(domain, service, entity_id := NULL, data := NULL, return_response := false)` | Performs one action and returns the states it changed (or its response data). |
| `call_service_rows((SELECT domain, service, entity_id, data FROM ...))` | Performs one action per input row and reports `success`/`error` per row. A failure doesn't stop the rest. |
| `fire_event(event_type, data := NULL)` | Fires an event on the bus, e.g. to trigger an automation. |

The writes check runs when the query is planned, so a disallowed call fails before anything
is sent. Actions are never retried after a server error, because Home Assistant may already
have acted.

## Examples

```sql
-- Batteries running low, with the device they belong to.
SELECT device_name, name, state_numeric AS pct
FROM home_assistant.main.entity_details
WHERE device_class = 'battery' AND state_numeric < 20 ORDER BY pct;

-- Hourly average temperature over the last week.
SELECT time_bucket(INTERVAL 1 HOUR, last_changed) AS hour, avg(state_numeric) AS temp
FROM home_assistant.main.history('sensor.outside_temperature', start_time := now() - INTERVAL 7 DAY)
GROUP BY hour ORDER BY hour;

-- Daily energy use for the last 30 days (long-term statistics never expire).
SELECT "start"::DATE AS day, round(change, 2) AS kwh
FROM home_assistant.main.statistics('sensor.energy_consumption', period := 'day',
                                    start_time := now() - INTERVAL 30 DAY);

-- Why did the hallway light turn on?
SELECT "when", message, context_entity_id, context_user_id
FROM home_assistant.main.logbook(entity_ids := 'light.hallway') ORDER BY "when" DESC LIMIT 10;

-- Integrations that failed to load.
SELECT domain, title, state, reason FROM home_assistant.main.integrations WHERE state <> 'loaded';

-- Snapshot every state into a local table for later analysis.
CREATE TABLE snapshot AS SELECT now() AS taken_at, * FROM home_assistant.main.states;

-- With allow_writes: turn off every light that is on, and see what happened.
SELECT entity_id, success, error
FROM home_assistant.main.call_service_rows((
    SELECT 'light' AS domain, 'turn_off' AS service, entity_id
    FROM home_assistant.main.states WHERE domain = 'light' AND state = 'on'));
```

Notes:

- JSON columns (`attributes`, `fields`, `data`, …) are `VARCHAR`. Read them with
  `attributes->>'$.brightness'` or cast with `::JSON`.
- Times are `TIMESTAMP WITH TIME ZONE`. A plain `TIMESTAMP` argument is read in your session
  time zone.
- Raw history only goes back as far as the recorder keeps it (`purge_keep_days`, 10 days by
  default). Use `statistics()` for older data.

## Deploying

**Locally (recommended).** DuckDB starts the worker over stdio, and the worker calls Home
Assistant directly. Your token and your data stay on your network.

**As a shared HTTP service**, e.g. a container next to Home Assistant:

```bash
docker build -t vgi-home-assistant .
docker run -p 8000:8000 vgi-home-assistant          # health: HEAD /health
```

```sql
ATTACH 'home_assistant' (TYPE vgi, LOCATION 'https://workers.example.com/home_assistant',
    url 'http://homeassistant.local:8123', token getenv('HA_TOKEN'));
```

Each person who attaches supplies their own `url` and `token` at `ATTACH` time, and the worker
never stores them. Over HTTP, secret options travel encrypted inside the protocol's opaque
state. Put the service behind TLS and authentication. If you need remote access, prefer a
Cloudflare Tunnel or Tailscale with an access policy in front of the worker over exposing
Home Assistant itself.

**Least privilege.** Create a dedicated, non-administrator Home Assistant user for the token
when you don't need `error_log`, and leave `allow_writes` off unless you need it.

## Development

```bash
make check            # lint, unit tests, SQL tests over stdio/launch/http, metadata (vgi-lint)
make test-unit        # pytest
make test-sql         # SQL tests through DuckDB (TRANSPORT=stdio|launch|http)
make mock-ha          # run the offline mock Home Assistant (token: test-token)
make test-live HA_URL=http://homeassistant.local:8123 HA_TOKEN=...   # read-only smoke test, real instance
```

- `test/mock_ha/server.py` is an offline mock of the REST and WebSocket APIs, modeled on Home
  Assistant 2026.11. Its history and statistics are computed from the absolute hour, so any
  time window is deterministic. One instance runs in "flaky" mode (429 once per path) to
  exercise retries, and a separate instance takes the write tests.
- `test/sql/live.test` runs only when `HOME_ASSISTANT_LIVE_URL` is set. Its assertions hold on
  any instance, and it never writes.
- `test/live/onboard.py` onboards a throwaway Home Assistant dev instance and prints a token
  (`pip install homeassistant`, then `hass -c ./config`).
- Metadata quality is checked by [vgi-lint](https://github.com/Query-farm/vgi-lint-check)
  against the mock (`ci/with-mock-ha.sh`). Waivers are documented in `vgi-lint.toml`.

### Layout

```
src/home_assistant_worker/
  worker.py     catalog assembly, ATTACH options, entity_details view
  client.py     connection settings, REST client (retries, errors), WebSocket client
  tables.py     catalog tables (states and registries)
  history.py    history(), logbook(), statistics()
  live.py       calendar_events(), events()
  scalars.py    render_template(), entity_state(), entity_attribute()
  actions.py    call_service(), call_service_rows(), fire_event()
  convert.py    JSON -> Arrow conversions (timestamps, numbers, globs)
  timerange.py  time-range defaults and the chunk cursor
  meta.py       catalog metadata and helpers
test/mock_ha/   offline mock Home Assistant
test/sql/       sqllogictest suites (mock, actions, live)
tests/          pytest unit tests
examples/       VGI recipes from the starter template (not part of this worker)
```

Generated from [vgi-starter-python](https://github.com/Query-farm/vgi-starter-python) (template
1.4.1, commit `75f4027`). `make template-diff` shows upstream changes.

## License

0BSD, inherited from the starter template. Replace it with your own license as needed.
