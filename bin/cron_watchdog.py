#!/usr/bin/env python3
"""Cron Watchdog — a self-hosted dead-man's switch for scheduled jobs.

Register a job with its expected interval and a grace period. Your job
pings the watchdog after every successful run (one CLI line, or one curl
to a local HTTP endpoint). If a ping does not arrive before
interval + grace, the watchdog sends an alert — once, then reminders at
a configurable interval, and a recovery notice when pings resume.

Safety design:
- Standard library only; no dependencies, nothing leaves your machine
  except the alert you configured.
- Secrets (Telegram token, webhook URL, ping token) are read from
  environment variables only. They are never written to config or
  state, and never printed.
- Writes are atomic (temp file + rename), so a crash mid-write cannot
  corrupt config or state.
"""

import argparse
import hmac
import json
import os
import re
import statistics
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VERSION = "0.1.0"
JOB_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhd])?$")
DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
ALERT_CHANNELS = ("log", "webhook", "telegram")

ENV_CONFIG = "CRON_WATCHDOG_CONFIG"
ENV_WEBHOOK_URL = "CRON_WATCHDOG_WEBHOOK_URL"
ENV_TELEGRAM_TOKEN = "CRON_WATCHDOG_TELEGRAM_BOT_TOKEN"
ENV_TELEGRAM_CHAT = "CRON_WATCHDOG_TELEGRAM_CHAT_ID"
ENV_PING_TOKEN = "CRON_WATCHDOG_PING_TOKEN"

DEFAULT_CONFIG_NAME = "cron-watchdog.json"
DEFAULT_STATE_NAME = ".cron-watchdog-state.json"


class WatchdogError(Exception):
    """A user-facing error: message is safe to print as-is."""


# ---------------------------------------------------------------- time

def utcnow():
    return datetime.now(timezone.utc)


def to_iso(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def from_iso(text):
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def parse_duration(value, label="duration"):
    """Parse '90', '90s', '15m', '1h', '1d' into seconds (float)."""
    if isinstance(value, (int, float)):
        seconds = float(value)
    else:
        match = DURATION_RE.match(str(value).strip().lower())
        if not match:
            raise WatchdogError(
                f"invalid {label}: {value!r} (use e.g. 90s, 15m, 1h, 1d)")
        seconds = float(match.group(1)) * DURATION_UNITS[match.group(2) or "s"]
    return seconds


def human_duration(seconds):
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        hours, minutes = divmod(seconds, 3600)
        return f"{hours}h" + (f" {minutes // 60}m" if minutes else "")
    days, rest = divmod(seconds, 86400)
    return f"{days}d" + (f" {rest // 3600}h" if rest >= 3600 else "")


# ---------------------------------------------------------------- files

def atomic_write_json(path, data):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".cw-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return default
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise WatchdogError(f"{path} is not valid JSON: {exc}") from exc


def default_config_path(explicit=None, env=None):
    env = os.environ if env is None else env
    return explicit or env.get(ENV_CONFIG) or DEFAULT_CONFIG_NAME


def state_path_for(config_path, config):
    configured = config.get("state_file")
    if configured:
        if os.path.isabs(configured):
            return configured
        return os.path.join(os.path.dirname(os.path.abspath(config_path)),
                            configured)
    return os.path.join(os.path.dirname(os.path.abspath(config_path)),
                        DEFAULT_STATE_NAME)


# ---------------------------------------------------------------- config

def validate_job(name, job):
    if not JOB_NAME_RE.match(str(name)):
        raise WatchdogError(
            f"invalid job name {name!r}: use letters, digits, '.', '_' or '-'")
    if not isinstance(job, dict):
        raise WatchdogError(f"job {name!r}: config must be an object")
    interval = parse_duration(job.get("interval_seconds", 0), "interval")
    if interval <= 0:
        raise WatchdogError(f"job {name!r}: interval must be greater than 0")
    grace = parse_duration(job.get("grace_seconds", 0), "grace")
    if grace < 0:
        raise WatchdogError(f"job {name!r}: grace cannot be negative")
    remind = parse_duration(job.get("remind_every_seconds", 86400),
                            "remind interval")
    if remind <= 0:
        raise WatchdogError(f"job {name!r}: remind interval must be > 0")
    channels = job.get("alert_channels", ["log"])
    if not isinstance(channels, list) or not channels:
        raise WatchdogError(f"job {name!r}: alert_channels must be a non-empty list")
    unknown = [c for c in channels if c not in ALERT_CHANNELS]
    if unknown:
        raise WatchdogError(
            f"job {name!r}: unknown alert channel(s) {unknown}; "
            f"choose from {list(ALERT_CHANNELS)}")
    min_metric = job.get("min_metric")
    if min_metric is not None and not isinstance(min_metric, (int, float)):
        raise WatchdogError(f"job {name!r}: min_metric must be a number or null")
    drift_warning = job.get("drift_warning", False)
    if not isinstance(drift_warning, bool):
        raise WatchdogError(f"job {name!r}: drift_warning must be true or false")
    drift_factor = job.get("drift_factor", 1.5)
    if not isinstance(drift_factor, (int, float)) or not 1 < drift_factor <= 10:
        raise WatchdogError(
            f"job {name!r}: drift_factor must be a number above 1 and at most 10")
    drift_min_samples = job.get("drift_min_samples", 5)
    if not isinstance(drift_min_samples, int) or drift_min_samples < 3:
        raise WatchdogError(
            f"job {name!r}: drift_min_samples must be an integer of at least 3")
    return {
        "interval_seconds": interval,
        "grace_seconds": grace,
        "remind_every_seconds": remind,
        "alert_channels": list(channels),
        "min_metric": min_metric,
        "metric_name": str(job.get("metric_name") or "value"),
        "drift_warning": drift_warning,
        "drift_factor": float(drift_factor),
        "drift_min_samples": drift_min_samples,
    }


def validate_config(config):
    if not isinstance(config, dict):
        raise WatchdogError("config must be a JSON object")
    jobs = config.get("jobs", {})
    if not isinstance(jobs, dict):
        raise WatchdogError("config 'jobs' must be an object")
    clean = {"jobs": {name: validate_job(name, job)
                      for name, job in jobs.items()}}
    if config.get("state_file"):
        clean["state_file"] = str(config["state_file"])
    return clean


def load_config(config_path, required=True):
    if required and not os.path.exists(config_path):
        raise WatchdogError(
            f"no config at {config_path} — run "
            f"'cron_watchdog.py setup' first")
    return validate_config(read_json(config_path, {"jobs": {}}))


def load_state(state_path):
    state = read_json(state_path, {"jobs": {}})
    if not isinstance(state, dict) or not isinstance(state.get("jobs"), dict):
        return {"jobs": {}}
    return state


def job_state(state, name, now):
    entry = state["jobs"].setdefault(name, {})
    entry.setdefault("registered_at", to_iso(now))
    entry.setdefault("last_ping_at", None)
    entry.setdefault("last_metric", None)
    entry.setdefault("alert_state", "ok")  # ok | overdue | metric_low
    entry.setdefault("last_alert_at", None)
    entry.setdefault("ping_history", [])  # [{at, metric}], newest last, capped
    entry.setdefault("recovery_count", 0)
    entry.setdefault("last_recovery_at", None)
    entry.setdefault("last_drift_alert_at", None)
    return entry


# ---------------------------------------------------------------- alerts

def http_transport(url, body, headers):
    """Default transport: POST JSON, return HTTP status. Never logs URL."""
    request = urllib.request.Request(url, data=body, headers=headers,
                                     method="POST")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


def alert_text(payload):
    icon = {"overdue": "🔴", "reminder": "🔴", "recovery": "🟢",
            "metric_low": "🟠", "drift_warning": "🟡"}.get(
                payload["event"], "ℹ️")
    lines = [f"{icon} Cron Watchdog: {payload['job']} — {payload['event']}"]
    lines.append(payload["message"])
    if payload.get("likely_cause"):
        lines.append(f"Likely cause: {payload['likely_cause']}")
    if payload.get("suggested_next_step"):
        lines.append(f"Next step: {payload['suggested_next_step']}")
    return "\n".join(lines)


def send_alert(channel, payload, env=None, transport=None, out=None):
    """Send one alert. Returns True on success. Secrets never printed."""
    env = os.environ if env is None else env
    transport = http_transport if transport is None else transport
    out = sys.stdout if out is None else out
    if channel == "log":
        print(alert_text(payload), file=out)
        return True
    if channel == "webhook":
        url = env.get(ENV_WEBHOOK_URL)
        if not url:
            print(f"warning: {ENV_WEBHOOK_URL} is not set; "
                  "webhook alert skipped", file=sys.stderr)
            return False
        body = json.dumps(payload).encode("utf-8")
        try:
            status = transport(url, body,
                               {"Content-Type": "application/json"})
        except Exception as exc:  # network errors must not crash check
            print(f"warning: webhook alert failed ({type(exc).__name__})",
                  file=sys.stderr)
            return False
        return 200 <= status < 300
    if channel == "telegram":
        token = env.get(ENV_TELEGRAM_TOKEN)
        chat_id = env.get(ENV_TELEGRAM_CHAT)
        if not token or not chat_id:
            print(f"warning: {ENV_TELEGRAM_TOKEN} / {ENV_TELEGRAM_CHAT} "
                  "not set; Telegram alert skipped", file=sys.stderr)
            return False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        body = json.dumps({"chat_id": chat_id,
                           "text": alert_text(payload)}).encode("utf-8")
        try:
            status = transport(url, body,
                               {"Content-Type": "application/json"})
        except Exception as exc:
            print(f"warning: Telegram alert failed ({type(exc).__name__})",
                  file=sys.stderr)
            return False
        return 200 <= status < 300
    raise WatchdogError(f"unknown alert channel {channel!r}")


def dispatch(job, payload, env=None, transport=None, out=None):
    results = [send_alert(channel, payload, env=env, transport=transport,
                          out=out)
               for channel in job["alert_channels"]]
    return any(results)


# ---------------------------------------------------------------- core

def deadline_for(job, entry):
    baseline = from_iso(entry.get("last_ping_at")) or \
        from_iso(entry.get("registered_at"))
    if baseline is None:
        return None
    return baseline + timedelta(seconds=job["interval_seconds"]
                                + job["grace_seconds"])


def evaluate(name, job, entry, now):
    """Return (state_name, deadline, overdue_by_seconds)."""
    deadline = deadline_for(job, entry)
    if deadline is not None and now > deadline:
        return "overdue", deadline, (now - deadline).total_seconds()
    if entry.get("alert_state") == "metric_low":
        return "metric_low", deadline, 0
    return "ok", deadline, 0



HISTORY_CAP = 50


def _history(entry):
    """Ping history as [(datetime, metric-or-None)], oldest first."""
    rows = []
    for item in entry.get("ping_history") or []:
        if isinstance(item, dict):
            moment = from_iso(item.get("at"))
            if moment is not None:
                rows.append((moment, item.get("metric")))
    rows.sort(key=lambda row: row[0])
    return rows


def _gaps(entry):
    moments = [moment for moment, _metric in _history(entry)]
    return [(b - a).total_seconds() for a, b in zip(moments, moments[1:])]


def _metric_trend(entry):
    values = [m for _t, m in _history(entry) if isinstance(m, (int, float))]
    if len(values) < 3:
        return None
    last_three = values[-3:]
    if last_three[0] > last_three[1] > last_three[2]:
        return "declining"
    if values[-1] < 0.5 * max(values[:-1] or [values[-1]]):
        return "sudden_drop"
    return "stable"


def drift_status(job, entry, now):
    """Early warning when ping gaps drift from the job's own pattern.

    Off unless the job sets drift_warning. Deterministic: compares the
    current silence (and the recent gap trend) with the median gap from
    recorded ping history. Returns None when there is nothing to warn
    about, or a dict describing the drift.
    """
    if not job.get("drift_warning"):
        return None
    gaps = _gaps(entry)
    if len(gaps) < job["drift_min_samples"]:
        return None
    last_ping = from_iso(entry.get("last_ping_at"))
    if last_ping is None:
        return None
    typical = statistics.median(gaps)
    if typical <= 0:
        return None
    current_gap = (now - last_ping).total_seconds()
    factor = job["drift_factor"]
    recent = gaps[-3:]
    growing = (len(recent) == 3 and recent[0] < recent[1] < recent[2]
               and recent[2] >= typical * factor)
    silent_too_long = current_gap >= typical * factor
    if not (growing or silent_too_long):
        return None
    return {
        "typical_gap_seconds": typical,
        "current_gap_seconds": current_gap,
        "recent_gaps_seconds": recent,
        "drift_factor": factor,
        "signal": "growing_gaps" if growing and not silent_too_long
                  else "long_silence",
    }


def likely_cause(name, job, entry, now, state_name=None):
    """Plain-language likely cause from local evidence only.

    Deterministic rules over ping history, metric trend and recovery
    pattern. Wording stays honest: these are likely causes, never
    certainties, and no external service is consulted.
    """
    if state_name is None:
        state_name, _deadline, _over = evaluate(name, job, entry, now)
    history = _history(entry)
    last_ping = from_iso(entry.get("last_ping_at"))
    trend = _metric_trend(entry)
    recoveries = entry.get("recovery_count") or 0
    evidence = []
    if last_ping is None:
        evidence.append("no ping has ever been recorded for this job")
        return {
            "summary": "the job has never pinged, so likely the ping "
                       "line was never wired up, the job never ran, or "
                       "it is registered under a different name",
            "evidence": evidence,
            "suggested_next_step": "run the job once by hand and check "
                                   "the ping line at its end, then run "
                                   "'status' to confirm a ping landed",
        }
    silence = (now - last_ping).total_seconds()
    evidence.append(f"last ping {human_duration(silence)} ago "
                    f"({to_iso(last_ping)})")
    if history:
        evidence.append(f"{len(history)} ping(s) in recorded history")
    if trend in ("declining", "sudden_drop"):
        evidence.append(f"output metric trend before silence: {trend}")
    if recoveries:
        evidence.append(f"job has recovered from alerts {recoveries} "
                        "time(s) before")

    if state_name == "metric_low":
        if trend == "declining":
            summary = ("the job still runs but its output has been "
                       "shrinking, so likely its input is drying up or "
                       "a downstream limit is being hit")
        elif trend == "sudden_drop":
            summary = ("the job still runs but its output dropped "
                       "suddenly, so likely an upstream source, "
                       "credential or path changed")
        else:
            summary = ("the job runs but produces less than the "
                       "configured minimum, so likely it is finishing "
                       "early or its input is empty")
        return {"summary": summary, "evidence": evidence,
                "suggested_next_step": "check the job's own logs and "
                                       "input source; the scheduler "
                                       "itself looks alive"}

    if state_name == "overdue":
        gaps = _gaps(entry)
        typical = statistics.median(gaps) if gaps else None
        if trend in ("declining", "sudden_drop"):
            summary = ("output was already shrinking before the pings "
                       "stopped, so likely the job degraded first and "
                       "then failed or was disabled")
            step = ("check the job's logs from before it went silent, "
                    "especially input/credential errors")
        elif recoveries >= 3:
            summary = ("this job has gone silent and recovered "
                       "repeatedly, so likely it is flaky — an "
                       "intermittent dependency, resource limit or "
                       "overlapping runs")
            step = ("look for a pattern in the failure times and "
                    "consider a lock so runs cannot overlap")
        elif silence > 3 * (job["interval_seconds"]
                            + job["grace_seconds"]):
            summary = ("the silence is far longer than the schedule, "
                       "so likely the job was removed/disabled, its "
                       "credentials expired, or the machine is off")
            step = ("confirm the crontab/timer entry still exists and "
                    "the machine is up")
        elif typical and typical <= job["interval_seconds"] * 1.2:
            summary = ("pings were regular and then stopped abruptly, "
                       "so likely the scheduler, the job, or the "
                       "machine stopped rather than slowing down")
            step = ("check the scheduler (cron/systemd timer) and run "
                    "the job once by hand")
        else:
            summary = ("pings stopped after an irregular pattern, so "
                       "likely the job is failing intermittently or "
                       "running much longer than its interval")
            step = "check recent job logs and how long a run takes"
        return {"summary": summary, "evidence": evidence,
                "suggested_next_step": step}

    drift = drift_status(job, entry, now)
    if drift:
        return {
            "summary": "ping gaps are growing compared with this job's "
                       "own pattern, so likely the job is slowing down, "
                       "overlapping with itself, or hitting resource "
                       "pressure — it has not missed its deadline yet",
            "evidence": evidence + [
                f"typical gap {human_duration(drift['typical_gap_seconds'])}, "
                f"current gap {human_duration(drift['current_gap_seconds'])}"],
            "suggested_next_step": "watch the next run's duration; "
                                   "consider a lock or a longer interval",
        }
    return {"summary": "no problem detected from local evidence",
            "evidence": evidence,
            "suggested_next_step": "none"}


def _maybe_alert(name, job, entry, event, message, now,
                 env=None, transport=None, out=None, extra=None):
    """Send an alert honouring de-duplication + reminder interval."""
    last_alert = from_iso(entry.get("last_alert_at"))
    already = entry.get("alert_state") in ("overdue", "metric_low")
    if already and last_alert is not None:
        since = (now - last_alert).total_seconds()
        if since < job["remind_every_seconds"]:
            return False  # de-duplicated: too soon to remind
        event = "reminder" if event == "overdue" else event
    payload = {"event": event, "job": name, "message": message,
               "at": to_iso(now)}
    if extra:
        payload.update(extra)
    sent = dispatch(job, payload, env=env, transport=transport, out=out)
    # Record the attempt either way so a broken alert channel cannot
    # turn into a once-a-minute retry storm.
    entry["last_alert_at"] = to_iso(now)
    return sent


def record_ping(config, state, name, now, metric=None,
                env=None, transport=None, out=None):
    """Record a successful run. Returns a result dict."""
    if name not in config["jobs"]:
        raise WatchdogError(
            f"unknown job {name!r} — add it first with "
            f"'cron_watchdog.py add {name} --every 1d'")
    job = config["jobs"][name]
    entry = job_state(state, name, now)
    previous = entry.get("alert_state", "ok")
    entry["last_ping_at"] = to_iso(now)
    if metric is not None:
        entry["last_metric"] = metric
    history = entry.setdefault("ping_history", [])
    history.append({"at": to_iso(now), "metric": metric})
    del history[:-HISTORY_CAP]
    entry["last_drift_alert_at"] = None

    min_metric = job["min_metric"]
    if metric is not None and min_metric is not None and metric < min_metric:
        message = (f"Ping received but {job['metric_name']}={metric:g} is "
                   f"below the minimum {min_metric:g}. The job ran, but "
                   "its output looks wrong.")
        entry["alert_state"] = "metric_low"
        cause = likely_cause(name, job, entry, now, "metric_low")
        sent = _maybe_alert(
            name, job, entry, "metric_low", message, now,
            env=env, transport=transport, out=out,
            extra={"likely_cause": cause["summary"],
                   "suggested_next_step": cause["suggested_next_step"],
                   "evidence": cause["evidence"]})
        return {"job": name, "state": "metric_low", "alert_sent": sent}

    entry["alert_state"] = "ok"
    entry["last_alert_at"] = None
    sent = False
    if previous in ("overdue", "metric_low"):
        entry["recovery_count"] = (entry.get("recovery_count") or 0) + 1
        entry["last_recovery_at"] = to_iso(now)
        message = f"Ping received again at {to_iso(now)}. Job recovered."
        payload = {"event": "recovery", "job": name, "message": message,
                   "at": to_iso(now)}
        sent = dispatch(job, payload, env=env, transport=transport, out=out)
    return {"job": name, "state": "ok", "alert_sent": sent,
            "recovered": previous in ("overdue", "metric_low")}


def run_check(config, state, now, env=None, transport=None, out=None):
    """Evaluate every job; alert on overdue. Returns list of results."""
    results = []
    for name, job in config["jobs"].items():
        entry = job_state(state, name, now)
        state_name, deadline, overdue_by = evaluate(name, job, entry, now)
        alert_sent = False
        if state_name == "overdue":
            last_ping = entry.get("last_ping_at") or "never"
            message = (f"No ping since {last_ping}. Expected every "
                       f"{human_duration(job['interval_seconds'])} "
                       f"(+{human_duration(job['grace_seconds'])} grace); "
                       f"overdue by {human_duration(overdue_by)}.")
            entry["alert_state"] = "overdue"
            cause = likely_cause(name, job, entry, now, "overdue")
            alert_sent = _maybe_alert(
                name, job, entry, "overdue", message, now,
                env=env, transport=transport, out=out,
                extra={"likely_cause": cause["summary"],
                       "suggested_next_step": cause["suggested_next_step"],
                       "evidence": cause["evidence"]})
        drift = drift_status(job, entry, now) if state_name == "ok" else None
        drift_alert_sent = False
        if drift:
            cause = likely_cause(name, job, entry, now, "ok")
            message = (
                f"Ping pattern is drifting: typical gap "
                f"{human_duration(drift['typical_gap_seconds'])}, current "
                f"gap {human_duration(drift['current_gap_seconds'])}. "
                "Not overdue yet — early warning only.")
            last_drift = from_iso(entry.get("last_drift_alert_at"))
            if last_drift is None or (now - last_drift).total_seconds() \
                    >= job["remind_every_seconds"]:
                payload = {"event": "drift_warning", "job": name,
                           "message": message, "at": to_iso(now),
                           "likely_cause": cause["summary"],
                           "suggested_next_step":
                               cause["suggested_next_step"],
                           "evidence": cause["evidence"]}
                drift_alert_sent = dispatch(job, payload, env=env,
                                            transport=transport, out=out)
                entry["last_drift_alert_at"] = to_iso(now)
        results.append({"job": name, "state": state_name,
                        "deadline": to_iso(deadline) if deadline else None,
                        "overdue_by_seconds": overdue_by,
                        "alert_sent": alert_sent,
                        "drift": drift,
                        "drift_alert_sent": drift_alert_sent})
    return results


def status_rows(config, state, now):
    rows = []
    for name, job in config["jobs"].items():
        entry = job_state(state, name, now)
        state_name, deadline, overdue_by = evaluate(name, job, entry, now)
        cause = likely_cause(name, job, entry, now, state_name)
        gaps = _gaps(entry)
        rows.append({
            "job": name,
            "state": state_name,
            "last_ping_at": entry.get("last_ping_at"),
            "next_deadline": to_iso(deadline) if deadline else None,
            "overdue_by_seconds": overdue_by,
            "overdue_minutes": round(overdue_by / 60, 1),
            "last_metric": entry.get("last_metric"),
            "min_metric": job["min_metric"],
            "metric_name": job["metric_name"],
            "likely_cause": cause["summary"],
            "suggested_next_step": cause["suggested_next_step"],
            "evidence": cause["evidence"],
            "drift": drift_status(job, entry, now)
                     if state_name == "ok" else None,
            "ping_history": {
                "count": len(_history(entry)),
                "typical_gap_seconds":
                    statistics.median(gaps) if gaps else None,
                "last_gap_seconds": gaps[-1] if gaps else None,
            },
            "recovery_count": entry.get("recovery_count") or 0,
        })
    return rows


def health_report(config, state, now):
    """Machine-readable health report for agents and other tooling."""
    rows = status_rows(config, state, now)
    summary = {"total": len(rows), "ok": 0, "overdue": 0,
               "metric_low": 0, "drift_warning": 0}
    for row in rows:
        summary[row["state"]] = summary.get(row["state"], 0) + 1
        if row["drift"]:
            summary["drift_warning"] += 1
    return {"tool": "cron-watchdog", "version": VERSION,
            "generated_at": to_iso(now), "summary": summary,
            "jobs": rows}


# ---------------------------------------------------------------- wizard

def _ask(input_fn, prompt, default=""):
    suffix = f" [{default}]" if default else ""
    answer = input_fn(f"{prompt}{suffix}: ").strip()
    return answer or default


def run_setup(config_path, input_fn=input, out=None, now=None):
    """Interactive setup: ask for details, write config. No secrets asked."""
    out = sys.stdout if out is None else out
    now = utcnow() if now is None else now
    print("Cron Watchdog setup — answer a few questions, no code editing.",
          file=out)
    print("Secrets are never asked here; alert tokens go in environment "
          "variables (see README).", file=out)
    if os.path.exists(config_path):
        answer = _ask(input_fn,
                      f"{config_path} already exists. Overwrite it? (y/N)",
                      "n")
        if answer.lower() not in ("y", "yes"):
            print("Setup cancelled; existing config kept.", file=out)
            return None
    name = _ask(input_fn, "Job name (e.g. nightly-backup)")
    if not JOB_NAME_RE.match(name):
        raise WatchdogError(
            "invalid job name: use letters, digits, '.', '_' or '-'")
    every = _ask(input_fn, "How often should it run? (e.g. 15m, 1h, 1d)",
                 "1d")
    grace = _ask(input_fn, "Grace period before alerting (e.g. 30m, 2h)",
                 "1h")
    print("Alert channel: 1) log only  2) Telegram  3) webhook  "
          "4) Telegram + log", file=out)
    choice = _ask(input_fn, "Choose 1-4", "1")
    channels = {"1": ["log"], "2": ["telegram"], "3": ["webhook"],
                "4": ["telegram", "log"]}.get(choice)
    if channels is None:
        raise WatchdogError("please choose an alert channel from 1 to 4")
    remind = _ask(input_fn, "Remind again if still down after (e.g. 6h, 1d)",
                  "1d")
    min_metric_text = _ask(
        input_fn,
        "Minimum output count to accept (e.g. files/rows; blank = skip)")
    job = {
        "interval_seconds": parse_duration(every, "interval"),
        "grace_seconds": parse_duration(grace, "grace"),
        "remind_every_seconds": parse_duration(remind, "remind interval"),
        "alert_channels": channels,
        "min_metric": float(min_metric_text) if min_metric_text else None,
        "metric_name": "value",
    }
    if job["min_metric"] is not None:
        job["metric_name"] = _ask(input_fn, "What does that count mean?",
                                  "files")
    config = validate_config({"jobs": {name: job}})
    atomic_write_json(config_path, config)
    state_path = state_path_for(config_path, config)
    state = load_state(state_path)
    job_state(state, name, now)
    atomic_write_json(state_path, state)
    print(f"\nSaved {config_path} with job {name!r}.", file=out)
    if "telegram" in channels:
        print(f"Set {ENV_TELEGRAM_TOKEN} and {ENV_TELEGRAM_CHAT} in your "
              "environment (README shows how).", file=out)
    if "webhook" in channels:
        print(f"Set {ENV_WEBHOOK_URL} in your environment.", file=out)
    print("Add this line to the end of your job so success pings us:", file=out)
    print(f"  python3 bin/cron_watchdog.py --config {config_path} "
          f"ping {name}", file=out)
    print("And run the checker every minute from cron/systemd:", file=out)
    print(f"  * * * * * python3 bin/cron_watchdog.py --config "
          f"{config_path} check", file=out)
    return config


# ---------------------------------------------------------------- HTTP ping

def make_ping_handler(config_path, env=None, transport=None):
    env = os.environ if env is None else env

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep stdout clean
            pass

        def _reply(self, status, payload):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorised(self):
            expected = env.get(ENV_PING_TOKEN)
            if not expected:
                return True
            given = self.headers.get("X-Watchdog-Token", "")
            return hmac.compare_digest(given, expected)

        def do_GET(self):
            if urlparse(self.path).path != "/status":
                return self._reply(404, {"error": "not found"})
            if not self._authorised():
                return self._reply(401, {"error": "unauthorised"})
            config = load_config(config_path)
            state = load_state(state_path_for(config_path, config))
            self._reply(200, health_report(config, state, utcnow()))

        def do_POST(self):
            parsed = urlparse(self.path)
            parts = [p for p in parsed.path.split("/") if p]
            if len(parts) != 2 or parts[0] != "ping":
                return self._reply(404, {"error": "not found"})
            if not self._authorised():
                return self._reply(401, {"error": "unauthorised"})
            query = parse_qs(parsed.query)
            metric = None
            if "metric" in query:
                try:
                    metric = float(query["metric"][0])
                except ValueError:
                    return self._reply(400, {"error": "metric must be a number"})
            config = load_config(config_path)
            state_path = state_path_for(config_path, config)
            state = load_state(state_path)
            try:
                result = record_ping(config, state, parts[1], utcnow(),
                                     metric=metric, env=env,
                                     transport=transport)
            except WatchdogError as exc:
                return self._reply(404, {"error": str(exc)})
            atomic_write_json(state_path, state)
            self._reply(200, result)

    return Handler


def serve(config_path, host, port):
    server = ThreadingHTTPServer(
        (host, port), make_ping_handler(config_path))
    print(f"Cron Watchdog listening on http://{host}:{port} "
          f"(POST /ping/<job>, GET /status). Ctrl-C to stop.")
    if host not in ("127.0.0.1", "localhost", "::1") and \
            not os.environ.get(ENV_PING_TOKEN):
        print(f"warning: binding beyond localhost without {ENV_PING_TOKEN} "
              "set — anyone who can reach this port can ping your jobs.",
              file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


# ---------------------------------------------------------------- CLI

def _load(config_path):
    config = load_config(config_path)
    state_path = state_path_for(config_path, config)
    return config, state_path, load_state(state_path)


def cmd_setup(args):
    return 0 if run_setup(args.config) is not None else 1


def cmd_add(args):
    config = load_config(args.config, required=False)
    if args.job in config["jobs"] and not args.force:
        raise WatchdogError(
            f"job {args.job!r} already exists (use --force to replace it)")
    config["jobs"][args.job] = validate_job(args.job, {
        "interval_seconds": parse_duration(args.every, "interval"),
        "grace_seconds": parse_duration(args.grace, "grace"),
        "remind_every_seconds": parse_duration(args.remind, "remind interval"),
        "alert_channels": [c.strip() for c in args.channels.split(",")
                           if c.strip()],
        "min_metric": args.min_metric,
        "metric_name": args.metric_name,
        "drift_warning": args.drift_warning,
        "drift_factor": args.drift_factor,
    })
    atomic_write_json(args.config, config)
    state_path = state_path_for(args.config, config)
    state = load_state(state_path)
    job_state(state, args.job, utcnow())
    atomic_write_json(state_path, state)
    print(f"Added job {args.job!r}: every "
          f"{human_duration(config['jobs'][args.job]['interval_seconds'])}, "
          f"grace {human_duration(config['jobs'][args.job]['grace_seconds'])}.")
    print(f"Ping it after success:  cron_watchdog.py ping {args.job}")
    return 0


def cmd_remove(args):
    config, state_path, state = _load(args.config)
    if args.job not in config["jobs"]:
        raise WatchdogError(f"unknown job {args.job!r}")
    del config["jobs"][args.job]
    state["jobs"].pop(args.job, None)
    atomic_write_json(args.config, config)
    atomic_write_json(state_path, state)
    print(f"Removed job {args.job!r}.")
    return 0


def cmd_list(args):
    config, _state_path, state = _load(args.config)
    if not config["jobs"]:
        print("No jobs registered. Run 'cron_watchdog.py setup'.")
        return 0
    for name, job in config["jobs"].items():
        print(f"{name}: every {human_duration(job['interval_seconds'])}, "
              f"grace {human_duration(job['grace_seconds'])}, "
              f"alerts via {', '.join(job['alert_channels'])}")
    return 0


def cmd_ping(args):
    config, state_path, state = _load(args.config)
    result = record_ping(config, state, args.job, utcnow(),
                         metric=args.metric)
    atomic_write_json(state_path, state)
    if result["state"] == "metric_low":
        print(f"Ping recorded for {args.job!r}, but output is below the "
              "configured minimum — alert sent.")
        return 2
    note = " (recovery notice sent)" if result.get("recovered") else ""
    print(f"Ping recorded for {args.job!r}.{note}")
    return 0


def cmd_check(args):
    config, state_path, state = _load(args.config)
    results = run_check(config, state, utcnow())
    atomic_write_json(state_path, state)
    bad = [r for r in results if r["state"] != "ok"]
    for result in results:
        if result["state"] == "ok" and result.get("drift"):
            print(f"drift    {result['job']} (early warning: ping gaps "
                  "growing, not overdue yet)")
        elif result["state"] == "ok":
            print(f"ok       {result['job']}")
        else:
            print(f"{result['state']:<8} {result['job']} "
                  f"(deadline {result['deadline']})")
    return 2 if bad else 0


def cmd_status(args):
    config, _state_path, state = _load(args.config)
    rows = status_rows(config, state, utcnow())
    if args.json:
        print(json.dumps({"jobs": rows}, indent=2))
        return 0
    if not rows:
        print("No jobs registered. Run 'cron_watchdog.py setup'.")
        return 0
    print(f"{'JOB':<24} {'STATE':<11} {'LAST PING':<27} NEXT DEADLINE")
    for row in rows:
        print(f"{row['job']:<24} {row['state']:<11} "
              f"{str(row['last_ping_at'] or 'never'):<27} "
              f"{row['next_deadline'] or '-'}")
    return 0


def cmd_report(args):
    config, _state_path, state = _load(args.config)
    report = health_report(config, state, utcnow())
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        summary = report["summary"]
        print(f"Cron Watchdog health report — {summary['total']} job(s): "
              f"{summary['ok']} ok, {summary['overdue']} overdue, "
              f"{summary['metric_low']} metric_low, "
              f"{summary['drift_warning']} drift warning(s)")
        for row in report["jobs"]:
            print(f"\n{row['job']}: {row['state']}"
                  + (f" (overdue by {row['overdue_minutes']:g} min)"
                     if row["state"] == "overdue" else "")
                  + (" [drift warning]" if row["drift"] else ""))
            print(f"  last ping: {row['last_ping_at'] or 'never'}")
            print(f"  likely cause: {row['likely_cause']}")
            print(f"  next step: {row['suggested_next_step']}")
    bad = report["summary"]["overdue"] + report["summary"]["metric_low"]
    return 2 if bad else 0


def cmd_doctor(args):
    problems = []
    try:
        config, state_path, state = _load(args.config)
    except WatchdogError as exc:
        print(f"✗ config: {exc}")
        return 1
    print(f"✓ config {args.config}: {len(config['jobs'])} job(s)")
    directory = os.path.dirname(os.path.abspath(state_path))
    if os.access(directory, os.W_OK):
        print(f"✓ state file writable: {state_path}")
    else:
        problems.append(f"state directory not writable: {directory}")
        print(f"✗ state directory not writable: {directory}")
    needed = set()
    for job in config["jobs"].values():
        needed.update(job["alert_channels"])
    checks = []
    if "webhook" in needed:
        checks.append((ENV_WEBHOOK_URL, bool(os.environ.get(ENV_WEBHOOK_URL))))
    if "telegram" in needed:
        checks.append((ENV_TELEGRAM_TOKEN,
                       bool(os.environ.get(ENV_TELEGRAM_TOKEN))))
        checks.append((ENV_TELEGRAM_CHAT,
                       bool(os.environ.get(ENV_TELEGRAM_CHAT))))
    for var, present in checks:
        print(f"{'✓' if present else '✗'} {var} "
              f"{'is set' if present else 'is NOT set'}")
        if not present:
            problems.append(f"{var} is not set")
    for row in status_rows(config, state, utcnow()):
        mark = "✓" if row["state"] == "ok" else "✗"
        print(f"{mark} {row['job']}: {row['state']}, "
              f"last ping {row['last_ping_at'] or 'never'}")
        if row["state"] != "ok":
            problems.append(f"{row['job']} is {row['state']}")
    if problems:
        print("\nNeeds attention:")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print("\nAll good. Your jobs are being watched.")
    return 0


def cmd_serve(args):
    load_config(args.config)  # fail early on a bad config
    return serve(args.config, args.host, args.port)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="cron_watchdog.py",
        description="Self-hosted dead-man's switch for cron/scheduled jobs.")
    parser.add_argument("--config", default=None,
                        help=f"config path (default: ${ENV_CONFIG} or "
                             f"./{DEFAULT_CONFIG_NAME})")
    parser.add_argument("--version", action="version",
                        version=f"cron-watchdog {VERSION}")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("setup", help="interactive setup wizard")

    p = sub.add_parser("add", help="register a job")
    p.add_argument("job")
    p.add_argument("--every", required=True,
                   help="expected interval, e.g. 15m, 1h, 1d")
    p.add_argument("--grace", default="1h",
                   help="grace period before alerting (default 1h)")
    p.add_argument("--remind", default="1d",
                   help="reminder interval while overdue (default 1d)")
    p.add_argument("--channels", default="log",
                   help="comma list: log,webhook,telegram (default log)")
    p.add_argument("--min-metric", type=float, default=None,
                   help="alert if a ping metric is below this")
    p.add_argument("--metric-name", default="value")
    p.add_argument("--drift-warning", action="store_true",
                   help="warn early when ping gaps drift from the "
                        "job's own pattern (needs a few recorded pings)")
    p.add_argument("--drift-factor", type=float, default=1.5,
                   help="drift threshold as a multiple of the typical "
                        "gap (default 1.5)")
    p.add_argument("--force", action="store_true",
                   help="replace the job if it already exists")

    p = sub.add_parser("remove", help="unregister a job")
    p.add_argument("job")

    sub.add_parser("list", help="list registered jobs")

    p = sub.add_parser("ping", help="record a successful run")
    p.add_argument("job")
    p.add_argument("--metric", type=float, default=None,
                   help="output count to sanity-check, e.g. files written")

    sub.add_parser("check", help="alert on overdue jobs (run every minute)")

    p = sub.add_parser("status", help="show job states")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("report",
                       help="health report with likely causes "
                            "(--json for agents/tooling)")
    p.add_argument("--json", action="store_true")

    sub.add_parser("doctor", help="verify config, state and alert settings")

    p = sub.add_parser("serve", help="local HTTP ping endpoint")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    return parser


COMMANDS = {
    "setup": cmd_setup, "add": cmd_add, "remove": cmd_remove,
    "list": cmd_list, "ping": cmd_ping, "check": cmd_check,
    "status": cmd_status, "report": cmd_report,
    "doctor": cmd_doctor, "serve": cmd_serve,
}


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    args.config = default_config_path(args.config)
    try:
        return COMMANDS[args.command](args)
    except WatchdogError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
