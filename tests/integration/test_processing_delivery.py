from datetime import timedelta
from uuid import uuid4

from job_watcher.contracts.events import EventEnvelope
from job_watcher.contracts.filtering import ProcessingDecision
from job_watcher.telegram_bot.processor import LiveNotificationProcessor
from tests.integration.support import ServiceCase
from tests.integration import test_digests as digest_fixtures

NOW = digest_fixtures.NOW
event = digest_fixtures.event
scored = digest_fixtures.scored


class ProcessingDeliveryDatabaseTests(ServiceCase):
    def decision(self, value, *, sequence=1, state="locally_filtered"):
        return EventEnvelope(
            event_id=uuid4(),
            schema_version=1,
            occurred_at=NOW,
            correlation_id=uuid4(),
            payload=ProcessingDecision(
                vacancy_id=value.vacancy_id,
                through_version=value.vacancy_version,
                sequence=sequence,
                state=state,
                reason="all_publications_filtered",
                decided_at=NOW,
            ),
        )

    def test_filtered_decision_cancels_unsent_delivery_without_advancing_schedule(self):
        from job_watcher.telegram_bot.digests import plan_due_digest, digest_candidates
        from job_watcher.telegram_bot.delivery_repository import claim_part

        config = digest_fixtures.DigestDatabaseTests.prepare(self).config
        value = scored("0.90")
        with self.role_connection("telegram_bot") as conn:
            processor = LiveNotificationProcessor(config)
            processor.handle(conn, event(value))
            self.assertIsNotNone(plan_due_digest(conn, config, NOW))
            schedule = conn.execute("SELECT next_run_at FROM digest_schedule_state").fetchone()[0]
            decision = self.decision(value)
            processor.handle(conn, decision)
            processor.handle(conn, decision)
            self.assertIsNone(claim_part(conn, NOW, config))
            self.assertEqual(
                conn.execute("SELECT next_run_at FROM digest_schedule_state").fetchone()[0],
                schedule,
            )
            self.assertEqual(digest_candidates(conn, config), [])
            self.assertEqual(conn.execute("SELECT count(*) FROM digest_members").fetchone()[0], 0)
            processor.handle(conn, event(scored("0.90", vacancy_id=value.vacancy_id, version=2)))
            self.assertIsNotNone(claim_part(conn, NOW + timedelta(seconds=1), config))

    def test_old_ready_event_and_old_evaluation_cannot_clear_a_newer_filter(self):
        from job_watcher.telegram_bot.delivery_repository import claim_part

        config = digest_fixtures.DigestDatabaseTests.prepare(self).config
        value = scored("0.90")
        with self.role_connection("telegram_bot") as conn:
            processor = LiveNotificationProcessor(config)
            processor.handle(conn, self.decision(value, sequence=2))
            processor.handle(conn, self.decision(value, sequence=1, state="ready"))
            processor.handle(conn, event(value))
            self.assertEqual(conn.execute("SELECT count(*) FROM evaluations").fetchone()[0], 0)
            self.assertIsNone(claim_part(conn, NOW, config))

    def test_new_ready_state_does_not_revive_invalidated_old_evaluation(self):
        from job_watcher.telegram_bot.digests import digest_candidates

        config = digest_fixtures.DigestDatabaseTests.prepare(self).config
        value = scored("0.90")
        with self.role_connection("telegram_bot") as conn:
            processor = LiveNotificationProcessor(config)
            processor.handle(conn, event(value))
            processor.handle(conn, self.decision(value, sequence=2))
            processor.handle(conn, self.decision(value, sequence=3, state="ready"))
            self.assertEqual(digest_candidates(conn, config), [])
            from psycopg.types.json import Jsonb

            self.assertFalse(
                conn.execute(
                    "SELECT processing_current(%s)", (Jsonb(value.model_dump(mode="json")),)
                ).fetchone()[0]
            )

    def test_ready_event_carries_invalidation_even_when_filter_event_arrives_later(self):
        from job_watcher.telegram_bot.digests import digest_candidates

        config = digest_fixtures.DigestDatabaseTests.prepare(self).config
        value = scored("0.90")
        ready = self.decision(value, sequence=3, state="ready")
        ready = ready.model_copy(
            update={
                "payload": ready.payload.model_copy(
                    update={"invalidated_through": value.vacancy_version}
                )
            }
        )
        with self.role_connection("telegram_bot") as conn:
            processor = LiveNotificationProcessor(config)
            processor.handle(conn, event(value))
            processor.handle(conn, ready)
            self.assertEqual(digest_candidates(conn, config), [])
            processor.handle(conn, self.decision(value, sequence=2))
            self.assertEqual(digest_candidates(conn, config), [])
