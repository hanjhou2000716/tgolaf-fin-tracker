import datetime as dt
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

import requests

from health_check import (
    AlertDeliveryUnknown, AlertRejected, TAIPEI, alert_plan, deliver_intent,
    incident_key, load_incident_state, main, send_alert,
)


ISSUE = "Skynet Monitoring US SOURCE_UNAVAILABLE: symbol=^VIX actual=— expected=— reason=HISTORY_SESSION_GAP attempts=1"
NOW = dt.datetime(2026, 1, 8, 8, 0, tzinfo=TAIPEI)
EMPTY = {"schemaVersion": 2, "active": {}}


class WatchdogCheckpointTests(unittest.TestCase):
    def test_confirmed_delivery_then_backup_and_rerun(self):
        with tempfile.TemporaryDirectory() as temporary:
            state_path = Path(temporary) / "health-watchdog-state.json"
            intent_path = Path(temporary) / "intent.json"
            with patch.dict(os.environ, {"HEALTH_WATCHDOG_STATE_FILE": str(state_path),
                                         "HEALTH_WATCHDOG_INTENT_FILE": str(intent_path)}), \
                 patch("health_check.fetch_status", side_effect=[[], [ISSUE]] * 4), \
                 patch("health_check.load_incident_state", side_effect=lambda: (
                     json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else EMPTY
                 )), patch("health_check.send_alert") as send:
                for hours in (0, 0, 24, 48):
                    main(dry_run=False, now=NOW + dt.timedelta(hours=hours))
                    before_delivery = json.loads(state_path.read_text(encoding="utf-8"))
                    if hours == 0 and send.call_count == 0:
                        self.assertEqual(before_delivery["active"][incident_key(ISSUE)]["delivery"], "DELIVERY_UNKNOWN")
                        self.assertEqual(alert_plan([ISSUE], before_delivery, NOW)[0], [])
                    deliver_intent(intent_path)
                send.assert_called_once_with([ISSUE])
                final = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(final["active"][incident_key(ISSUE)]["delivery"], "SENT")

    def test_rejection_and_ambiguous_http_have_different_contracts(self):
        with patch.dict(os.environ, {"TELEGRAM_TOKEN": "fake", "TELEGRAM_CHAT_ID": "fake"}), \
             patch("requests.post") as post:
            post.return_value.status_code = 429
            post.return_value.json.return_value = {"ok": False}
            with self.assertRaises(AlertRejected):
                send_alert([ISSUE])
            post.return_value.status_code = 200
            post.return_value.json.return_value = {"ok": True}
            with self.assertRaises(AlertDeliveryUnknown):
                send_alert([ISSUE])
            post.side_effect = requests.Timeout("sensitive request")
            with self.assertRaisesRegex(AlertDeliveryUnknown, "Timeout") as failure:
                send_alert([ISSUE])
            self.assertNotIn("sensitive request", str(failure.exception))

    def test_missing_checkpoint_from_a_successful_upload_is_not_bootstrap(self):
        env = {"GITHUB_TOKEN": "fake", "GITHUB_REPOSITORY": "owner/repo", "GITHUB_RUN_ID": "20"}
        steps = [{"name": "Persist delivery checkpoint before Telegram", "conclusion": "success"}]
        responses = [self.response({"workflow_runs": [{"id": 19, "event": "schedule"}]}),
                     self.response({"artifacts": []}), self.response({"artifacts": []}),
                     self.response({"jobs": [{"steps": steps}]})]
        with patch("requests.get", side_effect=responses):
            with self.assertRaisesRegex(RuntimeError, "WATCHDOG_STATE_UNAVAILABLE"):
                load_incident_state(environ=env)

    def test_same_run_rerun_retains_prior_attempt_checkpoint(self):
        env = {"GITHUB_TOKEN": "fake", "GITHUB_REPOSITORY": "owner/repo", "GITHUB_RUN_ID": "20"}
        _, state = alert_plan([ISSUE], EMPTY, NOW)
        state["active"][incident_key(ISSUE)].update(delivery="DELIVERY_UNKNOWN", alertRank=1)
        content = io.BytesIO()
        with zipfile.ZipFile(content, "w") as archive:
            archive.writestr("health-watchdog-state.json", json.dumps(state))
        intent = {"name": "health-watchdog-state-intent-1", "id": 10,
                  "created_at": "2026-01-08T00:00:02Z", "archive_download_url": "https://example.test/intent"}
        final = {"name": "health-watchdog-state-1", "id": 9,
                 "created_at": "2026-01-08T00:00:01Z", "archive_download_url": "https://example.test/final"}
        base = [self.response({"workflow_runs": [{"id": 19, "event": "repository_dispatch"}]}), self.response({"artifacts": [intent]}),
                self.response({"artifacts": [final]})]
        with patch("requests.get", side_effect=[*base, self.response(content=content.getvalue())]) as get:
            loaded = load_incident_state(environ=env)
            self.assertEqual(get.call_args.args[0], intent["archive_download_url"])
            self.assertEqual(alert_plan([ISSUE], loaded, NOW)[0], [])
        with patch("requests.get", side_effect=[*base, self.response(content=b"invalid zip")]):
            with self.assertRaisesRegex(RuntimeError, "WATCHDOG_STATE_UNAVAILABLE"):
                load_incident_state(environ=env)
        # Corrupt final evidence can only fall back to intent from the same attempt.
        finished = dict(final, created_at="2026-01-08T00:00:03Z")
        same_attempt = [self.response({"workflow_runs": [{"id": 19, "event": "schedule"}]}),
                        self.response({"artifacts": [intent, finished]}),
                        self.response({"artifacts": []}),
                        self.response({"jobs": [{"steps": [
                            {"name": "Persist delivery checkpoint before Telegram", "conclusion": "skipped"},
                        ]}]}),
                        self.response(content=b"invalid zip"),
                        self.response(content=content.getvalue())]
        with patch("requests.get", side_effect=same_attempt) as get:
            loaded = load_incident_state(environ=env)
            self.assertEqual(get.call_args.args[0], intent["archive_download_url"])
            self.assertEqual(alert_plan([ISSUE, ISSUE.replace("^VIX", "NEW")], loaded, NOW)[0],
                             [ISSUE.replace("^VIX", "NEW")])

    def test_invalid_push_record_does_not_hide_last_normal_schedule_state(self):
        env = {"GITHUB_TOKEN": "fake", "GITHUB_REPOSITORY": "owner/repo", "GITHUB_RUN_ID": "20"}
        _, state = alert_plan([ISSUE], EMPTY, NOW)
        state["active"][incident_key(ISSUE)].update(
            delivery="SENT", alertRank=1, lastAlertAt=NOW.isoformat(),
        )
        content = io.BytesIO()
        with zipfile.ZipFile(content, "w") as archive:
            archive.writestr("health-watchdog-state.json", json.dumps(state))
        runs = [{"id": 19, "event": "push", "updated_at": "2026-01-08T00:01:00Z"},
                {"id": 18, "event": "schedule", "updated_at": "2026-01-08T00:00:00Z"}]
        artifact = {"name": "health-watchdog-state", "archive_download_url": "https://example.test/state"}
        with patch("requests.get", side_effect=[
            self.response({"workflow_runs": runs}), self.response({"artifacts": []}),
            self.response({"artifacts": [artifact]}), self.response(content=content.getvalue()),
        ]) as get:
            loaded = load_incident_state(environ=env)
            self.assertTrue(get.call_args_list[2].args[0].endswith("/runs/18/artifacts"))
        self.assertEqual(alert_plan([ISSUE], loaded, NOW + dt.timedelta(hours=25))[0], [])

    @staticmethod
    def response(value=None, content=b""):
        response = Mock()
        response.json.return_value = value
        response.content = content
        return response
