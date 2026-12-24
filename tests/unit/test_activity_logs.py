"""Observable runtime health transitions, not just error-only output."""

from contextlib import redirect_stderr
from io import StringIO
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from job_watcher.config_live import LiveConfig
from tests.live_helpers import live_config_data


def unbound_config():
    return LiveConfig.model_validate(
        live_config_data(owner_user_id=None, destination_chat_id=None, notification_bot_id=None)
    )


class ActivityTests(unittest.TestCase):
    def test_actual_success_recovery_and_periodic_activity_are_visible(self):
        from job_watcher.infrastructure.reporting import ActivityReporter
        from job_watcher.telegram_bot.api import BotApiError

        tick = [0]
        output = StringIO()
        with redirect_stderr(output):
            reporter = ActivityReporter("telegram_bot", "bot_poller", clock=lambda: tick[0])
            reporter.success(requests=2, connections=1)
            tick[0] = 10
            reporter.success(requests=4, connections=1)
            reporter.failure(
                BotApiError(
                    "transport_failure", reason="tls_handshake_timeout", operation="getUpdates"
                )
            )
            tick[0] = 11
            reporter.success(requests=6, connections=2)
            tick[0] = 12
            reporter.success(requests=8, connections=2)
            tick[0] = 72
            reporter.success(requests=10, connections=2)
        rows = [json.loads(x) for x in output.getvalue().splitlines()]
        self.assertEqual([x["state"] for x in rows], ["ready", "retrying", "recovered", "healthy"])
        self.assertEqual(rows[1]["reason"], "tls_handshake_timeout")
        self.assertEqual(rows[1]["operation"], "getUpdates")
        self.assertEqual(rows[-1]["successful_cycles"], 5)
        self.assertEqual(rows[-1]["connections"], 2)
        self.assertIn("last_success_at", rows[-1])

    def test_poller_does_not_report_a_cooldown_skip_as_recovery(self):
        from job_watcher.infrastructure.runtime import _live_poller
        from job_watcher.telegram_bot.live_runtime import PollResult

        outcomes = [
            PollResult(error_code="transport_failure", error_reason="tls_handshake_timeout"),
            PollResult(),
            PollResult(polled=True),
        ]
        stop = SimpleNamespace(done=False, is_set=lambda: stop.done, wait=lambda _: False)

        def poll(*args):
            result = outcomes.pop(0)
            if not outcomes:
                stop.done = True
            return result

        client = SimpleNamespace(close=lambda: None, transport_statistics=lambda: {})
        settings = SimpleNamespace(service="telegram_bot", config=unbound_config())
        output = StringIO()
        with (
            redirect_stderr(output),
            patch("job_watcher.telegram_bot.live_runtime.create_bot_client", return_value=client),
            patch("job_watcher.telegram_bot.live_runtime.poll_once", poll),
        ):
            _live_poller(settings, stop)
        rows = [json.loads(x) for x in output.getvalue().splitlines()]
        self.assertEqual([x["state"] for x in rows], ["retrying", "recovered"])
        self.assertEqual(rows[-1]["successful_cycles"], 1)

    def test_database_failure_is_actionable_without_credentials(self):
        import psycopg
        from job_watcher.config import DatabaseSettings
        from job_watcher.infrastructure.database import connect_database
        from job_watcher.infrastructure.runtime import _report

        settings = DatabaseSettings(
            dsn="postgresql://synthetic-secret@127.0.0.1/example", schema_name="matcher"
        )
        with patch(
            "job_watcher.infrastructure.database.psycopg.connect",
            side_effect=psycopg.OperationalError("synthetic-secret"),
        ):
            with self.assertRaises(RuntimeError) as raised:
                connect_database(settings)
        output = StringIO()
        with redirect_stderr(output):
            _report(SimpleNamespace(service="matcher"), "worker", raised.exception)
        self.assertEqual(json.loads(output.getvalue())["error_code"], "database_unavailable")
        self.assertNotIn("synthetic-secret", output.getvalue())

    def test_exception_details_and_extra_metrics_cannot_leak_payloads(self):
        from job_watcher.infrastructure.reporting import ActivityReporter

        error = RuntimeError("synthetic-private-exception")
        error.reason = "synthetic-private-reason"
        error.operation = "synthetic-private-operation"
        output = StringIO()
        with redirect_stderr(output):
            reporter = ActivityReporter("matcher", "worker")
            reporter.failure(error)
            reporter.success(body="synthetic-private-body", requests=2)
        self.assertNotIn("synthetic-private", output.getvalue())

    def test_waiting_does_not_clear_a_failed_delivery(self):
        from job_watcher.infrastructure.reporting import ActivityReporter
        from job_watcher.telegram_bot.api import BotApiError

        output = StringIO()
        with redirect_stderr(output):
            reporter = ActivityReporter("telegram_bot", "bot_sender")
            reporter.failure(
                BotApiError(
                    "transport_failure", reason="tls_handshake_timeout", operation="sendMessage"
                )
            )
            reporter.waiting(requests=1, connections=1)
            reporter.success(requests=2, connections=2)
        self.assertEqual(
            [json.loads(x)["state"] for x in output.getvalue().splitlines()],
            ["retrying", "waiting", "recovered"],
        )

    def test_sender_failure_then_idle_is_not_reported_as_success(self):
        from job_watcher.infrastructure.runtime import _live_sender
        from job_watcher.telegram_bot.api import BotApiError

        stop = SimpleNamespace(done=False, is_set=lambda: stop.done, wait=lambda _: False)
        calls = [0]

        def send(settings, client, clock, *, on_outcome=None):
            calls[0] += 1
            if calls[0] == 1:
                if on_outcome:
                    on_outcome(
                        BotApiError(
                            "transport_failure",
                            reason="tls_handshake_timeout",
                            operation="sendMessage",
                        )
                    )
                return True
            if calls[0] == 2:
                return False
            if on_outcome:
                on_outcome(None)
            stop.done = True
            return True

        client = SimpleNamespace(close=lambda: None, transport_statistics=lambda: {})
        settings = SimpleNamespace(service="telegram_bot", config=unbound_config())
        output = StringIO()
        with (
            redirect_stderr(output),
            patch("job_watcher.telegram_bot.live_runtime.create_bot_client", return_value=client),
            patch("job_watcher.telegram_bot.delivery.send_once", send),
            patch("job_watcher.telegram_bot.monitor.send_monitor_once", return_value=False),
        ):
            _live_sender(settings, stop)
        rows = [json.loads(x) for x in output.getvalue().splitlines()]
        self.assertEqual([x["state"] for x in rows], ["retrying", "waiting", "recovered"])
        self.assertEqual(rows[-1]["successful_cycles"], 1)
