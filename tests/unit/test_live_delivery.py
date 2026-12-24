from datetime import UTC, datetime
from http.client import IncompleteRead
from io import BytesIO
import unittest

from job_watcher.config_live import QuietHours


class LiveDeliveryTests(unittest.TestCase):
    def test_replay_of_pre_link_evaluation_is_idempotent_but_real_conflicts_still_fail(self):
        import json
        from job_watcher.config_live import LiveConfig
        from job_watcher.telegram_bot.processor import LiveNotificationProcessor
        from tests.live_helpers import live_config_data, live_evaluation_event, make_live_evaluation

        evaluation = make_live_evaluation()
        old = evaluation.model_dump(mode="json")
        for key in ("company_website_url", "company_careers_url", "hiring_locations"):
            old["facts"].pop(key)

        class Connection:
            def execute(self, sql, params):
                if sql.startswith("INSERT"):
                    raise AssertionError("replay must not insert a second evaluation")
                return self

            def fetchone(self):
                return (old,)

        processor = LiveNotificationProcessor(
            LiveConfig.model_validate_json(json.dumps(live_config_data()))
        )
        processor.handle(Connection(), live_evaluation_event(evaluation))
        old["facts"]["role"] = "Different role"
        with self.assertRaisesRegex(ValueError, "conflicting evaluation version"):
            processor.handle(Connection(), live_evaluation_event(evaluation))

    def test_html_mode_is_explicit_and_legacy_messages_remain_plain(self):
        from tests.http_bot import HttpBotServer

        with HttpBotServer() as server:
            client = server.client()
            client.send_message(123456, "<b>Company</b>", parse_mode="HTML")
            client.send_message(123456, "literal <company> & text")
            self.assertEqual(server.messages[0]["parse_mode"], "HTML")
            self.assertNotIn("parse_mode", server.messages[1])
            self.assertEqual(server.messages[1]["text"], "literal <company> & text")
            with self.assertRaises(ValueError):
                client.send_message(123456, "text", parse_mode="unexpected")

    def test_gate_beyond_any_settable_wait_is_boot_clock_skew(self):
        from datetime import timedelta
        from job_watcher.telegram_bot.policy import wait_is_stale

        now = datetime(2026, 11, 23, 18, 43, tzinfo=UTC)
        self.assertFalse(wait_is_stale(now + timedelta(seconds=3660), now, 60))
        self.assertTrue(wait_is_stale(now + timedelta(hours=5), now, 60))

    def test_quiet_hour_boundaries_defer_all_alerts_until_morning(self):
        from job_watcher.telegram_bot.policy import NotificationPolicy, next_allowed_send

        policy = NotificationPolicy(timezone="Asia/Yekaterinburg", quiet_hours=QuietHours())
        for value, want in [
            ("2026-10-23T17:59:59+00:00", "2026-10-23T17:59:59+00:00"),
            ("2026-10-23T18:00:00+00:00", "2026-10-24T03:00:00+00:00"),
            ("2026-10-23T18:30:00+00:00", "2026-10-24T03:00:00+00:00"),
            ("2026-10-24T02:59:59+00:00", "2026-10-24T03:00:00+00:00"),
            ("2026-10-24T03:00:00+00:00", "2026-10-24T03:00:00+00:00"),
        ]:
            with self.subTest(value=value):
                self.assertEqual(
                    next_allowed_send(datetime.fromisoformat(value), policy).isoformat(), want
                )
        self.assertIsNone(
            next_allowed_send(
                datetime(2026, 10, 23, 6, tzinfo=UTC), policy.model_copy(update={"paused": True})
            )
        )

    def test_dst_gap_moves_end_to_first_valid_time_and_fold_uses_last_end(self):
        from job_watcher.telegram_bot.policy import NotificationPolicy, next_allowed_send

        policy = NotificationPolicy(
            timezone="Europe/Berlin", quiet_hours=QuietHours(start="01:00", end="02:30")
        )
        self.assertEqual(
            next_allowed_send(
                datetime.fromisoformat("2026-03-29T00:30:00+00:00"), policy
            ).isoformat(),
            "2026-03-29T01:00:00+00:00",
        )
        self.assertEqual(
            next_allowed_send(
                datetime.fromisoformat("2026-10-25T00:45:00+00:00"), policy
            ).isoformat(),
            "2026-10-25T01:30:00+00:00",
        )

    def test_incomplete_http_body_is_an_uncertain_send_not_an_unhandled_error(self):
        from job_watcher.telegram_bot.api import BotApiClient, BotApiError

        class Response(BytesIO):
            def read(self, *args):
                raise IncompleteRead(b"partial", 100)

        with self.assertRaises(BotApiError) as raised:
            BotApiClient(
                "987654:synthetic-secret-not-real", transport=lambda *a, **kw: Response()
            ).send_message(123456, "body")
        self.assertEqual(raised.exception.kind, "uncertain")
