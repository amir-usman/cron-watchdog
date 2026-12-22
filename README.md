# Cron Watchdog

A self-hosted **dead-man's switch** for cron jobs, scheduled tasks, backups,
reports and bots — in one Python file, standard library only, no dependencies.

Cron failure looks like silence. Your backup job stops running, nobody is
told, and you find out weeks later from an empty folder. Cron Watchdog
fixes that: your job pings the watchdog after every successful run, and if
a ping does not arrive on time, you get an alert.

## How it works

1. You register a job: *"nightly-backup should run every 1 day, give it
   2 hours of grace."*
2. Your job ends with one ping line (CLI or curl). That is the only change
   to your existing job.
3. A checker runs every minute. If `interval + grace` passes with no ping,
   you get **one alert**, then reminders at an interval you choose — never
   a once-a-minute spam storm. When pings resume, you get a **recovery
   notice**.
4. Optionally, a ping can carry an output count (`--metric 42`). If the job
   "ran" but produced almost nothing, that alerts too.
5. Alerts explain themselves: each one carries a **likely-cause summary**
   and a suggested next step, worked out from local evidence only (ping
   history, output trend, recovery pattern). No external service, no AI
   API call — deterministic rules, honest "likely" wording.
6. Optionally, **drift warning** learns a job's typical ping gap and warns
   early when gaps start growing — before the job is actually overdue.

## What makes this different

Dead-man's switches are not new, and this is not the first. Hosted
services such as Healthchecks.io, Cronitor, Dead Man's Snitch and
Better Stack do the core job well, and Uptime Kuma is a fine self-hosted
monitor. Cron Watchdog exists for the gaps they leave (pricing checked
December 2026; verify current prices with each vendor):

| | Hosted heartbeat services | Uptime Kuma / self-hosted Healthchecks | Cron `MAILTO` | Cron Watchdog |
| --- | --- | --- | --- | --- |
| Cost | Per check: Cronitor $2/monitor/mo, Better Stack $2/heartbeat in packs plus responder licences, Dead Man's Snitch $19/mo for 100, Healthchecks $20/mo for 100 (20 free) | Free, but a web app to run (Node/Docker, or Django + database + SMTP) | Free | Free, unlimited jobs |
| Catches machine death | **Yes** — they live outside your machine | Only if hosted elsewhere | No | No (honest limit, see below) |
| Output sanity ("ran but produced nothing") | Not as a threshold alert | No | Only if the job prints | **Yes** — `--metric` minimum |
| Explains likely cause | Alert says a ping is missing | Alert says down | Raw output, if mail even leaves the box | **Yes** — cause + next step from local evidence |
| Early drift warning | No | No | No | **Yes** — learns each job's ping pattern |
| Agent-readable health report | APIs exist, per-service | API/metrics | No | **Yes** — `report --json`, built for AI agents |
| Setup weight | Account + per-job URLs | Docker/web UI/accounts | Needs a working MTA; silent if the job never starts or prints nothing | One Python file, zero dependencies, wizard |

Sources: [Healthchecks pricing summary](https://whichdevtool.com/tools/healthchecks-io/),
[Cronitor pricing review](https://bootstrap.build/articles/cronitor-review/),
[Dead Man's Snitch plans compared](https://cronalert.com/blog/cronalert-vs-dead-mans-snitch),
[Better Stack heartbeat pricing](https://drumbeats.io/compare/drumbeats-vs-better-stack),
[Uptime Kuma push monitors](https://wiki.smartxtechnologies.com/uptime-kuma/monitor-push-heartbeat),
[why cron MAILTO stays silent](https://didit.run/guides/cron-job-failure-alerts).

If you need phone-call escalation, status pages, team on-call rotations
or proof the whole machine is alive, use a hosted service — possibly
alongside this. If you want every job on a box watched for free, with
alerts that say *why* and a report your AI agent can read, that is this
tool.

## Quick Start

Requires Python 3.10+. Nothing to install.

```bash
git clone <this-repo> cron-watchdog
cd cron-watchdog

# 1. Enter your details — the wizard asks, you answer, config is written.
python3 bin/cron_watchdog.py setup

# 2. Add ONE ping line to the end of your existing job:
python3 /path/to/cron-watchdog/bin/cron_watchdog.py ping nightly-backup

# 3. Run the checker every minute (cron example below), then verify:
python3 bin/cron_watchdog.py doctor
```

Expected result: `doctor` prints `All good. Your jobs are being watched.`
From now on, silence means a job died — and you will hear about it.

Prefer no wizard? Copy `config.example.json` to `cron-watchdog.json`, edit
the placeholders, and use `add` / `list` / `remove` from the CLI.

Prefer installing? It is a proper package too:

```bash
pip install .          # provides the `cron-watchdog` command
cron-watchdog --version
cron-watchdog setup
```

Ready-made snippets live in [`examples/`](examples/): crontab lines,
systemd service + timer, and a Telegram setup guide.

## Scheduling the checker

**cron** (every minute):

```cron
* * * * * cd /path/to/cron-watchdog && python3 bin/cron_watchdog.py check >> watchdog.log 2>&1
```

**systemd** — a service plus a timer:

```ini
# /etc/systemd/system/cron-watchdog.service
[Unit]
Description=Cron Watchdog check

[Service]
Type=oneshot
WorkingDirectory=/path/to/cron-watchdog
ExecStart=/usr/bin/python3 bin/cron_watchdog.py check
# Alert secrets live here, never in config:
EnvironmentFile=/etc/cron-watchdog.env
```

```ini
# /etc/systemd/system/cron-watchdog.timer
[Unit]
Description=Run Cron Watchdog every minute

[Timer]
OnCalendar=minutely
Persistent=true

[Install]
WantedBy=timers.target
```

`check` exits `0` when every job is healthy and `2` when something is
overdue or below its metric minimum, so other tooling can react too.

## Pinging from your job

CLI (simplest):

```bash
python3 bin/cron_watchdog.py ping nightly-backup
python3 bin/cron_watchdog.py ping nightly-backup --metric "$(ls /backups | wc -l)"
```

HTTP (for jobs in any language): run the local endpoint and curl it.

```bash
python3 bin/cron_watchdog.py serve            # 127.0.0.1:8765 by default
curl -fsS -X POST "http://127.0.0.1:8765/ping/nightly-backup?metric=42"
curl -fsS http://127.0.0.1:8765/status
```

The server binds to localhost by default. If you expose it beyond
localhost, set `CRON_WATCHDOG_PING_TOKEN` and send it as the
`X-Watchdog-Token` header; requests without it are rejected.

## Alerts

Choose per job: `log`, `telegram`, `webhook`, or a combination.
**Secrets are read from environment variables only** — never from config,
never printed, never stored in state.

### Telegram

1. Talk to [@BotFather](https://t.me/BotFather), create a bot, copy its token.
2. Message your bot once, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` to find your chat id.
3. Export both variables where the checker runs:

```bash
export CRON_WATCHDOG_TELEGRAM_BOT_TOKEN="<your-bot-token>"
export CRON_WATCHDOG_TELEGRAM_CHAT_ID="<your-chat-id>"
```

### Webhook

Point it at anything that accepts a JSON POST (Slack/Discord incoming
webhooks, your own endpoint, a relay):

```bash
export CRON_WATCHDOG_WEBHOOK_URL="https://example.com/your-hook"
```

Payload:

```json
{"event": "overdue", "job": "nightly-backup",
 "message": "No ping since ... overdue by 3h.",
 "at": "2026-01-01T03:00:00+00:00"}
```

Events: `overdue`, `reminder`, `recovery`, `metric_low`, `drift_warning`.
Overdue/metric/drift payloads also carry `likely_cause`,
`suggested_next_step` and `evidence` fields.

### Log only

Alerts print to stdout — pipe the checker output to a file or your log
system. Good as a fallback next to Telegram/webhook.

## Commands

| Command | What it does |
| --- | --- |
| `setup` | Interactive wizard; writes config, asks for no secrets |
| `add <job> --every 1d --grace 2h` | Register a job (`--channels log,telegram`, `--min-metric N`, `--drift-warning`) |
| `list` / `remove <job>` | Show / unregister jobs |
| `ping <job> [--metric N]` | Record a successful run |
| `check` | Alert on overdue jobs; run every minute |
| `status [--json]` | Table of jobs, last ping, next deadline, state |
| `report [--json]` | Health report with likely causes; `--json` for agents/tooling |
| `doctor` | Verify config, state writability and alert settings |
| `serve [--host H] [--port P]` | Local HTTP ping endpoint |

Use `--config <path>` (or `CRON_WATCHDOG_CONFIG`) to keep config elsewhere.
State lives next to the config in `.cron-watchdog-state.json` and is written
atomically, so a crash cannot corrupt it.

## Likely causes, drift warning, and agent reports

**Likely cause.** When a job goes overdue (or its output drops), the
alert includes a plain-language likely cause and a suggested next step,
derived only from what the watchdog already knows: never pinged vs
stopped abruptly vs output shrinking before silence vs repeated
flaky recoveries. It says "likely", not "certainly" — it is a head
start on debugging, not a diagnosis.

**Drift warning** (off by default, `--drift-warning` per job). After a
few recorded pings, the watchdog knows a job's typical gap. If the
current silence — or the recent gap trend — grows beyond
`drift_factor` × typical (default 1.5×), you get one early
`drift_warning` alert before the deadline is missed. Useful for jobs
that slow down, overlap with themselves, or hit resource pressure.

**Agent-readable report.** `report --json` prints a stable health
report an AI agent (or any tooling) can act on:

```bash
python3 bin/cron_watchdog.py report --json
```

```json
{"tool": "cron-watchdog", "version": "0.1.0",
 "summary": {"total": 2, "ok": 1, "overdue": 1, "metric_low": 0,
             "drift_warning": 0},
 "jobs": [{"job": "nightly-backup", "state": "overdue",
           "overdue_minutes": 95.0,
           "likely_cause": "pings were regular and then stopped abruptly, so likely ...",
           "suggested_next_step": "check the scheduler ...",
           "evidence": ["last ping 26h ago (...)", "14 ping(s) in recorded history"],
           "drift": null, "recovery_count": 0}]}
```

Example agent workflow: a scheduled agent run ends by pinging its own
job; a daily agent check runs `report --json`, and if anything is
overdue it explains the likely cause to its user in plain language and
offers the suggested next step — instead of the user discovering a dead
job from an empty folder. The full agent contract is in
[CONNECTOR.md](CONNECTOR.md).

## Safety and privacy

- **Self-hosted.** No account, no third-party service, no telemetry. The
  only network calls are the alerts you configured.
- **Secrets stay in the environment.** Config and state contain job names,
  timings and ping timestamps — nothing worth leaking. `.gitignore`
  protects your real config, state and `.env` from being committed.
- **No spam.** One alert when a job goes overdue, reminders only at your
  chosen interval, one recovery notice. A broken alert channel is recorded
  as attempted, so it cannot retry every minute.
- **Failures are visible.** `check` and `doctor` exit non-zero when
  something needs attention.

## Limits worth knowing

- The watchdog can only alert if the checker itself runs. If the whole
  machine dies, nothing on it can tell you — pair this with an external
  heartbeat service if that risk matters to you.
- It watches *that* a job ran and, with `--metric`, roughly *how much* it
  produced. It does not verify the output is correct.
- Times are stored in UTC; intervals are elapsed time, so daylight-saving
  shifts do not create false alerts.
- One config/state pair per machine is the intended scale. It is a sharp
  small tool, not a monitoring platform.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

40 tests covering overdue detection, grace periods, alert
de-duplication, reminders, recovery notices, metric thresholds, config
validation, the setup wizard, likely-cause cases, the agent report
shape, and drift warnings — with a fake clock and fake alert transport,
so no network or waiting is involved.

## License

MIT — see [LICENSE](LICENSE).
