<p align="center">
  <a href="https://query.farm">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://query.farm/media-kit/logo/wordmark-dark.svg">
      <img src="https://query.farm/media-kit/logo/wordmark-light.svg" alt="Query.Farm" width="300">
    </picture>
  </a>
</p>

<h1 align="center">Query Home Assistant States, History And Energy In DuckDB</h1>

<p align="center">
  <a href="https://github.com/Query-farm/vgi-home-assistant/actions/workflows/ci.yml"><img src="https://github.com/Query-farm/vgi-home-assistant/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
  <a href="https://github.com/Query-farm/vgi-home-assistant/releases/latest"><img src="https://img.shields.io/github/v/release/Query-farm/vgi-home-assistant?sort=semver&color=45632F" alt="Latest release"></a>
  <a href="https://query.farm/products/orchard/connectors/home-assistant/"><img src="https://img.shields.io/badge/docs-Orchard-D9A441" alt="Documentation on Orchard"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-0BSD-blue" alt="License: 0BSD"></a>
  <a href="https://query.farm/vgi/"><img src="https://query.farm/media-kit/shields/vgi-worker.svg" alt="vgi worker: query.farm" height="20"></a>
</p>

<p align="center"><b>vgi-home-assistant</b> · a <a href="https://query.farm/vgi/">VGI</a> worker by <a href="https://query.farm">Query.Farm</a></p>

[Home Assistant](https://www.home-assistant.io) as SQL. This worker reads the REST and
WebSocket APIs of your Home Assistant instance and exposes them as DuckDB tables and
functions. You get live entity states, the entity, device, area, floor and label
registries, recorder history, long-term statistics (energy), the logbook, calendars and
the live event bus, the energy dashboard's numbers, repairs, automation traces and backups.
Everything is read live and never cached. Actions that change the house (`call_service`,
`fire_event`, importing statistics) are refused unless you attach with `allow_writes`.

<p align="center">
  <a href="https://query.farm/products/orchard/connectors/home-assistant/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://query.farm/media-kit/products/orchard/orchard-banner-dark.png">
      <img src="https://query.farm/media-kit/products/orchard/orchard-banner-light.png" alt="Documentation and hosting on Orchard: every function and table with runnable examples; run it yourself or let Query.Farm host it" width="640">
    </picture>
  </a>
</p>

## Quick start

Create a long-lived access token in Home Assistant (your profile, **Security** tab), then:

```sql
SET allow_extension_repositories = 'allowed';

CREATE EXTENSION REPOSITORY IF NOT EXISTS query_farm
    WITH PREFIX 'https://duckdb-extensions.query.farm';

INSTALL vgi FROM query_farm;
LOAD vgi FROM query_farm;

ATTACH 'home_assistant' AS home_assistant (
  TYPE vgi,
  LOCATION 'uvx --from git+https://github.com/Query-farm/vgi-home-assistant@v0.2.0 vgi-home-assistant-worker',
  url 'http://homeassistant.local:8123',
  token getenv('HA_TOKEN')
);

-- Lights that are on, per room (an entity's area falls back to its device's area)
SELECT area_name, count(*) AS lights_on
FROM home_assistant.main.entity_details
WHERE domain = 'light' AND state = 'on'
GROUP BY area_name
ORDER BY lights_on DESC;

-- Hourly average outside temperature over the last week, from the recorder
SELECT time_bucket(INTERVAL 1 HOUR, last_changed) AS hour, avg(state_numeric) AS temp
FROM home_assistant.main.history('sensor.outside_temperature',
                                 start_time := now() - INTERVAL 7 DAY)
GROUP BY hour
ORDER BY hour;

-- Grid import vs export per day for the last 30 days, from the energy dashboard
SELECT "start"::DATE AS day, flow, round(sum(amount), 2) AS kwh
FROM home_assistant.main.energy_usage(period := 'day')
WHERE source_type = 'grid'
GROUP BY ALL
ORDER BY day, flow;
```

### No Home Assistant? Try the demo

A read-only mock Home Assistant runs on Cloudflare Workers with generated data (lights,
sensors, an energy dashboard with solar, repairs, automation traces, backups). Its token is
public:

```sql
ATTACH 'home_assistant' AS demo (
  TYPE vgi,
  LOCATION 'uvx --from git+https://github.com/Query-farm/vgi-home-assistant@v0.2.0 vgi-home-assistant-worker',
  url 'https://home-assistant-demo.vgi.query.farm',
  token 'demo'
);

SELECT flow, round(sum(amount), 1) AS kwh
FROM demo.main.energy_usage(period := 'day')
GROUP BY flow;
```

The demo is the same mock the tests use (`test/mock_ha/core.py`, served by
`test/mock_ha/cf_worker.py`). It refuses actions, events and imports.

## Connect to Home Assistant

Settings are `ATTACH` options. When one is left out, the worker reads the environment
variable instead, which suits servers and containers.

| ATTACH option | Environment | Meaning |
|---|---|---|
| `url` | `HA_URL` | Base URL of the instance, e.g. `http://homeassistant.local:8123`. A trailing `/api` is fine. |
| `token` | `HA_TOKEN` | Long-lived access token. Declared secret: redacted in `duckdb_databases()` and never logged or put in table-function state. |
| `verify_tls` | `HA_VERIFY_TLS` | Verify the HTTPS certificate (default `true`). Set `false` for self-signed certificates. |
| `timeout_seconds` | `HA_TIMEOUT_SECONDS` | Timeout for each request (default `30`). |
| `allow_writes` | `HA_ALLOW_WRITES` | Enable `call_service`, `call_service_rows`, `fire_event` and the statistics import (default `false`). |

Attach several houses at once by giving each its own alias and `url`. Home Assistant is
self-hosted, so run the worker where it can reach your instance: on the same network, or
through a tunnel such as Cloudflare Tunnel or Tailscale.

## What's in the catalog

| Kind | Objects |
|---|---|
| Live tables | `states`, `entities`, `devices`, `areas`, `floors`, `labels`, `integrations`, `services`, `config`, `calendars`, `event_types`, `statistic_ids`, `persons`, `zones`, `energy_sources` |
| System health | `repairs`, `traces` (recent automation and script runs), `backups`, `error_log` |
| View | `entity_details`: states joined with every registry (area, floor, device, integration) |
| Recorder | `history(entity_ids, ...)`, `statistics(statistic_ids, period := ...)`, `logbook(...)` |
| Energy | `energy_usage(period := ...)`: grid import/export, solar, battery, gas, water and devices, with costs, from the energy dashboard configuration |
| Live | `calendar_events(calendars, ...)`, `events(event_type := ..., duration_seconds := ...)` |
| Scalars | `render_template(template)`, `entity_state(entity_id)`, `entity_attribute(entity_id, attribute)` |
| Actions (`allow_writes`) | `call_service(domain, service, ...)`, `call_service_rows((SELECT ...))`, `fire_event(event_type, ...)`, `COPY … TO 'statistic_id' (FORMAT 'home_assistant.statistics')` to backfill long-term statistics |

Arguments that take entity ids accept one id, a comma-separated list, or globs such as
`'sensor.*_temperature'`.

## Documentation

- **[Orchard: Query Home Assistant States, History And Energy In DuckDB](https://query.farm/products/orchard/connectors/home-assistant/)**: every function and table, with examples you can run, and setup for each way to run the worker (release binary, signed Docker image, or your own server).
- [Catalog reference](https://query.farm/products/orchard/connectors/home-assistant/#catalog): the full list of functions and tables with their arguments and columns.
- [Reference in this repository](docs/reference.md): configuration, every table and function, more examples, and deployment (stdio, HTTP, Docker).
- [What is VGI?](https://query.farm/vgi/): the protocol that connects workers like this one to DuckDB.

<p align="center">
  <a href="https://query.farm/vgi/"><img src="https://query.farm/media-kit/products/vgi/vgi-logo.png" alt="VGI: Vector Gateway Interface" width="160"></a>
</p>

## Development

```bash
make check       # ruff, mypy, pydoclint, unit tests, SQL tests over stdio/launch/http, vgi-lint
make test-unit   # pytest
make test-sql    # SQL tests through haybarn-unittest against the offline mock Home Assistant
make test-live HA_URL=http://homeassistant.local:8123 HA_TOKEN=...   # read-only, real instance
make mock-ha     # run the mock Home Assistant (REST + WebSocket; token test-token)
make lint-ai     # agent assessment: an agent solves vgi-agent-tests.yaml from the metadata
```

## License

0BSD, see [LICENSE](LICENSE). Written by [Query.Farm](https://query.farm).

Copyright 2026 Query Farm LLC - https://query.farm
