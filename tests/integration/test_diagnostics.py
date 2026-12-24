from datetime import UTC, datetime, timedelta
from uuid import uuid4

from job_watcher.contracts.events import encode_event
from job_watcher.infrastructure.diagnostics import read_status
from job_watcher.infrastructure.inbox import persist_input
from job_watcher.infrastructure.jobs import run_job_once
from tests.integration.support import ServiceCase


class DiagnosticsTests(ServiceCase):
    def test_web_reader_work_counts_limit_by_creation_time_without_changing_totals(self):
        with self.role_connection("web_reader") as conn:
            now = conn.execute("SELECT CURRENT_TIMESTAMP").fetchone()[0]
            old = now - timedelta(days=7, seconds=1)
            cutoff = now - timedelta(days=7)
            for state, created_at in (
                ("failed", old),
                ("failed", cutoff),
                ("pending", old),
                ("pending", cutoff),
                ("processing", now),
                ("completed", now),
                ("failed", now + timedelta(seconds=1)),
            ):
                conn.execute(
                    "INSERT INTO jobs(event_id,routing_key,body,state,created_at) VALUES (%s,%s,%s,%s,%s)",
                    (uuid4(), "synthetic", b"{}", state, created_at),
                )
            for created_at in (old, cutoff):
                conn.execute(
                    "INSERT INTO outbox(event_id,routing_key,body,created_at) VALUES (%s,%s,%s,%s)",
                    (uuid4(), "synthetic", b"{}", created_at),
                )
            status = read_status(conn, "web_reader")

        self.assertEqual(status["failed_jobs"], 3)
        self.assertEqual(status["unfinished_jobs"], 3)
        self.assertEqual(status["pending_outbox"], 2)
        self.assertEqual(
            status["work_last_7_days"],
            {"failed_jobs": 1, "unfinished_jobs": 2, "pending_outbox": 1},
        )

    def test_failure_event_excludes_private_input_and_exception_text(self):
        event = self.publication_event(text="CANARY_PRIVATE_BODY")
        settings = self.settings("matcher", retry={"max_attempts": 1, "delays_seconds": []})
        with self.role_connection("matcher") as conn:
            persist_input(conn, "matcher", "publication.observed", encode_event(event))

        def broken(conn, event):
            raise RuntimeError("CANARY_SECRET_IN_EXCEPTION")

        run_job_once(settings, broken, lambda: datetime.now(UTC) + timedelta(seconds=1))
        with self.role_connection("matcher") as conn:
            body = bytes(conn.execute("SELECT body FROM outbox").fetchone()[0])
            self.assertNotIn(b"CANARY_PRIVATE_BODY", body)
            self.assertNotIn(b"CANARY_SECRET_IN_EXCEPTION", body)
            self.assertEqual(
                conn.execute("SELECT last_error_code FROM jobs").fetchone()[0], "handler_error"
            )
