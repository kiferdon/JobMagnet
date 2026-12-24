import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from job_watcher.config import BrokerSettings
from job_watcher.contracts.events import EventEnvelope
from job_watcher.contracts.publications import PublicationPayload
from job_watcher.infrastructure.amqp import Publisher
from job_watcher.infrastructure.outbox import (
    claim_outbox,
    confirm_claim,
    enqueue_event,
    publish_claim,
)
from tests.helpers import make_publication
from tests.integration.support import ServiceCase


class OutboxTests(ServiceCase):
    def test_concurrent_relay_claims_are_exclusive(self):
        with self.role_connection("web_reader") as conn:
            enqueue_event(conn, "publication.observed", self.event)
        barrier = Barrier(2)

        def claim(_):
            with self.role_connection("web_reader") as conn:
                barrier.wait(timeout=5)
                result = claim_outbox(conn, self.now, 60)
                barrier.wait(timeout=5)
                return result

        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(claim, range(2)))
        self.assertEqual(sum(item is not None for item in claims), 1)

    def setUp(self):
        super().setUp()
        from job_watcher.contracts.publications import content_hash

        publication = make_publication()
        self.event = EventEnvelope(
            event_id=uuid4(),
            schema_version=1,
            occurred_at=datetime.now(UTC),
            correlation_id=uuid4(),
            payload=PublicationPayload(
                **publication.model_dump(exclude={"content_hash"}),
                source_type="web",
                content_hash=content_hash(publication),
            ),
        )
        self.now = datetime.now(UTC)

    def test_enqueue_rolls_back_with_business_transaction(self):
        with self.role_connection("web_reader") as conn:
            with self.assertRaises(RuntimeError):
                with conn.transaction():
                    enqueue_event(conn, "publication.observed", self.event)
                    raise RuntimeError("rollback")
            self.assertEqual(conn.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

    def test_abandoned_claim_repeats_identity_and_stale_token_cannot_confirm(self):
        with self.role_connection("web_reader") as conn:
            enqueue_event(conn, "publication.observed", self.event)
        with self.role_connection("web_reader") as conn:
            first = claim_outbox(conn, self.now, 1)
        with self.role_connection("web_reader") as conn:
            self.assertIsNone(claim_outbox(conn, self.now, 1))
            second = claim_outbox(conn, self.now + timedelta(seconds=2), 1)
        self.assertEqual(first.event_id, second.event_id)
        with self.role_connection("web_reader") as conn:
            self.assertFalse(confirm_claim(conn, first, self.now))
            self.assertTrue(confirm_claim(conn, second, self.now))

    def test_publisher_failure_preserves_unsent_event(self):
        class BrokenPublisher:
            def publish(self, *args):
                raise ConnectionError("offline")

        with self.role_connection("web_reader") as conn:
            enqueue_event(conn, "publication.observed", self.event)
            claim = claim_outbox(conn, self.now, 1)
        with self.assertRaises(ConnectionError):
            publish_claim(claim, BrokenPublisher())
        with self.role_connection("web_reader") as conn:
            self.assertIsNone(conn.execute("SELECT published_at FROM outbox").fetchone()[0])

    def test_real_broker_confirms_and_rejects_unroutable_messages(self):
        import pika

        url = os.environ.get("JOB_WATCHER_TEST_BROKER_URL")
        if not url:
            self.skipTest("real RabbitMQ requires JOB_WATCHER_TEST_BROKER_URL")
        with Publisher(BrokerSettings(url=url)) as publisher:
            publisher.publish("publication.observed", b"{}", uuid4())
            with self.assertRaises(pika.exceptions.UnroutableError):
                publisher.publish("unbound.route", b"{}", uuid4())
