import unittest
from contextlib import contextmanager
from unittest.mock import patch

from job_watcher.infrastructure.consumer import accept_message


class ConsumerTests(unittest.TestCase):
    def test_acknowledgement_follows_successful_transaction_commit(self):
        order = []

        @contextmanager
        def transaction(settings):
            order.append("begin")
            yield object()
            order.append("commit")

        class Settings:
            database = None
            service = "matcher"

        with (
            patch("job_watcher.infrastructure.consumer.transaction", transaction),
            patch(
                "job_watcher.infrastructure.consumer.persist_input",
                lambda *args: order.append("persist"),
            ),
        ):
            accept_message(Settings(), "publication.observed", b"{}", lambda: order.append("ack"))
        self.assertEqual(order, ["begin", "persist", "commit", "ack"])

    def test_database_commit_failure_leaves_message_unacknowledged(self):
        acknowledged = []

        @contextmanager
        def transaction(settings):
            yield object()
            raise OSError("database unavailable")

        class Settings:
            database = None
            service = "matcher"

        with (
            patch("job_watcher.infrastructure.consumer.transaction", transaction),
            patch("job_watcher.infrastructure.consumer.persist_input", lambda *args: None),
            self.assertRaises(OSError),
        ):
            accept_message(
                Settings(), "publication.observed", b"{}", lambda: acknowledged.append(True)
            )
        self.assertEqual(acknowledged, [])
