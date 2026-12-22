# Changelog

All notable changes to Cron Watchdog are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-22

### Added
- Dead-man's switch core: register jobs with interval + grace, ping on
  success (CLI or local HTTP endpoint), one overdue alert, reminders at a
  configurable interval, recovery notice. Alert de-duplication, including
  for broken alert channels.
- Output sanity checks: `ping --metric N` alerts when a job runs but
  produces less than a configured minimum.
- Alert channels: log, Telegram, generic webhook. Secrets come from
  environment variables only and are never stored or printed.
- Interactive `setup` wizard (asks for details, writes config, asks for
  no secrets), plus `add` / `list` / `remove` / `status` / `doctor`.
- Likely-cause summaries in alerts, built from local evidence only
  (ping history, metric trend, recovery pattern) with a suggested
  next step. Deterministic rules, no external service.
- `report --json`: machine-readable health report for AI agents and
  tooling (state, overdue minutes, likely cause, next step, drift).
- Optional silence-pattern drift warning (`--drift-warning`): learns a
  job's typical ping gap and warns early when gaps grow, before the
  job is overdue. Off by default.
- Professional packaging: `pyproject.toml` with `cron-watchdog` console
  script, examples for cron/systemd/Telegram, MIT license.
- 40 automated tests (fake clock and fake alert transport).
