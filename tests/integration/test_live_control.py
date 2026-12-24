from datetime import UTC, datetime
import json
from uuid import uuid4

from job_watcher.config_live import LiveConfig
from tests.integration.support import ServiceCase
from tests.live_helpers import live_config_data, make_live_evaluation, live_evaluation_event

NOW = datetime(2026, 10, 23, 6, tzinfo=UTC)


class LiveControlIntegrationTests(ServiceCase):
    def config(self):
        return LiveConfig.model_validate_json(
            json.dumps(live_config_data(notifications_enabled=True, notification_bot_id=987654))
        )

    def update(self, ident=1, text="/start", **changes):
        from job_watcher.telegram_bot.api import BotUpdate

        value = dict(
            update_id=ident, sender_id=123456, chat_id=123456, chat_type="private", text=text
        )
        value.update(changes)
        return BotUpdate(**value)

    def start(self, conn):
        from job_watcher.telegram_bot.control import persist_bot_update

        persist_bot_update(conn, self.update(), self.config(), NOW)

    def test_owner_binding_pause_replay_and_poll_offset_are_durable(self):
        from job_watcher.telegram_bot.control import persist_bot_update

        with self.role_connection("telegram_bot") as conn:
            self.start(conn)
            persist_bot_update(conn, self.update(2, "/pause"), self.config(), NOW)
            persist_bot_update(conn, self.update(2, "/pause"), self.config(), NOW)
            self.assertEqual(
                conn.execute("SELECT bound,paused FROM bot_control").fetchone(), (True, True)
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM outbound_parts").fetchone()[0], 2)
            self.assertEqual(
                conn.execute("SELECT next_update_id FROM bot_poll_state").fetchone()[0], 3
            )
        with self.role_connection("telegram_bot") as conn:
            persist_bot_update(conn, self.update(3, "/resume"), self.config(), NOW)
            self.assertFalse(conn.execute("SELECT paused FROM bot_control").fetchone()[0])

    def test_binding_cannot_be_replaced_by_start_or_config_destination_change(self):
        from job_watcher.telegram_bot.control import persist_bot_update

        with self.role_connection("telegram_bot") as conn:
            self.start(conn)
            changed = self.config().model_copy(update={"notification_bot_id": 987655})
            with self.assertRaises(ValueError):
                persist_bot_update(conn, self.update(2), changed, NOW)
            self.assertEqual(
                conn.execute("SELECT notification_bot_id FROM bot_control").fetchone()[0], 987654
            )

    def test_command_and_offset_rollback_together(self):

        with self.assertRaises(RuntimeError):
            with self.role_connection("telegram_bot") as conn:
                self.start(conn)
                raise RuntimeError("synthetic crash before commit")
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM bot_control").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM bot_poll_state").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM outbound_parts").fetchone()[0], 0)

    def test_replayed_evaluations_create_only_one_live_intent_and_no_local_messages(self):
        from job_watcher.telegram_bot.processor import LiveNotificationProcessor

        with self.role_connection("telegram_bot") as conn:
            self.start(conn)
            event = live_evaluation_event(make_live_evaluation())
            processor = LiveNotificationProcessor(self.config())
            processor.handle(conn, event)
            processor.handle(conn, event)
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM deliveries WHERE transport='telegram'"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM local_messages").fetchone()[0], 0)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM live_delivery_snapshots").fetchone()[0], 1
            )

    def test_unsent_alert_is_superseded_by_new_evaluation_without_mutating_snapshot(self):
        from job_watcher.telegram_bot.processor import LiveNotificationProcessor

        evaluation = make_live_evaluation()
        processor = LiveNotificationProcessor(self.config())
        with self.role_connection("telegram_bot") as conn:
            self.start(conn)
            processor.handle(conn, live_evaluation_event(evaluation))
            original = conn.execute("SELECT payload FROM live_delivery_snapshots").fetchone()[0]
            rejected = evaluation.model_copy(
                update={
                    "vacancy_version": 2,
                    "profile_results": [
                        evaluation.profile_results[0].model_copy(update={"category": "rejected"})
                    ],
                }
            )
            processor.handle(conn, live_evaluation_event(rejected))
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM live_delivery_snapshots WHERE selected"
                ).fetchone()[0],
                0,
            )
            processor.handle(
                conn, live_evaluation_event(evaluation.model_copy(update={"vacancy_version": 3}))
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM live_delivery_snapshots").fetchone()[0], 2
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM live_delivery_snapshots WHERE selected"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT payload FROM live_delivery_snapshots ORDER BY vacancy_version LIMIT 1"
                ).fetchone()[0],
                original,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM deliveries WHERE transport='telegram'"
                ).fetchone()[0],
                1,
            )

    def test_local_delivery_history_is_preserved_and_is_not_a_network_send(self):
        from job_watcher.telegram_bot.processor import (
            NotificationProcessor,
            LiveNotificationProcessor,
        )
        from job_watcher.matcher.processor import build_evaluation
        from job_watcher.contracts.events import EventEnvelope
        from tests.helpers import make_publication, make_profile

        vacancy = uuid4()
        old = build_evaluation(vacancy, 1, [make_publication()], [make_profile()])
        event = EventEnvelope(
            event_id=uuid4(), schema_version=1, occurred_at=NOW, correlation_id=uuid4(), payload=old
        )
        with self.role_connection("telegram_bot") as conn:
            NotificationProcessor("123456").handle(conn, event)
            self.start(conn)
            LiveNotificationProcessor(self.config()).handle(
                conn, live_evaluation_event(make_live_evaluation(vacancy, version=2))
            )
            self.assertEqual(
                conn.execute(
                    "SELECT transport,count(*) FROM deliveries GROUP BY transport ORDER BY transport"
                ).fetchall(),
                [("local", 1), ("telegram", 1)],
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM local_messages").fetchone()[0], 1)

    def test_delivery_claim_is_fenced_and_confirmed_parts_are_not_claimed_again(self):
        from dataclasses import replace
        from job_watcher.telegram_bot.processor import LiveNotificationProcessor
        from job_watcher.telegram_bot.delivery_repository import claim_part, complete_part
        from job_watcher.infrastructure.jobs import LeaseLost

        with self.role_connection("telegram_bot") as conn:
            self.start(conn)
            LiveNotificationProcessor(self.config()).handle(
                conn, live_evaluation_event(make_live_evaluation())
            )
            control = claim_part(conn, NOW, self.config())
            self.assertEqual(control.purpose, "control")
            complete_part(conn, control, 11, NOW)
            alert = claim_part(conn, NOW, self.config())
            self.assertEqual(alert.purpose, "alert")
            with self.assertRaises(LeaseLost):
                complete_part(conn, replace(alert, token=uuid4()), 12, NOW)
            complete_part(conn, alert, 12, NOW)
            self.assertIsNone(claim_part(conn, NOW, self.config()))
            self.assertEqual(
                conn.execute("SELECT count(*) FROM outbound_parts WHERE state='sent'").fetchone()[
                    0
                ],
                2,
            )

    def test_unrecognized_profile_version_is_retained_without_external_intent(self):
        from job_watcher.telegram_bot.processor import LiveNotificationProcessor

        evaluation = make_live_evaluation()
        evaluation = evaluation.model_copy(
            update={
                "profile_results": [
                    evaluation.profile_results[0].model_copy(update={"profile_version": 2})
                ]
            }
        )
        with self.role_connection("telegram_bot") as conn:
            self.start(conn)
            LiveNotificationProcessor(self.config()).handle(conn, live_evaluation_event(evaluation))
            self.assertEqual(
                conn.execute("SELECT count(*) FROM live_delivery_snapshots").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM pending_candidates").fetchone()[0], 1
            )
