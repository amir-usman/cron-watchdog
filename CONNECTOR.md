# Cron Watchdog — using it with Muse

Cron Watchdog is a plain Python CLI, so an AI assistant such as Muse can
drive it the same way a person does. This note is the contract for that.

## Ground rules for agents

- **Config is user data.** Read `cron-watchdog.json` before changing it.
  Add or remove jobs only when the user names the job and its schedule.
  The setup wizard asks before overwriting; respect a "no".
- **Secrets never enter chat or files.** Telegram tokens, webhook URLs and
  the ping token live in environment variables
  (`CRON_WATCHDOG_TELEGRAM_BOT_TOKEN`, `CRON_WATCHDOG_TELEGRAM_CHAT_ID`,
  `CRON_WATCHDOG_WEBHOOK_URL`, `CRON_WATCHDOG_PING_TOKEN`). If the user
  pastes one into chat, tell them to rotate it and put the new value in
  their environment instead. Never print these variables.
- **Verify with readback.** After `add`, run `list`. After wiring a ping
  into a job, run the job once (or `ping` manually) and show `status`.
  Finish setup with `doctor` and report its actual output.
- **Report states plainly.** `report --json` is the machine-readable
  source of truth (see contract below). Do not claim a job is healthy
  without reading it. Relay `likely_cause` as a likelihood, never as a
  confirmed diagnosis, and offer `suggested_next_step` before acting.
- **Ping on behalf of scheduled work.** When you run scheduled work
  yourself (a daily report, a backup, a sync), end the run by pinging
  its registered job, with `--metric` when there is a meaningful output
  count. If the run fails, do not ping — the silence is the alert.

## Typical agent workflow

1. User: "Watch my nightly backup, it runs daily."
2. Agent runs:
   `python3 bin/cron_watchdog.py add nightly-backup --every 1d --grace 2h --channels telegram`
3. Agent adds the ping line to the end of the user's backup script/crontab
   and shows the exact diff before saving.
4. Agent confirms the checker is scheduled (cron or systemd timer) and
   that the alert environment variables are set — by name only, via
   `doctor`, never by echoing values.
5. Agent runs `doctor` and reports the result.

## Health report contract (`report --json`)

```bash
python3 bin/cron_watchdog.py report --json
```

Returns one JSON object: `tool`, `version`, `generated_at`, `summary`
(`total`, `ok`, `overdue`, `metric_low`, `drift_warning` counts) and
`jobs`, each with:

- `job`, `state` (`ok` / `overdue` / `metric_low`), `last_ping_at`,
  `next_deadline`, `overdue_minutes`
- `last_metric`, `min_metric`, `metric_name`
- `likely_cause` (plain language, local evidence only),
  `suggested_next_step`, `evidence` (list of facts behind the cause)
- `drift` (null, or typical/current gap when the ping pattern is
  drifting and the job opted into `--drift-warning`)
- `ping_history` (`count`, `typical_gap_seconds`, `last_gap_seconds`),
  `recovery_count`

Agent workflow: run `report --json` on a schedule or when the user asks
"is everything running?". If `summary.overdue` or `summary.metric_low`
is non-zero, tell the user which job, how long it has been overdue,
the likely cause in your own words, and the suggested next step; ask
before changing schedules or config. A `drift_warning` is an early
heads-up, not a failure — mention it briefly. The same report is
available over HTTP at `GET /status` when `serve` is running.

## Exit codes

- `check`: `0` all healthy (drift warnings still alert but exit `0`),
  `2` something overdue or below metric minimum.
- `report`: `0` nothing overdue/metric-low, `2` otherwise. JSON is
  printed either way, so parse it before branching on the exit code.
- `ping`: `0` recorded, `2` recorded but output below the minimum.
- `doctor`: `0` all good, `1` needs attention (details printed).
- Any command: `1` with `error: ...` on stderr for invalid input/config.
