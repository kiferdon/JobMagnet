from datetime import timedelta

from job_watcher.infrastructure.amqp import Publisher
from job_watcher.infrastructure.jobs import claim_job, fail_job, replay_failed, run_job_once
from job_watcher.infrastructure.outbox import claim_outbox, publish_claim, relay_once
from job_watcher.telegram_bot.repository import list_local_messages
from job_watcher.telegram_reader.adapter import submit_fixture
from tests.helpers import make_publication
from tests.integration.test_pipeline import BrokerCase


class RecoveryTests(BrokerCase):
    def test_confirm_then_crash_recovers_without_duplicate_delivery(self):
        settings = self.settings("telegram_reader", lease_seconds=1)
        submit_fixture(settings, make_publication())
        now = self.clock()
        with self.role_connection("telegram_reader") as conn:
            first = claim_outbox(conn, now, 1)
        with Publisher(self.broker) as publisher:
            publish_claim(first, publisher)

        # Simulate loss after inbox commit but before broker ack. Closing the
        # channel requeues the delivery while the immutable job remains durable.
        def lost_ack():
            raise ConnectionError("simulated disconnect")

        with self.assertRaises(ConnectionError):
            self.consume_one("matcher", "matcher.publications", lost_ack)
        self.consume_one("matcher", "matcher.publications")
        with Publisher(self.broker) as publisher:
            relay_once(settings, publisher, now + timedelta(seconds=2))
        self.wait_for_idle()
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(len(list_local_messages(conn, "synthetic-owner")), 1)
        with self.role_connection("matcher") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM results").fetchone()[0], 1)

    def test_retry_exhaustion_reaches_error_queue_and_explicit_replay_completes(self):
        from job_watcher.contracts.events import decode_event, encode_event
        from job_watcher.infrastructure.amqp import open_broker
        from job_watcher.infrastructure.inbox import persist_input

        event = self.publication_event()
        now = self.clock() + timedelta(seconds=1)
        with self.role_connection("matcher") as conn:
            persist_input(conn, "matcher", "publication.observed", encode_event(event))
        for delay in [1, 5, 30, 120, 0]:
            with self.role_connection("matcher") as conn:
                claim = claim_job(conn, self.matcher_settings, now)
                fail_job(conn, self.matcher_settings, claim, now)
            now += timedelta(seconds=delay)
        with Publisher(self.broker) as publisher:
            relay_once(self.matcher_settings, publisher, now)
        with open_broker(self.broker) as connection:
            channel = connection.channel()
            method, properties, body = channel.basic_get("job_watcher.errors", auto_ack=True)
            self.assertIsNotNone(method)
            error = decode_event(body, "processing.failed")
            self.assertEqual(error.payload.failed_event_id, event.event_id)
            self.assertEqual(error.payload.attempts, 5)
            self.assertEqual(properties.delivery_mode, 2)
        with self.role_connection("matcher") as conn:
            self.assertTrue(replay_failed(conn, event.event_id, now))
        from job_watcher.matcher.processor import MatcherProcessor

        run_job_once(
            self.matcher_settings,
            MatcherProcessor(self.matcher_settings.config.profiles).handle,
            lambda: now,
        )
        self.wait_for_idle()
        with self.role_connection("matcher") as conn:
            self.assertEqual(conn.execute("SELECT state FROM jobs").fetchone()[0], "completed")
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(len(list_local_messages(conn, "synthetic-owner")), 1)
