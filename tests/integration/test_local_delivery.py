from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from uuid import uuid4

from job_watcher.contracts.events import EventEnvelope
from job_watcher.matcher.processor import build_evaluation
from job_watcher.telegram_bot.processor import NotificationProcessor
from job_watcher.telegram_bot.repository import list_local_messages
from tests.helpers import make_profile, make_publication
from tests.integration.support import ServiceCase


class DeliveryTests(ServiceCase):
    def evaluation(self, vacancy_id=None, version=1, facts=None):
        payload = build_evaluation(
            vacancy_id or uuid4(),
            version,
            [make_publication(**({"facts": facts} if facts is not None else {}))],
            [make_profile(), make_profile(id="systems", name="Systems C++")],
        )
        original = self.publication_event()
        return EventEnvelope(
            event_id=uuid4(),
            schema_version=1,
            occurred_at=original.occurred_at,
            correlation_id=original.correlation_id,
            payload=payload,
        )

    def process(self, event, owner="synthetic-owner"):
        with self.role_connection("telegram_bot") as conn:
            NotificationProcessor(owner).handle(conn, event)

    def test_profile_overlap_and_revisions_create_one_message(self):
        event = self.evaluation()
        self.process(event)
        self.process(event.model_copy(update={"event_id": uuid4()}))
        self.process(self.evaluation(event.payload.vacancy_id, 2))
        with self.role_connection("telegram_bot") as conn:
            messages = list_local_messages(conn, "synthetic-owner")
            self.assertEqual(len(messages), 1)
            self.assertIn("Remote C++", messages[0].body)
            self.assertIn("Systems C++", messages[0].body)

    def test_potential_to_strong_creates_first_urgent_delivery(self):
        event = self.evaluation(facts={"skills": ["C++"]})
        self.process(event)
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(len(list_local_messages(conn, "synthetic-owner")), 0)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM pending_candidates").fetchone()[0], 1
            )
        self.process(self.evaluation(event.payload.vacancy_id, 2))
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(len(list_local_messages(conn, "synthetic-owner")), 1)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM pending_candidates").fetchone()[0], 0
            )

    def test_newer_rejection_prevents_stale_strong_alert(self):
        vacancy_id = uuid4()
        self.process(self.evaluation(vacancy_id, 2, {"skills": []}))
        self.process(self.evaluation(vacancy_id, 1))
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(len(list_local_messages(conn, "synthetic-owner")), 0)
            self.assertEqual(
                conn.execute("SELECT vacancy_version FROM evaluation_heads").fetchone()[0], 2
            )

    def test_render_failure_rolls_back_delivery_and_history(self):
        with patch(
            "job_watcher.telegram_bot.processor.render_notification",
            side_effect=RuntimeError("simulated loss before message"),
        ):
            with self.assertRaises(RuntimeError):
                self.process(self.evaluation())
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM deliveries").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM evaluations").fetchone()[0], 0)

    def test_inspection_excludes_another_owner(self):
        self.process(self.evaluation(), owner="another-owner")
        self.process(self.evaluation())
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(len(list_local_messages(conn, "synthetic-owner")), 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM deliveries").fetchone()[0], 2)

    def test_concurrent_evaluations_have_one_delivery(self):
        event = self.evaluation()
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(self.process, [event, event.model_copy(update={"event_id": uuid4()})]))
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(len(list_local_messages(conn, "synthetic-owner")), 1)
