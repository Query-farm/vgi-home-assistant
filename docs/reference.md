# vgi-home-assistant reference

The full catalog, configuration and deployment notes. The [README](../README.md) has the quick start.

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
| `config` | `GET /api/config` | the instance (exactly one row): version, location, time zone, units, and `writes_enabled` for this attachment |
| `calendars` | `GET /api/calendars` | calendar entity |
| `event_types` | `GET /api/events` | event type and its listener count |
| `statistic_ids` | `recorder/list_statistic_ids` (WS) | long-term statistic |
| `error_log` | `GET /api/error_log` | line of `home-assistant.log`, parsed into `logged_at`, `log_level`, `logger`, `message`; traceback lines share their entry's `entry_line_number` (administrators only) |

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
