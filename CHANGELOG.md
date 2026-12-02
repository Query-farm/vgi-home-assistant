# Changelog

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
