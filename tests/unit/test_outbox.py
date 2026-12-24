import unittest
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import uuid4

from job_watcher.infrastructure.amqp import Publisher
from job_watcher.infrastructure.outbox import OutboxClaim, publish_claim


class OutboxTests(unittest.TestCase):
    def test_confirmed_publish_can_repeat_with_same_event_id(self):
        claim = OutboxClaim(uuid4(), "publication.observed", b"fixture", uuid4())
        sent = []

        class Transport:
            def publish(self, route, body, message_id):
                sent.append((route, body, message_id))

        for _ in range(2):
            publish_claim(claim, Transport())
        self.assertEqual([item[2] for item in sent], [claim.event_id, claim.event_id])
        self.assertEqual(sent[0][:2], ("publication.observed", b"fixture"))

    def test_publish_error_is_not_hidden(self):
        class Transport:
            def publish(self, *args):
                raise OSError("transport down")

        with self.assertRaises(OSError):
            publish_claim(OutboxClaim(uuid4(), "publication.observed", b"{}", uuid4()), Transport())

    def test_publisher_requires_routing_confirmation_and_persistent_delivery(self):
        from job_watcher.config import BrokerSettings

        class Channel:
            def confirm_delivery(self):
                self.confirmed = True

            def basic_publish(self, **kwargs):
                if not self.confirmed or not kwargs["mandatory"]:
                    raise AssertionError("confirmation and routing are required")
                self.message = kwargs

            def exchange_declare(self, **kwargs):
                pass

            def queue_declare(self, **kwargs):
                pass

            def queue_bind(self, **kwargs):
                pass

        channel = Channel()
        with patch("job_watcher.infrastructure.amqp.pika.BlockingConnection") as connect:
            connect.return_value.channel.return_value = channel
            with Publisher(BrokerSettings(url="amqp://guest:guest@localhost/")) as publisher:
                event_id = uuid4()
                publisher.publish("publication.observed", b"{}", event_id)
        self.assertEqual(channel.message["properties"].delivery_mode, 2)
        self.assertEqual(channel.message["properties"].message_id, str(event_id))

    def test_naive_relay_clock_is_rejected(self):
        from job_watcher.infrastructure.outbox import claim_outbox

        with self.assertRaises(ValueError):
            claim_outbox(None, datetime(2026, 1, 1), 60)
        self.assertIsNotNone(datetime.now(UTC).tzinfo)
