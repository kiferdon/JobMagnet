import unittest
from datetime import UTC, datetime
from uuid import uuid4

from job_watcher.contracts.events import EventEnvelope, encode_event
from job_watcher.contracts.publications import PublicationPayload, content_hash
from tests.helpers import make_publication


class WireSizeTests(unittest.TestCase):
    def event(self, publication):
        return EventEnvelope(
            event_id=uuid4(),
            schema_version=1,
            occurred_at=datetime.now(UTC),
            correlation_id=uuid4(),
            payload=PublicationPayload(
                **publication.model_dump(exclude={"content_hash"}),
                source_type="telegram",
                content_hash=content_hash(publication),
            ),
        )

    def test_multibyte_publication_is_rejected_before_outbox_write(self):
        from job_watcher.infrastructure.outbox import enqueue_event

        class Connection:
            def execute(self, *args):
                raise AssertionError("oversized event reached storage")

        with self.assertRaises(ValueError):
            enqueue_event(
                Connection(),
                "publication.observed",
                self.event(make_publication(text="界" * 500_000)),
            )

    def test_oversized_facts_are_also_bounded(self):
        with self.assertRaises(ValueError):
            encode_event(self.event(make_publication(facts={"skills": ["x" * 1_100_000]})))
