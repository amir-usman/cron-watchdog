#!/usr/bin/env python3
"""Tests for cron_watchdog. Run: python3 -m unittest discover -s tests -v"""

import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

BIN = os.path.join(os.path.dirname(__file__), "..", "bin", "cron_watchdog.py")
spec = importlib.util.spec_from_file_location("cron_watchdog", BIN)
cw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cw)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def make_config(**job_overrides):
    job = {"interval_seconds": 3600, "grace_seconds": 600,
           "remind_every_seconds": 3600, "alert_channels": ["webhook"],
           "min_metric": None, "metric_name": "value"}
    job.update(job_overrides)
    return cw.validate_config({"jobs": {"backup": job}})


class FakeTransport:
    def __init__(self, status=200):
        self.calls = []
        self.status = status

    def __call__(self, url, body, headers):
        self.calls.append((url, json.loads(body.decode("utf-8"))))
        return self.status


ENV = {cw.ENV_WEBHOOK_URL: "https://example.invalid/hook",
       cw.ENV_TELEGRAM_TOKEN: "test-token-not-real",
       cw.ENV_TELEGRAM_CHAT: "12345"}


class DurationTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(cw.parse_duration("90"), 90)
        self.assertEqual(cw.parse_duration("15m"), 900)
        self.assertEqual(cw.parse_duration("1h"), 3600)
        self.assertEqual(cw.parse_duration("1d"), 86400)
        self.assertEqual(cw.parse_duration(45), 45)

    def test_parse_rejects_garbage(self):
        for bad in ("soon", "1w", "-5m", ""):
            with self.assertRaises(cw.WatchdogError):
                cw.parse_duration(bad)


class ConfigValidationTests(unittest.TestCase):
    def test_valid_config_normalised(self):
        config = make_config()
        self.assertEqual(config["jobs"]["backup"]["interval_seconds"], 3600)

    def test_bad_job_name(self):
        with self.assertRaises(cw.WatchdogError):
            cw.validate_config({"jobs": {"../etc": {"interval_seconds": 60}}})

    def test_zero_interval(self):
        with self.assertRaises(cw.WatchdogError):
            make_config(interval_seconds=0)

    def test_unknown_channel(self):
        with self.assertRaises(cw.WatchdogError):
            make_config(alert_channels=["pigeon"])

    def test_empty_channels(self):
        with self.assertRaises(cw.WatchdogError):
            make_config(alert_channels=[])


class OverdueTests(unittest.TestCase):
    def setUp(self):
        self.config = make_config()
        self.state = {"jobs": {}}
        self.transport = FakeTransport()
        cw.record_ping(self.config, self.state, "backup", T0,
                       env=ENV, transport=self.transport)

    def check(self, when):
        return cw.run_check(self.config, self.state, when,
                            env=ENV, transport=self.transport)[0]

    def test_within_interval_ok(self):
        result = self.check(T0 + timedelta(minutes=59))
        self.assertEqual(result["state"], "ok")
        self.assertEqual(self.transport.calls, [])

    def test_grace_period_protects(self):
        # 1h interval + 10m grace: at +65m still fine, no alert.
        result = self.check(T0 + timedelta(minutes=65))
        self.assertEqual(result["state"], "ok")
        self.assertEqual(self.transport.calls, [])

    def test_overdue_after_grace_alerts_once(self):
        result = self.check(T0 + timedelta(minutes=71))
        self.assertEqual(result["state"], "overdue")
        self.assertTrue(result["alert_sent"])
        self.assertEqual(len(self.transport.calls), 1)
        payload = self.transport.calls[0][1]
        self.assertEqual(payload["event"], "overdue")
        self.assertEqual(payload["job"], "backup")

    def test_deduplication_no_spam(self):
        self.check(T0 + timedelta(minutes=71))
        for extra in (1, 5, 30, 59):  # reminders only after 1h
            result = self.check(T0 + timedelta(minutes=71 + extra))
            self.assertEqual(result["state"], "overdue")
            self.assertFalse(result["alert_sent"])
        self.assertEqual(len(self.transport.calls), 1)

    def test_reminder_after_interval(self):
        self.check(T0 + timedelta(minutes=71))
        result = self.check(T0 + timedelta(minutes=71 + 61))
        self.assertTrue(result["alert_sent"])
        self.assertEqual(len(self.transport.calls), 2)
        self.assertEqual(self.transport.calls[1][1]["event"], "reminder")

    def test_recovery_notice_on_ping(self):
        self.check(T0 + timedelta(minutes=71))
        result = cw.record_ping(self.config, self.state, "backup",
                                T0 + timedelta(hours=3),
                                env=ENV, transport=self.transport)
        self.assertTrue(result["recovered"])
        self.assertEqual(self.transport.calls[-1][1]["event"], "recovery")
        # And the job is healthy again afterwards.
        follow = self.check(T0 + timedelta(hours=3, minutes=30))
        self.assertEqual(follow["state"], "ok")

    def test_never_pinged_job_alerts_from_registration(self):
        config = make_config()
        state = {"jobs": {}}
        cw.job_state(state, "backup", T0)  # registered, never pinged
        result = cw.run_check(config, state, T0 + timedelta(hours=2),
                              env=ENV, transport=self.transport)[0]
        self.assertEqual(result["state"], "overdue")

    def test_unknown_job_ping_rejected(self):
        with self.assertRaises(cw.WatchdogError):
            cw.record_ping(self.config, self.state, "nope", T0,
                           env=ENV, transport=self.transport)


class MetricTests(unittest.TestCase):
    def setUp(self):
        self.config = make_config(min_metric=10, metric_name="files")
        self.state = {"jobs": {}}
        self.transport = FakeTransport()

    def ping(self, when, metric):
        return cw.record_ping(self.config, self.state, "backup", when,
                              metric=metric, env=ENV,
                              transport=self.transport)

    def test_metric_below_minimum_alerts(self):
        result = self.ping(T0, metric=3)
        self.assertEqual(result["state"], "metric_low")
        self.assertTrue(result["alert_sent"])
        self.assertEqual(self.transport.calls[0][1]["event"], "metric_low")

    def test_metric_at_minimum_ok(self):
        result = self.ping(T0, metric=10)
        self.assertEqual(result["state"], "ok")
        self.assertEqual(self.transport.calls, [])

    def test_metric_recovery(self):
        self.ping(T0, metric=1)
        result = self.ping(T0 + timedelta(hours=1), metric=50)
        self.assertTrue(result["recovered"])
        self.assertEqual(self.transport.calls[-1][1]["event"], "recovery")

    def test_metric_low_not_spammed(self):
        self.ping(T0, metric=1)
        result = self.ping(T0 + timedelta(minutes=5), metric=2)
        self.assertEqual(result["state"], "metric_low")
        self.assertFalse(result["alert_sent"])
        self.assertEqual(len(self.transport.calls), 1)


class AlertChannelTests(unittest.TestCase):
    def payload(self):
        return {"event": "overdue", "job": "backup",
                "message": "No ping.", "at": cw.to_iso(T0)}

    def test_log_channel(self):
        out = io.StringIO()
        self.assertTrue(cw.send_alert("log", self.payload(), env={}, out=out))
        self.assertIn("backup", out.getvalue())

    def test_webhook_missing_env_skips_without_leaking(self):
        self.assertFalse(cw.send_alert("webhook", self.payload(), env={},
                                       transport=FakeTransport()))

    def test_telegram_uses_env_token(self):
        transport = FakeTransport()
        self.assertTrue(cw.send_alert("telegram", self.payload(), env=ENV,
                                      transport=transport))
        url, body = transport.calls[0]
        self.assertIn("api.telegram.org", url)
        self.assertEqual(body["chat_id"], "12345")
        self.assertNotIn("test-token-not-real", json.dumps(body))

    def test_transport_failure_is_not_fatal(self):
        def boom(url, body, headers):
            raise OSError("network down")
        self.assertFalse(cw.send_alert("webhook", self.payload(), env=ENV,
                                       transport=boom))


class WizardTests(unittest.TestCase):
    def test_wizard_writes_config_without_secrets(self):
        answers = iter(["nightly-backup", "1d", "2h", "2", "6h", "5",
                        "files"])
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cron-watchdog.json")
            config = cw.run_setup(path, input_fn=lambda prompt: next(answers),
                                  out=io.StringIO(), now=T0)
            self.assertIsNotNone(config)
            with open(path, encoding="utf-8") as handle:
                saved = json.load(handle)
            job = saved["jobs"]["nightly-backup"]
            self.assertEqual(job["interval_seconds"], 86400)
            self.assertEqual(job["grace_seconds"], 7200)
            self.assertEqual(job["alert_channels"], ["telegram"])
            self.assertEqual(job["min_metric"], 5)
            raw = json.dumps(saved).lower()
            for forbidden in ("token", "secret", "password", "chat_id"):
                self.assertNotIn(forbidden, raw)

    def test_wizard_refuses_overwrite_without_confirmation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cron-watchdog.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write('{"jobs": {}}')
            result = cw.run_setup(path, input_fn=lambda prompt: "n",
                                  out=io.StringIO(), now=T0)
            self.assertIsNone(result)
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle), {"jobs": {}})


class PersistenceTests(unittest.TestCase):
    def test_atomic_write_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sub", "state.json")
            cw.atomic_write_json(path, {"jobs": {"a": {"x": 1}}})
            self.assertEqual(cw.read_json(path, None),
                             {"jobs": {"a": {"x": 1}}})
            leftovers = [f for f in os.listdir(os.path.dirname(path))
                         if f.endswith(".tmp")]
            self.assertEqual(leftovers, [])

    def test_status_rows(self):
        config = make_config()
        state = {"jobs": {}}
        cw.record_ping(config, state, "backup", T0, env=ENV,
                       transport=FakeTransport())
        rows = cw.status_rows(config, state, T0 + timedelta(minutes=30))
        self.assertEqual(rows[0]["state"], "ok")
        self.assertIsNotNone(rows[0]["next_deadline"])


class CauseSummaryTests(unittest.TestCase):
    def setUp(self):
        self.config = make_config()
        self.state = {"jobs": {}}
        self.transport = FakeTransport()

    def ping(self, when, metric=None, config=None):
        return cw.record_ping(config or self.config, self.state, "backup",
                              when, metric=metric, env=ENV,
                              transport=self.transport)

    def test_never_pinged_cause(self):
        cw.job_state(self.state, "backup", T0)
        cause = cw.likely_cause("backup", self.config["jobs"]["backup"],
                                self.state["jobs"]["backup"],
                                T0 + timedelta(hours=2), "overdue")
        self.assertIn("never pinged", cause["summary"])
        self.assertIn("ping line", cause["suggested_next_step"])

    def test_abrupt_silence_after_regular_pings(self):
        for hours in range(6):
            self.ping(T0 + timedelta(hours=hours))
        cause = cw.likely_cause("backup", self.config["jobs"]["backup"],
                                self.state["jobs"]["backup"],
                                T0 + timedelta(hours=7, minutes=30),
                                "overdue")
        self.assertIn("abruptly", cause["summary"])

    def test_declining_metric_before_silence(self):
        config = make_config(min_metric=1, metric_name="files")
        for hours, metric in enumerate((100, 60, 20)):
            self.ping(T0 + timedelta(hours=hours), metric=metric,
                      config=config)
        cause = cw.likely_cause("backup", config["jobs"]["backup"],
                                self.state["jobs"]["backup"],
                                T0 + timedelta(hours=4), "overdue")
        self.assertIn("shrinking", cause["summary"])

    def test_metric_low_cause(self):
        config = make_config(min_metric=10, metric_name="files")
        self.ping(T0, metric=100, config=config)
        self.ping(T0 + timedelta(hours=1), metric=50, config=config)
        result = self.ping(T0 + timedelta(hours=2), metric=5, config=config)
        self.assertEqual(result["state"], "metric_low")
        payload = self.transport.calls[-1][1]
        self.assertIn("likely_cause", payload)
        self.assertIn("shrinking", payload["likely_cause"])

    def test_overdue_alert_carries_cause(self):
        self.ping(T0)
        cw.run_check(self.config, self.state, T0 + timedelta(hours=2),
                     env=ENV, transport=self.transport)
        payload = self.transport.calls[-1][1]
        self.assertEqual(payload["event"], "overdue")
        self.assertIn("likely_cause", payload)
        self.assertIn("suggested_next_step", payload)
        self.assertTrue(payload["evidence"])

    def test_repeated_recovery_cause(self):
        self.ping(T0)
        for cycle in range(3):
            base = T0 + timedelta(hours=cycle * 4)
            cw.run_check(self.config, self.state,
                         base + timedelta(hours=2),
                         env=ENV, transport=self.transport)
            self.ping(base + timedelta(hours=3))
        cw.run_check(self.config, self.state, T0 + timedelta(hours=14),
                     env=ENV, transport=self.transport)
        cause = cw.likely_cause("backup", self.config["jobs"]["backup"],
                                self.state["jobs"]["backup"],
                                T0 + timedelta(hours=14), "overdue")
        self.assertIn("flaky", cause["summary"])


class ReportTests(unittest.TestCase):
    def test_report_json_shape(self):
        config = make_config()
        state = {"jobs": {}}
        cw.record_ping(config, state, "backup", T0, env=ENV,
                       transport=FakeTransport())
        report = cw.health_report(config, state,
                                  T0 + timedelta(hours=3))
        json.dumps(report)  # must be serialisable
        self.assertEqual(report["tool"], "cron-watchdog")
        self.assertEqual(report["summary"]["overdue"], 1)
        job = report["jobs"][0]
        self.assertEqual(job["state"], "overdue")
        self.assertGreater(job["overdue_minutes"], 0)
        self.assertIn("likely_cause", job)
        self.assertIn("suggested_next_step", job)
        self.assertEqual(job["ping_history"]["count"], 1)

    def test_report_healthy(self):
        config = make_config()
        state = {"jobs": {}}
        cw.record_ping(config, state, "backup", T0, env=ENV,
                       transport=FakeTransport())
        report = cw.health_report(config, state,
                                  T0 + timedelta(minutes=30))
        self.assertEqual(report["summary"]["ok"], 1)
        self.assertEqual(report["jobs"][0]["overdue_minutes"], 0)


class DriftTests(unittest.TestCase):
    def make_drift_config(self):
        return make_config(interval_seconds=4 * 3600, grace_seconds=3600,
                           drift_warning=True, drift_factor=1.5,
                           drift_min_samples=5)

    def seed_regular(self, config, state, transport, count=8):
        for hours in range(count):
            cw.record_ping(config, state, "backup",
                           T0 + timedelta(hours=hours),
                           env=ENV, transport=transport)

    def test_drift_off_by_default(self):
        config = make_config(interval_seconds=4 * 3600)
        state = {"jobs": {}}
        transport = FakeTransport()
        self.seed_regular(config, state, transport)
        result = cw.run_check(config, state, T0 + timedelta(hours=9),
                              env=ENV, transport=transport)[0]
        self.assertIsNone(result["drift"])
        self.assertEqual(transport.calls, [])

    def test_drift_warns_before_overdue(self):
        config = self.make_drift_config()
        state = {"jobs": {}}
        transport = FakeTransport()
        self.seed_regular(config, state, transport)
        # Typical gap 1h; at last_ping+2h silence is 2x typical but the
        # deadline (4h interval + 1h grace) is far away.
        result = cw.run_check(config, state, T0 + timedelta(hours=9),
                              env=ENV, transport=transport)[0]
        self.assertEqual(result["state"], "ok")
        self.assertIsNotNone(result["drift"])
        self.assertTrue(result["drift_alert_sent"])
        self.assertEqual(transport.calls[-1][1]["event"], "drift_warning")

    def test_drift_alert_deduplicated(self):
        config = self.make_drift_config()
        state = {"jobs": {}}
        transport = FakeTransport()
        self.seed_regular(config, state, transport)
        cw.run_check(config, state, T0 + timedelta(hours=9),
                     env=ENV, transport=transport)
        result = cw.run_check(config, state,
                              T0 + timedelta(hours=9, minutes=5),
                              env=ENV, transport=transport)[0]
        self.assertFalse(result["drift_alert_sent"])
        self.assertEqual(len(transport.calls), 1)

    def test_drift_needs_enough_history(self):
        config = self.make_drift_config()
        state = {"jobs": {}}
        transport = FakeTransport()
        self.seed_regular(config, state, transport, count=3)
        result = cw.run_check(config, state, T0 + timedelta(hours=6),
                              env=ENV, transport=transport)[0]
        self.assertIsNone(result["drift"])

    def test_drift_config_validation(self):
        with self.assertRaises(cw.WatchdogError):
            make_config(drift_factor=1)
        with self.assertRaises(cw.WatchdogError):
            make_config(drift_warning="yes")


if __name__ == "__main__":
    unittest.main()
