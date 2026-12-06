# Changelog

## 0.2.1 (2026-12-06)

- Dependency updates:
  - Bump the python group with 2 updates (#1)
  - Bump the actions group with 4 updates (#2)

## 0.2.0 (2026-12-02)

- `energy_sources` table and `energy_usage()` function: the energy dashboard's configuration
  and its numbers per period (grid import/export, solar, battery, gas, water, devices, with
  costs), without needing sensor names. Reads Home Assistant 2026.11's grid layout and the
  older one.
- `repairs`, `traces`, `backups` tables (new "System health" category, with `error_log`) and
  `persons`, `zones` tables.
- `COPY … TO '<statistic_id>' (FORMAT 'home_assistant.statistics')` imports hourly long-term
  statistics, e.g. a utility's CSV. Needs `allow_writes`.
- The mock Home Assistant is split into a framework-free core (`test/mock_ha/core.py`) shared
  by the aiohttp test server and a Cloudflare Workers deployment (the public read-only demo).

## 0.1.1 (2026-12-02)

- A missing URL or token now says "Missing Home Assistant credentials", so tools (and
  vgi-lint's example verification) recognize it as a credentials prompt, not a failure.

## 0.1.0 (2026-12-02)

Initial Home Assistant worker (from the VGI starter template 1.4.1).

- 13 live tables (states, registries, integrations, services, config, calendars, event types,
  statistic ids, error log) and the `entity_details` view.
- `history`, `logbook`, `statistics`, `calendar_events`, `events` table functions.
- `render_template`, `entity_state`, `entity_attribute` scalars.
- `call_service`, `call_service_rows`, `fire_event`, refused unless `allow_writes`.
- ATTACH options `url`, `token`, `verify_tls`, `timeout_seconds`, `allow_writes`, with
  `HA_*` environment fallbacks.
- `error_log` parsed into time, level, logger and message; `config.writes_enabled`.

Targets: vgi-python 0.55 · VGI protocol 3.4 · Haybarn 2.0.1rc3 · vgi-lint-check 2.x (unpinned)
