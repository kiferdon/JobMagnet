from datetime import UTC, datetime, timedelta

from job_watcher.contracts.events import encode_event
from job_watcher.infrastructure.consumer import accept_message
from job_watcher.infrastructure.inbox import MAX_BODY_BYTES, persist_input
from job_watcher.infrastructure.jobs import (
    LeaseLost,
    claim_job,
    complete_job,
    fail_job,
    replay_failed,
    run_job_once,
)
from tests.integration.support import ServiceCase


class JobTests(ServiceCase):
    def setUp(self):
        super().setUp()
        self.now = datetime.now(UTC) + timedelta(seconds=1)
        self.settings_value = self.settings("matcher", lease_seconds=1)
        self.event = self.publication_event()

    def insert(self):
        with self.role_connection("matcher") as conn:
            persist_input(conn, "matcher", "publication.observed", encode_event(self.event))

    def test_duplicate_and_conflicting_events_have_durable_diagnostics(self):
        self.insert()
        self.insert()
        changed = self.event.model_copy(update={"correlation_id": self.event.event_id})
        with self.role_connection("matcher") as conn:
            persist_input(conn, "matcher", "publication.observed", encode_event(changed))
            self.assertEqual(conn.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
            self.assertEqual(
                conn.execute("SELECT reason FROM quarantine").fetchone()[0], "conflicting_event_id"
            )

    def test_malformed_and_oversized_inputs_are_quarantined_before_ack(self):
        acknowledged = []
        for route, body in [
            ("publication.observed", b"{"),
            ("unknown", b"{}"),
            ("publication.observed", b"x" * (MAX_BODY_BYTES + 1)),
            (
                "publication.observed",
                encode_event(self.event).replace(b'"schema_version":1', b'"schema_version":999'),
            ),
        ]:
            accept_message(self.settings_value, route, body, lambda: acknowledged.append(True))
        with self.role_connection("matcher") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM quarantine").fetchone()[0], 4)
        self.assertEqual(len(acknowledged), 4)

    def test_five_failures_emit_one_error_and_replay_preserves_identity(self):
        self.insert()
        now = self.now
        for attempt, delay in enumerate([1, 5, 30, 120, None], 1):
            with self.role_connection("matcher") as conn:
                claim = claim_job(conn, self.settings_value, now)
                self.assertEqual(claim.attempt, attempt)
                fail_job(conn, self.settings_value, claim, now)
            with self.role_connection("matcher") as conn:
                self.assertIsNone(claim_job(conn, self.settings_value, now))
            if delay:
                now += timedelta(seconds=delay)
        with self.role_connection("matcher") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM outbox").fetchone()[0], 1)
            self.assertTrue(replay_failed(conn, self.event.event_id, now))
            self.assertFalse(replay_failed(conn, self.event.event_id, now))
        self.assertTrue(run_job_once(self.settings_value, lambda conn, event: None, lambda: now))
        with self.role_connection("matcher") as conn:
            self.assertEqual(
                conn.execute("SELECT state,attempt_count FROM jobs").fetchone(), ("completed", 1)
            )

    def test_expired_owner_rolls_back_business_writes(self):
        self.insert()
        with self.role_connection("matcher") as conn:
            stale = claim_job(conn, self.settings_value, self.now)
        with self.role_connection("matcher") as conn:
            current = claim_job(conn, self.settings_value, self.now + timedelta(seconds=2))
        with self.role_connection("matcher") as conn:
            with self.assertRaises(LeaseLost), conn.transaction():
                conn.execute(
                    "INSERT INTO quarantine (id,message_hash,routing_key,reason) VALUES (%s,'x','x','x')",
                    (self.event.event_id,),
                )
                complete_job(conn, stale, self.now + timedelta(seconds=2))
            self.assertEqual(conn.execute("SELECT count(*) FROM quarantine").fetchone()[0], 0)
            complete_job(conn, current, self.now + timedelta(seconds=2))

    def test_crashed_fifth_attempt_becomes_failed_after_expiry(self):
        self.insert()
        with self.role_connection("matcher") as conn:
            conn.execute("UPDATE jobs SET attempt_count=4")
            fifth = claim_job(conn, self.settings_value, self.now)
        self.assertEqual(fifth.attempt, 5)
        with self.role_connection("matcher") as conn:
            self.assertIsNone(claim_job(conn, self.settings_value, self.now + timedelta(seconds=2)))
            self.assertEqual(
                conn.execute("SELECT state,attempt_count FROM jobs").fetchone(), ("failed", 5)
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM outbox").fetchone()[0], 1)
