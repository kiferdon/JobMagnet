from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from job_watcher.matcher.processor import MatcherProcessor
from job_watcher.matcher.repository import register_profiles
from tests.helpers import make_profile
from tests.integration.support import ServiceCase


class MatcherTests(ServiceCase):
    def process(self, event, profiles=None):
        with self.role_connection("matcher") as conn:
            MatcherProcessor(profiles or [make_profile()]).handle(conn, event)

    def test_replay_new_event_id_and_equivalent_source_do_not_duplicate_results(self):
        event = self.publication_event()
        self.process(event)
        self.process(event.model_copy(update={"event_id": uuid4()}))
        self.process(self.publication_event(source_id="sample-web", external_id="other"))
        with self.role_connection("matcher") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM vacancies").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM results").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM observations").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT count(*) FROM outbox").fetchone()[0], 1)

    def test_newer_revision_wins_and_old_history_does_not_revert(self):
        self.process(self.publication_event(source_revision=2, facts={"skills": ["Python"]}))
        self.process(self.publication_event(source_revision=1))
        with self.role_connection("matcher") as conn:
            result = conn.execute("SELECT result FROM results").fetchone()[0]
            self.assertEqual(result["category"], "rejected")
            self.assertEqual(conn.execute("SELECT current_version FROM vacancies").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM observations").fetchone()[0], 2)

    def test_conflict_becomes_unknown_and_preserves_profile_versions(self):
        self.process(self.publication_event())
        self.process(self.publication_event(source_id="sample-web", facts={"skills": ["Python"]}))
        with self.role_connection("matcher") as conn:
            results = conn.execute("SELECT result FROM results ORDER BY vacancy_version").fetchall()
            self.assertEqual([row[0]["category"] for row in results], ["strong", "potential"])
            self.assertEqual([row[0]["profile_version"] for row in results], [1, 1])

    def test_profile_version_reuse_aborts_without_results(self):
        self.process(self.publication_event())
        with self.role_connection("matcher") as conn:
            with self.assertRaises(ValueError), conn.transaction():
                register_profiles(conn, [make_profile(unknown_policy="reject")])
            self.assertEqual(conn.execute("SELECT count(*) FROM results").fetchone()[0], 1)
        self.process(
            self.publication_event(source_revision=2, facts={"skills": []}),
            [make_profile(version=2, unknown_policy="reject")],
        )
        with self.role_connection("matcher") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM results").fetchone()[0], 2)

    def test_concurrent_sources_serialize_canonical_change(self):
        events = [
            self.publication_event(source_id=source) for source in ["sample-channel", "sample-web"]
        ]
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(self.process, events))
        with self.role_connection("matcher") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM outbox").fetchone()[0], 1)
